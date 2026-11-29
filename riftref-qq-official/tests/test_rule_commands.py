import re
import unittest
from unittest.mock import AsyncMock, patch

import qqbot
from riftsearch import search


def payload_text(payload):
    return payload.get('content', payload.get('markdown', {}).get('content', ''))


class RuleCommandTests(unittest.IsolatedAsyncioTestCase):
    async def dispatch_search(self, query):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        with patch.object(bot.interactions, 'append'):
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'rule-command', 'author': {'user_openid': 'u'},
                'content': '搜索 ' + query,
            }})
        return bot

    async def test_number_returns_exact_rule_and_direct_children_with_ordered_sources(self):
        bot = await self.dispatch_search('424.1')
        payloads = [call.args[1] for call in bot.send.await_args_list]
        self.assertEqual(len(payloads), 2)
        self.assertEqual([item['msg_seq'] for item in payloads], [1, 2])
        text = '\n'.join(payload_text(payload) for payload in payloads)
        self.assertLessEqual(max(len(payload_text(item).encode('utf-8')) for item in payloads), 1800)
        self.assertNotIn(('u',), bot.pending)
        records = {item['code']: item for item in search('rule', rule_number='424.1', limit=100)}
        codes = ('424.1', '424.1.a', '424.1.b', '424.1.c')
        for index, code in enumerate(codes, 1):
            with self.subTest(code=code):
                item = records[code]
                self.assertIn(f"[{index}] {item['title']}\n{item['text']}", text)
                self.assertRegex(text, re.escape(f"[{index}] {item['title']}") + r"[^\n]* \[来源\]\(" + re.escape(item['source_url']) + r"\)")
        self.assertEqual(sorted(codes, key=lambda code: text.index(records[code]['title'] + '\n')), list(codes))
        self.assertNotIn('规则 424.1.a.1\n', text)

    async def test_stun_keyword_prioritizes_relevant_rules(self):
        bot = await self.dispatch_search('眩晕')
        bot.send.assert_awaited_once()
        payload = bot.send.await_args.args[1]
        buttons = [button for row in payload['keyboard']['content']['rows'] for button in row['buttons']]
        candidates = bot.pending[('u',)]['results']
        codes = [item.get('code') for item in candidates]
        self.assertEqual(codes[0], '424.1')
        for code in ('424', '424.1', '424.1.a', '424.1.b'):
            with self.subTest(code=code):
                self.assertIn(code, codes)
                index = codes.index(code)
                self.assertEqual(buttons[index]['action']['data'], str(index + 1))
                if '355.5.a' in codes:
                    self.assertLess(codes.index(code), codes.index('355.5.a'))
        self.assertLessEqual(len(payload['markdown']['content'].encode('utf-8')), 1800)
