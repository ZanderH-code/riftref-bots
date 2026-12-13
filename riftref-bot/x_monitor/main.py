"""Polling pipeline and service loop for the X account monitor.

Files are the only transport between this process and the bot: tweet items are
written atomically to ``X_OUTBOX_DIR`` and bot.py sends them to QQ.  Nothing is
sent for an account before its first poll records the newest tweet id.
"""

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError, load_config
from .discovery import NetworkError, RssClient, TwitterApiClient
from .screenshot import render_tweet
from .state import StateStore
from .translate import translate as translate_text

logger = logging.getLogger("x_monitor")

DEFAULT_CONFIG_PATH = "/home/ubuntu/riftref-bot/x-monitor.json"
DEFAULT_STATE_PATH = "/home/ubuntu/riftref-bot/x-monitor-state.json"
DEFAULT_OUTBOX_DIR = "/home/ubuntu/riftref-bot/x-outbox"
HEARTBEAT_NAME = "x-heartbeat.json"
ALERT_TEXT = "⚠️ X 监控连续 3 次取数失败（%s），请检查 twitterapi.io 密钥或网络。"
ALERT_AFTER_FAILURES = 3
ALERT_COOLDOWN_SECONDS = 3600
MAX_ITEMS_PER_POLL = 5
UNAVAILABLE_MARKER = "（译文不可用）"
SEARCH_OVERLAP_SECONDS = 120
TWITTER_EPOCH_MS = 1288834974657
REQUEST_MIN_INTERVAL_SECONDS = 6.0
REQUEST_RETRIES = 3
PRIMARY_SKIP_AFTER_FAILURES = 3
PRIMARY_PROBE_SECONDS = 3600


@dataclass
class Deps:
    outbox_dir: str = DEFAULT_OUTBOX_DIR
    render: object = render_tweet
    translate: object = translate_text


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".x-item-", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_heartbeat(directory, ok, errors, now=None):
    timestamp = _timestamp(now)
    _atomic_write_json(Path(directory) / HEARTBEAT_NAME,
                       {"ts": timestamp, "ok": bool(ok), "errors": list(errors)})


def _timestamp(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return int(now.timestamp())
    return int(float(now))


def _now_iso(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.fromtimestamp(float(now), timezone.utc).isoformat().replace("+00:00", "Z")


def _tweet_id(tweet):
    try:
        return int(tweet["id"])
    except (KeyError, TypeError, ValueError):
        return None


def _snowflake_seconds(tweet_id):
    try:
        return ((int(tweet_id) >> 22) + TWITTER_EPOCH_MS) // 1000
    except (TypeError, ValueError):
        return None


def _since_time(state, screen_name):
    """Start of the search window: newest known point minus an overlap.

    Duplicates inside the overlap are dropped later by ``id > last_id``.
    """
    candidates = [_snowflake_seconds(state.last_ids().get(screen_name)),
                  state.last_poll(screen_name)]
    candidates = [value for value in candidates if value]
    if not candidates:
        return None
    return max(candidates) - SEARCH_OVERLAP_SECONDS


def _fetch(client, account, cfg, state):
    if cfg.discovery == "last_tweets":
        return client.latest_tweets(account.screen_name, include_replies=account.include_replies)
    since = _since_time(state, account.screen_name) \
        if state.last_ids().get(account.screen_name) is not None else None
    return client.search_tweets(account.screen_name, since_time=since,
                                include_replies=account.include_replies,
                                include_retweets=account.include_retweets)


def _eligible(tweet, account):
    if not account.include_retweets and tweet.get("retweeted_tweet"):
        return False
    if not account.include_replies and tweet.get("isReply"):
        return False
    return True


def _discover(account, cfg, state, client, fallback, now):
    """Fetch tweets through the primary API, falling back to RSS.

    The primary channel is skipped for ``PRIMARY_PROBE_SECONDS`` after
    ``PRIMARY_SKIP_AFTER_FAILURES`` consecutive hard failures; a successful
    probe switches back immediately.  A timeout (``NetworkError``) falls back
    to RSS for this round but does not count toward that skip threshold --
    only the alert streak below is affected, and only when RSS fails too.
    RSS rounds never move ``last_poll`` so the next primary search still
    covers the gap.  When both channels fail the RSS error (the last one) is
    raised to the caller.
    """
    screen_name = account.screen_name
    timestamp = _timestamp(now)
    if getattr(cfg, "discovery", "") == "rss":
        if fallback is None:
            raise RuntimeError("rss client not configured")
        tweets = fallback.feed_tweets(screen_name,
                                      include_replies=account.include_replies,
                                      include_retweets=account.include_retweets)
        state.set_channel_state(screen_name, channel="rss")
        return tweets, "rss"
    if fallback is None or not getattr(cfg, "rss_fallback", True):
        return _fetch(client, account, cfg, state), "primary"

    failures = state.primary_failures(screen_name)
    last_attempt = state.primary_last_attempt(screen_name)
    if (failures >= PRIMARY_SKIP_AFTER_FAILURES and last_attempt is not None
            and timestamp - last_attempt < PRIMARY_PROBE_SECONDS):
        logger.info("x monitor %s channel=rss primary_failures=%d "
                    "primary skipped after %d failures; using rss",
                    screen_name, failures, failures)
    else:
        state.set_channel_state(screen_name, primary_last_attempt=timestamp)
        try:
            tweets = _fetch(client, account, cfg, state)
        except Exception as error:
            if isinstance(error, NetworkError):
                state.set_channel_state(screen_name,
                                        last_error=type(error).__name__)
            else:
                failures += 1
                state.set_channel_state(screen_name, primary_failures=failures,
                                        last_error=type(error).__name__)
            logger.info("x monitor %s channel=primary primary_failures=%d "
                        "primary failed (%s); trying rss",
                        screen_name, failures, type(error).__name__)
        else:
            state.set_channel_state(screen_name, channel="primary",
                                    primary_failures=0)
            return tweets, "primary"

    try:
        tweets = fallback.feed_tweets(screen_name,
                                      include_replies=account.include_replies,
                                      include_retweets=account.include_retweets)
    except Exception as error:
        logger.warning("x monitor %s channel=rss primary_failures=%d "
                       "all channels failed (%s); failures=%d",
                       screen_name, failures, type(error).__name__,
                       state.failure_count(screen_name) + 1)
        raise
    state.set_channel_state(screen_name, channel="rss")
    return tweets, "rss"


def _alert(directory, account, now):
    identifier = "alert-%s-%d" % (account.screen_name, _timestamp(now))
    payload = {
        "id": identifier,
        "kind": "alert",
        "screen_name": account.screen_name,
        "group_id": account.alert_group_id or account.group_id,
        "text": ALERT_TEXT % account.screen_name,
        "image": None,
        "source_url": "https://x.com/%s" % account.screen_name,
        "created_at": _now_iso(now),
    }
    _atomic_write_json(Path(directory) / (identifier + ".json"), payload)
    return identifier


_TRAILING_TCO_RE = re.compile(r"(?:\s+|^)(https?://t\.co/[A-Za-z0-9]+)\s*$")


def _strip_media_tco(tweet, text):
    """Strip X's auto-appended media t.co shortlink while keeping genuine external URLs."""
    if not isinstance(text, str) or "t.co/" not in text:
        return text
    media_urls = set()
    external_urls = set()
    if isinstance(tweet, dict):
        for container_key in ("extendedEntities", "entities"):
            container = tweet.get(container_key)
            if not isinstance(container, dict):
                continue
            for item in container.get("media") or ():
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    media_urls.add(item["url"].strip())
            for item in container.get("urls") or ():
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    expanded = str(item.get("expanded_url") or "")
                    if "/photo/" not in expanded and "/video/" not in expanded:
                        external_urls.add(item["url"].strip())
    cleaned = text
    for url in media_urls:
        if url:
            cleaned = cleaned.replace(url, "")
    match = _TRAILING_TCO_RE.search(cleaned)
    if match and match.group(1) not in external_urls:
        cleaned = cleaned[:match.start()]
    return re.sub(r"[ \t]+\n", "\n", cleaned).strip()


def _build_text(tweet, account, deps, translate_enabled):
    original = tweet.get("text") if isinstance(tweet.get("text"), str) else ""
    original = _strip_media_tco(tweet, original)
    if not translate_enabled:
        return original
    try:
        translated = deps.translate(original)
    except Exception:
        translated = None
    if isinstance(translated, str) and translated.strip():
        return translated.strip()
    return original + "\n" + UNAVAILABLE_MARKER


def _process_account(account, cfg, state, client, fallback, deps, directory, now):
    summary = {"items": 0, "errors": [], "channel": None}
    screen_name = account.screen_name
    poll_time = _timestamp(now)
    try:
        tweets, channel = _discover(account, cfg, state, client, fallback, now)
    except Exception as error:
        failures = state.failure_count(screen_name) + 1
        if failures >= ALERT_AFTER_FAILURES:
            last_alert = state.last_alert(screen_name)
            timestamp = _timestamp(now)
            if last_alert is None or timestamp - last_alert >= ALERT_COOLDOWN_SECONDS:
                _alert(directory, account, now)
                state.set_last_alert(screen_name, timestamp)
            state.set_failure_count(screen_name, 0)
        else:
            state.set_failure_count(screen_name, failures)
        summary["errors"].append("%s: %s" % (screen_name, type(error).__name__))
        return summary

    summary["channel"] = channel
    state.set_failure_count(screen_name, 0)
    tweets = tweets if isinstance(tweets, list) else []
    last_id = state.last_ids().get(screen_name)
    if last_id is None:
        ids = [value for value in (_tweet_id(tweet) for tweet in tweets) if value is not None]
        if ids:
            state.set_last_id(screen_name, max(ids))
        if channel == "primary":
            state.set_last_poll(screen_name, poll_time)
        logger.info("x monitor %s channel=%s items=%d primary_failures=%d",
                    screen_name, channel, summary["items"],
                    state.primary_failures(screen_name))
        return summary

    try:
        last_value = int(last_id)
    except (TypeError, ValueError):
        last_value = -1

    fresh = []
    for tweet in tweets:
        identifier = _tweet_id(tweet)
        if identifier is None or identifier <= last_value or not _eligible(tweet, account):
            continue
        fresh.append((identifier, tweet))
    fresh.sort(key=lambda pair: pair[0])
    batch = fresh[:MAX_ITEMS_PER_POLL]
    complete = len(fresh) <= MAX_ITEMS_PER_POLL

    for identifier, tweet in batch:
        tweet_id = str(identifier)
        image_path = Path(directory) / (tweet_id + ".jpg")
        try:
            image_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        image = None
        try:
            deps.render(tweet_id, str(image_path), chromium_path=cfg.chromium_path, lang=account.lang)
            image = str(image_path.resolve())
        except Exception:
            image = None
        text = _build_text(tweet, account, deps, cfg.translate)
        source_url = tweet.get("url")
        if not isinstance(source_url, str) or not source_url:
            source_url = "https://x.com/%s/status/%s" % (screen_name, tweet_id)
        created_at = tweet.get("createdAt")
        if not isinstance(created_at, str) or not created_at:
            created_at = _now_iso(now)
        item = {
            "id": tweet_id,
            "screen_name": screen_name,
            "group_id": account.group_id,
            "group_ids": list(account.group_ids),
            "text": text,
            "image": image,
            "source_url": source_url,
            "created_at": created_at,
        }
        _atomic_write_json(Path(directory) / (tweet_id + ".json"), item)
        state.set_last_id(screen_name, tweet_id)
        summary["items"] += 1
    if complete and channel == "primary":
        # Only move the search window forward once nothing is left behind.
        state.set_last_poll(screen_name, poll_time)
    logger.info("x monitor %s channel=%s items=%d primary_failures=%d",
                screen_name, channel, summary["items"],
                state.primary_failures(screen_name))
    return summary


def run_once(cfg, state, client, now=None, deps=None, fallback=None):
    if deps is None:
        deps = Deps(outbox_dir=os.environ.get("X_OUTBOX_DIR", DEFAULT_OUTBOX_DIR))
    directory = Path(deps.outbox_dir)
    directory.mkdir(parents=True, exist_ok=True)
    result = {"items": 0, "errors": [], "accounts": {}}
    for account in cfg.accounts:
        try:
            account_summary = _process_account(account, cfg, state, client, fallback,
                                               deps, directory, now)
        except Exception as error:
            account_summary = {"items": 0, "channel": None,
                               "errors": ["%s: %s" % (account.screen_name, type(error).__name__)]}
        result["items"] += account_summary["items"]
        result["errors"].extend(account_summary["errors"])
        result["accounts"][account.screen_name] = account_summary
    result["ok"] = not result["errors"]
    write_heartbeat(directory, result["ok"], result["errors"], now)
    return result


def main():
    config_path = os.environ.get("X_MONITOR_CONFIG") or DEFAULT_CONFIG_PATH
    state_path = os.environ.get("X_MONITOR_STATE") or DEFAULT_STATE_PATH
    outbox_dir = os.environ.get("X_OUTBOX_DIR") or DEFAULT_OUTBOX_DIR
    idle_logged = False
    while True:
        try:
            cfg = load_config(config_path)
        except ConfigError as error:
            logger.error("x monitor config error: %s", error)
            try:
                write_heartbeat(outbox_dir, False, ["config error"])
            except Exception:
                pass
            time.sleep(60)
            continue
        if cfg.discovery != "rss" and not cfg.key_present:
            if not idle_logged:
                logger.warning("x monitor idle: no twitterapi.io key configured")
                idle_logged = True
            try:
                write_heartbeat(outbox_dir, True, [])
            except Exception:
                logger.warning("x monitor heartbeat could not be written")
            time.sleep(cfg.interval_seconds)
            continue
        idle_logged = False
        try:
            client = TwitterApiClient(cfg.api_key, retries=REQUEST_RETRIES,
                                      min_interval=REQUEST_MIN_INTERVAL_SECONDS)
            fallback = (RssClient(base_urls=cfg.rss_base_urls)
                        if (cfg.rss_fallback or cfg.discovery == "rss") else None)
            run_once(cfg, StateStore(state_path), client,
                     deps=Deps(outbox_dir=outbox_dir), fallback=fallback)
        except Exception as error:
            logger.warning("x monitor cycle failed: %s", type(error).__name__)
            try:
                write_heartbeat(outbox_dir, False, [type(error).__name__])
            except Exception:
                pass
        time.sleep(cfg.interval_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
