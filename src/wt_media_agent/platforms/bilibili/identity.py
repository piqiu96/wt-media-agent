"""Unified Bilibili account identity over DIRECT_API (curl_cffi) and BROWSER_API (headless/CDP)."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.bilibili.api import BilibiliApi
from wt_media_agent.platforms.bilibili.rules import NAV_URL, identify_bilibili
from wt_media_agent.services.browser import cdp
from wt_media_agent.services.browser.http import ProfileHttpError


def fetch_nav_via_cdp(devtools: str) -> dict[str, object] | None:
    """Fetch Bilibili nav (mid/uname/face) from inside the page to bypass risk control."""
    try:
        nav = cdp.eval_fetch_json(devtools, NAV_URL, same_origin=True)
        if nav.get("status") == 200:
            return nav.get("json") or {}
    except Exception:  # noqa: BLE001 - best-effort, never block identification
        pass
    return None


def _identity_only(route):
    if route.request.method == "GET" and route.request.url == NAV_URL:
        route.fallback()
    else:
        route.abort()


def _read_tab(page) -> dict[str, object]:
    try:
        page.route("**/*", _identity_only)
        response = page.goto(NAV_URL, wait_until="domcontentloaded", timeout=15000)
        result = identify_bilibili([], response.json() if response and response.status == 200 else None)
        return {key: result[key] for key in ("login_status", "platform_account_id")}
    finally:
        page.close()


def read_bilibili_identity(endpoint: str, *, browser_context=None, browser_session_factory=BrowserSession) -> dict[str, object]:
    """Read live Bilibili UID through the owned Profile; never infer from cookies."""
    if browser_context is not None:
        return _read_tab(browser_context.new_page())
    with browser_session_factory(endpoint) as session:
        return _read_tab(session.page)


def identify_bilibili_account(
    cookies: list[dict[str, object]],
    *,
    environment: Mapping[str, Any] | None = None,
    devtools: str | None = None,
    session_factory=None,
) -> dict[str, object]:
    """Unified Bilibili account check: DIRECT_API (Profile proxy) -> BROWSER_API (CDP)."""
    if environment is not None and not devtools:
        try:
            with BilibiliApi.from_environment(dict(environment, cookie=cookies), session_factory=session_factory) as api:
                result = api.read_identity()
                if result.get("login_status") != "environment_error":
                    return result
        except ProfileHttpError:
            pass
    if devtools:
        return identify_bilibili(cookies, fetch_nav_via_cdp(devtools))
    return identify_bilibili(cookies, None)


__all__ = [
    "NAV_URL",
    "fetch_nav_via_cdp",
    "identify_bilibili",
    "identify_bilibili_account",
    "read_bilibili_identity",
]
