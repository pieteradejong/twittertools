"""Tests for src/topics.py: clustering, distinctive words, naming, storage and
the private report. Synthetic tweets and a stub embedder; no Ollama."""

import json
import stat
import urllib.error

import numpy as np
import pytest

from src import archive_db as adb
from src import embeddings as emb
from src import topics
from tests.embed_stub import StubEmbedder
from tests.test_archive_db import make_dir

# Three clear themes, four tweets each. IDs are synthetic Snowflakes in
# 2024-2025, so years are derivable.
THEMES = {
    "car": [
        "automobile engine trouble again",
        "driving the vehicle to the coast",
        "new car engine sounds great",
        "vehicle driving lessons booked",
    ],
    "cat": [
        "kitten asleep on the keyboard",
        "the cat will purr all night",
        "feline nap schedule",
        "kitten and cat purr together",
    ],
    "bread": [
        "sourdough baking starter is alive",
        "oven too hot for the bread",
        "flour everywhere after baking",
        "sourdough bread from the oven",
    ],
}


def _ids(n, start=1873338172830646272):
    return [str(start + i * 10**17 // 2) for i in range(n)]


@pytest.fixture
def dbs(tmp_path):
    archives = tmp_path / "archives"
    archives.mkdir()
    texts = [t for group in THEMES.values() for t in group]
    likes = list(zip(_ids(len(texts)), texts))
    make_dir(archives, "s1", generated_at="2026-01-01T00:00:00Z", likes=likes)
    db = tmp_path / "archive.db"
    adb.build(
        db, archives, snapshots_dir=tmp_path / "none", bookmarks_dir=tmp_path / "none"
    )
    return adb.connect(db), emb.open_cache(tmp_path / "search.sqlite")


def blobs():
    rng = np.random.default_rng(0)
    centres = np.eye(3)
    x = np.vstack([c + 0.05 * rng.standard_normal((10, 3)) for c in centres])
    return emb.normalize(x)


def test_kmeans_separates_blobs():
    labels, centres = topics.kmeans(blobs(), 3)
    groups = [set(labels[i * 10 : (i + 1) * 10].tolist()) for i in range(3)]
    assert all(len(g) == 1 for g in groups)
    assert len(set.union(*groups)) == 3
    assert np.allclose(np.linalg.norm(centres, axis=1), 1)


def test_kmeans_is_deterministic():
    a, _ = topics.kmeans(blobs(), 3)
    b, _ = topics.kmeans(blobs(), 3)
    assert np.array_equal(a, b)


def test_choose_k_prefers_the_true_k():
    k, labels, _, scores = topics.choose_k(blobs(), (2, 3, 5, 8))
    assert k == 3
    assert [kk for kk, _ in scores] == [2, 3, 5, 8]


def test_silhouette_samples_large_inputs(monkeypatch):
    monkeypatch.setattr(topics, "SILHOUETTE_SAMPLE", 12)
    k, *_ = topics.choose_k(blobs(), (2, 3))
    assert k == 3


def test_tokens_drop_mentions_numbers_and_stop_words():
    assert topics.tokens("@someone The 2024 Sourdough's crumb, really!") == [
        "sourdough's",
        "crumb",
    ]


def test_distinctive_terms_pick_each_clusters_own_words():
    texts = ["sourdough oven", "sourdough flour", "kitten purr", "kitten nap"]
    terms = topics.distinctive_terms(texts, np.array([0, 0, 1, 1]))
    assert terms[0][0] == "sourdough"
    assert terms[1][0] == "kitten"


@pytest.mark.parametrize(
    "raw, label",
    [
        ('{"label": "Sourdough baking"}', "Sourdough baking"),
        ('{"label": "  Cats\\n at night. "}', "Cats at night"),
        ('{"label": ""}', None),
        ('{"name": "x"}', None),
        ("not json", None),
        ('["label"]', None),
        ('Sure! ```json\n{"label": "Cats"}\n```', "Cats"),
        ('<think>{"label": "wrong"}</think>{"label": "Bread"}', "Bread"),
        ('{"label": "' + "x" * 100 + '"}', "x" * 60),
    ],
)
def test_clean_label(raw, label):
    assert topics.clean_label(raw) == label


def test_name_topics_falls_back_to_words_when_llm_is_down():
    def down(prompt):
        raise urllib.error.URLError("refused")

    terms = {0: ["sourdough", "oven"], 1: ["kitten"]}
    labels, used = topics.name_topics(terms, {0: [], 1: []}, down)
    assert labels == {0: "sourdough, oven", 1: "kitten"} and not used


def test_label_prompt_holds_terms_and_examples():
    p = topics.label_prompt(["oven"], ["a loaf"])
    assert "oven" in p and "- a loaf" in p and '{"label"' in p


def test_build_list_and_latest(dbs):
    conn, cache = dbs
    prompts = []

    def namer(prompt):
        prompts.append(prompt)
        return json.dumps({"label": f"Topic {len(prompts)}"})

    run, k, scores = topics.build(
        conn, cache, StubEmbedder(), namer=namer, label_model="llm", k=3
    )
    assert (run, k, scores) == (1, 3, [])
    labels, members = topics.latest(cache)
    assert sorted(labels.values()) == ["Topic 1", "Topic 2", "Topic 3"]
    # Each theme is one topic.
    for group in THEMES.values():
        tids = [
            t
            for t, txt in conn.execute("SELECT tweet_id, full_text FROM tweets")
            if txt in group
        ]
        assert len({members[t] for t in tids}) == 1
    row = topics.latest_run(cache)
    assert (row["n_items"], row["k"], row["label_model"]) == (12, 3, "llm")
    # Clustering vectors are cached under the clustering prefix, apart from search's.
    texts = [emb.CLUSTERING + t for group in THEMES.values() for t in group]
    assert len(emb.cached(cache, emb.DEFAULT_MODEL, texts)) == 12


def test_build_without_llm_records_no_label_model(dbs):
    conn, cache = dbs
    topics.build(conn, cache, StubEmbedder(), namer=None, label_model="llm", k=3)
    assert topics.latest_run(cache)["label_model"] is None


def test_build_chooses_k_by_silhouette(dbs, monkeypatch):
    monkeypatch.setattr(topics, "K_CANDIDATES", (2, 3, 4))
    conn, cache = dbs
    _, k, scores = topics.build(conn, cache, StubEmbedder())
    assert k == 3 and [kk for kk, _ in scores] == [2, 3, 4]


def test_build_needs_tweets(tmp_path):
    conn = adb.connect(tmp_path / "archive.db")
    with pytest.raises(ValueError):
        topics.build(conn, emb.open_cache(tmp_path / "c"), StubEmbedder())


def test_latest_is_empty_before_any_run(tmp_path):
    assert topics.latest(emb.open_cache(tmp_path / "c")) == ({}, {})


def test_report_is_private_markdown_with_mermaid(dbs, tmp_path):
    conn, cache = dbs
    topics.build(conn, cache, StubEmbedder(), k=3)
    out = tmp_path / "private-reports"
    path = topics.report(conn, cache, out)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    text = path.read_text()
    assert "```mermaid\npie showData" in text
    assert "| Topic |" in text and "sourdough" in text
    # Rewriting an existing report keeps it private.
    path.chmod(0o644)
    topics.report(conn, cache, out)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_report_needs_a_run(dbs, tmp_path):
    conn, cache = dbs
    with pytest.raises(ValueError):
        topics.report(conn, cache, tmp_path)


def test_cli_list_without_run_fails(dbs, tmp_path, capsys):
    conn, _ = dbs
    rc = topics.main(
        ["--db", str(tmp_path / "archive.db"), "--cache", str(tmp_path / "c2"), "list"]
    )
    assert rc == 1
    assert "no topic run" in capsys.readouterr().err
