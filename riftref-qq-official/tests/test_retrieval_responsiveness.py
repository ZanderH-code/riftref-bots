import asyncio
import time
import threading
import unittest
from aiohttp import web, ClientSession
from referee import Judge
from riftsearch import search
from tests.test_initial_evidence import TARGET_CASES
from unittest.mock import AsyncMock, patch

import qqbot


class RetrievalResponsivenessTests(unittest.IsolatedAsyncioTestCase):
    async def assert_responsive(self, operation):
        gaps=[]
        done=asyncio.Event()
        async def ticker():
            previous=time.monotonic()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now=time.monotonic(); gaps.append(now-previous); previous=now
        task=asyncio.create_task(ticker())
        await asyncio.sleep(0)
        try:
            result=await operation()
        finally:
            done.set(); await task
        self.assertTrue(gaps)
        self.assertLess(max(gaps),0.2,gaps)
        return result

    async def test_real_question_retrieval_keeps_ticker_responsive(self):
        for case in TARGET_CASES:
            with self.subTest(case=case['id']):
                judge=Judge([],None,search_tool=search)
                result=await self.assert_responsive(lambda: judge.reply(case['question']))
                self.assertTrue(any(ref['url'].startswith('https://riftref.org/zh/') for ref in result.references))

    async def test_model_search_tool_runs_in_worker_and_keeps_ticker_responsive(self):
        calls=[]; threads=[]
        main_thread=threading.get_ident()
        initial={'kind':'Rule','code':'100.1','title':'初始规则','text':'初始证据','source_url':'https://riftref.org/initial'}
        added={'kind':'Rule','code':'430.3','title':'资源规则','text':'费用证据','source_url':'https://riftref.org/resource'}
        def slow_tool(**kwargs):
            threads.append(threading.get_ident())
            # A CPU-bound search also contends for the GIL, unlike a sleep-only stub.
            deadline=time.monotonic()+0.4
            while time.monotonic()<deadline:
                sum(range(500))
            return [added]
        async def completion(request):
            body=await request.json(); calls.append(body)
            if len(calls)==1:
                return web.json_response({'choices':[{'message':{'tool_calls':[{
                    'id':'resource','type':'function','function':{'name':'search_riftref',
                    'arguments':'{"kind":"rule","rule_number":"430.3"}'}}]}}]})
            return web.json_response({'choices':[{'message':{'content':'可提取费用。[2]'}}]})
        app=web.Application(); app.router.add_post('/chat/completions',completion)
        runner=web.AppRunner(app); await runner.setup()
        site=web.TCPSite(runner,'127.0.0.1',0); await site.start()
        try:
            port=site._server.sockets[0].getsockname()[1]
            async with ClientSession() as session:
                judge=Judge([],session,f'http://127.0.0.1:{port}','','mock',slow_tool)
                result=await self.assert_responsive(lambda: judge.reply('符文提取费用',initial_evidence=[initial]))
            self.assertEqual(len(threads),1)
            self.assertNotEqual(threads[0],main_thread)
            self.assertEqual(result.references[0]['url'],'https://riftref.org/resource')
            self.assertIn('宣布依据不足前，至少针对缺失机制再调用一次',calls[0]['messages'][0]['content'])
        finally:
            await runner.cleanup()

    async def test_slow_initial_retrieval_does_not_block_event_loop(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.send=AsyncMock()
        gaps=[]
        done=asyncio.Event()
        def slow_retrieval(*args,**kwargs):
            time.sleep(0.4)
            return [{'kind':'Rule','title':'规则 424.1','text':'证据',
                     'source_url':'https://riftref.org/zh/rule'}]
        async def ticker():
            previous=time.monotonic()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now=time.monotonic(); gaps.append(now-previous); previous=now
        with patch('referee.retrieve_multi_source_evidence',side_effect=slow_retrieval), \
             patch('qqbot.migrated_ambiguous_card_groups',return_value=[]), \
             patch.object(bot.interactions,'append'):
            task=asyncio.create_task(ticker())
            try:
                await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'slow-retrieve',
                    'author':{'user_openid':'u'},'content':'眩晕能移动吗'}})
            finally:
                done.set(); await task
        self.assertTrue(gaps)
        self.assertGreater(len(gaps),10)
        self.assertLess(max(gaps),0.2, gaps)
        payload=bot.send.await_args.args[1]
        rendered=payload.get('content',payload.get('markdown',{}).get('content',''))
        self.assertIn('规则 424.1',rendered)

    async def test_reply_reuses_supplied_evidence_including_empty_result(self):
        evidence={'kind':'Rule','title':'规则 424.1','text':'复用的证据',
                  'source_url':'https://riftref.org/reused'}
        for initial in ([evidence],[]):
            with self.subTest(empty=not initial), patch('referee.retrieve_multi_source_evidence') as retrieve:
                result=await Judge([],None,search_tool=search).reply('规则问题',initial_evidence=initial)
                retrieve.assert_not_called()
                rendered=result.body if hasattr(result,'body') else result
                self.assertIn('复用的证据' if initial else '没有找到',rendered)

    async def test_model_scope_and_reply_reuse_one_retrieval(self):
        bot=qqbot.Bot('mock','mock',[],credentials={'LLM_BASE_URL':'http://127.0.0.1/v1','LLM_MODEL':'mock'})
        bot.send=AsyncMock()
        evidence=[{'kind':'Rule','title':'规则 424.1','code':'424.1','text':'证据','source_url':'https://riftref.org/zh/rule'}]
        with patch('qqbot.retrieve_multi_source_evidence',return_value=evidence) as retrieve, \
             patch('qqbot.migrated_ambiguous_card_groups',return_value=[]), \
             patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(return_value='回答 [1]')
            judge.return_value.classify_question=AsyncMock()
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'reuse','author':{'user_openid':'u'},
                'content':'眩晕能移动吗'}})
        retrieve.assert_called_once()
        self.assertEqual(retrieve.call_args.kwargs['total_limit'],qqbot.INITIAL_EVIDENCE_LIMIT)
        self.assertEqual(judge.return_value.reply.await_args.kwargs['initial_evidence'],evidence)
        judge.return_value.classify_question.assert_not_awaited()
