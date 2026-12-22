"""Wait for the actual Zoom meeting, including host-start and admission screens."""
from pathlib import Path

path = Path('/app/.venv/lib/python3.12/site-packages/joinly/providers/browser/platforms/zoom.py')
source = path.read_text()
start = source.index('    async def _check_joined(')
end = source.index('    async def _activate_controls(', start)
replacement = '''    async def _check_joined(
        self, page: Page, timeout: float = 240, *, start_with_video: bool = False
    ) -> bool:
        # A waiting room or an unstarted meeting is not a joined meeting.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        previous = None
        ready_samples = 0
        video_requested = False
        leave = page.get_by_role("button", name=_LEAVE_MEETING).first
        audio = page.get_by_role("button", name=JOIN_AUDIO).or_(page.get_by_role(
            "button", name=UNMUTE_MICROPHONE
        )).or_(page.get_by_role("button", name=MUTE_MICROPHONE)).first
        while loop.time() < deadline:
            if page.is_closed():
                return False
            if _zoom_requires_sign_in(page.url):
                raise ValueError(_SIGN_IN_REQUIRED)
            body = await page.locator("body").inner_text(timeout=5000)
            lower = body.lower()
            visible_leave = await leave.is_visible() and await leave.is_enabled()
            if not visible_leave and _AUTOMATED_JOIN_DENIAL.search(" ".join(body.split())):
                raise ValueError(_AUTOMATED_JOIN_BLOCKED)
            if body != previous:
                Path("/tmp/yan-zoom-current-state.txt").write_text(body)
                previous = body
            if not visible_leave and _zoom_requires_sign_in(page.url, body):
                raise ValueError(_SIGN_IN_REQUIRED)
            waiting = any(text in lower for text in (
                "waiting for the host to start",
                "the host will let you in",
                "we've let them know you're here",
                "waiting to be admitted",
                "please wait for the host",
                "you are in the waiting room",
                "you have been placed in the waiting room",
            ))
            if any(text in lower for text in ("the host has ended this meeting", "this meeting has ended")):
                raise ValueError("The Zoom meeting has ended.")
            admitted = not waiting and visible_leave
            if start_with_video and admitted and not video_requested:
                video_requested = await self._try_start_video_on_entry(page)
            if admitted and await audio.is_visible() and await audio.is_enabled():
                ready_samples += 1
                if ready_samples == 3:
                    return True
            else:
                ready_samples = 0
            await page.wait_for_timeout(500)
        await page.screenshot(path="/tmp/yan-zoom-join-timeout.png")
        return False

'''
if 'from pathlib import Path' not in source:
    source = source.replace('import re\n', 'import re\nfrom pathlib import Path\n', 1)
    start = source.index('    async def _check_joined(')
    end = source.index('    async def _activate_controls(', start)
path.write_text(source[:start] + replacement + source[end:])

source = path.read_text()
old = 'from pathlib import Path\n'
source = source.replace(old, old + '''from joinly.providers.browser.platforms.zoom_audio import (
    JOIN_AUDIO, MUTE_MICROPHONE, UNMUTE_MICROPHONE, ensure_listening, ensure_unmuted,
)
''', 1)
start = source.index('    async def unmute(')
end = source.index('    async def share_screen(', start)
source = source[:start] + '''    async def listen_muted(self, page: Page) -> None:
        """Connect computer audio and keep the Zoom microphone muted."""
        await self._activate_controls(page)
        await ensure_listening(page, allow_transcript_notice=self._allow_transcript_notice)

    async def unmute(self, page: Page) -> None:
        """Wait for our toolbar, confirm our own dialog and verify the mic state."""
        await self._activate_controls(page)
        await ensure_unmuted(page, allow_transcript_notice=self._allow_transcript_notice)

''' + source[end:]
path.write_text(source)
