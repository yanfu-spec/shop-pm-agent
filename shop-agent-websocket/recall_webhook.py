"""Accept signed Recall trial events through a loopback-only HTTP endpoint."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from sqlite3 import Error as DatabaseError
from threading import Thread

from recall_events import RecallWebhookError, parse_recall_event


class RecallWebhook:
    def __init__(self, receive, port, *, workspace_secret=None, svix_secret=None):
        if not (workspace_secret or svix_secret):
            raise ValueError('Missing Recall webhook signing secret')

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, *_args):
                pass

            def respond(self, status):
                self.send_response(status)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_POST(self):
                if self.path != '/recall-webhook':
                    return self.respond(404)
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    return self.respond(400)
                if not 0 < length <= 64 * 1024 or self.headers.get('Transfer-Encoding'):
                    return self.respond(400)
                if self.headers.get('webhook-signature'):
                    secret = workspace_secret
                else:
                    secret = svix_secret
                if not secret:
                    return self.respond(401)
                try:
                    body = self.rfile.read(length)
                    if len(body) != length:
                        return self.respond(400)
                    event = parse_recall_event(body, self.headers, secret)
                except RecallWebhookError:
                    return self.respond(401)
                except TimeoutError:
                    return self.respond(408)
                try:
                    receive(event)
                except (DatabaseError, OSError):
                    return self.respond(503)
                return self.respond(204)

        self.server = HTTPServer(('127.0.0.1', port), Handler)
        self.worker = Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=1)
