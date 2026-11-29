"""Detect RiftRef data revisions and turn changes into notification items."""
import json
import logging
import os
from pathlib import Path
from datetime import datetime, timezone

import notify_text

LOG = logging.getLogger('riftref')
POLL_SECONDS = 60
DEFAULT_DATA_ROOT = Path('/home/ubuntu/riftref-data')
MAX_STATE_BYTES = 1024 * 1024


def data_root(path=None):
    if path is not None:
        return Path(path).expanduser()
    return Path(os.environ.get('RIFTREF_DATA_ROOT', str(DEFAULT_DATA_ROOT))).expanduser()


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


class SiteWatcher:
    """Poll the synced data directory and emit one item per revision change.

    The first observation establishes a silent baseline: installing the
    notification service must not announce an old, already-synced revision.
    """

    def __init__(self, store, root=None, clock=None):
        self.store = store
        self.root = data_root(root)
        self.clock = clock

    def _now(self):
        return float(self.clock() if self.clock is not None
                     else datetime.now(timezone.utc).timestamp())

    def _state(self):
        path = self.root / 'state.json'
        if path.stat().st_size > MAX_STATE_BYTES:
            raise ValueError('state too large')
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('state not object')
        return value

    def _manifest(self):
        current = self.root / 'current'
        resolved = current.resolve(strict=True)
        try:
            resolved.relative_to(self.root.resolve())
        except ValueError:
            raise ValueError('current outside data root') from None
        if not resolved.is_dir():
            raise ValueError('current not directory')
        path = resolved / 'manifest.json'
        if path.stat().st_size > MAX_STATE_BYTES:
            raise ValueError('manifest too large')
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('manifest not object')
        return resolved, value

    def snapshot(self):
        state = self._state()
        resolved, manifest = self._manifest()
        revision = manifest.get('revision')
        if not isinstance(revision, str) or not revision.strip():
            revision = resolved.name
        return {
            'revision': revision.strip(),
            'referenceVersion': manifest.get('referenceVersion')
            if isinstance(manifest.get('referenceVersion'), str) else None,
            'assetVersion': manifest.get('assetVersion')
            if isinstance(manifest.get('assetVersion'), str) else None,
            'syncState': state.get('state') if isinstance(state.get('state'), str) else None,
        }

    def poll(self):
        now = self._now()
        watch = self.store.load_watch()
        if not isinstance(watch, dict):
            watch = {}
        try:
            snapshot = self.snapshot()
        except Exception as error:
            failure = type(error).__name__
            if watch.get('last_error') != failure:
                LOG.warning('网站资料监听读取失败 (%s)，将自动重试', failure)
            watch.update({'last_checked_at': _iso(now), 'last_error': failure})
            self.store.save_watch(watch)
            return None

        revision = snapshot['revision']
        previous = watch.get('revision') if isinstance(watch.get('revision'), str) else None
        history = [value for value in watch.get('history', [])
                   if isinstance(value, str)][-10:]
        if not previous:
            self.store.save_watch({
                'revision': revision,
                'history': history + [revision] if revision not in history else history,
                'last_checked_at': _iso(now),
                'last_error': None,
                'baseline_at': _iso(now),
            })
            return None
        if revision == previous:
            watch.update({'last_checked_at': _iso(now), 'last_error': None})
            self.store.save_watch(watch)
            return None

        rollback = revision in history
        item = notify_text.build_site_update(
            revision, previous=previous,
            reference_version=snapshot['referenceVersion'],
            asset_version=snapshot['assetVersion'],
            rollback=rollback)
        watch.update({
            'revision': revision,
            'history': (history + [revision])[-10:],
            'last_checked_at': _iso(now),
            'last_notified_at': _iso(now),
            'last_error': None,
            'rollback': rollback,
        })
        self.store.save_watch(watch)
        return item
