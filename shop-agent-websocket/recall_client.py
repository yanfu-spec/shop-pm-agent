"""Recall.ai requests for the Shop PM Agent Zoom pilot."""

from http.client import HTTPException
import json
import math
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


REGIONS = frozenset({'ap-northeast-1', 'eu-central-1', 'us-east-1', 'us-west-2'})
RESOURCE_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
DOWNLOAD_HOST = re.compile(r'(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*')
API_RESPONSE_LIMIT = 2 * 1024**2
TRANSCRIPT_LIMIT = 64 * 1024**2


class RecallError(RuntimeError):
    """An API or download error without credentials, URLs or response bodies."""

    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _resource_id(value):
    if not isinstance(value, str) or not RESOURCE_ID.fullmatch(value):
        raise RecallError('Invalid Recall resource ID')
    return value


def _download_url(value):
    message = 'Recall did not provide a valid HTTPS transcript download URL'
    if not isinstance(value, str) or re.search(r'[\x00-\x20\x7f\\]', value):
        raise RecallError(message)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        if (parsed.scheme != 'https' or parsed.username is not None or parsed.port not in (None, 443)
                or parsed.fragment or not DOWNLOAD_HOST.fullmatch(host)
                or host.endswith(('.local', '.localhost'))):
            raise ValueError
    except ValueError:
        raise RecallError(message) from None
    return value


def _sentences(rows):
    if not isinstance(rows, list):
        raise RecallError('Recall returned an invalid transcript')
    sentences = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('words'), list):
            raise RecallError('Recall returned an invalid transcript entry')
        participant = row.get('participant')
        name = participant.get('name') if isinstance(participant, dict) else None
        speaker = name.strip() if isinstance(name, str) and name.strip() else '发言人待核'
        words = []
        start = None
        for word in row['words']:
            if not isinstance(word, dict) or not isinstance(word.get('text'), str):
                raise RecallError('Recall returned an invalid transcript word')
            text = word['text'].strip()
            if not text:
                continue
            words.append(text)
            stamp = word.get('start_timestamp')
            relative = stamp.get('relative') if isinstance(stamp, dict) else None
            if start is None and type(relative) in (int, float) and 0 <= relative < math.inf:
                start = relative
        if words:
            sentences.append({'role': 'participant', 'speaker': speaker,
                              'start': start, 'text': ' '.join(words)})
    return sentences


class RecallClient:
    def __init__(self, api_key, region, *, timeout=15.0):
        if not isinstance(region, str) or region not in REGIONS:
            raise RecallError('Unsupported Recall region')
        if not isinstance(api_key, str) or not re.fullmatch(r'[!-~]+', api_key):
            raise RecallError('Missing or invalid Recall API key')
        self._base_url = f'https://{region}.recall.ai/api/v1'
        self._authorization = f'Token {api_key}'
        self._timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def _request(self, operation, method, url, *, body=None, authorize=True,
                 limit=API_RESPONSE_LIMIT):
        headers = {'Accept': 'application/json'}
        if authorize:
            headers['Authorization'] = self._authorization
        if body is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(body).encode('utf-8')
        try:
            request = Request(url, data=body, headers=headers, method=method)
            with self._opener.open(request, timeout=self._timeout) as response:
                if limit is None:
                    return None
                data = response.read(limit + 1)
        except HTTPError as error:
            error.close()
            raise RecallError(f'Recall {operation} failed (HTTP {error.code})',
                              status_code=error.code) from None
        except (OSError, HTTPException, ValueError):
            raise RecallError(f'Recall {operation} could not be completed') from None
        if len(data) > limit:
            raise RecallError(f'Recall {operation} response exceeded the size limit')
        try:
            return json.loads(data)
        except (UnicodeError, ValueError, RecursionError):
            raise RecallError(f'Recall {operation} returned invalid JSON') from None

    def create_bot(self, join_url, display_name, metadata=None):
        if metadata is not None and (not isinstance(metadata, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in metadata.items())):
            raise RecallError('Recall bot metadata must contain string keys and values')
        payload = {
            'meeting_url': join_url,
            'bot_name': display_name,
            'metadata': metadata or {},
            'automatic_leave': {
                'waiting_room_timeout': 300,
                'noone_joined_timeout': 300,
                'in_call_not_recording_timeout': 300,
                'in_call_recording_timeout': 1500,
            },
            'recording_config': {
                'video_mixed_mp4': None,
                'transcript': {'provider': {'recallai_streaming': {
                    'mode': 'prioritize_accuracy', 'language_code': 'auto',
                }}},
            },
        }
        result = self._request('bot creation', 'POST', self._base_url + '/bot/', body=payload)
        return _resource_id(result.get('id') if isinstance(result, dict) else None)

    def leave_bot(self, bot_id):
        bot_id = _resource_id(bot_id)
        self._request('bot removal', 'POST', f'{self._base_url}/bot/{bot_id}/leave_call/',
                      limit=None)

    def fetch_transcript(self, transcript_id):
        transcript_id = _resource_id(transcript_id)
        artifact = self._request('transcript lookup', 'GET',
                                 f'{self._base_url}/transcript/{transcript_id}/')
        data = artifact.get('data') if isinstance(artifact, dict) else None
        link = _download_url(data.get('download_url') if isinstance(data, dict) else None)
        rows = self._request('transcript download', 'GET', link, authorize=False,
                             limit=TRANSCRIPT_LIMIT)
        return _sentences(rows)
