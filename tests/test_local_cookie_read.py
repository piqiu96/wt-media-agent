from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.local_api.server import LocalApiServer
from wt_media_agent.drivers.browser.bitbrowser import BitBrowserResponseError


class CookieClient:
    def __init__(self, cookies: list[dict[str, object]]) -> None:
        self.cookies = cookies
        self.opened: list[str] = []

    def open_profile_with_devtools(self, profile_id: str) -> str:
        self.opened.append(profile_id)
        return "127.0.0.1:1"

    def read_cookies(self, profile_id: str) -> list[dict[str, object]]:
        return self.cookies

    def scan_profiles(self):
        raise AssertionError("not used")

    def create_profile(self, config: dict[str, object]) -> str:
        raise AssertionError("not used")

    def close_profile(self, profile_id: str) -> None:
        raise AssertionError("not used")

    def update_profile(self, profile_id: str, config: dict[str, object]) -> None:
        raise AssertionError("not used")

    def delete_profile(self, profile_id: str) -> None:
        raise AssertionError("not used")


class ErrorClient(CookieClient):
    def open_profile_with_devtools(self, profile_id: str) -> str:
        raise BitBrowserResponseError("upstream unavailable")


class LocalCookieReadTests(unittest.TestCase):
    def test_cookie_read_returns_real_cookies(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([
            {"name": "DedeUserID", "value": "123456", "domain": ".bilibili.com"},
            {"name": "SESSDATA", "value": "session", "domain": ".bilibili.com"},
        ]))

        with patch("wt_media_agent.services.browser.cdp.read_live_cookies", return_value=server.bitbrowser.cookies):
            status, payload = server.cookie_read_response({"profile_id": "profile-1", "platform":"bilibili"})

        self.assertEqual(status, 200)
        self.assertEqual(len(payload["data"]["cookies"]), 2)
        self.assertTrue(server.bitbrowser.opened == ["profile-1"])

    def test_cookie_read_requires_profile_id(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([]))

        status, payload = server.cookie_read_response({})

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "cookie_read_input_invalid")

    def test_cookie_read_maps_bitbrowser_failure(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=ErrorClient([]))

        with patch("wt_media_agent.services.browser.cdp.read_live_cookies", return_value=server.bitbrowser.cookies):
            status, payload = server.cookie_read_response({"profile_id": "profile-1", "platform":"bilibili"})

        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "account_cookie_live_read_failed")


if __name__ == "__main__":
    unittest.main()
