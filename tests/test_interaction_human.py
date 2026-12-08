import http.client
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wt_media_agent.local_api.server import LocalApiServer, make_handler
from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.platforms.bilibili.interaction import InteractionBrowserError
from wt_media_agent.runner.interaction import InteractionLoop
from wt_media_agent.runtime.profile_operation import ProfileOperationBusy, ProfileOperations
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.interaction import InteractionStore
from wt_media_agent.storage.migration import apply_migrations


CLAIM = dict(task_id='1', item_id='2', work_id='60', lease_token='a' * 64, platform='bilibili',
             platform_work_id='281', platform_submission_id='', platform_account_uid='390',
             media_account_id='47', bit_main_user_id='owner', bit_profile_id='profile', interval_seconds=0,
             step_results=[], actions=[{'step': 1, 'action': 'first_comment', 'params': {'content': 'Question?'}},
                                       {'step': 2, 'action': 'pin', 'params': {'target_from_step': 1}}])


class InteractionHumanSceneTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        db = Database(data_dir=Path(root))
        self.addCleanup(db.close)
        apply_migrations(db)
        self.store = InteractionStore(db, cloud_env='online', agent_id='local')
        self.token = Mock()
        self.token.get.return_value = 'token'
        self.enterContext(patch('wt_media_agent.runner.interaction.routing_user_id', return_value='9'))
        self.bit = Mock()
        self.bit.scan_profiles.return_value = SimpleNamespace(profiles=[SimpleNamespace(bit_profile_id='profile', main_user_id='owner')])
        self.bit.publication_scene_is_closed.return_value = True
        self.bit.close_profile_verified.return_value = True
        self.bit.open_profile_for_check.side_effect = self.open_profile
        self.bit.open_profile_for_publication.side_effect = self.open_profile
        self.profile_operations = ProfileOperations(occupied=self.store.profile_occupied)
        self.page = Mock(url='https://www.bilibili.com/video/av281')
        self.page.is_closed.return_value = False
        self.page.bring_to_front.side_effect = lambda: self.front_threads.append(threading.get_ident())
        self.front_threads, self.action_threads, self.reports, self.errors = [], [], [], []
        self.saw_human = threading.Event()
        self.executed = threading.Event()
        self.cloud = Mock()
        self.cloud.claim_interaction.side_effect = [CLAIM, None]
        self.cloud.claim_comment_sync.return_value = None
        self.cloud.report_interaction.side_effect = self.report
        self.cloud.authorize_interaction_scene.return_value = True
        self.adapter = Mock()
        self.adapter.execute_action.side_effect = self.do_action
        self.allow_resume = True

    def open_profile(self, profile_id, *, before_open, headless=False):
        before_open()
        return '127.0.0.1:1234'

    @contextmanager
    def browser(self, endpoint):
        yield SimpleNamespace(page=self.page)

    def report(self, token, task_id, item_id, body):
        self.reports.append(body)
        if body['status'] == 'awaiting_human' and not body['scene_closed']:
            self.saw_human.set()
        if body['status'] == 'running':
            return {'accepted': True, 'can_execute': self.allow_resume}
        return {'accepted': True, 'can_execute': True}

    def do_action(self, page, *, action, **arguments):
        self.action_threads.append(threading.get_ident())
        if action == 'first_comment':
            return {'platform_comment_id': '734'}
        if len(self.action_threads) == 2:
            raise InteractionBrowserError('awaiting_human', 'need operator')
        self.executed.set()
        return {}

    def launch(self, timeout=2, *, serve=False):
        loop = InteractionLoop(self.cloud, self.token, self.bit, self.profile_operations, self.store,
                               lambda platform: self.adapter, browser_session_factory=self.browser, human_timeout=timeout)
        if serve:
            api = LocalApiServer(LocalAgentState(), bitbrowser=self.bit, agent_token=self.token,
                                 auth_token='runtime', interaction_loop=loop)
            self.http = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(api))
            server = threading.Thread(target=self.http.serve_forever, daemon=True)
            server.start()
            self.addCleanup(self.http.server_close)
            self.addCleanup(server.join, 3)
            self.addCleanup(self.http.shutdown)

        def work():
            try:
                loop.tick()
            except Exception as error:
                self.errors.append(error)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(loop.stop)
        return loop, worker

    def request(self, operation, body, *, user='9', auth='runtime'):
        conn = http.client.HTTPConnection(*self.http.server_address, timeout=2)
        try:
            conn.request('POST', f'/api/v1/interaction-run/1/items/2/{operation}', json.dumps(body),
                         {'Authorization': 'Bearer ' + auth, 'X-Interaction-User-ID': user})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def expose(self):
        for _ in range(40):
            status, body = self.request('scene', {})
            if status == 200:
                return body['data']['scene_id']
            time.sleep(.01)
        self.fail('waiting scene was never exposed')

    def test_owner_resumes_original_headful_scene_and_only_unfinished_step(self):
        _, worker = self.launch(serve=True)
        self.assertTrue(self.saw_human.wait(1))
        self.assertEqual(self.request('scene', {}, auth='foreign')[0], 401)
        self.assertEqual(self.request('scene', {}, user='10')[0], 403)
        scene_id = self.expose()
        self.assertEqual(self.request('resume', {'scene_id': '0' * 32})[0], 409)
        self.assertFalse(self.executed.is_set())
        self.bit.close_profile_verified.assert_not_called()
        with self.assertRaises(ProfileOperationBusy):
            with self.profile_operations.acquire('profile'):
                pass
        status, body = self.request('resume', {'scene_id': scene_id})
        self.assertEqual((status, body['data']['status']), (200, 'resume_requested'))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.errors, [])
        self.assertEqual(self.action_threads, [worker.ident] * 3)
        self.assertEqual(self.front_threads, [worker.ident])
        self.assertEqual(self.adapter.open_work.call_count, 1)
        self.bit.open_profile_for_publication.assert_called_once()
        self.assertIs(self.bit.open_profile_for_publication.call_args.kwargs['headless'], False)
        self.bit.close_profile_verified.assert_called_once()
        pause = next(report for report in self.reports if report['status'] == 'awaiting_human')
        self.assertEqual([result['step'] for result in pause['step_results']], [1])
        self.assertTrue(all(report['lease_token'] == CLAIM['lease_token'] for report in self.reports))
        self.assertEqual(self.reports[-1]['status'], 'completed')

    def test_timeout_replays_pause_with_proof_only_after_window_closes(self):
        self.bit.close_profile_verified.side_effect = [False, True]
        loop, worker = self.launch(timeout=.05)
        worker.join(2)
        self.assertEqual(self.errors, [])
        original = self.reports[-1]
        self.assertEqual(original['status'], 'awaiting_human')
        self.assertFalse(original['scene_closed'])
        self.assertTrue(self.store.profile_occupied('profile'))
        loop.tick()
        self.assertEqual(self.reports[-1], dict(original, scene_closed=True))
        self.assertFalse(self.store.profile_occupied('profile'))
        self.assertEqual(len(self.action_threads), 2)

    def test_cloud_permission_is_required_even_after_owner_resumes(self):
        _, worker = self.launch(serve=True)
        self.assertTrue(self.saw_human.wait(1))
        scene_id = self.expose()
        self.allow_resume = False
        self.assertEqual(self.request('resume', {'scene_id': scene_id})[0], 200)
        worker.join(2)
        self.assertEqual(self.errors, [])
        self.assertEqual(len(self.action_threads), 2)
        self.assertEqual(self.reports[-1]['status'], 'awaiting_human')
        self.assertTrue(self.reports[-1]['scene_closed'])

    def test_lost_resume_reply_reconciles_original_pause_without_clicking(self):
        def lost_resume(*args):
            result = self.report(*args)
            if self.saw_human.is_set() and args[-1]['status'] == 'running':
                raise TimeoutError('resume reply lost')
            return result

        self.cloud.report_interaction.side_effect = lost_resume
        loop, worker = self.launch(serve=True)
        self.assertTrue(self.saw_human.wait(1))
        scene_id = self.expose()
        self.assertEqual(self.request('resume', {'scene_id': scene_id})[0], 200)
        worker.join(2)
        self.assertEqual([type(error) for error in self.errors], [TimeoutError])
        loop.tick()
        self.assertEqual(self.reports[-1], dict(self.reports[-3], scene_closed=True))
        self.assertEqual(len(self.action_threads), 2)

    def test_unknown_click_is_never_parked_for_human_resume(self):
        error = InteractionBrowserError('awaiting_human', 'cannot prove that click failed')
        error.result_uncertain = True
        self.adapter.execute_action.side_effect = error
        _, worker = self.launch()
        worker.join(2)
        self.assertEqual(self.errors, [])
        self.assertFalse(self.saw_human.is_set())
        self.assertEqual(self.reports[-1]['status'], 'uncertain')
        self.assertTrue(self.reports[-1]['scene_closed'])

    def test_manual_login_navigation_revalidates_original_work_in_same_tab(self):
        _, worker = self.launch(serve=True)
        self.assertTrue(self.saw_human.wait(1))
        scene_id = self.expose()
        self.page.url = 'https://passport.bilibili.com/login'
        self.assertEqual(self.request('resume', {'scene_id': scene_id})[0], 200)
        worker.join(2)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.adapter.open_work.call_count, 2)
        for call in self.adapter.open_work.call_args_list:
            self.assertIs(call.args[0], self.page)
            self.assertEqual(call.kwargs['platform_work_id'], '281')
        self.bit.open_profile_for_publication.assert_called_once()

    def test_initial_login_failure_exposes_the_same_tab_before_any_action(self):
        self.page.url = 'about:blank'
        self.adapter.open_work.side_effect = [InteractionBrowserError('awaiting_human', 'login required'), None]
        self.adapter.execute_action.side_effect = [{'platform_comment_id': '734'}, {}]
        _, worker = self.launch(serve=True)
        self.assertTrue(self.saw_human.wait(1))
        scene_id = self.expose()
        self.page.goto.assert_called_once_with('https://www.bilibili.com/video/av281',
                                               wait_until='domcontentloaded', timeout=8000)
        self.adapter.execute_action.assert_not_called()
        self.assertEqual(self.request('resume', {'scene_id': scene_id})[0], 200)
        worker.join(2)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.reports[-1]['status'], 'completed')
        self.bit.open_profile_for_publication.assert_called_once()
