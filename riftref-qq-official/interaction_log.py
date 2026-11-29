"""Private bounded interaction JSONL log and search CLI. Stores OpenIDs, never QQ numbers."""
import argparse
import datetime as dt
import json
import os
import re
from pathlib import Path

ROOT = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'riftref-qq-official'


def log_directory():
    return Path(os.environ.get('RIFTREF_INTERACTION_LOG_DIR', str(ROOT / 'interactions')))


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if re.search(r'token|secret|password|api.?key|authorization|credential', k, re.I)
                    else redact(v, secrets)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(x, secrets) for x in value]
    if isinstance(value, str):
        for secret in sorted((s for s in secrets if isinstance(s, str) and len(s) >= 8), key=len, reverse=True):
            value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?\S+', r'\1[REDACTED]', value)
        value = re.sub(r'(?i)(access_token|client_secret|api_key|secret)\s*[=:]\s*[^\s&,;]+', r'\1=[REDACTED]', value)
        return value[:10000]
    return value


class InteractionLog:
    def __init__(self, directory=None, retention_days=30, max_bytes=200*1024*1024):
        self.directory = Path(directory) if directory else log_directory()
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.redaction_secrets = ()
        self._last_cleanup = 0.0

    def append(self, event):
        try:
            now = dt.datetime.now(dt.timezone.utc)
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.directory, 0o700)
            path = self.directory / f'interactions-{now:%Y-%m-%d}.jsonl'
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'a', encoding='utf8') as stream:
                stream.write(json.dumps(redact(event, self.redaction_secrets), ensure_ascii=False) + '\n')
            os.chmod(path, 0o600)
            stamp = now.timestamp()
            if stamp - self._last_cleanup >= 300:
                self._last_cleanup = stamp
                self.cleanup(now)
        except OSError:
            pass

    def cleanup(self, now=None):
        now = now or dt.datetime.now(dt.timezone.utc)
        try:
            files = sorted(self.directory.glob('interactions-????-??-??.jsonl'))
            total = sum(path.stat().st_size for path in files if path.is_file() and not path.is_symlink())
            for path in files:
                try:
                    day = dt.date.fromisoformat(path.stem.removeprefix('interactions-'))
                    if (now.date() - day).days >= self.retention_days or total > self.max_bytes:
                        size = path.stat().st_size
                        path.unlink()
                        total -= size
                except (OSError, ValueError):
                    continue
        except OSError:
            pass


def _timestamp(row):
    try:
        return dt.datetime.fromisoformat(row.get('timestamp', '').replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--dir', default=str(log_directory()))
    parser.add_argument('--openid')
    parser.add_argument('--group-id')
    parser.add_argument('--keyword')
    parser.add_argument('--result')
    parser.add_argument('--status')
    parser.add_argument('--from-date')
    parser.add_argument('--to-date')
    parser.add_argument('--interaction-id')
    args = parser.parse_args(argv)
    rows = []
    for path in sorted(Path(args.dir).glob('interactions-*.jsonl')):
        try:
            lines = path.read_text(encoding='utf8').splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            timestamp = _timestamp(row)
            date = timestamp.date().isoformat() if timestamp else ''
            interaction_id = row.get('interaction_id') or row.get('message_id')
            if args.openid and args.openid not in (row.get('user_openid'), row.get('group_openid')):
                continue
            if args.group_id and args.group_id != row.get('group_openid'):
                continue
            if args.from_date and (not date or date < args.from_date):
                continue
            if args.to_date and (not date or date > args.to_date):
                continue
            if args.interaction_id and args.interaction_id != interaction_id:
                continue
            if args.keyword and args.keyword.casefold() not in json.dumps(row, ensure_ascii=False).casefold():
                continue
            if args.result and row.get('result') != args.result:
                continue
            if args.status and row.get('status') != args.status:
                continue
            rows.append(row)
    rows.sort(key=lambda row: row.get('timestamp', ''))
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))


if __name__ == '__main__':
    main()
