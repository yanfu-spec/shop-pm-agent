import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from recall_ingress import CALLBACK_PATH, NgrokIngress, NgrokIngressError


TOKEN = 'synthetic-ngrok-token'
HOST = 'synthetic-dev-domain.ngrok-free.app'
CALLBACK_URL = f'https://{HOST}{CALLBACK_PATH}'


class NgrokIngressTests(unittest.TestCase):
    def setUp(self):
        self.ingress = NgrokIngress(Path('/fake/ngrok'), TOKEN)
        self.addCleanup(self.ingress.close)

    def test_starts_only_scoped_upstream_with_private_config_and_minimal_env(self):
        process = Mock()
        process.poll.return_value = None
        other_credentials = {'RECALL_API_KEY': 'api-secret',
                             'RECALL_WORKSPACE_VERIFICATION_SECRET': 'signing-secret',
                             'NGROK_API_KEY': 'different-secret'}
        with patch.dict(os.environ, other_credentials), \
                patch('recall_ingress.subprocess.Popen', return_value=process) as launch, \
                patch('recall_ingress._free_loopback_port', return_value=43218), \
                patch.object(self.ingress, '_discover_origin', return_value=urlsplit(f'https://{HOST}')), \
                patch.object(self.ingress, '_probe') as probe:
            with self.ingress as active:
                self.assertTrue(active.is_running())
                self.assertEqual(active.callback_url, CALLBACK_URL)
                active.start()
                launch.assert_called_once()
                probe.assert_called_once_with(HOST)
                args = launch.call_args.args[0]
                self.assertEqual(args[1:5], ['http', 'http://127.0.0.1:8260', '--inspect=false', '--config'])
                self.assertNotIn(TOKEN, ' '.join(args))
                opts = launch.call_args.kwargs
                self.assertEqual(opts['env']['NGROK_AUTHTOKEN'], TOKEN)
                self.assertTrue(set(opts['env']).isdisjoint(other_credentials))
                self.assertEqual(opts['stdout'], subprocess.DEVNULL)
                self.assertEqual(opts['stderr'], subprocess.DEVNULL)
                config = Path(args[5])
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
                self.assertIn('web_addr: "127.0.0.1:43218"', config.read_text())
                self.assertNotIn(TOKEN, config.read_text())
        self.assertFalse(config.parent.exists())
        self.assertFalse(active.is_running())
        self.assertIsNone(active.callback_url)
        process.terminate.assert_called_once()

    def test_local_api_requires_exact_origin_and_no_inspection(self):
        endpoint = {'url': f'https://{HOST}', 'upstream': {'url': 'http://127.0.0.1:8260'},
                    'inspect': False}
        response = Mock(status=200)
        with patch('recall_ingress.HTTPConnection') as connection:
            connection.return_value.getresponse.return_value = response
            response.read.return_value = json.dumps({'endpoints': [endpoint]}).encode()
            self.assertEqual(self.ingress._discover_origin(43218).hostname, HOST)
            connection.assert_called_with('127.0.0.1', 43218, timeout=0.75)
            connection.return_value.request.assert_called_once_with('GET', '/api/endpoints')
            response.read.return_value = b'{"endpoints": []}'
            self.assertIsNone(self.ingress._discover_origin(43218))
            for overrides in ({'inspect': True}, {'upstream': {'url': 'http://127.0.0.1:43218'}},
                              {'url': 'https://ngrok-free.app.example.com'},
                              {'url': 'https://token@' + HOST}, {'url': f'http://{HOST}'}):
                with self.subTest(overrides=overrides):
                    response.read.return_value = json.dumps({'endpoints': [dict(endpoint, **overrides)]}).encode()
                    with self.assertRaisesRegex(NgrokIngressError, 'unexpected callback endpoint'):
                        self.ingress._discover_origin(43218)

    def test_probe_sends_one_unsigned_post_and_requires_401(self):
        with patch('recall_ingress.HTTPSConnection') as connection:
            edge = connection.return_value
            edge.getresponse.return_value.status = 401
            self.ingress._probe(HOST)
            connection.assert_called_once_with(HOST, timeout=5)
            edge.request.assert_called_once_with('POST', CALLBACK_PATH, body=b'{}',
                                                 headers={'Content-Type': 'application/json'})
            edge.getresponse.return_value.status = 302
            with self.assertRaisesRegex(NgrokIngressError, 'expected HTTP 401'):
                self.ingress._probe(HOST)
            self.assertEqual(connection.call_count, 2)
            self.assertEqual(edge.request.call_count, 2)

    def test_probe_failure_stops_process_and_cleans_config(self):
        process = Mock()
        process.poll.return_value = None
        with patch('recall_ingress.subprocess.Popen', return_value=process) as launch, \
                patch.object(self.ingress, '_discover_origin', return_value=urlsplit(f'https://{HOST}')), \
                patch.object(self.ingress, '_probe', side_effect=NgrokIngressError('probe failure')):
            with self.assertRaisesRegex(NgrokIngressError, 'probe failure'):
                self.ingress.start()
            config = Path(launch.call_args.args[0][-1])
        self.assertFalse(config.parent.exists())
        self.assertFalse(self.ingress.is_running())
        process.terminate.assert_called_once()

    def test_failed_binary_start_is_sanitized(self):
        with patch('recall_ingress.subprocess.Popen', side_effect=OSError(TOKEN)):
            with self.assertRaises(NgrokIngressError) as caught:
                self.ingress.start()
        self.assertEqual(str(caught.exception), 'The local ngrok agent could not be started')
        self.assertFalse(self.ingress.is_running())


if __name__ == '__main__':
    unittest.main()
