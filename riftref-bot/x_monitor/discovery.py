"""Minimal twitterapi.io client used for account discovery.

Discovery uses ``GET /twitter/tweet/advanced_search`` (``from:<user> since_time:<unix>``,
billed per returned tweet) with ``GET /twitter/user/last_tweets`` kept as a backup.  Failures are classified into
a few exception types so the pipeline can count them without inspecting
messages.  Neither the API key nor the request URL is ever included in an
exception message.
"""

import html
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

API_URL = "https://api.twitterapi.io/twitter/user/last_tweets"
SEARCH_URL = "https://api.twitterapi.io/twitter/tweet/advanced_search"
RSS_BASE_URL = "https://nitter.netbub.com"
DEFAULT_RSS_BASE_URLS = (
    "https://nitter.netbub.com",
    "https://nitter.mizuki.st",
    "https://xcopy.uk",
)
RSS_MAX_BYTES = 2_000_000
RSS_HOSTS = frozenset(("x.com", "www.x.com", "twitter.com", "www.twitter.com",
                       "mobile.twitter.com", "fxtwitter.com"))
_RSS_STATUS_PATH = re.compile(r"^/([^/]+)/status/([0-9]+)/?$")
_RSS_TAG = re.compile(r"<[^>]*>")
_RSS_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_RSS_PARAGRAPH = re.compile(r"</p\s*>", re.IGNORECASE)
_RSS_BLANK_LINES = re.compile(r"\n{3,}")


class DiscoveryError(Exception):
    """Base class for twitterapi.io failures."""


class AuthError(DiscoveryError):
    pass


class RateLimitError(DiscoveryError):
    pass


class UpstreamError(DiscoveryError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NetworkError(DiscoveryError):
    pass


class EmptyError(DiscoveryError):
    pass


class QuotaError(DiscoveryError):
    """The twitterapi.io account is out of credits (not retryable)."""


def _localname(tag):
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _child_text(node, name):
    for child in node:
        if _localname(child.tag) == name:
            return child.text if child.text is not None else ""
    return None


def _description_text(value):
    if not value:
        return ""
    value = _RSS_BREAK.sub("\n", value)
    value = _RSS_PARAGRAPH.sub("\n", value)
    value = _RSS_TAG.sub("", value)
    value = html.unescape(value)
    value = value.strip()
    return _RSS_BLANK_LINES.sub("\n\n", value)


def _item_link(node):
    link = _child_text(node, "link")
    if not link:
        link = _child_text(node, "guid")
    return (link or "").strip()


def _parse_feed_item(node, screen_name, extra_hosts=()):
    link = _item_link(node)
    try:
        parts = urllib.parse.urlsplit(link)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if host not in RSS_HOSTS and host not in extra_hosts:
        return None
    match = _RSS_STATUS_PATH.match(parts.path)
    if not match or match.group(1).casefold() != screen_name.casefold():
        return None
    identifier = str(int(match.group(2)))

    title = _child_text(node, "title") or ""
    description = _child_text(node, "description")
    if description is not None:
        text = _description_text(description)
    else:
        text = title.strip()
    images = [child.attrib.get("url") for child in node
              if _localname(child.tag) == "enclosure"]
    images = [url for url in images if isinstance(url, str) and url]
    created = _child_text(node, "pubDate")
    is_reply = text.strip().startswith("@") or title.strip().startswith("R to @")
    return {
        "id": identifier,
        "text": text,
        "url": "https://x.com/%s/status/%s" % (screen_name, identifier),
        "createdAt": created if isinstance(created, str) else "",
        "isReply": is_reply,
        "retweeted_tweet": None,
        "images": images,
        "channel": "rss",
    }


def parse_feed(data, screen_name, extra_hosts=()):
    """Parse one RSS document into twitterapi-shaped tweet dicts.

    Only items whose ``link`` (or ``guid``) is ``/<author>/status/<digits>``
    on a known X/Twitter host (or the fetched mirror host) and whose author
    matches ``screen_name`` are kept.  Retweets by other accounts therefore
    never appear; replies are kept and filtered later by the pipeline.
    Results are sorted by numeric id, newest first, with duplicate ids collapsed.
    """
    if isinstance(data, str):
        encoded = data.encode("utf-8", "replace")
    elif isinstance(data, (bytes, bytearray)):
        encoded = bytes(data)
    else:
        raise UpstreamError("rss feed returned an unexpected payload")
    if len(encoded) > RSS_MAX_BYTES:
        raise UpstreamError("rss feed is too large")
    try:
        root = ElementTree.fromstring(encoded)
    except (ElementTree.ParseError, ValueError):
        raise UpstreamError("rss feed returned invalid XML") from None
    if _localname(root.tag) != "rss":
        raise UpstreamError("rss feed returned an unexpected document")
    channel = next((child for child in root if _localname(child.tag) == "channel"), None)
    if channel is None:
        raise UpstreamError("rss feed has no channel")
    tweets = {}
    for node in channel:
        if _localname(node.tag) != "item":
            continue
        item = _parse_feed_item(node, screen_name, extra_hosts=extra_hosts)
        if item is not None:
            tweets.setdefault(item["id"], item)
    return sorted(tweets.values(), key=lambda item: int(item["id"]), reverse=True)


def build_search_query(screen_name, since_time=None, include_replies=False,
                       include_retweets=False):
    parts = ["from:%s" % screen_name]
    if since_time is not None:
        parts.append("since_time:%d" % int(since_time))
    if not include_replies:
        parts.append("-filter:replies")
    if not include_retweets:
        parts.append("-filter:nativeretweets")
    return " ".join(parts)


class RssClient:
    """Read-only fxtwitter RSS client used as the backup discovery channel.

    It never sends the twitterapi.io key.  Transient failures (HTTP 404, 429,
    5xx, timeouts and other network errors) are retried ``retries`` times with
    a fixed ``retry_delay`` between attempts, defaulting to one retry after
    three seconds.  Other HTTP statuses, oversized payloads and unparseable
    XML fail immediately.
    """

    def __init__(self, base_url=None, base_urls=None, timeout=15, retries=1,
                 retry_delay=3.0, clock=time.monotonic, sleep=time.sleep):
        if base_urls:
            urls = tuple(u.rstrip("/") for u in base_urls if isinstance(u, str) and u.strip())
        elif base_url:
            urls = (base_url.rstrip("/"),)
        else:
            urls = DEFAULT_RSS_BASE_URLS
        self.base_urls = urls or DEFAULT_RSS_BASE_URLS
        self.base_url = self.base_urls[0]
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self._clock = clock
        self._sleep = sleep
        self._last_attempt = None

    @staticmethod
    def _retryable(error):
        if isinstance(error, (RateLimitError, NetworkError)):
            return True
        return isinstance(error, UpstreamError) and (
            error.status == 404 or (error.status or 0) >= 500)

    def _read(self, request):
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read(RSS_MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            status = error.code
            if status == 429:
                raise RateLimitError("rss rate limited (HTTP 429)") from None
            raise UpstreamError("rss upstream failure (HTTP %d)" % status,
                                status=status) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
            raise NetworkError("rss network failure (%s)" % type(error).__name__) from None

    def _fetch_mirror(self, base, screen_name):
        host = (urllib.parse.urlsplit(base).hostname or "").lower()
        suffix = "feed.xml" if "fxtwitter" in host else "rss"
        url = "%s/%s/%s" % (base, urllib.parse.quote(screen_name, safe=""), suffix)
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "riftref-bot", "Accept": "application/rss+xml, application/xml, */*"},
            method="GET",
        )
        attempt = 0
        while True:
            self._last_attempt = self._clock()
            try:
                raw = self._read(request)
            except DiscoveryError as error:
                if attempt >= self.retries or not self._retryable(error):
                    raise
                self._sleep(self.retry_delay)
                attempt += 1
                continue
            break
        if len(raw) > RSS_MAX_BYTES:
            raise UpstreamError("rss feed is too large")
        return parse_feed(raw, screen_name, extra_hosts=(host,) if host else ())

    def feed_tweets(self, screen_name, include_replies=False, include_retweets=False):
        last_error = None
        for base in self.base_urls:
            try:
                return self._fetch_mirror(base, screen_name)
            except DiscoveryError as error:
                last_error = error
        if last_error is not None:
            raise last_error
        return []


class TwitterApiClient:
    """twitterapi.io client.

    ``min_interval`` spaces consecutive requests from this process (keys that
    were never topped up are limited to one request every 5 seconds).  429,
    5xx and network failures are retried ``retries`` times with exponential
    backoff starting at ``backoff`` seconds; other errors fail immediately.
    """

    def __init__(self, key, timeout=20, retries=0, min_interval=0.0, backoff=6.0,
                 clock=time.monotonic, sleep=time.sleep):
        self._key = key or ""
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.min_interval = max(0.0, float(min_interval))
        self.backoff = max(0.0, float(backoff))
        self._clock = clock
        self._sleep = sleep
        self._last_request = None

    def _pace(self):
        if self._last_request is None or not self.min_interval:
            return
        wait = self._last_request + self.min_interval - self._clock()
        if wait > 0:
            self._sleep(wait)

    @staticmethod
    def _retryable(error):
        if isinstance(error, (RateLimitError, NetworkError)):
            return True
        return isinstance(error, UpstreamError) and (error.status or 0) >= 500

    def _get(self, url, params):
        attempt = 0
        while True:
            self._pace()
            try:
                data = self._get_once(url, params)
            except DiscoveryError as error:
                self._last_request = self._clock()
                if attempt >= self.retries or not self._retryable(error):
                    raise
                self._sleep(self.backoff * (2 ** attempt))
                attempt += 1
                continue
            self._last_request = self._clock()
            return data

    def _clean(self, message):
        message = str(message)
        if self._key:
            message = message.replace(self._key, "[redacted]")
        return message

    def _get_once(self, url, params):
        request = urllib.request.Request(
            url + "?" + urllib.parse.urlencode(params),
            headers={"X-API-Key": self._key, "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            if status in (401, 403):
                raise AuthError("twitterapi.io authentication failed (HTTP %d)" % status) from None
            if status == 402:
                raise QuotaError("twitterapi.io quota exhausted (HTTP 402)") from None
            if status == 429:
                raise RateLimitError("twitterapi.io rate limited (HTTP 429)") from None
            raise UpstreamError("twitterapi.io upstream failure (HTTP %d)" % status,
                                status=status) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
            raise NetworkError("twitterapi.io network failure (%s)" % type(error).__name__) from None

        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            raise UpstreamError("twitterapi.io returned invalid JSON") from None
        if not isinstance(data, dict):
            raise UpstreamError("twitterapi.io returned an unexpected payload") from None
        code = data.get("code", 0)
        if code not in (0, "0", None) or data.get("status") == "error":
            message = data.get("msg") or data.get("message") or "no message"
            if re.search(r"credit|balance|insufficient|quota", str(message), re.IGNORECASE):
                raise QuotaError(self._clean("twitterapi.io quota exhausted: %s" % message))
            raise EmptyError(self._clean("twitterapi.io returned code %s: %s" % (code, message)))
        return data

    def latest_tweets(self, screen_name, include_replies=False):
        data = self._get(API_URL, {
            "userName": screen_name,
            "includeReplies": "true" if include_replies else "false",
        })
        tweets = (data.get("data") or {}).get("tweets") if isinstance(data.get("data"), dict) else None
        return tweets if isinstance(tweets, list) else []

    def search_tweets(self, screen_name, since_time=None, include_replies=False,
                      include_retweets=False):
        data = self._get(SEARCH_URL, {
            "query": build_search_query(screen_name, since_time, include_replies, include_retweets),
            "queryType": "Latest",
            "cursor": "",
        })
        tweets = data.get("tweets")
        return tweets if isinstance(tweets, list) else []
