import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from check_codex import fixture
from grounded_dialogue import answer, approved_fast_answer, compose, retrieve, validate_reply
from llm_backend import codex_command, parse_codex_output, validate_backend_authorization, redact_meeting_access
from policy import eligible_facts
import meeting_agent


class CodexDialogueTests(unittest.TestCase):
    def test_meeting_link_and_password_are_removed_from_question_and_history(self):
        auth={'meeting_url':'https://example.zoom.us/j/000000?pwd=SYNTHETIC_SECRET'}
        messages=[{'role':'user','content':auth['meeting_url']},
                  {'role':'assistant','content':'SYNTHETIC_SECRET'},
                  {'role':'user','content':'会议密码是测试口令。 phase two is not scheduled.'}]
        safe=json.dumps(redact_meeting_access(messages,auth),ensure_ascii=False)
        self.assertNotIn('SYNTHETIC_SECRET',safe)
        self.assertNotIn('example.zoom.us',safe)
        self.assertNotIn('测试口令',safe)
        self.assertIn('phase two is not scheduled',safe)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.auth = fixture(self.root)
        self.facts = eligible_facts(self.root, self.auth)
        env = patch.dict(os.environ, {'JOINLY_LLM_PROVIDER': 'codex'})
        env.start()
        self.addCleanup(env.stop)

    def test_explicit_network_and_source_authority_is_required(self):
        for change in [{}, {'llm': {**self.auth['llm'], 'allow_network_model': False}},
                       {'llm': {**self.auth['llm'], 'allow_transcript_text': False}},
                       {'llm': {**self.auth['llm'], 'approved_source_ids': []}}]:
            auth = dict(self.auth)
            auth.pop('llm')
            auth.update(change)
            with self.assertRaises(ValueError):
                validate_backend_authorization(auth)

    def test_followup_history_reaches_model_and_citations_remain(self):
        history = [{'role': 'user', 'content': 'Which reservations are excluded?'},
                   {'role': 'assistant', 'content': 'Weekend reservations are excluded.'}]
        result = {'action': 'answer', 'answer': 'There are no weekend staff available.',
                  'citations': ['F-DEMO-REASON']}
        with patch('grounded_dialogue.generate_json', return_value=result) as generate:
            reply = compose('Why are they excluded?', self.root, self.auth, self.facts, history)
        sent = generate.call_args.args[0]
        self.assertEqual(sent[1:3], history)
        self.assertEqual(reply['citations'][0]['source_id'], 'S-SYNTHETIC-LIBRARY')
        self.assertEqual(reply['answer_basis'], 'approved_prd_grounded_dialogue')

    def test_approved_keywords_find_a_fact_without_entering_model_evidence(self):
        fact = {**self.facts['F-DEMO-REASON'], 'keywords': ['offday blackout']}
        facts = {**self.facts, fact['id']: fact}
        result = {'action': 'answer', 'answer': fact['answer_en'], 'citations': [fact['id']]}
        with patch('grounded_dialogue.generate_json', return_value=result) as generate:
            reply = compose('Could you explain the offday blackout?', self.root, self.auth, facts, [])
        prompt = generate.call_args.args[0][0]['content']
        evidence = json.loads(prompt.split('EVIDENCE: ', 1)[-1])
        self.assertEqual(evidence, [{'id': fact['id'], 'text': fact['answer_en']}])
        self.assertEqual(reply['fact_ids'], [fact['id']])

    def test_short_followup_keeps_an_explicit_new_topic_ahead_of_history(self):
        history = [{'role': 'user', 'content': 'Describe the weekday reservation limits and staffing plan.'},
                   {'role': 'assistant', 'content': 'Reservations, staffing, and weekday limits are documented.'}]
        previous = [{'id': f'prior-{i}', 'text': history[0]['content']} for i in range(5)]
        new = {'id': 'new', 'text': 'Pharmacy badges require a region-specific review.'}
        selected = retrieve('Pharmacy badges?', previous + [new], history)
        self.assertEqual(selected[0], new)
        self.assertEqual(retrieve('Why?', previous + [new], history)[0], previous[0])

    def test_commitment_and_changed_source_never_call_model(self):
        with patch('grounded_dialogue.generate_json') as generate:
            reply = asyncio.run(answer('Can you promise launch next Friday?', self.root, self.auth, self.facts, []))
            self.assertTrue(reply['confirmation_reason'])
            (self.root / 'context/sources/invented-library.txt').write_text('Unapproved source change')
            with self.assertRaises(ValueError):
                eligible_facts(self.root, self.auth)
            generate.assert_not_called()

    def test_clear_scope_uses_current_approved_original_without_model_wait(self):
        path=self.root/'context/approved_facts.json'
        catalog=json.loads(path.read_text())
        scope={**catalog['facts'][0],'id':'F-TH-SCOPE'}
        phase={**catalog['facts'][2],'id':'F-TH-DEFERRED'}
        catalog['facts'] += [scope,phase]
        path.write_text(json.dumps(catalog))
        self.auth['approved_fact_ids'] += [scope['id'],phase['id']]
        with patch('grounded_dialogue.generate_json') as generate:
            for question, expected, language in [
                ('Assistant, what is included in phase one?', scope, 'en'),
                ('Assistant, what is included phase 1.', scope, 'en'),
                ('Hey Assistant, what does phase 1 cover?', scope, 'en'),
                ('Which features are included in phase one?', scope, 'en'),
                ('Phase 1?', scope, 'en'),
                ('助手，一期，包含哪些内容？', scope, 'zh'),
                ('那第二期包括什么？', phase, 'zh'),
                ('那，第二期 的范围是什么？', phase, 'zh'),
                ('第二阶段具体包括哪些功能？', phase, 'zh'),
            ]:
                reply=asyncio.run(answer(question,self.root,self.auth,self.facts,[]))
                self.assertEqual(reply['response_status'],'approved_fast_answer')
                self.assertEqual(reply['answer'],expected['answer_'+language])
                self.assertEqual(reply['citations'][0]['source_id'],expected['source_id'])
            generate.assert_not_called()

    def test_unambiguous_pharmacy_and_sort_questions_use_approved_verbatim_answers(self):
        catalog_path = self.root / 'context/approved_facts.json'
        catalog = json.loads(catalog_path.read_text())
        pharmacy = {**catalog['facts'][0], 'id': 'F-TH-ID-PHARMACY'}
        sorting = {**catalog['facts'][1], 'id': 'F-TH-SORT'}
        catalog['facts'] += [pharmacy, sorting]
        catalog_path.write_text(json.dumps(catalog))
        self.auth['approved_fact_ids'] += [pharmacy['id'], sorting['id']]
        facts = eligible_facts(self.root, self.auth)

        with patch('grounded_dialogue.generate_json') as generate:
            for question, fact, language in [
                ('那印尼药房标签有什么特殊规则？', pharmacy, 'zh'),
                ('What are the rules for the pharmacy label in Indonesia?', pharmacy, 'en'),
                ('助手，信任标签怎么排序？', sorting, 'zh'),
                ('How are the trust assets interleaved?', sorting, 'en'),
            ]:
                reply = asyncio.run(answer(question, self.root, self.auth, facts, []))
                self.assertEqual(reply['response_status'], 'approved_fast_answer')
                self.assertEqual(reply['answer'], fact['answer_' + language])
                self.assertEqual(reply['fact_ids'], [fact['id']])
            generate.assert_not_called()

        for question in [
            '为什么印尼药房标签有特殊规则？',
            'What are the rules for the pharmacy label in Malaysia?',
            'How are trust assets sorted compared with other labels?',
            '一期包含哪些内容，什么时候上线？',
            'Could you explain why phase 2 includes these features?',
        ]:
            self.assertIsNone(approved_fast_answer(question, self.auth, facts))
        self.assertIsNone(approved_fast_answer('信任标签怎么排序？', self.auth, self.facts))

    def test_short_speech_uses_matching_language_and_original_remains_model_evidence(self):
        fact = {**self.facts['F-DEMO-REASON'], 'id': 'F-TH-SORT',
                'keywords': ['信任标签', 'sorting'],
                'spoken_answer_zh': '已批准的简短口播。', 'spoken_answer_en': ' '}
        facts = {fact['id']: fact}
        self.assertEqual(approved_fast_answer('信任标签怎么排序？', self.auth, facts)['answer'],
                         fact['spoken_answer_zh'])
        self.assertEqual(approved_fast_answer('How are trust assets sorted?', self.auth, facts)['answer'],
                         fact['answer_en'])

        reply = {'action': 'answer', 'answer': fact['answer_zh'], 'citations': [fact['id']]}
        with patch('grounded_dialogue.generate_json', return_value=reply) as generate:
            compose('为什么信任标签这样排序？', self.root, self.auth, facts, [])
        prompt = generate.call_args.args[0][0]['content']
        evidence = json.loads(prompt.split('EVIDENCE: ', 1)[-1])
        self.assertEqual(evidence, [{'id': fact['id'], 'text': fact['answer_zh']}])

    def test_fast_answer_does_not_turn_explanations_into_scope_recitals(self):
        result={'action':'answer','answer':'There are no weekend staff available.','citations':['F-DEMO-REASON']}
        with patch('grounded_dialogue.generate_json',return_value=result) as generate:
            reply=asyncio.run(answer('Why are weekends excluded?',self.root,self.auth,self.facts,[]))
            self.assertEqual(reply['response_status'],'model_answer')
            generate.assert_called_once()

    def test_fast_answer_rechecks_source_instead_of_serving_stale_facts(self):
        path=self.root/'context/approved_facts.json'
        catalog=json.loads(path.read_text())
        scope={**catalog['facts'][0],'id':'F-TH-SCOPE'}
        catalog['facts'].append(scope);path.write_text(json.dumps(catalog))
        self.auth['approved_fact_ids'].append(scope['id'])
        stale=eligible_facts(self.root,self.auth)
        (self.root/'context/sources/invented-library.txt').write_text('Unapproved new version')
        with patch('grounded_dialogue.generate_json') as generate:
            reply=asyncio.run(answer('Assistant, what is included in phase one?',self.root,self.auth,stale,[]))
            self.assertEqual(reply['response_status'],'backend_error')
            generate.assert_not_called()

    def test_fabricated_citations_numbers_and_commitments_are_rejected(self):
        evidence = [{'id': 'E1', 'source_id': 'S1', 'locator': 'paragraph', 'text': 'No launch date is approved.'}]
        for reply in [
            {'action': 'answer', 'answer': 'Launch tomorrow.', 'citations': ['MISSING']},
            {'action': 'answer', 'answer': 'Launch in 7 days.', 'citations': ['E1']},
            {'action': 'answer', 'answer': 'We promise launch.', 'citations': ['E1']},
        ]:
            with self.assertRaises(ValueError):
                validate_reply(reply, evidence)

    def test_incomplete_or_tool_using_cli_output_is_rejected(self):
        complete = [
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{"action":"confirm","answer":"","citations":[]}'}},
            {'type': 'turn.completed'},
        ]
        self.assertEqual(parse_codex_output('\n'.join(map(json.dumps, complete)))['action'], 'confirm')
        for events in [complete[:-1], [{'type': 'turn.failed'}],
                       [{'type': 'item.completed', 'item': {'type': 'mcp_tool_call'}}] + complete]:
            with self.assertRaises(ValueError):
                parse_codex_output('\n'.join(map(json.dumps, events)))

    def test_worker_is_isolated_and_reuses_cli_auth_without_copying_it(self):
        with patch('llm_backend.codex_settings', return_value=('openai', 'example-model', None)), \
             patch('llm_backend.shutil.which', return_value='/usr/local/bin/codex'):
            command = codex_command(self.root)
        text = ' '.join(command)
        self.assertIn('--ignore-user-config', command)
        self.assertIn('--ephemeral', command)
        self.assertIn('read-only', command)
        self.assertIn('shell_tool', command)
        self.assertIn('plugins', command)
        self.assertNotIn('auth.json', text)
        self.assertNotIn('danger-full-access', text)

    def test_expired_authority_and_audio_check_do_not_call_model(self):
        with patch('grounded_dialogue.generate_json') as generate:
            self.auth['revoked'] = True
            reply = asyncio.run(answer('Explain the pilot scope.', self.root, self.auth, self.facts, []))
            self.assertEqual(reply['response_status'], 'backend_error')
            self.auth['revoked'] = False
            reply = asyncio.run(answer('Assistant, can you hear me?', self.root, self.auth, self.facts, []))
            self.assertEqual(reply['response_status'], 'local_receipt')
            generate.assert_not_called()

    def test_meeting_loop_uses_codex_history_and_keeps_generated_answer(self):
        self.auth['trigger_aliases'] = ['assistant']
        auth_file = self.root / 'authorization.json'
        auth_file.write_text(json.dumps(self.auth))
        (self.root / '.runtime').mkdir()
        folder = self.root / 'meetings' / self.auth['meeting_id']
        spoken = []
        questions = ['Assistant, what is in the pilot?', 'Assistant, why are they excluded?']
        segments = []

        class FakeClient:
            joined = True
            def __init__(inner, *args, **kwargs):
                inner.client = inner
                inner.join_meeting = AsyncMock()
                inner.unmute = AsyncMock()
                inner.leave_meeting = AsyncMock()
                inner.get_transcript = AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {'segments': segments}))
            async def __aenter__(inner):return inner
            async def __aexit__(inner, *args):pass
            async def read_resource(inner, uri):
                i = len(segments)
                if i<len(questions):
                    segments.append({'text':questions[i], 'start':i*10, 'end':i*10+2,
                                     'role':'participant', 'speaker':'Synthetic participant'})
                return [SimpleNamespace(text=json.dumps({'segments':segments}))]
            async def call_tool(inner, name, arguments):
                await inner.speak_text(arguments['text'])
                return SimpleNamespace(data='Finished speaking.')
            async def speak_text(inner, text):
                spoken.append(text)
                if len(spoken) == 3:(folder / 'STOP').touch()

        responses = [{'answer': 'Only weekday reservations are supported.', 'fact_ids':['F-DEMO-SCOPE'],
                      'confirmation_reason':None, 'citations':[{'source_id':'S-SYNTHETIC-LIBRARY', 'locator':'scope'}]},
                     {'answer': 'No weekend staff are available.', 'fact_ids':['F-DEMO-REASON'],
                      'confirmation_reason':None, 'citations':[{'source_id':'S-SYNTHETIC-LIBRARY', 'locator':'reason'}]}]
        with patch.object(meeting_agent, 'ROOT', self.root), \
             patch('joinly_client.JoinlyClient', FakeClient), \
             patch('meeting_agent.grounded_dialogue.answer', new_callable=AsyncMock, side_effect=responses) as compose_reply:
            asyncio.run(meeting_agent.run_meeting(auth_file))
        self.assertEqual(spoken[-2:], [r['answer'] for r in responses])
        previous_turns = compose_reply.call_args_list[1].args[4]
        self.assertEqual(previous_turns[0]['content'], questions[0])
        self.assertEqual(previous_turns[1]['content'], responses[0]['answer'])
        self.assertIn('S-SYNTHETIC-LIBRARY / reason', (folder / 'minutes-draft.md').read_text())
        self.assertFalse((self.root / '.runtime/active-meeting.json').exists())

    def test_unmute_failure_leaves_without_starting_voice_dialogue(self):
        auth_file=self.root/'authorization.json';auth_file.write_text(json.dumps(self.auth))
        (self.root/'.runtime').mkdir()
        instances=[]
        class FailedAudioClient:
            joined=True
            def __init__(inner,*args,**kwargs):
                instances.append(inner)
                inner.join_meeting=AsyncMock()
                inner.unmute=AsyncMock(side_effect=RuntimeError('Synthetic mic verification failure'))
                inner.leave_meeting=AsyncMock()
                inner.get_transcript=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kwargs:{'segments':[]}))
            async def __aenter__(inner):return inner
            async def __aexit__(inner,*args):pass
        with patch.object(meeting_agent,'ROOT',self.root),patch('joinly_client.JoinlyClient',FailedAudioClient), \
             patch('meeting_agent.grounded_dialogue.answer',new_callable=AsyncMock) as generate:
            with self.assertRaisesRegex(RuntimeError,'mic verification failure'):
                asyncio.run(meeting_agent.run_meeting(auth_file))
            generate.assert_not_awaited()
        instances[0].leave_meeting.assert_awaited_once()
        self.assertFalse((self.root/'.runtime/active-meeting.json').exists())


if __name__ == '__main__':
    unittest.main()
