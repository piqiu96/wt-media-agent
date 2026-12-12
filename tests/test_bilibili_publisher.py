from contextlib import contextmanager
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock
from support import LoggingStateTestCase

from wt_media_agent.platforms.bilibili.publisher import (
    BilibiliPublisher, BrowserPublisher, PlatformFormError, image_upload_file, validate_submit_body,
)
from wt_media_agent.platforms.publish import PublicationInputError, PublishControl, PublishPayload


class BilibiliPublisherTest(LoggingStateTestCase):
    def setUp(self):
        super().setUp()
        self.content = {'title': '游戏画中画演示', 'description': '演示说明', 'bilibili': {
            'partition_id': 1008, 'partition_name': '游戏', 'tags': ['游戏', '画中画'],
            'statement': '内容含营销信息', 'visibility': 'public', 'rights_reserved': False}}
        self.body = {'title': '游戏画中画演示', 'desc': '演示说明', 'tag': '游戏,画中画',
            'human_type2': 1008, 'copyright': 3, 'no_reprint': 0, 'is_only_self': 0,
            'creation_statement': {'id': 7}, 'recreate': -1,
            'videos': [{'cid': 777, 'filename': 'uploaded-video'}],
            'cover': 'https://i0.hdslb.com/bfs/archive/space.jpg',
            'cover43': 'https://i0.hdslb.com/bfs/archive/main.jpg'}

    def validate(self, body):
        validate_submit_body(body, self.content, cid=777, filename='uploaded-video', statement_id=7, cover_urls={'cover': self.body['cover'], 'cover43': self.body['cover43']})

    def test_cloud_bootstrap_import_does_not_require_playwright(self):
        import subprocess, sys
        script = """
import importlib.abc, sys
class NoPlaywright(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'playwright' or fullname.startswith('playwright.'):
            raise ModuleNotFoundError('local-only browser dependency unavailable')
sys.meta_path.insert(0, NoPlaywright())
import wt_media_agent.cloud_main
import wt_media_agent.bootstrap.app
"""
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_actual_post_must_match_core_fields_and_one_video(self):
        self.validate(self.body)
        # 底线护栏：校验标题、标签、定时时间、上传视频绑定、双封面 URL；不对平台附加默认字段做过度拦截。
        for change in ({'title': 'auto replaced'}, {'tag': '游戏,原创'},
            {'dtime': 123}, {'cover': 'https://evil.example/cover.jpg'},
            {'videos': [{'cid': 778, 'filename': 'uploaded-video'}]},
            {'videos': self.body['videos'] * 2}, {'cover43': ''},
            {'cover': self.body['cover43'], 'cover43': self.body['cover']},
            {'cover': 'https://i0.hdslb.com/bfs/archive/unrelated.jpg'}):
            with self.subTest(change=change), self.assertRaises(PlatformFormError):
                self.validate({**self.body, **change})

    def test_scheduled_post_requires_exact_timestamp(self):
        from datetime import datetime, timezone
        scheduled = datetime(2026, 12, 10, 5, 30, tzinfo=timezone.utc)
        timestamp = int(scheduled.timestamp())
        context = dict(cid=777, filename='uploaded-video', statement_id=7,
                       cover_urls={key: self.body[key] for key in ('cover', 'cover43')},
                       scheduled_publish_at=scheduled)
        validate_submit_body({**self.body, 'dtime': timestamp}, self.content, **context)
        for wrong in (None, 0, str(timestamp), timestamp + 60):
            with self.subTest(wrong=wrong), self.assertRaises(PlatformFormError):
                validate_submit_body({**self.body, 'dtime': wrong}, self.content, **context)

    def test_final_post_may_omit_only_confirmed_rejected_tags(self):
        content = copy.deepcopy(self.content)
        content['bilibili']['tags'] = ['游戏', 'rejected', '画中画']
        cover_urls = {key: self.body[key] for key in ('cover', 'cover43')}
        context = dict(cid=777, filename='uploaded-video', statement_id=7, cover_urls=cover_urls)
        validate_submit_body(self.body, content, rejected_tags={'rejected'}, **context)
        for actual in ('游戏', '游戏,rejected,画中画', '画中画,游戏', '游戏,extra,画中画'):
            with self.subTest(actual=actual), self.assertRaises(PlatformFormError):
                validate_submit_body({**self.body, 'tag': actual}, content, rejected_tags={'rejected'}, **context)
        with self.assertRaises(PlatformFormError):
            validate_submit_body({**self.body, 'tag': ''}, content,
                                 rejected_tags=set(content['bilibili']['tags']), **context)

    def test_upload_timeout_counts_normal_browser_check_time(self):
        from unittest.mock import patch
        clock = [0.0]
        adapter = BrowserPublisher(timeout=1)
        adapter.page = MagicMock()
        def check():
            clock[0] += 2
        def wait(_):
            clock[0] += .1
        adapter._check = MagicMock(side_effect=check)
        adapter.page.wait_for_timeout.side_effect = wait
        with patch('wt_media_agent.platforms.bilibili.dom.publish_page.time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(PlatformFormError):
                adapter._wait(lambda: False)
        self.assertEqual(adapter._check.call_count, 1)

    def test_upload_timeout_excludes_only_explicit_human_wait(self):
        from unittest.mock import patch
        clock = [0.0]
        adapter = BrowserPublisher(timeout=1)
        adapter.page = MagicMock()
        adapter._human_seconds = 0.0
        def check():
            if clock[0] == 0:
                clock[0] += 120
                adapter._human_seconds += 120
        def wait(_):
            clock[0] += .1
        adapter._check = check
        adapter.page.wait_for_timeout.side_effect = wait
        conditions = iter([False, False, True])
        with patch('wt_media_agent.platforms.bilibili.dom.publish_page.time.monotonic', side_effect=lambda: clock[0]):
            self.assertTrue(adapter._wait(lambda: next(conditions)))

    def test_upload_proof_uses_original_request_not_response_location(self):
        from urllib.parse import urlencode
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / 'video.mp4'
            video.write_bytes(b'fixed video')
            adapter = BrowserPublisher()
            adapter._payload = MagicMock(video=video)
            response = MagicMock()
            response.url = 'https://member.bilibili.com/preupload'
            response.request.url = response.url + '?' + urlencode({'name': video.name, 'size': video.stat().st_size})
            response.request.method = 'GET'
            response.status = 200
            response.json.return_value = {'biz_id': 777, 'upos_uri': 'upos://current-video.mp4'}
            adapter._response(response)
            self.assertEqual(adapter._cid, 777)
            self.assertEqual(adapter._filename, 'current-video')
            response.request.url = response.url + '?' + urlencode({'name': 'other.mp4', 'size': video.stat().st_size})
            adapter._cid = None
            adapter._seen_upload_responses.clear()
            adapter._response(response)
            self.assertIsNone(adapter._cid)

    def test_upload_transport_diagnostics_do_not_log_private_request_values(self):
        adapter = BrowserPublisher()
        request = MagicMock()
        request.url = 'https://member.bilibili.com/preupload?private=must-not-log'
        request.method = 'GET'
        request.failure = 'net::ERR_FAILED https://private.test/must-not-log'
        with self.assertLogs('wt_media_agent.platforms.bilibili.publisher', level='INFO') as logs:
            adapter._upload_request(request)
            adapter._upload_failed(request)
        self.assertIn('network_error=net::ERR_FAILED', str(logs.output))
        self.assertNotIn('must-not-log', str(logs.output))
        self.assertIsNone(adapter._cid)

    def test_tag_response_diagnostics_show_codes_without_private_values(self):
        adapter = BrowserPublisher()
        adapter._pending_tag = 'must-not-log'
        response = self.tag_response('/x/vupre/web/topic/tag/check?tag=must-not-log',
                                     {'code': 0, 'data': {'code': -1, 'content': '标签重复：must-not-log'}})
        with self.assertLogs('wt_media_agent.platforms.bilibili.publisher', level='INFO') as logs:
            adapter._response(response)
        self.assertIn('validator=topic_name', str(logs.output))
        self.assertIn('validation_code=-1', str(logs.output))
        self.assertIn('duplicate', str(logs.output))
        self.assertNotIn('must-not-log', str(logs.output))
        self.assertIsNone(adapter._cid)
        self.assertIn('must-not-log', adapter._rejected_tags)

    @staticmethod
    def tag_response(target, body, *, host='member.bilibili.com', status=200, method='GET'):
        response = MagicMock()
        response.url = f'https://{host}{target}'
        response.request.url = response.url
        response.request.method = method
        response.request.post_data = None
        response.status = status
        response.json.return_value = body
        return response

    def test_only_current_tags_official_validation_can_reject_it(self):
        topic_path = '/x/vupre/web/topic/tag/check'
        topic = {'code': 0, 'data': {'code': -1, 'content': '拒绝'}}
        custom = {'code': 0, 'data': {'code': -1, 'msg': '拒绝'}}
        cases = (
            ('/x/app/h5/archive/tag/info?tag_name=current', custom, {}, True),
            (f'{topic_path}?tag=current', topic, {}, True),
            (f'{topic_path}?tag=other&suggestion=current', topic, {}, False),
            (f'{topic_path}?tag=&tag=current', topic, {}, False),
            ('/x/vupre/web/tag/recommend?tag=current', topic, {}, False),
            (f'{topic_path}?tag=current', topic, {'host': 'other.example'}, False),
            (f'{topic_path}?tag=current', topic, {'status': 503}, False),
            (f'{topic_path}?tag=current', topic, {'method': 'POST'}, False),
            (f'{topic_path}?tag=current', {**topic, 'code': -101}, {}, False),
            (f'{topic_path}?tag=current', {'code': 0, 'data': {'code': 0}}, {}, False),
            (f'{topic_path}?tag=current', {'code': 0, 'data': {'code': -1}}, {}, False),
        )
        for target, body, kwargs, rejected in cases:
            with self.subTest(target=target, body=body, kwargs=kwargs):
                adapter = BrowserPublisher()
                adapter._pending_tag = 'current'
                adapter._response(self.tag_response(target, body, **kwargs))
                self.assertEqual('current' in adapter._rejected_tags, rejected)

    def test_owned_worker_upload_response_reaches_same_frozen_input_validation(self):
        from urllib.parse import urlencode
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / 'video.mp4'
            video.write_bytes(b'fixed video')
            adapter = BrowserPublisher()
            page = MagicMock()
            adapter.protect_scene(page)
            adapter._payload = MagicMock(video=video)
            callbacks = {call.args[0]: call.args[1] for call in page.context.on.call_args_list}
            response = MagicMock()
            response.url = 'https://member.bilibili.com/preupload'
            response.status = 200
            response.request.url = response.url + '?' + urlencode({'name': video.name, 'size': video.stat().st_size})
            response.request.method = 'GET'
            response.request.service_worker.url = 'https://member.bilibili.com/service-worker.js'
            response.json.return_value = {'biz_id': 777, 'upos_uri': 'upos://current-video.mp4'}
            callbacks['response'](response)
            self.assertEqual(adapter._cid, 777)
            adapter._cid = None
            response.request.url = response.url + '?' + urlencode({'name': 'another.mp4', 'size': video.stat().st_size})
            adapter._seen_upload_responses.clear()
            callbacks['response'](response)
            self.assertIsNone(adapter._cid)
            response.request.service_worker.url = 'https://unrelated.test/sw.js'
            callbacks['response'](response)
            self.assertIsNone(adapter._cid)
            # Dedicated/background SDK requests may have no service worker.
            response.request.service_worker = None
            response.request.url = response.url + '?' + urlencode({'name': video.name, 'size': video.stat().st_size})
            adapter._seen_upload_responses.clear()
            callbacks['response'](response)
            self.assertEqual(adapter._cid, 777)

    def test_non_success_upload_is_diagnosed_without_accepting_or_logging_url(self):
        from urllib.parse import urlencode
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / 'video.mp4'
            video.write_bytes(b'fixed video')
            adapter = BrowserPublisher()
            adapter._payload = MagicMock(video=video)
            response = MagicMock()
            response.status = 412
            response.url = 'https://member.bilibili.com/preupload'
            response.request.url = response.url + '?' + urlencode({'name': video.name, 'size': video.stat().st_size, 'private': 'must-not-log'})
            with self.assertLogs('wt_media_agent.platforms.bilibili.publisher', level='INFO') as logs:
                adapter._response(response)
            self.assertIsNone(adapter._cid)
            response.json.assert_not_called()
            self.assertIn('http_status=412 current_video=True', str(logs.output))
            self.assertNotIn('must-not-log', str(logs.output))

    def test_closed_response_never_supplies_upload_or_submission_proof(self):
        from playwright.sync_api import Error as PlaywrightError
        adapter = BrowserPublisher()
        response = MagicMock()
        response.url = 'https://member.bilibili.com/x/vupre/web/archive/pre'
        response.status = 200
        response.json.side_effect = PlaywrightError('private transport detail')
        with self.assertLogs('wt_media_agent.platforms.bilibili.publisher', level='WARNING') as logs:
            adapter._response(response)
        self.assertIsNone(adapter._pre)
        self.assertIsNone(adapter._cid)
        self.assertEqual(adapter._capture['forwarded'], 0)
        self.assertNotIn('private transport detail', str(logs.output))

    def test_guard_blocks_early_and_duplicate_post_and_drops_noise(self):
        adapter = BrowserPublisher()
        page = MagicMock()
        adapter.protect_scene(page)
        routes_by_pattern = {call.args[0]: call.args[1] for call in page.route.call_args_list}
        guard = routes_by_pattern['https://member.bilibili.com/x/**']
        self.assertIn('https://data.bilibili.com/**', routes_by_pattern)
        self.assertNotIn('**/*', routes_by_pattern)
        adapter._payload = MagicMock(content=self.content, scheduled_publish_at=None)
        adapter._cid, adapter._filename, adapter._statement_id = 777, 'uploaded-video', 7
        adapter._cover_urls = {k: self.body[k] for k in ('cover', 'cover43')}
        import json
        def request(body=None, path='/x/vu/web/add/v3'):
            route = MagicMock()
            route.request.method = 'POST'
            route.request.url = 'https://member.bilibili.com' + path
            route.request.post_data = json.dumps(body or self.body)
            return route
        early = request()
        guard(early)
        early.abort.assert_called_once()
        adapter._submitted = True
        second = request()
        guard(second)
        second.abort.assert_called_once()
        self.assertEqual(adapter._capture['forwarded'], 0)
        fresh = BrowserPublisher()
        fresh_page = MagicMock()
        fresh.protect_scene(fresh_page)
        fresh._payload, fresh._cid, fresh._filename, fresh._statement_id = adapter._payload, 777, 'uploaded-video', 7
        fresh._cover_urls = adapter._cover_urls
        fresh._submitted = True
        fresh_guard = {call.args[0]: call.args[1] for call in fresh_page.route.call_args_list}['https://member.bilibili.com/x/**']
        only = request()
        fresh_guard(only)
        only.fallback.assert_called_once()
        duplicate = request()
        fresh_guard(duplicate)
        duplicate.abort.assert_called_once()
        # 不再过度拦截平台正常草稿保存，改为放行 fallback。
        draft = request(path='/x/vupre/web/draft/add')
        fresh_guard(draft)
        draft.fallback.assert_called_once()
        # 噪声域名被直接丢弃以保护住宅代理并发。
        noise_route = MagicMock()
        routes_by_pattern['https://data.bilibili.com/**'](noise_route)
        noise_route.abort.assert_called_once()

    def test_wrapper_never_submits_after_stop_or_wrong_live_uid(self):
        payload = PublishPayload(Path('/video'), Path('/cover'), self.content, '456', space_cover=Path('/space'))
        calls = []
        implementation = MagicMock()
        @contextmanager
        def session(_):
            yield MagicMock()
        control = PublishControl(lambda: False, lambda: calls.append('prepared'), lambda: calls.append('permit'))
        publisher = BilibiliPublisher('localhost:1', browser_session_factory=session,
            identity_reader=lambda _: {'login_status': 'normal', 'platform_account_id': '999'},
            browser_factory=lambda: implementation)
        with self.assertRaises(PublicationInputError): publisher.publish(payload, control)
        self.assertEqual(calls, [])
        implementation.submit.assert_not_called()
        stopped = False
        def permit():
            nonlocal stopped
            stopped = True
        publisher = BilibiliPublisher('localhost:1', browser_session_factory=session,
            identity_reader=lambda _: {'login_status': 'normal', 'platform_account_id': '456'},
            browser_factory=lambda: implementation)
        with self.assertRaises(PublicationInputError):
            publisher.publish(payload, PublishControl(lambda: stopped, lambda: None, permit))
        implementation.submit.assert_not_called()
        with self.assertRaises(PublicationInputError): publisher.publish(payload, control)

    def test_bilibili_upload_copy_preserves_bytes_and_rejects_webp(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'cover'
            source.write_bytes(b'\x89PNG\r\n\x1a\nimage')
            result = image_upload_file(source)
            self.assertEqual(result.suffix, '.png')
            self.assertEqual(source.read_bytes(), result.read_bytes())
            self.assertEqual(result.stat().st_mode & 0o777, 0o600)
            source.write_bytes(b'RIFF0000WEBPimage')
            with self.assertRaises(PlatformFormError): image_upload_file(source)

    def test_official_cover_receipt_does_not_require_one_legacy_cdn(self):
        for value, code in [('https://archive.biliimg.com/bfs/archive/main.jpg', 0),
                            ('//archive.biliimg.com/bfs/archive/main.jpg', '0')]:
            with self.subTest(value=value):
                adapter=BrowserPublisher();response=MagicMock()
                response.url='https://member.bilibili.com/x/vu/web/cover/up'
                response.status=200;response.json.return_value={'code':code,'data':{'url':value}}
                adapter._cover_requests[response.request]='cover43'
                adapter._response(response)
                self.assertEqual(adapter._cover_urls, {'cover43':value})
                body=copy.deepcopy(self.body);body['cover43']=value
                validate_submit_body(body,self.content,cid=777,filename='uploaded-video',statement_id=7,
                                     cover_urls={'cover':body['cover'],'cover43':value})
                body['cover43']=value+'other'
                with self.assertRaises(PlatformFormError):
                    validate_submit_body(body,self.content,cid=777,filename='uploaded-video',statement_id=7,
                                         cover_urls={'cover':body['cover'],'cover43':value})

    def test_context_submission_response_belongs_only_to_authorized_request(self):
        adapter=BrowserPublisher();response=MagicMock()
        response.url='https://member.bilibili.com/x/vu/web/add/v3'
        response.status=200;response.json.return_value={'code':0,'data':{'aid':123}}
        adapter._request=response.request
        adapter._capture.update(count=1,forwarded=1)
        adapter._context_upload_response(response)
        self.assertEqual(adapter._capture.get('json'), {'code':0,'data':{'aid':123}})
        other=MagicMock();other.url=response.url
        other.status=200;other.json.return_value={'code':0,'data':{'aid':999}}
        adapter._context_upload_response(other)
        self.assertEqual(adapter._capture['json']['data']['aid'], 123)

    def test_context_cover_response_is_bound_to_its_confirmed_export(self):
        adapter = BrowserPublisher()
        response = MagicMock()
        response.url='https://member.bilibili.com/x/vu/web/cover/up'
        response.status=200
        response.json.return_value={'code':0,'data':{'url':self.body['cover43']}}
        adapter._cover_requests[response.request]='cover43'
        adapter._context_upload_response(response)
        self.assertEqual(adapter._cover_urls, {'cover43':self.body['cover43']})
        other=MagicMock()
        other.url=response.url
        other.status=200
        other.json.return_value={'code':0,'data':{'url':self.body['cover']}}
        adapter._context_upload_response(other)
        self.assertEqual(adapter._cover_urls, {'cover43':self.body['cover43']})

    def test_cover_upload_failure_removes_only_its_temporary_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'cover'
            source.write_bytes(b'\x89PNG\r\n\x1a\nimage')
            adapter = BrowserPublisher()
            adapter.page = MagicMock()
            dialog = adapter.page.locator.return_value
            dialog.evaluate.return_value = {'known': False}
            dialog.locator.return_value.count.return_value = 1
            dialog.locator.return_value.is_checked.return_value = False
            dialog.locator.return_value.set_input_files.side_effect = OSError('upload failed')
            adapter._check = lambda: None
            adapter._cover_canvas = lambda _: None
            payload = PublishPayload(Path('/video'), source, self.content, '456', space_cover=source)
            with self.assertRaises(OSError): adapter._fill_covers(payload)
            self.assertTrue(source.exists())
            self.assertEqual(list(Path(directory).glob('*-upload.*')), [])


if __name__ == '__main__': unittest.main()
