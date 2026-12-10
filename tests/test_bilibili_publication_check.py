import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wt_media_agent.platforms.bilibili.publication_check import BilibiliPublicationChecker
from wt_media_agent.platforms.publication_check import PublicationCheckControl, PublicationReference
from wt_media_agent.platforms.core.errors import ProfileHttpError


class BilibiliCheckTest(unittest.TestCase):
    def setUp(self):
        self.reference = PublicationReference('456', '123', {'title': '原任务标题', 'bilibili': {'visibility': 'public'}})
        self.row = {'aid': 123, 'mid': 456, 'state': 0, 'state_desc': '开放浏览', 'no_public': 0,
                    'ptime': 1795712385, 'title': '平台改过标题', 'cover': 'https://i0.hdslb.com/bfs/archive/a123.jpg'}
        self.client = Mock()
        self.client.read_identity.return_value = {'login_status': 'normal', 'platform_account_id': '456'}
        self.client.read_submission.return_value = self.row
        self.factory = Mock(return_value=self.client)
        self.checker = BilibiliPublicationChecker(client_factory=self.factory)
        self.browser = Mock()
        self.log = Mock()

    def check(self, **callbacks):
        return self.checker.check(self.reference, PublicationCheckControl(
            current=lambda: True, browser_fallback_allowed=True, read_environment=lambda: {'cookie': []},
            browser=self.browser, log=self.log, **callbacks))

    def test_exact_published_record_returns_id_url_time_without_browser_or_title_match(self):
        self.row['reject_reason'] = '历史退回记录'
        cache = SimpleNamespace(cookies=[{'name': 'fixture'}])
        confirm = Mock()
        result = self.check(load_session=lambda: cache, confirm_session=confirm)
        self.factory.assert_called_once_with({'cookie': cache.cookies})
        confirm.assert_called_once_with(cache)
        self.client.read_submission.assert_called_once_with('123')
        self.browser.assert_not_called()
        self.assertEqual((result.conclusion, result.work_id, result.work_url),
                         ('published', '123', 'https://www.bilibili.com/video/av123'))
        self.assertEqual(result.published_at, datetime.fromtimestamp(self.row['ptime'], tz=timezone.utc))
        self.assertIn('state=0', self.log.call_args.args[0])
        self.assertEqual(result.platform_cover_url, self.row['cover'])

    def test_processing_missing_private_and_incomplete_use_no_browser(self):
        cases = [({'state': -1, 'state_desc': '审核中'}, 'reviewing', 'found'),
                 ({'state': -2}, 'uncertain', 'blocked'), ({'mid': 999}, 'uncertain', 'blocked'),
                 ({'no_public': 1}, 'uncertain', 'blocked'), ({'is_only_self': 1}, 'uncertain', 'blocked'),
                 ({'ptime': None}, 'uncertain', 'blocked'), (None, 'uncertain', 'not_found')]
        for row, conclusion, lookup in cases:
            with self.subTest(row=row):
                self.client.read_submission.return_value = {**self.row, **row} if row is not None else None
                result = self.check()
                self.assertEqual((result.conclusion, result.lookup_result), (conclusion, lookup))
        self.browser.assert_not_called()

    def test_browser_reads_the_same_exact_api_only_after_local_api_failure(self):
        self.factory.side_effect = ProfileHttpError()
        self.browser.return_value = nullcontext('127.0.0.1:5555')
        page = Mock()
        self.checker.browser_session_factory = Mock(return_value=nullcontext(SimpleNamespace(page=page)))
        self.checker.identity_reader = self.client.read_identity
        reply = {'status': 200, 'json': {'code': 0, 'data': {'archive': self.row}}}
        with patch('wt_media_agent.platforms.bilibili.publication_check._browser_fetch', return_value=reply) as fetch:
            result = self.check()
        fetch.assert_called_once_with(page, 'https://member.bilibili.com/x/vupre/web/archive/view?aid=123')
        page.close.assert_called_once()
        self.assertEqual(result.conclusion, 'published')
