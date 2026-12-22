import base64
from datetime import datetime, timezone
from hashlib import sha256
import hmac
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from recall_pilot import RecallPilot
from recall_webhook import RecallWebhook
from zoom_jobs import ZoomJobs


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    import company_minutes_model
    import semantic_minutes
    import shirley_bot_meeting as meeting_bridge
finally:
    sys.path.pop(0)

URL = 'https://example.zoom.us/j/12345678901'
EVENT = 'a' * 64
MEETING_ID = 'link-' + EVENT[:20]
PASSCODE = 'synthetic-test-code'
SECRET_KEY = b'mock-svix-verification-key'


class FakeRecall:
    def __init__(self):
        self.submissions = []
        self.downloads = []
        self.leaves = []

    def create_bot(self, url, name, metadata):
        self.submissions.append((url, name, metadata))
        return 'test-bot'

    def fetch_transcript(self, transcript_id):
        self.downloads.append(transcript_id)
        return [{'role': 'participant', 'speaker': '测试主持人', 'start': 12,
                 'text': '我们已经决定采用蓝色测试方案。'}]

    def leave_bot(self, bot_id):
        self.leaves.append(bot_id)


class RecallPilotTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.runtime = self.root / 'shop-agent-websocket' / '.runtime'
        self.runtime.mkdir(parents=True)
        self.profile = self.root / 'profiles' / 'shop-agent'
        self.output = self.profile / 'meetings' / MEETING_ID
        self.sent = []
        self.client = FakeRecall()
        self.jobs = self.new_jobs()
        self.webhook = self.start_webhook(self.jobs)

    def new_jobs(self):
        jobs = ZoomJobs(self.runtime, lambda owner, text: self.sent.append((owner, text)),
                        lambda owner: owner == 'bound', lambda **_: None,
                        meeting_root=self.root, bridge=self.bridge)
        jobs.recall_pilot = RecallPilot(self.runtime, self.client, URL,
                                       jobs.prepare_recall, jobs.finish_recall)
        return jobs

    def bridge(self, payload):
        with patch.object(meeting_bridge, 'ROOT', self.root), \
                patch.object(meeting_bridge, 'profile_root', return_value=self.profile):
            return meeting_bridge.bridge_reply(payload, 'shop-agent')

    def start_webhook(self, jobs):
        secret = 'whsec_' + base64.b64encode(SECRET_KEY).decode('ascii')
        webhook = RecallWebhook(jobs.recall_pilot.receive, 0, workspace_secret=secret)
        self.addCleanup(webhook.close)
        return webhook

    def event(self, event_type, suffix, *, sub_code=None, signature=True, when=None):
        now = str(int(time.time()))
        message = 'msg_' + suffix
        payload = {'event': event_type, 'data': {
            'bot': {'id': 'test-bot'},
            'data': {'updated_at': when or datetime.now(timezone.utc).isoformat(),
                     'sub_code': sub_code},
        }}
        if event_type.startswith('transcript.'):
            payload['data']['transcript'] = {'id': 'test-transcript'}
        body = json.dumps(payload).encode()
        digest = hmac.digest(SECRET_KEY, f'{message}.{now}.'.encode() + body, 'sha256')
        headers = {'webhook-id': message, 'webhook-timestamp': now,
                   'webhook-signature': 'v1,' + base64.b64encode(digest).decode() if signature else 'v1,bad'}
        connection = HTTPConnection('127.0.0.1', self.webhook.server.server_port, timeout=2)
        try:
            connection.request('POST', '/recall-webhook', body, headers)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()

    def poll(self):
        self.jobs.next_poll = 0
        self.jobs.poll()

    def test_signed_events_send_minutes_once_after_verified_host_end(self):
        link = URL.replace('/j/', '/wc/join/') + '?pwd=' + PASSCODE
        self.jobs.handle('someone-else', link, EVENT)
        self.jobs.handle('bound', link, EVENT, direct=False)
        self.assertEqual(self.client.submissions, [])
        self.sent.clear()
        self.jobs.handle('bound', link, EVENT)
        self.new_jobs().handle('bound', link, EVENT)
        self.assertEqual(len(self.client.submissions), 1)
        self.assertEqual(self.client.submissions[0][0], URL + '?pwd=' + PASSCODE)
        self.assertEqual(self.client.submissions[0][1], 'Shop PM Agent')
        self.assertEqual(self.event('bot.in_call_recording', 'recording'), 204)
        self.assertEqual(self.event('transcript.done', 'transcript'), 204)
        self.poll()
        self.assertEqual(self.client.downloads, [])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.event('bot.call_ended', 'bad', sub_code='call_ended_by_host', signature=False), 401)
        self.poll()
        self.assertEqual(self.client.downloads, [])
        self.assertEqual(self.event('bot.call_ended', 'end', sub_code='call_ended_by_host'), 204)
        self.jobs = self.new_jobs()
        with patch.object(meeting_bridge, 'model_installed', return_value=True):
            with patch.object(meeting_bridge, 'start_minutes_generation') as launch:
                self.poll()
                self.assertEqual(self.event('bot.call_ended', 'end', sub_code='call_ended_by_host'), 204)
                self.jobs = self.new_jobs()
                self.poll()
                launch.assert_called_once()
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.sent[-1][0], 'bound')
            self.assertIn('正在整理并核对', self.sent[-1][1])
            self.assertNotIn('蓝色测试方案', self.sent[-1][1])
            with patch.object(meeting_bridge, 'ROOT', self.root), \
                    patch.object(meeting_bridge, 'profile_root', return_value=self.profile), \
                    patch.object(semantic_minutes, 'generate_semantic_minutes', return_value='会上决定采用蓝色测试方案。'):
                meeting_bridge.minutes_worker(MEETING_ID)
        self.poll()
        self.jobs = self.new_jobs()
        self.poll()
        self.assertEqual(self.client.downloads, ['test-transcript'])
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[-1], ('bound', '纪要草稿 · 1/1\n\n会上决定采用蓝色测试方案。'))
        self.assertTrue(all(PASSCODE not in text for _, text in self.sent))
        self.assertNotIn(PASSCODE.encode(), (self.runtime / 'recall-pilot.sqlite3').read_bytes())

    def test_standing_company_scope_generates_for_bound_recall_meeting(self):
        owner_file = self.runtime / 'owner.sha256'
        owner_file.write_text(sha256(b'bound').hexdigest() + '\n')

        self.jobs.handle('bound', f'{URL}?pwd={PASSCODE}', EVENT)
        self.assertEqual(self.event('bot.in_call_recording', 'standing-recording'), 204)
        self.assertEqual(self.event('transcript.done', 'standing-transcript'), 204)
        self.assertEqual(self.event('bot.call_ended', 'standing-end', sub_code='call_ended_by_host'), 204)

        def compose(segments, meeting_id, ended_at, *, complete, best_effort=False, diagnostics=None):
            self.assertEqual(meeting_id, MEETING_ID)
            self.assertEqual(segments[0]['speaker'], '发言者 1')
            self.assertNotIn('测试主持人', str(segments))
            self.assertNotIn(PASSCODE, str(segments))
            result = complete([{'role': 'user', 'content': segments[0]['text']}], {}, tokens=30)
            self.assertEqual(result, {'mock': True})
            diagnostics.append('repaired')
            return '发言者 1：会上决定采用蓝色测试方案。'

        with patch.object(meeting_bridge, 'model_installed', return_value=False), \
                patch.object(meeting_bridge, 'start_minutes_generation') as launch:
            self.jobs.recall_pilot.advance(MEETING_ID)
            self.assertTrue((self.output / 'transcript-final.json').is_file())
            self.assertEqual(len(self.sent), 1)
            with patch.object(meeting_bridge, 'ROOT', self.root), \
                    patch.object(meeting_bridge, 'profile_root', return_value=self.profile):
                meeting_bridge.enable_company_minutes(MEETING_ID)
            self.poll()
            self.poll()
            self.assertEqual(len(self.sent), 2)
            self.assertIn('正在整理并核对', self.sent[-1][1])
            launch.assert_called_once()
            with patch.object(meeting_bridge, 'ROOT', self.root), \
                    patch.object(meeting_bridge, 'profile_root', return_value=self.profile), \
                    patch.object(company_minutes_model, 'complete_company_minutes', return_value={'mock': True}) as company, \
                    patch.object(semantic_minutes, 'generate_semantic_minutes', side_effect=compose) as generate:
                meeting_bridge.minutes_worker(MEETING_ID)
                generate.assert_called_once()
            company.assert_called_once()
        generation = json.loads((self.output / 'minutes-generation.json').read_text())
        self.assertEqual(generation['outcome'], 'reviewed')
        self.assertEqual(generation['stages'], ['repaired'])

        self.poll()
        self.jobs = self.new_jobs()
        self.poll()
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[-1], ('bound', '纪要草稿 · 1/1\n\n测试主持人：会上决定采用蓝色测试方案。'))

    def test_removal_does_not_send_available_transcript(self):
        self.jobs.handle('bound', URL, EVENT)
        self.assertEqual(self.event('bot.in_call_recording', 'recording'), 204)
        self.assertEqual(self.event('transcript.done', 'transcript'), 204)
        self.assertEqual(self.event('bot.call_ended', 'removed', sub_code='bot_kicked_from_call'), 204)
        self.poll()
        self.assertEqual(self.client.downloads, [])
        self.assertFalse(self.output.exists())
        self.assertIn('旁听未完成', self.sent[-1][1])

    def test_other_meeting_uses_the_existing_join_path(self):
        other_url = 'https://example.zoom.us/j/23456789012'
        with patch.object(self.jobs, 'bridge', return_value={
            'meeting_id': MEETING_ID, 'accepted': True, 'reply': '现有入会服务已受理。',
        }) as bridge:
            self.jobs.handle('bound', other_url, EVENT)
            bridge.assert_called_once_with({'join_url': other_url, 'request_id': EVENT})
        self.assertEqual(self.client.submissions, [])


if __name__ == '__main__':
    unittest.main()
