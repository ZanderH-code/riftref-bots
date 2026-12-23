import unittest
from unittest.mock import AsyncMock, patch
import qqbot
from tests.test_card_replies import event


class HelpMenuTests(unittest.IsolatedAsyncioTestCase):
    def bot(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.send=AsyncMock()
        return bot

    async def test_menu_structure_and_old_keywords(self):
        keywords=('帮助','/help','help','你好','您好','在吗','在么','hi','hello','嗨','哈喽')
        for scene in ('group','c2c'):
            bot=self.bot()
            with patch.object(bot.interactions,'append'):
                for i,word in enumerate(keywords):
                    await bot.dispatch(event(scene,word,'help-'+str(i)))
            self.assertEqual(bot.send.await_count,len(keywords))
            payload=bot.send.await_args.args[1]
            self.assertEqual(payload['msg_type'],2)
            self.assertNotIn('查卡 金克丝 爆破狂人',payload['markdown']['content'])
            self.assertNotIn('语言切换',payload['markdown']['content'])
            self.assertNotIn('语言切换',payload['markdown']['content'])
            if scene == 'group': self.assertIn('点按钮后请发送',payload['markdown']['content'])
            else: self.assertNotIn('@机器人',payload['markdown']['content'])
            rows=payload['keyboard']['content']['rows']
            self.assertLessEqual(len(rows),5)
            ids=set()
            for row in rows:
                self.assertLessEqual(len(row['buttons']),5)
                for button in row['buttons']:
                    self.assertNotIn(button['id'],ids); ids.add(button['id'])
                    self.assertLessEqual(len(button['render_data']['label']),10)
                    action=button['action']
                    self.assertEqual((action['type'],action['permission']['type']),(2,2))
                    self.assertEqual(action['enter'],scene=='c2c' and action['data'] not in ('查卡 ','搜索 '))
                    self.assertFalse(action['reply'])
                    self.assertLessEqual(len(action['data'].encode()),200)
                    self.assertNotIn('openid',action['data'])

    async def test_keyboard_rejection_retries_without_then_plain_and_scopes_cache(self):
        for scene in ('group','c2c'):
            bot=self.bot()
            bot.send.side_effect=[qqbot.QQError(400,100,message='secret-token'),qqbot.QQError(400,101,message='https://signed.invalid/?token=secret'),None]
            with patch.object(bot.interactions,'append'), self.assertLogs('riftref','WARNING') as logs:
                await bot.dispatch(event(scene,'帮助','h'))
            payloads=[c.args[1] for c in bot.send.await_args_list]
            self.assertEqual([p['msg_type'] for p in payloads],[2,2,0])
            self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3])
            self.assertIn('keyboard',payloads[0]); self.assertNotIn('keyboard',payloads[1])
            self.assertIn('查卡 金克丝 爆破狂人',payloads[1]['markdown']['content'])
            self.assertIn('语言切换：查卡后两分钟内',payloads[1]['markdown']['content'])
            for text in ('查卡 金克丝 爆破狂人','查卡 OGN-030/298','搜索 424.1','搜索 眩晕','眩晕的单位能移动吗','中文','英文','双语'):
                self.assertIn(text,payloads[2]['content'])
            for secret in ('secret-token','signed.invalid'):
                self.assertNotIn(secret,' '.join(logs.output))
        bot=self.bot()
        bot.send.side_effect=[qqbot.QQError(400,1),None,None,None]
        with patch.object(bot.interactions,'append'):
            await bot.dispatch(event('group','帮助','first'))
            await bot.dispatch(event('group','帮助','second'))
            await bot.dispatch(event('c2c','帮助','third'))
        payloads=[c.args[1] for c in bot.send.await_args_list]
        self.assertNotIn('keyboard',payloads[2])
        self.assertIn('keyboard',payloads[3])

    async def test_all_button_commands_match_direct_message_and_language_prompt(self):
        for scene in ('group','c2c'):
            buttons=[b for row in qqbot.help_keyboard(scene)['content']['rows'] for b in row['buttons']]
            for button in buttons:
                command=button['action']['data']
                if command=='查卡 ': command+='OGN-030/298'
                if command=='搜索 ': command+='424.1'
                with self.subTest(scene=scene,command=command):
                    direct=self.bot(); clicked=self.bot()
                    async def render(card, language): return qqbot.render_card(card,language)
                    with patch('qqbot.secrets.token_hex',return_value='0'*8), patch('qqbot.enrich_card',new=render), patch.object(direct.interactions,'append'), patch.object(clicked.interactions,'append'):
                        await direct.dispatch(event(scene,command,'same-message'))
                        await clicked.dispatch(event(scene,('<@!mockbot> ' if scene=='group' else '')+command,'same-message'))
                    self.assertEqual([c.args[1] for c in direct.send.await_args_list],
                                     [c.args[1] for c in clicked.send.await_args_list])
                    if command in ('中文','英文','双语'):
                        self.assertIn('No card is available' if command == '英文' else '没有可切换',clicked.send.await_args.args[1]['content'])

    async def test_duplicate_help_event_sends_once(self):
        bot=self.bot()
        with patch.object(bot.interactions,'append'):
            await bot.dispatch(event('group','帮助','same'))
            await bot.dispatch(event('group','帮助','same'))
        bot.send.assert_awaited_once()
