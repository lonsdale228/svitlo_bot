import asyncio
import datetime
import html
import json
import os
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputMediaPhoto
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from redis.asyncio import Redis

from get_dtek_timetable import (
    convert_dtek_dict_to_time_ranges,
    fetch_house_info,
    get_raw_dtek_timetable,
    split_days,
)
from loader import bot, dp, logger, dtek_timetable_bot, DONATE_LINK, KYIV_TZ
from models import Zone
from redis_loader import r
from send_request import send_on_request, send_off_request
from timetable_image import render_timetable
from utils import time_format, get_next_zones, time_with_tz, zone_to_string
from timetables import zones

MY_ID = os.getenv("CHANNEL_ID")
DTEK_UPDATE_INTERVAL = 90
MSG_UPDATE_INTERVAL = 10
CAPTION_LIMIT = 1024

REGION_NAME = "с. Лиманка"
STREET_NAME = "вул. Затишна"
HOUSE_NUM = "10"

# Groups drawn on the timetable picture, in order: (DTEK group, label, address)
PICTURE_GROUPS = [
    ("GPV1.1", "Група 1.1", "вул. Центральна, 1/А"),
    ("GPV4.2", "Група 4.2", f"{STREET_NAME}, {HOUSE_NUM}"),
]

# Addresses checked for current DTEK outages, in order: (label, city, street, house)
DTEK_HOUSES = [
    ("Група 1.1", REGION_NAME, "вул. Центральна", "1/А"),
    ("Група 4.2", REGION_NAME, STREET_NAME, HOUSE_NUM),
]

DONATE_FOOTER = f"\n\n<a href='{DONATE_LINK}'>До чаю</a>"

# Keep references to fire-and-forget tasks so they are not garbage-collected
_background_tasks: set[asyncio.Task] = set()


def to_int_or_none(val):
    return None if val is None else int(val)


def _spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _get_ts(key: str) -> float:
    val = await r.get(key)
    return float(val) if val else time_with_tz().timestamp()


def _ts_to_kyiv(ts: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(ts, tz=KYIV_TZ)


def format_groups_ranges(raw_groups: dict, day: str) -> str:
    """Per-group outage ranges for 'today' / 'tomorrow', in PICTURE_GROUPS order."""
    parts = []
    for group, label, _ in PICTURE_GROUPS:
        ranges = convert_dtek_dict_to_time_ranges(
            (raw_groups.get(group) or {}).get(day) or {}
        )
        if ranges:
            parts.append(f"<b>{label}:</b> \n🕓 " + " \n🕓 ".join(ranges))
        else:
            parts.append(f"<b>{label}:</b> Відсутній")
    return " \n".join(parts)


async def _load_json(key: str, default):
    raw = await r.get(key)
    if not raw:
        return default
    try:
        return json.loads(raw) or default
    except json.JSONDecodeError:
        return default


def _visible_len(text: str) -> int:
    """Length as Telegram counts it: without HTML tags, in UTF-16 units."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


# ---- timetable picture ------------------------------------------------------

async def _timetable_image_state() -> tuple[list, datetime.datetime, str]:
    """Picture inputs + a key that changes only when the picture changes."""
    raw_groups = await _load_json("raw_groups", {})
    groups = []
    for group, label, address in PICTURE_GROUPS:
        days = raw_groups.get(group) or {}
        groups.append((label, address, days.get("today") or {}, days.get("tomorrow") or {}))
    now = time_with_tz()
    key = json.dumps([groups, now.strftime("%Y-%m-%d %H")], sort_keys=True)
    return groups, now, key


async def _render_photo(groups: list, now) -> BufferedInputFile:
    buf = await asyncio.to_thread(render_timetable, groups, now)
    return BufferedInputFile(buf.read(), filename="timetable.png")


async def send_status_message(text: str, notify: bool = True):
    """New status message: caption on top, timetable picture below."""
    groups, now, img_key = await _timetable_image_state()
    msg = await bot.send_photo(
        MY_ID,
        photo=await _render_photo(groups, now),
        caption=text,
        show_caption_above_media=True,
        disable_notification=not notify,
    )
    await r.mset(
        {"edit_msg_id": msg.message_id, "edit_msg_is_photo": 1, "prev_img_key": img_key}
    )
    # new message -> force msg_editor to render it
    await r.delete("prev_msg_text")
    return msg


async def _edit_text_or_caption(message_id: int, text: str, is_photo: bool):
    if is_photo:
        await bot.edit_message_caption(
            chat_id=MY_ID,
            message_id=message_id,
            caption=text,
            show_caption_above_media=True,
        )
    else:
        await bot.edit_message_text(text=text, chat_id=MY_ID, message_id=message_id)


# ---- jobs -------------------------------------------------------------------

async def check_electricity_change(lock: asyncio.Lock):
    if to_int_or_none(await r.get("pause")) == 1:
        logger.debug("Paused...")
        return

    current_status = to_int_or_none(await r.get("status"))
    prev_status = to_int_or_none(await r.get("prev_status"))

    if current_status is None:
        return

    # first start: remember current state, don't announce a change
    if prev_status is None:
        await r.set("prev_status", current_status)
        return

    if current_status != prev_status:
        # store first, so a failure while sending can't cause a message flood
        await r.set("prev_status", current_status)
        async with lock:
            await send_change_msg(current_status)


async def send_change_msg(is_on: int):
    now = time_with_tz()
    now_ts = now.timestamp()
    now_strf = now.strftime("%H:%M:%S")

    off_ts = await _get_ts("off_time")
    on_ts = await _get_ts("on_time")
    prev_msg_id = to_int_or_none(await r.get("edit_msg_id"))
    prev_is_photo = bool(to_int_or_none(await r.get("edit_msg_is_photo")))

    if is_on == 1:
        _spawn(send_on_request())
        msg_text = "💡Світло з'явилося!"
        await r.set("on_time", str(now_ts))
        prev_msg_text = (
            f"<i>Світла не було: \n"
            f"з {_ts_to_kyiv(off_ts).strftime('%H:%M:%S')} по {now_strf} \n"
            f"Протягом: \n"
            f"{time_format(now_ts - off_ts)}</i>"
        )
    else:
        _spawn(send_off_request())
        msg_text = "⚫️Світло зникло!"
        await r.set("off_time", str(now_ts))
        prev_msg_text = (
            f"<i>Світло було: \n"
            f"з {_ts_to_kyiv(on_ts).strftime('%H:%M:%S')} по {now_strf} \n"
            f"Протягом: \n"
            f"{time_format(now_ts - on_ts)}</i>"
        )
    prev_msg_text += DONATE_FOOTER

    await send_status_message(msg_text)

    if prev_msg_id is not None:
        await r.set("prev_msg_id", prev_msg_id)
        try:
            await _edit_text_or_caption(prev_msg_id, prev_msg_text, prev_is_photo)
        except TelegramBadRequest as e:
            logger.warning(f"Can't edit previous message {prev_msg_id}: {e}")


def _norm_house(num: str) -> str:
    # DTEK may spell "1/А" with Cyrillic or Latin letters, with/without spaces
    return num.replace(" ", "").upper().translate(str.maketrans("ABCEHKMOPTX", "АВСЕНКМОРТХ"))


def _find_house(houses: dict, num: str) -> dict | None:
    if num in houses:
        return houses[num]
    target = _norm_house(num)
    for key, val in houses.items():
        if _norm_house(key) == target:
            return val
    return None


async def dtek_checker(redis: Redis):
    houses_info: dict = await _load_json("dtek_houses", {})

    streets_cache: dict[tuple[str, str], dict] = {}
    update_ts = ""
    for label, city, street, house_num in DTEK_HOUSES:
        try:
            if (city, street) not in streets_cache:
                streets_cache[(city, street)] = await fetch_house_info(city, street)
            js = streets_cache[(city, street)]
            logger.debug(js)
            update_ts = js.get("updateTimestamp") or update_ts
            house = _find_house(js.get("data") or {}, house_num)
            if house is None:
                logger.warning(f"dtek_checker: house {street}, {house_num} not found")
                continue
            reasons = house.get("sub_type_reason") or [""]
            houses_info[label] = {
                "sub_type": house.get("sub_type") or "",
                "start_date": house.get("start_date") or "",
                "end_date": house.get("end_date") or "",
                "type": house.get("type") or "",
                "sub_type_reason": reasons[0] or "",
            }
        except Exception as e:
            logger.error(f"dtek_checker ({label}): {e!r}")

    mapping = {"dtek_houses": json.dumps(houses_info, ensure_ascii=False)}
    if update_ts:
        mapping["dtek_update_timestamp"] = update_ts
    # legacy flat keys (used by api/main.py) -> main address
    main_info = houses_info.get(DTEK_HOUSES[-1][0])
    if main_info:
        mapping.update(main_info)
    await redis.mset(mapping)


def format_dtek_houses(houses_info: dict) -> str:
    parts = []
    for label, *_ in DTEK_HOUSES:
        info = houses_info.get(label)
        if info is None:
            parts.append(f"<b>{label}:</b> <i>немає даних</i>")
            continue
        text = f"<b>{label}:</b> <i>{info.get('sub_type') or 'Наразі відключень НЕМАЄ'}</i>"
        if info.get("start_date"):
            text += f"\nВимкнення о {info['start_date']}"
        if info.get("end_date"):
            text += f"\n<b>Відновлення о {info['end_date']}</b>"
        parts.append(text)
    return "\n\n".join(parts)


async def send_notification(first_start=True):
    if first_start:
        await send_status_message("Bot started!", notify=False)


async def msg_editor(b: Bot, lock: asyncio.Lock):
    async with lock:
        msg_to_edit = await r.get("edit_msg_id")
    if msg_to_edit is None:
        return

    dtek_last_update = await r.get("dtek_update_timestamp") or "-"
    status = to_int_or_none(await r.get("status"))
    houses_info = await _load_json("dtek_houses", {})
    raw_groups = await _load_json("raw_groups", {})
    has_tomorrow = any((g or {}).get("tomorrow") for g in raw_groups.values())
    last_update_str = await r.get("last_update_str") or "-"
    is_photo = bool(to_int_or_none(await r.get("edit_msg_is_photo")))

    now = time_with_tz()
    now_ts = now.timestamp()
    off_ts = await _get_ts("off_time")
    on_ts = await _get_ts("on_time")

    prev_timetable = to_int_or_none(await r.get("prev_timetable")) or 0
    if not prev_timetable and has_tomorrow:
        logger.info("Tomorrow timetable appeared")
        await r.set("prev_timetable", 1)
    elif not has_tomorrow and prev_timetable:
        await r.set("prev_timetable", 0)

    text_ranges = (
        "📅Графік на сьогодні: \n"
        + format_groups_ranges(raw_groups, "today")
        + " \n\n"
        + "📅<b>Графік на завтра:</b> \n"
        + format_groups_ranges(raw_groups, "tomorrow")
    )

    if status == 1:
        electricity_status_text = "💡Світло є! \n📍Совіньйон 1, Ольгіївська"
        time_av = (
            f"Світло присутнє протягом: \n"
            f"{time_format(now_ts - on_ts)} \n"
            f"🟢 Увімкнено о {_ts_to_kyiv(on_ts).strftime('%H:%M:%S (%d.%m)')}"
        )
    else:
        electricity_status_text = "⚫️Світла немає! \nСовіньйон 1, Ольгіївська"
        time_av = (
            f"Світло відсутнє протягом: \n"
            f"{time_format(now_ts - off_ts)} \n"
            f"⚫️ Вимкнено о {_ts_to_kyiv(off_ts).strftime('%H:%M:%S (%d.%m)')}"
        )

    msg_text = f"<b>{electricity_status_text}</b> \n{time_av} \n"

    if to_int_or_none(await r.get("enable_schedule")):
        current_cell = now.hour + now.weekday() * 24
        zone_list: list[Zone] = get_next_zones(zones, current_cell)
        msg_text += (
            f"---------------------\n"
            f"Зараз {zone_to_string(zones[current_cell])[0]} \n"
            f"---------------------\n"
        )
        for zone in zone_list:
            msg_text += f"До {zone.zone_name[1]} о {zone.time}: \n{zone.time_left} \n"
        msg_text += "---------------------\n"
    else:
        msg_text += "\n"

    msg_text += (
        f"📡 Дані з ДТЕКу (оновлено о: {dtek_last_update}): \n\n"
        + format_dtek_houses(houses_info)
    )

    actuality = f"\n\n🗓 Актуальність графіку: \n{last_update_str} "
    full_text = msg_text + f"\n\n{text_ranges}" + actuality + DONATE_FOOTER
    if is_photo and _visible_len(full_text) > CAPTION_LIMIT:
        # caption is limited to 1024 chars; the picture already shows the timetable
        full_text = msg_text + actuality + DONATE_FOOTER
    msg_text = full_text

    img_key = ""
    if is_photo:
        img_groups, img_now, img_key = await _timetable_image_state()
    state = f"{img_key}\n{msg_text}"

    if state == await r.get("prev_msg_text"):
        logger.debug("same, skipped...")
        return

    message_id = int(msg_to_edit)
    try:
        if is_photo and img_key != await r.get("prev_img_key"):
            await b.edit_message_media(
                media=InputMediaPhoto(
                    media=await _render_photo(img_groups, img_now),
                    caption=msg_text,
                    show_caption_above_media=True,
                ),
                chat_id=MY_ID,
                message_id=message_id,
            )
            await r.set("prev_img_key", img_key)
        else:
            await _edit_text_or_caption(message_id, msg_text, is_photo)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.error(f"msg_editor: {e}")
            return
    await r.set("prev_msg_text", state)


async def set_start_values():
    now = str(time_with_tz().timestamp())
    defaults = {
        "on_time": now,
        "off_time": now,
        "pause": 0,
        "last_ping_update": now,
        "send_request": 0,
    }
    for key, value in defaults.items():
        await r.setnx(key, value)


async def write_dtek_timetable_to_redis(red: Redis):
    try:
        data = await get_raw_dtek_timetable()
        raw_today, raw_tomorrow, last_update_str = split_days(data)
    except Exception as e:
        logger.error(f"write_dtek_timetable_to_redis: {e!r}")
        return

    raw_groups = {}
    for group, _, _ in PICTURE_GROUPS:
        g_today, g_tomorrow, _ = split_days(data, group)
        raw_groups[group] = {"today": g_today, "tomorrow": g_tomorrow}

    await red.mset(
        {
            "raw_groups": json.dumps(raw_groups),
            "raw_today": json.dumps(raw_today),
            "raw_tomorrow": json.dumps(raw_tomorrow),
            "ranges_today": json.dumps(
                convert_dtek_dict_to_time_ranges(raw_today), ensure_ascii=False
            ),
            "ranges_tomorrow": json.dumps(
                convert_dtek_dict_to_time_ranges(raw_tomorrow), ensure_ascii=False
            ),
            "last_update_str": last_update_str,
        }
    )


async def main():
    job_lock = asyncio.Lock()
    await bot.delete_webhook()
    await set_start_values()

    await dtek_checker(r)
    await write_dtek_timetable_to_redis(r)

    if await r.get("edit_msg_id") is None:
        await send_notification(first_start=True)
    try:
        await msg_editor(bot, job_lock)
    except Exception as e:
        logger.error(f"initial msg_editor: {e!r}")

    scheduler = AsyncIOScheduler(job_defaults={"coalesce": True, "max_instances": 1})
    scheduler.add_job(
        check_electricity_change, "interval", seconds=1, id="checker", args=(job_lock,)
    )
    scheduler.add_job(
        dtek_checker, "interval", seconds=DTEK_UPDATE_INTERVAL, jitter=20, args=(r,)
    )
    scheduler.add_job(
        msg_editor,
        "interval",
        seconds=MSG_UPDATE_INTERVAL,
        args=(bot, job_lock),
        id="editor",
    )
    scheduler.add_job(
        write_dtek_timetable_to_redis,
        "interval",
        seconds=DTEK_UPDATE_INTERVAL,
        jitter=20,
        args=(r,),
    )
    scheduler.start()

    await dtek_timetable_bot.start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
