"""Mutation testing for the shell lines a branch changes (ebd spike 118eae4f): the parts a run is built from.

- units(): which lines bash xtrace reports, so a per-test trace says which tests run each line. It skips lines
  xtrace never reports (`fi`, `done`, `esac`, a lone `then`/`else`/`do`, function headers, comments, heredoc
  terminators) and joins a command continued over several lines, which counts as run if any of its lines is.
- line_mutants(): delete the line (to `:`); swap -eq/-ne, &&/||, ==/!=, -n/-z, exit 0/exit 1; `if [` to `if ! [`.
  parses() drops those that fail `bash -n`.
- read_traces(): per-test xtrace files (PS4='+${BASH_SOURCE}:${LINENO}: ') to the tests that run each line.
- run_capped(): runs a command in a `systemd-run --user --scope` with MemoryMax=1G and SIGKILLs the whole scope
  after a timeout, so a hanging mutant can't outlive its run.

The run that uses them, for mutation.sh (run from the repo root, FILE repo-relative):

    python3 shell_mutation.py run OUT [--since REV] [--lines FILE:LINES]... [--root DIR] FILE...

copies the working tree to OUT/shell/repo, puts a line after each FILE's shebang that turns on xtrace into a
per-test file, and runs the whole suite there once (`trace`, a child process) to learn which tests run each line.
The suite is every tests/test*.py under DIR (default .), run from DIR in the copy with DIR first on PYTHONPATH, so
test ids read tests.test_x.Class.test. Then for each mutant on a line changed since REV, or on the LINES
given for its FILE (mutation_filter.py; every line without either), it runs only the tests that run that line, in the
copy, capped by run_capped(). It writes OUT/shell.jsonl, records in the form `cosmic-ray dump` writes (mutant-triage
reads them), with the mutants on other lines as skipped, so the report can't pass for a whole file's, and OUT/<file>.map.tsv, a
per-test map (per_test_map.py) of each FILE.
"""

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

# The harness's helpers sit beside this script; a test that loads it by path has no such sys.path entry.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mutation_filter
import per_test_map

TRACE = re.compile(r"^\++([^:\n]+):(\d+): ", re.MULTILINE)
HEREDOC = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([\w.-]+)\2")
FUNC_HEADER = re.compile(r"^\s*(?:function\s+[\w:.-]+(?:\s*\(\))?|[\w:.-]+\s*\(\))\s*\{?\s*$")
CASE_PATTERN = re.compile(r"^\s*\(?[^()\s][^()]*\)\s*$")
# xtrace never reports a line whose first word ends a block, or a line holding only a keyword that opens one
# (`else echo x` is reported, for the echo).
ENDS = {"fi", "done", "esac", "}", ";;", ")"}
ALONE = {"then", "else", "do", "{", "in"}
CONTINUES = ("\\", "&&", "||", "|")
SWAPS = [  # (mutator, pattern, replacement); patterns match only outside a trailing comment
    ("EqualityOperator", r"(?<!\S)-eq(?!\S)", "-ne"), ("EqualityOperator", r"(?<!\S)-ne(?!\S)", "-eq"),
    ("EqualityOperator", r"(?<!\S)==(?!\S)", "!="), ("EqualityOperator", r"(?<!\S)!=(?!\S)", "=="),
    ("LogicalOperator", r"&&", "||"), ("LogicalOperator", r"\|\|", "&&"),
    ("StringEmptiness", r"(?<!\S)-n(?!\S)", "-z"), ("StringEmptiness", r"(?<!\S)-z(?!\S)", "-n"),
    ("ExitCode", r"\bexit 0\b", "exit 1"), ("ExitCode", r"\bexit 1\b", "exit 0"),
    ("ConditionNegation", r"(?<=\bif )\[|(?<=\belif )\[", "! ["),
]
MEMORY_MAX = "1G"


def scan(line, quote, depth):
    """The code part of line (before an unquoted #), and the quote and paren depth it leaves open."""
    i, end = 0, len(line)
    while i < len(line):
        c = line[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            i += 1
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c == "#" and (i == 0 or line[i - 1] in " \t;|&("):
            end = i
            break
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(depth - 1, 0)
        i += 1
    return line[:end], quote, depth


def units(src):
    """The commands xtrace can report, as lists of the 1-based lines each spans. A command continued over lines
    (trailing \\, &&, ||, |, an open quote or paren, a heredoc body) is one unit: xtrace names one of its lines."""
    out, cur, cont, quote, depth, heredocs = [], None, False, None, 0, []
    for n, line in enumerate(src.splitlines(), 1):
        if heredocs:
            strip_tabs, word = heredocs[0]
            if (line.lstrip("\t") if strip_tabs else line) == word:
                heredocs.pop(0)
                cont = False
            else:
                cur.append(n)
            continue
        code, quote, depth = scan(line, quote, depth)
        if cont:
            cur.append(n)
        else:
            words = code.split()
            if (not words or words[0] in ENDS or (len(words) == 1 and words[0] in ALONE) or FUNC_HEADER.match(code)
                    or CASE_PATTERN.match(code)):
                continue
            cur = [n]
            out.append(cur)
        cont = quote is not None or depth > 0 or code.rstrip().endswith(CONTINUES)
        heredocs += [(m.group(1) == "-", m.group(3)) for m in HEREDOC.finditer(code)]
    return out


def line_mutants(line, alone):
    """(mutator, start column, end column, replacement) for one line; columns are 0-based, end exclusive. alone:
    the line is a whole command, so deleting it can't leave a dangling continuation."""
    code = scan(line, None, 0)[0].rstrip()
    out = []
    if alone and code.strip():
        indent = len(code) - len(code.lstrip())
        out.append(("StatementRemoval", indent, len(code), ":"))
    for mutator, pattern, rep in SWAPS:
        out += [(mutator, m.start(), m.end(), rep) for m in re.finditer(pattern, code)]
    return out


def parses(text):
    return subprocess.run(["bash", "-n"], check=False, input=text, capture_output=True, text=True).returncode == 0


def run_capped(cmd, cwd, timeout, unit, env=None):
    """Run cmd in a systemd user scope capped at MEMORY_MAX; SIGKILL the whole scope after timeout seconds.
    Returns (exit code or None on timeout, output)."""
    with tempfile.TemporaryFile("w+") as out:
        p = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}",
                              "-p", f"MemoryMax={MEMORY_MAX}", "--", *cmd],
                             cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        try:
            code = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                           capture_output=True, check=False)
            p.kill()
            p.wait()
            code = None
        out.seek(0)
        return code, out.read()


def have_user_systemd():
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--", "true"],
                              check=False, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def read_traces(state, copy, files, tests):
    """{file: {line: set of test ids}} for the given repo-relative files, from the passing tests' traces."""
    real_copy = os.path.realpath(copy)
    hits = {f: {} for f in files}
    for tid in tests:
        try:
            with open(os.path.join(state, "traces", tid), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for path, line in set(TRACE.findall(text)):
            rel = os.path.relpath(os.path.realpath(os.path.join(copy, path)), real_copy)
            if rel in hits:
                hits[rel].setdefault(int(line), set()).add(tid)
    return hits


# The line put after each mutated script's shebang in the copy, for the tracing run. PS4 names the script by its
# path in the copy, not $BASH_SOURCE, so a test that copies the script elsewhere still reports its lines, and
# subtracts the line this adds. The test id comes from a file the tracing run rewrites as each test starts. Only
# bash builtins (`$(<file)`, not `cat`): a test may run the script on a PATH without coreutils (bug 73dd8762).
HEADER = ('exec 19>>"{state}/traces/$(<"{state}/current")"; BASH_XTRACEFD=19; '
          "PS4='+{path}:$((LINENO-1)): '; set -x\n")
NO_COVERAGE = "mutation_select: no test runs the mutated line"  # mutant-triage reads this as "not covered"
TIMEOUT_MIN = 30  # seconds a mutant's tests get on top of TIMEOUT_FACTOR times their unmutated time
TIMEOUT_FACTOR = 5


def copy_tree(root, dest):
    """Copy the working tree's tracked and untracked, unignored files to dest (no .git)."""
    files = subprocess.run(["git", "ls-files", "-coz", "--exclude-standard"], cwd=root, check=True,
                           capture_output=True, text=True).stdout.split("\0")
    for rel in filter(None, files):
        src, dst = os.path.join(root, rel), os.path.join(dest, rel)
        if not os.path.lexists(src):  # deleted in the working tree, still in the index
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.islink(src):
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)


def changed_lines(root, rel, since, n_lines, spec=None):
    """Lines of rel that spec names, or that changed since the revision since (every line without either)."""
    if spec:
        return mutation_filter.given_lines(spec, os.path.join(root, rel))
    if since is None:
        return set(range(1, n_lines + 1))
    return mutation_filter.changed_lines(mutation_filter.diff_since(since, rel, root))


def mutate(src, n, a, b, rep):
    lines = src.splitlines(keepends=True)
    lines[n - 1] = lines[n - 1][:a] + rep + lines[n - 1][b:]
    return "".join(lines)


def plan(src):
    """(line, mutator, start column, end column, replacement) for each mutant of src that bash -n accepts, and
    {line: its unit} for every line in a unit."""
    text_lines = src.splitlines()
    unit_of = {n: u for u in units(src) for n in u}
    out = []
    for n in sorted(unit_of):
        for mutator, a, b, rep in line_mutants(text_lines[n - 1], len(unit_of[n]) == 1):
            if parses(mutate(src, n, a, b, rep)):
                out.append((n, mutator, a, b, rep))
    return out, unit_of


def record(job, rel, n, mutator, occurrence, a, b, old_line, rep, outcome, output):
    """One `cosmic-ray dump` line: [work item, result]. outcome None: the mutant was skipped, and output says why."""
    new_line = old_line[:a] + rep + old_line[b:]
    diff = f"--- a/{rel}\n+++ b/{rel}\n@@ -{n} +{n} @@\n-{old_line}\n+{new_line}\n"
    work = {"job_id": job, "mutations": [{"module_path": rel, "operator_name": f"shell/{mutator}",
                                          "occurrence": occurrence, "start_pos": [n, a], "end_pos": [n, b],
                                          "operator_args": {}}]}
    result = {"worker_outcome": "normal" if outcome else "skipped", "output": output, "test_outcome": outcome,
              "diff": diff if outcome else None}
    return json.dumps([work, result])


def coverage_map(rel, src, unit_of, hits, tests):
    """The per-test map of rel: every line of a unit is run by the tests that run any of its lines."""
    index = {t: i for i, t in enumerate(tests)}
    lines = {}
    for u in {tuple(u) for u in unit_of.values()}:
        run = set().union(*(hits.get(n, set()) for n in u))
        for n in u if run else ():
            lines[n] = sorted(index[t] for t in run)
    return per_test_map.from_lines(rel, hashlib.sha256(src.encode()).hexdigest(), tests, lines)


def cmd_trace(state):
    """Run the suite in the current directory (the copy), writing each test's id to state/current while it runs;
    write the passing tests and their times to state/tests.json."""
    seconds = {}
    orig = unittest.TestCase.run
    current = os.path.join(state, "current")

    def run(self, result=None):
        with open(current, "w") as f:
            f.write(self.id())
        start = time.monotonic()
        try:
            return orig(self, result)
        finally:
            seconds[self.id()] = time.monotonic() - start
            with open(current, "w") as f:
                f.write("none")

    unittest.TestCase.run = run
    sys.path.insert(0, os.getcwd())
    # By name, not discover(): tests/ has no __init__.py, and ids must read tests.test_x.Class.test, as in
    # mutation_select.py's maps, for mutant-triage to match them to revert-check's test files.
    names = sorted(f"tests.{f[:-3]}" for f in os.listdir("tests") if f.startswith("test") and f.endswith(".py"))
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(verbosity=0).run(suite)
    failed = [t.id() for t, _ in result.failures + result.errors]
    for tid in failed:
        print(f"shell_mutation: {tid} fails on the unmutated code; its trace isn't used", file=sys.stderr)
    bad = set(failed) | {t.id() for t, _ in result.skipped}
    with open(os.path.join(state, "tests.json"), "w") as f:
        json.dump({"passed": [t for t in seconds if t not in bad], "seconds": seconds}, f)
    return 0


def suite_env(root, suite):
    """The environment for test runs in the copy: PYTHONPATH entries inside the real tree point into the copy
    instead (mutation.sh puts the test root first), so the tests import the copy's modules."""
    real_root = os.path.realpath(root)
    outside = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
               if p and not pathlib.Path(os.path.realpath(p)).is_relative_to(real_root)]
    return dict(os.environ, PYTHONPATH=os.pathsep.join([suite, *outside]))


def cmd_run(out, since, files, test_root=os.curdir, lines=None):
    """lines: {file: LINES} for the files limited to those."""
    lines = lines or {}
    if not have_user_systemd():
        print("shell_mutation: needs `systemd-run --user --scope` (a user systemd session) to cap mutant runs",
              file=sys.stderr)
        return 2
    root = os.getcwd()
    work = os.path.join(out, "shell")
    shutil.rmtree(work, ignore_errors=True)
    copy, state = os.path.abspath(os.path.join(work, "repo")), os.path.abspath(os.path.join(work, "state"))
    os.makedirs(os.path.join(state, "traces"))
    with open(os.path.join(state, "current"), "w") as f:
        f.write("none")
    copy_tree(root, copy)
    suite = os.path.normpath(os.path.join(copy, test_root))
    env = suite_env(root, suite)
    srcs = {}
    for rel in files:
        with open(rel, encoding="utf-8") as f:
            srcs[rel] = f.read()
        head, _, rest = srcs[rel].partition("\n")
        with open(os.path.join(copy, rel), "w", encoding="utf-8") as f:
            f.write(head + "\n" + HEADER.format(state=state, path=os.path.join(copy, rel)) + rest)
    print(f"shell_mutation: tracing which tests run each line of {' '.join(files)}", flush=True)
    subprocess.run([sys.executable, os.path.abspath(__file__), "trace", state], cwd=suite,
                   env=env, check=True, stdin=subprocess.DEVNULL)
    with open(os.path.join(state, "tests.json")) as f:
        traced = json.load(f)
    passed, seconds = traced["passed"], traced["seconds"]
    order = {t: i for i, t in enumerate(passed)}
    hits = read_traces(state, copy, files, passed)
    for rel in files:  # the mutant runs start from the unmutated scripts
        shutil.copy2(rel, os.path.join(copy, rel))
    records, runs = [], 0
    for rel in files:
        src = srcs[rel]
        src_lines = src.splitlines()
        chosen = changed_lines(root, rel, since, len(src_lines), lines.get(rel))
        mutants, unit_of = plan(src)
        per_test_map.save(os.path.join(out, rel.replace("/", "_") + ".map.tsv"),
                          *coverage_map(rel, src, unit_of, hits[rel], passed))
        kept = sum(m[0] in chosen for m in mutants)
        print("shell_mutation: " + (mutation_filter.summary(rel, kept, len(mutants), rel in lines)
                                    if since or rel in lines else f"{rel}: {kept} mutants"))
        occurrences = {}
        for n, mutator, a, b, rep in mutants:
            occurrence = occurrences[mutator] = occurrences.get(mutator, -1) + 1
            tests = sorted(set().union(*(hits[rel].get(m, set()) for m in unit_of[n])), key=order.get)
            where = f"{rel}:{n}"
            if n not in chosen:
                outcome, output = None, mutation_filter.NOT_GIVEN if rel in lines else mutation_filter.REASON
            elif not tests:
                outcome, output = "survived", f"{NO_COVERAGE} ({where})"
            else:
                with open(os.path.join(copy, rel), "w", encoding="utf-8") as f:
                    f.write(mutate(src, n, a, b, rep))
                runs += 1
                timeout = TIMEOUT_MIN + TIMEOUT_FACTOR * sum(seconds.get(t, 0) for t in tests)
                try:
                    code, output = run_capped([sys.executable, "-m", "unittest", "-q", *tests], suite, timeout,
                                              f"shell-mutant-{os.getpid()}-{runs}", env)
                finally:
                    shutil.copy2(rel, os.path.join(copy, rel))
                output = f"shell_mutation: {len(tests)} tests run {where}\n{output}"
                outcome, output = (("killed", "timeout") if code is None else
                                   ("survived", output) if code == 0 else ("killed", output))
            if outcome:
                print(f"  {where} {mutator} -> {rep!r}: {outcome if tests else 'not covered'}", flush=True)
            records.append(record(f"shell:{rel}:{n}:{a}:{mutator}", rel, n, mutator, occurrence, a, b,
                                  src_lines[n - 1], rep, outcome, output))
    with open(os.path.join(out, "shell.jsonl"), "w") as f:
        f.write("".join(r + "\n" for r in records))
    return 0


def main(argv):
    if argv[:1] == ["trace"] and len(argv) == 2:
        return cmd_trace(argv[1])
    if argv[:1] == ["run"]:
        parser = argparse.ArgumentParser(prog="shell_mutation.py run", description="See the module docstring.")
        parser.add_argument("out")
        parser.add_argument("--since")
        parser.add_argument("--lines", action="append", default=[], metavar="FILE:LINES")
        parser.add_argument("--root", default=os.curdir)
        parser.add_argument("files", nargs="+")
        args = parser.parse_args(argv[1:])  # exits 2 with a usage message on bad arguments
        return cmd_run(args.out, args.since, args.files, args.root,
                       {f: spec for f, _, spec in (given.rpartition(":") for given in args.lines)})
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
