import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from wt_media_agent.runtime.publication_logs import PublicationLogs
from wt_media_agent.drivers.browser.session import BrowserSession, ProfileReadSession
from wt_media_agent.storage.account_session import AccountSessionStore, RETENTION_NS, SystemSessionCipher
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.migration import apply_migrations


class PublicationLocalStateTests(unittest.TestCase):
    def test_publication_session_closes_only_its_tab_before_disconnecting(self):
        owner = Mock()
        runtime = owner.start.return_value
        browser = runtime.chromium.connect_over_cdp.return_value
        context = Mock()
        browser.contexts = [context]
        existing_tab = Mock()
        context.pages = [existing_tab]

        with BrowserSession.for_publication('127.0.0.1:12345', playwright_factory=lambda: owner) as session:
            self.assertIs(session.page, context.new_page.return_value)

        session.page.close.assert_called_once_with()
        existing_tab.close.assert_not_called()
        runtime.stop.assert_called_once_with()

    def test_encrypted_session_survives_reopen_and_rebinding_discards_old_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.sqlite3'
            apply_migrations(path)
            cipher = SystemSessionCipher()
            cipher._key = b'\x01' * 32
            now = 2 * RETENTION_NS
            sample = [{'name': 'BDUSS', 'value': 'synthetic-credential', 'domain': '.baidu.com'}]
            initial = Database(path)
            store = AccountSessionStore(initial, 'dev', cipher=cipher, clock=lambda: now)
            scope = store.scope('1', 'baidu', '19', 'profile-a')
            store.save(scope, sample)
            initial.close()
            reopened = Database(path)
            self.addCleanup(reopened.close)
            store = AccountSessionStore(reopened, 'dev', cipher=cipher, clock=lambda: now)
            entry = store.load(scope)
            self.assertEqual(entry.cookies, sample)
            self.assertNotIn(b'synthetic-credential', entry.ciphertext)
            self.assertIsNone(store.load(store.scope('2', 'baidu', '19', 'profile-a')))
            other_platform = store.scope('1', 'bilibili', '20', 'profile-a')
            store.save(other_platform, [{'name': 'SESSDATA', 'value': 'fixture', 'domain': '.bilibili.com'}])
            rebound = store.scope('1', 'baidu', '19', 'profile-b')
            store.save(rebound, sample)
            self.assertIsNone(store.load(scope))
            self.assertIsNotNone(store.load(other_platform))
            self.assertIsNotNone(store.load(rebound))
            now += RETENTION_NS + 1
            store.prune()
            self.assertIsNone(store.load(rebound))

    def test_task_file_appends_across_retries_and_retains_unsettled_tasks(self):
        with tempfile.TemporaryDirectory() as folder:
            cloud = Mock()
            cloud.original_publication_attempt.return_value = {'task_log_cleanup_allowed': True}
            logs = PublicationLogs(folder, cloud, 14, protected=lambda user, task: task == '2')
            logs.append('1', '1', '10', '下载完成', label='第 1 次执行')
            first = logs.read('1', '1', 0, '')
            logs.append('1', '1', '11', '结果待回报', label='原稿核验', level='WARN',
                        event='cloud.report', platform='baidu', uid='u100', profile_id='prof-1', code='network_timeout')
            second = logs.read('1', '1', first['offset'], first['file_key'])
            self.assertIn('[WARN] 原稿核验 · 结果待回报', second['lines'][0])
            self.assertIn('src=agent', second['lines'][0])
            self.assertIn('event=cloud.report', second['lines'][0])
            self.assertIn('platform=baidu', second['lines'][0])
            self.assertIn('uid=u100', second['lines'][0])
            self.assertIn('profile_id=prof-1', second['lines'][0])
            self.assertIn('code=network_timeout', second['lines'][0])
            self.assertTrue(second['lines'][0].endswith('[attempt=11]'))
            logs.append('1', '1', '11', 'Authorization: Bearer secret-jwt cookie=SESSDATA=abc proxy_password=superpass auth_token=tok123 http://user:pass@proxy.local:8080',
                        label='脱敏校验', extra={'token': 'must-drop', 'site': 'job.py:1'})
            third = logs.read('1', '1', second['offset'], second['file_key'])
            self.assertNotIn('secret-jwt', third['lines'][0])
            self.assertNotIn('SESSDATA=abc', third['lines'][0])
            self.assertNotIn('superpass', third['lines'][0])
            self.assertNotIn('tok123', third['lines'][0])
            self.assertNotIn('user:pass', third['lines'][0])
            self.assertNotIn('must-drop', third['lines'][0])
            self.assertIn('site=job.py:1', third['lines'][0])
            logs.append('1', '2', '12', '仍在执行', label='第 1 次执行')
            self.assertEqual(logs.list('2')['files'], [])
            self.assertEqual(logs.cleanup('agent', '1', expired_only=True)['files_removed'], 0)
            expired = time.time() - 15 * 86400
            path = Path(folder) / 'publication' / '1' / '1.log'
            os.utime(path, (expired, expired))
            self.assertEqual(logs.cleanup('agent', '1', expired_only=True)['files_removed'], 1)
            cloud.original_publication_attempt.assert_called_once_with('agent', '1', '11')
            self.assertFalse(logs.read('1', '1', second['offset'], second['file_key'])['exists'])
            self.assertTrue(logs.read('1', '2', 0, '')['exists'])

    def test_borrowed_window_is_used_without_open_or_close(self):
        bitbrowser = Mock()
        bitbrowser.is_profile_closed.return_value = False
        bitbrowser.current_profile_endpoint.return_value = '127.0.0.1:12345'
        with ProfileReadSession(bitbrowser, 'profile-a', api_first=True, reuse_existing=True) as session:
            with session.browser() as endpoint:
                self.assertEqual(endpoint, '127.0.0.1:12345')
        self.assertTrue(session.untouched)
        self.assertTrue(session.browser_used)
        bitbrowser.open_profile_for_check.assert_not_called()
        bitbrowser.close_profile_verified.assert_not_called()
