"""Unified Xiaohongshu (RED) account identity over DIRECT_API and headless BROWSER_API."""

from __future__ import annotations

from typing import Any, Mapping

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.core.errors import ProfileHttpError
from wt_media_agent.platforms.xhs.api import XhsApi
from wt_media_agent.platforms.xhs.rules import CREATOR_ME_URL, parse_xhs_creator_identity
from wt_media_agent.services.browser import cdp


def _has_web_session(cookies: list[dict[str, object]]) -> bool:
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name", "")).strip() == "web_session" and str(cookie.get("value", "")).strip():
            return True
    return False


def fetch_xhs_identity_via_cdp(devtools: str) -> dict[str, object]:
    try:
        resp = cdp.eval_fetch_json(devtools, CREATOR_ME_URL, same_origin=True)
        if resp.get("status") in (401, 403):
            return parse_xhs_creator_identity({"code": 401, "success": False})
        if resp.get("status") == 200:
            return parse_xhs_creator_identity(resp.get("json"))
    except Exception as exc:  # noqa: BLE001
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "environment_error",
            "message": f"小红书账号信息接口调用失败: {exc}",
        }
    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "environment_error",
        "message": "小红书账号信息接口暂不可用",
    }


def _identity_only(route):
    if route.request.method == "GET" and route.request.url == CREATOR_ME_URL:
        route.fallback()
    else:
        route.abort()


def _read_tab(page, timeout_ms: int = 15000) -> dict[str, object]:
    try:
        page.route("**/*", _identity_only)
        response = page.goto(CREATOR_ME_URL, wait_until="domcontentloaded", timeout=timeout_ms)
        result = parse_xhs_creator_identity(response.json() if response and response.status == 200 else None)
        return {key: result[key] for key in ("login_status", "platform_account_id")}
    finally:
        page.close()


def read_xhs_identity(
    endpoint: str,
    *,
    browser_context=None,
    browser_session_factory=BrowserSession,
    timeout_ms: int = 15000,
) -> dict[str, object]:
    if browser_context is not None:
        return _read_tab(browser_context.new_page(), timeout_ms)
    with browser_session_factory(endpoint) as session:
        return _read_tab(session.page, timeout_ms)


def identify_xhs(
    cookies: list[dict[str, object]],
    *,
    environment: Mapping[str, Any] | None = None,
    devtools: str | None = None,
    session_factory=None,
) -> dict[str, object]:
    if not _has_web_session(cookies):
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "not_logged_in",
            "message": "未读取到小红书登录凭证(web_session)",
        }
    if environment is not None:
        try:
            with XhsApi.from_environment(dict(environment, cookie=cookies), session_factory=session_factory) as api:
                direct = api.read_identity()
                if direct.get("login_status") != "environment_error" or not devtools:
                    return direct
        except ProfileHttpError:
            if not devtools:
                return {
                    "platform_account_id": "",
                    "name": "",
                    "avatar_url": "",
                    "login_status": "environment_error",
                    "message": "小红书账号信息接口请求环境不可用",
                }
    if devtools:
        return fetch_xhs_identity_via_cdp(devtools)
    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "environment_error",
        "message": "缺少可用的 Profile 请求环境或浏览器连接",
    }


__all__ = ["fetch_xhs_identity_via_cdp", "identify_xhs", "read_xhs_identity"]
