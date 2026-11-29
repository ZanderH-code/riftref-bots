"""Local, best-effort JSONL interaction logs and a standard-library search CLI."""
import argparse
import atexit
import datetime as dt
import json
import logging
import os
from pathlib import Path
import queue
import re
import shlex
import threading
import time

logger = logging.getLogger(__name__)
UTC = dt.timezone.utc
FILE_RE = re.compile(r"^interactions-(\d{4}-\d{2}-\d{2})\.jsonl$")
SECRET_KEY = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API.?KEY|AUTHORIZATION|CREDENTIAL", re.I)
AUTH_HEADER = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+")
_ENV_FILE_CACHE = {}
_ENV_FILE_LOCK = threading.Lock()


def utc_now():
    return dt.datetime.now(UTC)


def log_directory():
    return Path(os.environ.get("RIFTREF_INTERACTION_LOG_DIR", "logs/interactions"))


def sensitive_values():
    values = {value for key, value in os.environ.items() if SECRET_KEY.search(key) and len(value) >= 8}
    for filename in ("bot.env", ".env"):
        path = Path(filename).absolute()
        with _ENV_FILE_LOCK:
            try:
                stat = path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                cached = _ENV_FILE_CACHE.get(path)
                if cached is None or cached[0] != signature:
                    entries = []
                    for line in path.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, value = line.removeprefix("export ").split("=", 1)
                        try:
                            value = " ".join(shlex.split(value, comments=True))
                        except ValueError:
                            value = value.strip().strip("\"'")
                        entries.append((key.strip(), value))
                    cached = (signature, entries)
                    _ENV_FILE_CACHE[path] = cached
                entries = cached[1]
            except FileNotFoundError:
                _ENV_FILE_CACHE.pop(path, None)
                entries = []
            except (OSError, UnicodeError):
                entries = _ENV_FILE_CACHE.get(path, (None, []))[1]
        for key, value in entries:
            if len(value) >= 8:
                values.add(value)
            env_value = os.environ.get(key, "")
            if len(env_value) >= 8:
                values.add(env_value)
    return sorted(values, key=len, reverse=True)


def redact(value, secrets):
    if isinstance(value, str):
        value = AUTH_HEADER.sub(r"\1[REDACTED]", value)
        value = re.sub(r"(?i)((?:access_token|api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s&,;]+",
                       r"\1[REDACTED]", value)
        for secret in secrets:
            if len(secret) >= 8:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if SECRET_KEY.search(str(k)) else redact(v, secrets)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets) for v in value]
    if isinstance(value, (int, float)) and len(str(value)) >= 8 and str(value) in secrets:
        return "[REDACTED]"
    return value


class InteractionLog:
    def __init__(self, directory=None, retention_days=None, max_bytes=None, cleanup_interval=300):
        self.directory = Path(directory) if directory is not None else log_directory()
        self.retention_days = retention_days if retention_days is not None else int(os.environ.get("RIFTREF_INTERACTION_RETENTION_DAYS", "30"))
        self.max_bytes = max_bytes if max_bytes is not None else int(os.environ.get("RIFTREF_INTERACTION_MAX_BYTES", str(200 * 1024 * 1024)))
        self.cleanup_interval = cleanup_interval
        self.last_cleanup = float("-inf")
        self.last_warning = 0.0
        self.lock = threading.Lock()

    def warn(self, error):
        now = time.monotonic()
        if now - self.last_warning >= 60 or not self.last_warning:
            self.last_warning = now
            logger.warning("Interaction log unavailable: %s", type(error).__name__)

    def append(self, record):
        try:
            now = utc_now()
            record = dict(record)
            record.setdefault("timestamp", now.isoformat().replace("+00:00", "Z"))
            event_day = dt.datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).astimezone(UTC).date()
            line = json.dumps(redact(record, sensitive_values()), ensure_ascii=False, separators=(",", ":")) + "\n"
            with self.lock:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(self.directory, 0o700)
                path = self.directory / f"interactions-{event_day.isoformat()}.jsonl"
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path, flags, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "a", encoding="utf-8") as output:
                        fd = None
                        output.write(line)
                finally:
                    if fd is not None:
                        os.close(fd)
                if time.monotonic() - self.last_cleanup >= self.cleanup_interval:
                    self.cleanup(now)
                    self.last_cleanup = time.monotonic()
        except Exception as error:
            self.warn(error)

    def cleanup(self, now):
        entries = []
        for path in self.directory.iterdir():
            match = FILE_RE.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            try:
                day = dt.date.fromisoformat(match.group(1))
                if day < now.date() - dt.timedelta(days=max(0, self.retention_days - 1)):
                    path.unlink()
                else:
                    entries.append((day, path, path.stat().st_size))
            except (OSError, ValueError):
                continue
        total = sum(item[2] for item in entries)
        for _, path, size in sorted(entries):
            if total <= self.max_bytes:
                break
            path.unlink()
            total -= size


class AsyncInteractionLog:
    """Bounded queue keeps filesystem work off the event loop."""
    def __init__(self):
        self.queue = queue.Queue(maxsize=2048)
        self.writer = None
        self.last_warning = 0.0
        self.thread = threading.Thread(target=self._run, name="interaction-log", daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def warn(self, error):
        now = time.monotonic()
        if now - self.last_warning >= 60 or not self.last_warning:
            self.last_warning = now
            logger.warning("Interaction log unavailable: %s", type(error).__name__)

    def emit(self, record):
        try:
            self.queue.put_nowait(record)
        except Exception as error:
            self.warn(error)

    def _run(self):
        while True:
            record = self.queue.get()
            try:
                if record is None:
                    return
                if self.writer is None:
                    try:
                        self.writer = InteractionLog()
                    except Exception as error:
                        self.warn(error)
                        continue
                try:
                    self.writer.append(record)
                except Exception as error:
                    self.warn(error)
            finally:
                self.queue.task_done()

    def flush(self):
        self.queue.join()

    def close(self):
        try:
            self.queue.put_nowait(None)
            self.thread.join(timeout=2)
        except Exception:
            pass


def read_records(directory, start=None, end=None):
    for path in sorted(Path(directory).glob("interactions-????-??-??.jsonl")):
        match = FILE_RE.fullmatch(path.name)
        if not match or (start and match.group(1) < start) or (end and match.group(1) > end):
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                        if isinstance(record, dict):
                            yield record
                    except (ValueError, TypeError):
                        continue
        except (OSError, UnicodeError):
            continue


def main(argv=None):
    parser = argparse.ArgumentParser(description="Search local interaction JSONL logs")
    parser.add_argument("--dir", default=str(log_directory()))
    parser.add_argument("--from-date", help="inclusive UTC date YYYY-MM-DD")
    parser.add_argument("--to-date", help="inclusive UTC date YYYY-MM-DD")
    parser.add_argument("--user-id")
    parser.add_argument("--group-id")
    parser.add_argument("--interaction-id")
    parser.add_argument("--keyword")
    parser.add_argument("--status", choices=("sent", "failed", "unconfirmed"))
    parser.add_argument("--result")
    args = parser.parse_args(argv)
    for value in (args.from_date, args.to_date):
        if value:
            try:
                dt.date.fromisoformat(value)
            except ValueError:
                parser.error("dates must be YYYY-MM-DD")
    records = list(read_records(args.dir, args.from_date, args.to_date))
    grouped = {}
    for record in records:
        grouped.setdefault(record.get("interaction_id"), []).append(record)
    for interaction_id, events in grouped.items():
        if not interaction_id or (args.interaction_id and interaction_id != args.interaction_id):
            continue
        if args.user_id and not any(str(e.get("user_id")) == args.user_id for e in events):
            continue
        if args.group_id and not any(str(e.get("group_id")) == args.group_id for e in events):
            continue
        if args.keyword and not any(args.keyword.casefold() in json.dumps(e, ensure_ascii=False).casefold() for e in events):
            continue
        if args.status and not any(e.get("status") == args.status for e in events):
            continue
        if args.result and not any(e.get("result") == args.result for e in events):
            continue
        for event in sorted(events, key=lambda e: e.get("timestamp", "")):
            print(json.dumps(event, ensure_ascii=False))


if __name__ == "__main__":
    main()
