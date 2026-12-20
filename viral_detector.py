"""Viral & breakout detection engine modeled on X's open-source algorithm signals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from config import Config


@dataclass
class TweetItem:
    tweet_id: str
    url: str
    text: str
    created_at: datetime
    author_handle: str
    author_name: str
    followers: int
    following: int
    total_posts: int
    is_verified: bool
    views: int
    likes: int
    replies: int
    retweets: int
    quotes: int
    bookmarks: int
    media_type: str  # "video" | "photo" | "gif" | "text"
    source_query: str = ""

    @property
    def age_hours(self) -> float:
        now = datetime.now(timezone.utc)
        delta = (now - self.created_at).total_seconds() / 3600.0
        return max(delta, 0.1)

    @property
    def vfr(self) -> float:
        """View-to-Follower Ratio — key indicator of Out-of-Network breakout."""
        return self.views / max(self.followers, 1)

    @property
    def views_per_hour(self) -> float:
        return self.views / max(self.age_hours, 0.25)

    @property
    def engagement_rate(self) -> float:
        if self.views <= 0:
            return 0.0
        total_eng = self.likes + self.replies + self.retweets + self.quotes + self.bookmarks
        return (total_eng / self.views) * 100.0

    @property
    def is_cold_start_window(self) -> bool:
        """Matches author_cold_start.rs: followers <= 50,000 and age <= 2 hours."""
        return self.followers <= 50000 and self.age_hours <= 2.0

    @property
    def algo_weighted_score(self) -> float:
        """
        Weighted score aligned with xai-org/x-algorithm (Dec 17, 2026 param.rs):
        Quotes (7.0x), Replies (5.0x), Bookmarks (Phoenix linger/share proxy ~4.0x),
        Retweets (1.0x), Likes (0.708x), with native Video bonus (PostVideoWeight).
        """
        base = (
            self.quotes * 7.0
            + self.replies * 5.0
            + self.bookmarks * 4.0
            + self.retweets * 1.0
            + self.likes * 0.708
        )
        return base * 1.25 if self.media_type == "video" else base


@dataclass
class ViralAlert:
    tweet: TweetItem
    tier: str  # "SMALL_BREAKOUT" | "GROWING_BREAKOUT" | "LARGE_VIRAL"
    reason: str
    priority_score: float


def evaluate_tweet(tweet: TweetItem, cfg: Config) -> ViralAlert | None:
    """Return a ViralAlert if the tweet meets breakout/viral criteria, else None."""
    if tweet.views <= 0 or tweet.age_hours > cfg.max_tweet_age_hours:
        return None

    # Filter out promoted/paid ads (high impressions with near-zero organic engagement)
    if tweet.engagement_rate < 0.25:
        return None

    followers = tweet.followers
    vfr = tweet.vfr
    velocity = tweet.views_per_hour

    # Tier 1: Small Account Breakout (500 - 5,000 followers) — highest priority!
    if cfg.small_min_followers <= followers <= cfg.small_max_followers:
        if tweet.views >= cfg.small_min_views and vfr >= cfg.small_min_vfr:
            priority = (vfr * 10.0) + (velocity / 500.0) + (tweet.algo_weighted_score / 200.0)
            return ViralAlert(
                tweet=tweet,
                tier="SMALL_BREAKOUT",
                reason=(
                    f"اکانت کوچک ({followers:,} فالوور) با {tweet.views:,} ویو "
                    f"({vfr:.1f}× فالوورها | {velocity:,.0f} ویو/ساعت)"
                ),
                priority_score=priority,
            )

    # Tier 2: Growing Account Breakout (5,001 - 9,999 followers)
    elif cfg.small_max_followers < followers < cfg.large_min_followers:
        if tweet.views >= cfg.small_min_views * 3 and vfr >= 2.5:
            priority = (vfr * 8.0) + (velocity / 1000.0) + (tweet.algo_weighted_score / 300.0)
            return ViralAlert(
                tweet=tweet,
                tier="GROWING_BREAKOUT",
                reason=(
                    f"اکانت در حال رشد ({followers:,} فالوور) با {tweet.views:,} ویو "
                    f"({vfr:.1f}× فالوورها | {velocity:,.0f} ویو/ساعت)"
                ),
                priority_score=priority,
            )

    # Tier 3: Large Account Viral (10,000+ followers)
    elif followers >= cfg.large_min_followers:
        if tweet.views >= cfg.large_min_views and vfr >= cfg.large_min_vfr:
            priority = (vfr * 5.0) + (velocity / 2000.0) + (tweet.algo_weighted_score / 500.0)
            return ViralAlert(
                tweet=tweet,
                tier="LARGE_VIRAL",
                reason=(
                    f"اکانت بزرگ ({followers:,} فالوور) وایرال شده با {tweet.views:,} ویو "
                    f"({vfr:.1f}× فالوورها | {velocity:,.0f} ویو/ساعت)"
                ),
                priority_score=priority,
            )

    return None
