from pathlib import Path
import json
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import company_minutes_model as company


MESSAGES = [{'role': 'system', 'content': 'Extract setup status.'},
            {'role': 'user', 'content': '{"note":"Synthetic green card"}'}]
SCHEMA = {'type': 'object', 'required': ['status'], 'additionalProperties': False,
          'properties': {'status': {'type': 'string'}}}
DEFINITION = {'name': 'AIS Switch Proxy', 'base_url': company.PROXY_BASE,
              'wire_api': 'responses', 'requires_openai_auth': True}


class CompanyMinutesModelTest(unittest.TestCase):
    def setUp(self):
        self.settings = self.enterContext(patch.object(company, 'codex_settings',
                                                       return_value=('custom', 'ambient-model', DEFINITION)))
        self.enterContext(patch.object(company, 'dotenv_values', return_value={'JOINLY_CODEX_MODEL': 'gpt-6.2-sol'}))

    def test_refuses_changed_route_before_launching(self):
        with patch.object(company.subprocess, 'Popen') as process:
            self.settings.return_value = ('custom', 'ambient-model',
                                          {**DEFINITION, 'base_url': company.PROXY_BASE.replace('15721', '15722')})
            with self.assertRaisesRegex(company.CompanyMinutesModelError, '不一致'):
                company.complete_company_minutes(MESSAGES, SCHEMA, tokens=150)
            process.assert_not_called()

    def test_pins_route_and_sends_text_only_through_stdin(self):
        output = '\n'.join(json.dumps(event) for event in (
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{"status":"green"}'}},
            {'type': 'turn.completed'},
        ))
        with patch.object(company.shutil, 'which', return_value='/bin/true'), \
                patch.object(company.subprocess, 'Popen') as launch:
            process = launch.return_value.__enter__.return_value
            process.returncode = 0

            def check_request(prompt, *, timeout):
                command = launch.call_args.args[0]
                self.assertIn('gpt-6.2-sol', command)
                self.assertIn('--ephemeral', command)
                self.assertIn('--ignore-user-config', command)
                self.assertIn('model_reasoning_effort="medium"', command)
                self.assertNotIn('Synthetic green card', ' '.join(command))
                self.assertIn('Synthetic green card', prompt)
                output_schema = Path(command[command.index('--output-schema') + 1])
                self.assertEqual(json.loads(output_schema.read_text()), SCHEMA)
                self.assertIsNotNone(timeout)
                return output, None

            process.communicate.side_effect = check_request
            self.assertEqual(company.complete_company_minutes(MESSAGES, SCHEMA, tokens=150), {'status': 'green'})
            self.assertFalse(launch.call_args.kwargs['cwd'].exists())
            self.assertEqual(launch.call_args.kwargs['stderr'], subprocess.DEVNULL)

    def test_timeout_terminates_only_the_isolated_request(self):
        with patch.object(company.shutil, 'which', return_value='/bin/true'), \
                patch.object(company.subprocess, 'Popen') as launch, \
                patch.object(company.os, 'killpg') as terminate:
            process = launch.return_value.__enter__.return_value
            process.pid = 12345
            process.poll.return_value = None
            process.communicate.side_effect = [subprocess.TimeoutExpired('/bin/true', 120), ('', None)]
            with self.assertRaisesRegex(company.CompanyMinutesModelError, '超时'):
                company.complete_company_minutes(MESSAGES, SCHEMA, tokens=150)
            terminate.assert_called_once_with(12345, signal.SIGTERM)
