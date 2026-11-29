import unittest
from unittest.mock import patch

from referee import Referee


class CombinedRetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = Referee()

    def test_extract_entities_identifies_rule_card_and_action(self):
        entities = self.bot.extract_entities("对手在场上有搜魔人典狱长，我按103.2打出卡牌会怎样？")
        self.assertIn("103.2", entities["rule_numbers"])
        card_names = [c["name"] for c in entities["cards"]]
        self.assertIn("搜魔人典狱长", card_names)
        self.assertIn("打出", entities["actions"])

    def test_card_name_can_omit_terminal_punctuation(self):
        cards = self.bot.extract_entities("待命一张护驾，然后使用电能震荡")["cards"]
        self.assertIn("护驾！", [card["name"] for card in cards])

    def test_card_name_with_hyphen_matches_name_with_space(self):
        entities = self.bot.extract_entities("德莱文-艺高胆大的复制体")
        self.assertIn("德莱文 艺高胆大", [card["name"] for card in entities["cards"]])

    def test_nickname_with_multiple_champion_cards_requires_clarification(self):
        card = next(card for card in self.bot.cards if card.get("localizedBaseName") == "格雷福斯")
        other = {**card, "id": "test-other", "name": "格雷福斯 另一张"}
        with patch.object(self.bot, "cards", [*self.bot.cards, other]):
            result = self.bot.ambiguous_card_candidates("男枪进攻阿狸的战场")
            self.assertEqual("男枪", result[0])
            self.assertEqual({"格雷福斯 强行突破", "格雷福斯 另一张"}, {c["name"] for c in result[1]})

    def test_multiple_legends_with_the_same_champion_tag_need_confirmation(self):
        card = next(card for card in self.bot.cards if card["id"] == "ogn-255-298")
        other = {**card, "id": "test-legend", "name": "另一张阿狸传奇"}
        with patch.object(self.bot, "cards", [*self.bot.cards, other]):
            match = self.bot.ambiguous_card_candidates("阿狸头效果是什么")
            self.assertEqual("阿狸头", match[0])
            self.assertEqual({"九尾妖狐", "另一张阿狸传奇"}, {c["name"] for c in match[1]})
            self.assertFalse(any(card["name"] in {"九尾妖狐", "另一张阿狸传奇"}
                                 for card in self.bot.extract_entities("阿狸头效果是什么")["cards"]))

    def test_multi_source_evidence_balances_rule_faq_errata_card(self):
        # Question mentioning a card with errata (粗鲁的海盗) and a rule (103.2)
        evidence = self.bot.retrieve_multi_source_evidence("如果粗鲁的海盗根据103.2打出，勘误和规则怎么处理？")
        kinds = {item.get("kind") for item in evidence}
        # Errata and Card should be present
        self.assertIn("Errata", kinds)
        self.assertIn("Card", kinds)
        self.assertIn("Rule", kinds)
        # Ensure no single kind occupies all slots (max 6 total items)
        self.assertLessEqual(len(evidence), 6)
        rule_count = sum(1 for x in evidence if x.get("kind") == "Rule")
        self.assertLess(rule_count, len(evidence))

    def test_specific_card_errata_and_faq_ranked_high(self):
        # When a card is specifically identified, its Errata and direct FAQ rank above generic rules
        evidence = self.bot.retrieve_multi_source_evidence("粗鲁的海盗怎么结算？")
        kinds = [item.get("kind") for item in evidence]
        # Errata or Card should be near the top
        self.assertIn(kinds[0], ("Errata", "Card", "FAQ"))

    def test_play_scenario_uses_current_core_rules_only(self):
        question = "以A玩家回合，手牌仅有一张苍穹腾蛟，场上无其他物件。简述A玩家打出苍穹腾蛟后的结算流程。"
        evidence = self.bot.retrieve_multi_source_evidence(question)
        rules = [item for item in evidence if item.get("kind") == "Rule"]
        self.assertTrue(rules)
        self.assertTrue(all("核心规则" in item.get("parentTitle", "") for item in rules))
        self.assertFalse(any("赛事规则" in item.get("parentTitle", "") for item in evidence))
        self.assertIn("Card", [item.get("kind") for item in evidence])
        self.assertTrue(any(item.get("code") in {"328", "329", "329.1", "329.2", "337", "337.1", "337.2", "349"}
                            for item in rules))

    def test_search_api_results_are_used_as_model_evidence(self):
        response = type("Response", (), {
            "__enter__": lambda self: self,
            "__exit__": lambda self, *args: None,
            "read": lambda self, *args: b'{"results":[{"kind":"Rule","code":"328","title":"Rule 328","parentTitle":"Core Rules","text":"chain","source_url":"https://riftref.org/rule/328"}]}',
        })()
        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}):
            with patch("urllib.request.urlopen", return_value=response) as urlopen:
                results = self.bot.retrieve_multi_source_evidence("打出和结算")
        self.assertEqual("328", results[0]["code"])
        self.assertIn("/v1/search?", urlopen.call_args.args[0].full_url)

    def test_hidden_card_source_removal_includes_target_legality_rule(self):
        questions = [
            "翻出待命牌祸心陌客回手对手单位，对手反应罡风他，还能回手吗？",
            "翻出待命的黄凯南眩晕对手单位，对手反应罡风凯南，还会眩晕吗？",
        ]

        def search(**kwargs):
            if kwargs.get("rule_number") == "811.1.d.3.a":
                return [{"kind": "Rule", "code": "811.1.d.3.a", "title": "规则 811.1.d.3.a",
                         "text": "来源信息与合法目标", "href": "/rule/811"}]
            return []

        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch.object(self.bot, "search_knowledge", side_effect=search):
            for question in questions:
                with self.subTest(question=question):
                    evidence = self.bot.retrieve_multi_source_evidence(question, total_limit=18)
                    self.assertTrue(any(item.get("code") == "811.1.d.3.a" for item in evidence))

    def test_movement_on_card_triggers_state_rules_without_movement_word_in_question(self):
        calls = []
        def search(**kwargs):
            calls.append(kwargs)
            if kwargs.get("kind") == "card":
                return [{"kind": "Card", "title": "移动单位", "text": "移动一名单位",
                         "href": "/card/movement"}]
            return []
        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch.object(self.bot, "extract_entities", return_value={
                 "cards": [{"name": "移动单位", "publicCode": "TEST"}],
                 "actions": [], "rule_numbers": []}), \
             patch.object(self.bot, "search_knowledge", side_effect=search):
            self.bot.retrieve_multi_source_evidence("战场待命牌还能打出吗？", total_limit=60)
        numbers = {call.get("rule_number") for call in calls}
        self.assertTrue({"331.1", "323.5", "323.6.a", "448.3.c", "811.1.d.3"} <= numbers)

    def test_card_text_can_trigger_resource_and_embedded_rules(self):
        calls = []
        def search(**kwargs):
            calls.append(kwargs)
            if kwargs.get("kind") == "card":
                return [{"kind": "Card", "title": "示例", "text": "让符文变为活跃。随后执行以下效果：",
                         "href": "/card/example"}]
            return []
        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch.object(self.bot, "extract_entities", return_value={
                 "cards": [{"name": "示例", "publicCode": "TEST"}], "actions": [], "rule_numbers": []}), \
             patch.object(self.bot, "search_knowledge", side_effect=search):
            self.bot.retrieve_multi_source_evidence("示例的效果可以响应吗？", total_limit=60)
        self.assertTrue({"164.2.a", "430.2", "430.3", "388.1.b"}
                        <= {call.get("rule_number") for call in calls})

    def test_separate_actions_and_referenced_rule_are_searched(self):
        calls = []

        def search(**kwargs):
            calls.append(kwargs)
            if kwargs.get("query") == "移动":
                return [{"kind": "Rule", "code": "300.1", "title": "规则 300.1",
                         "text": "依照规则 301.2 处理。", "href": "/rule/300"}]
            if kwargs.get("rule_number") == "301.2":
                return [{"kind": "Rule", "code": "301.2", "title": "规则 301.2",
                         "text": "被引用的规则", "href": "/rule/301"}]
            return []

        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch.object(self.bot, "search_knowledge", side_effect=search):
            evidence = self.bot.retrieve_multi_source_evidence("移动后结算效果", total_limit=18)
        self.assertTrue(any(call.get("query") == "移动" for call in calls))
        self.assertTrue(any(call.get("query") == "结算" for call in calls))
        self.assertTrue(any(item.get("code") == "301.2" for item in evidence))

    def test_follows_many_references_and_nested_references_without_cycles(self):
        calls = []
        def rule(code, text):
            return {"kind": "Rule", "code": code, "title": "规则 " + code,
                    "text": text, "href": "/rule/" + code}
        def search(**kwargs):
            number = kwargs.get("rule_number")
            if kwargs.get("query") == "移动":
                return [rule("300.1", " ".join(f"规则 301.{i}" for i in range(1, 9)))]
            if number:
                calls.append(number)
                if number == "301.8":
                    return [rule(number, "规则 302.1")]
                if number == "302.1":
                    return [rule(number, "规则 300.1")]
                return [rule(number, "内容")]
            return []

        with patch.dict("os.environ", {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch.object(self.bot, "search_knowledge", side_effect=search):
            evidence = self.bot.retrieve_multi_source_evidence("移动", total_limit=60)
        self.assertTrue({"301.8", "302.1"} <= {item.get("code") for item in evidence})
        self.assertEqual(len(calls), len(set(calls)))


if __name__ == "__main__":
    unittest.main()
