"""Share the first encoder pass between language detection and decoding."""

from contextvars import ContextVar
from dataclasses import replace

from faster_whisper import WhisperModel
from faster_whisper.audio import pad_or_trim
import numpy as np

_encoding = ContextVar('meeting_whisper_encoding', default=None)


class MeetingWhisperModel(WhisperModel):
    def transcribe(self, audio, **options):
        reuse = (options.get('language') is None and options.get('clip_timestamps', '0') == '0'
                 and options.get('language_detection_segments', 1) == 1)
        token = _encoding.set({} if reuse else None)
        try:
            return super().transcribe(audio, **options)
        finally:
            _encoding.reset(token)

    def detect_language(self, audio=None, features=None, **options):
        # The last padding frame is excluded from the decoder's first window.
        if _encoding.get() is not None and audio is None and features is not None and features.shape[-1] > 1:
            features = features[..., :-1]
        return super().detect_language(audio=audio, features=features, **options)

    def encode(self, features):
        output = super().encode(features)
        cached = _encoding.get()
        if cached is not None:
            cached.update(features=features, output=output)
        return output

    def generate_segments(self, features, tokenizer, options, log_progress, encoder_output=None):
        # The meeting glossary would bias English and other languages toward Mandarin.
        if tokenizer.language_code != 'zh' and (options.hotwords or options.initial_prompt):
            options = replace(options, hotwords=None, initial_prompt=None)
        cached = _encoding.get()
        if cached and encoder_output is None and options.clip_timestamps == '0':
            first_window = pad_or_trim(features[..., :-1])
            if np.array_equal(first_window, cached['features']):
                encoder_output = cached['output']
        return super().generate_segments(features, tokenizer, options, log_progress, encoder_output)
