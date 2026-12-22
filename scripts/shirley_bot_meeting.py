"""Local Zoom command adapter for owner-bound SeaTalk receivers."""
import argparse
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from listening_minutes import CLOSE_DUE, close_field, close_speakers_and_items, draft_listening_minutes
from llm_backend import redact_meeting_access
from local_minutes_model import model_installed
from meeting_agent import (ROOT, ZOOM_AUDIO_UNAVAILABLE_EXIT, ZOOM_AUTOMATED_JOIN_BLOCKED_EXIT,
                           ZOOM_JOIN_TIMEOUT_EXIT, ZOOM_SIGN_IN_REQUIRED_EXIT,
                           meeting_slot, profile_root, read_authorization, record_host_end, write_json)
from policy import (APPROVER, LISTEN_ONLY_ACTIONS, MEETING_BAAS_PROVIDER, PROFILE_NAMES, RECALL_PROVIDER,
                    SHOP_AGENT_PROFILE, SHOP_PM_ASSISTANT_NAME, is_join_only, timestamp,
                    valid_zoom_passcode, validate_auth)
from service_process import healthy

PROFILE = 'shirley'
MEETING_ID = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')
EVENT_KEY = re.compile(r'[0-9a-f]{64}\Z')
ZOOM_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*zoom\.us\Z')
ZOOM_PATH = re.compile(r'/(?:j|wc/join)/[0-9]{1,20}/?\Z')
DIRECT_JOIN_DURATION = timedelta(hours=1)
SHOP_AGENT_LISTEN_DURATION = timedelta(hours=4)
RECALL_PILOT_DURATION = timedelta(minutes=30)
RECALL_PILOT_MARKER = 'recall-pilot-meeting.txt'
RECALL_NOT_READY = '这场测试会已指定用 Recall.ai。Recall.ai 尚未就绪，本次未派出 Bot。'
MINUTES_PENDING = '本场纪要正在本机整理，请稍后查询。'
MINUTES_NEED_REVIEW = '本场纪要需要复核，最终转录已保存。'
MINUTES_ATTEMPTS = 3
MINUTES_RETRY_SECONDS = 30
MINUTES_WORKER_TIMEOUT = 600
AUTO_AUTHORIZATION_FILE = 'shirley-auto-authorization.json'
AVATAR_REFRESH = 'shirley-avatar-update'
OPERATIONS = {'加入': 'join', 'join': 'join', '状态': 'status', 'status': 'status',
              '退会': 'leave', 'leave': 'leave', '纪要': 'minutes', 'minutes': 'minutes',
              '授权纪要': 'approve_minutes'}
STATES = {'preparing': '正在准备本机会议服务', 'joining': '正在进入 Zoom 或等待主持人',
          'provider_waiting_room': 'Bot 已到 Zoom 等候室，等待主持人放行',
          'provider_waiting_for_host': '正在等待 Zoom 主持人开始会议',
          'provider_processing': 'Meeting BaaS 正在处理这场转录',
          'joined': f'已以 {SHOP_PM_ASSISTANT_NAME} 的身份入会，正在静音代听', 'leaving': '正在退会并保存记录',
          'finished': '会议任务已结束', 'expired': '授权已到期，会议任务已结束',
          'cancelled': '已停止本场会议任务', 'failed': '本机会议任务未完成，可在管理会话查看原因'}
SIGN_IN_FAILED = 'Zoom 要求登录，Bot 未入会。请确认本场是否允许访客从浏览器加入'
FAILURE_MESSAGES = {
    'zoom_sign_in_required': SIGN_IN_FAILED,
    'zoom_automated_join_blocked': 'Zoom 提示本场不允许自动化 Bot 入会',
    'zoom_microphone_unavailable': 'Zoom 未确认电脑音频已接通且麦克风已打开，Bot 已退出',
    'zoom_join_timeout': '等待 Zoom 入会或主持人放行超时',
    'zoom_audio_unavailable': 'Zoom 未确认电脑音频已接通且麦克风已静音，Bot 已退出',
    'service_unavailable': '本机 Zoom 代听服务未能就绪',
    'baas_key_missing': '本机尚未配置 Meeting BaaS 密钥',
    'baas_dispatch_uncertain': 'Meeting BaaS 任务提交结果需要核对',
    'baas_access_denied': 'Meeting BaaS 拒绝了本机账号或本场 Zoom 授权',
    'baas_quota_exhausted': 'Meeting BaaS 可用额度不足',
    'baas_waiting_room_timeout': 'Meeting BaaS 等候主持人放行超时',
    'baas_join_failed': 'Meeting BaaS 未确认 Bot 成功入会',
    'baas_transcript_unavailable': 'Meeting BaaS 没有返回可用转录',
    'baas_stop_unconfirmed': 'Meeting BaaS 未确认 Bot 已停止，请核对供应商任务状态',
}
SHOP_AGENT_HELP = ('Shop Agent · Zoom 静音代听\n\n'
                   '在本人私聊单独发送 Zoom 入会链接，即可申请以 AI 旁听身份入会，单次最长 4 小时。'
                   '主持人结束会议后，纪要通过质检即回传本人私聊。\n'
                   '/会议 状态 <编号>\n/会议 退会 <编号>\n/会议 纪要 <编号> [页码]\n'
                   '/会议 授权纪要 <编号> 同意公司 Codex 处理本场脱敏转录\n'
                   '/会议 关闭自动纪要 关闭常驻授权')
HELP = (f'{SHOP_PM_ASSISTANT_NAME} · Zoom 会议\n\n'
        '在本人私聊单独发送 Zoom 入会链接，即可尝试入会。\n'
        '/会议 加入 <授权编号>\n/会议 状态 <授权编号>\n/会议 退会 <授权编号>\n'
        '/会议 纪要 <授权编号> [页码]\n\n'
        '已设置预设的 Zoom 场次支持 60 分钟代听。主持人结束会议后，纪要、待办候选和待拍板事项发到本人私聊。其他会议可使用本场代听授权编号。')


def exact_path(base, *parts):
    path = base.joinpath(*parts)
    if path.resolve() != path:
        raise ValueError('文件位置与会议档案不符')
    return path


def locations(meeting_id, *, profile=PROFILE):
    if not isinstance(meeting_id, str) or not MEETING_ID.fullmatch(meeting_id):
        raise ValueError('无效授权编号')
    root = profile_root(profile)
    job = exact_path(ROOT.resolve(), '.runtime', f'{profile}-seatalk', meeting_id)
    card = exact_path(root, 'authorizations', meeting_id + '.json')
    output = exact_path(root, 'meetings', meeting_id)
    return root, job, card, output


def read_state(job):
    path = exact_path(job, 'state.json')
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def set_state(job, data, phase, *, joined=None):
    record = {**data, 'phase': phase}
    if joined is not None:
        record['joined'] = joined
    temporary = exact_path(job, f'.state-{os.getpid()}.tmp')
    temporary.write_text(json.dumps(record, ensure_ascii=False) + '\n')
    temporary.replace(exact_path(job, 'state.json'))
    return record


def meeting_state(meeting_id, *, profile=PROFILE):
    try:
        record = json.loads(exact_path(ROOT.resolve(), '.runtime', 'active-meeting.json').read_text())
    except FileNotFoundError:
        return None
    if record.get('meeting_id') == meeting_id and record.get('profile') == profile:
        return record.get('status')
    return None


def listen_service_available():
    try:
        with urlopen('http://127.0.0.1:8000/health', timeout=2) as response:
            health = json.load(response)
            return all(health.get(feature) is True for feature in
                       ('zoom_host_end_probe', 'zoom_listen_only', 'zoom_sign_in_gate', 'zoom_invite_landing'))
    except (OSError, ValueError, AttributeError):
        return False


def finalized_after_host_end(output, state):
    return finalized_host_end_time(output, state) is not None


def finalized_host_end_time(output, state):
    try:
        if (not exact_path(output, 'transcript-final.json').is_file()
                or not exact_path(output, 'minutes-draft.md').is_file()):
            return None
        marker = json.loads(exact_path(output, 'meeting-final.json').read_text())
        if (marker.get('meeting_id') == state['meeting_id']
                and marker.get('authorization_sha256') == state['authorization_sha256']
                and marker.get('trigger') == 'zoom_host_ended'):
            ended_at = timestamp(marker['ended_at'])
            if ended_at < timestamp(state['expires_at']):
                return ended_at
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def validate_card(card, meeting_id, *, profile=PROFILE):
    auth, digest = read_authorization(card, profile)
    if auth['meeting_id'] != meeting_id:
        raise ValueError('编号与授权卡不符')
    return auth, digest


def schedule(meeting_id, job, card, output, *, profile=PROFILE):
    name = PROFILE_NAMES[profile]
    if not card.is_file():
        return f'这个编号还没有 {name} 的本场授权卡。请先在管理会话完成逐场授权。'
    try:
        auth, digest = validate_card(card, meeting_id, profile=profile)
    except (OSError, ValueError, KeyError, TypeError):
        return '本场授权未通过检查。请在管理会话核对该场授权卡。'
    if auth.get('capture_provider') == RECALL_PROVIDER:
        return 'Recall.ai 试点仅通过已绑定的 Shop Agent 私聊派发。'
    job.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exact_path(job.parent, 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return f'{name} 已有一场会议任务正在处理。'
        if exact_path(ROOT.resolve(), '.runtime', 'active-meeting.json').exists():
            if profile == SHOP_AGENT_PROFILE:
                return '本机会议服务正在处理另一场会议。请在那场结束后重新发送这场链接。'
            return '本机会议服务正在处理另一场会议，请等它结束。'
        previous = read_state(job)
        if (auth.get('capture_provider') == MEETING_BAAS_PROVIDER and previous
                and previous.get('baas_dispatch_attempted')):
            return '此授权已有 Meeting BaaS 任务，请先查询状态。'
        if (previous and previous.get('joined')) or exact_path(output, 'transcript.jsonl').exists():
            return '这个授权编号已有会议记录。可查询状态或纪要。'
        job.mkdir(mode=0o700, exist_ok=True)
        exact_path(job, 'STOP').unlink(missing_ok=True)
        open_microphone = auth.get('allow_zoom_microphone') is True
        state = {
            'meeting_id': meeting_id, 'profile': profile, 'authorization_sha256': digest,
            'join_only': is_join_only(auth), 'open_microphone': open_microphone,
            'expires_at': auth['expires_at'], 'joined': False,
        }
        if auth.get('capture_provider') == MEETING_BAAS_PROVIDER:
            state['capture_provider'] = MEETING_BAAS_PROVIDER
        state = set_state(job, state, 'preparing')
        try:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--profile', profile, '--run', meeting_id,
                              '--lock-fd', str(lock.fileno())], cwd=ROOT, pass_fds=(lock.fileno(),),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            set_state(job, {**state, 'failure_reason': 'worker_launch_failed'}, 'failed')
            return '本机会议任务未能启动。'
    next_step = f'发送「/会议 状态 {meeting_id}」查看是否已入会。'
    if is_join_only(auth):
        return f'已受理入会请求，编号 {meeting_id}。本场只以 AI 身份入会，没有转录权限。\n{next_step}'
    if auth.get('capture_provider') == MEETING_BAAS_PROVIDER:
        return f'已受理 Meeting BaaS 静音代听试接，编号 {meeting_id}。\n{next_step}'
    delivery = ('主持人结束会议后，纪要和待办候选会发到你的私聊。'
                if auth.get('allow_seatalk_minutes') is True else '本场纪要保存在本机。')
    mode = '代听（入会后开麦）' if open_microphone else '静音代听'
    return f'已受理{mode}，编号 {meeting_id}。{delivery}\n{next_step}'


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def automatic_scope(parsed):
    try:
        config = json.loads(exact_path(ROOT.resolve(), 'config', AUTO_AUTHORIZATION_FILE).read_text())
    except FileNotFoundError:
        return None
    if not isinstance(config, dict) or not isinstance(config.get('enabled'), bool):
        raise ValueError('自动授权预设启用状态无效')
    if not config['enabled']:
        return None
    host = config.get('zoom_host')
    number = config.get('zoom_meeting_number')
    if (not isinstance(host, str) or not ZOOM_HOST.fullmatch(host)
            or not isinstance(number, str) or not re.fullmatch(r'[0-9]{1,20}', number)):
        raise ValueError('自动授权预设需要一个明确的 Zoom 会议')
    if (host, number) != (parsed.hostname, parsed.path.rstrip('/').rsplit('/', 1)[-1]):
        return None
    basis = config.get('approval_source')
    grant = config.get('grant')
    if (config.get('approved_by') != APPROVER or not nonempty_text(basis)
            or not isinstance(grant, dict) or grant.get('mode') != 'listen_only'):
        raise ValueError('缺少本场自动授权的批准依据或范围')
    scope = {key: grant[key] for key in ('purpose', 'audience', 'allow_seatalk_minutes',
                                         'allow_zoom_transcript_notice')}
    if 'allow_zoom_microphone' in grant:
        scope['allow_zoom_microphone'] = grant['allow_zoom_microphone']
    audience = scope['audience']
    if (not nonempty_text(scope['purpose']) or not isinstance(audience, list) or not audience
            or not all(map(nonempty_text, audience)) or len(set(audience)) != len(audience)):
        raise ValueError('自动授权预设的用途或受众无效')
    if scope['allow_zoom_transcript_notice'] is True:
        scope['zoom_transcript_notice_authorization'] = grant['zoom_transcript_notice_authorization']
    scope.update(mode='listen_only', allowed_actions=sorted(LISTEN_ONLY_ACTIONS),
                 authorization_source=f'预设批准：{basis}。绑定主人在 SeaTalk 私聊发来本场链接。')
    return scope


def recall_pilot_matches(parsed):
    number = parsed.path.rstrip('/').rsplit('/', 1)[-1]
    host = parsed.hostname
    configured_url = os.environ.get('SHOP_AGENT_RECALL_MEETING')
    if configured_url:
        return bool(re.fullmatch(rf'(?i:https://{re.escape(host)})(?::443)?/j/{number}/?', configured_url))
    try:
        marker = exact_path(ROOT.resolve(), '.runtime', 'shop-agent-seatalk', RECALL_PILOT_MARKER)
        if not marker.is_file():
            return False
        with marker.open('rb') as stream:
            configured = stream.read(513)
    except (OSError, ValueError):
        return False
    canonical = f'https://{host}/j/{number}'.encode('ascii')
    return len(configured) <= 512 and configured.strip() == canonical


def validated_zoom_link(url, event_key):
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or not url.lower().startswith('https://') or re.search(r'[\s\x00-\x1f\x7f\\]', url)
            or not isinstance(event_key, str) or not EVENT_KEY.fullmatch(event_key)):
        return None
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    if (not ZOOM_HOST.fullmatch(host) or parsed.netloc.lower() not in {host, host + ':443'}
            or not ZOOM_PATH.fullmatch(parsed.path) or '#' in url):
        return None
    return parsed


def relay_recall(payload, uncertain):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-agent-websocket'))
    try:
        from recall_sidecar import RecallSidecarUnconfirmed, call_recall_sidecar
    finally:
        sys.path.pop(0)
    try:
        return call_recall_sidecar(ROOT, payload)
    except RecallSidecarUnconfirmed:
        return uncertain
    except (OSError, ValueError):
        return None


def direct_join(url, event_key, *, profile=PROFILE, result=None, meeting_passcode=None, source='seatalk',
                recall=False):
    parsed = validated_zoom_link(url, event_key)
    if parsed is None:
        return '请单独发送一个完整的 https://…zoom.us/j/… 入会链接。'
    if (source not in ('seatalk', 'management_chat')
            or (profile != SHOP_AGENT_PROFILE and (source != 'seatalk' or meeting_passcode is not None))
            or (recall and (profile != SHOP_AGENT_PROFILE or source != 'seatalk' or meeting_passcode is not None))):
        raise ValueError('invalid meeting request source')
    if meeting_passcode is not None and not valid_zoom_passcode(meeting_passcode):
        return 'Zoom 会议密码格式无效。'
    if profile == SHOP_AGENT_PROFILE and not recall and recall_pilot_matches(parsed):
        return RECALL_NOT_READY

    meeting_id = 'link-' + event_key[:20]
    if result is not None:
        result['meeting_id'] = meeting_id
    _, job, card, output = locations(meeting_id, profile=profile)
    if card.exists():
        if profile == SHOP_AGENT_PROFILE and read_state(job) is None:
            return '这次链接尚未启动会议任务。如果本机正处理另一场会议，结束后可以重新发送链接。'
        return f'这个入会请求已送达。发送「/会议 状态 {meeting_id}」查看。'
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    name = PROFILE_NAMES[profile]
    duration = SHOP_AGENT_LISTEN_DURATION if profile == SHOP_AGENT_PROFILE else DIRECT_JOIN_DURATION
    if recall:
        duration = RECALL_PILOT_DURATION
    if source == 'management_chat':
        authorization_source = f'{name} 绑定本人在管理会话提供本场 Zoom 入会信息并请求入会'
    elif meeting_passcode is not None:
        authorization_source = f'{name} 绑定本人在 SeaTalk 私聊提供本场 Zoom 入会信息'
    else:
        authorization_source = f'{name} 绑定本人在 SeaTalk 私聊单独发送该 Zoom 入会链接'
    approval = {
        'status': 'approved', 'profile': profile, 'mode': 'join_only', 'meeting_id': meeting_id,
        'meeting_url': url, 'platform': 'zoom', 'display_name': name,
        'authorized_by': APPROVER,
        'authorization_source': authorization_source,
        'seatalk_request_id': event_key, 'authorized_at': now.isoformat(), 'not_before': now.isoformat(),
        'expires_at': (now + duration).isoformat(), 'purpose': 'seatalk_direct_link_join',
        'audience': ['本场 Zoom 参会者'], 'approved_source_ids': [], 'approved_fact_ids': [],
        'allowed_actions': ['join', 'disclose_ai_identity'], 'allow_chat': False,
        'allow_seatalk_minutes': False, 'revoked': False,
    }
    if meeting_passcode is not None:
        approval['meeting_passcode'] = meeting_passcode
    if recall:
        approval.update(capture_provider=RECALL_PROVIDER, allow_recall_processing=True)
        approval['authorization_source'] += '，本场已选为 Recall.ai 代听测试。'
    try:
        if profile == SHOP_AGENT_PROFILE:
            approval['request_source'] = source
            scope = {'mode': 'listen_only', 'purpose': 'seatalk_direct_link_listen_and_return_private_minutes',
                     'allowed_actions': sorted(LISTEN_ONLY_ACTIONS), 'allow_seatalk_minutes': True,
                     'allow_zoom_transcript_notice': False}
        else:
            scope = automatic_scope(parsed)
        if scope is not None:
            approval.update(scope)
            validate_auth(approval, now=now, profile=profile)
    except (OSError, ValueError, KeyError, TypeError):
        return '本场自动授权预设未通过检查。请在管理会话核对后重新发送链接。'
    card.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        with card.open('x', encoding='utf-8') as output_card:
            json.dump(approval, output_card, ensure_ascii=False)
            output_card.write('\n')
    except FileExistsError:
        return f'这个入会请求已送达。发送「/会议 状态 {meeting_id}」查看。'
    if recall:
        job.mkdir(mode=0o700, parents=True, exist_ok=True)
        set_state(job, {'meeting_id': meeting_id, 'profile': profile, 'capture_provider': RECALL_PROVIDER,
                        'authorization_sha256': hashlib.sha256(card.read_bytes()).hexdigest(),
                        'expires_at': approval['expires_at'], 'join_only': False,
                        'open_microphone': False, 'joined': False}, 'preparing')
        return '已准备本场 Recall.ai 测试授权。'
    return schedule(meeting_id, job, card, output, profile=profile)


def pages(text, size=2600):
    # Preserve every line, including a Markdown row that by itself exceeds the limit.
    chunks = []
    start = 0
    while len(text) - start > size:
        end = start + size
        newline = text.rfind('\n', start, end + 1)
        if newline - start > size // 2:
            end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks + [text[start:]]


def redact_private_minutes(text, auth):
    text = redact_meeting_access([{'role': 'user', 'content': text}], auth)[0]['content']
    passcode = auth.get('meeting_passcode')
    if valid_zoom_passcode(passcode):
        text = text.replace(passcode, '[会议密码已省略]')
    return text


def shop_agent_host_end(meeting_id, state, auth, output):
    if (state.get('phase') != 'finished' or state.get('profile') != SHOP_AGENT_PROFILE
            or state.get('joined') is not True or state.get('join_only') is True
            or auth.get('profile') != SHOP_AGENT_PROFILE or auth.get('mode') != 'listen_only'
            or auth.get('meeting_id') != meeting_id or state.get('meeting_id') != meeting_id):
        return None
    ended_at = finalized_host_end_time(output, state)
    if ended_at is not None and ended_at <= datetime.now(ended_at.tzinfo):
        return ended_at
    return None


def minutes_snapshot(output):
    for name in ('seatalk-minutes-reviewed.txt', 'seatalk-minutes.txt'):
        path = exact_path(output, name)
        if path.is_file():
            return path
    return None


def read_minutes_snapshot(path):
    text = path.read_text(encoding='utf-8')
    if path.name == 'seatalk-minutes-reviewed.txt':
        title, separator, rest = text.partition('\n')
        return f'{title}（复核版）{separator}{rest}'
    return text


def write_minutes_file(path, content, *, replace=False):
    with NamedTemporaryFile(dir=path.parent, prefix='.seatalk-minutes-', mode='w',
                            encoding='utf-8', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            if replace:
                temporary.replace(path)
            else:
                os.link(temporary, path)
        except FileExistsError:
            if replace:
                raise
        finally:
            temporary.unlink(missing_ok=True)


def read_minutes_grant(card, state):
    raw = card.read_bytes()
    auth = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != state['authorization_sha256']
            or auth.get('revoked') is not False or auth.get('allow_seatalk_minutes') is not True):
        return None
    return auth


def owner_binding():
    path = exact_path(ROOT.resolve(), 'shop-agent-websocket', '.runtime', 'owner.sha256')
    if path.is_file():
        value = path.read_text(encoding='ascii').strip()
        if EVENT_KEY.fullmatch(value):
            return value
    return None


def company_minutes_scope_path():
    return exact_path(ROOT.resolve(), '.runtime', 'shop-agent-seatalk', 'company-minutes-scope.json')


def bound_seatalk_meeting(auth):
    event = auth.get('seatalk_request_id', '')
    return (auth.get('profile') == SHOP_AGENT_PROFILE and auth.get('mode') == 'listen_only'
            and auth.get('purpose') == 'seatalk_direct_link_listen_and_return_private_minutes'
            and isinstance(event, str) and EVENT_KEY.fullmatch(event)
            and auth['meeting_id'] == 'link-' + event[:20]
            and auth.get('request_source', '旧记录') != 'management_chat'
            and '绑定本人在 SeaTalk 私聊' in auth.get('authorization_source', ''))


def enable_company_minutes(meeting_id):
    _, job, card, output = locations(meeting_id, profile=SHOP_AGENT_PROFILE)
    state = read_state(job)
    owner = owner_binding()
    if not state or not owner:
        raise ValueError('找不到本人绑定或指定会议')
    auth = read_minutes_grant(card, state)
    ended_at = shop_agent_host_end(meeting_id, state, auth, output) if auth else None
    if not ended_at or not bound_seatalk_meeting(auth):
        raise ValueError('指定会议缺少本人私聊授权或主持人结束记录')
    validate_auth(auth, now=ended_at, profile=SHOP_AGENT_PROFILE)
    database = exact_path(ROOT.resolve(), 'shop-agent-websocket', '.runtime', 'zoom.sqlite3')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
        request = connection.execute('SELECT event_hash, owner FROM zoom_jobs WHERE meeting_id = ?',
                                     (meeting_id,)).fetchone()
    if (request is None or request[0] != auth['seatalk_request_id']
            or hashlib.sha256(request[1].encode()).hexdigest() != owner):
        raise ValueError('指定会议不属于当前绑定私聊')
    policy = {'owner_sha256': owner, 'enabled_since': datetime.now(ZoneInfo('UTC')).isoformat(),
              'included_meeting_id': meeting_id, 'included_authorization_sha256': state['authorization_sha256'],
              'scope': 'redacted_transcript_to_company_codex_for_bound_private_minutes'}
    write_minutes_file(company_minutes_scope_path(), json.dumps(policy) + '\n', replace=True)


def disable_company_minutes():
    path = company_minutes_scope_path()
    if path.is_file():
        path.unlink(missing_ok=True)
    return '已关闭常驻自动纪要。今后可以通过「/会议 授权纪要 <编号>」授权一场。'


def company_minutes_approval(job, auth, digest):
    owner = owner_binding()
    if not owner or not bound_seatalk_meeting(auth):
        return None
    single = exact_path(job, 'company-minutes-approval.json')
    if single.is_file():
        if json.loads(single.read_text()) == {'owner_sha256': owner, 'authorization_sha256': digest}:
            return 'meeting:' + digest
    path = company_minutes_scope_path()
    if path.is_file():
        raw = path.read_bytes()
        policy = json.loads(raw)
        if (policy.get('owner_sha256') == owner
                and policy.get('scope') == 'redacted_transcript_to_company_codex_for_bound_private_minutes'
                and ((policy.get('included_meeting_id') == auth['meeting_id']
                      and policy.get('included_authorization_sha256') == digest)
                     or timestamp(auth['authorized_at']) >= timestamp(policy['enabled_since']))):
            return 'standing:' + hashlib.sha256(raw).hexdigest()
    return None


def approve_company_minutes(job, card, state):
    auth = read_minutes_grant(card, state)
    owner = owner_binding()
    if (not auth or not owner or not bound_seatalk_meeting(auth)
            or state.get('phase') not in {'preparing', 'joining', 'joined', 'finished'}):
        return '此编号没有可授权的本人会议任务。'
    data = {'owner_sha256': owner, 'authorization_sha256': state['authorization_sha256']}
    write_minutes_file(exact_path(job, 'company-minutes-approval.json'), json.dumps(data) + '\n')
    return '已授权公司 Codex 整理本场脱敏转录。主持人结束且纪要通过质检后，会回传本人私聊。'


def minutes_backend(job, auth, digest):
    approval = company_minutes_approval(job, auth, digest)
    if approval:
        return approval, hashlib.sha256(f'{digest}:{approval}'.encode()).hexdigest()
    return ('local', digest) if model_installed() else ('transcript', digest)


def minutes_attempt_path(output):
    return exact_path(output, 'minutes-generation.json')


def read_minutes_attempt(output, digest):
    path = minutes_attempt_path(output)
    if path.is_file():
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('authorization_sha256') == digest:
            return data
    return {'authorization_sha256': digest, 'attempts': 0, 'retry_at': 0}


def record_minutes_attempt(output, attempt):
    write_minutes_file(minutes_attempt_path(output), json.dumps(attempt) + '\n', replace=True)


def minutes_generation_lock():
    return exact_path(ROOT.resolve(), '.runtime', 'shop-agent-seatalk', 'minutes-generation.lock')


def start_minutes_generation(meeting_id, lock):
    # This worker receives no live Q&A provider settings or service credentials.
    env = {key: value for key, value in os.environ.items()
           if key in {'HOME', 'PATH', 'TMPDIR'} or key.startswith('SHOP_AGENT_MINUTES_')}
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--profile', SHOP_AGENT_PROFILE,
                      '--generate-minutes', meeting_id, '--lock-fd', str(lock.fileno())],
                     cwd=ROOT, env=env, pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def request_semantic_minutes(meeting_id, output, digest):
    # One quality pass at a time so repeated polling cannot start duplicate work.
    with minutes_generation_lock().open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None, 'processing'
        snapshot = minutes_snapshot(output)
        if snapshot is not None:
            return read_minutes_snapshot(snapshot), None
        attempt = read_minutes_attempt(output, digest)
        if attempt['attempts'] >= MINUTES_ATTEMPTS:
            return None, 'needs_review'
        if time.time() < attempt['retry_at']:
            return None, 'processing'
        attempt['attempts'] += 1
        attempt['retry_at'] = time.time() + MINUTES_RETRY_SECONDS
        record_minutes_attempt(output, attempt)
        try:
            start_minutes_generation(meeting_id, lock)
        except OSError as error:
            record_minutes_attempt(output, {**attempt, 'failure': type(error).__name__})
            if attempt['attempts'] >= MINUTES_ATTEMPTS:
                return None, 'needs_review'
        return None, 'processing'


def shop_agent_minutes(meeting_id, state, auth, job, output, original):
    ended_at = shop_agent_host_end(meeting_id, state, auth, output)
    if ended_at is None:
        return original, None
    snapshot = minutes_snapshot(output)
    if snapshot is not None:
        return read_minutes_snapshot(snapshot), None
    name = PROFILE_NAMES[SHOP_AGENT_PROFILE]
    if not original.startswith(f'# {name} · 会后纪要草稿\n'):
        return original, None  # Keep edited archives verbatim unless they have a SeaTalk revision.
    validate_auth(auth, now=ended_at, profile=SHOP_AGENT_PROFILE)
    backend, key = minutes_backend(job, auth, state['authorization_sha256'])
    body, status = request_semantic_minutes(meeting_id, output, key)
    if status == 'needs_review':
        # Even a worker-launch failure should result in verified, usable content.
        segments = model_minutes_segments(output, auth)
        if segments:
            body = source_minutes(segments, meeting_id, ended_at)
            write_minutes_file(exact_path(output, 'seatalk-minutes.txt'), redact_private_minutes(body, auth))
            attempt = read_minutes_attempt(output, key)
            record_minutes_attempt(output, {**attempt, 'backend': backend.split(':', 1)[0],
                                            'outcome': 'source_only'})
            return read_minutes_snapshot(minutes_snapshot(output)), None
    return body, status


def model_minutes_segments(output, auth):
    transcript = exact_path(output, 'transcript-final.json')
    limit = 8 * 1024 * 1024
    with transcript.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('会后转录超出处理大小')
    record = json.loads(raw)
    if not isinstance(record, dict) or not isinstance(record.get('segments'), list):
        raise ValueError('会后转录格式无效')
    segments = []
    for segment in record['segments']:
        if (isinstance(segment, dict) and segment.get('role') == 'participant'
                and isinstance(segment.get('text'), str) and segment['text'].strip()):
            speaker = segment.get('speaker')
            start = segment.get('start')
            segments.append({'role': 'participant', 'id': f'T{len(segments) + 1:05d}',
                             'start': start if type(start) in (int, float) and 0 <= start < float('inf') else None,
                             'speaker': redact_private_minutes(speaker, auth) if isinstance(speaker, str) else '',
                             'text': redact_private_minutes(segment['text'], auth)})
    return segments


def deidentify_minutes_segments(segments):
    names = dict.fromkeys(segment['speaker'] for segment in segments if segment.get('speaker'))
    aliases = {name: f'发言者 {index}' for index, name in enumerate(names, 1)}
    matcher = (re.compile(r'(?<![A-Za-z0-9])(?:' + '|'.join(re.escape(name) for name in
                          sorted(aliases, key=len, reverse=True)) + r')(?![A-Za-z0-9])', re.I)
               if aliases else None)
    normalized = {name.casefold(): alias for name, alias in aliases.items()}
    output = []
    for segment in segments:
        text = segment['text']
        if matcher:
            text = matcher.sub(lambda match: normalized[match[0].casefold()], text)
        text = re.sub(r'https?://[^\s，。！？；<>]+', '[链接已省略]', text, flags=re.I)
        text = re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b', '[邮箱已省略]', text)
        text = re.sub(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d(?:[ -]?\d){8}(?!\d)', '[手机号已省略]', text)
        output.append({'role': 'participant', 'speaker': aliases.get(segment['speaker'], ''), 'text': text})
    return output, aliases


def source_minutes(segments, meeting_id, ended_at):
    """A short, conservative memo for when higher-quality synthesis cannot finish."""
    speakers, groups, agenda, _ = close_speakers_and_items(segments)
    ended = ended_at.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M')
    lines = ['Zoom 会议纪要｜简版', f'时间 {ended}（北京时间，主持人结束）',
             '可识别发言者 ' + ('、'.join(speakers[:8]) or '待确认'), '', '01｜会议背景',
             agenda if agenda and len(agenda) <= 180 else '本场会议已完成转录。',
             '', '02｜关键结论', '1. 已核实主持人结束会议，并取得本场最终转录。']
    decisions = [(text, status) for text, _, status in groups['conclusions']
                 if status in {'明确决定表述', '会上报告的进展'} and len(text) <= 180][:3]
    for index, (text, status) in enumerate(decisions, 2):
        prefix = '会上报告。' if status == '会上报告的进展' else ''
        lines.append(f'{index}. {prefix}{text}')
    questions = [text for text, _, _ in groups['open'] if len(text) <= 150][:3]
    if questions:
        lines.extend(('', '03｜待确认问题'))
        for index, text in enumerate(questions, 1):
            lines.extend((f'{index}. {text}', '   PIC 待确认'))
    actions = [(text, status) for text, _, status in groups['action'] if len(text) <= 150][:3]
    if actions:
        lines.extend(('', '04｜行动项'))
        for index, (text, status) in enumerate(actions, 1):
            lines.extend((f'{index}. {text}',
                          f'   PIC 待确认 ｜ 预计完成时间 {close_field(CLOSE_DUE, text) or "待确认"} ｜ 状态 {status}'))
    lines.extend(('', '来源 本场最终转录。简版保留可核实的要点，其余讨论待复核。', f'会议编号 {meeting_id}'))
    return '\n'.join(lines) + '\n'


def minutes_worker(meeting_id):
    _, job, card, output = locations(meeting_id, profile=SHOP_AGENT_PROFILE)
    state = read_state(job)
    if not state or minutes_snapshot(output) is not None:
        return
    attempt = None
    segments = None
    body = None
    stages = []
    failure = None
    try:
        auth = read_minutes_grant(card, state)
        if auth is None:
            return
        ended_at = shop_agent_host_end(meeting_id, state, auth, output)
        if ended_at is None:
            return
        validate_auth(auth, now=ended_at, profile=SHOP_AGENT_PROFILE)
        backend, key = minutes_backend(job, auth, state['authorization_sha256'])
        attempt = read_minutes_attempt(output, key)
        if not attempt['attempts']:
            return
        segments = model_minutes_segments(output, auth)
        if not segments:
            raise ValueError('没有可用的发言转录')
        if backend != 'transcript':
            from semantic_minutes import generate_semantic_minutes
        if backend == 'local':
            body = generate_semantic_minutes(segments, meeting_id, ended_at, best_effort=True, diagnostics=stages)
        elif backend != 'transcript':
            from company_minutes_model import complete_company_minutes

            def complete(messages, schema, *, tokens):
                if (read_minutes_grant(card, state) is None
                        or company_minutes_approval(job, auth, state['authorization_sha256']) != backend):
                    raise ValueError('本场公司纪要授权已变更')
                return complete_company_minutes(messages, schema, tokens=tokens)

            deidentified, aliases = deidentify_minutes_segments(segments)
            body = generate_semantic_minutes(deidentified, meeting_id, ended_at, complete=complete,
                                             best_effort=True, diagnostics=stages)
            originals = {alias: name for name, alias in aliases.items()}
            body = re.sub(r'发言者 [1-9]\d*', lambda match: originals.get(match[0], match[0]), body)
    except Exception as error:
        # Store the error type only. Model responses and spoken text stay out of diagnostics.
        failure = type(error).__name__
        if attempt is not None:
            record_minutes_attempt(output, {**attempt, 'failure': failure, 'stages': stages,
                                            'retry_at': time.time() + MINUTES_RETRY_SECONDS})
        body = None
    if (segments and read_state(job) == state and read_minutes_grant(card, state) is not None
            and shop_agent_host_end(meeting_id, state, auth, output) == ended_at and minutes_snapshot(output) is None):
        if (not isinstance(body, str) or not body.strip()
                or minutes_backend(job, auth, state['authorization_sha256'])[0] != backend):
            body = source_minutes(segments, meeting_id, ended_at)
            outcome = 'source_only'
        else:
            body = body.replace('\n来源 ', '\n系统核对 已确认本场入会、主持人结束并取得最终转录。\n来源 ', 1)
            outcome = 'needs_review' if {'fallback', 'window_unavailable'}.intersection(stages) else 'reviewed'
        write_minutes_file(exact_path(output, 'seatalk-minutes.txt'), redact_private_minutes(body, auth))
        attempt.pop('failure', None)
        record_minutes_attempt(output, {**attempt, 'backend': backend.split(':', 1)[0],
                                        'outcome': outcome, 'stages': stages,
                                        **({'failure': failure} if failure else {})})


def cancel_minutes_worker(_signum, _frame):
    raise TimeoutError('会后纪要生成超时')


def private_minutes(meeting_id, state, card, output, page, *, job=None, result=None):
    if state.get('join_only'):
        return '这场由直发链接授权，仅用来入会和说明 AI 身份。没有会议纪要。'
    if state.get('phase') not in {'finished', 'expired', 'cancelled'} or not state.get('joined'):
        return '该场完成退会和保存后，才可以查看纪要。'
    auth = read_minutes_grant(card, state)
    if auth is None:
        return '这场授权卡没有允许在本人 SeaTalk 私聊领取纪要，或原授权卡已变更。'
    minutes = exact_path(output, 'minutes-draft.md')
    if not minutes.is_file():
        return '该场没有可用的纪要草稿。'
    if job is None and state.get('profile') == SHOP_AGENT_PROFILE:
        job = locations(meeting_id, profile=SHOP_AGENT_PROFILE)[1]
    body, minutes_status = shop_agent_minutes(meeting_id, state, auth, job, output, minutes.read_text(encoding='utf-8'))
    if body is None:
        if result is not None:
            result['minutes_status'] = minutes_status
        if minutes_status == 'needs_review':
            return MINUTES_NEED_REVIEW
        return MINUTES_PENDING
    text = redact_private_minutes(body, auth)
    chunks = pages(text)
    if not 1 <= page <= len(chunks):
        return f'该场纪要共有 {len(chunks)} 页。'
    following = f'\n\n下一页 /会议 纪要 {meeting_id} {page + 1}' if page < len(chunks) else ''
    return f'纪要草稿 · {page}/{len(chunks)}\n\n{chunks[page - 1]}{following}'


def command(text, *, profile=PROFILE, result=None):
    parts = text.strip().split()
    if not parts or parts[0].lower() not in {'/会议', '/meeting'}:
        return '请输入 /会议 查看用法。'
    help_text = SHOP_AGENT_HELP if profile == SHOP_AGENT_PROFILE else HELP
    if len(parts) == 1:
        return help_text
    if parts[1:] == ['关闭自动纪要'] and profile == SHOP_AGENT_PROFILE:
        return disable_company_minutes()
    action = OPERATIONS.get(parts[1].lower())
    if action is None or len(parts) not in ({3, 4} if action == 'minutes' else {3}):
        return help_text
    if not MEETING_ID.fullmatch(parts[2]) or (len(parts) == 4 and not re.fullmatch(r'[1-9][0-9]{0,5}', parts[3])):
        return '请输入本场授权编号。纪要页码使用正整数。'
    meeting_id = parts[2]
    if result is not None:
        result['meeting_id'] = meeting_id
    _, job, card, output = locations(meeting_id, profile=profile)
    if action == 'join':
        if profile == SHOP_AGENT_PROFILE:
            return help_text
        return schedule(meeting_id, job, card, output, profile=profile)
    state = read_state(job)
    if state is None:
        return f'该编号没有通过 {PROFILE_NAMES[profile]} 启动的会议任务。'
    if action == 'approve_minutes':
        return approve_company_minutes(job, card, state) if profile == SHOP_AGENT_PROFILE else help_text
    if (profile == SHOP_AGENT_PROFILE and state.get('capture_provider') == RECALL_PROVIDER
            and state['phase'] in {'preparing', 'joining', 'joined'} and action in {'status', 'leave'}):
        label = '状态' if action == 'status' else '退会'
        uncertain = f'{meeting_id} · Recall.ai {label}未获确认。'
        response = relay_recall({'command': f'/会议 {label} {meeting_id}'}, {'reply': uncertain})
        return response['reply'] if response is not None else f'{meeting_id} · Recall.ai 本机连接未就绪，无法确认{label}。'
    if action == 'status':
        phase = meeting_state(meeting_id, profile=profile) or state['phase']
        status = STATES.get(phase, '状态待核对')
        if phase == 'failed':
            status = FAILURE_MESSAGES.get(state.get('failure_reason'), status)
        if phase == 'joined':
            name = PROFILE_NAMES[profile]
            status = f'已以 {name} (AI) 的身份入会' if state.get('join_only') else f'已以 {name} 的身份入会，正在静音代听'
            if state.get('open_microphone'):
                status = f'已以 {name} 的身份入会，麦克风已打开，正在代听'
            if state.get('capture_provider') == MEETING_BAAS_PROVIDER:
                status = 'Meeting BaaS 已确认 Bot 入会'
        if (phase == 'finished' and state.get('capture_provider') == MEETING_BAAS_PROVIDER
                and not exact_path(output, 'meeting-final.json').is_file()):
            status = '转录和纪要草稿已保存，等待核对 Zoom 会议结束记录'
        notice = ''
        if profile == SHOP_AGENT_PROFILE and phase == 'finished' and finalized_host_end_time(output, state):
            if minutes_snapshot(output) is not None:
                notice = f'\n纪要已保存，可发送「/会议 纪要 {meeting_id}」查看。'
            else:
                notice = '\n主持人结束记录与转录已保存，正在生成纪要。'
        return f'{meeting_id} · {status}。{notice}\n授权截止 {state["expires_at"]}'
    if action == 'leave':
        if state['phase'] not in {'preparing', 'joining', 'joined', 'provider_waiting_room',
                                  'provider_waiting_for_host', 'provider_processing'}:
            return '该场会议任务已结束。'
        exact_path(job, 'STOP').touch()
        return '已请求退会。可以查询状态，确认记录已经保存。'
    return private_minutes(meeting_id, state, card, output, int(parts[3]) if len(parts) == 4 else 1, job=job, result=result)


def wait_child(process, meeting_id, job, card, state, deadline, *, meeting=False):
    reason = None
    while process.poll() is None:
        try:
            unchanged = hashlib.sha256(card.read_bytes()).hexdigest() == state['authorization_sha256']
        except OSError:
            unchanged = False
        if time.time() >= deadline:
            reason = 'expired'
        elif exact_path(job, 'STOP').exists() or not unchanged:
            reason = 'cancelled'
        if reason:
            # Both children are started in their own session. The meeting child
            # handles SIGTERM and preserves the transcript before leaving.
            if meeting and state.get('joined'):
                state = set_state(job, state, 'leaving')
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=32 if meeting else 6)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            break
        if (meeting and not state.get('joined')
                and meeting_state(meeting_id, profile=state.get('profile', PROFILE)) == 'joined'):
            state = set_state(job, state, 'joined', joined=True)
        time.sleep(0.25)
    return state, reason, process.wait()


def worker(meeting_id, *, profile=PROFILE):
    _, job, card, output = locations(meeting_id, profile=profile)
    state = read_state(job)
    if state is None:
        raise ValueError('会议任务未排队')
    try:
        auth, digest = validate_card(card, meeting_id, profile=profile)
        if digest != state['authorization_sha256'] or exact_path(job, 'STOP').exists():
            set_state(job, state, 'cancelled')
            return
        if auth.get('capture_provider') == MEETING_BAAS_PROVIDER:
            from meeting_baas_pilot import run_pilot

            run_pilot(ROOT, job, card, output, state, auth, set_state=set_state)
            return
        deadline = timestamp(auth['expires_at']).timestamp()
        options = {'cwd': ROOT, 'start_new_session': True, 'stdin': subprocess.DEVNULL,
                   'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
        refresh = exact_path(ROOT.resolve(), '.runtime', AVATAR_REFRESH)
        pending = refresh.read_bytes() if profile == PROFILE and refresh.is_file() else None
        needs_probe = not is_join_only(auth)
        service_healthy = healthy(8000, 'health')
        outdated_service = service_healthy and not listen_service_available()
        if pending is not None or not service_healthy or outdated_service:
            start_command = ['/bin/bash', str(ROOT / 'scripts/start.sh'),
                             '--transcribe-only' if needs_probe else '--join-only']
            # Restart the shared service only when no other meeting owns the slot.
            needs_lock = pending is not None or outdated_service or profile == SHOP_AGENT_PROFILE
            with meeting_slot(meeting_id, profile) if needs_lock else nullcontext():
                process = subprocess.Popen(start_command, **options)
                state, reason, code = wait_child(process, meeting_id, job, card, state, deadline)
                if reason or code or not healthy(8000, 'health'):
                    if reason is None and profile == SHOP_AGENT_PROFILE:
                        state = {**state, 'failure_reason': 'service_unavailable'}
                    set_state(job, state, reason or 'failed')
                    return
                if pending is not None and refresh.is_file() and refresh.read_bytes() == pending:
                    refresh.unlink()
        if not listen_service_available():
            if profile == SHOP_AGENT_PROFILE:
                state = {**state, 'failure_reason': 'service_unavailable'}
            set_state(job, state, 'failed')
            return
        if exact_path(job, 'STOP').exists() or time.time() >= deadline:
            set_state(job, state, 'expired' if time.time() >= deadline else 'cancelled')
            return
        if validate_card(card, meeting_id, profile=profile)[1] != digest:
            set_state(job, state, 'cancelled')
            return
        state = set_state(job, state, 'joining')
        process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/meeting_agent.py'),
                                   '--profile', profile, '--authorization', str(card),
                                   '--expected-authorization-sha256', digest], **options)
        state, reason, code = wait_child(process, meeting_id, job, card, state, deadline, meeting=True)
        if (needs_probe and not code and reason != 'cancelled' and not exact_path(job, 'STOP').exists()
                and finalized_after_host_end(output, state)):
            set_state(job, state, 'finished', joined=True)
            return
        if reason is None and time.time() >= deadline:
            reason = 'expired'
        completed = state.get('join_only') or exact_path(output, 'minutes-draft.md').is_file()
        result = 'finished' if not code and state.get('joined') and completed else 'failed'
        if code == ZOOM_SIGN_IN_REQUIRED_EXIT and reason is None and not state.get('joined'):
            state = {**state, 'failure_reason': 'zoom_sign_in_required'}
        if code == ZOOM_AUTOMATED_JOIN_BLOCKED_EXIT and reason is None and not state.get('joined'):
            state = {**state, 'failure_reason': 'zoom_automated_join_blocked'}
        if code == ZOOM_AUDIO_UNAVAILABLE_EXIT and reason is None and state.get('open_microphone'):
            state = {**state, 'failure_reason': 'zoom_microphone_unavailable'}
        if profile == SHOP_AGENT_PROFILE and reason is None:
            if code == ZOOM_JOIN_TIMEOUT_EXIT:
                state = {**state, 'failure_reason': 'zoom_join_timeout'}
            if code == ZOOM_AUDIO_UNAVAILABLE_EXIT:
                state = {**state, 'failure_reason': 'zoom_audio_unavailable'}
        set_state(job, state, reason or result)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        if state.get('capture_provider') == MEETING_BAAS_PROVIDER:
            state = read_state(job) or state
        set_state(job, state, 'failed')


def record_recall_outcome(meeting_id, outcome):
    _, job, card, output = locations(meeting_id, profile=SHOP_AGENT_PROFILE)
    state = read_state(job)
    raw = card.read_bytes()
    auth = json.loads(raw)
    digest = hashlib.sha256(raw).hexdigest()
    if (state is None or state.get('capture_provider') != RECALL_PROVIDER
            or auth.get('capture_provider') != RECALL_PROVIDER
            or state.get('authorization_sha256') != digest or auth.get('meeting_id') != meeting_id
            or not isinstance(outcome, dict)):
        raise ValueError('Recall authorization does not match the local job')
    phase = outcome.get('phase')
    if phase not in {'joining', 'joined', 'finished', 'failed', 'cancelled', 'expired'}:
        raise ValueError('Invalid Recall job phase')
    if state['phase'] in {'finished', 'failed', 'cancelled', 'expired'}:
        if state['phase'] != phase:
            raise ValueError('Recall job is already closed')
        return
    joined = outcome.get('joined') is True or state.get('joined') is True
    if phase == 'finished':
        ended_at = timestamp(outcome['ended_at'])
        if not joined or ended_at > datetime.now(ended_at.tzinfo):
            raise ValueError('Missing verified Recall meeting end')
        validate_auth(auth, now=ended_at, profile=SHOP_AGENT_PROFILE)
        segments = outcome['segments']
        if not isinstance(segments, list) or any(
            not isinstance(segment, dict) or segment.get('role') != 'participant'
            or not isinstance(segment.get('text'), str) for segment in segments
        ):
            raise ValueError('Invalid final Recall transcript')
        segments = [{**segment, 'id': f'T{index:05d}'} for index, segment in enumerate(segments, 1)]
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(exact_path(output, 'transcript-final.json'), {'segments': segments})
        draft_listening_minutes(output, segments, auth, '主持人已结束会议')
        record_host_end(output, auth, digest, ended_at.isoformat())
    reason = outcome.get('failure_reason')
    if isinstance(reason, str) and re.fullmatch(r'[a-z0-9_]{1,80}', reason):
        state = {**state, 'failure_reason': reason}
    set_state(job, state, phase, joined=joined)


def bridge_reply(data, profile):
    structured = profile == SHOP_AGENT_PROFILE
    result = dict(meeting_id=None, accepted=False, phase=None, failure_reason=None) if structured else {}
    if not isinstance(data, dict):
        raise ValueError('invalid meeting command')
    reference = result if structured else None
    if set(data) == {'command'} and isinstance(data['command'], str) and len(data['command']) <= 200:
        reply = command(data['command'], profile=profile, result=reference)
    elif set(data) == {'join_url', 'request_id'}:
        parsed = validated_zoom_link(data['join_url'], data['request_id']) if structured else None
        if parsed is not None and recall_pilot_matches(parsed):
            meeting_id = 'link-' + data['request_id'][:20]
            uncertain = {**result, 'meeting_id': meeting_id, 'accepted': None,
                         'reply': f'{meeting_id} · Recall.ai 入会请求未获确认，请查询状态。'}
            response = relay_recall(data, uncertain)
            return response if response is not None else {'reply': RECALL_NOT_READY, **result}
        reply = direct_join(data['join_url'], data['request_id'], profile=profile, result=reference)
    elif structured and set(data) == {'join_url', 'request_id', 'recall'} and data['recall'] is True:
        reply = direct_join(data['join_url'], data['request_id'], profile=profile, result=reference, recall=True)
        meeting_id = result.get('meeting_id')
        if meeting_id is not None:
            _, job, _, _ = locations(meeting_id, profile=profile)
            state = read_state(job)
            result['accepted'] = bool(state and state.get('capture_provider') == RECALL_PROVIDER
                                      and state['phase'] == 'preparing')
        return {'reply': reply, **result}
    elif structured and set(data) == {'meeting_id', 'recall_outcome'}:
        record_recall_outcome(data['meeting_id'], data['recall_outcome'])
        return {'reply': '已保存 Recall.ai 测试状态。', 'accepted': True}
    elif structured and set(data) in (
        {'join_url', 'request_id', 'meeting_passcode', 'source'}, {'join_url', 'request_id', 'source'}
    ):
        if 'meeting_passcode' in data and not valid_zoom_passcode(data['meeting_passcode']):
            reply = 'Zoom 会议密码格式无效。'
        else:
            reply = direct_join(data['join_url'], data['request_id'], profile=profile, result=reference,
                                meeting_passcode=data.get('meeting_passcode'), source=data['source'])
    else:
        raise ValueError('invalid meeting command')
    if result.get('meeting_id') is not None:
        meeting_id = result['meeting_id']
        _, job, _, _ = locations(meeting_id, profile=profile)
        state = read_state(job)
        if state is not None:
            phase = meeting_state(meeting_id, profile=profile) or state.get('phase')
            reason = state.get('failure_reason')
            result.update(accepted=reason != 'worker_launch_failed',
                          phase=phase if phase in STATES else None,
                          failure_reason=reason if reason in FAILURE_MESSAGES else None)
    return {'reply': reply, **result}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--command', action='store_true')
    mode.add_argument('--run')
    mode.add_argument('--generate-minutes')
    mode.add_argument('--enable-company-minutes', metavar='INCLUDED_MEETING_ID')
    parser.add_argument('--profile', choices=(PROFILE, SHOP_AGENT_PROFILE), default=PROFILE)
    parser.add_argument('--lock-fd', type=int)
    parser.add_argument('--recall-outcome', action='store_true')
    args = parser.parse_args()
    if args.enable_company_minutes is not None:
        if args.profile != SHOP_AGENT_PROFILE:
            parser.error('standing minutes are available only to Shop Agent')
        enable_company_minutes(args.enable_company_minutes)
        print('已保存本人私聊的常驻纪要授权。')
        return
    if args.generate_minutes is not None:
        if args.lock_fd is None or args.profile != SHOP_AGENT_PROFILE:
            parser.error('minutes worker requires a Shop Agent job and its inherited lock')
        with os.fdopen(args.lock_fd, 'a') as lock:
            if not os.path.samestat(os.fstat(lock.fileno()), minutes_generation_lock().stat()):
                parser.error('minutes worker lock does not belong to Shop Agent')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            signal.signal(signal.SIGALRM, cancel_minutes_worker)
            signal.alarm(MINUTES_WORKER_TIMEOUT)
            try:
                minutes_worker(args.generate_minutes)
            finally:
                signal.alarm(0)
        return
    load_dotenv(ROOT / 'config/client.env')
    if args.run is not None:
        if args.lock_fd is None:
            parser.error('worker requires the inherited local job lock')
        with os.fdopen(args.lock_fd, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            worker(args.run, profile=args.profile)
        return
    try:
        allow_large = args.recall_outcome and args.profile == SHOP_AGENT_PROFILE
        limit = 8 * 1024 * 1024 if allow_large else 4096
        raw = sys.stdin.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Meeting command exceeds size limit')
        result = bridge_reply(json.loads(raw), args.profile)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        result = {'reply': '会议请求未完成。请在管理会话核对此场授权编号和本机运行状态。'}
        if args.profile == SHOP_AGENT_PROFILE:
            result.update(meeting_id=None, accepted=False, phase=None, failure_reason=None)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
