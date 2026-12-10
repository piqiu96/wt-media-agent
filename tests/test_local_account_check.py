from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.local_api.server import LocalApiServer
from wt_media_agent.drivers.browser.bitbrowser import BitBrowserClient, BitBrowserResponseError


class CookieClient:
    def __init__(self, cookies: list[dict[str, object]]) -> None:
        self.cookies = cookies
        self.opened: list[str] = []

    def open_profile(self, profile_id: str) -> None:
        self.opened.append(profile_id)

    def is_profile_closed(self, profile_id: str) -> bool:
        return False

    def current_profile_endpoint(self, profile_id: str) -> str:
        return "localhost:9222"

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
    def is_profile_closed(self, profile_id: str) -> bool:
        raise BitBrowserResponseError("upstream unavailable")


class LocalAccountCheckTests(unittest.TestCase):
    def setUp(self):
        self.live = mock.patch("wt_media_agent.services.browser.cdp.read_live_cookies", return_value=[]).start()
        self.addCleanup(mock.patch.stopall)
        self.nav = mock.patch("wt_media_agent.platforms.bilibili.identity.fetch_nav_via_cdp", return_value={"code":0,"data":{"mid":293793435,"uname":"测试用户","face":"http://avatar","isLogin":True}}).start()

    def test_bilibili_nav_data_fills_name_and_avatar(self) -> None:
        from wt_media_agent.platforms.bilibili.identity import identify_bilibili

        cookies = [
            {"name": "DedeUserID", "value": "293793435"},
            {"name": "SESSDATA", "value": "secret-session"},
        ]
        nav = {"code": 0, "data": {"mid": 293793435, "uname": "测试用户", "face": "http://avatar", "isLogin": True}}

        result = identify_bilibili(cookies, nav_data=nav)

        self.assertEqual(result["platform_account_id"], "293793435")
        self.assertEqual(result["name"], "测试用户")
        self.assertEqual(result["avatar_url"], "http://avatar")
        self.assertEqual(result["login_status"], "normal")
        self.assertNotIn("secret-session", str(result))

    def test_saved_cookie_alone_never_proves_login(self):
        from wt_media_agent.platforms.bilibili.identity import identify_bilibili
        result=identify_bilibili([{"name":"DedeUserID","value":"37069716"}], None)
        self.assertEqual(result["login_status"],"environment_error")
        self.assertEqual(result["platform_account_id"],"")

    def test_live_platform_uid_wins_over_stale_cookie(self):
        self.live.return_value=[{"name":"DedeUserID","value":"37069716"}]
        server=LocalApiServer(LocalAgentState(),bitbrowser=CookieClient([]))
        status,payload=server.account_check_response({"profile_id":"profile-1","platform":"bilibili"})
        self.assertEqual(status,200)
        self.assertEqual(payload["data"]["platform_account_id"],"293793435")

    def test_closed_profile_is_opened_headless_and_released_after_check(self):
        transport = mock.Mock(side_effect=lambda url, *_: {
            "success": True,
            "data": {"http": "127.0.0.1:9222"} if url.endswith("/browser/open") else {},
        })
        client = BitBrowserClient("http://127.0.0.1:54345", transport=transport)
        server = LocalApiServer(LocalAgentState(), bitbrowser=client)

        with mock.patch.object(client, "close_profile_verified", return_value=True) as close:
            status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "bilibili"})

        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["login_status"], "normal")
        opens = [call.args[1] for call in transport.call_args_list if call.args[0].endswith("/browser/open")]
        self.assertEqual(opens, [{"id": "profile-1", "args": ["--headless"], "ignoreDefaultUrls": True}])
        self.nav.assert_called_once_with("127.0.0.1:9222")
        close.assert_called_once_with("profile-1", "127.0.0.1:9222", owned_only=True)

    def test_existing_manual_profile_is_read_without_opening_or_closing_it(self):
        transport = mock.Mock(return_value={"success": True, "data": {"profile-1": 9222}})
        client = BitBrowserClient("http://127.0.0.1:54345", transport=transport)
        server = LocalApiServer(LocalAgentState(), bitbrowser=client)

        status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "bilibili"})

        self.assertEqual(status, 200, payload)
        self.assertTrue(all(call.args[0].endswith("/browser/ports") for call in transport.call_args_list))
        self.nav.assert_called_once_with("127.0.0.1:9222")

    def test_closed_profile_is_released_even_if_live_cookie_read_fails(self):
        self.live.side_effect = RuntimeError("CDP unavailable")
        client = mock.Mock()
        client.is_profile_closed.return_value = True
        client.open_profile_for_check.return_value = "127.0.0.1:9222"
        client.close_profile_verified.return_value = True
        server = LocalApiServer(LocalAgentState(), bitbrowser=client)

        status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "bilibili"})

        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "account_check_live_read_failed")
        client.close_profile_verified.assert_called_once_with("profile-1", "127.0.0.1:9222", owned_only=True)

    def test_live_read_failure_never_uses_saved_cookie(self):
        self.live.side_effect=RuntimeError("CDP unavailable")
        client=CookieClient([{"name":"DedeUserID","value":"37069716"}])
        client.read_cookies=mock.Mock(side_effect=AssertionError("saved fallback forbidden"))
        status,payload=LocalApiServer(LocalAgentState(),bitbrowser=client).account_check_response({"profile_id":"profile-1","platform":"bilibili"})
        self.assertEqual(status,502)
        self.assertEqual(payload["error"]["code"],"account_check_live_read_failed")
        client.read_cookies.assert_not_called()

    def test_expected_uid_mismatch_returns_account_mismatch(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([{"name": "DedeUserID", "value": "293793435"}]))

        status, payload = server.account_check_response({
            "profile_id": "profile-1",
            "platform": "bilibili",
            "expected_platform_account_id": "999",
        })

        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["login_status"], "account_mismatch")

    def test_unknown_platform_identity_is_not_success(self) -> None:
        self.live.return_value=[{"name":"passport_csrf_token","value":"secret"}]
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([{"name": "passport_csrf_token", "value": "secret"}]))

        status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "douyin"})

        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "account_check_platform_unavailable")

    def test_baidu_identifies_via_creator_appinfo_with_legacy_uid(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([{"name": "BDUSS", "value": "real-bduss"}]))
        self.live.return_value = [{"name": "BDUSS", "value": "real-bduss"}]
        appinfo_resp = {
            "status": 200,
            "json": {
                "errno": 0,
                "data": {
                    "user": {
                        "app_id": "1847291038471234",
                        "user_id": "6572476037",
                        "name": "阿邱科技",
                        "avatar": "https://pic.rmb.bdstatic.com/creator.jpg",
                    }
                },
            },
        }
        with mock.patch("wt_media_agent.platforms.baidu.identity.cdp.eval_fetch_json", return_value=appinfo_resp) as cdp_fetch:
            status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "baidu"})

        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["platform_account_id"], "1847291038471234")
        self.assertEqual(payload["data"]["legacy_uid"], "6572476037")
        self.assertEqual(payload["data"]["name"], "阿邱科技")
        self.assertEqual(payload["data"]["avatar_url"], "https://pic.rmb.bdstatic.com/creator.jpg")
        self.assertEqual(payload["data"]["login_status"], "normal")
        cdp_fetch.assert_called_once()

    def test_baidu_identifies_via_logininfo_fallback_when_appinfo_unavailable(self) -> None:
        logininfo_resp = {
            "status": 200,
            "json": {
                "status": {"code": 0, "msg": ""},
                "data": {"user": {"user_id": 6572476037, "user_name": "你阿邱爷", "portrait": "abc123", "is_login": 1}},
            },
        }
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([{"name": "BDUSS", "value": "real-bduss"}]))

        self.live.return_value = [{"name": "BDUSS", "value": "real-bduss"}]
        with mock.patch(
            "wt_media_agent.platforms.baidu.identity.cdp.eval_fetch_json",
            side_effect=[{"status": 500, "json": None}, logininfo_resp],
        ):
            status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "baidu"})

        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["platform_account_id"], "6572476037")
        self.assertEqual(payload["data"]["name"], "你阿邱爷")
        self.assertEqual(payload["data"]["login_status"], "normal")
        self.assertIn("avatar_url", payload["data"])

    def test_baidu_without_bduss_is_not_logged_in(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=CookieClient([{"name": "PSTM", "value": "17"}]))
        with mock.patch("wt_media_agent.platforms.baidu.identity.cdp.eval_fetch_json") as cdp_fetch:
            status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "baidu"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["login_status"], "not_logged_in")
        cdp_fetch.assert_not_called()

    def test_bitbrowser_failure_is_mapped_without_cookie_payload(self) -> None:
        server = LocalApiServer(LocalAgentState(), bitbrowser=ErrorClient([]))

        status, payload = server.account_check_response({"profile_id": "profile-1", "platform": "bilibili"})

        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "bitbrowser_response_error")


if __name__ == "__main__":
    unittest.main()
