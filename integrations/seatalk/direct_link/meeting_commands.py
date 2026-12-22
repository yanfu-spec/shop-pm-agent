"""Strict owner command payload and the fixed local meeting bridge invocation."""

import re


ZOOM_LINK_HELP = '请单独发送以 https:// 开头的 Zoom 入会链接。可用链接路径为 /j/会议号 或 /wc/join/会议号。'
PREFIX = re.compile(r'^/(?:会议|meeting)(?=\s|$)', re.IGNORECASE)
AUTHORIZATION_ID = re.compile(r'[A-Za-z0-9_-]{1,80}', re.ASCII)
PAGE_NUMBER = re.compile(r'[1-9][0-9]{0,5}', re.ASCII)
EVENT_FINGERPRINT = re.compile(r'[a-f0-9]{64}\Z')
ZOOM_HOST = r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*zoom\.us'
JOIN_URL = re.compile(
    rf"(?i:https://{ZOOM_HOST})(?::443)?/(?:j|wc/join)/[0-9]{{1,20}}/?(?:\?[-a-zA-Z0-9._~!$&'()*+,;=:@/?%]*)?\Z",
    re.ASCII,
)
ZOOM_URL_LIKE = re.compile(
    rf'(?:(?:[a-z][a-z0-9+.-]*:)?//)?(?:[^@\s/?#]+@)?{ZOOM_HOST}(?=[:/?#]|$)[^\s]*\Z',
    re.IGNORECASE | re.ASCII,
)
EMBEDDED_ZOOM_URL = re.compile(
    rf'''(?<![a-z0-9./_-])(?:https?://)?{ZOOM_HOST}(?::[0-9]+)?/[^\s<>"']+''',
    re.IGNORECASE | re.ASCII,
)
PASSCODE_ARGUMENT = re.compile(r'(?:[?&]|&amp;)(?:pwd|passcode)=', re.IGNORECASE | re.ASCII)
ACTIONS = {'加入': '加入', 'join': '加入', '状态': '状态', 'status': '状态',
           '退会': '退会', 'leave': '退会', '纪要': '纪要', 'minutes': '纪要',
           '授权纪要': '授权纪要'}


def is_meeting_message(content):
    return bool(PREFIX.match(content))


def canonical_command(content):
    """Forward only a known action, opaque approval ID and optional page."""
    if not is_meeting_message(content) or len(content) > 160 or '\n' in content or '\r' in content:
        return '/会议'
    parts = content.split()
    if parts[1:] == ['关闭自动纪要']:
        return '/会议 关闭自动纪要'
    if len(parts) not in (3, 4):
        return '/会议'
    action = ACTIONS.get(parts[1].lower())
    if action is None or not AUTHORIZATION_ID.fullmatch(parts[2]):
        return '/会议'
    if len(parts) == 4 and (action != '纪要' or not PAGE_NUMBER.fullmatch(parts[3])):
        return '/会议'
    return ' '.join(['/会议', action, *parts[2:]])


def standalone_zoom_link(text):
    """Classify Zoom-looking one-token inputs, including malformed links for local help."""
    return bool(ZOOM_URL_LIKE.fullmatch(text))


def zoom_join_url(text):
    if len(text) <= 2048 and JOIN_URL.fullmatch(text):
        return text
    return None


def redact_zoom_passcodes(value):
    """Filter Zoom URLs with passcode queries from ordinary or forwarded chat."""
    if isinstance(value, str):
        return EMBEDDED_ZOOM_URL.sub(
            lambda match: '[含口令的 Zoom 链接已省略]' if PASSCODE_ARGUMENT.search(match[0]) else match[0],
            value,
        )
    if isinstance(value, list):
        return [redact_zoom_passcodes(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_zoom_passcodes(item) for key, item in value.items()}
    return value
