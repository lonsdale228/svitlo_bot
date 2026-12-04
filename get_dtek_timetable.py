import asyncio
import datetime
import json
import logging
import re
import time

import aiohttp
import pytz


logger = logging.getLogger(__name__)

DTEK_BASE = "https://www.dtek-oem.com.ua"
dtek_url = f"{DTEK_BASE}/ua/shutdowns"
DTEK_AJAX_URL = f"{DTEK_BASE}/ua/ajax"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

# No hardcoded cookies / CSRF: the session gets fresh ones from the site itself.
_PAGE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8,en-US;q=0.7,en;q=0.6",
}

_AJAX_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": DTEK_BASE,
    "Referer": dtek_url,
    "X-Requested-With": "XMLHttpRequest",
}

KYIV_TZ = pytz.timezone("Europe/Kyiv")
GROUP = "GPV4.2"

# After an anti-bot page we stop requesting for a while (growing backoff)
# instead of hammering the site, which only extends the block.
BACKOFF_START = 5 * 60
BACKOFF_MAX = 60 * 60


class DtekBlocked(RuntimeError):
    pass


_session: aiohttp.ClientSession | None = None
_lock = asyncio.Lock()
_csrf: str | None = None
_blocked_until = 0.0
_backoff = BACKOFF_START


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            headers=_PAGE_HEADERS,
            timeout=aiohttp.ClientTimeout(total=30),
        )
    return _session


def _is_robot(text: str) -> bool:
    # Imperva may inject its script into normal pages too, so "Incapsula"
    # alone means blocked only when the real content is missing.
    if "ROBOT" in text:
        return True
    return "Incapsula" in text and "DisconSchedule" not in text and not text.lstrip().startswith("{")


def _check_blocked():
    left = _blocked_until - time.monotonic()
    if left > 0:
        raise DtekBlocked(f"DTEK anti-bot cooldown, {int(left)}s left")


def _mark_blocked():
    global _blocked_until, _backoff, _csrf
    _blocked_until = time.monotonic() + _backoff
    logger.warning(f"DTEK anti-bot page, pausing requests for {_backoff // 60} min")
    _backoff = min(_backoff * 2, BACKOFF_MAX)
    _csrf = None
    # drop possibly "flagged" cookies, start clean next time
    if _session is not None:
        _session.cookie_jar.clear()
    raise DtekBlocked("DTEK anti-bot page")


def _mark_ok():
    global _backoff
    _backoff = BACKOFF_START


async def _fetch_page() -> str:
    """GET shutdowns page (also refreshes cookies and CSRF token)."""
    global _csrf
    _check_blocked()
    async with _get_session().get(dtek_url) as response:
        html = await response.text()
    if _is_robot(html):
        _mark_blocked()
    _mark_ok()
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    if m:
        _csrf = m.group(1)
    return html


async def fetch_house_info(city: str, street: str) -> dict:
    """POST getHomeNum to DTEK ajax, returns parsed JSON."""
    global _csrf
    async with _lock:
        if _csrf is None:
            await _fetch_page()
        _check_blocked()
        payload = {
            "method": "getHomeNum",
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
        }
        hdrs = dict(_AJAX_HEADERS)
        if _csrf:
            hdrs["X-Csrf-Token"] = _csrf
        async with _get_session().post(DTEK_AJAX_URL, data=payload, headers=hdrs) as response:
            text = await response.text()
        if _is_robot(text):
            _mark_blocked()
        try:
            js = json.loads(text)
        except json.JSONDecodeError:
            # most likely stale CSRF -> refresh it on next call
            _csrf = None
            raise ValueError(f"DTEK ajax: non-JSON response ({response.status}): {text[:200]!r}")
        _mark_ok()
        return js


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


async def get_raw_dtek_timetable() -> dict | None:
    """Fetch DTEK shutdowns page and return parsed DisconSchedule.fact JSON."""
    async with _lock:
        html = await _fetch_page()

    match = re.search(r"DisconSchedule\.fact\s*=\s*({.*})", html, flags=re.S)
    if not match:
        raise ValueError("DisconSchedule.fact JSON not found on page")
    return json.loads(match.group(1))


def split_days(data: dict | None) -> tuple[dict, dict, str]:
    """Raw DisconSchedule.fact -> (today hours dict, tomorrow hours dict, update str)."""
    if not data:
        return {}, {}, ""

    today = datetime.datetime.now(tz=KYIV_TZ).date()
    raw_today: dict = {}
    raw_tomorrow: dict = {}

    for key, val in (data.get("data") or {}).items():
        day = datetime.datetime.fromtimestamp(int(key), tz=KYIV_TZ).date()
        group = (val or {}).get(GROUP)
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
