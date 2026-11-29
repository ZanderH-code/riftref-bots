import base64
import unittest
from unittest.mock import AsyncMock, patch
import qqbot
from tests.test_round15b import CARD


class Round16Tests(unittest.IsolatedAsyncioTestCase):
    async def test_each_material_stage_uses_scoped_richmedia_and_preserves_text(self):
        for stage in ('download','prepare','put','complete'):
            for scene in ('GROUP','C2C'):
                for interaction in (False,True):
                    with self.subTest(stage=stage,scene=scene,interaction=interaction):
                        bot=qqbot.Bot('mock','mock',[],credentials={})
                        typ=scene+('_INTERACTION' if interaction else '_MESSAGE_CREATE')
                        key=(typ,'secret-openid','event')
                        path='/v2/'+('groups' if scene=='GROUP' else 'users')+'/secret-openid/messages'
                        error=qqbot.CardMaterialError(stage,qqbot.QQError(503,991,message='secret-token https://signed.invalid/a?sig=private'))
                        bot.materialize_card_images=AsyncMock(side_effect=error)
                        bot.request=AsyncMock(return_value={'file_info':'secret-file','ttl':60})
                        bot.send=AsyncMock(side_effect=[qqbot.QQError(400,40034141),None,None])
                        with patch('qqbot.load_card_image',return_value=b'fake-image'), patch.object(bot.interactions,'append'), self.assertLogs('riftref','INFO') as logs:
                            await bot.send_card(path,CARD,'Test Card OGN-001/298 English card text 来源 https://example.org/card','event',key,single_attempt=interaction)
                        payloads=[c.args[1] for c in bot.send.await_args_list]
                        self.assertEqual([p['msg_type'] for p in payloads],[2,2,7])
                        self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3])
                        text=payloads[1]['markdown']['content']
                        for word in ('Test Card','OGN-001/298','English card text','https://example.org/card','卡图见下条'):
                            self.assertIn(word,text)
                        self.assertIn('keyboard',payloads[1])
                        self.assertNotIn('![',text)
                        self.assertEqual(payloads[2]['media']['file_info'],'secret-file')
                        self.assertEqual(payloads[2]['event_id' if interaction else 'msg_id'],'event')
                        upload=bot.request.await_args.kwargs['json']
                        self.assertEqual(base64.b64decode(upload['file_data']),b'fake-image')
                        self.assertEqual(upload['file_type'],1)
                        self.assertFalse(upload['srv_send_msg'])
                        output='\n'.join(logs.output)
                        self.assertIn('material_stage='+stage,output)
                        self.assertIn('status=503',output)
                        self.assertIn('code=991',output)
                        self.assertIn('elapsed_ms=',output)
                        for secret in ('secret-openid','secret-token','signed.invalid','secret-file','private'):
                            self.assertNotIn(secret,output)

    async def test_rich_upload_failure_sends_text_notice(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.materialize_card_images=AsyncMock(side_effect=qqbot.CardMaterialError('prepare',RuntimeError('private')))
        bot.request=AsyncMock(side_effect=qqbot.QQError(403,999))
        bot.send=AsyncMock(side_effect=[qqbot.QQError(400,40034141),None])
        with patch('qqbot.load_card_image',return_value=b'image'), patch.object(bot.interactions,'append'), self.assertLogs('riftref','WARNING') as logs:
            await bot.send_card('/v2/users/u/messages',CARD,'text','event',('C2C_INTERACTION','u','event'),single_attempt=True)
        self.assertEqual([c.args[1]['msg_type'] for c in bot.send.await_args_list],[2,2])
        self.assertIn('卡图暂无法显示',bot.send.await_args.args[1]['markdown']['content'])
        self.assertIn('stage=richmedia-upload', '\n'.join(logs.output))

    async def test_rich_send_failure_is_logged_once(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.materialize_card_images=AsyncMock(side_effect=qqbot.CardMaterialError('put',RuntimeError('private')))
        bot.request=AsyncMock(return_value={'file_info':'safe-info','ttl':60})
        bot.send=AsyncMock(side_effect=[qqbot.QQError(400,40034141),None,qqbot.QQError(400,412)])
        with patch('qqbot.load_card_image',return_value=b'image'), patch.object(bot.interactions,'append'), self.assertLogs('riftref','WARNING') as logs:
            await bot.send_card('/v2/users/u/messages',CARD,'text','event',('C2C_INTERACTION','u','event'),single_attempt=True)
        self.assertEqual([c.args[1]['msg_type'] for c in bot.send.await_args_list],[2,2,7])
        self.assertIn('stage=richmedia-send success=false status=400 code=412', '\n'.join(logs.output))

    async def test_rich_cache_never_crosses_scene_or_target_and_expires(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.request=AsyncMock(return_value={'file_info':'info','ttl':60})
        with patch('qqbot.load_card_image',return_value=b'image') as load:
            for key in [('GROUP_INTERACTION','a','1'),('GROUP_MESSAGE_CREATE','a','2'),('GROUP_INTERACTION','b','3'),('C2C_INTERACTION','a','4')]:
                await bot.upload_rich_card('/v2/groups/x/messages',key,CARD,CARD['image_url'])
            self.assertEqual(bot.request.await_count,3)
            self.assertEqual(load.call_count,3)
            cache_key=('group','a',CARD['image_url'])
            bot.richmedia_cache[cache_key]=(0,'stale')
            await bot.upload_rich_card('/v2/groups/x/messages',('GROUP_INTERACTION','a','5'),CARD,CARD['image_url'])
            self.assertEqual(bot.request.await_count,4)

    async def test_put_error_records_only_safe_xml_code(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.request=AsyncMock(return_value={'upload_id':'secret-upload','presigned_url':'https://signed.invalid/?token=private'})
        class Content:
            async def read(self,n): return b'<Error><Code>AccessDenied</Code><Message>secret-token</Message></Error>'
        class Response:
            status=403; content=Content()
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
        class Session:
            def put(self,*args,**kwargs): return Response()
        bot.session=Session()
        with patch('qqbot.load_card_image',return_value=b'image'), self.assertLogs('riftref','WARNING') as logs:
            with self.assertRaises(qqbot.CardMaterialError) as caught:
                await bot.materialize_card_images(CARD,force=True,scope=('group','target'))
        self.assertEqual((caught.exception.stage,caught.exception.status,caught.exception.storage_code),('put',403,'AccessDenied'))
        text='\n'.join(logs.output)
        self.assertIn('storage_code=AccessDenied',text)
        for value in ('secret-token','secret-upload','signed.invalid','private'):
            self.assertNotIn(value,text)
