"""Local Kokoro adapter with a dedicated Mandarin voice for mixed-language clauses."""
import asyncio
import os
from pathlib import Path
import re

from kokoro_onnx import Kokoro
from misaki.zh import ZHG2P
import onnxruntime as ort

from joinly.core import TTS
from joinly.services.ort_threads import cpu_session_options
from joinly.services.tts.mandarin_voice import MandarinPronunciation
from joinly.types import AudioFormat
from joinly.services.tts.speech_chunks import speech_pieces


class KokoroTTS(TTS):
    def __init__(self, *, voice='af_bella', zh_voice='zf_xiaobei', model_file='kokoro-v1.0.onnx', contextual_mandarin=False):
        if model_file not in {'kokoro-v1.0.onnx', 'kokoro-v1.0.int8.onnx'}:
            raise ValueError('Unsupported local Kokoro model')
        self._voice = voice
        self._zh_voice = zh_voice
        self._model_file = model_file
        self._contextual_mandarin = contextual_mandarin
        self._model = None
        self._zh = None
        self._mandarin = None
        self._sem = asyncio.BoundedSemaphore(1)
        self.audio_format = AudioFormat(sample_rate=24000, byte_depth=4)

    async def __aenter__(self):
        cache = Path(os.getenv('XDG_CACHE_HOME', '~/.cache')).expanduser() / 'kokoro'
        def load():
            session = ort.InferenceSession(
                str(cache / self._model_file),
                sess_options=cpu_session_options(2),
                providers=['CPUExecutionProvider'],
            )
            return Kokoro.from_session(session, str(cache / 'voices-v1.0.bin'))
        self._model = await asyncio.to_thread(load)
        if self._contextual_mandarin:
            self._mandarin = await asyncio.to_thread(MandarinPronunciation, self._model.tokenizer.phonemize)
        else:
            self._zh = await asyncio.to_thread(ZHG2P)
        # Initialize both phoneme frontends and model shapes before live playback.
        # These generated samples remain in memory and are never sent to audio.
        await asyncio.to_thread(self._synthesize, '你好。')
        await asyncio.to_thread(self._synthesize, 'Hello.')
        return self

    async def __aexit__(self, *_exc):
        self._model = None
        self._zh = None
        self._mandarin = None

    async def stream(self, text):
        # Mandarin sentences keep one voice across English names, letters and numbers.
        for piece in speech_pieces(text, mixed_mandarin=self._mandarin is not None):
            if not piece.strip() or not re.search(r'[A-Za-z0-9\u3400-\u9fff]', piece):
                continue
            async with self._sem:
                audio = await asyncio.to_thread(self._synthesize, piece)
            yield audio

    def _synthesize(self, text):
        if self._model is None:
            raise RuntimeError('Kokoro is not initialized')
        if re.search(r'[\u3400-\u9fff]', text):
            if self._mandarin is not None:
                phonemes = self._mandarin.phonemes(text)
            else:
                if self._zh is None:
                    raise RuntimeError('Mandarin phonemes are not initialized')
                phonemes, _ = self._zh(text)
            audio, _ = self._model.create(phonemes, voice=self._zh_voice, is_phonemes=True)
        else:
            audio, _ = self._model.create(text, voice=self._voice, lang='en-us')
        return audio.astype('float32').tobytes()
