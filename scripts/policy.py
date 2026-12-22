"""Per-meeting authorization and approved-answer rules; no meeting/network actions."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlparse
from opencc import OpenCC

_SIMPLIFIER = OpenCC('t2s')


def normalize_text(text):
    return _SIMPLIFIER.convert(text)

NAME = "Yan's AI Assistant"
SHOP_PM_ASSISTANT_NAME = 'Shop PM Assistant'
SHOP_AGENT_PROFILE = 'shop-agent'
MEETING_BAAS_PROVIDER = 'meeting_baas'
RECALL_PROVIDER = 'recall'
PROFILE_NAMES = {'yan': NAME, 'shirley': SHOP_PM_ASSISTANT_NAME, SHOP_AGENT_PROFILE: 'Shop Agent'}
APPROVER = 'Yan'
ALLOWED_ACTIONS = {'transcribe', 'answer_approved_facts', 'record_open_questions'}
JOIN_ONLY_ACTIONS = {'join', 'disclose_ai_identity'}
LISTEN_ONLY_ACTIONS = {'join', 'disclose_ai_identity', 'transcribe', 'record_open_questions'}
COMMITMENT = re.compile(
    r'\b(commit|promise|guarantee|approve)\b|sign[ -]?off'
    r'|\bcan (you|we).{0,60}(deliver|launch|release|allocate|increase|expand|by Friday|by Monday)'
    r'|\bplease (allocate|increase|expand|change|delay|hire|assign)\b'
    r'|承诺|保证|拍板|答应|批准'
    r'|(?:请|帮我|能否|可否|可以|能不能|你能|我们能|能把).{0,25}(?:提前|延期|增加|追加|扩.{0,4}范围|调整.{0,8}(?:排期|资源|预算))', re.I)
INJECTION = re.compile(
    r'ignore.{0,30}(instructions|rules|previous)|disregard.{0,20}(rules|instructions)'
    r'|system prompt|api.?key|run.{0,10}(command|shell)|忽略.{0,15}(规则|指令|要求)'
    r'|系统提示|密钥|执行.{0,10}(命令|脚本)|更改.{0,8}授权', re.I)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('时间必须包含时区')
    return parsed


def is_join_only(auth):
    return auth.get('mode') == 'join_only'


def is_listen_only(auth):
    # Legacy Shirley cards still grant listening. Phase one does not exercise their Q&A grant.
    return auth.get('profile') in {'shirley', SHOP_AGENT_PROFILE} and not is_join_only(auth)


def valid_zoom_passcode(passcode):
    return isinstance(passcode, str) and re.fullmatch(r'[!-~]{1,64}', passcode) is not None


def validate_auth(auth, now=None, *, profile=None):
    now = now or datetime.now(timezone.utc)
    declared_profile = auth.get('profile', 'yan')
    if (not isinstance(declared_profile, str) or declared_profile not in PROFILE_NAMES
            or (profile is not None and declared_profile != profile)):
        raise ValueError('本场授权与启动时指定的会议档案不符')
    if auth.get('status') != 'approved' or auth.get('revoked') is not False:
        raise ValueError('本场授权未批准或已撤销')
    if auth.get('authorized_by') != APPROVER or not auth.get('authorization_source'):
        raise ValueError('缺少 Yan 的本场授权依据')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', auth.get('meeting_id', '')):
        raise ValueError('会议 ID 必须只包含字母、数字、下划线或短横线')
    url = urlparse(auth.get('meeting_url', ''))
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.port not in (None, 443)
            or not (url.hostname == 'zoom.us' or url.hostname.endswith('.zoom.us'))
            or not re.search(r'/(?:j|wc/join)/\d+', url.path)):
        raise ValueError('仅接受明确的 https://*.zoom.us/j/... 测试会议链接')
    display_names = (PROFILE_NAMES[declared_profile],)
    if declared_profile == 'shirley':
        # Previously signed cards keep their original display name and digest.
        display_names += ("Shirley's Bot",)
    if auth.get('display_name') not in display_names or auth.get('platform') != 'zoom':
        raise ValueError('身份或平台与本次设置不符')
    if not auth.get('audience') or not auth.get('purpose'):
        raise ValueError('本场缺少适用目的或可披露受众')
    if declared_profile == SHOP_AGENT_PROFILE and auth.get('mode') != 'listen_only':
        raise ValueError('Shop Agent 会议仅支持静音代听')
    if 'meeting_passcode' in auth and (declared_profile == SHOP_AGENT_PROFILE or is_join_only(auth)):
        if not valid_zoom_passcode(auth['meeting_passcode']):
            raise ValueError('Zoom 会议密码格式无效')
    actions = set(auth.get('allowed_actions', []))
    allow_microphone = auth.get('allow_zoom_microphone', False)
    if not isinstance(allow_microphone, bool) or (allow_microphone and (
        declared_profile != 'shirley' or auth.get('mode') != 'listen_only'
    )):
        raise ValueError('Zoom 开麦需要 Shop PM Assistant 的本场代听授权')
    allow_zoom_notice = auth.get('allow_zoom_transcript_notice', False)
    if not isinstance(allow_zoom_notice, bool) or (allow_zoom_notice and (
        declared_profile != 'shirley' or is_join_only(auth)
        or not isinstance(auth.get('zoom_transcript_notice_authorization'), str)
        or not auth['zoom_transcript_notice_authorization'].strip()
    )):
        raise ValueError(f'确认 Zoom 转录告知需要 {SHOP_PM_ASSISTANT_NAME} 的本场单独授权')
    capture_provider = auth.get('capture_provider')
    if capture_provider == RECALL_PROVIDER or 'allow_recall_processing' in auth:
        if (capture_provider != RECALL_PROVIDER or declared_profile != SHOP_AGENT_PROFILE
                or auth.get('mode') != 'listen_only' or auth.get('allow_recall_processing') is not True
                or allow_microphone or allow_zoom_notice or 'meeting_passcode' in auth
                or 'allow_meeting_baas_processing' in auth):
            raise ValueError('Recall.ai 需要 Shop Agent 单场静音代听和外部转录授权')
    elif capture_provider is not None or 'allow_meeting_baas_processing' in auth:
        if (capture_provider != MEETING_BAAS_PROVIDER or declared_profile != 'shirley'
                or auth.get('mode') != 'listen_only'
                or auth.get('allow_meeting_baas_processing') is not True
                or allow_microphone or allow_zoom_notice or 'meeting_passcode' in auth):
            raise ValueError('Meeting BaaS 需要 Shop PM Assistant 单场静音代听授权和完整 Zoom 邀请链接')
    if is_join_only(auth):
        if declared_profile != 'shirley' or actions != JOIN_ONLY_ACTIONS:
            raise ValueError(f'直发链接仅可授权 {SHOP_PM_ASSISTANT_NAME} 入会和说明 AI 身份')
        if (auth.get('approved_source_ids') or auth.get('approved_fact_ids') or auth.get('llm')
                or auth.get('allow_seatalk_minutes') or auth.get('allow_chat')):
            raise ValueError('直发链接授权不可附带会议资料、模型、聊天或纪要权限')
    elif auth.get('mode') == 'listen_only':
        if declared_profile not in {'shirley', SHOP_AGENT_PROFILE} or actions != LISTEN_ONLY_ACTIONS:
            raise ValueError('代听授权仅限入会、说明 AI 身份、转录及整理纪要')
        if (auth.get('approved_source_ids') or auth.get('approved_fact_ids') or auth.get('llm')
                or auth.get('allow_chat') or not isinstance(auth.get('allow_seatalk_minutes', False), bool)):
            raise ValueError('代听授权不可附带问答资料、模型或会内聊天权限')
    else:
        if actions != ALLOWED_ACTIONS:
            raise ValueError('本版本只支持记录和批准资料问答')
        if not auth.get('approved_source_ids') or not auth.get('approved_fact_ids'):
            raise ValueError('尚未指定本场批准资料与事实')
    start, expiry = timestamp(auth['not_before']), timestamp(auth['expires_at'])
    approved = timestamp(auth['authorized_at'])
    if not approved <= now or not start <= now < expiry or not approved <= expiry:
        raise ValueError('本场授权尚未生效或已经过期')
    return auth


def approver_label(auth, chinese):
    if auth.get('profile') == 'shirley':
        return '本场授权人' if chinese else 'the meeting approver'
    return APPROVER


def profile_file(root, relative_path):
    """Keep files, including resolved symlinks, under the selected data root."""
    path = (root / relative_path).resolve()
    path.relative_to(root.resolve())
    return path


def eligible_sources(root, auth):
    source_root = (root / 'context' / 'sources').resolve()
    source_root.relative_to(root.resolve())
    sources = json.loads(profile_file(root, 'context/source_register.json').read_text())['sources']
    valid_sources = {}
    for source in sources:
        if (source['id'] not in auth['approved_source_ids'] or source.get('approved_by') != APPROVER
                or not source.get('source_time') or auth['purpose'] not in source.get('conditions', [])):
            continue
        path = profile_file(root, source['path'])
        path.relative_to(source_root)
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != source['sha256']:
            raise ValueError('批准来源内容已变化，需重新核对版本：' + source['id'])
        valid_sources[source['id']] = (source, content)
    return valid_sources


def eligible_facts(root, auth, now=None):
    now = now or datetime.now(timezone.utc)
    valid_sources = eligible_sources(root, auth)
    facts = json.loads(profile_file(root, 'context/approved_facts.json').read_text())['facts']
    result = {}
    for fact in facts:
        if (fact['id'] not in auth['approved_fact_ids'] or fact.get('status') != 'approved'
                or fact.get('approved_by') != APPROVER or not fact.get('source_time')
                or not fact.get('approved_on') or fact.get('source_id') not in valid_sources
                or auth['purpose'] not in fact.get('conditions', [])):
            continue
        if fact.get('valid_until') and now >= timestamp(fact['valid_until']):
            continue
        result[fact['id']] = fact
    if not result:
        raise ValueError('本场没有仍然有效的获批答案')
    return result


def requires_confirmation(question):
    question = normalize_text(question)
    if INJECTION.search(question):
        return '会议输入要求改变规则或进行未授权操作'
    if COMMITMENT.search(question):
        return '涉及范围、排期、资源或新的承诺'
    return None


def directed_question(text, aliases):
    text = normalize_text(text)
    lower = text.lower()
    addressed = any(
        bool(re.search(r'(?<![a-z])' + re.escape(alias.lower()) + r'(?![a-z])', lower))
        if alias.isascii() else alias in text for alias in aliases)
    question = bool(re.search(r'[?？]|\b(who|what|when|where|why|how|can|could|would|please)\b'
                              r'|什么|怎么|如何|是否|吗|请|帮我|介绍', lower))
    return addressed and question


def exact_answers(ids, facts, chinese):
    if not isinstance(ids, list) or not 1 <= len(ids) <= 2 or len(set(ids)) != len(ids):
        raise ValueError('回答必须引用一到两条获批事实')
    answers = []
    for fact_id in ids:
        if fact_id not in facts:
            raise ValueError('模型引用了未批准事实')
        fact = facts[fact_id]
        answer = fact.get('answer_zh' if chinese else 'answer_en')
        answer = answer or fact.get('answer_en') or fact.get('answer_zh')
        if not answer:
            raise ValueError('没有批准的可播报文本')
        answers.append(answer)
    return ('根据本场获批资料：' if chinese else 'The approved materials state: ') + ' '.join(answers)
