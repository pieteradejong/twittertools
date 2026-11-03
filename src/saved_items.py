"""
Saved tweets (likes and bookmarks) as one list, read from `data/archive.db`.

One `Item` per tweet, whatever the number of ways it was saved: a tweet both
liked and bookmarked is one item with kinds {"like", "bookmark"}. Tweets with
no text after cleaning (`embeddings.item_text`) are left out, since there is
nothing to search or cluster.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from src.embeddings import item_text


@dataclass(frozen=True)
class Item:
    tweet_id: str
    text: str  # cleaned, as embedded
    full_text: str  # as in the archive
    kinds: FrozenSet[str]
    created_at: Optional[str]
    author: Optional[str]
    still_saved: bool

    @property
    def year(self) -> Optional[str]:
        return self.created_at[:4] if self.created_at else None

    @property
    def link(self) -> str:
        return f"https://x.com/i/status/{self.tweet_id}"


def load_items(conn: sqlite3.Connection) -> List[Item]:
    """Every saved tweet with text, newest first."""
    rows = conn.execute(
        """SELECT tweet_id, full_text, created_at, author,
                  GROUP_CONCAT(kind) AS kinds, MAX(still_saved) AS still_saved
           FROM saved_tweets
           GROUP BY tweet_id
           ORDER BY created_at DESC, tweet_id DESC"""
    ).fetchall()
    items = []
    for r in rows:
        text = item_text(r["full_text"])
        if not text:
            continue
        items.append(
            Item(
                tweet_id=r["tweet_id"],
                text=text,
                full_text=r["full_text"],
                kinds=frozenset(r["kinds"].split(",")),
                created_at=r["created_at"],
                author=r["author"],
                still_saved=bool(r["still_saved"]),
            )
        )
    return items
