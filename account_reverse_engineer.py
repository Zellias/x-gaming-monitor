"""Deep historical reverse-engineering collector for X.com gaming accounts.

Collects per-account:
- Profile metadata (created_at, followers, following, total tweets, media_tweets, bio, external URLs)
- Recent timeline posts (UserTweets)
- Top/viral posts (SearchTimeline: from:handle sorted by top)
- Earliest / beginning posts (SearchTimeline: from:handle around earliest active window)
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from playwright.async_api import Page, Response, async_playwright

from config import BASE_DIR, Config
from cookie_manager import get_best_cookies
from x_collector import _extract_tweets_from_payload

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("reverse_engineer")

TARGET_ACCOUNTS = [
    # Small / Breakout (500 - 5K)
    "CoderGeeta",
    "fingees",
    "nocontextcs2_",
    "ps2wii_",
    "GhostpunchGame",
    "davngta",
    "GameSpherenewz",
    "humam_Gem",
    # Medium / Large (10K - 50K+)
    "ExoGhost",
    "Motion_Viz",
    "ParagonTweaks",
    "Talegamesnews",
]


def _extract_user_profile(payload: Any, target_handle: str) -> dict[str, Any] | None:
    """Recursively find UserByScreenName or user_results matching target_handle."""
    found: dict[str, Any] | None = None

    def walk(node: Any) -> None:
        nonlocal found
        if found is not None:
            return
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        if node.get("__typename") == "User":
            core = node.get("core") or {}
            legacy = node.get("legacy") or {}
            screen_name = str(core.get("screen_name") or legacy.get("screen_name") or "")
            if screen_name.lower() == target_handle.lower():
                rel = node.get("relationship_counts") or {}
                tc = node.get("tweet_counts") or {}
                bio_obj = node.get("profile_bio") or {}
                urls = []
                for ent in ((legacy.get("entities") or {}).get("url") or {}).get("urls", []):
                    if ent.get("expanded_url"):
                        urls.append(ent["expanded_url"])
                for ent in ((legacy.get("entities") or {}).get("description") or {}).get("urls", []):
                    if ent.get("expanded_url"):
                        urls.append(ent["expanded_url"])
                if bio_obj.get("entities"):
                    for ent in (bio_obj["entities"].get("url") or {}).get("urls", []):
                        if ent.get("expanded_url"):
                            urls.append(ent["expanded_url"])

                created_raw = core.get("created_at") or legacy.get("created_at") or ""
                created_iso = ""
                age_days = 0
                if created_raw:
                    try:
                        dt = parsedate_to_datetime(created_raw).astimezone(timezone.utc)
                        created_iso = dt.isoformat()
                        age_days = (datetime.now(timezone.utc) - dt).days
                    except Exception:
                        pass

                found = {
                    "handle": screen_name,
                    "name": core.get("name") or legacy.get("name") or screen_name,
                    "created_at": created_iso,
                    "age_days": age_days,
                    "age_months": round(age_days / 30.44, 1) if age_days else 0,
                    "followers": int(
                        rel.get("followers")
                        if rel.get("followers") is not None
                        else (legacy.get("followers_count") or 0)
                    ),
                    "following": int(
                        rel.get("following")
                        if rel.get("following") is not None
                        else (legacy.get("friends_count") or 0)
                    ),
                    "total_tweets": int(
                        tc.get("tweets")
                        if tc.get("tweets") is not None
                        else (legacy.get("statuses_count") or 0)
                    ),
                    "media_tweets": int(
                        tc.get("media_tweets")
                        if tc.get("media_tweets") is not None
                        else (legacy.get("media_count") or 0)
                    ),
                    "is_verified": bool(node.get("is_blue_verified") or legacy.get("verified")),
                    "bio": str(bio_obj.get("description") or legacy.get("description") or ""),
                    "external_urls": sorted(set(urls)),
                }
                return

        for val in node.values():
            if isinstance(val, (dict, list)):
                walk(val)

    walk(payload)
    return found


def _tweet_to_dict(t: Any) -> dict[str, Any]:
    return {
        "tweet_id": t.tweet_id,
        "url": t.url,
        "created_at": t.created_at.isoformat(),
        "text": t.text[:280],
        "views": t.views,
        "likes": t.likes,
        "replies": t.replies,
        "retweets": t.retweets,
        "quotes": t.quotes,
        "bookmarks": t.bookmarks,
        "media_type": t.media_type,
        "source": t.source_query,
    }


async def audit_account(page: Page, handle: str) -> dict[str, Any]:
    logger.info("=== Auditing @%s ===", handle)
    profile_holder: dict[str, Any] = {}
    tweets_bucket: dict[str, Any] = {}
    active_stage = {"name": "profile"}

    async def on_response(resp: Response) -> None:
        url = resp.url
        if "/i/api/graphql/" not in url or resp.status != 200:
            return
        if not any(
            ep in url
            for ep in ("UserByScreenName", "UserTweets", "SearchTimeline")
        ):
            return
        try:
            data = await resp.json()
            if not profile_holder:
                prof = _extract_user_profile(data, handle)
                if prof:
                    profile_holder.update(prof)
            items = _extract_tweets_from_payload(data, source_query=active_stage["name"])
            for item in items:
                if item.author_handle.lower() == handle.lower():
                    existing = tweets_bucket.get(item.tweet_id)
                    if existing is None or item.views > existing.views:
                        tweets_bucket[item.tweet_id] = item
        except Exception:
            pass

    listener = lambda r: asyncio.create_task(on_response(r))
    page.on("response", listener)

    try:
        # 1. Visit profile page -> gets UserByScreenName + recent UserTweets
        active_stage["name"] = "recent_profile"
        await page.goto(f"https://x.com/{handle}", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3.0)
        for _ in range(3):
            await page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            await asyncio.sleep(1.5)

        # 2. Search Top tweets from this account -> gets their biggest breakout / viral hits
        active_stage["name"] = "top_viral"
        q_top = urllib.parse.quote(f"from:{handle} -filter:replies")
        await page.goto(
            f"https://x.com/search?q={q_top}&src=typed_query&f=top",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await asyncio.sleep(3.0)
        for _ in range(2):
            await page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            await asyncio.sleep(1.5)

        # 3. Search Earliest tweets near account creation window (or 6-18 months ago)
        created_iso = profile_holder.get("created_at", "")
        earliest_queries: list[str] = []
        if created_iso:
            try:
                cdt = datetime.fromisoformat(created_iso)
                # Window 1: first 4 months after account creation
                end_year = cdt.year + (1 if cdt.month > 8 else 0)
                end_month = ((cdt.month + 3) % 12) + 1
                until_str = f"{end_year:04d}-{end_month:02d}-28"
                since_str = f"{cdt.year:04d}-{cdt.month:02d}-01"
                earliest_queries.append(
                    f"from:{handle} since:{since_str} until:{until_str} -filter:replies"
                )
                # Window 2: if account is older than 12 months, also check 2025-06 to 2026-03 for pivot phase
                if profile_holder.get("age_days", 0) > 365:
                    earliest_queries.append(
                        f"from:{handle} since:2025-06-01 until:2026-04-01 -filter:replies"
                    )
            except Exception:
                pass

        for idx, eq in enumerate(earliest_queries):
            active_stage["name"] = f"early_window_{idx+1}"
            q_enc = urllib.parse.quote(eq)
            await page.goto(
                f"https://x.com/search?q={q_enc}&src=typed_query&f=live",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await asyncio.sleep(2.8)
            await page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            await asyncio.sleep(1.2)

    except Exception as exc:
        logger.warning("Error auditing @%s: %s", handle, exc)
    finally:
        page.remove_listener("response", listener)

    all_tweets = sorted(tweets_bucket.values(), key=lambda t: t.created_at)
    by_views = sorted(tweets_bucket.values(), key=lambda t: t.views, reverse=True)

    # Media breakdown
    media_counts: dict[str, int] = {"video": 0, "photo": 0, "gif": 0, "text": 0}
    for t in all_tweets:
        media_counts[t.media_type] = media_counts.get(t.media_type, 0) + 1

    views_list = [t.views for t in all_tweets if t.views > 0]
    median_views = sorted(views_list)[len(views_list) // 2] if views_list else 0
    avg_views = int(sum(views_list) / len(views_list)) if views_list else 0

    return {
        "profile": profile_holder,
        "stats": {
            "collected_tweets": len(all_tweets),
            "media_breakdown": media_counts,
            "median_views": median_views,
            "avg_views": avg_views,
            "max_views": by_views[0].views if by_views else 0,
        },
        "earliest_tweets": [_tweet_to_dict(t) for t in all_tweets[:6]],
        "top_viral_tweets": [_tweet_to_dict(t) for t in by_views[:6]],
        "latest_tweets": [_tweet_to_dict(t) for t in all_tweets[-5:]],
    }


async def main() -> None:
    cfg = Config()
    cookies, source = get_best_cookies(cfg.cookies_path)
    logger.info("Using cookies from %s (%d cookies)", source, len(cookies))

    results: dict[str, Any] = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        if cookies:
            await context.add_cookies(cookies)
        page = await context.new_page()

        try:
            for handle in TARGET_ACCOUNTS:
                results[handle] = await audit_account(page, handle)
                await asyncio.sleep(1.5)
        finally:
            await browser.close()

    out_path = BASE_DIR / "reverse_engineering_data.json"
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("Saved reverse engineering data for %d accounts to %s", len(results), out_path)


if __name__ == "__main__":
    asyncio.run(main())
