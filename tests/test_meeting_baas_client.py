"""Offline checks of Meeting BaaS v2 request and artifact handling."""

import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import meeting_baas_client as baas


BOT_ID = '41900e0f-e27a-4863-8321-478ccf15bbd8'
CREDENTIAL_ID = '13c40afa-2996-4a0c-b2e9-68fba9462242'
INVITE = 'https://sea.zoom.us/j/12345678901?pwd=fake-invitation'
ARTIFACT = 'https://synthetic.s3.us-east-1.amazonaws.com/output_transcription.json?X-Amz-Signature=fake'


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


class MeetingBaasClientTests(unittest.TestCase):
    def setUp(self):
        self.client = baas.MeetingBaasClient('fake-api-key')
        self.client._opener = Mock()
        self.open = self.client._opener.open

    def create(self, credential=CREDENTIAL_ID, *, invite=INVITE):
        return self.client.create_bot(invite, 'Shop PM Assistant (AI)', max_seconds=600,
                                      zoom_credential_id=credential)

    def test_create_and_verify_an_app_only_zoom_credential(self):
        data = {'credential_id': CREDENTIAL_ID, 'credential_type': 'app', 'state': 'active',
                'zoom_email': 'demo@example.invalid', 'client_secret': 'mock-secret'}
        self.open.return_value = response({'success': True, 'data': data})
        self.assertEqual(self.client.create_zoom_app_credential('Shop PM Assistant', 'mock-sdk-id', 'mock-secret'),
                         CREDENTIAL_ID)
        request = self.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()), (baas.API_ROOT + '/zoom-credentials', 'POST'))
        self.assertEqual(json.loads(request.data), {
            'name': 'Shop PM Assistant', 'client_id': 'mock-sdk-id', 'client_secret': 'mock-secret',
        })
        self.open.return_value = response({'success': True, 'data': data})
        credential = self.client.get_zoom_credential(CREDENTIAL_ID)
        self.assertEqual(credential, baas.ZoomCredentialSnapshot(CREDENTIAL_ID, 'app', 'active'))
        self.assertNotIn('mock-secret', repr(credential))
        request = self.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()),
                         (baas.API_ROOT + '/zoom-credentials/' + CREDENTIAL_ID, 'GET'))
        self.assertIsNone(request.data)

    def test_zoom_credential_create_is_uncertain_without_retrying_on_a_network_failure(self):
        self.open.side_effect = URLError('mock-secret and fake-api-key')
        with self.assertRaisesRegex(baas.MeetingBaasError, '^zoom_credential_create_uncertain$'):
            self.client.create_zoom_app_credential('Shop PM Assistant', 'mock-sdk-id', 'mock-secret')
        self.open.assert_called_once()

    def test_get_zoom_credential_rejects_an_unexpected_id(self):
        self.open.return_value = response({'success': True, 'data': {
            'credential_id': BOT_ID, 'credential_type': 'app', 'state': 'active',
        }})
        with self.assertRaisesRegex(baas.MeetingBaasError, '^invalid_response$'):
            self.client.get_zoom_credential(CREDENTIAL_ID)

    def test_create_limits_audio_and_uses_only_requested_zoom_auth(self):
        for credential in (CREDENTIAL_ID, None):
            with self.subTest(credential=credential):
                self.open.return_value = response({'success': True, 'data': {'bot_id': BOT_ID}})
                self.assertEqual(self.create(credential), BOT_ID)
                request = self.open.call_args.args[0]
                body = json.loads(request.data)
                self.assertEqual((request.full_url, request.get_method()), (baas.API_ROOT + '/bots', 'POST'))
                self.assertEqual(dict((key.lower(), value) for key, value in request.header_items())
                                 ['x-meeting-baas-api-key'], 'fake-api-key')
                self.assertEqual(body['meeting_url'], INVITE)
                self.assertEqual(body['recording_mode'], 'audio_only')
                self.assertIs(body['allow_multiple_bots'], False)
                self.assertEqual(body['timeout_config']['max_recording_duration'], 600)
                expected = None if credential is None else {'credential_id': credential}
                self.assertEqual(body.get('zoom_config'), expected)

    def test_uncertain_create_is_redacted_and_not_retried(self):
        self.open.side_effect = URLError('fake-invitation and fake-api-key')
        with self.assertRaisesRegex(baas.MeetingBaasError, '^create_uncertain$'):
            self.create()
        self.open.assert_called_once()

    def test_refuses_host_access_links_and_unsafe_redirects(self):
        with self.assertRaisesRegex(baas.MeetingBaasError, '^invalid_meeting_url$'):
            self.create(invite=INVITE + '&zak=fake-host-token')
        self.open.assert_not_called()
        redirect = baas.NoRedirects()
        self.assertIsNone(redirect.redirect_request(Request(baas.API_ROOT), None, 302, 'Redirect', {},
                                                    'https://example.invalid/collect'))
        self.open.side_effect = HTTPError(baas.API_ROOT, 302, 'fake-api-key', {}, None)
        with self.assertRaisesRegex(baas.MeetingBaasError, '^unexpected_redirect$'):
            self.client.get_bot(BOT_ID)

    def test_status_and_stop_use_the_same_bot_without_asserting_host_end(self):
        self.open.return_value = response({'success': True, 'data': {
            'bot_id': BOT_ID, 'status': 'call_ended', 'joined_at': '2026-01-02T03:00:00Z',
            'exited_at': '2026-01-02T03:05:00Z', 'error_code': 'fake-api-key',
        }})
        snapshot = self.client.get_bot(BOT_ID)
        self.assertTrue(snapshot.has_joined)
        self.assertFalse(snapshot.is_terminal)
        self.assertIsNone(snapshot.error_code)
        self.open.return_value = response({'success': True, 'data': {'message': 'stopping'}})
        self.client.stop_bot(BOT_ID)
        request = self.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()),
                         (baas.API_ROOT + '/bots/' + BOT_ID + '/leave', 'POST'))

    def test_artifact_is_bounded_normalized_and_never_receives_api_credentials(self):
        self.open.return_value = response({'result': {'utterances': [
            {'start': 8.5, 'end': 9.25, 'speaker': 'Demo Participant', 'text': '合成语音。'},
        ]}})
        snapshot = baas.BotSnapshot(BOT_ID, 'completed', transcription_url=ARTIFACT)
        self.assertEqual(self.client.transcript(snapshot), [
            {'id': 'T00001', 'start': 8.5, 'end': 9.25, 'speaker': 'Demo Participant',
             'text': '合成语音。', 'role': 'participant'},
        ])
        request = self.open.call_args.args[0]
        self.assertNotIn('x-meeting-baas-api-key', {key.lower() for key, _ in request.header_items()})
        with patch.object(baas, 'MAX_TRANSCRIPT_BYTES', 4):
            self.open.return_value = response({'result': {}})
            with self.assertRaisesRegex(baas.MeetingBaasError, '^response_too_large$'):
                self.client.transcript(snapshot)
        self.open.reset_mock()
        unsafe = baas.BotSnapshot(BOT_ID, 'completed', transcription_url='http://127.0.0.1/result.json')
        with self.assertRaisesRegex(baas.MeetingBaasError, '^invalid_artifact_url$'):
            self.client.transcript(unsafe)
        self.open.assert_not_called()
