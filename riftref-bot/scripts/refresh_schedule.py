"""Refresh the Riftbound tournament schedule board.

Collects Chinese official-account poster events (OCR via tesseract) and
English events from the official riftboundop.com pages (static HTML), falling
back to zero.gg (rendered DOM via headless Chrome) when the official pages
fail.  Then writes an atomic JSON snapshot consumed by schedule_board.py.
The module has no import side effects: network and browser access only happen
when functions are called.
"""

import glob
import html
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

CN_API_URL = "https://lol-api.playloltcg.com/xcx/information/page"
RIFTBOUNDOP_HOME_URL = "https://riftboundop.com/"
RIFTBOUNDOP_SHOWDOWN_URL = "https://riftboundop.com/showdown-series/"
HOME_URL = "https://www.zero.gg/"
EVENTS_URL = "https://www.zero.gg/riftbound/events"
DETAIL_URL = "https://www.zero.gg/riftbound/events/"
MAX_UPCOMING_DETAILS = 8
LIVE_GRACE_DAYS = 1
INCLUDE_KEYWORDS = ("赛事手册", "赛前提醒", "全国公开赛")
EXCLUDE_KEYWORDS = ("城市挑战赛", "场外活动", "召唤师商店", "抽奖", "礼盒")
MAX_POST_AGE_DAYS = 120
MAX_IMAGES_PER_POST = 20
MAX_IMAGE_BYTES = 10_000_000
MAX_EVENT_SPAN_DAYS = 3
MAX_DAYS_AFTER_PUSH = 120

CST = timezone(timedelta(hours=8))
LOG = logging.getLogger(__name__)

_CITY = r"([一-鿿]{2,3})"
_CITY_PATTERNS = (
    r"[「『（(]" + _CITY + r"站[」』）)]",
    r"赛季" + _CITY + r"全国公开赛",
    r"(?:^|[\s｜丨|])" + _CITY + r"站",
    r"(?:^|[\s｜丨|])" + _CITY + r"全国公开赛",
)


def select_posts(items):
    """Filter the CN information list down to event-poster articles."""
    selected = []
    for item in items or []:
        name = str(item.get("name") or "")
        if not any(keyword in name for keyword in INCLUDE_KEYWORDS):
            continue
        if any(keyword in name for keyword in EXCLUDE_KEYWORDS):
            continue
        if not str(item.get("jumpUrl") or "").startswith("https://mp.weixin.qq.com/s/"):
            continue
        selected.append(item)
    return selected


def city_from_title(title):
    """Extract a 2-3 character Chinese city from an article title."""
    text = str(title or "")
    for pattern in _CITY_PATTERNS:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def event_name(title):
    """Strip the article-type prefix and trailing reminder phrases."""
    name = re.sub(r"^\s*(?:赛事手册|赛前提醒|赛事资讯)\s*[｜丨|]\s*", "", str(title or ""))
    name = re.sub(r"\s*(?:赛前提醒|由你开场)\s*[！!]*\s*$", "", name)
    return name.strip()


_CONFUSABLES = (("e", "2"), ("己", "2"), ("忆", "2"), ("上", "2"),
                ("Z", "2"), ("z", "2"), ("O", "0"), ("o", "0"),
                ("l", "1"), ("I", "1"), ("|", "1"))


def _reading_numbers(reading):
    text = str(reading)
    for old, new in _CONFUSABLES:
        text = text.replace(old, new)
    return [int(part) for part in re.findall(r"\d+", text)]


def _split_date_numbers(numbers):
    if len(numbers) >= 4:
        m1, d1, m2, d2 = numbers[:4]
        return m1, d1, m2, d2
    if len(numbers) == 3:
        m1, d1, d2 = numbers
        return m1, d1, m1, d2
    if len(numbers) == 2:
        m1, d1 = numbers
        return m1, d1, m1, d1
    return None


def _start_month_options(m1, m2):
    if 1 <= m1 <= 12:
        options = [(m1, False)]
        if m1 == 1:
            options.extend([(10, True), (11, True), (12, True)])
        return options
    if 1 <= m2 <= 12:
        return [(m2, True)]
    return []


def _end_month_options(start_month, m2):
    if 1 <= m2 <= 12:
        options = [(m2, False)]
        if start_month != m2:
            options.append((start_month, True))
        return options
    return [(start_month, True)]


def _candidate_dates(numbers, push_date):
    split = _split_date_numbers(numbers)
    if split is None:
        return []
    m1, d1, m2, d2 = split
    candidates = []
    for start_month, start_repaired in _start_month_options(m1, m2):
        year = push_date.year
        start = None
        for _ in range(3):
            try:
                attempt = date(year, start_month, d1)
            except ValueError:
                break
            if attempt >= push_date:
                start = attempt
                break
            year += 1
        if start is None:
            continue
        for end_month, end_substituted in _end_month_options(start_month, m2):
            end_year = start.year + (1 if end_month < start_month else 0)
            try:
                end = date(end_year, end_month, d2)
            except ValueError:
                continue
            span = (end - start).days
            if span < 0 or span > MAX_EVENT_SPAN_DAYS:
                continue
            if (start - push_date).days > MAX_DAYS_AFTER_PUSH:
                continue
            candidates.append((start, end, start_repaired or end_substituted))
    return candidates


def _date_text(start, end):
    text = "%d月%d日" % (start.month, start.day)
    if end != start:
        text += "-%d月%d日" % (end.month, end.day)
    return text


def _candidate_payload(candidate):
    return {"start": candidate["start"].isoformat(), "end": candidate["end"].isoformat(),
            "repaired": candidate["repaired"], "direct": candidate["direct"]}


def _low_result(reason, candidates):
    return {"start": None, "end": None, "confidence": "low", "date_text": None,
            "repaired": False, "candidates": candidates, "reason": reason}


def resolve_dates(readings, push_date):
    """Turn noisy poster OCR readings into one start/end date pair."""
    if isinstance(push_date, datetime):
        push_date = push_date.date()
    push_date = date(push_date.year, push_date.month, push_date.day)
    found = {}
    for reading in readings or []:
        numbers = _reading_numbers(reading)
        for start, end, repaired in _candidate_dates(numbers, push_date):
            key = (start, end)
            candidate = found.get(key)
            if candidate is None:
                candidate = {"start": start, "end": end, "repaired": False, "direct": 0}
                found[key] = candidate
            if repaired:
                candidate["repaired"] = True
            else:
                candidate["direct"] += 1
    ordered = list(found.values())
    payload = [_candidate_payload(candidate) for candidate in ordered]
    if not ordered:
        return _low_result("no_valid_date", payload)
    if len(ordered) == 1:
        candidate = ordered[0]
        confidence = "high" if candidate["direct"] >= 2 else "medium"
        return {"start": candidate["start"], "end": candidate["end"],
                "confidence": confidence, "date_text": _date_text(candidate["start"], candidate["end"]),
                "repaired": candidate["repaired"], "candidates": payload, "reason": None}
    most_digits = max(len(str(candidate["start"].month)) for candidate in ordered)
    preferred = [candidate for candidate in ordered
                 if len(str(candidate["start"].month)) == most_digits]
    weekend = [candidate for candidate in ordered if candidate["start"].weekday() in (4, 5, 6)]
    if len(preferred) == 1 and (not weekend or preferred[0] in weekend):
        candidate = preferred[0]
        return {"start": candidate["start"], "end": candidate["end"],
                "confidence": "medium", "date_text": _date_text(candidate["start"], candidate["end"]),
                "repaired": True, "candidates": payload, "reason": None}
    return _low_result("ambiguous_date", payload)


def _run_tesseract(image_path, language, psm, timeout=60):
    command = ["tesseract", image_path, "-", "-l", language, "--psm", str(psm)]
    completed = subprocess.run(command, capture_output=True, timeout=timeout)
    return completed.stdout.decode("utf-8", "replace")


def _tsv_groups(image_path):
    output = subprocess.run(["tesseract", image_path, "-", "-l", "chi_sim", "tsv"],
                            capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    groups = {}
    order = []
    for line in output.splitlines()[1:]:
        columns = line.split("\t")
        if len(columns) < 12:
            continue
        text = columns[11]
        if not text.strip():
            continue
        try:
            left, top, width, height = (int(columns[6]), int(columns[7]),
                                        int(columns[8]), int(columns[9]))
        except ValueError:
            continue
        key = (columns[1], columns[2], columns[3], columns[4])
        group = groups.get(key)
        if group is None:
            group = {"text": "", "left": left, "top": top, "bottom": top + height}
            groups[key] = group
            order.append(key)
        group["text"] += text
        group["left"] = min(group["left"], left)
        group["top"] = min(group["top"], top)
        group["bottom"] = max(group["bottom"], top + height)
    return [groups[key] for key in order]


def _ocr_readings(image, band):
    readings = []
    with tempfile.TemporaryDirectory() as directory:
        for scale in (2, 3, 4):
            resized = band.resize((band.width * scale, band.height * scale), Image.LANCZOS)
            binary = resized.convert("L").point(lambda value: 255 if value > 170 else 0)
            path = os.path.join(directory, "date-%d.png" % scale)
            binary.save(path)
            for language in ("chi_sim", "eng"):
                text = _run_tesseract(path, language, 7).strip()
                if text:
                    readings.append(text)
    return readings


def ocr_poster(image_bytes):
    """Return {"readings": [...], "venue": str} for a date poster, else None."""
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "poster.png")
        with open(path, "wb") as handle:
            handle.write(image_bytes)
        groups = _tsv_groups(path)
        joined = "".join(group["text"] for group in groups)
        if "比赛日期" not in joined:
            return None
        date_group = next((group for group in groups if "比赛日期" in group["text"]), None)
        if date_group is None:
            return None
        venue_group = next((group for group in groups
                            if group["top"] > date_group["top"]
                            and ("地" in group["text"] or "点" in group["text"])), None)
        if venue_group is None:
            return None
        image = Image.open(path)
        band = image.crop((0, date_group["bottom"], image.width, venue_group["top"]))
        readings = _ocr_readings(image, band)
        if not readings:
            return None
        venue_crop = image.crop((0, venue_group["bottom"], image.width,
                                 min(image.height, venue_group["bottom"] + 260)))
        venue_path = os.path.join(directory, "venue.png")
        venue_crop.save(venue_path)
        venue_text = _run_tesseract(venue_path, "chi_sim", 6)
        venue = " ".join(line.strip() for line in venue_text.splitlines() if line.strip())
        venue = venue.strip(" \t\r\n，,。.、；;：:（）()【】[]「」『』!！?？")
        return {"readings": readings, "venue": venue}


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
ARTICLE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://mp.weixin.qq.com/",
}
WEIXIN_HOST = "https://mp.weixin.qq.com"


def fetch(url, data=None, headers=None, timeout=20):
    """Default HTTP transport; tests inject their own callable."""
    request_headers = {"User-Agent": BROWSER_UA}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        url, data=data, headers=request_headers,
        method="POST" if data is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _post_path(jump_url):
    return urllib.parse.urlparse(str(jump_url)).path


def _article_images(html_text):
    if "未知错误" in html_text:
        raise ValueError("weixin unknown error page")
    match = re.search(r'id="js_content"[^>]*>(.*?)</div>', html_text, re.S)
    if match is None:
        raise ValueError("weixin article has no js_content")
    images = []
    for raw in re.findall(r'data-src="([^"]+)"', match.group(1)):
        url = html.unescape(raw)
        host = urllib.parse.urlparse(url).hostname or ""
        if host == "qpic.cn" or host.endswith(".qpic.cn"):
            images.append(url)
    return images[:MAX_IMAGES_PER_POST]


def _poster_for_post(jump_url, fetch_fn):
    article = fetch_fn(jump_url, headers=ARTICLE_HEADERS, timeout=20)
    html_text = article.decode("utf-8", "replace") if isinstance(article, bytes) else str(article)
    for image_url in _article_images(html_text):
        payload = fetch_fn(image_url, headers=ARTICLE_HEADERS, timeout=20)
        if len(payload) > MAX_IMAGE_BYTES:
            continue
        poster = ocr_poster(payload)
        if poster is not None:
            return poster
    return None


def _review_reason(result, city):
    if city is None:
        return "no_city"
    return result.get("reason") or "ambiguous_date"


def _cn_event(post, path, poster, result, city, fetched_at, push_date):
    return {
        "name": event_name(post.get("name")),
        "city": city,
        "country": "中国",
        "start": result["start"].isoformat() if result.get("start") else None,
        "end": result["end"].isoformat() if result.get("end") else None,
        "venue": poster.get("venue", ""),
        "source_url": WEIXIN_HOST + path,
        "lang": "zh",
        "confidence": result["confidence"],
        "fetched_at": fetched_at,
        "date_text": result.get("date_text"),
        "repaired": bool(result.get("repaired")),
        "push_date": push_date.isoformat(),
    }


def collect_cn(fetch, now, cache=None):
    """Collect Chinese poster events from the official information API."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    today = now.astimezone(CST).date()
    body = json.dumps({"pageNum": 1, "pageSize": 40}).encode("utf-8")
    raw = fetch(CN_API_URL, data=body,
                headers={"Content-Type": "application/json"}, timeout=20)
    payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    items = payload["result"]["list"]

    cache = dict(cache or {})
    events = []
    review = []
    fetched_at = now.isoformat()
    for post in select_posts(items):
        name = str(post.get("name") or "")
        jump_url = str(post.get("jumpUrl") or "")
        path = _post_path(jump_url)
        try:
            push_date = date.fromisoformat(str(post.get("pushDate"))[:10])
        except ValueError:
            continue
        if push_date < today - timedelta(days=MAX_POST_AGE_DAYS):
            continue
        if path in cache:
            poster = cache[path]
        else:
            try:
                poster = _poster_for_post(jump_url, fetch)
            except Exception as error:
                LOG.warning("schedule ocr failed for %s (%s)", path, type(error).__name__)
                continue
            cache[path] = poster
        if poster is None:
            LOG.info("schedule no date poster in %s", path)
            continue
        result = resolve_dates(poster.get("readings") or [], push_date)
        city = city_from_title(name)
        if city is None:
            result = dict(result, confidence="low")
        if result.get("repaired"):
            LOG.info("schedule date repaired for %s: %s -> %s",
                     path, " | ".join(poster.get("readings") or [])[:300], result.get("date_text"))
        event = _cn_event(post, path, poster, result, city, fetched_at, push_date)
        if result["confidence"] == "low":
            reason = _review_reason(result, city)
            event["reason"] = reason
            review.append(event)
            LOG.info("schedule needs review %s (%s)", path, reason)
        else:
            events.append(event)

    deduped = []
    seen = {}
    rank = {"high": 2, "medium": 1, "low": 0}
    for event in events:
        key = (event["city"], event["start"])
        existing = seen.get(key)
        if existing is None:
            seen[key] = event
            deduped.append(event)
        elif rank.get(event["confidence"], 0) > rank.get(existing["confidence"], 0):
            index = deduped.index(existing)
            deduped[index] = event
            seen[key] = event
    return {"events": deduped, "review": review, "cache": cache}


US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
}
US_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy",
}
COUNTRY_NAMES = {
    "usa": "United States", "us": "United States",
    "united states": "United States", "united states of america": "United States",
    "uk": "United Kingdom", "united kingdom": "United Kingdom",
}


def _clean_segment(segment):
    text = segment
    text = re.sub(r"\b[A-Z]{2,3}\s+\d{4,6}(?:-\d{4})?\b", " ", text)
    text = re.sub(r"\b[A-Z]\d[A-Z]\s*\d[A-Z]\d\b", " ", text)
    text = re.sub(r"\b\d{2,6}(?:-\d{2,6})?\b", " ", text)
    return re.sub(r"\s+", " ", text).strip(" ,")


def parse_address(address):
    """Split a zero.gg address into (city, country)."""
    parts = [part.strip() for part in str(address or "").split(",")]
    parts = [part for part in parts if part]
    if not parts:
        return None, None
    raw_country = _clean_segment(parts[-1])
    country_key = raw_country.casefold()
    if country_key in COUNTRY_NAMES:
        country = COUNTRY_NAMES[country_key]
    elif country_key in US_STATES:
        country = "United States"
    else:
        country = raw_country or None
    for part in reversed(parts[:-1]):
        city = _clean_segment(part)
        if not city:
            continue
        if city.isdigit() or city[0].isdigit():
            continue
        if city.casefold() in US_STATES or city.casefold() in US_STATE_ABBREVIATIONS:
            continue
        return city, country
    return None, country


MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
EVENT_LINK_RE = re.compile(r'<a\b[^>]*href="/riftbound/events/(\d+)"[^>]*>(.*?)</a>',
                           re.S | re.I)
CARD_LINK_RE = re.compile(
    r'<a\b[^>]*href="(?:https?://(?:www\.)?zero\.gg)?/riftbound/events/(\d+)'
    r'(?:[?#][^"]*)?"[^>]*>(.*?)</a>', re.S | re.I)
SPAN_TEXT_RE = re.compile(r"<span[^>]*>([^<]*)</span>", re.S)
LIST_DATE_RE = re.compile(r"^([A-Z][a-z]{2}) (\d{1,2}), (\d{4})$")
SIDE_EVENT_RE = re.compile(
    r"(?i)\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\s+\d{1,2}(?::\d{2})?\s*[ap]m\b")
UPCOMING_STATUS_RE = re.compile(r"(?i)\b(?:upcoming|starts\s+in|live)\b")
LIVE_STATUS_RE = re.compile(r"(?i)\blive\b")

_MONTH_NAME = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
_OPT_WEEKDAY = r"(?:[A-Z][a-z]{2,8},?\s+)?"
DETAIL_CROSS_YEAR_RE = re.compile(
    _OPT_WEEKDAY + _MONTH_NAME + r"\s+(\d{1,2}),?\s+(\d{4})\s*[–—-]\s*"
    + _OPT_WEEKDAY + _MONTH_NAME + r"\s+(\d{1,2}),?\s+(\d{4})\b")
DETAIL_RANGE_RE = re.compile(
    _OPT_WEEKDAY + _MONTH_NAME + r"\s+(\d{1,2})\s*[–—-]\s*"
    r"(?:" + _OPT_WEEKDAY + _MONTH_NAME + r"\s+)?(\d{1,2}),?\s+(\d{4})\b")
DETAIL_SINGLE_RE = re.compile(
    _OPT_WEEKDAY + _MONTH_NAME + r"\s+(\d{1,2}),?\s+(\d{4})\b")
H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.S | re.I)
TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.S | re.I)
TITLE_SEPARATOR_RE = re.compile(r"\s+[—–]\s+")
TITLE_SITE_SUFFIX_RE = re.compile(r"\s*[|｜]\s*zero\.gg\s*$", re.I)
_BLOCK_TAG_RE = re.compile(
    r"(?i)<br\s*/?>|</(?:div|p|h[1-6]|li|ul|ol|section|article|header|footer|"
    r"main|aside|nav|address|time|table|thead|tbody|tr|td|th|button|label|"
    r"form|fieldset|dt|dd|figure|figcaption|span)>")
_MONTH_WORD_RE = re.compile(
    r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b")
_NON_ADDRESS_RE = re.compile(
    r"(?i)\b(?:players?|starts?\s+in|upcoming|live|finished|your\s+time)\b")
_NAME_LABELS = {"address", "about", "date", "details", "events", "location",
                "riftbound", "time", "venue", "zero.gg"}
# Detail pages render section tabs as the first body lines; they are never
# event names even when they sit directly above the address.
SECTION_TITLES = ("Pairings", "Standings", "Decklists", "Results", "Schedule",
                  "Event details", "Participants", "Bracket", "Matchups",
                  "Rounds", "Live", "Upcoming", "Finished")
_SECTION_KEYS = {title.casefold() for title in SECTION_TITLES} | _NAME_LABELS


def _is_section_title(text):
    normalized = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
    return normalized.strip(" :·•-—") in _SECTION_KEYS


def _strip_tags(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _month_number(name):
    return MONTHS.get(name.strip()[:3].casefold())


def _visible_lines(html_text):
    """Split rendered HTML into the text lines a browser would show."""
    text = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", str(html_text or ""))
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    lines = []
    for raw in html.unescape(text).splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if line:
            lines.append(line)
    return lines


def _single_detail_date(text):
    match = DETAIL_SINGLE_RE.search(text)
    if match is None:
        return None
    month = _month_number(match.group(1))
    if month is None:
        return None
    try:
        parsed = date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None
    return parsed, parsed


def _range_detail_date(text):
    match = DETAIL_CROSS_YEAR_RE.search(text)
    if match is not None:
        start_month = _month_number(match.group(1))
        end_month = _month_number(match.group(4))
        if start_month is None or end_month is None:
            return None
        try:
            start = date(int(match.group(3)), start_month, int(match.group(2)))
            end = date(int(match.group(6)), end_month, int(match.group(5)))
        except ValueError:
            return None
        return (start, end) if end >= start else None
    match = DETAIL_RANGE_RE.search(text)
    if match is None:
        return None
    start_month = _month_number(match.group(1))
    end_month = _month_number(match.group(3)) if match.group(3) else start_month
    if start_month is None or end_month is None:
        return None
    end_year = int(match.group(5))
    start_year = end_year - 1 if end_month < start_month else end_year
    try:
        start = date(start_year, start_month, int(match.group(2)))
        end = date(end_year, end_month, int(match.group(4)))
    except ValueError:
        return None
    return (start, end) if end >= start else None


def _detail_dates(lines):
    """Pick the first date range on the page, else the first single date.

    Detail pages render lines such as ``Sat, Nov 21, 2026 · 10:00 AM PST``
    and sometimes a range like ``Nov 21–23, 2026``.  Times and timezone
    abbreviations (PST, your time) are ignored: the schedule stores local
    event dates only.
    """
    single = None
    for line in lines:
        ranged = _range_detail_date(line)
        if ranged is not None:
            return ranged
        if single is None:
            single = _single_detail_date(line)
    return single


def _looks_like_address(line):
    if _MONTH_WORD_RE.search(line) or _NON_ADDRESS_RE.search(line):
        return False
    parts = [part.strip() for part in line.split(",") if part.strip()]
    if len(parts) < 2:
        return False
    last = parts[-1].casefold()
    known_last = (last in COUNTRY_NAMES or last in US_STATES
                  or last in US_STATE_ABBREVIATIONS)
    if len(parts) == 2 and not known_last:
        return False
    if not re.search(r"\d", line) and not known_last:
        return False
    city, country = parse_address(line)
    return bool(city or country)


def _detail_title_name(html_text):
    """Return the event name from a zero.gg detail page ``<title>``.

    Detail titles look like ``Gen.G Showdown Series — Pairings | zero.gg``:
    the event name precedes the section separator and the site suffix follows.
    A title without that separator (for example ``Events | zero.gg``) yields
    ``None`` so the caller can fall back to the page heading or address line.
    """
    match = TITLE_RE.search(str(html_text or ""))
    if match is None:
        return None
    title = TITLE_SITE_SUFFIX_RE.sub("", _strip_tags(match.group(1))).strip()
    parts = TITLE_SEPARATOR_RE.split(title, maxsplit=1)
    if len(parts) < 2:
        return None
    candidate = parts[0].strip()
    if not candidate or _is_section_title(candidate):
        return None
    return candidate


def parse_event_detail(html_text, card_name=None):
    """Parse one rendered zero.gg detail page.

    Returns ``{"name", "address", "city", "country", "start", "end"}`` with
    ``date`` objects for the dates, or ``None`` when the page did not render
    the event name/date.  A missing address yields city ``待定``.

    ``card_name`` is the first line of the events-list card that links to
    this page and wins over anything rendered in the detail body.  Without
    it the name comes from the detail ``<title>`` (the part before `` — ``),
    then the page heading, then the line above the address line.
    """
    lines = _visible_lines(html_text)
    dates = _detail_dates(lines)
    if dates is None:
        return None
    address = next((line for line in lines if _looks_like_address(line)), None)
    name = None
    if card_name and not _is_section_title(card_name):
        name = _strip_tags(card_name)
    if name is None:
        name = _detail_title_name(html_text)
    if name is None:
        for match in H1_RE.finditer(str(html_text or "")):
            candidate = _strip_tags(match.group(1))
            if candidate and not _is_section_title(candidate):
                name = candidate
                break
    if name is None and address is not None:
        for line in reversed(lines[:lines.index(address)]):
            if _is_section_title(line):
                continue
            if _detail_dates([line]) is not None:
                continue
            name = line
            break
    if name is None:
        return None
    city, country = parse_address(address) if address else (None, None)
    return {"name": name, "address": address, "city": city or "待定",
            "country": country, "start": dates[0], "end": dates[1]}


def _parse_home_dates(text, today):
    match = re.match(r"\s*([A-Za-z]+)\s+(\d{1,2})\s*[–-]\s*(?:([A-Za-z]+)\s+)?(\d{1,2})\s*$",
                     text)
    if match is None:
        return None
    start_month = _month_number(match.group(1))
    end_month = _month_number(match.group(3)) if match.group(3) else start_month
    if start_month is None or end_month is None:
        return None
    start_day, end_day = int(match.group(2)), int(match.group(4))
    try:
        start = date(today.year, start_month, start_day)
        if start < today - timedelta(days=7):
            start = date(today.year + 1, start_month, start_day)
        end_year = start.year + (1 if end_month < start_month else 0)
        end = date(end_year, end_month, end_day)
    except ValueError:
        return None
    return start, end


def _en_event(name, city, country, start, end, venue, source_url, status=None):
    event = {"name": name, "city": city, "country": country,
             "start": start.isoformat(), "end": end.isoformat(),
             "venue": venue, "source_url": source_url, "lang": "en",
             "confidence": "high", "fetched_at": None}
    if status:
        event["status"] = status
    return event


def _home_events(home_html, today):
    marker = home_html.find("Upcoming Regional Championships")
    if marker < 0:
        return []
    section = home_html[marker:]
    closing = section.find("</section>")
    if closing >= 0:
        section = section[:closing]
    starts = [match.start() for match in
              re.finditer(r'title="Regional Championship"', section)]
    events = []
    for index, position in enumerate(starts):
        chunk = section[position:starts[index + 1] if index + 1 < len(starts) else len(section)]
        paragraphs = re.findall(r"<p[^>]*>(.*?)</p>", chunk, re.S)
        if len(paragraphs) < 2:
            continue
        city = _strip_tags(paragraphs[0])
        parsed = _parse_home_dates(_strip_tags(paragraphs[1]), today)
        if not city or parsed is None:
            continue
        start, end = parsed
        if end < today:
            continue
        events.append(_en_event("Regional Championship", city, None, start, end,
                                None, HOME_URL))
    return events


def _list_events(events_html, today):
    cards = []
    for match in EVENT_LINK_RE.finditer(events_html):
        card_id, body = match.group(1), match.group(2)
        spans = [_strip_tags(text) for text in SPAN_TEXT_RE.findall(body)]
        spans = [text for text in spans if text]
        date_text = None
        for text in reversed(spans):
            if LIST_DATE_RE.match(text):
                date_text = text
                break
        if date_text is None or len(spans) < 2:
            continue
        name, address = spans[0], spans[1]
        month = _month_number(date_text[:3])
        if month is None:
            continue
        try:
            start = date(int(date_text.split(", ")[-1]), month,
                         int(date_text.split(" ")[1].rstrip(",")))
        except ValueError:
            continue
        cards.append({"id": card_id, "name": name, "address": address,
                      "start": start, "side": bool(SIDE_EVENT_RE.search(name))})
    main = [card for card in cards if not card["side"]]
    side = [card for card in cards if card["side"]]
    events = []
    for card in main:
        end = card["start"]
        main_name = re.sub(r"\s+", " ", card["name"]).strip().casefold()
        for other in side:
            other_name = re.sub(r"\s+", " ", other["name"]).strip().casefold()
            if other_name.endswith(" - " + main_name) and other["start"] > end:
                end = other["start"]
        if end < today:
            continue
        city, country = parse_address(card["address"])
        events.append(_en_event(card["name"], city, country, card["start"], end,
                                card["address"] or None,
                                "https://www.zero.gg/riftbound/events/" + card["id"]))
    return events


def _card_name(body):
    """Return the event name from one rendered list card.

    A zero.gg card renders its name first, then the address, player count and
    status.  The name is the first span that is neither a section heading nor
    the address/status part; cards whose text was flattened still fall back to
    the text preceding the address.
    """
    spans = [_strip_tags(text) for text in SPAN_TEXT_RE.findall(body)]
    spans = [text for text in spans if text]
    for span in spans:
        if _is_section_title(span) or _NON_ADDRESS_RE.search(span):
            continue
        if _looks_like_address(span):
            continue
        return span
    text = _strip_tags(body)
    address = next((span for span in spans if _looks_like_address(span)), None)
    if address is not None:
        index = text.find(address)
        if index > 0:
            candidate = text[:index].strip(" ·-—|")
            if candidate and not _is_section_title(candidate):
                return candidate
    return None


def _card_status_text(body):
    """Return the trailing status line of one rendered list card.

    The event name, address and player count render first; the card status
    (``LIVE``/``UPCOMING``/``Starts in …``) is the last visible line.  Only
    this text decides the live flag, so an event merely *named* like
    ``Riftbound Live Qualifier`` is not mistaken for a live event.
    """
    lines = _visible_lines(body)
    return lines[-1] if lines else ""


def _upcoming_cards(events_html):
    """Return active event cards (UPCOMING / STARTS IN / LIVE) in page order."""
    cards = []
    seen = set()
    for match in CARD_LINK_RE.finditer(events_html):
        event_id = match.group(1)
        text = _strip_tags(match.group(2))
        if not UPCOMING_STATUS_RE.search(text) or event_id in seen:
            continue
        seen.add(event_id)
        cards.append({"id": event_id, "url": DETAIL_URL + event_id,
                      "name": _card_name(match.group(2)), "text": text,
                      "live": LIVE_STATUS_RE.search(
                          _card_status_text(match.group(2))) is not None})
    return cards


def _normalized(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _completeness(event):
    """Rank how much useful information an event carries.

    Used when two sources describe the same (name, city, start) event: the
    entry with more filled fields wins, and ties keep the first entry (the
    Chinese/homepage source is processed first).
    """
    filled = sum(1 for field in ("venue", "country", "date_text")
                 if str(event.get(field) or "").strip())
    ranged = bool(event.get("start") and event.get("end")
                  and str(event["end"]) > str(event["start"]))
    return (filled, ranged, bool(str(event.get("venue") or "").strip()))


REGIONAL_CHAMPIONSHIP = "regional championship"


def _name_key(name):
    """Canonicalise regional-championship titles for deduplication.

    The homepage card only exposes the generic name ``Regional
    Championship`` while a detail page renders the full title (for example
    ``Riftbound Regional Championship: Las Vegas``).  Treating every title
    that contains that phrase as the same name lets the two entries merge;
    the city and start date still keep different regionals apart.
    """
    normalized = _normalized(name)
    if REGIONAL_CHAMPIONSHIP in normalized:
        return REGIONAL_CHAMPIONSHIP
    return normalized


def _event_key(event):
    return (_name_key(event.get("name")), _normalized(event.get("city")),
            str(event.get("start") or ""))


def _dedupe_events(events):
    deduped = {}
    order = []
    for event in events:
        key = _event_key(event)
        existing = deduped.get(key)
        if existing is None:
            deduped[key] = event
            order.append(key)
        else:
            keeper = existing
            if _completeness(event) > _completeness(existing):
                keeper = event
                deduped[key] = event
            if event.get("status") == "live" or existing.get("status") == "live":
                keeper["status"] = "live"
    return [deduped[key] for key in order]


def _keep_for_schedule(event, today):
    """Return whether an event still belongs on the board.

    Card dates are local to the event, so a Saturday morning event on the US
    west coast is already Sunday in Beijing; the strict ``end >= today``
    cutoff would drop the live rows this feature exists for.  Live events
    therefore stay for one extra day.  Non-live events keep the old cutoff.
    """
    end = date.fromisoformat(event["end"])
    if end >= today:
        return True
    return (event.get("status") == "live"
            and end >= today - timedelta(days=LIVE_GRACE_DAYS))


def parse_zerogg(home_html, events_html, today, load_detail=None,
                 limit=MAX_UPCOMING_DETAILS):
    """Parse the rendered zero.gg home and events pages into event dicts.

    The homepage regional-championship cards are parsed from their static
    markup.  The events page contributes cards marked ``UPCOMING``,
    ``STARTS IN`` or ``LIVE``: each of the first ``limit`` cards is expanded
    by calling ``load_detail(url)`` (a renderer) so the detail page can supply
    the name, address and dated (with year) start/end.  Cards the page marks
    ``LIVE`` produce events carrying ``"status": "live"``; the flag survives
    deduplication against the same event from another card.  A failing detail
    page is logged and skipped without affecting the other cards.
    """
    if "Upcoming Regional Championships" not in home_html \
            and not EVENT_LINK_RE.search(home_html) \
            and not EVENT_LINK_RE.search(events_html):
        raise ValueError("zero.gg pages did not render event markup")
    events = _home_events(home_html, today) + _list_events(events_html, today)
    if load_detail is not None:
        for card in _upcoming_cards(events_html)[:limit]:
            try:
                detail_html = load_detail(card["url"])
                detail = parse_event_detail(detail_html, card_name=card.get("name"))
            except Exception as error:
                LOG.warning("schedule upcoming detail failed for %s (%s)",
                            card["url"], type(error).__name__)
                continue
            if detail is None:
                LOG.warning("schedule upcoming detail has no name/date for %s",
                            card["url"])
                continue
            events.append(_en_event(detail["name"], detail["city"], detail["country"],
                                    detail["start"], detail["end"], detail["address"],
                                    card["url"],
                                    status="live" if card.get("live") else None))
    upcoming = [event for event in events if _keep_for_schedule(event, today)]
    return _dedupe_events(upcoming)


_RB_MONTH = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
             r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
             r"Nov(?:ember)?|Dec(?:ember)?)")
_RB_WEEKDAY = r"(?:[A-Z][a-z]{2,8},?\s+)?"
_RB_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_RB_RANGE_RE = re.compile(
    _RB_WEEKDAY + _RB_MONTH + r"\.?\s+" + _RB_DAY + r",?\s+(\d{4})\s*[–—−-]\s*"
    r"(?:" + _RB_MONTH + r"\.?\s+)?" + _RB_DAY + r",?\s+(\d{4})", re.I)
_RB_SINGLE_RE = re.compile(
    _RB_WEEKDAY + _RB_MONTH + r"\.?\s+" + _RB_DAY + r",?\s+(\d{4})", re.I)


def _rb_single_date(text):
    match = _RB_SINGLE_RE.search(str(text or ""))
    if match is None:
        return None
    month = _month_number(match.group(1))
    if month is None:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None


def _rb_date_range(text):
    """Parse the first dated range in ``text`` (a single date counts as one)."""
    match = _RB_RANGE_RE.search(str(text or ""))
    if match is None:
        single = _rb_single_date(text)
        return (single, single) if single is not None else None
    start_month = _month_number(match.group(1))
    end_month = _month_number(match.group(4)) if match.group(4) else start_month
    if start_month is None or end_month is None:
        return None
    try:
        start = date(int(match.group(3)), start_month, int(match.group(2)))
        end = date(int(match.group(6)), end_month, int(match.group(5)))
    except ValueError:
        return None
    return (start, end) if end >= start else None


def _rb_status(start, end, today):
    """Return ``live`` while the event runs, including the western grace day.

    Table dates carry no time or timezone: a Saturday event on the US west
    coast is already Sunday in Beijing, so the Beijing date can be one day
    past the stored end while the event is still running.  Keep the live
    flag for ``LIVE_GRACE_DAYS`` after the end date; the board already keeps
    live rows for the same grace (see ``_keep_for_schedule``).
    """
    if start <= today <= end + timedelta(days=LIVE_GRACE_DAYS):
        return "live"
    return None


def _rb_title(value):
    title = re.sub(r"\s+", " ", _strip_tags(value or "")).strip()
    if title.isupper():
        # Cards render titles in all caps; store the readable form.
        title = " ".join(word.capitalize() for word in title.split())
    return title


def _rb_home_events(home_html, today):
    """Parse the homepage ``UPCOMING REGIONALS`` block.

    The block is the official site's own upcoming list and sometimes lags
    reality (the fixture still shows the Nov 6-8 European regional).  Cards
    are kept with the dates shown; ``collect_en`` applies the board cutoff
    after parsing so a stale card never reaches the snapshot.
    """
    text = str(home_html or "")
    marker = text.find("UPCOMING REGIONALS")
    if marker < 0:
        raise ValueError("riftboundop home has no UPCOMING REGIONALS block")
    section = text[marker:]
    closing = section.lower().find("</section>")
    if closing >= 0:
        section = section[:closing]

    events = []
    for card in re.finditer(r"<a\b([^>]*)>(.*?)</a>", section, re.S | re.I):
        attrs, body = card.group(1), card.group(2)
        parsed_dates = _rb_date_range(_strip_tags(body))
        if parsed_dates is None:
            continue
        heading = re.search(r"<h5\b[^>]*>(.*?)</h5>", body, re.S | re.I)
        name = _rb_title(heading.group(1)) if heading is not None else ""
        city = country = None
        for paragraph in re.findall(r"<p\b[^>]*>(.*?)</p>", body, re.S | re.I):
            candidate = _strip_tags(paragraph)
            if not candidate or _MONTH_WORD_RE.search(candidate):
                continue
            parsed_city, parsed_country = parse_address(candidate)
            if parsed_city:
                city, country = parsed_city, parsed_country
                break
        if not name or city is None:
            continue
        start, end = parsed_dates
        href = re.search(r"""href=["']([^"']+)["']""", attrs)
        source_url = (urllib.parse.urljoin(RIFTBOUNDOP_HOME_URL, html.unescape(href.group(1)))
                      if href else RIFTBOUNDOP_HOME_URL)
        events.append(_en_event(name, city, country, start, end, None, source_url,
                                status=_rb_status(start, end, today)))
    return events


def _rb_showdown_table(showdown_html):
    for match in re.finditer(r"<table\b[^>]*>.*?</table>", str(showdown_html or ""),
                             re.S | re.I):
        text = _strip_tags(match.group(0)).casefold()
        if all(word in text for word in ("date", "organizer", "venue", "city")):
            return match.group(0)
    raise ValueError("riftboundop showdown page has no schedule table")


def _rb_organizer(cell):
    name = re.sub(r"\s+", " ", _strip_tags(cell)).strip()
    return re.sub(r"\s+Esports\s*$", "", name, flags=re.I).strip()


def _rb_showdown_events(showdown_html, today):
    """Parse the showdown-series schedule table into event dicts."""
    table = _rb_showdown_table(showdown_html)
    events = []
    for row in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", table, re.S | re.I):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row.group(1), re.S | re.I)
        if len(cells) < 5:
            continue
        start = _rb_single_date(_strip_tags(cells[0]))
        if start is None or start < today - timedelta(days=LIVE_GRACE_DAYS):
            continue
        organizer = _rb_organizer(cells[1])
        city, country = parse_address(_strip_tags(cells[3]))
        if not organizer or city is None:
            continue
        link = re.search(r"""<a\b[^>]*href=["']([^"']+)["']""", cells[4], re.I)
        source_url = (urllib.parse.urljoin(RIFTBOUNDOP_SHOWDOWN_URL,
                                           html.unescape(link.group(1)))
                      if link else RIFTBOUNDOP_SHOWDOWN_URL)
        end = start
        events.append(_en_event(organizer + " Showdown Series", city, country,
                                start, end, _strip_tags(cells[2]), source_url,
                                status=_rb_status(start, end, today)))
    return events


def parse_riftboundop(home_html, showdown_html, today):
    """Parse both official riftboundop.com pages into event dicts.

    Pure function: no network access.  The homepage block contributes
    regional championships (name, date range, city/country) and the showdown
    page contributes ``<Organizer> Showdown Series`` rows.  Showdown rows
    older than the live grace day are dropped here; homepage cards are the
    site's curated upcoming list and are cut off in ``collect_en``.
    """
    if isinstance(today, datetime):
        today = today.date()
    events = _rb_home_events(home_html, today) + _rb_showdown_events(showdown_html, today)
    return {"events": _dedupe_events(events)}


def _rb_promoted_regional_titles(home_html):
    """Return normalised regional-championship promo headings on the page."""
    titles = []
    for match in re.finditer(r"<h4\b[^>]*>(.*?)</h4>", str(home_html or ""),
                             re.S | re.I):
        title = _rb_title(match.group(1))
        if "regional championship" in title.casefold():
            titles.append(_normalized(title))
    return titles


def _rb_needs_regional_supplement(home_html, events):
    """Whether the home page promotes a regional its dated cards do not cover.

    The North American championship sits in its own promo block with no date;
    only zero.gg's homepage carries that date.  When every promoted heading is
    already represented by a parsed card the supplement is skipped, so
    zero.gg stays untouched whenever the official page is complete.
    """
    covered = {_normalized(event.get("name")) for event in events}
    return any(title not in covered
               for title in _rb_promoted_regional_titles(home_html))


def _supplement_regionals(fetch, today, events):
    """Merge zero.gg's homepage regional cards into the official events.

    Only the static homepage is fetched (the section is server-rendered), so
    no headless renderer is involved.  A failure here is logged and leaves
    the official events untouched.
    """
    try:
        home_html = _text_payload(fetch(HOME_URL, timeout=20))
    except Exception as error:
        LOG.warning("schedule en regional supplement failed (%s)",
                    type(error).__name__)
        return events
    extras = _home_events(home_html, today)
    LOG.info("schedule en regional supplement: zero.gg (%d events)", len(extras))
    return _dedupe_events(events + extras)


def _text_payload(payload):
    return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)


def _collect_zerogg_en(render, today):
    home_html = render(HOME_URL)
    events_html = render(EVENTS_URL)
    return parse_zerogg(home_html, events_html, today, load_detail=render)


def collect_en(render, now, fetch=None):
    """Collect English events, preferring the official riftboundop.com pages.

    The official pages are static HTML, so they use the ``fetch`` transport
    and never touch the headless renderer.  When both pages parse, zero.gg is
    not rendered; its static homepage is read only to fill a promoted
    regional that the official dated cards do not cover (the NA championship
    has no date on riftboundop.com).  Any fetch/parse failure logs the
    failing source and falls back to the existing zero.gg path.  ``fetch=None``
    keeps the legacy zero.gg-only behaviour for callers that do not inject a
    transport.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    today = now.astimezone(CST).date()
    if fetch is None:
        events = _collect_zerogg_en(render, today)
        LOG.info("schedule en source: zero.gg (%d events)", len(events))
    else:
        try:
            home_html = _text_payload(fetch(RIFTBOUNDOP_HOME_URL, timeout=20))
            showdown_html = _text_payload(fetch(RIFTBOUNDOP_SHOWDOWN_URL, timeout=20))
            events = parse_riftboundop(home_html, showdown_html, today)["events"]
            LOG.info("schedule en source: riftboundop (%d events)", len(events))
            if _rb_needs_regional_supplement(home_html, events):
                events = _supplement_regionals(fetch, today, events)
        except Exception as error:
            LOG.warning("schedule en source: riftboundop failed (%s); using zero.gg",
                        type(error).__name__)
            events = _collect_zerogg_en(render, today)
            LOG.info("schedule en source: zero.gg (%d events)", len(events))
    events = [event for event in events if _keep_for_schedule(event, today)]
    fetched_at = now.isoformat()
    for event in events:
        event["fetched_at"] = fetched_at
    return events


def _browser_binary():
    cache = os.path.join(os.path.expanduser("~"), ".cache", "ms-playwright")
    for pattern, needs_headless in (
            (os.path.join(cache, "chromium_headless_shell-*", "chrome-linux", "headless_shell"), False),
            (os.path.join(cache, "chromium-*", "chrome-linux", "chrome"), True)):
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches:
            return matches[0], needs_headless
    raise RuntimeError("headless browser not found")


def render(url):
    """Render a JS-heavy page to DOM with headless Chromium."""
    binary, needs_headless = _browser_binary()
    with tempfile.TemporaryDirectory() as profile:
        command = [binary]
        if needs_headless:
            command.append("--headless")
        command.extend(["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                        "--user-data-dir=" + profile, "--virtual-time-budget=15000",
                        "--dump-dom", url])
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.communicate()
            raise
        if process.returncode != 0 and not stdout:
            raise RuntimeError("headless render failed: %s" %
                               stderr.decode("utf-8", "replace")[-300:])
        return stdout.decode("utf-8", "replace")


def _previous_parts(previous, language):
    if not isinstance(previous, dict):
        return [], [], {}, None
    events = [event for event in previous.get("events") or []
              if isinstance(event, dict) and event.get("lang") == language]
    review = [item for item in previous.get("review") or []
              if isinstance(item, dict) and item.get("lang") == language]
    sources = previous.get("sources") if isinstance(previous.get("sources"), dict) else {}
    source = sources.get("cn" if language == "zh" else "en") or {}
    last_success = source.get("last_success") if isinstance(source, dict) else None
    return events, review, source if isinstance(source, dict) else {}, last_success


def _success_source(count, now):
    return {"ok": True, "stale": False, "error": None,
            "last_success": now.isoformat(), "count": count}


def _failure_source(source, last_success, count, error):
    return {"ok": False, "stale": True, "error": type(error).__name__,
            "last_success": last_success, "count": count}


def build_schedule(previous, cn, en, now):
    """Merge both sources with the previous snapshot into one document."""
    if isinstance(cn, Exception):
        cn_events, cn_review, _, cn_last = _previous_parts(previous, "zh")
        cn_source = _failure_source({}, cn_last, len(cn_events), cn)
        cache = previous.get("ocr_cache") if isinstance(previous, dict) else {}
        cache = cache if isinstance(cache, dict) else {}
        LOG.warning("schedule cn fetch failed (%s)", type(cn).__name__)
    else:
        cn_events = [event for event in (cn.get("events") or [])
                     if isinstance(event, dict) and event.get("confidence") != "low"]
        cn_review = list(cn.get("review") or [])
        cache = dict(cn.get("cache") or {})
        cn_source = _success_source(len(cn_events), now)

    if isinstance(en, Exception):
        en_events, _, _, en_last = _previous_parts(previous, "en")
        en_source = _failure_source({}, en_last, len(en_events), en)
        LOG.warning("schedule en fetch failed (%s)", type(en).__name__)
    else:
        en_events = [event for event in (en or [])
                     if isinstance(event, dict) and event.get("confidence") != "low"]
        en_source = _success_source(len(en_events), now)

    merged = []
    positions = {}
    for language_events in (cn_events, en_events):
        for event in sorted(language_events, key=lambda item: (
                str(item.get("start") or ""), str(item.get("end") or ""),
                str(item.get("name") or ""))):
            key = _event_key(event)
            position = positions.get(key)
            if position is None:
                positions[key] = len(merged)
                merged.append(event)
            elif _completeness(event) > _completeness(merged[position]):
                merged[position] = event

    return {"version": 1, "generated_at": now.isoformat(),
            "sources": {"cn": cn_source, "en": en_source},
            "events": merged, "review": cn_review, "ocr_cache": cache}


def _read_previous(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _now_from_argument(value):
    if not value:
        return datetime.now(CST)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CST)
    return parsed


def _write_atomic(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".schedule-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def main(argv=None, fetch=None, render=None):
    """Run one refresh and write the JSON snapshot; return a process code."""
    import argparse
    parser = argparse.ArgumentParser(description="Refresh the Riftbound schedule board")
    parser.add_argument("--output", required=True)
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    now = _now_from_argument(args.now)
    fetch_fn = fetch if fetch is not None else globals()["fetch"]
    render_fn = render if render is not None else globals()["render"]

    previous = _read_previous(args.output)
    cache = previous.get("ocr_cache") if isinstance(previous, dict) else None
    if not isinstance(cache, dict):
        cache = None
    try:
        cn = collect_cn(fetch_fn, now, cache=cache)
    except Exception as error:
        cn = error
    try:
        en = collect_en(render_fn, now, fetch=fetch_fn)
    except Exception as error:
        en = error
    document = build_schedule(previous, cn, en, now)
    _write_atomic(args.output, document)
    LOG.info("schedule wrote %d events, %d for review",
             len(document["events"]), len(document["review"]))
    return 1 if isinstance(cn, Exception) and isinstance(en, Exception) else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
