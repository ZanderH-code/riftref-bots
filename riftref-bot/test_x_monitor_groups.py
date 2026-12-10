import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from x_monitor.config import Account, ConfigError, load_config
from x_monitor.main import _alert


class TestXMonitorConfig(unittest.TestCase):
    def _write_cfg(self, tmp, data):
        path = Path(tmp) / "x-monitor.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_group_ids_and_default_alert_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cfg(tmp, {
                "accounts": [{
                    "screen_name": "davetron",
                    "group_ids": [1026736485, 715081631, 1026736485],
                }]
            })
            cfg = load_config(path)
            acct = cfg.accounts[0]
            self.assertEqual(acct.group_ids, (1026736485, 715081631))
            self.assertEqual(acct.group_id, 1026736485)
            self.assertEqual(acct.alert_group_id, 1026736485)

    def test_legacy_single_group_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cfg(tmp, {
                "accounts": [{
                    "screen_name": "playriftbound",
                    "group_id": 1026736485,
                }]
            })
            cfg = load_config(path)
            acct = cfg.accounts[0]
            self.assertEqual(acct.group_ids, (1026736485,))
            self.assertEqual(acct.group_id, 1026736485)
            self.assertEqual(acct.alert_group_id, 1026736485)

    def test_explicit_alert_group_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cfg(tmp, {
                "accounts": [{
                    "screen_name": "davetron",
                    "group_ids": [715081631, 1026736485],
                    "alert_group_id": 1026736485,
                }]
            })
            cfg = load_config(path)
            self.assertEqual(cfg.accounts[0].alert_group_id, 1026736485)

    def test_invalid_group_ids_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cfg(tmp, {
                "accounts": [{
                    "screen_name": "davetron",
                    "group_ids": [],
                }]
            })
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_alert_targets_only_alert_group_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            acct = Account(
                screen_name="davetron",
                group_ids=(1026736485, 715081631),
                alert_group_id=1026736485,
            )
            ident = _alert(tmp, acct, 1700000000)
            payload = json.loads((Path(tmp) / (ident + ".json")).read_text(encoding="utf-8"))
            self.assertEqual(payload["group_id"], 1026736485)
            self.assertNotIn("group_ids", payload)


class FakeBot:
    def __init__(self, fail_once_groups=()):
        self.sent = []
        self.fail_once = set(fail_once_groups)

    async def send_group_msg(self, group_id, message):
        if group_id in self.fail_once:
            self.fail_once.remove(group_id)
            raise RuntimeError("transient error")
        self.sent.append((group_id, str(message)))


def _import_bot():
    import sys
    if "bot" in sys.modules:
        return sys.modules["bot"]
    with mock.patch("referee.Referee", return_value=mock.MagicMock()):
        import bot as bot_mod
    return bot_mod


class TestBotOutboxMultiGroup(unittest.TestCase):
    def test_multi_group_and_partial_retry_no_duplicate(self):
        bot_mod = _import_bot()

        with tempfile.TemporaryDirectory() as tmp:
            item = {
                "id": "12345",
                "group_id": 1026736485,
                "group_ids": [1026736485, 715081631],
                "text": "hello riftbound",
                "source_url": "https://x.com/davetron/status/12345",
            }
            (Path(tmp) / "12345.json").write_text(json.dumps(item), encoding="utf-8")

            fake = FakeBot(fail_once_groups=[715081631])
            with mock.patch("bot.time.time", return_value=1000.0):
                # First cycle: 1026736485 succeeds, 715081631 fails -> backoff 5s
                sent_count = asyncio.run(bot_mod.send_outbox_once(fake, tmp))
                self.assertEqual(sent_count, 0)
                self.assertEqual([g for g, _ in fake.sent], [1026736485])
                self.assertTrue((Path(tmp) / "12345.json").exists())

            with mock.patch("bot.time.time", return_value=1002.0):
                # Before backoff expires: skipped without retrying
                sent_count = asyncio.run(bot_mod.send_outbox_once(fake, tmp))
                self.assertEqual(sent_count, 0)
                self.assertEqual([g for g, _ in fake.sent], [1026736485])

            with mock.patch("bot.time.time", return_value=1006.0):
                # After backoff expires: only 715081631 is sent, 1026736485 is NOT duplicated
                sent_count = asyncio.run(bot_mod.send_outbox_once(fake, tmp))
                self.assertEqual(sent_count, 1)
                self.assertEqual([g for g, _ in fake.sent], [1026736485, 715081631])
                self.assertTrue((Path(tmp) / "sent" / "12345.json").exists())

    def test_multi_group_with_image_and_archive(self):
        bot_mod = _import_bot()

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "img1.jpg"
            img_path.write_bytes(b"\xff\xd8\xff\xd9")
            item = {
                "id": "img1",
                "group_id": 1026736485,
                "group_ids": [1026736485, 715081631],
                "text": "with image",
                "image": str(img_path),
                "source_url": "https://x.com/davetron/status/img1",
            }
            (Path(tmp) / "img1.json").write_text(json.dumps(item), encoding="utf-8")
            fake = FakeBot()
            sent_count = asyncio.run(bot_mod.send_outbox_once(fake, tmp))
            self.assertEqual(sent_count, 1)
            self.assertEqual([g for g, _ in fake.sent], [1026736485, 715081631])
            self.assertTrue((Path(tmp) / "sent" / "img1.json").exists())
            self.assertTrue((Path(tmp) / "sent" / "img1.jpg").exists())

    def test_corrupted_attempt_state_falls_back_cleanly(self):
        bot_mod = _import_bot()

        with tempfile.TemporaryDirectory() as tmp:
            attempts_dir = Path(tmp) / ".attempts"
            attempts_dir.mkdir()
            (attempts_dir / "bad.json.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(bot_mod._outbox_attempt_state(tmp, "bad.json"), (0, set(), 0.0))

    def test_alert_single_group_only(self):
        bot_mod = _import_bot()

        with tempfile.TemporaryDirectory() as tmp:
            item = {
                "id": "alert-1",
                "kind": "alert",
                "group_id": 1026736485,
                "text": "alert msg",
                "source_url": "https://x.com/davetron",
            }
            (Path(tmp) / "alert-1.json").write_text(json.dumps(item), encoding="utf-8")
            fake = FakeBot()
            sent_count = asyncio.run(bot_mod.send_outbox_once(fake, tmp))
            self.assertEqual(sent_count, 1)
            self.assertEqual([g for g, _ in fake.sent], [1026736485])


if __name__ == "__main__":
    unittest.main()
