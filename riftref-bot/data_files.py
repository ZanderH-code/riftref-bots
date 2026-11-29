import json
import logging
import os
from pathlib import Path
from typing import NamedTuple

DATA_FILES = ("cards-catalog.json", "cards-catalog.zh-CN.json", "site-search.en.json",
              "site-search.zh-CN.json", "rule-editions.json")
CARD_FILES = {"cards-catalog.json", "cards-catalog.zh-CN.json"}
SEARCH_FILES = {"site-search.en.json", "site-search.zh-CN.json"}
logger = logging.getLogger(__name__)


class DataBundle(NamedTuple):
    files: dict
    directory: Path
    source: str
    revision: str | None
    fallback_reason: str | None


def validate(name, obj):
    if name in CARD_FILES:
        cards = obj.get("cards") if isinstance(obj, dict) else None
        if not isinstance(cards, list) or not cards:
            raise ValueError("cards must be a non-empty list")
        if any(not isinstance(card, dict)
               or not isinstance(card.get("id"), str) or not card["id"]
               or not isinstance(card.get("name"), str) for card in cards):
            raise ValueError("every card needs a string id and name")
    elif name in SEARCH_FILES:
        items = obj.get("items") if isinstance(obj, dict) else None
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list")
        if any(not isinstance(item, dict)
               or not isinstance(item.get("href"), str)
               or not isinstance(item.get("kind"), str) for item in items):
            raise ValueError("every item needs string href and kind")
    elif name == "rule-editions.json":
        if not isinstance(obj, dict) or not isinstance(obj.get("zh-CN"), dict):
            raise ValueError("rule editions need a zh-CN group")
        if any(not isinstance(group, dict)
               or any(not isinstance(entry, dict) for entry in group.values())
               for group in obj.values()):
            raise ValueError("every edition must be an object")
        if not any(entry.get("kind") == "core_rules" for entry in obj["zh-CN"].values()):
            raise ValueError("zh-CN needs a core_rules edition")
    else:
        raise ValueError("unknown data file")


def _read_set(directory):
    if not directory.is_dir():
        return None, "not_a_directory"
    files = {}
    for name in DATA_FILES:
        path = directory / name
        if not path.is_file():
            return None, f"missing:{name}"
        try:
            raw = path.read_bytes()
        except OSError:
            return None, f"unreadable:{name}"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, f"unreadable:{name}"
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return None, f"invalid_json:{name}"
        try:
            validate(name, obj)
        except ValueError:
            return None, f"invalid_fields:{name}"
        files[name] = obj
    return files, None


def _read_builtin(builtin_dir):
    files, reason = _read_set(builtin_dir)
    if files is None:
        raise ValueError(f"builtin data {reason}")
    return files


def load_data(builtin_dir, env=None, log=None):
    environ = os.environ if env is None else env
    log = logger if log is None else log
    builtin_dir = Path(builtin_dir)
    configured = (environ.get("RIFTREF_DATA_DIR") or "").strip()
    if configured:
        directory = Path(os.path.realpath(configured))
        files, reason = _read_set(directory)
        if files is not None:
            log.info("data source=env revision=%s dir=%s", directory.name, directory)
            return DataBundle(files, directory, "env", directory.name, None)
        log.info("data source=builtin revision=- dir=%s", builtin_dir)
        log.warning("data fallback to builtin reason=%s", reason)
        return DataBundle(_read_builtin(builtin_dir), builtin_dir, "builtin", None, reason)
    log.info("data source=builtin revision=- dir=%s", builtin_dir)
    return DataBundle(_read_builtin(builtin_dir), builtin_dir, "builtin", None, None)
