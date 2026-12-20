"""2-Hour Hot Gaming News Advisor (100% English, Humanized Copy, Telegram MarkdownV2).

Every 2 hours (or on demand with --once):
1. Scrapes primary-source & top gaming news X channels via Playwright (UserOriginalsTimeline).
2. Filters posts published within the last HOT_WINDOW_HOURS (default: 2 hours) and ranks by velocity.
3. Uses a lightweight GPT model (gpt-4o-mini) to triage whether web research is needed, fetches context if so.
4. Generates a humanized, zero-slop English X-2026 strategy (REPLY / QUOTE_POST / ORIGINAL_COVERAGE).
5. Saves a clean Markdown brief in hot_briefs/ and sends formatted MarkdownV2 messages to Telegram.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from playwright.async_api import Response, async_playwright
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from config import BASE_DIR, Config
from cookie_manager import get_best_cookies, has_auth_cookies, save_cookies
from daily_todo import poll_todo_callbacks_loop, post_and_pin_daily_todo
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
    # Fresh scoop (<90m) from a Tier-1 primary source breaker
    if t.author_handle.lower() in TIER1_PRIMARY_BREAKERS and t.age_hours <= 1.5 and (
        t.likes >= 30 or t.views >= 10_000
    ):
        return True
    # Fast early breakout (<1h)
    if t.age_hours <= 1.0 and (t.likes >= 80 or t.replies >= 15 or t.views_per_hour >= 10_000):
        return True
    # Proven viral traction in the 12h window
    return (
        t.views >= 50_000
        or t.views_per_hour >= 10_000
        or t.likes >= 300
        or t.replies >= 35
        or t.bookmarks >= 60
    )


# 20 curated viral gaming news, primary-source scoops, data & tech channels
DEFAULT_NEWS_ACCOUNTS = [
    # High-velocity viral gaming & culture
    "Dexerto",
    "IGN",
    "SynthPotato",
    "Pirat_Nation",
    "CultureCrave",
    "geoffkeighley",
    # Primary-source journalists & leakers
    "jasonschreier",
    "_Tom_Henderson_",
    "billbil_kun",
    "InsiderGamingIG",
    "VGC_News",
    "shinobi602",
    "stephentotilo",
    # Data, store backend & hardware tech
    "SteamDB",
    "MatPiscatella",
    "PlaystationSize",
    "digitalfoundry",
    "Motion_Viz",
    "ParagonTweaks",
    # Japanese gaming & niche news
    "gematsu",
]

ACTION_LABELS = {
    "REPLY": "💬 FAST REPLY (Hijack Top Comments)",
    "QUOTE_POST": "🔁 QUOTE POST (7x Weight · For You)",
    "ORIGINAL_COVERAGE": "📝 ORIGINAL COVERAGE (Native · Show More)",
}

_MD2_SPECIAL = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


def _md2(text: str) -> str:
    """Escape text safely for Telegram MarkdownV2."""
    return _MD2_SPECIAL.sub(r"\\\1", str(text))


def _md2_code(text: str) -> str:
    """Escape text safely inside a MarkdownV2 fenced code block."""
    return str(text).replace("\\", "\\\\").replace("`", "\\`")


def _md2_url(url: str) -> str:
    """Escape URL safely inside a MarkdownV2 inline link."""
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
    """Rank breaking posts by velocity + X-algorithm-2026 weighted engagement per hour."""
    age = max(t.age_hours, 0.15)
    return (t.views / age) + ((t.algo_weighted_score / age) * 12.0)


TWITTER_EPOCH_MS = 1288834974657


def _snowflake_to_dt(tweet_id: str) -> datetime:
    """Decode exact UTC creation datetime from an X/Twitter Snowflake ID."""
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
            # Estimate conservative views when X omits view count in aria-label
            views = max(likes * 45, replies * 300, 1000)

        fol_txt = str(r.get("followersTxt") or "").split()[0] if r.get("followersTxt") else ""
        followers = _parse_metric_str(fol_txt)

        # Clean up article innerText (skip author/handle header lines & trailing counters)
        lines = [ln.strip() for ln in str(r.get("rawText") or "").splitlines() if ln.strip()]
        body_lines = [
            ln for ln in lines
            if ln.lower() != f"@{author.lower()}"
            and ln not in ("Pinned", "·", "ALT")
            and not re.match(r"^[\d.,]+[KMB]?$", ln)
        ]
        # Drop display name if it's the first line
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
) -> list[TweetItem]:
    """Fetch recent original posts from gaming news accounts via GraphQL + universal DOM fallback."""
    cookies, source = get_best_cookies(cfg.cookies_path)
    logger.info("Fetching %d news accounts using cookies from %s", len(accounts), source)
    bucket: dict[str, TweetItem] = {}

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

        active_handle = {"name": ""}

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
                for item in _extract_tweets_from_payload(data, f"news:@{active_handle['name']}"):
                    if item.author_handle.lower() == active_handle["name"].lower():
                        existing = bucket.get(item.tweet_id)
                        if existing is None or item.views > existing.views:
                            bucket[item.tweet_id] = item
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(on_resp(r)))

        try:
            for handle in accounts:
                active_handle["name"] = handle
                try:
                    logger.info("Checking @%s ...", handle)
                    await page.goto(
                        f"https://x.com/{handle}",
                        wait_until="domcontentloaded",
                        timeout=25000,
                    )
                    await asyncio.sleep(4.2)
                    for item in await _extract_tweets_from_dom(page, handle):
                        if item.tweet_id not in bucket or item.views > bucket[item.tweet_id].views:
                            bucket[item.tweet_id] = item
                    await page.evaluate("window.scrollBy(0, window.innerHeight * 1.5)")
                    await asyncio.sleep(1.8)
                    for item in await _extract_tweets_from_dom(page, handle):
                        if item.tweet_id not in bucket or item.views > bucket[item.tweet_id].views:
                            bucket[item.tweet_id] = item
                except Exception as exc:
                    logger.warning("Failed scanning @%s: %s", handle, exc)

            fresh_cookies = await context.cookies(["https://x.com"])
            if has_auth_cookies(fresh_cookies):
                save_cookies(fresh_cookies, cfg.cookies_path)
        finally:
            await browser.close()

    recent = [
        t for t in bucket.values()
        if t.age_hours <= window_hours and is_genuinely_hot(t)
    ]
    recent.sort(key=hotness_score, reverse=True)
    return recent


async def web_research_context(query: str, api_key: str, model: str) -> str:
    """Run lightweight web research via DuckDuckGo HTML, falling back to OpenAI web_search."""
    snippets: list[str] = []
    try:
        url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                raw_snippets = re.findall(
                    r'class="result__snippet"[^>]*>(.*?)</a>', resp.text, flags=re.S
                )
                for s in raw_snippets[:4]:
                    clean = html.unescape(re.sub(r"<[^>]+>", "", s)).strip()
                    if clean:
                        snippets.append(clean)
    except Exception as exc:
        logger.debug("DuckDuckGo research error: %s", exc)

    if snippets:
        return "\n".join(f"- {s}" for s in snippets)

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
        logger.debug("OpenAI web_search fallback error: %s", exc)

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
    tweet: TweetItem, api_key: str, model: str
) -> dict[str, Any]:
    """Triage if extra web research is needed, then craft a 100% English humanized X strategy."""
    triage_sys = (
        "You are a fast gaming news triage assistant. Return strict JSON: "
        '{"needs_research": bool, "research_query": str}. '
        "Set needs_research=true if the tweet is a breaking rumor, leak, interview, patch, or headline "
        "where quick factual context would make a much sharper reply or post."
    )
    triage_user = (
        f"Author: @{tweet.author_handle} ({tweet.followers:,} followers)\n"
        f"Age: {tweet.age_hours:.2f}h | Views: {tweet.views:,} | Likes: {tweet.likes:,} | Replies: {tweet.replies:,}\n"
        f"Tweet: {tweet.text}"
    )
    research_notes = ""
    did_research = False
    try:
        triage = await call_gpt_json(api_key, model, triage_sys, triage_user)
        if triage.get("needs_research") and triage.get("research_query"):
            q = str(triage["research_query"]).strip()
            logger.info("Running auto-research for @%s: %s", tweet.author_handle, q)
            research_notes = await web_research_context(q, api_key, model)
            did_research = bool(research_notes)
    except Exception as exc:
        logger.warning("Triage step failed: %s", exc)

    brand_niche = os.getenv(
        "BRAND_NICHE",
        "a brand-new English gaming X channel starting from 0 followers (breaking news, sharp takes, and zero-filler guides)",
    ).strip()

    strategy_sys = (
        f"You are an X.com 0-to-1,000 Growth Analyst for {brand_niche}.\n"
        "Analyze each candidate strictly through the open-source Dec 2026 xai-org/x-algorithm codebase:\n"
        "- author_cold_start.rs: Small accounts (<50K) get a 200-view Beta-Bernoulli test (1.5% baseline) in strangers' For You feeds during the first 2 hours. Only genuinely HOT topics pass this test!\n"
        "- OONRetweetReplyFilter: Replies NEVER enter strangers' For You feeds — use REPLY only on fresh HOT posts (<45m) to hijack top comments & profile clicks (must score 3/3 on Grox ReplyScorer).\n"
        "- QUOTE_POST: Treated as an Original Post with QuoteWeight=7.0x and inherits the quoted post's SimCluster — best for viral debates, spicy takes, or missing context.\n"
        "- ORIGINAL_COVERAGE: Native post (ZERO outbound links to avoid NegativityDemotionOpenLinkRatio), strong hook + tight bullets for Show more (ContClickDwellTime=0.385), native video/table for PostVideoWeight=25x / CopyLink=20x, orthogonal angle to pass DPP (DppTheta=0.65).\n"
        "- Grox (oai-gemma4-26b-upa): Penalizes AI slop, hashtags, and copy-paste phrasing.\n\n"
        "STRICT HOTNESS SCORING RUBRIC (DO NOT INFLATE SCORES):\n"
        "- 8.5-10.0 (Tier S): Massive breaking news, major leak, viral drama, shocking benchmark, or huge announcement gamers are arguing about right now.\n"
        "- 7.5-8.4 (Tier A): Strong trending gaming topic with high reply/quote/bookmark potential right now.\n"
        "- <7.5 (Tier B/C): Routine promo, minor patch, generic interview clip, lukewarm news, or anything NOT genuinely hot — these will be automatically DROPPED.\n\n"
        "HUMANIZATION RULES:\n"
        "- angle_example MUST sound like a real gamer, ZERO hashtags, ZERO AI clichés ('Did you know', 'breath of fresh air', 'standout', 'delve', 'game-changer', 'in the industry').\n"
        "- angle_example is ONLY an inspiration example (never meant for blind copy-paste).\n\n"
        "Return strict JSON (ALL VALUES IN ENGLISH ONLY):\n"
        "{\n"
        '  "algo_score": 8.5,\n'
        '  "tier": "S" | "A" | "B" | "C",\n'
        '  "recommended_action": "REPLY" | "QUOTE_POST" | "ORIGINAL_COVERAGE",\n'
        '  "repo_signals": "Short comma-separated xai-org/x-algorithm hooks triggered (e.g. QuoteWeight 7x, author_cold_start, CopyLink 20x, Beat DPP)",\n'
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


def build_telegram_article_chunks(
    items: list[tuple[TweetItem, dict[str, Any]]],
    window_hours: float,
    max_chars: int = 3850,
) -> list[str]:
    """Build a single cohesive, ranked Telegram MarkdownV2 article (auto-chunked only if >3850 chars)."""
    now_str = datetime.now().strftime("%b %d · %H:%M")
    header = (
        f"📰 *GAMING X HOT RADAR*  \\|  {_md2(f'Last {window_hours:g}h')}\n"
        f"🗓️ _{_md2(now_str)}_  ·  ⚙️ *Rated via* `xai-org/x-algorithm`\n"
        f">⚠️ *Do NOT copy\\-paste\\.* All angles below are *examples only* — rewrite in your own voice to pass Grox slop \\& DPP filters\\.\n"
        f"━━━━━━━━━━━━━━━━━━\n"
    )

    sections: list[str] = []
    tier_icons = {"S": "🔥", "A": "⚡", "B": "📌"}

    for idx, (tweet, strat) in enumerate(items, 1):
        score = float(strat.get("algo_score", 7.0))
        tier = str(strat.get("tier", "A")).upper()
        icon = tier_icons.get(tier, "⚡")
        action = strat.get("recommended_action", "QUOTE_POST")
        badge = ACTION_LABELS.get(action, action)
        signals = str(strat.get("repo_signals", "")).strip()
        analysis = str(strat.get("algo_analysis", "")).strip()
        research = str(strat.get("research_summary", "")).strip()
        example = str(strat.get("angle_example", "")).strip()
        media_tip = str(strat.get("media_tip", "None")).strip()

        quote_lines = [f">🧠 {_md2(analysis)}"]
        if research:
            quote_lines.append(f">🔎 {_md2(research)}")
        blockquote = "\n".join(quote_lines)

        sec = (
            f"\n*{idx}\\. {icon} Tier {_md2(tier)} \\({_md2(f'{score:.1f}/10')}\\)*  ·  *{_md2(badge)}*\n"
            f"👤 [@{_md2(tweet.author_handle)}]({_md2_url(f'https://x.com/{tweet.author_handle}')})  ·  ⏱️ {_md2(f'{tweet.age_hours*60:.0f}m')}  ·  👁️ *{_md2(f'{tweet.views:,}')}* \\({_md2(f'{tweet.views_per_hour:,.0f}/hr')}\\)\n"
            f"❤️ {_md2(f'{tweet.likes:,}')}  ·  💬 {_md2(f'{tweet.replies:,}')}  ·  🔖 {_md2(f'{tweet.bookmarks:,}')}\n"
            f"⚙️ `{_md2_code(signals)}`\n"
            f"{blockquote}\n"
            f"💡 *Example Angle* _\\(don't copy\\-paste\\)_:\n"
            f"```\n{_md2_code(example)}\n```\n"
            f"🎨 *Media:* _{_md2(media_tip)}_  \\|  🔗 [Source Post]({_md2_url(tweet.url)})\n"
        )
        sections.append(sec)

    chunks: list[str] = []
    current = header
    for sec in sections:
        if len(current) + len(sec) > max_chars and current != header:
            chunks.append(current.strip())
            current = f"📰 *GAMING X HOT RADAR \\(cont\\.\\)*\n{sec}"
        else:
            current += sec
    if current.strip():
        chunks.append(current.strip())
    return chunks


def save_markdown_brief(
    items: list[tuple[TweetItem, dict[str, Any]]], window_hours: float
) -> Path:
    out_dir = BASE_DIR / "hot_briefs"
    out_dir.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    path = out_dir / f"brief_{ts}.md"
    lines = [
        f"# Gaming X Hot Radar (Last {window_hours:g}h) — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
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
) -> Path | None:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is missing in .env")

    recent = await fetch_recent_news_posts(cfg, accounts, window_hours=window_hours)
    fresh = recent if force else [t for t in recent if not db.is_analyzed(t.tweet_id)]

    console.print(
        f"[cyan]Found {len(recent)} posts in last {window_hours:g}h[/cyan] "
        f"([green]{len(fresh)} to analyze[/green] | model: [bold]{model}[/bold])"
    )
    if not fresh:
        return None

    selected = fresh[:top_n]
    analyzed_pairs: list[tuple[TweetItem, dict[str, Any]]] = []
    for t in selected:
        try:
            strat = await analyze_and_strategize(t, api_key, model)
            analyzed_pairs.append((t, strat))
        except Exception as exc:
            logger.error("Failed analyzing tweet %s: %s", t.tweet_id, exc)

    if not analyzed_pairs:
        return None

    # Sort by open-source algorithm opportunity rating and keep ONLY genuinely hot topics (Tier S/A >= 7.5/10)
    min_hot_score = float(os.getenv("MIN_HOT_SCORE", "7.5"))
    analyzed_pairs.sort(key=lambda pair: float(pair[1].get("algo_score", 0.0)), reverse=True)
    hot_only = [p for p in analyzed_pairs if float(p[1].get("algo_score", 0.0)) >= min_hot_score]
    if not hot_only:
        console.print(
            f"[yellow]No genuinely hot topics met the {min_hot_score}/10 threshold this cycle (skipped low-impact posts).[/yellow]"
        )
        return None
    analyzed_pairs = hot_only

    table = Table(title=f"Ranked Hot Gaming X Opportunities (Last {window_hours:g}h | Score >= {min_hot_score})")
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

    chunks = build_telegram_article_chunks(analyzed_pairs, window_hours)
    all_sent = True
    for chunk in chunks:
        ok = await send_telegram_message(
            cfg, chunk, dry_run=dry_run, parse_mode="MarkdownV2"
        )
        if not ok:
            all_sent = False
        await asyncio.sleep(0.5)

    if all_sent and not dry_run:
        for t, s in analyzed_pairs:
            db.mark_analyzed(t.tweet_id, t.author_handle, s.get("recommended_action", ""), t.views)

    brief_path = save_markdown_brief(analyzed_pairs, window_hours)
    console.print(f"[bold green]Saved brief to:[/bold green] {brief_path}")
    return brief_path


async def async_main() -> None:
    parser = argparse.ArgumentParser(
        description="2-Hour Gaming X Hot Radar (Open-Source Algorithm Rated Telegram Article + Daily Pinned To-Do)"
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--daemon", action="store_true", help="Run every 2h + daily pinned to-do + live buttons")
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

    interval_hours = float(os.getenv("HOT_INTERVAL_HOURS", "2.0"))
    db = HotNewsDB(BASE_DIR / "hot_news.db")

    try:
        if args.daemon:
            console.print(
                f"[bold green]Starting 2-Hour Gaming X Hot Radar + Daily Pinned To-Do[/bold green] "
                f"(every {interval_hours:g}h | window={args.hours:g}h | model={os.getenv('OPENAI_MODEL', 'gpt-4o-mini')})"
            )
            cb_task = asyncio.create_task(poll_todo_callbacks_loop(cfg))
            try:
                while True:
                    try:
                        await post_and_pin_daily_todo(cfg, force=False)
                        await run_cycle(
                            cfg, db, accounts, args.hours, args.top, dry_run=args.dry_run, force=args.force
                        )
                    except Exception as exc:
                        logger.exception("Cycle failed: %s", exc)
                    await asyncio.sleep(interval_hours * 3600)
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
