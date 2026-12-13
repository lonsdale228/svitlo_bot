import asyncio
import datetime
import json

import pytz
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout


dtek_url = "https://www.dtek-oem.com.ua/ua/shutdowns"

KYIV_TZ = pytz.timezone("Europe/Kyiv")
GROUP = "GPV4.2"

# DTEK hour status -> (first half off, second half off)
_OFF_HALVES = {
    "no": (True, True),
    "first": (True, False),
    "second": (False, True),
}


def _fmt_slot(slot: int) -> str:
    """Half-hour slot index (0..48) -> 'HH:MM'. 48 -> '24:00'."""
    return f"{slot // 2:02d}:{'30' if slot % 2 else '00'}"


def convert_dtek_dict_to_time_ranges(dtek_dict: dict) -> list[str]:
    """
    DTEK keys are "1".."24", key N describes hour N-1..N.
    Each hour is split into two half-hour slots, then consecutive
    "off" slots are merged into a single interval, so
    11:30-12:00 + 12:00-19:00 becomes 11:30-19:00.
    """
    off = [False] * 48
    for key, status in dtek_dict.items():
        try:
            hour = int(key) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= hour < 24:
            continue
        first, second = _OFF_HALVES.get(status, (False, False))
        off[hour * 2] = first
        off[hour * 2 + 1] = second

    result = []
    slot = 0
    while slot < 48:
        if not off[slot]:
            slot += 1
            continue
        start = slot
        while slot < 48 and off[slot]:
            slot += 1
        result.append(f"з {_fmt_slot(start)} по {_fmt_slot(slot)}")
    return result


# --- Browser (Playwright) fetching -------------------------------------------
# DTEK is behind Imperva, which requires running its JS check. A real headless
# Chromium passes it; one browser/page is kept alive so cookies persist.

PAGE_TIMEOUT_MS = 60_000

_JS_FACT = "() => (typeof DisconSchedule !== 'undefined' && DisconSchedule.fact) || null"

_JS_AJAX = """async ([city, street]) => {
    const token = document.querySelector('meta[name="csrf-token"]')?.content || '';
    const body = new URLSearchParams({
        'method': 'getHomeNum',
        'data[0][name]': 'city', 'data[0][value]': city,
        'data[1][name]': 'street', 'data[1][value]': street,
    });
    const r = await fetch('/ua/ajax', {
        method: 'POST',
        headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'X-Csrf-Token': token,
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        },
        body,
    });
    return [r.status, await r.text()];
}"""

_pw = None
_browser: Browser | None = None
_page: Page | None = None
_lock = asyncio.Lock()


async def _get_page() -> Page:
    global _pw, _browser, _page
    if _page is not None and not _page.is_closed():
        return _page
    if _pw is None:
        _pw = await async_playwright().start()
    if _browser is None or not _browser.is_connected():
        _browser = await _pw.chromium.launch(headless=True)
    context = await _browser.new_context(
        locale="uk-UA",
        timezone_id="Europe/Kyiv",
        viewport={"width": 1366, "height": 768},
    )
    _page = await context.new_page()
    return _page


async def _reset_browser():
    global _browser, _page
    try:
        if _browser is not None:
            await _browser.close()
    except Exception:
        pass
    _browser = _page = None


async def _load_page() -> Page:
    page = await _get_page()
    await page.goto(dtek_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    try:
        await page.wait_for_function(_JS_FACT, timeout=PAGE_TIMEOUT_MS)
    except PlaywrightTimeout:
        html = await page.content()
        if "Incapsula" in html or "ROBOT" in html:
            raise RuntimeError("DTEK anti-bot page (browser)")
        raise RuntimeError("DisconSchedule.fact not found on page")
    return page


async def get_raw_dtek_timetable() -> dict | None:
    """Open DTEK shutdowns page in browser and return DisconSchedule.fact."""
    async with _lock:
        try:
            page = await _load_page()
            return await page.evaluate(_JS_FACT)
        except Exception:
            await _reset_browser()
            raise


async def fetch_house_info(city: str, street: str) -> dict:
    """getHomeNum ajax request, sent from inside the loaded DTEK page."""
    async with _lock:
        try:
            page = _page
            if page is None or page.is_closed() or not page.url.startswith(dtek_url):
                page = await _load_page()
            status, text = await page.evaluate(_JS_AJAX, [city, street])
            if status != 200 or not text.lstrip().startswith("{"):
                # stale page / CSRF token -> reload once and retry
                page = await _load_page()
                status, text = await page.evaluate(_JS_AJAX, [city, street])
            if status != 200 or not text.lstrip().startswith("{"):
                raise RuntimeError(f"DTEK ajax failed ({status}): {text[:200]!r}")
            return json.loads(text)
        except Exception:
            await _reset_browser()
            raise


async def close_browser():
    global _pw
    await _reset_browser()
    if _pw is not None:
        await _pw.stop()
        _pw = None


def split_days(data: dict | None, group_name: str = GROUP) -> tuple[dict, dict, str]:
    """Raw DisconSchedule.fact -> (today hours dict, tomorrow hours dict, update str)."""
    if not data:
        return {}, {}, ""

    today = datetime.datetime.now(tz=KYIV_TZ).date()
    raw_today: dict = {}
    raw_tomorrow: dict = {}

    for key, val in (data.get("data") or {}).items():
        day = datetime.datetime.fromtimestamp(int(key), tz=KYIV_TZ).date()
        group = (val or {}).get(group_name)
        if not group:
            continue
        if day == today:
            raw_today = group
        elif day > today:
            raw_tomorrow = group

    return raw_today, raw_tomorrow, data.get("update") or ""


async def get_dtek_timetable() -> tuple[list[str], list[str], str]:
    raw_today, raw_tomorrow, last_update_time = split_days(await get_raw_dtek_timetable())
    return (
        convert_dtek_dict_to_time_ranges(raw_today),
        convert_dtek_dict_to_time_ranges(raw_tomorrow),
        last_update_time,
    )


if __name__ == "__main__":
    print(asyncio.run(get_dtek_timetable()))
