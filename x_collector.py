"""Playwright-based X.com GraphQL interceptor & collector with automatic cookie injection."""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from playwright.async_api import BrowserContext, Page, Response, async_playwright

from config import Config
from cookie_manager import get_best_cookies, has_auth_cookies, save_cookies
from viral_detector import TweetItem

logger = logging.getLogger(__name__)

GRAPHQL_ENDPOINTS = (
    "SearchTimeline",
    "UserTweets",
    "UserOriginalsTimeline",
    "UserTweetsAndReplies",
    "HomeTimeline",
    "HomeLatestTimeline",
)


def _extract_tweets_from_payload(payload: Any, source_query: str = "") -> list[TweetItem]:
    """Recursively walk X.com GraphQL JSON payloads to extract TweetItem objects."""
    found: dict[str, TweetItem] = {}

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        # Unwrap TweetWithVisibilityResults
        if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(
            node.get("tweet"), dict
        ):
            walk(node["tweet"])
            return

        # Standard Tweet node
        if "legacy" in node and "core" in node and ("rest_id" in node or "id_str" in node.get("legacy", {})):
            parsed = _parse_tweet_node(node, source_query)
            if parsed is not None:
                found[parsed.tweet_id] = parsed

        for val in node.values():
            if isinstance(val, (dict, list)):
                walk(val)

    walk(payload)
    return list(found.values())


def _parse_tweet_node(node: dict[str, Any], source_query: str) -> TweetItem | None:
    try:
        legacy = node.get("legacy") or {}
        # Skip pure retweets to focus on original content / quote tweets
        if "retweeted_status_result" in legacy:
            return None

        tweet_id = str(node.get("rest_id") or legacy.get("id_str") or "").strip()
        if not tweet_id:
            return None

        user_res = (
            (node.get("core") or {})
            .get("user_results", {})
            .get("result", {})
        )
        if user_res.get("__typename") == "UserUnavailable":
            return None

        user_legacy = user_res.get("legacy") or {}
        user_core = user_res.get("core") or {}
        rel_counts = user_res.get("relationship_counts") or {}
        tweet_counts = user_res.get("tweet_counts") or {}

        handle = str(
            user_core.get("screen_name") or user_legacy.get("screen_name") or ""
        ).strip()
        if not handle:
            return None

        name = str(user_core.get("name") or user_legacy.get("name") or handle)
        followers = int(
            rel_counts.get("followers")
            if rel_counts.get("followers") is not None
            else (user_legacy.get("followers_count") or 0)
        )
        following = int(
            rel_counts.get("following")
            if rel_counts.get("following") is not None
            else (user_legacy.get("friends_count") or 0)
        )
        total_posts = int(
            tweet_counts.get("tweets")
            if tweet_counts.get("tweets") is not None
            else (user_legacy.get("statuses_count") or 0)
        )
        is_verified = bool(user_res.get("is_blue_verified") or user_legacy.get("verified"))

        views_raw = (node.get("views") or {}).get("count")
        views = int(views_raw) if views_raw and str(views_raw).isdigit() else 0

        likes = int(legacy.get("favorite_count") or 0)
        replies = int(legacy.get("reply_count") or 0)
        retweets = int(legacy.get("retweet_count") or 0)
        quotes = int(legacy.get("quote_count") or 0)
        bookmarks = int(legacy.get("bookmark_count") or 0)

        created_str = legacy.get("created_at")
        if created_str:
            created_at = parsedate_to_datetime(created_str).astimezone(timezone.utc)
        else:
            created_at = datetime.now(timezone.utc)

        # Full text (check note_tweet for long-form posts)
        note_text = (
            (node.get("note_tweet") or {})
            .get("note_tweet_results", {})
            .get("result", {})
            .get("text")
        )
        text = str(note_text or legacy.get("full_text") or "").strip()

        # Media detection
        media_list = (legacy.get("extended_entities") or {}).get("media") or (
            legacy.get("entities") or {}
        ).get("media") or []
        media_type = "text"
        if media_list:
            types = {m.get("type") for m in media_list}
            if "video" in types:
                media_type = "video"
            elif "animated_gif" in types:
                media_type = "gif"
            elif "photo" in types:
                media_type = "photo"

        return TweetItem(
            tweet_id=tweet_id,
            url=f"https://x.com/{handle}/status/{tweet_id}",
            text=text,
            created_at=created_at,
            author_handle=handle,
            author_name=name,
            followers=followers,
            following=following,
            total_posts=total_posts,
            is_verified=is_verified,
            views=views,
            likes=likes,
            replies=replies,
            retweets=retweets,
            quotes=quotes,
            bookmarks=bookmarks,
            media_type=media_type,
            source_query=source_query,
        )
    except Exception:
        return None


class XCollector:
    """Headless browser collector that intercepts X.com GraphQL responses directly."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._active_label = ""

    async def interactive_login(self) -> bool:
        """Open a headed Chromium window once so the user can log in, then save cookies."""
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context(viewport={"width": 1280, "height": 850})
            page = await context.new_page()
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded")
            logger.info("Waiting for X.com login (up to 3 minutes)...")

            for _ in range(180):
                cookies = await context.cookies(["https://x.com", "https://twitter.com"])
                if has_auth_cookies(cookies):
                    save_cookies(cookies, self.cfg.cookies_path)
                    await browser.close()
                    return True
                await asyncio.sleep(1)

            await browser.close()
            return False

    def _attach_interceptor(self, page: Page, bucket: dict[str, TweetItem]) -> None:
        async def handle_response(resp: Response) -> None:
            url = resp.url
            if "/graphql/" not in url:
                return
            if not any(ep in url for ep in GRAPHQL_ENDPOINTS):
                return
            if resp.status != 200:
                return
            try:
                data = await resp.json()
                items = _extract_tweets_from_payload(data, source_query=self._active_label)
                for item in items:
                    existing = bucket.get(item.tweet_id)
                    if existing is None or item.views > existing.views:
                        bucket[item.tweet_id] = item
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(handle_response(r)))

    async def _create_context(self, p: Any) -> tuple[Any, BrowserContext, str]:
        cookies, source = get_best_cookies(self.cfg.cookies_path)
        browser = await p.chromium.launch(
            headless=self.cfg.headless,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )
        await context.add_init_script(
            'Object.defineProperty(navigator, "webdriver", {get: () => undefined})'
        )
        clean_cookies = [
            c for c in cookies if c.get("name") not in ("cf_clearance", "__cf_bm")
        ]
        if clean_cookies:
            await context.add_cookies(clean_cookies)
        return browser, context, source

    async def scan_all(self, max_queries: int | None = None, include_accounts: bool = True) -> tuple[list[TweetItem], str]:
        """Run all configured gaming searches and watch-account scans."""
        collected: dict[str, TweetItem] = {}

        async with async_playwright() as p:
            browser, context, cookie_source = await self._create_context(p)
            page = await context.new_page()
            self._attach_interceptor(page, collected)

            try:
                queries = self.cfg.search_queries[:max_queries] if max_queries else self.cfg.search_queries
                # 1. Scan gaming search queries (both Top and Latest)
                for query in queries:
                    for tab in ("top", "live"):
                        encoded = urllib.parse.quote(query)
                        url = f"https://x.com/search?q={encoded}&src=typed_query&f={tab}"
                        await self._visit_and_scroll(page, url, f"search:{tab}:{query}")

                # 2. Scan watched gaming accounts
                if include_accounts:
                    for handle in self.cfg.watch_accounts:
                        url = f"https://x.com/{handle}"
                        await self._visit_and_scroll(
                            page, url, f"account:@{handle}", scrolls=2
                        )

                # Refresh saved cookies if X rotated ct0
                fresh_cookies = await context.cookies(["https://x.com"])
                if has_auth_cookies(fresh_cookies):
                    save_cookies(fresh_cookies, self.cfg.cookies_path)

            finally:
                await browser.close()

        return list(collected.values()), cookie_source

    async def _visit_and_scroll(
        self,
        page: Page,
        url: str,
        label: str,
        scrolls: int | None = None,
    ) -> None:
        max_scrolls = scrolls if scrolls is not None else self.cfg.max_scrolls_per_query
        self._active_label = label
        try:
            logger.info("Scanning %s ...", label)
            await page.goto(url, wait_until="domcontentloaded", timeout=35000)
            await asyncio.sleep(3.5)

            for _ in range(max_scrolls):
                await page.evaluate("window.scrollBy(0, window.innerHeight * 1.8)")
                await asyncio.sleep(2.2)
        except Exception as exc:
            logger.warning("Error scanning %s: %s", label, exc)
