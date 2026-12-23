import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import bot
from riftref_core.bug_report import RecentContextBuffer


class JudgeBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot.pending.clear()
        self.requests, self.delay = [], 0
        self.sender = AsyncMock(return_value={"message_id": 1})

        def judge(url, body, headers, timeout):
            self.requests.append(bot.json.loads(body))
            time.sleep(self.delay)
            return {"type": "CitationAnswer", "text": "【结论】可以进攻。\n\n【结算依据】\n依据"}
        for patcher in (patch.object(bot.matcher, "send", self.sender),
                        patch.object(bot, "interaction_log", SimpleNamespace(emit=lambda record: None)),
                        patch.object(bot, "recent_context", RecentContextBuffer()),
                        patch.dict(os.environ, {"JUDGE_BRIDGE_URL": "http://127.0.0.1:9/v1/judge"}),
                        patch.object(bot.referee_module, "_post_json_keepalive", side_effect=judge)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def ask(self, text, user=1, mention=True):
        await bot.handle(SimpleNamespace(user_id=user, group_id=10, message_id=5, self_id=99,
                                         get_plaintext=lambda: text, is_tome=lambda: mention))

    async def test_followup_carries_only_the_same_users_question(self):
        with patch.object(bot.referee, "classify_question", return_value=True) as classify:
            await self.ask("灼焰飞龙能进攻吗")
            await self.ask("那它能防守吗", user=2)
            classify.reset_mock()
            await self.ask("那它能防守吗")
            classify.assert_not_called()
            await self.ask("灼焰飞龙打出后，对手的单位在战场上能不能对它进行响应和防守")
        contexts = [request["context"] for request in self.requests]
        self.assertEqual(contexts, [[], [], [{"question": "灼焰飞龙能进攻吗", "answer": "可以进攻。"}], []])

    async def test_followup_without_a_mention_is_ignored(self):
        with patch.object(bot.referee, "classify_question", return_value=True):
            await self.ask("灼焰飞龙能进攻吗")
            self.sender.reset_mock()
            for text in ("那它能防守吗", "为什么", "不对吧", "单位在战场上，不是在基地里"):
                await self.ask(text, mention=False)
        self.sender.assert_not_called()
        self.assertEqual(len(self.requests), 1)

    async def test_followup_does_not_ask_again_for_a_card_already_named(self):
        with patch.object(bot.referee, "classify_question", return_value=True), \
             patch.object(bot.referee, "resolve_card_from_context", return_value=None):
            await self.ask("嚼火者手雷 能对基地单位使用吗")
            await self.ask("那 手雷 能反应吗")
            self.assertIn("嚼火者手雷", self.requests[-1]["question"])
            self.assertEqual(bot.pending, {})
            await self.ask("传奇能不能把 手雷 从废牌堆里拉出来")
        self.assertEqual(len(self.requests), 2)
        self.assertIn((10, 1), bot.pending)

    async def test_long_rulings_send_one_progress_notice(self):
        self.delay = 0.2
        with patch.object(bot, "PROGRESS_NOTICE_SECONDS", 0.05), \
             patch.object(bot.referee, "classify_question", return_value=True):
            await self.ask("灼焰飞龙能进攻吗")
        sent = [str(call.args[0]) for call in self.sender.call_args_list]
        self.assertEqual([text == bot.PROGRESS_NOTICE for text in sent], [False, True, False])
        self.assertIn("可以进攻", sent[-1])


if __name__ == "__main__":
    unittest.main()
