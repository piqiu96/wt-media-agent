"""Unit tests for Bilibili WBI signing, Bilibili/Baidu comment & interaction APIs, and API-first InteractionLoop."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wt_media_agent.platforms.baidu.api import BaiduApi
from wt_media_agent.platforms.baidu.interaction import BaiduApiInteractionDriver
from wt_media_agent.platforms.bilibili.api import BilibiliApi
from wt_media_agent.platforms.bilibili.interaction import BilibiliApiInteractionDriver
from wt_media_agent.platforms.bilibili.wbi import WbiKeyCache, extract_wbi_keys, mixin_key, sign_wbi_params
from wt_media_agent.platforms.core.errors import InteractionBrowserError, PlatformApiError
from wt_media_agent.platforms.registry import COOKIE_DOMAINS, default_registry
from wt_media_agent.runner.interaction import InteractionLoop
from wt_media_agent.runner.interaction_steps import comment_snapshot
from wt_media_agent.runtime.profile_operation import ProfileOperations
from wt_media_agent.services.browser import account_cookie
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.interaction import InteractionStore
from wt_media_agent.storage.migration import apply_migrations
from wt_media_agent.storage.profile_admission import COMMENT_SYNC, INTERACTION


class FakeTransport:
    def __init__(self, *, get_handler=None, post_handler=None, cookies=None) -> None:
        self.get_handler = get_handler or (lambda url, headers: {"status": 200, "json": {}})
        self.post_handler = post_handler or (lambda url, data, headers: {"status": 200, "json": {}})
        self.cookies = dict(cookies or {})
        self.gets: list[tuple[str, dict]] = []
        self.posts: list[tuple[str, dict, dict]] = []
        self.closed = False

    def get_json(self, url, *, headers=None, timeout=15.0):
        self.gets.append((url, dict(headers or {})))
        return self.get_handler(url, headers)

    def post_form(self, url, data, *, headers=None, timeout=15.0):
        self.posts.append((url, dict(data), dict(headers or {})))
        return self.post_handler(url, data, headers)

    def post_json(self, url, payload, *, headers=None, timeout=15.0):
        self.posts.append((url, dict(payload), dict(headers or {})))
        return self.post_handler(url, payload, headers)

    def cookie_value(self, name: str) -> str:
        return self.cookies.get(name, "")

    def close(self) -> None:
        self.closed = True


class WbiSigningTests(unittest.TestCase):
    def test_wbi_mixin_and_signing_is_deterministic_and_strips_forbidden_chars(self):
        img = "7cd084941338484aae1ad9425b84077c"
        sub = "4932caff0ff746eab6f01bf08b70ac45"
        self.assertEqual(mixin_key(img, sub), "ea1db124af3c7062474693fa704f4ff8")
        signed = sign_wbi_params({"foo": "114", "bar": "514!", "baz": "1919*"}, img, sub, wts=1702204169)
        self.assertEqual(signed["bar"], "514")
        self.assertEqual(signed["baz"], "1919")
        self.assertEqual(signed["wts"], "1702204169")
        self.assertEqual(len(signed["w_rid"]), 32)
        self.assertEqual(
            signed["w_rid"],
            sign_wbi_params({"baz": "1919", "foo": "114", "bar": "514"}, img, sub, wts=1702204169)["w_rid"],
        )

    def test_extract_wbi_keys_and_ttl_cache(self):
        nav = {
            "code": 0,
            "data": {
                "wbi_img": {
                    "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                    "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                }
            },
        }
        keys = extract_wbi_keys(nav)
        self.assertEqual(keys, ("7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45"))
        cache = WbiKeyCache(ttl_seconds=10)
        clock = [100.0]
        cache.set(keys, "p1", now=lambda: clock[0])
        self.assertEqual(cache.get("p1", now=lambda: clock[0]), keys)
        clock[0] = 111.0
        self.assertIsNone(cache.get("p1", now=lambda: clock[0]))


class BilibiliInteractionApiTests(unittest.TestCase):
    def _nav_payload(self):
        return {
            "status": 200,
            "json": {
                "code": 0,
                "data": {
                    "isLogin": True,
                    "mid": 390,
                    "uname": "UP主",
                    "face": "https://i0.hdslb.com/face.jpg",
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    },
                },
            },
        }

    def test_read_comments_parses_pinned_root_and_sub_replies_into_cloud_schema(self):
        def get_handler(url, _headers):
            if "/x/web-interface/nav" in url:
                return self._nav_payload()
            if "/x/v2/reply/wbi/main" in url:
                return {
                    "status": 200,
                    "json": {
                        "code": 0,
                        "data": {
                            "top": {
                                "upper": {
                                    "rpid_str": "9001",
                                    "member": {"mid": "390", "uname": "UP主"},
                                    "content": {"message": "置顶欢迎"},
                                    "ctime": 1733800000,
                                    "rcount": 0,
                                    "replies": [],
                                }
                            },
                            "replies": [
                                {
                                    "rpid_str": "9002",
                                    "member": {"mid": "888", "uname": "观众甲"},
                                    "content": {"message": "讲得不错"},
                                    "ctime": 1733800100,
                                    "rcount": 1,
                                    "replies": [
                                        {
                                            "rpid_str": "9003",
                                            "member": {"mid": "390", "uname": "UP主"},
                                            "content": {"message": "谢谢支持"},
                                            "ctime": 1733800200,
                                        }
                                    ],
                                }
                            ],
                            "cursor": {"is_end": True, "pagination_reply": {"next_offset": ""}},
                        },
                    },
                }
            raise AssertionError(f"unexpected URL {url}")

        api = BilibiliApi(FakeTransport(get_handler=get_handler), cache_key="test-read")
        raw = api.read_comments("281", "390")
        snap = comment_snapshot(raw)
        self.assertTrue(snap["complete"])
        self.assertEqual([c["platform_comment_id"] for c in snap["comments"]], ["9001", "9002", "9003"])
        self.assertTrue(snap["comments"][0]["is_pinned"])
        self.assertEqual(snap["comments"][1]["reply_status"], "replied")
        self.assertEqual(snap["comments"][2]["extra_json"], {"parent_comment_id": "9002"})

    def test_write_actions_enforce_csrf_idempotency_and_uncertain_safety(self):
        transport = FakeTransport(
            cookies={"bili_jct": "csrf-token-1"},
            post_handler=lambda url, data, _h: (
                {"status": 200, "json": {"code": 0, "data": {"rpid_str": "777"}}}
                if "/reply/add" in url
                else {"status": 200, "json": {"code": 65006, "message": "already liked"}}
                if "/archive/like" in url
                else {"status": 200, "json": {"code": 0, "data": {}}}
            ),
        )
        api = BilibiliApi(transport)
        self.assertEqual(api.post_comment("281", "hello"), {"platform_comment_id": "777"})
        self.assertEqual(api.pin_comment("281", "777", pinned=True), {})
        self.assertEqual(api.delete_comment("281", "777"), {})
        self.assertEqual(api.like_work("281"), {})  # 65006 is idempotent
        self.assertEqual(transport.posts[0][1]["csrf"], "csrf-token-1")

        # Missing bili_jct -> awaiting_human (not uncertain, pre-write guard, auth_refreshable=True)
        no_csrf = BilibiliApi(FakeTransport(cookies={}))
        with self.assertRaises(InteractionBrowserError) as caught:
            no_csrf.like_work("281")
        self.assertEqual(caught.exception.code, "awaiting_human")
        self.assertFalse(caught.exception.result_uncertain)
        self.assertTrue(caught.exception.auth_refreshable)

        # Transport error AFTER sending write -> result_uncertain
        broken = BilibiliApi(
            FakeTransport(
                cookies={"bili_jct": "csrf-token-1"},
                post_handler=lambda *_: (_ for _ in ()).throw(PlatformApiError("timeout")),
            )
        )
        with self.assertRaises(InteractionBrowserError) as caught2:
            broken.post_comment("281", "hello")
        self.assertEqual(caught2.exception.code, "result_uncertain")
        self.assertTrue(caught2.exception.result_uncertain)

        # Risk code -412 -> awaiting_human with auth_refreshable=False (MUST NOT retry)
        risk = BilibiliApi(
            FakeTransport(
                cookies={"bili_jct": "csrf-token-1"},
                post_handler=lambda *_: {"status": 200, "json": {"code": -412}},
            )
        )
        with self.assertRaises(InteractionBrowserError) as caught3:
            risk.pin_comment("281", "777")
        self.assertEqual(caught3.exception.code, "awaiting_human")
        self.assertFalse(caught3.exception.result_uncertain)
        self.assertFalse(caught3.exception.auth_refreshable)


class BaiduInteractionApiTests(unittest.TestCase):
    def test_read_comments_parses_live_reply_list_and_filters_by_work(self):
        def get_handler(url, _h):
            self.assertIn("page=1", url)
            self.assertIn("size=20", url)
            return {
                "status": 200,
                "json": {
                    "errno": 0,
                    "errmsg": "success",
                    "data": {
                        "reply_list": [
                            {
                                "reply_id": "5501",
                                "article_id": "1882913592059779284",
                                "nid": "8351506294205442839",
                                "uname": "百度读者",
                                "content": "非常实用",
                                "create_time": "2026-12-10 20:00:00",
                                "is_top": 1,
                                "is_author_replied": 0,
                            },
                            {
                                "reply_id": "5502",
                                "article_id": "9999999999999999999",
                                "nid": "9999999999999999998",
                                "uname": "其他文章评论",
                                "content": "不应混入",
                                "create_time": "2026-12-10 20:01:00",
                            },
                        ]
                    },
                },
            }

        api = BaiduApi(FakeTransport(get_handler=get_handler))
        snap = comment_snapshot(api.read_comments("1882913592059779284", "8351506294205442839", "1817205987310897"))
        self.assertTrue(snap["complete"])
        self.assertEqual(len(snap["comments"]), 1)
        self.assertEqual(snap["comments"][0]["platform_comment_id"], "5501")
        self.assertTrue(snap["comments"][0]["is_pinned"])
        self.assertEqual(snap["comments"][0]["commented_at"], "2026-12-10T12:00:00Z")

        # When article_id is empty, rows without an explicit matching nid must NOT be matched.
        unfiltered_api = BaiduApi(
            FakeTransport(
                get_handler=lambda _u, _h: {
                    "status": 200,
                    "json": {
                        "errno": 0,
                        "data": {
                            "reply_list": [
                                {"reply_id": "5601", "uname": "无归属", "content": "串作品", "create_time": "2026-12-10 20:00:00"},
                                {"reply_id": "5602", "nid": "sv_8351506294205442839", "uname": "匹配", "content": "正确", "create_time": "2026-12-10 20:01:00"},
                            ]
                        },
                    },
                }
            )
        )
        unfiltered = comment_snapshot(unfiltered_api.read_comments("", "8351506294205442839", "1817205987310897"))
        self.assertEqual([c["platform_comment_id"] for c in unfiltered["comments"]], ["5602"])

    def test_baidu_write_actions_and_error_guards(self):
        transport = FakeTransport(
            post_handler=lambda url, data, _h: (
                {"status": 200, "json": {"errno": 0, "data": {"reply_id": "6601"}}}
                if "/comment/reply" in url
                else {"status": 200, "json": {"errno": 0, "data": {}}}
            )
        )
        api = BaiduApi(transport)
        self.assertEqual(api.reply_comment("123", "456", "5501", "谢谢"), {"platform_comment_id": "6601"})
        self.assertEqual(api.pin_comment("123", "5501", pinned=True), {})
        self.assertEqual(api.delete_comment("123", "5501"), {})

        # Auth failure errno -> awaiting_human
        expired = BaiduApi(FakeTransport(post_handler=lambda *_: {"status": 200, "json": {"errno": 10000105}}))
        with self.assertRaises(InteractionBrowserError) as caught:
            expired.delete_comment("123", "5501")
        self.assertEqual(caught.exception.code, "awaiting_human")
        self.assertFalse(caught.exception.result_uncertain)


class ApiFirstInteractionLoopTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = Database(data_dir=Path(root.name))
        self.addCleanup(self.db.close)
        apply_migrations(self.db)
        self.store = InteractionStore(self.db, cloud_env="online", agent_id="local")
        self.cloud = Mock()
        self.cloud.supports_interaction.return_value = True
        self.cloud.report_interaction.return_value = {"accepted": True, "can_execute": True}
        self.cloud.report_comment_sync.return_value = {"accepted": True}
        self.cloud.authorize_interaction_scene.return_value = True
        self.bit = Mock()
        self.bit.scan_profiles.return_value = SimpleNamespace(
            profiles=[SimpleNamespace(bit_profile_id="profile", main_user_id="owner")]
        )
        self.bit.read_request_environment.return_value = {"proxyType": "noproxy"}
        self.bit.publication_scene_is_closed.return_value = True
        self.bit.close_profile_verified.return_value = True
        self.bit.open_profile_for_check.side_effect = self._open_headless
        self.profile_operations = ProfileOperations()
        self.token = Mock()
        self.token.get.return_value = "token"
        from wt_media_agent.storage.account_session import AccountSessionStore

        self.session_cache = Mock(spec=AccountSessionStore)
        self.session_cache.scope.return_value = "scope-1"
        self.browser_page = Mock()
        self.browser_page.context.cookies.return_value = [
            {"name": "SESSDATA", "value": "fresh", "domain": ".bilibili.com"},
            {"name": "bili_jct", "value": "csrf1", "domain": ".bilibili.com"},
        ]
        self.addCleanup(patch.stopall)
        patch("wt_media_agent.runner.interaction.routing_user_id", return_value="9").start()

    def _open_headless(self, profile_id, *, before_open, headless=False):
        self.assertTrue(headless)
        before_open()
        return "127.0.0.1:9222"

    @contextmanager
    def _browser(self, endpoint):
        yield SimpleNamespace(page=self.browser_page)

    def _comment_claim(self):
        return {
            "work_id": "60",
            "lease_token": "a" * 64,
            "platform": "bilibili",
            "platform_work_id": "281",
            "platform_submission_id": "",
            "platform_account_uid": "390",
            "media_account_id": "47",
            "bit_main_user_id": "owner",
            "bit_profile_id": "profile",
        }

    def _interaction_claim(self):
        return {
            **self._comment_claim(),
            "task_id": "1",
            "item_id": "2",
            "interval_seconds": 0,
            "step_results": [],
            "actions": [
                {"step": 1, "action": "first_comment", "params": {"content": "Hello"}},
                {"step": 2, "action": "pin", "params": {"target_from_step": 1}},
            ],
        }

    def test_comment_sync_direct_api_cache_hit_never_opens_browser(self):
        snapshot = SimpleNamespace(cookies=[{"name": "SESSDATA", "value": "ok", "domain": ".bilibili.com"}])
        self.session_cache.load.return_value = snapshot
        self.cloud.claim_comment_sync.return_value = self._comment_claim()

        driver = Mock()
        api = Mock()
        driver.from_environment.return_value = api
        driver.read_comments.return_value = {"comments": [], "complete": True}

        loop = InteractionLoop(
            self.cloud,
            self.token,
            self.bit,
            self.profile_operations,
            self.store,
            lambda _p: Mock(),
            browser_session_factory=self._browser,
            session_cache=self.session_cache,
            api_driver_factory=lambda _p: driver,
        )
        loop.tick(COMMENT_SYNC)
        self.bit.open_profile_for_check.assert_not_called()
        self.session_cache.verify.assert_called_once_with("scope-1", snapshot)
        api.close.assert_called_once()
        reported = self.cloud.report_comment_sync.call_args.args[2]
        self.assertTrue(reported["complete"])
        self.assertTrue(reported["scene_closed"])

    def test_interaction_direct_api_resumes_on_headless_browser_api_after_step_1_auth_expiry(self):
        snapshot = SimpleNamespace(cookies=[{"name": "SESSDATA", "value": "stale", "domain": ".bilibili.com"}])
        self.session_cache.load.return_value = snapshot
        self.cloud.claim_interaction.return_value = self._interaction_claim()

        direct_api = Mock()
        browser_api = Mock()
        driver = Mock()
        driver.from_environment.return_value = direct_api
        driver.from_page.return_value = browser_api

        # Step 1 succeeds on DIRECT_API, step 2 hits auth_refreshable=True (e.g. -101/-111/missing CSRF) -> refreshes via headless BROWSER_API
        def execute(api, claim, **kwargs):
            if api is direct_api and kwargs["action"] == "first_comment":
                return {"platform_comment_id": "734"}
            if api is direct_api and kwargs["action"] == "pin":
                raise InteractionBrowserError("awaiting_human", "csrf expired", auth_refreshable=True)
            if api is browser_api and kwargs["action"] == "pin":
                self.assertEqual(kwargs["target_comment_id"], "734")
                return {}
            raise AssertionError(f"unexpected call {api} {kwargs}")

        driver.execute_action.side_effect = execute

        loop = InteractionLoop(
            self.cloud,
            self.token,
            self.bit,
            self.profile_operations,
            self.store,
            lambda _p: Mock(),
            browser_session_factory=self._browser,
            session_cache=self.session_cache,
            api_driver_factory=lambda _p: driver,
        )
        loop.tick(INTERACTION)

        # Direct API discarded stale cache; headless browser opened ONCE, refreshed cache, ran ONLY step 2, closed cleanly!
        self.session_cache.discard.assert_called_once_with("scope-1")
        self.bit.open_profile_for_check.assert_called_once()
        self.bit.open_profile_for_publication.assert_not_called()
        self.session_cache.save.assert_called_once()
        self.bit.close_profile_verified.assert_called_once()
        final_report = self.cloud.report_interaction.call_args.args[-1]
        self.assertEqual(final_report["status"], "completed")
        self.assertTrue(final_report["scene_closed"])
        self.assertEqual(len(final_report["step_results"]), 2)

    def test_interaction_direct_api_halts_immediately_on_risk_control_without_retrying(self):
        snapshot = SimpleNamespace(cookies=[{"name": "SESSDATA", "value": "ok", "domain": ".bilibili.com"}])
        self.session_cache.load.return_value = snapshot
        self.cloud.claim_interaction.return_value = self._interaction_claim()

        direct_api = Mock()
        driver = Mock()
        driver.from_environment.return_value = direct_api

        # Step 1 succeeds on DIRECT_API, step 2 hits -412 risk control (auth_refreshable=False) -> MUST halt immediately
        def execute(api, claim, **kwargs):
            if api is direct_api and kwargs["action"] == "first_comment":
                return {"platform_comment_id": "734"}
            if api is direct_api and kwargs["action"] == "pin":
                raise InteractionBrowserError("awaiting_human", "risk control", auth_refreshable=False)
            raise AssertionError(f"unexpected retry call {api} {kwargs}")

        driver.execute_action.side_effect = execute

        loop = InteractionLoop(
            self.cloud,
            self.token,
            self.bit,
            self.profile_operations,
            self.store,
            lambda _p: Mock(),
            browser_session_factory=self._browser,
            session_cache=self.session_cache,
            api_driver_factory=lambda _p: driver,
        )
        loop.tick(INTERACTION)

        self.bit.open_profile_for_check.assert_not_called()
        self.bit.open_profile_for_publication.assert_not_called()
        self.session_cache.discard.assert_not_called()
        final_report = self.cloud.report_interaction.call_args.args[-1]
        self.assertEqual(final_report["status"], "awaiting_human")
        self.assertEqual(final_report["failure_code"], "awaiting_human")
        self.assertEqual(len(final_report["step_results"]), 1)
        self.assertEqual(final_report["step_results"][0]["platform_comment_id"], "734")

    def test_interaction_uncertain_write_never_retries_or_falls_back(self):
        snapshot = SimpleNamespace(cookies=[{"name": "SESSDATA", "value": "ok", "domain": ".bilibili.com"}])
        self.session_cache.load.return_value = snapshot
        self.cloud.claim_interaction.return_value = self._interaction_claim()

        driver = Mock()
        driver.from_environment.return_value = Mock()
        driver.execute_action.side_effect = InteractionBrowserError("result_uncertain", "lost post response")

        loop = InteractionLoop(
            self.cloud,
            self.token,
            self.bit,
            self.profile_operations,
            self.store,
            lambda _p: Mock(),
            browser_session_factory=self._browser,
            session_cache=self.session_cache,
            api_driver_factory=lambda _p: driver,
        )
        loop.tick(INTERACTION)
        self.bit.open_profile_for_check.assert_not_called()
        final_report = self.cloud.report_interaction.call_args.args[-1]
        self.assertEqual(final_report["status"], "uncertain")
        self.assertEqual(final_report["failure_code"], "result_uncertain")

    def test_interaction_headless_browser_api_awaiting_human_closes_cleanly_without_headed_popup(self):
        self.session_cache.load.return_value = None
        self.cloud.claim_interaction.return_value = self._interaction_claim()

        driver = Mock()
        driver.from_page.return_value = Mock()
        driver.verify_owner.side_effect = InteractionBrowserError("awaiting_human", "not logged in")

        loop = InteractionLoop(
            self.cloud,
            self.token,
            self.bit,
            self.profile_operations,
            self.store,
            lambda _p: Mock(),
            browser_session_factory=self._browser,
            session_cache=self.session_cache,
            api_driver_factory=lambda _p: driver,
        )
        loop.tick(INTERACTION)
        self.bit.open_profile_for_check.assert_called_once()
        self.bit.open_profile_for_publication.assert_not_called()
        self.bit.close_profile_verified.assert_called_once()
        final_report = self.cloud.report_interaction.call_args.args[-1]
        self.assertEqual(final_report["status"], "awaiting_human")
        self.assertEqual(final_report["failure_code"], "awaiting_human")
        self.assertTrue(final_report["scene_closed"])

    def test_cookie_domains_and_registry_stay_in_sync(self):
        self.assertEqual(account_cookie.DOMAINS, COOKIE_DOMAINS)
        registry = default_registry()
        self.assertIs(registry.api_interaction_factory("bilibili"), BilibiliApiInteractionDriver)
        self.assertIs(registry.api_interaction_factory("baidu"), BaiduApiInteractionDriver)


if __name__ == "__main__":
    unittest.main()
