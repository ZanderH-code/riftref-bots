import json
import unittest
from unittest.mock import patch
from aiohttp import web, ClientSession
from referee import INITIAL_EVIDENCE_CHARS, Judge, parse_document


class JudgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_quotes_are_checked_without_removing_ruling(self):
        card = {'kind': 'Card', 'title': '测试卡', 'text': '部署：抽两张牌。',
                'source_url': 'https://riftref.org/zh/cards/test'}
        rule = {'kind': 'Rule', 'title': '规则', 'text': '单位可以移动到战场。',
                'source_url': 'https://riftref.org/zh/rules/test'}
        class Response:
            def __init__(self, content): self.content = content
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def raise_for_status(self): pass
            async def json(self): return {'choices': [{'message': {'content': self.content}}]}
        class Session:
            def __init__(self, content): self.content = content; self.payload = None
            def post(self, *args, **kwargs):
                self.payload = kwargs['json']
                return Response(self.content)
        cases = [
            ('可以，卡面写着“部署：抽三张牌。”[1]', True),
            ('可以，卡面是“抽三张牌”[1]', True),
            ('可以，卡面文本为：部署：抽三张牌。[1]', True),
            ('可以，文本为：部署：抽三张牌。[1]', True),
            ('可以，卡面文本为：部署：抽两张牌。[1]', False),
            ('可以，卡面是"抽三张牌"[1]', True),
            ('可以，卡面写着“部署：抽两张牌。”[1]', False),
            ('可以，“眩晕”单位也适用“部署”[1]', False),
            ('可以，规则写着“单位可以移动到战场。”[2]', False),
        ]
        for answer, flagged in cases:
            with self.subTest(answer=answer):
                session = Session(answer)
                judge = Judge([], session, 'http://localhost', '', 'mock', search_tool=lambda **kw: [])
                result = await judge.reply('测试卡', initial_evidence=[card, rule])
                self.assertIn(answer, result.body)
                self.assertEqual('以卡面原文为准' in result.body, flagged)
                self.assertTrue(result.references)
                self.assertIn('逐字核对', session.payload['messages'][0]['content'])

    def test_explicit_card_text_warns_when_card_evidence_is_missing(self):
        from referee import flag_unverified_card_quotes
        for evidence in ([], [{'kind': 'Rule', 'text': '部署：抽两张牌。'}]):
            result = flag_unverified_card_quotes('卡面文本为：部署：抽两张牌。[1]', evidence)
            self.assertIn('以卡面原文为准', result)
        self.assertEqual(flag_unverified_card_quotes('卡面为[1]，请核对来源。', []),
                         '卡面为[1]，请核对来源。')

    def test_icon_terms_and_normative_phrases_are_not_false_quote_warnings(self):
        from referee import flag_unverified_card_quotes
        fox = {'kind': 'Card', 'title': '九尾妖狐',
               'text': ('当敌方单位进攻你控制的战场时，让其本回合内'
                        ':rb_might:−1，不得低于1:rb_might:。'),
               'source_url': 'https://riftref.org/zh/cards/?card=ogn-255-298'}
        for answer in ('卡面写着“战力-1”。[1]',
                       '以规则文本为准，其效果为：战力-1，不得低于1战力。[1]'):
            with self.subTest(answer=answer):
                self.assertNotIn('以卡面原文为准',
                                 flag_unverified_card_quotes(answer, [fox]))
        forged = flag_unverified_card_quotes('卡面写着“战力-3”。[1]', [fox])
        self.assertIn('以卡面原文为准', forged)

    async def test_quote_check_uses_full_retrieved_text_even_when_prompt_is_truncated(self):
        card = {'kind': 'Card', 'title': '测试卡',
                'text': '甲' * INITIAL_EVIDENCE_CHARS + '部署：抽两张牌，然后弃一张牌。',
                'source_url': 'https://riftref.org/zh/cards/test'}
        class Response:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def raise_for_status(self): pass
            async def json(self):
                return {'choices': [{'message': {'content': '卡面“部署：抽两张牌，然后弃一张牌。”[1]'}}]}
        class Session:
            def post(self, *args, **kwargs):
                self.payload = kwargs['json']
                return Response()
        session = Session()
        judge = Judge([], session, 'http://localhost', '', 'mock', search_tool=lambda **kw: [])
        result = await judge.reply('测试卡', initial_evidence=[card])
        self.assertNotIn('以卡面原文为准', result.body)
        self.assertNotIn('抽两张牌', session.payload['messages'][1]['content'])

    async def test_ruling_uses_evidence_and_attaches_source(self):
        captured = {}
        async def completion(request):
            captured.update(await request.json())
            return web.json_response({'choices': [{'message': {'content': '可以结算。[1]'}}]})
        app = web.Application()
        app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                judge = Judge([{'title':'Reaction', 'text':'Reaction can be played in closed states.', 'keywords':['reaction'], 'version':'v1', 'url':'https://riftref.org/rules'}], session, f'http://127.0.0.1:{port}', 'key', 'model')
                result = await judge.reply('Reaction 怎么结算？')
                self.assertIn('可以结算', result.body)
                self.assertEqual(result.references[0]['url'], 'https://riftref.org/rules')
                self.assertIn('Reaction can be played', str(captured['messages']))
        finally:
            await runner.cleanup()

    async def test_scope_classifier_makes_one_attempt_without_fallback(self):
        calls=[]
        class Session:
            def post(self,*args,**kwargs):
                calls.append(kwargs.get('timeout').total)
                class Failing:
                    async def __aenter__(self): raise asyncio.TimeoutError()
                    async def __aexit__(self,*args): pass
                return Failing()
        import asyncio
        judge=Judge([],Session(),'http://model.invalid/v1','','mock')
        self.assertIsNone(await judge.classify_question('规则问题'))
        self.assertEqual(calls,[20])

    async def test_final_prompt_requires_source_for_each_confirmed_card(self):
        requests = []
        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) < 5:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': f'call-{len(requests)}', 'type': 'function', 'function': {
                        'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"other"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': '护驾会打出单位。[1]'}}]})
        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        card = {'kind': 'Card', 'title': '护驾！', 'code': 'SFD-154/221',
                'text': '护驾卡面文本', 'source_url': 'https://riftref.org/zh/cards/?card=sfd-154-221'}
        errata = {'kind': 'Errata', 'title': '护驾！勘误', 'text': '勘误后的卡面',
                  'source_url': 'https://riftref.org/zh/errata/sfd-154-221'}
        try:
            with patch('referee.retrieve_multi_source_evidence', return_value=[card, errata]):
                async with ClientSession() as session:
                    result = await Judge([], session, f'http://127.0.0.1:{port}', '', 'mock',
                                         search_tool=lambda **kwargs: []).reply(
                        '问题\n已确认卡牌：护驾！（SFD-154/221)')
            final_user = requests[-1]['messages'][-1]['content']
            self.assertIn('护驾！：[1]', final_user)
            self.assertIn('逐张引用对应卡面编号', final_user)
            self.assertIn('勘误编号', final_user)
            self.assertEqual(result.references[0]['url'], card['source_url'])
            self.assertTrue(result.references[1]['related_errata'])
        finally:
            await runner.cleanup()

    async def test_final_prompt_marks_confirmed_card_without_errata(self):
        requests = []
        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) < 5:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': f'call-{len(requests)}', 'type': 'function', 'function': {
                        'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"other"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': '护驾会打出单位。[1]'}}]})
        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        card = {'kind': 'Card', 'title': '护驾！', 'code': 'SFD-154/221',
                'text': '护驾卡面文本', 'source_url': 'https://riftref.org/zh/cards/?card=sfd-154-221'}
        try:
            with patch('referee.retrieve_multi_source_evidence', return_value=[card]):
                async with ClientSession() as session:
                    await Judge([], session, f'http://127.0.0.1:{port}', '', 'mock',
                                search_tool=lambda **kwargs: []).reply(
                        '问题\n已确认卡牌：护驾！（SFD-154/221)')
            final_user = requests[-1]['messages'][-1]['content']
            self.assertIn('护驾！：[1]', final_user)
            self.assertIn('未检索到以下已确认卡牌的勘误', final_user)
            self.assertNotIn('勘误编号', final_user)
        finally:
            await runner.cleanup()

    async def test_q1_prompt_has_only_real_errata_and_marks_graves_missing(self):
        requests = []
        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) < 5:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': f'call-{len(requests)}', 'type': 'function', 'function': {
                        'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"other"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': '结论。[1]'}}]})
        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        question = ('男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的\n'
                    '已确认卡牌：九尾妖狐（OGN-255/298）\n'
                    '已确认卡牌：格雷福斯 强行突破（RAD-085/167）')
        try:
            from riftsearch import search as local_search
            async with ClientSession() as session:
                await Judge([], session, f'http://127.0.0.1:{port}', '', 'mock',
                            search_tool=local_search).reply(question)
            final_user = requests[-1]['messages'][-1]['content']
            self.assertIn('Nine-Tailed Fox：', final_user)
            self.assertIn('未检索到以下已确认卡牌的勘误：格雷福斯 强行突破', final_user)
            self.assertNotIn('格雷福斯 强行突破：[', final_user.split('当前证据集中的相关勘误编号：')[-1])
        finally:
            await runner.cleanup()

    async def test_search_riftref_tool_call_and_reference_scope(self):
        requests=[]
        async def completion(request):
            body=await request.json(); requests.append(body)
            if len(requests)==1:
                return web.json_response({'choices':[{'message':{'tool_calls':[{'id':'call-1','type':'function','function':{'name':'search_riftref','arguments':'{"kind":"rule","query":"349.1"}'}}]}}]})
            return web.json_response({'choices':[{'message':{'content':'可以，依据 [2]。'}}]})
        app=web.Application(); app.router.add_post('/chat/completions',completion); runner=web.AppRunner(app); await runner.setup()
        site=web.TCPSite(runner,'127.0.0.1',0); await site.start(); port=site._server.sockets[0].getsockname()[1]
        async def search_tool(**kwargs): return [{'title':'Rule 349.1','text':'Rule evidence','source_url':'https://riftref.org/rules/349.1'}]
        try:
            async with ClientSession() as session:
                entries=[{'title':'Rules','text':'rules query evidence','keywords':['规则'],'version':'v1','url':'https://riftref.org/rules'}]
                judge=Judge(entries,session,f'http://127.0.0.1:{port}','mock-key','mock-model',search_tool=search_tool)
                result=await judge.reply('Riftbound 规则 349.1')
            self.assertIn('可以',result.body)
            self.assertEqual(result.references, ({'n':2,'title':'Rule 349.1','url':'https://riftref.org/rules/349.1'},))
            self.assertTrue(requests[0]['tools']); self.assertEqual(requests[1]['messages'][-1]['role'],'tool')
        finally: await runner.cleanup()

    async def test_stun_card_reminder_stays_in_initial_evidence_without_tool_repetition(self):
        from riftsearch import search
        requests = []
        async def completion(request):
            requests.append(await request.json())
            if len(requests) == 1:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': 'stun', 'type': 'function', 'function': {
                        'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"眩晕"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': '依据 [1]。'}}]})
        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        try:
            port = site._server.sockets[0].getsockname()[1]
            async with ClientSession() as session:
                await Judge([], session, f'http://127.0.0.1:{port}', 'key', 'model',
                            search_tool=search).reply('眩晕的单位能移动吗')
            tool_output = requests[1]['messages'][-1]['content']
            initial_user = requests[0]['messages'][1]['content']
            self.assertIn('卡面提醒文本', initial_user)
            self.assertIn('无法造成战斗伤害', initial_user)
            self.assertIn('/zh/cards/', initial_user)
            self.assertIn('[3] 符文禁锢（前文已给出）', tool_output)
            self.assertNotIn('卡面提醒文本', tool_output)
        finally:
            await runner.cleanup()

    async def test_format_sources_accepts_migrated_entries_without_legacy_fields(self):
        from referee import format_sources
        result=format_sources([{'title':'规则 424.1','text':'简中规则正文','source_url':'https://riftref.org/zh/rule'}])
        self.assertIn('规则 424.1',result.body)
        self.assertEqual(result.references, ({'n':1,'title':'规则 424.1','url':'https://riftref.org/zh/rule'},))
        self.assertNotIn('None',result.body)
        self.assertNotIn('（）',result.body)

    def test_citation_records_resolve_relative_href_to_safe_site_url(self):
        from referee import citation_records
        records = citation_records([{
            'kind': 'Card', 'title': '控潮者', 'href': '/zh/cards/?card=ogn-199-298'
        }])
        self.assertEqual(records[0]['url'],
                         'https://riftref.org/zh/cards/?card=ogn-199-298')

    def test_confirmed_cards_keep_card_and_related_errata_beyond_initial_limit(self):
        from referee import retrieve_multi_source_evidence
        from riftsearch import DATA
        card = next(item for item in DATA['cards']
                    if item.get('publicCode') == 'OGN-199/298')
        calls = []

        def search(kind=None, query='', card_name='', **kwargs):
            calls.append((kind, card_name))
            if kind == 'card':
                return [{'kind': 'Card', 'title': card['name'], 'code': card['publicCode'],
                         'source_url': 'https://riftref.org/zh/cards/?card=ogn-199-298'}]
            if kind == 'errata' and card_name == card['publicCode']:
                return [{'kind': 'Errata', 'title': card['name'] + ' 勘误',
                         'source_url': 'https://riftref.org/zh/errata/ogn-199-298'}]
            return []

        found = retrieve_multi_source_evidence(
            '控潮者相关效果\\n已确认卡牌：控潮者（OGN-199/298）',
            total_limit=1, search_tool=search)
        self.assertTrue(any(item['kind'] == 'Card' for item in found))
        self.assertTrue(any(item['kind'] == 'Errata' for item in found))
        self.assertIn(('errata', card['publicCode']), calls)

    def test_citation_lists_ranges_markdown_and_invalid_indices(self):
        from referee import clean_model_markdown, resolve_citations
        text, refs=resolve_citations('**结论** [1, 10] [2][3] [1-2] [99]',3)
        self.assertEqual(refs,[1,2,3])
        self.assertEqual(text,'结论 [1] [2][3] [1, 2]')
        range_text,range_refs=resolve_citations('[1-99]',3)
        self.assertEqual((range_text,range_refs),('[1, 2, 3]',[1,2,3]))
        self.assertEqual(clean_model_markdown('## 标题\n```text\n**内容**\n```\n- 第一项\n- 第二项'),
                         '标题\n内容\n1. 第一项\n2. 第二项')

    async def test_final_turn_disables_tools_and_evidence_numbers_stay_stable(self):
        requests=[]
        async def completion(request):
            body=await request.json(); requests.append(body)
            if len(requests)<5:
                return web.json_response({'choices':[{'message':{'tool_calls':[{'id':f'call-{len(requests)}','type':'function','function':{'name':'search_riftref','arguments':'{"kind":"rule","query":"new evidence"}'}}]}}]})
            return web.json_response({'choices':[{'message':{'content':'结论依据 [2]。'}}]})
        app=web.Application(); app.router.add_post('/chat/completions',completion)
        runner=web.AppRunner(app); await runner.setup(); site=web.TCPSite(runner,'127.0.0.1',0); await site.start()
        port=site._server.sockets[0].getsockname()[1]
        initial={'kind':'Rule','title':'规则 100.1','code':'100.1','text':'初始证据','source_url':'https://riftref.org/100.1'}
        added={'kind':'Rule','title':'规则 200.1','code':'200.1','text':'新增证据','source_url':'https://riftref.org/200.1'}
        async def search_tool(**kwargs): return [initial,added]
        try:
            with patch('referee.retrieve_multi_source_evidence',return_value=[initial]):
                async with ClientSession() as session:
                    result=await Judge([],session,f'http://127.0.0.1:{port}','', 'mock-model',search_tool).reply('规则 100.1')
            self.assertEqual(len(requests),5)
            self.assertNotIn('tools',requests[-1])
            self.assertEqual(requests[-1]['tool_choice'],'none')
            self.assertIn('请基于已有资料作答',requests[-1]['messages'][-1]['content'])
            self.assertEqual(result.body, '结论依据 [2]。')
            self.assertEqual(result.references, ({'n':2,'title':'规则 200.1','url':'https://riftref.org/200.1'},))
            tool_text=requests[-1]['messages'][-2]['content']
            self.assertIn('[1] 规则 100.1',tool_text)
            self.assertIn('[2] 规则 200.1',tool_text)
        finally: await runner.cleanup()

    async def test_tool_messages_only_include_current_call_results(self):
        requests = []
        rounds, per_round = 4, 4

        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) <= rounds:
                calls = []
                for index in range(per_round):
                    number = (len(requests) - 1) * per_round + index + 1
                    calls.append({
                        'id': f'call-{number}', 'type': 'function',
                        'function': {'name': 'search_riftref',
                                     'arguments': json.dumps({'kind': 'rule',
                                                              'query': f'q{number}'})}})
                return web.json_response({'choices': [{'message': {'tool_calls': calls}}]})
            return web.json_response({'choices': [{'message': {
                'content': '结论依据 [2]。另见 [17]。'}}]})

        common = {'kind': 'Rule', 'title': '初始规则', 'code': '100.1',
                  'text': 'COMMON-BODY', 'source_url': 'https://riftref.org/100.1'}
        added = {}
        for number in range(1, rounds * per_round + 1):
            added[number] = {
                'kind': 'Rule', 'title': f'新规则 {number}', 'code': f'{200 + number}.1',
                'text': f'BODY-{number}-' + '长' * 1800,
                'source_url': f'https://riftref.org/{number}'}

        def search_tool(**kwargs):
            number = int(kwargs['query'][1:])
            if number == 1:
                return [common, common, added[number]]
            return [common, added[number - 1], added[number]]

        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                judge = Judge([], session, f'http://127.0.0.1:{port}', '', 'mock-model',
                              search_tool=search_tool)
                result = await judge.reply('规则 100.1', initial_evidence=[common])
        finally:
            await runner.cleanup()

        messages = requests[-1]['messages']
        tool_messages = [message for message in messages if message['role'] == 'tool']
        self.assertEqual(len(tool_messages), rounds * per_round)
        first, second = tool_messages[0]['content'], tool_messages[1]['content']
        self.assertIn('[1] 初始规则（前文已给出）', first)
        self.assertIn('[2] 新规则 1\nBODY-1-', first)
        self.assertEqual(first.count('[1] 初始规则'), 1)
        self.assertNotIn('BODY-1-', second)
        self.assertIn('[2] 新规则 1（前文已给出）', second)
        self.assertIn('[3] 新规则 2\nBODY-2-', second)
        self.assertNotIn('BODY-2-', tool_messages[2]['content'])
        self.assertIn('[3] 新规则 2（前文已给出）', tool_messages[2]['content'])
        self.assertIn('[4] 新规则 3\nBODY-3-', tool_messages[2]['content'])

        new_chars = sum(len(message['content']) for message in tool_messages)
        item_size = {number: len(item['title']) + len(item['text'][:1800]) +
                     len(item['source_url']) for number, item in added.items()}
        common_size = len(common['title']) + len(common['text'][:1800]) + len(common['source_url'])
        old_chars = 0
        for call_number in range(1, rounds * per_round + 1):
            old_chars += common_size
            old_chars += sum(item_size[number] for number in range(1, call_number + 1))
        self.assertLess(new_chars, 60000)
        self.assertLess(new_chars, old_chars // 3)

        self.assertEqual(result.body, '结论依据 [2]。另见 [17]。')
        self.assertEqual({record['n'] for record in result.references}, {2, 17})
        self.assertEqual(result.references[0]['url'], 'https://riftref.org/1')

    async def test_tool_results_and_references_are_not_capped_at_five(self):
        # The five-source limit is a display rule in qqbot.py only.  The reply
        # loop must keep every tool result and every cited reference.
        requests = []
        initial = {'kind': 'Rule', 'title': '初始规则', 'code': '100.1',
                   'text': '初始资料。', 'source_url': 'https://riftref.org/init'}
        items = [
            {'kind': 'Rule', 'title': f'规则 {number}.1', 'code': f'{number}.1',
             'text': '完整执行该结算项目后才能继续。',
             'source_url': f'https://riftref.org/{number}'}
            for number in range(1, 20)
        ]

        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) == 1:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': 'call-1', 'type': 'function',
                    'function': {'name': 'search_riftref',
                                 'arguments': json.dumps({'kind': 'rule', 'query': 'q'})}}]}}]})
            return web.json_response({'choices': [{'message': {
                'content': '完整执行该结算项目后才能继续。' +
                           ''.join(f'[{number}]' for number in range(2, 21))}}]})

        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                judge = Judge([], session, f'http://127.0.0.1:{port}', '', 'mock-model',
                              search_tool=lambda **kwargs: list(items))
                result = await judge.reply('规则 100.1', initial_evidence=[initial])
        finally:
            await runner.cleanup()

        tool_messages = [message for message in requests[-1]['messages']
                         if message['role'] == 'tool']
        self.assertEqual(len(tool_messages), 1)
        for number in range(2, 21):
            self.assertIn(f'[{number}] 规则 {number - 1}.1', tool_messages[0]['content'])
        self.assertEqual(
            tool_messages[0]['content'].count('完整执行该结算项目后才能继续。'), 19)
        self.assertEqual(len(result.references), 19)
        self.assertEqual({record['n'] for record in result.references},
                         set(range(2, 21)))
        self.assertEqual(result.body.count('['), 19)

    async def test_tool_message_without_results_keeps_generic_hint(self):
        requests = []

        async def completion(request):
            body = await request.json(); requests.append(body)
            if len(requests) == 1:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': 'empty', 'type': 'function', 'function': {
                        'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"none"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': '依据 [1]。'}}]})

        initial = {'kind': 'Rule', 'title': '初始规则', 'code': '100.1',
                   'text': '初始证据', 'source_url': 'https://riftref.org/100.1'}
        app = web.Application(); app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app); await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                judge = Judge([], session, f'http://127.0.0.1:{port}', '', 'mock-model',
                              search_tool=lambda **kwargs: [])
                await judge.reply('规则 100.1', initial_evidence=[initial])
        finally:
            await runner.cleanup()
        self.assertEqual(requests[1]['messages'][-1]['content'],
                         '没有检索到匹配资料；依据不足。')

    async def test_english_stunned_question_starts_with_stun_rule(self):
        from riftsearch import search
        result = await Judge([], None, search_tool=search).reply('Can a stunned unit move?')
        self.assertIn('[1] 规则 424.1', result.body)
        self.assertNotIn('[1] If I play Meticulous Restorationist', result.body)
        self.assertEqual(result.references[0]['n'], 1)

    async def test_no_model_prefers_chinese_site_evidence_for_natural_question(self):
        from riftsearch import search
        judge = Judge([], None, search_tool=search)
        result = await judge.reply('眩晕的单位能不能移动')
        self.assertRegex(result.body, '[\\u4e00-\\u9fff]')
        self.assertNotIn('sources.json', result.body)
        self.assertTrue(result.references)
        self.assertTrue(all(ref['url'].startswith('https://riftref.org/') for ref in result.references))

    async def test_eleven_chinese_questions_return_rules_through_reply_path(self):
        from riftsearch import search
        import re
        judge = Judge([], None, search_tool=search)
        cases = [
            ('坦克关键词是什么意思', ('815.1.b',)),
            ('护盾怎么计算伤害', ('814.1.c', '814.2')),
            ('召回和回收的区别', ('457', '417.1')),
            ('战斗中伤害怎么分配', ('467.2.c',)),
            ('传奇能被攻击吗', ('174.3', '467.2.c')),
            ('绝念什么时候触发', ('808.1.c', '808.1.d')),
            ('装备怎么贴到单位上', ('435.1', '818.1')),
            ('眩晕的单位能不能移动', ('424.1', '450')),
            ('传奇能被攻击吗', ('174.3', '467.2.c')),
            ('据守和征服分别什么时候得分', ('471.1', '471.2')),
            ('装备怎么贴到单位上', ('435.1', '818.1')),
        ]
        for question, expected in cases:
            with self.subTest(question=question, occurrence=cases.index((question, expected))):
                result = await judge.reply(question)
                top_titles = re.findall(r'^\[\d+\] ([^\n]+)', result.body, re.M)[:3]
                top_codes = re.findall(r'^\[\d+\] 规则 ([^\n]+)', result.body, re.M)[:3]
                self.assertEqual(len(top_titles), 3, (question, top_titles, result.body[:1200]))
                for number in expected:
                    self.assertIn(number, top_codes, (question, expected, top_titles, top_codes))
                self.assertTrue(any(ref['url'].startswith('https://riftref.org/zh/') for ref in result.references))

    async def test_without_model_returns_sources_and_help(self):
        entries = [{'title': 'Battlefield', 'text': 'Battlefields are locations.', 'keywords': [], 'version': 'v1', 'url': 'https://riftref.org/rules'}]
        judge = Judge(entries, None)
        result = await judge.reply('战场是什么')
        self.assertIn('Battlefields are locations', result.body)
        self.assertEqual(result.references[0]['url'], 'https://riftref.org/rules')
        self.assertIn('中文', await judge.reply('帮助'))

    async def test_no_evidence_does_not_call_model(self):
        async with ClientSession() as session:
            judge = Judge([], session, 'http://127.0.0.1:1', 'key', 'model')
            self.assertIn('没有找到', await judge.reply('unrelated'))

    async def test_model_fallback_formats_migrated_entries_and_uses_real_newlines(self):
        async def completion(request):
            return web.json_response({'choices':[{'message':{'content':'依据不足 [1]。'}}]})
        app=web.Application(); app.router.add_post('/chat/completions',completion)
        runner=web.AppRunner(app); await runner.setup(); site=web.TCPSite(runner,'127.0.0.1',0); await site.start()
        port=site._server.sockets[0].getsockname()[1]
        migrated={'kind':'Rule','title':'规则 424.1','code':'424.1','text':'简中规则正文','source_url':'https://riftref.org/zh/424.1'}
        try:
            with patch('referee.retrieve_multi_source_evidence',return_value=[migrated]):
                async with ClientSession() as session:
                    result=await Judge([],session,f'http://127.0.0.1:{port}','','mock-model',search_tool=lambda *args,**kwargs: []).reply('眩晕')
            self.assertIn('依据不足',result.body)
            self.assertEqual(result.references[0]['url'],'https://riftref.org/zh/424.1')
            self.assertNotIn('来源：',result.body)
            with patch('referee.retrieve_multi_source_evidence',return_value=[migrated]):
                async with ClientSession() as session:
                    judge=Judge([],session,'http://127.0.0.1:1','','mock-model',search_tool=lambda *args,**kwargs: [])
                    result=await judge.reply('眩晕')
            self.assertNotIn('规则 424.1',result.body)
            self.assertNotIn('简中规则正文',result.body)
            self.assertIn('参考资料：[1]',result.body)
            self.assertEqual(result.references[0]['title'],'规则 424.1')
            self.assertEqual(result.references[0]['url'],'https://riftref.org/zh/424.1')
        finally: await runner.cleanup()

    async def test_unavailable_model_returns_sources_without_ruling(self):
        async with ClientSession() as session:
            judge = Judge([{'title':'Reaction', 'text':'Reaction text', 'keywords':['reaction'], 'version':'v1', 'url':'https://riftref.org/rules'}], session, 'http://127.0.0.1:1', 'key', 'model')
            result = await judge.reply('Reaction')
            self.assertIn('无法生成裁定', result.body)
            self.assertEqual(result.references[0]['url'], 'https://riftref.org/rules')

    def test_parse_faq_keeps_question_and_answer_together(self):
        html = '<html><article><h1>FAQ</h1><p>Updated 2026-10-26</p><h3>Can Annie attack?</h3><p>Yes, she can.</p><h3>Other question?</h3><p>No.</p></article></html>'
        entries = parse_document(html, 'https://riftref.org/faq/example/', 'faq')
        item = next(e for e in entries if 'Can Annie attack?' in e['text'])
        self.assertIn('Yes, she can.', item['text'])
        self.assertNotIn('Other question?', item['text'])
