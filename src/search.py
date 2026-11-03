"""
Search liked and bookmarked tweets by meaning and by words, offline.

Two rankings are fused with reciprocal rank fusion (RRF):
- semantic: cosine similarity between the query and each tweet's cached
  `search_document:` vector (Ollama nomic-embed-text, src/embeddings.py);
- keyword: FTS5 bm25 over `tweets_fts` in data/archive.db.

Exact matches on a rare name still surface, and so do tweets that say the same
thing in other words. If Ollama is down or nothing is embedded yet, the
results are keyword-only and say so. Brute-force cosine over a few thousand
vectors is exact and takes milliseconds, so there's no vector index
(DECISIONS.md 30).

Usage:
    python -m src.search embed                     # embed new tweets into data/search.sqlite
    python -m src.search "query" [-n 20]           # hybrid search
        [--kind like|bookmark] [--topic ID|WORDS] [--since YEAR] [--keyword]
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from src import archive_db as adb
from src import embeddings as emb
from src import topics
from src.saved_items import Item, load_items
from src.settings import get_settings

RRF_K = 60
DEPTH = 100
KEYWORD_POOL = 500
SNIPPET_CHARS = 160
# Left out of the keyword half: they match nearly every tweet and drown the bm25 ranking.
FTS_STOP = topics.STOP | frozenset(
    "a an as at be by do i if in is it me my no of on or so to up us we".split()
)


@dataclass
class Hit:
    item: Item
    score: float
    snippet: str
    topic: Optional[str] = None


def rrf(*rankings: Sequence[str]) -> Dict[str, float]:
    """Reciprocal rank fusion: sum of 1 / (RRF_K + rank) over the top DEPTH of each ranking."""
    out: Dict[str, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking[:DEPTH], start=1):
            out[key] = out.get(key, 0.0) + 1.0 / (RRF_K + rank)
    return out


def fts_query(q: str) -> str:
    """Free text as an FTS5 query: all content words, each quoted. The keyword
    half is for exact matches; meaning is the semantic half's job."""
    words = [w for w in re.findall(r"\w+", q) if w.lower() not in FTS_STOP]
    return " ".join(f'"{w}"' for w in words)


def keyword_ranking(
    conn: sqlite3.Connection, q: str, raw: bool = False
) -> List[Tuple[str, str]]:
    """(tweet_id, snippet) by bm25. raw=True takes FTS5 syntax as typed, and
    falls back to plain words when that syntax doesn't parse."""
    query = q if raw else fts_query(q)
    if not query:
        return []
    try:
        rows = adb.search(conn, query, KEYWORD_POOL)
    except sqlite3.OperationalError:
        if not raw:
            raise
        return keyword_ranking(conn, q, raw=False)
    return [(r["tweet_id"], r["snippet"]) for r in rows]


def load_vectors(
    cache: sqlite3.Connection, items: Sequence[Item], model: str
) -> Dict[str, np.ndarray]:
    """tweet_id -> unit document vector, for the items already embedded.
    Tweets with the same text share one vector."""
    by_text: Dict[str, List[str]] = {}
    for it in items:
        by_text.setdefault(emb.DOCUMENT + it.text, []).append(it.tweet_id)
    have = emb.cached(cache, model, list(by_text))
    out = {}
    for text, tids in by_text.items():
        vec = have.get(emb.cache_key(model, text))
        if vec is not None:
            out.update(dict.fromkeys(tids, emb.normalize(vec)))
    return out


def search(
    conn: sqlite3.Connection,
    cache: sqlite3.Connection,
    q: str,
    *,
    embed: Optional[emb.Embedder],
    model: str = emb.DEFAULT_MODEL,
    limit: int = 20,
    kinds: Optional[Sequence[str]] = None,
    since: Optional[str] = None,
    topic_members: Optional[Dict[str, int]] = None,
    topic: Optional[int] = None,
    topic_labels: Optional[Dict[int, str]] = None,
    keyword_only: bool = False,
) -> Tuple[List[Hit], str]:
    """(hits, note). embed=None or keyword_only=True gives keyword results only."""
    items = load_items(conn)
    members = topic_members or {}
    labels = topic_labels or {}
    cands = {
        it.tweet_id: it
        for it in items
        if (not kinds or it.kinds & set(kinds))
        and (not since or (it.year or "") >= since)
        and (topic is None or members.get(it.tweet_id) == topic)
    }
    keyword = [
        (tid, snip)
        for tid, snip in keyword_ranking(conn, q, raw=keyword_only)
        if tid in cands
    ]
    snippets = dict(keyword)
    kw_rank = [tid for tid, _ in keyword]

    def done(order: List[str], scores: Dict[str, float], note: str):
        hits = []
        for tid in order[:limit]:
            it = cands[tid]
            hits.append(
                Hit(
                    item=it,
                    score=round(scores.get(tid, 0.0), 4),
                    snippet=snippets.get(tid) or it.text[:SNIPPET_CHARS],
                    topic=labels.get(members.get(tid, -1)),
                )
            )
        return hits, note

    if keyword_only:
        return done(kw_rank, {}, "keyword (FTS5)")
    vecs = load_vectors(cache, list(cands.values()), model)
    if not vecs:
        return done(
            kw_rank,
            {},
            "no embeddings yet (run `python -m src.search embed`): keyword results only",
        )
    if embed is None:
        return done(kw_rank, {}, "no embedder: keyword results only")
    try:
        qv = emb.normalize(np.asarray(embed([emb.QUERY + q])[0], dtype=np.float32))
    except (urllib.error.URLError, OSError) as e:
        return done(kw_rank, {}, f"Ollama not reachable ({e}): keyword results only")
    ids = list(vecs)
    sims = np.vstack([vecs[t] for t in ids]) @ qv
    sem_rank = [ids[i] for i in np.argsort(-sims)]
    scores = rrf(sem_rank, kw_rank)
    note = "semantic + keyword"
    if len(vecs) < len(cands):
        note += f" ({len(cands) - len(vecs)} not embedded yet: run `embed`)"
    return done(sorted(scores, key=lambda t: -scores[t]), scores, note)


def embed_items(
    conn: sqlite3.Connection,
    cache: sqlite3.Connection,
    embed: emb.Embedder,
    model: str = emb.DEFAULT_MODEL,
    prefix: str = emb.DOCUMENT,
) -> Tuple[int, int]:
    """Embed every saved tweet with `prefix`. Returns (items, cache hits)."""
    items = load_items(conn)

    def progress(done: int, total: int) -> None:
        print(f"\r  embedded {done}/{total}", end="", file=sys.stderr, flush=True)

    _, hits = emb.embed_all(
        [prefix + it.text for it in items], embed, cache, model, progress
    )
    if len(items) > hits:
        print(file=sys.stderr)
    return len(items), hits


def resolve_topic(spec: str, labels: Dict[int, str]) -> Optional[int]:
    """A topic id, or the one topic whose label contains the words."""
    if spec.isdigit():
        return int(spec) if int(spec) in labels else None
    found = [t for t, lab in labels.items() if spec.lower() in lab.lower()]
    return found[0] if len(found) == 1 else None


def format_hit(h: Hit) -> str:
    it = h.item
    date = (it.created_at or "")[:10] or "?" * 10
    kinds = "+".join(sorted(it.kinds))
    gone = "" if it.still_saved else " (unsaved)"
    who = f"@{it.author}  " if it.author else ""
    topic = f"  [{h.topic}]" if h.topic else ""
    snippet = " ".join(h.snippet.split())
    return f"{date}  {kinds}{gone}{topic}\n  {who}{snippet}\n  {it.link}"


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    settings = get_settings()
    model = settings.EMBED_MODEL
    if argv[:1] == ["embed"]:
        ap = argparse.ArgumentParser(prog="python -m src.search embed")
        ap.add_argument("--db", type=Path, default=adb.DB_PATH)
        ap.add_argument("--cache", type=Path, default=emb.CACHE_PATH)
        args = ap.parse_args(argv[1:])
        try:
            conn = adb.connect(args.db)
            client = emb.OllamaClient(settings.OLLAMA_URL)
        except (adb.SchemaVersionError, emb.NotLocalError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        t0 = time.monotonic()
        try:
            n, hits = embed_items(
                conn, emb.open_cache(args.cache), client.embedder(model), model
            )
        except (urllib.error.URLError, OSError) as e:
            print(f"error: Ollama not reachable at {client.url}: {e}", file=sys.stderr)
            return 1
        print(
            f"{n} tweets, {n - hits} newly embedded, {hits} cached "
            f"({time.monotonic() - t0:.1f}s, {model})"
        )
        return 0

    ap = argparse.ArgumentParser(
        prog="python -m src.search",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("query")
    ap.add_argument("-n", "--limit", type=int, default=20)
    ap.add_argument("--kind", choices=adb.SAVE_KINDS, action="append")
    ap.add_argument("--since", metavar="YEAR", help="tweets from this year on")
    ap.add_argument(
        "--topic", help="topic id or words from its label (src.topics list)"
    )
    ap.add_argument(
        "--keyword", action="store_true", help="FTS5 only; accepts FTS5 query syntax"
    )
    ap.add_argument("--db", type=Path, default=adb.DB_PATH)
    ap.add_argument("--cache", type=Path, default=emb.CACHE_PATH)
    args = ap.parse_args(argv)

    try:
        conn = adb.connect(args.db)
        client = emb.OllamaClient(settings.OLLAMA_URL)
    except (adb.SchemaVersionError, emb.NotLocalError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    cache = emb.open_cache(args.cache)
    labels, members = topics.latest(cache)
    topic = None
    if args.topic:
        topic = resolve_topic(args.topic, labels)
        if topic is None:
            print(
                f"error: no single topic matches {args.topic!r} "
                "(see `python -m src.topics list`)",
                file=sys.stderr,
            )
            return 1
    hits, note = search(
        conn,
        cache,
        args.query,
        embed=client.embedder(model),
        model=model,
        limit=args.limit,
        kinds=args.kind,
        since=args.since,
        topic_members=members,
        topic=topic,
        topic_labels=labels,
        keyword_only=args.keyword,
    )
    for h in hits:
        print(format_hit(h))
        print()
    print(f"{len(hits)} results · {note}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
