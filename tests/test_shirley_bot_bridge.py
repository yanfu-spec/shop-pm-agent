import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from listening_minutes import render_close_meeting_minutes
import meeting_agent
import shirley_bot_meeting as bridge


class ShirleyBotBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for module in (bridge, meeting_agent):
            root_patch = patch.object(module, 'ROOT', self.root)
            root_patch.start()
            self.addCleanup(root_patch.stop)
        self.meeting_id = 'shirley-synthetic'
        _, self.job, self.card, self.output = bridge.locations(self.meeting_id)

    def test_only_opaque_ids_and_known_commands_are_accepted(self):
        with patch.object(bridge.subprocess, 'Popen') as process:
            for command in ('/会议 加入 https://example.zoom.us/j/0', '/会议 加入 ../other',
                            '/meeting join shirley-synthetic', '/会议 arbitrary a b c'):
                self.assertIsInstance(bridge.command(command), str)
            self.assertIn('还没有', bridge.command('/会议 加入 shirley-synthetic'))
            process.assert_not_called()

    def test_rejected_card_never_launches_a_worker(self):
        self.card.parent.mkdir(parents=True)
        self.card.write_text(json.dumps({'status': 'draft', 'profile': 'shirley'}))
        with patch.object(bridge.subprocess, 'Popen') as process:
            self.assertIn('未通过', bridge.command('/会议 加入 shirley-synthetic'))
            process.assert_not_called()

    def test_worker_expected_digest_rejects_modified_card_before_join(self):
        self.card.parent.mkdir(parents=True)
        self.card.write_text('{"profile":"shirley","status":"draft"}')
        digest = hashlib.sha256(self.card.read_bytes()).hexdigest()
        self.card.write_text('{"profile":"shirley","status":"approved"}')
        with self.assertRaisesRegex(ValueError, '授权已变化'):
            meeting_agent.read_authorization(self.card, 'shirley', digest)

    def test_direct_link_only_creates_a_fixed_single_meeting_join_grant(self):
        event_key = 'a' * 64
        meeting_id = 'link-' + event_key[:20]
        url = 'https://example.zoom.us/j/01234567890?pwd=synthetic-zoom-access'
        _, _, path, _ = bridge.locations(meeting_id)
        with patch.object(bridge.subprocess, 'Popen') as process:
            reply = bridge.direct_join(url, event_key)
            self.assertIn('已受理入会请求', reply)
            self.assertIn(meeting_id, reply)
            self.assertNotIn('synthetic-zoom-access', reply)
            first = path.read_bytes()
            card = json.loads(first)
            self.assertEqual(card['meeting_url'], url)
            self.assertEqual(card['mode'], 'join_only')
            self.assertEqual(set(card['allowed_actions']), {'join', 'disclose_ai_identity'})
            self.assertNotIn('llm', card)
            self.assertFalse(card['allow_seatalk_minutes'])
            self.assertEqual((bridge.timestamp(card['expires_at']) - bridge.timestamp(card['not_before'])).total_seconds(), 3600)
            self.assertIn('已送达', bridge.direct_join(url, event_key))
            self.assertEqual(path.read_bytes(), first)
            process.assert_called_once()
            self.assertNotIn(url, process.call_args.args[0])
            self.assertIn('没有会议纪要', bridge.command(f'/会议 纪要 {meeting_id}'))

    def test_direct_link_rejects_other_hosts_open_paths_and_forged_event_ids(self):
        rejected = [
            ('https://zoom.us.evil.example/j/1', 'b' * 64),
            ('https://anything@zoom.us/j/1', 'b' * 64),
            ('https://zoom.us:8443/j/1', 'b' * 64),
            ('https://zoom.us/path/j/1', 'b' * 64),
            ('https://zoom.us/j/1#fragment', 'b' * 64),
            ('请参加 https://zoom.us/j/1', 'b' * 64),
            ('https://zoom.us/j/1', '../wrong'),
        ]
        with patch.object(bridge, 'schedule') as schedule:
            for url, event_key in rejected:
                self.assertIn('请单独发送', bridge.direct_join(url, event_key))
            schedule.assert_not_called()

    def auto_authorization(self):
        config = self.root / 'config' / bridge.AUTO_AUTHORIZATION_FILE
        config.parent.mkdir()
        return config, {
            'enabled': True, 'approved_by': 'Yan', 'approval_source': 'Explicit synthetic preset approval',
            'zoom_host': 'example.zoom.us', 'zoom_meeting_number': '98765000001',
            'grant': {'mode': 'listen_only', 'purpose': 'synthetic-listening', 'audience': ['Test audience'],
                      'allow_seatalk_minutes': True, 'allow_zoom_transcript_notice': True,
                      'zoom_transcript_notice_authorization': 'Approved synthetic recording notice'},
        }

    def test_matching_preset_issues_one_fresh_private_scoped_card(self):
        path, preset = self.auto_authorization()
        preset['grant'].update(allow_zoom_microphone=True, meeting_url='https://example.zoom.us/j/1?pwd=unused-fixture',
                               allow_chat=True, revoked=True, approved_source_ids=['S-OTHER'],
                               llm={'allow_network_model': True})
        path.write_text(json.dumps(preset))
        url = 'https://example.zoom.us:443/wc/join/98765000001/?pwd=synthetic-passcode'
        event_key = 'a' * 64
        meeting_id = 'link-' + event_key[:20]
        _, _, card, _ = bridge.locations(meeting_id)
        with patch.object(bridge.subprocess, 'Popen') as process:
            reply = bridge.direct_join(url, event_key)
            self.assertIn('已受理代听（入会后开麦）', reply)
            self.assertIn('主持人结束会议后', reply)
            self.assertIn(meeting_id, reply)
            self.assertNotIn('synthetic-passcode', reply)
            first = card.read_bytes()
            self.assertIn('已送达', bridge.direct_join(url, event_key))
            self.assertEqual(card.read_bytes(), first)
            process.assert_called_once()
            self.assertNotIn(url, process.call_args.args[0])
        issued = json.loads(first)
        self.assertEqual(issued['meeting_url'], url)
        self.assertEqual(issued['display_name'], 'Shop PM Assistant')
        self.assertEqual(issued['mode'], 'listen_only')
        self.assertFalse(issued['approved_source_ids'])
        self.assertFalse(issued['approved_fact_ids'])
        self.assertNotIn('llm', issued)
        self.assertNotIn('answer_approved_facts', issued['allowed_actions'])
        self.assertEqual(issued['audience'], ['Test audience'])
        self.assertTrue(issued['allow_zoom_transcript_notice'])
        self.assertIs(issued['allow_seatalk_minutes'], True)
        self.assertIs(issued['allow_zoom_microphone'], True)
        self.assertFalse(any(issued[k] for k in ('allow_chat', 'revoked')))
        self.assertEqual((bridge.timestamp(issued['expires_at']) - bridge.timestamp(issued['not_before'])).total_seconds(), 3600)

    def test_old_link_stays_join_only_and_other_rooms_do_not_inherit_scope(self):
        path, preset = self.auto_authorization()
        url = 'https://example.zoom.us/j/98765000001'
        event_key = 'b' * 64
        _, _, old_card, _ = bridge.locations('link-' + event_key[:20])
        with patch.object(bridge.subprocess, 'Popen') as process:
            self.assertIn('没有转录权限', bridge.direct_join(url, event_key))
            old = old_card.read_bytes()
            path.write_text(json.dumps(preset))
            self.assertIn('已送达', bridge.direct_join(url, event_key))
            self.assertEqual(old_card.read_bytes(), old)
            for href, key in [('https://example.zoom.us/j/98765000002', 'c' * 64),
                              ('https://zoom.us/j/98765000001', 'd' * 64)]:
                self.assertIn('没有转录权限', bridge.direct_join(href, key))
                _, _, card, _ = bridge.locations('link-' + key[:20])
                issued = json.loads(card.read_text())
                self.assertEqual(issued['approved_source_ids'], [])
                self.assertNotIn('llm', issued)
            path.write_text(json.dumps({'enabled': False}))
            self.assertIn('没有转录权限', bridge.direct_join(url, 'e' * 64))
            self.assertEqual(process.call_count, 4)

    def test_invalid_matching_preset_never_issues_a_card_or_starts_work(self):
        path, preset = self.auto_authorization()
        key = 'a' * 64
        _, _, card, _ = bridge.locations('link-' + key[:20])
        with patch.object(bridge.subprocess, 'Popen') as process:
            grant = preset['grant']
            for field, value in [('audience', []), ('purpose', ''), ('mode', 'full'),
                                 ('allow_seatalk_minutes', 'true'), ('allow_zoom_transcript_notice', 1),
                                 ('allow_zoom_microphone', 'true'),
                                 ('zoom_transcript_notice_authorization', '')]:
                with self.subTest(field=field, value=value):
                    path.write_text(json.dumps({**preset, 'grant': {**grant, field: value}}))
                    reply = bridge.direct_join('https://example.zoom.us/j/98765000001', key)
                    self.assertIn('自动授权预设未通过', reply)
                    self.assertFalse(card.exists())
            path.write_text(json.dumps(preset))
            bad_link = 'https://example.zoom.us@zoom.us/j/98765000001'
            self.assertIn('请单独发送', bridge.direct_join(bad_link, key))
            self.assertIn('请单独发送', bridge.direct_join('https://example.zoom.us/j/98765000001', 'invalid'))
            process.assert_not_called()

    def test_direct_link_starts_only_the_local_join_service_when_cold(self):
        event_key = 'c' * 64
        meeting_id = 'link-' + event_key[:20]
        _, job, _, _ = bridge.locations(meeting_id)
        with patch.object(bridge.subprocess, 'Popen') as process:
            self.assertIn('已受理入会请求', bridge.direct_join('https://zoom.us/j/12345678', event_key))
            process.reset_mock()
            state = bridge.read_state(job)
            with patch.object(bridge, 'healthy', return_value=False), \
                 patch.object(bridge, 'wait_child', return_value=(state, None, 1)):
                bridge.worker(meeting_id)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[0],
                             ['/bin/bash', str(self.root / 'scripts/start.sh'), '--join-only'])
            self.assertEqual(bridge.read_state(job)['phase'], 'failed')

    def test_pending_avatar_update_reloads_the_healthy_service_before_next_join(self):
        event_key = 'd' * 64
        meeting_id = 'link-' + event_key[:20]
        active = self.root / '.runtime/active-meeting.json'
        refresh = self.root / '.runtime' / bridge.AVATAR_REFRESH

        def finish(_process, _id, _job, _card, state, _deadline, *, meeting=False):
            self.assertEqual(active.exists(), not meeting)
            self.assertEqual(refresh.exists(), not meeting)
            return {**state, 'joined': meeting}, None, 0

        with patch.object(bridge.subprocess, 'Popen') as process, \
             patch.object(bridge, 'healthy', return_value=True), \
             patch.object(bridge, 'listen_service_available', return_value=True), \
             patch.object(bridge, 'wait_child', side_effect=finish):
            bridge.direct_join('https://zoom.us/j/12345678', event_key)
            refresh.write_text('pending avatar build')
            process.reset_mock()
            with meeting_agent.meeting_slot('previous-synthetic', 'shirley'):
                bridge.worker(meeting_id)
                process.assert_not_called()
                self.assertTrue(refresh.exists())
            bridge.worker(meeting_id)
            self.assertEqual(process.call_count, 2)
            self.assertEqual(process.call_args_list[0].args[0],
                             ['/bin/bash', str(self.root / 'scripts/start.sh'), '--join-only'])
            self.assertIn(str(self.root / 'scripts/meeting_agent.py'), process.call_args_list[1].args[0])
        self.assertFalse(refresh.exists())

    def save_completed_meeting(self, *, share_minutes):
        self.card.parent.mkdir(parents=True, exist_ok=True)
        self.card.write_text(json.dumps({'allow_seatalk_minutes': share_minutes, 'revoked': False,
                                         'meeting_url': 'https://example.zoom.us/j/0?pwd=synthetic-password'}))
        self.job.mkdir(parents=True, exist_ok=True)
        bridge.set_state(self.job, {'authorization_sha256': hashlib.sha256(self.card.read_bytes()).hexdigest()},
                         'finished', joined=True)
        self.output.mkdir(parents=True, exist_ok=True)
        (self.output / 'minutes-draft.md').write_text('讨论中提到 https://example.zoom.us/j/0?pwd=synthetic-password\n' + '纪要内容\n' * 900)

    def test_minutes_require_the_original_explicit_delivery_grant(self):
        self.save_completed_meeting(share_minutes=False)
        with patch.object(bridge.subprocess, 'Popen') as process:
            self.assertIn('没有允许', bridge.command('/会议 纪要 shirley-synthetic'))
            process.assert_not_called()
        self.save_completed_meeting(share_minutes=True)
        first = bridge.command('/会议 纪要 shirley-synthetic')
        second = bridge.command('/会议 纪要 shirley-synthetic 2')
        self.assertIn('1/', first)
        self.assertIn('2/', second)
        self.assertNotIn('synthetic-password', first)
        self.assertNotIn('example.zoom.us', first)
        self.assertLess(len(first), 3300)
        self.card.write_text('{}')
        self.assertIn('原授权卡已变更', bridge.command('/会议 纪要 shirley-synthetic'))

    def test_shop_agent_formats_only_finalized_minutes_and_keeps_a_stable_snapshot(self):
        profile = 'shop-agent'
        meeting_id = 'shop-agent-synthetic'
        _, job, card, output = bridge.locations(meeting_id, profile=profile)
        for folder in (job, card.parent, output):
            folder.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=5)).isoformat()
        auth = {'profile': profile, 'meeting_id': meeting_id, 'mode': 'listen_only', 'revoked': False,
                'platform': 'zoom', 'display_name': 'Shop Agent', 'status': 'approved',
                'authorized_by': 'Yan', 'authorization_source': 'Test meeting consent',
                'purpose': 'Test post-meeting minutes', 'audience': ['Test participants'],
                'authorized_at': start, 'not_before': start,
                'allowed_actions': sorted(bridge.LISTEN_ONLY_ACTIONS),
                'allow_seatalk_minutes': True, 'expires_at': (now + timedelta(minutes=5)).isoformat(),
                'meeting_url': 'https://example.zoom.us/j/12345678?pwd=synthetic-secret',
                'meeting_passcode': 'Private123'}
        card.write_text(json.dumps(auth))
        digest = hashlib.sha256(card.read_bytes()).hexdigest()
        state = {'profile': profile, 'meeting_id': meeting_id, 'join_only': False,
                 'authorization_sha256': digest, 'expires_at': auth['expires_at']}
        bridge.set_state(job, state, 'finished', joined=True)
        draft = '# Shop Agent · 会后纪要草稿\n原始纪要\n'
        original = output / 'minutes-draft.md'
        original.write_text(draft)
        transcript = output / 'transcript-final.json'
        meeting_agent.write_json(transcript, {'segments': [{'role': 'participant', 'speaker': 'PM',
            'text': ('大家好。今天讨论回传测试。已经决定沿用私聊。排期待确认。'
                     '我会核对发送记录，截止今天下班前。原链接是 ' + auth['meeting_url']
                     + '，另记 ' + auth['meeting_passcode'] + '。')}]})
        snapshot = output / 'seatalk-minutes.txt'
        command = '/会议 纪要 ' + meeting_id
        self.assertIn('原始纪要', bridge.command(command, profile=profile))
        self.assertFalse(snapshot.exists())

        meeting_agent.record_host_end(output, auth, digest, now.isoformat())
        old_edited = '人工整理的历史纪要\n'
        original.write_text(old_edited)
        self.assertIn(old_edited, bridge.command(command, profile=profile))
        self.assertFalse(snapshot.exists())
        original.write_text(draft)
        summary = ('Zoom 会议纪要\n01｜会议背景\n回传测试\n02｜关键结论\n已经决定沿用私聊。\n'
                   '03｜待确认问题\n排期待确认。\n04｜行动项\n核对发送记录。\n')
        with patch.object(bridge, 'start_minutes_generation') as launch, \
                patch.object(bridge, 'model_installed', return_value=False) as installed, \
                patch('semantic_minutes.generate_semantic_minutes', return_value=summary) as generate:
            self.assertEqual(bridge.minutes_backend(job, auth, digest), ('transcript', digest))
            self.assertFalse(bridge.minutes_attempt_path(output).exists())
            installed.return_value = True
            self.assertEqual(bridge.command(command, profile=profile), bridge.MINUTES_PENDING)
            self.assertEqual(bridge.command(command, profile=profile), bridge.MINUTES_PENDING)
            launch.assert_called_once()
            self.assertFalse(snapshot.exists())
            bridge.minutes_worker(meeting_id)
            generate.assert_called_once()
            for hidden in ('synthetic-secret', 'Private123', 'example.zoom.us'):
                self.assertNotIn(hidden, generate.call_args.args[0][0]['text'])
        reply = bridge.command(command, profile=profile)
        self.assertTrue(reply.startswith('纪要草稿 · 1/1\n\nZoom 会议纪要'))
        for heading in ('01｜会议背景', '02｜关键结论', '03｜待确认问题', '04｜行动项'):
            self.assertIn(heading, reply)
        for hidden in ('大家好', 'synthetic-secret', 'Private123', 'example.zoom.us'):
            self.assertNotIn(hidden, snapshot.read_text())
            self.assertNotIn(hidden, reply)
        self.assertEqual(draft, original.read_text())
        meeting_agent.write_json(transcript, {'segments': []})
        self.assertEqual(reply, bridge.command(command, profile=profile))
        (output / 'seatalk-minutes-reviewed.txt').write_text('本场复核版\n')
        self.assertIn('本场复核版（复核版）', bridge.command(command, profile=profile))
        self.assertIn('已经决定沿用私聊', snapshot.read_text())
        card.write_text(json.dumps({**auth, 'revoked': True}))
        self.assertIn('原授权卡已变更', bridge.command(command, profile=profile))

    def test_standing_company_minutes_is_bound_and_does_not_include_earlier_meetings(self):
        now = datetime.now(timezone.utc)
        policy_path = bridge.company_minutes_scope_path()
        policy_path.parent.mkdir(parents=True)
        binding = 'b' * 64
        included_digest = 'c' * 64
        included_event = 'd' * 64
        policy_path.write_text(json.dumps({
            'owner_sha256': binding, 'enabled_since': now.isoformat(),
            'included_meeting_id': 'link-' + included_event[:20], 'included_authorization_sha256': included_digest,
            'scope': 'redacted_transcript_to_company_codex_for_bound_private_minutes',
        }))
        base_auth = {'profile': 'shop-agent', 'mode': 'listen_only',
                     'purpose': 'seatalk_direct_link_listen_and_return_private_minutes',
                     'authorization_source': 'Shop Agent 绑定本人在 SeaTalk 私聊单独发送该 Zoom 入会链接'}

        def selected(event, when, digest, **extra):
            meeting_id = 'link-' + event[:20]
            _, job, _, _ = bridge.locations(meeting_id, profile='shop-agent')
            auth = {**base_auth, 'meeting_id': meeting_id, 'seatalk_request_id': event,
                    'authorized_at': when.isoformat(), **extra}
            return bridge.company_minutes_approval(job, auth, digest)

        earlier = now - timedelta(minutes=1)
        later = now + timedelta(minutes=1)
        with patch.object(bridge, 'owner_binding', return_value=binding) as owner:
            self.assertTrue(selected(included_event, earlier, included_digest))
            self.assertIsNone(selected('e' * 64, earlier, 'f' * 64))
            self.assertTrue(selected('e' * 64, later, 'f' * 64))
            self.assertIsNone(selected('e' * 64, later, 'f' * 64, request_source='management_chat'))
            owner.return_value = 'a' * 64
            self.assertIsNone(selected(included_event, earlier, included_digest))
            owner.return_value = binding
            bridge.disable_company_minutes()
            self.assertIsNone(selected('e' * 64, later, 'f' * 64))

    def test_shop_agent_keeps_late_topics_from_a_single_spaced_transcript_turn(self):
        text = ('嗯， 今 天 我 们 主 要 测 试 订 单 核 对 流 程。'
                '审 核 人 先 查 看 日 志，然 后 按 照 访 问 规 则 放 行。'
                '客 服 可 查 看 状 态。商 户 可 补 交 凭 证。交 易 明 细 需 保 留。'
                '售 后 小 组 会 收 集 错 误 码。报 表 包 含 各 区 域 的 记 录。'
                '错 误 提 示 是 否 准 确？'
                '如 果 试 点 验 收 通 过，我 们 会 在 下 午 三 点 演 示。')
        body = render_close_meeting_minutes([{'role': 'participant', 'speaker': 'Test PM', 'text': text}],
                                            'synthetic', datetime.now(timezone.utc))
        for expected in ('订单核对流程', '按照访问规则放行', '客服可查看状态', '商户可补交凭证',
                         '交易明细需保留', '收集错误码', '报表包含各区域', '错误提示是否准确',
                         '如果试点验收通过', '下午三点演示', '状态 有条件或待确认'):
            with self.subTest(expected=expected):
                self.assertIn(expected, body)
        self.assertNotIn('订 单', body)
        self.assertNotIn('未从转录识别到明确', body)

    def test_stop_flag_is_scoped_and_status_requires_actual_join_marker(self):
        self.job.mkdir(parents=True)
        bridge.set_state(self.job, {'expires_at': '2099-01-01T09:00:00+08:00'}, 'joining', joined=False)
        self.assertIn('正在进入', bridge.command('/会议 状态 shirley-synthetic'))
        active = self.root / '.runtime/active-meeting.json'
        active.write_text(json.dumps({'profile':'yan', 'meeting_id':self.meeting_id, 'status':'joined'}))
        self.assertIn('正在进入', bridge.command('/会议 状态 shirley-synthetic'))
        active.write_text(json.dumps({'profile':'shirley', 'meeting_id':self.meeting_id, 'status':'joined'}))
        self.assertIn('正在静音代听', bridge.command('/会议 状态 shirley-synthetic'))
        self.assertIn('已请求退会', bridge.command('/会议 退会 shirley-synthetic'))
        self.assertTrue((self.job / 'STOP').is_file())
        self.assertTrue(active.is_file())

    def test_failed_zoom_sign_in_is_visible_in_meeting_status(self):
        event_key = 'a' * 64
        meeting_id = 'link-' + event_key[:20]
        _, job, _, _ = bridge.locations(meeting_id)
        with patch.object(bridge.subprocess, 'Popen'):
            bridge.direct_join('https://zoom.us/j/12345678', event_key)
            state = bridge.read_state(job)
            with patch.object(bridge, 'healthy', return_value=True), \
                 patch.object(bridge, 'listen_service_available', return_value=True), \
                 patch.object(bridge, 'wait_child', return_value=(state, None, meeting_agent.ZOOM_SIGN_IN_REQUIRED_EXIT)):
                bridge.worker(meeting_id)
        self.assertFalse(bridge.read_state(job)['joined'])
        status = bridge.command(f'/会议 状态 {meeting_id}')
        self.assertIn('Zoom 要求登录，Bot 未入会', status)
        self.assertIn('访客从浏览器加入', status)

    def test_shop_agent_link_issues_separate_scoped_listening_authorization(self):
        key = 'a' * 64
        meeting_id = 'link-' + key[:20]
        profile = 'shop-agent'
        url = 'https://example.zoom.us/j/12345678?pwd=synthetic-access'
        payload = {'join_url': url, 'request_id': key}
        _, job, card, output = bridge.locations(meeting_id, profile=profile)
        with patch.object(bridge.subprocess, 'Popen') as process:
            reply = bridge.bridge_reply(payload, profile)
            self.assertIs(reply['accepted'], True)
            self.assertEqual(reply['phase'], 'preparing')
            self.assertEqual(reply['meeting_id'], meeting_id)
            self.assertNotIn('synthetic-access', reply['reply'])
            self.assertEqual(job, self.root / '.runtime' / 'shop-agent-seatalk' / meeting_id)
            self.assertEqual(output, self.root / 'profiles' / 'shop-agent' / 'meetings' / meeting_id)
            self.assertEqual(card, self.root / 'profiles' / 'shop-agent' / 'authorizations' / f'{meeting_id}.json')
            argv = process.call_args.args[0]
            self.assertEqual(argv[argv.index('--profile') + 1], profile)
            self.assertNotIn(url, argv)
            self.assertTrue(bridge.bridge_reply(payload, profile)['accepted'])
            self.assertIn('没有通过', bridge.bridge_reply({'command': f'/会议 状态 {meeting_id}'}, 'shirley')['reply'])
            process.assert_called_once()
        auth, _ = bridge.validate_card(card, meeting_id, profile=profile)
        self.assertEqual(auth['display_name'], 'Shop Agent')
        self.assertEqual(auth['mode'], 'listen_only')
        self.assertEqual(set(auth['allowed_actions']), bridge.LISTEN_ONLY_ACTIONS)
        self.assertEqual(auth['seatalk_request_id'], key)
        self.assertTrue(auth['allow_seatalk_minutes'])
        self.assertFalse(auth['allow_zoom_transcript_notice'])
        self.assertFalse(auth['allow_chat'])
        self.assertNotIn('llm', auth)
        self.assertEqual((bridge.timestamp(auth['expires_at']) - bridge.timestamp(auth['not_before'])).total_seconds(), 14400)
        for changes in ({'allow_zoom_transcript_notice': True, 'zoom_transcript_notice_authorization': 'test'},
                        {'mode': 'legacy'}, {'approved_source_ids': ['S-SYNTHETIC']},
                        {'allow_chat': True}, {'llm': {'allow_network_model': True}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                bridge.validate_auth({**auth, **changes}, profile=profile)

    def test_shop_agent_respects_the_shared_meeting_slot(self):
        profile = 'shop-agent'
        with meeting_agent.meeting_slot('synthetic-existing', 'shirley'), \
                patch.object(bridge.subprocess, 'Popen') as process:
            response = bridge.bridge_reply({'join_url': 'https://zoom.us/j/1234', 'request_id': 'a' * 64}, profile)
            self.assertIs(response['accepted'], False)
            self.assertIsNone(response['phase'])
            self.assertIn('正在处理另一场会议', response['reply'])
            process.assert_not_called()

    def test_recall_trial_link_never_falls_back_to_local_join(self):
        profile = 'shop-agent'
        marker = self.root / '.runtime' / 'shop-agent-seatalk' / bridge.RECALL_PILOT_MARKER
        marker.parent.mkdir(parents=True)
        marker.write_text('https://example.zoom.us/j/12345678\n')
        event_key = 'a' * 64
        _, job, card, _ = bridge.locations('link-' + event_key[:20], profile=profile)
        with patch.dict(os.environ, {'SHOP_AGENT_RECALL_MEETING': ''}), \
                patch.object(bridge, 'schedule') as schedule:
            for url in ('https://example.zoom.us/j/12345678',
                        'https://EXAMPLE.zoom.us:443/j/12345678/?pwd=synthetic',
                        'https://example.zoom.us/wc/join/12345678?pwd=synthetic'):
                with self.subTest(url=url):
                    response = bridge.bridge_reply({'join_url': url, 'request_id': event_key}, profile)
                    self.assertFalse(response['accepted'])
                    self.assertEqual(response['reply'],
                                     '这场测试会已指定用 Recall.ai。Recall.ai 尚未就绪，本次未派出 Bot。')
            schedule.assert_not_called()
        self.assertFalse(job.exists())
        self.assertFalse(card.exists())

    def test_recall_trial_marker_allows_explicit_recall_and_unrelated_links(self):
        marker = self.root / '.runtime' / 'shop-agent-seatalk' / bridge.RECALL_PILOT_MARKER
        marker.parent.mkdir(parents=True)
        url = 'https://example.zoom.us/j/12345678'
        marker.write_text(url)
        with patch.dict(os.environ, {'SHOP_AGENT_RECALL_MEETING': ''}), \
                patch.object(bridge, 'schedule', return_value='other request') as schedule:
            for profile, href, fingerprint in (
                ('shop-agent', 'https://example.zoom.us/j/87654321', 'a'),
                ('shop-agent', 'https://other.zoom.us/j/12345678', 'b'),
                ('shirley', url, 'c'),
            ):
                with self.subTest(profile=profile, href=href):
                    self.assertEqual(bridge.direct_join(href, fingerprint * 64, profile=profile), 'other request')
            event_key = 'd' * 64
            response = bridge.bridge_reply({'join_url': url, 'request_id': event_key, 'recall': True}, 'shop-agent')
            self.assertTrue(response['accepted'])
            _, job, _, _ = bridge.locations(response['meeting_id'], profile='shop-agent')
            self.assertEqual(bridge.read_state(job)['phase'], 'preparing')
            self.assertEqual(schedule.call_count, 3)

    def test_recall_trial_env_is_checked_without_a_marker(self):
        with patch.dict(os.environ, {'SHOP_AGENT_RECALL_MEETING': 'https://EXAMPLE.zoom.us:443/j/12345678/'}), \
                patch.object(bridge, 'schedule') as schedule:
            response = bridge.bridge_reply({'join_url': 'https://example.zoom.us/wc/join/12345678?pwd=test',
                                            'request_id': 'a' * 64}, 'shop-agent')
            self.assertFalse(response['accepted'])
            self.assertIn('Recall.ai 尚未就绪', response['reply'])
            schedule.assert_not_called()

    def test_shop_agent_separate_passcode_is_used_only_as_private_authorization_input(self):
        profile = 'shop-agent'
        event_key = 'b' * 64
        meeting_id = 'link-' + event_key[:20]
        url = 'https://example.zoom.us/j/12345678'
        passcode = 'TestPass01'
        payload = dict(join_url=url, request_id=event_key, meeting_passcode=passcode,
                       source='management_chat')
        _, job, card, output = bridge.locations(meeting_id, profile=profile)
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            invalid = bridge.bridge_reply({**payload, 'meeting_passcode': 'bad\nvalue'}, profile)
            self.assertFalse(invalid['accepted'])
            self.assertFalse(card.exists())
            with self.assertRaises(ValueError):
                bridge.bridge_reply({**payload, 'source': 'unsupported'}, profile)
            with self.assertRaises(ValueError):
                bridge.bridge_reply(payload, 'shirley')
            spawn.assert_not_called()

            reply = bridge.bridge_reply(payload, profile)
            self.assertTrue(reply['accepted'])
            self.assertEqual(reply['meeting_id'], meeting_id)
            self.assertNotIn(passcode, json.dumps(reply))
            self.assertNotIn(passcode, ' '.join(spawn.call_args.args[0]))
        auth, _ = bridge.validate_card(card, meeting_id, profile=profile)
        self.assertEqual(auth['meeting_passcode'], passcode)
        self.assertEqual(auth['meeting_url'], url)
        self.assertIn('在管理会话', auth['authorization_source'])
        output.mkdir(parents=True)
        (output / 'minutes-draft.md').write_text('回看内容 ' + passcode)
        state = bridge.set_state(job, bridge.read_state(job), 'finished', joined=True)
        minutes = bridge.private_minutes(meeting_id, state, card, output, 1)
        self.assertIn('会议密码已省略', minutes)
        self.assertNotIn(passcode, minutes)

    def test_shop_agent_reports_a_failed_zoom_audio_check(self):
        key = 'a' * 64
        profile = 'shop-agent'
        with patch.object(bridge.subprocess, 'Popen'):
            initial = bridge.bridge_reply({'join_url': 'https://zoom.us/j/1234', 'request_id': key}, profile)
            meeting_id = initial['meeting_id']
            _, job, _, _ = bridge.locations(meeting_id, profile=profile)
            with patch.object(bridge, 'healthy', return_value=True), \
                 patch.object(bridge, 'listen_service_available', return_value=True), \
                 patch.object(bridge, 'wait_child', return_value=(bridge.read_state(job), None,
                                                                     meeting_agent.ZOOM_AUDIO_UNAVAILABLE_EXIT)):
                bridge.worker(meeting_id, profile=profile)
        response = bridge.bridge_reply({'command': f'/会议 状态 {meeting_id}'}, profile)
        self.assertEqual(response['phase'], 'failed')
        self.assertEqual(response['failure_reason'], 'zoom_audio_unavailable')
        self.assertIn('麦克风已静音', response['reply'])


if __name__ == '__main__':
    unittest.main()
