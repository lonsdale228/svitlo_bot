"""Render DTEK outage timetable (today / tomorrow) to a PNG using Pillow."""
import datetime
import os
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

# ---- layout -----------------------------------------------------------------
WIDTH = 1200
PAD = 32
COLS = 12
HEADER_H = 40
CELL_H = 64
ROW_GAP = 10
TITLE_H = 58
DAY_GAP = 34
RADIUS = 10
GROUP_H = 64            # group header band
GROUP_GAP_IN = 6        # header band -> first day title
GROUP_GAP = 12          # extra space between group sections

# ---- colors -----------------------------------------------------------------
BG = "#FFFFFF"
TEXT = "#1F2328"
MUTED = "#6B7280"
GRID = "#D9DEE3"
HEADER_BG = "#F3F4F6"
ON = "#DDF3E4"          # light is on
OFF = "#2F3A45"         # light is off
MAYBE = "#F6C453"       # possible outage
NOW = "#E5484D"         # current-time marker
GROUP_BG = "#2F3A45"    # group header band
GROUP_TEXT = "#FFFFFF"
GROUP_MUTED = "#C9D1D9"

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]

# status -> (first half color, second half color)
_HALVES = {
    "yes": (ON, ON),
    "no": (OFF, OFF),
    "first": (OFF, ON),
    "second": (ON, OFF),
    "maybe": (MAYBE, MAYBE),
    "mfirst": (MAYBE, ON),
    "msecond": (ON, MAYBE),
}

_FONT_CANDIDATES = {
    False: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "DejaVuSans.ttf",
    ],
    True: [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "DejaVuSans-Bold.ttf",
    ],
}


@lru_cache(maxsize=None)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for path in _FONT_CANDIDATES[bold]:
        if os.path.isabs(path) and not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _center_text(draw, box, text, font, fill):
    x0, y0, x1, y1 = box
    l, t, r, b = draw.textbbox((0, 0), text, font=font)
    draw.text(
        ((x0 + x1 - (r - l)) / 2 - l, (y0 + y1 - (b - t)) / 2 - t),
        text, font=font, fill=fill,
    )


def _day_height() -> int:
    return TITLE_H + 2 * (HEADER_H + CELL_H) + ROW_GAP


def _draw_day(
    img: Image.Image,
    y: int,
    title: str,
    schedule: dict | None,
    now: datetime.datetime | None,
):
    draw = ImageDraw.Draw(img)
    draw.text((PAD, y + 12), title, font=_font(28, True), fill=TEXT)
    y += TITLE_H

    grid_w = WIDTH - 2 * PAD
    cell_w = grid_w / COLS

    if not schedule:
        box = (PAD, y, WIDTH - PAD, y + 2 * (HEADER_H + CELL_H) + ROW_GAP)
        draw.rounded_rectangle(box, RADIUS, fill=HEADER_BG, outline=GRID, width=2)
        _center_text(draw, box, "Графік ще не опубліковано", _font(30), MUTED)
        return

    for row in range(2):
        row_y = y + row * (HEADER_H + CELL_H + ROW_GAP)
        block = (PAD, row_y, WIDTH - PAD, row_y + HEADER_H + CELL_H)
        draw.rounded_rectangle(block, RADIUS, fill=HEADER_BG)

        for col in range(COLS):
            hour = row * COLS + col
            x0 = PAD + col * cell_w
            x1 = x0 + cell_w
            xm = (x0 + x1) / 2

            _center_text(
                draw, (x0, row_y, x1, row_y + HEADER_H),
                f"{hour:02d}-{hour + 1:02d}", _font(19), MUTED,
            )

            c0, c1 = _HALVES.get(schedule.get(str(hour + 1)), (HEADER_BG, HEADER_BG))
            cy0, cy1 = row_y + HEADER_H, row_y + HEADER_H + CELL_H
            draw.rectangle((x0, cy0, xm, cy1), fill=c0)
            draw.rectangle((xm, cy0, x1, cy1), fill=c1)
            if c0 != c1:
                draw.line((xm, cy0 + 6, xm, cy1 - 6), fill=GRID, width=1)

            if now is not None and now.hour == hour:
                draw.rectangle((x0, cy0, x1, cy1), outline=NOW, width=4)

        # vertical separators between hours
        for col in range(1, COLS):
            x = PAD + col * cell_w
            draw.line((x, row_y + HEADER_H, x, row_y + HEADER_H + CELL_H), fill=BG, width=2)


def _draw_legend(draw: ImageDraw.ImageDraw, y: int):
    items = [(OFF, "Світла немає"), (ON, "Світло є"), (MAYBE, "Можливе відключення")]
    x = PAD
    font = _font(22)
    for color, label in items:
        draw.rounded_rectangle((x, y, x + 28, y + 28), 6, fill=color, outline=GRID)
        x += 38
        draw.text((x, y + 1), label, font=font, fill=TEXT)
        x += draw.textlength(label, font=font) + 36


def _draw_group_header(draw: ImageDraw.ImageDraw, y: int, title: str, subtitle: str):
    box = (PAD, y, WIDTH - PAD, y + GROUP_H)
    draw.rounded_rectangle(box, RADIUS, fill=GROUP_BG)
    font_t = _font(34, True)
    l, t, r, b = draw.textbbox((0, 0), title, font=font_t)
    ty = y + (GROUP_H - (b - t)) / 2 - t
    draw.text((PAD + 20 - l, ty), title, font=font_t, fill=GROUP_TEXT)
    if subtitle:
        font_s = _font(26)
        sl, st, sr, sb = draw.textbbox((0, 0), subtitle, font=font_s)
        draw.text(
            (PAD + 20 + (r - l) + 24 - sl, y + (GROUP_H - (sb - st)) / 2 - st),
            subtitle, font=font_s, fill=GROUP_MUTED,
        )


def _group_height() -> int:
    return GROUP_H + GROUP_GAP_IN + 2 * (_day_height() + DAY_GAP)


def render_timetable(
    groups: list[tuple[str, str, dict | None, dict | None]],
    now: datetime.datetime,
) -> BytesIO:
    """
    groups: [(title, subtitle, today, tomorrow), ...], one section per group.
    today / tomorrow: DTEK dicts {"1": "yes"|"no"|"first"|"second"|..., ..., "24": ...}
    now: current time in Kyiv (used for dates and the current-hour marker).
    Output only changes when the schedule or the current hour changes.
    """
    n = len(groups)
    height = PAD + n * _group_height() + (n - 1) * GROUP_GAP + 28 + PAD
    img = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(img)

    tmr = now + datetime.timedelta(days=1)
    today_title = f"Сьогодні · {now:%d.%m} ({WEEKDAYS[now.weekday()]})"
    tmr_title = f"Завтра · {tmr:%d.%m} ({WEEKDAYS[tmr.weekday()]})"

    y = PAD
    for i, (title, subtitle, today, tomorrow) in enumerate(groups):
        if i:
            y += GROUP_GAP
        _draw_group_header(draw, y, title, subtitle)
        y += GROUP_H + GROUP_GAP_IN
        _draw_day(img, y, today_title, today, now)
        y += _day_height() + DAY_GAP
        _draw_day(img, y, tmr_title, tomorrow, None)
        y += _day_height() + DAY_GAP

    _draw_legend(draw, y)

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf
