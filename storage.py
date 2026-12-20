"""SQLite persistence for deduplicating alerts and tracking rising/hyper-active accounts."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class MonitorDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_tweets (
                tweet_id TEXT PRIMARY KEY,
                author_handle TEXT NOT NULL,
                followers INTEGER NOT NULL,
                views INTEGER NOT NULL,
                vfr REAL NOT NULL,
                alerted INTEGER NOT NULL DEFAULT 0,
                last_alert_views INTEGER NOT NULL DEFAULT 0,
                first_seen_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS account_activity (
                author_handle TEXT PRIMARY KEY,
                display_name TEXT,
                followers INTEGER NOT NULL,
                breakout_count INTEGER NOT NULL DEFAULT 0,
                total_seen_posts INTEGER NOT NULL DEFAULT 0,
                best_vfr REAL NOT NULL DEFAULT 0.0,
                last_post_at TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def record_tweet(
        self,
        tweet_id: str,
        author_handle: str,
        display_name: str,
        followers: int,
        views: int,
        vfr: float,
        is_breakout: bool,
        created_at_iso: str,
    ) -> dict[str, Any]:
        """Record tweet stats and return whether this tweet should trigger an alert."""
        now = datetime.now(timezone.utc).isoformat()
        cur = self.conn.execute(
            "SELECT alerted, last_alert_views FROM seen_tweets WHERE tweet_id = ?",
            (tweet_id,),
        )
        row = cur.fetchone()
        is_new_tweet = row is None

        should_alert = False
        if is_breakout:
            if row is None or row["alerted"] == 0:
                should_alert = True
            elif row["last_alert_views"] > 0 and views >= row["last_alert_views"] * 5:
                # Re-alert only if the post explodes 5x beyond the previous alert!
                should_alert = True

        if row is None:
            self.conn.execute(
                """
                INSERT INTO seen_tweets
                    (tweet_id, author_handle, followers, views, vfr, alerted, last_alert_views, first_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (tweet_id, author_handle.lower(), followers, views, vfr, now, now),
            )
        else:
            self.conn.execute(
                """
                UPDATE seen_tweets
                SET followers = ?, views = ?, vfr = ?, updated_at = ?
                WHERE tweet_id = ?
                """,
                (followers, views, vfr, now, tweet_id),
            )

        # Update account activity profile
        acc = self.conn.execute(
            "SELECT breakout_count, total_seen_posts, best_vfr FROM account_activity WHERE author_handle = ?",
            (author_handle.lower(),),
        ).fetchone()

        if acc is None:
            self.conn.execute(
                """
                INSERT INTO account_activity
                    (author_handle, display_name, followers, breakout_count, total_seen_posts, best_vfr, last_post_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    author_handle.lower(),
                    display_name,
                    followers,
                    1 if is_breakout else 0,
                    vfr,
                    created_at_iso,
                    now,
                ),
            )
            breakout_count = 1 if is_breakout else 0
        else:
            breakout_count = acc["breakout_count"] + (1 if (is_new_tweet and is_breakout) else 0)
            total_posts = acc["total_seen_posts"] + (1 if is_new_tweet else 0)
            best_vfr = max(acc["best_vfr"], vfr)
            self.conn.execute(
                """
                UPDATE account_activity
                SET display_name = ?, followers = ?, breakout_count = ?, total_seen_posts = ?,
                    best_vfr = ?, last_post_at = ?, updated_at = ?
                WHERE author_handle = ?
                """,
                (
                    display_name,
                    followers,
                    breakout_count,
                    total_posts,
                    best_vfr,
                    created_at_iso,
                    now,
                    author_handle.lower(),
                ),
            )

        self.conn.commit()
        return {
            "should_alert": should_alert,
            "breakout_count": breakout_count,
            "is_surge_realert": bool(row and row["alerted"] == 1 and should_alert),
        }

    def mark_alerted(self, tweet_id: str, views: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE seen_tweets SET alerted = 1, last_alert_views = ?, updated_at = ? WHERE tweet_id = ?",
            (views, now, tweet_id),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
