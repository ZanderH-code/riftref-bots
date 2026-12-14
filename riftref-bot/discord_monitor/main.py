"""Polling pipeline and service loop for the Discord channel monitor.

Messages are written atomically to the bot's shared ``X_OUTBOX_DIR`` and
``bot.py`` delivers them to QQ groups.  The first poll for a channel only
records the newest message id so historical messages are never flooded.
"""

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .client import DiscordClient
from .config import ConfigError, load_config
from .state import StateStore
from .translate import translate as translate_text

logger = logging.getLogger("discord_monitor")

DEFAULT_CONFIG_PATH = "/home/ubuntu/riftref-bot/discord-monitor.json"
DEFAULT_STATE_PATH = "/home/ubuntu/riftref-bot/discord-monitor-state.json"
DEFAULT_OUTBOX_DIR = "/home/ubuntu/riftref-bot/x-outbox"
HEARTBEAT_NAME = "discord-heartbeat.json"
ALERT_TEXT = "⚠️ Discord 监控连续 3 次取数失败（#%s），请检查 Bot Token、频道权限或网络。"
ALERT_AFTER_FAILURES = 3
ALERT_COOLDOWN_SECONDS = 3600
MAX_ITEMS_PER_POLL = 10
MAX_IMAGES_PER_MESSAGE = 6
UNAVAILABLE_MARKER = "（译文不可用）"

_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_UNDERLINE_RE = re.compile(r"__(.+?)__")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_]+):\d+>")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


@dataclass
class Deps:
    outbox_dir: str = DEFAULT_OUTBOX_DIR
    translate: object = translate_text


def _timestamp(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return int(now.timestamp())
    return int(float(now))


def _now_iso(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.fromtimestamp(float(now), timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".dc-bin-", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path, payload):
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(path, data)


def write_heartbeat(directory, ok, errors, now=None):
    _atomic_write_json(
        Path(directory) / HEARTBEAT_NAME,
        {"ts": _timestamp(now), "ok": bool(ok), "errors": list(errors)},
    )


def _msg_id(message):
    try:
        return int(message["id"])
    except (KeyError, TypeError, ValueError):
        return None


def _eligible(message, channel):
    if not isinstance(message, dict):
        return False
    author = message.get("author") if isinstance(message.get("author"), dict) else {}
    author_id = str(author.get("id") or "")
    webhook_id = str(message.get("webhook_id") or "")
    is_bot = bool(author.get("bot")) or bool(webhook_id)
    if channel.only_bots and not is_bot:
        return False
    if channel.author_ids and author_id not in channel.author_ids:
        return False
    if channel.webhook_ids and webhook_id not in channel.webhook_ids:
        return False
    return True


def clean_markdown(text):
    if not isinstance(text, str):
        return ""
    text = _HEADING_RE.sub("", text)
    text = _BOLD_RE.sub(r"\1", text)
    text = _UNDERLINE_RE.sub(r"\1", text)
    text = _CUSTOM_EMOJI_RE.sub(r":\1:", text)
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def extract_text(message):
    parts = []
    content = clean_markdown(message.get("content") or "")
    if content:
        parts.append(content)
    for embed in message.get("embeds") or ():
        if not isinstance(embed, dict):
            continue
        title = clean_markdown(embed.get("title") or "")
        desc = clean_markdown(embed.get("description") or "")
        if title:
            parts.append(title)
        if desc:
            parts.append(desc)
        for field in embed.get("fields") or ():
            if not isinstance(field, dict):
                continue
            fname = clean_markdown(field.get("name") or "")
            fval = clean_markdown(field.get("value") or "")
            if fname and fval:
                parts.append(f"{fname}: {fval}")
            elif fval:
                parts.append(fval)
    return "\n".join(p for p in parts if p).strip()


def extract_image_urls(message):
    urls = []
    seen = set()

    def _add(url):
        if isinstance(url, str) and url.startswith(("https://", "http://")) and url not in seen:
            seen.add(url)
            urls.append(url)

    for att in message.get("attachments") or ():
        if not isinstance(att, dict):
            continue
        ctype = str(att.get("content_type") or "").lower()
        fname = str(att.get("filename") or "").lower()
        if ctype.startswith("image/") or fname.endswith(_IMAGE_EXTS):
            _add(att.get("url") or att.get("proxy_url"))

    for embed in message.get("embeds") or ():
        if not isinstance(embed, dict):
            continue
        img = embed.get("image")
        if isinstance(img, dict):
            _add(img.get("url") or img.get("proxy_url"))
        thumb = embed.get("thumbnail")
        if isinstance(thumb, dict):
            _add(thumb.get("url") or thumb.get("proxy_url"))

    return urls[:MAX_IMAGES_PER_MESSAGE]


def build_text(raw_text, channel, deps, translate_enabled, has_images):
    prefix = channel.prefix or f"【Discord #{channel.name}】"
    if not raw_text:
        return f"{prefix} 新卡发布" if has_images else ""
    if not translate_enabled:
        return f"{prefix}\n{raw_text}"
    try:
        translated = deps.translate(raw_text)
    except Exception:
        translated = None
    if isinstance(translated, str) and translated.strip():
        translated = translated.strip()
        if translated == raw_text:
            return f"{prefix}\n{raw_text}"
        if "\n" not in raw_text and "\n" not in translated:
            return f"{prefix}\n{translated}\n（原文：{raw_text}）"
        return f"{prefix}\n{translated}\n\n原文：\n{raw_text}"
    return f"{prefix}\n{raw_text}\n{UNAVAILABLE_MARKER}"


def _alert(directory, channel, now):
    identifier = f"discord-alert-{channel.channel_id}-{_timestamp(now)}"
    payload = {
        "id": identifier,
        "kind": "alert",
        "channel_id": channel.channel_id,
        "group_id": channel.alert_group_id or channel.group_id,
        "text": ALERT_TEXT % channel.name,
        "image": None,
        "source_url": "",
        "created_at": _now_iso(now),
    }
    _atomic_write_json(Path(directory) / f"{identifier}.json", payload)
    return identifier


def _process_channel(channel, cfg, state, client, deps, directory, now):
    summary = {"items": 0, "errors": []}
    last_id = state.last_id(channel.channel_id)
    try:
        messages = client.fetch_messages(
            channel.channel_id,
            after=last_id if last_id is not None else None,
            limit=25,
        )
    except Exception as error:
        failures = state.failure_count(channel.channel_id) + 1
        if failures >= ALERT_AFTER_FAILURES:
            last_alert = state.last_alert(channel.channel_id)
            ts = _timestamp(now)
            if last_alert is None or ts - last_alert >= ALERT_COOLDOWN_SECONDS:
                _alert(directory, channel, now)
                state.set_last_alert(channel.channel_id, ts)
            state.set_failure_count(channel.channel_id, 0)
        else:
            state.set_failure_count(channel.channel_id, failures)
        summary["errors"].append(f"{channel.name}: {type(error).__name__}")
        logger.warning("discord monitor #%s fetch failed (%s); failures=%d",
                       channel.name, type(error).__name__, failures)
        return summary

    state.set_failure_count(channel.channel_id, 0)

    if last_id is None:
        ids = [mid for mid in (_msg_id(m) for m in messages) if mid is not None]
        if ids:
            state.set_last_id(channel.channel_id, max(ids))
        logger.info("discord monitor #%s baseline initialized last_id=%s",
                    channel.name, state.last_id(channel.channel_id))
        return summary

    try:
        last_val = int(last_id)
    except (TypeError, ValueError):
        last_val = -1

    fresh = []
    for msg in messages:
        mid = _msg_id(msg)
        if mid is None or mid <= last_val:
            continue
        fresh.append((mid, msg))
    fresh.sort(key=lambda pair: pair[0])
    batch = fresh[:MAX_ITEMS_PER_POLL]

    highest_seen = last_val
    for mid, msg in batch:
        highest_seen = max(highest_seen, mid)
        if not _eligible(msg, channel):
            continue
        raw_text = extract_text(msg)
        image_urls = extract_image_urls(msg)
        if not raw_text and not image_urls:
            continue

        item_base = f"discord-{channel.channel_id}-{mid}"
        saved_images = []
        for idx, url in enumerate(image_urls):
            data, ext = client.download_image(url)
            if not data:
                continue
            fname = f"{item_base}-{idx}{ext}"
            _atomic_write_bytes(Path(directory) / fname, data)
            saved_images.append(fname)

        text = build_text(raw_text, channel, deps, cfg.translate, bool(saved_images))
        if not text:
            continue

        payload = {
            "id": item_base,
            "kind": "discord_message",
            "channel_id": channel.channel_id,
            "channel_name": channel.name,
            "group_ids": list(channel.group_ids),
            "text": text,
            "image": saved_images[0] if saved_images else None,
            "images": saved_images,
            "source_url": "",
            "created_at": _now_iso(now),
        }
        _atomic_write_json(Path(directory) / f"{item_base}.json", payload)
        summary["items"] += 1

    if highest_seen > last_val:
        state.set_last_id(channel.channel_id, highest_seen)
    logger.info("discord monitor #%s items=%d last_id=%s",
                channel.name, summary["items"], state.last_id(channel.channel_id))
    return summary


def poll_once(cfg, state, client, deps=None, now=None):
    deps = deps or Deps()
    directory = deps.outbox_dir
    total_items = 0
    errors = []
    for channel in cfg.channels:
        res = _process_channel(channel, cfg, state, client, deps, directory, now)
        total_items += res["items"]
        errors.extend(res["errors"])
    state.save()
    write_heartbeat(directory, ok=not errors, errors=errors, now=now)
    return {"items": total_items, "errors": errors}


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config_path = os.environ.get("DISCORD_MONITOR_CONFIG") or DEFAULT_CONFIG_PATH
    state_path = os.environ.get("DISCORD_MONITOR_STATE") or DEFAULT_STATE_PATH
    outbox_dir = os.environ.get("X_OUTBOX_DIR") or DEFAULT_OUTBOX_DIR
    once = os.environ.get("DISCORD_MONITOR_ONCE") == "1"

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        logger.error("configuration error: %s", exc)
        raise SystemExit(2) from None

    state = StateStore(state_path)
    client = DiscordClient(cfg.bot_token)
    deps = Deps(outbox_dir=outbox_dir)

    logger.info("discord monitor starting channels=%d interval=%ds translate=%s",
                len(cfg.channels), cfg.interval_seconds, cfg.translate)
    while True:
        poll_once(cfg, state, client, deps=deps)
        if once:
            break
        time.sleep(cfg.interval_seconds)


if __name__ == "__main__":
    main()
