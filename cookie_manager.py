"""Automatic cookie extraction and persistence for X.com without user prompts."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REQUIRED_COOKIE_NAMES = {"auth_token", "ct0"}
X_DOMAINS = ["x.com", ".x.com", "twitter.com", ".twitter.com"]


def _normalize_cookie(raw: dict[str, Any]) -> dict[str, Any]:
    domain = raw.get("domain", ".x.com")
    if "twitter.com" in domain:
        domain = ".x.com"
    elif not domain.startswith(".") and domain == "x.com":
        domain = ".x.com"

    cookie: dict[str, Any] = {
        "name": str(raw["name"]),
        "value": str(raw["value"]),
        "domain": domain,
        "path": raw.get("path") or "/",
        "secure": bool(raw.get("secure", True)),
        "httpOnly": bool(raw.get("httpOnly", raw.get("http_only", False))),
        "sameSite": _normalize_same_site(raw.get("sameSite")),
    }
    expires = raw.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        cookie["expires"] = float(expires)
    return cookie


def _normalize_same_site(val: Any) -> str:
    if isinstance(val, str):
        low = val.lower()
        if low in ("strict", "lax", "none"):
            return low.capitalize()
    return "Lax"


def has_auth_cookies(cookies: list[dict[str, Any]]) -> bool:
    names = {c.get("name") for c in cookies if c.get("value")}
    return REQUIRED_COOKIE_NAMES.issubset(names)


def load_saved_cookies(cookies_path: Path) -> list[dict[str, Any]]:
    if not cookies_path.exists():
        return []
    try:
        data = json.loads(cookies_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [_normalize_cookie(c) for c in data if "name" in c and "value" in c]
    except Exception as exc:
        logger.warning("Failed to read %s: %s", cookies_path, exc)
    return []


def save_cookies(cookies: list[dict[str, Any]], cookies_path: Path) -> None:
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for c in cookies:
        norm = _normalize_cookie(c)
        if any(d in norm["domain"] for d in ("x.com", "twitter.com")):
            dedup[(norm["name"], norm["domain"])] = norm
    cookies_path.write_text(
        json.dumps(list(dedup.values()), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info("Saved %d X.com cookies to %s", len(dedup), cookies_path)


def extract_from_local_browsers() -> tuple[list[dict[str, Any]], str | None]:
    """Automatically extract X.com cookies from all local browser profiles via rookiepy."""
    try:
        import rookiepy  # type: ignore
    except ImportError:
        logger.warning("rookiepy not installed; skipping automatic browser cookie extraction.")
        return [], None

    # 1. Scan all Chromium-based profiles on macOS (Default, Profile 1, Profile 2, ...)
    home = Path.home()
    chromium_roots = [
        ("chrome", home / "Library/Application Support/Google/Chrome"),
        ("brave", home / "Library/Application Support/BraveSoftware/Brave-Browser"),
        ("arc", home / "Library/Application Support/Arc/User Data"),
        ("edge", home / "Library/Application Support/Microsoft Edge"),
        ("vivaldi", home / "Library/Application Support/Vivaldi"),
        ("chromium", home / "Library/Application Support/Chromium"),
    ]

    for browser_name, root in chromium_roots:
        if not root.exists():
            continue
        for cookie_db in sorted(root.glob("*/Cookies")):
            try:
                raw_cookies = rookiepy.any_browser(str(cookie_db), domains=X_DOMAINS)
                normalized = [_normalize_cookie(c) for c in raw_cookies if c.get("value")]
                if has_auth_cookies(normalized):
                    profile_name = cookie_db.parent.name
                    logger.info(
                        "Extracted authenticated X.com cookies from %s (%s): %d cookies.",
                        browser_name,
                        profile_name,
                        len(normalized),
                    )
                    return normalized, f"{browser_name}:{profile_name}"
            except Exception as exc:
                logger.debug("Could not read %s: %s", cookie_db, exc)

    # 2. Fallback to standard rookiepy browser loaders (Firefox, Safari, etc.)
    browser_loaders = [
        ("chrome", getattr(rookiepy, "chrome", None)),
        ("arc", getattr(rookiepy, "arc", None)),
        ("brave", getattr(rookiepy, "brave", None)),
        ("edge", getattr(rookiepy, "edge", None)),
        ("firefox", getattr(rookiepy, "firefox", None)),
        ("safari", getattr(rookiepy, "safari", None)),
        ("chromium", getattr(rookiepy, "chromium", None)),
    ]

    for browser_name, loader in browser_loaders:
        if loader is None:
            continue
        try:
            raw_cookies = loader(domains=X_DOMAINS)
            normalized = [_normalize_cookie(c) for c in raw_cookies if c.get("value")]
            if has_auth_cookies(normalized):
                logger.info(
                    "Successfully extracted authenticated X.com cookies from %s (%d cookies).",
                    browser_name,
                    len(normalized),
                )
                return normalized, browser_name
        except Exception as exc:
            logger.debug("Could not extract cookies from %s: %s", browser_name, exc)

    return [], None


def get_best_cookies(cookies_path: Path) -> tuple[list[dict[str, Any]], str]:
    """Return (cookies, source_label) automatically from saved file or local browsers."""
    saved = load_saved_cookies(cookies_path)
    if has_auth_cookies(saved):
        return saved, "cookies.json"

    extracted, browser_name = extract_from_local_browsers()
    if extracted and browser_name:
        save_cookies(extracted, cookies_path)
        return extracted, f"browser:{browser_name}"

    return saved, "guest/unauthenticated"
