"""Run an explicitly authorized Meeting BaaS pilot and reuse local meeting closeout."""

from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import signal
import sys
from threading import Event
import time
from urllib.parse import urlsplit

from listening_minutes import draft_listening_minutes
from meeting_agent import meeting_slot, record_host_end, write_json
from meeting_baas_client import MeetingBaasClient, MeetingBaasError
from meeting_baas_setup import load_settings
from policy import MEETING_BAAS_PROVIDER, SHOP_PM_ASSISTANT_NAME, timestamp, validate_auth


def run_pilot(root, job, card, output, state, auth, *, set_state):
    try:
        settings = load_settings(root)
    except ValueError:
        set_state(job, {**state, 'failure_reason': 'baas_key_missing'}, 'failed')
        return
    client = MeetingBaasClient(settings['api_key'])
    digest = state['authorization_sha256']
    deadline = timestamp(auth['expires_at']).timestamp()
    stop = Event()
    bot_id = None
    snapshot = None
    signals = (signal.SIGINT, signal.SIGTERM)
    previous_handlers = {sig: signal.signal(sig, lambda *_args: stop.set()) for sig in signals}

    def cancellation():
        if time.time() >= deadline:
            return 'expired'
        if stop.is_set() or (job / 'STOP').exists():
            return 'cancelled'
        try:
            unchanged = hashlib.sha256(card.read_bytes()).hexdigest() == digest
        except OSError:
            unchanged = False
        return None if unchanged else 'cancelled'

    def save(phase, **changes):
        nonlocal state
        state = set_state(job, {**state, **changes}, phase)

    slot = ExitStack()
    try:
        set_slot = slot.enter_context(meeting_slot(auth['meeting_id'], 'shirley'))
        reason = cancellation()
        if reason:
            save(reason)
            return
        save('joining', baas_dispatch_attempted=True)
        bot_id = client.create_bot(
            auth['meeting_url'], f'{SHOP_PM_ASSISTANT_NAME} (AI Notetaker)',
            max_seconds=max(1, int(deadline - time.time())),
            zoom_credential_id=settings.get('zoom_sdk_credentials_id'),
        )
        save('joining', baas_bot_id=bot_id)
        while not (reason := cancellation()):
            snapshot = client.get_bot(bot_id)
            if cancellation():
                break
            waiting = {
                'in_waiting_room': 'provider_waiting_room',
                'in_waiting_for_host': 'provider_waiting_for_host',
            }.get(snapshot.status)
            if waiting and not state.get('joined') and state['phase'] != waiting:
                save(waiting)
                set_slot(waiting)
            if snapshot.has_joined and not state.get('joined'):
                save('joined', joined=True, baas_joined_at=snapshot.joined_at or
                     datetime.now(timezone.utc).isoformat())
                set_slot('joined')
            if snapshot.exited_at and state.get('baas_exited_at') != snapshot.exited_at:
                save('provider_processing', baas_exited_at=snapshot.exited_at)
                set_slot('provider_processing')
            if snapshot.is_terminal:
                if not state.get('joined') or snapshot.status == 'failed':
                    code = (
                        'baas_waiting_room_timeout' if snapshot.error_code == 'waiting_room_timeout'
                        else 'baas_transcript_unavailable' if state.get('joined')
                        else 'baas_join_failed'
                    )
                    save('failed', failure_reason=code)
                else:
                    segments = client.transcript(snapshot)
                    if cancellation():
                        break
                    if not segments:
                        save('failed', failure_reason='baas_transcript_unavailable')
                        return
                    output.mkdir(parents=True, mode=0o700, exist_ok=True)
                    output.chmod(0o700)
                    write_json(output / 'transcript-final.json', {'segments': segments})
                    draft_listening_minutes(output, segments, auth, 'Meeting BaaS 转录已完成')
                    save('finished')
                return
            stop.wait(2)
        save(reason or cancellation() or 'cancelled')
    except MeetingBaasError as error:
        if error.code in {'unauthorized', 'forbidden', 'access_denied'}:
            failure = 'baas_access_denied'
        elif error.code == 'quota_exhausted':
            failure = 'baas_quota_exhausted'
        elif bot_id is None:
            failure = 'baas_dispatch_uncertain'
        elif snapshot is not None and snapshot.is_terminal:
            failure = 'baas_transcript_unavailable'
        else:
            failure = 'baas_join_failed'
        save('failed', failure_reason=failure)
    finally:
        try:
            processing = {'call_ended', 'uploading', 'transcribing'}
            if bot_id and (snapshot is None or (
                not snapshot.is_terminal and not snapshot.exited_at and snapshot.status not in processing
            )):
                try:
                    client.stop_bot(bot_id)
                except MeetingBaasError:
                    save('failed', failure_reason='baas_stop_unconfirmed')
        finally:
            try:
                slot.close()
            finally:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)


def confirm_zoom_end(meeting_id, evidence):
    """Publish the closeout only after independent Zoom history and host confirmation."""
    import shirley_bot_meeting as bridge

    _, job, card, output = bridge.locations(meeting_id)
    state = bridge.read_state(job)
    if (not state or state.get('capture_provider') != MEETING_BAAS_PROVIDER or state.get('phase') != 'finished'
            or state.get('joined') is not True or (job / 'STOP').exists()):
        raise ValueError('该 Meeting BaaS 任务还没有完成可核对的转录')
    raw = card.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != state['authorization_sha256']:
        raise ValueError('本场授权已变化')
    started, ended = timestamp(evidence['started_at']), timestamp(evidence['ended_at'])
    auth = validate_auth(json.loads(raw), now=ended, profile='shirley')
    meeting_number = urlsplit(auth['meeting_url']).path.rstrip('/').rsplit('/', 1)[-1]
    uuid = evidence['meeting_uuid']
    if (evidence.get('source') != 'zoom_history_and_host_confirmation'
            or evidence.get('meeting_number') != meeting_number
            or not isinstance(uuid, str) or not uuid.strip()
            or not started <= timestamp(state['baas_joined_at']) <= ended <= datetime.now(timezone.utc)
            or auth.get('capture_provider') != MEETING_BAAS_PROVIDER
            or auth.get('allow_seatalk_minutes') is not True
            or not (output / 'transcript-final.json').is_file()
            or not (output / 'minutes-draft.md').is_file()):
        raise ValueError('Zoom 结束记录与本场转录、授权或入会时间不符')
    existing = output / 'zoom-end-evidence.json'
    receipt = {'source': evidence['source'], 'meeting_number': meeting_number, 'meeting_uuid': uuid,
               'started_at': started.isoformat(), 'ended_at': ended.isoformat()}
    if existing.exists() and json.loads(existing.read_text()) != receipt:
        raise ValueError('已有不同的 Zoom 结束记录')
    write_json(existing, receipt)
    record_host_end(output, auth, digest, ended.isoformat())


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--confirm-zoom-end':
        raise SystemExit('用法：meeting_baas_pilot.py --confirm-zoom-end <授权编号>，从标准输入读取已核对的 Zoom 结束记录。')
    try:
        confirm_zoom_end(sys.argv[2], json.loads(sys.stdin.read(8192)))
    except (OSError, ValueError, TypeError, KeyError):
        raise SystemExit('未确认 Meeting BaaS 会后投递条件。') from None
    print('已保存经核对的 Zoom 结束记录。')
