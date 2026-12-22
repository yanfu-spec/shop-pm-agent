"""Add a browser session that discards meeting audio before the capture pipeline."""
from pathlib import Path


ROOT = Path('/app/.venv/lib/python3.12/site-packages/joinly')


def replace(path, old, new):
    file = ROOT / path
    source = file.read_text()
    if source.count(old) != 1:
        raise ValueError(f'Unexpected upstream source in {path}: {old!r}')
    file.write_text(source.replace(old, new, 1))


replace('settings.py', '    device: str = Field(default="cpu")\n',
        '    device: str = Field(default="cpu")\n    receive_audio: bool = Field(default=True)\n'
        '    unmute_on_first_segment: bool = Field(default=True)\n')

speaker = 'providers/browser/devices/virtual_speaker.py'
replace(speaker, '        env: dict[str, str] | None = None,\n',
        '        env: dict[str, str] | None = None,\n        capture: bool = True,\n')
replace(speaker, '        self._time_ns: int = 0\n',
        '        self._time_ns: int = 0\n        self._capture = capture\n')
replace(speaker, '    async def __aenter__(self) -> Self:\n', '''    @property
    def capture_disabled(self) -> bool:
        return not self._capture and self._module_id is not None and self._reader is None

    async def __aenter__(self) -> Self:
''')
replace(speaker, '        if self.fifo_path is None:\n', '''        if not self._capture:
            self._module_id = await self._load_module(
                "module-null-sink", f"sink_name={self.sink_name}", env=self._env,
            )
            self._env[_ENV_VAR] = self.sink_name
            return self

        if self.fifo_path is None:
''')
replace(speaker, '        if self._reader is None:\n            logger.warning',
        '        if self._reader is None and self._capture:\n            logger.warning')
replace(speaker, '        else:\n            logger.debug("Closing FIFO file:',
        '        elif self._reader is not None:\n            logger.debug("Closing FIFO file:')
replace(speaker, '        elif self.fifo_path is not None:\n',
        '        elif self._capture and self.fifo_path is not None:\n')
replace(speaker, '        else:\n            logger.warning("No FIFO file to remove")',
        '        elif self._capture:\n            logger.warning("No FIFO file to remove")')

browser = 'providers/browser/meeting_provider.py'
replace(browser, '        reader_byte_depth: int | None = None,\n',
        '        reader_byte_depth: int | None = None,\n        receive_audio: bool = True,\n')
replace(browser, '''        self._virtual_speaker = (
            VirtualSpeaker(env=self._env)
            if not reader_byte_depth
            else VirtualSpeaker(env=self._env, byte_depth=reader_byte_depth)
        )
''', '''        speaker_format = {"byte_depth": reader_byte_depth} if reader_byte_depth else {}
        self._virtual_speaker = VirtualSpeaker(
            env=self._env, capture=receive_audio, **speaker_format
        )
        self._receive_audio = receive_audio
''')
replace(browser, '    @property\n    def audio_reader(', '''    @property
    def capture_disabled(self) -> bool:
        return self._virtual_speaker.capture_disabled

    @property
    def audio_reader(''')
replace(browser, '                return platform_controller_type()\n',
        '                if platform_controller_type is ZoomBrowserPlatformController:\n'
        '                    return ZoomBrowserPlatformController(\n'
        '                        receive_audio=self._receive_audio,\n'
        '                        allow_transcript_notice=self._allow_zoom_transcript_notice,\n'
        '                    )\n'
        '                return platform_controller_type()\n')
replace(browser, '                logger.exception(msg)\n', '''                if action == "join":
                    # Playwright failures can expose the full Zoom URL in tracebacks.
                    logger.warning(msg)
                    if isinstance(e, (ProviderNotSupportedError, ValueError)):
                        raise
                    raise RuntimeError(msg) from None
                logger.exception(msg)
''')

session_container = 'container.py'
replace(session_container, 'import importlib\n', 'import asyncio\nimport importlib\n')
replace(session_container, 'class SessionContainer:', '''class NoTranscription:
    """No reader or speech recognition for a join-only session."""

    def __init__(self) -> None:
        self.no_speech_event = asyncio.Event()
        self.no_speech_event.set()

    async def start(self, _clock, _transcript, _event_bus) -> None:
        pass

    async def stop(self) -> None:
        pass


class SessionContainer:''')

file = ROOT / session_container
source = file.read_text()
start = source.index('            vad = await self._build(')
end = source.index('            tts = await self._build(', start)
normal_audio = '\n'.join('    ' + line if line else line for line in source[start:end].splitlines())
file.write_text(source[:start] + '            if self._settings.receive_audio:\n' + normal_audio + '\n' + source[end:])

replace(session_container, '                    "reader_byte_depth": vad.audio_format.byte_depth,\n',
        '                    "reader_byte_depth": (vad.audio_format.byte_depth if self._settings.receive_audio else None),\n')
replace(session_container, '            meeting_provider = await self._build(\n', '''            provider_args = provider_extra_args | self._settings.meeting_provider_args
            if not self._settings.receive_audio:
                if self._settings.meeting_provider != "browser":
                    raise ValueError("Join-only mode requires the browser provider")
                provider_args["receive_audio"] = False
            meeting_provider = await self._build(
''')
replace(session_container, '                provider_extra_args | self._settings.meeting_provider_args,\n',
        '                provider_args,\n')
replace(session_container, '''            transcription_controller = await self._build(
                self._settings.transcription_controller,
                "joinly.controllers.transcription",
                "TranscriptionController",
                self._settings.transcription_controller_args,
            )
''', '''            if self._settings.receive_audio:
                transcription_controller = await self._build(
                    self._settings.transcription_controller,
                    "joinly.controllers.transcription",
                    "TranscriptionController",
                    self._settings.transcription_controller_args,
                )
                transcription_controller.reader = meeting_provider.audio_reader
                transcription_controller.vad = vad
                transcription_controller.stt = stt
            else:
                transcription_controller = NoTranscription()
''')
replace(session_container, '''            transcription_controller.reader = meeting_provider.audio_reader
            transcription_controller.vad = vad
            transcription_controller.stt = stt

''', '')
replace(session_container, '                video_reader=meeting_provider.video_reader,\n', '''                video_reader=meeting_provider.video_reader,
                capture_disabled=(isinstance(transcription_controller, NoTranscription)
                                  and meeting_provider.capture_disabled),
                unmute_on_first_segment=self._settings.unmute_on_first_segment,
''')

replace('session.py', '        video_reader: VideoReader,\n',
        '        video_reader: VideoReader,\n        capture_disabled: bool = False,\n'
        '        unmute_on_first_segment: bool = True,\n')
replace('session.py', '        self._event_bus = EventBus()\n',
        '        self._event_bus = EventBus()\n        self.capture_disabled = capture_disabled\n'
        '        self._unmute_on_first_segment = unmute_on_first_segment\n')
replace('session.py', '        _unsubscribe = self._event_bus.subscribe("segment", unmute_on_start)\n',
        '        if self._unmute_on_first_segment:\n'
        '            _unsubscribe = self._event_bus.subscribe("segment", unmute_on_start)\n')

server = 'server.py'
replace(server, '@mcp.tool(\n    "join_meeting",', '''@mcp.tool("join_only_status", description="Check whether the current session discards meeting audio.")
async def join_only_status(ctx: Context) -> dict[str, bool]:
    ms: MeetingSession = ctx.request_context.lifespan_context.meeting_session
    return {"capture_disabled": ms.capture_disabled}


@mcp.tool("join_meeting_without_capture", description="Join only if meeting audio capture is disabled.")
async def join_meeting_without_capture(
    ctx: Context, meeting_url: str, participant_name: str, passcode: str | None = None,
) -> str:
    ms: MeetingSession = ctx.request_context.lifespan_context.meeting_session
    if not ms.capture_disabled:
        raise ValueError("Meeting audio capture is enabled; refusing join-only operation.")
    await ms.join_meeting(meeting_url, participant_name, passcode)
    return "Joined meeting."


@mcp.tool(
    "join_meeting",''')

zoom = 'providers/browser/platforms/zoom.py'
replace(zoom, '    def __init__(self) -> None:\n',
        '    def __init__(self, *, receive_audio: bool = True, allow_transcript_notice: bool = False) -> None:\n')
replace(zoom, '        self._state: dict[str, Any] = {}\n',
        '        self._state: dict[str, Any] = {}\n        self._receive_audio = receive_audio\n'
        '        self._allow_transcript_notice = allow_transcript_notice\n')
replace(zoom, '        await self._setup_active_speaker_observer(page)\n',
        '        if self._receive_audio:\n            await self._setup_active_speaker_observer(page)\n')
replace(zoom, '            if body != previous:\n',
        '            if self._receive_audio and body != previous:\n')
replace(zoom, '        await page.screenshot(path="/tmp/yan-zoom-join-timeout.png")\n',
        '        if self._receive_audio:\n'
        '            await page.screenshot(path="/tmp/yan-zoom-join-timeout.png")\n')
