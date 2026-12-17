import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock
from wt_media_agent.local_api.server import LocalApiServer, make_handler
from wt_media_agent.local_api.state import LocalAgentState
from wt_media_agent.storage.publication import JournalConflict


class RunAPITests(unittest.TestCase):
    def setUp(self):
        self.loop = Mock()
        self.loop.start_manual.return_value = {'attempt_id': '2', 'status': 'preparing'}
        self.api = LocalApiServer(
            LocalAgentState(), bitbrowser=object(), auth_token='runtime',
            publication_loop=self.loop, agent_token=SimpleNamespace(get=lambda: 'cloud-token'),
        )
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.api))
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.http.shutdown()
        self.thread.join()
        self.http.server_close()

    def request(self, operation='manual', body=None, user='9', token='runtime'):
        conn = http.client.HTTPConnection(*self.http.server_address)
        conn.request(
            'POST', '/api/v1/publication-run/2/' + operation,
            json.dumps(body if body is not None else {'expected_revision': '5'}),
            {'Authorization': 'Bearer ' + token, 'X-Publication-User-ID': user},
        )
        r = conn.getresponse()
        result = r.status, json.loads(r.read())
        conn.close()
        return result

    def test_removed_scene_and_resume_routes_return_404(self):
        for op in ('scene', 'resume', 'retry'):
            with self.subTest(operation=op):
                status, _ = self.request(operation=op, body={'publication_id': '1', 'expected_revision': '5'})
                self.assertEqual(status, 404)

    def test_manual_route_checks_owner_and_runtime_token(self):
        status, payload = self.request(operation='manual')
        self.assertEqual(status, 202)
        self.assertEqual(payload['data'], {'attempt_id': '2', 'status': 'preparing'})
        self.loop.start_manual.assert_called_once_with('cloud-token', '9', '2', '5')
        self.assertEqual(self.request(token='wrong')[0], 401)
        self.assertEqual(self.request(user='')[0], 403)
        self.assertEqual(self.request(body={'expected_revision': 5})[0], 400)
        self.loop.start_manual.side_effect = JournalConflict('busy')
        self.assertEqual(self.request()[0], 409)
