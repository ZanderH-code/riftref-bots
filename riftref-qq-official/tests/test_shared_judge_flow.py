import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

import qqbot


def text(payload):
    return (payload.get('markdown') or {}).get('content') or payload.get('content') or ''


class SharedJudgeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests, self.status = [], 200

        async def judge(request):
            self.requests.append(await request.json())
            return web.json_response(self.payload, status=self.status)
        self.payload = {
            'type': 'CitationAnswer', 'text': '', 'body': '共享裁判的结论[1]。\n依据[1]。', 'failure': {}, 'ruling': True,
            'references': [{'n': 1, 'title': '规则', 'url': 'https://riftref.org/zh/rules/1'}]}
        app = web.Application()
        app.router.add_post('/v1/judge', judge)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.session.close)
        # The semantic pass has its own tests; keep these on the local mentions.
        self.recognised = []
        recognise = patch('qqbot.Judge.identify_card_mentions', new=AsyncMock(side_effect=lambda *a, **k: self.recognised))
        recognise.start()
        self.addCleanup(recognise.stop)
        self.bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1:9/v1', 'LLM_MODEL': 'mock'})
        self.bot.session = self.session
        self.bot.shared_judge_url = str(self.server.make_url('/v1/judge'))
        self.sent = []

        async def send(path, payload):
            self.sent.append(payload.copy())
            return {'id': str(len(self.sent))}
        self.bot.send = send
        log = patch.object(self.bot.interactions, 'append')
        log.start()
        self.addCleanup(log.stop)

    async def ask(self, content, msgid, member='m'):
        self.sent.clear()
        await self.bot.dispatch({'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {
            'id': msgid, 'group_openid': 'g', 'author': {'member_openid': member}, 'content': content}})
        return '\n'.join(text(payload) for payload in self.sent)

    async def test_ruling_comes_from_the_shared_judge_with_sources(self):
        reply = await self.ask('灼焰飞龙能进攻吗', 'a')
        self.assertIn('【结论】共享裁判的结论', reply)
        self.assertIn('https://riftref.org/zh/rules/1', reply)
        self.assertIn('已确认卡牌：灼焰飞龙', self.requests[0]['question'])
        self.assertEqual(self.requests[0]['context'], [])

    async def test_followup_carries_only_the_same_users_question(self):
        await self.ask('灼焰飞龙能进攻吗', 'a')
        await self.ask('那它能防守吗', 'b', member='other')
        await self.ask('那它能防守吗', 'c')
        self.assertEqual(self.requests[1]['context'], [])
        [previous] = self.requests[2]['context']
        self.assertIn('灼焰飞龙能进攻吗', previous['question'])
        self.assertEqual(previous['answer'], '共享裁判的结论[1]。')

    async def test_unreachable_judge_falls_back_to_the_local_one(self):
        self.bot.shared_judge_url = 'http://127.0.0.1:9/v1/judge'
        with patch('qqbot.Judge.reply', new=AsyncMock(return_value='本地裁判')) as local:
            self.assertIn('本地裁判', await self.ask('灼焰飞龙能进攻吗', 'a'))
        local.assert_awaited_once()

    async def test_judge_error_is_reported_without_a_second_ruling(self):
        self.status = 502
        with patch('qqbot.Judge.reply', new=AsyncMock()) as local:
            self.assertIn('稍后重试', await self.ask('灼焰飞龙能进攻吗', 'a'))
        local.assert_not_awaited()

    async def test_elliptical_followup_is_scoped_with_the_question_it_refers_to(self):
        await self.ask('灼焰飞龙能进攻吗', 'a')
        with patch('qqbot.retrieve_multi_source_evidence', return_value=[]), \
             patch('qqbot.Judge.classify_question', new=AsyncMock(return_value=True)) as classify:
            self.assertIn('共享裁判的结论', await self.ask('那反过来呢？', 'b'))
        self.assertIn('灼焰飞龙能进攻吗', classify.await_args.args[0])

    async def test_pronoun_followup_reaches_the_judge(self):
        self.assertIn('请提供所指卡牌', await self.ask('这张卡能防守吗', 'a'))
        await self.ask('灼焰飞龙能进攻吗', 'b')
        self.assertIn('共享裁判的结论', await self.ask('这张卡能防守吗', 'c'))
        self.assertEqual(len(self.requests[-1]['context']), 1)

    async def test_refusals_and_help_do_not_become_context(self):
        await self.ask('灼焰飞龙能进攻吗', 'a')
        with patch('qqbot.retrieve_multi_source_evidence', return_value=[]), \
             patch('qqbot.Judge.classify_question', new=AsyncMock(return_value=False)):
            self.assertIn('不属于', await self.ask('今天天气怎么样', 'b'))
        await self.ask('帮助', 'c')
        await self.ask('那它能防守吗', 'd')
        [previous] = self.requests[-1]['context']
        self.assertIn('灼焰飞龙能进攻吗', previous['question'])

    async def test_answer_from_a_judge_without_structured_fields_is_still_delivered(self):
        self.payload = {'type': 'CitationAnswer', 'text': '【结论】旧版裁判的结论'}
        self.assertIn('旧版裁判的结论', await self.ask('灼焰飞龙能进攻吗', 'a'))

    async def test_ambiguous_name_is_asked_before_the_model_finishes(self):
        release = asyncio.Event()

        async def slow(*args, **kwargs):
            await release.wait()
            return self.recognised
        with patch('qqbot.Judge.identify_card_mentions', new=slow):
            prompt = await asyncio.wait_for(self.ask('奎桑提的召出符文能反复触发吗', 'a'), timeout=5)
            self.assertIn('「奎桑提」对应多张卡牌', prompt)
            choosing = asyncio.create_task(self.ask('1', 'b'))
            await asyncio.sleep(0.05)
            self.assertEqual(self.requests, [])
            release.set()
            self.assertIn('共享裁判的结论', await choosing)
        self.assertIn('已确认卡牌：奎桑提', self.requests[0]['question'])

    async def test_followup_does_not_ask_again_for_a_confirmed_card(self):
        self.assertIn('对应多张卡牌', await self.ask('奎桑提的召出符文能反复触发吗', 'a'))
        await self.ask('2', 'b')
        confirmed = self.requests[0]['question'].partition('已确认卡牌：')[2]
        reply = await self.ask('那奎桑提的效果能防守时用吗', 'c')
        self.assertIn('共享裁判的结论', reply)
        self.assertIn(confirmed, self.requests[1]['question'])
        # A new question that is not a follow-up still asks.
        self.assertIn('对应多张卡牌', await self.ask('奎桑提的召出符文在据守时什么时候触发', 'd'))

    async def test_choice_window_starts_when_the_choice_is_offered(self):
        clock = {'now': 1000.0}
        with patch('qqbot.time.monotonic', side_effect=lambda: clock['now']):
            real = qqbot.resolve_mentions

            def slow_resolve(*args, **kwargs):
                clock['now'] += 30
                return real(*args, **kwargs)
            with patch('qqbot.resolve_mentions', side_effect=slow_resolve):
                await self.ask('奎桑提的召出符文能反复触发吗', 'a')
        self.assertEqual(self.bot.pending[('g', 'm')]['expires'], 1150.0)


if __name__ == '__main__':
    unittest.main()
