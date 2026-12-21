"""The per-test map: which tests run or read which files. The format is specified in per-test-map.md, next to this file.

mutation_select.py and shell_mutation.py write it and mutant-triage reads it, through its own copy of
parse_test_map(), since it ships as a single file; a test keeps the two copies the same.

A map in memory is (files, tests): files is {path: sha256 or "-"}, and tests is {test id: (src, data)} in run order,
with src {path: [(first line, last line), ...] or "*"} and data [path, ...].
"""

import gzip
import itertools
import re
import zlib


def parse_test_map(text):
    """(files, tests) of a per-test map's text, or a ValueError saying what is wrong with it."""
    lines = text.split("\n")
    if lines[0] != "per-test-map\t1":
        raise ValueError(f"not a version 1 per-test map: it starts with {lines[0][:40]!r}, not 'per-test-map\\t1'. "
                         "Another version, or the older JSON map; record it again")
    paths, files, tests, test = [], {}, {}, None
    for n, line in enumerate(lines[1:-2], 2):
        kind, _, rest = line.partition("\t")
        first, _, second = rest.partition("\t")
        if kind == "file" and test is None and re.fullmatch(r"([0-9a-f]{64}|-)\t[^\t]+", rest) and second not in files:
            files[second] = first
            paths.append(second)
        elif kind == "test" and re.fullmatch(r"[^\t]+", rest) and rest not in tests:
            test = tests[rest] = ({}, [])
        elif (test and re.fullmatch(r"src\t[0-9]+\t(\*|[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*)", line)
              and int(first) < len(paths) and paths[int(first)] not in test[0]):
            spans = [(int(a), int(b or a)) for a, b in re.findall(r"([0-9]+)(?:-([0-9]+))?", second)]
            if any(a > b for a, b in spans):
                raise ValueError(f"line {n} has a range that ends before it starts: {line[:80]!r}")
            test[0][paths[int(first)]] = spans or "*"
        elif test and re.fullmatch(r"data\t[0-9]+", line) and int(first) < len(paths):
            test[1].append(paths[int(first)])
        else:
            raise ValueError(f"line {n} is not a valid row here: {line[:80]!r}")
    if lines[-2:] != [f"end\t{len(tests)}", ""]:
        raise ValueError(f"it doesn't end with an 'end' row for its {len(tests)} tests; it was cut off")
    return files, tests


def load(path):
    """The map in a file, gzipped or not; ValueError if it isn't a whole version 1 map."""
    with open(path, "rb") as f:
        raw = f.read()
    try:
        if raw.startswith(b"\x1f\x8b"):
            raw = gzip.decompress(raw)
        return parse_test_map(raw.decode("utf-8"))
    except (ValueError, EOFError, gzip.BadGzipFile, zlib.error) as e:
        raise ValueError(f"{path}: {e}") from e


def save(path, files, tests):
    """Write a map; ValueError, and no file, if a name holds a tab or newline or a row names an unlisted file."""
    number = {p: i for i, p in enumerate(files)}
    rows = ["per-test-map\t1", *(f"file\t{sha}\t{p}" for p, sha in files.items())]
    for test, (src, data) in tests.items():
        rows.append(f"test\t{test}")
        for p, spans in src.items():
            text = spans if isinstance(spans, str) else ",".join("-".join(map(str, sorted({*span}))) for span in spans)
            rows.append(f"src\t{number.get(p)}\t{text}")
        rows += [f"data\t{number.get(p)}" for p in data]
    text = "\n".join([*rows, f"end\t{len(tests)}", ""])
    if parse_test_map(text) != (files, tests):  # raises on most bad input itself
        raise ValueError(f"{path}: the map doesn't read back as it was written")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def from_lines(path, sha256, ids, lines):
    """The map of one source file, from {line: indexes into ids of the tests that run it}."""
    ran = [[] for _ in ids]
    for line in sorted(lines):
        for i in lines[line]:
            ran[i].append(line)
    tests = {}
    for test, numbers in zip(ids, ran):
        # neighbouring lines have the same distance to their position in the list
        runs = [[n for _, n in run] for _, run in itertools.groupby(enumerate(numbers), lambda p: p[1] - p[0])]
        tests[test] = ({path: [(run[0], run[-1]) for run in runs]} if runs else {}, [])
    return {path: sha256}, tests


def merge(maps):
    """One map of several recordings of the same tree, each source file recorded in only one of them."""
    files, tests = {}, {}
    for more_files, more_tests in maps:
        files.update(more_files)
        for test, (src, data) in more_tests.items():
            all_src, all_data = tests.setdefault(test, ({}, []))
            all_src.update(src)
            all_data += [p for p in data if p not in all_data]
    return files, tests


def reaching(files, tests, path, lines=None):
    """Ids of the tests that run any of lines of path (any line of it if None) or read it as data, in run order.
    ValueError if the map doesn't list path: then which tests reach it is unknown, which is not "none"."""
    if path not in files:
        raise ValueError(f"the map doesn't list {path}, so it can't say which tests reach it")

    def runs(spans):
        return bool(spans) and (lines is None or isinstance(spans, str) or any(a <= n <= b for a, b in spans for n in lines))

    return [t for t, (src, data) in tests.items() if runs(src.get(path)) or path in data]
