#!/usr/bin/env bash
# Test runner for twittertools.
#
#   ./test.sh              unit tests in tests/ (fast, no network, no creds)
#   ./test.sh legacy       only the legacy root-level scripts
#   ./test.sh archives     only the archive-layout guards
#   ./test.sh db           only the archive.db tests (tests/test_archive_db.py)
#   ./test.sh consolidate  only the archive dedup tests (tests/test_consolidate_archives.py)
#   ./test.sh followers    weekly follower review: src/follower_watch.py, the API-snapshot
#                          side of archive.db, scripts/weekly_followers.sh (+ shellcheck, strict)
#   ./test.sh search       semantic search, topics, the bookmarks capture snippet
#                          (stub embeddings, no Ollama; the snippet test needs node)
#   ./test.sh integration  live checks against the local Ollama and the real archive.db
#                          (read-only; temp cache). Fails fast if Ollama is down.
#   ./test.sh frontend     TypeScript typecheck of frontend/ (skipped without node_modules)
#   ./test.sh lint         ruff + black --check + shellcheck (advisory, never fails the run)
#   ./test.sh ci           unit tests + lint, lint advisory
#   ./test.sh all          unit + legacy + frontend
#   ./test.sh -v|--verbose stream each step's full output as it runs (the default under CI)
#   ./test.sh -q|--quiet   a passing step shows only its last line of output
#   ./test.sh --list       print each step and what it proves; run nothing
#
# Each command above except ci and all is a step: `./test.sh <step>` runs that one step.
# Anything after the command is passed through to pytest, e.g.
#   ./test.sh -k glob -x
#   ./test.sh all --lf
# -v, -q, --list and -h belong to this script; after `--` every argument goes to pytest:
#   ./test.sh all -- -q
#
# A run prints a preamble (project, branch @ commit, mode, tool versions, log dir, the plan), then
# for each step "[n/N] ▶ name  what it proves", the command, a heartbeat every HEARTBEAT seconds
# (default 10, 0 turns it off) and a result line with the time and the step's last lines of
# output. A failure shows its last 40 lines, the full log and the command that reruns it. Every
# step runs even after an earlier failure; a table of all of them and the counts end the run.
# Colour on a terminal or under CI; NO_COLOR=1 turns it off, FORCE_COLOR=1 on.
# Emoji are on; NO_EMOJI=1 turns them off. They sit beside ✓ ✗ ▷ ▶, never instead of them.
# The runner is ~/dev/skills/test-sh/references/verbose-test.sh (dotfiles D111).
#
# bash 3.2 compatible.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

PROJECT="twittertools"
TOOLS="bash git python3 shellcheck"

# The first word that is not an option is the command: a step name, or ci / all / unit. Every
# other argument goes to pytest (PYARGS); -v, -q, --list and -h are this script's, except after --.
CMD=""; PYARGS=()
LIST=0; ONLY=""; VERBOSE="${VERBOSE:-}"; TAIL=3; ARGS="$*"; RAW=0
for arg in "$@"; do
    if [ "$RAW" -eq 1 ]; then PYARGS+=("$arg"); continue; fi
    case "$arg" in
        --) RAW=1 ;;
        --list) LIST=1 ;;
        -v|--verbose) VERBOSE=1 ;;
        -q|--quiet) VERBOSE=0; TAIL=1 ;;
        -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
        -*) PYARGS+=("$arg") ;;
        *) if [ -z "$CMD" ] && [ "${#PYARGS[@]}" -eq 0 ]; then CMD="$arg"; else PYARGS+=("$arg"); fi ;;
    esac
done
case "${CMD:-unit}" in
    unit|ci|all) ;;
    *) ONLY="$CMD" ;;
esac
# A CI log is read after the run, by someone who was not watching: stream everything there.
if [ -z "$VERBOSE" ]; then
    if [ "${CI:-}" = true ] || [ "${GITHUB_ACTIONS:-}" = true ]; then VERBOSE=1; else VERBOSE=0; fi
fi

# Colour, decided once: off for NO_COLOR, on for FORCE_COLOR or GitHub Actions, else a terminal.
if [ -n "${NO_COLOR:-}" ]; then COLOR=0
elif [ "${FORCE_COLOR:-0}" != 0 ] || [ "${GITHUB_ACTIONS:-}" = true ]; then COLOR=1
elif [ -t 1 ] && [ "${TERM:-dumb}" != dumb ]; then COLOR=1
else COLOR=0; fi
if [ "$COLOR" -eq 1 ]; then
    BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'
    YELLOW=$'\033[33m'; BLUE=$'\033[34m'; CYAN=$'\033[36m'; RESET=$'\033[0m'
else
    BOLD=''; DIM=''; RED=''; GREEN=''; YELLOW=''; BLUE=''; CYAN=''; RESET=''
fi
# Emoji, decided once: state only (claude/CLAUDE.md § Progress), next to the symbol, never alone.
if [ -n "${NO_EMOJI:-}" ]; then
    E_SUITE=''; E_RUN=''; E_WAIT=''; E_PASS=''; E_FAIL=''; E_SKIP=''; E_GREEN=''; E_RED=''; E_YELLOW=''
else
    E_SUITE='🧪 '; E_RUN='🔵 '; E_WAIT='⏳ '; E_PASS='✅ '; E_FAIL='❌ '; E_SKIP='⚠️  '
    E_GREEN='🟢 '; E_RED='🔴 '; E_YELLOW='🟡 '
fi
HEARTBEAT="${HEARTBEAT:-10}"
case "$HEARTBEAT" in ''|*[!0-9]*) HEARTBEAT=10 ;; esac

# Parallel indexed arrays (bash 3.2 has no associative arrays).
NAMES=(); RESULTS=(); SECONDS_TAKEN=()
record() { NAMES+=("$1"); RESULTS+=("$2"); SECONDS_TAKEN+=("$3"); }

# What each step proves, in one line: shown as the step starts and by --list.
step_what() {
    case "$1" in
        unit)        echo "the unit tests in tests/ pass (fast, no network, no creds)" ;;
        legacy)      echo "the legacy root-level test scripts pass (may need X API credentials)" ;;
        archives)    echo "the archive-layout guards hold (tests/test_archive_layout.py)" ;;
        db)          echo "the archive.db tests pass (tests/test_archive_db.py)" ;;
        consolidate) echo "the archive dedup tests pass (tests/test_consolidate_archives.py)" ;;
        followers)   echo "the weekly follower review tests pass and scripts/weekly_followers.sh is shellcheck-clean" ;;
        search)      echo "semantic search, topics and the bookmarks capture snippet tests pass (stub embeddings)" ;;
        integration) echo "live checks against the local Ollama and the real archive.db pass (read-only)" ;;
        frontend)    echo "frontend/ typechecks with tsc (skipped without node_modules)" ;;
        lint)        echo "ruff, black --check and shellcheck run (advisory: never fails the run)" ;;
        *)     echo "(no description: add one to step_what)" ;;
    esac
}

# suite() runs twice: PHASE=plan counts the steps for [n/N] and the preamble, then PHASE=run runs
# them (or PHASE=list prints them). wanted <name> <skip reason or "">: true when the step runs now.
PHASE=plan; TOTAL=0; STEP_N=0; PLANNED=""; PLAN_SKIPS=0
wanted() {
    [ -z "$ONLY" ] || [ "$ONLY" = "$1" ] || return 1
    case "$PHASE" in
        plan) TOTAL=$((TOTAL + 1)); PLANNED="$PLANNED $1"
              [ -z "$2" ] || PLAN_SKIPS=$((PLAN_SKIPS + 1)); return 1 ;;
        list) printf '%s%-12s%s %s%s\n' "$BOLD" "$1" "$RESET" "$(step_what "$1")" \
                  "${2:+  ${YELLOW}(skipped: $2)${RESET}}"; return 1 ;;
    esac
    STEP_N=$((STEP_N + 1))
}

info() { printf '   %s%-7s%s %s\n' "$DIM" "$1" "$RESET" "$2"; }

tool_version() {
    [ "$1" = bash ] && { echo "$BASH_VERSION"; return; }
    command -v "$1" > /dev/null 2>&1 || { echo "not installed"; return; }
    "$1" --version 2>&1 | grep -oE '[0-9]+(\.[0-9]+)+' | head -n 1
}

# What is about to be tested, and where: enough to tell two runs' logs apart.
preamble() {
    local here t tools="" branch sha dirty
    here="$(pwd -P)"
    # shellcheck disable=SC2088 # a literal ~ for display, not a path to expand
    case "$here" in "$HOME"/*) here="~/${here#"$HOME"/}" ;; esac
    printf '%s%s%s%s  test suite\n' "$BOLD" "$E_SUITE" "$PROJECT" "$RESET"
    if git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
        branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null)"
        sha="$(git rev-parse --short HEAD 2>/dev/null || echo 'no commits')"
        dirty="$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
        info repo "$here  ($branch @ $sha, $dirty uncommitted)"
    else
        info repo "$here  (not a git repo)"
    fi
    if [ "$VERBOSE" -eq 1 ]; then info mode "${ARGS:-default} · verbose: streaming every step"
    else info mode "${ARGS:-default} · pass -v to stream every step's output"; fi
    for t in $TOOLS; do tools="$tools${tools:+ · }$t $(tool_version "$t")"; done
    info tools "$tools"
    info logs "$LOG_DIR"
    if [ "$PLAN_SKIPS" -gt 0 ]; then info plan "$TOTAL step(s):$PLANNED  ($PLAN_SKIPS to be skipped)"
    else info plan "$TOTAL step(s):$PLANNED"; fi
}

# run_step <name> <command...>: announces the step, runs it with its output in a log (streamed with
# -v), keeps a heartbeat while it is quiet, and reports the result. Never aborts the script. The
# step runs in a subshell with errexit on, as the whole script did before the runner: any failing
# command inside a step function fails the step.
run_step() {
    local name="$1"; shift
    wanted "$name" "" || return 0
    local log="$LOG_DIR/$name.log" start rc took last size prev=-1 a cmd=""
    printf '\n%s%s[%s/%s] ▶ %s%s  %s\n' "$BOLD$CYAN" "$E_RUN" "$STEP_N" "$TOTAL" "$name" "$RESET" "$(step_what "$name")"
    if [ "$(type -t "$1")" = function ]; then
        printf '  %sƒ %s  (a function in test.sh)%s\n' "$DIM" "$1" "$RESET"
    else
        for a in "$@"; do case "$a" in *[[:space:]]*) cmd="$cmd '$a'" ;; *) cmd="$cmd $a" ;; esac; done
        printf '  %s$%s%s\n' "$DIM" "$cmd" "$RESET"
    fi
    start=$SECONDS
    : > "$log"
    if [ "$VERBOSE" -eq 1 ]; then
        ( ( set -e; "$@" ) 2>&1 | tee "$log" | sed "s/^/    ${DIM}│${RESET} /"; exit "${PIPESTATUS[0]}" ) &
    else
        ( set -e; "$@" ) > "$log" 2>&1 &
    fi
    local pid=$! next=$((SECONDS + HEARTBEAT))
    while kill -0 "$pid" 2>/dev/null; do
        sleep 0.2
        if [ "$HEARTBEAT" -gt 0 ] && [ "$SECONDS" -ge "$next" ] && kill -0 "$pid" 2>/dev/null; then
            size="$(wc -c < "$log" | tr -d ' ')"
            # Streamed lines are progress already; the heartbeat speaks when the step is quiet.
            if [ "$VERBOSE" -eq 0 ] || [ "$size" = "$prev" ]; then
                last="$(awk 'NF { l = $0 } END { print l }' "$log" | cut -c1-80)"
                printf '  %s%s… [%s/%s] still running %s (%ss)%s%s\n' "$BLUE" "$E_WAIT" "$STEP_N" "$TOTAL" \
                    "$name" "$((SECONDS - start))" "$RESET" "${last:+  ${DIM}· ${last}${RESET}}"
            fi
            prev="$size"; next=$((SECONDS + HEARTBEAT))
        fi
    done
    wait "$pid"; rc=$?
    took=$((SECONDS - start))
    if [ "$rc" -eq 0 ]; then
        record "$name" PASS "$took"
        printf '  %s%s✓ pass%s  %s%s in %ss%s\n' "$GREEN" "$E_PASS" "$RESET" "$DIM" "$name" "$took" "$RESET"
        # Not streamed: the step's last lines of output, which is what it concluded.
        if [ "$VERBOSE" -eq 0 ]; then
            if [ -s "$log" ]; then
                awk 'NF' "$log" | tail -n "$TAIL" | cut -c1-120 | sed "s/^/    ${DIM}│ /; s/\$/${RESET}/"
            else
                printf '    %s│ (no output)%s\n' "$DIM" "$RESET"
            fi
        fi
    else
        record "$name" FAIL "$took"
        KEEP_LOGS=1
        printf '  %s%s✗ FAIL%s  %s exited %s after %ss; last 40 lines:\n' "$BOLD$RED" "$E_FAIL" "$RESET" "$name" "$rc" "$took"
        tail -n 40 "$log" | sed "s/^/    ${RED}│${RESET} /"
        printf '    %sfull log: %s\n    rerun:    ./test.sh %s%s\n' "$DIM" "$log" "$name" "$RESET"
    fi
}

# skip_step <name> <reason>: the reason names the flag or the tool that would enable the step.
skip_step() {
    wanted "$1" "$2" || return 0
    printf '\n%s%s[%s/%s] ▷ %s%s  %s\n  %sskipped: %s%s\n' "$YELLOW" "$E_SKIP" "$STEP_N" "$TOTAL" "$1" "$RESET" \
        "$(step_what "$1")" "$DIM" "$2" "$RESET"
    record "$1" "SKIP: $2" 0
}

summary() {
    local i=0 failed=0 skipped=0 color mark total reruns=""
    printf '\n%s%-12s %-6s %s%s\n' "$BOLD" STEP TIME RESULT "$RESET"
    while [ "$i" -lt "${#NAMES[@]}" ]; do
        case "${RESULTS[$i]}" in
            PASS) color="$GREEN"; mark="$E_GREEN" ;;
            FAIL) color="$RED"; mark="$E_RED"; failed=$((failed + 1)); reruns="$reruns ./test.sh ${NAMES[$i]};" ;;
            *)    color="$YELLOW"; mark="$E_YELLOW"; skipped=$((skipped + 1)) ;;
        esac
        printf '%-12s %-6s %s%s%s%s\n' "${NAMES[$i]}" "${SECONDS_TAKEN[$i]}s" "$color" "$mark" "${RESULTS[$i]}" "$RESET"
        i=$((i + 1))
    done
    total=$((SECONDS - T0))
    if [ "$failed" -gt 0 ]; then
        printf '\n%s%s✗ %s of %s step(s) failed%s in %ss (%s passed, %s skipped). Logs kept in %s\n' \
            "$BOLD$RED" "$E_RED" "$failed" "${#NAMES[@]}" "$RESET" "$total" \
            "$((${#NAMES[@]} - failed - skipped))" "$skipped" "$LOG_DIR"
        printf '  %srerun:%s%s\n' "$DIM" "${reruns%;}" "$RESET"
        return 1
    fi
    if [ "$skipped" -gt 0 ]; then mark="$E_YELLOW"; else mark="$E_GREEN"; fi
    printf '\n%s%s✓ All checks passed%s  %s%s step(s), %s skipped, in %ss%s\n' \
        "$BOLD$GREEN" "$mark" "$RESET" "$DIM" "${#NAMES[@]}" "$skipped" "$total" "$RESET"
}

# --- step bodies ----------------------------------------------------------------------------------

VENV="venv"
PY="$VENV/bin/python"

# --list needs neither the venv nor pytest.
if [ "$LIST" -eq 0 ]; then
  if [[ ! -x "$PY" ]]; then
    echo "error: $PY not found. Run ./init.sh first." >&2
    exit 1
  fi

  if ! "$PY" -c "import pytest" 2>/dev/null; then
    echo "error: pytest not installed in $VENV. Run: $VENV/bin/pip install -r requirements-dev.txt" >&2
    exit 1
  fi
fi

# Legacy root-level test_*.py predate tests/ and are ad-hoc scripts with
# __main__ blocks; some need X API credentials. Kept out of the default run so
# `./test.sh` stays fast, offline and green.
LEGACY=(
  test_account_classification.py
  test_cache.py
  test_enrichment.py
  test_list_members.py
  test_profile_links.py
  test_semantic_classification.py
  test_topic_analysis.py
)

run_unit() {
  echo "==> unit tests (tests/)"
  "$PY" -m pytest tests/ -p no:warnings "$@"
}

run_legacy() {
  echo "==> legacy root-level scripts (may need X API credentials)"
  local present=()
  for f in "${LEGACY[@]}"; do [[ -f $f ]] && present+=("$f"); done
  if [[ ${#present[@]} -eq 0 ]]; then
    echo "    none present, skipping"
    return 0
  fi
  "$PY" -m pytest "${present[@]}" -p no:warnings "$@"
}

run_lint() {
  echo "==> lint (advisory)"
  local rc=0
  if "$PY" -m ruff --version >/dev/null 2>&1; then
    "$PY" -m ruff check src scripts tests || rc=1
  else
    echo "    ruff not installed, skipping"
  fi
  if "$PY" -m black --version >/dev/null 2>&1; then
    "$PY" -m black --check src scripts tests || rc=1
  else
    echo "    black not installed, skipping"
  fi
  if command -v shellcheck >/dev/null 2>&1; then
    shellcheck ./*.sh scripts/*.sh data/*.sh || rc=1
  else
    echo "    shellcheck not installed, skipping (brew install shellcheck)"
  fi
  [[ $rc -eq 0 ]] || echo "    lint reported issues (not failing the run; fix with: $PY -m black src scripts tests && $PY -m ruff check --fix src scripts tests)"
  return 0
}

# The weekly launchd job: tests, plus shellcheck on its wrapper. Unlike `lint`
# this fails on findings: the script runs unattended and mails its result.
run_followers() {
  echo "==> follower review tests"
  "$PY" -m pytest tests/test_follower_watch.py tests/test_weekly_followers_sh.py \
    -p no:warnings "$@"
  if command -v shellcheck >/dev/null 2>&1; then
    echo "==> shellcheck scripts/weekly_followers.sh"
    shellcheck scripts/weekly_followers.sh
  else
    echo "    shellcheck not installed, skipping (brew install shellcheck)"
  fi
}

# Opt-in: needs Ollama with EMBED_MODEL and TOPIC_LLM_MODEL pulled. The LLM
# test can take minutes while a large model loads.
run_integration() {
  echo "==> integration tests (live Ollama)"
  local url="${TWITTERTOOLS_OLLAMA_URL:-http://127.0.0.1:11434}"
  if ! curl -fsS --max-time 5 "$url/api/version" >/dev/null; then
    echo "error: Ollama not reachable at $url (start the Ollama app or: ollama serve)" >&2
    return 1
  fi
  TWITTERTOOLS_LIVE=1 "$PY" -m pytest tests/integration -p no:warnings "$@"
}

run_frontend() {
  echo "==> frontend typecheck"
  if [[ ! -d frontend/node_modules ]]; then
    echo "    frontend/node_modules missing, skipping (cd frontend && npm ci)"
    return 0
  fi
  (cd frontend && npx --no-install tsc -b --noEmit)
}

run_archives() { "$PY" -m pytest tests/test_archive_layout.py -p no:warnings "$@"; }
run_db() { "$PY" -m pytest tests/test_archive_db.py -p no:warnings "$@"; }
run_consolidate() { "$PY" -m pytest tests/test_consolidate_archives.py -p no:warnings "$@"; }
run_search() {
  "$PY" -m pytest tests/test_embeddings.py tests/test_search.py tests/test_topics.py \
    tests/test_capture_bookmarks.py -p no:warnings "$@"
}

# opt_in <step> <enabled 0|1> <skip reason> <function>: run the step when the mode enables it or it
# was asked for by name, else report it skipped. The pass-through pytest args go with it.
opt_in() {
  local name="$1" on="$2" reason="$3" fn="$4"
  if [ "$on" -eq 1 ] || [ "$ONLY" = "$name" ]; then
    run_step "$name" "$fn" ${PYARGS[@]+"${PYARGS[@]}"}
  else
    skip_step "$name" "$reason"
  fi
}

# --- the suite ------------------------------------------------------------------------------------

suite() {
    local all=0 ci=0
    case "$CMD" in all) all=1 ;; ci) ci=1 ;; esac
    run_step unit run_unit ${PYARGS[@]+"${PYARGS[@]}"}
    opt_in legacy "$all" "pass all (or ./test.sh legacy)" run_legacy
    opt_in archives 0 "part of unit; ./test.sh archives runs it alone" run_archives
    opt_in db 0 "part of unit; ./test.sh db runs it alone" run_db
    opt_in consolidate 0 "part of unit; ./test.sh consolidate runs it alone" run_consolidate
    opt_in followers 0 "./test.sh followers (tests + strict shellcheck)" run_followers
    opt_in search 0 "part of unit; ./test.sh search runs it alone" run_search
    opt_in integration 0 "./test.sh integration (live Ollama)" run_integration
    if [ "$all" -eq 1 ] || [ "$ONLY" = frontend ]; then run_step frontend run_frontend
    else skip_step frontend "pass all (or ./test.sh frontend)"; fi
    if [ "$ci" -eq 1 ] || [ "$ONLY" = lint ]; then run_step lint run_lint
    else skip_step lint "pass ci (or ./test.sh lint)"; fi
}

suite
[ "$TOTAL" -gt 0 ] || { echo "No step named '$ONLY' (see ./test.sh --list)"; exit 2; }
if [ "$LIST" -eq 1 ]; then PHASE=list; suite; exit 0; fi

LOG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/$PROJECT-test.XXXXXX")"
KEEP_LOGS=0   # a failed step sets this: its full log is worth reading
trap '[ "$KEEP_LOGS" -eq 1 ] || rm -rf "$LOG_DIR"' EXIT
T0=$SECONDS
preamble
PHASE=run; suite
summary
