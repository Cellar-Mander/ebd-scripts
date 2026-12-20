"""Run only the tests that execute a mutant's line, for mutation.sh.

    python3 mutation_select.py map MAP FILE TEST...   which of the unittest names TEST... run each line of FILE
    python3 mutation_select.py run MAP FILE ORIG      cosmic-ray's test command for one mutant of FILE
    python3 mutation_select.py merge OUT MAP...       one coverage file for mutant-triage

`map` runs the tests once on the unmutated code under coverage.py, with each test's id as the coverage context.
Python processes a test starts (a `bin/` script run through subprocess) are measured too: sitecustomize starts
coverage in them and $COV_CTX carries the running test's id. A line run outside any test (module level, at import)
is charged to every test, since all of them import the module. It exits 1 if a test fails, like a baseline.

`run` finds the mutated lines by diffing FILE, which cosmic-ray has edited in place, with ORIG, the unmutated copy
mutation.sh keeps, and runs only the tests that execute them, unittest's stderr into stdout (cosmic-ray keeps
only stdout, and its FAIL:/ERROR: lines name the killers). If no test runs them it prints NO_COVERAGE and exits 0;
mutant-triage reads that as "not covered", not as a survivor. With no difference (cosmic-ray's baseline) or a
map made from other code, it runs every test.
"""

import difflib
import hashlib
import json
import os
import sys

NO_COVERAGE = "mutation_select: no test runs the mutated line"  # mutant-triage matches this text
OUTSIDE = ("", "-")  # coverage contexts of code run outside any test


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_ids(suite):
    import unittest

    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from test_ids(t)
        else:
            yield t.id()


def line_tests(contexts_by_line, ids):
    """{line: sorted indexes into ids} from coverage's {line: contexts}. A context is "static|dynamic" in the test
    process and the bare test id in a child; a line run outside any test goes to every test."""
    index = {t: i for i, t in enumerate(ids)}
    everyone = list(range(len(ids)))
    lines = {}
    for line, ctxs in contexts_by_line.items():
        hit = set()
        for c in ctxs:
            tid = c.split("|")[-1]
            if tid in OUTSIDE:
                hit = everyone
                break
            if tid in index:
                hit.add(index[tid])
        if hit:
            lines[line] = sorted(hit)
    return lines


def build_map(path, names):
    """Run the unittest names under coverage, measuring path; return the map, or None if a test failed."""
    import tempfile
    import unittest

    import coverage

    real = os.path.realpath(path)
    sys.path.insert(0, os.getcwd())  # the names are packages under the repo root (python3 -m unittest adds it)
    tmp = tempfile.mkdtemp(prefix="mutation-select-")
    rc = os.path.join(tmp, "covrc")
    with open(rc, "w") as f:
        f.write(f"[run]\nparallel = True\ndata_file = {tmp}/.coverage\ncontext = ${{COV_CTX}}\ninclude = {real}\n")
    with open(os.path.join(tmp, "sitecustomize.py"), "w") as f:
        f.write("import coverage\ncoverage.process_startup()\n")
    # No .pyc files: one written now could be loaded for a mutant cosmic-ray writes within the same second.
    sys.dont_write_bytecode = True
    os.environ.update(COV_CTX="-", COVERAGE_PROCESS_START=rc, PYTHONDONTWRITEBYTECODE="1",
                      PYTHONPATH=os.pathsep.join(filter(None, [tmp, os.environ.get("PYTHONPATH")])))
    cov = coverage.Coverage(config_file=rc)
    orig = unittest.TestCase.run

    def run(self, result=None):
        os.environ["COV_CTX"] = self.id()
        cov.switch_context(self.id())
        try:
            return orig(self, result)
        finally:
            os.environ["COV_CTX"] = "-"
            cov.switch_context("-")

    unittest.TestCase.run = run
    try:
        cov.start()
        suite = unittest.defaultTestLoader.loadTestsFromNames(names)
        ids = list(test_ids(suite))  # before the run, which drops each test from the suite once it has run
        ok = unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful()
        cov.stop()
        cov.save()
    finally:
        unittest.TestCase.run = orig
    if not ok:
        return None
    data = coverage.Coverage(config_file=rc)
    data.combine()
    cd = data.get_data()
    by_line = {}
    for mf in cd.measured_files():
        if os.path.realpath(mf) == real:
            for line, ctxs in cd.contexts_by_lineno(mf).items():
                by_line.setdefault(line, set()).update(ctxs)
    return {"file": path, "sha256": digest(read(path)), "names": names, "tests": ids,
            "lines": {str(n): t for n, t in sorted(line_tests(by_line, ids).items())}}


def mutated_lines(orig, now):
    """Lines of orig (1-based) that differ in now; a pure insertion counts the line it lands next to."""
    a, b = orig.splitlines(), now.splitlines()
    lines = set()
    for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            lines.update(range(i1 + 1, i2 + 1) if i2 > i1 else [max(i1, 1)])
    return lines


def select(cmap, lines):
    """Test ids that run any of lines, in run order."""
    hit = set()
    for n in lines:
        hit.update(cmap["lines"].get(str(n), ()))
    return [cmap["tests"][i] for i in sorted(hit)]


def run_tests(names):
    sys.stdout.flush()
    os.dup2(1, 2)
    os.execvp(sys.executable, [sys.executable, "-m", "unittest", "-q", *names])


def cmd_run(map_path, path, orig_path):
    cmap = json.loads(read(map_path))
    orig, now = read(orig_path), read(path)
    lines = mutated_lines(orig, now)
    if not lines or digest(orig) != cmap["sha256"]:
        if lines:
            print(f"mutation_select: {map_path} was made from other code; running every test")
        run_tests(cmap["names"])
    ids = select(cmap, lines)
    where = f"{path}:{','.join(map(str, sorted(lines)))}"
    if not ids:
        print(f"{NO_COVERAGE} ({where})")
        return 0
    print(f"mutation_select: {len(ids)} of {len(cmap['tests'])} tests run {where}")
    run_tests(cmap["names"] if len(ids) == len(cmap["tests"]) else ids)


def main(argv):
    cmd, *args = argv
    if cmd == "map":
        out, path, *names = args
        cmap = build_map(path, names)
        if cmap is None:
            print(f"mutation_select: tests fail on the unmutated {path}; no map written", file=sys.stderr)
            return 1
        with open(out, "w") as f:
            json.dump(cmap, f)
        print(f"mutation_select: {path}: {len(cmap['lines'])} lines run by {len(cmap['tests'])} tests")
        return 0
    if cmd == "run":
        return cmd_run(*args)
    if cmd == "merge":
        out, *maps = args
        files = {}
        for m in maps:
            cmap = json.loads(read(m))
            files[cmap["file"]] = {k: cmap[k] for k in ("sha256", "tests", "lines")}
        with open(out, "w") as f:
            json.dump({"files": files}, f)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
