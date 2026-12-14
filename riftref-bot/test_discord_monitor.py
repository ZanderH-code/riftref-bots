import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from discord_monitor.config import ConfigError, load_config
from discord_monitor.main import (
    Deps,
    clean_markdown,
    extract_image_urls,
    extract_text,
    poll_once,
)
from discord_monitor.state import StateStore


class FakeDiscordClient:
    def __init__(self, messages_by_call, images=None):
        self.calls = list(messages_by_call)
        self.images = dict(images or {})
        self.requests = []

    def fetch_messages(self, channel_id, after=None, limit=25):
        self.requests.append((channel_id, after, limit))
        if not self.calls:
            return []
        item = self.calls.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def download_image(self, url):
        return self.images.get(url, (None, None))


class DiscordMonitorTests(unittest.TestCase):
    def test_load_config_reads_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "bot.token"
            tok.write_text("fake-token-123\n", encoding="utf-8")
            cfg_path = Path(tmp) / "discord-monitor.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "interval_seconds": 30,
                        "bot_token_file": str(tok),
                        "translate": True,
                        "channels": [
                            {
                                "channel_id": "1483954290673586207",
                                "name": "reveals",
                                "prefix": "【新卡发布】",
                                "group_ids": [1026736485],
                                "only_bots": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.bot_token, "fake-token-123")
            self.assertEqual(cfg.interval_seconds, 30)
            self.assertEqual(len(cfg.channels), 1)
            self.assertEqual(cfg.channels[0].group_ids, (1026736485,))

    def test_load_config_rejects_invalid_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "discord-monitor.json"
            cfg_path.write_text(
                json.dumps({"bot_token": "x", "channels": [{"channel_id": "abc", "group_ids": [1]}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

    def test_clean_markdown_and_extract_embeds(self):
        self.assertEqual(
            clean_markdown("# Ekko, Revolutionary\n**Nation Clash Winner Alt Art Prize**"),
            "Ekko, Revolutionary\nNation Clash Winner Alt Art Prize",
        )
        msg = {
            "content": "# Light of Demacia, Lux",
            "attachments": [
                {"filename": "card1.png", "content_type": "image/png", "url": "https://cdn.example/1.png"},
                {"filename": "card2.webp", "content_type": "image/webp", "url": "https://cdn.example/2.webp"},
            ],
            "embeds": [
                {
                    "title": "Bonus Info",
                    "description": "Promo edition",
                    "image": {"url": "https://cdn.example/3.jpg"},
                }
            ],
        }
        self.assertIn("Light of Demacia, Lux", extract_text(msg))
        self.assertIn("Bonus Info", extract_text(msg))
        self.assertEqual(
            extract_image_urls(msg),
            ["https://cdn.example/1.png", "https://cdn.example/2.webp", "https://cdn.example/3.jpg"],
        )

    def test_baseline_then_incremental_poll_with_translation_and_multi_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "discord-monitor.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bot_token": "tok",
                        "translate": True,
                        "channels": [
                            {
                                "channel_id": "1483954290673586207",
                                "name": "reveals",
                                "prefix": "【新卡发布】",
                                "group_ids": [1026736485],
                                "only_bots": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            state = StateStore(Path(tmp) / "state.json")
            outbox = Path(tmp) / "outbox"

            client = FakeDiscordClient(
                messages_by_call=[
                    # First poll: historical message -> baseline only
                    [
                        {
                            "id": "100",
                            "author": {"id": "999", "bot": True},
                            "content": "# Old Card",
                            "attachments": [],
                            "embeds": [],
                        }
                    ],
                    # Second poll: one human chat (ignored) + one bot reveal with 2 images
                    [
                        {
                            "id": "101",
                            "author": {"id": "222", "bot": False},
                            "content": "nice card!",
                            "attachments": [],
                            "embeds": [],
                        },
                        {
                            "id": "102",
                            "author": {"id": "999", "bot": True},
                            "webhook_id": "999",
                            "content": "# Mad Chemist, Singed",
                            "attachments": [
                                {"filename": "a.png", "content_type": "image/png", "url": "https://cdn.example/a.png"},
                                {"filename": "b.jpg", "content_type": "image/jpeg", "url": "https://cdn.example/b.jpg"},
                            ],
                            "embeds": [],
                        },
                    ],
                ],
                images={
                    "https://cdn.example/a.png": (b"PNGDATA", ".png"),
                    "https://cdn.example/b.jpg": (b"JPGDATA", ".jpg"),
                },
            )
            deps = Deps(outbox_dir=str(outbox), translate=lambda text: "疯狂化学家 辛吉德")

            first = poll_once(cfg, state, client, deps=deps, now=1700000000)
            self.assertEqual(first["items"], 0)
            self.assertEqual(state.last_id("1483954290673586207"), "100")

            second = poll_once(cfg, state, client, deps=deps, now=1700000060)
            self.assertEqual(second["items"], 1)
            self.assertEqual(state.last_id("1483954290673586207"), "102")

            item_path = outbox / "discord-1483954290673586207-102.json"
            self.assertTrue(item_path.is_file())
            payload = json.loads(item_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["group_ids"], [1026736485])
            self.assertEqual(
                payload["images"],
                ["discord-1483954290673586207-102-0.png", "discord-1483954290673586207-102-1.jpg"],
            )
            self.assertIn("【新卡发布】", payload["text"])
            self.assertIn("疯狂化学家 辛吉德", payload["text"])
            self.assertIn("Mad Chemist, Singed", payload["text"])
            self.assertTrue((outbox / "discord-heartbeat.json").is_file())

    def test_bot_outbox_sends_multi_images_and_skips_discord_heartbeat(self):
        if "bot" in sys.modules:
            riftref_bot = sys.modules["bot"]
        else:
            with mock.patch("referee.Referee", return_value=mock.MagicMock()):
                import bot as riftref_bot

        with tempfile.TemporaryDirectory() as tmp:
            outbox = Path(tmp)
            (outbox / "discord-heartbeat.json").write_text('{"ts":1,"ok":true}', encoding="utf-8")
            (outbox / "discord-1-102-0.png").write_bytes(b"IMG0")
            (outbox / "discord-1-102-1.jpg").write_bytes(b"IMG1")
            (outbox / "discord-1-102.json").write_text(
                json.dumps(
                    {
                        "group_ids": [1026736485],
                        "text": "【新卡发布】\n辛吉德",
                        "image": "discord-1-102-0.png",
                        "images": ["discord-1-102-0.png", "discord-1-102-1.jpg"],
                        "source_url": "",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            fake_bot = AsyncMock()
            sent = asyncio.run(riftref_bot.send_outbox_once(fake_bot, str(outbox)))
            self.assertEqual(sent, 1)
            fake_bot.send_group_msg.assert_awaited_once()
            call_kwargs = fake_bot.send_group_msg.call_args.kwargs
            self.assertEqual(call_kwargs["group_id"], 1026736485)
            segments = list(call_kwargs["message"])
            image_segs = [s for s in segments if s.type == "image"]
            text_segs = [s for s in segments if s.type == "text"]
            self.assertEqual(len(image_segs), 2)
            self.assertEqual(len(text_segs), 1)
            self.assertEqual(text_segs[0].data["text"], "\n【新卡发布】\n辛吉德")
            # Heartbeat untouched, json + both images archived to sent/
            self.assertTrue((outbox / "discord-heartbeat.json").is_file())
            self.assertTrue((outbox / "sent" / "discord-1-102.json").is_file())
            self.assertTrue((outbox / "sent" / "discord-1-102-0.png").is_file())
            self.assertTrue((outbox / "sent" / "discord-1-102-1.jpg").is_file())

    def test_compress_image_resizes_large_png_to_smaller_jpeg(self):
        import io
        from PIL import Image
        from discord_monitor.client import compress_image

        buf = io.BytesIO()
        Image.new("RGBA", (2400, 1600), (80, 140, 220, 255)).save(buf, format="PNG")
        raw = buf.getvalue()
        compressed, ext = compress_image(raw, ".png")
        self.assertEqual(ext, ".jpg")
        with Image.open(io.BytesIO(compressed)) as out_img:
            self.assertLessEqual(max(out_img.size), 1280)

    def test_image_download_failure_retries_then_degrades_and_uses_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "discord-monitor.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bot_token": "tok",
                        "translate": False,
                        "channels": [
                            {"channel_id": "1483954290673586207", "name": "reveals", "group_ids": [1026736485]}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            state = StateStore(Path(tmp) / "state.json")
            state.set_last_id("1483954290673586207", "100")
            outbox = Path(tmp) / "outbox"

            # Pure image message: fails 2 times (cursor held), 3rd time degrades and advances
            msg_fail = {
                "id": "105",
                "type": 0,
                "author": {"id": "999", "bot": True},
                "content": "",
                "attachments": [
                    {"filename": "x.png", "content_type": "image/png", "url": "https://cdn.example/bad.png"}
                ],
                "embeds": [],
            }
            client = FakeDiscordClient([ [msg_fail], [msg_fail], [msg_fail] ], images={})
            deps = Deps(outbox_dir=str(outbox), translate=lambda t: t)

            r1 = poll_once(cfg, state, client, deps=deps, now=1700000000)
            self.assertEqual(r1["items"], 0)
            self.assertEqual(state.last_id("1483954290673586207"), "100")

            r2 = poll_once(cfg, state, client, deps=deps, now=1700000060)
            self.assertEqual(r2["items"], 0)
            self.assertEqual(state.last_id("1483954290673586207"), "100")

            r3 = poll_once(cfg, state, client, deps=deps, now=1700000120)
            self.assertEqual(r3["items"], 1)
            self.assertEqual(state.last_id("1483954290673586207"), "105")
            payload = json.loads((outbox / "discord-1483954290673586207-105.json").read_text(encoding="utf-8"))
            self.assertIn("图片获取失败", payload["text"])

            # Proxy fallback works when primary url fails
            msg_proxy = {
                "id": "106",
                "type": 0,
                "author": {"id": "999", "bot": True},
                "content": "# Card",
                "attachments": [
                    {
                        "filename": "p.png",
                        "content_type": "image/png",
                        "url": "https://cdn.example/down.png",
                        "proxy_url": "https://media.example/ok.png",
                    }
                ],
                "embeds": [],
            }
            client2 = FakeDiscordClient([[msg_proxy]], images={"https://media.example/ok.png": (b"OKIMG", ".png")})
            r4 = poll_once(cfg, state, client2, deps=deps, now=1700000180)
            self.assertEqual(r4["items"], 1)
            p106 = json.loads((outbox / "discord-1483954290673586207-106.json").read_text(encoding="utf-8"))
            self.assertEqual(p106["images"], ["discord-1483954290673586207-106-0.png"])

    def test_empty_channel_baseline_and_english_unchanged_translation_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "discord-monitor.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bot_token": "tok",
                        "translate": True,
                        "channels": [
                            {"channel_id": "1483954290673586207", "name": "reveals", "group_ids": [1026736485]}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            state = StateStore(Path(tmp) / "state.json")
            outbox = Path(tmp) / "outbox"
            client = FakeDiscordClient(
                [
                    [],
                    [
                        {
                            "id": "9999999999999999999",
                            "type": 12,  # system follow message, must be ignored
                            "author": {"id": "1", "bot": True},
                            "content": "followed channel",
                            "attachments": [],
                            "embeds": [],
                        },
                        {
                            "id": "9999999999999999998",
                            "type": 0,
                            "author": {"id": "1", "bot": True},
                            "content": "# Legacy Runes",
                            "attachments": [],
                            "embeds": [],
                        },
                    ],
                ]
            )
            deps = Deps(outbox_dir=str(outbox), translate=lambda text: text)
            poll_once(cfg, state, client, deps=deps, now=1700000000)
            self.assertIsNotNone(state.last_id("1483954290673586207"))

            res = poll_once(cfg, state, client, deps=deps, now=1700000060)
            self.assertEqual(res["items"], 1)
            payload = json.loads(
                (outbox / "discord-1483954290673586207-9999999999999999998.json").read_text(encoding="utf-8")
            )
            self.assertIn("（译文不可用）", payload["text"])

    def test_bot_outbox_dedup_cleans_multi_images_and_final_attempt_falls_back_to_text(self):
        if "bot" in sys.modules:
            riftref_bot = sys.modules["bot"]
        else:
            with mock.patch("referee.Referee", return_value=mock.MagicMock()):
                import bot as riftref_bot

        with tempfile.TemporaryDirectory() as tmp:
            outbox = Path(tmp)
            (outbox / "sent").mkdir()
            (outbox / "sent" / "discord-1-200.json").write_text("{}", encoding="utf-8")
            (outbox / "discord-1-200.json").write_text(
                json.dumps({"group_ids": [1], "text": "dup", "images": ["discord-1-200-0.png", "discord-1-200-1.jpg"]}),
                encoding="utf-8",
            )
            (outbox / "discord-1-200-0.png").write_bytes(b"A")
            (outbox / "discord-1-200-1.jpg").write_bytes(b"B")

            fake_bot = AsyncMock()
            sent = asyncio.run(riftref_bot.send_outbox_once(fake_bot, str(outbox)))
            self.assertEqual(sent, 0)
            self.assertFalse((outbox / "discord-1-200.json").exists())
            self.assertFalse((outbox / "discord-1-200-0.png").exists())
            self.assertFalse((outbox / "discord-1-200-1.jpg").exists())

            # Final retry falls back to text-only when image send fails
            (outbox / "discord-1-201-0.jpg").write_bytes(b"BIGIMG")
            (outbox / "discord-1-201.json").write_text(
                json.dumps({"group_ids": [1026736485], "text": "【新卡发布】\n卡名", "images": ["discord-1-201-0.jpg"]}),
                encoding="utf-8",
            )
            riftref_bot._outbox_set_attempt_state(str(outbox), "discord-1-201.json", riftref_bot.OUTBOX_MAX_ATTEMPTS - 1, (), 0.0)

            calls = []
            async def flaky_send(group_id, message):
                calls.append(message)
                if any(s.type == "image" for s in message):
                    raise RuntimeError("payload too large")
            fake_bot2 = mock.MagicMock()
            fake_bot2.send_group_msg = AsyncMock(side_effect=flaky_send)
            sent2 = asyncio.run(riftref_bot.send_outbox_once(fake_bot2, str(outbox)))
            self.assertEqual(sent2, 1)
            self.assertEqual(len(calls), 2)
            self.assertIn("图片发送失败", str(calls[1]))

    def test_monitor_heartbeat_check(self):
        import monitor

        with tempfile.TemporaryDirectory() as tmp:
            hb = Path(tmp) / "discord-heartbeat.json"
            self.assertIsNone(monitor.check_heartbeat(hb, 600, "Discord 监控", now=1000))
            hb.write_text(json.dumps({"ts": 900, "ok": True, "errors": []}), encoding="utf-8")
            self.assertIsNone(monitor.check_heartbeat(hb, 600, "Discord 监控", now=1000))
            self.assertEqual(monitor.check_heartbeat(hb, 600, "Discord 监控", now=2000), "Discord 监控心跳超时")
            hb.write_text(json.dumps({"ts": 1990, "ok": False, "errors": ["err"]}), encoding="utf-8")
            self.assertEqual(monitor.check_heartbeat(hb, 600, "Discord 监控", now=2000), "Discord 监控运行报错")


if __name__ == "__main__":
    unittest.main()
