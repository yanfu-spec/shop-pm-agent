"""One-use loopback form for Recall callback credentials."""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import re
import secrets
import time
from urllib.parse import parse_qs


_MAX_BODY = 4096
_MAX_CREDENTIAL = 512
_FORM_FIELDS = {'csrf', 'api_key', 'signing_secret'}
_TUNNEL_FIELD = 'ngrok_authtoken'


def _credential(value):
    return (0 < len(value) <= _MAX_CREDENTIAL and value.isascii()
            and value.isprintable() and not any(char.isspace() for char in value))


def _workspace_secret(value):
    if not value.startswith('whsec_'):
        return False
    encoded = value.removeprefix('whsec_')
    try:
        return bool(base64.b64decode(encoded + '=' * (-len(encoded) % 4), validate=True))
    except ValueError:
        return False


class _SetupServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        remaining = self.deadline - time.monotonic()
        connection.settimeout(max(0.01, min(5, remaining)))
        return connection, address

    def handle_error(self, request, client_address):
        # A browser can disconnect before the response. Never log the request.
        pass


class _SetupHandler(BaseHTTPRequestHandler):
    server_version = 'RecallSetup'
    sys_version = ''

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._respond(code, '<h1>此链接无法使用</h1>')

    def _respond(self, status, content):
        document = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Recall.ai 回调配置</title>
<style>
body{{margin:3rem auto;padding:0 1.25rem;max-width:31rem;font:1rem/1.5 system-ui}}
h1{{font-size:1.6rem}} label{{display:block;margin-top:1.25rem}}
input{{box-sizing:border-box;width:100%;font:inherit;padding:.55rem;margin-top:.25rem}}
button{{font:inherit;padding:.5rem .9rem;margin-top:1.25rem}}
</style></head><body><main>{content}</main></body></html>'''.encode('utf-8')
        self.close_connection = True
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(document)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; base-uri 'none'; "
                         f"frame-ancestors 'none'; form-action {self.server.origin}; "
                         "style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(document)

    def _form(self, status=200, error=''):
        tunnel_input = ''
        if self.server.with_tunnel:
            tunnel_input = f'''<label>ngrok Authtoken
<input type="password" name="{_TUNNEL_FIELD}" autocomplete="off" maxlength="{_MAX_CREDENTIAL}" required>
</label>'''
        self._respond(status, f'''
<h1>Recall.ai 回调配置</h1>
<p>使用 Asia Pacific（东京）工作区的凭证。</p>{error}
<form method="post" action="{self.server.path}" autocomplete="off">
<input type="hidden" name="csrf" value="{self.server.csrf}">
<label>Recall API Key
<input type="password" name="api_key" autocomplete="off" maxlength="{_MAX_CREDENTIAL}" required>
</label>
<label>Recall Workspace Verification Secret
<input type="password" name="signing_secret" autocomplete="off" maxlength="{_MAX_CREDENTIAL}" required>
</label>
{tunnel_input}
<button type="submit">验证并启动</button>
</form>''')

    def _valid_route(self):
        if self.headers.get_all('Host') != [self.server.host]:
            self.send_error(403)
            return False
        if self.path != self.server.path:
            self.send_error(404)
            return False
        if time.monotonic() >= self.server.deadline:
            self.send_error(410)
            return False
        return True

    def _read_form(self):
        if self.headers.get_all('Transfer-Encoding') is not None:
            raise ValueError
        content_types = self.headers.get_all('Content-Type') or []
        if len(content_types) != 1 or self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            raise ValueError
        lengths = self.headers.get_all('Content-Length') or []
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,5}', lengths[0]):
            raise ValueError
        size = int(lengths[0])
        if not 0 < size <= _MAX_BODY:
            raise ValueError
        raw = self.rfile.read(size)
        if len(raw) != size or re.search(br'%(?![0-9A-Fa-f]{2})', raw):
            raise ValueError
        expected_fields = _FORM_FIELDS | {_TUNNEL_FIELD} if self.server.with_tunnel else _FORM_FIELDS
        fields = parse_qs(raw.decode('ascii'), keep_blank_values=True, strict_parsing=True,
                          max_num_fields=len(expected_fields), errors='strict')
        if fields.keys() != expected_fields or any(len(value) != 1 for value in fields.values()):
            raise ValueError
        token = fields['csrf'][0]
        if not token.isascii() or not secrets.compare_digest(token, self.server.csrf):
            raise ValueError
        api_key, signing_secret = fields['api_key'][0], fields['signing_secret'][0]
        if not (_credential(api_key) and _credential(signing_secret) and _workspace_secret(signing_secret)):
            raise ValueError
        if self.server.with_tunnel:
            authtoken = fields[_TUNNEL_FIELD][0]
            if not _credential(authtoken):
                raise ValueError
            return api_key, signing_secret, authtoken
        return api_key, signing_secret

    def do_GET(self):
        if self._valid_route():
            self._form()

    def do_POST(self):
        if not self._valid_route():
            return
        origins = self.headers.get_all('Origin')
        if origins is not None and origins not in (['null'], [self.server.origin]):
            self.send_error(403)
            return
        try:
            credentials = self._read_form()
        except (OSError, ValueError):
            self._form(400, '<p role="alert">表单无效，请重新输入凭证。</p>')
            return
        if time.monotonic() >= self.server.deadline:
            self.send_error(410)
            return
        try:
            accepted = self.server.on_submit(*credentials) is not False
        except Exception:
            accepted = False
        if not accepted:
            self._form(422, '<p role="alert">未能完成验证，请核对凭证后重试。</p>')
            return
        self.server.accepted = True
        self._respond(200, '<h1>本机配置已提交</h1><p>可以关闭此页面。</p>')


def serve_recall_setup(on_submit, *, session_seconds=900, with_tunnel=False):
    """Print a one-use loopback URL, then wait for a successful callback or expiry."""
    with _SetupServer(('127.0.0.1', 0), _SetupHandler) as server:
        server.host = f'127.0.0.1:{server.server_port}'
        server.origin = f'http://{server.host}'
        server.path = '/recall-setup/' + secrets.token_urlsafe(24)
        server.csrf = secrets.token_urlsafe(32)
        server.on_submit = on_submit
        server.with_tunnel = with_tunnel
        server.deadline = time.monotonic() + session_seconds
        server.accepted = False
        print(server.origin + server.path, flush=True)
        while not server.accepted:
            remaining = server.deadline - time.monotonic()
            if remaining <= 0:
                break
            server.timeout = remaining
            server.handle_request()
        return server.accepted
