"""Profile-bound identity reads use Baijiahao `/builder/app/appinfo` (`app_id` only)."""
import unittest
from unittest.mock import MagicMock, patch

from wt_media_agent.platforms.baidu.api import BaiduPublicationClient
from wt_media_agent.platforms.baidu.identity import (
    _identity_request_only,
    identify_baidu,
    parse_baidu_identity,
    read_baidu_identity,
)


class BaiduBrowserIdentityTests(unittest.TestCase):
    def test_identity_channels_agree_on_appinfo_shapes_and_invalid_ids(self):
        for errno, app_id, expected in [
            (0, 1817205987310897, 'normal'),
            (0, '1817205987310897', 'normal'),
            (10000105, '1817205987310897', 'not_logged_in'),
            (9999, '1817205987310897', 'expired'),
            (0, True, 'not_logged_in'),
            (0, '01817205987310897', 'not_logged_in'),
            (0, 'foreign', 'not_logged_in'),
        ]:
            with self.subTest(errno=errno, app_id=app_id):
                body = {'errno': errno, 'data': {'user': {'app_id': app_id, 'userid': 4908760199}}}
                factory = MagicMock()
                page = factory.return_value.__enter__.return_value.page
                page.goto.return_value.status = 200
                page.goto.return_value.json.return_value = body
                browser = read_baidu_identity('127.0.0.1:9999', browser_session_factory=factory)
                session = MagicMock()
                session.get_json.return_value = {'status': 200, 'json': body}
                client = BaiduPublicationClient({}, session_factory=lambda config, **policy: session)
                native = client.read_identity()
                client.close()
                with patch(
                    'wt_media_agent.platforms.baidu.identity.cdp.eval_fetch_json',
                    return_value={'status': 200, 'json': body},
                ):
                    via_cdp = identify_baidu(
                        [{'name': 'BDUSS', 'value': 'fixture-secret'}],
                        devtools='127.0.0.1:9999',
                    )
                for result in (browser, native, via_cdp):
                    self.assertEqual(result['login_status'], expected)
                    self.assertEqual(result['platform_account_id'], '1817205987310897' if expected == 'normal' else '')

    def test_platform_refusal_with_stale_app_id_is_not_a_logged_in_identity(self):
        factory = MagicMock()
        page = factory.return_value.__enter__.return_value.page
        page.goto.return_value.status = 200
        page.goto.return_value.json.return_value = {'errno': 9999, 'data': {'user': {'app_id': '1817205987310897'}}}
        result = read_baidu_identity('127.0.0.1:9999', browser_session_factory=factory)
        self.assertNotEqual(result['login_status'], 'normal')
        self.assertEqual(result['platform_account_id'], '')
        page.close.assert_called_once()

    def test_reads_owned_browser_and_closes_only_its_new_tab(self):
        factory = MagicMock()
        page = factory.return_value.__enter__.return_value.page
        page.goto.return_value.status = 200
        page.goto.return_value.json.return_value = {'errno': 0, 'data': {'user': {'app_id': 1817205987310897}}}
        self.assertEqual(
            read_baidu_identity('127.0.0.1:9999', browser_session_factory=factory),
            {'login_status': 'normal', 'platform_account_id': '1817205987310897'},
        )
        page.goto.assert_called_once()
        self.assertEqual(page.goto.call_args.args[0], 'https://baijiahao.baidu.com/builder/app/appinfo')
        page.close.assert_called_once()

    def test_navigation_failure_still_closes_identity_tab(self):
        factory = MagicMock()
        page = factory.return_value.__enter__.return_value.page
        page.goto.side_effect = ConnectionError('fixture')
        with self.assertRaises(ConnectionError):
            read_baidu_identity('127.0.0.1:9999', browser_session_factory=factory)
        page.close.assert_called_once()

    def test_identity_tab_cannot_make_posts_or_follow_another_origin(self):
        for method, url, allowed in [
            ('GET', 'https://baijiahao.baidu.com/builder/app/appinfo', True),
            ('POST', 'https://baijiahao.baidu.com/builder/app/appinfo', False),
            ('GET', 'https://image.baidu.com/user/logininfo?time=1', False),
            ('GET', 'https://other.test/builder/app/appinfo', False),
        ]:
            route = MagicMock()
            route.request.method = method
            route.request.url = url
            _identity_request_only(route)
            self.assertEqual(route.fallback.call_count, int(allowed))
            self.assertEqual(route.abort.call_count, int(not allowed))

    def test_creator_appinfo_parses_app_id_only_and_rejects_missing_app_id(self):
        live_payload = {
            'errno': 0,
            'errmsg': 'success',
            'data': {
                'user': {
                    'app_id': 1817205987310897,
                    'userid': 4908760199,
                    'name': '白变小灵',
                    'username': '166******91',
                    'avatar': '//pic.rmb.bdstatic.com/bjh/portrait/60a9deba25eb9c6a49785b96a6abaee0.jpeg',
                    'status': 'audit',
                }
            },
        }
        result = parse_baidu_identity(live_payload)
        self.assertEqual(result['login_status'], 'normal')
        self.assertEqual(result['platform_account_id'], '1817205987310897')
        self.assertNotIn('legacy_uid', result)
        self.assertEqual(result['name'], '白变小灵')
        self.assertEqual(
            result['avatar_url'],
            'https://pic.rmb.bdstatic.com/bjh/portrait/60a9deba25eb9c6a49785b96a6abaee0.jpeg',
        )
        self.assertEqual(result['creator_status'], 'audit')

        # Plan A: never fall back to Passport userid when creator app_id is missing.
        no_app_id = parse_baidu_identity({'errno': 0, 'data': {'user': {'userid': 4908760199, 'name': '普通用户'}}})
        self.assertEqual(no_app_id['login_status'], 'not_logged_in')
        self.assertEqual(no_app_id['platform_account_id'], '')
