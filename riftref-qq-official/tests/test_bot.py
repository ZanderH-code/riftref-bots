import asyncio
import unittest
from referee import answer, load_sources
from qqbot import Bot
from tests.isolated_log import setUpModule  # noqa: F401


class RefereeTests(unittest.TestCase):
    def test_search_returns_source_and_no_match_does_not_invent(self):
        data = [{'title': 'Timing', 'text': 'Actions use the chain', 'keywords': ['时机'], 'url': 'https://riftref.org/rules', 'version': 'v1'}]
        result = answer('时机', data)
        self.assertIn('Actions use the chain', result.body)
        self.assertIn('v1', result.references[0]['title'])
        self.assertEqual(result.references[0]['url'], 'https://riftref.org/rules')
        self.assertIn('没有找到', answer('unknown', data))

    def test_chinese_questions_and_rule_number_match_rule_entries(self):
        from referee import search
        data = load_sources('data/sources.json')
        cases = {
            '眩晕单位可以移动吗': ('424.1.', '450.'),
            '据守和征服怎么得分': ('471.1.', '471.2.'),
            '隐藏牌怎么打出': ('811.1.b.',),
            '规则 701.2': ('701.2.',),
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                results = search(query, data, 2)
                for number in expected:
                    self.assertTrue(any(e['text'].startswith(number + ' ') for e in results), (query, number))

    def test_overlapping_glossary_uses_longest_alias(self):
        from unittest.mock import patch
        from referee import expand_glossary
        with patch('referee.GLOSSARY', {'隐藏': ['short'], '隐藏牌': ['long'], '牌': ['card']}):
            self.assertEqual(expand_glossary('隐藏牌怎么打出'), ['long'])

    def test_seven_chinese_questions_return_core_rules(self):
        from referee import search
        data = load_sources('data/sources.json')
        cases = {
            '坦克关键词是什么意思': ('815.1.b',),
            '护盾怎么计算伤害': ('814.1.c', '814.2'),
            '召回和回收的区别': ('457', '417.1'),
            '战斗中伤害怎么分配': ('467.2.c',),
            '传奇能被攻击吗': ('174.3', '467.2.c'),
            '绝念什么时候触发': ('808.1.c', '808.1.d'),
            '装备怎么贴到单位上': ('435.1', '818.1'),
        }
        for query, numbers in cases.items():
            with self.subTest(query=query):
                results = search(query, data, 3)
                for number in numbers:
                    self.assertTrue(any('Core Rules' in e['title'] and e['text'].startswith(number + '. ') for e in results), (query, number))

    def test_glossary_provenance_and_references(self):
        import re
        from referee import GLOSSARY
        from riftsearch import DATA
        self.assertGreaterEqual(len(GLOSSARY), 120)
        numbers = {str(item.get('code')) for item in DATA['core']}
        for alias, item in GLOSSARY.items():
            self.assertIn(item['source'], ('卡面对照', '非官方译名', '口语映射'), alias)
            for number in item['terms']:
                if re.fullmatch(r'\d{3}(?:\.\w+)*', number):
                    self.assertIn(number, numbers, alias)

    def test_default_sources_load(self):
        self.assertTrue(load_sources('data/sources.json'))


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_reply_and_duplicate(self):
        bot = Bot('id', 'secret', [])
        calls = []
        async def send(path, payload):
            calls.append((path, payload))
        bot.send = send
        event = {'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {'id':'msg', 'group_openid':'group', 'content':'不存在'}}
        await bot.dispatch(event)
        await bot.dispatch(event)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], '/v2/groups/group/messages')
        self.assertEqual(calls[0][1]['msg_id'], 'msg')
        self.assertEqual(calls[0][1]['msg_seq'], 1)

    async def test_private_reply(self):
        bot = Bot('id', 'secret', [])
        calls = []
        async def send(path, payload): calls.append(path)
        bot.send = send
        await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {'id':'x', 'author':{'user_openid':'user'}, 'content':'帮助'}})
        self.assertEqual(calls, ['/v2/users/user/messages'])

if __name__ == '__main__':
    unittest.main()
