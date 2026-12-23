import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import qqbot
from interaction_log import InteractionLog
from tests.isolated_log import setUpModule  # noqa: F401

def payload_text(payload):
    return payload.get('content', payload.get('markdown', {}).get('content', ''))


class OfficialEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_logs_original_text_send_sequence_and_finish_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
            bot.interactions=InteractionLog(tmp)
            async def send(path,payload): sent.append(payload)
            bot.send=send
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'logged','author':{'user_openid':'u'},'content':'帮助'}})
            rows=[json.loads(line) for file in Path(tmp).glob('*.jsonl') for line in file.read_text().splitlines()]
        start=next(x for x in rows if x['event']=='start')
        outbound=next(x for x in rows if x['event']=='send')
        finish=next(x for x in rows if x['event']=='finish')
        self.assertEqual(start['original_text'],'帮助')
        self.assertEqual((outbound['msg_seq'],outbound['status'],outbound['image']),(1,'sent',False))
        self.assertEqual(outbound['user_openid'],start['user_openid'])
        self.assertEqual(finish['processing_type'],'question')
        self.assertGreaterEqual(finish['duration_ms'],0)

    async def test_group_send_log_keeps_member_openid(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot=qqbot.Bot('mock','mock',[],credentials={}); bot.interactions=InteractionLog(tmp)
            async def send(path,payload): pass
            bot.send=send
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'group-log','group_openid':'g-open','author':{'member_openid':'member-open'},'content':'帮助'}})
            rows=[json.loads(line) for file in Path(tmp).glob('*.jsonl') for line in file.read_text().splitlines()]
        start=next(x for x in rows if x['event']=='start')
        outbound=next(x for x in rows if x['event']=='send')
        self.assertEqual(start['user_openid'],'member-open')
        self.assertEqual(outbound['user_openid'],start['user_openid'])

    async def test_group_and_c2c_events_emit_passive_payload(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        sent=[]
        async def send(path,payload): sent.append((path,payload))
        bot.send=send
        with patch('qqbot.migrated_search',return_value=[{'title':'测试卡','code':'TST-001/001','text':'印刷文本','source_url':'https://riftref.org/card','image_url':None}]), patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'g-msg','group_openid':'g-open','author':{'member_openid':'member-open'},'content':'查卡 测试卡'}})
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'c-msg','author':{'user_openid':'u-open'},'content':'帮助'}})
        self.assertEqual(sent[0][0],'/v2/groups/g-open/messages')
        self.assertEqual((sent[0][1]['msg_id'],sent[0][1]['msg_seq']),('g-msg',1))
        self.assertEqual(sent[1][0],'/v2/users/u-open/messages')
        self.assertEqual((sent[1][1]['msg_id'],sent[1][1]['msg_seq']),('c-msg',1))
    async def test_help_describes_supported_commands_and_selection_in_both_chats(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        events=(
            {'t':'C2C_MESSAGE_CREATE','d':{'id':'help-private','author':{'user_openid':'u'},'content':'帮助'}},
            {'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'help-group','group_openid':'g','author':{'member_openid':'m'},'content':'<@!bot> /help'}},
        )
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            for event in events:
                await bot.dispatch(event)
            judge.assert_not_called()
        replies=[call.args[1] for call in bot.send.await_args_list]
        self.assertEqual(len(replies),2)
        for payload in replies:
            text=payload['markdown']['content']
            for expected in ('查卡','搜索','直接提问','核对来源'):
                self.assertIn(expected,text)
            self.assertNotIn('回复编号', text)
            self.assertIn('keyboard', payload)
            self.assertLessEqual(len(text.encode('utf-8')),1800)
            self.assertEqual(payload['msg_seq'],1)
        self.assertNotIn('点按钮后请发送',replies[0]['markdown']['content'])
        self.assertIn('群聊点按钮后请发送并确认 @机器人',replies[1]['markdown']['content'])

    async def test_natural_card_ambiguity_resumes_question_after_choice(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload)
        bot.send=send
        candidates=[{'title':'卡甲','code':'A-001','text':'卡甲内容','source_url':'https://riftref.org/a'}, {'title':'卡乙','code':'B-001','text':'卡乙内容','source_url':'https://riftref.org/b'}]
        group={'name':'简称','results':candidates}
        with patch('qqbot.migrated_ambiguous_card_groups',side_effect=[[group], []]), patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(return_value='继续问题的回答')
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'q1','group_openid':'g','author':{'member_openid':'m'},'content':'这个简称的效果如何？'}})
            self.assertEqual(sent[0]['msg_id'],'q1')
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'q2','group_openid':'g','author':{'member_openid':'m'},'content':'2'}})
            self.assertIn('已确认卡牌：卡乙',judge.return_value.reply.await_args.args[0])
            self.assertEqual(sent[1]['msg_seq'],1)

    async def test_card_query_accepts_decorative_symbols(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock(); bot.send_image=AsyncMock()
        with patch.object(bot.interactions,'append'):
            for index,query in enumerate(('查卡 金克丝😀','查卡 金😀克丝','查卡 【金克丝】！','查卡 Jinx, Demolitionist✨')):
                await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':f'card-symbol-{index}',
                    'author':{'user_openid':'u'},'content':query}})
                payload=bot.send.await_args.args[1]
                text=payload.get('content',payload.get('markdown',{}).get('content',''))
                text += str(payload.get('keyboard', {}))
                self.assertIn('金克丝',text,query)
                self.assertNotIn('没有找到卡牌',text)

    async def test_greetings_show_help_without_model_calls(self):
        bot=qqbot.Bot('mock','mock',[],credentials={'LLM_BASE_URL':'http://127.0.0.1:3425/v1','LLM_MODEL':'mock'})
        bot.send=AsyncMock()
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            for index,query in enumerate(('你好','在吗','hi','Hello')):
                await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':f'greeting-{index}',
                    'author':{'user_openid':'u'},'content':query}})
                self.assertIn('查卡',bot.send.await_args.args[1]['markdown']['content'])
            judge.assert_not_called()

    async def test_invalid_markup_search_does_not_create_candidates(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        with patch('qqbot.migrated_search') as search, patch.object(bot.interactions,'append'):
            for index,query in enumerate(('搜索 <script>x</script>','搜索 <b>x</b>','搜索 😀！？')):
                await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':f'invalid-search-{index}',
                    'author':{'user_openid':'u'},'content':query}})
                self.assertIn('没有找到匹配资料',bot.send.await_args.args[1]['content'])
                self.assertNotIn(('u',),bot.pending)
            search.assert_not_called()

    async def test_complete_card_name_answers_without_candidate_prompt(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload.copy())
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(return_value='已查阅金克丝爆破狂人。')
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'full-name','author':{'user_openid':'u'},'content':'金克丝 爆破狂人 打出时必须弃两张牌吗'}})
        self.assertEqual(len(sent),1)
        self.assertNotIn('多个卡牌匹配',sent[0]['content'])
        self.assertIn('已查阅',sent[0]['content'])

    async def test_homophone_confirmation_resumes_question_and_mixed_names_are_separate(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload.copy())
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(return_value='续答中包含金克丝卡牌资料。')
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'typo','author':{'user_openid':'u'},'content':'金克斯有什么效果'}})
            self.assertIn('金克斯」可能是「金克丝',sent[0]['markdown']['content'])
            self.assertNotIn('请在两分钟内请',sent[0]['markdown']['content'])
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'typo-choice','author':{'user_openid':'u'},'content':'1'}})
            self.assertIn('已确认卡牌：金克丝',judge.return_value.reply.await_args.args[0])
            self.assertIn('续答中包含金克丝',payload_text(sent[1]))
        grouped=qqbot.migrated_ambiguous_card_groups('男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的')
        self.assertEqual([group['name'] for group in grouped],['阿狸'])
        self.assertTrue(all('格雷福斯' not in item['title'] for item in grouped[0]['results']))

    async def test_single_homophone_answers_directly_and_says_which_card(self):
        for question, typo, name in (
                ('微光勇者打出时摧毁场上的炸弹哪个效果先？为什么和牺牲不一样', '微光勇者', '微光泳者'),
                ('《灼焰飞隆》能进攻吗，灼焰飞隆打出时呢', '灼焰飞隆', '灼焰飞龙')):
            with self.subTest(question=question):
                bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
                async def send(path,payload): sent.append(payload.copy())
                bot.send=send
                with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
                    judge.return_value.reply=AsyncMock(return_value=qqbot.CitationAnswer('会先结算伤害。\n1. 依据。',[]))
                    await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'one','author':{'user_openid':'u'},'content':question}})
                prompt=judge.return_value.reply.await_args.args[0]
                self.assertTrue(prompt.startswith(question.replace(typo,name)))
                self.assertIn(f'已确认卡牌：{name}',prompt)
                self.assertEqual(len(sent),1)
                self.assertIn(f'已将「{typo}」理解为「{name}」',payload_text(sent[0]))
                # The note must not take the place of the ruling in the headline.
                self.assertTrue(payload_text(sent[0]).startswith('【结论】会先结算伤害。'))
                self.assertEqual(bot.pending,{})

    async def test_exact_rule_number_returns_original_without_candidate_prompt(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        exact={'kind':'Rule','title':'规则 424.1','code':'424.1','text':'编号唯一规则原文','source_url':'https://riftref.org/zh/424.1'}
        child={'kind':'Rule','title':'规则 424.1.a','code':'424.1.a','text':'子条目','source_url':'https://riftref.org/zh/424.1#a'}
        with patch('qqbot.migrated_search',return_value=[exact,child]), patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'exact-rule','author':{'user_openid':'u'},'content':'搜索 424.1'}})
        payloads=[call.args[1] for call in bot.send.await_args_list]
        text='\n'.join(payload_text(payload) for payload in payloads)
        self.assertIn('[来源](https://riftref.org/zh/424.1)',text)
        self.assertIn('编号唯一规则原文',text)
        self.assertNotIn('找到多个',text)
        self.assertNotIn(('u',),bot.pending)

    async def test_search_keyword_candidates_start_with_glossary_rule(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'stun-search','author':{'user_openid':'u'},'content':'搜索 眩晕'}})
        button=bot.send.await_args.args[1]['keyboard']['content']['rows'][0]['buttons'][0]
        self.assertRegex(button['render_data']['label'],r'1 规则 424\.1')

    async def test_model_scope_failure_fails_closed_with_ack_and_retry_message(self):
        bot=qqbot.Bot('mock','mock',[],credentials={'LLM_BASE_URL':'http://127.0.0.1:3425/v1','LLM_MODEL':'mock-model'})
        sent=[]
        async def send(path,payload): sent.append(payload.copy())
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.classify_question=AsyncMock(return_value=None)
            judge.return_value.reply=AsyncMock(return_value='不应调用')
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'scope-fail','author':{'user_openid':'u'},'content':'今天天气怎么样'}})
        self.assertEqual([x['msg_seq'] for x in sent],[1,2])
        self.assertIn('收到，正在查阅资料',sent[0]['content'])
        self.assertIn('模型服务暂时不可用',sent[1]['content'])
        self.assertNotIn('问题范围',sent[1]['content'])
        self.assertNotIn('缩小',sent[1]['content'])
        judge.return_value.reply.assert_not_awaited()

    async def test_local_rule_hit_skips_scope_classification(self):
        bot=qqbot.Bot('mock','mock',[],credentials={'LLM_BASE_URL':'http://127.0.0.1:3425/v1','LLM_MODEL':'mock-model'})
        bot.send=AsyncMock()
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.classify_question=AsyncMock(return_value=False)
            judge.return_value.reply=AsyncMock(return_value='规则答案 [1]')
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'local-scope','author':{'user_openid':'u'},
                'content':'规则 424.1 怎么处理'}})
        judge.return_value.classify_question.assert_not_awaited()
        judge.return_value.reply.assert_awaited_once()

    async def test_model_queue_notice_and_reply_sequences(self):
        bot=qqbot.Bot('mock','mock',[],credentials={'LLM_BASE_URL':'http://127.0.0.1:3425/v1','LLM_MODEL':'mock-model'})
        sent=[]; two_notices=asyncio.Event()
        async def send(path,payload):
            sent.append(payload.copy())
            if len(sent)>=2: two_notices.set()
        bot.send=send
        await bot.model_gate.acquire(); await bot.model_gate.acquire()
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.classify_question=AsyncMock(return_value=True)
            judge.return_value.reply=AsyncMock(return_value='规则答案 [1]')
            task=asyncio.create_task(bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'queued','author':{'user_openid':'u'},'content':'规则 424.1 怎么处理'}}))
            await asyncio.wait_for(two_notices.wait(),1)
            bot.model_gate.release(); bot.model_gate.release()
            await asyncio.wait_for(task,2)
        self.assertEqual([x['msg_seq'] for x in sent],[1,2,3])
        self.assertIn('收到，正在查阅资料',sent[0]['content'])
        self.assertIn('加入队列',sent[1]['content'])
        self.assertEqual(sent[2]['content'],'规则答案 [1]')

    async def test_dispatch_sends_safe_fallback_after_reply_exception(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload.copy())
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(side_effect=KeyError('legacy shape'))
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'fallback','author':{'user_openid':'u'},'content':'规则 424.1 怎么处理'}})
        self.assertEqual(len(sent),1)
        self.assertIn('暂时无法处理',sent[0]['content'])

    async def test_media_upload_and_send_payload(self):
        bot=qqbot.Bot('mock','mock',[])
        bot.request=AsyncMock(return_value={'file_info':'mock-file-info'})
        bot.send=AsyncMock()
        await bot.model_gate.acquire(); await bot.model_gate.acquire()
        try:
            await asyncio.wait_for(bot.send_image('/v2/groups/g/messages','https://cdn.invalid/image.png','original-msg',('event','key','id'),2),0.1)
        finally:
            bot.model_gate.release(); bot.model_gate.release()
        self.assertEqual(bot.request.await_args.args[:2],('POST','/v2/groups/g/files'))
        self.assertEqual(bot.request.await_args.kwargs['json'],{'file_type':1,'url':'https://cdn.invalid/image.png','srv_send_msg':False})
        payload=bot.send.await_args.args[1]
        self.assertEqual(payload,{'msg_type':7,'media':{'file_info':'mock-file-info'},'msg_id':'original-msg','msg_seq':2})
    async def test_confirmed_card_continuation_returns_all_cards_and_resumes_question_without_model(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload)
        bot.send=send
        question='男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的'
        bot.pending[('u',)]={'expires':9999999999,'results':[{'title':'格雷福斯 强行突破','code':'RAD-085/167'}],
                             'question':question,'flow':'question'}
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'resume-graves','author':{'user_openid':'u'},'content':'1'}})
            self.assertIn(('u',),bot.pending)
            self.assertEqual(bot.pending[('u',)]['group_name'],'阿狸')
            self.assertTrue(any('阿狸 嫣然狐媚' in button['render_data']['label'] for x in sent for row in x.get('keyboard', {}).get('content', {}).get('rows', []) for button in row['buttons']))
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'resume-ahri','author':{'user_openid':'u'},'content':'1'}})
        text='\n'.join(payload_text(x) for x in sent)
        self.assertIn('格雷福斯 强行突破',text)
        self.assertIn('阿狸 嫣然狐媚',text)
        self.assertIn('我方可以选择优先为',text)
        self.assertNotIn(('u',),bot.pending)
        self.assertRegex(text,r'\[来源\]\(https://riftref\.org/zh/')
        self.assertNotIn('找到多个候选',payload_text(sent[-1]))

    async def test_complete_name_selection_accepts_bot_mention(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload)
        bot.send=send
        bot.pending[('g','m')]={'expires':9999999999,'results':[{'title':'格雷福斯 强行突破','code':'RAD-085/167','text':'卡面文字','source_url':'https://riftref.org/card'}],'question':'查卡 男枪'}
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'named-choice','group_openid':'g','author':{'member_openid':'m'},'content':'@机器人 格雷福斯 强行突破'}})
        self.assertIn('格雷福斯 强行突破',payload_text(sent[0]))

    async def test_search_choice_lines_include_short_source_summaries(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        results=[{'title':'规则 349.1','code':'349.1','text':'这是用于测试搜索候选摘要的规则内容，摘要应展示三十到四十个字符并附上来源信息。','source_url':'https://riftref.org/rules/349.1'},
                 {'title':'规则 349.2','code':'349.2','text':'另一个供测试的规则候选，其摘要应保留足够上下文便于用户选择对应条文。','source_url':'https://riftref.org/rules/349.2'}]
        with patch('qqbot.migrated_search',return_value=results), patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'summary','author':{'user_openid':'u'},'content':'搜索 打出'}})
        buttons=bot.send.await_args.args[1]['keyboard']['content']['rows'][0]['buttons']
        self.assertEqual([button['action']['data'] for button in buttons], ['1', '2'])

    async def test_standalone_number_is_not_treated_as_rule_question(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'orphan','author':{'user_openid':'u'},'content':'1'}})
        self.assertIn('没有待选择',bot.send.await_args.args[1]['content'])

    async def test_expired_selection_number_is_reported_as_expired(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        bot.pending[('u',)]={'expires':0,'results':[{'title':'A'}]}
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'expired','author':{'user_openid':'u'},'content':'1'}})
        self.assertIn('已过期',bot.send.await_args.args[1]['content'])
        self.assertNotIn(('u',),bot.pending)

    async def test_timeout_reply_keeps_event_deduplication(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload)
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(side_effect=TimeoutError())
            event={'t':'C2C_MESSAGE_CREATE','d':{'id':'slow','author':{'user_openid':'u'},'content':'规则 340.1 怎么处理'}}
            await bot.dispatch(event)
            await bot.dispatch(event)
        self.assertEqual(len(sent),1)
        self.assertIn('处理超时',sent[0]['content'])
        self.assertIn(('C2C_MESSAGE_CREATE','u','slow'),bot.seen)

    async def test_selection_expires_and_partitions_by_member(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); bot.send=AsyncMock()
        with patch('qqbot.migrated_search',return_value=[{'title':'A','text':'a','source_url':'x'},{'title':'B','text':'b','source_url':'y'}]), patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'one','group_openid':'g','author':{'member_openid':'m1'},'content':'查卡 x'}})
            self.assertIn(('g','m1'),bot.pending)
            prompt=bot.send.await_args_list[0].args[1]['markdown']['content']
            self.assertIn('点按钮后确认 @机器人并发送',prompt)
            self.assertNotIn('回复编号',prompt)
            await bot.dispatch({'t':'GROUP_AT_MESSAGE_CREATE','d':{'id':'two','group_openid':'g','author':{'member_openid':'m2'},'content':'1'}})
            self.assertIn(('g','m1'),bot.pending)

if __name__=='__main__': unittest.main()
