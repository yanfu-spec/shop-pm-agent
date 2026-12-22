"""Run a Recall.ai callback service alongside the existing SeaTalk receiver."""

import argparse
import base64
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from recall_client import RecallClient
from recall_local_setup import serve_recall_setup
from recall_pilot import RecallPilot
from recall_sidecar import RecallSidecar
from recall_webhook import RecallWebhook


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(__file__).resolve().parent / '.runtime'
PILOT_CONFIG = ROOT / '.runtime' / 'shop-agent-seatalk' / 'recall-pilot-meeting.txt'
TRIAL_SECONDS = 60 * 60


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stable', action='store_true',
                        help='keep receiving callbacks and allow later sessions of the selected meeting')
    parser.add_argument('--ngrok', action='store_true', help='use the ngrok account-assigned HTTPS domain')
    args = parser.parse_args()
    if args.ngrok and not args.stable:
        parser.error('--ngrok requires --stable')

    sys.path.insert(0, str(ROOT / 'scripts'))
    from shirley_bot_meeting import bridge_reply

    meeting_url = PILOT_CONFIG.read_text(encoding='utf-8').strip()

    def prepare(url, request_id):
        return bridge_reply({'join_url': url, 'request_id': request_id, 'recall': True}, 'shop-agent')

    def finish(meeting_id, outcome):
        return bridge_reply({'meeting_id': meeting_id, 'recall_outcome': outcome}, 'shop-agent')

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    ingress = None
    with ExitStack() as resources:
        def activate(api_key, signing_secret, ngrok_authtoken=None):
            nonlocal ingress
            if not signing_secret.startswith('whsec_'):
                raise ValueError('Invalid Recall workspace verification secret')
            encoded = signing_secret.removeprefix('whsec_')
            if not base64.b64decode(encoded + '=' * (-len(encoded) % 4), validate=True):
                raise ValueError('Invalid Recall workspace verification secret')

            client = RecallClient(api_key, 'ap-northeast-1', timeout=8)
            probe = secrets.token_urlsafe(16)
            client._request('credential verification', 'GET',
                            client._base_url + '/bot/?metadata__credential_probe=' + probe, limit=None)
            pilot = RecallPilot(RUNTIME, client, meeting_url, prepare, finish, reusable=args.stable)

            def listen(event):
                if pilot.receive(event):
                    print('Verified Recall webhook:', event.event_type, flush=True)

            with ExitStack() as startup:
                webhook = RecallWebhook(listen, 8260, workspace_secret=signing_secret)
                startup.callback(webhook.close)
                if args.ngrok:
                    from recall_ingress import NgrokIngress

                    ingress = startup.enter_context(NgrokIngress(ROOT / '.tools' / 'ngrok' / 'ngrok', ngrok_authtoken))
                startup.enter_context(RecallSidecar(ROOT, pilot))
                resources.callback(startup.pop_all().close)
            if ingress is not None:
                print('Recall public callback:', ingress.callback_url, flush=True)
            print('Recall listener ready for signed callbacks and the selected SeaTalk Zoom link.', flush=True)

        try:
            credentials = (os.environ.get('RECALL_API_KEY'), os.environ.get('RECALL_WORKSPACE_VERIFICATION_SECRET'))
            if args.ngrok:
                credentials += (os.environ.get('NGROK_AUTHTOKEN'),)
            if args.stable and all(credentials):
                activate(*credentials)
            elif not serve_recall_setup(activate, with_tunnel=args.ngrok):
                print('Recall setup page expired without credentials.', flush=True)
                return 1
            deadline = time.monotonic() + TRIAL_SECONDS
            while args.stable or time.monotonic() < deadline:
                if ingress is not None and not ingress.is_running():
                    print('Recall public ingress stopped. Closing the SeaTalk Recall route.', flush=True)
                    return 1
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    print('Recall listener closed.', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
