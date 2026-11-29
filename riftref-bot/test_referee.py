import unittest
from unittest.mock import patch

from referee import Referee, clean, split_reply


class RefereeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = Referee()

    def test_card_symbol_tokens_become_readable_chinese_and_english(self):
        self.assertEqual(
            "让其本回合内战力+1。",
            clean("让其本回合内{{S}}+1。", "zh"),
        )
        self.assertEqual(
            "Pay 1 Energy and any rune; exhaust: get 2 Might.",
            clean("Pay :rb_energy_1: and :rb_rune_rainbow:; :rb_exhaust:: get 2 :rb_might:.", "en"),
        )

    def test_chinese_rune_cost_and_keyword_icon_tokens_become_readable(self):
        self.assertEqual(
            "支付1点法力和任意符文，横置：获得紫色符文。",
            clean("支付{{1}}和{{A}}，{{T}}：{{获得}}{{C}}。", "zh"),
        )
        self.assertEqual(
            "获得强攻 2；强化（支付1点法力和两枚任意符文）。",
            clean("获得{{强攻2}}；{{强化1AA}}。", "zh"),
        )
        self.assertEqual(
            "Give it +1 Might; Assault 2; exhaust:",
            clean("Give it +1 :rb_might:; [Assault 2]; [T]:", "en"),
        )

    def test_card_search_and_source(self):
        result = self.bot.answer("查卡 灼焰飞龙")
        self.assertIn("灼焰飞龙", result)
        self.assertIn("https://riftref.org/zh/cards/?card=ogn-001-298", result)

    def test_english_card_alias(self):
        self.assertIn("灼焰飞龙", self.bot.answer("查卡 Blazing Scorcher"))

    def test_legend_shorthand_and_champion_tags_find_legend(self):
        for query in ("阿狸头", "阿狸的传奇头", "传奇头阿狸", "Ahri头", "阿狸", "Ahri"):
            with self.subTest(query=query):
                cards = self.bot.card_candidates(query)[2]
                self.assertTrue(any(card["name"] == "九尾妖狐" for card in cards))
        cards = self.bot.card_candidates("头")[2]
        self.assertTrue(cards)
        self.assertTrue(all("传奇" in card["cardTypes"] for card in cards))

    def test_legend_shorthand_in_question_excludes_unrelated_words(self):
        for question in ("阿狸头疼怎么办", "阿狸进攻时触发什么"):
            with self.subTest(question=question):
                self.assertNotIn("九尾妖狐", [card["name"] for card in self.bot.extract_entities(question)["cards"]])
        for question in ("传奇头阿狸效果", "Ahri头效果"):
            with self.subTest(question=question):
                self.assertIn("九尾妖狐", [card["name"] for card in self.bot.extract_entities(question)["cards"]])

    def test_card_type_in_lookup_and_local_evidence(self):
        self.assertIn("卡牌类型：单位", self.bot.answer("查卡 嚼火者手雷"))
        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": ""}):
            evidence = self.bot.retrieve_multi_source_evidence("嚼火者手雷是什么类型？")
        card = next(item for item in evidence if item["kind"] == "Card")
        self.assertIn("卡牌类型：单位", card["text"])

    def test_ambiguous_standalone_short_name_requires_confirmation(self):
        question = "我可以使用传奇铁铠冥魂的效果从墓地里拉出凤凰 手雷 吗"
        with patch.object(self.bot, "ask") as ask:
            answer = self.bot.answer(question)
        ask.assert_not_called()
        self.assertIn("嚼火者手雷", answer)
        self.assertIn("曼舞手雷", answer)
        self.assertIn("确认", answer)

    def test_faq_and_rule_show_sources(self):
        answer = self.bot.answer("FAQ 效果")
        self.assertIn("https://riftref.org/", answer)
        self.assertNotIn("8ca508b27dc2aca7", answer)
        with patch.object(self.bot, "ask", return_value="模型回答") as ask:
            self.assertIn("规则 103.2", self.bot.answer("搜索 103.2"))
            ask.assert_not_called()

    def test_homophones_are_suggestions_and_exact_names_take_precedence(self):
        token, cards = self.bot.homophone_card_candidates("灼焰飞隆")
        self.assertEqual(token, "灼焰飞隆")
        self.assertIn("灼焰飞龙", [c["name"] for c in cards])
        self.assertIsNone(self.bot.homophone_card_candidates("灼焰飞龙"))
        self.assertIsNone(self.bot.homophone_card_candidates("灼焰飞虎"))
        self.assertIsNone(self.bot.homophone_card_candidates("灼焰飞龙打出时", embedded=True))

    def test_single_character_card_requires_context(self):
        for text in ("彗的效果如何结算", "《彗》能进攻吗"):
            token, cards = self.bot.ambiguous_card_candidates(text)
            self.assertEqual(token, "彗")
            self.assertIn("彗 焚心绘华", [c["name"] for c in cards])
            self.assertIn("彗星坠击", [c["name"] for c in cards])
        for text in ("交易能否完成？", "这很容易", "彗星坠击的效果"):
            result = self.bot.ambiguous_card_candidates(text)
            self.assertFalse(result and result[0] in ("易", "彗"))

    def test_single_character_conjunctions_and_actions(self):
        for connector in ("和", "与", "跟", "、", "及"):
            for question in (f"劫{connector}慎谁先结算", f"劫 禁忌之影{connector}慎谁先结算",
                             f"劫 禁忌之影{connector}慎"):
                with self.subTest(question=question):
                    result = self.bot.ambiguous_card_candidates(question)
                    self.assertIsNotNone(result)
                    self.assertEqual("慎" if "禁忌之影" in question else "劫", result[0])
        for suffix in ("谁先结算", "先结算", "后结算", "被消灭", "对单位造成伤害",
                       "攻击", "进攻", "防守", "移动"):
            with self.subTest(suffix=suffix):
                self.assertEqual("劫", self.bot.ambiguous_card_candidates("劫" + suffix)[0])

    def test_single_character_excludes_common_words_and_full_names(self):
        for text in ("交易能否完成", "这很容易", "慎重考虑", "化为灰烬", "易位法师",
                     "劫掠船巷", "慎的弟子", "彗星坠击", "慎的弟子和慎的弟子"):
            with self.subTest(text=text):
                self.assertIsNone(self.bot.ambiguous_card_candidates(text))

    def test_single_character_candidates_prioritize_champions(self):
        for base, other in (("劫", "劫掠船巷"), ("烬", "化为灰烬"), ("彗", "彗星坠击")):
            with self.subTest(base=base):
                _, cards = self.bot.ambiguous_card_candidates(f"《{base}》")
                preferred = [c for c in cards if c.get("localizedBaseName") == base
                             and "英雄单位" in c.get("cardTypes", [])]
                self.assertTrue(preferred)
                self.assertEqual(cards[:len(preferred)], preferred)
                self.assertIn(other, [c["name"] for c in cards[len(preferred):]])

    def test_unknown_or_blank_does_not_guess(self):
        self.assertIn("依据不足", self.bot.answer("FAQ 不存在的关键词xyz123"))
        self.assertIn("关键词", self.bot.answer("FAQ"))

    def test_errata_warning_for_card(self):
        self.assertIn("勘误", self.bot.answer("查卡 粗鲁的海盗"))

    def test_split_preserves_text(self):
        original = "甲" * 1200
        parts = split_reply(original, 300)
        self.assertEqual("".join(parts), original)
        self.assertTrue(all(len(part) <= 300 for part in parts))


if __name__ == "__main__":
    unittest.main()
