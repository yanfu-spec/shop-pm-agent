"""Run the installed Shop Agent minutes model inside a private local process."""

from contextlib import closing, contextmanager
import fcntl
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = ROOT / '.runtime/shop-agent-semantic/qwen3.5-9b.gguf'
MODEL_SIZE = 5_629_109_120
SERVER_PATH = ROOT / '.tools/ollama/llama-server'
MODEL_ALIAS = 'shop-agent-minutes'
START_TIMEOUT = 35
REQUEST_TIMEOUT = 150
RESPONSE_LIMIT = 256 * 1024
MAX_OUTPUT_TOKENS = 4096


class LocalMinutesModelError(RuntimeError):
    """The local model failed to return a complete structured result."""


def model_installed():
    try:
        return SERVER_PATH.is_file() and MODEL_PATH.is_file() and MODEL_PATH.stat().st_size == MODEL_SIZE
    except OSError:
        return False


class SocketHTTPConnection(HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def server_command(socket_path, *, accelerated):
    # The workspace Python may itself be running under Rosetta on Apple Silicon.
    arm64 = ['/usr/bin/arch', '-arm64']
    native = subprocess.run([*arm64, '/usr/bin/true'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=3, check=False).returncode == 0
    device = ['--n-gpu-layers', 'all'] if accelerated else ['--device', 'none', '--n-gpu-layers', '0',
                                                        '--no-kv-offload']
    return [*(arm64 if native else []), str(SERVER_PATH), '--model', str(MODEL_PATH),
            '--alias', MODEL_ALIAS, '--host', socket_path, '--offline',
            '--ctx-size', '16384', '--parallel', '1', *device,
            '--reasoning', 'off', '--no-context-shift', '--no-webui', '--no-slots',
            '--no-cache-prompt', '--no-cache-idle-slots', '--log-disable']


def wait_until_ready(process, socket_path):
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise LocalMinutesModelError('本机纪要模型未能启动')
        try:
            with closing(SocketHTTPConnection(socket_path, timeout=0.75)) as client:
                client.request('GET', '/health')
                if client.getresponse().status == 200:
                    return
        except (OSError, HTTPException):
            pass
        time.sleep(0.2)
    raise LocalMinutesModelError('等待本机纪要模型加载超时')


def complete_json(socket_path, messages, schema, tokens):
    if type(tokens) is not int or not 1 <= tokens <= MAX_OUTPUT_TOKENS:
        raise ValueError('无效的纪要生成长度')
    body = json.dumps({
        'model': MODEL_ALIAS,
        'messages': messages,
        'temperature': 0.1,
        'stream': False,
        'max_tokens': tokens,
        'chat_template_kwargs': {'enable_thinking': False},
        'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'meeting_notes', 'strict': True, 'schema': schema,
        }},
    }, ensure_ascii=False).encode('utf-8')
    try:
        with closing(SocketHTTPConnection(socket_path, timeout=REQUEST_TIMEOUT)) as client:
            client.request('POST', '/v1/chat/completions', body=body,
                           headers={'Content-Type': 'application/json'})
            response = client.getresponse()
            if response.status != 200:
                raise LocalMinutesModelError('本机纪要模型拒绝了本次生成请求')
            raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise LocalMinutesModelError('本机纪要模型返回的数据超过上限')
        choice = json.loads(raw)['choices'][0]
        if choice.get('finish_reason') != 'stop':
            raise LocalMinutesModelError('本机纪要模型未完成结构化输出')
        result = json.loads(choice['message']['content'])
        if not isinstance(result, dict):
            raise LocalMinutesModelError('本机纪要模型返回了无效结构')
        return result
    except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise LocalMinutesModelError('未能取得本机纪要模型的结构化输出') from None


def stop_model(process):
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
    except ProcessLookupError:
        process.wait()


def start_model(directory):
    for accelerated in (True, False):
        socket_path = str(Path(directory) / ('metal.sock' if accelerated else 'cpu.sock'))
        try:
            process = subprocess.Popen(server_command(socket_path, accelerated=accelerated), cwd=directory,
                                       env={'PATH': '/usr/bin:/bin'}, start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            raise LocalMinutesModelError('本机纪要模型进程未能启动') from None
        ready = False
        try:
            wait_until_ready(process, socket_path)
            ready = True
            return process, socket_path
        except LocalMinutesModelError:
            if not accelerated:
                raise
        finally:
            if not ready:
                stop_model(process)


@contextmanager
def local_model():
    """Yield a schema-constrained text function over a private UNIX socket."""
    if not model_installed():
        raise LocalMinutesModelError('本机纪要模型尚未安装完成')
    lock_path = MODEL_PATH.parent / '.inference.lock'
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LocalMinutesModelError('本机纪要模型正在整理另一场会议') from None
        # Use a short path to stay below macOS's UNIX socket address limit.
        with TemporaryDirectory(prefix='shop-minutes-', dir='/tmp') as directory:
            process, socket_path = start_model(directory)
            try:
                def complete(messages, schema, *, tokens):
                    return complete_json(socket_path, messages, schema, tokens)

                yield complete
            finally:
                stop_model(process)
