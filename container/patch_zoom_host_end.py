"""Expose Zoom listening controls and the host-end probe on the local session."""

from pathlib import Path


def patch(root):
    def replace(path, old, new):
        file = root / path
        source = file.read_text()
        if source.count(old) != 1:
            raise ValueError(f'Unexpected upstream source in {path}: {old!r}')
        file.write_text(source.replace(old, new, 1))

    browser = 'providers/browser/meeting_provider.py'
    before = 'from joinly.providers.browser.platforms.zoom import ZoomVideoBlocked\n'
    replace(browser, before, before + 'from joinly.providers.browser.platforms.zoom_host_end import zoom_host_ended\n')
    anchor = '    async def mute(self) -> None:\n'
    replace(browser, anchor, '''    async def zoom_host_ended(self) -> bool:
        page = self._page
        if not isinstance(self._platform_controller, ZoomBrowserPlatformController):
            return False
        return await zoom_host_ended(page) and self._page is page and not page.is_closed()

    async def zoom_listen_only(self) -> None:
        async with self._action_guard("listen") as (page, controller):
            if not isinstance(controller, ZoomBrowserPlatformController) or not self._receive_audio:
                raise ValueError("Listening requires a Zoom session with audio capture authorized")
            await controller.listen_muted(page)
            self._first_audio_check.set()

''' + anchor)
    replace('session.py', anchor, '''    async def zoom_host_ended(self) -> bool:
        probe = getattr(self._meeting_provider, "zoom_host_ended", None)
        if self.capture_disabled or self._transcript is None or probe is None:
            return False
        return await probe()

    async def zoom_listen_only(self) -> bool:
        connect = getattr(self._meeting_provider, "zoom_listen_only", None)
        if self.capture_disabled or self._transcript is None or connect is None:
            return False
        await connect()
        return True

    async def zoom_finish_listening(self) -> bool:
        drain = getattr(self._transcription_controller, "drain", None)
        return await drain() if drain is not None and await self.zoom_host_ended() else False

''' + anchor)

    tool = '@mcp.tool(\n    "leave_meeting",'
    replace('server.py', tool, '''@mcp.tool(
    "zoom_host_ended",
    description="Check for Zoom's native host-ended dialog in the current meeting.",
    annotations=mcp_types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                          idempotentHint=True, openWorldHint=False),
)
async def zoom_host_ended(ctx: Context) -> dict[str, bool]:
    ms: MeetingSession = ctx.request_context.lifespan_context.meeting_session
    return {"ended": await ms.zoom_host_ended()}


@mcp.tool("zoom_listen_only", description="Connect Zoom computer audio with the microphone muted.")
async def zoom_listen_only(ctx: Context) -> dict[str, bool]:
    ms: MeetingSession = ctx.request_context.lifespan_context.meeting_session
    return {"listening": await ms.zoom_listen_only()}


@mcp.tool("zoom_finish_listening", description="Finish decoding buffered speech after Zoom's host ends the meeting.")
async def zoom_finish_listening(ctx: Context) -> dict[str, bool]:
    ms: MeetingSession = ctx.request_context.lifespan_context.meeting_session
    return {"drained": await ms.zoom_finish_listening()}


''' + tool)
    replace('server.py', '    return JSONResponse({"status": "healthy"})',
            '    return JSONResponse({"status": "healthy", "zoom_host_end_probe": True, "zoom_listen_only": True, "zoom_sign_in_gate": True, "zoom_invite_landing": True})')


if __name__ == '__main__':
    patch(Path('/app/.venv/lib/python3.12/site-packages/joinly'))
