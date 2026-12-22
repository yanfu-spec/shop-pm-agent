#!/usr/bin/env python3
"""Manage only the Ollama and meeting-client processes launched by this project."""
import argparse
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import time
import urllib.request
from dotenv import load_dotenv
from llm_backend import provider

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime'


def healthy(port, path):
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/%s' % (port, path), timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def stop_owned(pid, marker, wait_seconds=10):
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True)
    if result.returncode != 0:
        return
    if marker not in result.stdout:
        raise RuntimeError('PID 不属于本项目，未停止：%s' % pid)
    os.kill(pid, signal.SIGTERM)
    for _ in range(int(wait_seconds * 4)):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.25)
    # Do not kill unrelated services; a container shutdown is the meeting fallback.
    print('进程仍在收尾；将继续停止会议容器。', flush=True)


def main():
    load_dotenv(ROOT / 'config/client.env')
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start-ollama', 'stop-ollama', 'stop-meeting', 'status', 'wait-ready'])
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    pid_file = RUNTIME / 'ollama-process.json'
    if args.action == 'start-ollama':
        if healthy(11434, 'api/version'):
            print('Ollama 已在本机运行。')
            return
        (RUNTIME / 'logs').mkdir(exist_ok=True)
        with (RUNTIME / 'logs/ollama.log').open('ab') as log:
            proc = subprocess.Popen([str(ROOT / '.tools/bin/ollama'), 'serve'], cwd=ROOT,
                                    stdout=log, stderr=log, start_new_session=True)
        pid_file.write_text(json.dumps({'pid': proc.pid, 'root': str(ROOT)}))
        for _ in range(30):
            if healthy(11434, 'api/version'):
                print('本地 Ollama 已启动。')
                return
            if proc.poll() is not None:
                raise RuntimeError('Ollama 启动失败，见 .runtime/logs/ollama.log')
            time.sleep(1)
        raise RuntimeError('Ollama 启动超时')
    elif args.action == 'stop-ollama':
        if pid_file.exists():
            record = json.loads(pid_file.read_text())
            if record['root'] != str(ROOT):
                raise RuntimeError('运行记录不属于本项目')
            stop_owned(record['pid'], str(ROOT / '.tools/bin/ollama'))
            pid_file.unlink()
            print('本项目启动的 Ollama 已停止。')
    elif args.action == 'stop-meeting':
        active = RUNTIME / 'active-meeting.json'
        if active.exists():
            record = json.loads(active.read_text())
            # A bounded Codex request can take 35s. Let it end and save the transcript.
            stop_owned(record['pid'], str(ROOT / 'scripts/meeting_agent.py'), wait_seconds=45)
    elif args.action == 'wait-ready':
        for _ in range(30):
            model_ready = healthy(11434, 'api/version') if provider() == 'ollama' else bool(shutil.which('codex') or os.getenv('JOINLY_CODEX_BIN'))
            if healthy(8000, 'health') and model_ready:
                print('joinly 本机服务已就绪；模型通道：' + provider() + '。Codex 模式不在此步骤发送模型请求。')
                return
            time.sleep(1)
        raise RuntimeError('本机服务未在预期时间内就绪，请检查运行日志')
    else:
        print(json.dumps({'joinly_healthy': healthy(8000, 'health'),
                          'ollama_healthy': healthy(11434, 'api/version'),
                          'llm_provider': provider(),
                          'meeting_client_record_exists': (RUNTIME / 'active-meeting.json').exists()},
                         ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
