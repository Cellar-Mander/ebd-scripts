# Per-test map, version 1

Which source lines each test runs and which files it reads, so a tool can pick the tests a change reaches.
`per_test_map.py` reads and writes it. Today `mutation_select.py` and `shell_mutation.py` write it (as
`.mutation/test-map.tsv`) and `mutant-triage` reads it next to a cosmic-ray report.

## Format

UTF-8 text without a BOM, rows ended by LF, columns separated by one tab. It may be gzipped (`.tsv.gz`).

```
per-test-map	1
file	<sha256>	<path>
test	<test id>
src	<file number>	<lines>
data	<file number>
end	<number of test rows>
```

| Row | Meaning |
|---|---|
| `per-test-map` | First line: format and version. Any change to the rows raises the version. |
| `file` | A recorded file. All `file` rows come before the first `test` row; the first is number 0. |
| `test` | A test that ran, once. The `src` and `data` rows up to the next `test` row are its own. |
| `src` | Source the test ran. Lines are 1-based numbers and ranges (`1-5,9`), or `*` for the whole file. At most one row per test and file. |
| `data` | A file the test read, or a directory it listed. |
| `end` | Last row. Without it, or with another count, the file was cut off. |

- **Paths** are relative to the repo root, with `/`. A directory's path ends in `/`.
- **sha256** is lower-case hex of the file's bytes, after turning each CRLF, and then each remaining CR, into LF. So a
  Windows checkout gives the same hash. It is `-` for a directory, and for a file the test looked for and didn't find.
- **Names** can't hold a tab or a newline.
- **List every file the recorder watched**, also one no test reached, and every test that ran, also one with no rows of
  its own. A file that isn't listed means "not recorded", which a reader must not take for "no test reaches it".

## Reading

- Refuse a map that breaks any rule above, with a message. Never treat it as empty: that would select no tests.
- A file whose hash differs from the map's was recorded from other code: its line numbers mean nothing.
- To pick tests for a change, compare the working tree with the commit the map was recorded at. For each changed path,
  take the tests with a `src` row for it (on the changed lines, numbered as in that commit, where the row has lines) or a
  `data` row for it. For an added or deleted path, also take those of its directory, if the map lists it.
- A changed path the map doesn't list can't be answered from the map. Report it; a full run is the caller's decision.
  An added path is the exception if the map lists its directory.

`per_test_map.reaching()` does the lookup for one path and raises an error for one the map doesn't list.

## What a .NET recorder writes

- **One `test` row per test method**: `Namespace.Class.Method`, without a theory's arguments, holding everything its data
  rows reached. Selection passes classes to `dotnet test --filter`, so rows would only add size.
- **`src` rows with `*`**, one per source file. Method-level hits vary between runs, so don't write lines. A type in
  several files (`partial`) counts as all of them. The test project's own sources are recorded too, so a changed test
  selects itself.
- **What a static constructor runs** goes to every test that touches its type, not only to the first.
- **Shared setup** (class and collection fixtures) goes to every test that uses it.
- **`data` rows** for files and directories opened through `File` and `Directory`, if they are in the repo. Reads during
  theory-data discovery, between tests, go to every test of that class.
- **Not recorded**: `.csproj`, `.props`, `global.json`, package versions and generated files. They aren't listed, so a
  change to one is reported as unknown.
- **Where**: gzipped, as `<commit sha>.tsv.gz` on the orphan branch `test-maps`, one per commit on `main`. Write no map if
  a test failed.
