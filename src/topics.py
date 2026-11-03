"""
Latent topics in liked and bookmarked tweets: embed, cluster, name.

1. Every saved tweet is embedded with nomic-embed-text's `clustering:` prefix
   (cached in data/search.sqlite, src/embeddings.py).
2. Spherical k-means (k-means++ seeding, fixed seed) groups the unit vectors;
   k is the candidate with the best cosine silhouette, unless --k is given.
3. Each cluster gets its distinctive words by class-based TF-IDF (the cluster
   against the rest), then a short name from a local Ollama LLM, shown those
   words and the tweets nearest the cluster centre. If the LLM is unavailable,
   the words are the name.

Runs are stored in data/search.sqlite; `src.search --topic` and `report` read
the newest. The report (data/private-reports/, mode 600) quotes tweet text, so
it stays out of git. Why this design rather than BERTopic or LDA: DECISIONS.md 30.

Usage:
    python -m src.topics build [--k N] [--no-llm]
    python -m src.topics list
    python -m src.topics report        # -> data/private-reports/topics-<date>.md
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import urllib.error
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from src import archive_db as adb
from src import embeddings as emb
from src.saved_items import Item, load_items
from src.settings import get_settings

REPORTS_DIR = adb.REPO_ROOT / "data" / "private-reports"

SEED = 7
K_CANDIDATES = (10, 15, 20, 25, 30, 40, 50, 60)
# Silhouette needs an n x n distance matrix; score a sample beyond this size.
SILHOUETTE_SAMPLE = 5000
N_TERMS = 8
N_EXAMPLES_LLM = 12
N_EXAMPLES_REPORT = 5
MAX_LABEL = 60

STOP = frozenset(
    """
    the and for are but not you all any can her was one our out has had his how its
    may new now old see two who did get got let say she too use way via yes yet
    this that with from have they will your what when where which while about
    there their them then than these those just like more most some such only
    also into over very been being were would could should here make made much
    many each other after before because does doing done dont don't can't cant
    it's i'm im you're youre thats that's isn't isnt didn't didnt won't wont
    really still even every ever going gonna want need know think thing things
    people time year years today day days good great best better well back
    first last next same why amp rt via lol
    him her his hers she he's she's they'll we're we've i've i'll you'll you've
    our ours your yours mine myself himself herself themselves its itself who's
    what's there's here's let's isn aren wasn weren hasn haven hadn doesn
    actually literally basically probably maybe always never something nothing
    anything everything someone anyone everyone right yeah okay
    een het van die dat niet met voor zijn maar ook als bij nog wel dan wat
    naar heb hebben worden wordt deze geen meer door over wij jij hij zij
    """.split()
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_runs (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL,
    n_items     INTEGER NOT NULL,
    k           INTEGER NOT NULL,
    silhouette  REAL,
    embed_model TEXT NOT NULL,
    label_model TEXT                -- NULL when the labels are word lists
);
CREATE TABLE IF NOT EXISTS topics (
    run_id   INTEGER NOT NULL REFERENCES topic_runs(id) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL,
    label    TEXT NOT NULL,
    terms    TEXT NOT NULL,         -- comma-separated, most distinctive first
    size     INTEGER NOT NULL,
    PRIMARY KEY (run_id, topic_id)
);
CREATE TABLE IF NOT EXISTS topic_members (
    run_id   INTEGER NOT NULL REFERENCES topic_runs(id) ON DELETE CASCADE,
    tweet_id TEXT NOT NULL,
    topic_id INTEGER NOT NULL,
    sim      REAL NOT NULL,         -- cosine to the topic centre
    PRIMARY KEY (run_id, tweet_id)
);
"""

Namer = Callable[[str], str]


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #
def kmeans(
    x: np.ndarray, k: int, *, seed: int = SEED, iters: int = 60
) -> Tuple[np.ndarray, np.ndarray]:
    """Spherical k-means with k-means++ seeding. Returns (labels, unit centres)."""
    rng = np.random.default_rng(seed)
    centers = [x[rng.integers(len(x))]]
    for _ in range(1, k):
        d = 1 - np.max(x @ np.array(centers).T, axis=1)
        d = np.clip(d, 0, None) ** 2
        centers.append(
            x[rng.choice(len(x), p=d / d.sum())]
            if d.sum() > 0
            else x[rng.integers(len(x))]
        )
    c = np.array(centers)
    labels = np.full(len(x), -1)
    for _ in range(iters):
        new = np.argmax(x @ c.T, axis=1)
        if np.array_equal(new, labels):
            break
        labels = new
        for j in range(k):
            members = x[labels == j]
            if len(members):
                c[j] = emb.normalize(members.sum(axis=0))
    return labels, c


def silhouette(x: np.ndarray, labels: np.ndarray) -> float:
    """Mean silhouette with cosine distance."""
    d = 1 - x @ x.T
    ks = np.unique(labels)
    if len(ks) < 2:
        return -1.0
    mean_to = np.stack([d[:, labels == j].mean(axis=1) for j in ks], axis=1)
    own = np.searchsorted(ks, labels)
    sizes = np.array([(labels == j).sum() for j in ks])
    rows = np.arange(len(x))
    a = mean_to[rows, own] * sizes[own] / np.maximum(sizes[own] - 1, 1)
    mean_to[rows, own] = np.inf
    b = mean_to.min(axis=1)
    s = (b - a) / np.maximum(np.maximum(a, b), 1e-12)
    s[sizes[own] == 1] = 0
    return float(s.mean())


def choose_k(
    x: np.ndarray, candidates: Sequence[int] = K_CANDIDATES
) -> Tuple[int, np.ndarray, np.ndarray, List[Tuple[int, float]]]:
    """(k, labels, centres, [(k, silhouette)]) for the best-scoring candidate."""
    sample = np.arange(len(x))
    if len(x) > SILHOUETTE_SAMPLE:
        sample = np.random.default_rng(SEED).choice(
            len(x), SILHOUETTE_SAMPLE, replace=False
        )
    scores = []
    best = None
    for k in candidates:
        if k >= len(x):
            continue
        labels, centres = kmeans(x, k)
        s = silhouette(x[sample], labels[sample])
        scores.append((k, s))
        if best is None or s > best[0]:
            best = (s, k, labels, centres)
    if best is None:
        return 1, np.zeros(len(x), dtype=int), emb.normalize(x.sum(axis=0))[None], []
    return best[1], best[2], best[3], scores


# --------------------------------------------------------------------------- #
# Naming
# --------------------------------------------------------------------------- #
def tokens(text: str) -> List[str]:
    """Words worth naming a topic by: no @mentions, numbers or stop words."""
    text = re.sub(r"@\w+", " ", text.lower())
    return [
        w.strip("'-")
        for w in re.findall(r"[^\W\d_][\w'+#-]{2,}", text)
        if w.strip("'-") not in STOP and len(w.strip("'-")) > 2
    ]


def distinctive_terms(
    texts: Sequence[str], labels: np.ndarray, n: int = N_TERMS
) -> Dict[int, List[str]]:
    """Class-based TF-IDF: each cluster's words, weighted against all clusters.
    A word must occur in at least two of the cluster's tweets, when any do."""
    ks = sorted(set(labels.tolist()))
    tf: Dict[int, Counter] = {k: Counter() for k in ks}
    docs: Dict[int, Counter] = {k: Counter() for k in ks}
    for text, k in zip(texts, labels.tolist()):
        toks = tokens(text)
        tf[k].update(toks)
        docs[k].update(set(toks))
    total = Counter()
    for k in ks:
        total.update(tf[k])
    avg_words = sum(total.values()) / max(len(ks), 1)
    out = {}
    for k in ks:
        size = max(sum(tf[k].values()), 1)
        scored = sorted(
            tf[k],
            key=lambda w: (-(tf[k][w] / size) * math.log(1 + avg_words / total[w]), w),
        )
        common = [w for w in scored if docs[k][w] >= 2]
        out[k] = (common or scored)[:n]
    return out


def nearest(x: np.ndarray, labels: np.ndarray, centres: np.ndarray, k: int, n: int):
    """Indices of the n members of cluster k closest to its centre."""
    idx = np.flatnonzero(labels == k)
    sims = x[idx] @ centres[k]
    return idx[np.argsort(-sims)[:n]]


def label_prompt(terms: Sequence[str], examples: Sequence[str]) -> str:
    shown = "\n".join(f"- {e[:280]}" for e in examples)
    return (
        "These saved social media posts were grouped together because they are about "
        "the same thing.\n"
        f"Distinctive words: {', '.join(terms)}\n"
        f"Posts nearest the group's centre:\n{shown}\n\n"
        "Name the shared topic in 2 to 5 words. Be specific (for example "
        '"Rust async runtimes", not "Technology"). Reply only with JSON: '
        '{"label": "..."}'
    )


def clean_label(raw: str) -> Optional[str]:
    """The label from an LLM reply, or None if there isn't a usable one. The
    reply may wrap its JSON in prose, a code fence or a <think> block."""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    match = re.search(r"\{[^{}]*\}", raw)
    if not match:
        return None
    try:
        label = json.loads(match.group()).get("label")
    except (ValueError, AttributeError):
        return None
    if not isinstance(label, str):
        return None
    label = " ".join(label.split()).strip(" .\"'")
    return label[:MAX_LABEL] or None


def name_topics(
    terms: Dict[int, List[str]],
    examples: Dict[int, List[str]],
    namer: Optional[Namer],
) -> Tuple[Dict[int, str], bool]:
    """(topic -> label, whether the LLM named any). Falls back to the top words
    per topic, and for all topics once the LLM can't be reached."""
    labels = {k: ", ".join(t[:4]) or "(no words)" for k, t in terms.items()}
    used = False
    for k in sorted(terms):
        if namer is None:
            break
        try:
            label = clean_label(namer(label_prompt(terms[k], examples[k])))
        except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
            print(f"  LLM unavailable ({e}); keeping word labels", file=sys.stderr)
            break
        if label:
            labels[k] = label
            used = True
        print(f"\r  named {k + 1}/{len(terms)}", end="", file=sys.stderr, flush=True)
    if used:
        print(file=sys.stderr)
    return labels, used


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
def open_store(cache: sqlite3.Connection) -> sqlite3.Connection:
    cache.executescript(SCHEMA)
    return cache


def store_run(
    cache: sqlite3.Connection,
    items: Sequence[Item],
    labels: np.ndarray,
    sims: np.ndarray,
    names: Dict[int, str],
    terms: Dict[int, List[str]],
    *,
    silhouette_score: Optional[float],
    embed_model: str,
    label_model: Optional[str],
) -> int:
    open_store(cache)
    with cache:
        run = cache.execute(
            """INSERT INTO topic_runs
               (created_at, n_items, k, silhouette, embed_model, label_model)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                len(items),
                len(names),
                silhouette_score,
                embed_model,
                label_model,
            ),
        ).lastrowid
        sizes = Counter(labels.tolist())
        cache.executemany(
            "INSERT INTO topics VALUES (?, ?, ?, ?, ?)",
            ((run, k, names[k], ", ".join(terms[k]), sizes[k]) for k in sorted(names)),
        )
        cache.executemany(
            "INSERT INTO topic_members VALUES (?, ?, ?, ?)",
            (
                (run, it.tweet_id, int(k), float(s))
                for it, k, s in zip(items, labels, sims)
            ),
        )
    return run


def latest(cache: sqlite3.Connection) -> Tuple[Dict[int, str], Dict[str, int]]:
    """(topic -> label, tweet_id -> topic) of the newest run; empty if none."""
    open_store(cache)
    run = cache.execute("SELECT MAX(id) FROM topic_runs").fetchone()[0]
    if run is None:
        return {}, {}
    labels = dict(
        cache.execute("SELECT topic_id, label FROM topics WHERE run_id = ?", (run,))
    )
    members = dict(
        cache.execute(
            "SELECT tweet_id, topic_id FROM topic_members WHERE run_id = ?", (run,)
        )
    )
    return labels, members


def latest_run(cache: sqlite3.Connection) -> Optional[sqlite3.Row]:
    open_store(cache)
    cache.row_factory = sqlite3.Row
    return cache.execute("SELECT * FROM topic_runs ORDER BY id DESC LIMIT 1").fetchone()


def topic_rows(cache: sqlite3.Connection, run_id: int) -> List[sqlite3.Row]:
    cache.row_factory = sqlite3.Row
    return cache.execute(
        "SELECT * FROM topics WHERE run_id = ? ORDER BY size DESC, topic_id",
        (run_id,),
    ).fetchall()


# --------------------------------------------------------------------------- #
# Build and report
# --------------------------------------------------------------------------- #
def build(
    conn: sqlite3.Connection,
    cache: sqlite3.Connection,
    embed: emb.Embedder,
    *,
    embed_model: str = emb.DEFAULT_MODEL,
    namer: Optional[Namer] = None,
    label_model: Optional[str] = None,
    k: Optional[int] = None,
) -> Tuple[int, int, List[Tuple[int, float]]]:
    """Cluster every saved tweet and store the run. Returns (run id, k, scores)."""
    items = load_items(conn)
    if len(items) < 2:
        raise ValueError(f"{len(items)} saved tweets with text: nothing to cluster")
    x, _ = emb.embed_all(
        [emb.CLUSTERING + it.text for it in items], embed, cache, embed_model
    )
    if k:
        labels, centres = kmeans(x, min(k, len(items)))
        scores: List[Tuple[int, float]] = []
        sil = silhouette(x, labels) if len(items) <= SILHOUETTE_SAMPLE else None
    else:
        k, labels, centres, scores = choose_k(x, K_CANDIDATES)
        sil = max(s for _, s in scores) if scores else None
    # Topic ids 0..k-1 in order of size, so id 0 is the biggest.
    order = [t for t, _ in Counter(labels.tolist()).most_common()]
    remap = {old: new for new, old in enumerate(order)}
    labels = np.array([remap[t] for t in labels.tolist()])
    centres = centres[order]
    sims = np.einsum("ij,ij->i", x, centres[labels])
    texts = [it.text for it in items]
    terms = distinctive_terms(texts, labels)
    examples = {
        t: [texts[i] for i in nearest(x, labels, centres, t, N_EXAMPLES_LLM)]
        for t in terms
    }
    names, used = name_topics(terms, examples, namer)
    run = store_run(
        cache,
        items,
        labels,
        sims,
        names,
        terms,
        silhouette_score=sil,
        embed_model=embed_model,
        label_model=label_model if used else None,
    )
    return run, len(terms), scores


def _pie_label(s: str) -> str:
    return s.replace('"', "'")


def report(
    conn: sqlite3.Connection, cache: sqlite3.Connection, out_dir: Path = REPORTS_DIR
) -> Path:
    """Write the newest run as markdown, mode 600. Returns its path."""
    run = latest_run(cache)
    if run is None:
        raise ValueError("no topic run yet: run `python -m src.topics build`")
    rows = topic_rows(cache, run["id"])
    members = dict(
        cache.execute(
            "SELECT tweet_id, topic_id FROM topic_members WHERE run_id = ?",
            (run["id"],),
        )
    )
    sims = dict(
        cache.execute(
            "SELECT tweet_id, sim FROM topic_members WHERE run_id = ?", (run["id"],)
        )
    )
    items = [it for it in load_items(conn) if it.tweet_id in members]
    by_topic: Dict[int, List[Item]] = {}
    for it in items:
        by_topic.setdefault(members[it.tweet_id], []).append(it)
    years = sorted({it.year for it in items if it.year})
    per_year = Counter(it.year for it in items if it.year)
    cell = Counter((members[it.tweet_id], it.year) for it in items if it.year)

    sil = f"{run['silhouette']:.3f}" if run["silhouette"] is not None else "n/a"
    lines = [
        f"# Topics in saved tweets, {run['created_at'][:10]}",
        "",
        "Private: quotes tweet text. Generated by `python -m src.topics report`; "
        "do not commit.",
        "",
        f"- Run {run['id']}: {run['n_items']} tweets, k = {run['k']}, "
        f"silhouette {sil}",
        f"- Embeddings: `{run['embed_model']}`; names: "
        f"`{run['label_model'] or 'distinctive words (no LLM)'}`",
        "",
        "## Sizes",
        "",
        "```mermaid",
        "pie showData",
        "    title Saved tweets per topic",
    ]
    top = rows[:15]
    lines += [f'    "{_pie_label(r["label"])}" : {r["size"]}' for r in top]
    rest = sum(r["size"] for r in rows[15:])
    if rest:
        lines.append(f'    "{len(rows) - 15} smaller topics" : {rest}')
    lines += ["```", "", "## Share per year (% of that year's saved tweets)", ""]
    lines.append("| Topic | " + " | ".join(years) + " |")
    lines.append("|---|" + "---:|" * len(years))
    for r in rows:
        shares = [f"{100 * cell[(r['topic_id'], y)] / per_year[y]:.0f}" for y in years]
        lines.append(f"| {r['topic_id']}. {r['label']} | " + " | ".join(shares) + " |")
    lines += ["", "## Topics", ""]
    for r in rows:
        lines += [
            f"### {r['topic_id']}. {r['label']} ({r['size']})",
            "",
            f"Words: {r['terms']}",
            "",
        ]
        best = sorted(by_topic.get(r["topic_id"], []), key=lambda i: -sims[i.tweet_id])
        for it in best[:N_EXAMPLES_REPORT]:
            text = " ".join(it.full_text.split())[:240].replace("|", "\\|")
            lines.append(f"- {(it.created_at or '')[:10]} {text} ({it.link})")
        lines.append("")

    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = out_dir / f"topics-{run['created_at'][:10]}.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chmod(path, 0o600)  # O_CREAT's mode doesn't apply to an existing file
    return path


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m src.topics",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db", type=Path, default=adb.DB_PATH)
    ap.add_argument("--cache", type=Path, default=emb.CACHE_PATH)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="cluster and name; stores a new run")
    b.add_argument("--k", type=int, help=f"fixed k (default: best of {K_CANDIDATES})")
    b.add_argument("--no-llm", action="store_true", help="name topics by words only")
    sub.add_parser("list", help="topics of the newest run")
    r = sub.add_parser("report", help="markdown report, mode 600")
    r.add_argument("--out", type=Path, default=REPORTS_DIR)
    args = ap.parse_args(argv)

    settings = get_settings()
    try:
        conn = adb.connect(args.db)
        client = emb.OllamaClient(settings.OLLAMA_URL)
    except (adb.SchemaVersionError, emb.NotLocalError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    cache = emb.open_cache(args.cache)

    if args.cmd == "build":
        llm = settings.TOPIC_LLM_MODEL

        def namer(prompt: str) -> str:
            return client.generate(llm, prompt)

        try:
            run, k, scores = build(
                conn,
                cache,
                client.embedder(settings.EMBED_MODEL),
                embed_model=settings.EMBED_MODEL,
                namer=None if args.no_llm else namer,
                label_model=llm,
                k=args.k,
            )
        except (urllib.error.URLError, OSError) as e:
            print(f"error: Ollama not reachable at {client.url}: {e}", file=sys.stderr)
            return 1
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        for kk, s in scores:
            print(f"  k={kk:<3} silhouette {s:.3f}{'  <-' if kk == k else ''}")
        print(f"run {run}: {k} topics (python -m src.topics list)")
        return 0

    run = latest_run(cache)
    if run is None:
        print(
            "error: no topic run yet: run `python -m src.topics build`", file=sys.stderr
        )
        return 1
    if args.cmd == "list":
        for row in topic_rows(cache, run["id"]):
            print(f"{row['topic_id']:>3}  {row['size']:>5}  {row['label']}")
        return 0
    path = report(conn, cache, args.out)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
