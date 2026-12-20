"""Discover active micro gaming channels on X.com (10-200 followers) with organic follower/following ratios."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from playwright.async_api import Response, async_playwright

from config import BASE_DIR, Config
from cookie_manager import get_best_cookies
from x_collector import _extract_tweets_from_payload

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("micro_finder")

QUERIES = [
    '(gaming OR "video games" OR "game dev" OR indiegame) min_faves:5 -filter:retweets lang:en',
    '("GTA 6" OR "Steam" OR "PS5" OR "Xbox" OR "Nintendo" OR "PC gaming") min_faves:5 -filter:retweets lang:en',
    '(Valorant OR EldenRing OR Minecraft OR "Resident Evil" OR "Witcher 4" OR Cyberpunk) min_faves:3 -filter:retweets lang:en',
    '("gaming news" OR "game review" OR "walkthrough" OR "boss fight" OR "patch notes") -filter:retweets lang:en',
]


def is_organic_ratio(followers: int, following: int) -> bool:
    """
    Exclude follow-for-follow accounts where followers and following are close.
    Keep accounts with clear asymmetry (either followers >> following OR genuine creator/brand ratio).
    """
    if followers < 10 or followers > 200:
        return False
    # Reject accounts where followers and following are close (within 35% of each other)
    ratio = following / max(followers, 1)
    if 0.65 <= ratio <= 1.45:
        return False
    # Prefer accounts where followers > following (organic authority) OR clearly curated low following (<60% of followers)
    return followers > following and (followers - following) >= 10


async def main() -> None:
    cfg = Config()
    cookies, src = get_best_cookies(cfg.cookies_path)
    logger.info("Using cookies from %s (%d)", src, len(cookies))

    tweets_by_author: dict[str, list[Any]] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        if cookies:
            await ctx.add_cookies(cookies)
        page = await ctx.new_page()

        async def on_resp(resp: Response) -> None:
            if "/i/api/graphql/" not in resp.url or resp.status != 200:
                return
            if "SearchTimeline" not in resp.url:
                return
            try:
                data = await resp.json()
                for t in _extract_tweets_from_payload(data, "micro_search"):
                    if 10 <= t.followers <= 200 and t.age_hours <= 168:  # active in last 7 days
                        tweets_by_author.setdefault(t.author_handle.lower(), []).append(t)
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(on_resp(r)))

        try:
            for q in QUERIES:
                for tab in ("live", "top"):
                    url = f"https://x.com/search?q={urllib.parse.quote(q)}&src=typed_query&f={tab}"
                    logger.info("Searching [%s] %s", tab, q[:60])
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                        await asyncio.sleep(3.2)
                        for _ in range(3):
                            await page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
                            await asyncio.sleep(1.6)
                    except Exception as exc:
                        logger.warning("Search err: %s", exc)
        finally:
            await browser.close()

    # Filter for organic ratio & rank by best views / activity
    candidates = []
    for handle_low, tlist in tweets_by_author.items():
        best = max(tlist, key=lambda x: x.views)
        if not is_organic_ratio(best.followers, best.following):
            continue
        candidates.append(
            {
                "handle": best.author_handle,
                "name": best.author_name,
                "profile_url": f"https://x.com/{best.author_handle}",
                "followers": best.followers,
                "following": best.following,
                "follower_to_following": round(best.followers / max(best.following, 1), 2),
                "total_posts": best.total_posts,
                "is_verified": best.is_verified,
                "recent_post_views": best.views,
                "recent_post_vfr": round(best.vfr, 1),
                "recent_post_likes": best.likes,
                "recent_post_replies": best.replies,
                "media_type": best.media_type,
                "post_age_hours": round(best.age_hours, 1),
                "sample_post_url": best.url,
                "sample_post_text": best.text.replace("\n", " ")[:180],
            }
        )

    candidates.sort(key=lambda x: (x["recent_post_views"], x["follower_to_following"]), reverse=True)
    out_path = BASE_DIR / "micro_gaming_channels.json"
    out_path.write_text(json.dumps(candidates, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(
        "Found %d active organic micro gaming channels (10-200 followers) -> %s",
        len(candidates),
        out_path,
    )
    for c in candidates[:15]:
        print(
            f"@{c['handle']:20} | Fol:{c['followers']:3} / Fwg:{c['following']:3} ({c['follower_to_following']:4.1f}x) "
            f"| Posts:{c['total_posts']:5} | Views:{c['recent_post_views']:7,} ({c['recent_post_vfr']:5.1f}x) | {c['sample_post_text'][:70]}"
        )


if __name__ == "__main__":
    asyncio.run(main())
