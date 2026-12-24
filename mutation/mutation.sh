#!/usr/bin/env bash
# Mutation-test a repo's Python with cosmic-ray, and its bash scripts with shell_mutation.py, for mutant-triage
# (mutation_run= and mutation_rerun= in .claude/checks, or a CI mutation job). The shared harness: the repo keeps
# only its config, a bash file this script sources (default .claude/mutation.conf at the repo root).
#   mutation.sh [--config FILE]                     the files in the config's DEFAULT
#   mutation.sh [--config FILE] FILE[:LINES]...     just those (a key of TESTS or one of SHELL_SCRIPTS). With LINES,
#                                                   such as 12, 10-20 or 3,10-20, only the mutants on those lines
#   mutation.sh [--config FILE] --since REV [FILE...]  only mutants on lines changed since this branch left REV (the
#                                                   PR mutation job); without FILE, in every file that changed, and
#                                                   if none of them is in the config it says so and writes no report
#   mutation.sh [--config FILE] --list              the keys of TESTS and SHELL_SCRIPTS, one a line
# Run it from anywhere in the repo; it works from the repo root, and every path (FILE, the config's keys, the
# report's) is repo-relative.
#
# The config sets, all paths repo-relative:
#   TESTS[FILE]="NAME..."  the unittest names that cover a Python file (a script without .py is mutated through a
#                          .py link in .mutation/)
#   SHELL_SCRIPTS=(FILE...) bash scripts, given line mutants; every test under ROOTS[FILE]/tests is traced
#   ROOTS[FILE]=DIR        the directory the test names are relative to (default .): it goes first on PYTHONPATH
#   DEFAULT=(FILE...)      what a run with no FILE mutates
#   TIMEOUT[FILE]=SECONDS  seconds per mutant's test run before cosmic-ray kills it (and counts it killed);
#                          DEFAULT_TIMEOUT (10) otherwise
#   MEMORY_KIB             address space per test process (default 1 GiB): a mutant that loops while appending
#                          then fails with MemoryError, which kills it, instead of filling RAM and swap first
#   mutation_env()         optional; called once HOME points into the throwaway home, to point more tools into it
#
# Writes .mutation/report.jsonl: `cosmic-ray dump` of the sessions just run, and records in the same form for the
# shell scripts, which mutant-triage reads; and .mutation/test-map.tsv, which tests run each line of the
# mutated files (per-test-map.md). Each file's results go to .mutation/partial.jsonl as soon as it finishes; only a
# run that finishes every file moves that to report.jsonl, so a failed run keeps what finished without leaving a
# partial report where mutant-triage would take it for a whole one.
#
# A run limited to some lines still lists each file's other mutants in the report, as skipped, so mutant-triage can
# tell it from a whole-file run.
#
# Each mutant runs only the tests that execute its line (mutation_select.py, from a per-test coverage map of the
# unmutated code), all of them to the end, so the output names every test that kills it; a mutant on a line no test
# runs is reported as not covered rather than as a survivor. The map is also the baseline: it runs every test on the
# unmutated code and stops the run if one fails, which would count every mutant as killed.
# cosmic-ray edits each file in place while it runs, so run this in a worktree, and don't edit the code meanwhile.
set -euo pipefail
harness=$(cd "$(dirname "$0")" && pwd -P)
cd "$(git rev-parse --show-toplevel)"

config=.claude/mutation.conf
if [ "${1:-}" = --config ]; then
  config=${2:?mutation.sh: --config needs a file}
  shift 2
fi
if [ ! -f "$config" ]; then
  echo "mutation.sh: no config at $config (see $harness/mutation.sh for what it sets)" >&2
  exit 2
fi
declare -A TESTS=() ROOTS=() TIMEOUT=()
DEFAULT=()
SHELL_SCRIPTS=()
DEFAULT_TIMEOUT=10
MEMORY_KIB=1048576
# shellcheck source=/dev/null
. "$config"

list() { printf '%s\n' "${!TESTS[@]}" "${SHELL_SCRIPTS[@]}" | grep -v '^$' | sort || true; }
if [ "${1:-}" = --list ]; then
  list
  exit 0
fi
since=
if [ "${1:-}" = --since ]; then
  since=${2:?mutation.sh: --since needs a git revision}
  shift 2
  # The commit the branch left REV at, so that what REV gained since doesn't count as changed here.
  if ! base=$(git merge-base "$since" HEAD 2>/dev/null || git rev-parse --verify --quiet "$since^{commit}"); then
    echo "mutation.sh: --since: git knows no revision $since" >&2
    exit 2
  fi
  if [ $# -eq 0 ]; then  # never the DEFAULT run: that would mutate whole files
    changed=$({ git -c core.quotePath=false diff --name-only --diff-filter=AMR "$base" --
      git -c core.quotePath=false ls-files --others --exclude-standard; } | grep -Fx -f <(list) || true)
    if [ -z "$changed" ]; then
      echo "mutation.sh: no file in $config changed since $since: nothing to mutate, nothing was tested"
      exit 0
    fi
    mapfile -t changed <<<"$changed"
    set -- "${changed[@]}"
  fi
  since=$base
fi

declare -A lines=()  # file -> the LINES it is limited to
files=()
for f in "$@"; do
  if [[ $f == *:* ]]; then
    if [ -n "$since" ]; then
      echo "mutation.sh: $f: give lines or --since, not both" >&2
      exit 2
    fi
    lines[${f%:*}]=${f##*:}
    f=${f%:*}
  fi
  files+=("$f")
done
if [ ${#lines[@]} -gt 0 ] && [ -n "$(printf '%s\n' "${files[@]}" | sort | uniq -d)" ]; then
  echo "mutation.sh: a file is given twice; name all its lines at once, such as FILE:3,10-20" >&2
  exit 2
fi
[ ${#files[@]} -gt 0 ] || files=("${DEFAULT[@]}")
if [ ${#files[@]} -eq 0 ]; then
  echo "mutation.sh: no files given and the config's DEFAULT is empty" >&2
  exit 2
fi
is_shell() {  # not grep -q: it would close the pipe early, which pipefail counts as a failure
  printf '%s\n' "${SHELL_SCRIPTS[@]}" | grep -Fx -- "$1" >/dev/null
}

out=.mutation
mkdir -p "$out"
# One run at a time: a second one would test against the first one's live mutant and overwrite its reports.
exec 9>"$out/lock"
if ! flock -n 9; then
  echo "mutation.sh: another run is using $out; wait for it to finish" >&2
  exit 2
fi
# Check every file before deleting an earlier run's reports, so a typo doesn't cost the last report.
for f in "${files[@]}"; do
  if ! is_shell "$f" && [ -z "${TESTS[$f]:-}" ]; then
    echo "mutation.sh: no test command for $f; add it to TESTS in $config" >&2
    exit 2
  fi
  [ -z "${lines[$f]+x}" ] || python3 "$harness/mutation_filter.py" --check "$f" "${lines[$f]}" 9>&- || exit 2
  if [ -n "$since" ] && ! git ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then
    echo "mutation.sh: git doesn't track $f, so --since would find no changed line in it; run git add -N $f first" >&2
    exit 2
  fi
  # A run that is killed leaves its current mutant in the file: it keeps a copy and restores it on exit. If a copy is
  # still here, stop: the file may have been edited since, so don't overwrite it blindly.
  orig="$out/${f//\//_}.orig"
  if [ -e "$orig" ]; then
    echo "mutation.sh: an earlier run on $f was killed and may have left a mutant in it. Compare it with" \
      "$orig (diff $orig $f), restore what is needed, then delete $orig." >&2
    exit 2
  fi
done
# From an earlier run; mutant-triage would take them for this one's.
rm -f "$out/report.jsonl" "$out/test-map.tsv" "$out/coverage.json" "$out/shell.jsonl"  # coverage.json: older runs
: >"$out/partial.jsonl"
# The run uses a copy of the harness's helpers, so a repo can mutate the harness itself: cosmic-ray edits
# mutation_select.py in place while it is the test command of that very run.
rm -rf "$out/harness"
mkdir "$out/harness"
cp -p "$harness"/*.py "$out/harness/"
harness="$PWD/$out/harness"
# Run cosmic-ray and every test run in a throwaway HOME and XDG dirs. A mutant that ignores an override falls back to
# the real ~/.config or ~/.local/state: in ebd that once wrote test repos into the user's real project list (ebd bug
# 381a8952). git and Python's user packages keep their real config, which cosmic-ray and the --since filter need.
export PYTHONUSERBASE=${PYTHONUSERBASE:-$(python3 -m site --user-base)}
[ -e "$HOME/.gitconfig" ] && export GIT_CONFIG_GLOBAL=${GIT_CONFIG_GLOBAL:-$HOME/.gitconfig}
home="$PWD/$out/home"
rm -rf "$home"
mkdir -p "$home"
export HOME="$home" XDG_CONFIG_HOME="$home/.config" XDG_STATE_HOME="$home/.local/state" \
  XDG_DATA_HOME="$home/.local/share" XDG_CACHE_HOME="$home/.cache"
if declare -F mutation_env >/dev/null; then mutation_env; fi
pythonpath=${PYTHONPATH:-}
use_root() {  # put the test root of $1 first on PYTHONPATH, so its test names import
  local r=$PWD
  [ "${ROOTS[$1]:-.}" = . ] || r="$PWD/${ROOTS[$1]}"
  export PYTHONPATH="$r${pythonpath:+:$pythonpath}"
}
maps=()
# background CAP COMMAND...: run COMMAND niced, capped to CAP KiB of address space (- for no cap), and wait for it.
# In the background, so a signal to this script reaches the trap: bash runs a trap only once the foreground command
# exits, which for `cosmic-ray exec` can be an hour. In its own process group (setsid), so the trap can stop the
# test runs it started too: a background command in a script ignores SIGINT, so Ctrl-C alone would not reach them.
# Without fd 9, so a process that outlives this script doesn't hold the run lock. exec keeps the pid $!'s.
child=   # set while background() runs a command; its pid is then $!, unless $! is still $before (not forked yet)
before=
background() {
  local cap=$1
  shift
  before=${!:-}
  child=1
  (if [ "$cap" != - ]; then ulimit -v "$cap"; fi; exec setsid nice -n 10 "$@") 9>&- &
  wait "$!"
  child=
}
stop_child() {
  [ -n "$child" ] && [ "${!:-}" != "$before" ] || return 0
  kill -TERM -- "-$!" 2>/dev/null || kill -TERM "$!" 2>/dev/null || :
  wait "$!" || :
}
cur=  # the file whose unmutated copy is in $out/$name.orig while cosmic-ray works on it
on_exit() {
  local rc=$?
  [ -z "$cur" ] || { cp -p "$out/$name.orig" "$cur" && rm -f "$out/$name.orig"; }
  [ "$rc" -eq 0 ] || [ ! -s "$out/partial.jsonl" ] ||
    echo "mutation.sh: stopped early; the files that finished are in $out/partial.jsonl" >&2
}
trap on_exit EXIT
trap 'stop_child; exit 130' INT
trap 'stop_child; exit 143' TERM
add_partial() {  # append the output of "$@" to partial.jsonl, replacing the file whole so a stop leaves no half line
  { cat "$out/partial.jsonl"; "$@" 9>&-; } >"$out/partial.jsonl.tmp"
  mv "$out/partial.jsonl.tmp" "$out/partial.jsonl"
  [ ${#maps[@]} -eq 0 ] || python3 "$harness/mutation_select.py" merge "$out/test-map.tsv" "${maps[@]}" 9>&-
}
pending() {  # how many mutants of session $1 are still to run
  python3 -c 'import sys
from cosmic_ray.work_db import WorkDB, use_db
with use_db(sys.argv[1], WorkDB.Mode.open) as db:
    print(sum(1 for _ in db.pending_work_items))' "$1"
}
declare -A shell_roots=()  # test root -> the shell scripts under it, space-separated
for f in "${files[@]}"; do
  if is_shell "$f"; then
    r=${ROOTS[$f]:-.}
    shell_roots[$r]="${shell_roots[$r]:+${shell_roots[$r]} }$f"
    continue
  fi
  read -r -d '' -a names <<<"${TESTS[$f]}" || true  # may span lines, which a TOML string can't
  use_root "$f"
  mod=$f
  if [[ $f != *.py ]]; then
    # cosmic-ray only mutates .py files; it edits the script through this link.
    mod="$out/$(basename "$f").py"
    ln -sfn "../$f" "$mod"
  fi
  name=${f//\//_}
  cat >"$out/$name.toml" <<EOF
[cosmic-ray]
module-path = "$mod"
timeout = ${TIMEOUT[$f]:-$DEFAULT_TIMEOUT}.0
excluded-modules = []
test-command = "python3 $harness/mutation_select.py run $out/$name.map.tsv $f $out/$name.orig ${names[*]}"
[cosmic-ray.distributor]
name = "local"
EOF
  cp -p "$f" "$out/$name.orig"
  cur=$f
  background - cosmic-ray init --force "$out/$name.toml" "$out/$name.sqlite"
  background - cr-filter-pragma "$out/$name.sqlite"
  background - python3 "$harness/mutation_annotations.py" "$out/$name.sqlite" "$f"  # equivalent: never evaluated
  limit=()
  [ -z "$since" ] || limit=("$since")
  [ -z "${lines[$f]:-}" ] || limit=(--lines "${lines[$f]}")
  [ ${#limit[@]} -eq 0 ] || background - python3 "$harness/mutation_filter.py" "$out/$name.sqlite" "$f" "${limit[@]}"
  # A limited run with nothing left to run on this file needs no map or exec; its skipped mutants still go in the
  # report.
  if [ ${#limit[@]} -eq 0 ] || [ "$(pending "$out/$name.sqlite")" -gt 0 ]; then
    background - python3 "$harness/mutation_select.py" map "$out/$name.map.tsv" "$f" "${names[@]}"
    maps+=("$out/$name.map.tsv")
    background "$MEMORY_KIB" cosmic-ray exec "$out/$name.toml" "$out/$name.sqlite"
  fi
  cur=
  rm "$out/$name.orig"
  add_partial cosmic-ray dump "$out/$name.sqlite"
done
for r in "${!shell_roots[@]}"; do
  read -ra shell <<<"${shell_roots[$r]}"
  use_root "${shell[0]}"
  limit=()
  [ -z "$since" ] || limit=(--since "$since")
  for f in "${shell[@]}"; do
    [ -z "${lines[$f]:-}" ] || limit+=(--lines "$f:${lines[$f]}")
  done
  background - python3 "$harness/shell_mutation.py" run "$out" "${limit[@]}" --root "$r" "${shell[@]}"
  for f in "${shell[@]}"; do
    maps+=("$out/${f//\//_}.map.tsv")
  done
  add_partial cat "$out/shell.jsonl"
done
mv "$out/partial.jsonl" "$out/report.jsonl"
