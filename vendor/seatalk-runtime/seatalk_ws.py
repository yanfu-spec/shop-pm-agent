#!/usr/bin/env python3
"""SeaTalk 官方 SDK 的连接与接收验证入口。凭据只保留在进程内存中。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent
SDK = ROOT / "vendor/seatalk-oapi/seatalk-oapi-sdk-py"
sys.path.insert(0, str(SDK))

from seatalk_oapi_sdk import Client, EventDispatcher, KickError, RegisterError

CONNECTOR = shutil.which("connector") or Path.home() / ".local" / "bin" / "connector"
OFFICIAL_URL = "wss://ws-openapi.haiserve.com/ws/bot"


class SetupError(Exception):
    """Only messages authored here may be displayed to the user."""


def api(operation, company_id, portal_app_id, *, data=None):
    command = [str(CONNECTOR), "--timeout", "30s", "api", "call", "seatalk-open", operation]
    if data is None:
        command += ["--query", f"company_id={company_id}", "--query", f"app_id={portal_app_id}"]
    else:
        command += ["--data", json.dumps(data, separators=(",", ":")), "--confirm"]
    command += ["--json"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=40)
    try:
        envelope = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise SetupError("无法读取连接服务的响应；原始响应未输出。") from None
    if result.returncode or not envelope.get("success"):
        code = envelope.get("error", {}).get("code")
        if code == "CONNECTOR_RELAY_NOT_PAIRED":
            raise SetupError("尚未连接用于访问 SeaTalk 后台的电脑。")
        raise SetupError("SeaTalk 后台暂不可访问，请完成连接服务中的登录或授权。")
    body = envelope.get("response", {}).get("body")
    if not isinstance(body, dict) or body.get("code") != 0:
        raise SetupError("SeaTalk 未确认操作成功；原始响应未输出。")
    return body


def credentials_from_profile(profile, portal_app_id):
    if profile.get("app_info", {}).get("app_id") != portal_app_id:
        raise SetupError("应用编号与目标 Bot 不符，已停止。")
    credentials = profile.get("credentials", {})
    public_id = credentials.get("display_id")
    secret = credentials.get("secret")
    if not isinstance(public_id, str) or not public_id or not isinstance(secret, str) or not secret:
        raise SetupError("应用凭据不完整，无法建立连接。")
    return public_id, secret


def credentials_from_stdin(stream):
    try:
        line = stream.readline(8193)
        if len(line) > 8192:
            raise ValueError()
        data = json.loads(line)
        public_id, secret = data.get("app_id"), data.get("app_secret")
        if not isinstance(public_id, str) or not public_id or not isinstance(secret, str) or not secret:
            raise ValueError()
        if any(character in public_id + secret for character in "\r\n\0"):
            raise ValueError()
        return public_id, secret
    except (ValueError, TypeError, AttributeError):
        raise SetupError("本机配置页传入的应用信息不完整。") from None


class Status:
    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.RLock()
        self.data = {"pid": os.getpid(), "mode": "connection_check", "event_count": 0}
        self.test_reply = None
        self.agent = None

    def update(self, **changes):
        with self.lock:
            self.data.update(changes)
            self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
            temporary = self.directory / "status.tmp"
            temporary.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")
            temporary.replace(self.directory / "status.json")

    def event(self, event):
        # Acknowledge receipt without writing message contents or SDK envelopes.
        kind = event.data.get("event_type", "unknown") if isinstance(event.data, dict) else "unknown"
        known = {
            "user_enter_chatroom_with_bot", "message_from_bot_subscriber",
            "new_mentioned_message_received_from_group_chat", "new_message_received_from_group_chat",
            "interactive_message_click", "new_message_received_from_thread", "bot_added_to_group_chat",
            "bot_removed_from_group_chat", "group_chat_converted_to_external_group",
        }
        with self.lock:
            self.update(event_count=self.data["event_count"] + 1,
                        last_event_type=kind if kind in known else "unknown",
                        last_event_at=datetime.now(timezone.utc).isoformat())
        print("已收到一条 SeaTalk 事件。", flush=True)
        if self.agent is not None:
            self.agent.event(event)
        elif self.test_reply is not None:
            try:
                self.test_reply.handle(event)
            except Exception as error:
                self.update(test_reply_error=type(error).__name__)
                print("已收到测试消息，但回复未确认成功。", flush=True)


def dispatcher_for(status):
    def invalid_frame(_payload, _error):
        raise ValueError("invalid event frame")
    return EventDispatcher().on_envelope(None).on_invalid_frame(invalid_frame).on_event(status.event)
