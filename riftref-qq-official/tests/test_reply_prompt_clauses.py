import os
import unittest
from unittest.mock import patch

from referee import CORE_RULES_PREFACE, Judge, core_rulebook_text

FAQ_CLAUSE = ('涉及具体卡牌时，先检索适用于该卡、条件与问题一致的官方 FAQ；'
              '有适用 FAQ 时优先依据其结论与机制，再核对现行核心规则和勘误。')
ERRATA_CLAUSE = '问题涉及的所有卡牌都要逐张检查勘误；有修订文本时按勘误后的文本判断。'
AMBIGUITY_CLAUSE = ('名称不完整、是简称或昵称、或有多个候选时，说明歧义并请用户确认；'
                    '不得按名称猜测，也不得自行选取其中一张。')


class _Response:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    async def json(self):
        return self.payload


class _Session:
    def __init__(self, content):
        self.content = content
        self.payloads = []

    def post(self, *args, **kwargs):
        self.payloads.append(kwargs['json'])
        return _Response({'choices': [{'message': {'content': self.content}}]})


class ReplyPromptClauseTests(unittest.IsolatedAsyncioTestCase):
    async def _system(self):
        evidence = [{'kind': 'Rule', 'title': '测试规则',
                     'text': '可以执行。', 'source_url': 'https://riftref.org/rule'}]
        session = _Session('可以执行。[1]')
        judge = Judge([], session, 'http://localhost', '', 'mock',
                      search_tool=lambda **kw: [])
        await judge.reply('测试问题', initial_evidence=evidence)
        return session.payloads[0]['messages'][0]['content']

    async def test_reply_prompt_has_faq_priority_clause(self):
        system = await self._system()
        self.assertIn(FAQ_CLAUSE, system)

    async def test_reply_prompt_checks_every_card_for_errata(self):
        system = await self._system()
        self.assertIn(ERRATA_CLAUSE, system)

    async def test_reply_prompt_refuses_to_guess_ambiguous_card_names(self):
        system = await self._system()
        self.assertIn(AMBIGUITY_CLAUSE, system)

    async def test_new_clauses_do_not_duplicate_existing_prompt_text(self):
        system = await self._system()
        for clause in (FAQ_CLAUSE, ERRATA_CLAUSE, AMBIGUITY_CLAUSE):
            self.assertEqual(system.count(clause), 1)
        self.assertEqual(system.count('存在勘误时以勘误后的卡面为准'), 1)

    async def test_core_rules_still_come_first(self):
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'full'}):
            system = await self._system()
        rules = core_rulebook_text()
        self.assertTrue(system.startswith(CORE_RULES_PREFACE))
        self.assertLess(system.index(rules), system.index(FAQ_CLAUSE))
        self.assertIn('核心规则作为一般规则依据', system)


if __name__ == '__main__':
    unittest.main()
