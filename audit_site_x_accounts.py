"""Live X.com audit of major & niche gaming article websites."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from playwright.async_api import Response, async_playwright

from account_reverse_engineer import _extract_user_profile
from config import BASE_DIR, Config
from cookie_manager import get_best_cookies
from x_collector import _extract_tweets_from_payload

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("site_x_audit")

SITE_HANDLES = [
    ("IGN", "IGN"),
    ("Game8 (EN)", "Game8_EN"),
    ("Game8 (JP)", "game8jp"),
    ("T-Pose Gaming", "TposeGaming_com"),
    ("Dexerto", "Dexerto"),
    ("Insider Gaming", "InsiderGamingIG"),
    ("GameSpot", "GameSpot"),
    ("PC Gamer", "pcgamer"),
    ("Game Rant", "GameRant"),
    ("Polygon", "Polygon"),
    ("Kotaku", "Kotaku"),
    ("Fextralife", "Fextralife"),
    ("VGC", "VGC_News"),
    ("Gematsu", "gematsu"),
    ("Digital Foundry", "digitalfoundry"),
]


def _has_external_link(raw_node: dict[str, Any]) -> bool:
    legacy = raw_node.get("legacy") or {}
    urls = (legacy.get("entities") or {}).get("urls") or []
    for u in urls:
        exp = str(u.get("expanded_url") or "")
        if exp and "x.com/" not in exp and "twitter.com/" not in exp:
            return True
    return False


def _extract_link_flags(payload: Any, handle: str) -> dict[str, bool]:
    flags: dict[str, bool] = {}

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for x in node:
                walk(x)
            return
        if not isinstance(node, dict):
            return
        if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
            walk(node["tweet"])
            return
        if "legacy" in node and "core" in node and "rest_id" in node:
            ures = (node.get("core") or {}).get("user_results", {}).get("result", {})
            sn = str((ures.get("core") or {}).get("screen_name") or (ures.get("legacy") or {}).get("screen_name") or "")
            if sn.lower() == handle.lower():
                flags[str(node["rest_id"])] = _has_external_link(node)
        for v in node.values():
            if isinstance(v, (dict, list)):
                walk(v)

    walk(payload)
    return flags


async def main() -> None:
    cfg = Config()
    cookies, source = get_best_cookies(cfg.cookies_path)
    logger.info("Using cookies from %s (%d)", source, len(cookies))

    results: list[dict[str, Any]] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        if cookies:
            await ctx.add_cookies(cookies)
        page = await ctx.new_page()

        try:
            for label, handle in SITE_HANDLES:
                profile: dict[str, Any] = {}
                tweets: dict[str, Any] = {}
                link_flags: dict[str, bool] = {}

                async def on_resp(resp: Response) -> None:
                    if "/i/api/graphql/" not in resp.url or resp.status != 200:
                        return
                    if not any(ep in resp.url for ep in ("UserByScreenName", "UserTweets", "UserOriginalsTimeline")):
                        return
                    try:
                        data = await resp.json()
                        if not profile:
                            prof = _extract_user_profile(data, handle)
                            if prof:
                                profile.update(prof)
                        link_flags.update(_extract_link_flags(data, handle))
                        for t in _extract_tweets_from_payload(data, label):
                            if t.author_handle.lower() == handle.lower():
                                if t.tweet_id not in tweets or t.views > tweets[t.tweet_id].views:
                                    tweets[t.tweet_id] = t
                    except Exception:
                        pass

                cb = lambda r: asyncio.create_task(on_resp(r))
                page.on("response", cb)
                try:
                    logger.info("Auditing %s (@%s)...", label, handle)
                    await page.goto(f"https://x.com/{handle}", wait_until="domcontentloaded", timeout=25000)
                    await asyncio.sleep(3.5)
                    await page.evaluate("window.scrollBy(0, window.innerHeight * 2.2)")
                    await asyncio.sleep(2.0)
                except Exception as exc:
                    logger.warning("Failed @%s: %s", handle, exc)
                finally:
                    page.remove_listener("response", cb)

                tlist = sorted(tweets.values(), key=lambda x: x.created_at, reverse=True)
                views = sorted([t.views for t in tlist if t.views > 0])
                likes = sorted([t.likes for t in tlist])
                replies = sorted([t.replies for t in tlist])
                bookmarks = sorted([t.bookmarks for t in tlist])
                link_count = sum(1 for t in tlist if link_flags.get(t.tweet_id, False))

                med_views = views[len(views) // 2] if views else 0
                med_likes = likes[len(likes) // 2] if likes else 0
                med_replies = replies[len(replies) // 2] if replies else 0
                med_bookmarks = bookmarks[len(bookmarks) // 2] if bookmarks else 0
                followers = int(profile.get("followers") or 0)
                med_vfr = round((med_views / followers) * 100.0, 2) if followers > 0 else 0.0
                link_pct = round((link_count / len(tlist)) * 100.0, 1) if tlist else 0.0

                row = {
                    "site": label,
                    "handle": profile.get("handle") or handle,
                    "exists": bool(profile),
                    "followers": followers,
                    "total_tweets": int(profile.get("total_tweets") or 0),
                    "created_at": str(profile.get("created_at") or "")[:10],
                    "is_verified": bool(profile.get("is_verified")),
                    "sample_size": len(tlist),
                    "link_post_pct": link_pct,
                    "median_views": med_views,
                    "max_views": max(views) if views else 0,
                    "median_likes": med_likes,
                    "median_replies": med_replies,
                    "median_bookmarks": med_bookmarks,
                    "reach_pct_of_followers": med_vfr,
                    "latest_post_date": tlist[0].created_at.isoformat()[:10] if tlist else "",
                    "sample_top_post": (
                        {
                            "text": max(tlist, key=lambda x: x.views).text[:160],
                            "views": max(tlist, key=lambda x: x.views).views,
                            "likes": max(tlist, key=lambda x: x.views).likes,
                            "media": max(tlist, key=lambda x: x.views).media_type,
                            "has_link": link_flags.get(max(tlist, key=lambda x: x.views).tweet_id, False),
                        }
                        if tlist
                        else None
                    ),
                }
                results.append(row)
                logger.info(
                    "  -> @%s: followers=%s | posts=%d | links=%.0f%% | med_views=%s (%.2f%% reach) | med_likes=%s",
                    row["handle"],
                    f"{followers:,}",
                    len(tlist),
                    link_pct,
                    f"{med_views:,}",
                    med_vfr,
                    f"{med_likes:,}",
                )
                await asyncio.sleep(1.5)
        finally:
            await browser.close()

    out = BASE_DIR / "site_x_audit.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("Saved %d site X audits to %s", len(results), out)


if __name__ == "__main__":
    asyncio.run(main())
