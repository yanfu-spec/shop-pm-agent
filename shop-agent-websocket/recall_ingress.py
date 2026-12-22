"""Run a stable ngrok development endpoint for the signed Recall callback."""

from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit


CALLBACK_PATH = '/recall-webhook'
STARTUP_TIMEOUT = 20
MAX_AGENT_RESPONSE = 64 * 1024
DEV_HOST = re.compile(
    r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ngrok-free\.(?:app|dev|pizza)'
)


class NgrokIngressError(RuntimeError):
    """The HTTPS endpoint could not be started or verified."""


def _free_loopback_port():
    with socket.socket() as port:
        port.bind(('127.0.0.1', 0))
        return port.getsockname()[1]


class NgrokIngress:
    def __init__(self, binary: Path, authtoken: str, local_port=8260):
        if not isinstance(authtoken, str) or not re.fullmatch(r'[!-~]+', authtoken):
            raise NgrokIngressError('Missing or invalid ngrok Authtoken')
        if type(local_port) is not int or not 1 <= local_port <= 65535:
            raise NgrokIngressError('Invalid Recall callback port')
        self._binary = Path(binary).resolve()
        self._authtoken = authtoken
        self._upstream = f'http://127.0.0.1:{local_port}'
        self._directory = None
        self._process = None
        self.callback_url = None

    def is_running(self):
        return self._process is not None and self._process.poll() is None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_exc):
        self.close()

    def start(self):
        if self.is_running() and self.callback_url:
            return self
        self.close()
        try:
            api_port = _free_loopback_port()
            self._directory = TemporaryDirectory(prefix='recall-ngrok-')
            config = Path(self._directory.name) / 'ngrok.yml'
            config.write_text('version: 3\nagent:\n'
                              f'  web_addr: "127.0.0.1:{api_port}"\n'
                              '  web_allow_hosts: ["127.0.0.1"]\n'
                              '  update_check: false\n', encoding='utf-8')
            config.chmod(0o600)
            env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR') if key in os.environ}
            env['NGROK_AUTHTOKEN'] = self._authtoken
            self._process = subprocess.Popen(
                [str(self._binary), 'http', self._upstream, '--inspect=false', '--config', str(config)],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + STARTUP_TIMEOUT
            while time.monotonic() < deadline:
                if not self.is_running():
                    raise NgrokIngressError('ngrok exited before assigning a callback domain')
                origin = self._discover_origin(api_port)
                if origin is not None:
                    self._probe(origin.hostname)
                    if not self.is_running():
                        raise NgrokIngressError('ngrok exited during callback verification')
                    self.callback_url = f'https://{origin.hostname}{CALLBACK_PATH}'
                    return self
                time.sleep(0.15)
            raise NgrokIngressError('ngrok did not assign a callback domain in time')
        except BaseException as error:
            self.close()
            if isinstance(error, OSError):
                raise NgrokIngressError('The local ngrok agent could not be started') from None
            raise

    def _discover_origin(self, port):
        try:
            with closing(HTTPConnection('127.0.0.1', port, timeout=0.75)) as agent:
                agent.request('GET', '/api/endpoints')
                response = agent.getresponse()
                if response.status != 200:
                    return None
                payload = response.read(MAX_AGENT_RESPONSE + 1)
        except (OSError, HTTPException):
            return None
        try:
            if len(payload) > MAX_AGENT_RESPONSE:
                raise ValueError
            endpoints = json.loads(payload)['endpoints']
            if endpoints == []:
                return None
            if not isinstance(endpoints, list) or len(endpoints) != 1:
                raise ValueError
            endpoint = endpoints[0]
            if endpoint['upstream']['url'] != self._upstream or endpoint['inspect'] is not False:
                raise ValueError
            origin = urlsplit(endpoint['url'])
            if (origin.scheme != 'https' or origin.netloc != origin.hostname
                    or not DEV_HOST.fullmatch(origin.hostname or '') or origin.path not in ('', '/')
                    or origin.query or origin.fragment):
                raise ValueError
            return origin
        except (KeyError, TypeError, ValueError, RecursionError):
            raise NgrokIngressError('ngrok returned an unexpected callback endpoint') from None

    @staticmethod
    def _probe(host):
        try:
            with closing(HTTPSConnection(host, timeout=5)) as edge:
                edge.request('POST', CALLBACK_PATH, body=b'{}', headers={'Content-Type': 'application/json'})
                status = edge.getresponse().status
        except (OSError, HTTPException):
            raise NgrokIngressError('The ngrok HTTPS callback could not be reached') from None
        if status != 401:
            raise NgrokIngressError('The ngrok HTTPS callback did not return the expected HTTP 401')

    def close(self):
        self.callback_url = None
        process, self._process = self._process, None
        directory, self._directory = self._directory, None
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            if directory is not None:
                directory.cleanup()
