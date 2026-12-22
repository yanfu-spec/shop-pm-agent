import base64
from dataclasses import asdict
import hmac
import json
import unittest

from recall_events import RecallWebhookError, parse_recall_event


KEY = b'test-only webhook key'
SECRET = 'whsec_' + base64.b64encode(KEY).decode('ascii')
MESSAGE_ID = 'msg_test'
NOW = 1796205600


def payload(event_type):
    kind, code = event_type.split('.', maxsplit=1)
    body = {
        'event': event_type,
        'data': {
            'data': {'code': code, 'sub_code': None, 'updated_at': '2026-12-02T12:00:00.000Z'},
            'bot': {'id': 'bot-test', 'metadata': {'meeting_title': '不保留会议标题'}},
        },
    }
    if kind == 'transcript':
        body['data']['transcript'] = {'id': 'transcript-test', 'metadata': {}}
    if kind in ('recording', 'transcript'):
        body['data']['recording'] = {'id': 'recording-test', 'metadata': {}}
    return body


def encode(body):
    return json.dumps(body, ensure_ascii=False, indent=2).encode('utf-8')


def headers_for(raw, timestamp=NOW, prefix='Webhook'):
    signed = f'{MESSAGE_ID}.{timestamp}.'.encode('ascii') + raw
    signature = base64.b64encode(hmac.digest(KEY, signed, 'sha256')).decode('ascii')
    return {
        f'{prefix}-Id': MESSAGE_ID,
        f'{prefix}-Timestamp': str(timestamp),
        f'{prefix}-Signature': f'v1,{signature}',
    }


class RecallEventsTests(unittest.TestCase):
    def parse(self, raw, headers=None, secret=SECRET, **kwargs):
        if headers is None:
            headers = headers_for(raw)
        return parse_recall_event(raw, headers, secret, now=lambda: NOW, **kwargs)

    def test_bot_and_transcript_events_keep_only_normalized_fields(self):
        examples = {
            'bot.in_waiting_room': None,
            'bot.in_call_not_recording': None,
            'bot.in_call_recording': None,
            'bot.recording_permission_denied': 'zoom_local_recording_request_denied_by_host',
            'bot.call_ended': 'call_ended_by_host',
            'bot.fatal': 'meeting_ended',
            'bot.done': None,
            'recording.failed': 'test_recording_error',
            'transcript.done': None,
            'transcript.failed': 'zoom_global_captions_disabled',
        }
        for event_type, reason in examples.items():
            with self.subTest(event_type=event_type):
                body = payload(event_type)
                body['data']['data']['sub_code'] = reason
                result = self.parse(encode(body))
                self.assertEqual(asdict(result), {
                    'event_type': event_type,
                    'bot_id': 'bot-test',
                    'transcript_id': 'transcript-test' if event_type.startswith('transcript.') else None,
                    'ended_reason': reason,
                    'event_time': '2026-12-02T12:00:00+00:00',
                    'message_id': MESSAGE_ID,
                })

    def test_legacy_headers_and_signature_rotation(self):
        raw = encode(payload('bot.done'))
        headers = headers_for(raw, prefix='SVIX')
        headers['SVIX-Signature'] = 'v2,opaque v1,wrong ' + headers['SVIX-Signature']
        self.assertEqual(self.parse(raw, headers).event_type, 'bot.done')

    def test_rejects_tampered_body_and_header(self):
        raw = encode(payload('bot.call_ended'))
        with self.assertRaisesRegex(RecallWebhookError, 'Invalid Recall signature$'):
            self.parse(raw + b'\n', headers_for(raw))
        headers = headers_for(raw)
        headers['Webhook-Id'] = 'changed'
        with self.assertRaisesRegex(RecallWebhookError, 'Invalid Recall signature$'):
            self.parse(raw, headers)

    def test_rejects_old_and_future_deliveries(self):
        raw = encode(payload('bot.done'))
        for timestamp in (NOW - 301, NOW + 301):
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(RecallWebhookError, 'outside the allowed window'):
                    self.parse(raw, headers_for(raw, timestamp=timestamp))
        self.assertEqual(self.parse(raw, headers_for(raw, timestamp=NOW - 10),
                                    tolerance_seconds=10).event_type, 'bot.done')

    def test_rejects_a_mixed_header_set_and_invalid_secret(self):
        raw = encode(payload('bot.done'))
        headers = headers_for(raw)
        headers['Svix-Signature'] = headers.pop('Webhook-Signature')
        with self.assertRaisesRegex(RecallWebhookError, 'Missing Recall signature headers'):
            self.parse(raw, headers)
        with self.assertRaisesRegex(RecallWebhookError, '^Invalid Recall signing secret$'):
            self.parse(raw, secret='whsec_this-is-not-the-secret')

    def test_ignores_unsigned_payloads_and_sanitizes_signed_invalid_data(self):
        raw = b'invalid private body'
        with self.assertRaisesRegex(RecallWebhookError, '^Missing Recall signature headers$'):
            self.parse(raw, {})
        with self.assertRaisesRegex(RecallWebhookError, '^Invalid Recall webhook payload$'):
            self.parse(raw)
        with self.assertRaisesRegex(RecallWebhookError, '^Unsupported Recall webhook event$'):
            self.parse(encode(payload('other.private_event')))

    def test_requires_transcript_id_and_timezone_aware_event_time(self):
        missing = payload('transcript.done')
        del missing['data']['transcript']
        with self.assertRaisesRegex(RecallWebhookError, '^Invalid Recall webhook payload$'):
            self.parse(encode(missing))
        body = payload('bot.done')
        body['data']['data']['updated_at'] = '2026-12-02T20:00:00'
        with self.assertRaisesRegex(RecallWebhookError, '^Invalid Recall event timestamp$'):
            self.parse(encode(body))
        body['data']['data']['updated_at'] += '+08:00'
        self.assertEqual(self.parse(encode(body)).event_time, '2026-12-02T12:00:00+00:00')


if __name__ == '__main__':
    unittest.main()
