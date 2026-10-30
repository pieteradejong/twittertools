#!/usr/bin/env bash
# weekly_followers.sh — the weekly X follower review: pull a followers/following
# snapshot from the X API, ingest it into data/archive.db, print who followed
# and unfollowed since the last snapshot, and mail that report.
#
# Usage:  scripts/weekly_followers.sh [--no-mail]
#         scripts/weekly_followers.sh -h | --help
#
# Run by launchd every Monday 09:00 (dotfiles: macos/com.pieterdejong.twitterfollowers.plist).
# Each run is appended to logs/follower_watch.log (gitignored).
#
# Env:  FOLLOWER_WATCH_PYTHON  interpreter (default: venv/bin/python in this repo)
#       MAIL_REPORT_BIN        sender (default: mail-report on PATH, else
#                              ~/dev/dotfiles/bin/mail-report)
#       FOLLOWER_WATCH_LOG     log file (default: logs/follower_watch.log)
#
# Exit: whatever `python -m src.follower_watch weekly` returned — 0 ok, 1 API or
#       snapshot error, 3 no credentials, 4 snapshot cut short. A report that
#       could not be mailed is a warning, never a failure.

set -u

usage() { sed -n '2,/^$/s/^# \{0,1\}//p' "$0"; }

MAIL=1
for arg in "$@"; do
  case "$arg" in
    --no-mail) MAIL=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "usage: weekly_followers.sh [--no-mail]" >&2; exit 2 ;;
  esac
done

ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
cd "$ROOT" || exit 1

PY="${FOLLOWER_WATCH_PYTHON:-$ROOT/venv/bin/python}"
LOG="${FOLLOWER_WATCH_LOG:-$ROOT/logs/follower_watch.log}"
if [ -z "${MAIL_REPORT_BIN:-}" ]; then
  MAIL_REPORT_BIN=$(command -v mail-report 2>/dev/null || echo "$HOME/dev/dotfiles/bin/mail-report")
fi

if [ ! -x "$PY" ]; then
  echo "error: $PY not found. Run ./init.sh first." >&2
  exit 1
fi

mkdir -p "$(dirname "$LOG")"

out=$("$PY" -m src.follower_watch weekly 2>&1)
rc=$?

today=$(date +%Y-%m-%d)
case $rc in
  0) subject="X followers: week of $today" ;;
  4) subject="X followers: week of $today (incomplete snapshot)" ;;
  3) subject="X followers: no API credentials ($today)" ;;
  *) subject="X followers: FAILED, exit $rc ($today)" ;;
esac

{
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') exit $rc"
  printf '%s\n' "$out"
} >> "$LOG"
printf '%s\n' "$out"

if [ "$MAIL" -eq 1 ]; then
  if [ -x "$MAIL_REPORT_BIN" ]; then
    printf '%s\n' "$out" | "$MAIL_REPORT_BIN" --subject "$subject"
    mrc=$?
    if [ $mrc -ne 0 ]; then
      echo "WARN: report not mailed (mail-report exit $mrc); see mail-report --help" | tee -a "$LOG" >&2
    fi
  else
    echo "WARN: report not mailed: $MAIL_REPORT_BIN not found" | tee -a "$LOG" >&2
  fi
fi

exit $rc
