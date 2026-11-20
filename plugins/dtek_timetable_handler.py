import os
import re

from pyrogram import Client, filters
from pyrogram.types import Message

from loader import DONATE_LINK, logger
from ocr.cv import crop_img

dtek_chat_id = -1399067835  # @dtek_ua
regex_filter_city = r"оде[сщ].*(граф|екстрен)"
my_id = int(os.getenv("CHANNEL_ID"))


@Client.on_message(
    filters.chat(dtek_chat_id) & filters.regex(regex_filter_city, re.IGNORECASE)
)
async def on_monitor_msg(client: Client, message: Message):
    if message.media_group_id:
        group = await client.get_media_group(message.chat.id, message.id)
        msg = group[-1]
        if msg.photo:
            file = await client.download_media(msg, in_memory=True)
            file.seek(0)
            cropped_img = crop_img(file)

            caption = message.caption.html if message.caption else ""
            text = "⚠️ " + caption
            text += f"\n\n<a href='{DONATE_LINK}'>До чаю</a>"

            try:
                await client.send_photo(chat_id=my_id, photo=cropped_img, caption=text)
            except Exception as e:
                logger.error(f"dtek plugin send_photo: {e!r}")

