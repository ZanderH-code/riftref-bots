"""Minimal Discord REST API v10 client using stdlib urllib."""

import json
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "RiftRefDiscordMonitor/1.0"
DEFAULT_TIMEOUT = 20
MAX_IMAGE_BYTES = 15 * 1024 * 1024

_CONTENT_TYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class DiscordApiError(RuntimeError):
    """Raised when Discord REST API returns an error or network failure."""


class DiscordClient:
    def __init__(self, bot_token, timeout=DEFAULT_TIMEOUT):
        self.bot_token = bot_token
        self.timeout = timeout

    def fetch_messages(self, channel_id, after=None, limit=25):
        params = {"limit": str(max(1, min(100, int(limit))))}
        if after is not None:
            params["after"] = str(after)
        query = urllib.parse.urlencode(params)
        url = f"{API_BASE}/channels/{channel_id}/messages?{query}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bot {self.bot_token}",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise DiscordApiError(f"HTTP {exc.code} fetching channel {channel_id}") from None
        except Exception as exc:
            raise DiscordApiError(f"{type(exc).__name__} fetching channel {channel_id}") from None
        if not isinstance(data, list):
            raise DiscordApiError(f"unexpected response type for channel {channel_id}")
        return data

    def download_image(self, url):
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            return None, None
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                data = resp.read(MAX_IMAGE_BYTES + 1)
        except Exception:
            return None, None
        if not data or len(data) > MAX_IMAGE_BYTES:
            return None, None
        ext = _CONTENT_TYPE_EXT.get(content_type)
        if not ext:
            path_part = urllib.parse.urlparse(url).path.lower()
            for suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                if path_part.endswith(suffix):
                    ext = ".jpg" if suffix == ".jpeg" else suffix
                    break
        if not ext:
            ext = ".png"
        return data, ext
