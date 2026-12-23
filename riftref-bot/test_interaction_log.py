import asyncio
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import bot
from interaction_log import AsyncInteractionLog, InteractionLog, main, read_records, redact, sensitive_values


class Capture:
    def __init__(self):
        self.records = []

    def emit(self, record):
        self.records.append(record)


class InteractionMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot.pending.clear()
        self.capture = Capture()
        self.log_patch = patch.object(bot, "interaction_log", self.capture)
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.sender = AsyncMock(return_value={"message_id": 321})
        self.send_patch = patch.object(bot.matcher, "send", self.sender)
        self.send_patch.start()
        self.addCleanup(self.send_patch.stop)
        self.scope = patch.object(bot.referee, "classify_question", return_value=True)
        self.scope.start()
        self.addCleanup(self.scope.stop)
        # Never call the live judge.
        bridge = patch.dict(os.environ, {"JUDGE_BRIDGE_URL": ""})
        bridge.start()
        self.addCleanup(bridge.stop)

    def event(self, text, mention=True, group=12, user=34):
        return SimpleNamespace(user_id=user, group_id=group, message_id=56, self_id=99,
                               get_plaintext=lambda: text, is_tome=lambda: mention)

    async def test_success_and_segments_have_same_id_and_sent_ids(self):
        with patch.object(bot.referee, "answer", return_value="answer"), \
             patch.object(bot, "split_reply", return_value=["first", "second"]):
            await bot.handle(self.event("规则问题"))
        events = self.capture.records
        self.assertEqual(["start", "send", "send", "send", "finish"], [e["event"] for e in events])
        self.assertEqual(1, len({e["interaction_id"] for e in events}))
        sends = [e for e in events if e["event"] == "send"]
        self.assertEqual([1, 2, 3], [e["sequence"] for e in sends])
        self.assertTrue(all(e["status"] == "sent" and e["message_id"] == 321 for e in sends))
        self.assertIn("first", sends[1]["text"])
        self.assertEqual("规则问题", events[-1]["effective_text"])
        self.assertEqual("question", events[-1]["processing_type"])
        self.assertEqual("answered", events[-1]["result"])

    async def test_quoted_text_is_merged_and_private_message_is_processed(self):
        event = self.event("怎么处理？", group=None, mention=True)
        event.reply = SimpleNamespace(message="引用的问题", sender=SimpleNamespace(user_id=22))
        with patch.object(bot.referee, "answer", return_value="回答"):
            await bot.handle(event)
        self.assertEqual("private", self.capture.records[0]["chat_type"])
        self.assertEqual("怎么处理？", self.capture.records[0]["raw_text"])
        self.assertEqual("引用的问题\n怎么处理？", self.capture.records[-1]["effective_text"])

    async def test_ignored_group_and_own_message_not_logged(self):
        await bot.handle(self.event("没有@", mention=False))
        await bot.handle(SimpleNamespace(user_id=99, self_id=99))
        self.assertEqual([], self.capture.records)
        self.sender.assert_not_awaited()

    async def test_send_failure_and_card_unconfirmed(self):
        self.sender.side_effect = RuntimeError("private details")
        with self.assertRaises(RuntimeError):
            await bot.handle(self.event("帮助"))
        send = next(e for e in self.capture.records if e["event"] == "send")
        self.assertEqual(("failed", "RuntimeError"), (send["status"], send["error_type"]))
        self.assertEqual("exception", self.capture.records[-1]["result"])
        self.capture.records.clear()
        with patch.object(bot.referee, "card_responses", return_value=[("卡名", ["https://example.com/a.png"]) ]), \
             patch.object(bot.referee, "card_candidates", return_value=("中文", "卡名", [])), \
             patch.object(bot.referee, "homophone_card_candidates", return_value=None):
            await bot.handle(self.event("查卡 卡名"))
        send = next(e for e in self.capture.records if e["event"] == "send")
        self.assertEqual("unconfirmed", send["status"])
        self.assertEqual(["https://example.com/a.png"], send["images"])
        self.assertEqual("send_unconfirmed", self.capture.records[-1]["result"])
        self.assertEqual(2, self.sender.await_count)

    async def test_timeout_is_logged(self):
        with patch.object(bot.referee, "classify_question", side_effect=TimeoutError):
            await bot.handle(self.event("规则问题"))
        self.assertEqual("timeout", self.capture.records[-1]["result"])
        self.assertTrue(any("超时" in e.get("text", "") for e in self.capture.records))

    async def test_choice_records_original_question_and_selected_card(self):
        options = [{"name": "测试卡", "id": "a", "publicCode": "AAA-001/001"}]
        bot.pending[(12, 34)] = (bot.time.monotonic() + 120, "question_card", ("手雷能用吗", "手雷"), options)
        with patch.object(bot.referee, "answer", return_value="回答"):
            await bot.handle(self.event("1", mention=False))
        finish = self.capture.records[-1]
        self.assertEqual("choice", finish["processing_type"])
        self.assertEqual("手雷能用吗", finish["selection"]["original_question"])
        self.assertEqual("测试卡", finish["selection"]["selected"]["name"])
        self.assertEqual("测试卡能用吗", finish["effective_text"])

    async def test_concurrent_interactions_keep_send_ids_separate(self):
        async def answer(question):
            await asyncio.sleep(0)
            return "回答" + question
        async def model_work(function, *args):
            if function == bot.referee.classify_question:
                return True
            return await answer(args[0])
        with patch.object(bot, "run_model_work", side_effect=model_work):
            await asyncio.gather(bot.handle(self.event("问题甲", user=1)),
                                 bot.handle(self.event("问题乙", user=2)))
        starts = [e for e in self.capture.records if e["event"] == "start"]
        self.assertEqual(2, len({e["interaction_id"] for e in starts}))
        for start in starts:
            events = [e for e in self.capture.records if e["interaction_id"] == start["interaction_id"]]
            sends = [e for e in events if e["event"] == "send"]
            self.assertEqual([1, 2], [e["sequence"] for e in sends])
            self.assertIn(start["raw_text"], sends[-1]["text"])

    async def test_real_writer_failure_does_not_interrupt_reply(self):
        with tempfile.TemporaryDirectory() as directory:
            blocked = Path(directory) / "not-a-directory"
            blocked.write_text("x")
            writer = AsyncInteractionLog()
            writer.writer = InteractionLog(blocked / "logs")
            try:
                with patch.object(bot, "interaction_log", writer), self.assertLogs("interaction_log", level="WARNING"):
                    await bot.handle(self.event("帮助"))
                    await asyncio.to_thread(writer.flush)
                self.sender.assert_awaited_once()
            finally:
                writer.close()

    async def test_logging_failure_does_not_interrupt_reply(self):
        with patch.object(self.capture, "emit", side_effect=OSError("disk")):
            await bot.handle(self.event("帮助"))
        self.sender.assert_awaited_once()


class InteractionStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private"

    def test_permissions_and_secret_redaction(self):
        now = dt.datetime(2026, 11, 4, tzinfo=dt.timezone.utc)
        writer = InteractionLog(self.path, cleanup_interval=0)
        env = {"LLM_API_KEY": "secret-example-456", "MY_ACCESS_TOKEN": "token-example-123"}
        with patch.dict(os.environ, env), patch("interaction_log.utc_now", return_value=now):
            original_umask = os.umask(0o777)
            try:
                writer.append({"interaction_id": "x", "text": "secret-example-456 token-example-123 Authorization: Bearer abcdef"})
            finally:
                os.umask(original_umask)
        path = self.path / "interactions-2026-11-04.jsonl"
        content = path.read_text()
        self.assertNotIn("secret-example-456", content)
        self.assertNotIn("token-example-123", content)
        self.assertNotIn("abcdef", content)
        self.assertIn("[REDACTED]", content)
        self.assertEqual(0o700, self.path.stat().st_mode & 0o777)
        self.assertEqual(0o600, path.stat().st_mode & 0o777)

    def test_bot_env_values_and_url_token_are_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "bot.env").write_text("SOME_CONFIG=private-value\n", encoding="utf-8")
            old = os.getcwd()
            try:
                os.chdir(directory)
                text = redact("private-value https://example.com/?token=abc123", sensitive_values())
            finally:
                os.chdir(old)
        self.assertNotIn("private-value", text)
        self.assertNotIn("abc123", text)

    def test_short_secrets_are_not_replaced_and_env_files_are_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.env"
            path.write_text("SHORT=1234\nLONG=abcdefgh\n", encoding="utf-8")
            old = os.getcwd()
            original_read = Path.read_text
            reads = []
            def tracked_read(file, *args, **kwargs):
                if file == path:
                    reads.append(file)
                return original_read(file, *args, **kwargs)
            try:
                os.chdir(directory)
                with patch.dict(os.environ, {"SAMPLE_API_KEY": "short"}), \
                     patch.object(Path, "read_text", tracked_read):
                    secrets = sensitive_values()
                    self.assertEqual("1234 short [REDACTED]", redact("1234 short abcdefgh", secrets))
                    sensitive_values()
                    self.assertEqual(1, len(reads))
                    path.write_text("SHORT=1234\nLONG=ijklmnop\n", encoding="utf-8")
                    stat = path.stat()
                    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
                    refreshed = sensitive_values()
                    self.assertIn("ijklmnop", refreshed)
                    self.assertNotIn("abcdefgh", refreshed)
                    self.assertEqual(2, len(reads))
            finally:
                os.chdir(old)

    def test_age_and_size_cleanup(self):
        self.path.mkdir()
        for day, text in (("2026-10-01", "old"), ("2026-11-02", "a" * 20), ("2026-11-03", "b" * 20)):
            (self.path / f"interactions-{day}.jsonl").write_text(text)
        writer = InteractionLog(self.path, retention_days=3, max_bytes=21)
        writer.cleanup(dt.datetime(2026, 11, 4, tzinfo=dt.timezone.utc))
        self.assertEqual(["interactions-2026-11-03.jsonl"], [p.name for p in self.path.iterdir()])

    def test_write_failure_is_swallowed_and_warning_throttled(self):
        writer = InteractionLog(self.path)
        with patch("interaction_log.os.open", side_effect=OSError("sensitive")), \
             self.assertLogs("interaction_log", level="WARNING") as logs:
            writer.append({"event": "start"})
            writer.append({"event": "start"})
        self.assertEqual(1, len(logs.output))
        self.assertNotIn("sensitive", logs.output[0])

    def test_cli_filters_and_outputs_complete_timeline(self):
        self.path.mkdir()
        records = [
            {"interaction_id": "a", "event": "start", "user_id": 5, "group_id": 7, "timestamp": "2026-11-04T00:00:00Z", "raw_text": "符文"},
            {"interaction_id": "a", "event": "send", "status": "failed", "timestamp": "2026-11-04T00:00:01Z"},
            {"interaction_id": "a", "event": "finish", "result": "timeout", "timestamp": "2026-11-04T00:00:02Z"},
            {"interaction_id": "b", "event": "start", "user_id": 6, "group_id": 7, "timestamp": "2026-11-04T00:00:00Z"},
        ]
        (self.path / "interactions-2026-11-04.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in records), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--dir", str(self.path), "--from-date", "2026-11-04", "--to-date", "2026-11-04", "--user-id", "5", "--group-id", "7", "--status", "failed", "--result", "timeout", "--keyword", "符文"])
        self.assertEqual(["start", "send", "finish"], [json.loads(line)["event"] for line in output.getvalue().splitlines()])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--dir", str(self.path), "--interaction-id", "a"])
        self.assertEqual(3, len(output.getvalue().splitlines()))
        self.assertEqual(4, len(list(read_records(self.path))))


if __name__ == "__main__":
    unittest.main()
