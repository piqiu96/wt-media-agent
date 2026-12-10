"""Single source of truth for registered platforms, metadata, and verified session capture."""

from __future__ import annotations

from wt_media_agent.drivers.browser.session import BrowserSession
from wt_media_agent.platforms.baidu.adapter import BAIDU_ENTRY
from wt_media_agent.platforms.baidu.api import BaiduPublicationClient
from wt_media_agent.platforms.baidu.identity import verify_baidu_owner
from wt_media_agent.platforms.bilibili.adapter import BILIBILI_ENTRY
from wt_media_agent.platforms.bilibili.identity import fetch_nav_via_cdp, identify_bilibili
from wt_media_agent.platforms.xhs.adapter import XHS_ENTRY
from wt_media_agent.platforms.xhs.identity import fetch_xhs_identity_via_cdp
from wt_media_agent.platforms.core.contracts import PlatformManifest
from wt_media_agent.platforms.core.registry import PlatformEntry, PlatformRegistry
from wt_media_agent.services.browser.account_cookie import scoped
from wt_media_agent.services.browser.cookies import read_account_cookies

# Lightweight manifest for unimplemented platforms (login URL & cookie scope only).
DOUYIN_MANIFEST = PlatformManifest(
    platform_id="douyin",
    cookie_domains=("douyin.com",),
    login_url="https://www.douyin.com/",
)
DOUYIN_ENTRY = PlatformEntry(manifest=DOUYIN_MANIFEST)


def default_registry() -> PlatformRegistry:
    registry = PlatformRegistry()
    registry.register(BAIDU_ENTRY)
    registry.register(BILIBILI_ENTRY)
    registry.register(XHS_ENTRY)
    registry.register(DOUYIN_ENTRY)
    return registry


_DEFAULT_REGISTRY = default_registry()

LOGIN_URLS: dict[str, str] = {
    pid: _DEFAULT_REGISTRY.login_url(pid) for pid in _DEFAULT_REGISTRY.platform_ids()
}
COOKIE_DOMAINS: dict[str, tuple[str, ...]] = {
    pid: _DEFAULT_REGISTRY.cookie_domains(pid) for pid in _DEFAULT_REGISTRY.platform_ids()
}


def login_url(platform: str) -> str:
    """Return the login-verification URL for `platform`, or raise ValueError."""
    return _DEFAULT_REGISTRY.login_url(platform)


def identify_platform_account(platform: str, cookies: list[dict[str, object]]) -> dict[str, object]:
    """Generic fallback identity check for platforms without a full API adapter (e.g. douyin)."""
    cookie_by_name: dict[str, str] = {}
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name", "")).strip()
        value = str(cookie.get("value", "")).strip()
        if name and value:
            cookie_by_name[name] = value

    if not cookie_by_name:
        return {
            "platform_account_id": "",
            "name": "",
            "avatar_url": "",
            "login_status": "not_logged_in",
            "message": "当前窗口未读取到登录Cookie",
        }

    if platform == "bilibili":
        uid = cookie_by_name.get("DedeUserID", "").strip()
        if uid:
            return {
                "platform_account_id": uid,
                "name": "",
                "avatar_url": "",
                "login_status": "normal",
                "message": "已读取到哔哩哔哩账号UID",
            }

    return {
        "platform_account_id": "",
        "name": "",
        "avatar_url": "",
        "login_status": "environment_error",
        "message": "当前平台暂未读取到可确认的平台账号UID",
    }


def capture_verified_session(bitbrowser, profile_id: str, platform: str, expected_uid: str, endpoint: str):
    """Capture only the scoped session that still proves the original platform UID."""
    BrowserSession(endpoint)  # Reject remote or credential-bearing DevTools addresses.
    cookies = scoped(read_account_cookies(bitbrowser, profile_id, endpoint), platform)
    if not cookies:
        return None
    if platform == "baidu":
        environment = dict(bitbrowser.read_request_environment(profile_id), cookie=cookies)
        with_identity = BaiduPublicationClient(environment)
        try:
            identity = with_identity.read_identity()
            if verify_baidu_owner(identity, expected_uid, creator_fetcher=with_identity.read_creator_identity):
                return cookies
            return None
        finally:
            with_identity.close()
    elif platform == "xhs":
        identity = fetch_xhs_identity_via_cdp(endpoint)
    else:
        identity = identify_bilibili(cookies, fetch_nav_via_cdp(endpoint))
    if identity.get("login_status") == "normal" and identity.get("platform_account_id") == expected_uid:
        return cookies
    return None


__all__ = [
    "COOKIE_DOMAINS",
    "DOUYIN_ENTRY",
    "DOUYIN_MANIFEST",
    "LOGIN_URLS",
    "capture_verified_session",
    "default_registry",
    "identify_platform_account",
    "login_url",
]
