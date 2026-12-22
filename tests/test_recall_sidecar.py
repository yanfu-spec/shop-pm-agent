from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'shop-agent-websocket'))
import meeting_agent
import shirley_bot_meeting as bridge
from recall_pilot import RecallPilot
from recall_sidecar import RecallSidecar, call_recall_sidecar


URL = 'https://example.zoom.us/j/12345678'
REQUEST = 'a' * 64
MEETING = 'link-' + REQUEST[:20]
PROFILE = 'shop-agent'


class FakeRecall:
    def __init__(self):
        self.created = 0
        self.left = 0

    def create_bot(self, *_):
        self.created += 1
        return 'synthetic-bot'

    def leave_bot(self, _):
        self.left += 1


class RecallSidecarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for module in (bridge, meeting_agent):
            scope = patch.object(module, 'ROOT', self.root)
            scope.start()
            self.addCleanup(scope.stop)
        runtime = self.root / '.runtime'
        runtime.mkdir(mode=0o700)
        marker = runtime / 'shop-agent-seatalk' / bridge.RECALL_PILOT_MARKER
        marker.parent.mkdir(mode=0o700)
        marker.write_text(URL)
        scope = patch.dict(os.environ, {'SHOP_AGENT_RECALL_MEETING': ''})
        scope.start()
        self.addCleanup(scope.stop)

    def prepare(self, url, event_key):
        return bridge.bridge_reply({'join_url': url, 'request_id': event_key, 'recall': True}, PROFILE)

    def finish(self, meeting_id, outcome):
        return bridge.bridge_reply({'meeting_id': meeting_id, 'recall_outcome': outcome}, PROFILE)

    def test_current_bridge_routes_trial_and_tracks_forwarded_commands(self):
        client = FakeRecall()
        pilot = RecallPilot(self.root / 'pilot', client, URL, self.prepare, self.finish)
        payload = {'join_url': URL + '?pwd=synthetic', 'request_id': REQUEST}
        with RecallSidecar(self.root, pilot) as sidecar, patch.object(bridge, 'schedule') as schedule:
            self.assertEqual(stat.S_IMODE(sidecar.path.stat().st_mode), 0o600)
            with self.assertRaises(BlockingIOError):
                RecallSidecar(self.root, pilot).start()
            self.assertTrue(bridge.bridge_reply(payload, PROFILE)['accepted'])
            self.assertFalse(bridge.bridge_reply(payload, PROFILE)['accepted'])
            self.assertIsNone(call_recall_sidecar(self.root, {**payload, 'join_url': URL + '9'}))
            self.assertIn('尚未确认', bridge.bridge_reply({'command': f'/meeting status {MEETING}'}, PROFILE)['reply'])

            event = SimpleNamespace(event_type='bot.in_call_recording', bot_id='synthetic-bot', transcript_id=None,
                                    ended_reason=None, event_time=datetime.now(timezone.utc).isoformat(),
                                    message_id='synthetic-webhook')
            self.assertTrue(pilot.receive(event))
            _, job, _, _ = bridge.locations(MEETING, profile=PROFILE)
            deadline = time.monotonic() + 3
            while bridge.read_state(job)['phase'] == 'preparing' and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(bridge.read_state(job)['phase'], 'joined')
            self.assertIn('已入会', bridge.bridge_reply({'command': f'/会议 状态 {MEETING}'}, PROFILE)['reply'])
            self.assertIn('已停止', bridge.bridge_reply({'command': f'/会议 退会 {MEETING}'}, PROFILE)['reply'])
            self.assertEqual(bridge.read_state(job)['phase'], 'cancelled')
            schedule.assert_not_called()
        self.assertEqual((client.created, client.left), (1, 1))
        self.assertFalse(sidecar.path.exists())

    def test_uncertain_dispatch_preserves_pending_status_and_avoids_legacy_join(self):
        with patch.object(bridge, 'relay_recall', side_effect=lambda _, uncertain: uncertain), \
                patch.object(bridge, 'schedule') as schedule:
            response = bridge.bridge_reply({'join_url': URL, 'request_id': REQUEST}, PROFILE)
            self.assertIsNone(response['accepted'])
            self.assertEqual(response['meeting_id'], MEETING)
            self.assertIn('未获确认', response['reply'])
            schedule.assert_not_called()
