import io
import json
import unittest
from unittest.mock import patch

from referee import Referee


class EffectsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = Referee()
        cls.card = next(c for c in cls.bot.cards if c["id"] == "ogn-002-298")

    def detail(self, url, **kwargs):
        return io.BytesIO(json.dumps({
            "card": {"id": self.card["id"], "abilityText": "旧卡库文本"},
            "related": {
                "currentOfficialText": "经勘误修订的效果",
                "currentOfficialTextSourceId": "new",
                "errata": [
                    {"sourceId": "old", "sourceTitle": "旧来源"},
                    {"sourceId": "new", "sourceTitle": "最新勘误", "effectiveAt": "2026-04-03"},
                ],
            },
        }).encode())

    def test_current_effect_replaces_printed_text_and_names_source(self):
        with patch("urllib.request.urlopen", side_effect=self.detail):
            text, _ = self.bot.render_card(self.card, "中文")
        self.assertIn("效果文本", text)
        self.assertIn("经勘误修订的效果", text)
        self.assertIn("最新勘误", text)
        self.assertNotIn("旧卡库文本", text)
        self.assertNotIn("旧来源", text)
        self.assertTrue(text.splitlines()[-1].startswith("更多信息: "))

    def test_unavailable_current_text_is_explicit(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            text, _ = self.bot.render_card(self.card, "中文")
        self.assertIn("卡库文本", text)
        self.assertIn("此卡关联勘误，无法确认完整修订文本", text)

    def test_empty_erratum_does_not_claim_current_effect(self):
        with patch("urllib.request.urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(json.dumps({
            "card": {"id": self.card["id"], "abilityText": "旧卡库文本"},
            "related": {"errata": [{"sourceId": "new"}]},
        }).encode())):
            text, _ = self.bot.render_card(self.card, "中文")
        self.assertIn("无法确认完整修订文本", text)


if __name__ == "__main__":
    unittest.main()
