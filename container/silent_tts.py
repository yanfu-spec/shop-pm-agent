"""Playback disabled for meetings where the assistant only listens or attends."""

from joinly.types import AudioFormat


class SilentTTS:
    audio_format = AudioFormat(sample_rate=24000, byte_depth=4)

    def stream(self, _text):
        raise RuntimeError('Speech playback is disabled for this meeting')
