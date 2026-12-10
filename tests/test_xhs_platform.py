"""Unit tests for the autonomous Xiaohongshu (platforms/xhs/) platform package."""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from wt_media_agent.platforms.core.errors import InteractionBrowserError
from wt_media_agent.platforms.registry import COOKIE_DOMAINS, default_registry
from wt_media_agent.platforms.xhs.api import XhsApi
from wt_media_agent.platforms.xhs.identity import identify_xhs
from wt_media_agent.platforms.xhs.interaction import XhsApiInteractionDriver
from wt_media_agent.platforms.xhs.publication_check import XhsPublicationChecker
from wt_media_agent.platforms.xhs.rules import (
    is_note_id,
    note_url,
    parse_xhs_creator_identity,
    parse_xhs_note_metrics,
    read_note_id_from_url,
)
from wt_media_agent.platforms.publication_check import PublicationCheckControl, PublicationReference
from wt_media_agent.runner.interaction_steps import comment_snapshot
from wt_media_agent.services.browser import account_cookie

NOTE_ID = "67580000000000000000abcd"
USER_ID = "5f0000000000000000001234"


class XhsPlatformTests(unittest.TestCase):
    def test_rules_and_registry_registration(self):
        self.assertTrue(is_note_id(NOTE_ID))
        self.assertFalse(is_note_id("not-a-note-id"))
        url = note_url(NOTE_ID)
        self.assertEqual(url, f"https://www.xiaohongshu.com/explore/{NOTE_ID}")
        self.assertEqual(read_note_id_from_url(url), NOTE_ID)

        registry = default_registry()
        self.assertTrue(registry.has("xhs"))
        self.assertEqual(registry.login_url("xhs"), "https://creator.xiaohongshu.com/")
        self.assertIs(registry.api_interaction_factory("xhs"), XhsApiInteractionDriver)
        self.assertEqual(account_cookie.DOMAINS, COOKIE_DOMAINS)

    def test_creator_identity_parsing_and_cdp_fallback(self):
        parsed = parse_xhs_creator_identity(
            {
                "code": 0,
                "success": True,
                "data": {
                    "userId": USER_ID,
                    "redId": "9527001",
                    "userName": "小红书测试号",
                    "userAvatar": "//sns-avatar-qc.xhscdn.com/avatar/1.jpg",
                },
            }
        )
        self.assertEqual(parsed["login_status"], "normal")
        self.assertEqual(parsed["platform_account_id"], USER_ID)
        self.assertEqual(parsed["name"], "小红书测试号")
        self.assertEqual(parsed["avatar_url"], "https://sns-avatar-qc.xhscdn.com/avatar/1.jpg")
        self.assertEqual(parsed["red_id"], "9527001")

        # Missing web_session cookie -> not_logged_in without network call
        no_session = identify_xhs([{"name": "a1", "value": "guest"}], devtools="127.0.0.1:9222")
        self.assertEqual(no_session["login_status"], "not_logged_in")

        # With web_session -> CDP BROWSER_API
        with patch(
            "wt_media_agent.platforms.xhs.identity.cdp.eval_fetch_json",
            return_value={"status": 200, "json": {"code": 0, "success": True, "data": {"userId": USER_ID, "userName": "创作者"}}},
        ):
            live = identify_xhs([{"name": "web_session", "value": "secret"}], devtools="127.0.0.1:9222")
        self.assertEqual(live["login_status"], "normal")
        self.assertEqual(live["platform_account_id"], USER_ID)

    def test_metrics_comments_and_interaction_api(self):
        transport = Mock()
        transport.get_json.side_effect = lambda url, **kw: (
            {
                "status": 200,
                "json": {
                    "code": 0,
                    "success": True,
                    "data": {
                        "notes": [
                            {"id": NOTE_ID, "view_count": 321, "likes": 45, "collected_count": 12, "comments_count": 6}
                        ]
                    },
                },
            }
            if "/note/user/posted" in url
            else {
                "status": 200,
                "json": {
                    "code": 0,
                    "success": True,
                    "data": {
                        "has_more": False,
                        "cursor": "",
                        "comments": [
                            {
                                "id": "cmt_1001",
                                "user_info": {"nickname": "路人甲", "user_id": "5f0000000000000000009999"},
                                "content": "求教程",
                                "create_time": 1733800000000,
                                "sub_comments": [],
                            }
                        ],
                    },
                },
            }
        )
        transport.post_json.side_effect = lambda url, payload, **kw: (
            {"status": 200, "json": {"code": 0, "success": True, "data": {"comment": {"id": "cmt_2002"}}}}
            if "/comment/reply" in url
            else {"status": 200, "json": {"code": 0, "success": True, "data": {}}}
        )

        api = XhsApi(transport)
        self.assertEqual(api.read_note_metrics(NOTE_ID), {"view": 321, "like": 45, "favorite": 12, "reply": 6})
        snap = comment_snapshot(api.read_comments(NOTE_ID, USER_ID))
        self.assertTrue(snap["complete"])
        self.assertEqual(snap["comments"][0]["platform_comment_id"], "cmt_1001")

        driver = XhsApiInteractionDriver()
        claim = {"platform_work_id": NOTE_ID, "platform_account_uid": USER_ID}
        self.assertEqual(
            driver.execute_action(api, claim, action="reply", content="已发私信", target_comment_id="cmt_1001"),
            {"platform_comment_id": "cmt_2002"},
        )
        self.assertEqual(driver.execute_action(api, claim, action="delete", target_comment_id="cmt_2002"), {})
        with self.assertRaises(InteractionBrowserError) as caught:
            driver.execute_action(api, claim, action="pin", target_comment_id="cmt_1001")
        self.assertEqual(caught.exception.code, "unsupported_action")

    def test_publication_checker_direct_api_hit(self):
        fake_api = Mock()
        fake_api.__enter__ = Mock(return_value=fake_api)
        fake_api.__exit__ = Mock(return_value=False)
        fake_api.read_identity.return_value = {"login_status": "normal", "platform_account_id": USER_ID}
        fake_api.read_notes.return_value = [{"id": NOTE_ID, "status": "published", "time": 1733800000000}]

        confirm = Mock()
        control = PublicationCheckControl(
            current=lambda: True,
            read_environment=lambda: {"proxyType": "noproxy"},
            browser=Mock(side_effect=AssertionError("should not open browser on DIRECT_API hit")),
            browser_fallback_allowed=False,
            load_session=lambda: Mock(cookies=[{"name": "web_session", "value": "ok"}]),
            confirm_session=confirm,
        )
        ref = PublicationReference(platform_uid=USER_ID, submission_id=NOTE_ID, target_url="", content={})
        obs = XhsPublicationChecker(api_factory=lambda _env: fake_api).check(ref, control)
        self.assertEqual(obs.conclusion, "published")
        self.assertEqual(obs.work_id, NOTE_ID)
        confirm.assert_called_once()


if __name__ == "__main__":
    unittest.main()
