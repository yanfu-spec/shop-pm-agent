"""Meeting BaaS v2 client for a single authorized Zoom recording."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


API_ROOT = 'https://api.meetingbaas.com/v2'
REQUEST_TIMEOUT = 12
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024
ZOOM_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*zoom\.us')
ZOOM_PATH = re.compile(r'/(?:j|wc/join)/[0-9]{1,20}/?')
S3_HOST = re.compile(r'(?:[a-z0-9][a-z0-9.-]*\.)?s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com')
IN_CALL = {'in_call_not_recording', 'in_call_recording', 'recording_paused', 'recording_resumed'}
TERMINAL = {'completed', 'failed', 'transcription_failed'}
KNOWN_STATUSES = IN_CALL | TERMINAL | {
    'queued', 'pickup_delayed', 'retrying', 'joining_call', 'in_waiting_room', 'in_waiting_for_host',
    'call_ended', 'awaiting_reconciliation', 'transcribing', 'recording_succeeded', 'recording_failed',
    'api_request_stop', 'bot_rejected', 'bot_removed', 'bot_removed_too_early',
    'waiting_room_timeout', 'invalid_meeting_url', 'meeting_error',
}
HTTP_FAILURES = {
    400: 'bad_request', 401: 'unauthorized', 402: 'quota_exhausted', 403: 'forbidden',
    404: 'not_found', 409: 'conflict', 429: 'rate_limited',
}
KNOWN_ERRORS = {
    'api_request_stop', 'bot_rejected', 'bot_removed', 'bot_removed_too_early',
    'waiting_room_timeout', 'invalid_meeting_url', 'meeting_error', 'exiting_meeting_before_record',
    'zoom_not_signed_in', 'zoom_authentication_required', 'zoom_sign_in_required',
}


class MeetingBaasError(RuntimeError):
    """Expose a stable reason without the vendor response, credentials or URLs."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BotSnapshot:
    bot_id: str
    status: str
    joined_at: str | None = None
    exited_at: str | None = None
    transcription_url: str | None = field(default=None, repr=False)
    error_code: str | None = None

    @property
    def has_joined(self):
        return self.joined_at is not None or self.status in IN_CALL

    @property
    def is_terminal(self):
        return self.status in TERMINAL


@dataclass(frozen=True)
class ZoomCredentialSnapshot:
    credential_id: str
    credential_type: str
    state: str


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _uuid(value, code):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise MeetingBaasError(code) from None


def _zoom_credential_snapshot(data):
    credential_id = _uuid(data.get('credential_id'), 'invalid_response')
    credential_type, state = data.get('credential_type'), data.get('state')
    if credential_type not in ('app', 'user') or state not in ('active', 'invalid'):
        raise MeetingBaasError('invalid_response')
    return ZoomCredentialSnapshot(credential_id, credential_type, state)


def _timestamp(value):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (ValueError, TypeError, AttributeError):
        raise MeetingBaasError('invalid_response') from None
    if parsed.tzinfo is None:
        raise MeetingBaasError('invalid_response')
    return value


def _zoom_invite(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048
            or re.search(r'[\s\x00-\x1f\x7f\\#]', value)):
        raise MeetingBaasError('invalid_meeting_url')
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        query = {key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
    except ValueError:
        raise MeetingBaasError('invalid_meeting_url') from None
    if (parsed.scheme != 'https' or not ZOOM_HOST.fullmatch(host)
            or parsed.netloc.casefold() not in {host, host + ':443'}
            or not ZOOM_PATH.fullmatch(parsed.path)
            or query & {'zak', 'obf', 'access_token', 'oauth_token', 'token'}):
        raise MeetingBaasError('invalid_meeting_url')
    return value


def _transcript_artifact_url(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or re.search(r'[\s\x00-\x1f\x7f\\#]', value)):
        raise MeetingBaasError('invalid_artifact_url')
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        query = dict(parse_qsl(parsed.query))
    except ValueError:
        raise MeetingBaasError('invalid_artifact_url') from None
    if (parsed.scheme != 'https' or not S3_HOST.fullmatch(host)
            or parsed.netloc.casefold() not in {host, host + ':443'}
            or not parsed.path.endswith('.json') or not query.get('X-Amz-Signature')):
        raise MeetingBaasError('invalid_artifact_url')
    return value


class MeetingBaasClient:
    def __init__(self, api_key):
        if not isinstance(api_key, str) or not re.fullmatch(r'[!-~]{1,512}', api_key):
            raise MeetingBaasError('invalid_api_key')
        self._api_key = api_key
        self._opener = build_opener(NoRedirects())

    def _json(self, url, *, method='GET', body=None, api=True):
        headers = {'Accept': 'application/json'}
        if api:
            headers['x-meeting-baas-api-key'] = self._api_key
        if body is not None:
            headers['Content-Type'] = 'application/json'
        request = Request(
            url, method=method, headers=headers, data=None if body is None else json.dumps(body).encode(),
        )
        limit = MAX_RESPONSE_BYTES if api else MAX_TRANSCRIPT_BYTES
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT) as response:
                raw = response.read(limit + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            if 300 <= status < 400:
                raise MeetingBaasError('unexpected_redirect') from None
            if not api and status in (401, 403, 404):
                raise MeetingBaasError('artifact_unavailable') from None
            raise MeetingBaasError(HTTP_FAILURES.get(status, 'provider_error')) from None
        except (URLError, OSError, HTTPException):
            raise MeetingBaasError('network_error') from None
        if len(raw) > limit:
            raise MeetingBaasError('response_too_large')
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise MeetingBaasError('invalid_response') from None
        if not isinstance(payload, dict):
            raise MeetingBaasError('invalid_response')
        if not api:
            return payload
        if payload.get('success') is not True or not isinstance(payload.get('data'), dict):
            raise MeetingBaasError('invalid_response')
        return payload['data']

    def create_zoom_app_credential(self, name, client_id, client_secret):
        if not isinstance(name, str) or not name.strip() or re.search(r'[\x00-\x1f\x7f]', name):
            raise MeetingBaasError('invalid_zoom_credential_name')
        if any(not isinstance(value, str) or not re.fullmatch(r'[!-~]+', value)
               for value in (client_id, client_secret)):
            raise MeetingBaasError('invalid_zoom_app_credentials')
        body = {'name': name, 'client_id': client_id, 'client_secret': client_secret}
        try:
            credential = _zoom_credential_snapshot(self._json(API_ROOT + '/zoom-credentials', method='POST', body=body))
            if credential.credential_type != 'app' or credential.state != 'active':
                raise MeetingBaasError('invalid_response')
            return credential.credential_id
        except MeetingBaasError as error:
            if error.code in {'network_error', 'provider_error', 'invalid_response',
                              'response_too_large', 'unexpected_redirect'}:
                raise MeetingBaasError('zoom_credential_create_uncertain') from None
            raise

    def get_zoom_credential(self, credential_id):
        credential_id = _uuid(credential_id, 'invalid_zoom_credential')
        data = self._json(API_ROOT + '/zoom-credentials/' + credential_id)
        credential = _zoom_credential_snapshot(data)
        if credential.credential_id != credential_id:
            raise MeetingBaasError('invalid_response')
        return credential

    def create_bot(self, meeting_url, name, *, max_seconds, zoom_credential_id):
        if type(max_seconds) is not int or not 1 <= max_seconds <= 12 * 3600:
            raise MeetingBaasError('invalid_duration')
        if not isinstance(name, str) or not name.strip() or len(name) > 255 or re.search(r'[\x00-\x1f\x7f]', name):
            raise MeetingBaasError('invalid_bot_name')
        body = {
            'meeting_url': _zoom_invite(meeting_url),
            'bot_name': name,
            'recording_mode': 'audio_only',
            'allow_multiple_bots': False,
            'transcription_enabled': True,
            'transcription_config': {'provider': 'gladia', 'custom_params': {'summarization': False}},
            'timeout_config': {
                'max_recording_duration': max_seconds,
                'waiting_room_timeout': max_seconds,
                'no_one_joined_timeout': max_seconds,
            },
        }
        if zoom_credential_id is not None:
            body['zoom_config'] = {'credential_id': _uuid(zoom_credential_id, 'invalid_zoom_credential')}
        try:
            data = self._json(API_ROOT + '/bots', method='POST', body=body)
            return _uuid(data.get('bot_id'), 'invalid_response')
        except MeetingBaasError as error:
            if error.code in {'network_error', 'provider_error', 'invalid_response',
                              'response_too_large', 'unexpected_redirect'}:
                raise MeetingBaasError('create_uncertain') from None
            raise

    def get_bot(self, bot_id):
        bot_id = _uuid(bot_id, 'invalid_bot_id')
        data = self._json(API_ROOT + '/bots/' + bot_id)
        if _uuid(data.get('bot_id'), 'invalid_response') != bot_id:
            raise MeetingBaasError('invalid_response')
        status = data.get('status')
        if not isinstance(status, str) or status not in KNOWN_STATUSES:
            status = 'unknown'
        error = data.get('error_code')
        error = error.casefold() if isinstance(error, str) else None
        transcription = data.get('transcription')
        return BotSnapshot(
            bot_id=bot_id, status=status, joined_at=_timestamp(data.get('joined_at')),
            exited_at=_timestamp(data.get('exited_at')),
            transcription_url=transcription if isinstance(transcription, str) else None,
            error_code=error if error in KNOWN_ERRORS else None,
        )

    def stop_bot(self, bot_id):
        bot_id = _uuid(bot_id, 'invalid_bot_id')
        self._json(API_ROOT + '/bots/' + bot_id + '/leave', method='POST')

    def transcript(self, snapshot):
        if snapshot.status != 'completed' or not snapshot.transcription_url:
            raise MeetingBaasError('transcript_unavailable')
        data = self._json(_transcript_artifact_url(snapshot.transcription_url), api=False)
        result = data.get('result')
        utterances = result.get('utterances') if isinstance(result, dict) else None
        if not isinstance(utterances, list):
            raise MeetingBaasError('invalid_transcript')
        segments = []
        for utterance in utterances:
            if not isinstance(utterance, dict) or not isinstance(utterance.get('text'), str):
                raise MeetingBaasError('invalid_transcript')
            text = utterance['text'].strip()
            if not text:
                continue
            start, end, speaker = (utterance.get(field) for field in ('start', 'end', 'speaker'))
            if (type(start) not in (int, float) or type(end) not in (int, float)
                    or not 0 <= start <= end <= 86400
                    or (speaker is not None and not isinstance(speaker, str))):
                raise MeetingBaasError('invalid_transcript')
            segments.append({'id': f'T{len(segments) + 1:05d}', 'text': text, 'role': 'participant',
                             'speaker': speaker, 'start': start, 'end': end})
        return segments
