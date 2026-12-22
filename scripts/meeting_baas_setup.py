"""One-time loopback form for the local Meeting BaaS credentials."""

import argparse
import json
import os
import secrets
import stat
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from meeting_baas_client import MeetingBaasClient, MeetingBaasError


ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = "127.0.0.1"
MAX_REQUEST_BYTES = 4096
SESSION_SECONDS = 600
KEY_GUIDE = "https://docs.meetingbaas.com/api-v2/api-keys"
ZOOM_CREDENTIALS_PAGE = "https://dashboard.meetingbaas.com/zoom-credentials"
ZOOM_APP_NAME = "Shop PM Assistant"


def settings_path(root: Path, *, create: bool = False) -> Path:
    directory = root / ".runtime"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    details = directory.lstat()
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077:
        raise ValueError("Meeting BaaS 的本机配置目录需仅本人可访问。")
    return directory / "meeting-baas.json"


def valid_value(value, maximum: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= maximum and value.isascii()
            and all("!" <= char <= "~" for char in value))


def validated_settings(settings: dict) -> dict:
    if (not isinstance(settings, dict)
            or settings.keys() - {"api_key", "zoom_sdk_credentials_id"}
            or not valid_value(settings.get("api_key"), 512)
            or ("zoom_sdk_credentials_id" in settings
                and not valid_value(settings["zoom_sdk_credentials_id"], 128))):
        raise ValueError("Meeting BaaS 密钥或 Zoom 授权配置 ID 格式有误。")
    return settings


def load_settings(root: Path) -> dict:
    """Load private local settings without including their contents in errors."""
    try:
        path = settings_path(root)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            details = os.fstat(handle.fileno())
            if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
                    or stat.S_IMODE(details.st_mode) != 0o600):
                raise ValueError("Meeting BaaS 的本机配置需要仅本人可读写。")
            data = handle.read(MAX_REQUEST_BYTES + 1)
        if len(data) > MAX_REQUEST_BYTES:
            raise ValueError("Meeting BaaS 的本机配置格式有误。")
        return validated_settings(json.loads(data))
    except (OSError, ValueError) as error:
        message = (
            "本机尚未配置 Meeting BaaS 的密钥。"
            if isinstance(error, FileNotFoundError)
            else "无法读取 Meeting BaaS 的本机配置。"
        )
        raise ValueError(message) from None


def save_settings(root: Path, settings: dict) -> None:
    path = settings_path(root, create=True)
    validated_settings(settings)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".baas-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump(settings, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def page(body: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>连接 Meeting BaaS</title>
  <style>
    body {{ margin: 0; padding: 44px 24px; font: 16px/1.6 system-ui, sans-serif;
           color: #1c2430; background: #f2f5f8; }}
    main {{ max-width: 32rem; margin: 0 auto; padding: 30px;
           background: white; border: 1px solid #d6dee6; border-radius: 14px; }}
    h1 {{ margin: 0 0 14px; font-size: 26px; }}
    label {{ display: block; margin-top: 16px; font-weight: 600; }}
    input, button {{ box-sizing: border-box; font: inherit; }}
    input {{ width: 100%; margin-top: 5px; padding: 10px;
             border: 1px solid #8998a6; border-radius: 6px; }}
    input[type=checkbox] {{ width: auto; margin: 0 6px 0 0; }}
    button {{ margin-top: 20px; padding: 9px 17px; border: 0; border-radius: 6px;
              background: #174688; color: white; cursor: pointer; }}
    a {{ color: #174688; }}
  </style>
</head>
<body><main>{body}</main></body>
</html>"""


FORM = page(f"""
<h1>连接 Meeting BaaS</h1>
<p>将密钥保存到这台 Mac，供 Shop PM Assistant 的测试使用。</p>
<p><a href="{KEY_GUIDE}" target="_blank" rel="noreferrer">Meeting BaaS 密钥获取指南</a></p>
<form method="post" autocomplete="off">
  <label for="api-key">API Key</label>
  <input id="api-key" name="api_key" type="password" maxlength="512"
         autocomplete="off" autocapitalize="none" spellcheck="false" required>
  <label for="zoom-id">Zoom 授权配置 ID（选填）</label>
  <input id="zoom-id" name="zoom_sdk_credentials_id" type="password" maxlength="128"
         autocomplete="off" autocapitalize="none" spellcheck="false">
  <button type="submit">保存密钥</button>
</form>
""")

ZOOM_FORM = page("""
<h1>连接 Zoom Meeting SDK</h1>
<p>使用公司已批准供 Meeting BaaS 使用的 Meeting SDK 应用。Zoom 管理员可在 Marketplace
   的 General App 中找到 Features → Embed → Meeting SDK。</p>
<form method="post" autocomplete="off">
  <label for="client-id">Meeting SDK Client ID</label>
  <input id="client-id" name="client_id" maxlength="512" autocomplete="off"
         autocapitalize="none" spellcheck="false" required>
  <label for="client-secret">Meeting SDK Client Secret</label>
  <input id="client-secret" name="client_secret" type="password" maxlength="512" autocomplete="off"
         autocapitalize="none" spellcheck="false" required>
  <label><input name="approve" type="checkbox" value="yes" required>同意将这组应用凭据提交给
    Meeting BaaS，供 Shop PM Assistant 使用。</label>
  <button type="submit">配置并验证 Zoom 授权</button>
</form>
""")

ZOOM_SETUP_REVIEW = page(f"""
<h1>Zoom 配置需要核对</h1>
<p>请在 <a href="{ZOOM_CREDENTIALS_PAGE}" target="_blank" rel="noreferrer">Meeting BaaS 控制台</a>
   检查是否已创建 Shop PM Assistant 授权，再决定是否重新提交。</p>
""")


def parse_settings_form(form: dict) -> dict:
    if form.keys() - {"api_key", "zoom_sdk_credentials_id"} or len(form.get("api_key", [])) != 1:
        raise ValueError
    zoom_id = form.get("zoom_sdk_credentials_id", [""])
    if len(zoom_id) != 1:
        raise ValueError
    settings = {"api_key": form["api_key"][0].strip()}
    if zoom_id[0].strip():
        settings["zoom_sdk_credentials_id"] = zoom_id[0].strip()
    return validated_settings(settings)


def parse_zoom_form(form: dict) -> tuple[str, str]:
    if (set(form) != {"client_id", "client_secret", "approve"} or form["approve"] != ["yes"]
            or len(form["client_id"]) != 1 or len(form["client_secret"]) != 1):
        raise ValueError
    client_id, client_secret = (form[key][0].strip() for key in ("client_id", "client_secret"))
    if not valid_value(client_id, 512) or not valid_value(client_secret, 512):
        raise ValueError
    return client_id, client_secret


def serve_settings(root: Path, *, configure_zoom: bool = False, session_seconds: int = SESSION_SECONDS) -> bool:
    path = "/" + secrets.token_urlsafe(32)
    expires = time.monotonic() + session_seconds
    saved = False
    needs_review = False
    settings = load_settings(root) if configure_zoom else None
    if settings is not None and "zoom_sdk_credentials_id" in settings:
        raise ValueError("本机已有 Zoom 授权配置 ID，请先核对该授权的状态。")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, _format, *_args):
            pass

        def reply(self, status: int, content: str) -> None:
            payload = content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(payload)

        def allowed(self, *, form_post: bool) -> bool:
            if (saved or time.monotonic() >= expires or self.path != path
                    or self.headers.get_all("Host") != [host]):
                return False
            origins = self.headers.get_all("Origin")
            return origins == [origin] if form_post or origins is not None else True

        def do_GET(self):
            if self.allowed(form_post=False):
                self.reply(200, ZOOM_FORM if configure_zoom else FORM)
            else:
                self.reply(404, page("<h1>设置页面不可用</h1>"))

        def do_POST(self):
            nonlocal saved, needs_review
            if not self.allowed(form_post=True):
                self.reply(403, page("<h1>此提交未通过本机校验</h1>"))
                return
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if (self.headers.get_all("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                        or len(lengths) != 1 or not lengths[0].isdecimal()
                        or not 0 < (length := int(lengths[0])) <= MAX_REQUEST_BYTES):
                    raise ValueError
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError
                form = parse_qs(data.decode("utf-8"), keep_blank_values=True,
                                strict_parsing=True, errors="strict", max_num_fields=3 if configure_zoom else 2)
                if configure_zoom:
                    client_id, client_secret = parse_zoom_form(form)
                else:
                    submitted_settings = parse_settings_form(form)
            except (OSError, ValueError):
                self.reply(400, page("<h1>请核对密钥格式</h1><p>返回设置页面后可以重新输入。</p>"))
                return
            if time.monotonic() >= expires:
                self.reply(410, page("<h1>设置页面已过期</h1>"))
                return
            if configure_zoom:
                if self.register_zoom_app(client_id, client_secret):
                    saved = True
                    self.reply(200, page("<h1>Zoom 授权已验证并保存</h1><p>可以关闭页面，回到 Codex。</p>"))
                return
            try:
                save_settings(root, submitted_settings)
            except (OSError, ValueError):
                self.reply(500, page("<h1>本机未能保存密钥</h1>"))
                return
            saved = True
            self.reply(200, page("<h1>密钥已保存</h1><p>可以关闭此页面，回到 Codex 告诉我已填写。</p>"))

        def register_zoom_app(self, client_id: str, client_secret: str) -> bool:
            nonlocal needs_review
            try:
                if load_settings(root) != settings:
                    raise ValueError
            except ValueError:
                needs_review = True
                self.reply(409, page("<h1>本机配置已变化</h1><p>请重新打开 Zoom 授权配置页。</p>"))
                return False

            client = MeetingBaasClient(settings["api_key"])
            try:
                credential_id = client.create_zoom_app_credential(ZOOM_APP_NAME, client_id, client_secret)
            except MeetingBaasError as error:
                if error.code in {"zoom_credential_create_uncertain", "conflict"}:
                    needs_review = True
                    self.reply(502, ZOOM_SETUP_REVIEW)
                else:
                    message = ("请检查现有 Meeting BaaS 账号的权限。" if error.code in {"unauthorized", "forbidden"}
                               else "请核对 Meeting SDK 应用凭据及账号状态。")
                    self.reply(422, page(f"<h1>Meeting BaaS 未接受这组凭据</h1><p>{message}</p>"))
                return False

            try:
                credential = client.get_zoom_credential(credential_id)
                if credential.credential_type != "app" or credential.state != "active" or load_settings(root) != settings:
                    raise ValueError
                save_settings(root, {**settings, "zoom_sdk_credentials_id": credential_id})
            except (MeetingBaasError, OSError, ValueError):
                needs_review = True
                self.reply(502, ZOOM_SETUP_REVIEW)
                return False
            return True

    class SetupServer(HTTPServer):
        def handle_error(self, _request, _client_address):
            pass

    with SetupServer((LOOPBACK, 0), Handler) as server:
        host = f"{LOOPBACK}:{server.server_port}"
        origin = f"http://{host}"
        server.timeout = 0.5
        print(origin + path, flush=True)
        while not saved and not needs_review and time.monotonic() < expires:
            server.handle_request()
    if needs_review:
        raise ValueError("Zoom 授权尚未保存，请核对 Meeting BaaS 控制台和本机设置。")
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="查看本机密钥是否已经配置")
    mode.add_argument("--zoom", action="store_true", help="使用已保存的 API Key 配置 Zoom Meeting SDK")
    arguments = parser.parse_args()
    if arguments.status:
        try:
            load_settings(ROOT)
        except ValueError as error:
            print(str(error))
            return 1
        print("已配置 Meeting BaaS 的本机密钥。")
        return 0
    try:
        saved = serve_settings(ROOT, configure_zoom=arguments.zoom)
    except ValueError as error:
        print(str(error))
        return 1
    except OSError:
        print("无法打开 Meeting BaaS 的本机设置页面。")
        return 1
    if saved:
        print("已验证并保存 Zoom 授权配置。" if arguments.zoom else "已保存 Meeting BaaS 的本机密钥。")
        return 0
    print("Meeting BaaS 设置页面已过期。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
