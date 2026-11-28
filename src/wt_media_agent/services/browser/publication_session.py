"""Capture only the scoped session that still proves the original platform UID."""
from wt_media_agent.clients.baidu.publication import BaiduPublicationClient
from wt_media_agent.clients.bilibili.identity import identify_bilibili
from wt_media_agent.services.browser.account_cookie import scoped
from wt_media_agent.services.browser.cookies import read_account_cookies
from wt_media_agent.services.browser.session import BrowserSession


def capture_verified_session(bitbrowser, profile_id, platform, expected_uid, endpoint):
    BrowserSession(endpoint)  # Reject remote or credential-bearing DevTools addresses.
    cookies = scoped(read_account_cookies(bitbrowser, profile_id, endpoint), platform)
    if not cookies:
        return None
    if platform == 'baidu':
        environment = dict(bitbrowser.read_request_environment(profile_id), cookie=cookies)
        with_identity = BaiduPublicationClient(environment)
        try:
            identity = with_identity.read_identity()
        finally:
            with_identity.close()
    else:
        from wt_media_agent.clients.bilibili.identity import fetch_nav_via_cdp
        identity = identify_bilibili(cookies, fetch_nav_via_cdp(endpoint))
    if identity.get('login_status') == 'normal' and identity.get('platform_account_id') == expected_uid:
        return cookies
    return None
