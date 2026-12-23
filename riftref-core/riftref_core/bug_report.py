"""Shared bug-report command parser, chat context ring buffer, and JSONL logger."""
from __future__ import annotations

from collections import OrderedDict, deque
import datetime as dt
import json
import os
from pathlib import Path
import re
import threading
import uuid

_BUG_CMD_RE = re.compile(
    r"^\s*(?:bug|报错|反馈)(?:[\s:：,，]+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_AUTH_RE = re.compile(r"(?i)(Bearer\s+|Authorization\s*[:=]\s*|X-API-Key\s*[:=]\s*)\S+")
_SECRET_KV_RE = re.compile(
    r"(?i)((?:access_token|api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s&,;]+"
)
_WRITE_LOCK = threading.Lock()


def parse_bug_command(text: str) -> str | None:
    """Return bug description string (possibly empty) if text is a bug report command, else None."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    match = _BUG_CMD_RE.match(stripped)
    if match is None:
        return None
    # Guard against English words starting with "bug" like "buggy"
    if stripped[:3].lower() == "bug" and len(stripped) > 3 and stripped[3].isalnum():
        return None
    return (match.group(1) or "").strip()


def _sanitize(value):
    if isinstance(value, str):
        value = _AUTH_RE.sub(r"\1[REDACTED]", value)
        value = _SECRET_KV_RE.sub(r"\1[REDACTED]", value)
        return value
    if isinstance(value, dict):
        return {str(k): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


class RecentContextBuffer:
    """Bounded per-chat ring buffer of recent bot interactions for bug-report context."""

    def __init__(self, max_chats: int = 128, max_per_chat: int = 20):
        self._lock = threading.Lock()
        self._max_chats = max_chats
        self._max_per_chat = max_per_chat
        self._chats: OrderedDict[str, deque] = OrderedDict()

    def record(
        self,
        chat_key: str,
        *,
        user_id: str | int | None = None,
        processing_type: str = "",
        query: str = "",
        reply_preview: str = "",
        result: str = "",
        duration_ms: int | None = None,
    ) -> None:
        entry = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "user_id": str(user_id) if user_id is not None else "",
            "processing_type": str(processing_type or ""),
            "query": str(query or "")[:600],
            "reply_preview": str(reply_preview or "")[:800],
            "result": str(result or ""),
        }
        if duration_ms is not None:
            entry["duration_ms"] = duration_ms
        key = str(chat_key)
        with self._lock:
            buf = self._chats.get(key)
            if buf is None:
                buf = deque(maxlen=self._max_per_chat)
                self._chats[key] = buf
            else:
                self._chats.move_to_end(key)
            buf.append(entry)
            while len(self._chats) > self._max_chats:
                self._chats.popitem(last=False)

    def snapshot(self, chat_key: str, limit: int = 5) -> list[dict]:
        key = str(chat_key)
        with self._lock:
            buf = self._chats.get(key)
            if not buf:
                return []
            return list(buf)[-limit:]


def record_bug_report(
    *,
    log_path: str | Path,
    bot: str,
    chat_type: str,
    chat_id: str | int | None,
    user_id: str | int | None,
    message_id: str | int | None,
    detail: str,
    quoted: dict | None = None,
    recent_context: list[dict] | None = None,
    data_revision: str | None = None,
    extra: dict | None = None,
) -> tuple[str, Path]:
    """Append a structured bug report as JSONL and return (report_id, path)."""
    now = dt.datetime.now(dt.timezone.utc)
    report_id = f"BUG-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
    payload = {
        "report_id": report_id,
        "timestamp": now.isoformat().replace("+00:00", "Z"),
        "bot": bot,
        "chat_type": chat_type,
        "chat_id": str(chat_id) if chat_id is not None else "",
        "user_id": str(user_id) if user_id is not None else "",
        "message_id": str(message_id) if message_id is not None else "",
        "detail": str(detail or "").strip(),
        "quoted": quoted or None,
        "recent_context": list(recent_context or []),
        "data_revision": str(data_revision or ""),
    }
    if extra:
        payload["extra"] = extra

    path = Path(log_path)
    line = json.dumps(_sanitize(payload), ensure_ascii=False, separators=(",", ":")) + "\n"
    with _WRITE_LOCK:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                fd = None
                stream.write(line)
        finally:
            if fd is not None:
                os.close(fd)
    return report_id, path
