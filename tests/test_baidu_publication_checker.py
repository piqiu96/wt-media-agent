"""The native and browser transports use the same original-submission detail protocol."""
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, call

from wt_media_agent.platforms.baidu import publication_check as baidu
from wt_media_agent.platforms.publication_check import PublicationCheckControl, PublicationReference
from wt_media_agent.platforms.core.errors import ProfileHttpError

DETAIL = 'https://baijiahao.baidu.com/pcui/article/auditinfodetail?article_id=123'
PREVIEW = 'https://baijiahao.baidu.com/builder/preview/s?id=123'
PUBLIC = 'https://mbd.baidu.com/newspage/data/videolanding?nid=sv_456'


class BaiduPublicationCheckerTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.read_identity.return_value = {'login_status': 'normal', 'platform_account_id': '9'}
        self.row = {'id': '123', 'article_id': '456', 'nid': '456', 'status': 'review', 'is_published': 0,
                    'url': PREVIEW.replace('https:', 'http:')}
        self.client.read_submission.return_value = self.row
        self.client.read_work_url.return_value = PUBLIC
        self.browser = Mock(return_value=nullcontext('127.0.0.1:1234'))
        self.session = MagicMock()
        self.browser_session = Mock(return_value=self.session)
        self.page = self.session.__enter__.return_value.page
        self.reference = PublicationReference('9', '123', {'description': 'unrelated title '}, PREVIEW)
        self.checker = baidu.BaiduPublicationChecker(client_factory=lambda _: self.client,
            browser_session_factory=self.browser_session,
            identity_reader=lambda _: {'login_status': 'normal', 'platform_account_id': '9'})

    def control(self, *, fallback=True):
        return PublicationCheckControl(current=lambda: True, browser_fallback_allowed=fallback,
                                       read_environment=lambda: {}, browser=self.browser)

    def published(self):
        self.row.update(status='publish', is_published=1, publish_at='2026-11-20 18:13:26',
                        publish_time='2026-11-20 18:12:53')

    def test_pending_detail_does_not_open_browser_or_resolve_work_url(self):
        result = self.checker.check(self.reference, self.control())
        self.assertEqual(result.conclusion, 'reviewing')
        self.client.read_submission.assert_called_once_with('123')
        self.client.read_work_url.assert_not_called()
        self.browser.assert_not_called()
        self.client.close.assert_called_once()

    def test_analyzing_and_auditing_stay_in_review_even_with_publication_flag(self):
        from dataclasses import replace

        control = replace(self.control(), load_session=Mock(return_value=Mock(cookies=[])),
                          confirm_session=Mock())
        for status in ('analyze', 'audit'):
            with self.subTest(status=status):
                self.client.read_submission.return_value = dict(
                    self.row, status=status, is_published=1)
                result = self.checker.check(self.reference, control)
                self.assertEqual((result.conclusion, result.lookup_result), ('reviewing', 'found'))
                self.assertEqual(result.submission_id, '123')
                self.assertEqual(result.work_id, '')
                self.assertEqual(result.work_url, '')
                self.assertIsNone(result.published_at)
        self.client.read_work_url.assert_not_called()
        self.browser.assert_not_called()

    def test_published_detail_uses_backend_publish_at_without_opening_browser(self):
        self.published()
        result = self.checker.check(self.reference, self.control())
        self.assertEqual(result.conclusion, 'published')
        self.assertEqual(result.work_url, PUBLIC)
        self.assertEqual(result.published_at.astimezone(timezone.utc),
                         datetime(2026, 11, 20, 10, 13, 26, tzinfo=timezone.utc))
        self.client.read_work_url.assert_called_once_with(PREVIEW, '456')
        self.browser.assert_not_called()

    def test_approved_scheduled_submission_stays_in_review_until_public(self):
        self.row.update(status='pre_publish', is_published=1, timer_time=1796719800,
                        publish_at='2026-12-08 15:52:13')

        result = self.checker.check(self.reference, self.control(fallback=False))

        self.assertEqual((result.conclusion, result.lookup_result), ('reviewing', 'found'))
        self.assertEqual(result.submission_id, '123')
        self.assertEqual(result.target_url, PREVIEW)
        self.assertEqual(result.work_id, '')
        self.assertEqual(result.work_url, '')
        self.assertIsNone(result.published_at)
        self.client.read_work_url.assert_not_called()
        self.browser.assert_not_called()

    def test_foreign_uid_blocks_before_submission_query(self):
        self.client.read_identity.return_value['platform_account_id'] = '10'
        self.assertEqual(self.checker.check(self.reference, self.control()).lookup_result, 'blocked')
        self.client.read_submission.assert_not_called()
        self.browser.assert_not_called()

    def test_exhausted_fallback_stops_and_diagnostic_omits_account_details(self):
        self.client.read_identity.return_value = {'login_status': 'expired', 'platform_account_id': 'private-secret'}
        with self.assertLogs(baidu.logger, level='INFO') as logs:
            result = self.checker.check(self.reference, self.control(fallback=False))
        self.assertEqual(result.lookup_result, 'blocked')
        self.assertIn('api_fallback_reason=identity', ' '.join(logs.output))
        self.assertNotIn('private-secret', ' '.join(logs.output))
        self.browser.assert_not_called()

    def test_browser_reads_same_detail_even_with_saved_preview_and_only_inspects_redirect(self):
        self.published()
        self.client.read_identity.side_effect = ProfileHttpError('private')
        detail = Mock(status=200, headers={})
        detail.json.return_value = {'errno': 0, 'data': self.row}
        redirect = Mock(status=302, headers={'location': PUBLIC})
        self.page.request.get.side_effect = [detail, redirect]
        result = self.checker.check(self.reference, self.control())
        self.assertEqual(result.conclusion, 'published')
        self.assertEqual(result.work_id, '456')
        self.assertEqual(result.work_url, PUBLIC)
        self.assertEqual(self.page.request.get.call_args_list,
                         [call(url, headers={'Referer': baidu.CREATOR_REFERER}, max_redirects=0, timeout=15000)
                          for url in (DETAIL, PREVIEW)])
        self.page.goto.assert_not_called()
        self.page.close.assert_called_once()

    def test_incomplete_published_result_is_blocked_instead_of_returning_reviewing(self):
        for change in [{'status': 'unknown'}, {'nid': ''}, {'publish_at': None}]:
            with self.subTest(change=change):
                self.published()
                self.client.read_submission.return_value = dict(self.row, **change)
                result = self.checker.check(self.reference, self.control(fallback=False))
                self.assertEqual((result.conclusion, result.lookup_result), ('uncertain', 'blocked'))
        self.client.read_work_url.assert_not_called()
        self.browser.assert_not_called()

    def test_native_rate_limit_preserves_cache_and_keeps_browser_closed(self):
        from dataclasses import replace

        control = replace(self.control(), load_session=Mock(return_value=Mock(cookies=[])),
                          discard_session=Mock(), confirm_session=Mock())
        self.client.read_identity.return_value = {'login_status': 'rate_limited'}
        observation = self.checker.check(self.reference, control)
        self.assertIn('限流', observation.basis)
        control.discard_session.assert_not_called()
        self.browser.assert_not_called()
        self.client.read_submission.assert_not_called()
