"""Small JSON state store for the X account monitor.

The on-disk shape is ``{"accounts": {"davetron": "2113808747407753559"}}``.
Extra top-level keys (failure counters, alert timestamps) are tolerated.  Every
mutation reloads the file under a per-path lock and writes atomically, so
sequential writers do not clobber each other.  Missing or corrupt files start
empty instead of raising.
"""

import json
import logging
import os
import tempfile
import threading

logger = logging.getLogger("x_monitor")

_locks = {}
_locks_guard = threading.Lock()


def _lock_for(path):
    key = os.path.abspath(path)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.RLock()
        return lock


class StateStore:
    def __init__(self, path):
        self.path = os.fspath(path)
        self._lock = _lock_for(self.path)
        self._data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            logger.warning("x monitor state unreadable (%s); starting empty", type(error).__name__)
            return {}
        if not isinstance(data, dict):
            logger.warning("x monitor state has an unexpected shape; starting empty")
            return {}
        if "accounts" in data and not isinstance(data["accounts"], dict):
            logger.warning("x monitor state accounts is not an object; starting empty")
            return {}
        return data

    def _write(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".x-state-", suffix=".tmp", dir=directory)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _mutate(self, change):
        with self._lock:
            self._data = self._load()
            change(self._data)
            self._write()
            return self._data

    def last_ids(self):
        with self._lock:
            return dict(self._data.get("accounts") or {})

    def set_last_id(self, screen_name, tweet_id):
        value = str(int(tweet_id))

        def change(data):
            accounts = data.setdefault("accounts", {})
            accounts[screen_name] = value

        self._mutate(change)

    def failure_count(self, screen_name):
        with self._lock:
            return int((self._data.get("failures") or {}).get(screen_name, 0))

    def set_failure_count(self, screen_name, count):
        def change(data):
            data.setdefault("failures", {})[screen_name] = int(count)

        self._mutate(change)

    def last_alert(self, screen_name):
        with self._lock:
            value = (self._data.get("alerts") or {}).get(screen_name)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def set_last_alert(self, screen_name, timestamp):
        def change(data):
            data.setdefault("alerts", {})[screen_name] = float(timestamp)

        self._mutate(change)

    def last_poll(self, screen_name):
        with self._lock:
            value = (self._data.get("polls") or {}).get(screen_name)
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def set_last_poll(self, screen_name, timestamp):
        def change(data):
            data.setdefault("polls", {})[screen_name] = int(timestamp)

        self._mutate(change)

    def _channel_record(self, screen_name):
        with self._lock:
            discovery = self._data.get("discovery")
            record = discovery.get(screen_name) if isinstance(discovery, dict) else None
        return record if isinstance(record, dict) else {}

    def channel(self, screen_name):
        value = self._channel_record(screen_name).get("channel")
        return value if isinstance(value, str) and value else None

    def primary_failures(self, screen_name):
        value = self._channel_record(screen_name).get("primary_failures")
        try:
            return int(value) if value is not None else 0
        except (TypeError, ValueError):
            return 0

    def primary_last_attempt(self, screen_name):
        value = self._channel_record(screen_name).get("primary_last_attempt")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def set_channel_state(self, screen_name, channel=None, primary_failures=None,
                          primary_last_attempt=None, last_error=None):
        def change(data):
            discovery = data.get("discovery")
            if not isinstance(discovery, dict):
                discovery = data["discovery"] = {}
            record = discovery.get(screen_name)
            if not isinstance(record, dict):
                record = discovery[screen_name] = {}
            if channel is not None:
                record["channel"] = str(channel)
            if primary_failures is not None:
                record["primary_failures"] = int(primary_failures)
            if primary_last_attempt is not None:
                record["primary_last_attempt"] = int(primary_last_attempt)
            if last_error is not None:
                record["last_error"] = str(last_error)

        self._mutate(change)
