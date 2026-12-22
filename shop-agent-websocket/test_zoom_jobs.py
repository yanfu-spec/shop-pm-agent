from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from zoom_jobs import ZoomJobs, sanitize_chat_text


EVENT = 'a' * 64
MEETING = 'link-' + EVENT[:20]
URL = 'https://example.zoom.us/j/12345678901?pwd=synthetic-password'


class ZoomJobsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.runtime = self.root / 'seatalk'
        self.runtime.mkdir()
        self.sent = []
        self.calls = []
        self.updates = []
        self.send_failure = False
        self.minutes_status = None
        self.jobs = self.new_jobs()

    def new_jobs(self):
        return ZoomJobs(self.runtime, self.send, lambda owner: owner == 'bound',
                        lambda **changes: self.updates.append(changes),
                        meeting_root=self.root, bridge=self.bridge)

    def send(self, owner, text):
        self.sent.append((owner, text))
        if self.send_failure:
            raise TimeoutError('uncertain delivery')

    def bridge(self, payload):
        self.calls.append(payload)
        if 'join_url' in payload:
            return {'reply': f'已受理 {MEETING}', 'meeting_id': MEETING, 'accepted': True}
        if payload['command'] == '/会议 关闭自动纪要':
            return {'reply': '自动纪要已关闭。'}
        if self.minutes_status is not None:
            return {'reply': '内部状态正文', 'minutes_status': self.minutes_status, 'meeting_id': MEETING}
        page = payload['command'].split()[-1]
        return {'reply': f'纪要草稿 · {page}/2\n\n测试纪要第{page}部分'}

    def fixture(self, *, trigger='zoom_host_ended', transcript=True, scope='shop-agent',
                failure_reason=None):
        def record(path, value):
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(value).encode()
            path.write_bytes(raw)
            return sha256(raw).hexdigest()

        profile = self.root / 'profiles' / 'shop-agent'
        output = profile / 'meetings' / MEETING
        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=1)).isoformat()
        end = (now + timedelta(minutes=1)).isoformat()
        digest = record(profile / 'authorizations' / (MEETING + '.json'), {
            'meeting_id': MEETING, 'seatalk_request_id': EVENT, 'profile': scope,
            'platform': 'zoom', 'mode': 'listen_only', 'authorized_by': 'Yan',
            'status': 'approved', 'revoked': False, 'allow_seatalk_minutes': True,
            'not_before': start, 'authorized_at': start, 'expires_at': end,
        })
        record(self.root / '.runtime' / 'shop-agent-seatalk' / MEETING / 'state.json', {
            'meeting_id': MEETING, 'phase': 'failed' if failure_reason else 'finished',
            'joined': failure_reason is None, 'join_only': False,
            'authorization_sha256': digest, 'failure_reason': failure_reason,
        })
        if failure_reason:
            return
        record(output / 'meeting-final.json', {'meeting_id': MEETING, 'trigger': trigger,
                                                'authorization_sha256': digest, 'ended_at': now.isoformat()})
        record(output / 'transcript-final.json', {
            'segments': [{'role': 'participant', 'text': '测试会议发言'}] if transcript else [],
        })

    def test_direct_link_routes_only_for_owner_once_across_restarts(self):
        self.assertTrue(self.jobs.handle('stranger', URL, EVENT))
        self.assertTrue(self.jobs.handle('bound', URL, EVENT, direct=False))
        self.assertTrue(self.jobs.handle('bound', URL + '#fragment', EVENT))
        self.assertFalse(self.jobs.handle('bound', f'请看看 {URL}', EVENT))
        self.assertIn('Zoom 链接已省略', sanitize_chat_text(f'请看看 {URL}'))
        self.assertNotIn('synthetic-password', sanitize_chat_text(f'请看看 {URL}'))
        self.assertEqual(self.calls, [])
        self.assertTrue(self.jobs.handle('bound', URL, EVENT))
        self.assertTrue(self.new_jobs().handle('bound', URL, EVENT))
        self.assertEqual(self.calls, [{'join_url': URL, 'request_id': EVENT}])
        self.assertNotIn(b'synthetic-password', (self.runtime / 'zoom.sqlite3').read_bytes())

    def test_host_end_delivers_pages_once_and_resumes_next_page(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture()
        self.jobs.poll()
        self.new_jobs().poll()
        self.new_jobs().poll()
        self.assertEqual(self.sent, [
            ('bound', f'已受理 {MEETING}'),
            ('bound', '纪要草稿 · 1/2\n\n测试纪要第1部分'),
            ('bound', '纪要草稿 · 2/2\n\n测试纪要第2部分'),
        ])
        self.assertEqual(len(self.calls), 3)

    def test_minutes_notices_send_once_across_restarts_and_do_not_consume_pages(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture()

        self.minutes_status = 'awaiting_authorization'
        self.jobs.poll()
        self.new_jobs().poll()
        self.assertIn(f'/会议 授权纪要 {MEETING}', self.sent[-1][1])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.updates[-1]['zoom_minutes_status'], 'awaiting_authorization')

        self.minutes_status = 'processing'
        self.new_jobs().poll()
        self.assertIn('正在整理并核对', self.sent[-1][1])
        self.minutes_status = 'needs_review'
        self.new_jobs().poll()
        self.assertIn('待复核', self.sent[-1][1])
        self.new_jobs().poll()
        self.assertEqual(len(self.sent), 4)
        self.assertTrue(all('内部状态正文' not in message for _, message in self.sent))

        with self.jobs.database() as db:
            self.assertEqual(db.execute('SELECT state FROM zoom_jobs').fetchall(), [('accepted',)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM zoom_delivery').fetchone(), (0,))

        self.minutes_status = None
        self.new_jobs().poll()
        self.new_jobs().poll()
        self.new_jobs().poll()
        self.assertEqual(self.sent[4:], [
            ('bound', '纪要草稿 · 1/2\n\n测试纪要第1部分'),
            ('bound', '纪要草稿 · 2/2\n\n测试纪要第2部分'),
        ])
        self.assertEqual(self.updates[-1]['zoom_minutes_status'], 'delivered')

    def test_uncertain_minutes_notice_is_not_retried_and_final_still_delivers(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture()
        self.minutes_status = 'processing'
        self.send_failure = True
        self.jobs.poll()
        self.assertEqual(self.updates[-1]['zoom_last_delivery'], 'send_uncertain')

        self.send_failure = False
        self.new_jobs().poll()
        self.assertEqual(len(self.sent), 2)
        self.minutes_status = None
        self.new_jobs().poll()
        self.new_jobs().poll()
        self.assertEqual(len(self.sent), 4)

    def test_minutes_notice_must_belong_to_this_meeting(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture()
        self.jobs.bridge = lambda payload: {'reply': '测试提示', 'minutes_status': 'processing',
                                            'meeting_id': 'other-meeting'}
        self.jobs.poll()
        self.assertEqual(self.sent, [('bound', f'已受理 {MEETING}')])
        self.assertEqual(self.updates[-1], {'zoom_last_delivery': 'not_ready'})

    def test_only_bound_direct_owner_can_close_auto_minutes_without_a_meeting_id(self):
        command = '/会议 关闭自动纪要'
        self.jobs.handle_command('bound', command)
        self.jobs.handle_command('stranger', command, direct=True)
        self.assertTrue(self.jobs.handle('stranger', command, EVENT, direct=True))
        self.assertTrue(self.jobs.handle('bound', command, EVENT, direct=False))
        self.assertTrue(self.jobs.handle('bound', command, 'invalid-event', direct=True))
        self.assertEqual(self.calls, [])
        self.assertTrue(self.jobs.handle('bound', command, EVENT, direct=True))
        self.assertEqual(self.calls, [{'command': command}])
        self.assertEqual(self.sent[-1], ('bound', '自动纪要已关闭。'))

    def test_unknown_join_receipt_is_recovered_without_submitting_again(self):
        def submit_then_timeout(payload):
            self.calls.append(payload)
            self.fixture()
            raise subprocess.TimeoutExpired('bridge', 12)

        self.jobs.bridge = submit_then_timeout
        self.jobs.handle('bound', URL, EVENT)
        restarted = self.new_jobs()
        restarted.handle('bound', URL, EVENT)
        restarted.poll()
        self.assertEqual(len(self.calls), 2)
        self.assertIn('未返回可确认结果', self.sent[0][1])
        self.assertEqual(self.sent[-1], ('bound', '纪要草稿 · 1/2\n\n测试纪要第1部分'))

    def test_unverified_end_and_other_scope_never_fetch_minutes(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture(trigger='other')
        self.jobs.poll()
        self.fixture(scope='shirley')
        self.new_jobs().poll()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.sent), 1)

    def test_empty_transcript_sends_only_one_notice(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture(transcript=False)
        self.jobs.poll()
        self.new_jobs().poll()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('没有收到可用于纪要的发言转录', self.sent[-1][1])

    def test_zoom_rejection_replies_with_specific_reason_without_retrying(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture(failure_reason='zoom_automated_join_blocked')
        self.jobs.poll()
        self.new_jobs().poll()
        self.assertEqual(self.calls, [{'join_url': URL, 'request_id': EVENT}])
        self.assertEqual(self.sent, [
            ('bound', f'已受理 {MEETING}'),
            ('bound', f'{MEETING} · Zoom 提示本场会议不允许自动化 Bot 入会。Shop Agent 未进入会议，未取得转录。'),
        ])

    def test_uncertain_delivery_is_not_retried(self):
        self.jobs.handle('bound', URL, EVENT)
        self.fixture()
        self.send_failure = True
        self.jobs.poll()
        self.new_jobs().poll()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.updates[-1], {'zoom_last_delivery': 'send_uncertain'})

    def test_unconfigured_recall_does_not_stop_seatalk_startup(self):
        marker = self.root / '.runtime' / 'shop-agent-seatalk' / 'recall-pilot-meeting.txt'
        marker.parent.mkdir(parents=True)
        marker.write_text(URL.split('?')[0] + '\n')
        with patch.dict('os.environ', {}, clear=True):
            self.jobs.start_recall()
        self.assertIsNone(self.jobs.recall_pilot)
        self.assertEqual(self.updates[-1], {'zoom_recall_pilot': 'not_ready'})


if __name__ == '__main__':
    unittest.main()
