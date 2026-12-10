"""Render the daily refreshed tournament schedule for the QQ bot.

The bot never goes online for this feature: scripts/refresh_schedule.py writes
data/schedule.json once a day and this module only reads it.
"""

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SCHEDULE_FILE = os.environ.get("RIFTREF_SCHEDULE_FILE") or str(
    Path(__file__).resolve().parent / "data" / "schedule.json")
MAX_MESSAGE_BYTES = 1800
STALE_AFTER_SECONDS = 48 * 3600
EMPTY_TEXT = "暂时没有查到即将开始的赛事。"
UNAVAILABLE_TEXT = "赛程数据暂时不可用，请稍后再试。"

CST = timezone(timedelta(hours=8))
LIVE_LABEL = "（进行中）"
LIVE_GRACE_DAYS = 1

_COMMAND_RE = re.compile(
    r"(?i)^(?:赛程表|赛程|比赛日程|upcoming)(?:\s*第?\s*(\d{1,2})\s*页?)?$")

_SEASON_PREFIX_RE = re.compile(
    r"^\s*第\s*(?:\d+|[零〇一二三四五六七八九十百千两]+)\s*赛季\s*")
_STATION_NAME_RE = re.compile(
    r"^(?P<kind>.+?)\s*[「『]\s*(?P<station>[^「」『』]+?)\s*[」』]\s*$")


def match_command(text):
    """Return the requested page for an exact schedule command, else None."""
    if not isinstance(text, str):
        return None
    match = _COMMAND_RE.fullmatch(text.strip())
    if match is None:
        return None
    if match.group(1):
        return int(match.group(1))
    return 1


def _now_cst(now):
    if now is None:
        return datetime.now(CST)
    if now.tzinfo is None:
        return now.replace(tzinfo=CST)
    return now.astimezone(CST)


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CST)
    return parsed


def _stale_line(data, now):
    sources = data.get("sources")
    if not isinstance(sources, dict) or not sources:
        return None
    stale = False
    last_success = []
    for source in sources.values():
        if not isinstance(source, dict):
            continue
        parsed = _parse_iso(source.get("last_success"))
        if parsed is None:
            stale = True
        else:
            last_success.append(parsed)
    if last_success:
        earliest = min(last_success)
        if (now - earliest).total_seconds() > STALE_AFTER_SECONDS:
            stale = True
    else:
        generated = _parse_iso(data.get("generated_at"))
        earliest = generated or now
        stale = True
    if not stale:
        return None
    local = earliest.astimezone(CST)
    return "数据更新于 %s（北京时间）" % local.strftime("%Y-%m-%d %H:%M")


def _date_text(start, end):
    text = "%d/%d" % (start.month, start.day)
    if end != start:
        text += "-%d/%d" % (end.month, end.day)
    return text


def display_name(name):
    """Return the display form of one event name without touching stored data.

    Official article titles write the season prefix and host station
    inconsistently (``区域公开赛「宁波站」`` vs ``第五赛季区域公开赛「青岛站」``).
    Normalize those to ``<event type> · <city>站``.  Anything that does not
    match is returned unchanged so unexpected titles never disappear.
    """
    if not isinstance(name, str):
        return "" if name is None else str(name)
    if not name.strip():
        return name
    stripped = _SEASON_PREFIX_RE.sub("", name.strip(), count=1).strip()
    match = _STATION_NAME_RE.match(stripped)
    if match is None:
        return name
    kind = match.group("kind").strip()
    station = match.group("station").strip()
    if not kind or not station:
        return name
    if not station.endswith("站"):
        station += "站"
    return "%s · %s" % (kind, station)


def _is_live(event):
    """Only English zero.gg cards carry a live status.

    Chinese poster events are never labelled even if a stored record happens
    to have the field.
    """
    return event.get("status") == "live" and event.get("lang") == "en"


_VENUE_SPLIT_RE = re.compile(
    r"(?i)\b(?:rd|road|ave|avenue|blvd|boulevard|st|street|dr|drive|way|ln|lane|pkwy|parkway)\b\.?\s+"
)
_US_STATE_CODES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI",
    "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN",
    "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
    "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA",
    "WV", "WI", "WY",
})


def _extract_short_city(city):
    if not city or city == "待定":
        return ""
    if len(city) <= 22:
        return city
    parts = _VENUE_SPLIT_RE.split(city)
    tail = parts[-1].strip(" ,.-") if len(parts) > 1 else ""
    if tail and len(tail) <= 22:
        return tail
    return ""


def _short_location(event, name):
    city = _extract_short_city(str(event.get("city") or "").strip())
    country = str(event.get("country") or "").strip()
    if country.upper() in _US_STATE_CODES:
        country = "United States"
    parts = []
    if city:
        parts.append(city)
    if country and all(country.casefold() != p.casefold() for p in parts):
        parts.append(country)
    if parts:
        return ", ".join(parts)
    raw_city = str(event.get("city") or "").strip()
    if raw_city and raw_city != "待定":
        return raw_city[:21].rstrip() + "…"
    return ""


def _event_line(event, start, end, mixed_sources=False):
    name = str(event.get("name") or "")
    is_zh = event.get("lang") == "zh"
    if event.get("lang") != "en":
        name = display_name(name)
    date_text = _date_text(start, end)
    tag = "[官方] " if (mixed_sources and is_zh) else ""
    prefix = "• %s｜%s" % (date_text, tag)
    location = _short_location(event, name)
    suffix = "（%s）" % location if location else ""
    line = prefix + name + suffix
    if len(line.encode("utf-8")) <= 300:
        return line
    ellipsis = "…"
    budget = 300 - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
    budget -= len(ellipsis.encode("utf-8"))
    kept = []
    used = 0
    for char in name:
        size = len(char.encode("utf-8"))
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return prefix + "".join(kept).rstrip() + ellipsis + suffix


def _visible_events(data, today):
    visible = []
    for event in data.get("events") or []:
        if not isinstance(event, dict):
            continue
        if event.get("confidence") not in ("high", "medium"):
            continue
        try:
            start = _as_date(event["start"])
            end = _as_date(event["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end < today:
            # Card dates are local to the event: a Saturday morning event on
            # the US west coast is already Sunday in Beijing.  Keep live rows
            # for one extra day so they are not filtered out mid-event.
            # Non-live rows keep the strict cutoff.
            if not _is_live(event) or end < today - timedelta(days=LIVE_GRACE_DAYS):
                continue
        visible.append((event, start, end))
    visible.sort(key=lambda item: (
        item[1], str(item[0].get("name") or "")))
    return visible


def _footer(page, total):
    text = "第 %d/%d 页" % (page, total)
    if page < total:
        text += "，@机器人 赛程 %d 查看下一页" % (page + 1)
    return text


def _render_page(prefix, content, page, total, source_line=None):
    lines = list(prefix) + list(content)
    if source_line:
        lines.append("")
        lines.append(source_line)
    if total > 1:
        lines.append(_footer(page, total))
    return "\n".join(lines)


def _paginate(lines, prefix, total, source_line=None):
    pages = []
    index = 0
    page_number = 1
    while index < len(lines):
        content = []
        while index < len(lines):
            candidate = content + [lines[index]]
            text = _render_page(prefix, candidate, page_number, total, source_line)
            if len(text.encode("utf-8")) <= MAX_MESSAGE_BYTES:
                content = candidate
                index += 1
            else:
                break
        if not content:
            content.append(lines[index])
            index += 1
        while content and content[0] == "":
            content.pop(0)
        while content and content[-1] == "":
            content.pop()
        pages.append(_render_page(prefix, content, page_number, total, source_line))
        page_number += 1
    return pages


def _paginate_all(lines, prefix, source_line=None):
    if not lines:
        return []
    for total in range(1, len(lines) + 2):
        pages = _paginate(lines, prefix, total, source_line)
        if len(pages) == total:
            return pages
    return _paginate(lines, prefix, len(lines), source_line)


def _source_line(visible):
    labels = []
    if any(event.get("lang") == "zh" for event, _, _ in visible):
        labels.append("官方公众号")
    if any(event.get("lang") != "zh" for event, _, _ in visible):
        labels.append("zero.gg")
    return ("数据来源：" + " / ".join(labels)) if labels else None


def render(data, page, now):
    """Return (reply text, total pages) for one page of the schedule."""
    now = _now_cst(now)
    today = now.date()
    visible = _visible_events(data, today)
    if not visible:
        return EMPTY_TEXT, 1

    has_zh = any(event.get("lang") == "zh" for event, _, _ in visible)
    has_en = any(event.get("lang") != "zh" for event, _, _ in visible)
    mixed_sources = has_zh and has_en

    live_events = [item for item in visible if _is_live(item[0])]
    later_events = [item for item in visible if not _is_live(item[0])]

    lines = []
    if live_events:
        lines.append("【进行中（%d）】" % len(live_events))
        lines.extend(_event_line(event, start, end, mixed_sources) for event, start, end in live_events)
        if later_events:
            lines.append("")
            lines.append("【后续赛程（%d）】" % len(later_events))
            lines.extend(_event_line(event, start, end, mixed_sources) for event, start, end in later_events)
    else:
        lines.extend(_event_line(event, start, end, mixed_sources) for event, start, end in later_events)

    prefix = ["符文战场近期赛程（共 %d 场）" % len(visible)]
    stale = _stale_line(data, now)
    if stale:
        prefix.append(stale)
    prefix.append("")

    source_line = _source_line(visible)
    pages = _paginate_all(lines, prefix, source_line)
    total = len(pages)
    try:
        page_number = int(page)
    except (TypeError, ValueError):
        page_number = 0
    if page_number < 1 or page_number > total:
        return "页码无效，共 %d 页，请 @机器人 赛程 1 到 赛程 %d。" % (total, total), total
    return pages[page_number - 1], total


def render_reply(page, path=None, now=None):
    """Read the schedule file and render a reply; never raises on bad data."""
    target = SCHEDULE_FILE if path is None else path
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return EMPTY_TEXT
    except (OSError, ValueError, UnicodeDecodeError):
        return UNAVAILABLE_TEXT
    if not isinstance(data, dict) or not isinstance(data.get("events"), list) \
            or not isinstance(data.get("sources"), dict):
        return UNAVAILABLE_TEXT
    try:
        text, _ = render(data, page, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        return UNAVAILABLE_TEXT
    return text
