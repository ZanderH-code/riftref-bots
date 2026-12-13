"""Configuration for the X account monitor.

The API key is read from the environment first and only then from the JSON
file.  It is kept in a ``repr=False`` dataclass field and is never included in
error messages or logs.  ``interval_seconds`` outside 60..3600 is clamped (not
rejected), so a bad interval can never spin the service or stall it forever.
"""

import json
import os
from dataclasses import dataclass, field

DEFAULT_CONFIG_PATH = "/home/ubuntu/riftref-bot/x-monitor.json"
DEFAULT_KEY_FILE = "~/.config/riftref-x/twitterapi.key"
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 3600
DEFAULT_INTERVAL_SECONDS = 300
DISCOVERY_METHODS = ("search", "last_tweets", "rss")
DEFAULT_DISCOVERY = "search"
DEFAULT_RSS_FALLBACK = True
DEFAULT_RSS_BASE_URL = "https://nitter.netbub.com"
DEFAULT_RSS_BASE_URLS = (
    "https://nitter.netbub.com",
    "https://nitter.mizuki.st",
    "https://xcopy.uk",
)


class ConfigError(Exception):
    """Raised for invalid monitor configuration; never contains secrets."""


@dataclass(frozen=True)
class Account:
    screen_name: str
    user_id: str = ""
    group_ids: tuple[int, ...] = ()
    alert_group_id: int = 0
    include_replies: bool = False
    include_retweets: bool = False
    lang: str = "en"

    @property
    def group_id(self):
        return self.group_ids[0] if self.group_ids else 0


@dataclass(frozen=True)
class Config:
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    chromium_path: str = ""
    translate: bool = True
    accounts: tuple[Account, ...] = ()
    discovery: str = DEFAULT_DISCOVERY
    api_key: str = field(default="", repr=False)
    rss_fallback: bool = DEFAULT_RSS_FALLBACK
    rss_base_url: str = DEFAULT_RSS_BASE_URL
    rss_base_urls: tuple[str, ...] = DEFAULT_RSS_BASE_URLS

    @property
    def key_present(self):
        return bool(self.api_key)


def _interval(value):
    if value is None:
        return DEFAULT_INTERVAL_SECONDS
    if isinstance(value, bool):
        raise ConfigError("interval_seconds must be an integer")
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise ConfigError("interval_seconds must be an integer") from None
    return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, seconds))


def _discovery(value):
    if value is None:
        return DEFAULT_DISCOVERY
    if not isinstance(value, str) or value.strip().lower() not in DISCOVERY_METHODS:
        raise ConfigError("discovery must be one of: %s" % ", ".join(DISCOVERY_METHODS))
    return value.strip().lower()


def _rss_base_url(value):
    if value is None:
        return DEFAULT_RSS_BASE_URL
    if not isinstance(value, str):
        raise ConfigError("rss_base_url must be a string")
    value = value.strip().rstrip("/")
    if not value.startswith(("http://", "https://")):
        raise ConfigError("rss_base_url must start with http:// or https://")
    return value


def _parse_group_id(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError("%s must be an integer > 0" % label)
    return value


def _parse_group_ids(raw, screen_name):
    if "group_ids" in raw and raw["group_ids"] is not None:
        raw_ids = raw["group_ids"]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ConfigError("account %s group_ids must be a non-empty list" % screen_name)
        seen = set()
        result = []
        for item in raw_ids:
            gid = _parse_group_id(item, "account %s group_ids item" % screen_name)
            if gid not in seen:
                seen.add(gid)
                result.append(gid)
        return tuple(result)
    gid = _parse_group_id(raw.get("group_id"), "account %s group_id" % screen_name)
    return (gid,)


def _account(raw, index):
    if not isinstance(raw, dict):
        raise ConfigError("account %d must be an object" % index)
    screen_name = raw.get("screen_name")
    if not isinstance(screen_name, str) or not screen_name.strip():
        raise ConfigError("account %d needs a non-empty screen_name" % index)
    clean_name = screen_name.strip()
    group_ids = _parse_group_ids(raw, clean_name)
    raw_alert = raw.get("alert_group_id")
    if raw_alert is None:
        alert_group_id = group_ids[0]
    else:
        alert_group_id = _parse_group_id(raw_alert, "account %s alert_group_id" % clean_name)
    user_id = raw.get("user_id", "")
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        user_id = str(user_id)
    if not isinstance(user_id, str):
        user_id = ""
    lang = raw.get("lang", "en")
    if not isinstance(lang, str) or not lang.strip():
        lang = "en"
    return Account(
        screen_name=clean_name,
        user_id=user_id,
        group_ids=group_ids,
        alert_group_id=alert_group_id,
        include_replies=bool(raw.get("include_replies", False)),
        include_retweets=bool(raw.get("include_retweets", False)),
        lang=lang.strip(),
    )


def _key_from_file(path):
    if not isinstance(path, str) or not path.strip():
        return ""
    try:
        with open(os.path.expanduser(path.strip()), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def load_config(path=None):
    path = path or os.environ.get("X_MONITOR_CONFIG") or DEFAULT_CONFIG_PATH
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        raise ConfigError("config file not found: %s" % path) from None
    except OSError as error:
        raise ConfigError("cannot read config file: %s (%s)" % (path, type(error).__name__)) from None
    except ValueError:
        raise ConfigError("config file is not valid JSON: %s" % path) from None
    if not isinstance(raw, dict):
        raise ConfigError("config root must be an object: %s" % path)

    interval = _interval(raw.get("interval_seconds"))
    chromium_path = raw.get("chromium_path", "")
    if not isinstance(chromium_path, str):
        chromium_path = ""
    translate = bool(raw.get("translate", True))
    discovery = _discovery(raw.get("discovery"))
    rss_fallback = bool(raw.get("rss_fallback", DEFAULT_RSS_FALLBACK))
    rss_base_url = _rss_base_url(raw.get("rss_base_url"))
    raw_rss_urls = raw.get("rss_base_urls")
    if isinstance(raw_rss_urls, list) and raw_rss_urls:
        rss_base_urls = tuple(_rss_base_url(item) for item in raw_rss_urls)
    elif raw.get("rss_base_url"):
        rss_base_urls = (rss_base_url,)
    else:
        rss_base_urls = DEFAULT_RSS_BASE_URLS

    accounts_raw = raw.get("accounts", [])
    if not isinstance(accounts_raw, list):
        raise ConfigError("accounts must be a list")
    accounts = []
    seen = set()
    for index, item in enumerate(accounts_raw):
        account = _account(item, index)
        key = account.screen_name.casefold()
        if key in seen:
            raise ConfigError("duplicate screen_name: %s" % account.screen_name)
        seen.add(key)
        accounts.append(account)

    env_key = os.environ.get("TWITTERAPI_IO_API_KEY", "").strip()
    file_key = raw.get("twitterapi_io_key", "")
    if not isinstance(file_key, str):
        file_key = ""
    key_path = raw.get("twitterapi_io_key_file")
    if not isinstance(key_path, str) or not key_path.strip():
        key_path = DEFAULT_KEY_FILE
    named_key = _key_from_file(key_path)
    api_key = env_key or named_key or file_key.strip()

    return Config(interval_seconds=interval, chromium_path=chromium_path, translate=translate,
                  accounts=tuple(accounts), discovery=discovery, api_key=api_key,
                  rss_fallback=rss_fallback, rss_base_url=rss_base_url,
                  rss_base_urls=rss_base_urls)
