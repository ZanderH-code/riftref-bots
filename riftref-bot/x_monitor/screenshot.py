"""Render a single tweet as a JPEG using chromium's headless screenshot."""

import glob
import os
import subprocess
import tempfile
import urllib.parse

from PIL import Image, ImageChops

EMBED_URL = "https://platform.twitter.com/embed/Tweet.html"
CHROMIUM_GLOB = "/home/ubuntu/.cache/ms-playwright/chromium-*/chrome-linux/chrome"
MIN_CROP_HEIGHT = 120
MIN_RENDER_HEIGHT = 150
CROP_PADDING = 20
JPEG_QUALITY = 85


class RenderError(Exception):
    pass


def find_chromium():
    candidates = [path for path in glob.glob(CHROMIUM_GLOB) if os.path.isfile(path)]
    if not candidates:
        raise RenderError("chromium binary not found")
    return max(candidates, key=os.path.getmtime)


def _crop_bytes(path):
    with Image.open(path) as original:
        image = original.convert("RGB")
    width, height = image.size
    white = Image.new("RGB", image.size, (255, 255, 255))
    difference = ImageChops.difference(image, white)
    bbox = difference.getbbox()
    if bbox is None:
        raise RenderError("screenshot is blank")
    bottom = min(height, max(MIN_CROP_HEIGHT, bbox[3] + CROP_PADDING))
    cropped = image.crop((0, 0, width, bottom))
    if cropped.height < MIN_RENDER_HEIGHT:
        raise RenderError("screenshot is too small after cropping")
    return cropped


def render_tweet(tweet_id, out_path, chromium_path="", lang="en", timeout=40):
    chromium = chromium_path or find_chromium()
    out_path = os.fspath(out_path)
    directory = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(directory, exist_ok=True)
    descriptor, screenshot = tempfile.mkstemp(prefix=".x-shot-", suffix=".png", dir=directory)
    os.close(descriptor)
    os.unlink(screenshot)
    url = "%s?id=%s&lang=%s" % (
        EMBED_URL,
        urllib.parse.quote(str(tweet_id), safe=""),
        urllib.parse.quote(str(lang), safe=""),
    )
    command = [
        chromium,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        "--window-size=600,1800",
        "--virtual-time-budget=25000",
        "--screenshot=" + screenshot,
        url,
    ]
    try:
        try:
            result = subprocess.run(command, timeout=timeout, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise RenderError("chromium screenshot timed out") from None
        if result.returncode != 0:
            raise RenderError("chromium exited with status %s" % result.returncode)
        if not os.path.isfile(screenshot):
            raise RenderError("chromium did not produce a screenshot")
        try:
            image = _crop_bytes(screenshot)
        except OSError:
            raise RenderError("screenshot could not be read") from None
        descriptor, temporary = tempfile.mkstemp(prefix=".x-jpeg-", suffix=".jpg", dir=directory)
        os.close(descriptor)
        try:
            image.save(temporary, "JPEG", quality=JPEG_QUALITY)
            os.replace(temporary, out_path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    finally:
        try:
            os.unlink(screenshot)
        except OSError:
            pass
    return out_path
