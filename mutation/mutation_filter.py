"""Skip the mutants of a cosmic-ray session that touch no line changed since a git revision.

    python3 mutation_filter.py SESSION FILE REV

FILE is the real path of the session's module, so a `bin/` script mutated through a `.mutation/<name>.py`
link is diffed under its own name (cosmic-ray's cr-filter-git compares the link path and skips everything).
Run it after `cosmic-ray init`, before `cosmic-ray exec`; mutation.sh --since does. A file renamed since REV is
diffed against its old path, so only the lines the rename changed count (6b00c796).
"""

import os
import re
import subprocess
import sys

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
REASON = "Not on a line changed since the base revision"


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


def unchanged_jobs(items, lines):
    """Job ids of work items none of whose mutations spans a line in `lines`."""
    return [item.job_id for item in items
            if not any(lines.intersection(range(m.start_pos[0], m.end_pos[0] + 1)) for m in item.mutations)]


def main(argv):
    session, path, rev = argv
    from cosmic_ray.work_db import WorkDB, use_db
    from cosmic_ray.work_item import WorkerOutcome, WorkResult

    lines = changed_lines(diff_since(rev, path))
    with use_db(session, WorkDB.Mode.open) as db:
        items = db.pending_work_items
        skip = unchanged_jobs(items, lines)
        if skip:
            db.set_multiple_results(skip, WorkResult(output=REASON, worker_outcome=WorkerOutcome.SKIPPED))
    print(f"mutation_filter: {path}: {len(items) - len(skip)} of {len(items)} mutants on changed lines")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
