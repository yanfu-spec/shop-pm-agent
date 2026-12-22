"""Authenticate and normalize Recall.ai status webhooks."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import json
import time


_EVENT_TYPES = frozenset({
    'bot.in_waiting_room',
    'bot.in_call_not_recording',
    'bot.in_call_recording',
    'bot.recording_permission_denied',
    'bot.call_ended',
    'bot.fatal',
    'bot.done',
    'recording.failed',
    'transcript.done',
    'transcript.failed',
})
_REASON_EVENTS = frozenset({
    'bot.recording_permission_denied',
    'bot.call_ended',
    'bot.fatal',
    'recording.failed',
    'transcript.failed',
})


class RecallWebhookError(ValueError):
    """Reject an invalid request without exposing its contents."""


@dataclass(frozen=True)
class RecallEvent:
    event_type: str
    bot_id: str
    transcript_id: str | None
    ended_reason: str | None
    event_time: str
    message_id: str


def _decode_base64(value: str) -> bytes:
    return base64.b64decode(value + '=' * (-len(value) % 4), validate=True)


def _verify_signature(
    body: bytes,
    headers: Mapping[str, str],
    secret: str,
    now: Callable[[], float],
    tolerance_seconds: int,
) -> str:
    header_names = ('id', 'timestamp', 'signature')
    normalized = {name.lower(): value for name, value in headers.items()}
    for prefix in ('webhook-', 'svix-'):
        values = tuple(normalized.get(prefix + name) for name in header_names)
        if all(isinstance(value, str) and value for value in values):
            break
    else:
        raise RecallWebhookError('Missing Recall signature headers')
    message_id, timestamp, signatures = values

    if not message_id.isascii() or not message_id.isprintable():
        raise RecallWebhookError('Invalid Recall message ID')
    if not timestamp.isascii() or not timestamp.isdecimal():
        raise RecallWebhookError('Invalid Recall signature timestamp')
    try:
        delivered_at = int(timestamp)
    except ValueError:
        raise RecallWebhookError('Invalid Recall signature timestamp') from None
    current_time = now()
    if not current_time - tolerance_seconds <= delivered_at <= current_time + tolerance_seconds:
        raise RecallWebhookError('Recall signature timestamp is outside the allowed window')

    if not isinstance(secret, str) or not secret.startswith('whsec_'):
        raise RecallWebhookError('Invalid Recall signing secret')
    try:
        key = _decode_base64(secret.removeprefix('whsec_'))
    except ValueError:
        raise RecallWebhookError('Invalid Recall signing secret') from None
    if not key:
        raise RecallWebhookError('Invalid Recall signing secret')

    signed = f'{message_id}.{timestamp}.'.encode('ascii') + body
    expected = hmac.digest(key, signed, 'sha256')
    for signature in signatures.split():
        version, _, encoded = signature.partition(',')
        if version != 'v1':
            continue
        try:
            candidate = _decode_base64(encoded)
        except ValueError:
            continue
        if hmac.compare_digest(expected, candidate):
            return message_id
    raise RecallWebhookError('Invalid Recall signature')


def parse_recall_event(
    body: bytes,
    headers: Mapping[str, str],
    secret: str,
    *,
    now: Callable[[], float] = time.time,
    tolerance_seconds: int = 300,
) -> RecallEvent:
    """Verify raw HTTP request bytes before interpreting the signed event."""
    message_id = _verify_signature(body, headers, secret, now, tolerance_seconds)
    try:
        payload = json.loads(body.decode('utf-8'))
    except (ValueError, RecursionError):
        raise RecallWebhookError('Invalid Recall webhook payload') from None
    try:
        event_type = payload['event']
        if not isinstance(event_type, str) or event_type not in _EVENT_TYPES:
            raise RecallWebhookError('Unsupported Recall webhook event')
        envelope = payload['data']
        status = envelope['data']
        updated_at = status['updated_at']
        bot_id = envelope['bot']['id']
        transcript_id = envelope['transcript']['id'] if event_type.startswith('transcript.') else None
        ended_reason = status.get('sub_code') if event_type in _REASON_EVENTS else None
    except (KeyError, TypeError):
        raise RecallWebhookError('Invalid Recall webhook payload') from None

    ids = (bot_id, transcript_id) if event_type.startswith('transcript.') else (bot_id,)
    if not all(isinstance(value, str) and value.strip() for value in ids):
        raise RecallWebhookError('Invalid Recall webhook payload')
    if ended_reason is not None and not isinstance(ended_reason, str):
        raise RecallWebhookError('Invalid Recall webhook payload')
    if not isinstance(updated_at, str):
        raise RecallWebhookError('Invalid Recall event timestamp')
    try:
        when = datetime.fromisoformat(updated_at.replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError
        event_time = when.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise RecallWebhookError('Invalid Recall event timestamp') from None
    return RecallEvent(event_type, bot_id, transcript_id, ended_reason, event_time, message_id)
