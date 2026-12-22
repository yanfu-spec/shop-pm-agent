#!/usr/bin/env python3
"""Receive Shop Agent events using SeaTalk's SDK."""

from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import signal
import sys
import time
from datetime import datetime, timezone

BOT_PROJECT = Path(__file__).resolve().parents[1] / "vendor" / "seatalk-runtime"
COMPANY_ID = int(os.environ.get("SHOP_AGENT_SEATALK_COMPANY_ID", "0"))
PORTAL_APP_ID = int(os.environ.get("SHOP_AGENT_SEATALK_PORTAL_APP_ID", "0"))
PUBLIC_APP_ID = os.environ.get("SHOP_AGENT_SEATALK_APP_ID", "example-shop-agent")
RUNTIME = Path(__file__).resolve().parent / ".runtime"

# Reuse the installed SDK and helpers without writing bytecode into the other project.
sys.dont_write_bytecode = True
sys.path.insert(0, str(BOT_PROJECT))
from seatalk_ws import (
    OFFICIAL_URL,
    Client,
    KickError,
    RegisterError,
    SetupError,
    Status,
    api,
    credentials_from_profile,
    credentials_from_stdin,
    dispatcher_for,
)
from seatalk_oapi_sdk.client import WebSocketClosedError
from chat import HASH_PATTERN, OwnerChat
sys.path.remove(str(BOT_PROJECT))


def load_credentials(from_stdin):
    if from_stdin:
        public_id, secret = credentials_from_stdin(sys.stdin)
    else:
        profile = api("apps.get-profile", COMPANY_ID, PORTAL_APP_ID)
        public_id, secret = credentials_from_profile(profile, PORTAL_APP_ID)
    if public_id != PUBLIC_APP_ID:
        raise SetupError("App ID 与 Shop Agent 不匹配，已停止连接。")
    return public_id, secret


def receive(status, public_id, secret):
    delay = 2
    while True:
        client = Client(app_id=public_id, app_secret=secret, ws_url=OFFICIAL_URL,
                        dispatcher=dispatcher_for(status), logger=None)
        last_error = None
        try:
            client.connect()
            status.update(connection="connected",
                          connected_at=datetime.now(timezone.utc).isoformat(),
                          last_error=None)
            print("Shop Agent WebSocket 已连接。", flush=True)
            delay = 2
            client.listen()
        except (RegisterError, KickError):
            raise SetupError("SeaTalk 拒绝了注册或替换了此连接。") from None
        except (OSError, ValueError, WebSocketClosedError) as error:
            last_error = type(error).__name__
        finally:
            client.close()
        status.update(connection="reconnecting", last_error=last_error)
        print("Shop Agent 连接已中断，正在等待重连。", flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 60)


def stop(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials-stdin", action="store_true",
                        help="从内存管道读取一行应用凭据 JSON")
    parser.add_argument("--chat", action="store_true", help="开启已绑定机主的私聊 AI 回复")
    parser.add_argument("--bind-hash", help="首次绑定使用的一次性口令 SHA-256")
    args = parser.parse_args()
    if args.bind_hash and (not args.chat or not HASH_PATTERN.fullmatch(args.bind_hash)):
        parser.error("--bind-hash 需要同时使用 --chat，并提供 64 位小写十六进制摘要")
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "receiver.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Shop Agent 的接收程序已在运行。", flush=True)
            return 1
        signal.signal(signal.SIGTERM, stop)
        status = Status(RUNTIME)
        status.update(connection="starting", company_id=COMPANY_ID,
                      portal_app_id=PORTAL_APP_ID)
        agent = None
        try:
            public_id, secret = load_credentials(args.credentials_stdin)
            if args.chat:
                if not args.bind_hash and not (RUNTIME / "owner.sha256").exists():
                    raise SetupError("首次开启私聊需要一次性绑定口令。")
                agent = OwnerChat(public_id, secret, status, args.bind_hash)
                agent.start()
                status.agent = agent
            receive(status, public_id, secret)
        except KeyboardInterrupt:
            status.update(connection="stopped", last_error=None)
            return 0
        except Exception as error:
            status.update(connection="stopped", last_error=type(error).__name__)
            if isinstance(error, SetupError):
                print(str(error), flush=True)
            else:
                print("Shop Agent 连接未完成。", flush=True)
            return 1
        finally:
            if agent is not None:
                agent.close()


if __name__ == "__main__":
    raise SystemExit(main())
