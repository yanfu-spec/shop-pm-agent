"""Bounded text-only app-server requests; credentials stay owned by Codex.

Each answer gets one isolated child and one ephemeral thread. Explicit history
stays in the caller's last-three-turn message list, never in a retained session.
"""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import time
import tomllib

from llm_backend import SCHEMA, codex_command, codex_settings


def app_command(directory):
    existing = codex_command(directory)
    command = [existing[0], 'app-server', '--listen', 'stdio://']
    for index, value in enumerate(existing[:-1]):
        if value in {'--config', '--disable', '--enable'}:
            command += [value, existing[index + 1]]
    config_path = Path(os.getenv('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
    config = tomllib.loads(config_path.read_text()) if config_path.exists() else {}
    command += ['--config', 'mcp_servers={}']
    # Even disabled internal transports must parse. Child-only stdio definitions
    # keep desktop-specific MCP configuration out of this model process.
    for name in config.get('mcp_servers', {}):
        command += ['--config', 'mcp_servers.' + json.dumps(name) +
                    '={command="/usr/bin/false",enabled=false}']
    return command


class Request:
    def __init__(self, directory, timeout, cancel_event):
        self.directory = directory
        self.deadline = time.monotonic() + timeout
        self.cancel_event = cancel_event
        self.serial = 0
        self.buffer = b''
        self.stderr = (directory / 'app-server.log').open('wb')
        try:
            self.process = subprocess.Popen(app_command(directory), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=self.stderr, bufsize=0,
                cwd=directory, start_new_session=True)
        except BaseException:
            self.stderr.close()
            raise

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise RuntimeError('模型请求已取消')
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Codex 模型请求超时')
        return remaining

    def send(self, value):
        self.check()
        self.process.stdin.write((json.dumps(value, ensure_ascii=False) + '\n').encode())
        self.process.stdin.flush()

    def read(self):
        while b'\n' not in self.buffer:
            remaining = self.check()
            ready, _, _ = select.select([self.process.stdout], [], [], min(0.05, remaining))
            if not ready:
                continue
            data = os.read(self.process.stdout.fileno(), 65536)
            if not data:
                raise RuntimeError('Codex 模型子进程提前退出')
            self.buffer += data
            if len(self.buffer) > 4 * 1024 * 1024:
                raise ValueError('Codex 返回数据超出本场文字回答上限')
        self.check()
        line, self.buffer = self.buffer.split(b'\n', 1)
        message = json.loads(line)
        if 'id' in message and 'method' in message:
            raise ValueError('模型子进程请求了未授权操作，拒绝继续')
        if message.get('method') == 'error':
            raise RuntimeError('Codex 模型事件报告失败')
        item = message.get('params', {}).get('item', {})
        if item and item.get('type') not in {'userMessage', 'agentMessage', 'reasoning', 'plan'}:
            raise ValueError('文本问答出现意外工具活动，拒绝播报')
        return message

    def call(self, method, params):
        self.serial += 1
        expected = self.serial
        self.send({'id': expected, 'method': method, 'params': params})
        while True:
            message = self.read()
            if message.get('id') == expected:
                if 'error' in message:
                    raise RuntimeError('Codex 本地模型接口未完成请求')
                return message['result']

    def answer(self, messages):
        selected, model, _ = codex_settings()
        self.call('initialize', {'clientInfo': {'name': 'meeting_assistant',
            'title': 'AI Meeting Assistant', 'version': '0.2'},
            'capabilities': {'experimentalApi': True}})
        self.send({'method': 'initialized', 'params': {}})
        thread = self.call('thread/start', {'model': model, 'modelProvider': selected,
            'allowProviderModelFallback': False, 'cwd': str(self.directory), 'ephemeral': True,
            'approvalPolicy': 'never', 'sandbox': 'read-only', 'environments': [],
            'dynamicTools': [], 'baseInstructions': (self.directory / 'instructions.txt').read_text()})
        if thread['thread'].get('ephemeral') is not True:
            raise ValueError('Codex 没有创建临时问答，拒绝发送资料')
        thread_id = thread['thread']['id']
        prompt = json.dumps({'instructions': messages[0]['content'], 'conversation': messages[1:]}, ensure_ascii=False)
        turn = self.call('turn/start', {'threadId': thread_id,
            'input': [{'type': 'text', 'text': prompt}], 'outputSchema': SCHEMA,
            'approvalPolicy': 'never', 'effort': os.getenv('JOINLY_CODEX_REASONING_EFFORT', 'low'),
            'environments': [], 'sandboxPolicy': {'type': 'readOnly'}})
        turn_id = turn['turn']['id']
        final = None
        while True:
            message = self.read()
            params = message.get('params', {})
            if params.get('threadId') != thread_id:
                continue
            if message.get('method') == 'item/completed' and params.get('item', {}).get('type') == 'agentMessage':
                final = params['item'].get('text')
            if message.get('method') == 'turn/completed' and params.get('turn', {}).get('id') == turn_id:
                if params['turn']['status'] != 'completed' or not final:
                    raise ValueError('Codex 未完成结构化回答')
                result = json.loads(final)
                if (not isinstance(result, dict) or set(result) != {'action', 'answer', 'citations'}
                        or result['action'] not in {'answer', 'confirm'} or not isinstance(result['answer'], str)
                        or not isinstance(result['citations'], list)
                        or not all(isinstance(item, str) for item in result['citations'])):
                    raise ValueError('Codex 回答不符合本场结构')
                return result

    def close(self):
        try:
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.communicate()
        finally:
            for stream in (self.process.stdin, self.process.stdout):
                if stream is not None and not stream.closed:
                    stream.close()
            self.stderr.close()


def generate(messages, timeout, cancel_event=None):
    with tempfile.TemporaryDirectory(prefix='yan-codex-answer-rpc-') as temp:
        request = Request(Path(temp), timeout, cancel_event)
        try:
            return request.answer(messages)
        finally:
            request.close()
