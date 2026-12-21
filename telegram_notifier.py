"""Telegram Bot API notifier with rich HTML formatting and dry-run support."""

from __future__ import annotations

import html
import logging

import httpx

from config import Config
from viral_detector import ViralAlert

logger = logging.getLogger(__name__)

TIER_BADGES = {
    "SMALL_BREAKOUT": "🔥 شکار اکانت کوچک وایرال (500-5K)",
    "GROWING_BREAKOUT": "⚡ اکانت در حال رشد وایرال (5K-10K)",
    "LARGE_VIRAL": "🚀 ترند اکانت بزرگ گیمینگ (10K+)",
}

MEDIA_LABELS = {
    "video": "🎬 ویدیو نیتیو",
    "gif": "🎞️ GIF",
    "photo": "🖼️ تصویر",
    "text": "📝 متن",
}


def format_alert_html(
    alert: ViralAlert,
    breakout_count: int = 1,
    is_surge: bool = False,
) -> str:
    t = alert.tweet
    badge = TIER_BADGES.get(alert.tier, "🔥 ترند گیمینگ")
    if is_surge:
        badge = f"📈 انفجار مجدد (5×) | {badge}"

    verified = " ✅" if t.is_verified else ""
    media_label = MEDIA_LABELS.get(t.media_type, "📝 متن")
    snippet = t.text.strip().replace("\n", " ")
    if len(snippet) > 260:
        snippet = snippet[:257] + "..."

    active_note = (
        f"\n🏆 <b>اکانت پرکار و مستعد:</b> تا الان {breakout_count} پست وایرال داشته!"
        if breakout_count >= 2
        else ""
    )

    return (
        f"<b>{html.escape(badge)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>{html.escape(t.author_name)}</b>{verified} "
        f"(<a href=\"https://x.com/{html.escape(t.author_handle)}\">@{html.escape(t.author_handle)}</a>)\n"
        f"👥 فالوور: <b>{t.followers:,}</b> | 📊 کل پست‌ها: {t.total_posts:,}\n"
        f"👁️ ویو: <b>{t.views:,}</b> (<b>{t.vfr:.1f}×</b> فالوورها)\n"
        f"⚡ سرعت: <b>{t.views_per_hour:,.0f}</b> ویو/ساعت | ⏱️ سن پست: {t.age_hours:.1f} ساعت\n"
        f"❤️ {t.likes:,} | 💬 {t.replies:,} | 🔁 {t.retweets:,} | 🔖 {t.bookmarks:,} | {media_label}\n"
        f"📈 نرخ تعامل: {t.engagement_rate:.2f}% | امتیاز الگوریتم: {t.algo_weighted_score:,.0f}"
        f"{active_note}\n\n"
        f"📝 <i>{html.escape(snippet)}</i>\n\n"
        f"🔗 <a href=\"{html.escape(t.url)}\">مشاهده پست در X.com</a>"
    )


async def send_telegram_message(
    cfg: Config,
    text: str,
    dry_run: bool = False,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None,
    disable_web_page_preview: bool = False,
) -> bool:
    if dry_run or not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        if not dry_run:
            logger.warning(
                "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set in .env; printing alert locally."
            )
        print("\n" + "=" * 60)
        print(text)
        if reply_markup:
            print("BUTTONS:", reply_markup)
        print("=" * 60 + "\n")
        return True

    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    payload: dict = {
        "chat_id": cfg.telegram_chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": disable_web_page_preview,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                return True
            logger.error("Telegram API error %d: %s", resp.status_code, resp.text)
            return False
    except Exception as exc:
        logger.error("Failed to send Telegram alert: %s", exc)
        return False
