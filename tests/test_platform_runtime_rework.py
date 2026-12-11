"""Regression tests for platform-runtime unification review rework items."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from support import LoggingStateTestCase
from wt_media_agent.bootstrap.app import Components
from wt_media_agent.drivers.browser.local_chromium import (
    LocalBrowserDriver,
    LocalProfileConfig,
    _discover_chromium_executable,
)
from wt_media_agent.drivers.browser.protocol import (
    BrowserFingerprint,
    EnvironmentConfigError,
    ProxyConfig,
    default_chrome_user_agent,
)
from wt_media_agent.platforms.baidu.metrics import BaiduMetricsCollector
from wt_media_agent.platforms.bilibili.direct_publisher import BilibiliDirectPublisher
from wt_media_agent.platforms.core.api_client import BrowserPageTransport
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.platforms.core.execution import AuthRequirement
from wt_media_agent.platforms.core.proxy_resolver import AnonymousPoolProxyResolver
from wt_media_agent.platforms.publish import PublicationInputError, PublishControl, PublishPayload
from wt_media_agent.platforms.registry import capture_verified_session
from wt_media_agent.platforms.xhs.dom.interaction_page import XhsInteractionAdapter
from wt_media_agent.platforms.xhs.dom.publish_page import XhsPublishPage
from wt_media_agent.platforms.xhs.metrics import XhsMetricsCollector
from wt_media_agent.runtime.constants import PlatformId
from wt_media_agent.runtime.fs import write_private_file
from wt_media_agent.runtime.profile_operation import ProfileOperations


class CrossPlatformAndDriverTests(LoggingStateTestCase):
    def test_default_chrome_user_agent_matches_target_os_and_sec_ch_headers(self):
        for os_name, expected_platform in (("win32", '"Windows"'), ("darwin", '"macOS"'), ("linux", '"Linux"')):
            ua = default_chrome_user_agent(os_name)
            headers = BrowserFingerprint(user_agent=ua).to_headers()
            self.assertEqual(headers["Sec-CH-UA-Platform"], expected_platform)

    def test_windows_chromium_discovery_uses_search_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            chrome = Path(tmp) / "Google" / "Chrome" / "Application" / "chrome.exe"
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"MZ")
            with patch("shutil.which", return_value=None), patch.dict(sys.modules, {"playwright.sync_api": None}):
                found = _discover_chromium_executable(platform_name="win32", search_roots=[tmp])
            self.assertEqual(Path(found), chrome)

    def test_local_chromium_linux_sandbox_flags_and_auth_proxy_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            driver = LocalBrowserDriver(root_dir=Path(tmp), no_sandbox=True)
            cfg = LocalProfileConfig(profile_id="p1", user_data_dir=Path(tmp) / "p1")
            args = driver._build_launch_args("/usr/bin/chromium", cfg, headless=True)
            self.assertIn("--no-sandbox", args)
            self.assertIn("--disable-dev-shm-usage", args)
            self.assertIn("--headless=new", args)

            auth_cfg = LocalProfileConfig(
                profile_id="p-auth",
                user_data_dir=Path(tmp) / "p-auth",
                proxy=ProxyConfig(proxy_type="http", host="127.0.0.1", port=8080, username="u", password="p"),
            )
            driver.register_profile(auth_cfg)
            with self.assertRaises(EnvironmentConfigError):
                driver.open_profile_for_check("p-auth")

    def test_local_chromium_surfaces_stderr_tail_on_premature_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            driver = LocalBrowserDriver(
                root_dir=Path(tmp),
                executable_path=sys.executable,
                startup_timeout=2.0,
            )
            pid = driver.create_profile({"name": "crash-test"})

            def fake_popen(args, **kwargs):
                stderr_file = kwargs["stderr"]
                stderr_file.write(b"FATAL:zygote_host_impl_linux.cc: sandbox error\n")
                stderr_file.flush()
                proc = Mock()
                proc.poll.return_value = -6
                proc.returncode = -6
                return proc

            with patch("subprocess.Popen", side_effect=fake_popen):
                with self.assertRaises(RuntimeError) as caught:
                    driver.open_profile_for_check(pid)
            self.assertIn("sandbox error", str(caught.exception))

    def test_components_close_invokes_driver_close_all(self):
        driver = Mock()
        db = Mock()
        comp = Components(
            config=Mock(),
            state=Mock(),
            bitbrowser=driver,
            cloud=Mock(),
            store=Mock(),
            save_directories=Mock(),
            publication_draft=Mock(),
            agent_token=Mock(),
            transfers=Mock(),
            publication_journal=Mock(),
            publication_execution=Mock(),
            publication_preparation=Mock(),
            publications=Mock(),
            database=db,
            session_cache=Mock(),
            publication_logs=Mock(),
            work_metrics=Mock(),
            interactions=Mock(),
        )
        comp.close()
        driver.close_all.assert_called_once()
        db.close.assert_called_once()

    def test_write_private_file_works_with_and_without_fchmod(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "nested" / "secret.bin"
            write_private_file(p1, b"\x00\x01binary")
            self.assertEqual(p1.read_bytes(), b"\x00\x01binary")

            p2 = Path(tmp) / "windows-sim.json"
            no_fchmod_os = SimpleNamespace(
                O_WRONLY=os.O_WRONLY,
                O_CREAT=os.O_CREAT,
                O_TRUNC=os.O_TRUNC,
                open=os.open,
                fdopen=os.fdopen,
            )
            with patch("wt_media_agent.runtime.fs.os", no_fchmod_os):
                write_private_file(p2, '{"ok":true}')
            self.assertEqual(p2.read_text(encoding="utf-8"), '{"ok":true}')


class ProxyResolverAndTransportTests(unittest.TestCase):
    def test_anonymous_pool_caches_empty_result_and_runs_provider_outside_lock(self):
        clock = [100.0]
        calls = 0

        def empty_provider():
            nonlocal calls
            calls += 1
            return []

        resolver = AnonymousPoolProxyResolver(
            empty_provider,
            refresh_interval=300.0,
            error_retry_interval=30.0,
            clock=lambda: clock[0],
        )
        res1 = resolver.resolve(AuthRequirement.ANONYMOUS)
        res2 = resolver.resolve(AuthRequirement.ANONYMOUS)
        self.assertTrue(res1.is_direct)
        self.assertTrue(res2.is_direct)
        self.assertEqual(calls, 1)  # empty pool cached for refresh_interval

        clock[0] = 401.0
        resolver.resolve(AuthRequirement.ANONYMOUS)
        self.assertEqual(calls, 2)

        # Provider raising uses shorter error_retry_interval
        err_calls = 0

        def failing_provider():
            nonlocal err_calls
            err_calls += 1
            raise RuntimeError("cloud down")

        err_resolver = AnonymousPoolProxyResolver(
            failing_provider,
            refresh_interval=300.0,
            error_retry_interval=30.0,
            clock=lambda: clock[0],
        )
        err_resolver.resolve(AuthRequirement.ANONYMOUS)
        clock[0] += 10.0
        err_resolver.resolve(AuthRequirement.ANONYMOUS)
        self.assertEqual(err_calls, 1)
        clock[0] += 25.0
        err_resolver.resolve(AuthRequirement.ANONYMOUS)
        self.assertEqual(err_calls, 2)

        # Provider does not hold self._lock (concurrent report_rate_limited never blocks)
        entered = threading.Event()
        release = threading.Event()

        def blocking_provider():
            entered.set()
            release.wait(timeout=2.0)
            return [{"proxyType": "http", "host": "10.0.0.1", "port": 8080}]

        conc_resolver = AnonymousPoolProxyResolver(blocking_provider)
        worker = threading.Thread(target=lambda: conc_resolver.resolve(AuthRequirement.ANONYMOUS))
        worker.start()
        self.assertTrue(entered.wait(timeout=2.0))
        cooldown_done = threading.Event()

        def call_cooldown():
            conc_resolver.report_rate_limited("http://10.0.0.1:8080")
            cooldown_done.set()

        t2 = threading.Thread(target=call_cooldown)
        t2.start()
        self.assertTrue(cooldown_done.wait(timeout=1.0))
        release.set()
        worker.join(timeout=2.0)
        t2.join(timeout=2.0)

    def test_browser_page_transport_cookie_value_filters_domain_and_expiry(self):
        page = Mock()
        page.context.cookies.return_value = [
            {"name": "bili_jct", "value": "wrong-domain", "domain": ".evil.com", "expires": 9999999999},
            {"name": "bili_jct", "value": "expired-val", "domain": ".bilibili.com", "expires": 1},
            {"name": "bili_jct", "value": "good-csrf", "domain": ".bilibili.com", "expires": 9999999999},
        ]
        transport = BrowserPageTransport(page, cookie_domains={"bilibili.com"})
        self.assertEqual(transport.cookie_value("bili_jct"), "good-csrf")


class PlatformReworkTests(unittest.TestCase):
    def test_xhs_publish_page_and_interaction_adapter_hex_ids(self):
        note_id = "67580000000000000000abcd"
        user_id = "5f0000000000000000001234"

        # XhsPublishPage uses DomOperator(timeout_ms=..., fill_unique, click_unique) without TypeError/AttributeError
        page = Mock()
        locator = Mock()
        locator.count.return_value = 1
        page.locator.return_value = locator
        response_callbacks = []
        page.on.side_effect = lambda event, cb: response_callbacks.append(cb) if event == "response" else None

        publish_page = XhsPublishPage(timeout_ms=5000)
        publish_page.protect_scene(page)
        payload = PublishPayload(
            video=Path("/tmp/demo.mp4"),
            cover=None,
            content={"title": "标题", "description": "正文"},
            platform_uid=user_id,
        )
        publish_page.fill_form(page, payload)
        publish_page.submit()
        resp = Mock()
        resp.url = "https://edith.xiaohongshu.com/web_api/sns/v2/note"
        resp.request.method = "POST"
        resp.status = 200
        resp.text.return_value = f'{{"data":{{"id":"{note_id}"}}}}'
        for cb in response_callbacks:
            cb(resp)
        self.assertEqual(publish_page.read_receipt(), {"platform_work_id": note_id})

        # XhsInteractionAdapter accepts 24-hex note_id & user_id
        adapter = XhsInteractionAdapter(timeout_ms=1000)
        self.assertTrue(adapter._is_valid_work_id(note_id))
        self.assertTrue(adapter._is_valid_uid(user_id))
        self.assertTrue(adapter._is_valid_comment_id("cmt_1001"))
        self.assertFalse(adapter._is_valid_work_id("not-hex"))

    def test_baidu_metrics_acquires_lock_and_falls_back_on_direct_401(self):
        ops = ProfileOperations()
        bit = Mock()
        bit.read_request_environment.return_value = {"proxyType": "noproxy"}
        bit.scan_profiles.return_value = SimpleNamespace(
            profiles=[SimpleNamespace(bit_profile_id="p1", main_user_id="main-1")]
        )
        bit.is_profile_closed.return_value = True
        bit.publication_scene_is_closed.return_value = True
        bit.open_profile_for_check.return_value = "127.0.0.1:9222"
        bit.close_profile_verified.return_value = True

        # Direct API client passes identity check, then returns 401 on auditinfodetail -> discards cache & falls back to BROWSER_API
        direct_client = Mock()
        direct_client.read_identity.return_value = {"login_status": "normal", "platform_account_id": "1817205987310897"}
        direct_client.session.get_json.return_value = {"status": 401, "json": None}

        page = Mock()
        page.context.cookies.return_value = [{"name": "BDUSS", "value": "fresh", "domain": ".baidu.com"}]

        def page_get(url, **kw):
            r = Mock()
            r.status = 200
            if "auditinfodetail" in url:
                r.json.return_value = {
                    "errno": 0,
                    "data": {"id": "1001", "nid": "2002", "status": "publish", "is_published": 1, "title": "演示"},
                }
            else:
                r.json.return_value = {
                    "errno": 0,
                    "data": {
                        "list": [
                            {
                                "id": "1001",
                                "article_id": "1001",
                                "nid": "2002",
                                "type": "video",
                                "status": "publish",
                                "is_published": 1,
                                "read_amount": 123,
                            }
                        ],
                        "page": {"currentPage": 1, "totalPage": 1},
                    },
                }
            return r

        page.request.get.side_effect = page_get

        @contextmanager
        def browser_factory(endpoint, **kw):
            yield SimpleNamespace(page=page)

        cache = Mock()
        cache.scope.return_value = "scope-1"
        cache.load.return_value = SimpleNamespace(cookies=[{"name": "BDUSS", "value": "stale"}])

        collector = BaiduMetricsCollector(
            bit,
            ops,
            browser_session_factory=browser_factory,
            identity_reader=lambda *a, **kw: {"login_status": "normal", "platform_account_id": "1817205987310897"},
            client_factory=lambda _env: direct_client,
            session_cache=cache,
            user_id=lambda: "1",
        )
        claim = {
            "bit_profile_id": "p1",
            "bit_main_user_id": "main-1",
            "media_account_id": "2",
            "platform_account_uid": "1817205987310897",
            "platform_submission_id": "1001",
            "platform_work_id": "2002",
        }
        counts = collector(claim, current=lambda: True, deadline=9999999999.0)
        self.assertEqual(counts, {"view": 123})
        cache.discard.assert_called_once_with("scope-1")
        cache.save.assert_called_once()
        bit.open_profile_for_check.assert_called_once()

        # When profile lock is already held, DIRECT_API MUST fail fast with profile_unavailable
        with ops.acquire("p1"):
            with self.assertRaises(MetricsError) as busy:
                collector(claim, current=lambda: True, deadline=9999999999.0)
        self.assertEqual(busy.exception.code, "profile_unavailable")

    def test_xhs_metrics_acquires_lock_and_checks_main_user_id(self):
        ops = ProfileOperations()
        driver = Mock()
        driver.scan_profiles.return_value = SimpleNamespace(
            profiles=[SimpleNamespace(bit_profile_id="p1", main_user_id="wrong-owner")]
        )
        collector = XhsMetricsCollector(driver, ops)
        claim = {
            "bit_profile_id": "p1",
            "bit_main_user_id": "expected-owner",
            "platform_work_id": "67580000000000000000abcd",
            "platform_account_uid": "5f0000000000000000001234",
        }
        with self.assertRaises(MetricsError) as mismatch:
            collector(claim, current=lambda: True, deadline=9999999999.0)
        self.assertEqual(mismatch.exception.code, "identity_mismatch")

        with ops.acquire("p1"):
            with self.assertRaises(MetricsError) as busy:
                collector(claim, current=lambda: True, deadline=9999999999.0)
        self.assertEqual(busy.exception.code, "profile_unavailable")

    def test_bilibili_direct_publisher_validates_inputs_before_upload_and_rejects_bad_upos_host(self):
        env = {
            "proxyType": "noproxy",
            "browserFingerPrint": {"userAgent": default_chrome_user_agent(), "languages": "zh-CN"},
            "cookie": [{"name": "bili_jct", "value": "csrf-1", "domain": ".bilibili.com"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            video.write_bytes(b"1234")
            cover = Path(tmp) / "c.png"
            cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            space_cover = Path(tmp) / "c43.png"
            space_cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            # Empty tags rejected BEFORE any session creation or before_submit
            before_submit = Mock()
            session_factory = Mock(side_effect=AssertionError("should not open HTTP session for invalid tags"))
            pub = BilibiliDirectPublisher(env, session_factory=session_factory)
            with self.assertRaises(PublicationInputError):
                pub.publish(
                    PublishPayload(
                        video=video,
                        cover=cover,
                        platform_uid="100",
                        content={
                            "title": "标题",
                            "bilibili": {"partition_id": 1, "partition_name": "游戏", "tags": []},
                        },
                    ),
                    PublishControl(stopped=lambda: False, on_prepared=Mock(), before_submit=before_submit),
                )
            before_submit.assert_not_called()

            # Malicious UPOS endpoint rejected
            class _Resp:
                def __init__(self, status, body):
                    self.status_code = status
                    self._body = body

                def json(self):
                    return self._body

            class _Sess:
                cookies = Mock()

                def get(self, url, **kw):
                    if "/nav" in url:
                        return _Resp(200, {"code": 0, "data": {"isLogin": True, "mid": 100}})
                    if "/type2/list" in url:
                        return _Resp(200, {"code": 0, "data": {"type_list": [{"id": 1, "name": "游戏"}]}})
                    if "/preupload" in url:
                        return _Resp(
                            200,
                            {
                                "OK": 1,
                                "endpoint": "//evil.attacker.test",
                                "upos_uri": "upos://b/v.mp4",
                                "auth": "tok",
                                "biz_id": 99,
                            },
                        )
                    raise AssertionError(url)

                def close(self):
                    return None

            pub2 = BilibiliDirectPublisher(env, session_factory=lambda **kw: _Sess())
            with self.assertRaises(PublicationInputError):
                pub2.publish(
                    PublishPayload(
                        video=video,
                        cover=cover,
                        space_cover=space_cover,
                        platform_uid="100",
                        content={
                            "title": "标题",
                            "bilibili": {
                                "partition_id": 1,
                                "partition_name": "游戏",
                                "tags": ["测试"],
                                "statement": "内容无需标注",
                            },
                        },
                    ),
                    PublishControl(stopped=lambda: False, on_prepared=Mock(), before_submit=before_submit),
                )
            before_submit.assert_not_called()

    def test_capture_verified_session_does_not_fallback_unknown_platform_to_bilibili(self):
        bit = Mock()
        with patch(
            "wt_media_agent.platforms.registry.read_account_cookies",
            return_value=[{"name": "sessionid", "value": "x", "domain": ".douyin.com"}],
        ):
            result = capture_verified_session(bit, "p1", PlatformId.DOUYIN, "123", "127.0.0.1:9222")
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
