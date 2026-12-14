"""Configuration loader for the Discord channel monitor."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

MIN_INTERVAL_SECONDS = 15
DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_BOT_TOKEN_FILE = "~/.config/riftref-discord/bot.token"


class ConfigError(ValueError):
    """Raised when discord-monitor.json is missing required fields or malformed."""


@dataclass
class ChannelConfig:
    channel_id: str
    name: str
    group_ids: tuple
    alert_group_id: int = None
    only_bots: bool = True
    author_ids: tuple = ()
    webhook_ids: tuple = ()
    prefix: str = ""

    @property
    def group_id(self):
        return self.group_ids[0]


@dataclass
class Config:
    bot_token: str
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    translate: bool = True
    channels: list = field(default_factory=list)


def _normalize_group_ids(raw_group_ids, raw_group_id, context):
    values = []
    if raw_group_ids is not None:
        if not isinstance(raw_group_ids, list):
            raise ConfigError(f"{context}: group_ids must be a list of integers")
        values.extend(raw_group_ids)
    elif raw_group_id is not None:
        values.append(raw_group_id)
    cleaned = []
    seen = set()
    for entry in values:
        if isinstance(entry, bool):
            raise ConfigError(f"{context}: invalid group id")
        try:
            gid = int(entry)
        except (TypeError, ValueError):
            raise ConfigError(f"{context}: invalid group id {entry!r}") from None
        if gid <= 0:
            raise ConfigError(f"{context}: group id must be positive")
        if gid not in seen:
            cleaned.append(gid)
            seen.add(gid)
    if not cleaned:
        raise ConfigError(f"{context}: at least one group_id is required")
    return tuple(cleaned)


def _normalize_id_tuple(raw, field_name, context):
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{context}: {field_name} must be a list")
    out = []
    for item in raw:
        text = str(item).strip()
        if text:
            out.append(text)
    return tuple(out)


def _load_token(data):
    token = data.get("bot_token")
    if isinstance(token, str) and token.strip():
        return token.strip()
    token_file = data.get("bot_token_file") or DEFAULT_BOT_TOKEN_FILE
    if not isinstance(token_file, str) or not token_file.strip():
        raise ConfigError("bot_token or bot_token_file is required")
    path = Path(os.path.expanduser(token_file.strip()))
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read bot_token_file {path}: {exc}") from None
    if not content:
        raise ConfigError(f"bot_token_file {path} is empty")
    return content


def load_config(path):
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from None
    except ValueError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError("config root must be an object")

    bot_token = _load_token(raw)
    interval = raw.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ConfigError("interval_seconds must be a number")
    interval = max(MIN_INTERVAL_SECONDS, int(interval))

    translate_enabled = bool(raw.get("translate", True))

    raw_channels = raw.get("channels")
    if not isinstance(raw_channels, list) or not raw_channels:
        raise ConfigError("channels must be a non-empty list")

    channels = []
    seen_channels = set()
    for idx, entry in enumerate(raw_channels):
        ctx = f"channels[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{ctx} must be an object")
        channel_id = str(entry.get("channel_id") or "").strip()
        if not channel_id or not channel_id.isdigit():
            raise ConfigError(f"{ctx}: channel_id must be a numeric snowflake string")
        if channel_id in seen_channels:
            raise ConfigError(f"{ctx}: duplicate channel_id {channel_id}")
        seen_channels.add(channel_id)
        name = str(entry.get("name") or channel_id).strip()
        group_ids = _normalize_group_ids(entry.get("group_ids"), entry.get("group_id"), ctx)
        alert_gid = entry.get("alert_group_id")
        if alert_gid is not None:
            if isinstance(alert_gid, bool):
                raise ConfigError(f"{ctx}: invalid alert_group_id")
            try:
                alert_gid = int(alert_gid)
            except (TypeError, ValueError):
                raise ConfigError(f"{ctx}: invalid alert_group_id") from None
        channels.append(
            ChannelConfig(
                channel_id=channel_id,
                name=name,
                group_ids=group_ids,
                alert_group_id=alert_gid,
                only_bots=bool(entry.get("only_bots", True)),
                author_ids=_normalize_id_tuple(entry.get("author_ids"), "author_ids", ctx),
                webhook_ids=_normalize_id_tuple(entry.get("webhook_ids"), "webhook_ids", ctx),
                prefix=str(entry.get("prefix") or "").strip(),
            )
        )

    return Config(
        bot_token=bot_token,
        interval_seconds=interval,
        translate=translate_enabled,
        channels=channels,
    )
