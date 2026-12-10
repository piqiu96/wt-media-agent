import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wt_media_agent.clients.cloud.client import CloudAgentClient
from wt_media_agent.clients.cloud.errors import CloudUnavailableError
from wt_media_agent.runner.interaction import InteractionLoop
from wt_media_agent.runtime.profile_operation import ProfileOperations
from wt_media_agent.storage.database import Database
from wt_media_agent.storage.interaction import InteractionStore
from wt_media_agent.storage.profile_admission import INTERACTION
from wt_media_agent.storage.migration import apply_migrations


IDENTITY = dict(work_id='60', lease_token='a' * 64, platform='bilibili', platform_work_id='281',
                platform_submission_id='', platform_account_uid='390', media_account_id='47',
                bit_main_user_id='owner', bit_profile_id='profile')
CLAIM = dict(IDENTITY, task_id='1', item_id='2', interval_seconds=0, step_results=[], actions=[
    {'step': 1, 'action': 'first_comment', 'params': {'content': 'Question?'}},
    {'step': 2, 'action': 'pin', 'params': {'target_from_step': 1}},
])


class InteractionTransportTests(unittest.TestCase):
    def test_claim_posts_empty_objects_and_accepts_explicit_null(self):
        transport = Mock(side_effect=[{'errcode': 0, 'data': CLAIM}, {'errcode': 0, 'data': None}])
        cloud = CloudAgentClient('http://unused.test', transport=transport)
        self.assertEqual(cloud.claim_interaction('token'), CLAIM)
        self.assertIsNone(cloud.claim_comment_sync('token'))
        self.assertEqual([call.args for call in transport.call_args_list], [
            ('POST', '/api/v1/cloud-agent/interaction-task/claim', {}, {'authorization': 'Bearer token'}),
            ('POST', '/api/v1/cloud-agent/comment-sync/claim', {}, {'authorization': 'Bearer token'}),
        ])

    def test_report_can_return_same_profile_successor_and_claim_filter_is_optional(self):
        successor = dict(CLAIM, item_id='3', lease_token='b' * 64,
                         work_url='https://www.bilibili.com/video/av281')
        transport = Mock(side_effect=[{'errcode': 0, 'data': {'accepted': True, 'next': successor}},
                                      {'errcode': 0, 'data': None}])
        cloud = CloudAgentClient('http://unused.test', transport=transport)
        body = dict(lease_token=CLAIM['lease_token'], status='completed', step_results=[], scene_closed=False)
        self.assertEqual(cloud.report_interaction('token', '1', '2', body)['next'], successor)
        self.assertIsNone(cloud.claim_comment_sync('token', supported_platforms=['baidu']))
        self.assertEqual(transport.call_args.args[2], {'supported_platforms': ['baidu']})

    def test_report_requires_boolean_acceptance_and_safe_route_ids(self):
        transport = Mock(return_value={'errcode': 0, 'data': {'accepted': 1}})
        cloud = CloudAgentClient('http://unused.test', transport=transport)
        body = dict(lease_token=CLAIM['lease_token'], step_results=[], status='running', scene_closed=False)
        with self.assertRaises(CloudUnavailableError):
            cloud.report_interaction('token', '1', '2', body)
        self.assertEqual(transport.call_args.args[1:3], ('/api/v1/cloud-agent/interaction-task/1/items/2/report', body))
        with self.assertRaises(ValueError):
            cloud.report_comment_sync('token', '../../1', {})
        self.assertEqual(transport.call_count, 1)


class InteractionRuntimeTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = Database(data_dir=Path(root.name))
        self.addCleanup(self.db.close)
        apply_migrations(self.db)
        self.store = InteractionStore(self.db, cloud_env='online', agent_id='local')
        self.cloud = Mock()
        self.cloud.claim_interaction.side_effect = [CLAIM, None]
        self.cloud.claim_comment_sync.return_value = None
        self.cloud.report_interaction.return_value = {'accepted': True, 'can_execute': True}
        self.cloud.authorize_interaction_scene.return_value = True
        self.bit = Mock()
        self.bit.scan_profiles.return_value = SimpleNamespace(profiles=[SimpleNamespace(bit_profile_id='profile', main_user_id='owner')])
        self.bit.publication_scene_is_closed.return_value = True
        self.bit.close_profile_verified.return_value = True
        self.bit.open_profile_for_check.side_effect = self.open_profile
        self.bit.open_profile_for_publication.side_effect = self.open_profile
        self.adapter = Mock()
        self.adapter.execute_action.side_effect = [{'platform_comment_id': '734'}, {}]
        self.browser_page = SimpleNamespace(url='https://www.bilibili.com/video/av281')
        self.profile_operations = ProfileOperations()
        self.token = Mock()
        self.token.get.return_value = 'token'
        self.addCleanup(patch.stopall)
        patch('wt_media_agent.runner.interaction.routing_user_id', return_value='9').start()

    def open_profile(self, profile_id, *, before_open, headless=False):
        before_open()
        return '127.0.0.1:1234'

    @contextmanager
    def browser(self, endpoint):
        yield SimpleNamespace(page=self.browser_page)

    def loop(self):
        return InteractionLoop(self.cloud, self.token, self.bit, self.profile_operations, self.store,
                               lambda platform: self.adapter, browser_session_factory=self.browser)

    def test_lost_claim_response_is_settled_before_requesting_another_claim(self):
        self.cloud.claim_interaction.side_effect = [OSError('response lost'), CLAIM]
        with self.assertRaises(OSError):
            self.loop().tick(INTERACTION)
        first = self.cloud.claim_interaction.call_args.kwargs['request_key']
        self.assertFalse(self.store.pending_claim('9', INTERACTION).state['settled'])
        self.loop().tick(INTERACTION)
        self.cloud.settle_unreceived_interaction.assert_called_once_with(self.token.get(), first, interaction=True)
        self.assertNotEqual(self.cloud.claim_interaction.call_args.kwargs['request_key'], first)
        self.assertTrue(self.store.pending_claim('9', INTERACTION).state['settled'])

    def test_running_report_ack_precedes_dependent_step_and_completion_follows_close(self):
        events = Mock()
        events.attach_mock(self.adapter.execute_action, 'action')
        events.attach_mock(self.cloud.report_interaction, 'report')
        events.attach_mock(self.bit.close_profile_verified, 'close')
        self.loop().tick()
        self.assertEqual([event[0] for event in events.mock_calls], ['report', 'action', 'report', 'action', 'report', 'report', 'close', 'report'])
        self.adapter.execute_action.assert_called_with(self.browser_page, action='pin', content=None, target_comment_id='734', original_account=True)
        packets = [call.args[-1] for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual([packet['status'] for packet in packets], ['running', 'running', 'running', 'completed', 'completed'])
        self.assertEqual(packets[1]['step_results'][0]['platform_comment_id'], '734')
        self.assertTrue(packets[-1]['scene_closed'])

    def test_lost_running_report_recovers_packet_and_never_replays_action(self):
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, OSError(), {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}]
        with self.assertRaises(OSError):
            self.loop().tick()
        self.loop().tick()
        packets = [call.args[-1] for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual(packets[1], packets[2])
        self.assertEqual(packets[-1]['status'], 'failed')
        self.assertEqual(packets[-1]['step_results'][0]['platform_comment_id'], '734')
        self.assertEqual(self.adapter.execute_action.call_count, 1)

    def test_process_exit_after_intent_is_uncertain_even_on_replacement_lease(self):
        self.adapter.execute_action.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.loop().tick()
        self.loop().tick()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['status'], 'uncertain')
        self.cloud.claim_interaction.side_effect = None
        self.cloud.claim_interaction.return_value = dict(CLAIM, lease_token='b' * 64)
        self.loop().tick()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['status'], 'uncertain')
        self.assertEqual(self.adapter.execute_action.call_count, 1)

    def test_last_confirmed_step_recovers_as_completed_if_running_ack_is_lost(self):
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, OSError(), {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}]
        with self.assertRaises(OSError):
            self.loop().tick()
        self.loop().tick()
        packets = [call.args[-1] for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual(packets[-3], packets[-2])
        self.assertEqual(packets[-1]['status'], 'completed')
        self.assertEqual(self.adapter.execute_action.call_count, 2)

    def test_malformed_replacement_claim_cannot_erase_an_unknown_step(self):
        self.adapter.execute_action.side_effect = TimeoutError
        self.cloud.claim_interaction.side_effect = [CLAIM, dict(CLAIM, lease_token='b' * 64, actions=[]),
                                                    dict(CLAIM, lease_token='c' * 64)]
        loop = self.loop()
        loop.tick()
        loop.tick()
        loop.tick()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['status'], 'uncertain')
        self.assertEqual(self.adapter.execute_action.call_count, 1)

    def test_same_profile_handoff_reuses_one_scene_and_revalidates_work(self):
        next_claim = dict(CLAIM, item_id='3', work_id='61', platform_work_id='282', lease_token='b' * 64,
                          actions=[{'step': 1, 'action': 'like'}])
        self.adapter.execute_action.side_effect = [{'platform_comment_id': '734'}, {}, {}]
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'next': next_claim},
                                                     {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True}, {'accepted': True}]
        self.loop().tick()
        self.bit.open_profile_for_publication.assert_called_once()
        self.bit.close_profile_verified.assert_called_once_with('profile', '127.0.0.1:1234', owned_only=True)
        self.assertEqual(self.adapter.open_work.call_count, 2)
        self.assertEqual(self.adapter.open_work.call_args.kwargs['platform_work_id'], '282')
        reports = [call.args for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual([(args[2], args[-1]['status'], args[-1]['scene_closed']) for args in reports[-5:]], [
            ('2', 'completed', False), ('3', 'running', False), ('3', 'running', False),
            ('3', 'completed', False), ('3', 'completed', True),
        ])
        self.assertFalse(self.store.profile_occupied('profile'))

    def test_restart_recovers_successor_as_the_only_profile_owner(self):
        next_claim = dict(CLAIM, item_id='3', lease_token='b' * 64, actions=[{'step': 1, 'action': 'like'}])
        self.adapter.execute_action.side_effect = [{'platform_comment_id': '734'}, {}, SystemExit]
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'next': next_claim},
                                                     {'accepted': True, 'can_execute': True}, {'accepted': True}]
        self.bit.close_profile_verified.side_effect = [False, True]
        with self.assertRaises(SystemExit):
            self.loop().tick()
        self.assertTrue(self.store.profile_occupied('profile'))
        self.loop().tick()
        self.assertFalse(self.store.profile_occupied('profile'))
        last = self.cloud.report_interaction.call_args.args
        self.assertEqual(last[2], '3')
        self.assertEqual(last[-1]['status'], 'uncertain')
        self.assertTrue(last[-1]['scene_closed'])
        self.bit.open_profile_for_publication.assert_called_once()

    def test_mismatched_claim_url_never_navigates_or_writes(self):
        self.cloud.claim_interaction.side_effect = [dict(CLAIM, work_url='https://www.bilibili.com/video/av282')]
        self.loop().tick()
        self.bit.open_profile_for_publication.assert_not_called()
        self.adapter.open_work.assert_not_called()
        self.adapter.execute_action.assert_not_called()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['failure_code'], 'identity_mismatch')

    def test_pending_predecessor_closure_blocks_reclaim_of_unadopted_successor(self):
        next_claim = dict(CLAIM, item_id='3', lease_token='b' * 64)
        self.cloud.claim_interaction.side_effect = [CLAIM, next_claim]
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, OSError(), {'accepted': True, 'next': next_claim},
                                                     {'accepted': True}]
        self.bit.close_profile_verified.return_value = False
        with self.assertRaises(OSError):
            self.loop().tick()
        self.loop().tick()
        self.assertEqual(self.cloud.claim_interaction.call_count, 1)
        self.assertEqual(self.cloud.report_interaction.call_args.args[2], '2')
        self.assertTrue(self.store.profile_occupied('profile'))

    def test_lost_handoff_reply_closes_predecessor_and_never_executes_successor(self):
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, OSError(), {'accepted': True}]
        with self.assertRaises(OSError):
            self.loop().tick()
        self.loop().tick()
        reports = [call.args for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual(reports[-1][2], '2')
        self.assertEqual(dict(reports[-2][-1], scene_closed=True), reports[-1][-1])
        self.assertEqual(self.adapter.execute_action.call_count, 2)
        self.bit.close_profile_verified.assert_called_once()

    def test_lost_terminal_report_replays_result_without_opening_another_scene(self):
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': True}, {'accepted': True}, OSError(), {'accepted': True, 'can_execute': True}]
        with self.assertRaises(OSError):
            self.loop().tick()
        self.loop().tick()
        packets = [call.args[-1] for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual(packets[-2], packets[-1])
        self.assertEqual(packets[-1]['status'], 'completed')
        self.bit.open_profile_for_publication.assert_called_once()

    def test_verifies_scene_close_on_recovery_before_releasing_shared_profile(self):
        self.bit.close_profile_verified.side_effect = [False, True]
        self.loop().tick()
        self.assertTrue(self.store.profile_occupied('profile'))
        self.assertFalse(self.cloud.report_interaction.call_args.args[-1]['scene_closed'])
        self.loop().tick()
        self.assertFalse(self.store.profile_occupied('profile'))
        reports = [call.args[-1] for call in self.cloud.report_interaction.call_args_list]
        self.assertEqual(dict(reports[-2], scene_closed=True), reports[-1])

    def test_cloud_completed_steps_resume_without_reposting(self):
        self.cloud.claim_interaction.side_effect = None
        self.cloud.claim_interaction.return_value = dict(CLAIM, step_results=[
            {'step': 1, 'status': 'completed', 'platform_comment_id': '734'},
        ])
        self.adapter.execute_action.side_effect = None
        self.adapter.execute_action.return_value = {}
        self.loop().tick()
        self.adapter.execute_action.assert_called_once_with(self.browser_page, action='pin', content=None,
                                                           target_comment_id='734', original_account=True)

    def test_unsupported_bundle_is_rejected_before_first_write(self):
        self.cloud.claim_interaction.side_effect = [dict(CLAIM, actions=CLAIM['actions'] + [{'step': 3, 'action': 'favorite'}])]
        self.loop().tick()
        self.bit.open_profile_for_publication.assert_not_called()
        self.adapter.execute_action.assert_not_called()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['failure_code'], 'unsupported_action')

    def test_running_ack_can_accept_progress_without_authorizing_a_new_click(self):
        self.cloud.report_interaction.side_effect = [{'accepted': True, 'can_execute': True}, {'accepted': True, 'can_execute': False}, {'accepted': True}]
        self.loop().tick()
        self.assertEqual(self.adapter.execute_action.call_count, 1)
        packet = self.cloud.report_interaction.call_args.args[-1]
        self.assertEqual(packet['status'], 'failed')
        self.assertEqual(packet['step_results'][0]['platform_comment_id'], '734')
        self.assertTrue(packet['scene_closed'])

    def test_changed_agent_token_after_running_ack_stops_before_click(self):
        def replace_token(*_):
            self.token.get.return_value = 'replacement'
            return {'accepted': True}

        self.cloud.report_interaction.side_effect = replace_token
        self.loop().tick()
        self.adapter.execute_action.assert_not_called()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['failure_code'], 'agent_interrupted')
        self.assertTrue(self.cloud.report_interaction.call_args.args[-1]['scene_closed'])

    def test_existing_profile_is_never_adopted_or_closed(self):
        self.bit.publication_scene_is_closed.return_value = False
        self.loop().tick()
        self.bit.open_profile_for_publication.assert_not_called()
        self.bit.close_profile_verified.assert_not_called()
        self.adapter.execute_action.assert_not_called()
        self.assertEqual(self.cloud.report_interaction.call_args.args[-1]['failure_code'], 'profile_unavailable')

    def test_sync_never_turns_partial_read_into_authoritative_snapshot(self):
        self.cloud.claim_interaction.side_effect = None
        self.cloud.claim_interaction.return_value = None
        self.cloud.claim_comment_sync.return_value = IDENTITY
        row = dict(platform_comment_id='17', author_name='Fan', content='Hi', commented_at='2026-12-08T00:00:00Z',
                   reply_status='unreplied', is_pinned=False)
        self.adapter.read_comments.return_value = {'comments': [row], 'complete': False}
        self.loop().tick()
        self.cloud.report_comment_sync.assert_called_once_with('token', '60', dict(
            lease_token=IDENTITY['lease_token'], complete=False, comments=[row], scene_closed=True))
