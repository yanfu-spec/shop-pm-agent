from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import meeting_agent
import meeting_baas_pilot as pilot
from meeting_baas_client import BotSnapshot
from policy import LISTEN_ONLY_ACTIONS, validate_auth
import shirley_bot_meeting as bridge


class MeetingBaasPilotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(bridge, 'ROOT', self.root))
        self.enterContext(patch.object(meeting_agent, 'ROOT', self.root))
        self.now = datetime.now(timezone.utc)
        self.meeting_id = 'baas-synthetic-trial'
        _, self.job, self.card, self.output = bridge.locations(self.meeting_id)
        self.auth = {
            'meeting_id': self.meeting_id, 'meeting_url': 'https://zoom.us/j/12345678901',
            'mode': 'listen_only', 'profile': 'shirley', 'platform': 'zoom',
            'display_name': 'Shop PM Assistant', 'status': 'approved', 'authorized_by': 'Yan',
            'authorization_source': '合成测试授权', 'purpose': '合成会议', 'audience': ['测试人员'],
            'authorized_at': self.at(-90), 'not_before': self.at(-90), 'expires_at': self.at(900),
            'capture_provider': 'meeting_baas', 'allow_meeting_baas_processing': True,
            'allowed_actions': sorted(LISTEN_ONLY_ACTIONS), 'allow_seatalk_minutes': True,
            'revoked': False,
        }
        self.card.parent.mkdir(parents=True)
        self.card.write_text(json.dumps(self.auth))
        self.job.mkdir(parents=True)
        bridge.set_state(self.job, {
            'meeting_id': self.meeting_id, 'joined': False,
            'authorization_sha256': sha256(self.card.read_bytes()).hexdigest(),
            'capture_provider': 'meeting_baas', 'join_only': False,
            'expires_at': self.auth['expires_at'],
        }, 'preparing')
        self.client = Mock()
        self.client.create_bot.return_value = '4e65a0c3-c1ee-44c8-91fb-a3fa9cce4644'
        self.enterContext(patch.object(pilot, 'MeetingBaasClient', return_value=self.client))
        self.enterContext(patch.object(pilot, 'load_settings', return_value={'api_key': 'synthetic'}))

    def at(self, seconds):
        return (self.now + timedelta(seconds=seconds)).isoformat()

    def test_provider_requires_explicit_shirley_listening_grant(self):
        validate_auth(self.auth)
        for changes in (
            {'allow_meeting_baas_processing': False}, {'mode': 'join_only'},
            {'profile': 'shop-agent', 'display_name': 'Shop Agent'},
            {'allow_zoom_microphone': True}, {'capture_provider': 'unknown'},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_auth({**self.auth, **changes})

    def test_completed_provider_transcript_needs_independent_zoom_end(self):
        self.client.get_bot.return_value = BotSnapshot(
            self.client.create_bot.return_value, 'completed', self.at(-70), self.at(-20),
        )
        self.client.transcript.return_value = [{
            'id': 'T00001', 'role': 'participant', 'speaker': 'Demo', 'start': 1.0,
            'end': 3.0, 'text': '上线排期未定，需要 PM 拍板。',
        }]

        bridge.worker(self.meeting_id)

        state = bridge.read_state(self.job)
        self.assertEqual(state['phase'], 'finished')
        self.assertTrue(state['joined'])
        self.assertEqual(state['baas_bot_id'], self.client.create_bot.return_value)
        self.assertIn('需 PM 拍板及待确认', (self.output / 'minutes-draft.md').read_text())
        self.assertFalse((self.output / 'meeting-final.json').exists())
        self.client.stop_bot.assert_not_called()

        proof = {'source': 'zoom_history_and_host_confirmation', 'meeting_number': '12345678901',
                 'meeting_uuid': 'synthetic-occurrence', 'started_at': self.at(-80), 'ended_at': self.at(-20)}
        with self.assertRaises(ValueError):
            pilot.confirm_zoom_end(self.meeting_id, {**proof, 'source': 'bot.completed'})
        self.assertFalse((self.output / 'meeting-final.json').exists())
        pilot.confirm_zoom_end(self.meeting_id, proof)
        self.assertEqual(json.loads((self.output / 'meeting-final.json').read_text())['trigger'], 'zoom_host_ended')

        with patch.object(bridge.subprocess, 'Popen') as start:
            reply = bridge.schedule(self.meeting_id, self.job, self.card, self.output)
        self.assertIn('已有 Meeting BaaS 任务', reply)
        start.assert_not_called()

    def test_cancel_stops_remote_bot_before_releasing_slot(self):
        def get_status(bot_id):
            (self.job / 'STOP').touch()
            return BotSnapshot(bot_id, 'in_call_recording', self.at(-15))

        def stop(bot_id):
            self.assertTrue((self.root / '.runtime' / 'active-meeting.json').is_file())

        self.client.get_bot.side_effect = get_status
        self.client.stop_bot.side_effect = stop
        bridge.worker(self.meeting_id)
        self.client.stop_bot.assert_called_once_with(self.client.create_bot.return_value)
        self.client.transcript.assert_not_called()
        self.assertEqual(bridge.read_state(self.job)['phase'], 'cancelled')
        self.assertFalse((self.root / '.runtime' / 'active-meeting.json').exists())
