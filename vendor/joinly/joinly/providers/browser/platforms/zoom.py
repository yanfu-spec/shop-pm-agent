import asyncio
import contextlib
import logging
import re
from typing import Any, ClassVar
from urllib.parse import urljoin, urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from joinly.providers.browser.platforms.base import BaseBrowserPlatformController
from joinly.settings import get_settings
from joinly.types import (
    MeetingChatHistory,
    MeetingChatMessage,
    MeetingParticipant,
    ProviderNotSupportedError,
)

logger = logging.getLogger(__name__)

_TIME_RX = re.compile(r"^\d{1,2}:\d{2}(?:\s*[AP]M)?$", re.IGNORECASE)
_MAX_MESSAGE_LENGTH = 1024
_START_VIDEO = re.compile(r"^(?:start (?:my )?video|开启(?:我的)?视频)(?:\s*\([^)]*\))?$", re.I)
_STOP_VIDEO = re.compile(r"^(?:stop (?:my )?video|停止(?:我的)?视频)(?:\s*\([^)]*\))?$", re.I)
_JOIN_VIDEO_PREVIEW = ".container-preview, .media-preview-container"
_LEAVE_MEETING = re.compile(r"^leave(?: meeting)?(?: ?\([^)]*\))?$", re.I)
_SIGN_IN_REQUIRED = 'ZOOM_SIGN_IN_REQUIRED'
_AUTOMATED_JOIN_BLOCKED = 'ZOOM_AUTOMATED_JOIN_BLOCKED'
_AUTOMATED_JOIN_DENIAL = re.compile(
    r"\bautomated bots (?:are not|aren['’]t) allowed to join (?:this|the) meeting\b", re.I,
)
_SIGN_IN_ROUTES = {'/signin', '/sign-in', '/sso', '/web/login', '/wc/signin'}
_INVITE_PATH = re.compile(r'/j/([0-9]{1,20})/?')
_WEB_JOIN_PATH = re.compile(r'/wc/(?:join/([0-9]{1,20})|([0-9]{1,20})/join)/?')
_BROWSER_JOIN = re.compile(r'^(?:join (?:from|via) (?:(?:your|a|the) )?browser|通过浏览器加入|從瀏覽器加入|从浏览器加入)$', re.I)
_CONTINUE_WITHOUT_DEVICES = re.compile(
    r'^(?:continue without (?:your )?(?:microphone|mic|camera)(?: and (?:your )?(?:microphone|mic|camera))?'
    r'|在没有麦克风和摄像头的情况下继续|在沒有麥克風和攝影機的情況下繼續)$', re.I)
_JOIN_BUTTON = re.compile(r'^(?:join(?: meeting)?|加入(?:会议|會議)?)$', re.I)
_HOST_VIDEO_RESTRICTION = re.compile(
    r"(?<![\w-])(?:the )?host (?:has )?(?:"
    r"(?:stopped|disabled|turned off) (?:your videos?|(?:all )?participants['’] videos?|"
    r"video for (?:all )?participants)|"
    r"(?:prevented|blocked|disabled|prohibited|stopped) (?:you|(?:all )?participants) "
    r"from starting (?:your |their )?videos?|"
    r"(?:does not allow|doesn['’]t allow|is not allowing) (?:you|(?:all )?participants) "
    r"to start (?:your |their )?videos?)\b|"
    r"(?:you|participants) (?:cannot|can['’]t) start (?:your |their )?videos? because "
    r"(?:the )?host (?:has )?disabled (?:it|video|your video|their video)\b|"
    r"主持人(?:已)?(?:停止|关闭|關閉)(?:了)?(?:你|您|所有参[会會]者)的(?:视频|視訊|視頻)|"
    r"主持人(?:已)?禁止(?:你|您|(?:所有)?参[会會]者)(?:开[启啟]|開啟|启动|啟動)"
    r"(?:自己的)?(?:视频|視訊|視頻)",
    re.I,
)
_MEETING_VIDEO_UNAVAILABLE = re.compile(
    r"^(?:the host has ended this meeting|this meeting has (?:ended|been ended by (?:the )?host)|"
    r"waiting for the host to start|please wait for the host|we['’]ve let them know you['’]re here|"
    r"you (?:are in|have been placed in) the waiting room|主持人已结束(?:此)?会议|请等待主持人)"
    r"(?=\s|[.!。]|$)",
    re.I,
)
# Observe brief Zoom notices even when the next avatar status check is several seconds away.
_OBSERVE_HOST_VIDEO_POLICY = r"""pattern => {
    if (!window.__joinlyHostStoppedVideo) {
        const restriction = new RegExp(pattern, 'i');
        const noticeSelector = '[role="alert"], [role="alertdialog"], [role="dialog"], dialog[open], .zm-notification';
        let hostStoppedVideo = false;
        const observe = () => {
            for (const notice of document.querySelectorAll(noticeSelector)) {
                if (notice.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) &&
                    !notice.closest('[aria-hidden="true"]') && restriction.test(notice.innerText)) {
                    hostStoppedVideo = true;
                    clearInterval(timer);
                    break;
                }
            }
            return hostStoppedVideo;
        };
        const timer = setInterval(observe, 250);
        window.__joinlyHostStoppedVideo = () => hostStoppedVideo || observe();
    }
    return window.__joinlyHostStoppedVideo();
}"""


class ZoomVideoBlocked(RuntimeError):
    """Zoom currently prevents this participant from starting their own video."""


def _zoom_requires_sign_in(url: str, visible_text: str = '') -> bool:
    address = urlparse(url)
    host = address.hostname or ''
    if address.scheme != 'https' or not any(host == domain or host.endswith('.' + domain)
                                             for domain in ('zoom.us', 'zoom.com')):
        return False
    if address.path.rstrip('/').lower() in _SIGN_IN_ROUTES:
        return True
    text = ' '.join(visible_text.casefold().split())
    return ('the host requires participants to be signed in' in text
            or re.search(r'\bsign in to join (?:this|the) meeting\b', text) is not None
            or 'only authenticated users can join' in text
            or ('sign in' in text and 'sign up free' in text
                and 'or sign in with' in text and 'sso' in text))


def _zoom_meeting_page(url: str) -> tuple[str, str] | None:
    address = urlparse(url)
    host = address.hostname or ''
    if (address.scheme != 'https' or not (host == 'zoom.us' or host.endswith('.zoom.us'))
            or address.username is not None or address.port not in (None, 443)):
        return None
    if invite := _INVITE_PATH.fullmatch(address.path):
        return 'invite', invite[1]
    if web := _WEB_JOIN_PATH.fullmatch(address.path):
        return 'web', web[1] or web[2]
    return None


def _video_buttons(
    controls: Locator | Page, *, include_hidden: bool = False
) -> tuple[Locator, Locator]:
    return (
        controls.get_by_role("button", name=_START_VIDEO, include_hidden=include_hidden).filter(visible=True),
        controls.get_by_role("button", name=_STOP_VIDEO, include_hidden=include_hidden).filter(visible=True),
    )


class ZoomBrowserPlatformController(BaseBrowserPlatformController):
    """Controller for managing Zoom browser meetings."""

    url_pattern: ClassVar[re.Pattern[str]] = re.compile(
        r"^(?:https?://)?(?:[a-z0-9-]+\.)?zoom\.us/"
    )

    def __init__(self) -> None:
        """Initialize the Zoom browser platform controller."""
        self._state: dict[str, Any] = {}
        self._host_stopped_video = False

    @property
    def active_speaker(self) -> str | None:
        """Get the name of the active speaker in the Zoom meeting."""
        return self._state.get("active_speaker")

    async def join(  # noqa: C901, PLR0912
        self,
        page: Page,
        url: str,
        name: str,
        passcode: str | None = None,
        *,
        start_with_video: bool = False,
    ) -> None:
        """Join the Zoom meeting.

        Args:
            page: The Playwright page instance.
            url: The URL of the Zoom meeting.
            name: The name of the participant.
            passcode: The passcode for the meeting (if required).
            start_with_video: Turn on the installed virtual avatar as early as Zoom allows.
        """
        self._host_stopped_video = False
        name_field = page.locator('#input-for-name, #inputname')
        await self._open_web_join(page, url, name_field)
        if await page.get_by_text("invalid").is_visible():
            msg = "Meeting link is invalid."
            raise ValueError(msg)

        async def _click_task(page: Page, text: str) -> None:
            await page.locator("button", has_text=text).first.click(timeout=0)

        pre_tasks = [
            asyncio.create_task(_click_task(page, t))
            for t in ["accept cookies"]
        ]

        try:
            await name_field.fill(name, timeout=3000)

            passcode_field = page.locator("#input-for-pwd, input[type='password']")
            if await passcode_field.is_visible():
                if passcode is not None:
                    await passcode_field.fill(passcode, timeout=1000)
                else:
                    msg = "Passcode is required but not provided."
                    raise ValueError(msg)

            if start_with_video:
                await self._prepare_video_preview(page)

            join_btn = page.get_by_role('button', name=_JOIN_BUTTON).first
            await join_btn.click(timeout=1000)

            await self._wait_for_join_attempt(page, timeout=2000, early_video=start_with_video)
            if await name_field.is_visible() and await join_btn.is_visible():
                with contextlib.suppress(Exception):
                    await join_btn.click(timeout=1000)

            await self._wait_for_join_attempt(page, timeout=1000, early_video=start_with_video)
            if await page.get_by_text("incorrect password").is_visible():
                raise ValueError('Incorrect passcode provided.')
        finally:
            for task in pre_tasks:
                if not task.done():
                    task.cancel()

        if not await self._check_joined(page, start_with_video=start_with_video):
            msg = "Join check failed: Failed to join the Zoom meeting."
            raise RuntimeError(msg)

        await self._setup_active_speaker_observer(page)

    @staticmethod
    async def _open_web_join(page: Page, url: str, name_field: Locator) -> None:
        """Open the same-host web client, preserving the invitation's access parameters."""
        invitation = _zoom_meeting_page(url)
        if invitation is None:
            raise ValueError('Expected an HTTPS Zoom meeting invitation.')
        kind, meeting_number = invitation
        target = urlparse(url)._replace(path=f'/wc/join/{meeting_number}').geturl() if kind == 'invite' else url
        await page.goto(target, wait_until='domcontentloaded', timeout=25000)
        browser_entry = page.get_by_role('button', name=_BROWSER_JOIN).or_(
            page.get_by_role('link', name=_BROWSER_JOIN)).filter(visible=True).first
        skip_devices = page.get_by_role('button', name=_CONTINUE_WITHOUT_DEVICES).filter(visible=True).first
        clicked_entry = False
        skips = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20
        while loop.time() < deadline:
            if _zoom_requires_sign_in(page.url):
                raise ValueError(_SIGN_IN_REQUIRED)
            location = _zoom_meeting_page(page.url)
            if location is None or location[1] != meeting_number:
                raise ValueError('Zoom navigation did not stay on the authorized meeting.')
            if await name_field.is_visible():
                return
            if location[0] == 'invite' and not clicked_entry and await browser_entry.is_visible():
                href = await browser_entry.get_attribute('href')
                if href and href != '#' and _zoom_meeting_page(urljoin(page.url, href)) != ('web', meeting_number):
                    raise ValueError('Zoom browser entry did not target the authorized meeting.')
                await browser_entry.click(timeout=3000)
                clicked_entry = True
            elif location[0] == 'web' and skips < 2 and await skip_devices.is_visible():
                await skip_devices.click(timeout=3000)
                skips += 1
            await page.wait_for_timeout(200)
        body = await page.locator('body').inner_text(timeout=2000)
        if _AUTOMATED_JOIN_DENIAL.search(' '.join(body.split())):
            raise ValueError(_AUTOMATED_JOIN_BLOCKED)
        if _zoom_requires_sign_in(page.url, body):
            raise ValueError(_SIGN_IN_REQUIRED)
        raise ValueError('Zoom did not show a guest browser entry form.')

    async def _prepare_video_preview(self, page: Page) -> None:
        """Select the local virtual camera on the Zoom join form when available."""
        preview = page.locator(_JOIN_VIDEO_PREVIEW)
        if not await preview.count():
            return
        start, stop = _video_buttons(preview)
        with contextlib.suppress(PlaywrightError):
            await start.or_(stop).first.wait_for(state="visible", timeout=400)
            if await stop.count() == 0 and await start.count() == 1:
                await start.click(timeout=500)
                await stop.first.wait_for(state="visible", timeout=750)
                logger.info("Zoom confirmed the virtual camera on the join preview.")

    @staticmethod
    async def _wait_for_join_attempt(page: Page, *, timeout: int, early_video: bool) -> None:
        if not early_video:
            await page.wait_for_timeout(timeout)
            return
        # The form can disappear while Zoom validates the passcode. Keep the retry
        # window until a meeting toolbar is actually available.
        leave = page.locator("#wc-footer").get_by_role(
            "button", name=_LEAVE_MEETING, include_hidden=True
        ).filter(visible=True)
        with contextlib.suppress(PlaywrightTimeoutError):
            await leave.first.wait_for(state="visible", timeout=timeout)

    async def leave(self, page: Page) -> None:
        """Leave the Zoom meeting using the icon-based button."""
        await self._activate_controls(page)

        leave_btn = page.get_by_role("button", name=re.compile(r"leave", re.IGNORECASE))
        if not await leave_btn.is_visible():
            msg = "Leave button not found or not visible."
            raise RuntimeError(msg)
        await leave_btn.click(timeout=1000)

        leave_btn_confirm = page.locator("button", has_text="leave meeting").first
        if not await leave_btn_confirm.is_visible():
            with contextlib.suppress(Exception):
                await leave_btn.click(timeout=1000)

        if not await leave_btn_confirm.is_visible():
            msg = "Leave meeting confirmation button not found or not visible."
            raise RuntimeError(msg)
        await leave_btn_confirm.click(timeout=1000)
        await page.wait_for_timeout(500)

    async def send_chat_message(self, page: Page, message: str) -> None:
        """Send a chat message in Zoom."""
        if len(message) > _MAX_MESSAGE_LENGTH:
            msg = (
                f"Message exceeds the maximum length of {_MAX_MESSAGE_LENGTH} "
                f"characters, got {len(message)}."
            )
            raise ValueError(msg)

        await self._open_chat(page)

        chat_input = page.locator("div[contenteditable='true']")
        if not await chat_input.is_visible():
            msg = "Chat input not found or not visible."
            raise RuntimeError(msg)
        await chat_input.click(timeout=1000)
        await page.wait_for_timeout(200)
        await chat_input.fill(message)
        await page.wait_for_timeout(500)
        await page.keyboard.press("Enter")

    async def get_chat_history(self, page: Page) -> MeetingChatHistory:
        """Return a Zoom in-meeting chat history.

        Args:
            page: The Playwright page instance.

        Returns:
            MeetingChatHistory: The chat history of the meeting.
        """
        await self._open_chat(page)

        messages: list[MeetingChatMessage] = []

        panel = page.locator('div[role="application"][aria-label="Chat Message List"]')
        rows = await panel.locator('[role="row"][aria-label]').all()

        for row in rows:
            aria = await row.get_attribute("aria-label") or ""
            parts = [p.strip() for p in aria.split(",")]

            sender: str | None = None
            ts: str | None = None

            if parts and len(parts) >= 3:  # noqa: PLR2004
                first = parts[0]
                sender = (
                    (first.split(" to ")[0].strip() or None)
                    if " to " in first
                    else (first or None)
                )

                raw_time = re.sub(r"[\u00A0\u202F]", "", parts[1]).strip()
                if _TIME_RX.fullmatch(raw_time):
                    ts = raw_time

                text = ",".join(parts[2:]).strip()

                if text:
                    messages.append(
                        MeetingChatMessage(text=text, timestamp=ts, sender=sender)
                    )

        return MeetingChatHistory(messages=messages)

    async def get_participants(self, page: Page) -> list[MeetingParticipant]:
        """Get the list of participants in the Zoom meeting.

        Args:
            page: The Playwright page instance.

        Returns:
            list[MeetingParticipant]: A list of participants in the meeting.
        """
        participants_list = page.locator(
            'div[role="list"][aria-label^="participants" i]'
        )
        is_participant_list_visible = await participants_list.is_visible()

        participants_button = page.get_by_role(
            "button", name=re.compile(r"participants", re.IGNORECASE)
        )
        if not is_participant_list_visible:
            await self._activate_controls(page)
            if not await participants_button.is_visible():
                msg = "Participants button not found or not visible."
                raise RuntimeError(msg)
            await participants_button.click(timeout=1000)
            if not await participants_list.is_visible():
                with contextlib.suppress(Exception):
                    await participants_button.click(timeout=1000)
                await page.wait_for_timeout(1000)

        participants: list[MeetingParticipant] = []
        for item in await participants_list.locator("div.participants-li").all():
            if aria_label := await item.get_attribute("aria-label"):
                labels = aria_label.split(",")
                name = labels[0].strip()
                infos = labels[1:] if len(labels) > 1 else []
                participants.append(MeetingParticipant(name=name, infos=infos))

        await participants_button.click(timeout=1000)

        return participants

    async def mute(self, page: Page) -> None:
        """Mute the microphone in Zoom."""
        await self._activate_controls(page)

        mute_btn = page.get_by_role("button", name="mute my microphone")
        if await mute_btn.is_visible():
            await mute_btn.click(timeout=1000)
        elif not await page.get_by_role(
            "button", name="unmute my microphone"
        ).is_visible():
            msg = "Mute button not found or not visible."
            raise RuntimeError(msg)

    async def start_video(self, page: Page, *, restart: bool = False) -> None:
        """Enable our own video and confirm the resulting toolbar state."""
        footer = page.locator("#wc-footer")
        has_footer = bool(await footer.count())
        controls = footer if has_footer else page
        # Zoom can hide the toolbar from accessibility while its buttons are still rendered.
        # Finding those buttons keeps state checks accurate and still uses the regular click hit test.
        starts, stops = _video_buttons(controls, include_hidden=has_footer)
        start, stop = starts.first, stops.first
        blocked, inactive = self._video_policy_notices(page)
        await self._check_video_policy(page, blocked, inactive)
        if not restart and await stop.is_visible():
            return

        await self._activate_controls(page)
        try:
            unavailable = blocked.or_(inactive)
            await start.or_(stop).or_(unavailable).first.wait_for(state="visible", timeout=2000)
            await self._check_video_policy(page, blocked, inactive)
            if await stop.is_visible():
                if not restart:
                    return
                await stop.click(timeout=1500)
                await start.or_(unavailable).first.wait_for(state="visible", timeout=1500)
                await self._check_video_policy(page, blocked, inactive)
            if not await start.is_enabled(timeout=1000):
                raise RuntimeError("Zoom's Start Video control is temporarily disabled.")
            await start.click(timeout=2000)
            await stop.or_(unavailable).first.wait_for(state="visible", timeout=4000)
            await self._check_video_policy(page, blocked, inactive)
        except PlaywrightTimeoutError as exc:
            await self._check_video_policy(page, blocked, inactive)
            msg = "Zoom did not confirm that our video started."
            raise RuntimeError(msg) from exc

    @staticmethod
    def _video_policy_notices(page: Page) -> tuple[Locator, Locator]:
        alerts = page.get_by_role("alert").or_(page.get_by_role("alertdialog")).or_(page.get_by_role("dialog"))
        blocked = alerts.filter(has_text=_HOST_VIDEO_RESTRICTION, visible=True).first
        inactive = alerts.filter(has_text=_MEETING_VIDEO_UNAVAILABLE, visible=True).or_(
            page.get_by_role("heading", name=_MEETING_VIDEO_UNAVAILABLE).filter(visible=True)
        ).first
        return blocked, inactive

    async def _try_start_video_on_entry(self, page: Page) -> bool:
        """Request video after admission without waiting for audio or dismissing notices."""
        start, stop = _video_buttons(page.locator("#wc-footer"), include_hidden=True)
        try:
            await self._check_video_policy(page, *self._video_policy_notices(page))
            if await stop.first.is_visible():
                return True
            if await start.count() == 1:
                await start.click(timeout=350)
                logger.info("Requested virtual avatar video on entry.")
                return True
        except ZoomVideoBlocked:
            return True  # The explicit restriction is latched for the rest of the meeting.
        except (PlaywrightError, RuntimeError):
            pass
        return False

    async def _check_video_policy(self, page: Page, blocked: Locator, inactive: Locator) -> None:
        if not self._host_stopped_video:
            self._host_stopped_video = await page.evaluate(
                _OBSERVE_HOST_VIDEO_POLICY, _HOST_VIDEO_RESTRICTION.pattern
            ) or await blocked.is_visible()
        if self._host_stopped_video:
            raise ZoomVideoBlocked("Zoom reports that the host stopped or disabled our video.")
        if await inactive.is_visible():
            raise RuntimeError("Zoom has not confirmed that the meeting is active.")

    async def unmute(self, page: Page) -> None:
        """Unmute the microphone in Zoom."""
        await self._activate_controls(page)

        unmute_btn = page.get_by_role("button", name="unmute my microphone")
        if await unmute_btn.is_visible():
            await unmute_btn.click(timeout=1000)
            if await unmute_btn.is_visible():
                with contextlib.suppress(Exception):
                    await unmute_btn.click(timeout=1000)
        elif not await page.get_by_role("button", name="mute my microphone").is_visible(
            timeout=1000
        ):
            msg = "Unmute button not found or not visible."
            raise RuntimeError(msg)

    async def share_screen(self, page: Page) -> None:
        """Start sharing screen in the Zoom meeting.

        Args:
            page: The Playwright page instance.
        """
        # Zoom screen sharing is not yet working reliably.
        msg = "Screen sharing is not yet supported for Zoom."
        raise ProviderNotSupportedError(msg)
        # --- unreachable: kept for when Zoom support is fixed ---
        await self._activate_controls(page)

        share_btn = page.get_by_role(
            "button", name=re.compile(r"share screen", re.IGNORECASE)
        )
        if not await share_btn.is_visible():
            msg = "Share Screen button not found or not visible."
            raise RuntimeError(msg)
        await share_btn.click(timeout=2000)
        await page.wait_for_timeout(1000)

    async def stop_sharing(self, page: Page) -> None:
        """Stop sharing screen in the Zoom meeting.

        Args:
            page: The Playwright page instance.
        """
        msg = "Screen sharing is not yet supported for Zoom."
        raise ProviderNotSupportedError(msg)
        # --- unreachable: kept for when Zoom support is fixed ---
        await self._activate_controls(page)

        stop_btn = page.get_by_role(
            "button", name=re.compile(r"stop shar", re.IGNORECASE)
        )
        if not await stop_btn.is_visible():
            msg = "Stop Share button not found or not visible."
            raise RuntimeError(msg)
        await stop_btn.click(timeout=2000)
        await page.wait_for_timeout(500)

    async def _check_joined(
        self, page: Page, timeout: float = 10, *, start_with_video: bool = False
    ) -> bool:  # noqa: ASYNC109
        """Check if the Zoom meeting has been joined successfully.

        Args:
            page: The Playwright page instance.
            timeout: The timeout in seconds for checking the join status.

        Returns:
            bool: True if joined, False otherwise.
        """
        locators = [
            page.locator("span >> text=/joining/i"),
            page.locator("span >> text=/we've let them know you're here/i"),
            page.get_by_role("button", name=re.compile(r"leave", re.IGNORECASE)),
        ]

        tasks = [
            asyncio.create_task(loc.wait_for(state="visible", timeout=0))
            for loc in locators
        ]

        try:
            done, _ = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED, timeout=timeout
            )
            if start_with_video and tasks[-1] in done and tasks[-1].exception() is None:
                await self._try_start_video_on_entry(page)
            return any(not task.exception() for task in done)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()

    async def _activate_controls(self, page: Page) -> None:
        """Activate control bar."""
        x, y = await page.evaluate("() => [innerWidth / 2, Math.max(0, innerHeight - 24)]")
        await page.mouse.move(x, y)
        await page.wait_for_timeout(100)

    async def _open_chat(self, page: Page) -> None:
        """Open the chat in the Zoom meeting."""
        chat_input = page.locator("div[contenteditable='true']")
        is_chat_visible = await chat_input.is_visible()

        if not is_chat_visible:
            await self._activate_controls(page)
            chat_button = page.get_by_role(
                "button", name=re.compile(r"chat panel", re.IGNORECASE)
            )
            if not await chat_button.is_visible():
                msg = "Chat button not found or not visible."
                raise RuntimeError(msg)
            await chat_button.click(timeout=1000)
            if not await chat_input.is_visible():
                with contextlib.suppress(Exception):
                    await chat_button.click(timeout=1000)
                await page.wait_for_timeout(1000)

    async def _setup_active_speaker_observer(self, page: Page) -> None:
        """Setup the active speaker observer for Zoom."""
        await page.expose_binding(
            "report",
            lambda _, name: self._state.update({"active_speaker": name}),
        )
        await page.evaluate(
            """
            (nameArg) => {
                const emit = n => window.report(n);
                const find = () => {
                    const selectors = [
                        'div.speaker-active-container__video-frame span',
                        'div.speaker-bar-container__video-frame--active span',
                        'div.speaker-bar-container__video-frame span',
                    ];

                    const name = selectors
                        .flatMap(sel => Array.from(document.querySelectorAll(sel)))
                        .map(el => el?.textContent?.trim())
                        .find(text => text && text.length > 0 && text !== nameArg);
                    return name || null;
                };

                let last = null, cur;
                new MutationObserver(() => {
                    cur = find();
                    if (cur !== last) { last = cur; emit(cur); }
                }).observe(
                    document,
                    {
                        subtree: true,
                        childList: true,
                        attributes: true,
                        attributeFilter: ['class']
                    }
                );
                emit(find());
            }
            """,
            get_settings().name,
        )
