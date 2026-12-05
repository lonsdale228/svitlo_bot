import asyncio
import datetime
import json
import re

import aiohttp
import pytz


dtek_url = "https://www.dtek-oem.com.ua/ua/shutdowns"

headers = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Accept-Language": "ru-UA,ru;q=0.9,en-US;q=0.8,en;q=0.7,uk-UA;q=0.6,uk;q=0.5,ru-RU;q=0.4",
    "Cache-Control": "no-cache",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Cookie": "Domain=dtek-oem.com.ua; _language=4feef5ffdc846bbf9c35c97292b7b3e6c48117a536a6462b530e0984a39d6bd4a%3A2%3A%7Bi%3A0%3Bs%3A9%3A%22_language%22%3Bi%3A1%3Bs%3A2%3A%22uk%22%3B%7D; visid_incap_2398477=ghJ0YgB6R/KpZqwEZxd+EoTBuWcAAAAAQUIPAAAAAADnQgnSvBV37xZZSm1fpS2A; _hjSessionUser_2709929=eyJpZCI6ImEyMDNmZDQ1LTcxNWEtNTNkZS04MmZlLWQwM2JjZGFhNmM2MSIsImNyZWF0ZWQiOjE3MjA0NjUyMjgwNDYsImV4aXN0aW5nIjp0cnVlfQ==; dtek-oem=270l552t6ieairkj86vu0rvsbs; _csrf-dtek-oem=e8a957ff6d0501cd896ae0d5d4f71df37f4d2d3b83834278c677f85ef15485f5a%3A2%3A%7Bi%3A0%3Bs%3A14%3A%22_csrf-dtek-oem%22%3Bi%3A1%3Bs%3A32%3A%22F6rC_JSWvCHY90MNFplfGz2RG87NH3bB%22%3B%7D; incap_ses_688_2398477=69b1dXNC8R3mpdgjDqAkDITBuWcAAAAAlLWhTrVrjoQMNEq5zfa/3A==; _ga_B5BT53GY2T=GS1.1.1740226949.1.0.1740226949.60.0.0; _ga=GA1.3.1034517031.1740226950; _gid=GA1.3.548904090.1740226950; _gat_gtag_UA_141782039_1=1; incap_wrt_377=kcG5ZwAAAAALawVxGQAI+QIQ7vmbnFAYvYXnvQYgAiiFg+e9BjABp6YztWQ5tmYh13BRxr9v5Q==",
    "Origin": "https://www.dtek-oem.com.ua",
    "Pragma": "no-cache",
    "Priority": "u=1, i",
    "Referer": "https://www.dtek-oem.com.ua/ua/shutdowns",
    "Sec-Ch-Ua": '"Not/A)Brand";v="8", "Chromium";v="126", "Google Chrome";v="126"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "X-Csrf-Token": "gJASGCjYpQvg7GGEDT4eIueld_RnbGIshdRB5sH4ZijGpmBbd5L2XJavKd00DlNsodUbkiAWUH7C7HaoicsEag==",
    "X-Requested-With": "XMLHttpRequest",
}


KYIV_TZ = pytz.timezone("Europe/Kyiv")
GROUP = "GPV4.2"
MAX_ROBOT_RETRIES = 5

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
    async with aiohttp.ClientSession(headers=headers) as session:
        for attempt in range(MAX_ROBOT_RETRIES):
            async with session.get(dtek_url) as response:
                html = await response.text()
            if "ROBOT" not in html:
                break
            await asyncio.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError("DTEK anti-bot page, retries exhausted")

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
