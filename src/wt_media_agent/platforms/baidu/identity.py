"""Unified Baidu (Baijiahao) account identity over DIRECT_API (curl_cffi) and BROWSER_API (headless/CDP)."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.baidu.api import BaiduApi, read_creator_identity, read_identity
from wt_media_agent.platforms.baidu.rules import (
    APPINFO_URL,
    is_logininfo_url,
    logininfo_url,
    matches_baidu_account,
    parse_baidu_creator_identity,
    parse_baidu_identity,
)
from wt_media_agent.services.browser import cdp
from wt_media_agent.platforms.core.errors import ProfileHttpError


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
    if request.method == "GET" and is_logininfo_url(request.url):
        route.fallback()
    else:
        route.abort()


def _read_identity_tab(page, timeout_ms: int = 15000) -> dict[str, object]:
    try:
        page.route("**/*", _identity_request_only)

        def fetch(url: str) -> dict[str, Any]:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            return {
                "status": response.status if response else 0,
                "json": response.json() if response and response.status == 200 else None,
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
    """Read live Baidu UID through the owned Profile's Playwright context (never raw urllib)."""
    if browser_context is not None:
        return _read_identity_tab(browser_context.new_page(), timeout_ms)
    with browser_session_factory(endpoint) as session:
        return _read_identity_tab(session.page, timeout_ms)


def read_baidu_creator_identity_in_page(page, *, timeout_ms: int = 15000) -> dict[str, object]:
    """Read Baijiahao creator /builder/app/appinfo using an owned Playwright page's request context."""
    response = page.request.get(APPINFO_URL, max_redirects=0, timeout=timeout_ms)
    try:
        payload = response.json() if response.status == 200 else None
    except ValueError:
        payload = None
    return read_creator_identity(lambda _url: {"status": response.status, "json": payload})


def fetch_baidu_identity_via_cdp(devtools: str, *, creator_first: bool = True) -> dict[str, object]:
    """Fetch Baidu identity inside the owned Profile browser via CDP (BROWSER_API, inherits proxy/TLS)."""
    creator_result: dict[str, object] | None = None
    if creator_first:
        try:
            creator_resp = cdp.eval_fetch_json(devtools, APPINFO_URL, same_origin=True)
            creator_result = read_creator_identity(lambda _url: creator_resp)
            if creator_result.get("login_status") == "normal" and creator_result.get("platform_account_id"):
                return creator_result
            if creator_result.get("login_status") in ("expired", "not_logged_in"):
                return creator_result
        except Exception:  # noqa: BLE001 - fall back to logininfo inside same Profile
            creator_result = None
    try:
        login_resp = cdp.eval_fetch_json(devtools, logininfo_url(), same_origin=True)
        return read_identity(lambda _url: login_resp)
    except Exception as exc:  # noqa: BLE001 - surface readable message, never leak cookie
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "environment_error",
            "message": f"百度账号信息接口调用失败: {exc}",
        }


def identify_baidu(
    cookies: list[dict[str, object]],
    *,
    environment: Mapping[str, Any] | None = None,
    devtools: str | None = None,
    creator_first: bool = True,
    session_factory=None,
) -> dict[str, object]:
    """Unified Baidu account check: DIRECT_API (Profile proxy + curl_cffi) or BROWSER_API (CDP).

    Never uses raw urllib.request or host IP without Profile environment.
    """
    if not _has_bduss(cookies):
        return _not_logged_in_no_bduss()

    # 1. Prefer DIRECT_API through Profile environment (proxy + fingerprint + curl_cffi) when available.
    if environment is not None:
        env_with_cookies = dict(environment, cookie=cookies)
        try:
            with BaiduApi.from_environment(env_with_cookies, session_factory=session_factory) as api:
                if creator_first:
                    creator = api.read_creator_identity()
                    if creator.get("login_status") == "normal" and creator.get("platform_account_id"):
                        return creator
                    if creator.get("login_status") in ("expired", "not_logged_in"):
                        return creator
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
                    "message": f"百度账号信息接口调用失败: {exc}",
                }

    # 2. Fall back to BROWSER_API inside the owned Profile via CDP.
    if devtools:
        return fetch_baidu_identity_via_cdp(devtools, creator_first=creator_first)

    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "environment_error",
        "message": "缺少可用的 Profile 请求环境或浏览器连接",
    }


def verify_baidu_owner(identity: Mapping[str, object], expected_uid: str, *, creator_fetcher=None) -> bool:
    """Confirm live Baidu identity matches expected_uid (supports both creator app_id and legacy userid)."""
    if identity.get("login_status") != "normal":
        return False
    if matches_baidu_account(identity, expected_uid):
        return True
    if creator_fetcher is not None:
        try:
            creator = creator_fetcher()
        except Exception:  # noqa: BLE001
            return False
        if isinstance(creator, dict) and creator.get("login_status") == "normal":
            legacy = str(creator.get("legacy_uid") or "")
            primary = str(identity.get("platform_account_id") or "")
            if matches_baidu_account(creator, expected_uid) and (not legacy or not primary or legacy == primary):
                return True
    return False


__all__ = [
    "fetch_baidu_identity_via_cdp",
    "identify_baidu",
    "matches_baidu_account",
    "parse_baidu_creator_identity",
    "parse_baidu_identity",
    "read_baidu_creator_identity_in_page",
    "read_baidu_identity",
    "verify_baidu_owner",
]
