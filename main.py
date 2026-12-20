"""CLI & Daemon entry point for X Gaming Viral Monitor + Telegram Bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from config import Config
from cookie_manager import get_best_cookies, has_auth_cookies
from storage import MonitorDB
from telegram_notifier import format_alert_html, send_telegram_message
from viral_detector import ViralAlert, evaluate_tweet
from x_collector import XCollector

console = Console()


def setup_logging(log_path: Path) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


async def run_scan_cycle(
    cfg: Config, db: MonitorDB, dry_run: bool = False, quick: bool = False
) -> int:
    collector = XCollector(cfg)
    tweets, cookie_source = await collector.scan_all(
        max_queries=1 if quick else None,
        include_accounts=not quick,
    )
    console.print(
        f"[cyan]Collected {len(tweets)} unique tweets[/cyan] (auth source: [bold]{cookie_source}[/bold])"
    )

    alerts: list[tuple[ViralAlert, dict]] = []
    for tweet in tweets:
        alert = evaluate_tweet(tweet, cfg)
        is_breakout = alert is not None
        state = db.record_tweet(
            tweet_id=tweet.tweet_id,
            author_handle=tweet.author_handle,
            display_name=tweet.author_name,
            followers=tweet.followers,
            views=tweet.views,
            vfr=tweet.vfr,
            is_breakout=is_breakout,
            created_at_iso=tweet.created_at.isoformat(),
        )
        if alert is not None and state["should_alert"]:
            alerts.append((alert, state))

    # Sort highest-priority breakouts first
    alerts.sort(key=lambda pair: pair[0].priority_score, reverse=True)

    if alerts:
        table = Table(title=f"Detected {len(alerts)} Viral / Breakout Gaming Posts")
        table.add_column("Tier", style="magenta")
        table.add_column("Account", style="cyan")
        table.add_column("Followers", justify="right")
        table.add_column("Views", justify="right", style="green")
        table.add_column("VFR", justify="right", style="yellow")
        table.add_column("Media")
        for alert, _ in alerts[:20]:
            t = alert.tweet
            table.add_row(
                alert.tier,
                f"@{t.author_handle}",
                f"{t.followers:,}",
                f"{t.views:,}",
                f"{t.vfr:.1f}x",
                t.media_type,
            )
        console.print(table)

    sent_count = 0
    for alert, state in alerts:
        msg = format_alert_html(
            alert,
            breakout_count=state["breakout_count"],
            is_surge=state["is_surge_realert"],
        )
        ok = await send_telegram_message(cfg, msg, dry_run=dry_run)
        if ok:
            if not dry_run:
                db.mark_alerted(alert.tweet.tweet_id, alert.tweet.views)
            sent_count += 1
            await asyncio.sleep(0.6)  # Respect Telegram rate limits

    console.print(f"[green]Cycle complete: {sent_count} alerts processed.[/green]")
    return sent_count


async def async_main() -> None:
    parser = argparse.ArgumentParser(description="X.com Gaming Viral Monitor & Telegram Alerter")
    parser.add_argument("--once", action="store_true", help="Run one full scan cycle and exit")
    parser.add_argument("--quick", action="store_true", help="Quick scan (1 search query only)")
    parser.add_argument("--daemon", action="store_true", help="Run continuously on interval")
    parser.add_argument("--dry-run", action="store_true", help="Print alerts without sending to Telegram")
    parser.add_argument("--test-cookies", action="store_true", help="Test automatic cookie extraction")
    parser.add_argument("--test-telegram", action="store_true", help="Send a test message to Telegram")
    parser.add_argument("--login", action="store_true", help="Interactive browser login to save cookies.json")
    args = parser.parse_args()

    cfg = Config()
    setup_logging(cfg.log_path)

    if args.test_cookies:
        cookies, source = get_best_cookies(cfg.cookies_path)
        authed = has_auth_cookies(cookies)
        console.print(
            f"Cookie Source: [bold]{source}[/bold] | Count: {len(cookies)} | Authenticated: [{'green' if authed else 'red'}]{authed}[/]"
        )
        return

    if args.test_telegram:
        ok = await send_telegram_message(
            cfg,
            "✅ <b>X Gaming Viral Monitor</b> با موفقیت به تلگرام متصل شد!\n"
            "از این لحظه اکانت‌های گیمینگ وایرال (به‌ویژه اکانت‌های کوچک با ویوی بالا) اینجا گزارش می‌شوند.",
            dry_run=args.dry_run,
        )
        console.print(f"Telegram test: {'[green]SUCCESS[/green]' if ok else '[red]FAILED[/red]'}")
        return

    if args.login:
        collector = XCollector(cfg)
        ok = await collector.interactive_login()
        console.print(
            "[green]Login successful! cookies.json saved.[/green]"
            if ok
            else "[red]Login timed out.[/red]"
        )
        return

    db = MonitorDB(cfg.db_path)
    try:
        if args.daemon:
            console.print(
                f"[bold green]Starting X Gaming Monitor daemon[/bold green] "
                f"(interval: {cfg.scan_interval_minutes} min)..."
            )
            while True:
                try:
                    await run_scan_cycle(cfg, db, dry_run=args.dry_run, quick=args.quick)
                except Exception as exc:
                    logging.exception("Scan cycle failed: %s", exc)
                await asyncio.sleep(cfg.scan_interval_minutes * 60)
        else:
            await run_scan_cycle(cfg, db, dry_run=args.dry_run, quick=args.quick)
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(async_main())
