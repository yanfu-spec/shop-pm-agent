import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import meeting_agent
import shirley_bot_meeting
from live_dialogue import LiveDialogue


class HostEndWatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.probe = AsyncMock()
        self.client = SimpleNamespace(joined=True, client=SimpleNamespace(call_tool=self.probe))
        self.auth = {'profile': 'shirley', 'platform': 'zoom', 'mode': 'listen_only',
                     'allow_seatalk_minutes': True, 'trigger_aliases': ['助手']}

    def dialogue(self, **overrides):
        folder, auth = self.folder, self.auth | overrides
        live = LiveDialogue(self.client, folder, folder / 'auth.json', auth, 'digest',
                            folder, asyncio.Event(), [], [], None, None, None, None)
        live.authorized = Mock()
        live.pause = AsyncMock()
        return live

    async def test_only_explicit_boolean_positive_stops_the_meeting(self):
        self.probe.side_effect = [
            TimeoutError(), SimpleNamespace(is_error=True, structured_content={'ended': True}),
            SimpleNamespace(is_error=False, structured_content={'ended': False}),
            SimpleNamespace(is_error=False, structured_content={'ended': 'true'}),
            SimpleNamespace(is_error=False, structured_content={'ended': True}),
        ]
        live = self.dialogue()
        await live.watch_zoom_host_end()
        self.assertEqual(self.probe.await_count, 5)
        self.probe.assert_awaited_with('zoom_host_ended')
        self.assertTrue(live.stop.is_set())
        self.assertEqual(datetime.fromisoformat(live.host_ended_at).utcoffset(), timedelta(0))

    async def test_stop_while_probe_in_flight_does_not_create_host_end(self):
        live = self.dialogue()

        async def probe(_name):
            live.stop.set()
            return SimpleNamespace(is_error=False, structured_content={'ended': True})

        self.probe.side_effect = probe
        await live.watch_zoom_host_end()
        self.assertIsNone(live.host_ended_at)

    async def test_host_watcher_requires_zoom_listening_and_join(self):
        for overrides in ({}, {'profile': 'shop-agent'}, {'profile': 'yan'}, {'platform': 'other'},
                          {'allow_seatalk_minutes': False}, {'mode': 'join_only'}):
            with self.subTest(overrides=overrides):
                live = self.dialogue(**overrides)
                live.receive, live.respond, live.watch_stop = AsyncMock(), AsyncMock(), AsyncMock()
                live.watch_zoom_host_end = AsyncMock()
                await live.run()
                expected = overrides.get('profile', 'shirley') in {'shirley', 'shop-agent'} and (
                    overrides.get('platform', 'zoom') == 'zoom' and overrides.get('mode') != 'join_only')
                self.assertEqual(live.watch_zoom_host_end.await_count, int(expected))
                if live.listen_only:
                    live.respond.assert_not_awaited()
        self.client.joined = False
        live = self.dialogue()
        live.receive, live.respond, live.watch_stop = AsyncMock(), AsyncMock(), AsyncMock()
        live.watch_zoom_host_end = AsyncMock()
        await live.run()
        live.watch_zoom_host_end.assert_not_awaited()


class FinalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_marker_follows_both_local_artifacts(self):
        state = Mock()
        auth = {'meeting_id': 'synthetic', 'mode': 'listen_only', 'approved_source_ids': [],
                'meeting_url': 'https://zoom.us/j/123'}
        ended = datetime.now(timezone.utc).isoformat()
        client = AsyncMock()
        client.joined = True
        client.client.call_tool.return_value = SimpleNamespace(is_error=False, structured_content={'listening': True})
        client.client.read_resource.return_value = [SimpleNamespace(text='{"segments":[]}')]
        dialogue = SimpleNamespace(run=AsyncMock(), host_ended_at=ended)
        original = meeting_agent.record_host_end
        cases = (('shirley', 'Shop PM Assistant', dialogue, True, {}),
                 ('shop-agent', 'Shop Agent', dialogue, True, {'meeting_passcode': 'TestPass01'}),
                 ('shop-agent', 'Shop Agent', SimpleNamespace(run=AsyncMock(), host_ended_at=None), False, {}))
        for profile, name, session, expect_marker, auth_extra in cases:
            with self.subTest(profile=profile, expect_marker=expect_marker), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary).resolve()
                folder = path / 'meetings' / 'synthetic'

                def verify_order(output, *args):
                    self.assertTrue((output / 'minutes-draft.md').is_file())
                    self.assertTrue((output / 'transcript-final.json').is_file())
                    original(output, *args)

                with patch('joinly_client.JoinlyClient', return_value=client) as factory, \
                     patch.object(meeting_agent, 'LiveDialogue', return_value=session), \
                     patch.object(meeting_agent, 'remaining_authorization', return_value=60), \
                     patch.object(meeting_agent, 'record_host_end', side_effect=verify_order):
                    await meeting_agent.run_session(path / 'auth.json',
                                                    {**auth, **auth_extra, 'profile': profile, 'display_name': name},
                                                    'digest', path, {}, state)
                passcode = auth_extra.get('meeting_passcode')
                client.join_meeting.assert_awaited_with(auth['meeting_url'],
                                                       **({'passcode': passcode} if passcode else {}))
                snapshot = json.loads((folder / 'authorization-snapshot.json').read_text())
                self.assertNotIn('meeting_passcode', snapshot)
                self.assertEqual(factory.call_args.args, (meeting_agent.LOCAL_JOINLY_URL,))
                self.assertEqual(factory.call_args.kwargs['name'], f'{name} (AI Notetaker)')
                settings = factory.call_args.kwargs['settings']
                self.assertFalse(settings['unmute_on_first_segment'])
                self.assertEqual(settings['tts'], 'silent')
                if profile == 'shop-agent':
                    self.assertEqual(settings['meeting_provider_args'], {})
                self.assertTrue((folder / 'minutes-draft.md').read_text().startswith(f'# {name} · 会后纪要草稿'))
                state.assert_any_call('joined')
                marker = folder / 'meeting-final.json'
                self.assertEqual(marker.is_file(), expect_marker)
                if expect_marker:
                    self.assertEqual(json.loads(marker.read_text()), {
                        'authorization_sha256': 'digest', 'ended_at': ended, 'meeting_id': 'synthetic',
                        'trigger': 'zoom_host_ended',
                    })
        for sig in (meeting_agent.signal.SIGINT, meeting_agent.signal.SIGTERM):
            asyncio.get_running_loop().remove_signal_handler(sig)

    async def test_worker_reports_finished_when_finalization_crosses_expiry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            job, output = root / 'job', root / 'output'
            job.mkdir()
            output.mkdir()
            ended = datetime.now(timezone.utc)
            expiry = (ended + timedelta(seconds=60)).isoformat()
            auth = {'expires_at': expiry, 'allow_seatalk_minutes': True}
            preparing = {'meeting_id': 'synthetic', 'expires_at': expiry, 'joined': True,
                         'authorization_sha256': 'digest'}
            (job / 'state.json').write_text(json.dumps(preparing))
            (output / 'transcript-final.json').write_text('{}')
            (output / 'minutes-draft.md').write_text('synthetic')
            meeting_agent.record_host_end(output, preparing, 'digest', ended.isoformat())
            bridge = shirley_bot_meeting
            with patch.object(bridge, 'ROOT', root), \
                 patch.object(bridge, 'locations', return_value=(root, job, root / 'auth.json', output)), \
                 patch.object(bridge, 'validate_card', return_value=(auth, 'digest')), \
                 patch.object(bridge, 'healthy', return_value=True), \
                 patch.object(bridge, 'listen_service_available', return_value=True), \
                 patch.object(bridge, 'wait_child', return_value=(preparing, 'expired', 0)), \
                 patch.object(bridge.subprocess, 'Popen'):
                bridge.worker('synthetic')
            self.assertEqual(json.loads((job / 'state.json').read_text())['phase'], 'finished')
            (output / 'transcript-final.json').unlink()
            self.assertFalse(bridge.finalized_after_host_end(output, preparing))

    async def test_minutes_enabled_worker_rebuilds_stale_service_under_meeting_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            job, output = root / 'job', root / 'output'
            job.mkdir()
            expiry = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
            auth = {'expires_at': expiry, 'allow_seatalk_minutes': True}
            preparing = {'meeting_id': 'synthetic', 'expires_at': expiry, 'joined': False,
                         'authorization_sha256': 'digest'}
            (job / 'state.json').write_text(json.dumps(preparing))
            bridge = shirley_bot_meeting
            with patch.object(bridge, 'ROOT', root), \
                 patch.object(bridge, 'locations', return_value=(root, job, root / 'auth.json', output)), \
                 patch.object(bridge, 'validate_card', return_value=(auth, 'digest')), \
                 patch.object(bridge, 'healthy', return_value=True), \
                 patch.object(bridge, 'listen_service_available', side_effect=(False, True)) as probe, \
                 patch.object(bridge, 'meeting_slot', return_value=nullcontext()) as slot, \
                 patch.object(bridge, 'wait_child', return_value=(preparing, None, 0)), \
                 patch.object(bridge.subprocess, 'Popen') as spawn:
                bridge.worker('synthetic')
            slot.assert_called_once_with('synthetic', 'shirley')
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(spawn.call_args_list[0].args[0], ['/bin/bash', str(root / 'scripts/start.sh'), '--transcribe-only'])
            self.assertIn(str(root / 'scripts/meeting_agent.py'), spawn.call_args_list[1].args[0])


if __name__ == '__main__':
    unittest.main()
