import unittest

from referee import Referee


class HelpTest(unittest.TestCase):
    def test_help_aliases_show_all_commands_and_languages(self):
        bot = Referee()
        for command in ("怎么用", "帮助"):
            reply = bot.answer(command)
            for expected in ("查卡", "搜索", "FAQ", "勘误", "问", "中文", "英文", "双语", "直接"):
                self.assertIn(expected, reply)


if __name__ == "__main__":
    unittest.main()
