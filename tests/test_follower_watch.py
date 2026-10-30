"""Tests for src/follower_watch.py and the API-snapshot side of src/archive_db.py.

Offline: a fake FollowerAPI stands in for X, and every file goes to tmp_path.
All IDs and handles are synthetic; this repo is public.
"""

import json
import sqlite3
import stat
from datetime import datetime, timezone

import pytest

from src import archive_db as adb
from src import follower_watch as fw
from tests.test_archive_db import make_dir

ME = "1000"
NOW = datetime(2026, 10, 26, 9, 0, 0, 123000, tzinfo=timezone.utc)


def acct(i, prefix="user"):
    return {"id": str(i), "username": f"{prefix}{i}", "name": f"Name {i}"}


class FakeAPI:
    """Serves `pages[relation]` one page per call; `fail[relation]` raises on
    that page index. Records every max_results asked for."""

    def __init__(self, pages=None, fail=None, me_error=None):
        self.pages = pages or {"follower": [[]], "following": [[]]}
        self.fail = fail or {}
        self.me_error = me_error
        self.calls = []

    def me(self):
        if self.me_error:
            raise self.me_error
        return {"id": ME, "username": "me"}

    def page(self, relation, user_id, token, max_results):
        assert user_id == ME
        i = int(token or 0)
        self.calls.append((relation, i, max_results))
        if self.fail.get(relation) == i:
            raise RuntimeError("429 Too Many Requests")
        users = self.pages[relation][i][:max_results]
        nxt = str(i + 1) if i + 1 < len(self.pages[relation]) else None
        return users, nxt


@pytest.fixture
def snaps(tmp_path, monkeypatch):
    d = tmp_path / "follower-snapshots"
    monkeypatch.setattr(adb, "SNAPSHOTS_DIR", d)
    return d


@pytest.fixture
def archives(tmp_path, monkeypatch):
    d = tmp_path / "archives"
    d.mkdir()
    monkeypatch.setattr(adb, "ARCHIVES_DIR", d)
    return d


@pytest.fixture
def db(tmp_path):
    return tmp_path / "archive.db"


def write_snapshot(
    snaps, generated_at, followers=(), following=(), complete=None, **extra
):
    """Write an API snapshot file directly (what pull() would have written)."""
    snaps.mkdir(parents=True, exist_ok=True)
    data = {
        "format": adb.API_SNAPSHOT_FORMAT,
        "generated_at": generated_at,
        "account_id": ME,
        "complete": complete or {"follower": True, "following": True},
        "follower": [a if isinstance(a, dict) else acct(a) for a in followers],
        "following": [a if isinstance(a, dict) else acct(a) for a in following],
        "errors": [],
    }
    data.update(extra)
    path = snaps / (generated_at.replace(":", "")[:17] + "Z.json")
    path.write_text(json.dumps(data))
    return path


def build_open(db, archives, snaps):
    adb.build(db, archives, snapshots_dir=snaps)
    return adb.connect(db)


def scalar(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


# --------------------------------------------------------------------------- #
# pull
# --------------------------------------------------------------------------- #
def test_iso_ms_matches_archive_shape():
    assert fw.iso_ms(NOW) == "2026-10-26T09:00:00.123Z"
    # Sorts correctly next to an archive generationDate.
    assert "2026-07-22T16:00:00.623Z" < fw.iso_ms(NOW)


def test_pull_merges_pages_and_writes_json(snaps):
    api = FakeAPI(
        {"follower": [[acct(1), acct(2)], [acct(3)]], "following": [[acct(9)]]}
    )
    path, data = fw.pull(api, snaps, now=NOW)
    assert path.parent == snaps and path.name == "2026-10-26T090000Z.json"
    on_disk = json.loads(path.read_text())
    assert on_disk == data
    assert [a["id"] for a in data["follower"]] == ["1", "2", "3"]
    assert data["following"] == [acct(9)]
    assert data["complete"] == {"follower": True, "following": True}
    assert data["format"] == adb.API_SNAPSHOT_FORMAT and data["account_id"] == ME
    assert fw.is_complete(data) and data["errors"] == []


def test_pull_dedupes_ids_across_pages(snaps):
    api = FakeAPI({"follower": [[acct(1)], [acct(1), acct(2)]], "following": [[]]})
    _, data = fw.pull(api, snaps, now=NOW)
    assert [a["id"] for a in data["follower"]] == ["1", "2"]


def test_pull_error_marks_relation_incomplete_but_keeps_file(snaps):
    api = FakeAPI(
        {"follower": [[acct(1)], [acct(2)]], "following": [[acct(9)]]},
        fail={"follower": 1},
    )
    path, data = fw.pull(api, snaps, now=NOW)
    assert path.is_file()
    assert data["complete"] == {"follower": False, "following": True}
    assert [a["id"] for a in data["follower"]] == ["1"]
    assert "follower: RuntimeError: 429" in data["errors"][0]
    assert not fw.is_complete(data)


def test_pull_cap_stops_and_never_asks_past_budget(snaps):
    api = FakeAPI(
        {
            "follower": [[acct(i) for i in range(1, 4)], [acct(4)]],
            "following": [[acct(9)]],
        }
    )
    _, data = fw.pull(api, snaps, max_accounts=3, now=NOW)
    assert len(data["follower"]) == 3
    assert data["complete"] == {"follower": False, "following": False}
    assert all(m <= 3 for _, _, m in api.calls)
    assert any("3-account cap" in e for e in data["errors"])
    # Budget spent on followers: following is never requested.
    assert not [c for c in api.calls if c[0] == "following"]


def test_pull_me_failure_writes_nothing(snaps):
    with pytest.raises(RuntimeError):
        fw.pull(FakeAPI(me_error=RuntimeError("401 Unauthorized")), snaps, now=NOW)
    assert not snaps.exists() or not list(snaps.iterdir())


def test_pull_file_permissions_and_no_temp_left(snaps):
    path, _ = fw.pull(FakeAPI(), snaps, now=NOW)
    assert stat.S_IMODE(snaps.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in snaps.iterdir()] == [path.name]


# --------------------------------------------------------------------------- #
# ingest into archive.db
# --------------------------------------------------------------------------- #
def test_api_snapshot_fills_accounts_and_coverage(db, archives, snaps):
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1, 2], following=[3])
    conn = build_open(db, archives, snaps)
    row = conn.execute("SELECT * FROM snapshots").fetchone()
    assert (row["source_kind"], row["is_partial"], row["account_id"]) == (
        "api_json",
        0,
        ME,
    )
    assert {r[0] for r in conn.execute("SELECT relation FROM snapshot_coverage")} == {
        "follower",
        "following",
    }
    assert (
        scalar(conn, "SELECT COUNT(*) FROM snapshot_accounts WHERE relation='follower'")
        == 2
    )
    assert conn.execute(
        "SELECT username, name FROM accounts WHERE account_id='3'"
    ).fetchone()[:] == ("user3", "Name 3")


def test_partial_api_snapshot_covers_only_complete_relations(db, archives, snaps):
    write_snapshot(snaps, "2026-10-12T09:00:00.000Z", followers=[1], following=[3])
    write_snapshot(
        snaps,
        "2026-10-19T09:00:00.000Z",
        followers=[1, 2],
        following=[],
        complete={"follower": True, "following": False},
    )
    conn = build_open(db, archives, snaps)
    assert (
        scalar(conn, "SELECT is_partial FROM snapshots ORDER BY generated_at DESC") == 1
    )
    changes = conn.execute(
        "SELECT relation, account_id, change FROM account_changes"
    ).fetchall()
    # Follower change counted; the cut-short following list is NOT a mass unfollow.
    assert [tuple(r) for r in changes] == [("follower", "2", "added")]


def test_reingest_is_noop(db, archives, snaps):
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1])
    adb.build(db, archives, snapshots_dir=snaps)
    results = adb.build(db, archives, snapshots_dir=snaps)
    assert results == [("2026-10-19T090000Z.json", "skipped (already ingested)")]
    assert scalar(adb.connect(db), "SELECT COUNT(*) FROM snapshots") == 1


@pytest.mark.parametrize("newest_first", [False, True])
def test_newest_handle_wins(db, archives, snaps, newest_first):
    old = (
        "2026-10-12T09:00:00.000Z",
        {"id": "1", "username": "oldhandle", "name": "Old"},
    )
    new = (
        "2026-10-19T09:00:00.000Z",
        {"id": "1", "username": "newhandle", "name": "New"},
    )
    for ts, a in [new, old] if newest_first else [old, new]:
        write_snapshot(snaps, ts, followers=[a])
        adb.build(db, archives, snapshots_dir=snaps)
    conn = adb.connect(db)
    assert (
        scalar(conn, "SELECT username FROM accounts WHERE account_id='1'")
        == "newhandle"
    )


def test_api_snapshot_after_archive_leaves_blocks_mutes_and_likes_alone(
    db, archives, snaps
):
    T1 = "1873338172830646272"
    make_dir(
        archives,
        "a",
        generated_at="2026-07-22T16:00:00.623Z",
        followers=["1", "2"],
        following=["3"],
        blocks=["7"],
        mutes=["8"],
        likes=[(T1, "hello")],
    )
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[2, 4], following=[3])
    conn = build_open(db, archives, snaps)
    rel = {
        (r["relation"], r["account_id"], r["change"])
        for r in conn.execute("SELECT * FROM account_changes")
    }
    assert rel == {("follower", "4", "added"), ("follower", "1", "removed")}
    assert (
        scalar(conn, "SELECT still_saved FROM saved_tweets WHERE tweet_id=?", T1) == 1
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(format="something-else/9"),
        lambda d: d.pop("generated_at"),
        lambda d: d.update(complete=True),
        lambda d: d.update(follower=[{"username": "no-id"}]),
        lambda d: d.update(following="nope"),
    ],
)
def test_invalid_snapshot_raises_and_writes_nothing(db, archives, snaps, mutate):
    path = write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1])
    data = json.loads(path.read_text())
    mutate(data)
    path.write_text(json.dumps(data))
    with pytest.raises(adb.ArchiveError):
        adb.build(db, archives, snapshots_dir=snaps)
    assert scalar(adb.connect(db), "SELECT COUNT(*) FROM snapshots") == 0


def test_unreadable_snapshot_raises(db, archives, snaps):
    snaps.mkdir()
    (snaps / "broken.json").write_text("{not json")
    with pytest.raises(adb.ArchiveError, match="unreadable"):
        adb.build(db, archives, snapshots_dir=snaps)


def test_rebuild_from_archives_and_json_reproduces_changes(db, archives, snaps):
    make_dir(
        archives,
        "a",
        generated_at="2026-07-22T16:00:00.623Z",
        followers=["1", "2"],
        following=["3"],
    )
    write_snapshot(snaps, "2026-10-12T09:00:00.000Z", followers=[2, 4], following=[3])
    write_snapshot(
        snaps, "2026-10-19T09:00:00.000Z", followers=[4, 5], following=[3, 6]
    )
    q = "SELECT * FROM account_changes ORDER BY until, relation, account_id"
    before = [tuple(r) for r in build_open(db, archives, snaps).execute(q)]
    adb.build(db, archives, rebuild=True, snapshots_dir=snaps)
    after = [tuple(r) for r in adb.connect(db).execute(q)]
    # follower +4 -1, then follower +5 -2 and following +6
    assert before == after and len(before) == 5


def test_old_schema_is_rebuilt_by_build_and_refused_by_connect(db, archives, snaps):
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1])
    adb.build(db, archives, snapshots_dir=snaps)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(adb.SchemaVersionError, match="schema 1"):
        adb.connect(db)
    results = adb.build(db, archives, snapshots_dir=snaps)
    assert results[0] == ("archive.db", "rebuilt (older schema)")
    assert scalar(adb.connect(db), "SELECT COUNT(*) FROM snapshots") == 1


def test_archive_db_cli_reports_old_schema(db, archives, snaps, capsys):
    adb.build(db, archives, snapshots_dir=snaps)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    assert adb.main(["--db", str(db), "stats"]) == 1
    assert "run `python -m src.archive_db build`" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
@pytest.fixture
def two_weeks(db, archives, snaps):
    write_snapshot(
        snaps, "2026-10-12T09:00:00.000Z", followers=[1, 2, 3], following=[10, 11]
    )
    write_snapshot(
        snaps, "2026-10-19T09:00:00.000Z", followers=[2, 3, 4, 5], following=[11, 12]
    )
    return build_open(db, archives, snaps)


def test_report_four_sections_with_handles(two_weeks):
    text = fw.report(two_weeks)
    assert (
        "Followers: 4 (+2 / -1)  2026-10-12 -> 2026-10-19  [api_json -> api_json]"
        in text
    )
    assert "Following: 2 (+1 / -1)" in text
    sections = text.split("\n\n")

    def body(title):
        return next(s for s in sections if s.startswith(title))

    assert "@user4  Name 4  https://x.com/user4" in body("New followers (2)")
    assert "@user5" in body("New followers (2)")
    assert "@user1" in body("Lost followers")
    assert "@user12" in body("You followed (1)")
    assert "@user10" in body("You unfollowed (1)")


def test_report_unknown_handle_falls_back_to_id(db, archives, snaps):
    make_dir(
        archives,
        "a",
        generated_at="2026-07-22T16:00:00.623Z",
        followers=["1", "2"],
        following=[],
    )
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[2], following=[])
    text = fw.report(build_open(db, archives, snaps))
    # Account 1 left before any API snapshot saw it: no handle anywhere.
    assert "id 1  (handle unknown)  https://x.com/i/user/1" in text
    assert "[archive_dir -> api_json]" in text


def test_report_none_when_nothing_changed(db, archives, snaps):
    for ts in ("2026-10-12T09:00:00.000Z", "2026-10-19T09:00:00.000Z"):
        write_snapshot(snaps, ts, followers=[1], following=[2])
    text = fw.report(build_open(db, archives, snaps))
    assert text.count("  none") == 4 and "(+0 / -0)" in text


def test_report_needs_two_snapshots(db, archives, snaps):
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1])
    assert fw.report(build_open(db, archives, snaps)).startswith(
        "Not enough snapshots yet"
    )


def test_report_since_compares_with_older_snapshot(db, archives, snaps):
    write_snapshot(snaps, "2026-10-05T09:00:00.000Z", followers=[1], following=[])
    write_snapshot(snaps, "2026-10-12T09:00:00.000Z", followers=[1, 2], following=[])
    write_snapshot(snaps, "2026-10-19T09:00:00.000Z", followers=[1, 2, 3], following=[])
    conn = build_open(db, archives, snaps)
    assert "Followers: 3 (+1 / -0)  2026-10-12" in fw.report(conn)
    assert "Followers: 3 (+2 / -0)  2026-10-05" in fw.report(conn, since="2026-10-05")
    assert "Followers: 3 (+2 / -0)  2026-10-05" in fw.report(conn, since="2026-10-08")
    assert fw.report(conn, since="2026-01-01").startswith(
        "Not enough snapshots on or before"
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
class NoCreds:
    def __init__(self):
        raise fw.NoCredentials("set them in .env")


def test_cli_pull_without_credentials_exits_3(db, snaps, capsys):
    assert fw.main(["--db", str(db), "pull"], api_factory=NoCreds) == fw.EXIT_NO_CREDS
    assert "no X API credentials" in capsys.readouterr().err
    assert not snaps.exists()


def test_cli_weekly_pulls_builds_and_reports(db, archives, snaps, capsys, monkeypatch):
    write_snapshot(snaps, "2020-01-01T00:00:00.000Z", followers=[1], following=[])
    api = FakeAPI({"follower": [[acct(1), acct(2)]], "following": [[]]})
    assert fw.main(["--db", str(db), "weekly"], api_factory=lambda: api) == fw.EXIT_OK
    out = capsys.readouterr().out
    assert "2 followers, 0 following (~$0.00 at owned-read pricing)" in out
    assert "New followers (1)" in out and "@user2" in out


def test_cli_weekly_partial_exits_4_but_still_reports(db, archives, snaps, capsys):
    write_snapshot(snaps, "2020-01-01T00:00:00.000Z", followers=[1], following=[5])
    api = FakeAPI(
        {"follower": [[acct(1)], [acct(2)]], "following": [[acct(5)]]},
        fail={"follower": 1},
    )
    assert (
        fw.main(["--db", str(db), "weekly"], api_factory=lambda: api) == fw.EXIT_PARTIAL
    )
    cap = capsys.readouterr()
    assert "incomplete" in cap.err and "429" in cap.err
    # Followers incomplete -> no follower section; following still reported.
    assert "Following: 1 (+0 / -0)" in cap.out and "New followers" not in cap.out


def test_cli_weekly_api_failure_exits_1(db, archives, snaps, capsys):
    api = FakeAPI(me_error=RuntimeError("503"))
    assert (
        fw.main(["--db", str(db), "weekly"], api_factory=lambda: api) == fw.EXIT_ERROR
    )
    assert "pull failed before anything was written" in capsys.readouterr().err


def test_cli_report_and_usage_errors(two_weeks, db, capsys):
    assert fw.main(["--db", str(db), "report"]) == fw.EXIT_OK
    assert "New followers (2)" in capsys.readouterr().out
    assert fw.main(["--db", str(db), "report", "--since", "last week"]) == fw.EXIT_USAGE
    assert fw.main(["--db", str(db), "frobnicate"]) == fw.EXIT_USAGE
    assert fw.main(["--help"]) == fw.EXIT_OK


def test_tweepy_api_refuses_missing_credentials(monkeypatch):
    from src import settings  # noqa: PLC0415

    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: settings.Settings(
            _env_file=None,
            TWITTER_API_KEY="",
            TWITTER_API_SECRET="",
            TWITTER_ACCESS_TOKEN="",
            TWITTER_ACCESS_TOKEN_SECRET="",
        ),
    )
    with pytest.raises(fw.NoCredentials):
        fw.TweepyAPI()
