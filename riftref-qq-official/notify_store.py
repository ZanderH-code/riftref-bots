"""Secure configuration, queue and rate/dedupe state for local notifications.

The notification token and the bound QQ OpenID live in one owner-only file.
Queue and delivery state live below the XDG state directory.  Public
exceptions never contain a token, OpenID or notification body.
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
import secrets
import shlex
import stat
import tempfile

import notify_text

LOG = logging.getLogger('riftref')
CONFIG_KEYS = frozenset((
    'RIFTREF_NOTIFY_TOKEN', 'RIFTREF_NOTIFY_OPENID',
    'RIFTREF_NOTIFY_BIND_CODE', 'RIFTREF_NOTIFY_PORT',
    'RIFTREF_NOTIFY_ENABLED',
))
MAX_CONFIG_BYTES = 64 * 1024
MAX_QUEUE = 100
RATE_PER_MINUTE = 20
RATE_PER_DAY = 1000
DEDUPE_SECONDS = 7 * 24 * 60 * 60


class NotifyError(RuntimeError):
    pass


class ConfigError(NotifyError):
    pass


class DuplicateNotification(NotifyError):
    pass


class QueueFull(NotifyError):
    pass


def default_config_path():
    configured = os.environ.get('RIFTREF_NOTIFY_CONFIG')
    if configured:
        return Path(configured).expanduser()
    return Path('~/.config/riftref-qq-official/notify.env').expanduser()


def config_path(path=None):
    return Path(path).expanduser() if path is not None else default_config_path()


def state_dir(path=None):
    if path is not None:
        return Path(path).expanduser()
    configured = os.environ.get('RIFTREF_NOTIFY_STATE_DIR')
    if configured:
        return Path(configured).expanduser()
    base = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local' / 'state')))
    return base / 'riftref-qq-official'


def _generic_config_error():
    return ConfigError('通知配置文件无效或权限不安全')


def _read_config_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError:
        raise _generic_config_error() from None
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o177 or metadata.st_size > MAX_CONFIG_BYTES):
            raise _generic_config_error()
        values = {}
        with os.fdopen(fd, encoding='utf-8') as stream:
            fd = None
            for line in stream:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('export '):
                    line = line[7:].lstrip()
                key, separator, raw = line.partition('=')
                key = key.strip()
                if not separator or key not in CONFIG_KEYS or key in values:
                    raise _generic_config_error()
                try:
                    tokens = shlex.split(raw, comments=True, posix=True)
                except ValueError:
                    raise _generic_config_error() from None
                if len(tokens) > 1:
                    raise _generic_config_error()
                values[key] = tokens[0] if tokens else ''
        return values
    except (UnicodeError, ValueError) as error:
        if isinstance(error, ConfigError):
            raise
        raise _generic_config_error() from None
    finally:
        if fd is not None:
            os.close(fd)


def _parse_config(values, path):
    token = values.get('RIFTREF_NOTIFY_TOKEN', '')
    openid = values.get('RIFTREF_NOTIFY_OPENID', '')
    bind_code = values.get('RIFTREF_NOTIFY_BIND_CODE', '')
    port_text = values.get('RIFTREF_NOTIFY_PORT', '8765')
    enabled_text = values.get('RIFTREF_NOTIFY_ENABLED', '0')
    if not isinstance(token, str) or len(token) < 32:
        raise _generic_config_error()
    if openid and (not isinstance(openid, str) or len(openid) > 256
                   or any(character.isspace() or ord(character) < 32 for character in openid)):
        raise _generic_config_error()
    if bind_code and (not isinstance(bind_code, str) or len(bind_code) < 20):
        raise _generic_config_error()
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        raise _generic_config_error() from None
    if not 1 <= port <= 65535:
        raise _generic_config_error()
    if enabled_text not in ('0', '1'):
        raise _generic_config_error()
    return {
        'token': token,
        'openid': openid,
        'bind_code': bind_code,
        'port': port,
        'enabled': enabled_text == '1',
        'path': str(path),
    }


def load_config(path=None, *, allow_missing=False):
    """Load and validate notify.env.

    Returns ``None`` only when the file is absent and ``allow_missing`` is
    true.  A present but malformed or insecurely permissioned file always
    raises, so callers can distinguish "not configured" from "broken".
    """
    target = config_path(path)
    try:
        values = _read_config_file(target)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise _generic_config_error() from None
    return _parse_config(values, target)


def _validate_write_values(config):
    token = config.get('token', '')
    if not isinstance(token, str) or len(token) < 32 or any(character.isspace() for character in token):
        raise _generic_config_error()
    openid = config.get('openid') or ''
    if not isinstance(openid, str) or len(openid) > 256 or any(
            character.isspace() or ord(character) < 32 for character in openid):
        raise _generic_config_error()
    bind_code = config.get('bind_code') or ''
    if bind_code and (not isinstance(bind_code, str) or len(bind_code) < 20
                      or any(character.isspace() for character in bind_code)):
        raise _generic_config_error()
    try:
        port = int(config.get('port', 8765))
    except (TypeError, ValueError):
        raise _generic_config_error() from None
    if not 1 <= port <= 65535:
        raise _generic_config_error()
    enabled = config.get('enabled', False)
    if not isinstance(enabled, bool) and enabled not in (0, 1, '0', '1'):
        raise _generic_config_error()
    return {'RIFTREF_NOTIFY_TOKEN': token,
            'RIFTREF_NOTIFY_OPENID': openid,
            'RIFTREF_NOTIFY_BIND_CODE': bind_code,
            'RIFTREF_NOTIFY_PORT': str(port),
            'RIFTREF_NOTIFY_ENABLED': '1' if bool(enabled) else '0'}


def _atomic_write(path, data, mode=0o600):
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        parent.chmod(0o700)
    except OSError:
        pass
    fd, temporary = tempfile.mkstemp(prefix='.notify-', dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    finally:
        if fd is not None:
            os.close(fd)
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_config(config, path=None):
    """Atomically write the approved config fields with mode 0600."""
    target = config_path(path)
    values = _validate_write_values(config)
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        metadata = None
    except OSError:
        raise _generic_config_error() from None
    if metadata is not None:
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o177):
            raise _generic_config_error()
    lines = [f'{key}={values[key]}' for key in (
        'RIFTREF_NOTIFY_TOKEN', 'RIFTREF_NOTIFY_OPENID',
        'RIFTREF_NOTIFY_BIND_CODE', 'RIFTREF_NOTIFY_PORT',
        'RIFTREF_NOTIFY_ENABLED') if values[key]]
    _atomic_write(target, '\n'.join(lines) + '\n')
    return load_config(target)


def bind_openid(openid, path=None):
    """Store the one OpenID that may receive notifications and consume the code."""
    if (not isinstance(openid, str) or not openid or len(openid) > 256
            or any(character.isspace() or ord(character) < 32 for character in openid)):
        raise _generic_config_error()
    config = load_config(path)
    config['openid'] = openid
    config['bind_code'] = ''
    return write_config(config, path)


def verify_code(provided, expected):
    if not isinstance(provided, str) or not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(provided.encode('utf-8'), expected.encode('utf-8'))


class NotifyStore:
    """Queue and rate/dedupe state with a process-shared advisory lock."""

    def __init__(self, root=None):
        self.root = state_dir(root)
        self.queue_path = self.root / 'notify-queue.jsonl'
        self.sent_path = self.root / 'notify-sent.json'
        self.watch_path = self.root / 'notify-watch.json'
        self.lock_path = self.root / '.notify.lock'

    def _ensure(self):
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass

    @contextlib.contextmanager
    def _locked(self):
        self._ensure()
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_json(self, path, default):
        try:
            raw = path.read_text(encoding='utf-8')
            value = json.loads(raw)
            return value if isinstance(value, dict) else default
        except (OSError, ValueError, UnicodeError):
            return default

    def _write_json(self, path, value):
        _atomic_write(path, json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n')

    def _read_queue(self):
        try:
            lines = self.queue_path.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeError):
            return []
        items = []
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get('id'), str):
                items.append(item)
        return items

    def _write_queue(self, items):
        data = ''.join(json.dumps(item, ensure_ascii=False, sort_keys=True) + '\n'
                       for item in items)
        _atomic_write(self.queue_path, data)

    def enqueue(self, payload, now=None):
        item = notify_text.normalize_item(payload)
        with self._locked():
            items = self._read_queue()
            if any(existing.get('key') == item['key'] for existing in items):
                raise DuplicateNotification('通知已在队列中')
            if len(items) >= MAX_QUEUE:
                raise QueueFull('通知队列已满')
            stored = {**item, 'id': secrets.token_hex(8),
                      'created_at': float(now if now is not None else datetime.now(timezone.utc).timestamp())}
            items.append(stored)
            self._write_queue(items)
        return stored

    def peek(self, limit=10):
        if not isinstance(limit, int) or limit < 1:
            limit = 1
        with self._locked():
            return self._read_queue()[:min(limit, MAX_QUEUE)]

    def ack(self, ids):
        wanted = {value for value in ids if isinstance(value, str)}
        if not wanted:
            return 0
        with self._locked():
            items = self._read_queue()
            remaining = [item for item in items if item.get('id') not in wanted]
            removed = len(items) - len(remaining)
            if removed:
                self._write_queue(remaining)
        return removed

    def count(self):
        with self._locked():
            return len(self._read_queue())

    def _sent_state(self):
        state = self._read_json(self.sent_path, {})
        if not isinstance(state.get('sent'), dict):
            state['sent'] = {}
        return state

    @staticmethod
    def _key_hash(key):
        return hashlib.sha256(str(key).encode('utf-8')).hexdigest()

    def allow(self, key, now=None):
        """Return ``(allowed, reason)`` for a proactive send key."""
        timestamp = float(now if now is not None else datetime.now(timezone.utc).timestamp())
        key_hash = self._key_hash(key)
        with self._locked():
            state = self._sent_state()
            sent = {name: value for name, value in state['sent'].items()
                    if isinstance(value, (int, float)) and timestamp - value < DEDUPE_SECONDS}
            if key_hash in sent:
                return False, 'duplicate'
            minute = [value for value in state.get('minute', [])
                      if isinstance(value, (int, float)) and timestamp - value < 60]
            day_name = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
            day = state.get('day') if isinstance(state.get('day'), dict) else {}
            day_count = day.get('count', 0) if day.get('date') == day_name else 0
            if not isinstance(day_count, int) or day_count < 0:
                day_count = 0
            if len(minute) >= RATE_PER_MINUTE:
                return False, 'rate_minute'
            if day_count >= RATE_PER_DAY:
                return False, 'rate_day'
            return True, None

    def record_sent(self, key, now=None):
        timestamp = float(now if now is not None else datetime.now(timezone.utc).timestamp())
        key_hash = self._key_hash(key)
        with self._locked():
            state = self._sent_state()
            sent = {name: value for name, value in state['sent'].items()
                    if isinstance(value, (int, float)) and timestamp - value < DEDUPE_SECONDS}
            sent[key_hash] = timestamp
            if len(sent) > 12000:
                ordered = sorted(sent.items(), key=lambda pair: pair[1], reverse=True)[:10000]
                sent = dict(ordered)
            state['sent'] = sent
            state['minute'] = [value for value in state.get('minute', [])
                               if isinstance(value, (int, float)) and timestamp - value < 60]
            state['minute'].append(timestamp)
            day_name = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
            day = state.get('day') if isinstance(state.get('day'), dict) else {}
            count = day.get('count', 0) if day.get('date') == day_name else 0
            state['day'] = {'date': day_name,
                            'count': (count if isinstance(count, int) and count >= 0 else 0) + 1}
            self._write_json(self.sent_path, state)

    def rate_snapshot(self, now=None):
        timestamp = float(now if now is not None else datetime.now(timezone.utc).timestamp())
        with self._locked():
            state = self._sent_state()
            minute = len([value for value in state.get('minute', [])
                          if isinstance(value, (int, float)) and timestamp - value < 60])
            day_name = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
            day = state.get('day') if isinstance(state.get('day'), dict) else {}
            day_count = day.get('count', 0) if day.get('date') == day_name else 0
        return {'minute': minute, 'day': day_count if isinstance(day_count, int) else 0,
                'minute_limit': RATE_PER_MINUTE, 'day_limit': RATE_PER_DAY}

    def load_watch(self):
        with self._locked():
            return self._read_json(self.watch_path, {})

    def save_watch(self, value):
        with self._locked():
            self._write_json(self.watch_path, value)
