"""Build evidence-linked minutes on this Mac from the final Zoom transcript."""

from datetime import datetime, timezone
import re
from zoneinfo import ZoneInfo

from policy import COMMITMENT, PROFILE_NAMES, SHOP_AGENT_PROFILE, SHOP_PM_ASSISTANT_NAME, normalize_text


OPEN = re.compile(
    r'待确认|待定|待拍板|未定|尚未(?:确认|决定)|还没(?:定|确认|决定)|没有(?:定下来|结论)'
    r'|(?:需要|请|交给|留给|等).{0,18}(?:拍板|定夺|审批|批准|确认(?:.{0,8}(?:方案|范围|排期|预算)))'
    r'|(?:范围|排期|日期|预算|资源).{0,12}(?:还没|待定|要确认|需要确认)'
    r'|\b(?:tbd|pending|unconfirmed|undecided|still open|not yet decided|not decided|no decision|'
    r'need(?:s)? (?:a decision|approval|sign.off|to decide|to confirm)|decision from)\b', re.I)
DECISION = re.compile(
    r'已(?:经)?(?:决定|确认|定稿|通过|拍板)|(?:决定|结论)(?:是|如下|[:：])|就(?:按|这么定)|达成一致'
    r'|\b(?:we (?:have )?(?:agreed|decided)|agreed to|decision is|approved to|settled on)\b', re.I)
PROPOSAL = re.compile(r'建议|提议|倾向|(?:如果|假如).{0,18}(?:决定|确认)|\b(?:propos\w*|suggest\w*|if we|maybe|might)\b', re.I)
ACTION = re.compile(
    r'待办|跟进|后续.{0,12}(?:负责|更新|补充|发送|同步|检查|核对)|(?:由.{1,18}|我来|我会|你来).{0,10}(?:负责|更新|补充|发|跟进|确认|核对|整理)'
    r'|负责|[请让].{1,18}(?:更新|补充|发出|跟进|核对|整理)'
    r'|\b(?:action items?|follow[ -]?up|takes? ownership|is responsible for|will (?:send|share|update|review|check|draft|prepare|follow up|deliver|confirm))\b', re.I)
FILLER = re.compile(r'^(?:(?:hello|hi|hey|yes|ok(?:ay)?|thanks|thank you|bye|嗯|呃|哦|啊|好(?:的)?|对|谢谢|再见)[\s,.!?，。！？]*)+$', re.I)
MAX_HIGHLIGHTS = 4


def category(text):
    normalized = normalize_text(text)
    if OPEN.search(normalized):
        return 'open'
    decision = DECISION.search(normalized)
    question = '?' in normalized or '？' in normalized
    if decision and not question and not PROPOSAL.search(normalized):
        return 'decision'
    if COMMITMENT.search(normalized) and not decision:
        return 'open'
    if ACTION.search(normalized):
        return 'action'
    return 'discussion'


def offset(seconds):
    if not isinstance(seconds, (int, float)) or not 0 <= seconds < 86400:
        return '时间待核'
    whole = int(seconds)
    return f'{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}'


def excerpts(segments):
    seen = set()
    for segment in segments:
        if segment.get('role') != 'participant':
            continue
        text = ' '.join((segment.get('text') or '').split())
        key = re.sub(r'[\s\W]+', '', normalize_text(text).casefold())
        if not key or key in seen or FILLER.fullmatch(text):
            continue
        seen.add(key)
        speaker = ' '.join(str(segment.get('speaker') or '发言人待核').split())
        source = f'{offset(segment.get("start"))} · {segment["id"]} · {speaker}'
        excerpt = text if len(text) <= 360 else text[:360].rstrip() + '…'
        yield category(text), f'- {excerpt}\n  [{source}]'


def draft_listening_minutes(folder, segments, auth, status):
    groups = {name: [] for name in ('open', 'action', 'decision', 'discussion')}
    for kind, excerpt in excerpts(segments):
        groups[kind].append(excerpt)
    name = PROFILE_NAMES[SHOP_AGENT_PROFILE] if auth.get('profile') == SHOP_AGENT_PROFILE else SHOP_PM_ASSISTANT_NAME
    lines = [f'# {name} · 会后纪要草稿', '', f'会议编号 {auth["meeting_id"]} · {status}',
             f'生成时间 {datetime.now(timezone.utc).isoformat(timespec="seconds")}', '',
             '根据本场语音转录摘录，供 PM 核对。责任人和截止时间以发言为准，缺失项待补。']
    for key, title, empty in (
        ('open', '需 PM 拍板及待确认', '未识别到明确提出的待拍板或待确认事项。'),
        ('action', '待办候选', '未识别到明确提出的跟进动作。'),
        ('decision', '会上明确结论', '未识别到明确表述的会议结论。'),
    ):
        lines.extend(['', '## ' + title, '', *(groups[key] or [empty])])
    discussion = groups['discussion']
    if discussion:
        count = min(len(discussion), MAX_HIGHLIGHTS)
        indices = (0,) if count == 1 else (i * (len(discussion) - 1) // (count - 1) for i in range(count))
        lines.extend(['', '## 讨论摘录', '', *(discussion[i] for i in indices)])
    (folder / 'minutes-draft.md').write_text('\n'.join(lines) + '\n')


CLOSE_SENTENCES = re.compile(r'(?<=[。！？；!?;])\s*|(?<=\.)\s+(?=[A-Z])')
CLOSE_CJK_SPACE = re.compile(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])')
CLOSE_PUNCT_SPACE = re.compile(r'\s*([，。！？、；：])\s*')
CLOSE_INTERJECTION = re.compile(r'(^|[，、。！？；,.!?]\s*|\s+)[嗯呃哦啊诶]+(?:[，,]\s*|(?=\s|[。！？；]|$))')
CLOSE_DANGLING = re.compile(r'(?:把|可以|发回|发给|收到|需要|输出|例如)[。.]$')
CLOSE_DISCOURSE = re.compile(r'^(?:(?:然后|那)?\s*(?:OK|Okay)[，,]\s*|然后(?=后续|下午|今天|现在)|那(?=主要|现在|接下来))', re.I)
CLOSE_CLOSING = re.compile(
    r"(?:那?这(?:个)?就是(?:我们)?(?:本次|这次|今天)(?:会议|会)(?:的)?主要内容|"
    r"thanks? (?:all|for joining)|thank you all|best wishes to (?:all of )?us|that's all(?: for today's meeting)?)[。.!！]?",
    re.I,
)
CLOSE_REPEATED_AGENDA = re.compile(r'^(?:然后)?(?:今天|本次|本场)(?:的话)?(?:我们)?主要(?:就是)?(?:要|想)验证(?:一下)?(?:这个|本次)流程(?:是否|能否|能不能)(?:跑得?通|打通)[。.!！]?$', re.I)
CLOSE_DEPENDENCY = re.compile(
    r'^(?:前提(?:是|为)|条件(?:是|为)|但(?:仅限于|须等|要等|只有)|仅当|取决于|'
    r'(?:but\s+)?(?:only if|subject to|dependent on|pending|contingent on)\b)', re.I,
)
CLOSE_IF = re.compile(r'^(?:如果|假如|要是|除非|if\b|unless\b|assuming\b)', re.I)
CLOSE_MAIN_CLAUSE = re.compile(
    r'[，,]|(?:则|那么|的话)(?:我|我们|可以|需要|会|将)|'
    r'\b(?:we|i|they|he|she)\s+(?:will|would|might|can|could|should|must|agreed|decided)\b', re.I,
)
CLOSE_FILLER = re.compile(
    r'^(?:(?:hello(?: everyone)?|hi(?: everyone)?|hey|yeah|yep|you know|i mean|okay|ok|alright|right|'
    r'yes|no|good|great|thanks(?: everyone)?|thank you(?: very much)?|bye|um|uh|can (?:you|everyone) hear me|'
    r'嗯|啊|诶|呃|哦|'
    r'好(?:的|了)?|对(?:的)?|是(?:的)?|可以|行|谢谢(?:大家)?|辛苦(?:大家)?|明白(?:了)?|知道了|'
    r'听得见|能听到|(?:能)?听得?[到见]吗|大家好|你好|再见)[\s,.!?，。！？、；;]*)+$', re.I,
)
CLOSE_GREETING = re.compile(
    r"(?:today,?\s+)?(?:thanks|thank you)(?: all)? for joining(?: (?:us|today))?(?: [\w'-]+){0,3}[.!]?",
    re.I,
)
CLOSE_AGENDA = re.compile(
    r'(?:本次|本场|这次|今天)(?:会议|主要|我们)?[^。]{0,22}(?:讨论|对齐|评审|复盘|议题|测试|验证|验收)|'
    r'会议(?:的)?(?:目标|议题|主题|目的)|\b(?:the agenda (?:is|covers|includes)|the purpose of (?:this|the) meeting|'
    r"today we(?: are|[’']re) (?:(?:going to )?(?:discuss|review)|discussing|reviewing)|"
    r"we(?: are|[’']re) here to (?:discuss|review))\b", re.I,
)
CLOSE_UNCERTAIN = re.compile(
    r'如果|假如|要是|除非|前提|取决于|有条件|条件(?:是|为)|只有|仅当|须等|要等|视情况|可能|或许|暂定|拟议|倾向|建议|提议|'
    r'还需|还要确认|尚待|未(?:决定|拍板|确定|批准|达成一致)|没有(?:达成一致|决定|确认)|'
    r'不能确认|我觉得|我认为|'
    r'\b(?:if|unless|until|assuming|provided that|subject to|conditional(?:ly)?|might|could|would|should|'
    r'maybe|probably|tentativ\w*|propos\w*|recommend\w*|suggest\w*|whether|consider\w*|'
    r'depends? on|dependent on|contingent on|pending|need to confirm|not yet|i think|i believe|i guess|'
    r'did not agree|didn.t agree)\b', re.I,
)
CLOSE_CONFIRM_EN = re.compile(
    r'^(?:we (?:have )?(?:decided|agreed)\b|(?:the|our) (?:decision|agreement) (?:is|was)\b)', re.I,
)
CLOSE_UNDECIDED = re.compile(
    r'(?:尚未|还未|没有|还没|未)(?:达成一致|决定|拍板)|'
    r'\b(?:no (?:decision|agreement)|not (?:yet )?(?:agreed|decided)|didn.t (?:agree|decide))\b', re.I,
)
CLOSE_QUESTION = re.compile(r'[?？]|^(?:是否|要不要|能否|可否|如何|怎么|需不需要|请问)')
CLOSE_OPEN = re.compile(
    r'待(?:确认|定|拍板|核实)|尚未(?:确认|决定)|还没(?:想好|定下来|确认|决定)|没有(?:定下来|结论)|'
    r'(?:还需(?:要)?|仍需(?:要)?|尚需(?:要)?|请(?!求|示|入会))[^，。！？；]{0,16}(?:拍板|定夺|审批|批准|确认)|'
    r'\b(?:tbd|pending|unconfirmed|undecided|still open|not yet decided|need(?:s)? (?:a decision|approval|sign.off|to decide|to confirm))\b', re.I,
)
CLOSE_CHECK = re.compile(
    r'(?:核对|检查|验证|确认|看看|看一下|尚不确定|待核实).{0,46}(?:能不能|能否|是否|有没有|准确不准确|符不符合)|'
    r'(?:还不知道|不确定|还有待)(?:是否|能否|能不能|验证|核对|确认)|'
    r'\b(?:verify|check|need to see) (?:if|whether)\b', re.I,
)
CLOSE_CHECK_CLAUSE = re.compile(r'(?:^|[，,])(?:然后|再|并)?(?:要|会|将)?(?:核对|检查|验证|确认|看看|看一下)\s*', re.I)
CLOSE_PROGRESS = re.compile(
    r'(?:已经|已)成功(?:地|的)?(?:进入|完成|通过|送达|上线|取得|部署|发布)|(?:已完成|已收到|已上线|已入会|已送达|已经跑通)|'
    r'\b(?:has|have|had|already) (?:successfully )?(?:joined|shipped|completed|received|delivered)\b', re.I,
)
CLOSE_PLAN = re.compile(
    r'(?:接下来|下一步|后续|会后|会议结束后).{0,36}(?:结束|核对|检查|确认|跟进|跟踪|追踪|反馈|发送|演示|安排|补充|更新)|'
    r'(?:我们|我|团队|PM)(?:就)?(?:会|将|打算|计划|准备)[^。！？；]{0,60}(?:跟进|跟踪|追踪|反馈|演示|核对|安排|更新|补充)|'
    r'(?:会在|定于|安排在|将于)[^。]{0,20}(?:开始|举行)|请(?:大家|各位|参会者).{0,14}(?:参加|出席|准备)', re.I,
)
CLOSE_SPEAKER_PLACEHOLDER = re.compile(
    r'(?:(?:unknown(?: speaker)?|speaker|participant|attendee|发言人|说话人|参与者|参会者|未知发言者|未知)'
    r'[\s#_\-]*(?:\d+|[A-Z]|待核|未知)?|待核)', re.I,
)
CLOSE_SELF_OWNER = re.compile(r'(?:^|[，,；;])\s*(?:我(?:会|来|负责|承诺)|i(?:\s+will\b|[’\']ll\b))', re.I)
CLOSE_ACTION_EN = re.compile(
    r'(?:\b(?:i|we|they)(?:[’\']ll|\s+will)\s+(?:send|share|update|review|check|draft|prepare|follow up|'
    r'deliver|confirm|document|test|demo|demonstrate|show)\b|\b(?:the )?next steps? (?:is|are|will be)\b)', re.I,
)
CLOSE_QUOTING = re.compile(r'\b(?:said|says|quoted)\b|(?:说|表示)[：，]', re.I)
CLOSE_NAMED_OWNER = re.compile(
    r'(?:\b(?:PIC|Owner)|负责人)\s*(?:[:：=]|是|为)\s*([^，、。；;,!.?！？\n]{1,30})|'
    r'由\s*([\u4e00-\u9fffA-Za-z0-9._ -]{1,18}?)\s*(?:负责|跟进)', re.I,
)
CLOSE_RELATED_PARTY = re.compile(
    r'(?:相关方|涉及方|相关团队|参与方|\bstakeholders?)\s*(?:[:：=]|是|为)\s*([^，、。；;,!.?！？\n]{1,30})', re.I,
)
CLOSE_DUE = re.compile(
    r'(?:截止(?:日期|时间)?|预计完成(?:日期|时间))\s*(?:[:：]|为|是|在)\s*([^，。；;,!?！？]{1,30})|'
    r'((?:(?:今天|明天|后天|本周|下周|这周|周|星期)(?:[一二三四五六日天]|上午|中午|下午|晚上)?|'
    r'\d{1,2}月\d{1,2}[日号]|\d{4}-\d{1,2}-\d{1,2})\s*(?:[之以]?前|截止))|'
    r'\b(by\s+(?:(?:next|this)\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|'
    r'today|tomorrow|eod|end of (?:day|week)|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)|'
    r'(?:today|tomorrow|this (?:morning|afternoon|evening))(?=[.!]?\s*$))\b|'
    r'(?:会|将)?(?:在|于)((?:今天|明天|后天)?(?:下午|上午|中午|晚上)[一二两三四五六七八九十零〇\d]{1,4}点(?:半|\d{1,2}分)?)(?=开始|举行|召开)', re.I,
)


def normalize_transcript_spacing(text):
    """Clean Chinese ASR token boundaries without joining Latin words or names."""
    text = ' '.join(text.split())
    text = CLOSE_INTERJECTION.sub(r'\1', text)
    text = CLOSE_CJK_SPACE.sub('', text)
    return CLOSE_PUNCT_SPACE.sub(r'\1', ' '.join(text.split()))


def close_classification(normalized):
    uncertain = bool(CLOSE_UNCERTAIN.search(normalized))
    action = ACTION.search(normalized) or CLOSE_ACTION_EN.search(normalized) or CLOSE_PLAN.search(normalized)
    if CLOSE_QUESTION.search(normalized):
        return 'open', None
    if not (action and CLOSE_SELF_OWNER.search(normalized)):
        if CLOSE_UNDECIDED.search(normalized):
            return 'decision', '待定或未达成一致'
        if CLOSE_OPEN.search(normalized):
            return 'open', None
    decision = DECISION.search(normalized)
    explicit = CLOSE_CONFIRM_EN.search(normalized) or (decision and re.search(r'[\u4e00-\u9fff]', decision[0]))
    if explicit or (decision and uncertain):
        if uncertain or PROPOSAL.search(normalized):
            return 'decision', '有条件或待确认'
        return 'decision', '明确决定表述'
    if action:
        return 'action', '有条件或待确认' if uncertain else '会上提出'
    if CLOSE_CHECK.search(normalized):
        return 'open', None
    if CLOSE_PROGRESS.search(normalized) and not uncertain:
        return 'discussion', '会上报告的进展'
    if PROPOSAL.search(normalized):
        return 'discussion', '会上提出的建议'
    return 'discussion', '会上说明'


def close_field(pattern, text):
    match = pattern.search(text)
    if match is None:
        return None
    return next(value.strip() for value in match.groups() if value is not None) or None


def close_fragments(raw):
    fragments = []
    dangling_condition = False
    for fragment in CLOSE_SENTENCES.split(normalize_transcript_spacing(raw)):
        text = CLOSE_DISCOURSE.sub('', fragment.strip())
        if not text or (len(text) <= 96 and (CLOSE_FILLER.fullmatch(text) or CLOSE_GREETING.fullmatch(text)
                                            or CLOSE_CLOSING.fullmatch(text))):
            continue
        normalized = normalize_text(text)
        has_condition = bool(CLOSE_IF.search(normalized) and not CLOSE_MAIN_CLAUSE.search(normalized))
        if fragments and CLOSE_DANGLING.search(fragments[-1]):
            fragments[-1] = normalize_transcript_spacing(fragments[-1][:-1] + ' ' + text)
        elif fragments and (CLOSE_DEPENDENCY.search(normalized) or has_condition or dangling_condition):
            fragments[-1] += ' ' + text
            dangling_condition = False
        else:
            fragments.append(text)
            dangling_condition = has_condition
    return fragments


def close_speakers_and_items(segments):
    speakers = []
    groups = {key: [] for key in ('open', 'action', 'conclusions')}
    seen = set()
    participant_turns = 0
    agenda = None
    for segment in segments:
        if not isinstance(segment, dict) or segment.get('role') != 'participant':
            continue
        raw = segment.get('text')
        if not isinstance(raw, str) or not raw.strip():
            continue
        participant_turns += 1
        speaker = segment.get('speaker')
        speaker = ' '.join(speaker.split()) if isinstance(speaker, str) else ''
        if len(speaker) > 60 or CLOSE_SPEAKER_PLACEHOLDER.fullmatch(speaker):
            speaker = ''
        if speaker and speaker not in speakers:
            speakers.append(speaker)
        for text in close_fragments(raw):
            normalized = normalize_text(text)
            key = re.sub(r'[\W_]+', '', normalized.casefold())
            if len(key) < 4 or key in seen:
                continue
            seen.add(key)
            kind, status = close_classification(normalized)
            if agenda is None and CLOSE_AGENDA.search(normalized):
                agenda = text
                if kind in {'discussion', 'open'}:
                    continue
            if agenda and CLOSE_REPEATED_AGENDA.fullmatch(text):
                continue
            if kind == 'action' and CLOSE_CHECK.search(normalized):
                clause = CLOSE_CHECK_CLAUSE.search(text)
                if clause and text[clause.end():].strip():
                    check = text[clause.end():].strip()
                    groups['open'].append((check, speaker, None))
                    if clause.start() > 0:
                        text = text[:clause.start()] + '，再核对待确认问题。'
            bucket = 'conclusions' if kind in {'decision', 'discussion'} else kind
            groups[bucket].append((text, speaker, status))
    return speakers, groups, agenda, participant_turns


def render_close_meeting_minutes(segments, meeting_id, ended_at):
    """Build a local transcript digest without adding unverified facts."""
    if not isinstance(ended_at, datetime) or ended_at.utcoffset() is None:
        raise ValueError('Meeting end time must include a time zone')
    speakers, groups, agenda, participant_turns = close_speakers_and_items(segments)
    if not agenda and not any(groups.values()):
        return None
    ended_local = ended_at.astimezone(ZoneInfo('Asia/Shanghai'))
    shown_speakers = '、'.join(speakers[:8]) or '未识别'
    if len(speakers) > 8:
        shown_speakers += f'等 {len(speakers)} 位'
    if agenda is None:
        agenda = '根据本场转录记录讨论内容，未识别到单独说明的会议议题。'
    lines = [
        'Zoom 会议纪要',
        f'时间 {ended_local:%Y-%m-%d %H:%M}（北京时间，会议结束）',
        f'可识别发言者 {shown_speakers}',
        '', '01｜会议背景', agenda,
    ]
    sections = (('conclusions', '02｜关键结论'), ('open', '03｜待确认问题'), ('action', '04｜行动项'))
    for key, title in sections:
        items = groups[key]
        if not items:
            continue
        lines.extend(('', title))
        for index, (item, speaker, status) in enumerate(items, 1):
            owner = close_field(CLOSE_NAMED_OWNER, item)
            if key == 'conclusions':
                entry = f'{index}. [{status}] {item}'
            elif key == 'open':
                related = close_field(CLOSE_RELATED_PARTY, item)
                entry = f'{index}. {item}\n   PIC {owner or "待确认"} ｜ 相关方 {related or "待确认"}'
            else:
                if not owner and CLOSE_SELF_OWNER.search(item) and not CLOSE_QUOTING.search(item):
                    owner = speaker
                due = close_field(CLOSE_DUE, item)
                entry = (f'{index}. {item}\n   PIC {owner or "待确认"} ｜ '
                         f'预计完成时间 {due or "待确认"} ｜ 状态 {status}')
            lines.append(entry)
    empty = [title[3:] for name, title in sections if not groups[name]]
    if empty:
        lines.extend(('', f'未从转录识别到明确{"、".join(empty)}。'))
    lines.extend((
        '', '来源 本场 Zoom 会议的最终语音转录，本机自动整理，待核对。',
        f'覆盖 依据收到的 {participant_turns} 条非空发言片段，未核实转录覆盖率。',
        f'会议编号 {meeting_id}',
    ))
    return '\n'.join(lines) + '\n'
