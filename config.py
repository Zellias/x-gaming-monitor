"""Configuration and default gaming search queries / thresholds."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass
class Config:
    # Telegram settings
    telegram_bot_token: str = field(
        default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    )
    telegram_chat_id: str = field(
        default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip()
    )

    # Storage paths
    cookies_path: Path = BASE_DIR / "cookies.json"
    db_path: Path = BASE_DIR / "monitor.db"
    browser_profile_dir: Path = BASE_DIR / ".browser_profile"
    log_path: Path = BASE_DIR / "monitor.log"

    # Scanning cadence
    scan_interval_minutes: int = field(
        default_factory=lambda: int(os.getenv("SCAN_INTERVAL_MINUTES", "15"))
    )
    headless: bool = field(
        default_factory=lambda: os.getenv("HEADLESS", "true").lower() != "false"
    )
    max_scrolls_per_query: int = field(
        default_factory=lambda: int(os.getenv("MAX_SCROLLS_PER_QUERY", "3"))
    )

    # Small account breakout thresholds (500 - 5,000 followers)
    small_min_followers: int = field(
        default_factory=lambda: int(os.getenv("SMALL_MIN_FOLLOWERS", "500"))
    )
    small_max_followers: int = field(
        default_factory=lambda: int(os.getenv("SMALL_MAX_FOLLOWERS", "5000"))
    )
    small_min_views: int = field(
        default_factory=lambda: int(os.getenv("SMALL_MIN_VIEWS", "5000"))
    )
    small_min_vfr: float = field(
        default_factory=lambda: float(os.getenv("SMALL_MIN_VFR", "3.0"))
    )

    # Large account viral thresholds (10,000+ followers)
    large_min_followers: int = field(
        default_factory=lambda: int(os.getenv("LARGE_MIN_FOLLOWERS", "10000"))
    )
    large_min_views: int = field(
        default_factory=lambda: int(os.getenv("LARGE_MIN_VIEWS", "50000"))
    )
    large_min_vfr: float = field(
        default_factory=lambda: float(os.getenv("LARGE_MIN_VFR", "1.5"))
    )

    # Max tweet age (hours) to consider fresh/trending
    max_tweet_age_hours: float = field(
        default_factory=lambda: float(os.getenv("MAX_TWEET_AGE_HOURS", "48"))
    )

    # Default gaming search queries (covers news, clips, indie dev, PC/console, esports)
    search_queries: list[str] = field(
        default_factory=lambda: [
            '(gaming OR "video games") min_faves:50 -filter:retweets',
            '(indiegame OR gamedev OR #indiedev) filter:videos min_faves:30 -filter:retweets',
            '("GTA 6" OR "GTA VI" OR PlayStation OR Xbox OR Nintendo OR Steam) min_faves:80 -filter:retweets',
            '(Valorant OR Fortnite OR Minecraft OR Roblox OR "Elden Ring" OR "CS2") filter:videos min_faves:40 -filter:retweets',
            '(esports OR speedrun OR "gaming clip" OR "game leak") min_faves:40 -filter:retweets',
        ]
    )

    # Specific gaming accounts to track directly (can be overridden via WATCH_ACCOUNTS env)
    watch_accounts: list[str] = field(
        default_factory=lambda: _parse_csv_env(
            "WATCH_ACCOUNTS",
            [
                # Small breakout gaming accounts (500 - 5K)
                "CoderGeeta",
                "fingees",
                "pere_albacar",
                "nocontextcs2_",
                "GhostpunchGame",
                "davngta",
                "GameSpherenewz",
                "humam_Gem",
                # Medium/Large viral gaming accounts (10K+)
                "ExoGhost",
                "Motion_Viz",
                "ParagonTweaks",
                "Talegamesnews",
                "Dexerto",
            ],
        )
    )


def _parse_csv_env(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return [item.strip().lstrip("@") for item in raw.split(",") if item.strip()]
