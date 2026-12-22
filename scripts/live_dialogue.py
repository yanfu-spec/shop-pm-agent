"""Keep receiving transcripts while a separate worker answers and speaks."""
import asyncio
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time

from llm_backend import provider
from policy import directed_question, eligible_facts, exact_answers, is_listen_only, normalize_text, validate_auth


def is_question(text):
    classified = re.sub(r"\b(?:can't|cannot|couldn't|wouldn't)\b",'',normalize_text(text),flags=re.I)
    return bool(re.search(
        r'[?？]|\b(who|what|when|where|why|how|can|could|would|explain|describe|tell|give|show|elaborate|continue|summarize)\b'
        r'|^\s*(?:and|but|also)\s+(?:phase\s+(?:one|two|three|\d+)|the\s+(?:scope|timeline|date|next\s+phase))\s*[.。!]*$|more details|go on|anything else'
        r'|\bwatch\s+(?:is\s+)?included\b'
        r'|什么|怎么|如何|为什么|为何|是否|吗|呢|哪些|解释|介绍|展开|继续|举例|再说|补充|对比'
        r'|^\s*那\s*(?:第?[一二三]期(?:的(?:范围|排期|时间|资源|预算))?|范围|排期|时间|资源|预算|原因)\s*[。.!]*$'
        r'|^\s*(?:还有什么|另外什么|能否|能不能|请(?:问|解释|介绍|说|展开|总结|列|给|继续)|帮我)',
        classified, re.I))


class TurnBuffer:
    """Join STT fragments, then allow brief follow-ups from the same speaker."""
    def __init__(self, aliases, settle=0.35, followup_seconds=45):
        self.aliases, self.settle, self.followup_seconds = aliases, settle, followup_seconds
        self.pending = []
        self.updated_at = 0
        self.speaker = None
        self.active = False
        self.until = 0
        self.epoch = 0

    def feed(self, rows, now):
        turns = []
        for row in sorted(rows, key=lambda r: (r['start'], r['end'])):
            if row.get('role') != 'participant':
                continue
            if self.pending:
                previous = self.pending[-1]
                if row.get('speaker') != previous.get('speaker') or row['start'] - previous['end'] > 1.0:
                    turns += self.flush(now, force=True)
            if self.active and row.get('speaker') != self.speaker:
                self.active = False
                self.epoch += 1
            self.pending.append(row)
            self.updated_at = now
        return turns

    def flush(self, now, force=False):
        if not self.pending or (not force and now - self.updated_at < self.settle):
            return []
        rows, self.pending = self.pending, []
        text = ' '.join(r['text'] for r in rows).strip()
        speaker = rows[-1].get('speaker')
        addressed = any(
            bool(re.search(r'(?<![a-z])' + re.escape(a) + r'(?![a-z])', text, re.I))
            if a.isascii() else a in text for a in self.aliases)
        direct = directed_question(text, self.aliases) and is_question(text)
        # Names are needed to start a conversation, not on every subsequent question.
        direct = direct or (is_question(text) and addressed)
        # ASR may omit a question mark or misrecognize a question word. An explicit
        # AI wake phrase at the start still addresses the assistant.
        for alias in self.aliases:
            if 'assistant' in alias.lower() or alias=='助手':
                prefix=r'^(?:(?:hello|hi|hey)[,\s]+)?'+re.escape(alias)+(r'(?![a-z])' if alias.isascii() else '')
                direct=direct or bool(re.search(prefix,text.strip(),re.I))
        followup = self.active and now <= self.until and speaker == self.speaker and is_question(text)
        control = normalize_text(text)
        for alias in self.aliases:
            control = re.sub(r'(?<![a-z])'+re.escape(alias)+r'(?![a-z])','',control,flags=re.I) if alias.isascii() else control.replace(alias,'')
        control = control.strip(' ,，.。!！?？:：')
        stop = bool(re.match(r'^(?:please\s+)?(?:stop(?: speaking| talking| answering)?|wait(?: a moment)?|hold on)(?:\s+please)?[.!?\s]*$|^(?:停一下|先等等|别说了|停止回答)[。！!\s]*$',control,re.I))
        if stop and (self.active or addressed):
            # Pause the current answer, keeping the conversation available for a follow-up.
            self.active,self.speaker = True,speaker
            self.until = now+self.followup_seconds
            self.epoch += 1
            return [{'kind':'interrupt', 'question':text, 'transcript_ids':[r['id'] for r in rows]}]
        if addressed and re.fullmatch(r'(?:hi|hello|hey|你好|哈喽|喂)?[\s.,!?，。！？]*',control,re.I):
            # A wake word can arrive several seconds before its question in STT.
            if not self.active or speaker!=self.speaker:self.epoch+=1
            self.active,self.speaker=True,speaker
            self.until=now+min(8,self.followup_seconds)
            return []
        if not (direct or followup):
            return []
        if not self.active or speaker != self.speaker:
            self.epoch += 1
        self.active, self.speaker = True, speaker
        self.until = now + self.followup_seconds
        return [{'kind':'question', 'question':text, 'speaker':speaker, 'epoch':self.epoch,
                 'transcript_ids':[r['id'] for r in rows], 'received_at':self.updated_at,
                 'ready_at':now, 'trigger':'direct' if direct else 'followup'}]

    def replied(self, turn, now):
        if self.active and turn.get('epoch') == self.epoch:
            self.until = now + self.followup_seconds


class LiveDialogue:
    def __init__(self, client, root, auth_path, auth, auth_hash, folder, stop,
                 rows, answers, append_json, notes, legacy_answer, grounded_answer):
        self.client, self.root, self.auth_path, self.auth = client, root, auth_path, auth
        self.auth_hash, self.folder, self.stop = auth_hash, folder, stop
        self.rows, self.answers = rows, answers
        self.append_json, self.notes = append_json, notes
        self.legacy_answer, self.grounded_answer = legacy_answer, grounded_answer
        self.listen_only = is_listen_only(auth)
        self.turns = None if self.listen_only else TurnBuffer(auth['trigger_aliases'],
            settle=float(os.getenv('JOINLY_TURN_SETTLE_SECONDS','0.35')),
            followup_seconds=float(os.getenv('JOINLY_FOLLOWUP_SECONDS','45')))
        self.poll = max(0.05, float(os.getenv('JOINLY_TRANSCRIPT_POLL_SECONDS','0.2')))
        self.pending = deque()
        self.ready = asyncio.Event()
        self.history = []
        self.seen = set()
        self.operator_seen = set()
        self.answer_task = None
        self.speech_task = None
        self.cancel_epoch = 0
        self.last_notes = 0
        self.host_ended_at = None
        self.metrics = {'transcript_reads':0, 'participant_segments':0, 'turns':0,
                        'followups':0, 'max_pending_turns':0, 'interruptions':0,
                        'transcript_read_errors':0,'playback_interruptions':0}

    def event(self, kind, **fields):
        self.append_json(self.folder/'performance.jsonl',
            {'event':kind,'monotonic':round(time.monotonic(),4),**fields})

    def authorized(self):
        raw = self.auth_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.auth_hash:
            raise ValueError('本场授权已变化，停止处理')
        return validate_auth(json.loads(raw), profile=self.auth.get('profile', 'yan'))

    async def pause(self, seconds):
        try:await asyncio.wait_for(self.stop.wait(), seconds)
        except asyncio.TimeoutError:pass

    def enqueue(self, turn):
        if turn['kind'] == 'interrupt':
            self.cancel_epoch += 1
            self.pending.clear()
            self.metrics['interruptions'] += 1
            for task in [self.answer_task, self.speech_task]:
                if task and not task.done():task.cancel()
            self.event('user_interrupted', transcript_ids=turn['transcript_ids'])
            return
        turn['cancel_epoch'] = self.cancel_epoch
        # Preserve burst questions without letting a slow model stall transcription.
        if len(self.pending) >= 8 and turn['kind'] == 'question' and self.pending[-1]['kind'] == 'question' and self.pending[-1].get('speaker') == turn.get('speaker'):
            self.pending[-1]['question'] += '\n' + turn['question']
            self.pending[-1]['transcript_ids'] += turn['transcript_ids']
            self.event('questions_combined', transcript_ids=turn['transcript_ids'])
        else:
            if len(self.pending)>=8:
                self.append_json(self.folder/'deferred-questions.jsonl',{**turn,'reason':'回答队列已满；原始问题已保留，尚未回答'})
                self.event('question_deferred',transcript_ids=turn['transcript_ids'])
                return
            self.pending.append(turn)
        self.metrics['max_pending_turns'] = max(self.metrics['max_pending_turns'],len(self.pending))
        self.ready.set()

    async def receive(self):
        failures = 0
        while not self.stop.is_set():
            self.authorized()
            try:
                data = await asyncio.wait_for(self.client.client.read_resource('transcript://live/segments'), 4)
                segments = json.loads(data[0].text)['segments']
                failures = 0
            except (json.JSONDecodeError,KeyError,TypeError):
                raise
            except Exception as error:
                failures += 1
                self.metrics['transcript_read_errors'] += 1
                self.event('transcript_read_retry', attempt=failures,error=type(error).__name__)
                if failures >= 3:raise RuntimeError('连续三次无法读取转录，停止本场并保留记录')
                await self.pause(0.2)
                continue
            self.metrics['transcript_reads'] += 1
            new = []
            for segment in segments:
                key = json.dumps(segment,sort_keys=True,ensure_ascii=False)
                if key in self.seen:continue
                self.seen.add(key)
                row = {'id':'T%05d'%(len(self.rows)+1),**segment}
                self.rows.append(row)
                self.append_json(self.folder/'transcript.jsonl',row)
                if row.get('role')=='participant':
                    self.metrics['participant_segments'] += 1
                    new.append(row)
            if self.listen_only:
                await self.pause(self.poll)
                continue
            now = time.monotonic()
            for turn in self.turns.feed(new,now) + self.turns.flush(now):self.enqueue(turn)
            inbox = self.folder/'operator-inbox.jsonl'
            if inbox.exists():
                for line in inbox.read_text().splitlines():
                    try:
                        request=json.loads(line);key=request['request_id']
                        if key in self.operator_seen:continue
                        self.operator_seen.add(key)
                        if request.get('kind')=='approved_fact':
                            self.enqueue({'kind':'operator','request':request,'ready_at':now,'transcript_ids':[request.get('reference','operator request')]})
                    except (ValueError,KeyError,TypeError):continue
            if now-self.last_notes>=2:
                self.notes(self.folder,self.rows,self.answers,self.auth,'会议进行中')
                self.last_notes=now
            await self.pause(self.poll)

    async def speak(self, text):
        # The upstream convenience method discards the server's interruption result.
        result = await self.client.client.call_tool('speak_text',arguments={'text':text})
        if getattr(result,'is_error',False) or getattr(result,'isError',False):
            raise RuntimeError('语音播放未成功')
        parts = [getattr(c,'text','') for c in getattr(result,'content',[])]
        message = getattr(result,'data',None)
        if not isinstance(message,str):message=' '.join(parts)
        if message.startswith('Interrupted by detected speech.'):
            match=re.search(r'Spoken until now: "(.*)\.\.\."',message,re.S)
            return 'interrupted', match.group(1) if match else ''
        return 'finished', text

    async def respond(self):
        auth = self.authorized()
        opening = '我是 Yan 的 AI 会议助手，会按批准资料回答并记录要点。'
        if auth.get('profile') == 'shirley':
            opening = (f'大家好，我是 {auth["display_name"]}，一名 AI 会议助手。'
                       '我会根据本场批准资料回答问题，转录发言并整理会议纪要。')
        self.speech_task=asyncio.create_task(self.speak(opening))
        try:
            playback_status, _ = await self.speech_task
            self.event('opening_playback_ended', playback_status=playback_status)
        except asyncio.CancelledError:
            if self.stop.is_set():raise
        except Exception as error:self.event('opening_playback_failed',error=type(error).__name__)
        while not self.stop.is_set():
            if not self.pending:
                self.ready.clear()
                await self.ready.wait()
                continue
            turn=self.pending.popleft()
            if turn['cancel_epoch']!=self.cancel_epoch:continue
            current=self.authorized()
            facts=eligible_facts(self.root,current)
            start=time.monotonic()
            self.event('answer_started',transcript_ids=turn['transcript_ids'],queue_seconds=round(start-turn['ready_at'],3))
            if turn['kind']=='operator':
                request=turn['request']
                try:reply=exact_answers(request['fact_ids'],facts,request.get('language')=='zh')
                except (ValueError,KeyError,TypeError):continue
                decision={'answer':reply,'fact_ids':request['fact_ids'],'confirmation_reason':None,
                          'answer_basis':'operator_selected_approved_fact','operator_request_id':request['request_id']}
                question='Operator selected an approved answer for a recorded participant request'
            else:
                question=turn['question']
                self.metrics['turns']+=1
                self.metrics['followups']+=turn['trigger']=='followup'
                if len(question)>1800:
                    async def clarify():
                        return {'answer':'收到多个追问，请分开提问。所有原始问题已记录。',
                                'fact_ids':[],'confirmation_reason':'合并问题过长，需要拆分提问','response_status':'backend_error'}
                    self.answer_task=asyncio.create_task(clarify())
                elif provider()=='codex':
                    self.answer_task=asyncio.create_task(self.grounded_answer(question,self.root,current,facts,list(self.history)))
                else:
                    async def legacy():
                        reply,ids,reason=await self.legacy_answer(question,facts)
                        return {'answer':reply,'fact_ids':ids,'confirmation_reason':reason}
                    self.answer_task=asyncio.create_task(legacy())
                try:decision=await self.answer_task
                except asyncio.CancelledError:
                    if self.stop.is_set():raise
                    self.history=(self.history+[{'role':'user','content':question},
                                  {'role':'assistant','content':'[Answer cancelled before completion.]'}])[-6:]
                    self.event('answer_cancelled',transcript_ids=turn['transcript_ids'])
                    continue
            inference_end=time.monotonic()
            if self.stop.is_set() or turn['cancel_epoch']!=self.cancel_epoch:continue
            self.authorized()
            eligible_facts(self.root,current)
            record={'at':datetime.now(timezone.utc).isoformat(),
                    'transcript_ids':turn['transcript_ids'],'question':question,**decision,
                    'trigger':turn.get('trigger','operator'),'inference_seconds':round(inference_end-start,3),
                    'queue_seconds':round(start-turn['ready_at'],3),'playback_status':'pending'}
            self.answers.append(record)
            self.event('speech_requested',transcript_ids=turn['transcript_ids'],
                       turn_to_speech_request_seconds=round(inference_end-turn['ready_at'],3))
            self.speech_task=asyncio.create_task(self.speak(record['answer']))
            try:record['playback_status'],record['spoken_text']=await self.speech_task
            except asyncio.CancelledError:
                record['playback_status']='cancelled'
                if self.stop.is_set():raise
            except Exception as error:
                record['playback_status']='failed'
                record['playback_error']=type(error).__name__
            finally:
                record['playback_seconds']=round(time.monotonic()-inference_end,3)
                if record['playback_status']=='interrupted':record['spoken_text_is_estimate']=True
                self.append_json(self.folder/'answers.jsonl',record)
            if record['playback_status']=='interrupted':self.metrics['playback_interruptions']+=1
            if turn['kind']=='question':
                spoken=record.get('spoken_text','')
                # An interrupted planned answer is not assumed to have been heard.
                if record['playback_status']=='interrupted':
                    spoken='[Playback interrupted before completion.]'
                elif record['playback_status']!='finished':
                    spoken='[Playback did not complete.]'
                self.history=(self.history+[{'role':'user','content':question}]+
                              ([{'role':'assistant','content':spoken}] if spoken else []))[-6:]
                self.turns.replied(turn,time.monotonic())
            self.event('speech_ended',transcript_ids=turn['transcript_ids'],playback_status=record['playback_status'])
            self.notes(self.folder,self.rows,self.answers,self.auth,'会议进行中')

    async def watch_stop(self):
        while not self.stop.is_set():
            if (self.folder/'STOP').exists():self.stop.set();return
            self.authorized()
            await self.pause(0.2)

    async def watch_zoom_host_end(self):
        while not self.stop.is_set():
            self.authorized()
            try:
                result = await asyncio.wait_for(self.client.client.call_tool('zoom_host_ended'), 2)
            except Exception:
                # A disconnected browser, timeout or missing probe provides no end signal.
                await self.pause(1)
                continue
            evidence = result.structured_content
            if (not self.stop.is_set() and not (self.folder / 'STOP').exists()
                    and not result.is_error and isinstance(evidence, dict) and evidence.get('ended') is True):
                self.authorized()
                self.host_ended_at = datetime.now(timezone.utc).isoformat()
                self.stop.set()
                return
            await self.pause(1)

    async def run(self):
        tasks = [asyncio.create_task(self.receive()), asyncio.create_task(self.watch_stop())]
        if not self.listen_only:
            tasks.append(asyncio.create_task(self.respond()))
        if self.listen_only and self.auth.get('platform') == 'zoom' and self.client.joined:
            tasks.append(asyncio.create_task(self.watch_zoom_host_end()))
        try:
            done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if not task.cancelled() and task.exception():raise task.exception()
        finally:
            self.stop.set()
            for task in tasks:
                if not task.done():task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            self.metrics['pending_turns_at_stop']=len(self.pending)
            for turn in self.pending:
                self.append_json(self.folder/'deferred-questions.jsonl',{**turn,'reason':'会议停止时仍在排队，尚未回答'})
            (self.folder/'performance-summary.json').write_text(json.dumps(self.metrics,ensure_ascii=False,indent=2)+'\n')
