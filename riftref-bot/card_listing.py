"""Paged card candidate lists and thumbnail mosaics.

This module is intentionally independent of :mod:`bot`: it only formats card
data and builds images.  The bot owns conversation state.
"""

import io
import urllib.parse
import urllib.request

PAGE_SIZE = 5
MAX_CANDIDATES = 50
LISTING_TTL_SECONDS = 300
RECALL_WINDOW_SECONDS = 110
THUMB_WIDTH = 144
THUMB_HEIGHT = 201
GAP = 4
MAX_THUMBNAIL_BYTES = 200 * 1024

DOMAIN_NAMES = {
    "Body": "体魄",
    "Calm": "平和",
    "Mind": "心智",
    "Order": "秩序",
    "Chaos": "混沌",
    "Fury": "狂怒",
    "Colorless": "无色",
}


def page_count(total):
    return max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)


def page_slice(cards, page):
    start = max(0, (page - 1) * PAGE_SIZE)
    return [(start + offset + 1, card)
            for offset, card in enumerate(cards[start:start + PAGE_SIZE])]


def _name(card, language):
    if language == "英文":
        return card.get("englishName") or card.get("name", "")
    return card.get("name", "")


def _types(card):
    return "、".join(str(value) for value in card.get("cardTypes") or [] if value) or "类型未列出"


def _domains(card):
    names = [DOMAIN_NAMES.get(value, value) for value in card.get("domains") or [] if value]
    return "、".join(str(name) for name in names) or "领域未列出"


def format_line(number, card, language):
    return (f"{number}. {_name(card, language)} {card.get('publicCode', '')}"
            f" · {_types(card)} · {_domains(card)}")


def listing_text(cards, page, language, note=""):
    total = len(cards)
    pages = page_count(total)
    lines = [f"第 {page}/{pages} 页 · 共 {total} 个候选"]
    lines.extend(format_line(number, card, language)
                 for number, card in page_slice(cards, page))
    head = "\n".join(lines)
    if note:
        head = note + "\n" + head
    if pages <= 1:
        hint = "选一个编号（五分钟内有效）"
    elif page < pages:
        hint = f"选一个编号，或回复 翻页 {page + 1}（五分钟内有效）"
    else:
        hint = "选一个编号，或回复 翻页 1 回到第一页（五分钟内有效）"
    return head, hint


def thumbnail_url(url):
    if not isinstance(url, str) or not url:
        return None, False
    rotate = False
    base, marker, fragment = url.partition("#")
    if marker and fragment == "rotate":
        url, rotate = base, True
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None, False
    host = (parts.hostname or "").lower()
    if host == "cdn.playloltcg.com":
        if parts.query:
            return None, rotate
        return url + "?imageMogr2/thumbnail/144x/format/jpg/quality/60/strip", rotate
    if host == "cmsassets.rgpub.io":
        separator = "&" if parts.query else "?"
        return url + separator + "w=144&q=60&fm=jpg", rotate
    return None, False


_THUMB_CACHE = {}
_THUMB_CACHE_MAX = 256
_FONT_CACHE = None


def _get_font():
    global _FONT_CACHE
    if _FONT_CACHE is None:
        from PIL import ImageFont
        try:
            _FONT_CACHE = ImageFont.load_default(size=16)
        except TypeError:
            _FONT_CACHE = ImageFont.load_default()
    return _FONT_CACHE


def fetch_thumbnail(url, timeout=8):
    cached = _THUMB_CACHE.get(url)
    if cached is not None:
        return cached
    request = urllib.request.Request(url, headers={"User-Agent": "riftref-bot"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_THUMBNAIL_BYTES + 1)
    if len(data) > MAX_THUMBNAIL_BYTES:
        raise ValueError("thumbnail exceeds 200 KB")
    if len(_THUMB_CACHE) >= _THUMB_CACHE_MAX:
        _THUMB_CACHE.pop(next(iter(_THUMB_CACHE)), None)
    _THUMB_CACHE[url] = data
    return data


def compose_mosaic(entries):
    entries = list(entries)
    if not entries or all(data is None for _, data, _ in entries):
        return None
    try:
        from PIL import Image, ImageDraw

        font = _get_font()
        columns = len(entries)
        width = columns * THUMB_WIDTH + (columns + 1) * GAP
        height = THUMB_HEIGHT + GAP * 2
        canvas = Image.new("RGB", (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        for index, (number, data, rotate) in enumerate(entries):
            x = GAP + index * (THUMB_WIDTH + GAP)
            y = GAP
            draw.rectangle([x, y, x + THUMB_WIDTH - 1, y + THUMB_HEIGHT - 1],
                           fill=(235, 235, 235))
            if data is not None:
                try:
                    with Image.open(io.BytesIO(data)) as raw_tile:
                        raw_tile.load()
                        tile = raw_tile.convert("RGB")
                    if rotate:
                        tile = tile.rotate(90, expand=True)
                    scale = min(THUMB_WIDTH / tile.width, THUMB_HEIGHT / tile.height)
                    size = (max(1, round(tile.width * scale)), max(1, round(tile.height * scale)))
                    tile = tile.resize(size, Image.Resampling.LANCZOS)
                    canvas.paste(tile, (x + (THUMB_WIDTH - size[0]) // 2,
                                        y + (THUMB_HEIGHT - size[1]) // 2))
                except Exception:
                    data = None
            if data is None:
                label = "no image"
                box = draw.textbbox((0, 0), label, font=font)
                text_width, text_height = box[2] - box[0], box[3] - box[1]
                draw.text((x + (THUMB_WIDTH - text_width) // 2 - box[0],
                           y + (THUMB_HEIGHT - text_height) // 2 - box[1]),
                          label, font=font, fill=(120, 120, 120))
            draw.rectangle([x, y, x + 27, y + 21], fill=(20, 20, 20))
            draw.text((x + 6, y + 3), str(number), font=font, fill=(255, 255, 255))
        output = io.BytesIO()
        canvas.save(output, "JPEG", quality=80)
        return output.getvalue()
    except Exception:
        return None
