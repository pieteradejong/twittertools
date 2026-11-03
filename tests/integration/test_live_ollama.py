"""Live checks against the local Ollama (and the real archive.db, read-only).

Skipped unless TWITTERTOOLS_LIVE=1, which `./test.sh integration` sets after
checking that Ollama answers. They use synthetic sentences, except the last
test, which reads data/archive.db but writes only to a temporary cache.
"""

import os

import numpy as np
import pytest

from src import archive_db as adb
from src import embeddings as emb
from src import search as srch
from src import topics
from src.saved_items import load_items
from src.settings import get_settings

pytestmark = pytest.mark.skipif(
    os.environ.get("TWITTERTOOLS_LIVE") != "1",
    reason="live Ollama tests: run ./test.sh integration",
)


@pytest.fixture(scope="module")
def client():
    return emb.OllamaClient(get_settings().OLLAMA_URL)


@pytest.fixture(scope="module")
def embed(client):
    return client.embedder(get_settings().EMBED_MODEL)


def test_embedding_model_answers_with_fixed_width_vectors(embed):
    vecs = embed(["search_document: hello", "search_document: a longer sentence"])
    assert len(vecs) == 2
    assert len(vecs[0]) == len(vecs[1]) >= 256


def test_query_prefix_finds_the_paraphrase(embed):
    docs = [
        "My automobile needs a new engine",
        "Sourdough starter needs feeding twice a day",
        "The kitten slept on the keyboard all afternoon",
    ]
    d = emb.normalize(np.array(embed([emb.DOCUMENT + t for t in docs])))
    q = emb.normalize(np.array(embed([emb.QUERY + "car repair"])[0]))
    assert int(np.argmax(d @ q)) == 0


def test_llm_names_a_topic(client):
    prompt = topics.label_prompt(
        ["sourdough", "starter", "oven", "crumb"],
        ["Day 3 of my sourdough starter", "Finally an open crumb", "Oven at 250C"],
    )
    label = topics.clean_label(client.generate(get_settings().TOPIC_LLM_MODEL, prompt))
    assert label, "the LLM reply had no usable label"
    assert len(label) <= topics.MAX_LABEL


@pytest.mark.skipif(not adb.DB_PATH.exists(), reason="no data/archive.db")
def test_real_saved_tweets_search_end_to_end(tmp_path, embed):
    conn = adb.connect(adb.DB_PATH)
    items = load_items(conn)
    assert items, "archive.db has no saved tweets with text"
    sample = items[:40]
    cache = emb.open_cache(tmp_path / "search.sqlite")
    emb.embed_all([emb.DOCUMENT + it.text for it in sample], embed, cache)
    vecs = srch.load_vectors(cache, sample, get_settings().EMBED_MODEL)
    assert set(vecs) == {it.tweet_id for it in sample}
    # A tweet's own text as the query finds that tweet first.
    target = sample[7]
    hits, note = srch.search(conn, cache, target.text, embed=embed, limit=5)
    assert note.startswith("semantic + keyword")
    assert target.tweet_id in [h.item.tweet_id for h in hits[:3]]
