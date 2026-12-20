"""Skip the `|` mutants inside type annotations of a module that has `from __future__ import annotations`.

    python3 mutation_annotations.py SESSION FILE

Under that import Python keeps every annotation as a string and never evaluates it, so `int | None` mutated to
`int + None` (or any other operator) behaves identically: the mutant is equivalent, and no test can kill it. Only
BitOr mutants are skipped; other mutants on the same line (a default value, say) still run. A module without the
import evaluates its annotations, so nothing in it is skipped. Run it after `cosmic-ray init`, before
`cosmic-ray exec`; mutation.sh does.
"""

import ast
import sys

REASON = "Equivalent: `|` in a type annotation, never evaluated under `from __future__ import annotations`"
OPERATOR = "core/ReplaceBinaryOperator_BitOr_"


def has_future_annotations(tree):
    return any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
               for n in tree.body)


def annotation_spans(source):
    """((line, col), (end_line, end_col)) of every annotation, as cosmic-ray positions (1-based line, 0-based col),
    or [] when the module evaluates its annotations."""
    tree = ast.parse(source)
    if not has_future_annotations(tree):
        return []
    nodes = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = n.args
            args = a.posonlyargs + a.args + a.kwonlyargs + [x for x in (a.vararg, a.kwarg) if x]
            nodes += [x.annotation for x in args if x.annotation] + ([n.returns] if n.returns else [])
        elif isinstance(n, ast.AnnAssign):
            nodes.append(n.annotation)
    return [((x.lineno, x.col_offset), (x.end_lineno, x.end_col_offset)) for x in nodes]


def annotation_jobs(items, spans):
    """Job ids of work items whose every mutation is a BitOr replacement inside one of `spans`."""
    def inside(m):
        return m.operator_name.startswith(OPERATOR) and any(a <= tuple(m.start_pos) and tuple(m.end_pos) <= b
                                                            for a, b in spans)
    return [item.job_id for item in items if item.mutations and all(inside(m) for m in item.mutations)]


def main(argv):
    session, path = argv
    from cosmic_ray.work_db import WorkDB, use_db
    from cosmic_ray.work_item import WorkerOutcome, WorkResult

    with open(path, encoding="utf-8") as f:
        spans = annotation_spans(f.read())
    with use_db(session, WorkDB.Mode.open) as db:
        items = list(db.pending_work_items)
        skip = annotation_jobs(items, spans)
        if skip:
            db.set_multiple_results(skip, WorkResult(output=REASON, worker_outcome=WorkerOutcome.SKIPPED))
    print(f"mutation_annotations: {path}: skipped {len(skip)} of {len(items)} mutants in type annotations")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
