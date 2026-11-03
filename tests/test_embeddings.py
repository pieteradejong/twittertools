"""Tests for src/embeddings.py: text cleaning, the loopback guard, the cache."""

import urllib.error

import numpy as np
import pytest

from src import embeddings as emb
from tests.embed_stub import StubEmbedder


def test_item_text_drops_tco_links_and_collapses_space():
    assert emb.item_text("read  this\nhttps://t.co/AbC123 now") == "read this now"
    assert emb.item_text(None) == ""
    assert emb.item_text("https://t.co/x") == ""


@pytest.mark.parametrize(
    "text",
    [
        "This Post is from a suspended account. {learnmore}",
        "This Post is unavailable. {learnmore}",
        "You\u2019re unable to view this Post because this account owner limits who can view their Posts",
        "This Post from @someone has been withheld in all countries (copyright reasons)",
    ],
)
def test_x_placeholders_have_no_text(text):
    assert emb.item_text(text) == ""


def test_text_mentioning_a_placeholder_is_kept():
    assert emb.item_text("Odd: This Post is unavailable for me") != ""


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:11434", "http://localhost:11434/", "http://[::1]:11434"]
)
def test_loopback_urls_are_accepted(url):
    assert emb.OllamaClient(url).url == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.5:11434",
        "https://ollama.example.com",
        "http://127.0.0.1.example.com:11434",
        "http://localhost@evil.example:11434",
        "",
    ],
)
def test_remote_urls_are_refused(url):
    """Tweet text must never leave the machine through a misconfigured URL."""
    with pytest.raises(emb.NotLocalError):
        emb.OllamaClient(url)


def test_embed_all_caches_by_model_and_text(tmp_path):
    cache = emb.open_cache(tmp_path / "search.sqlite")
    stub = StubEmbedder()
    m, hits = emb.embed_all(["car", "cat", "car"], stub, cache, "m1")
    assert hits == 0
    assert m.shape == (3, 5)
    assert np.allclose(np.linalg.norm(m, axis=1), 1)
    assert np.allclose(m[0], m[2])
    assert sum(len(c) for c in stub.calls) == 2  # "car" embedded once

    m2, hits = emb.embed_all(["cat", "car"], stub, cache, "m1")
    assert hits == 2 and len(stub.calls) == 1
    assert np.allclose(m2[0], m[1])

    _, hits = emb.embed_all(["car"], stub, cache, "m2")  # another model: a miss
    assert hits == 0


def test_embed_all_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(emb, "BATCH", 2)
    stub = StubEmbedder()
    emb.embed_all([f"w{i}" for i in range(5)], stub, emb.open_cache(tmp_path / "c"))
    assert [len(c) for c in stub.calls] == [2, 2, 1]


def test_rejected_batch_is_retried_one_by_one_shortened(tmp_path, monkeypatch):
    monkeypatch.setattr(emb, "MAX_CHARS", 3)
    stub = StubEmbedder()

    def picky(texts):
        if len(texts) > 1:
            raise urllib.error.HTTPError("u", 400, "bad", {}, None)
        return stub(texts)

    m, _ = emb.embed_all(["cat purr", "car"], picky, emb.open_cache(tmp_path / "c"))
    assert m.shape[0] == 2
    assert sorted(c[0] for c in stub.calls) == ["car", "cat"]


def test_embed_all_empty(tmp_path):
    m, hits = emb.embed_all([], StubEmbedder(), emb.open_cache(tmp_path / "c"))
    assert m.shape[0] == 0 and hits == 0
