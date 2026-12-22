import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from check_codex import fixture
from llm_backend import generate_json
from live_dialogue import LiveDialogue, TurnBuffer


def row(text, start=0, speaker='Yan', id='T1'):
    return {'id':id,'text':text,'start':start,'end':start+1,'speaker':speaker,'role':'participant'}


class TurnBufferTests(unittest.TestCase):
    def test_explicit_ai_wake_phrase_survives_missing_question_words(self):
        turns=TurnBuffer(['assistant','助手','yan'])
        turns.feed([row('助手 phase 2 神魔石后上线')],0)
        self.assertEqual(len(turns.flush(0.5)),1)
        turns=TurnBuffer(['assistant','助手','yan'])
        turns.feed([row('Yan shared the notes today.')],0)
        self.assertEqual(turns.flush(0.5),[])

    def test_fragments_are_joined_and_followup_needs_no_name(self):
        turns=TurnBuffer(['assistant','助手'])
        self.assertEqual(turns.feed([row('Assistant,',0)],0),[])
        self.assertEqual(turns.flush(0.2),[])
        turns.feed([row('what is supported?',1,id='T2')],0.25)
        question=turns.flush(0.7)[0]
        self.assertEqual(question['question'],'Assistant, what is supported?')
        self.assertEqual(question['transcript_ids'],['T1','T2'])
        turns.feed([row('Why?',5,id='T3')],1)
        self.assertEqual(turns.flush(1.5)[0]['trigger'],'followup')

    def test_other_speakers_expiry_and_assistant_echo_do_not_extend_conversation(self):
        for second,now in [(row('Why?',5,speaker='Someone else'),2),(row('Why?',5),60)]:
            turns=TurnBuffer(['assistant'])
            turns.feed([row('Assistant, what is supported?')],0)
            turns.flush(0.5)
            turns.feed([second],now)
            self.assertEqual(turns.flush(now+0.5),[])
        turns=TurnBuffer(['assistant'])
        turns.feed([{**row('Assistant, why?'),'role':'assistant'}],0)
        self.assertEqual(turns.flush(1),[])

    def test_wake_word_can_arrive_in_its_own_asr_window(self):
        turns=TurnBuffer(['assistant'])
        turns.feed([row('Assistant.')],0)
        self.assertEqual(turns.flush(0.5),[])
        turns.feed([row('What is supported?',4,id='T2')],3)
        self.assertEqual(turns.flush(3.5)[0]['question'],'What is supported?')

    def test_elliptical_followups_do_not_need_asr_question_marks(self):
        turns=TurnBuffer(['assistant','助手'])
        turns.feed([row('Assistant, what is supported?')],0);turns.flush(0.5)
        for i,text in enumerate(['And phase two.','More details.','那二期的范围。']):
            turns.feed([row(text,5+i*5,id=str(i))],1+i)
            self.assertEqual(turns.flush(1.5+i)[0]['trigger'],'followup')

    def test_observed_english_scope_misrecognition_is_kept_inside_followup_window(self):
        turns=TurnBuffer(['assistant'])
        turns.feed([row('Okay, watch included in FES2.')],0)
        self.assertEqual(turns.flush(0.5),[])
        turns.feed([row('Assistant, what is included in phase one?',5,id='T2')],1)
        turns.flush(1.5)
        turns.feed([row('Okay, watch included in FES2.',10,id='T3')],2)
        turn=turns.flush(2.5)[0]
        self.assertEqual(turn['trigger'],'followup')
        self.assertEqual(turn['question'],'Okay, watch included in FES2.')

    def test_observed_side_discussion_is_not_queued_as_a_followup(self):
        turns=TurnBuffer(['assistant','助手'])
        turns.feed([row('Assistant, what is in scope?')],0);turns.flush(0.5)
        for i,text in enumerate(["and you'll find a pair of deep.",
            '那就是那次也就是被打断了，因为它有一个机制就是如果别人打断你先停止发言。',
            "I am AI assistant, so I can't stop my eyes.",
            'And phase two is under discussion.', '那二期就先这样吧。']):
            turns.feed([row(text,5+i*5,id=str(i))],1+i)
            self.assertEqual(turns.flush(1.5+i),[])
        turns.feed([row('And phase two.',35,id='T9')],7)
        self.assertEqual(turns.flush(7.5)[0]['trigger'],'followup')

    def test_repeated_questions_are_new_turns_and_business_stop_is_not_interruption(self):
        turns=TurnBuffer(['assistant'])
        for i in range(2):
            turns.feed([row('Assistant, what is supported?',i*5,id=str(i))],i*2)
            self.assertEqual(len(turns.flush(i*2+0.5)),1)
        turns.feed([row('How do we stop invalid bookings?',15)],5)
        self.assertEqual(turns.flush(5.5)[0]['kind'],'question')
        turns.feed([row('Stop please.',20)],6)
        self.assertEqual(turns.flush(6.5)[0]['kind'],'interrupt')
        turns.feed([row('Why exactly?',25)],7)
        self.assertEqual(turns.flush(7.5)[0]['trigger'],'followup')


class ContinuousDialogueTests(unittest.IsolatedAsyncioTestCase):
    async def test_transcription_continues_during_model_and_speech_and_resumes_after_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);auth=fixture(root);auth['trigger_aliases']=['assistant']
            auth_file=root/'auth.json';auth_file.write_text(json.dumps(auth))
            folder=root/'run';folder.mkdir()
            stop=asyncio.Event();model_started=asyncio.Event();model_release=asyncio.Event()
            speech_started=asyncio.Event();speech_release=asyncio.Event()
            segments=[];received=[];answers=[];calls=[];spoken=[]
            class Client:
                client=None
                async def read_resource(inner, uri):
                    return [SimpleNamespace(text=json.dumps({'segments':segments}))]
                async def call_tool(inner,name,arguments):
                    spoken.append(arguments['text'])
                    if len(spoken)==2:
                        speech_started.set();await speech_release.wait()
                        return SimpleNamespace(data='Interrupted by detected speech. Spoken until now: "Weekdays..."')
                    if len(spoken)==4:stop.set()
                    return SimpleNamespace(data='Finished speaking.')
            client=Client();client.client=client
            async def grounded(question,root,auth,facts,history):
                calls.append((question,history))
                if len(calls)==1:model_started.set();await model_release.wait()
                return {'answer':'Weekdays only.' if len(calls)==1 else 'No weekend staff.',
                        'fact_ids':[],'citations':[],'confirmation_reason':None}
            def append(path,value):
                with path.open('a') as f:f.write(json.dumps(value)+'\n')
            async def seen(count):
                for _ in range(150):
                    if len(received)>=count:return
                    await asyncio.sleep(0.01)
                self.fail('Receiver stalled while another stage was busy')
            with patch.dict(os.environ,{'JOINLY_LLM_PROVIDER':'codex','JOINLY_TURN_SETTLE_SECONDS':'0.01','JOINLY_TRANSCRIPT_POLL_SECONDS':'0.05'}):
                live=LiveDialogue(client,root,auth_file,auth,hashlib.sha256(auth_file.read_bytes()).hexdigest(),folder,stop,
                                  received,answers,append,lambda *a:None,None,grounded)
                run=asyncio.create_task(live.run())
                try:
                    segments.append(row('Assistant, what is supported?'))
                    await asyncio.wait_for(model_started.wait(),2)
                    segments.append(row('Why?',5,id='T2'))
                    await seen(2)
                    model_release.set()
                    await asyncio.wait_for(speech_started.wait(),2)
                    segments.append(row('Can you explain more?',10,id='T3'))
                    await seen(3)
                    await asyncio.sleep(0.1)
                    speech_release.set()
                    await asyncio.wait_for(run,3)
                finally:
                    stop.set();run.cancel();await asyncio.gather(run,return_exceptions=True)
            self.assertEqual([c[0] for c in calls],['Assistant, what is supported?','Why?','Can you explain more?'])
            self.assertIn('Playback interrupted',calls[1][1][1]['content'])
            self.assertNotIn('Weekdays only.',calls[1][1][1]['content'])
            self.assertEqual(live.metrics['followups'],2)
            self.assertEqual(answers[0]['playback_status'],'interrupted')
            self.assertEqual(len(received),3)

    async def test_real_mcp_result_preserves_interruption_status(self):
        from fastmcp import FastMCP,Client
        server=FastMCP('synthetic speech result')
        @server.tool
        async def speak_text(text:str)->str:
            return 'Interrupted by detected speech. Spoken until now: "Synthetic prefix..."'
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);auth=fixture(root)
            async with Client(server) as mcp:
                facade=SimpleNamespace(client=mcp)
                live=LiveDialogue(facade,root,root/'auth.json',auth,'',root,asyncio.Event(),[],[],None,None,None,None)
                status,prefix=await live.speak('Synthetic text')
                self.assertEqual((status,prefix),('interrupted','Synthetic prefix'))


class CancellationTests(unittest.TestCase):
    def test_cancelled_codex_request_terminates_owned_process_promptly(self):
        with tempfile.TemporaryDirectory() as directory:
            auth=fixture(Path(directory));cancel=threading.Event();processes=[]
            original=subprocess.Popen
            def create(*args,**kwargs):
                p=original(*args,**kwargs);processes.append(p);return p
            timer=threading.Timer(0.2,cancel.set);timer.start()
            started=time.monotonic()
            try:
                with patch.dict(os.environ,{'JOINLY_LLM_PROVIDER':'codex'}), \
                     patch('llm_backend.codex_command',return_value=[sys.executable,'-c','import time; time.sleep(30)']), \
                     patch('llm_backend.subprocess.Popen',side_effect=create):
                    with self.assertRaisesRegex(RuntimeError,'取消'):
                        generate_json([{'role':'system','content':'Synthetic cancellation check'}],auth,['S-SYNTHETIC-LIBRARY'],cancel)
            finally:timer.cancel()
            self.assertLess(time.monotonic()-started,2)
            self.assertTrue(processes and all(p.poll() is not None for p in processes))


if __name__=='__main__':unittest.main()
