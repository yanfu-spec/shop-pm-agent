"""Route the owner's Zoom links and return finalized minutes through SeaTalk."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
try:
    from integrations.seatalk.direct_link.meeting_commands import (
        EMBEDDED_ZOOM_URL, EVENT_FINGERPRINT, ZOOM_LINK_HELP, canonical_command,
        is_meeting_message, standalone_zoom_link, zoom_join_url,
    )
finally:
    sys.path.pop(0)

PAGES_HEADER = re.compile(r'^纪要草稿 · ([1-9][0-9]*)/([1-9][0-9]*)\n\n')
MINUTES_NOTICES = {
    'awaiting_authorization': ('主持人已结束会议，转录已保存。'
                               '如同意将本场脱敏转录发给公司 Codex 服务生成纪要，'
                               '请发送「/会议 授权纪要 {meeting_id}」。'),
    'processing': '主持人已结束会议，正在整理并核对本场纪要。',
    'needs_review': '本场转录已保存，纪要待复核。可发送「/会议 纪要 {meeting_id}」查询。',
}
ACCESS_CODE = re.compile(
    r'(?i)(?:(?:zoom\s*)?(?:passcode|password|pwd)\s*[:=]\s*|会议(?:密码|口令)\s*(?:是|为|[:：])\s*)[^\s,;，。；]+'
)
HELP = ('请在 Shop Agent 私聊单独发送完整的 Zoom 入会链接。'
        '我会尝试静音旁听，并在主持人结束后把本场纪要发给你。\n'
        '查看状态：/会议 状态 <编号>\n停止旁听：/会议 退会 <编号>\n'
        '授权整理本场纪要：/会议 授权纪要 <编号>\n'
        '关闭自动纪要：/会议 关闭自动纪要\n'
        '查看纪要：/会议 纪要 <编号> [页码]')
BRIDGE_ERROR = '会议服务暂未返回可确认结果。'


def is_zoom_input(content):
    return is_meeting_message(content) or standalone_zoom_link(content)


def sanitize_chat_text(content):
    """Keep Zoom access material out of the ordinary chat model and its context."""
    return ACCESS_CODE.sub('[会议口令已省略]', EMBEDDED_ZOOM_URL.sub('[Zoom 链接已省略]', content))


def read_file(path, limit):
    if path.resolve() != path:
        raise ValueError('Unexpected meeting artifact path')
    if not path.is_file():
        raise FileNotFoundError('Meeting artifact is not ready')
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Oversized meeting artifact')
    return raw


def read_record(path, limit):
    value = json.loads(read_file(path, limit))
    if not isinstance(value, dict):
        raise ValueError('Unexpected meeting artifact')
    return value


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Meeting timestamp lacks timezone')
    return parsed


class ZoomJobs:
    def __init__(self, runtime, send_text, owner_matches, update_status, *,
                 meeting_root=PROJECT_ROOT, bridge=None):
        self.runtime = Path(runtime)
        self.meeting_root = Path(meeting_root).resolve()
        self.send_text = send_text
        self.owner_matches = owner_matches
        self.update_status = update_status
        self.bridge = bridge if bridge is not None else self.run_bridge
        self.recall_pilot = None
        self.recall_webhook = None
        self.next_poll = 0
        with self.database() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS zoom_jobs (
                    meeting_id TEXT PRIMARY KEY,
                    event_hash TEXT NOT NULL UNIQUE,
                    owner TEXT NOT NULL,
                    state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS zoom_delivery (
                    meeting_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    total INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    PRIMARY KEY (meeting_id, page)
                );
                CREATE TABLE IF NOT EXISTS zoom_minutes_notices (
                    meeting_id TEXT NOT NULL,
                    notice TEXT NOT NULL,
                    state TEXT NOT NULL,
                    PRIMARY KEY (meeting_id, notice)
                );
            ''')

    @contextmanager
    def database(self):
        # These values never contain the meeting URL, passcode, transcript or minutes.
        path = self.runtime / 'zoom.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            yield db

    def run_bridge(self, payload):
        launcher = self.meeting_root / 'scripts' / 'shirley_bot_meeting.sh'
        command = ['/bin/bash', str(launcher), '--profile', 'shop-agent', '--command']
        if 'recall_outcome' in payload:
            command.append('--recall-outcome')
        result = subprocess.run(command,
                                input=json.dumps(payload, ensure_ascii=False) + '\n',
                                cwd=self.meeting_root, capture_output=True, text=True, timeout=12)
        if result.returncode or len(result.stdout) > 20000:
            raise ValueError('Meeting service unavailable')
        return json.loads(result.stdout)

    def start_recall(self):
        meeting_url = os.environ.get('SHOP_AGENT_RECALL_MEETING')
        if not meeting_url:
            try:
                marker = self.meeting_root / '.runtime' / 'shop-agent-seatalk' / 'recall-pilot-meeting.txt'
                meeting_url = read_file(marker, 2048).decode('utf-8').strip()
            except FileNotFoundError:
                return
            except (OSError, ValueError):
                self.update_status(zoom_recall_pilot='not_ready')
                return
        from recall_client import RecallClient, RecallError
        from recall_pilot import RecallPilot
        from recall_webhook import RecallWebhook

        try:
            client = RecallClient(os.environ.get('RECALL_API_KEY'), os.environ.get('RECALL_REGION'))
            pilot = RecallPilot(self.runtime, client, meeting_url, self.prepare_recall, self.finish_recall)
            port = int(os.environ.get('SHOP_AGENT_RECALL_PORT', '8260'))
            if not 1024 <= port <= 65535:
                raise ValueError('Invalid Recall pilot port')
            self.recall_webhook = RecallWebhook(
                pilot.receive, port, workspace_secret=os.environ.get('RECALL_WORKSPACE_VERIFICATION_SECRET'),
                svix_secret=os.environ.get('RECALL_SVIX_WEBHOOK_SECRET'))
        except (OSError, ValueError, RecallError, sqlite3.Error):
            self.update_status(zoom_recall_pilot='not_ready')
            return
        self.recall_pilot = pilot
        self.update_status(zoom_recall_pilot='ready')

    def close(self):
        if self.recall_webhook is not None:
            self.recall_webhook.close()

    def prepare_recall(self, url, event_hash):
        return self.bridge({'join_url': url, 'request_id': event_hash, 'recall': True})

    def finish_recall(self, meeting_id, outcome):
        result = self.bridge({'meeting_id': meeting_id, 'recall_outcome': outcome})
        if not isinstance(result, dict) or result.get('accepted') is not True:
            raise ValueError('The meeting bridge did not save the Recall outcome')

    def reply(self, owner, text):
        if not self.owner_matches(owner):
            return False
        try:
            return self.send_text(owner, sanitize_chat_text(text)) is not False
        except Exception:
            self.update_status(zoom_last_delivery='send_uncertain')
            return False
    def call(self, payload):
        response = None
        if self.recall_pilot is not None:
            if 'join_url' in payload and self.recall_pilot.matches(payload['join_url']):
                response = self.recall_pilot.submit(payload['join_url'], payload['request_id'])
            elif 'command' in payload:
                response = self.recall_pilot.command(payload['command'])
        if response is None:
            response = self.bridge(payload)
        text = response.get('reply') if isinstance(response, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > 3300:
            raise ValueError('Invalid meeting service response')
        return response

    def handle(self, owner_code, content, event_hash, *, direct=True):
        if not is_zoom_input(content):
            return False
        if not self.owner_matches(owner_code):
            return True
        if not direct or not isinstance(event_hash, str) or not EVENT_FINGERPRINT.fullmatch(event_hash):
            self.reply(owner_code, HELP)
        elif is_meeting_message(content):
            self.handle_command(owner_code, content, direct=direct)
        else:
            url = zoom_join_url(content)
            if url is None:
                self.reply(owner_code, ZOOM_LINK_HELP)
            else:
                self.submit(owner_code, url, event_hash)
        return True

    def handle_command(self, owner, content, *, direct=False):
        if not direct or not self.owner_matches(owner):
            return
        command = canonical_command(content)
        parts = command.split()
        if command != '/会议 关闭自动纪要':
            if len(parts) < 3 or parts[1] == '加入':
                self.reply(owner, HELP)
                return
            meeting_id = parts[2]
            with self.database() as db:
                row = db.execute('SELECT owner FROM zoom_jobs WHERE meeting_id = ?', (meeting_id,)).fetchone()
            if row is None or row[0] != owner:
                self.reply(owner, '这个编号在你的 Shop Agent 私聊中没有对应的会议任务。')
                return
        try:
            response = self.call({'command': command})['reply']
        except (OSError, ValueError, subprocess.SubprocessError):
            response = BRIDGE_ERROR
        self.reply(owner, response)

    def submit(self, owner, url, event_hash):
        meeting_id = 'link-' + event_hash[:20]
        with self.database() as db:
            inserted = db.execute('INSERT OR IGNORE INTO zoom_jobs VALUES (?, ?, ?, ?)',
                                  (meeting_id, event_hash, owner, 'pending')).rowcount
        if not inserted:
            return  # Duplicate callback, including callbacks arriving after a process restart.
        try:
            result = self.call({'join_url': url, 'request_id': event_hash})
            if result.get('meeting_id') not in (meeting_id, None):
                raise ValueError('Unexpected meeting ID')
            if result.get('accepted') is True and result.get('meeting_id') != meeting_id:
                raise ValueError('Accepted meeting has no matching ID')
            if type(result.get('accepted')) is not bool:
                raise ValueError('Unconfirmed meeting submission')
            self.set_state(meeting_id, 'accepted' if result['accepted'] else 'rejected')
            response = result['reply'].replace(url, '[Zoom 链接已省略]')
        except (OSError, ValueError, subprocess.SubprocessError):
            # A request may already have reached the service. Poll by its fixed ID,
            # but do not submit the URL again after an uncertain result.
            response = f'{BRIDGE_ERROR} 可发送「/会议 状态 {meeting_id}」核对。'
        self.reply(owner, response)

    def set_state(self, meeting_id, state):
        with self.database() as db:
            db.execute('UPDATE zoom_jobs SET state = ? WHERE meeting_id = ?', (state, meeting_id))

    def poll(self):
        now = time.monotonic()
        if now < self.next_poll:
            return
        self.next_poll = now + 3
        with self.database() as db:
            jobs = db.execute("SELECT meeting_id, event_hash, owner FROM zoom_jobs "
                              "WHERE state IN ('accepted', 'pending') ORDER BY rowid").fetchall()
        for meeting_id, event_hash, owner in jobs:
            if not self.owner_matches(owner):
                continue
            try:
                if self.recall_pilot is not None and self.recall_pilot.owns(meeting_id):
                    self.recall_pilot.advance(meeting_id)
                self.poll_job(meeting_id, event_hash, owner)
            except FileNotFoundError:
                continue  # The request may still be preparing or may not have been started.
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
                self.update_status(zoom_last_delivery='not_ready')

    def poll_job(self, meeting_id, event_hash, owner):
        profile = self.meeting_root / 'profiles' / 'shop-agent'
        output = profile / 'meetings' / meeting_id
        state = read_record(self.meeting_root / '.runtime' / 'shop-agent-seatalk'
                            / meeting_id / 'state.json', 8192)
        phase = state.get('phase')
        if state.get('meeting_id') != meeting_id or phase not in {'finished', 'expired', 'cancelled', 'failed'}:
            return
        raw = read_file(profile / 'authorizations' / f'{meeting_id}.json', 32768)
        digest = hashlib.sha256(raw).hexdigest()
        auth = json.loads(raw)
        if (digest != state.get('authorization_sha256') or auth.get('profile') != 'shop-agent'
                or auth.get('seatalk_request_id') != event_hash or auth.get('meeting_id') != meeting_id
                or auth.get('platform') != 'zoom' or auth.get('mode') != 'listen_only'
                or auth.get('authorized_by') != 'Yan' or auth.get('status') != 'approved'
                or auth.get('revoked') is not False or auth.get('allow_seatalk_minutes') is not True):
            return
        if phase != 'finished' or state.get('joined') is not True or state.get('join_only') is not False:
            self.notify_end(meeting_id, owner, self.failure_message(state))
            return
        try:
            marker = read_record(output / 'meeting-final.json', 4096)
        except FileNotFoundError:
            self.notify_end(meeting_id, owner, '未确认由主持人结束，纪要没有自动发送。'
                            f'可发送「/会议 纪要 {meeting_id}」查看已保存的内容。')
            return
        if (marker.get('trigger') != 'zoom_host_ended' or marker.get('meeting_id') != meeting_id
                or marker.get('authorization_sha256') != digest):
            return
        ended = timestamp(marker['ended_at'])
        if not (timestamp(auth['authorized_at']) <= ended <= datetime.now(timezone.utc)
                and timestamp(auth['not_before']) <= ended < timestamp(auth['expires_at'])):
            return
        transcript = read_record(output / 'transcript-final.json', 8 * 1024 * 1024)
        if not any(isinstance(segment, dict) and segment.get('role') == 'participant'
                   and isinstance(segment.get('text'), str) and segment['text'].strip()
                   for segment in transcript.get('segments', [])):
            self.notify_end(meeting_id, owner, '主持人已结束会议，但没有收到可用于纪要的发言转录。')
            return
        self.deliver_next_page(meeting_id, owner)

    @staticmethod
    def failure_message(state):
        if state.get('phase') == 'cancelled':
            return '本场旁听已停止，未自动发送纪要。'
        if state.get('phase') == 'expired':
            return '本场旁听授权到期，未确认主持人结束。'
        reasons = {
            'zoom_sign_in_required': 'Zoom 要求登录，Shop Agent 未能入会。',
            'zoom_automated_join_blocked': 'Zoom 提示本场会议不允许自动化 Bot 入会。Shop Agent 未进入会议，未取得转录。',
            'zoom_join_timeout': '等待 Zoom 入会超时，未生成纪要。',
            'zoom_audio_unavailable': 'Zoom 未确认已接通电脑音频并静音，未生成纪要。',
            'service_unavailable': '本机 Zoom 服务不可用，未生成纪要。',
            'recall_recording_denied': 'Zoom 未允许 Recall.ai 录制，未生成纪要。',
            'recall_transcript_unavailable': 'Recall.ai 未能提供转录，未生成纪要。',
            'recall_meeting_incomplete': 'Recall.ai 旁听未完成，未生成可自动发送的纪要。',
            'recall_submission_unconfirmed': 'Recall.ai 入会请求未获确认，可在其工作区查看。',
            'recall_submission_rejected': 'Recall.ai 拒绝了这次派会请求，可在其工作区核对权限和配额。',
        }
        return reasons.get(state.get('failure_reason'), '本场旁听未完成，未生成可自动发送的纪要。')

    def notify_end(self, meeting_id, owner, text):
        self.deliver_once(meeting_id, owner, 0, 0, f'{meeting_id} · {text}')
        self.set_state(meeting_id, 'closed')

    def notify_minutes_status(self, meeting_id, owner, notice):
        if not self.owner_matches(owner):
            return
        with self.database() as db:
            claimed = db.execute('INSERT OR IGNORE INTO zoom_minutes_notices VALUES (?, ?, ?)',
                                 (meeting_id, notice, 'sending')).rowcount
        if not claimed:
            return
        text = MINUTES_NOTICES[notice].format(meeting_id=meeting_id)
        sent = self.reply(owner, f'{meeting_id} · {text}')
        status = 'sent' if sent else 'send_uncertain'
        with self.database() as db:
            db.execute('UPDATE zoom_minutes_notices SET state = ? WHERE meeting_id = ? AND notice = ?',
                       (status, meeting_id, notice))
        self.update_status(zoom_minutes_status=notice, zoom_last_delivery=status)

    def deliver_next_page(self, meeting_id, owner):
        with self.database() as db:
            previous = db.execute('SELECT page, total, state FROM zoom_delivery '
                                  'WHERE meeting_id = ? ORDER BY page DESC LIMIT 1', (meeting_id,)).fetchone()
        if previous is not None and (previous[2] != 'sent' or previous[0] >= previous[1]):
            self.set_state(meeting_id, 'closed')
            return
        page = previous[0] + 1 if previous is not None else 1
        result = self.call({'command': f'/会议 纪要 {meeting_id} {page}'})
        response = result['reply']
        header = PAGES_HEADER.match(response)
        notice = result.get('minutes_status')
        if notice is not None:
            if (not isinstance(notice, str) or notice not in MINUTES_NOTICES
                    or result.get('meeting_id') != meeting_id or page != 1 or header is not None):
                raise ValueError('Meeting service did not confirm this minutes status')
            self.notify_minutes_status(meeting_id, owner, notice)
            return
        if header is None or int(header[1]) != page:
            raise ValueError('Meeting service did not confirm this minutes page')
        total = int(header[2])
        if total < page or (previous is not None and total != previous[1]):
            raise ValueError('Meeting service returned inconsistent minutes pages')
        sent = self.deliver_once(meeting_id, owner, page, total, response)
        if not sent or page == total:
            self.set_state(meeting_id, 'closed')

    def deliver_once(self, meeting_id, owner, page, total, text):
        if not self.owner_matches(owner):
            return False
        with self.database() as db:
            claimed = db.execute('INSERT OR IGNORE INTO zoom_delivery VALUES (?, ?, ?, ?)',
                                 (meeting_id, page, total, 'sending')).rowcount
        if not claimed:
            return False
        sent = self.reply(owner, text)
        status = 'sent' if sent else 'send_uncertain'
        with self.database() as db:
            db.execute('UPDATE zoom_delivery SET state = ? WHERE meeting_id = ? AND page = ?',
                       (status, meeting_id, page))
        if sent and page > 0 and page == total:
            self.update_status(zoom_last_delivery=status, zoom_minutes_status='delivered')
        else:
            self.update_status(zoom_last_delivery=status)
        return sent
