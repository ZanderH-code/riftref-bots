import asyncio
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import judge_server
from referee import CitationAnswer

REFERENCES = ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/zh/rules/1'},)


class FakeJudge:
    calls = []
    ruling = True
    delay = 0

    def __init__(self, *args, **kwargs):
        pass

    async def reply(self, question, initial_evidence=None, context_prefix=''):
        FakeJudge.calls.append((question, context_prefix, initial_evidence))
        await asyncio.sleep(FakeJudge.delay)
        return CitationAnswer('先结算甲[1]。', REFERENCES, ruling=FakeJudge.ruling)


class JudgeServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeJudge.calls, FakeJudge.ruling, FakeJudge.delay = [], True, 0
        for patcher in (patch.object(judge_server, 'Judge', FakeJudge),
                        patch.object(judge_server, 'maybe_reload_data', return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(TestServer(await judge_server.create_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def ask(self, question, **fields):
        response = await self.client.post('/v1/judge', json={'question': question, **fields})
        self.assertEqual(response.status, 200)
        return await response.json()

    async def test_structured_answer_and_context_reach_both_sides(self):
        context = [{'question': '灼焰飞龙能进攻吗', 'answer': '能。'}]
        first = await self.ask('那它能防守吗', context=context)
        self.assertEqual((first['type'], first['body'], first['ruling']), ('CitationAnswer', '先结算甲[1]。', True))
        self.assertEqual(first['references'], list(REFERENCES))
        self.assertTrue(first['text'].startswith('【结论】先结算甲[1]。'))
        self.assertIn('玩家问：灼焰飞龙能进攻吗', FakeJudge.calls[0][1])
        self.assertTrue((await self.ask('那它能防守吗', context=context))['cached'])
        # The same words after another question are a different question.
        self.assertNotIn('cached', await self.ask('那它能防守吗'))
        self.assertEqual(len(FakeJudge.calls), 2)
        self.assertNotIn('玩家问', FakeJudge.calls[1][1])

    async def test_failure_notices_are_not_cached(self):
        FakeJudge.ruling = False
        self.assertFalse((await self.ask('灼焰飞龙能进攻吗'))['ruling'])
        FakeJudge.ruling = True
        self.assertNotIn('cached', await self.ask('灼焰飞龙能进攻吗'))
        self.assertEqual(len(FakeJudge.calls), 2)

    async def test_context_adds_evidence_without_displacing_any(self):
        await self.ask('眩晕能移动吗')
        await self.ask('眩晕能移动吗', context=[{'question': '灼焰飞龙和亚索谁先结算', 'answer': ''}])
        plain, with_context = ([item['title'] for item in call[2]] for call in FakeJudge.calls)
        self.assertEqual(with_context[:len(plain)], plain)
        self.assertLessEqual(len(with_context) - len(plain), judge_server.CONTEXT_EVIDENCE_LIMIT)
        self.assertTrue(any('灼焰飞龙' in title for title in with_context[len(plain):]))

    async def test_client_deadline_covers_waiting_and_ruling(self):
        FakeJudge.delay = 5
        response = await self.client.post('/v1/judge', json={'question': '灼焰飞龙能进攻吗', 'timeout': 1})
        self.assertEqual(response.status, 504)

    async def test_identical_requests_share_one_ruling_unless_the_first_expires_early(self):
        FakeJudge.delay = 1.5
        first, second = await asyncio.gather(self.ask('灼焰飞龙能进攻吗'), self.ask('灼焰飞龙能进攻吗'))
        self.assertTrue(first.get('deduped') or second.get('deduped'))
        self.assertEqual(len(FakeJudge.calls), 1)
        hurried = asyncio.create_task(self.client.post('/v1/judge', json={'question': '亚索能进攻吗', 'timeout': 1}))
        await asyncio.sleep(0.3)
        self.assertTrue((await self.ask('亚索能进攻吗'))['ruling'])
        self.assertEqual((await hurried).status, 504)
