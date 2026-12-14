"""Atomic JSON state store for the Discord channel monitor."""

import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger("discord_monitor")


class StateStore:
    def __init__(self, path):
        self.path = Path(path)
        self._data = self._load()

    def _load(self):
        if not self.path.exists():
            return {"last_ids": {}, "failures": {}, "last_alert": {}, "item_retries": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("failed to load state file %s (%s); starting empty", self.path, type(exc).__name__)
            return {"last_ids": {}, "failures": {}, "last_alert": {}, "item_retries": {}}
        if not isinstance(raw, dict):
            logger.error("invalid state root in %s; starting empty", self.path)
            return {"last_ids": {}, "failures": {}, "last_alert": {}, "item_retries": {}}
        return {
            "last_ids": dict(raw.get("last_ids") or {}),
            "failures": dict(raw.get("failures") or {}),
            "last_alert": dict(raw.get("last_alert") or {}),
            "item_retries": dict(raw.get("item_retries") or {}),
        }

    def last_id(self, channel_id):
        val = self._data["last_ids"].get(str(channel_id))
        return str(val) if val is not None else None

    def set_last_id(self, channel_id, message_id):
        self._data["last_ids"][str(channel_id)] = str(message_id)

    def failure_count(self, channel_id):
        try:
            return int(self._data["failures"].get(str(channel_id), 0))
        except (TypeError, ValueError):
            return 0

    def set_failure_count(self, channel_id, count):
        self._data["failures"][str(channel_id)] = int(count)

    def last_alert(self, channel_id):
        val = self._data["last_alert"].get(str(channel_id))
        try:
            return int(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    def set_last_alert(self, channel_id, timestamp):
        self._data["last_alert"][str(channel_id)] = int(timestamp)

    def item_retry_count(self, channel_id, message_id):
        key = f"{channel_id}:{message_id}"
        try:
            return int(self._data["item_retries"].get(key, 0))
        except (TypeError, ValueError):
            return 0

    def set_item_retry_count(self, channel_id, message_id, count):
        key = f"{channel_id}:{message_id}"
        if int(count) <= 0:
            self._data["item_retries"].pop(key, None)
        else:
            self._data["item_retries"][key] = int(count)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".discord-state-", suffix=".tmp", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, str(self.path))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
