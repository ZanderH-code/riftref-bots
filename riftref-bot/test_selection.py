import unittest
from unittest.mock import patch

from referee import Referee


class SelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = Referee()

    def test_multiple_results_are_listed_not_images(self):
        language, query, cards = self.bot.card_candidates("英文 伊泽瑞尔")
        self.assertEqual(language, "英文")
        self.assertGreater(len(cards), 1)
        text, images = self.bot.card_responses("英文 伊泽瑞尔")[0]
        self.assertIn("1.", text)
        self.assertIn("回复编号", text)
        self.assertEqual([], images)
        self.assertIn(cards[0]["publicCode"], text)

    def test_selection_returns_exact_printing_in_selected_language(self):
        language, _, cards = self.bot.card_candidates("英文 伊泽瑞尔")
        text, images = self.bot.render_card(cards[1], language)
        self.assertIn(cards[1]["publicCode"], text)
        self.assertIn(cards[1]["id"], text)
        self.assertEqual(self.bot.images_for(cards[1], language), images)
        if not images:
            self.assertIn("卡图暂缺", text)

    def test_rule_and_natural_questions_use_model(self):
        with patch.object(self.bot, "ask", return_value="模型回答") as ask:
            self.assertIn("规则 103.2", self.bot.answer("搜索 103.2"))
            ask.assert_not_called()
            self.assertEqual(self.bot.answer("规则 103.2"), "模型回答")
            self.assertEqual(self.bot.answer("规则书里的103.2是什么"), "模型回答")
            ask.assert_called_with("规则书里的103.2是什么")

    def test_exact_nested_rule_search_returns_original_without_choices(self):
        rule = self.bot.rule_candidates("811.1.d.3.a")[0]
        self.assertEqual(rule["code"], "811.1.d.3.a")
        text, choices = self.bot.rule_choices("811.1.d.3.a")
        self.assertEqual([], choices)
        self.assertIn(rule["text"], text)
        self.assertIn("https://riftref.org/", text)


if __name__ == "__main__":
    unittest.main()
