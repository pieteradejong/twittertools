"""
Local embeddings for saved tweets: Ollama `nomic-embed-text`, cached in SQLite.

Text goes only to an Ollama server on this machine. `OllamaClient` refuses any
other host, so a misconfigured URL can't send liked or bookmarked tweets out.

Vectors are cached in `data/search.sqlite` (gitignored, rebuildable), keyed by
sha256(model + NUL + prefixed text), so a changed text or model is a cache miss
rather than a stale hit. The cache lives apart from `archive.db` because that
file is deleted and rebuilt whenever its schema changes.

nomic-embed-text is trained with task prefixes. Search uses `search_document:`
for tweets and `search_query:` for the query; topics use `clustering:`. The two
kinds of vector are kept apart (DECISIONS.md 30).

Ported from chrome-bookmark-tools (bookmarks_tools/topics.py, semantic.py).
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, List, Sequence, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = REPO_ROOT / "data" / "search.sqlite"

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "nomic-embed-text"

DOCUMENT = "search_document: "
QUERY = "search_query: "
CLUSTERING = "clustering: "

BATCH = 64
# Ollama sometimes rejects a whole batch (HTTP 400); one at a time, shortened, gets through.
MAX_CHARS = 2000
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

Embedder = Callable[[List[str]], List[List[float]]]

_TCO = re.compile(r"https?://t\.co/\S+")
# What X puts in an export instead of a tweet it can't show: no content to search.
_PLACEHOLDER = re.compile(
    r"^(This Post is (from a suspended account|unavailable)|This Post from \S+ has been withheld"
    r"|You.re unable to view this Post)"
)


class NotLocalError(ValueError):
    """The configured Ollama URL is not on this machine."""


def item_text(full_text: str | None) -> str:
    """Tweet text as embedded: t.co links dropped, whitespace collapsed. X's
    placeholders for suspended, protected or withheld tweets become ""."""
    text = " ".join(_TCO.sub(" ", full_text or "").split())
    return "" if _PLACEHOLDER.match(text) else text


def check_local(url: str) -> str:
    """Return url without a trailing slash, or raise NotLocalError."""
    host = urllib.parse.urlsplit(url).hostname
    if host not in LOOPBACK_HOSTS:
        raise NotLocalError(
            f"Ollama URL {url!r} is not loopback; tweet text stays on this machine"
        )
    return url.rstrip("/")


class OllamaClient:
    """Minimal client for a local Ollama: /api/embed and /api/generate."""

    def __init__(self, url: str = DEFAULT_URL, timeout: float = 180) -> None:
        self.url = check_local(url)
        self.timeout = timeout

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    def embedder(self, model: str = DEFAULT_MODEL) -> Embedder:
        def embed(texts: List[str]) -> List[List[float]]:
            return self._post("/api/embed", {"model": model, "input": texts})[
                "embeddings"
            ]

        return embed

    def generate(self, model: str, prompt: str) -> str:
        # No "format": "json": some models answer 501 "structured output is
        # unavailable". The caller pulls the JSON out of the text instead.
        # num_predict caps the reply: a label is a few tokens, and a model that
        # rambles or hangs shouldn't hold up a whole topic run.
        body = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "think": False,
            "options": {"num_predict": 60, "temperature": 0.2},
        }
        return self._post("/api/generate", body)["response"]


def cache_key(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()


def open_cache(path: Path = CACHE_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS emb (key TEXT PRIMARY KEY, model TEXT, vec BLOB)"
    )
    return conn


def cached(
    cache: sqlite3.Connection, model: str, texts: Sequence[str]
) -> dict[str, np.ndarray]:
    """key -> vector for the texts already in the cache."""
    keys = [cache_key(model, t) for t in texts]
    have: dict[str, np.ndarray] = {}
    for i in range(0, len(keys), 500):
        chunk = keys[i : i + 500]
        q = f"SELECT key, vec FROM emb WHERE key IN ({','.join('?' * len(chunk))})"
        have.update(
            {k: np.frombuffer(v, dtype=np.float32) for k, v in cache.execute(q, chunk)}
        )
    return have


def embed_all(
    texts: Sequence[str],
    embed: Embedder,
    cache: sqlite3.Connection,
    model: str = DEFAULT_MODEL,
    progress: Callable[[int, int], None] | None = None,
) -> Tuple[np.ndarray, int]:
    """Unit vectors for `texts` (already prefixed), from the cache where
    possible. Returns (matrix, cache hits)."""
    keys = [cache_key(model, t) for t in texts]
    have = cached(cache, model, texts)
    hits = sum(k in have for k in keys)
    todo = sorted({(k, t) for k, t in zip(keys, texts) if k not in have})
    for i in range(0, len(todo), BATCH):
        batch = todo[i : i + BATCH]
        try:
            vecs = embed([t for _, t in batch])
        except urllib.error.HTTPError:
            vecs = [embed([t[:MAX_CHARS]])[0] for _, t in batch]
        for (k, _), v in zip(batch, vecs):
            arr = np.asarray(v, dtype=np.float32)
            have[k] = arr
            cache.execute(
                "INSERT OR REPLACE INTO emb VALUES (?, ?, ?)", (k, model, arr.tobytes())
            )
        cache.commit()
        if progress:
            progress(min(i + BATCH, len(todo)), len(todo))
    if not keys:
        return np.zeros((0, 0), dtype=np.float32), 0
    return normalize(np.vstack([have[k] for k in keys])), hits


def normalize(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    return m / (np.linalg.norm(m, axis=-1, keepdims=True) + 1e-12)
