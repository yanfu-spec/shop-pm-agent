"""Read a native host-ended notice from the active Zoom web client."""

from playwright.async_api import Error


HOST_END_PHRASES = (
    'the host has ended this meeting',
    'this meeting has been ended by host',
    'this meeting has been ended by the host',
    'this meeting was ended by the host',
    'this meeting was ended by host',
    '主持人已结束此会议',
    '主持人已结束会议',
    '主持人已結束此會議',
    '主持人已結束會議',
)

DETECT_HOST_END = r"""(phrases) => {
    const {protocol, hostname, port, pathname} = window.location;
    if (protocol !== "https:" || (hostname !== "zoom.us" && !hostname.endsWith(".zoom.us"))
        || (port && port !== "443") || !pathname.startsWith("/wc/")) return false;

    const visible = element => {
        if (!element.getClientRects().length || !element.innerText.trim()) return false;
        for (let node = element; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (node.hidden || node.getAttribute("aria-hidden") === "true"
                || style.visibility !== "visible" || style.display === "none" || style.opacity === "0") {
                return false;
            }
        }
        return true;
    };
    const exact = text => phrases.includes(text.trim().replace(/\s+/g, " ")
        .replace(/[.。]$/, "").toLowerCase());
    const nativeModal = ".zm-modal, .zm-message-box, [class*='zm-modal__'], [class*='zm-message-box__']";
    for (const dialog of document.querySelectorAll('[role="dialog"], [role="alertdialog"], dialog[open]')) {
        if (!dialog.closest(nativeModal) || !visible(dialog)) continue;
        const notices = dialog.querySelectorAll(
            "h1, h2, h3, p, [class*='zm-modal__title'], [class*='zm-modal__body'], "
            + "[class*='zm-message-box__message'], [class*='zm-modal-body'], [class*='modal-description']");
        if (exact(dialog.innerText)
            || [...notices].some(notice => visible(notice) && exact(notice.innerText))) return true;
    }
    return false;
}"""


async def zoom_host_ended(page) -> bool:
    if page is None or page.is_closed():
        return False
    try:
        return await page.evaluate(DETECT_HOST_END, HOST_END_PHRASES) is True
    except Error:
        return False
