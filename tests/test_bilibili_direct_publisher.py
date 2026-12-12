"""Unit tests for Bilibili UPOS DIRECT_API publisher and creator batch archives metrics."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from wt_media_agent.platforms.bilibili.api import BilibiliApi
from wt_media_agent.platforms.bilibili.direct_publisher import BilibiliDirectPublisher
from wt_media_agent.platforms.bilibili.publisher import BilibiliPublisher
from wt_media_agent.platforms.publish import (
    PublicationAccountActionRequired,
    PublicationInputError,
    PublishControl,
    PublishPayload,
)
from wt_media_agent.runtime.constants import PublishMethod


class _FakeResp:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> dict:
        return self._body


class _FakeUposSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.cookies = Mock()
        self.calls: list[tuple[str, str, dict]] = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.handler("GET", url, kwargs)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.handler("POST", url, kwargs)

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        return self.handler("PUT", url, kwargs)

    def close(self) -> None:
        self.closed = True


class BilibiliDirectPublisherTests(unittest.TestCase):
    def _env(self):
        return {
            "proxyType": "socks5",
            "host": "127.0.0.1",
            "port": 1080,
            "browserFingerPrint": {
                "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "languages": "zh-CN,zh;q=0.9",
            },
            "cookie": [
                {"name": "SESSDATA", "value": "sess-1", "domain": ".bilibili.com"},
                {"name": "bili_jct", "value": "csrf-123", "domain": ".bilibili.com"},
            ],
        }

    def test_creator_batch_archives_metrics_parses_all_six_counters(self):
        transport = Mock()
        transport.get_json.return_value = {
            "status": 200,
            "json": {
                "code": 0,
                "data": {
                    "arc_audits": [
                        {
                            "Archive": {"aid": 101},
                            "stat": {"aid": 101, "view": 10, "like": 2, "favorite": 1, "coin": 1, "reply": 3, "danmaku": 0},
                        },
                        {
                            "Archive": {"aid": 102},
                            "stat": {"aid": 102, "view": 50, "like": 8, "favorite": 4, "coin": 2, "reply": 5, "danmaku": 1},
                        },
                    ]
                },
            },
        }
        api = BilibiliApi(transport)
        batch = api.read_creator_archives(pn=1, ps=10)
        self.assertEqual(set(batch.keys()), {"101", "102"})
        self.assertEqual(batch["102"]["view"], 50)
        self.assertEqual(batch["101"]["danmaku"], 0)

    def test_upos_direct_api_multipart_upload_cover_and_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "demo.mp4"
            video.write_bytes(b"0123456789ABCDEF")  # 16 bytes -> 2 chunks of 10 bytes
            cover = Path(tmp) / "cover.png"
            cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

            sessions: list[_FakeUposSession] = []

            def handler(method, url, kwargs):
                self.assertEqual(kwargs["proxy"], "socks5h://127.0.0.1:1080")
                if "/x/web-interface/nav" in url:
                    return _FakeResp(200, {"code": 0, "data": {"isLogin": True, "mid": 284121789, "uname": "UP"}})
                if "/human/type2/list" in url:
                    return _FakeResp(200, {"code": 0, "data": {"type_list": [{"id": 1008, "name": "游戏"}]}})
                if "/preupload?" in url:
                    return _FakeResp(
                        200,
                        {
                            "OK": 1,
                            "endpoint": "//upos-sz-mirrorbda2.bilivideo.com",
                            "upos_uri": "upos://ugcfx2lf/n261211test.mp4",
                            "auth": "upos-auth-token",
                            "biz_id": 998877,
                            "chunk_size": 10,
                        },
                    )
                if "uploads&output=json" in url:
                    return _FakeResp(200, {"upload_id": "up-id-1"})
                if method == "PUT":
                    return _FakeResp(200, {"OK": 1})
                if "output=json&name=" in url:
                    self.assertEqual(len(kwargs["json"]["parts"]), 2)
                    return _FakeResp(200, {"OK": 1})
                if "/x/vu/web/cover/up" in url:
                    return _FakeResp(200, {"code": 0, "data": {"url": "https://i0.hdslb.com/bfs/archive/abc.png"}})
                if "/x/vupre/web/archive/pre" in url:
                    return _FakeResp(200, {"code": 0, "data": {"neutral_mark": {"mark_list": []}}})
                if "/x/vu/web/add/v3" in url:
                    body = kwargs["json"]
                    self.assertEqual(body["videos"][0]["filename"], "n261211test")
                    self.assertEqual(body["videos"][0]["cid"], 998877)
                    self.assertEqual(body["cover"], "https://i0.hdslb.com/bfs/archive/abc.png")
                    self.assertEqual(body["dtime"], 1800000000)
                    return _FakeResp(200, {"code": 0, "data": {"aid": 555666777}})
                raise AssertionError(f"unexpected call {method} {url}")

            def factory(**kw):
                self.assertIs(kw.get("trust_env"), False)
                s = _FakeUposSession(handler)
                sessions.append(s)
                return s

            payload = PublishPayload(
                video=video,
                cover=cover,
                platform_uid="284121789",
                content={
                    "title": "UPOS直传测试",
                    "description": "简介",
                    "bilibili": {
                        "partition_id": 1008,
                        "partition_name": "游戏",
                        "tags": ["测试", "自动化"],
                        "statement": "原创",
                        "visibility": "public",
                        "rights_reserved": True,
                    },
                },
                scheduled_publish_at=datetime.fromtimestamp(1800000000, tz=timezone.utc),
            )
            prepared = Mock()
            before_submit = Mock()
            activity = Mock()
            control = PublishControl(
                stopped=lambda: False,
                on_prepared=prepared,
                before_submit=before_submit,
                on_activity=activity,
            )

            pub = BilibiliPublisher(
                "",
                environment=self._env(),
                direct_publisher_factory=lambda env: BilibiliDirectPublisher(env, session_factory=factory),
            )
            receipt = pub.publish(payload, control, method=PublishMethod.API)
            self.assertEqual(receipt["platform_work_id"], "555666777")
            prepared.assert_called_once()
            before_submit.assert_called_once()
            self.assertEqual(activity.call_count, 2)
            self.assertTrue(sessions[0].closed)

    def test_missing_csrf_requires_account_action_and_ambiguous_submit_fails_safely(self):
        env_no_csrf = self._env()
        env_no_csrf["cookie"] = [{"name": "SESSDATA", "value": "sess-1", "domain": ".bilibili.com"}]
        with self.assertRaises(PublicationAccountActionRequired):
            BilibiliDirectPublisher(env_no_csrf)

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "demo.mp4"
            video.write_bytes(b"1234")
            pub = BilibiliPublisher("", environment=None)
            with self.assertRaises(PublicationInputError):
                pub.publish(
                    PublishPayload(video=video, cover=video, platform_uid="1", content={}),
                    PublishControl(stopped=lambda: False, on_prepared=lambda: None, before_submit=lambda: None),
                    method=PublishMethod.API,
                )


if __name__ == "__main__":
    unittest.main()
