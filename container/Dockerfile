# v0.5.4 immutable index with both amd64 and arm64 images.
FROM ghcr.io/joinly-ai/joinly@sha256:d19ca294eb24625d69d8069d0168cb5214af3652fbf721eb07480177eb4b9ea0

# Small local extension: keep upstream meeting support and bundled speech models.
USER root
COPY config/bilingual-requirements.txt /tmp/bilingual-requirements.txt
RUN /app/.venv/bin/python -m ensurepip && \
    /app/.venv/bin/python -m pip install --no-cache-dir --require-hashes -r /tmp/bilingual-requirements.txt && \
    rm /tmp/bilingual-requirements.txt
COPY container/ort_threads.py /app/.venv/lib/python3.12/site-packages/joinly/services/ort_threads.py
COPY container/patch_vad.py /tmp/patch_vad.py
RUN /app/.venv/bin/python /tmp/patch_vad.py && rm /tmp/patch_vad.py
COPY container/kokoro_bilingual.py /app/.venv/lib/python3.12/site-packages/joinly/services/tts/kokoro.py
COPY container/silent_tts.py /app/.venv/lib/python3.12/site-packages/joinly/services/tts/silent.py
COPY --chmod=0644 container/mandarin_voice.py /app/.venv/lib/python3.12/site-packages/joinly/services/tts/mandarin_voice.py
COPY container/speech_chunks.py /app/.venv/lib/python3.12/site-packages/joinly/services/tts/speech_chunks.py
COPY --chmod=0644 container/meeting_whisper.py /app/.venv/lib/python3.12/site-packages/joinly/services/stt/meeting_whisper.py
COPY container/patch_whisper.py /tmp/patch_whisper.py
RUN /app/.venv/bin/python /tmp/patch_whisper.py && rm /tmp/patch_whisper.py
COPY container/patch_transcription.py /tmp/patch_transcription.py
RUN /app/.venv/bin/python /tmp/patch_transcription.py && rm /tmp/patch_transcription.py
COPY vendor/joinly/joinly/providers/browser/camera_feed.py vendor/joinly/joinly/providers/browser/meeting_provider.py /app/.venv/lib/python3.12/site-packages/joinly/providers/browser/
COPY vendor/joinly/joinly/providers/browser/platforms/zoom.py /app/.venv/lib/python3.12/site-packages/joinly/providers/browser/platforms/zoom.py
COPY container/zoom_audio.py /app/.venv/lib/python3.12/site-packages/joinly/providers/browser/platforms/zoom_audio.py
COPY container/patch_zoom_wait.py /tmp/patch_zoom_wait.py
RUN /app/.venv/bin/python /tmp/patch_zoom_wait.py && rm /tmp/patch_zoom_wait.py
COPY container/patch_join_only.py /tmp/patch_join_only.py
RUN /app/.venv/bin/python /tmp/patch_join_only.py && rm /tmp/patch_join_only.py
COPY container/zoom_host_end.py /app/.venv/lib/python3.12/site-packages/joinly/providers/browser/platforms/zoom_host_end.py
COPY container/patch_zoom_host_end.py /tmp/patch_zoom_host_end.py
RUN /app/.venv/bin/python /tmp/patch_zoom_host_end.py && rm /tmp/patch_zoom_host_end.py
USER app
