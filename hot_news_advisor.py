"""12-Hour Viral Gaming X Radar + Tehran Workday Scheduler + Small-Account Breakout Spotlight.

Features:
1. Scans 20 curated viral/primary-source gaming X channels via Playwright (GraphQL + DOM Snowflake fallback).
2. 2-Bucket Diverse Selection:
   - Author Diversity Cap (max 2 posts per account per cycle) so no single account monopolizes the brief.
   - Bucket 1 (up to 2 slots): Ultra-fresh viral/breaking posts (<90m) specifically for FAST REPLY hijacking.
   - Bucket 2 (up to 3 slots): Top viral posts (<=12h) for QUOTE_POST & ORIGINAL_COVERAGE.
3. Lightweight Small-Account Breakout Spotlight (500-5,000 followers with VFR >= 5x) appended to each brief.
4. Direct OpenAI web_search_preview auto-research (skips rate-limited DuckDuckGo) + strict Tier S/A (>=7.5) gate.
5. Asia/Tehran Workday Mode (09:00-17:30): hourly scans during work hours, 09:00 AM daily auto-pinned 5-button To-Do, silent overnight (while keeping Telegram inline buttons live 24/7).
6. Cookie-expiry Telegram alert (if 2 consecutive full scans capture 0 raw tweets) + automatic old brief/tmp cleanup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from playwright.async_api import Response, async_playwright
from rich.console import Console
from rich.table import Table

from config import BASE_DIR, Config
from cookie_manager import get_best_cookies, has_auth_cookies, save_cookies
from daily_todo import now_tehran, poll_todo_callbacks_loop, post_and_pin_daily_todo
from telegram_notifier import send_telegram_message
from viral_detector import TweetItem
from x_collector import _extract_tweets_from_payload

load_dotenv(BASE_DIR / ".env")
console = Console()
logger = logging.getLogger("hot_news_advisor")

# Filter out retail deal/affiliate/promo spam so only truly VIRAL gaming topics get analyzed
DEAL_SPAM_KEYWORDS = (
    "amzn.to",
    "ebay.to",
    "bestbuy",
    "walmart",
    "target.com",
    "preorder at",
    "pre-order at",
    "on sale for $",
    "back in stock",
    "save $",
    "deal:",
    "giveaway",
    "use code",
)


def is_deal_spam(t: TweetItem) -> bool:
    low = t.text.lower()
    return any(k in low for k in DEAL_SPAM_KEYWORDS)


TIER1_PRIMARY_BREAKERS = {
    "jasonschreier",
    "_tom_henderson_",
    "billbil_kun",
    "steamdb",
    "matpiscatella",
    "digitalfoundry",
    "playstationsize",
}


def is_genuinely_hot(t: TweetItem) -> bool:
    """Detect genuinely VIRAL or fast-breaking gaming posts within the 12-hour window."""
    if is_deal_spam(t):
        return False
    if t.author_handle.lower() in TIER1_PRIMARY_BREAKERS and t.age_hours <= 1.5 and (
        t.likes >= 30 or t.views >= 10_000
    ):
        return True
    if t.age_hours <= 1.5 and (t.likes >= 60 or t.replies >= 12 or t.views_per_hour >= 8_000):
        return True
    return (
        t.views >= 50_000
        or t.views_per_hour >= 10_000
        or t.likes >= 300
        or t.replies >= 35
        or t.bookmarks >= 60
    )


# 35 curated viral gaming news, primary-source scoops, esports, indie, console & hardware channels
DEFAULT_NEWS_ACCOUNTS = [
    # Mega viral gaming news & culture
    "Dexerto",
    "IGN",
    "SynthPotato",
    "Pirat_Nation",
    "CultureCrave",
    "geoffkeighley",
    "Wario64",
    "DiscussingFilm",
    "GameSpot",
    "pcgamer",
    # Primary-source journalists, leaks & insiders
    "jasonschreier",
    "_Tom_Henderson_",
    "billbil_kun",
    "InsiderGamingIG",
    "VGC_News",
    "shinobi602",
    "stephentotilo",
    "NateTheHate2",
    "Kurakasis",
    "Okami13_",
    # Data, store backend & hardware / PC performance
    "SteamDB",
    "MatPiscatella",
    "PlaystationSize",
    "digitalfoundry",
    "Motion_Viz",
    "ParagonTweaks",
    "HardwareUnboxed",
    "ZhugeEX",
    # Franchise, console & indie / viral commentary
    "gematsu",
    "Eurogamer",
    "TezFunz2",
    "GTASixInfo",
    "HYPEX",
    "ValorLeaks",
    "ExoGhost",
]

ACTION_LABELS = {
    "REPLY": "💬 FAST REPLY (Hijack Top Comments)",
    "QUOTE_POST": "🔁 QUOTE POST (7x Weight · For You)",
    "ORIGINAL_COVERAGE": "📝 ORIGINAL COVERAGE (Native · Show More)",
}

_MD2_SPECIAL = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")
TWITTER_EPOCH_MS = 1288834974657


def _md2(text: str) -> str:
    return _MD2_SPECIAL.sub(r"\\\1", str(text))


def _md2_code(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace("`", "\\`")


def _md2_url(url: str) -> str:
    return str(url).replace("\\", "\\\\").replace(")", "\\)")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(BASE_DIR / "hot_news_advisor.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def cleanup_disk_artifacts(max_age_days: int = 14) -> None:
    """Protect VPS disk space by pruning old briefs (>14d) and stale Playwright /tmp dirs (>3h)."""
    now_ts = time.time()
    briefs_dir = BASE_DIR / "hot_briefs"
    if briefs_dir.exists():
        cutoff = now_ts - (max_age_days * 86400)
        for f in briefs_dir.glob("brief_*.md"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except Exception:
                pass

    tmp_dir = Path("/tmp")
    if tmp_dir.exists():
        stale_cutoff = now_ts - (3 * 3600)
        for p in tmp_dir.glob("playwright_chromiumdev_profile-*"):
            try:
                if p.is_dir() and p.stat().st_mtime < stale_cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass


class HotNewsDB:
    def __init__(self, db_path: Path) -> None:
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analyzed_hot_tweets (
                tweet_id TEXT PRIMARY KEY,
                author_handle TEXT NOT NULL,
                action TEXT NOT NULL,
                views INTEGER NOT NULL,
                analyzed_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def is_analyzed(self, tweet_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM analyzed_hot_tweets WHERE tweet_id = ?", (tweet_id,)
        ).fetchone()
        return row is not None

    def mark_analyzed(self, tweet_id: str, author_handle: str, action: str, views: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO analyzed_hot_tweets
                (tweet_id, author_handle, action, views, analyzed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (tweet_id, author_handle.lower(), action, views, now),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def hotness_score(t: TweetItem) -> float:
    age = max(t.age_hours, 0.15)
    return (t.views / age) + ((t.algo_weighted_score / age) * 12.0)


def select_diverse_opportunities(
    candidates: list[TweetItem],
    top_n: int = 5,
    max_per_author: int = 2,
    reply_slots: int = 2,
) -> list[tuple[TweetItem, str]]:
    """
    2-Bucket Selection with Author Diversity Cap:
    - Bucket 1 (up to `reply_slots`): freshest hot posts (<= 1.5h) hinted for FAST_REPLY.
    - Bucket 2 (remaining slots up to `top_n`): top viral posts (<= 12h) hinted for QUOTE_OR_ORIGINAL.
    - Enforces at most `max_per_author` posts per handle across the entire cycle.
    """
    selected: list[tuple[TweetItem, str]] = []
    used_ids: set[str] = set()
    author_counts: dict[str, int] = {}

    def can_take(t: TweetItem) -> bool:
        if t.tweet_id in used_ids:
            return False
        return author_counts.get(t.author_handle.lower(), 0) < max_per_author

    def take(t: TweetItem, hint: str) -> None:
        selected.append((t, hint))
        used_ids.add(t.tweet_id)
        h = t.author_handle.lower()
        author_counts[h] = author_counts.get(h, 0) + 1

    # Bucket 1: Ultra-fresh (<90m) for FAST REPLY
    fresh_sorted = sorted(
        [t for t in candidates if t.age_hours <= 1.5],
        key=hotness_score,
        reverse=True,
    )
    for t in fresh_sorted:
        if len(selected) >= min(reply_slots, top_n):
            break
        if can_take(t):
            take(t, "FAST_REPLY")

    # Bucket 2: Top viral across full window for QUOTE / ORIGINAL
    viral_sorted = sorted(candidates, key=hotness_score, reverse=True)
    for t in viral_sorted:
        if len(selected) >= top_n:
            break
        if can_take(t):
            take(t, "QUOTE_OR_ORIGINAL")

    return selected


def _snowflake_to_dt(tweet_id: str) -> datetime:
    try:
        ms = (int(tweet_id) >> 22) + TWITTER_EPOCH_MS
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _parse_metric_str(val: str) -> int:
    s = val.strip().upper().replace(",", "")
    m = re.match(r"^([\d.]+)\s*([KMB]?)$", s)
    if not m:
        return 0
    num = float(m.group(1))
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[m.group(2)]
    return int(num * mult)


async def _extract_tweets_from_dom(page: Any, handle: str) -> list[TweetItem]:
    """Universal DOM fallback extractor using Snowflake IDs & aria-label metrics."""
    raw_items = await page.evaluate(
        """() => {
        const followersEl = document.querySelector('a[href$="/verified_followers"], a[href$="/followers"]');
        const followersTxt = followersEl ? followersEl.innerText : '';
        const arts = Array.from(document.querySelectorAll('article'));
        return arts.map(art => {
            const link = Array.from(art.querySelectorAll('a[href*="/status/"]'))
                .find(a => /\\/[A-Za-z0-9_]+\\/status\\/\\d+$/.test(a.getAttribute('href') || ''));
            if (!link) return null;
            const href = link.getAttribute('href') || '';
            const grp = art.querySelector('[role="group"]');
            const aria = grp ? (grp.getAttribute('aria-label') || '') : '';
            const viewsLink = art.querySelector('a[href$="/analytics"]');
            const viewsTxt = viewsLink ? viewsLink.innerText : '';
            const hasVideo = !!art.querySelector('video, [data-testid="videoPlayer"]');
            const hasPhoto = !!art.querySelector('img[src*="pbs.twimg.com/media"]');
            const rawText = (art.innerText || '').trim();
            return { href, aria, viewsTxt, hasVideo, hasPhoto, rawText, followersTxt };
        }).filter(Boolean);
    }"""
    )

    items: list[TweetItem] = []
    for r in raw_items or []:
        m_href = re.match(r"^/([A-Za-z0-9_]+)/status/(\d+)$", r.get("href") or "")
        if not m_href:
            continue
        author, tweet_id = m_href.group(1), m_href.group(2)
        if author.lower() != handle.lower():
            continue

        aria = str(r.get("aria") or "")

        def _aria_num(word: str) -> int:
            mm = re.search(rf"([\d,]+)\s+{word}", aria, flags=re.I)
            return int(mm.group(1).replace(",", "")) if mm else 0

        replies = _aria_num("repl")
        retweets = _aria_num("repost") or _aria_num("retweet")
        likes = _aria_num("like")
        bookmarks = _aria_num("bookmark")
        views = _aria_num("view")
        if views == 0 and r.get("viewsTxt"):
            views = _parse_metric_str(str(r["viewsTxt"]).split()[0])
        if views == 0 and (likes > 0 or replies > 0):
            views = max(likes * 45, replies * 300, 1000)

        fol_txt = str(r.get("followersTxt") or "").split()[0] if r.get("followersTxt") else ""
        followers = _parse_metric_str(fol_txt)

        lines = [ln.strip() for ln in str(r.get("rawText") or "").splitlines() if ln.strip()]
        body_lines = [
            ln
            for ln in lines
            if ln.lower() != f"@{author.lower()}"
            and ln not in ("Pinned", "·", "ALT")
            and not re.match(r"^[\d.,]+[KMB]?$", ln)
        ]
        if len(body_lines) > 2:
            body_lines = body_lines[1:]
        text = " ".join(body_lines)[:400].strip()
        if not text:
            continue

        media_type = "video" if r.get("hasVideo") else ("photo" if r.get("hasPhoto") else "text")
        items.append(
            TweetItem(
                tweet_id=tweet_id,
                url=f"https://x.com/{author}/status/{tweet_id}",
                text=text,
                created_at=_snowflake_to_dt(tweet_id),
                author_handle=author,
                author_name=author,
                followers=followers,
                following=0,
                total_posts=0,
                is_verified=True,
                views=views,
                likes=likes,
                replies=replies,
                retweets=retweets,
                quotes=0,
                bookmarks=bookmarks,
                media_type=media_type,
                source_query=f"dom:@{author}",
            )
        )
    return items


async def fetch_recent_news_posts(
    cfg: Config,
    accounts: list[str],
    window_hours: float,
    include_small_spotlight: bool = True,
) -> tuple[list[TweetItem], int, TweetItem | None]:
    """
    Fetch recent posts from gaming news accounts + optional small-account viral spotlight.
    Returns: (filtered_hot_posts, raw_total_captured, best_small_breakout_or_None)
    """
    cookies, source = get_best_cookies(cfg.cookies_path)
    logger.info("Fetching %d news accounts using cookies from %s", len(accounts), source)
    bucket: dict[str, TweetItem] = {}
    small_bucket: dict[str, TweetItem] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=cfg.headless,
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
        page = await context.new_page()

        active_handle = {"name": "", "mode": "news"}

        async def on_resp(resp: Response) -> None:
            if "/graphql/" not in resp.url or resp.status != 200:
                return
            if not any(
                ep in resp.url
                for ep in ("UserOriginalsTimeline", "UserTweets", "SearchTimeline")
            ):
                return
            try:
                data = await resp.json()
                for item in _extract_tweets_from_payload(data, f"gql:{active_handle['name']}"):
                    if active_handle["mode"] == "small_search":
                        if (
                            500 <= item.followers <= 5000
                            and item.age_hours <= 36
                            and item.views >= 10_000
                            and item.vfr >= 5.0
                            and item.engagement_rate >= 0.4
                            and not is_deal_spam(item)
                        ):
                            if item.tweet_id not in small_bucket or item.views > small_bucket[item.tweet_id].views:
                                small_bucket[item.tweet_id] = item
                    elif item.author_handle.lower() == active_handle["name"].lower():
                        existing = bucket.get(item.tweet_id)
                        if existing is None or item.views > existing.views:
                            bucket[item.tweet_id] = item
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(on_resp(r)))

        try:
            for handle in accounts:
                active_handle["name"] = handle
                active_handle["mode"] = "news"
                try:
                    logger.info("Checking @%s ...", handle)
                    await page.goto(
                        f"https://x.com/{handle}",
                        wait_until="domcontentloaded",
                        timeout=25000,
                    )
                    await asyncio.sleep(3.8)
                    for item in await _extract_tweets_from_dom(page, handle):
                        if item.tweet_id not in bucket or item.views > bucket[item.tweet_id].views:
                            bucket[item.tweet_id] = item
                    await page.evaluate("window.scrollBy(0, window.innerHeight * 1.5)")
                    await asyncio.sleep(1.5)
                    for item in await _extract_tweets_from_dom(page, handle):
                        if item.tweet_id not in bucket or item.views > bucket[item.tweet_id].views:
                            bucket[item.tweet_id] = item
                except Exception as exc:
                    logger.warning("Failed scanning @%s: %s", handle, exc)

            # Lightweight Small-Account Viral Format Spotlight (1 quick search query)
            if include_small_spotlight:
                active_handle["name"] = "small_breakout"
                active_handle["mode"] = "small_search"
                try:
                    q = '(gaming OR "GTA 6" OR Steam OR indiegame) min_faves:100 -filter:retweets lang:en'
                    url = f"https://x.com/search?q={urllib.parse.quote(q)}&src=typed_query&f=top"
                    await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    await asyncio.sleep(3.5)
                    await page.evaluate("window.scrollBy(0, window.innerHeight * 1.8)")
                    await asyncio.sleep(1.5)
                except Exception as exc:
                    logger.debug("Small spotlight search skipped: %s", exc)

            fresh_cookies = await context.cookies(["https://x.com"])
            if has_auth_cookies(fresh_cookies):
                save_cookies(fresh_cookies, cfg.cookies_path)
        finally:
            await browser.close()

    raw_total = len(bucket)
    recent = [
        t for t in bucket.values()
        if t.age_hours <= window_hours and is_genuinely_hot(t)
    ]
    recent.sort(key=hotness_score, reverse=True)

    best_small: TweetItem | None = None
    if small_bucket:
        best_small = max(small_bucket.values(), key=lambda x: x.vfr)

    return recent, raw_total, best_small


async def web_research_context(query: str, api_key: str, model: str) -> str:
    """Direct OpenAI web_search_preview research (fast & reliable on datacenter VPS IPs)."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "tools": [{"type": "web_search_preview"}],
                    "input": (
                        f"Give a concise 2-sentence factual background summary for this gaming news topic: {query}"
                    ),
                },
            )
            if resp.status_code == 200:
                data = resp.json()
                text = data.get("output_text") or ""
                if not text:
                    for item in data.get("output", []):
                        for c in item.get("content", []):
                            if c.get("type") == "output_text" and c.get("text"):
                                text += c["text"] + "\n"
                return text.strip()[:700]
    except Exception as exc:
        logger.debug("OpenAI web_search error: %s", exc)
    return ""


async def call_gpt_json(
    api_key: str, model: str, system_prompt: str, user_prompt: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=40.0) as client:
        resp = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "response_format": {"type": "json_object"},
                "temperature": 0.65,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return json.loads(content)


async def analyze_and_strategize(
    tweet: TweetItem, api_key: str, model: str, slot_hint: str = "QUOTE_OR_ORIGINAL"
) -> dict[str, Any]:
    """Triage if extra web research is strictly needed, then craft an X-2026 algorithm strategy."""
    triage_sys = (
        "You are a strict gaming news triage assistant. Return JSON only: "
        '{"needs_research": bool, "research_query": str}. '
        "Set needs_research=true ONLY if the tweet is an ambiguous breaking leak, unannounced title, "
        "or short headline missing critical facts. If the tweet is self-explanatory, set needs_research=false."
    )
    triage_user = (
        f"Author: @{tweet.author_handle} | Age: {tweet.age_hours:.2f}h | Views: {tweet.views:,}\n"
        f"Tweet: {tweet.text}"
    )
    research_notes = ""
    did_research = False
    try:
        triage = await call_gpt_json(api_key, model, triage_sys, triage_user)
        if triage.get("needs_research") and triage.get("research_query"):
            q = str(triage["research_query"]).strip()
            logger.info("Running direct web research for @%s: %s", tweet.author_handle, q)
            research_notes = await web_research_context(q, api_key, model)
            did_research = bool(research_notes)
    except Exception as exc:
        logger.warning("Triage step failed: %s", exc)

    brand_niche = os.getenv(
        "BRAND_NICHE",
        "a growing English gaming X channel (breaking news, sharp takes, and zero-filler guides)",
    ).strip()

    slot_instruction = (
        "THIS POST IS IN THE FAST-REPLY BUCKET (<90m old): Strongly prefer recommended_action='REPLY' "
        "if it has active discussion and a sharp 1-2 sentence human reply can score 3/3 on Grox ReplyScorer."
        if slot_hint == "FAST_REPLY"
        else "THIS POST IS IN THE VIRAL 12H BUCKET: Prefer 'QUOTE_POST' (7x weight) or 'ORIGINAL_COVERAGE' "
        "(native post with Show More bullets & orthogonal visual) over REPLY."
    )

    strategy_sys = (
        f"You are an X.com Growth Analyst for {brand_niche}.\n"
        f"{slot_instruction}\n\n"
        "Analyze strictly through the open-source Dec 2026 xai-org/x-algorithm codebase:\n"
        "- author_cold_start.rs: Accounts <50K get a 200-view Beta-Bernoulli test (1.5% baseline) in strangers' For You feeds in the first 2 hours.\n"
        "- OONRetweetReplyFilter: Replies NEVER enter strangers' For You feeds — use REPLY only on fresh HOT posts (<90m) to hijack top comments & profile clicks (Grox ReplyScorer 0-3).\n"
        "- QUOTE_POST: Treated as an Original Post with QuoteWeight=7.0x and inherits the quoted post's SimCluster.\n"
        "- ORIGINAL_COVERAGE: Native post (ZERO outbound links to avoid NegativityDemotionOpenLinkRatio), strong hook + tight bullets for Show more (ContClickDwellTime=0.385), native video/table for PostVideoWeight=25x / CopyLink=20x, orthogonal angle to pass DPP (DppTheta=0.65).\n"
        "- Grox (oai-gemma4-26b-upa): Penalizes AI slop, hashtags, and copy-paste phrasing.\n\n"
        "STRICT HOTNESS SCORING RUBRIC (DO NOT INFLATE):\n"
        "- 8.5-10.0 (Tier S): Massive breaking news, major leak, viral drama, shocking benchmark, or huge announcement gamers are arguing about right now.\n"
        "- 7.5-8.4 (Tier A): Strong trending gaming topic with high reply/quote/bookmark potential right now.\n"
        "- <7.5 (Tier B/C): Routine promo, minor patch, generic clip, or lukewarm news — automatically DROPPED.\n\n"
        "HUMANIZATION RULES:\n"
        "- angle_example MUST sound like a real gamer, ZERO hashtags, ZERO AI clichés ('Did you know', 'breath of fresh air', 'standout', 'delve', 'game-changer', 'in the industry').\n"
        "- angle_example is ONLY an inspiration example (never meant for blind copy-paste).\n\n"
        "Return strict JSON (ALL VALUES IN ENGLISH ONLY):\n"
        "{\n"
        '  "algo_score": 8.5,\n'
        '  "tier": "S" | "A" | "B" | "C",\n'
        '  "recommended_action": "REPLY" | "QUOTE_POST" | "ORIGINAL_COVERAGE",\n'
        '  "repo_signals": "Short comma-separated xai-org/x-algorithm hooks (e.g. QuoteWeight 7x, author_cold_start, CopyLink 20x, Beat DPP)",\n'
        '  "algo_analysis": "1-2 concise sentences analyzing why this post scores this rating in xai-org/x-algorithm",\n'
        '  "research_summary": "1-2 concise factual sentences from extra research, or empty string if none",\n'
        '  "angle_example": "1-3 punchy humanized English sentences as an EXAMPLE angle only (zero hashtags, zero links)",\n'
        '  "media_tip": "Short visual/clip/table tip to beat DPP & boost bookmarks (or None for text reply)"\n'
        "}"
    )
    strategy_user = (
        f"HOT POST:\n"
        f"- Author: @{tweet.author_handle} ({tweet.followers:,} followers)\n"
        f"- Age: {tweet.age_hours*60:.0f} min | Views: {tweet.views:,} ({tweet.views_per_hour:,.0f}/hr)\n"
        f"- Likes: {tweet.likes:,} | Replies: {tweet.replies:,} | Reposts: {tweet.retweets:,} | Bookmarks: {tweet.bookmarks:,} | Media: {tweet.media_type}\n"
        f"- URL: {tweet.url}\n"
        f"- Text: {tweet.text}\n\n"
        f"EXTRA WEB RESEARCH:\n{research_notes or 'None.'}"
    )
    result = await call_gpt_json(api_key, model, strategy_sys, strategy_user)
    result["did_research"] = did_research
    try:
        result["algo_score"] = float(result.get("algo_score", 7.0))
    except Exception:
        result["algo_score"] = 7.0
    return result


SHORT_ACTION_TAGS = {
    "REPLY": "💬 Reply",
    "QUOTE_POST": "🔁 Quote",
    "ORIGINAL_COVERAGE": "📝 Cover",
}


def _fmt_views(v: int) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(v)


def _fmt_age(hours: float) -> str:
    mins = max(1, int(round(hours * 60)))
    if mins < 60:
        return f"{mins}m"
    return f"{hours:.1f}h"


def build_telegram_article_chunks(
    items: list[tuple[TweetItem, dict[str, Any]]],
    window_hours: float,
    small_spotlight: TweetItem | None = None,
    max_chars: int = 3850,
) -> list[tuple[str, dict[str, Any] | None]]:
    """Build a crisp, easy-to-scan Telegram MarkdownV2 summary with clickable URL buttons."""
    now_str = now_tehran().strftime("%b %d · %H:%M")
    header = (
        f"🔥 *GAMING VIRAL RADAR*  \\|  {_md2(f'Last {window_hours:g}h')}\n"
        f"_{_md2(now_str)}_  ·  ⚠️ _Examples only — rewrite in your own voice_\n"
        f"━━━━━━━━━━━━━━━━━━\n"
    )

    sections: list[str] = []
    buttons: list[dict[str, str]] = []
    num_icons = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]

    for idx, (tweet, strat) in enumerate(items, 1):
        score = float(strat.get("algo_score", 7.0))
        action = strat.get("recommended_action", "QUOTE_POST")
        short_act = SHORT_ACTION_TAGS.get(action, "🔁 Quote")
        analysis = str(strat.get("algo_analysis", "")).strip()
        if len(analysis) > 130:
            analysis = analysis[:127].rstrip() + "..."
        example = str(strat.get("angle_example", "")).strip()
        if len(example) > 220:
            example = example[:217].rstrip() + "..."

        n_icon = num_icons[idx - 1] if idx <= len(num_icons) else f"{idx}\\."
        stats = f"{_fmt_views(tweet.views)} views · {_fmt_age(tweet.age_hours)}"

        sec = (
            f"\n{n_icon} *{_md2(short_act)}*  ·  *@{_md2(tweet.author_handle)}*  \\({_md2(f'{score:.1f}/10')}\\)\n"
            f"👁️ {_md2(stats)}\n"
            f">_{_md2(analysis)}_\n"
            f"💡 `{_md2_code(example)}`\n"
        )
        sections.append(sec)

        btn_label = f"{idx}. {short_act} · @{tweet.author_handle}"
        if len(btn_label) > 34:
            btn_label = btn_label[:33] + "…"
        buttons.append({"text": btn_label, "url": tweet.url})

    if small_spotlight is not None:
        s = small_spotlight
        sp_stats = f"{_fmt_views(s.followers)} → {_fmt_views(s.views)} ({s.vfr:.1f}x)"
        sections.append(
            f"\n🌟 *Breakout Format:* @{_md2(s.author_handle)}  ·  {_md2(sp_stats)}  \\(`{_md2_code(s.media_type)}`\\)\n"
        )
        buttons.append({"text": f"🌟 Breakout · @{s.author_handle}", "url": s.url})

    # Arrange inline URL buttons cleanly: 2 per row (last odd button spans full width)
    keyboard_rows: list[list[dict[str, str]]] = [
        buttons[i : i + 2] for i in range(0, len(buttons), 2)
    ]
    reply_markup: dict[str, Any] | None = (
        {"inline_keyboard": keyboard_rows} if keyboard_rows else None
    )

    chunks: list[tuple[str, dict[str, Any] | None]] = []
    current = header
    for sec in sections:
        if len(current) + len(sec) > max_chars and current != header:
            chunks.append((current.strip(), None))
            current = f"🔥 *GAMING VIRAL RADAR \\(cont\\.\\)*\n{sec}"
        else:
            current += sec
    if current.strip():
        chunks.append((current.strip(), reply_markup))
    return chunks


def save_markdown_brief(
    items: list[tuple[TweetItem, dict[str, Any]]],
    window_hours: float,
    small_spotlight: TweetItem | None = None,
) -> Path:
    out_dir = BASE_DIR / "hot_briefs"
    out_dir.mkdir(exist_ok=True)
    ts = now_tehran().strftime("%Y%m%d_%H%M")
    path = out_dir / f"brief_{ts}.md"
    lines = [
        f"# Gaming X Viral Radar (Last {window_hours:g}h) — {now_tehran().strftime('%Y-%m-%d %H:%M IRST')}",
        "> **Reminder:** Do NOT copy-paste examples blindly. Rewrite in your own voice to pass `Grox` slop checks & `DPP` deduplication.\n",
    ]
    for idx, (t, s) in enumerate(items, 1):
        action = ACTION_LABELS.get(s.get("recommended_action", ""), s.get("recommended_action", ""))
        lines.extend(
            [
                f"## {idx}. Tier {s.get('tier', 'A')} ({s.get('algo_score', 7.0):.1f}/10) — @{t.author_handle} — {action}",
                f"- **Post:** {t.url}",
                f"- **Stats:** {t.age_hours*60:.0f}m ago | {t.views:,} views ({t.views_per_hour:,.0f}/hr) | {t.likes:,} likes | {t.replies:,} replies | {t.bookmarks:,} bookmarks",
                f"- **Repo Signals:** `{s.get('repo_signals', '')}`",
                f"- **Algorithm Analysis:** {s.get('algo_analysis', '')}",
            ]
        )
        if s.get("research_summary"):
            lines.append(f"- **Context:** {s['research_summary']}")
        lines.extend(
            [
                f"- **Example Angle (Don't Copy-Paste):**\n```text\n{s.get('angle_example', '')}\n```",
                f"- **Media Tip:** {s.get('media_tip', '')}\n",
            ]
        )
    if small_spotlight is not None:
        lines.extend(
            [
                "---",
                f"## Small-Creator Breakout Format: @{small_spotlight.author_handle}",
                f"- {small_spotlight.followers:,} followers → {small_spotlight.views:,} views ({small_spotlight.vfr:.1f}x) | {small_spotlight.media_type} | {small_spotlight.url}",
                f"- {small_spotlight.text.replace(chr(10), ' ')[:200]}\n",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


async def run_cycle(
    cfg: Config,
    db: HotNewsDB,
    accounts: list[str],
    window_hours: float,
    top_n: int,
    dry_run: bool = False,
    force: bool = False,
) -> tuple[Path | None, int]:
    """Run one scan cycle. Returns (brief_path_or_None, raw_tweets_captured)."""
    cleanup_disk_artifacts()
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is missing in .env")

    recent, raw_total, best_small = await fetch_recent_news_posts(
        cfg, accounts, window_hours=window_hours
    )
    fresh = recent if force else [t for t in recent if not db.is_analyzed(t.tweet_id)]

    console.print(
        f"[cyan]Captured {raw_total} raw tweets | {len(recent)} viral in last {window_hours:g}h[/cyan] "
        f"([green]{len(fresh)} new[/green] | model: [bold]{model}[/bold])"
    )
    if not fresh:
        return None, raw_total

    max_per_author = int(os.getenv("MAX_PER_AUTHOR", "2"))
    selected_with_hints = select_diverse_opportunities(
        fresh, top_n=top_n, max_per_author=max_per_author, reply_slots=2
    )

    analyzed_pairs: list[tuple[TweetItem, dict[str, Any]]] = []
    for t, hint in selected_with_hints:
        try:
            strat = await analyze_and_strategize(t, api_key, model, slot_hint=hint)
            analyzed_pairs.append((t, strat))
        except Exception as exc:
            logger.error("Failed analyzing tweet %s: %s", t.tweet_id, exc)

    if not analyzed_pairs:
        return None, raw_total

    min_hot_score = float(os.getenv("MIN_HOT_SCORE", "7.5"))
    analyzed_pairs.sort(key=lambda pair: float(pair[1].get("algo_score", 0.0)), reverse=True)
    hot_only = [p for p in analyzed_pairs if float(p[1].get("algo_score", 0.0)) >= min_hot_score]
    if not hot_only:
        console.print(
            f"[yellow]No genuinely hot topics met the {min_hot_score}/10 threshold this cycle.[/yellow]"
        )
        return None, raw_total
    analyzed_pairs = hot_only

    table = Table(title=f"Ranked Viral Gaming X Opportunities (Last {window_hours:g}h | Score >= {min_hot_score})")
    table.add_column("#", justify="right")
    table.add_column("Rating", style="magenta")
    table.add_column("Action", style="yellow")
    table.add_column("Account", style="cyan")
    table.add_column("Views", justify="right", style="green")
    table.add_column("Repo Signals")
    for idx, (t, s) in enumerate(analyzed_pairs, 1):
        table.add_row(
            str(idx),
            f"{s.get('tier', 'A')} ({s.get('algo_score', 7.0):.1f}/10)",
            s.get("recommended_action", ""),
            f"@{t.author_handle}",
            f"{t.views:,}",
            str(s.get("repo_signals", ""))[:45],
        )
    console.print(table)

    chunks = build_telegram_article_chunks(
        analyzed_pairs, window_hours, small_spotlight=best_small
    )
    all_sent = True
    for chunk_text, reply_markup in chunks:
        ok = await send_telegram_message(
            cfg,
            chunk_text,
            dry_run=dry_run,
            parse_mode="MarkdownV2",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
        if not ok:
            all_sent = False
        await asyncio.sleep(0.5)

    if all_sent and not dry_run:
        for t, s in analyzed_pairs:
            db.mark_analyzed(t.tweet_id, t.author_handle, s.get("recommended_action", ""), t.views)

    brief_path = save_markdown_brief(analyzed_pairs, window_hours, small_spotlight=best_small)
    console.print(f"[bold green]Saved brief to:[/bold green] {brief_path}")
    return brief_path, raw_total


def seconds_until_workday_start(start_hour: int = 9, end_hour: int = 17, end_minute: int = 30) -> float:
    """Return 0 if currently inside Tehran workday window, else seconds until next 09:00 Tehran."""
    now = now_tehran()
    start_dt = now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    end_dt = now.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
    if start_dt <= now <= end_dt:
        return 0.0
    if now < start_dt:
        return (start_dt - now).total_seconds()
    next_start = start_dt + timedelta(days=1)
    return (next_start - now).total_seconds()


async def async_main() -> None:
    parser = argparse.ArgumentParser(
        description="12-Hour Viral Gaming X Radar + Tehran Workday Scheduler + Daily Pinned To-Do"
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in Tehran workday mode")
    parser.add_argument("--send-todo", action="store_true", help="Post and auto-pin today's 5-button to-do list now")
    parser.add_argument("--quick", action="store_true", help="Quick test (first 5 channels)")
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram or mark DB")
    parser.add_argument("--force", action="store_true", help="Re-analyze even previously seen tweets")
    parser.add_argument(
        "--hours",
        type=float,
        default=float(os.getenv("HOT_WINDOW_HOURS", "12.0")),
        help="Time window in hours (default: 12.0)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=int(os.getenv("HOT_TOP_N", "5")),
        help="Top N hot posts to analyze per cycle (default: 5)",
    )
    args = parser.parse_args()

    setup_logging()
    cfg = Config()

    if args.send_todo:
        ok = await post_and_pin_daily_todo(cfg, force=True)
        console.print(
            "[bold green]Daily 5-button To-Do posted & pinned![/bold green]"
            if ok
            else "[red]Failed to post daily To-Do.[/red]"
        )
        return

    env_accounts = os.getenv("NEWS_ACCOUNTS", "").strip()
    accounts = (
        [a.strip().lstrip("@") for a in env_accounts.split(",") if a.strip()]
        if env_accounts
        else DEFAULT_NEWS_ACCOUNTS
    )
    if args.quick:
        accounts = accounts[:5]

    workday_only = os.getenv("WORKDAY_ONLY", "false").lower() == "true"
    work_start = int(os.getenv("WORK_START_HOUR", "9"))
    work_end = int(os.getenv("WORK_END_HOUR", "17"))
    workday_interval_min = int(os.getenv("WORKDAY_INTERVAL_MINUTES", "90"))

    db = HotNewsDB(BASE_DIR / "hot_news.db")
    consecutive_empty = 0

    try:
        if args.daemon:
            mode_label = (
                f"workday={work_start:02d}:00-{work_end:02d}:30 IRST"
                if workday_only
                else "24/7 (no time limit)"
            )
            console.print(
                f"[bold green]Starting Viral Gaming X Radar[/bold green] "
                f"({len(accounts)} channels | window={args.hours:g}h | {mode_label} | every {workday_interval_min}m)"
            )
            cb_task = asyncio.create_task(poll_todo_callbacks_loop(cfg))
            try:
                while True:
                    if workday_only:
                        wait_secs = seconds_until_workday_start(work_start, work_end, 30)
                        if wait_secs > 0:
                            logger.info(
                                "Outside Tehran workday (%02d:00-%02d:30 IRST). Silent night mode for %.1f min...",
                                work_start,
                                work_end,
                                wait_secs / 60.0,
                            )
                            await asyncio.sleep(min(wait_secs, 900))
                            continue

                    try:
                        await post_and_pin_daily_todo(cfg, force=False)
                        _, raw_captured = await run_cycle(
                            cfg, db, accounts, args.hours, args.top, dry_run=args.dry_run, force=args.force
                        )
                        if raw_captured == 0:
                            consecutive_empty += 1
                            if consecutive_empty == 2 and not args.dry_run:
                                await send_telegram_message(
                                    cfg,
                                    "⚠️ *X\\.com Cookie / Session Alert*\n"
                                    ">0 tweets were captured across 2 consecutive scans\\. "
                                    "Please refresh `cookies\\.json` on the VPS\\.",
                                    parse_mode="MarkdownV2",
                                )
                        else:
                            consecutive_empty = 0
                    except Exception as exc:
                        logger.exception("Cycle failed: %s", exc)

                    await asyncio.sleep(workday_interval_min * 60)
            finally:
                cb_task.cancel()
        else:
            await run_cycle(
                cfg, db, accounts, args.hours, args.top, dry_run=args.dry_run, force=args.force
            )
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(async_main())
