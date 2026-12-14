"""Minimal Discord REST API v10 client using stdlib urllib + Pillow compression."""

import io
import json
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "RiftRefDiscordMonitor/1.0"
DEFAULT_TIMEOUT = 20
MAX_RAW_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_IMAGE_DIM = 1280
DEFAULT_JPEG_QUALITY = 85

_CONTENT_TYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class DiscordApiError(RuntimeError):
    """Raised when Discord REST API returns an error or network failure."""


class RateLimitError(DiscordApiError):
    """Raised on HTTP 429 with server-provided retry_after seconds."""

    def __init__(self, retry_after=5.0, message="HTTP 429 rate limited"):
        super().__init__(message)
        self.retry_after = max(1.0, float(retry_after))


def compress_image(data, ext, max_dim=DEFAULT_MAX_IMAGE_DIM, quality=DEFAULT_JPEG_QUALITY):
    """Resize and JPEG-compress static images so QQ/OneBot payloads stay small.

    Animated GIFs are preserved as-is. If Pillow is unavailable or cannot decode
    the bytes, the original bytes are returned unchanged.
    """
    if not data:
        return data, ext
    try:
        from PIL import Image, ImageOps
    except Exception:
        return data, ext

    try:
        with Image.open(io.BytesIO(data)) as img:
            if getattr(img, "is_animated", False):
                return data, ext
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            resized = False
            if max(w, h) > max_dim:
                ratio = max_dim / float(max(w, h))
                new_size = (max(1, int(round(w * ratio))), max(1, int(round(h * ratio))))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
                resized = True

            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img

            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=quality, optimize=True)
            compressed = out.getvalue()
    except Exception:
        return data, ext

    if compressed and (resized or len(compressed) < len(data) or len(data) > MAX_IMAGE_BYTES):
        return compressed, ".jpg"
    return data, ext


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
            if exc.code == 429:
                retry_after = 5.0
                try:
                    header_val = exc.headers.get("Retry-After") if exc.headers else None
                    if header_val is not None:
                        retry_after = float(header_val)
                    else:
                        body = json.loads(exc.read().decode("utf-8"))
                        if isinstance(body, dict) and body.get("retry_after") is not None:
                            retry_after = float(body["retry_after"])
                except Exception:
                    retry_after = 5.0
                raise RateLimitError(retry_after, f"HTTP 429 fetching channel {channel_id}") from None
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
                data = resp.read(MAX_RAW_IMAGE_BYTES + 1)
        except Exception:
            return None, None
        if not data or len(data) > MAX_RAW_IMAGE_BYTES:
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
        data, ext = compress_image(data, ext)
        if not data or len(data) > MAX_IMAGE_BYTES:
            return None, None
        return data, ext
