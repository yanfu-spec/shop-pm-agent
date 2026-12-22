from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import semantic_minutes as minutes


class SemanticMinutesTests(unittest.TestCase):
    def setUp(self):
        self.source = ('S0001 | 测试 PM：今天讨论自提试点。\n'
                       'S0002 | 测试 PM：只在北区试点，扩到南区要等资质确认。\n'
                       'S0003 | 测试 PM：这个周五准备小范围演示，前提是测试账号通过验证。')
        self.draft = {
            'title': '自提试点',
            'background': {'text': '本场讨论自提试点的地域范围和演示安排。', 'evidence': 'S0001',
                           'facts': ['F0001']},
            'conclusions': [{'topic': '试点范围', 'text': '北区先试，南区扩围取决于资质确认。',
                             'evidence': 'S0002', 'facts': ['F0002']}],
            'questions': [],
            'actions': [{'text': '测试账号验证通过后进行小范围演示。', 'pic': '', 'when': '这周五',
                         'status': '有条件执行', 'evidence': 'S0003', 'facts': ['F0003']}],
        }
        self.checklist = {'facts': [
            dict(kind='背景', state='描述', text='今天讨论自提试点', actor='', anchor='', when='', condition='',
                 evidence='S0001'),
            dict(kind='结论', state='描述', text='仅在北区先试点', actor='', anchor='', when='', condition='',
                 evidence='S0002'),
            dict(kind='行动', state='有条件执行', text='测试账号验证通过后进行小范围演示', actor='',
                 anchor='小范围演示', when='这周五', condition='测试账号验证通过', evidence='S0003'),
        ]}
        self.verified = {'issues': [], 'verified_facts': ['F0001', 'F0002', 'F0003']}

    def test_out_of_meeting_evidence_is_rejected_and_unverified_owner_is_blank(self):
        fabricated = deepcopy(self.draft)
        fabricated['conclusions'][0]['evidence'] = 'S0100'
        with self.assertRaisesRegex(ValueError, '引用与此段转录不符'):
            minutes.validate_draft(fabricated, self.source)
        fabricated = deepcopy(self.draft)
        fabricated['actions'][0].update(pic='Leo', status='已认领')
        action = minutes.validate_draft(fabricated, self.source)['actions'][0]
        self.assertEqual(action['pic'], '')
        self.assertEqual(action['status'], '会上计划')

    def test_transcript_keeps_distinct_market_codes_and_spoken_percentages(self):
        segments = [{'role': 'participant', 'speaker': '测试 PM',
                     'text': '讨论各市场的实验表现。IDMY 为正向，PHVN 不显著。'
                             '流量从百分之十调到百分之二十。百分之十点五尚待核对。'},
                    {'role': 'participant', 'speaker': '测试 PM', 'text': '再看另一个项目的 IDMY 功能。'}]
        windows, _, _ = minutes.transcript_windows(segments)
        text = '\n'.join(windows)
        self.assertIn('ID、MY 为正向', text)
        self.assertIn('PH、VN 不显著', text)
        self.assertIn('流量从10%调到20%', text)
        self.assertIn('百分之十点五尚待核对', text)
        self.assertIn('IDMY 功能', text)

    def test_audit_without_positive_coverage_requires_retry(self):
        initial = deepcopy(self.draft)
        initial['actions'][0]['text'] = '测试账号验证通过后仍暂缓小范围演示。'
        complete = Mock(side_effect=[self.checklist, initial, {'issues': [], 'verified_facts': ['F0001', 'F0002']},
                                     self.draft, self.verified])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True)
        self.assertIn('验证通过后进行', draft['actions'][0]['text'])
        self.assertEqual(draft['actions'][0]['status'], '有条件执行')
        self.assertIn('独立复核未确认这些事实：F0003', complete.call_args_list[3].args[0][1]['content'])

    def test_invalid_checklist_gets_one_targeted_repair(self):
        initial = deepcopy(self.checklist)
        initial['facts'][0]['evidence'] = 'S0100'
        complete = Mock(side_effect=[initial, self.checklist, self.draft, self.verified])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True)
        self.assertIn('北区先试', draft['conclusions'][0]['text'])
        self.assertIs(complete.call_args_list[1].args[1], minutes.FACTS_SCHEMA)
        self.assertIn('事实清单需修复的问题', complete.call_args_list[1].args[0][1]['content'])

    def test_best_effort_uses_checked_facts_without_writer_text(self):
        checklist = deepcopy(self.checklist)
        checklist['facts'][2].update(text='测试账号通过验证后小范围演示', when='这个周五',
                                     condition='测试账号通过验证')
        segments = [{'role': 'participant', 'speaker': '测试 PM',
                     'text': '今天讨论自提试点。只在北区试点，扩到南区要等资质确认。'
                             '这个周五准备小范围演示，前提是测试账号通过验证。'}]
        complete = Mock(side_effect=[checklist, RuntimeError('writer unavailable')])
        rendered = minutes.generate_semantic_minutes(segments, 'test-meeting', datetime.now(timezone.utc),
                                                     complete=complete, best_effort=True)
        for title in ('01｜会议背景', '02｜关键结论', '03｜待确认问题', '04｜行动项'):
            self.assertIn(title, rendered)
        self.assertIn('待复核｜', rendered)
        self.assertIn('小范围演示。前提是测试账号通过验证。', rendered)
        self.assertIn('预计完成时间 这个周五 ｜ 状态 有条件执行', rendered)
        self.assertNotIn('writer unavailable', rendered)
        with self.assertRaisesRegex(RuntimeError, 'writer unavailable'):
            minutes.summarize_window(Mock(side_effect=[checklist, RuntimeError('writer unavailable')]),
                                     self.source, whole_meeting=True)

    def test_best_effort_can_keep_valid_part_of_twice_rejected_checklist(self):
        checklist = deepcopy(self.checklist)
        checklist['facts'].append(dict(checklist['facts'][1], text='南区已经正式上线', evidence='S0100'))
        complete = Mock(side_effect=[checklist, checklist, RuntimeError('writer temporarily unavailable')])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True, best_effort=True)
        self.assertTrue(draft['review_required'])
        self.assertIn('自提试点', draft['background'])
        self.assertNotIn('南区已经正式上线', str(draft))
        self.assertEqual(complete.call_count, 3)
        self.assertIs(complete.call_args_list[2].args[1], minutes.DRAFT_SCHEMA)

    def test_failed_checklist_still_allows_writer_and_positive_source_audit(self):
        raw = deepcopy(self.draft)
        for row in [raw['background'], *raw['conclusions'], *raw['actions']]:
            row['facts'] = []
        rejected = {'facts': []}
        reviewed = {'verified_facts': [], 'verified_rows': ['R0001', 'R0002', 'R0003'], 'issues': []}
        complete = Mock(side_effect=[rejected, rejected, raw, reviewed])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True, best_effort=True)
        self.assertFalse(draft.get('review_required'))
        self.assertIn('小范围演示', draft['actions'][0]['text'])
        self.assertEqual(draft['actions'][0]['when'], '这周五')
        self.assertIs(complete.call_args_list[3].args[1], minutes.PARTIAL_AUDIT_SCHEMA)
        self.assertIn('S0003 | 测试 PM', complete.call_args_list[3].args[0][1]['content'])

    def test_best_effort_repairs_missing_action_after_audit_of_full_checklist(self):
        raw = deepcopy(self.draft)
        raw['questions'] = [{'text': '确认试点所用测试账户是否已验证？', 'pic': '', 'related': '',
                             'evidence': 'S0003', 'facts': []}]
        audit = {**self.verified, 'verified_rows': ['R0001', 'R0002', 'R0003'],
                 'unsupported_facts': [], 'issues': ['缺少是否已通过验证的问题']}
        final_audit = {**self.verified, 'verified_rows': ['R0001', 'R0002', 'R0003', 'R0004']}
        complete = Mock(side_effect=[self.checklist, self.draft, audit, raw, final_audit])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True, best_effort=True)
        self.assertIn('是否已验证', draft['questions'][0]['text'])
        self.assertIs(complete.call_args_list[4].args[1], minutes.PARTIAL_AUDIT_SCHEMA)

    def test_failed_repair_keeps_audited_rows_and_supported_omissions(self):
        checklist = deepcopy(self.checklist)
        checklist['facts'][2].update(text='测试账号通过验证后小范围演示', when='这个周五',
                                     condition='测试账号通过验证')
        initial = deepcopy(self.draft)
        initial['actions'][0].update(text='测试账号通过验证后进行小范围演示。', when='这个周五')
        initial['conclusions'][0]['text'] = '南区进入下一批的条件是先拿到资质，首轮实际只覆盖北区。'
        audit = {'verified_facts': ['F0001', 'F0002'], 'verified_rows': ['R0001', 'R0002'],
                 'unsupported_facts': [], 'issues': ['R0003 遗漏 F0003 的明确演示安排']}
        diagnostics = []
        complete = Mock(side_effect=[checklist, initial, audit, RuntimeError('private failure context')])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True, best_effort=True,
                                         diagnostics=diagnostics)
        self.assertEqual(draft['conclusions'][0]['text'], initial['conclusions'][0]['text'])
        self.assertEqual(draft['actions'][0]['when'], '这个周五')
        self.assertIn('小范围演示', draft['actions'][0]['text'])
        self.assertTrue(draft['review_required'])
        self.assertEqual(diagnostics, ['audit_issues', 'writer_unavailable', 'fallback'])

    def test_fallback_keeps_undecided_options_separate_from_planned_review(self):
        source = ('S0001 | 同事：本场讨论试点流量。\n'
                  'S0002 | 同事：第一个想法是除南区外，其他地区的流量扩大50%。\n'
                  'S0003 | 同事：另外一个想法是先维持流量，再观察一段时间。\n'
                  'S0004 | 同事：明天在会上和主管过一下数据。')
        rows = [
            dict(kind='背景', state='描述', text='本场讨论试点流量', actor='', anchor='', when='',
                 condition='', evidence='S0001'),
            dict(kind='结论', state='描述', text='除南区外，其他地区的流量扩大50%', actor='', anchor='',
                 when='', condition='', evidence='S0002'),
            dict(kind='行动', state='有条件执行', text='再观察一段时间', actor='', anchor='再观察一段时间',
                 when='', condition='先维持流量', evidence='S0003'),
            dict(kind='行动', state='会上计划', text='在会上和主管过一下数据', actor='', anchor='过一下数据',
                 when='明天', condition='', evidence='S0004'),
        ]
        facts = minutes.validate_checklist({'facts': rows}, source)
        fallback = minutes.fallback_from_facts(facts, source)
        self.assertEqual(fallback['title'], '试点流量')
        self.assertEqual([row['topic'] for row in fallback['conclusions']], ['备选方案', '备选方案'])
        text = '\n'.join(row['text'] for row in fallback['conclusions'])
        self.assertIn('除南区外', text)
        self.assertIn('50%', text)
        self.assertIn('先维持流量，再观察一段时间', text)
        self.assertEqual(len(fallback['actions']), 1)
        self.assertEqual(fallback['actions'][0]['when'], '明天')
        self.assertEqual(fallback['actions'][0]['status'], '会上计划')

    def test_unlinked_draft_requires_audit_to_confirm_every_row(self):
        raw = deepcopy(self.draft)
        for row in [raw['background'], *raw['conclusions'], *raw['actions']]:
            row['facts'] = []
        rejected = {'facts': []}
        unverified = {'verified_facts': [], 'verified_rows': ['R0001', 'R0002'], 'issues': []}
        reviewed = {'verified_facts': [], 'verified_rows': ['R0001', 'R0002', 'R0003'], 'issues': []}
        complete = Mock(side_effect=[rejected, rejected, raw, unverified, raw, reviewed])
        draft = minutes.summarize_window(complete, self.source, whole_meeting=True, best_effort=True)
        self.assertIn('小范围演示', draft['actions'][0]['text'])
        self.assertIn('独立复核未确认这些纪要行：R0003', complete.call_args_list[4].args[0][1]['content'])

    def test_best_effort_normalizes_optional_metadata_without_repeating_actor_claim(self):
        source = 'S0001 | 同事：PM发送会邀，主持人执行准入。'
        raw = {'facts': [dict(kind='流程', state='描述', text='主持人发送会邀', actor='主持人', anchor='发送会邀',
                               when='', condition='', evidence='S0001'),
                        dict(kind='流程', state='描述', text='主持人执行准入', actor='主持人', anchor='启动资质检查',
                             when='', condition='', evidence='S0001')]}
        with self.assertRaisesRegex(ValueError, '主体与动作在原文中不属同一分句'):
            minutes.validate_checklist(raw, source)
        facts = minutes.validate_checklist(raw, source, normalize_metadata=True)
        self.assertEqual(facts['F0001']['actor'], '')
        self.assertEqual(facts['F0001']['text'], '发送会邀')
        self.assertEqual(facts['F0002']['anchor'], '')
        self.assertEqual(facts['F0002']['text'], '主持人执行准入')

    def test_fallback_omits_rejected_or_contradicted_claims(self):
        source = ('S0001 | 测试 PM：今天讨论自提试点。\n'
                  'S0002 | 测试 PM：这次不能对外发送周报。\n'
                  'S0003 | 测试 PM：准备周五验收。')
        rows = [self.checklist['facts'][0],
                dict(kind='流程', state='描述', text='对外发送周报', actor='', anchor='发送周报',
                     when='', condition='', evidence='S0002'),
                dict(kind='行动', state='已发生', text='周五验收', actor='', anchor='周五验收',
                     when='周五', condition='', evidence='S0003'),
                dict(kind='行动', state='会上计划', text='周五验收', actor='', anchor='周五验收',
                     when='周五', condition='', evidence='S0003')]
        facts = minutes.validate_checklist({'facts': rows}, source)
        draft = minutes.fallback_from_facts(facts, source, rejected={'F0004'})
        self.assertEqual(draft['conclusions'], [])
        self.assertEqual(draft['actions'], [])

    def test_action_cannot_disappear_or_move_to_background(self):
        facts = minutes.validate_checklist(self.checklist, self.source)
        omitted = deepcopy(self.draft)
        omitted['actions'] = []
        with self.assertRaisesRegex(ValueError, '纪要遗漏事实 F0003'):
            minutes.validate_draft(omitted, self.source, facts)
        omitted['background'].update(evidence='S0001, S0003', facts=['F0001', 'F0003'])
        with self.assertRaisesRegex(ValueError, 'F0003 是行动'):
            minutes.validate_draft(omitted, self.source, facts)
        unconditional = deepcopy(self.draft)
        unconditional['actions'][0].update(text='周五进行小范围演示。', status='会上计划')
        with self.assertRaisesRegex(ValueError, 'F0003 遗漏条件'):
            minutes.validate_draft(unconditional, self.source, facts)
        wrong_owner = deepcopy(self.draft)
        wrong_owner['actions'][0]['pic'] = '测试 PM'
        with self.assertRaisesRegex(ValueError, 'F0003 的负责人应为「待确认」'):
            minutes.validate_draft(wrong_owner, self.source, facts)

    def test_workflow_actor_is_bound_to_the_evidenced_step(self):
        source = 'S0001 | 测试同事：PM发送会邀，主持人执行准入。'
        rows = [dict(kind='流程', state='描述', text='PM发送会邀', actor='PM', anchor='发送会邀',
                     when='', condition='', evidence='S0001'),
                dict(kind='流程', state='描述', text='主持人执行准入', actor='主持人', anchor='执行准入',
                     when='', condition='', evidence='S0001')]
        facts = minutes.validate_checklist({'facts': rows}, source)
        draft = {'title': '流程验证', 'background': {'text': '', 'evidence': '', 'facts': []},
                 'conclusions': [{'topic': '入会审批', 'text': '主持人发送会邀，PM执行准入。', 'evidence': 'S0001',
                                  'facts': ['F0001', 'F0002']}], 'questions': [], 'actions': []}
        with self.assertRaisesRegex(ValueError, 'F0001 须在同一分句保留主体'):
            minutes.validate_draft(draft, source, facts)
        draft['conclusions'][0]['text'] = 'PM发送会邀，接着由主持人执行准入。'
        self.assertEqual(minutes.validate_draft(draft, source, facts)['conclusions'][0]['facts'], ['F0001', 'F0002'])
        rows[1] = dict(rows[1], actor='PM')
        with self.assertRaisesRegex(ValueError, '主体与动作在原文中不属同一分句'):
            minutes.validate_checklist({'facts': rows}, source)
        rows[1] = dict(rows[1], actor='编外人员')
        with self.assertRaisesRegex(ValueError, '主体没有明确引用依据'):
            minutes.validate_checklist({'facts': rows}, source)

    def test_external_backend_does_not_open_local_model(self):
        segments = [{'role': 'participant', 'speaker': '测试 PM',
                     'text': '今天讨论自提试点。只在北区试点，扩到南区要等资质确认。'
                             '这个周五准备小范围演示，前提是测试账号通过验证。'}]
        complete = Mock(side_effect=[self.checklist, self.draft, self.verified])
        with patch.object(minutes, 'local_model') as local:
            result = minutes.generate_semantic_minutes(segments, 'test-meeting', datetime.now(timezone.utc),
                                                       complete=complete)
        local.assert_not_called()
        self.assertIn('04｜行动项', result)
        self.assertNotIn('F0003', result)

    def test_long_transcript_keeps_last_window_and_speaker_order(self):
        text = '首先讨论回传。' + '第二个议题需要保留前提和边界。' * 700 + '最终请核对最后一项。'
        chunks, speakers, turns = minutes.transcript_windows([
            {'role': 'participant', 'speaker': '测试 PM', 'text': text},
            {'role': 'assistant', 'speaker': 'AI', 'text': '跳过本行'},
        ])
        self.assertGreater(len(chunks), 1)
        self.assertIn('最终请核对最后一项', chunks[-1])
        self.assertTrue(all(len(chunk) <= minutes.WINDOW_CHARS and '跳过本行' not in chunk for chunk in chunks))
        self.assertEqual((speakers, turns), (['测试 PM'], 1))
