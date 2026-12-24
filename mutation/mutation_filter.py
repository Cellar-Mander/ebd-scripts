"""Skip the mutants of a cosmic-ray session that touch no line changed since a git revision, or no given line.

    python3 mutation_filter.py SESSION FILE REV
    python3 mutation_filter.py SESSION FILE --lines LINES
    python3 mutation_filter.py --check FILE LINES          exit 2, saying why, if FILE doesn't have those LINES

LINES are line numbers and ranges, separated by commas: 12, 10-20 or 3,10-20.

FILE is the real path of the session's module, so a `bin/` script mutated through a `.mutation/<name>.py`
link is diffed under its own name (cosmic-ray's cr-filter-git compares the link path and skips everything).
Run it after `cosmic-ray init`, before `cosmic-ray exec`; mutation.sh does, for --since and
FILE:LINES. A file renamed since REV is diffed against its old path, so only the lines the rename changed count
(6b00c796).
"""

import os
import re
import subprocess
import sys

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
LINES = re.compile(r"[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*")
# Why a mutant was skipped. mutant-triage tells these from a suppression by their common start.
REASON = "Not on a line changed since the base revision"
NOT_GIVEN = "Not on a line given to this run"


def changed_lines(diff):
    """Line numbers in the new file that a `git diff -U0` adds or changes."""
    lines = set()
    for m in HUNK.finditer(diff):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + count))
    return lines


def old_path(rev, path, cwd=None):
    """The path that `path` (relative to the repo root) had at `rev`, if git finds it renamed since; else `path`."""
    out = subprocess.run(["git", "diff", "--no-ext-diff", "--find-renames", "--name-status", "-z", "--diff-filter=R",
                          rev], cwd=cwd, check=True, capture_output=True, text=True).stdout
    fields = iter(out.split("\0"))  # R<score>, old path, new path for each rename; zip drops the trailing ""
    path = os.path.normpath(path)
    for _, old, new in zip(fields, fields, fields):
        if new == path:
            return old
    return path


def diff_since(rev, path, cwd=None):
    """`git diff -U0` of `path` since `rev`. Diffing a renamed file under its new name alone would make every line
    new, so the diff names the old path too and lets git pair them."""
    old = old_path(rev, path, cwd)
    return subprocess.run(["git", "diff", "-U0", "--no-ext-diff", "--find-renames", rev, "--", old, path], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


def given_lines(spec, path):
    """The line numbers that LINES names in the file `path`, or a ValueError saying what is wrong with them."""
    if not LINES.fullmatch(spec):
        raise ValueError(f"{path}:{spec}: lines are numbers and ranges separated by commas, such as 3,10-20")
    with open(path, encoding="utf-8") as f:
        count = sum(1 for _ in f)
    lines = set()
    for part in spec.split(","):
        first, _, last = part.partition("-")
        first, last = int(first), int(last or first)
        if not 1 <= first <= last:
            raise ValueError(f"{path}:{spec}: {part} is not a range of lines: they count from 1, lowest first")
        if last > count:
            raise ValueError(f"{path}:{spec}: {part} is past the end of the file, which has {count} lines")
        lines.update(range(first, last + 1))
    return lines


def summary(path, kept, total, given):
    """What a run limited to some lines says about one file. given: they were named, not taken from a diff."""
    return (f"{path}: {kept} of {total} mutants on {'the given' if given else 'changed'} lines"
            + ("" if kept else ": nothing to test there"))


def unchanged_jobs(items, lines):
    """Job ids of work items none of whose mutations spans a line in `lines`."""
    return [item.job_id for item in items
            if not any(lines.intersection(range(m.start_pos[0], m.end_pos[0] + 1)) for m in item.mutations)]


def main(argv):
    if "--check" in argv:
        _, path, spec = argv
        try:
            given_lines(spec, path)
        except (OSError, ValueError) as e:
            print(f"mutation.sh: {e}", file=sys.stderr)
            return 2
        return 0
    session, path, *option, limit = argv
    given = "--lines" in option
    from cosmic_ray.work_db import WorkDB, use_db
    from cosmic_ray.work_item import WorkerOutcome, WorkResult

    lines = given_lines(limit, path) if given else changed_lines(diff_since(limit, path))
    with use_db(session, WorkDB.Mode.open) as db:
        items = db.pending_work_items
        skip = unchanged_jobs(items, lines)
        if skip:
            db.set_multiple_results(skip, WorkResult(output=NOT_GIVEN if given else REASON,
                                                       worker_outcome=WorkerOutcome.SKIPPED))
    print(f"mutation_filter: {summary(path, len(items) - len(skip), len(items), given)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
