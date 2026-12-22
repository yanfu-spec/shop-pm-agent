"""Connect Zoom computer audio and verify the requested microphone state."""
import asyncio
import logging
import re

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

logger = logging.getLogger(__name__)


def _audio_label(label):
    return re.compile(rf'^{label}(?:\s*\([^)]*\))?$', re.IGNORECASE)


JOIN_AUDIO = _audio_label('join audio')
JOIN_COMPUTER_AUDIO = _audio_label(r'join (?:audio by computer|(?:with )?computer audio)')
MUTE_MICROPHONE = _audio_label(r'mute (?:(?:my|your) )?(?:microphone|mic)')
UNMUTE_MICROPHONE = _audio_label(r'unmute (?:(?:my|your) )?(?:microphone|mic)')
SELF_AUDIO_NOTICE = re.compile(
    r"\b(?:your (?:audio|microphone|mic)|computer audio|"
    r"you (?:are|were|have been) (?:muted|unmuted)|you(?:'re|’re) (?:muted|unmuted)|"
    r"(?:un)?mute yourself)\b",
    re.IGNORECASE,
)
OTHER_NOTICE = re.compile(
    r'\b(?:co.?host|host|record(?:s|ed|ing|ings)?|transcrib\w*|transcription|'
    r'consent|permission\w*|authori[sz]\w*|privacy|terms|shar(?:e|es|ed|ing)|'
    r'account|sign[ -]?in|caption\w*|agreement|disclaimer)\b',
    re.IGNORECASE,
)
ZOOM_TRANSCRIPT_NOTICE = re.compile(
    r'\bthis meeting is being transcribed and zoom ai(?: companion)? is on\b', re.IGNORECASE
)
ZOOM_TRANSCRIPT_ACCESS = re.compile(r'\bwith access to the transcript may\b', re.IGNORECASE)
AUDIO_NOTICE_DISMISS = re.compile(r'^(?:OK|Got it)$', re.IGNORECASE)


async def _acknowledge_notice(dialog, button_name='OK'):
    button = dialog.get_by_role('button', name=button_name, exact=True).first
    if (await button.is_visible() and await button.is_enabled()
            and await dialog.get_by_role('button').count() == 1):
        await button.click(timeout=1500)
        return True
    return False


async def _footer_unmuted_under_passive_overlay(button, dialogs):
    if not await button.is_visible():
        return False
    try:
        label = await button.get_attribute('aria-label', timeout=400)
        if not MUTE_MICROPHONE.fullmatch(label or '') or not await button.is_enabled(timeout=400):
            return False
    except PlaywrightTimeoutError:
        return False
    blocking = await dialogs.evaluate_all('''dialogs => dialogs.some(dialog => {
        const controls = 'button, [role="button"], a[href], [role="link"], input, select, textarea, summary, [tabindex]:not([tabindex="-1"]), [contenteditable="true"]';
        return getComputedStyle(dialog).pointerEvents !== 'none'
            || [...dialog.querySelectorAll(controls)].some(control =>
                control.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}));
    })''')
    if blocking:
        return False
    try:
        # A presentational descendant can accept pointers elsewhere on the page.
        # Check the actual microphone location instead of treating that as a block.
        return await button.evaluate('''element => {
            const {left, top, width, height} = element.getBoundingClientRect();
            const hit = document.elementFromPoint(left + width / 2, top + height / 2);
            return element === hit || element.contains(hit);
        }''', timeout=400)
    except PlaywrightTimeoutError:
        return False


async def ensure_listening(page, *, timeout=12, allow_transcript_notice=False):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    footer = page.locator('#wc-footer')
    controls = footer if await footer.count() else page
    join = controls.get_by_role('button', name=JOIN_AUDIO).first
    computer = page.get_by_role('button', name=JOIN_COMPUTER_AUDIO).first
    microphone_on = controls.get_by_role('button', name=MUTE_MICROPHONE).first
    microphone_off = controls.get_by_role('button', name=UNMUTE_MICROPHONE).first
    stay_muted = page.get_by_role('button', name='Stay Muted', exact=True).first
    known_notice = (page.get_by_role('dialog', include_hidden=True)
                    .filter(has_text=ZOOM_TRANSCRIPT_NOTICE).filter(has_text=ZOOM_TRANSCRIPT_ACCESS)
                    .filter(visible=True).first)
    blocking = page.locator('dialog[open], [aria-modal="true"], [role="alertdialog"]').filter(visible=True)
    opened = connected = kept_muted = muted = acknowledged = False
    while loop.time() < deadline:
        if await known_notice.is_visible():
            if allow_transcript_notice is not True:
                raise RuntimeError('Zoom transcription notice requires authorization for this meeting')
            if not acknowledged:
                acknowledged = await _acknowledge_notice(known_notice)
        elif not kept_muted and await stay_muted.is_visible() and await stay_muted.is_enabled():
            await stay_muted.click(timeout=1500)
            kept_muted = True
        elif not connected and await computer.is_visible() and await computer.is_enabled():
            await computer.click(timeout=1500)
            connected = True
        elif not opened and not connected and await join.is_visible() and await join.is_enabled():
            await join.click(timeout=1500)
            opened = True
        elif not await blocking.count():
            if await microphone_off.is_visible() and not await join.is_visible():
                return
            if not muted and await microphone_on.is_visible() and await microphone_on.is_enabled():
                await microphone_on.click(timeout=1500)
                muted = True
        await page.wait_for_timeout(250)
    raise RuntimeError('Zoom did not confirm connected computer audio with the microphone muted')


async def ensure_unmuted(page, *, timeout=12, allow_transcript_notice=False):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    opened_audio = False
    joined_computer_audio = False
    confirmed = False
    audio_notice_acknowledged = False
    transcript_notice_acknowledged = False
    toolbar_attempts = 0
    next_attempt_at = 0.0
    active_since = None
    footer = page.locator('#wc-footer')
    controls = footer if await footer.count() else page
    join = controls.get_by_role('button', name=JOIN_AUDIO).first
    computer = page.get_by_role('button', name=JOIN_COMPUTER_AUDIO).first
    toolbar = controls.get_by_role('button', name=UNMUTE_MICROPHONE).first
    active = controls.get_by_role('button', name=MUTE_MICROPHONE).first
    raw_footer_active = footer.get_by_role(
        'button', name=MUTE_MICROPHONE, include_hidden=True
    ).first
    stay = page.get_by_role('button', name='Stay Muted', exact=True).first
    unmute_dialog = page.get_by_role('dialog').filter(has=stay)
    confirm = unmute_dialog.get_by_role('button', name='Unmute', exact=True).or_(
        stay.locator('..').get_by_role('button', name='Unmute', exact=True))
    audio_notice = page.get_by_role('dialog').filter(
        has_text=SELF_AUDIO_NOTICE, has_not_text=OTHER_NOTICE
    ).first
    transcript_notice = (page.get_by_role('dialog').filter(has_text=ZOOM_TRANSCRIPT_NOTICE)
                         .filter(has_text=ZOOM_TRANSCRIPT_ACCESS).first)
    visible_transcript_notice = (page.get_by_role('dialog', include_hidden=True)
                                 .filter(has_text=ZOOM_TRANSCRIPT_NOTICE)
                                 .filter(has_text=ZOOM_TRANSCRIPT_ACCESS)
                                 .filter(visible=True).first)
    blocking_dialogs = page.locator('dialog[open], [aria-modal="true"], [role="alertdialog"]').filter(visible=True)
    all_visible_dialogs = blocking_dialogs.or_(page.locator('[role="dialog"]').filter(visible=True))
    while (now := loop.time()) < deadline:
        if await visible_transcript_notice.is_visible():
            active_since = None
            if (allow_transcript_notice is True and not transcript_notice_acknowledged
                    and await _acknowledge_notice(transcript_notice)):
                transcript_notice_acknowledged = True
                next_attempt_at = max(next_attempt_at, loop.time() + 0.45)
                logger.info('Acknowledged the authorized Zoom transcript notice.')
            await page.wait_for_timeout(250)
            continue
        normal_ready = (await active.is_visible() and await active.is_enabled()
                        and not await blocking_dialogs.count())
        raw_ready = (not normal_ready and await _footer_unmuted_under_passive_overlay(
            raw_footer_active, all_visible_dialogs))
        if normal_ready or raw_ready:
            if active_since is None:
                active_since = now
            elif now - active_since >= 0.25:
                if raw_ready:
                    logger.debug('Verified the Zoom microphone state through a passive overlay.')
                logger.info('Zoom confirmed the microphone is unmuted.')
                return
            await page.wait_for_timeout(250)
            continue
        active_since = None
        # A bare Unmute is only actionable alongside our own Stay Muted prompt.
        if not audio_notice_acknowledged and await _acknowledge_notice(audio_notice, AUDIO_NOTICE_DISMISS):
            audio_notice_acknowledged = True
            next_attempt_at = max(next_attempt_at, loop.time() + 0.45)
            logger.debug('Dismissed a Zoom microphone notice.')
        elif not confirmed and await stay.is_visible() and await confirm.first.is_visible():
            await confirm.first.click(timeout=1500)
            confirmed = True
            next_attempt_at = max(next_attempt_at, loop.time() + 0.8)
            logger.debug('Confirmed the Zoom microphone prompt.')
        elif not joined_computer_audio and await computer.is_visible() and await computer.is_enabled():
            # Zoom may show this confirmation immediately or after Join Audio.
            await computer.click(timeout=1500)
            joined_computer_audio = True
            logger.debug('Requested Zoom computer audio.')
        elif not opened_audio and not joined_computer_audio and await join.is_visible() and await join.is_enabled():
            await join.click(timeout=1500)
            opened_audio = True
            logger.debug('Opened Zoom audio options.')
        elif (toolbar_attempts < 2 and now >= next_attempt_at and deadline - now >= 0.35
              and not await blocking_dialogs.count()
              and await toolbar.is_visible() and await toolbar.is_enabled()):
            toolbar_attempts += 1
            logger.info('Requesting Zoom microphone unmute (attempt %d).', toolbar_attempts)
            try:
                await toolbar.click(timeout=800)
            except PlaywrightTimeoutError:
                logger.debug('Zoom microphone control did not accept the click in time.')
            next_attempt_at = loop.time() + 0.85
        await page.wait_for_timeout(250)
    logger.info('Zoom microphone did not reach the unmuted state before the deadline.')
    if opened_audio and not joined_computer_audio and not toolbar_attempts:
        raise RuntimeError('Zoom did not offer computer audio after Join Audio')
    raise RuntimeError('Zoom did not confirm our microphone is unmuted')
