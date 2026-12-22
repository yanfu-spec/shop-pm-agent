"""Keep a short audio lead-in without making it count as a new interruption."""
from pathlib import Path


def adapt(source):
    replacements = {
        'import time\n': 'import time\nfrom collections import deque\n',
        '        dropped_windows: int = 0\n':
            '        dropped_windows: int = 0\n        lead_in = deque(maxlen=8)  # About 256 ms at the 16 kHz VAD window size.\n',
        '                self._stt_tasks.add(task)\n': '''                self._stt_tasks.add(task)
                # Feed the saved audio to STT, retaining the actual VAD onset for
                # interruption timing. Silence is not evidence of speaker identity.
                for previous in lead_in:
                    self._window_queue.put_nowait(SpeechWindow(
                        data=previous.data, time_ns=previous.time_ns,
                        is_speech=True, speaker=None,
                    ))
                lead_in.clear()
''',
        '                    dropped_windows = 0\n': '''                    dropped_windows = 0

            if self._window_queue is None and not window.is_speech:
                lead_in.append(window)
''',
        '    async def stop(self) -> None:\n': '''    async def drain(self) -> bool:
        """Stop capturing and give queued utterances time to finish decoding."""
        if self._vad_task is not None:
            self._vad_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._vad_task
            self._vad_task = None
        queue, self._window_queue = self._window_queue, None
        if queue is not None:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)
        if not self._stt_tasks:
            return True
        done, pending = await asyncio.wait(tuple(self._stt_tasks), timeout=6)
        return not pending and all(not task.cancelled() and task.exception() is None for task in done)

    async def stop(self) -> None:
''',
    }
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise ValueError('Upstream transcription controller changed; review: ' + old)
        source = source.replace(old, new)
    return source


if __name__ == '__main__':
    path = Path('/app/.venv/lib/python3.12/site-packages/joinly/controllers/transcription/default.py')
    path.write_text(adapt(path.read_text()))
