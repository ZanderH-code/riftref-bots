import time
import unittest
from unittest.mock import AsyncMock, patch

import qqbot
from tests.test_card_replies import CARD, event


class ButtonGuidanceTests(unittest.IsolatedAsyncioTestCase):
    def bot(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        return bot

    async def send_card(self, bot, scene, card=None, msgid='card'):
        card = card or {**CARD, 'language': '中文', 'image_urls': [CARD['image_url']]}
        key = ('GROUP_AT_MESSAGE_CREATE', 'g', msgid) if scene == 'group' else ('C2C_MESSAGE_CREATE', 'u', msgid)
        with patch.object(bot.interactions, 'append'):
            await bot.send_card('/mock', card, '卡面正文', msgid, key)
        return [call.args[1] for call in bot.send.await_args_list]

    async def test_card_buttons_success_and_keyboard_rejection(self):
        for scene in ('group', 'c2c'):
            with self.subTest(scene=scene):
                bot = self.bot()
                rows = await self.send_card(bot, scene)
                first = rows[0]
                self.assertIn('keyboard', first)
                content = first['markdown']['content']
                self.assertNotIn('切换卡面：发送', content)
                self.assertEqual('点按钮后确认 @机器人并发送' in content, scene == 'group')
                bot = self.bot()
                bot.send.side_effect = [qqbot.QQError(400, 40034127), None]
                rows = await self.send_card(bot, scene)
                self.assertEqual([p['msg_seq'] for p in rows], [1, 2])
                self.assertIn('keyboard', rows[0])
                self.assertNotIn('keyboard', rows[1])
                self.assertIn('切换卡面：发送', rows[1]['markdown']['content'])
                self.assertIn('查卡 英文 TST-001', rows[1]['markdown']['content'])
                self.assertEqual('@机器人' in rows[1]['markdown']['content'], scene == 'group')
                self.assertLessEqual(rows[-1]['msg_seq'], 5 if scene == 'group' else 4)

    async def test_cached_keyboard_and_invalid_code_have_guidance(self):
        for scene in ('group', 'c2c'):
            for invalid in (False, True):
                bot = self.bot()
                card = {**CARD, 'language': '中文', 'image_urls': [CARD['image_url']]}
                if invalid:
                    card['code'] = 'bad/code/!'
                else:
                    bot.keyboard_unavailable_until[scene] = time.monotonic() + 60
                rows = await self.send_card(bot, scene, card)
                self.assertNotIn('keyboard', rows[0])
                self.assertIn('切换卡面：发送', rows[0]['markdown']['content'])
                self.assertEqual('@机器人' in rows[0]['markdown']['content'], scene == 'group')

    async def test_image_transfer_and_richmedia_fallback_guidance(self):
        for scene in ('group', 'c2c'):
            for with_keyboard in (False, True):
                bot = self.bot()
                if not with_keyboard:
                    bot.keyboard_unavailable_until[scene] = time.monotonic() + 60
                bot.send.side_effect = [qqbot.QQError(400, 40034141), None, None]
                bot.materialize_card_images = AsyncMock(side_effect=RuntimeError('no material'))
                bot.upload_rich_card = AsyncMock(return_value='mock-file')
                rows = await self.send_card(bot, scene)
                self.assertEqual([p['msg_seq'] for p in rows], [1, 2, 3])
                self.assertEqual(rows[1]['msg_type'], 2)
                self.assertEqual('keyboard' in rows[1], with_keyboard)
                self.assertEqual('切换卡面：发送' in rows[1]['markdown']['content'], not with_keyboard)
                self.assertEqual(rows[2]['msg_type'], 7)
                self.assertLessEqual(rows[-1]['msg_seq'], 5 if scene == 'group' else 4)

    async def test_image_transfer_plain_fallback_retains_guidance(self):
        bot = self.bot()
        bot.send.side_effect = [qqbot.QQError(400, 40034141), qqbot.QQError(400, 1), None]
        bot.materialize_card_images = AsyncMock(side_effect=RuntimeError('no material'))
        bot.upload_rich_card = AsyncMock(side_effect=RuntimeError('no file'))
        rows = await self.send_card(bot, 'c2c')
        self.assertEqual([p['msg_seq'] for p in rows], [1, 2, 3])
        self.assertEqual(rows[-1]['msg_type'], 0)
        self.assertIn('切换卡面：发送', rows[-1]['content'])

    async def test_imageless_card_has_manual_instruction(self):
        for scene in ('group', 'c2c'):
            bot = self.bot()
            with patch('qqbot.migrated_search', return_value=[{**CARD, 'image_url': None}]), patch.object(bot.interactions, 'append'):
                await bot.dispatch(event(scene, '查卡 测试', 'no-image'))
            text = bot.send.await_args.args[1]['content']
            self.assertIn('查卡 英文 卡号', text)
            self.assertEqual('@机器人' in text, scene == 'group')

    def test_rendered_card_has_no_embedded_instructions(self):
        card = qqbot.migrated_search('card', card_name='OGN-001/298', limit=1)[0]
        text = qqbot.render_card(card, '中文')['text']
        self.assertNotIn('两分钟内回复', text)
        self.assertNotIn('也可随时发送', text)

    async def test_help_success_and_keyboard_fallback(self):
        for scene in ('group', 'c2c'):
            bot = self.bot()
            bot.send.side_effect = [qqbot.QQError(403, 10), None]
            with patch.object(bot.interactions, 'append'):
                await bot.dispatch(event(scene, '帮助', 'help'))
            first, second = [c.args[1] for c in bot.send.await_args_list]
            self.assertIn('keyboard', first)
            self.assertNotIn('查卡 金克丝 爆破狂人', first['markdown']['content'])
            self.assertNotIn('keyboard', second)
            self.assertIn('查卡 金克丝 爆破狂人', second['markdown']['content'])
            self.assertIn('语言切换：查卡后两分钟内', second['markdown']['content'])
            self.assertEqual([first['msg_seq'], second['msg_seq']], [1, 2])
            self.assertEqual('群聊点按钮后请发送并确认 @机器人' in first['markdown']['content'], scene == 'group')
