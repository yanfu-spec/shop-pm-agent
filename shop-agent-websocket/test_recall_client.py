from email.message import Message
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

from recall_client import API_RESPONSE_LIMIT, RecallClient, RecallError


KEY = 'synthetic-secret'
REGION = 'ap-northeast-1'
BASE = f'https://{REGION}.recall.ai/api/v1'
ZOOM_URL = 'https://example.zoom.us/j/12345678901?pwd=synthetic-passcode'
TRANSCRIPT_URL = 'https://recall-test.s3.amazonaws.com/transcript.json?token=synthetic-signature'


def json_response(body):
    return BytesIO(json.dumps(body).encode('utf-8'))


class RecallClientTests(unittest.TestCase):
    def setUp(self):
        self.client = RecallClient(KEY, REGION)

    def test_bot_creation_requests_transcript_without_video_and_bounds_duration(self):
        with patch.object(self.client._opener, 'open', return_value=json_response({'id': 'bot-1'})) as wire:
            self.assertEqual(self.client.create_bot(ZOOM_URL, 'Shop Agent', {'job_id': 'link-abc'}), 'bot-1')

        request = wire.call_args.args[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.full_url, BASE + '/bot/')
        self.assertEqual(request.get_header('Authorization'), 'Token ' + KEY)
        self.assertEqual(wire.call_args.kwargs['timeout'], 15.0)
        payload = json.loads(request.data)
        self.assertEqual(payload['meeting_url'], ZOOM_URL)
        self.assertEqual(payload['bot_name'], 'Shop Agent')
        self.assertEqual(payload['metadata'], {'job_id': 'link-abc'})
        self.assertEqual(payload['automatic_leave'], {
            'waiting_room_timeout': 300, 'noone_joined_timeout': 300,
            'in_call_not_recording_timeout': 300, 'in_call_recording_timeout': 1500,
        })
        self.assertIsNone(payload['recording_config']['video_mixed_mp4'])
        self.assertEqual(payload['recording_config']['transcript']['provider'], {
            'recallai_streaming': {'mode': 'prioritize_accuracy', 'language_code': 'auto'},
        })
        self.assertNotIn('automatic_video_output', payload)

    def test_leave_uses_the_bot_removal_endpoint(self):
        with patch.object(self.client._opener, 'open', return_value=BytesIO()) as wire:
            self.assertIsNone(self.client.leave_bot('bot-1'))
        request = wire.call_args.args[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.full_url, BASE + '/bot/bot-1/leave_call/')
        self.assertEqual(request.get_header('Authorization'), 'Token ' + KEY)

    def test_fetch_uses_api_auth_only_for_lookup_and_normalizes_transcript(self):
        artifact = json_response({'data': {'download_url': TRANSCRIPT_URL}})
        transcript = json_response([
            {'participant': {'name': ' Host '}, 'words': [
                {'text': ' We ', 'start_timestamp': {'relative': 1.25}}, {'text': 'agreed.'},
            ]},
            {'participant': {'name': None}, 'words': [{'text': '待确认'}]},
            {'participant': {'name': 'Nobody'}, 'words': []},
        ])
        with patch.object(self.client._opener, 'open', side_effect=[artifact, transcript]) as wire:
            self.assertEqual(self.client.fetch_transcript('transcript-1'), [
                {'role': 'participant', 'speaker': 'Host', 'start': 1.25, 'text': 'We agreed.'},
                {'role': 'participant', 'speaker': '发言人待核', 'start': None, 'text': '待确认'},
            ])
        lookup, download = (call.args[0] for call in wire.call_args_list)
        self.assertEqual(lookup.full_url, BASE + '/transcript/transcript-1/')
        self.assertEqual(lookup.get_header('Authorization'), 'Token ' + KEY)
        self.assertEqual(download.get_method(), 'GET')
        self.assertEqual(download.full_url, TRANSCRIPT_URL)
        self.assertIsNone(download.get_header('Authorization'))

    def test_invalid_download_urls_are_rejected_before_request(self):
        for url in ['http://files.example.test/recording', 'https://localhost/private',
                    'https://127.0.0.1/private', 'https://files.example.test:444/private',
                    'https://login:secret@files.example.test/private', 'https://[invalid/private', None]:
            with self.subTest(url=url):
                artifact = json_response({'data': {'download_url': url}})
                with patch.object(self.client._opener, 'open', return_value=artifact) as wire:
                    with self.assertRaisesRegex(RecallError, 'valid HTTPS'):
                        self.client.fetch_transcript('transcript-1')
                    self.assertEqual(wire.call_count, 1)

    def test_api_does_not_follow_redirects(self):
        headers = Message()
        headers['Location'] = 'https://untrusted.example.test/redirect'
        redirect = addinfourl(BytesIO(), headers, BASE + '/bot/', code=302)
        redirect.msg = 'Found'
        with patch('urllib.request.HTTPSHandler.https_open', return_value=redirect) as wire:
            with self.assertRaises(RecallError) as caught:
                self.client.create_bot(ZOOM_URL, 'Shop Agent')
            self.assertEqual(caught.exception.status_code, 302)
            self.assertEqual(wire.call_count, 1)

    def test_error_display_does_not_echo_provider_secrets(self):
        provider_error = HTTPError(TRANSCRIPT_URL, 403, KEY, None, BytesIO(ZOOM_URL.encode()))
        with patch.object(self.client._opener, 'open', side_effect=provider_error):
            with self.assertRaises(RecallError) as caught:
                self.client.fetch_transcript('transcript-1')
        self.assertEqual(str(caught.exception), 'Recall transcript lookup failed (HTTP 403)')
        self.assertEqual(caught.exception.status_code, 403)

        with patch.object(self.client._opener, 'open', side_effect=URLError(TRANSCRIPT_URL)):
            with self.assertRaisesRegex(RecallError, r'^Recall transcript lookup could not be completed$'):
                self.client.fetch_transcript('transcript-1')

    def test_invalid_payloads_fail_with_sanitized_errors(self):
        for body, message in [
            (b'<invalid>', 'invalid JSON'),
            (b' ' * (API_RESPONSE_LIMIT + 1), 'size limit'),
            (b'{"id":"../escape"}', 'Invalid Recall resource ID'),
        ]:
            with self.subTest(message=message):
                with patch.object(self.client._opener, 'open', return_value=BytesIO(body)):
                    with self.assertRaisesRegex(RecallError, message):
                        self.client.create_bot(ZOOM_URL, 'Shop Agent')

    def test_invalid_inputs_do_not_open_the_network(self):
        with patch.object(self.client._opener, 'open') as wire:
            with self.assertRaisesRegex(RecallError, 'resource ID'):
                self.client.leave_bot('../bot-1')
            with self.assertRaisesRegex(RecallError, 'metadata'):
                self.client.create_bot(ZOOM_URL, 'Shop Agent', {'count': 1})
            with self.assertRaisesRegex(RecallError, 'region'):
                RecallClient(KEY, 'example.test')
            wire.assert_not_called()


if __name__ == '__main__':
    unittest.main()
