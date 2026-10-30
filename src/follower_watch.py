"""
Weekly review of who followed and unfollowed you, from X API snapshots.

X allows one archive export per 30 days, so a weekly review needs the API.
`pull` reads your own followers and following (owned reads: $0.001 per account
returned, ~$1.30 a week at ~1,300 accounts) and writes one JSON file per run to
`data/follower-snapshots/`. Those files are the source of truth: `archive.db`
ingests them next to the archive exports and can always be rebuilt from both.

Usage:
    python -m src.follower_watch pull                  # fetch a snapshot (costs API credits)
    python -m src.follower_watch report [--since DATE] # newest snapshot vs the previous one
    python -m src.follower_watch weekly                # pull + build archive.db + report

`report --since 2026-07-01` compares the newest snapshot with the last one on
or before that date instead of the one just before it.

Credentials: OAuth 1.0a user context, read through src/settings.py, so the
`.env` keys carry the TWITTERTOOLS_ prefix (TWITTERTOOLS_TWITTER_API_KEY,
..._API_SECRET, ..._ACCESS_TOKEN, ..._ACCESS_TOKEN_SECRET). Owned-read pricing
needs the token of the account that owns the app.

Exit codes: 0 ok · 1 API or snapshot error · 2 bad usage · 3 no credentials ·
4 snapshot cut short (written and reported, but left out of change detection).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Protocol, Tuple

from src import archive_db as adb

PRICE_PER_ACCOUNT_USD = (
    0.001  # owned reads, X Developer Console; check before relying on it
)
DEFAULT_MAX_ACCOUNTS = 3000

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NO_CREDS, EXIT_PARTIAL = 0, 1, 2, 3, 4

SECTIONS = (
    ("follower", "added", "New followers"),
    ("follower", "removed", "Lost followers (unfollowed, deactivated or suspended)"),
    ("following", "added", "You followed"),
    ("following", "removed", "You unfollowed"),
)


class NoCredentials(Exception):
    """The four OAuth 1.0a user-context values are not all set."""


# --------------------------------------------------------------------------- #
# API access
# --------------------------------------------------------------------------- #
class FollowerAPI(Protocol):
    def me(self) -> Dict[str, str]:
        """{'id': ..., 'username': ...} of the authenticated user."""

    def page(
        self, relation: str, user_id: str, token: Optional[str], max_results: int
    ) -> Tuple[List[Dict[str, str]], Optional[str]]:
        """One page of accounts ({'id', 'username', 'name'}) and the next token."""


class TweepyAPI:
    """FollowerAPI over tweepy, user context (needed for owned-read pricing)."""

    def __init__(self) -> None:
        import tweepy  # noqa: PLC0415  (heavy; only needed for real pulls)

        from src.settings import get_settings  # noqa: PLC0415

        s = get_settings()
        creds = (
            s.TWITTER_API_KEY,
            s.TWITTER_API_SECRET,
            s.TWITTER_ACCESS_TOKEN,
            s.TWITTER_ACCESS_TOKEN_SECRET,
        )
        if not all(creds):
            raise NoCredentials(
                "set TWITTERTOOLS_TWITTER_API_KEY, _API_SECRET, _ACCESS_TOKEN and "
                "_ACCESS_TOKEN_SECRET in .env (OAuth 1.0a user context)"
            )
        self._client = tweepy.Client(
            consumer_key=creds[0],
            consumer_secret=creds[1],
            access_token=creds[2],
            access_token_secret=creds[3],
        )

    def me(self) -> Dict[str, str]:
        r = self._client.get_me(user_auth=True)
        return {"id": str(r.data.id), "username": r.data.username}

    def page(self, relation, user_id, token, max_results):
        fn = (
            self._client.get_users_followers
            if relation == "follower"
            else self._client.get_users_following
        )
        r = fn(
            id=user_id,
            max_results=max(1, min(1000, max_results)),
            pagination_token=token,
            user_fields=["username", "name"],
            user_auth=True,
        )
        users = [
            {"id": str(u.id), "username": u.username, "name": u.name}
            for u in (r.data or [])
        ]
        return users, (r.meta or {}).get("next_token")


# --------------------------------------------------------------------------- #
# Pull
# --------------------------------------------------------------------------- #
def iso_ms(now: datetime) -> str:
    """Same shape as an archive's generationDate: 2026-07-22T16:00:00.623Z."""
    now = now.astimezone(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def pull(
    api: FollowerAPI,
    snapshots_dir: Optional[Path] = None,
    max_accounts: int = DEFAULT_MAX_ACCOUNTS,
    now: Optional[datetime] = None,
) -> Tuple[Path, dict]:
    """Fetch followers and following into one snapshot file. Returns its path
    and contents. A relation whose pagination did not finish (error, or the
    max_accounts cap) is marked incomplete. If `me()` fails nothing is written."""
    snapshots_dir = snapshots_dir or adb.SNAPSHOTS_DIR
    me = api.me()
    data: dict = {
        "format": adb.API_SNAPSHOT_FORMAT,
        "generated_at": iso_ms(now or datetime.now(timezone.utc)),
        "account_id": me["id"],
        "complete": {},
        "errors": [],
    }
    budget = max_accounts
    for relation in adb.API_RELATIONS:
        rows: Dict[str, Dict[str, str]] = {}
        token: Optional[str] = None
        complete = False
        while True:
            if budget <= 0:
                data["errors"].append(
                    f"{relation}: stopped at the {max_accounts}-account cap"
                )
                break
            try:
                users, token = api.page(relation, me["id"], token, min(1000, budget))
            except Exception as e:  # noqa: BLE001  (any API failure ends this relation)
                data["errors"].append(f"{relation}: {type(e).__name__}: {str(e)[:200]}")
                break
            budget -= len(users)
            for u in users:
                rows[str(u["id"])] = {
                    "id": str(u["id"]),
                    "username": u.get("username"),
                    "name": u.get("name"),
                }
            if not token:
                complete = True
                break
        data[relation] = list(rows.values())
        data["complete"][relation] = complete

    snapshots_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(snapshots_dir, 0o700)
    stamp = data["generated_at"].replace(":", "").split(".")[0] + "Z"
    path = snapshots_dir / f"{stamp}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)  # atomic: build never sees a half-written file
    return path, data


def is_complete(data: dict) -> bool:
    return all(data["complete"].get(r) is True for r in adb.API_RELATIONS)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def _covering(conn: sqlite3.Connection, relation: str) -> List[sqlite3.Row]:
    """Snapshots that hold `relation` completely, oldest first."""
    return conn.execute(
        """SELECT s.id, s.generated_at, s.source_kind FROM snapshots s
           JOIN snapshot_coverage c ON c.snapshot_id = s.id AND c.relation = ?
           ORDER BY s.generated_at""",
        (relation,),
    ).fetchall()


def pick_pair(
    conn: sqlite3.Connection, relation: str, since: Optional[str] = None
) -> Optional[Tuple[sqlite3.Row, sqlite3.Row]]:
    """(old, new): new = newest covering snapshot; old = the one before it, or
    with `since`, the newest covering snapshot on or before that date."""
    snaps = _covering(conn, relation)
    if len(snaps) < 2:
        return None
    new = snaps[-1]
    if since is None:
        return snaps[-2], new
    # Compare dates only: 'since' is YYYY-MM-DD, generated_at a full timestamp.
    older = [s for s in snaps[:-1] if s["generated_at"][:10] <= since]
    return (older[-1], new) if older else None


def diff(
    conn: sqlite3.Connection, relation: str, old_id: int, new_id: int
) -> Dict[str, List[sqlite3.Row]]:
    """Accounts added to / removed from `relation` between two snapshots, with
    the handle and name when any API snapshot has seen them."""
    q = """SELECT a.account_id, acc.username, acc.name
           FROM snapshot_accounts a
           LEFT JOIN accounts acc ON acc.account_id = a.account_id
           WHERE a.snapshot_id = ? AND a.relation = ?
             AND NOT EXISTS (SELECT 1 FROM snapshot_accounts b
                             WHERE b.snapshot_id = ? AND b.relation = a.relation
                               AND b.account_id = a.account_id)
           ORDER BY lower(coalesce(acc.username, '~')), a.account_id"""
    return {
        "added": conn.execute(q, (new_id, relation, old_id)).fetchall(),
        "removed": conn.execute(q, (old_id, relation, new_id)).fetchall(),
    }


def count(conn: sqlite3.Connection, snapshot_id: int, relation: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM snapshot_accounts WHERE snapshot_id = ? AND relation = ?",
        (snapshot_id, relation),
    ).fetchone()[0]


def fmt_account(row: sqlite3.Row) -> str:
    if row["username"]:
        name = f"  {row['name']}" if row["name"] else ""
        return f"  @{row['username']}{name}  https://x.com/{row['username']}"
    return f"  id {row['account_id']}  (handle unknown)  https://x.com/i/user/{row['account_id']}"


def report(conn: sqlite3.Connection, since: Optional[str] = None) -> str:
    """The weekly review as plain text (email body and CLI output)."""
    out: List[str] = []
    pairs = {r: pick_pair(conn, r, since) for r in adb.API_RELATIONS}
    if not any(pairs.values()):
        what = f"on or before {since} and after it" if since else "yet"
        return (
            f"Not enough snapshots {what}: a review needs two that hold followers "
            "or following completely. Run `python -m src.follower_watch pull` "
            "again next week.\n"
        )
    diffs = {}
    for relation, pair in pairs.items():
        if pair is None:
            continue
        old, new = pair
        diffs[relation] = d = diff(conn, relation, old["id"], new["id"])
        label = "Followers" if relation == "follower" else "Following"
        out.append(
            f"{label}: {count(conn, new['id'], relation)} "
            f"(+{len(d['added'])} / -{len(d['removed'])})  "
            f"{old['generated_at'][:10]} -> {new['generated_at'][:10]}"
            f"  [{old['source_kind']} -> {new['source_kind']}]"
        )
    for relation, change, title in SECTIONS:
        if relation not in diffs:
            continue
        rows = diffs[relation][change]
        out.append(f"\n{title} ({len(rows)})")
        if rows:
            out.extend(fmt_account(r) for r in rows)
        else:
            out.append("  none")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _max_accounts() -> int:
    try:
        from src.settings import get_settings  # noqa: PLC0415

        return int(
            getattr(get_settings(), "FOLLOWER_WATCH_MAX_ACCOUNTS", DEFAULT_MAX_ACCOUNTS)
        )
    except Exception:  # noqa: BLE001  (settings unreadable: use the default cap)
        return DEFAULT_MAX_ACCOUNTS


def _do_pull(api_factory) -> Tuple[int, Optional[dict]]:
    try:
        api = api_factory()
    except NoCredentials as e:
        print(f"error: no X API credentials: {e}", file=sys.stderr)
        return EXIT_NO_CREDS, None
    try:
        path, data = pull(api, max_accounts=_max_accounts())
    except Exception as e:  # noqa: BLE001
        print(
            f"error: pull failed before anything was written: {type(e).__name__}: {e}",
            file=sys.stderr,
        )
        return EXIT_ERROR, None
    n = sum(len(data[r]) for r in adb.API_RELATIONS)
    print(
        f"snapshot {path.name}: {len(data['follower'])} followers, "
        f"{len(data['following'])} following "
        f"(~${n * PRICE_PER_ACCOUNT_USD:.2f} at owned-read pricing)"
    )
    for err in data["errors"]:
        print(f"warning: {err}", file=sys.stderr)
    if not is_complete(data):
        print(
            "warning: snapshot is incomplete; it is kept but left out of change detection",
            file=sys.stderr,
        )
        return EXIT_PARTIAL, data
    return EXIT_OK, data


def main(argv: Optional[List[str]] = None, api_factory=TweepyAPI) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m src.follower_watch",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db", type=Path, default=adb.DB_PATH)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pull", help="fetch followers + following (costs API credits)")
    r = sub.add_parser("report", help="changes between the newest snapshots")
    r.add_argument(
        "--since",
        metavar="YYYY-MM-DD",
        help="compare with the last snapshot on or before this date",
    )
    sub.add_parser("weekly", help="pull, build archive.db, report")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return EXIT_USAGE if e.code else EXIT_OK

    if args.cmd == "report" and args.since:
        try:
            datetime.strptime(args.since, "%Y-%m-%d")
        except ValueError:
            print(
                f"error: --since wants YYYY-MM-DD, got {args.since!r}", file=sys.stderr
            )
            return EXIT_USAGE

    rc = EXIT_OK
    if args.cmd in ("pull", "weekly"):
        rc, _ = _do_pull(api_factory)
        if args.cmd == "pull" or rc in (EXIT_ERROR, EXIT_NO_CREDS):
            return rc
    if args.cmd == "weekly":
        try:
            adb.build(args.db, adb.ARCHIVES_DIR)
        except adb.ArchiveError as e:
            print(f"error: archive.db build failed: {e}", file=sys.stderr)
            return EXIT_ERROR
        print()

    try:
        conn = adb.connect(args.db)
    except adb.SchemaVersionError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    print(report(conn, getattr(args, "since", None)), end="")
    conn.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
