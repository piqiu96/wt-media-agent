"""Unified Baidu (Baijiahao) account identity over DIRECT_API (curl_cffi) and BROWSER_API (headless/CDP)."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.baidu.api import BaiduApi, read_identity
from wt_media_agent.platforms.baidu.rules import (
    APPINFO_URL,
    is_appinfo_url,
    parse_baidu_identity,
)
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.services.browser import cdp


def _has_bduss(cookies: list[dict[str, object]]) -> bool:
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name", "")).strip() == "BDUSS" and str(cookie.get("value", "")).strip():
            return True
    return False


def _not_logged_in_no_bduss() -> dict[str, object]:
    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "not_logged_in",
        "message": "未读取到百度登录凭证(BDUSS)",
    }


def _identity_request_only(route):
    request = route.request
    if request.method == "GET" and is_appinfo_url(request.url):
        route.fallback()
    else:
        route.abort()


def _read_identity_tab(page, timeout_ms: int = 15000) -> dict[str, object]:
    try:
        page.route("**/*", _identity_request_only)

        def fetch(url: str) -> dict[str, Any]:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                body = response.json() if response and response.status == 200 else None
            except ValueError:
                body = None
            return {
                "status": response.status if response else 0,
                "json": body,
            }

        identity = read_identity(fetch)
        return {key: identity[key] for key in ("login_status", "platform_account_id")}
    finally:
        page.close()


def read_baidu_identity(
    endpoint: str,
    *,
    browser_context=None,
    browser_session_factory=BrowserSession,
    timeout_ms: int = 15000,
) -> dict[str, object]:
    """Read live Baijiahao creator app_id through the owned Profile's Playwright context."""
    if browser_context is not None:
        return _read_identity_tab(browser_context.new_page(), timeout_ms)
    with browser_session_factory(endpoint) as session:
        return _read_identity_tab(session.page, timeout_ms)


def fetch_baidu_identity_via_cdp(devtools: str) -> dict[str, object]:
    """Fetch Baijiahao creator identity inside the owned Profile browser via CDP (BROWSER_API)."""
    try:
        creator_resp = cdp.eval_fetch_json(devtools, APPINFO_URL, same_origin=True)
        return read_identity(lambda _url: creator_resp)
    except Exception as exc:  # noqa: BLE001 - surface readable message, never leak cookie
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "environment_error",
            "message": f"百家号创作者账号接口调用失败: {exc}",
        }


def identify_baidu(
    cookies: list[dict[str, object]],
    *,
    environment: Mapping[str, Any] | None = None,
    devtools: str | None = None,
    session_factory=None,
) -> dict[str, object]:
    """Unified Baijiahao creator account check via `/builder/app/appinfo` (`app_id` only)."""
    if not _has_bduss(cookies):
        return _not_logged_in_no_bduss()

    # 1. Prefer DIRECT_API through Profile environment (proxy + fingerprint + curl_cffi) when available.
    if environment is not None:
        env_with_cookies = dict(environment, cookie=cookies)
        try:
            with BaiduApi.from_environment(env_with_cookies, session_factory=session_factory) as api:
                direct = api.read_identity()
                if direct.get("login_status") != "environment_error" or not devtools:
                    return direct
        except ProfileHttpError as exc:
            if not devtools:
                return {
                    "platform_account_id": "",
                    "name": "",
                    "avatar_url": "",
                    "login_status": "environment_error",
                    "message": f"百家号创作者账号接口调用失败: {exc}",
                }

    # 2. Fall back to BROWSER_API inside the owned Profile via CDP.
    if devtools:
        return fetch_baidu_identity_via_cdp(devtools)

    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "environment_error",
        "message": "缺少可用的 Profile 请求环境或浏览器连接",
    }


__all__ = [
    "fetch_baidu_identity_via_cdp",
    "identify_baidu",
    "parse_baidu_identity",
    "read_baidu_identity",
]
