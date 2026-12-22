"""Route the nominated Recall meeting from the running local SeaTalk receiver."""

import fcntl
import json
import os
from pathlib import Path
import socket
import socketserver
import sqlite3
import stat
import threading

from recall_pilot import ACTIVE, EVENT_FINGERPRINT, canonical_command


SOCKET_NAME = 'shop-recall.sock'
REQUEST_LIMIT = 4096
RESPONSE_LIMIT = 8192


class RecallSidecarUnconfirmed(ValueError):
    """A local dispatch may have reached the pilot and must not be retried."""


def private_path(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Recall sidecar requires a private local path')


def read_json(connection, limit):
    with connection.makefile('rb') as source:
        raw = source.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError('Recall sidecar message is outside its size limit')
    return json.loads(raw)


def call_recall_sidecar(root, payload):
    path = Path(root).resolve() / '.runtime' / SOCKET_NAME
    request = json.dumps(payload, ensure_ascii=False).encode()
    if len(request) > REQUEST_LIMIT:
        raise ValueError('Recall sidecar request is too large')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        try:
            private_path(path.parent, stat.S_ISDIR)
            private_path(path, stat.S_ISSOCK)
            connection.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        connection.settimeout(8)
        try:
            connection.sendall(request)
            connection.shutdown(socket.SHUT_WR)
            response = read_json(connection, RESPONSE_LIMIT)
            if not isinstance(response, dict) or set(response) != {'result'}:
                raise ValueError('Unconfirmed Recall sidecar reply')
            result = response['result']
            if result is not None and (not isinstance(result, dict) or not isinstance(result.get('reply'), str)):
                raise ValueError('Invalid Recall sidecar reply')
            return result
        except (OSError, ValueError, RecursionError):
            raise RecallSidecarUnconfirmed('Recall sidecar did not confirm the request') from None


class RecallSidecar:
    def __init__(self, root, pilot):
        self.runtime = Path(root).resolve() / '.runtime'
        self.path = self.runtime / SOCKET_NAME
        self.pilot = pilot
        self.lock = None
        self.server = None
        self.worker = None
        self.listener = None
        self.stop = threading.Event()

    def start(self):
        if self.lock is not None:
            raise ValueError('Recall sidecar has already started')
        self.stop.clear()
        self.runtime.mkdir(mode=0o700, exist_ok=True)
        private_path(self.runtime, stat.S_ISDIR)
        lock_path = self.runtime / 'shop-recall.lock'
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(lock_fd, 'r+b')
        try:
            private_path(lock_path, stat.S_ISREG)
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.remove_stale_socket()
            self.open_socket()
        except BaseException:
            self.close()
            raise
        return self

    def remove_stale_socket(self):
        try:
            private_path(self.path, stat.S_ISSOCK)
        except FileNotFoundError:
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as previous:
            previous.settimeout(1)
            try:
                previous.connect(str(self.path))
            except ConnectionRefusedError:
                self.path.unlink()
                return
        raise ValueError('The local Recall socket is already active')

    def open_socket(self):
        sidecar = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(4)
                try:
                    payload = read_json(self.request, REQUEST_LIMIT)
                    response = {'result': sidecar.dispatch(payload)}
                    encoded = json.dumps(response, ensure_ascii=False).encode()
                    if len(encoded) > RESPONSE_LIMIT:
                        raise ValueError('Recall sidecar reply is too large')
                except Exception:
                    encoded = b'{}'
                try:
                    self.request.sendall(encoded)
                except OSError:
                    pass  # The client must not retry an uncertain dispatch.

        server = socketserver.ThreadingUnixStreamServer(str(self.path), Handler, bind_and_activate=False)
        try:
            server.server_bind()
        except BaseException:
            server.server_close()
            raise
        self.server = server
        self.path.chmod(0o600)
        server.server_activate()
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        self.listener = listener
        worker = threading.Thread(target=self.advance, daemon=True)
        worker.start()
        self.worker = worker

    def dispatch(self, payload):
        if not isinstance(payload, dict):
            return None
        if set(payload) == {'join_url', 'request_id'}:
            url, event_key = payload['join_url'], payload['request_id']
            if self.pilot.matches(url) and isinstance(event_key, str) and EVENT_FINGERPRINT.fullmatch(event_key):
                return self.pilot.submit(url, event_key)
        if set(payload) == {'command'} and isinstance(payload['command'], str):
            command = canonical_command(payload['command'])
            parts = command.split()
            if (command == payload['command'] and len(parts) == 3 and parts[1] in {'状态', '退会'}
                    and self.pilot.owns(parts[2])):
                return self.pilot.command(command)
        return None

    def advance(self):
        phases = tuple(sorted(ACTIVE))
        placeholders = ', '.join('?' for _ in phases)
        while not self.stop.wait(1):
            try:
                with self.pilot.database() as db:
                    jobs = db.execute(f'SELECT meeting_id FROM pilot_jobs WHERE scope = ? AND phase IN ({placeholders})',
                                      (self.pilot.scope, *phases)).fetchall()
                for (meeting_id,) in jobs:
                    self.pilot.advance(meeting_id)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                continue

    def close(self):
        self.stop.set()
        if self.server is not None:
            if self.listener is not None:
                self.server.shutdown()
                self.listener.join()
                self.listener = None
            self.server.server_close()
            self.path.unlink(missing_ok=True)
            self.server = None
        if self.worker is not None:
            self.worker.join()
            self.worker = None
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()
