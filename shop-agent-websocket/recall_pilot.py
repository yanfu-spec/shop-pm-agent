"""Run one approved Zoom meeting through Recall's signed status events."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from integrations.seatalk.direct_link.meeting_commands import (
        EVENT_FINGERPRINT, canonical_command, zoom_join_url,
    )
finally:
    sys.path.pop(0)


DISPLAY_NAME = 'Shop PM Agent'
MAX_SESSION_SECONDS = 30 * 60
UNCONFIRMED_CALL_SECONDS = 45 * 60
FINALIZE_GRACE_SECONDS = 2 * 60
TRANSCRIPT_RETRY_SECONDS = 15
TRANSCRIPT_ATTEMPTS = 3
JOIN_PATH = re.compile(r'/(?:j|wc/join)/([0-9]{1,20})/?\Z')
ACTIVE = {'preparing', 'creating', 'accepted', 'joined'}
OCCUPIED_SCOPE = "phase IN ('preparing', 'creating', 'accepted', 'joined') OR hold_until > 0"
CREATE_JOBS = '''
    CREATE TABLE IF NOT EXISTS pilot_jobs (
        meeting_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        bot_id TEXT UNIQUE,
        started REAL NOT NULL,
        phase TEXT NOT NULL,
        joined INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        retry_after REAL NOT NULL DEFAULT 0,
        hold_until REAL NOT NULL DEFAULT 0
    )
'''
EVENT_TYPES = {
    'bot.in_waiting_room', 'bot.in_call_recording', 'bot.call_ended',
    'bot.fatal', 'bot.recording_permission_denied', 'recording.failed',
    'transcript.done', 'transcript.failed',
}
FAILED_EVENTS = {'bot.fatal', 'bot.recording_permission_denied', 'recording.failed', 'transcript.failed'}
HOST_ENDED = 'call_ended_by_host'


def meeting_key(url):
    if not isinstance(url, str) or zoom_join_url(url) is None:
        return None
    parsed = urlsplit(url)
    match = JOIN_PATH.fullmatch(parsed.path)
    if match is None:
        return None
    return parsed.hostname, '/j/' + match.group(1)


def epoch(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError('Recall timestamp requires a time zone')
        return value.timestamp()
    return float(value)


class RecallPilot:
    def __init__(self, runtime, client, meeting_url, prepare, finish, *, clock=time.time, reusable=False):
        self.key = meeting_key(meeting_url)
        if self.key is None or '?' in meeting_url:
            raise ValueError('Configure one Zoom /j/ meeting link without a query')
        self.scope = hashlib.sha256('/'.join(self.key).encode()).hexdigest()
        runtime = Path(runtime)
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = runtime / 'recall-pilot.sqlite3'
        self.client = client
        self.prepare = prepare
        self.finish = finish
        self.clock = clock
        self.reusable = reusable
        self.lock = threading.RLock()
        self.initialize_database()

    def initialize_database(self):
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(pilot_jobs)')}
            if columns and 'hold_until' not in columns:
                db.execute('ALTER TABLE pilot_jobs RENAME TO pilot_jobs_legacy')
                db.execute(CREATE_JOBS)
                # The old rows did not record whether a failed Create or exit had reached Recall.
                db.execute('''
                    INSERT INTO pilot_jobs
                    SELECT meeting_id, scope, bot_id, started,
                           CASE WHEN phase = 'preparing' AND bot_id IS NULL THEN 'creating' ELSE phase END,
                           joined, attempts, retry_after,
                           CASE WHEN phase IN ('failed', 'cancelled', 'expired') THEN started + ? ELSE 0 END
                    FROM pilot_jobs_legacy
                ''', (UNCONFIRMED_CALL_SECONDS,))
                db.execute('DROP TABLE pilot_jobs_legacy')
            else:
                db.execute(CREATE_JOBS)
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS pilot_jobs_active_scope ON pilot_jobs (scope) '
                       f'WHERE {OCCUPIED_SCOPE}')
            db.execute('''
                CREATE TABLE IF NOT EXISTS pilot_events (
                    message_id TEXT PRIMARY KEY,
                    bot_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    occurred REAL NOT NULL,
                    reason TEXT,
                    transcript_id TEXT
                )
            ''')
            db.execute('CREATE INDEX IF NOT EXISTS pilot_events_bot ON pilot_events (bot_id, occurred)')

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def now(self):
        return epoch(self.clock())

    def matches(self, url):
        return meeting_key(url) == self.key

    def job(self, meeting_id):
        with self.database() as db:
            return db.execute('SELECT * FROM pilot_jobs WHERE meeting_id = ? AND scope = ?',
                              (meeting_id, self.scope)).fetchone()

    def owns(self, meeting_id):
        return self.job(meeting_id) is not None

    def reserve(self, meeting_id):
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            now = self.now()
            if self.reusable:
                db.execute('UPDATE pilot_jobs SET hold_until = 0 WHERE scope = ? AND hold_until > 0 '
                           'AND hold_until <= ?', (self.scope, now))
                occupied = db.execute(f'SELECT hold_until FROM pilot_jobs WHERE scope = ? AND ({OCCUPIED_SCOPE})',
                                      (self.scope,)).fetchone()
            else:
                occupied = db.execute('SELECT hold_until FROM pilot_jobs WHERE scope = ? LIMIT 1',
                                      (self.scope,)).fetchone()
            phase = 'preparing' if occupied is None else 'rejected'
            if occupied is None or self.reusable:
                inserted = db.execute('INSERT OR IGNORE INTO pilot_jobs (meeting_id, scope, started, phase) '
                                      'VALUES (?, ?, ?, ?)', (meeting_id, self.scope, now, phase)).rowcount
                if inserted and occupied is None:
                    return None
            if not self.reusable:
                return '本次 Zoom 试点已有入会请求。'
            if occupied is not None and occupied['hold_until'] > now:
                return '上一次 Recall.ai 入会或退会未获确认。请等该请求的保护期结束后重新发送链接。'
            if occupied is not None:
                return '这场 Zoom 已有一个入会任务。该任务结束后，可以发送一条新消息。'
            return '这条入会请求已处理。请通过状态命令核对。'

    def submit(self, url, event_hash):
        if not self.matches(url) or not isinstance(event_hash, str) or not EVENT_FINGERPRINT.fullmatch(event_hash):
            raise ValueError('Recall trial meeting is outside its configured scope')
        meeting_id = 'link-' + event_hash[:20]
        with self.lock:
            blocked = self.reserve(meeting_id)
            if blocked is not None:
                return {'meeting_id': meeting_id, 'accepted': False, 'reply': blocked}
            try:
                prepared = self.prepare(url, event_hash)
                if (not isinstance(prepared, dict) or prepared.get('meeting_id') not in (meeting_id, None)
                        or type(prepared.get('accepted')) is not bool or not isinstance(prepared.get('reply'), str)
                        or (prepared['accepted'] and prepared.get('meeting_id') != meeting_id)):
                    raise ValueError('Recall trial preparation was not confirmed')
            except Exception:
                self.mark(meeting_id, 'failed', False)
                raise
            if not prepared['accepted']:
                self.mark(meeting_id, 'rejected', False)
                return prepared

            self.mark(meeting_id, 'creating', False)
            try:
                parsed = urlsplit(url)
                join_url = urlunsplit(('https', self.key[0], self.key[1], parsed.query, ''))
                bot_id = self.client.create_bot(join_url, DISPLAY_NAME, {'shop_agent_request_id': event_hash})
                if not isinstance(bot_id, str) or not bot_id:
                    raise ValueError('Recall returned no bot reference')
            except Exception as error:
                status = getattr(error, 'status_code', None)
                if isinstance(status, int) and 400 <= status < 500 and status not in {408, 409}:
                    self.persist(meeting_id, 'failed', False, failure_reason='recall_submission_rejected')
                    return {**prepared, 'accepted': False, 'reply': f'{meeting_id} · Recall.ai 拒绝了入会请求。'}
                # A timed-out request can leave an untracked Bot, so a new SeaTalk event must wait too.
                self.persist(meeting_id, 'failed', False, hold_until=self.now() + UNCONFIRMED_CALL_SECONDS,
                             failure_reason='recall_submission_unconfirmed')
                return {**prepared, 'accepted': False, 'reply': f'{meeting_id} · Recall.ai 入会请求未获确认。'}
            with self.database() as db:
                db.execute('UPDATE pilot_jobs SET bot_id = ?, phase = ? WHERE meeting_id = ?',
                           (bot_id, 'accepted', meeting_id))
                db.execute('DELETE FROM pilot_events WHERE bot_id NOT IN '
                           '(SELECT bot_id FROM pilot_jobs WHERE bot_id IS NOT NULL) '
                           'AND NOT EXISTS (SELECT 1 FROM pilot_jobs WHERE phase = ?)', ('creating',))
            return {**prepared, 'reply': f'{meeting_id} · Recall.ai 已受理入会请求，正在等待 Zoom 放行。'}

    def receive(self, event):
        if event.event_type not in EVENT_TYPES:
            return False
        try:
            occurred = epoch(event.event_time)
        except (TypeError, ValueError, OverflowError):
            return False
        if not event.bot_id or not event.message_id:
            return False
        # The first callbacks can be delivered before create_bot returns its bot ID.
        with self.database() as db:
            return bool(db.execute(
                'INSERT OR IGNORE INTO pilot_events SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS '
                '(SELECT 1 FROM pilot_jobs WHERE scope = ? AND started <= ? '
                "AND ((bot_id = ? AND phase IN ('accepted', 'joined')) OR "
                "(phase = 'creating' AND NOT EXISTS (SELECT 1 FROM pilot_jobs WHERE bot_id = ?))))",
                (event.message_id, event.bot_id, event.event_type, occurred,
                 event.ended_reason, event.transcript_id, self.scope, occurred, event.bot_id, event.bot_id),
            ).rowcount)

    def mark(self, meeting_id, phase, joined, hold_until=0):
        with self.database() as db:
            db.execute('UPDATE pilot_jobs SET phase = ?, joined = ?, hold_until = ? WHERE meeting_id = ?',
                       (phase, int(joined), hold_until, meeting_id))

    def persist(self, meeting_id, phase, joined, *, hold_until=0, **data):
        result = self.finish(meeting_id, {'phase': phase, 'joined': joined, **data})
        if result is False or (isinstance(result, dict)
                               and (result.get('accepted') is False or result.get('ok') is False)):
            raise ValueError('Recall trial outcome was not saved')
        self.mark(meeting_id, phase, joined, hold_until)

    def leave(self, job):
        if job['bot_id'] is None:
            return True
        try:
            self.client.leave_bot(job['bot_id'])
            return True
        except Exception as error:
            return getattr(error, 'status_code', None) == 404

    def command(self, command):
        parts = canonical_command(command).split()
        if len(parts) != 3 or parts[1] not in {'状态', '退会'}:
            return None
        action, meeting_id = parts[1:]
        with self.lock:
            job = self.job(meeting_id)
            if job is None or job['phase'] not in ACTIVE:
                return None
            if action == '状态':
                if job['bot_id'] is None:
                    state = 'Recall.ai 入会请求尚未获确认'
                else:
                    state = '已入会，正在静音代听' if job['joined'] else '已受理，尚未确认静音入会'
                return {'reply': f'{meeting_id} · {state}。'}
            if job['bot_id'] is None:
                return {'reply': f'{meeting_id} · Recall.ai 尚未确认 Bot，暂时无法验证退会。'}
            confirmed = self.leave(job)
            self.persist(meeting_id, 'cancelled', bool(job['joined']),
                         hold_until=0 if confirmed else job['started'] + UNCONFIRMED_CALL_SECONDS)
            reply = '已停止本场旁听。' if confirmed else '已停止发送本场纪要，Recall 退会未获确认。'
            return {'reply': f'{meeting_id} · {reply}'}

    def advance(self, meeting_id):
        with self.lock:
            job = self.job(meeting_id)
            if job is None or job['phase'] not in ACTIVE:
                return
            now = self.now()
            if job['phase'] == 'creating':
                if now >= job['started'] + UNCONFIRMED_CALL_SECONDS:
                    self.persist(meeting_id, 'failed', False, failure_reason='recall_submission_unconfirmed')
                return
            deadline = job['started'] + MAX_SESSION_SECONDS
            with self.database() as db:
                events = db.execute('SELECT * FROM pilot_events WHERE bot_id = ? AND occurred >= ? '
                                    'AND occurred <= ? ORDER BY occurred',
                                    (job['bot_id'], job['started'], now)).fetchall()
            recording = next((row for row in events if row['type'] == 'bot.in_call_recording'), None)
            call_end = next((row for row in events if row['type'] == 'bot.call_ended'), None)
            joined = bool(job['joined']) or bool(recording and recording['occurred'] < deadline
                                                 and (call_end is None or recording['occurred'] <= call_end['occurred']))
            failure = next((row for row in events if row['type'] in FAILED_EVENTS), None)
            if failure or (call_end and call_end['reason'] != HOST_ENDED):
                confirmed = call_end is not None or failure['type'] == 'bot.fatal' or self.leave(job)
                reason = 'recall_meeting_incomplete'
                if failure and failure['type'] == 'bot.recording_permission_denied':
                    reason = 'recall_recording_denied'
                self.persist(meeting_id, 'failed', joined, failure_reason=reason,
                             hold_until=0 if confirmed else job['started'] + UNCONFIRMED_CALL_SECONDS)
                return

            transcript = next((row for row in events if row['type'] == 'transcript.done' and row['transcript_id']), None)
            if joined and call_end and call_end['occurred'] < deadline and transcript:
                self.complete(job, call_end, transcript, now)
                return
            if now >= deadline:
                # The call ended within the authorized window, but its final events can arrive later.
                if call_end and call_end['occurred'] < deadline and now < deadline + FINALIZE_GRACE_SECONDS:
                    return
                confirmed = call_end is not None or self.leave(job)
                self.persist(meeting_id, 'expired', joined,
                             hold_until=0 if confirmed else job['started'] + UNCONFIRMED_CALL_SECONDS)
            elif joined and not job['joined']:
                self.persist(meeting_id, 'joined', True)

    def complete(self, job, call_end, transcript, now):
        meeting_id = job['meeting_id']
        if now < job['retry_after']:
            return
        try:
            segments = self.client.fetch_transcript(transcript['transcript_id'])
        except Exception:
            attempts = job['attempts'] + 1
            if attempts < TRANSCRIPT_ATTEMPTS:
                with self.database() as db:
                    db.execute('UPDATE pilot_jobs SET attempts = ?, retry_after = ? WHERE meeting_id = ?',
                               (attempts, now + TRANSCRIPT_RETRY_SECONDS, meeting_id))
                return
            self.persist(meeting_id, 'failed', True, failure_reason='recall_transcript_unavailable')
            return
        ended_at = datetime.fromtimestamp(call_end['occurred'], timezone.utc).isoformat()
        self.persist(meeting_id, 'finished', True, ended_at=ended_at, segments=segments)
