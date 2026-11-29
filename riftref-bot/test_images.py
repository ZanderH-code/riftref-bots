import unittest

from referee import Referee


class CardImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = Referee()

    def test_default_chinese_image_with_link(self):
        result = self.bot.card_responses("灼焰飞龙")
        self.assertIn("https://riftref.org/zh/cards/?card=ogn-001-298", result[0][0])
        self.assertEqual(len(result[0][1]), 1)
        self.assertIn("playloltcg.com", result[0][1][0])

    def test_english_and_bilingual(self):
        english = self.bot.card_responses("英文 灼焰飞龙")
        both = self.bot.card_responses("双语 灼焰飞龙")
        self.assertIn("rgpub.io", english[0][1][0])
        self.assertEqual(len(both[0][1]), 2)

    def test_no_result(self):
        self.assertIn("依据不足", self.bot.card_responses("中文 没有这种卡xyz")[0][0])
        self.assertEqual([], self.bot.card_responses("中文 没有这种卡xyz")[0][1])

    def test_missing_image_is_not_mislabeled(self):
        card = {"id": "test", "name": "示例", "englishName": "example",
                "sourceLanguage": "en", "imageUrl": "https://example.com/en.png"}
        self.assertEqual([], self.bot.images_for(card, "中文"))


if __name__ == "__main__":
    unittest.main()
