import asyncio
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment
from nonebot.adapters.onebot.v11.bot import _check_at_me, _check_reply


class MessageTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot.pending.clear()
        self.send = AsyncMock()
        self.patch = patch.object(bot.matcher, "send", self.send)
        self.patch.start()
        self.effects = patch.object(bot.referee, "effect_text", return_value="测试效果")
        self.effects.start()
        self.scope = patch.object(bot.referee, "classify_question", return_value=True)
        self.scope.start()
        # Never call the live judge, write to the bot's own interaction log or download card images.
        for quiet in (patch.dict(os.environ, {"JUDGE_BRIDGE_URL": ""}),
                      patch.object(bot, "interaction_log", SimpleNamespace(emit=lambda record: None)),
                      patch.object(bot, "build_mosaic", AsyncMock(return_value="base64://mosaic"))):
            quiet.start()
            self.addCleanup(quiet.stop)
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.effects.stop)
        self.addCleanup(self.scope.stop)

    async def message(self, text, user=1, group=10, mention=False):
        await bot.handle(SimpleNamespace(
            user_id=user, group_id=group,
            get_plaintext=lambda: text, is_tome=lambda: mention,
        ))

    async def test_out_of_scope_message_does_not_start_ruling_or_card_disambiguation(self):
        with patch.object(bot.referee, "classify_question", return_value=False), \
             patch.object(bot.referee, "answer") as answer, \
             patch.object(bot.referee, "resolve_card_from_context") as resolve:
            await self.message("帮我写一段 Python 代码", mention=True)
        answer.assert_not_called()
        resolve.assert_not_called()
        self.assertIn("规则", str(self.send.call_args.args[0]))

    async def test_scope_check_failure_does_not_start_ruling(self):
        with patch.object(bot.referee, "classify_question", return_value=None), \
             patch.object(bot.referee, "answer") as answer:
            await self.message("阿狸进攻时怎么结算", mention=True)
        answer.assert_not_called()
        self.assertIn("稍后", str(self.send.call_args.args[0]))

    async def test_reply_to_bot_without_explicit_mention_is_ignored(self):
        event = GroupMessageEvent(
            time=1, self_id=99, post_type="message", message_type="group", sub_type="normal",
            message_id=42, user_id=1, group_id=10, font=0, sender={"user_id": 1},
            message=Message([MessageSegment.reply(10), MessageSegment.at("99"),
                             MessageSegment.text("这个很清楚了")]),
            raw_message="reply",
        )
        adapter = SimpleNamespace(get_msg=AsyncMock(return_value={
            "time": 1, "message_type": "group", "message_id": 10, "real_id": 10,
            "sender": {"user_id": 99}, "message": [],
        }))
        await _check_reply(adapter, event)
        _check_at_me(adapter, event)
        self.assertTrue(event.is_tome())
        with patch.object(bot.referee, "answer", return_value="test") as answer, \
             patch.object(bot.referee, "ambiguous_card_candidates", return_value=None):
            await bot.handle(event)
        self.send.assert_not_awaited()
        answer.assert_not_called()

    async def test_reply_with_separate_explicit_mention_still_responds(self):
        event = GroupMessageEvent(
            time=1, self_id=99, post_type="message", message_type="group", sub_type="normal",
            message_id=42, user_id=1, group_id=10, font=0, sender={"user_id": 1},
            message=Message([MessageSegment.reply(10), MessageSegment.at("99"),
                             MessageSegment.text(" "), MessageSegment.at("99"),
                             MessageSegment.text(" 帮助")]),
            raw_message="reply and mention",
        )
        adapter = SimpleNamespace(get_msg=AsyncMock(return_value={
            "time": 1, "message_type": "group", "message_id": 10, "real_id": 10,
            "sender": {"user_id": 99}, "message": [],
        }))
        await _check_reply(adapter, event)
        _check_at_me(adapter, event)
        await bot.handle(event)
        self.send.assert_awaited()

    async def test_reply_to_other_user_merges_quoted_text_into_question(self):
        event = GroupMessageEvent(
            time=1, self_id=99, post_type="message", message_type="group", sub_type="normal",
            message_id=42, user_id=1, group_id=10, font=0, sender={"user_id": 1},
            message=Message([MessageSegment.reply(10), MessageSegment.at("99"),
                             MessageSegment.text(" 解答这个问题")]),
            raw_message="[CQ:reply,id=10][CQ:at,qq=99] 解答这个问题",
        )
        reply_msg = Message([MessageSegment.text("萨勒芬妮打出盖牌 可以用头减费吗")])
        adapter = SimpleNamespace(get_msg=AsyncMock(return_value={
            "time": 1, "message_type": "group", "message_id": 10, "real_id": 10,
            "sender": {"user_id": 200}, "message": reply_msg,
        }))
        await _check_reply(adapter, event)
        _check_at_me(adapter, event)
        with patch.object(bot.referee, "classify_question", return_value=True), \
             patch.object(bot.referee, "ambiguous_card_candidates", return_value=None), \
             patch.object(bot.referee, "answer", return_value="裁定结果") as answer:
            await bot.handle(event)
        answer.assert_called_once()
        called_question = answer.call_args.args[0]
        self.assertIn("萨勒芬妮打出盖牌 可以用头减费吗", called_question)
        self.assertIn("解答这个问题", called_question)

    async def test_choose_with_isolation_invalid_number_and_language(self):
        await self.message("查卡 英文 伊泽瑞尔", mention=True)
        listing = str(self.send.call_args.args[0])
        self.assertIn("1.", listing)
        self.assertIn("选一个编号", listing)
        self.assertIn("base64://mosaic", listing)
        self.send.reset_mock()
        await self.message("1", user=2)
        await self.message("1", group=20)
        self.send.assert_not_called()
        await self.message("0")
        self.assertIn("编号无效", str(self.send.call_args.args[0]))
        _, _, _, cards = bot.pending[(10, 1)]
        number, card = next((i, c) for i, c in enumerate(cards, 1)
                            if bot.referee.images_for(c, "英文"))
        await self.message(str(number))
        result = self.send.call_args.args[0]
        self.assertIn(card["publicCode"], str(result))
        self.assertEqual(
            [segment.data["file"] for segment in result if segment.type == "image"],
            bot.referee.images_for(card, "英文"),
        )
        self.assertEqual(result[-1].type, "text")
        self.assertTrue(result[-1].data["text"].startswith("\n更多信息: "))
        self.assertIn(card["id"], result[-1].data["text"])
        types = [s.type for s in result]
        effect_index = next(i for i, s in enumerate(result)
                            if s.type == "text" and "效果文本" in s.data["text"])
        self.assertLess(types.index("image"), effect_index)
        self.assertLess(effect_index, len(result) - 1)
        self.assertNotIn((10, 1), bot.pending)
        self.send.reset_mock()
        await self.message(str(number))
        self.send.assert_not_called()

    async def test_expired_selection_is_ignored(self):
        with patch("bot.time", SimpleNamespace(monotonic=lambda: 10)):
            await self.message("查卡 伊泽瑞尔", mention=True)
        self.send.reset_mock()
        expired = 11 + bot.card_listing.LISTING_TTL_SECONDS
        with patch("bot.time", SimpleNamespace(monotonic=lambda: expired)):
            await self.message("1")
        self.send.assert_not_called()
        self.assertEqual(bot.pending, {})

    async def test_new_search_replaces_previous_choices(self):
        await self.message("查卡 伊泽瑞尔", mention=True)
        await self.message("查卡 双语 伊泽瑞尔", mention=True)
        self.assertEqual(bot.pending[(10, 1)][2], "双语")
        await self.message("查卡 不存在xyz", mention=True)
        self.assertNotIn((10, 1), bot.pending)

    async def test_natural_question_goes_to_model_and_explicit_search_lists_rules(self):
        question = "双方都是7分，玩家打出反转时间线，谁赢？"
        with patch.object(bot.referee, "answer", return_value="模型回答") as answer:
            await self.message(question, mention=True)
            answer.assert_called_once_with(question)
            self.assertIn("模型回答", str(self.send.call_args.args[0]))
        self.send.reset_mock()
        await self.message("搜索 103.2", mention=True)
        self.assertIn("103.2", str(self.send.call_args.args[0]))
        self.assertIn((10, 1), bot.pending)

    async def test_rule_selection_returns_original_without_model(self):
        await self.message("搜索 打出", mention=True)
        self.assertIn((10, 1), bot.pending)
        selected = bot.pending[(10, 1)][3][0]
        self.send.reset_mock()
        with patch.object(bot.referee, "ask") as ask:
            await self.message("1")
        ask.assert_not_called()
        reply = str(self.send.call_args.args[0])
        self.assertIn(selected["text"], reply)
        self.assertIn("https://riftref.org/", reply)

    async def test_empty_mention_introduces_bot_and_shows_help(self):
        await self.message("   ", mention=False)
        self.send.assert_not_called()
        with patch.object(bot.referee, "ask") as ask:
            await self.message("  ", mention=True)
            reply = str(self.send.call_args.args[0])
            self.assertIn("RiftRef 裁判机器人使用说明", reply)
            self.assertIn("搜索", reply)
            self.assertIn("查卡", reply)
            ask.assert_not_called()

    async def test_homophone_lookup_with_one_candidate_shows_the_card(self):
        await self.message("查卡 灼焰飞隆", mention=True)
        reply = str(self.send.call_args.args[0])
        self.assertIn("没有找到“灼焰飞隆”", reply)
        self.assertIn("【灼焰飞龙", reply)
        self.assertNotIn((10, 1), bot.pending)

    async def test_homophone_question_with_one_candidate_answers_directly(self):
        for question in ("灼焰飞隆打出时能进攻吗？", "《灼焰飞隆》能进攻吗？", "灼焰飞隆打出后，灼焰飞隆能进攻吗？",
                         "微光勇者打出时摧毁场上的炸弹哪个效果先？为什么和牺牲不一样"):
            with self.subTest(question=question), patch.object(bot.referee, "answer", return_value="裁定") as answer:
                self.send.reset_mock()
                await self.message(question, mention=True)
                answer.assert_called_once_with(
                    question.replace("灼焰飞隆", "灼焰飞龙").replace("微光勇者", "微光泳者"))
                notes = [str(call.args[0]) for call in self.send.call_args_list if "理解为" in str(call.args[0])]
                self.assertEqual(len(notes), 1)
                self.assertNotIn((10, 1), bot.pending)

    async def test_single_character_card_asks_for_selection(self):
        for question in ("彗的效果如何结算？", "《彗》如何结算？"):
            with self.subTest(question=question), patch.object(bot.referee, "answer", return_value="裁定") as answer, \
                 patch.object(bot.referee, "resolve_card_from_context", return_value=None):
                await self.message(question, mention=True)
                answer.assert_not_called()
                choices = bot.pending[(10, 1)][3]
                number = next(i for i, card in enumerate(choices, 1) if card["name"] == "彗 焚心绘华")
                await self.message(str(number))
                answer.assert_called_once_with(question.replace("彗", "彗 焚心绘华"))

    async def test_two_single_character_names_are_confirmed_in_turn(self):
        question = "劫和慎谁先结算"
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            self.assertEqual("劫", bot.pending[(10, 1)][2][1])
            first = bot.pending[(10, 1)][3][0]["name"]
            await self.message("1")
            answer.assert_not_called()
            self.assertEqual("慎", bot.pending[(10, 1)][2][1])
            second = bot.pending[(10, 1)][3][0]["name"]
            await self.message("1")
            answer.assert_called_once_with(f"{first}和{second}谁先结算")

    async def test_single_character_selection_does_not_replace_part_of_full_card_name(self):
        question = "劫 禁忌之影和劫谁先结算"
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            selected = bot.pending[(10, 1)][3][0]["name"]
            await self.message("1")
            answer.assert_called_once_with(f"劫 禁忌之影和{selected}谁先结算")

    async def test_question_warns_about_unrecognized_quoted_card_and_confirms_choice(self):
        question = "I play <<Drakehound Protector>> and <<Ki Burst>>. What happens?"
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            prompt = str(self.send.call_args.args[0])
            self.assertIn("Drakehound Protector", prompt)
            self.assertIn("Drakehound Packmaster", prompt)
            answer.assert_not_called()
            _, _, _, candidates = bot.pending[(10, 1)]
            number = next(i for i, card in enumerate(candidates, 1)
                          if card["englishName"] == "Drakehound Packmaster")
            self.send.reset_mock()
            await self.message(str(number))
            self.assertIn("正在", str(self.send.call_args_list[0].args[0]))
            self.assertIn("Drakehound Packmaster", answer.call_args.args[0])
            self.assertIn("裁定", str(self.send.call_args_list[-1].args[0]))

    async def test_ambiguous_card_name_followup_continues_original_question(self):
        question = "我可以使用传奇铁铠冥魂的效果从墓地里拉出凤凰 手雷 吗"
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            self.assertIn("嚼火者手雷", str(self.send.call_args.args[0]))
            answer.assert_not_called()
            self.send.reset_mock()
            await self.message("嚼火者手雷", user=2)
            await self.message("嚼火者手雷", group=20)
            self.send.assert_not_called()
            await self.message("嚼火者手雷", mention=True)
            answer.assert_called_once_with(question.replace("手雷", "嚼火者手雷"))
            self.assertIn("裁定", str(self.send.call_args_list[-1].args[0]))
            self.assertNotIn((10, 1), bot.pending)

    async def quote_prompt(self, text, prompt):
        event = GroupMessageEvent(
            time=1, self_id=99, post_type="message", message_type="group", sub_type="normal",
            message_id=42, user_id=1, group_id=10, font=0, sender={"user_id": 1},
            message=Message([MessageSegment.reply(10), MessageSegment.at("99"),
                             MessageSegment.text(" " + text)]),
            raw_message="reply",
        )
        adapter = SimpleNamespace(get_msg=AsyncMock(return_value={
            "time": 1, "message_type": "group", "message_id": 10, "real_id": 10,
            "sender": {"user_id": 99}, "message": [{"type": "text", "data": {"text": prompt}}],
        }))
        await _check_reply(adapter, event)
        _check_at_me(adapter, event)
        await bot.handle(event)

    async def test_choice_quoting_the_prompt_continues_original_question(self):
        question = "微光勇者打出时摧毁场上的炸弹哪个效果先？"
        swimmer = next(c for c in bot.referee.cards if c["name"] == "微光泳者")
        other = next(c for c in bot.referee.cards if c["name"] == "灼焰飞龙")
        find = bot.referee.homophone_card_candidates

        def two_candidates(text, embedded=False):
            found = find(text, embedded)
            return (found[0], [swimmer, other]) if found else None

        for reply in ("1", "1.", "1.微光泳者", "微光泳者"):
            with self.subTest(reply=reply), \
                 patch.object(bot.referee, "homophone_card_candidates", side_effect=two_candidates), \
                 patch.object(bot.referee, "answer", return_value="裁定") as answer:
                bot.pending.clear()
                await self.message(question, mention=True)
                prompt = str(self.send.call_args.args[0])
                self.assertIn("同音错字", prompt)
                answer.assert_not_called()
                await self.quote_prompt(reply, prompt)
                answer.assert_called_once_with(question.replace("微光勇者", "微光泳者"))
                self.assertNotIn((10, 1), bot.pending)

    async def test_choice_quoting_an_expired_prompt_does_not_ask_again(self):
        prompt = "“微光勇者”可能是同音错字，请确认卡牌：\n1. 微光泳者\n回复编号或完整卡名继续回答（两分钟内有效）。"
        with patch.object(bot.referee, "answer") as answer:
            await self.quote_prompt("1", prompt)
        answer.assert_not_called()
        self.assertIn("已过期", str(self.send.call_args.args[0]))
        self.assertEqual(bot.pending, {})

    async def test_quoting_an_expired_listing_or_rule_choice_does_not_ask_the_judge(self):
        for command in ("查卡 伊泽瑞尔", "搜索 打出"):
            with self.subTest(command=command), patch.object(bot.referee, "answer") as answer:
                await self.message(command, mention=True)
                prompt = "".join(segment.data["text"] for segment in Message(self.send.call_args.args[0])
                                 if segment.type == "text")
                bot.pending.clear()
                await self.quote_prompt("1", prompt)
                answer.assert_not_called()
                self.assertIn("已过期", str(self.send.call_args.args[0]))

    async def test_model_resolves_ambiguous_card_using_context(self):
        question = "从废牌堆打出 手雷，这张单位能造成伤害吗？"
        with patch.object(bot.referee, "resolve_card_from_context", return_value=0) as resolve, \
             patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
        resolve.assert_called_once()
        self.assertIn("嚼火者手雷", answer.call_args.args[0])
        self.assertTrue(any("嚼火者手雷" in str(call.args[0]) for call in self.send.call_args_list))
        self.assertNotIn((10, 1), bot.pending)

    async def test_full_card_name_does_not_repeatedly_trigger_disambiguation(self):
        question = "将单位变为“德莱文-艺高胆大”的复制，德莱文-艺高胆大能得分吗？"
        candidates = [c for c in bot.referee.cards if c["name"] == "德莱文 艺高胆大"]
        self.assertTrue(candidates)
        with patch.object(bot.referee, "resolve_card_from_context", side_effect=lambda q, n, cs:
                          next((i for i, c in enumerate(cs) if c["name"] == candidates[0]["name"]), None)) as resolve, \
             patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await asyncio.wait_for(self.message(question, mention=True), timeout=3)
        self.assertLessEqual(resolve.call_count, 2)
        self.assertLessEqual(sum("根据上下文" in str(call.args[0]) for call in self.send.call_args_list), 2)
        answer.assert_called_once()

    async def test_repeated_ambiguity_stops_and_asks_for_confirmation(self):
        candidates = [c for c in bot.referee.cards if "德莱文" in c["name"]][:3]
        with patch.object(bot.referee, "ambiguous_card_candidates", return_value=("德莱文", candidates)), \
             patch.object(bot.referee, "resolve_card_from_context", return_value=0) as resolve, \
             patch.object(bot.referee, "answer") as answer:
            await asyncio.wait_for(self.message("德莱文 如何得分？", mention=True), timeout=3)
        resolve.assert_called_once()
        answer.assert_not_called()
        self.assertIn("请确认", str(self.send.call_args.args[0]))

    async def test_bot_ignores_its_own_messages_even_with_pending_choice(self):
        await self.message("查卡 伊泽瑞尔", mention=True)
        self.send.reset_mock()
        event = SimpleNamespace(user_id=1, self_id="1", group_id=10,
                                get_plaintext=lambda: "1", is_tome=lambda: True)
        await bot.handle(event)
        self.send.assert_not_called()
        self.assertIn((10, 1), bot.pending)

    async def test_bot_ignores_its_own_mentioned_question(self):
        event = SimpleNamespace(user_id=1, self_id="1", group_id=10,
                                get_plaintext=lambda: "规则 打出", is_tome=lambda: True)
        with patch.object(bot.referee, "answer") as answer:
            await bot.handle(event)
        answer.assert_not_called()
        self.send.assert_not_called()

    async def test_question_timeout_does_not_send_late_answer(self):
        release = threading.Event()
        def slow_answer(question):
            release.wait(2)
            return "迟到的回答"

        with patch.object(bot, "model_gate", asyncio.Semaphore(1)), \
             patch.object(bot, "MODEL_TOTAL_TIMEOUT", 0.1), \
             patch.object(bot.referee, "answer", side_effect=slow_answer):
            await self.message("规则 打出", mention=True)
            self.assertIn("已超时", str(self.send.call_args.args[0]))
            count = self.send.call_count
            release.set()
            await asyncio.sleep(0.05)
            self.assertEqual(count, self.send.call_count)

    async def test_group_answer_mentions_only_the_questioner_once(self):
        with patch.object(bot.referee, "answer", return_value="甲" * 1200):
            await self.message("规则 打出", user=42, group=10, mention=True)
        messages = [call.args[0] for call in self.send.call_args_list]
        answer = next(message for message in messages if not isinstance(message, str))
        mentions = [segment.data["qq"] for segment in answer if segment.type == "at"]
        self.assertEqual(["42"], mentions)
        self.assertEqual(1, sum(sum(segment.type == "at" for segment in message)
                                for message in messages if not isinstance(message, str)))

    async def test_full_card_name_with_punctuation_does_not_trigger_ambiguity(self):
        question = "我使用可疑的眼镜，将一名本回合内战斗胜利过的己方单位变为“德莱文-艺高胆大”的复制，再使用“奥义！幽步”将对方基地单位移动到战场进行战斗，战斗胜利时能否触发“德莱文-艺高胆大”复制体的效果让分数+1"
        with patch.object(bot.referee, "resolve_card_from_context", return_value=0) as resolve, \
             patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await asyncio.wait_for(self.message(question, mention=True), timeout=3)
        resolve.assert_not_called()
        answer.assert_called_once_with(question)
        self.assertNotIn((10, 1), bot.pending)

    async def test_confirmed_card_with_punctuation_continues_to_answer(self):
        question = "使用 奥义 能否移动单位？"
        with patch.object(bot.referee, "resolve_card_from_context", return_value=None), \
             patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            cards = bot.pending[(10, 1)][3]
            number = next(i for i, card in enumerate(cards, 1) if card["name"] == "奥义！幽步")
            await asyncio.wait_for(self.message(str(number)), timeout=3)
        answer.assert_called_once_with(question.replace("奥义", "奥义！幽步"))
        self.assertNotIn((10, 1), bot.pending)

    async def test_model_uncertainty_still_asks_user(self):
        with patch.object(bot.referee, "resolve_card_from_context", return_value=None), \
             patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message("手牌中的 手雷 能打出吗？", mention=True)
        answer.assert_not_called()
        self.assertIn("确认", str(self.send.call_args.args[0]))
        self.assertIn((10, 1), bot.pending)

    async def test_ambiguous_card_followup_expires(self):
        with patch("bot.time", SimpleNamespace(monotonic=lambda: 10)):
            await self.message("铁铠冥魂可以拉出 手雷 吗", mention=True)
        self.send.reset_mock()
        with patch("bot.time", SimpleNamespace(monotonic=lambda: 131)):
            await self.message("嚼火者手雷")
        self.send.assert_not_called()
        self.assertEqual(bot.pending, {})

    async def test_ambiguous_card_followup_accepts_number(self):
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message("我可以使用传奇铁铠冥魂的效果从墓地里拉出凤凰 手雷 吗", mention=True)
            self.send.reset_mock()
            await self.message("1")
            self.assertEqual(answer.call_args.args[0],
                             "我可以使用传奇铁铠冥魂的效果从墓地里拉出凤凰 嚼火者手雷 吗")

    async def test_unquoted_english_card_name_is_checked_and_corrected(self):
        question = ("I play Drakehound Protector. My enemy reveals a Ki Burst at the top "
                    "of their deck. Am I forced to play Ki Burst?")
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
        prompt = str(self.send.call_args.args[0])
        self.assertIn("Drakehound Protector", prompt)
        self.assertIn("Drakehound Packmaster", prompt)
        answer.assert_not_called()

    async def test_correct_unquoted_english_card_does_not_require_confirmation(self):
        question = "I play Drakehound Packmaster and reveal Ki Burst. What happens?"
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
            answer.assert_called_once_with(question)
        self.assertIn("裁定", str(self.send.call_args_list[-1].args[0]))

    async def test_english_card_without_comma_is_recognized_and_retrieved(self):
        question = ("I have a <<K'Sante Dauntless>> at <<Fortified Position>>. "
                    "I play <<Ntofo Strikes>>. What happens?")
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message(question, mention=True)
        resolved = answer.call_args.args[0]
        self.assertIn("<<K'Sante, Dauntless>>", resolved)
        names = {card["englishName"] for card in bot.referee.extract_entities(resolved)["cards"]}
        self.assertTrue({"K'Sante, Dauntless", "Fortified Position", "Ntofo Strikes"} <= names)
        self.assertNotIn((10, 1), bot.pending)
        self.assertIn("裁定", str(self.send.call_args_list[-1].args[0]))

    async def test_unknown_english_card_still_requires_confirmation(self):
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message("I play <<K'Sante Imaginary>>. What happens?", mention=True)
        answer.assert_not_called()
        self.assertIn("K'Sante Imaginary", str(self.send.call_args.args[0]))

    async def test_question_shows_wait_message_but_help_does_not(self):
        with patch.object(bot.referee, "answer", return_value="裁定"):
            await self.message("单位如何打出？", mention=True)
        self.assertIn("正在", str(self.send.call_args_list[0].args[0]))
        self.assertIn("裁定", str(self.send.call_args_list[-1].args[0]))
        self.send.reset_mock()
        await self.message("帮助", mention=True)
        self.assertEqual(1, self.send.call_count)

    async def test_quoted_card_with_omitted_punctuation_is_recognized(self):
        with patch.object(bot.referee, "answer", return_value="裁定") as answer:
            await self.message("《护驾》怎么结算？", mention=True)
            answer.assert_called_once()
            self.assertIn("正在", str(self.send.call_args_list[0].args[0]))




class CardImageOrientationTest(unittest.IsolatedAsyncioTestCase):
    def test_landscape_chinese_image_is_marked_for_rotation(self):
        card = next(c for c in bot.referee.cards
                    if c.get('orientation') == 'landscape' and c.get('sourceLanguage') == 'zh-CN' and c.get('imageUrl'))
        self.assertTrue(bot.referee.images_for(card, '中文')[0].endswith('#rotate'))

    async def test_portrait_file_is_rotated_upright(self):
        from PIL import Image
        import io
        buffer = io.BytesIO()
        Image.new('RGB', (10, 20)).save(buffer, 'PNG')

        class Response(io.BytesIO):
            __enter__ = lambda self: self
            __exit__ = lambda self, *a: None

        with patch('urllib.request.urlopen', return_value=Response(buffer.getvalue())):
            data = await bot.asyncio.to_thread(bot.upright_image, 'https://x/y.png')
        self.assertEqual(Image.open(io.BytesIO(data)).size, (20, 10))

if __name__ == "__main__":
    unittest.main()
