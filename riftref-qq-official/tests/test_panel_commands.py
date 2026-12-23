import unittest
from unittest.mock import AsyncMock, patch
import qqbot
from tests.test_card_replies import event


class PanelCommandTests(unittest.IsolatedAsyncioTestCase):
    def bot(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.send=AsyncMock()
        return bot

    async def test_panel_commands_and_slash_normalization(self):
        cases=[('查卡金克丝','查卡 金克丝'),('/查卡 金克丝','查卡 金克丝'),('/查卡金克丝','查卡 金克丝'),
               ('搜索眩晕','搜索 眩晕'),('/搜索 424.1','搜索 424.1'),('/帮助','帮助'),('/中文','中文')]
        for scene in ('group','c2c'):
            for i,(command,expected) in enumerate(cases):
                with self.subTest(scene=scene,command=command):
                    b1=self.bot(); b2=self.bot()
                    async def render(card,language): return qqbot.render_card(card,language)
                    with patch('qqbot.secrets.token_hex',return_value='0'*8), patch('qqbot.enrich_card',new=render), patch.object(b1.interactions,'append'), patch.object(b2.interactions,'append'):
                        await b1.dispatch(event(scene,expected,'same'))
                        await b2.dispatch(event(scene,('<@!bot> ' if scene=='group' else '')+command,'same'))
                    self.assertEqual([c.args[1] for c in b1.send.await_args_list],[c.args[1] for c in b2.send.await_args_list])

    async def test_bare_commands_get_usage_without_model(self):
        for scene in ('group','c2c'):
            for word in ('查卡','搜索','/查卡','/搜索'):
                bot=self.bot()
                with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
                    await bot.dispatch(event(scene,('<@!bot> ' if scene=='group' else '')+word,'usage'))
                judge.assert_not_called()
                text=bot.send.await_args.args[1]['content']
                self.assertIn('用法：',text)
                self.assertIn('例如',text)
                if scene=='group': self.assertIn('@机器人',text)

    async def test_natural_question_is_not_converted(self):
        for content in ('查卡牌有什么效果？','查卡金克丝怎么使用？','搜索规则是什么意思？'):
            self.assertEqual(qqbot.normalize_panel_command(content),content)
            bot=self.bot()
            with patch('qqbot.migrated_ambiguous_card_groups',return_value=[]), patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
                judge.return_value.reply=AsyncMock(return_value='mock answer')
                await bot.dispatch(event('c2c',content,'question'))
            if content == '查卡金克丝怎么使用？':
                judge.assert_not_called()
                self.assertIn(('user',), bot.pending)
                titles = {card['title'] for card in bot.pending[('user',)]['results']}
                self.assertEqual(titles, {'金克丝 爆破狂人', '金克丝 反抗者', '暴走萝莉'})
            else:
                self.assertEqual(judge.return_value.reply.await_args.args[0],content)

    async def test_type12_ack_once_and_never_responds(self):
        bot=self.bot()
        bot.request=AsyncMock(return_value={})
        data={'type':12,'scene':'c2c','id':'secret-interaction-id','user_openid':'secret-openid',
              'data':{'resolved':{'button_data':'secret-menu-data'}}}
        ev={'t':'INTERACTION_CREATE','id':'INTERACTION_CREATE:secret-interaction-id','d':data}
        with self.assertLogs('riftref','INFO') as logs:
            await bot.dispatch(ev)
            await bot.dispatch(ev)
        bot.request.assert_awaited_once_with('PUT','/interactions/secret-interaction-id',json={'code':0},retry_errors=False)
        bot.send.assert_not_awaited()
        output='\n'.join(logs.output)
        for secret in ('secret-interaction-id','secret-openid','secret-menu-data'):
            self.assertNotIn(secret,output)

    async def test_type12_ack_failure_logs_only_safe_metadata(self):
        bot=self.bot(); bot.request=AsyncMock(side_effect=RuntimeError('token=secret https://signed.invalid/'))
        ev={'t':'INTERACTION_CREATE','d':{'type':12,'scene':'c2c','id':'i'}}
        with self.assertLogs('riftref','WARNING') as logs: await bot.dispatch(ev)
        self.assertIn('stage=menu-ack',logs.output[0])
        self.assertNotIn('secret',' '.join(logs.output))
        self.assertNotIn('signed.invalid',' '.join(logs.output))
        bot.send.assert_not_awaited()
