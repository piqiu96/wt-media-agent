import copy
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from wt_media_agent.platforms.bilibili.metrics import (
    BilibiliMetricsCollector,
    fetch_public,
    read_metrics,
)
from wt_media_agent.platforms.core.errors import MetricsError
from wt_media_agent.clients.cloud import CloudAgentClient, CloudUnavailableError
from wt_media_agent.platforms.baidu.metrics import BaiduMetricsCollector
from wt_media_agent.runner.work_metrics import WorkMetricsLoop
from wt_media_agent.runtime.profile_operation import ProfileOperationBusy, ProfileOperations


def payload():
    return {'code': 0, 'data': {'aid': 123, 'owner': {'mid': 456}, 'stat': {
        'aid': 123, 'view': 7, 'like': 1, 'favorite': 2, 'coin': 0, 'reply': 0, 'danmaku': 0}}}


class MetricsTest(unittest.TestCase):
    def test_exact_identity_and_real_zero(self):
        counts = read_metrics('123', '456', fetch=lambda aid: payload())
        self.assertEqual(counts, {'view': 7, 'like': 1, 'favorite': 2, 'coin': 0, 'reply': 0, 'danmaku': 0})

    def test_missing_bad_values_and_foreign_identity_are_not_zero(self):
        for key, value in [('view', None), ('like', True), ('coin', -1), ('reply', '0'), ('danmaku', 9007199254740992)]:
            body = payload();body['data']['stat'][key] = value
            with self.subTest(key=key), self.assertRaises(MetricsError):
                read_metrics('123', '456', fetch=lambda aid: body)
        for aid, uid in [('124', '456'), ('123', '457'), ('00123', '456'), ('https://example.com', '456')]:
            with self.assertRaises(MetricsError):
                read_metrics(aid, uid, fetch=lambda aid: payload())
        for code in [-412, -509]:
            with self.assertRaises(MetricsError) as caught:
                read_metrics('123', '456', fetch=lambda aid: {'code': code})
            self.assertEqual(caught.exception.code, 'rate_limited')

    def test_distinguishes_platform_work_absence_from_a_generic_failure(self):
        for response_code, expected in ((-404, 'work_deleted'), (-500, 'unavailable')):
            with self.subTest(response_code=response_code), self.assertRaises(MetricsError) as caught:
                read_metrics('123', '456', fetch=lambda aid: {'code': response_code})
            self.assertEqual(caught.exception.code, expected)

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    def test_absence_reporting_preserves_old_cloud_compatibility(self, _):
        cloud = Mock()
        claim = {'work_id': '16', 'platform_work_id': '123', 'platform_account_uid': '456', 'lease_token': 'a' * 64}
        token = Mock()
        token.get.return_value = 'token'
        loop = WorkMetricsLoop(cloud, token, collect=Mock(side_effect=MetricsError('work_deleted')))
        for revision_claim, expected in ((claim, 'unavailable'), ({**claim, 'platform': 'bilibili'}, 'work_deleted')):
            cloud.claim_work_metrics.return_value = revision_claim
            loop.tick()
            self.assertEqual(cloud.report_work_metrics.call_args.args[2]['error'], expected)

    def test_cloud_claim_validates_identity_without_platform_urls(self):
        claim = {'work_id': '16', 'platform_work_id': '123', 'platform_account_uid': '456', 'lease_token': 'a' * 64}
        transport = Mock(return_value={'data': claim})
        client = CloudAgentClient('http://cloud.test', transport=transport)
        self.assertEqual(client.claim_work_metrics('token', supported_platforms=['bilibili', 'baidu']), claim)
        self.assertEqual(transport.call_args.args[2], {'supported_platforms': ['bilibili', 'baidu']})
        bad = copy.copy(claim);bad['work_id'] = '../1'
        transport.return_value = {'data': bad}
        with self.assertRaises(CloudUnavailableError): client.claim_work_metrics('token')

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    def test_loop_reports_safe_failure_and_uses_original_claim(self, _):
        cloud = Mock()
        cloud.claim_work_metrics.return_value = {'work_id': '16', 'platform_work_id': '123', 'platform_account_uid': '456', 'lease_token': 'a' * 64}
        token = Mock();token.get.return_value = 'token'
        collect = Mock(side_effect=MetricsError('rate_limited'))
        loop = WorkMetricsLoop(cloud, token, collect=collect)
        loop.tick()
        args = cloud.report_work_metrics.call_args.args
        self.assertEqual(args[:2], ('token', '16'))
        self.assertNotIn('counts', args[2]);self.assertEqual(args[2]['error'], 'rate_limited')
        collect.assert_called_once_with('123', '456')
        cloud.reset_mock();token.get.side_effect = ['token', 'changed']
        loop.tick();cloud.report_work_metrics.assert_not_called()


class BaiduMetricsTest(unittest.TestCase):
    def setUp(self):
        self.claim = {'work_id': '16', 'platform': 'baidu', 'platform_work_id': '456',
                      'platform_account_uid': '9', 'platform_submission_id': '123',
                      'media_account_id': '3', 'bit_profile_id': 'profile-a',
                      'bit_main_user_id': 'main-a', 'lease_token': 'a' * 64}
        self.bit = Mock()
        self.bit.scan_profiles.return_value = SimpleNamespace(profiles=(
            SimpleNamespace(bit_profile_id='profile-a', main_user_id='main-a'),))
        self.bit.is_profile_closed.return_value = True
        self.bit.open_profile_for_check.side_effect = self.open_profile
        self.bit.close_profile_verified.return_value = True
        self.guard = ProfileOperations()
        self.session = MagicMock()
        self.browser = Mock(return_value=self.session)
        self.page = self.session.__enter__.return_value.page
        self.identity = Mock(return_value={'login_status': 'normal', 'platform_account_id': '9'})
        self.response = self.page.request.get.return_value
        self.response.status = 200
        self.row = {'id': '123', 'nid': '456', 'status': 'publish', 'is_published': 1,
                    'title': 'confirmed video'}
        self.list_row = {'id': '123', 'article_id': '123', 'nid': '456', 'type': 'video',
                         'status': 'publish', 'is_published': 1, 'read_amount': 0,
                         'like_amount': 2, 'collection_amount': 1, 'comment_amount': 3}
        self.response.json.return_value = {'errno': 0, 'data': self.row}
        self.stats = Mock(status=200)
        self.stats.json.return_value = {'errno': 0, 'data': {'list': [self.list_row],
                                         'page': {'currentPage': 1, 'totalPage': 1}}}
        self.page.request.get.side_effect = (lambda url, **_: self.stats if '/article/lists?' in url else self.response)

    def open_profile(self, profile_id, *, before_open, headless=False):
        self.assertEqual(profile_id, 'profile-a')
        self.assertTrue(headless)
        before_open()
        return '127.0.0.1:9222'

    def collect(self, *, current=lambda: True, deadline=None):
        from time import monotonic

        collector = BaiduMetricsCollector(self.bit, self.guard, browser_session_factory=self.browser,
                                         identity_reader=self.identity)
        return collector(self.claim, current=current, deadline=monotonic() + 65 if deadline is None else deadline)

    def assert_failure(self, code):
        with self.assertRaises(MetricsError) as caught:
            self.collect()
        self.assertEqual(caught.exception.code, code)

    def test_claim_advertises_platforms_and_requires_baidu_binding(self):
        transport = Mock(return_value={'data': self.claim})
        client = CloudAgentClient('http://cloud.test', transport=transport)
        self.assertEqual(client.claim_work_metrics('token', supported_platforms=['bilibili', 'baidu']), self.claim)
        self.assertEqual(transport.call_args.args[2], {'supported_platforms': ['bilibili', 'baidu']})
        with self.assertRaises(CloudUnavailableError):
            client.claim_work_metrics('token')
        for field in ('platform_submission_id', 'media_account_id', 'bit_profile_id', 'bit_main_user_id'):
            with self.subTest(field=field), self.assertRaises(CloudUnavailableError):
                transport.return_value = {'data': {k: v for k, v in self.claim.items() if k != field}}
                client.claim_work_metrics('token', supported_platforms=['bilibili', 'baidu'])

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    def test_loop_dispatches_to_baidu_and_reports_original_identity(self, _):
        cloud = Mock()
        cloud.claim_work_metrics.return_value = self.claim
        token = Mock()
        token.get.return_value = 'token'
        collect = Mock()
        loop = WorkMetricsLoop(cloud, token, collect=collect, baidu_collect=lambda claim, **kw: self.collect(**kw))
        loop.tick()
        collect.assert_not_called()
        cloud.claim_work_metrics.assert_called_once_with('token', supported_platforms=['bilibili', 'baidu'])
        cloud.report_work_metrics.assert_called_once_with('token', '16', {
            'lease_token': 'a' * 64, 'platform_work_id': '456', 'platform_account_uid': '9',
            'counts': {'view': 0, 'like': 2, 'favorite': 1, 'reply': 3}})

    def test_reads_only_the_exact_submission_with_owned_browser_cleanup(self):
        def close(*_, **__):
            with self.assertRaises(ProfileOperationBusy), self.guard.registration('profile-a'):
                self.fail('metrics released profile exclusion before browser cleanup')
            return True

        self.bit.close_profile_verified.side_effect = close
        self.assertEqual(self.collect(), {'view': 0, 'like': 2, 'favorite': 1, 'reply': 3})

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    @patch('wt_media_agent.runner.work_metrics.monotonic')
    @patch('wt_media_agent.platforms.baidu.metrics.monotonic')
    def test_baidu_poll_budget_includes_claim_and_profile_preparation(self, collector_clock, loop_clock, _):
        clock = [100.0]
        loop_clock.side_effect = collector_clock.side_effect = lambda: clock[0]
        cloud = Mock()
        token = Mock()
        token.get.return_value = 'token'
        identity = self.identity.return_value

        def claim(*_, **__):
            clock[0] += 40
            return self.claim

        def resolve_identity(*_, **__):
            clock[0] += 24
            return identity

        cloud.claim_work_metrics.side_effect = claim
        self.identity.side_effect = resolve_identity
        collector = BaiduMetricsCollector(self.bit, self.guard, browser_session_factory=self.browser,
                                         identity_reader=self.identity)
        WorkMetricsLoop(cloud, token, baidu_collect=collector).tick()
        self.browser.assert_called_once_with('127.0.0.1:9222', connect_timeout_ms=25000)
        self.assertEqual(self.page.request.get.call_count, 2)
        self.assertEqual(self.page.request.get.call_args.kwargs['timeout'], 1000)
        self.bit.close_profile_verified.assert_called_once()
        self.assertEqual(self.page.request.get.call_args_list[0].args, (
            'https://baijiahao.baidu.com/pcui/article/auditinfodetail?article_id=123',))
        from urllib.parse import parse_qs, urlsplit

        stats_call = self.page.request.get.call_args
        query = parse_qs(urlsplit(stats_call.args[0]).query)
        self.assertEqual(query, {'currentPage': ['1'], 'pageSize': ['10'], 'type': ['video'],
                                 'search': ['confirmed video']})
        self.assertEqual(stats_call.kwargs['max_redirects'], 0)
        self.identity.assert_called_once_with('127.0.0.1:9222', browser_context=self.page.context, timeout_ms=15000)
        self.page.close.assert_called_once_with()
        self.bit.close_profile_verified.assert_called_once_with('profile-a', '127.0.0.1:9222', owned_only=True)

    def test_exclusion_checks_retained_active_and_manually_open_profiles(self):
        self.guard.occupied = lambda profile: profile == 'profile-a'
        self.assert_failure('profile_unavailable')
        self.guard.occupied = lambda _: False
        with self.guard.registration('profile-a'):
            self.assert_failure('profile_unavailable')
        self.bit.scan_profiles.assert_not_called()
        self.bit.is_profile_closed.return_value = False
        self.assert_failure('profile_unavailable')
        self.bit.open_profile_for_check.assert_not_called()
        self.bit.close_profile_verified.assert_not_called()

    def test_wrong_bitbrowser_account_blocks_browser_and_wrong_baidu_uid_blocks_detail(self):
        self.claim['bit_main_user_id'] = 'other-main'
        self.assert_failure('identity_mismatch')
        self.bit.open_profile_for_check.assert_not_called()
        self.claim['bit_main_user_id'] = 'main-a'
        self.identity.return_value['platform_account_id'] = '10'
        self.assert_failure('identity_mismatch')
        self.page.request.get.assert_not_called()
        self.bit.close_profile_verified.assert_called_once()

    def test_foreign_submission_and_public_work_are_rejected(self):
        self.row['id'] = '124'
        self.assert_failure('identity_mismatch')
        self.row.update(id='123', nid='457')
        self.assert_failure('identity_mismatch')

    def test_only_an_explicit_deleted_state_for_the_same_work_is_terminal(self):
        self.row.update(status='deleted', is_published=0)
        self.assert_failure('work_deleted')
        self.row.update(nid='457')
        self.assert_failure('identity_mismatch')
        self.row.update(nid='456', status='audit')
        self.assert_failure('invalid_response')

    def test_missing_or_malformed_counts_do_not_become_zero(self):
        for value in (None, True, -1, 9007199254740992, '0'):
            with self.subTest(value=value):
                self.list_row['like_amount'] = value
                self.assert_failure('invalid_response')
        del self.list_row['like_amount'], self.list_row['read_amount']
        self.assert_failure('invalid_response')

    def test_same_title_uses_exact_submission_and_public_work_on_later_page(self):
        other = dict(self.list_row, id='124', article_id='124')
        self.stats.json.side_effect = [
            {'errno': 0, 'data': {'list': [self.list_row if number == 6 else other],
                                 'page': {'currentPage': number, 'totalPage': 6}}}
            for number in range(1, 7)
        ]
        self.assertEqual(self.collect()['view'], 0)
        self.assertIn('currentPage=6', self.page.request.get.call_args.args[0])

    def test_metrics_list_checks_the_public_id_even_after_detail_matches(self):
        self.list_row['nid'] = '457'
        self.assert_failure('identity_mismatch')

    def test_rate_limits_and_failed_login_do_not_mark_work_unavailable(self):
        self.identity.return_value['login_status'] = 'expired'
        self.assert_failure('profile_unavailable')
        self.page.request.get.assert_not_called()
        self.identity.return_value['login_status'] = 'normal'
        self.response.status = 429
        self.assert_failure('rate_limited')

    def test_token_change_after_identity_skips_detail_and_closes_owned_profile(self):
        revoked = Event()
        identity = self.identity.return_value

        def revoke(_endpoint, **_):
            revoked.set()
            return identity

        self.identity.side_effect = revoke
        with self.assertRaises(MetricsError) as caught:
            self.collect(current=lambda: not revoked.is_set())
        self.assertEqual(caught.exception.code, 'profile_unavailable')
        self.page.request.get.assert_not_called()
        self.bit.close_profile_verified.assert_called_once()

    def test_malformed_live_identity_reports_invalid_response(self):
        self.identity.side_effect = ValueError('private response')
        self.assert_failure('invalid_response')
        self.page.request.get.assert_not_called()
        self.bit.close_profile_verified.assert_called_once()

    def test_unverified_cleanup_reports_profile_unavailable(self):
        self.bit.close_profile_verified.return_value = False
        self.assert_failure('profile_unavailable')

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    def test_profile_failure_reports_only_the_stable_code(self, _):
        self.guard.occupied = lambda _: True
        cloud = Mock()
        cloud.claim_work_metrics.return_value = self.claim
        token = Mock()
        token.get.return_value = 'token'
        collector = BaiduMetricsCollector(self.bit, self.guard)
        WorkMetricsLoop(cloud, token, baidu_collect=collector).tick()
        body = cloud.report_work_metrics.call_args.args[2]
        self.assertEqual(body, {'lease_token': 'a' * 64, 'platform_work_id': '456',
                                'platform_account_uid': '9', 'error': 'profile_unavailable'})

    def test_baidu_direct_api_cache_hit_never_opens_browser_window(self):
        from time import monotonic
        from wt_media_agent.storage.account_session import AccountSessionStore

        session_cache = Mock(spec=AccountSessionStore)
        snapshot = SimpleNamespace(cookies=[{'name': 'BDUSS', 'value': 'secret', 'domain': '.baidu.com'}])
        session_cache.scope.return_value = 'scope-1'
        session_cache.load.return_value = snapshot
        self.bit.read_request_environment.return_value = {'proxyType': 'noproxy'}

        client = Mock()
        client.read_identity.return_value = {'login_status': 'normal', 'platform_account_id': '9'}
        client.session.get_json.side_effect = (
            lambda url: {'status': 200, 'json': {'errno': 0, 'data': {'list': [self.list_row], 'page': {'currentPage': 1, 'totalPage': 1}}}}
            if '/article/lists?' in url
            else {'status': 200, 'json': {'errno': 0, 'data': self.row}}
        )

        collector = BaiduMetricsCollector(
            self.bit,
            self.guard,
            browser_session_factory=self.browser,
            identity_reader=self.identity,
            client_factory=lambda env: client,
            session_cache=session_cache,
            user_id=lambda: '9',
        )
        counts = collector(self.claim, current=lambda: True, deadline=monotonic() + 65)
        self.assertEqual(counts, {'view': 0, 'like': 2, 'favorite': 1, 'reply': 3})
        self.bit.open_profile_for_check.assert_not_called()
        session_cache.verify.assert_called_once_with('scope-1', snapshot)
        client.close.assert_called_once()

    def test_baidu_expired_cache_discards_and_refreshes_via_headless_browser(self):
        from time import monotonic

        session_cache = Mock()
        snapshot = SimpleNamespace(cookies=[{'name': 'BDUSS', 'value': 'stale', 'domain': '.baidu.com'}])
        session_cache.scope.return_value = 'scope-1'
        session_cache.load.return_value = snapshot
        self.bit.read_request_environment.return_value = {'proxyType': 'noproxy'}

        expired_client = Mock()
        expired_client.read_identity.return_value = {'login_status': 'expired', 'platform_account_id': ''}
        self.page.context.cookies.return_value = [
            {'name': 'BDUSS', 'value': 'fresh', 'domain': '.baidu.com'},
            {'name': 'other', 'value': 'ignored', 'domain': '.bilibili.com'},
        ]

        collector = BaiduMetricsCollector(
            self.bit,
            self.guard,
            browser_session_factory=self.browser,
            identity_reader=self.identity,
            client_factory=lambda env: expired_client,
            session_cache=session_cache,
            user_id=lambda: '9',
        )
        counts = collector(self.claim, current=lambda: True, deadline=monotonic() + 65)
        self.assertEqual(counts, {'view': 0, 'like': 2, 'favorite': 1, 'reply': 3})
        session_cache.discard.assert_called_once_with('scope-1')
        self.bit.open_profile_for_check.assert_called_once()
        session_cache.save.assert_called_once_with(
            'scope-1', [{'name': 'BDUSS', 'value': 'fresh', 'domain': '.baidu.com'}]
        )

    def test_bilibili_collector_borrows_profile_proxy_without_login_cookies(self):
        driver = Mock()
        driver.read_request_environment.return_value = {
            'proxyType': 'http',
            'host': '127.0.0.1',
            'port': 8080,
            'cookie': [{'name': 'SESSDATA', 'value': 'must-be-stripped', 'domain': '.bilibili.com'}],
        }
        seen_envs = []

        def fake_fetch(aid, *, environment=None, jitter_range=(2.0, 5.0)):
            seen_envs.append(environment)
            return payload()

        collector = BilibiliMetricsCollector(driver=driver, jitter_range=(0.0, 0.0))
        with patch('wt_media_agent.platforms.bilibili.metrics.fetch_public', side_effect=fake_fetch):
            counts = collector(
                {'platform': 'bilibili', 'platform_work_id': '123', 'platform_account_uid': '456', 'bit_profile_id': 'p-1'},
                current=lambda: True,
                deadline=9999999999.0,
            )
        self.assertEqual(counts['view'], 7)
        self.assertEqual(len(seen_envs), 1)
        self.assertEqual(seen_envs[0]['host'], '127.0.0.1')
        self.assertNotIn('cookie', seen_envs[0])

    @patch('wt_media_agent.runner.work_metrics.routing_user_id', return_value='9')
    def test_loop_dispatches_via_collectors_registry(self, _):
        cloud = Mock()
        cloud.claim_work_metrics.return_value = self.claim
        token = Mock()
        token.get.return_value = 'token'
        bili_collector = Mock()
        baidu_collector = Mock(return_value={'view': 11})
        loop = WorkMetricsLoop(cloud, token, collectors={'bilibili': bili_collector, 'baidu': baidu_collector})
        loop.tick()
        bili_collector.assert_not_called()
        baidu_collector.assert_called_once()
        cloud.report_work_metrics.assert_called_once_with('token', '16', {
            'lease_token': 'a' * 64,
            'platform_work_id': '456',
            'platform_account_uid': '9',
            'counts': {'view': 11},
        })
