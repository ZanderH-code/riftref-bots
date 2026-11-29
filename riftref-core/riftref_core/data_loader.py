"""Shared RIFTREF_DATA_DIR resolution and hot-reload tracking."""
import os
import time
from pathlib import Path


def resolve_data_dir(env_var='RIFTREF_DATA_DIR', environ=None):
    """Resolve the configured external data directory symlink, or return None."""
    env = os.environ if environ is None else environ
    raw = str(env.get(env_var, '') or '').strip()
    if not raw:
        return None
    try:
        resolved = Path(raw).resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError):
        return None


class HotReloadTracker:
    """Rate-limited detector for symlink target changes on RIFTREF_DATA_DIR."""

    def __init__(self, interval_seconds=30.0, env_var='RIFTREF_DATA_DIR'):
        self.interval_seconds = float(interval_seconds)
        self.env_var = env_var
        self._last_check = 0.0
        self._loaded_path = ''

    def mark_loaded(self, path):
        self._loaded_path = os.path.realpath(str(path)) if path else ''

    def pending_target(self, *, force=False, environ=None):
        now = time.monotonic()
        if not force and (now - self._last_check) < self.interval_seconds:
            return None
        self._last_check = now
        target = resolve_data_dir(self.env_var, environ=environ)
        if target is None:
            return None
        target_str = str(target)
        if target_str == self._loaded_path:
            return None
        return target
