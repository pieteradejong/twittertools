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
#
# Anything after the command is passed through to pytest, e.g.
#   ./test.sh -k glob -x
#   ./test.sh all -q
set -euo pipefail

cd "$(dirname "$0")"

VENV="venv"
PY="$VENV/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "error: $PY not found. Run ./init.sh first." >&2
  exit 1
fi

if ! "$PY" -c "import pytest" 2>/dev/null; then
  echo "error: pytest not installed in $VENV. Run: $VENV/bin/pip install -r requirements-dev.txt" >&2
  exit 1
fi

CMD="${1:-unit}"
[[ $# -gt 0 ]] && shift || true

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

case "$CMD" in
  unit)     run_unit "$@" ;;
  archives) "$PY" -m pytest tests/test_archive_layout.py -p no:warnings "$@" ;;
  db)       "$PY" -m pytest tests/test_archive_db.py -p no:warnings "$@" ;;
  consolidate) "$PY" -m pytest tests/test_consolidate_archives.py -p no:warnings "$@" ;;
  followers) run_followers "$@" ;;
  search)   "$PY" -m pytest tests/test_embeddings.py tests/test_search.py tests/test_topics.py \
              tests/test_capture_bookmarks.py -p no:warnings "$@" ;;
  integration) run_integration "$@" ;;
  frontend) run_frontend ;;
  legacy)   run_legacy "$@" ;;
  lint)     run_lint ;;
  all)      run_unit "$@"; echo; run_legacy "$@"; echo; run_frontend ;;
  ci)       run_unit "$@"; echo; run_lint ;;
  -*)       run_unit "$CMD" "$@" ;;
  *)        echo "unknown command: $CMD" >&2; sed -n '2,/^set -euo/p' "$0" | sed '$d' >&2; exit 2 ;;
esac
