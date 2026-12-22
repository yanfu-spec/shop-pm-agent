from pathlib import Path


def adapt(original):
    replacements = {
        'import asyncio\n': 'import asyncio\nimport contextlib\n',
        'from faster_whisper import WhisperModel\n': 'from joinly.services.stt.meeting_whisper import MeetingWhisperModel as WhisperModel\n',
        'language=get_settings().language,': 'language=None if get_settings().language == "auto" else get_settings().language,',
        'beam_size=5,': 'beam_size=1,\n                temperature=0.0,',
        'local_files_only=not self._set_model_name,': 'local_files_only=not self._set_model_name,\n            cpu_threads=2,\n            num_workers=1,',
        'max(speakers.items(), key=lambda item: item[1])[0]': 'max(speakers.items(), key=lambda item: item[1], default=(None, 0))[0]',
    }
    adapted = original
    for old, new in replacements.items():
        assert adapted.count(old) == 1, 'Upstream Whisper changed; review: ' + old
        adapted = adapted.replace(old, new)
    anchor = '        logger.debug("Initialized Whisper model")'
    warmup = '''        # Warm the encoder and decoder with generated silence before joining;
        # the first participant utterance should not pay lazy inference setup.
        def warmup():
            segments, _ = self._model.transcribe(
                np.zeros(self.audio_format.sample_rate, dtype=np.float32),
                language="en", beam_size=1, temperature=0.0,
                condition_on_previous_text=False, max_new_tokens=1,
            )
            next(iter(segments), None)
        await asyncio.to_thread(warmup)

'''
    assert adapted.count(anchor) == 1
    adapted = adapted.replace(anchor, warmup + anchor)
    # Rounding a short utterance down to zero clipped its entire transcription.
    duration = 'start + int(len(buffer) / byte_per_second)'
    assert adapted.count(duration) == 2
    adapted = adapted.replace(duration, 'start + len(buffer) / byte_per_second')
    old = 'hotwords=self._hotwords_str,'
    new = '''hotwords=self._hotwords_str,
                initial_prompt=("Meeting in English and Mandarin Chinese. Names and terminology: "
                                "Assistant, Yan, 助手, PRD, phase one, phase two, 一期, 二期, 上线, 排期."),'''
    assert adapted.count(old) == 1
    adapted = adapted.replace(old,new)
    old = 'buffer_task = asyncio.create_task(self._buffer_windows(windows, queue))'
    new = '''async def produce():
            try:
                await self._buffer_windows(windows, queue)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Wake the consumer after a producer failure, releasing its STT slot.
                await queue.put(error)

        buffer_task = asyncio.create_task(produce())'''
    assert adapted.count(old) == 1
    adapted = adapted.replace(old, new)
    old = 'if item is None:\n                    break\n                data, start, end, speaker = item'
    new = 'if item is None:\n                    break\n                if isinstance(item, Exception):\n                    raise item\n                data, start, end, speaker = item'
    assert adapted.count(old) == 1
    adapted = adapted.replace(old, new)
    old = 'buffer_task.cancel()\n'
    new = 'buffer_task.cancel()\n            with contextlib.suppress(asyncio.CancelledError):\n                await buffer_task\n'
    assert adapted.count(old) == 1
    return adapted.replace(old, new)


if __name__ == '__main__':
    path = Path('/app/.venv/lib/python3.12/site-packages/joinly/services/stt/whisper.py')
    path.write_text(adapt(path.read_text()))
