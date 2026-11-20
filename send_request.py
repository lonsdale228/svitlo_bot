import asyncio
import os

import aiohttp

from loader import logger

SLEEP_TIME = 60
MAX_ATTEMPTS = 10

url_on = os.getenv("url_on")
url_off = os.getenv("url_off")


async def _send_request(url: str | None, label: str):
    if not url:
        logger.warning(f"{label} request URL is not set, skipped")
        return

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url) as response:
                    logger.info(f"Send {label} request: {response.status}")
                    if response.status == 200:
                        return
        except Exception as e:
            logger.error(f"{label} request failed (attempt {attempt}): {e!r}")
        await asyncio.sleep(SLEEP_TIME)

    logger.error(f"{label} request: gave up after {MAX_ATTEMPTS} attempts")


async def send_on_request():
    await _send_request(url_on, "ON")


async def send_off_request():
    await _send_request(url_off, "OFF")
