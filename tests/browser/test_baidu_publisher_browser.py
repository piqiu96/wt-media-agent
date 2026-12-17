"""Real Chrome/Playwright controls against isolated HTML, never platform acceptance."""
import base64
import json
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from wt_media_agent.platforms.baidu.publisher import BaiduPublisher, BrowserPublisher, PlatformFormError
from wt_media_agent.platforms.publish import (
    ExistingPublicationDraft, ManualPublishReceipt, PublicationAccountActionRequired, PublicationCoverPreviewUnavailable, PublishControl, PublishPayload,
    PublicationScheduleUnavailable, parse_scheduled_publish_at,
)
from wt_media_agent.drivers.browser.session import BrowserSession

CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
FIXTURE = Path(__file__).with_name('baidu-editor.html').read_text()


class BrowserPublisherBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not CHROME.is_file():
            raise RuntimeError('Google Chrome is required for the isolated browser checks')
        cls.profile = tempfile.TemporaryDirectory(prefix='wt-publisher-browser-')
        cls.browser = subprocess.Popen([str(CHROME), '--headless=new', '--no-first-run',
            '--no-default-browser-check', '--remote-debugging-port=0',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1', '--disable-background-networking',
            '--user-data-dir='+cls.profile.name, 'about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = Path(cls.profile.name)/'DevToolsActivePort'
        deadline = time.monotonic()+15
        while not port_file.exists():
            if cls.browser.poll() is not None or time.monotonic()>deadline:
                cls.tearDownClass()
                raise RuntimeError('isolated Chrome did not start')
            time.sleep(.05)
        cls.endpoint='127.0.0.1:'+port_file.read_text().splitlines()[0]

    @classmethod
    def tearDownClass(cls):
        cls.browser.terminate()
        cls.browser.wait(timeout=10)
        cls.profile.cleanup()

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.cover=self.folder/'cover'
        self.cover.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aoykAAAAASUVORK5CYII='))
        self.cover_response=self.cover.read_bytes()
        self.portrait_cover=self.folder/'portrait-cover'
        self.portrait_cover.write_bytes(self.cover_response)
        self.video=self.folder/'video.mp4'
        self.video.write_bytes(b'fixture video; not a real platform upload')
        self.payload=PublishPayload(self.video,self.cover,{'description':'确认描述','topics':'#测试话题','declaration':'无需声明'}, 'fixture-uid',portrait_cover=self.portrait_cover)
        self.session=BrowserSession(self.endpoint).__enter__()
        self.addCleanup(self.session.close)
        self.page=self.session.page
        self.external=[]
        self.publish_posts=[]
        self.cover_processes=[]
        self.schedule_response_lost = False
        self.schedule_response_offset = 0
        self.echo_manual_schedule = False
        self.home='<meta charset="utf-8"><a href="/builder/rc/edit">发布视频</a>'
        def isolated(route):
            request=route.request
            if request.url=='https://baijiahao.baidu.com/builder/rc/home':
                route.fulfill(content_type='text/html',body=self.home)
            elif request.url in (
                    'https://baijiahao.baidu.com/builder/rc/edit',
                    'https://baijiahao.baidu.com/builder/rc/edit?type=videoV2'):
                route.fulfill(content_type='text/html',body=FIXTURE)
            elif request.url == 'https://baijiahao.baidu.com/materialui/video/compuploadvideo':
                route.fulfill(content_type='application/json',body='{"error_code":0,"mediaId":"fixture-new-video"}')
            elif request.url == 'https://baijiahao.baidu.com/pcui/video/process':
                route.fulfill(content_type='application/json',body='{"errno":0,"data":{"status":"PUBLISHED","img_frame":["fixture-frame"]}}')
            elif request.url == 'https://baijiahao.baidu.com/pcui/picture/processproxy':
                index = parse_qs(request.post_data)['index'][0]
                self.cover_processes.append(index)
                route.fulfill(content_type='application/json', body=json.dumps({
                    'errno': 0, 'ret': {'url': 'https://baijiahao.baidu.com/fixture-cover/' + index}}))
            elif request.url == 'https://baijiahao.baidu.com/fixture-recommendation':
                route.fulfill(content_type='image/svg+xml', body='<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60"><rect width="80" height="60" fill="gray"/></svg>')
            elif request.url.startswith('https://baijiahao.baidu.com/fixture-cover/'):
                route.fulfill(content_type='image/png',body=self.cover_response)
            elif request.url=='https://baijiahao.baidu.com/pcui/article/publish?type=video' and request.method=='POST':
                body = parse_qs(request.post_data)
                self.publish_posts.append(body)
                receipt = {'article_id': '1862233438702758904'}
                if self.echo_manual_schedule:
                    receipt['timer_time'] = int(body['timer_time'][0])
                if self.payload.scheduled_publish_at is not None:
                    expected = int(self.payload.scheduled_publish_at.timestamp())
                    if body.get('timer_time') != [str(expected)]:
                        route.fulfill(status=400, content_type='application/json', body='{"errno":1}')
                        return
                    if self.schedule_response_lost:
                        route.abort()
                        return
                    receipt['timer_time'] = expected + self.schedule_response_offset
                route.fulfill(content_type='application/json', body=json.dumps({'errno': 0, 'ret': receipt}))
            else:
                self.external.append(request.url)
                route.abort()
        self.isolated_route = isolated
        self.page.route('**/*',isolated)
        self.page.goto('https://baijiahao.baidu.com/builder/rc/edit')
        self.page.evaluate('window.fixtureEditor()')
        self.publisher=BrowserPublisher(timeout=.5)

    def fill(self):
        self.publisher.fill_fields(self.page,self.payload,stopped=lambda:False)

    def test_fields_cover_dialogs_and_one_matching_receipt(self):
        self.fill()
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)
        self.assertEqual(self.external,[])

    def fill_scheduled(self):
        self.payload = replace(self.payload, scheduled_publish_at=parse_scheduled_publish_at('2026-12-10T05:30:00Z'))
        self.fill()

    def test_scheduled_form_selects_padded_month_and_offscreen_time(self):
        self.page.evaluate('window.fixtureVirtualSchedule=true')
        self.payload = replace(self.payload, scheduled_publish_at=parse_scheduled_publish_at('2026-01-05T15:55:00Z'))
        self.fill()
        self.assertEqual(self.page.locator('.select-wrap').all_text_contents(), ['01月05日', '23点', '55分'])
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)

    def test_schedule_preflight_preserves_unmatched_topics_and_does_not_publish(self):
        self.page.evaluate('window.fixtureTopicsBeforeSchedule=true')
        self.fill_scheduled()
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(), '确认描述 #测试话题')
        self.assertEqual(self.page.locator('.select-wrap').all_text_contents(), ['12月10日', '13点', '30分'])
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        self.assertEqual(self.publish_posts, [])

    def test_restricted_minute_list_fails_without_substituting_the_time(self):
        self.page.evaluate('window.fixtureOnlyLastMinute=true')
        with self.assertRaises(PublicationScheduleUnavailable):
            self.fill_scheduled()
        self.assertEqual(self.page.locator('.select-wrap').nth(2).inner_text(), '0分')
        self.assertEqual(self.publish_posts, [])

    def test_scheduled_form_confirms_only_the_dialog_and_sends_the_frozen_timer(self):
        self.fill_scheduled()
        controls = self.page.locator('.select-wrap')
        self.assertEqual(controls.all_text_contents(), ['12月10日', '13点', '30分'])
        self.assertEqual(self.page.get_by_test_id('publish-btn').inner_text(), '发布')
        controls.nth(2).evaluate("node => node.textContent = '35分'")
        with self.assertRaises(PlatformFormError):
            self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        controls.nth(2).evaluate("node => node.textContent = '30分'")
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt()['platform_work_id'], '1862233438702758904')
        self.assertEqual(self.page.evaluate('window.finalClicks'), 1)
        self.assertEqual(self.publish_posts, [{
            'title': ['确认描述 #测试话题'],
            'timer_time': [str(int(self.payload.scheduled_publish_at.timestamp()))],
        }])
        self.assertEqual(self.external, [])

    def assert_scheduled_post_blocked(self, alter):
        self.fill_scheduled()
        self.page.evaluate(f'() => {{ window.fixtureAlterSchedulePost = body => {{{alter}}}; }}')
        with self.assertRaisesRegex(PlatformFormError, '定时发布请求'):
            self.publisher.submit()
        with self.assertRaisesRegex(PlatformFormError, '定时发布请求'):
            self.publisher.read_receipt()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 1)
        self.assertEqual(self.publish_posts, [])
        self.assertEqual(self.external, [])

    def test_schedule_survives_topic_confirmation_after_the_picker_closes(self):
        self.fill_scheduled()
        self.page.evaluate('window.fixtureConfirmTopics = true')
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt()['platform_work_id'], '1862233438702758904')
        self.assertEqual(len(self.publish_posts), 1)

    def test_cover_without_a_preview_has_a_separate_decode_deadline(self):
        from unittest.mock import patch

        self.page.evaluate('window.fixtureSkipLocalCoverPreview = true')
        self.publisher.timeout = 900
        wait = self.publisher._wait

        def inspect_wait(condition, *, timeout=None, stage=None, cover_index=None):
            if stage == 'cover_upload_decode':
                self.assertEqual(timeout, 15)
                timeout = .05
            return wait(condition, timeout=timeout, stage=stage, cover_index=cover_index)

        with patch.object(self.publisher, '_wait', side_effect=inspect_wait):
            with self.assertRaisesRegex(PublicationCoverPreviewUnavailable, '封面.*预览'):
                self.fill()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        self.assertEqual(self.external, [])

    def test_title_only_scheduled_post_is_blocked(self):
        self.assert_scheduled_post_blocked("body.delete('timer_time')")

    def test_immediate_mode_is_blocked(self):
        self.assert_scheduled_post_blocked("body.set('timer_time','0')")

    def test_wrong_frozen_time_is_blocked_despite_matching_picker(self):
        self.assert_scheduled_post_blocked("body.set('timer_time','1796880900')")

    def test_wrong_receipt_time_cannot_confirm_scheduled_submission(self):
        self.fill_scheduled()
        self.schedule_response_offset = 60
        self.publisher.submit()
        with self.assertRaisesRegex(PlatformFormError, 'no credible accepted video receipt'):
            self.publisher.read_receipt()
        self.assertEqual(len(self.publish_posts), 1)

    def test_lost_schedule_response_cannot_be_retried_by_the_editor(self):
        self.fill_scheduled()
        self.schedule_response_lost = True
        self.publisher.submit()
        from unittest.mock import patch
        with patch('wt_media_agent.platforms.baidu.dom.publish_page.time.monotonic', side_effect=[0, 46]):
            with self.assertRaisesRegex(PlatformFormError, 'platform receipt is unknown'):
                self.publisher.read_receipt()
        with self.assertRaisesRegex(PlatformFormError, 'cannot be repeated'):
            self.publisher.submit()
        self.assertEqual(len(self.publish_posts), 1)

    def assert_manual_editor_retained(self, publisher, button, counter, expected_text, text_locator, *,
                                      init_script=None, expected_incomplete=()):
        permissions = []
        incomplete = []

        @contextmanager
        def session_factory(endpoint):
            with BrowserSession.for_publication(endpoint) as session:
                session.page.route('**/*', self.isolated_route)
                if init_script is not None:
                    session.page.add_init_script(init_script)
                yield session

        control = PublishControl(lambda: False, lambda: None, lambda: permissions.append('handoff'),
                                 auto_submit=False, on_field_incomplete=incomplete.append)
        previous_pages = set(self.page.context.pages)
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(lambda: publisher(session_factory).publish(self.payload, control)).result(timeout=60)
        self.assertIsNone(result)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pages = [page for page in self.page.context.pages if page not in previous_pages and urlsplit(page.url).scheme == 'https']
            if pages:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(pages), 1, [(page.url, page.is_closed()) for page in self.page.context.pages])
        retained = pages[0]
        self.addCleanup(retained.close)
        self.assertEqual(retained.locator(text_locator).inner_text(), expected_text)
        self.assertEqual(retained.evaluate(counter), 0)
        self.assertEqual(permissions, ['handoff'])
        self.assertEqual(incomplete, list(expected_incomplete))
        if expected_incomplete:
            return retained
        # The operator's browser remains editable and can click after the
        # owning Playwright connection and its submission guards disconnect.
        retained.route('**/*', self.isolated_route)
        with retained.expect_response(lambda response: '/publish?' in response.url or '/add/v3' in response.url):
            target = retained.get_by_role('dialog').filter(has_text='定时发文') if self.payload.scheduled_publish_at else retained
            target.get_by_role('button', name=button, exact=True).click(timeout=5000)
        self.assertEqual(retained.evaluate(counter), 1)

    def assert_manual_receipt_observed(self, publisher, operator, *, expect_observation=True):
        handed_off = Event()
        observed = Event()
        stopped = Event()
        receipts = []

        @contextmanager
        def session_factory(endpoint):
            with BrowserSession.for_publication(endpoint) as session:
                session.page.route('**/*', self.isolated_route)
                yield session

        def record(receipt):
            receipts.append(receipt)
            observed.set()

        control = PublishControl(stopped.is_set, lambda: None, lambda: None,
                                 auto_submit=False, on_manual_receipt=record, on_manual_ready=handed_off.set)
        before = set(self.page.context.pages)
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(lambda: publisher(session_factory).publish(self.payload, control))
            editor = None
            try:
                self.assertTrue(handed_off.wait(12), pending.exception() if pending.done() else None)
                deadline = time.monotonic() + 5
                while not (set(self.page.context.pages) - before) and time.monotonic() < deadline:
                    self.page.wait_for_timeout(50)
                editor, = set(self.page.context.pages) - before
                operator(editor)
                if expect_observation:
                    deadline = time.monotonic() + 8
                    while not observed.is_set() and not pending.done() and time.monotonic() < deadline:
                        self.page.wait_for_timeout(50)
                    self.assertTrue(observed.is_set(), pending.exception() if pending.done() else None)
                    self.assertFalse(editor.is_closed())
            finally:
                if editor is not None and not editor.is_closed():
                    editor.close()
                stopped.set()
            self.assertIsNone(pending.result(timeout=10))
        return receipts

    def test_manual_observer_keeps_edited_description_and_records_only_the_owned_page(self):
        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        def operator(editor):
            self.assertEqual(editor.evaluate('window.finalClicks'), 0)
            self.page.get_by_role('button', name='发布', exact=True).click()
            editor.locator('[contenteditable]').fill('运营修改后的描述')
            editor.get_by_role('button', name='发布', exact=True).click()

        receipts = self.assert_manual_receipt_observed(publisher, operator)
        self.assertEqual(receipts, [ManualPublishReceipt('1862233438702758904', 0)])
        self.assertEqual(len(self.publish_posts), 2)

    def test_manual_observer_rejects_changed_video_even_if_platform_returns_success(self):
        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        def operator(editor):
            editor.locator('video').evaluate("video => video.src = 'data:video/mp4;base64,b2xk'")
            editor.get_by_role('button', name='发布', exact=True).click()

        self.assertEqual(self.assert_manual_receipt_observed(publisher, operator), [None])
        self.assertEqual(len(self.publish_posts), 1)

    def test_manual_observer_reads_the_operator_appointment(self):
        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        def operator(editor):
            editor.get_by_role('button', name='定时发布', exact=True).click()
            for index, value in enumerate(('12月10日', '13点', '30分')):
                editor.locator('.select-wrap').nth(index).click()
                editor.get_by_text(value, exact=True).click()
            editor.get_by_role('dialog').get_by_role('button', name='定时发布', exact=True).click()

        self.echo_manual_schedule = True
        expected = int(parse_scheduled_publish_at('2026-12-10T05:30:00Z').timestamp())
        self.assertEqual(self.assert_manual_receipt_observed(publisher, operator),
                         [ManualPublishReceipt('1862233438702758904', expected)])

    def test_manual_observer_closing_before_receipt_does_not_invent_one(self):
        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        def operator(editor):
            editor.route('**/pcui/article/publish?type=video', lambda route: route.abort())
            editor.get_by_role('button', name='发布', exact=True).click()
            editor.close()

        receipts = self.assert_manual_receipt_observed(publisher, operator, expect_observation=False)
        self.assertTrue(all(receipt is None for receipt in receipts))

    def test_manual_handoff_retains_editor_after_disconnect(self):
        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})
        self.assert_manual_editor_retained(publisher, '发布', 'window.finalClicks',
                                           '确认描述 #测试话题', '[contenteditable]')
        self.assertEqual(self.external, [])

    def test_manual_scheduled_handoff_leaves_the_real_confirmation_for_the_operator(self):
        self.payload = replace(self.payload, scheduled_publish_at=parse_scheduled_publish_at('2026-12-10T05:30:00Z'))

        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        with patch('wt_media_agent.platforms.baidu.dom.publish_page.validate_schedule_window'):
            self.assert_manual_editor_retained(publisher, '定时发布', 'window.finalClicks',
                                               '确认描述 #测试话题', '[contenteditable]')
        self.assertEqual(self.external, [])

    def test_manual_still_hands_off_when_cover_and_appointment_cannot_be_filled(self):
        self.payload = replace(self.payload, scheduled_publish_at=parse_scheduled_publish_at('2026-12-10T05:30:00Z'))

        def publisher(factory):
            return BaiduPublisher(self.endpoint, browser_session_factory=factory,
                browser_factory=lambda: BrowserPublisher(timeout=2),
                identity_reader=lambda endpoint: {'login_status': 'normal', 'platform_account_id': 'fixture-uid'})

        with patch('wt_media_agent.platforms.baidu.dom.publish_page.validate_schedule_window'):
            retained = self.assert_manual_editor_retained(publisher, '定时发布', 'window.finalClicks',
                '确认描述 #测试话题', '[contenteditable]',
                init_script='window.fixtureNeverPortraitPreview = true; window.fixtureOnlyLastMinute = true',
                expected_incomplete=('竖版封面', '预约时间'))
        self.assertEqual(retained.locator('[data-testid=cover-preview] img').first.get_attribute('src'),
                         'https://baijiahao.baidu.com/fixture-cover/0')
        self.assertEqual(retained.locator('[data-testid=select-cover]').inner_text(), '选择封面')
        self.assertEqual(self.cover_processes, ['0', '1'])
        self.assertTrue(retained.get_by_text('59分', exact=True).is_visible())
        self.assertEqual(self.publish_posts, [])
        self.assertEqual(self.external, [])

    def test_stop_and_changed_field_never_click_final(self):
        self.fill()
        self.publisher._stopped=lambda:True
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.publisher._stopped=lambda:False
        self.page.locator('[contenteditable]').fill('unexpected edit')
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_form_mismatch_diagnostic_identifies_only_the_changed_invariant(self):
        self.fill()
        self.page.locator('[contenteditable]').fill('private unexpected content')
        with self.assertLogs('wt_media_agent.platforms.baidu.publisher',level='INFO') as captured:
            with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertIn('text_changed=True declaration_changed=False covers_changed=False dialog_changed=False', str(captured.output))
        self.assertNotIn('private unexpected content',str(captured.output))
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_cover_configuration_waits_for_current_uploaded_video_processing(self):
        self.page.context.add_init_script('window.fixtureVideoProcessingDelayed=true')
        entered=[]
        self.publisher.timeout=3
        self.publisher.fill_fields=lambda *a,**kw: entered.append(self.page.evaluate('window.fixtureVideoProcessed===true'))
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(entered,[True])

    def test_detail_check_uses_current_profile_context_and_closes_its_tab(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import patch

        from wt_media_agent.platforms.baidu.publication_check import BaiduPublicationChecker
        from wt_media_agent.platforms.publication_check import (
            PublicationCheckControl, PublicationReference,
        )

        context = self.page.context
        context.route('https://baijiahao.baidu.com/builder/app/appinfo', lambda route: route.fulfill(
            content_type='application/json', body='{"errno":0,"data":{"user":{"app_id":6572476037}}}'))
        before = len(context.pages)
        submission = '1882371730190912814'
        reader = BaiduPublicationChecker(browser_session_factory=lambda _: nullcontext(
            SimpleNamespace(page=context.new_page())))
        detail = {'status': 200, 'json': {'errno': 0, 'data': {
            'id': submission, 'status': 'review', 'is_published': 0}}}
        control = PublicationCheckControl(
            current=lambda: True,
            browser_fallback_allowed=True,
            read_environment=dict,
            browser=lambda: nullcontext(self.endpoint),
            load_session=lambda: None,
        )
        with patch('wt_media_agent.platforms.baidu.publication_check._browser_fetch', return_value=detail):
            result = reader.check(PublicationReference('6572476037', submission, {}), control)
        self.assertEqual(result.conclusion, 'reviewing')
        self.assertEqual(len(context.pages), before)
        self.assertFalse(self.page.is_closed())

    def test_identity_recheck_reuses_active_browser_context_and_closes_own_tab(self):
        from wt_media_agent.platforms.baidu.identity import read_baidu_identity
        context = self.page.context
        context.route('https://baijiahao.baidu.com/builder/app/appinfo', lambda route: route.fulfill(
            content_type='application/json', body='{"errno":0,"data":{"user":{"app_id":6572476037}}}'))
        before = len(context.pages)
        self.assertEqual(read_baidu_identity(self.endpoint, browser_context=context),
                         {'login_status':'normal', 'platform_account_id':'6572476037'})
        self.assertEqual(len(context.pages), before)
        self.assertFalse(self.page.is_closed())

    def test_recommended_image_is_not_frozen_before_selected_cover_arrives(self):
        self.page.evaluate('window.fixtureIntermediateRecommendation=true')
        self.fill()
        self.assertTrue(all('/fixture-cover/' in source for source in self.publisher._covers))
        self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 1)

    def test_portrait_waits_for_a_new_decoded_crop_before_confirming(self):
        self.page.evaluate('window.fixtureDelayedPortraitCrop=true')
        self.publisher.timeout = 3
        self.fill()
        self.assertEqual(self.cover_processes, ['0', '1'])
        self.assertEqual(self.publisher._covers, [
            'https://baijiahao.baidu.com/fixture-cover/0',
            'https://baijiahao.baidu.com/fixture-cover/1',
        ])
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        self.assertEqual(self.publish_posts, [])

    def test_temporary_cover_preview_is_not_frozen_before_platform_upload_finishes(self):
        self.fill()
        self.assertTrue(all(value.startswith('https://') for value in self.publisher._covers))
        self.page.wait_for_timeout(250)
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_cover_without_platform_upload_completion_cannot_submit(self):
        self.page.evaluate('window.fixtureTemporaryCoversOnly=true')
        with self.assertRaises(PlatformFormError):self.fill()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_uploaded_cover_url_rotation_preserves_confirmed_image(self):
        self.fill()
        self.page.locator('[data-testid=cover-preview] img').first.evaluate("e=>e.src='https://baijiahao.baidu.com/fixture-cover/0?renewed=1#editor-preview'")
        self.page.wait_for_function("document.querySelector('[data-testid=cover-preview] img').complete")
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_observed_http_cover_preview_preserves_confirmed_image(self):
        self.publisher.timeout = 2
        self.fill()
        self.page.route('http://baijiahao.baidu.com/fixture-cover/*',
                        lambda route: route.fulfill(content_type='image/png', body=self.cover_response))
        self.page.locator('[data-testid=cover-preview] img').first.evaluate(
            "e=>e.src='http://baijiahao.baidu.com/fixture-cover/0?http-preview=1'")
        self.page.wait_for_function("document.querySelector('[data-testid=cover-preview] img').complete")
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(), {'platform_work_id': '1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'), 1)

    def test_http_dom_cover_matches_exact_browser_upgraded_response(self):
        self.publisher.timeout = 2
        self.fill()
        self.page.route('http://baijiahao.baidu.com/fixture-cover/*',
                        lambda route: route.fulfill(status=302, headers={
                            'location': route.request.url.replace('http:', 'https:', 1)}))
        self.page.locator('[data-testid=cover-preview] img').first.evaluate(
            "e=>e.src='http://baijiahao.baidu.com/fixture-cover/0?upgraded=1'")
        self.page.wait_for_function("document.querySelector('[data-testid=cover-preview] img').complete")
        self.publisher._image_responses = {key: value for key, value in
            self.publisher._image_responses.items() if not key.startswith('http:')}
        self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 1)

    def test_changed_cover_bytes_never_submit_even_when_the_url_is_unchanged(self):
        self.fill()
        self.cover_response=b'changed upstream image bytes; same URL'
        self.page.evaluate("async()=>{const source=document.querySelector('[data-testid=cover-preview] img').src;await (await fetch(source,{cache:'reload'})).arrayBuffer()}")
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_same_uploaded_cover_can_be_rendered_from_local_data_or_blob(self):
        self.fill()
        raw=base64.b64encode(self.cover_response).decode()
        self.page.locator('[data-testid=cover-preview] img').first.evaluate("(e, raw)=>e.src='data:image/png;base64,'+raw",raw)
        self.page.locator('[data-testid=cover-preview] img').nth(1).evaluate("async(e,raw)=>e.src=URL.createObjectURL(await (await fetch('data:image/png;base64,'+raw)).blob())",raw)
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_submit_waits_for_the_current_cover_response_to_arrive(self):
        self.fill()
        responses=dict(self.publisher._image_responses)
        self.publisher._image_responses.clear()
        self.page.once('console',lambda _:self.publisher._image_responses.update(responses))
        self.page.evaluate("setTimeout(()=>console.log('fixture image response ready'),150)")
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_local_path_over_50_mib_uses_actual_browser_file_input(self):
        with self.video.open('wb') as file:
            file.truncate(64*1024*1024)
        self.page.locator('input[type=file][accept=".mp4"]').set_input_files(str(self.video))
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'),64*1024*1024)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.assertEqual(self.external,[])

    def test_invisible_or_empty_passport_widget_does_not_fail(self):
        self.publisher.page = self.page
        for markup in ('<div class="passMod_dialog-wrapper" style="width:100px;height:100px;opacity:0">security verification</div>',
                       '<div class="passMod_dialog-wrapper" style="width:100px;height:100px"></div>'):
            self.page.evaluate('(html)=>document.body.insertAdjacentHTML("beforeend",html)', markup)
            self.assertEqual(self.publisher._check(), '/builder/rc/edit')
            self.page.locator('.passMod_dialog-wrapper').evaluate('(e)=>e.remove()')

    def test_transient_passport_widget_settles_without_failing(self):
        self.publisher.page = self.page
        self.page.evaluate("""() => {
          const e=document.createElement('div');e.className='passMod_dialog-wrapper';
          e.textContent='security verification';document.body.append(e);
          setTimeout(()=>e.remove(),150);
        }""")
        self.assertEqual(self.publisher._check(), '/builder/rc/edit')

    def test_visible_home_card_is_used_without_hovering_transient_menu(self):
        self.publisher.timeout = 2
        self.home='''<meta charset="utf-8"><div id="home-statistic-card"><a href="/builder/rc/edit">发布视频</a></div>
        <div id="home-publish-btn" onmouseenter="window.menuShown=true;document.querySelector('.cheetah-popover-inner').hidden=false">＋</div>
        <div class="cheetah-popover-inner" hidden><a href="/builder/rc/edit">发布视频</a></div>'''
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertFalse(self.page.evaluate('Boolean(window.menuShown)'))
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'), self.video.stat().st_size)
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)

    def test_persistent_passport_challenge_raises_verification_error(self):
        self.home+='<div class="passMod_dialog-wrapper">security verification</div>'
        with self.assertRaises(PublicationAccountActionRequired) as ctx:
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertTrue(ctx.exception.verification)
        self.assertEqual(self.page.evaluate('window.finalClicks || 0'),0)
        self.assertEqual(self.publish_posts,[])

    def test_full_navigation_upload_and_fill_do_not_submit(self):
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'),self.video.stat().st_size)
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def collapsed_home(self):
        self.home='''<meta charset="utf-8"><div id="home-publish-btn" onmouseenter="window.menuShown=true;document.querySelector('a').style.opacity=1;document.querySelector('a').style.pointerEvents='auto'">＋</div><a style="opacity:0;pointer-events:none" href="/builder/rc/edit">发布视频</a>'''

    def test_delayed_publish_menu_does_not_capture_home_card_locator(self):
        self.publisher.timeout = 2
        self.home='''<meta charset="utf-8"><div id="home-statistic-card"></div>
        <div id="home-publish-btn" onmouseenter="setTimeout(()=>document.body.insertAdjacentHTML('beforeend', '<div class=&quot;cheetah-popover-inner&quot;><a href=&quot;/builder/rc/edit&quot;>发布视频</a></div>'),200)">＋</div>'''
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(), '确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        self.assertEqual(self.external, [])

    def test_duplicate_home_card_and_menu_labels_select_open_menu(self):
        self.publisher.timeout = 2
        self.home='''<meta charset="utf-8"><div id="home-statistic-card"><a href="/builder/rc/edit">发布视频</a></div>
        <div id="home-publish-btn" onmouseenter="document.querySelector('.cheetah-popover-inner').hidden=false">＋</div>
        <div class="cheetah-popover-inner" hidden><a href="/builder/rc/edit">发布视频</a></div>'''
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.assertEqual(self.external,[])

    def test_collapsed_home_menu_is_opened_before_upload(self):
        self.collapsed_home()
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'),self.video.stat().st_size)
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.assertEqual(self.external,[])

    def test_hidden_video_item_does_not_block_opening_visible_publish_menu(self):
        self.publisher.timeout = 2
        self.home='''<meta charset="utf-8"><div id="home-publish-btn"
          onmouseenter="sessionStorage.setItem('fixtureMenuShown','1');document.querySelector('.cheetah-popover-inner').hidden=false">＋</div>
          <div class="cheetah-popover-inner" hidden><a href="/builder/rc/edit">发布视频</a></div>'''
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.evaluate("sessionStorage.getItem('fixtureMenuShown')"), '1')
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'), self.video.stat().st_size)
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
        self.assertEqual(self.external, [])

    def test_portal_placement_is_ready_before_click_without_diagnostic_delay(self):
        self.home='''<meta charset="utf-8"><div id="home-publish-btn" style="width:40px;height:40px"
        onmouseleave="if(!window.placed){const a=document.querySelector('a');a.style.opacity=0;a.style.pointerEvents='none'}"
        onmouseenter="const a=document.querySelector('a');a.style.opacity=1;a.style.pointerEvents='auto';
        setTimeout(()=>{window.placed=true;a.style.top='100px'},1200)">＋</div>
        <a href="/builder/rc/edit" style="position:absolute;top:1400px;opacity:0;pointer-events:none">发布视频</a>
        <script>window.addEventListener('scroll',()=>{if(!window.placed){
        const a=document.querySelector('a');a.style.opacity=0;a.style.pointerEvents='none'}})</script>'''
        self.publisher._record_failure=lambda *args,**kwargs:None
        self.publisher.timeout=2
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'),self.video.stat().st_size)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.assertEqual(self.external,[])

    def test_stop_after_opening_home_menu_never_enters_editor(self):
        self.collapsed_home()
        with self.assertRaises(PlatformFormError):
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:self.page.evaluate('Boolean(window.menuShown)'))
        self.assertTrue(self.page.evaluate('window.menuShown'))
        self.assertTrue(self.page.url.endswith('/builder/rc/home'))
        self.assertEqual(self.external,[])

    def test_editor_route_is_used_when_popup_disappears_during_pointer_move(self):
        self.home = '''<meta charset="utf-8">
        <div id="home-publish-btn" style="width:40px;height:40px" onmouseenter="popup.hidden=false">＋</div>
        <div id="popup" class="cheetah-popover-inner" hidden style="position:absolute;top:90px">
          <a href="/builder/rc/edit" onmousemove="this.closest('div').hidden=true">发布视频</a>
        </div>'''
        self.publisher.timeout = 2
        self.publisher.fill_form(self.page, self.payload, stopped=lambda: False)
        self.assertTrue(self.page.url.endswith('/builder/rc/edit?type=videoV2'))
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'), self.video.stat().st_size)
        self.assertEqual(self.publish_posts, [])

    def test_delayed_portrait_preview_uses_poll_budget_instead_of_action_timeout(self):
        self.page.evaluate('window.fixtureDelayedPortrait=true')
        self.page.set_default_timeout(200)
        self.publisher.timeout=2
        self.fill()
        self.assertEqual(self.page.locator('[data-testid=cover-preview] img').count(),2)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_stop_while_portrait_preview_is_missing_remains_responsive(self):
        self.page.evaluate('window.fixtureDelayedPortrait=true')
        self.page.set_default_timeout(200)
        self.publisher.timeout=2
        checks=0
        def stopped():
            nonlocal checks
            if self.page.evaluate('Boolean(window.fixturePreviewWaiting)'):
                checks+=1
            return checks>=3
        with self.assertRaises(PlatformFormError):
            self.publisher.fill_fields(self.page,self.payload,stopped=stopped)
        self.assertEqual(checks,3)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_existing_preview_waits_for_the_selected_cover_replacement(self):
        self.page.evaluate('window.fixtureStalePreview=true')
        previous=self.page.locator('[data-testid=cover-preview] img').first.get_attribute('src')
        self.publisher.timeout=3
        self.fill()
        self.page.wait_for_function('old=>document.querySelector(\'[data-testid=cover-preview] img\').src!==old',arg=previous)
        actual=self.page.locator('[data-testid=cover-preview] img').evaluate_all('(es)=>es.map(e=>e.src)')
        self.assertEqual(self.publisher._covers,actual)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_unchanged_existing_preview_cannot_confirm_a_new_cover(self):
        self.page.evaluate('window.fixtureNeverPreview=true')
        self.publisher.timeout=.3
        with self.assertRaises(PlatformFormError):self.fill()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_cover_failure_or_security_check_stops_without_submission(self):
        self.page.evaluate("document.querySelector('#dialogs').addEventListener('change',e=>e.stopPropagation(),true)")
        # An invalid image never decodes, so form completion must time out.
        self.cover.write_bytes(b'\xff\xd8\xffinvalid fixture image')
        with self.assertRaises(PublicationCoverPreviewUnavailable):self.fill()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)
        self.page.evaluate("document.body.insertAdjacentHTML('beforeend','<div class=passMod_dialog-wrapper>security verification</div>')")
        with self.assertRaisesRegex(PublicationAccountActionRequired, '安全验证'):
            self.publisher._check()

    def test_browser_repeated_publish_request_is_blocked_and_result_stays_unknown(self):
        self.fill()
        self.publisher.submit()
        self.publisher.read_receipt()
        repeated=self.page.evaluate("""async () => {
            try {await fetch('/pcui/article/publish?type=video', {method:'POST', body:new URLSearchParams({title:document.querySelector('[contenteditable]').innerText})}); return 'accepted'}
            catch {return 'blocked'}
        }""")
        self.assertEqual(repeated,'blocked')
        with self.assertRaises(PlatformFormError):self.publisher.read_receipt()
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_visible_fields_do_not_hide_incomplete_upload(self):
        self.page.add_init_script('window.fixtureUploadStalled=true')
        with self.assertRaises(PlatformFormError):
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_manual_requires_confirmed_video_even_if_fields_are_visible(self):
        self.page.add_init_script('window.fixtureUploadStalled=true')
        with self.assertRaises(PlatformFormError):
            self.publisher.fill_form(self.page, self.payload, stopped=lambda: False, manual=True)
        self.assertEqual(self.cover_processes, [])
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)

    def test_video_thumbnail_cannot_mask_failed_local_cover_decode(self):
        # The real modal also creates fresh blob images for video-frame choices.
        # A failed local cover must not become ready merely because those decode.
        self.page.evaluate('''() => document.querySelector('#dialogs').addEventListener('change', e => {
            const thumbnail=document.createElement('img');
            thumbnail.src=URL.createObjectURL(new Blob(['<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"/>'], {type:'image/svg+xml'}));
            e.target.closest('[role=dialog]').append(thumbnail);
        })''')
        self.cover.write_bytes(b'\xff\xd8\xffinvalid cover image')
        with self.assertRaises(PublicationCoverPreviewUnavailable):self.fill()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_upload_restart_after_form_fill_blocks_final_click(self):
        self.fill()
        self.page.evaluate("document.querySelector('#cover-tabs-container').insertAdjacentHTML('beforeend','<p>上传中 25%</p>')")
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_publication_text_is_not_treated_as_video_upload_status(self):
        self.payload=PublishPayload(self.video,self.cover,{
            'description':'上传中也能剪辑：胜率提升25%的游戏复盘',
            'topics':'#测试话题','declaration':'无需声明'}, 'fixture-uid',portrait_cover=self.portrait_cover)
        self.fill()
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),
                         '上传中也能剪辑：胜率提升25%的游戏复盘 #测试话题')
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_recovered_editor_is_preserved_without_reupload_or_submit(self):
        self.page.add_init_script('window.fixtureRestoreEditor=true')
        with self.assertRaisesRegex(ExistingPublicationDraft,'prior video'):
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertIsNone(self.page.evaluate('window.selectedVideoSize'))
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'default filename')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_manual_draft_conflict_raises_existing_draft(self):
        self.page.add_init_script('window.fixtureRestoreEditor = true')
        with self.assertRaisesRegex(ExistingPublicationDraft, 'prior video'):
            self.publisher.fill_form(self.page, self.payload, stopped=lambda: False, manual=True)
        self.assertIsNone(self.page.evaluate('window.selectedVideoSize'))
        self.assertEqual(self.publish_posts, [])

    def test_matching_unsubmitted_draft_replaces_current_video_without_adding_another(self):
        self.page.add_init_script("window.fixtureRestoreEditor=true;window.fixtureMatchingDraft=true")
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False,replace_matching_draft=True)
        self.assertEqual(self.page.evaluate('window.selectedVideoSize'),self.video.stat().st_size)
        self.assertIsNone(self.page.evaluate('window.addedVideoSize'))
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_matching_text_without_explicit_prior_attempt_proof_is_preserved(self):
        self.page.add_init_script("window.fixtureRestoreEditor=true;window.fixtureMatchingDraft=true")
        with self.assertRaisesRegex(ExistingPublicationDraft,'prior video'):
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertIsNone(self.page.evaluate('window.selectedVideoSize'))
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_matching_draft_without_new_video_identity_cannot_reach_submit(self):
        self.page.add_init_script("window.fixtureRestoreEditor=true;window.fixtureMatchingDraft=true;window.fixtureKeepOldVideo=true")
        with self.assertRaises(PlatformFormError):
            self.publisher.fill_form(self.page,self.payload,stopped=lambda:False,replace_matching_draft=True)
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_new_video_with_empty_covers_can_upload_and_fill_both_covers(self):
        self.page.add_init_script('window.fixtureBlankCovers=true')
        self.publisher.fill_form(self.page,self.payload,stopped=lambda:False)
        self.assertEqual(self.page.locator('[data-testid=select-cover]').count(),0)
        self.assertEqual(self.page.evaluate('window.coverUploadNames'),['cover-upload.png','portrait-cover-upload.png'])
        self.assertEqual(self.page.locator('[data-testid=cover-preview] img').count(),2)
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),0)

    def test_topic_confirmation_preserves_literal_text_and_one_final_click(self):
        self.fill()
        self.page.evaluate('window.fixtureConfirmTopics=true')
        self.publisher.submit()
        self.assertEqual(self.page.locator('[role=dialog]:visible').count(),0)
        self.assertEqual(self.publisher.read_receipt(),{'platform_work_id':'1862233438702758904'})
        self.assertEqual(self.page.locator('[contenteditable]').inner_text(),'确认描述 #测试话题')
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_changed_text_in_topic_confirmation_is_not_submitted(self):
        self.fill()
        self.page.evaluate('window.fixtureConfirmTopics=true;window.fixtureChangeTopicsText=true')
        with self.assertRaises(PlatformFormError):self.publisher.submit()
        self.assertEqual(self.page.locator('[role=dialog]:visible').count(),1)
        self.assertEqual(self.page.evaluate('window.finalClicks'),1)

    def test_blue_topic_dropdown_selects_real_topics_and_verifies_submit(self):
        self.page.evaluate("""() => {
            window.fixtureTopicCatalog = {
                '三角洲行动': [
                    {id: '169912586968523052', title: '三角洲行动', readCount: '41.6亿次阅读'},
                    {id: '2', title: '三角洲行动手游', readCount: '1467.2万次阅读'},
                ],
                '游戏更新': [
                    {id: '166740268046998535', title: '游戏更新', readCount: '74.3万次阅读'},
                ],
                '不存在的话题': [
                    {id: '0', title: '不存在的话题', readCount: '新建话题'},
                ],
            };
            window.fixtureEditor();
        }""")
        self.payload = replace(
            self.payload,
            content={
                'description': '三角洲：白嫖新皮肤别漏领',
                'topics': '#三角洲行动 #游戏更新',
                'declaration': '无需声明',
            },
        )
        self.fill()
        tags = self.page.locator('[contenteditable=true] span.video-title-tag[data-tag-type="topic"]')
        self.assertEqual(tags.count(), 2)
        self.assertEqual(
            tags.evaluate_all("es => es.map(e => [e.getAttribute('data-tag-id'), e.textContent])"),
            [['169912586968523052', '#三角洲行动#'], ['166740268046998535', '#游戏更新#']],
        )
        self.assertEqual(
            self.publisher._description,
            '三角洲：白嫖新皮肤别漏领 #三角洲行动# #游戏更新#',
        )
        self.publisher.submit()
        self.assertEqual(self.publisher.read_receipt(), {'platform_work_id': '1862233438702758904'})
        self.assertEqual(self.publish_posts, [{
            'title': ['三角洲：白嫖新皮肤别漏领 #三角洲行动# #游戏更新#'],
            'bjhtopic_ids[0]': ['169912586968523052'],
            'bjhtopic_ids[1]': ['166740268046998535'],
        }])

    def test_blue_topic_chip_tampering_blocks_submit(self):
        self.page.evaluate("""() => {
            window.fixtureTopicCatalog = {
                '三角洲行动': [{id: '169912586968523052', title: '三角洲行动', readCount: '41.6亿次阅读'}],
            };
            window.fixtureEditor();
        }""")
        self.payload = replace(
            self.payload,
            content={'description': '确认描述', 'topics': '#三角洲行动', 'declaration': '无需声明'},
        )
        self.fill()
        # Strip the blue chip wrapper while preserving identical textContent -> must be caught!
        self.page.evaluate("""() => {
            const ed = document.querySelector('[contenteditable]');
            ed.textContent = ed.textContent;
        }""")
        with self.assertRaises(PlatformFormError):
            self.publisher.submit()
        self.assertEqual(self.page.evaluate('window.finalClicks'), 0)
