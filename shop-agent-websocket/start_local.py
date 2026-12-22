#!/usr/bin/env python3
"""Start Shop Agent from a one-use form on this Mac."""

import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from urllib.parse import parse_qs

from receiver import PORTAL_APP_ID, PUBLIC_APP_ID, RUNTIME
from chat import GettingStartedReply, digest


RECEIVER = Path(__file__).with_name("receiver.py").resolve()


def read_status():
    return json.loads((RUNTIME / "status.json").read_text())


def replace_receiver(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        status = read_status()
        pid = status.get("pid")
        if status.get("portal_app_id") != PORTAL_APP_ID or type(pid) is not int or pid <= 1:
            raise ValueError("Existing process does not match Shop Agent")
        command = subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "command="],
                                          text=True, timeout=3).strip()
        if f" -B {RECEIVER} --credentials-stdin" not in command:
            raise ValueError("Existing process does not match the local receiver")
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(0.1)
    raise TimeoutError("Existing process did not release its lock")


def launch(secret, binding_code):
    # Validate the credential before touching the running receiver.
    GettingStartedReply(PUBLIC_APP_ID, secret, None)._access_token()
    command = [sys.executable, "-B", str(RECEIVER), "--credentials-stdin", "--chat"]
    if binding_code:
        command += ["--bind-hash", digest(binding_code)]
    with (RUNTIME / "receiver.lock").open("a+") as lock:
        replace_receiver(lock)
    with (RUNTIME / "receiver.log").open("ab") as log:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=log, stderr=log,
                                   start_new_session=True)
    with process.stdin as pipe:
        pipe.write((json.dumps({"app_id": PUBLIC_APP_ID, "app_secret": secret}) + "\n").encode())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and process.poll() is None:
        try:
            status = read_status()
        except FileNotFoundError:
            status = {}
        if status.get("pid") == process.pid and status.get("connection") == "connected":
            return
        time.sleep(0.1)
    raise TimeoutError("New receiver did not confirm its connection")


class SetupPage(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_):
        pass

    def respond(self, status, body):
        page = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<title>启动 Shop Agent 私聊</title><h1>启动 Shop Agent 私聊</h1>' + body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'; "
                         f"script-src 'nonce-{self.server.nonce}'")
        self.end_headers()
        self.wfile.write(page)

    def do_GET(self):
        if self.path != "/" or self.headers.get("Host") != self.server.expected_host:
            return self.respond(404, "<p>页面不可用。</p>")
        self.respond(200, '<p>此页面只在本机运行，密钥通过内存传递给 Shop Agent。</p>'
                     '<form method="post" action="/connect" autocomplete="off">'
                     f'<input type="hidden" name="nonce" value="{self.server.nonce}">'
                     '<label>App Secret <input name="app_secret" type="password" required '
                     'maxlength="256" autocomplete="off"></label> '
                     '<button type="submit">启动私聊</button></form>')

    def do_POST(self):
        if (self.path != "/connect" or self.headers.get("Host") != self.server.expected_host
                or self.headers.get("Origin") != self.server.origin):
            return self.respond(403, "<p>请求未通过本机来源验证。</p>")
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 8192:
                raise ValueError()
            fields = parse_qs(self.rfile.read(length).decode(), max_num_fields=2, strict_parsing=True)
            secret = fields["app_secret"][0]
            if (not secrets.compare_digest(fields["nonce"][0], self.server.nonce)
                    or not secret or len(secret) > 256 or any(c in secret for c in "\r\n\0")):
                raise ValueError()
        except (ValueError, KeyError, IndexError):
            return self.respond(400, "<p>没有读到有效的 Shop Agent 密钥。</p>")
        binding_code = None if (RUNTIME / "owner.sha256").exists() else secrets.token_urlsafe(24)
        try:
            launch(secret, binding_code)
        except Exception as error:
            print("启动未完成。", type(error).__name__, flush=True)
            return self.respond(502, "<p>未能启动 Shop Agent。请核对运行状态。</p>")
        self.server.submitted = True
        if not binding_code:
            return self.respond(200, "<p>Shop Agent 私聊服务已连接。</p>")
        self.respond(200, '<p>Shop Agent 已连接。请把一次性绑定消息发到它的一对一私聊。</p>'
                     '<button id="copy" type="button">复制绑定消息</button><p id="result"></p>'
                     f'<script nonce="{self.server.nonce}">'
                     'document.getElementById("copy").onclick = async () => {'
                     f'await navigator.clipboard.writeText("绑定 {binding_code}");'
                     'document.getElementById("result").textContent = "已复制绑定消息";};</script>')


def main():
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with HTTPServer(("127.0.0.1", 0), SetupPage) as server:
        server.expected_host = f"127.0.0.1:{server.server_port}"
        server.origin = f"http://{server.expected_host}"
        server.nonce = secrets.token_urlsafe(32)
        server.submitted = False
        server.timeout = 1
        print(server.origin + "/", flush=True)
        deadline = time.monotonic() + 480
        while not server.submitted and time.monotonic() < deadline:
            server.handle_request()


if __name__ == "__main__":
    main()
