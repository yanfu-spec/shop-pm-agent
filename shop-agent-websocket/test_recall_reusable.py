from concurrent.futures import ThreadPoolExecutor
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest

from recall_client import RecallError
from recall_pilot import RecallPilot, UNCONFIRMED_CALL_SECONDS


URL = 'https://example.zoom.us/j/12345678901'
FIRST = 'a' * 64
SECOND = 'b' * 64
THIRD = 'c' * 64


def meeting_id(event):
    return 'link-' + event[:20]


class FakeRecall:
    def __init__(self):
        self.submissions = []
        self.create = None
        self.leave = None

    def create_bot(self, url, _name, metadata):
        self.submissions.append((url, metadata))
        return self.create() if self.create else 'bot-' + str(len(self.submissions))

    def leave_bot(self, _bot_id):
        if self.leave:
            self.leave()


class RecallReusableTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = temporary.name
        self.now = 1_750_000_000
        self.client = FakeRecall()
        self.outcomes = []

    def pilot(self, *, reusable=True):
        return RecallPilot(self.runtime, self.client, URL,
                           lambda _, event: {'accepted': True, 'reply': 'prepared', 'meeting_id': meeting_id(event)},
                           lambda identifier, result: self.outcomes.append((identifier, result)),
                           clock=lambda: self.now, reusable=reusable)

    def event(self, bot, kind='bot.fatal', message='synthetic-terminal'):
        return SimpleNamespace(event_type=kind, bot_id=bot, transcript_id=None, ended_reason=None,
                               event_time=self.now, message_id=message)

    def test_terminal_case_allows_new_event_but_not_duplicate_or_late_old_callback(self):
        pilot = self.pilot()
        self.assertTrue(pilot.submit(URL, FIRST)['accepted'])
        self.assertFalse(pilot.submit(URL, SECOND)['accepted'])
        self.now += 15
        self.assertTrue(pilot.receive(self.event('bot-1')))
        pilot.advance(meeting_id(FIRST))
        self.assertEqual(pilot.job(meeting_id(FIRST))['phase'], 'failed')
        self.assertFalse(pilot.submit(URL, FIRST)['accepted'])
        self.assertFalse(pilot.submit(URL, SECOND)['accepted'])

        def bind_new_bot():
            self.assertFalse(pilot.receive(self.event('bot-1', 'bot.in_call_recording', 'late-old-bot')))
            self.assertTrue(pilot.receive(self.event('bot-2', 'bot.in_call_recording', 'early-new-bot')))
            return 'bot-2'

        self.client.create = bind_new_bot
        self.assertTrue(pilot.submit(URL, THIRD)['accepted'])
        pilot.advance(meeting_id(THIRD))
        self.assertEqual(pilot.job(meeting_id(THIRD))['phase'], 'joined')
        self.assertEqual(len(self.client.submissions), 2)

    def test_different_processes_cannot_reserve_concurrent_cases_for_same_scope(self):
        first, second = self.pilot(), self.pilot()
        started, release = Event(), Event()

        def wait_for_second_submission():
            started.set()
            if not release.wait(5):
                raise TimeoutError('Second reservation was not attempted')
            return 'bot-1'

        self.client.create = wait_for_second_submission
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(first.submit, URL, FIRST)
            try:
                self.assertTrue(started.wait(3))
                self.assertFalse(second.submit(URL, SECOND)['accepted'])
            finally:
                release.set()
            self.assertTrue(result.result(timeout=2)['accepted'])
        self.assertEqual(len(self.client.submissions), 1)

    def test_uncertain_create_survives_restart_and_replay_until_cooldown(self):
        def timeout():
            raise TimeoutError('synthetic ambiguous Create')

        self.client.create = timeout
        self.assertFalse(self.pilot().submit(URL, FIRST)['accepted'])
        self.assertEqual(self.outcomes[-1][1]['failure_reason'], 'recall_submission_unconfirmed')
        self.client.create = None
        self.now += UNCONFIRMED_CALL_SECONDS - 1
        pilot = self.pilot()
        self.assertIn('保护期', pilot.submit(URL, SECOND)['reply'])
        self.now += 1
        self.assertFalse(pilot.submit(URL, FIRST)['accepted'])
        self.assertFalse(pilot.submit(URL, SECOND)['accepted'])
        self.assertTrue(pilot.submit(URL, THIRD)['accepted'])
        self.assertEqual(len(self.client.submissions), 2)

    def test_definite_create_rejection_releases_scope_and_uncertain_leave_does_not(self):
        def rejected():
            raise RecallError('synthetic forbidden', status_code=403)

        def timeout():
            raise TimeoutError('synthetic ambiguous leave')

        pilot = self.pilot()
        self.client.create = rejected
        self.assertFalse(pilot.submit(URL, FIRST)['accepted'])
        self.assertEqual(self.outcomes[-1][1]['failure_reason'], 'recall_submission_rejected')
        self.client.create = None
        self.assertTrue(pilot.submit(URL, SECOND)['accepted'])
        self.client.leave = timeout
        self.assertIn('退会未获确认', pilot.command('/会议 退会 ' + meeting_id(SECOND))['reply'])
        self.assertIn('保护期', pilot.submit(URL, THIRD)['reply'])
        self.assertEqual(len(self.client.submissions), 2)

    def test_legacy_unique_scope_migration_preserves_history_and_one_run_default(self):
        from hashlib import sha256
        from pathlib import Path

        db_path = Path(self.runtime) / 'recall-pilot.sqlite3'
        scope = sha256(b'example.zoom.us//j/12345678901').hexdigest()
        with sqlite3.connect(db_path) as db:
            db.executescript('''
                CREATE TABLE pilot_jobs (meeting_id TEXT PRIMARY KEY, scope TEXT NOT NULL UNIQUE,
                    bot_id TEXT UNIQUE, started REAL NOT NULL, phase TEXT NOT NULL,
                    joined INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    retry_after REAL NOT NULL DEFAULT 0);
                CREATE TABLE pilot_events (message_id TEXT PRIMARY KEY, bot_id TEXT NOT NULL,
                    type TEXT NOT NULL, occurred REAL NOT NULL, reason TEXT, transcript_id TEXT);
            ''')
            db.execute('INSERT INTO pilot_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (meeting_id(FIRST), scope, 'legacy-bot', self.now - 12, 'finished', 1, 2, 11))
            db.execute('INSERT INTO pilot_events VALUES (?, ?, ?, ?, ?, ?)',
                       ('legacy-event', 'legacy-bot', 'transcript.done', self.now - 3, None, 'legacy-transcript'))
        first = self.pilot(reusable=False)
        self.assertFalse(first.submit(URL, SECOND)['accepted'])
        second = self.pilot()
        self.assertTrue(second.submit(URL, SECOND)['accepted'])
        self.assertEqual(second.job(meeting_id(FIRST))['attempts'], 2)
        with second.database() as db:
            row = db.execute('SELECT transcript_id FROM pilot_events WHERE message_id = ?', ('legacy-event',)).fetchone()
            self.assertEqual(row['transcript_id'], 'legacy-transcript')
        self.assertTrue(self.pilot().owns(meeting_id(FIRST)))
