"""Tests for src/search.py: RRF, hybrid ranking, filters and fallbacks.

Synthetic exports and captures only (no real tweets); embeddings come from
tests/embed_stub.py, so no Ollama is needed.
"""

import urllib.error

import pytest

from src import archive_db as adb
from src import embeddings as emb
from src import search as srch
from tests.embed_stub import StubEmbedder
from tests.test_archive_db import T1, T2, T3, make_capture, make_dir

T4 = "1995462883537846273"


@pytest.fixture
def dbs(tmp_path):
    archives = tmp_path / "archives"
    archives.mkdir()
    make_dir(
        archives,
        "s1",
        generated_at="2025-01-01T00:00:00Z",
        likes=[
            (T1, "My automobile needs a new engine https://t.co/abc"),
            (T2, "Sourdough baking in a cold oven"),
            (T3, "A kitten that will not stop to purr"),
        ],
    )
    make_capture(
        tmp_path / "captures",
        "2025-02-01T00:00:00Z",
        [(T4, "Why sqlite beats postgres for a small index", "dbfan")],
    )
    db = tmp_path / "archive.db"
    adb.build(
        db,
        archives,
        snapshots_dir=tmp_path / "none",
        bookmarks_dir=tmp_path / "captures",
    )
    conn = adb.connect(db)
    cache = emb.open_cache(tmp_path / "search.sqlite")
    return conn, cache


@pytest.fixture
def embedded(dbs):
    conn, cache = dbs
    srch.embed_items(conn, cache, StubEmbedder())
    return conn, cache


def ids(hits):
    return [h.item.tweet_id for h in hits]


def test_rrf_rewards_agreement():
    scores = srch.rrf(["a", "b", "c"], ["b", "c", "a"])
    assert max(scores, key=scores.get) == "b"
    assert srch.rrf(["a"], [])["a"] == pytest.approx(1 / 61)


def test_fts_query_is_safe_free_text_without_stop_words():
    assert srch.fts_query('a car "AND" (oven) NEAR') == '"car" "oven" "NEAR"'
    assert srch.fts_query("!! the") == ""


def test_identical_texts_share_a_vector(dbs):
    conn, cache = dbs
    srch.embed_items(conn, cache, StubEmbedder())
    items = srch.load_items(conn)
    twin = srch.Item(**{**items[0].__dict__, "tweet_id": "1"})
    vecs = srch.load_vectors(cache, [items[0], twin], emb.DEFAULT_MODEL)
    assert set(vecs) == {items[0].tweet_id, "1"}


def test_semantic_finds_synonyms(embedded):
    """No tweet contains 'car'; the one about an automobile ranks first."""
    conn, cache = embedded
    hits, note = srch.search(conn, cache, "car", embed=StubEmbedder())
    assert note == "semantic + keyword"
    assert ids(hits)[0] == T1


def test_keyword_match_still_counts(embedded):
    conn, cache = embedded
    hits, _ = srch.search(conn, cache, "sourdough", embed=StubEmbedder())
    assert ids(hits)[0] == T2
    assert "[" in hits[0].snippet  # FTS5 snippet marks the match


def test_kind_and_since_filters(embedded):
    conn, cache = embedded
    hits, _ = srch.search(
        conn, cache, "query", embed=StubEmbedder(), kinds=["bookmark"]
    )
    assert ids(hits) == [T4]
    assert hits[0].item.author == "dbfan"
    hits, _ = srch.search(conn, cache, "kitten", embed=StubEmbedder(), since="2099")
    assert hits == []


def test_topic_filter_and_labels(embedded):
    conn, cache = embedded
    members = {T1: 0, T2: 1, T3: 1, T4: 0}
    labels = {0: "Machines", 1: "Home"}
    hits, _ = srch.search(
        conn,
        cache,
        "kitten",
        embed=StubEmbedder(),
        topic_members=members,
        topic=1,
        topic_labels=labels,
    )
    assert set(ids(hits)) == {T2, T3}
    assert ids(hits)[0] == T3
    assert hits[0].topic == "Home"


def test_falls_back_to_keywords_when_ollama_is_down(embedded):
    conn, cache = embedded

    def down(texts):
        raise urllib.error.URLError("connection refused")

    hits, note = srch.search(conn, cache, "kitten", embed=down)
    assert ids(hits) == [T3]
    assert "Ollama not reachable" in note


def test_falls_back_to_keywords_before_embedding(dbs):
    conn, cache = dbs
    hits, note = srch.search(conn, cache, "kitten", embed=StubEmbedder())
    assert ids(hits) == [T3]
    assert "no embeddings yet" in note


def test_keyword_mode_takes_fts_syntax_and_survives_bad_syntax(embedded):
    conn, cache = embedded
    hits, note = srch.search(conn, cache, "kit*", embed=None, keyword_only=True)
    assert ids(hits) == [T3] and note == "keyword (FTS5)"
    hits, _ = srch.search(conn, cache, 'kitten "', embed=None, keyword_only=True)
    assert ids(hits) == [T3]


def test_embed_items_is_incremental(dbs):
    conn, cache = dbs
    assert srch.embed_items(conn, cache, StubEmbedder()) == (4, 0)
    stub = StubEmbedder()
    assert srch.embed_items(conn, cache, stub) == (4, 4)
    assert stub.calls == []


def test_resolve_topic():
    labels = {0: "Rust async runtimes", 1: "Sourdough baking", 2: "Rust tooling"}
    assert srch.resolve_topic("1", labels) == 1
    assert srch.resolve_topic("9", labels) is None
    assert srch.resolve_topic("sourdough", labels) == 1
    assert srch.resolve_topic("rust", labels) is None  # ambiguous


def test_format_hit(embedded):
    conn, cache = embedded
    [hit] = srch.search(conn, cache, "sqlite", embed=None, keyword_only=True)[0]
    out = srch.format_hit(hit)
    assert "bookmark" in out and "@dbfan" in out
    assert f"https://x.com/i/status/{T4}" in out
