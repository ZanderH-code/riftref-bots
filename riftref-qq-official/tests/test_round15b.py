import hashlib
import io
import unittest
from email.message import Message
from unittest.mock import AsyncMock, patch
from PIL import Image
import qqbot

CARD = {'kind':'Card', 'title':'Test Card', 'code':'OGN-001/298', 'text':'English card text',
        'language':'英文', 'orientation':'portrait', 'source_url':'https://example.org/card',
        'image_url':'https://cmsassets.rgpub.io/card.png?accountingTag=RB'}

class Round15bTests(unittest.IsolatedAsyncioTestCase):
    def make_bot(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.send=AsyncMock()
        return bot

    async def test_material_upload_retry_and_cache_all_scenes(self):
        for scene in ('GROUP', 'C2C'):
            for interaction in (False, True):
                with self.subTest(scene=scene, interaction=interaction):
                    bot=self.make_bot()
                    key=(scene+('_INTERACTION' if interaction else '_MESSAGE_CREATE'),'mock-target','mock-event')
                    path='/v2/'+('groups' if scene=='GROUP' else 'users')+'/mock/messages'
                    calls=[]
                    async def send(path,payload):
                        calls.append(payload.copy())
                        if len(calls) in (1,3): raise qqbot.QQError(400,40034141)
                    bot.send=send
                    class Uploaded:
                        status=200
                        headers={'ETag':hashlib.md5(b'mock-image').hexdigest()}
                        async def __aenter__(self): return self
                        async def __aexit__(self,*args): pass
                    class Session:
                        def put(self,*args,**kwargs): return Uploaded()
                    bot.session=Session()
                    bot.request=AsyncMock(side_effect=[{'upload_id':'u','presigned_url':'https://upload.invalid/signed'},
                                                       {'image_id':'i','url':'synthetic-media'}])
                    with patch('qqbot.load_card_image',return_value=b'mock-image') as loader, patch.object(bot.interactions,'append'):
                        await bot.send_card(path,CARD,'English card text','mock-event',key,single_attempt=interaction)
                        key2=(key[0],key[1],'mock-event-2')
                        await bot.send_card(path,{**CARD,'code':'OGN-002/298'},'English card text','mock-event-2',key2,single_attempt=interaction)
                    self.assertEqual([p['msg_seq'] for p in calls],[1,2,1,2])
                    self.assertEqual(bot.request.await_count,2)
                    self.assertEqual(loader.call_count,1)
                    for first,retry in ((calls[0],calls[1]),(calls[2],calls[3])):
                        self.assertEqual(first['keyboard'],retry['keyboard'])
                        self.assertIn('qqbot-media://image/v1/synthetic-media',retry['markdown']['content'])
                        self.assertEqual(retry['event_id' if interaction else 'msg_id'],first['event_id' if interaction else 'msg_id'])

    async def test_material_failure_text_then_plain_and_event_errors(self):
        for scene in ('GROUP','C2C'):
            for interaction in (False,True):
                bot=self.make_bot()
                key=(scene+('_INTERACTION' if interaction else '_MESSAGE_CREATE'),'target','id')
                bot.send=AsyncMock(side_effect=[qqbot.QQError(400,40034004),qqbot.QQError(400,7),None])
                bot.materialize_card_images=AsyncMock(side_effect=RuntimeError('https://signed.invalid/?token=private'))
                with patch.object(bot.interactions,'append'), self.assertLogs('riftref','WARNING') as logs:
                    await bot.send_card('/mock',CARD,'English card text','id',key,single_attempt=interaction)
                payloads=[c.args[1] for c in bot.send.await_args_list]
                self.assertEqual([p['msg_type'] for p in payloads],[2,2,0])
                self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3])
                self.assertIn('卡图暂无法显示',payloads[1]['markdown']['content'])
                self.assertIn('keyboard',payloads[1])
                self.assertIn('English card text',payloads[2]['content'])
                self.assertNotIn('signed.invalid',' '.join(logs.output))
                self.assertNotIn('private',' '.join(logs.output))
                bot=self.make_bot()
                bot.send=AsyncMock(side_effect=qqbot.QQError(400,40034025))
                with self.assertRaises(qqbot.QQError):
                    await bot.send_card('/mock',CARD,'text','id',key,single_attempt=True)
                self.assertEqual(bot.send.await_count,1)
                bot=self.make_bot()
                bot.send=AsyncMock(side_effect=qqbot.QQError(400,40034025))
                with self.assertLogs('riftref','WARNING'):
                    await bot.send_card('/mock',CARD,'text','id',key,single_attempt=False)
                self.assertEqual(bot.send.await_count,1)

    async def test_successful_material_but_rejected_retries_stay_within_three(self):
        bot=self.make_bot()
        bot.send=AsyncMock(side_effect=[qqbot.QQError(400,40034141),qqbot.QQError(400,42),qqbot.QQError(400,43)])
        media='qqbot-media://image/v1/mockmedia'
        bot.materialize_card_images=AsyncMock(return_value={**CARD,'image_url':media})
        with self.assertLogs('riftref','WARNING'):
            await bot.send_card('/mock',CARD,'text','id',('GROUP_INTERACTION','t','id'),single_attempt=True)
        self.assertEqual(bot.send.await_count,3)
        self.assertEqual([c.args[1]['msg_type'] for c in bot.send.await_args_list],[2,2,2])

    def test_strict_download_host_type_and_size(self):
        data=io.BytesIO(); Image.new('RGB',(2,2),'red').save(data,'PNG'); png=data.getvalue()
        class Response(io.BytesIO):
            def __init__(self, body, typ):
                super().__init__(body); self.headers=Message(); self.headers['Content-Type']=typ
            def __enter__(self): return self
            def __exit__(self,*args): self.close()
            def geturl(self): return CARD['image_url']
        class Opener:
            def __init__(self,body,typ): self.body=body; self.typ=typ
            def open(self,*args,**kwargs): return Response(self.body,self.typ)
        for body, typ, valid in ((png,'image/png',True),(png,'text/plain',False),(b'x'*(qqbot.CARD_IMAGE_LIMIT+1),'image/png',False)):
            with patch('urllib.request.build_opener',return_value=Opener(body,typ)):
                if valid: self.assertTrue(qqbot.load_card_image(CARD['image_url'],False,True))
                else:
                    with self.assertRaises(qqbot.CardMaterialError): qqbot.load_card_image(CARD['image_url'],False,True)
        with self.assertRaises(qqbot.CardMaterialError): qqbot.load_card_image('https://untrusted.invalid/x',False,True)
