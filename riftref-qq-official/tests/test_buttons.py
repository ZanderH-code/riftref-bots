import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import qqbot
from tests.isolated_log import setUpModule  # noqa: F401


CARD = {'title':'卡', 'code':'OGN-030/298', 'text':'内容', 'language':'中文',
        'source_url':'https://example.org/card', 'image_url':'https://example.org/card.png'}


def interaction(ident='one', member='m', value='lang:en:OGN-030/298'):
    return {'t':'INTERACTION_CREATE','id':ident,'d':{'id':ident,'type':11,'scene':'group',
        'group_openid':'g','group_member_openid':member,
        'data':{'type':11,'resolved':{'button_data':value,'message_id':'msg'}}}}


class ButtonTests(unittest.IsolatedAsyncioTestCase):
    def bot(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.card_button_mode='callback'
        bot.request=AsyncMock(return_value={})
        bot.send=AsyncMock()
        bot.materialize_card_images=AsyncMock(side_effect=lambda card: card)
        return bot

    async def test_button_then_ack_then_event_reply_and_dedup(self):
        bot=self.bot()
        with patch.object(bot.interactions,'append'), patch('qqbot.migrated_search',return_value=[CARD]), \
             patch('qqbot.enrich_card',new=AsyncMock(return_value={**CARD,'language':'英文'})):
            await bot.send_card('/v2/groups/g/messages',CARD,'卡文','m',('GROUP_AT_MESSAGE_CREATE','g','m'))
            button=bot.send.await_args.args[1]['keyboard']['content']['rows'][0]['buttons'][0]
            self.assertEqual(button['action']['data'],'lang:en:OGN-030/298')
            self.assertEqual(button['action']['permission']['type'],2)
            bot.send.reset_mock()
            await bot.dispatch(interaction())
            self.assertEqual(bot.request.await_args.args,('PUT','/interactions/one'))
            self.assertEqual(bot.request.await_args.kwargs['json'],{'code':0})
            payload=bot.send.await_args.args[1]
            self.assertEqual(payload['event_id'],'one')
            self.assertNotIn('msg_id',payload)
            self.assertEqual(payload['keyboard']['content']['rows'][0]['buttons'][0]['action']['data'],'lang:zh:OGN-030/298')
            await bot.dispatch(interaction())
            self.assertEqual(bot.request.await_count,1)
            await bot.dispatch(interaction('two'))
            self.assertEqual(bot.request.await_args.kwargs['json'],{'code':3})
            await bot.dispatch(interaction('frequent',value='lang:zh:OGN-030/298'))
            self.assertEqual(bot.request.await_args.kwargs['json'],{'code':2})
            await bot.dispatch(interaction('three','other'))
            self.assertEqual(bot.request.await_args.kwargs['json'],{'code':0})
            self.assertEqual(bot.send.await_count,2)

    async def test_interaction_accepts_old_timestamp(self):
        bot=self.bot()
        recent=interaction('recent')
        from datetime import datetime, timedelta, timezone
        recent['d']['timestamp']=(datetime.now(timezone.utc)-timedelta(seconds=4)).isoformat()
        with patch('qqbot.migrated_search',return_value=[CARD]), \
             patch('qqbot.enrich_card',new=AsyncMock(return_value=CARD)):
            await bot.dispatch(recent)
        self.assertEqual(bot.request.await_args.kwargs['json'],{'code':0})
        expired=interaction('expired', member='other')
        expired['d']['timestamp']=(datetime.now(timezone.utc)-timedelta(seconds=301)).isoformat()
        with patch('qqbot.migrated_search',return_value=[CARD]), patch('qqbot.enrich_card',new=AsyncMock(return_value=CARD)):
            await bot.dispatch(expired)
        self.assertEqual(bot.request.await_args.kwargs['json'],{'code':0})
        self.assertEqual(bot.send.await_count,2)

    async def test_bilingual_keyboard_has_two_language_buttons(self):
        keyboard=qqbot.card_keyboard({**CARD,'language':'双语'}, mode='callback')
        buttons=keyboard['content']['rows'][0]['buttons']
        self.assertEqual([button['render_data']['label'] for button in buttons],['中文','English'])
        self.assertEqual([button['action']['data'] for button in buttons],
                         ['lang:zh:OGN-030/298','lang:en:OGN-030/298'])

    async def test_bilingual_switch_available_by_button_and_text(self):
        for mode in ('command', 'callback'):
            keyboard = qqbot.card_keyboard(CARD, mode=mode, scene='c2c')
            buttons = keyboard['content']['rows'][0]['buttons']
            self.assertEqual([b['render_data']['label'] for b in buttons], ['English', '双语'])
            self.assertEqual(buttons[1]['action']['data'],
                             'lang:both:OGN-030/298' if mode == 'callback' else '查卡 双语 OGN-030/298')
        bot = self.bot()
        enrich = AsyncMock(return_value={**CARD, 'language': '双语'})
        with patch('qqbot.migrated_search', return_value=[CARD]), patch('qqbot.enrich_card', new=enrich), \
                patch.object(bot.interactions, 'append'):
            await bot.dispatch(interaction(value='lang:both:OGN-030/298'))
        self.assertEqual(enrich.await_args.args[1], '双语')
        self.assertEqual(bot.request.await_args.kwargs['json'], {'code': 0})

    async def test_unknown_valid_card_code_is_rejected_before_ack(self):
        bot=self.bot()
        with patch('qqbot.migrated_search') as search, patch('qqbot.enrich_card',new=AsyncMock()) as enrich:
            await bot.dispatch(interaction(value='lang:en:OGN-999/298'))
        self.assertEqual(bot.request.await_args.kwargs['json'],{'code':1})
        search.assert_not_called()
        enrich.assert_not_awaited()
        bot.send.assert_not_awaited()

    async def test_invalid_and_failed_ack_never_send(self):
        bot=self.bot()
        await bot.dispatch(interaction(value='lang:en:../../bad'))
        self.assertEqual(bot.request.await_args.kwargs['json'],{'code':1})
        bot.request.side_effect=asyncio.TimeoutError()
        await bot.dispatch(interaction('failed'))
        bot.send.assert_not_awaited()

    async def test_keyboard_failure_retries_plain_markdown_and_caches_by_scene(self):
        bot=self.bot()
        async def send(path,payload):
            if 'keyboard' in payload:
                raise qqbot.QQError(400,123)
        bot.send.side_effect=send
        with patch.object(bot.interactions,'append'):
            await bot.send_card('/v2/groups/g/messages',CARD,'卡文','m',('GROUP_AT_MESSAGE_CREATE','g','m'))
            payloads=[c.args[1] for c in bot.send.await_args_list]
            self.assertEqual([p['msg_seq'] for p in payloads],[1,2])
            self.assertNotIn('keyboard',payloads[1])
            bot.send.reset_mock()
            await bot.send_card('/v2/groups/g/messages',CARD,'卡文','n',('GROUP_AT_MESSAGE_CREATE','g','n'))
            self.assertNotIn('keyboard',bot.send.await_args.args[1])
            bot.keyboard_unavailable_until['group']=0
            bot.send.reset_mock()
            await bot.send_card('/v2/groups/g/messages',CARD,'卡文','expired',('GROUP_AT_MESSAGE_CREATE','g','expired'))
            self.assertEqual(bot.send.await_count,2)
            bot.send.reset_mock()
            await bot.send_card('/v2/users/u/messages',CARD,'卡文','p',('C2C_MESSAGE_CREATE','u','p'))
            self.assertEqual(bot.send.await_count,2)

    async def test_c2c_ack_precedes_reply_and_invalid_input(self):
        bot=self.bot()
        calls=[]
        async def request(method,path,**kwargs):
            calls.append(('ack',kwargs['json']))
            return {}
        async def send(path,payload):
            calls.append(('send',payload))
        bot.request.side_effect=request
        bot.send.side_effect=send
        event=interaction('private')
        event['d'].update(scene='c2c',user_openid='u')
        with patch.object(bot.interactions,'append'), patch('qqbot.migrated_search',return_value=[CARD]), \
             patch('qqbot.enrich_card',new=AsyncMock(return_value=CARD)):
            await bot.dispatch(event)
            self.assertEqual([x[0] for x in calls],['ack','send'])
            self.assertEqual(calls[1][1]['event_id'],'private')
            self.assertEqual(calls[1][1]['msg_seq'],1)
            await bot.dispatch(interaction('long',value='lang:en:'+'A'*300))
            self.assertEqual(calls[-1],('ack',{'code':1}))
            await bot.dispatch({**interaction('old'), 'd':{**interaction('old')['d'],'timestamp':'2000-01-01T00:00:00Z','group_member_openid':'other'}})
            self.assertEqual(calls[-2],('ack',{'code':0}))

    async def test_send_failure_does_not_repeat_interaction(self):
        bot=self.bot()
        bot.send.side_effect=qqbot.QQError(400,10)
        with patch.object(bot.interactions,'append'), patch('qqbot.migrated_search',return_value=[CARD]), \
             patch('qqbot.enrich_card',new=AsyncMock(return_value=CARD)):
            await bot.dispatch(interaction())
            await bot.dispatch(interaction())
        self.assertEqual(bot.request.await_count,1)

    async def test_interaction_ack_accepts_empty_and_non_json_2xx_for_group_and_c2c(self):
        from urllib.parse import urlsplit

        responses = [
            (200, {'Content-Type': 'application/json'}, ''),
            (200, {'Content-Type': 'text/plain'}, '{}'),
            (200, {'Content-Type': 'application/json'}, '{}'),
            (204, {'Content-Type': 'text/plain'}, ''),
        ]
        for scene in ('group', 'c2c'):
            for index, (status, headers, text) in enumerate(responses):
                with self.subTest(scene=scene, status=status, headers=headers, text=text):
                    bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode='markdown')
                    bot.card_button_mode = 'callback'
                    bot.access_token = AsyncMock(return_value='mock-access')
                    bot.send = AsyncMock()
                    calls = []

                    class Response:
                        def __init__(self):
                            self.status = status
                            self.headers = headers
                        async def __aenter__(self): return self
                        async def __aexit__(self, *args): pass
                        async def json(self): raise ValueError('no JSON body')
                        async def text(self): return text
                        async def read(self): return text.encode()

                    class Session:
                        def request(self, method, url, **kwargs):
                            calls.append((method, urlsplit(url).path, kwargs))
                            return Response()
                    bot.session = Session()
                    event_id = f'{scene}-{index}'
                    event_data = {'id': event_id, 'type': 11, 'scene': scene,
                        'data': {'type': 11, 'resolved': {
                            'button_data': 'lang:en:OGN-030/298', 'message_id': 'source-message'}}}
                    if scene == 'group':
                        event_data.update(group_openid='group-target', group_member_openid='member')
                    else:
                        event_data.update(user_openid='user-target')
                    with patch('qqbot.migrated_search', return_value=[CARD]), \
                         patch('qqbot.enrich_card', new=AsyncMock(return_value={**CARD, 'language': '英文'})), \
                         patch.object(bot.interactions, 'append'):
                        await bot.dispatch({'t': 'INTERACTION_CREATE', 'id':event_id, 'd': event_data})
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][0:2], ('PUT', f'/interactions/{event_id}'))
                    self.assertEqual(calls[0][2]['json'], {'code': 0})
                    self.assertEqual(bot.send.await_count, 1)
                    path, payload = bot.send.await_args.args
                    expected_target = 'group-target' if scene == 'group' else 'user-target'
                    self.assertEqual(path, f'/v2/{"groups" if scene == "group" else "users"}/{expected_target}/messages')
                    self.assertEqual(payload['msg_type'], 2)
                    self.assertEqual(payload['event_id'], event_id)
                    self.assertNotIn('msg_id', payload)
                    self.assertEqual(payload['msg_seq'], 1)
                    buttons = payload['keyboard']['content']['rows'][0]['buttons']
                    self.assertEqual([button['render_data']['label'] for button in buttons], ['中文', '双语'])
                    self.assertEqual(buttons[0]['action']['data'], 'lang:zh:OGN-030/298')
                    self.assertEqual(buttons[1]['action']['data'], 'lang:both:OGN-030/298')

    async def test_failed_interaction_ack_attempts_one_passive_reply_and_logs_safely(self):
        from urllib.parse import urlsplit
        bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode='markdown')
        bot.access_token = AsyncMock(return_value='mock-access')
        bot.send = AsyncMock()
        response_body = {'code': 987, 'message': 'Authorization: Bearer dummy-token https://signed.invalid/?token=dummy'}
        class Response:
            status = 403
            headers = {'Content-Type': 'application/json'}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def json(self): return response_body
            async def text(self): return str(response_body)
        calls = []
        class Session:
            def request(self, method, url, **kwargs):
                calls.append((method, urlsplit(url).path))
                return Response()
        bot.session = Session()
        with patch('qqbot.migrated_search', return_value=[CARD]), \
             patch('qqbot.enrich_card', new=AsyncMock(return_value={**CARD, 'language': '英文'})), \
             patch.object(bot.interactions, 'append'), self.assertLogs('riftref', level='WARNING') as logs:
            await bot.dispatch(interaction('ack-failed'))
        self.assertEqual(calls, [('PUT', '/interactions/ack-failed')])
        self.assertEqual(bot.send.await_count, 1)
        self.assertEqual(bot.send.await_args.args[1]['event_id'], 'ack-failed')
        self.assertEqual(bot.send.await_args.args[1]['msg_seq'], 1)
        joined = '\n'.join(logs.output)
        self.assertIn('stage=interaction-ack', joined)
        self.assertIn('status=403', joined)
        self.assertIn('code=987', joined)
        self.assertIn('exception=QQError', joined)
        self.assertNotIn('dummy-token', joined)
        self.assertNotIn('signed.invalid', joined)

    async def test_gateway_denied_interaction_intent_falls_back_once(self):
        bot=self.bot()
        bot.access_token=AsyncMock(return_value='token')
        bot.request.return_value={'url':'wss://example.invalid'}
        class WS:
            close_code=4014
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
            async def receive_json(self,timeout): return {'op':10,'d':{'heartbeat_interval':60000}}
            async def send_json(self,payload): self.identify=payload
            def __aiter__(self): return self
            async def __anext__(self): raise StopAsyncIteration
        ws=WS()
        class Session:
            def ws_connect(self,*args,**kwargs): return ws
        bot.session=Session()
        await bot.connection()
        self.assertEqual(ws.identify['d']['intents'],(1<<25)|(1<<26))
        self.assertEqual(bot.intents,1<<25)
        with self.assertRaises(qqbot.FatalGatewayError):
            await bot.connection()
        self.assertEqual(ws.identify['d']['intents'],1<<25)

    async def test_split_sends_two_images_within_budget(self):
        bot=self.bot()
        bot.card_reply_mode='split'
        bot.request.return_value={'file_info':'file'}
        with patch.object(bot.interactions,'append'):
            await bot.send_card('/v2/users/u/messages',{**CARD,'image_urls':[CARD['image_url'],'https://example.org/en.png']},'卡文','m',('C2C_MESSAGE_CREATE','u','m'))
        payloads=[c.args[1] for c in bot.send.await_args_list]
        self.assertEqual([p['msg_type'] for p in payloads],[0,7,7])
        self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3])
