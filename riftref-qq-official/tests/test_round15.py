import asyncio
import unittest
from unittest.mock import AsyncMock, patch
import qqbot
from tests.test_buttons import CARD, interaction
from tests.test_card_replies import event


class Round15Tests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_distinguishes_ids_and_deduplicates(self):
        for scene in ('group', 'c2c'):
            bot = qqbot.Bot('mock', 'mock', [], credentials={})
            bot.card_button_mode = 'callback'
            bot.request = AsyncMock(return_value={})
            bot.send = AsyncMock()
            ev = interaction('inner-id')
            ev['id'] = 'INTERACTION_CREATE:inner-id'
            if scene == 'c2c': ev['d'].update(scene='c2c', user_openid='private-user')
            with patch('qqbot.migrated_search', return_value=[CARD]), patch('qqbot.enrich_card', new=AsyncMock(return_value={**CARD, 'language':'英文'})), patch.object(bot.interactions, 'append'), self.assertLogs('riftref', 'INFO') as logs:
                await bot.dispatch(ev)
                await bot.dispatch(ev)
            self.assertEqual(bot.request.await_count, 1)
            self.assertEqual(bot.request.await_args.args, ('PUT', '/interactions/inner-id'))
            self.assertEqual(bot.send.await_count, 1)
            payload = bot.send.await_args.args[1]
            self.assertEqual(payload['event_id'], ev['id'])
            self.assertNotIn('msg_id', payload)
            self.assertIn('matches_inner=True', '\n'.join(logs.output))
            self.assertNotIn('inner-id', '\n'.join(logs.output))

    async def test_missing_outer_id_acknowledges_but_never_sends(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.request = AsyncMock(return_value={})
        bot.send = AsyncMock()
        ev = interaction('inner')
        ev.pop('id')
        with self.assertLogs('riftref', 'INFO') as logs:
            await bot.dispatch(ev)
        bot.request.assert_awaited_once()
        bot.send.assert_not_awaited()
        self.assertIn('outer_present=False', '\n'.join(logs.output))

    async def test_command_buttons_and_variant_roundtrip(self):
        for scene in ('group', 'c2c'):
            for code in ('OGN-030/298', 'OGN-030a/298'):
                card = qqbot.migrated_search('card', card_name=code, limit=1)[0]
                bot = qqbot.Bot('mock', 'mock', [], credentials={})
                bot.send = AsyncMock()
                chinese = qqbot.render_card(card, '中文')
                button = qqbot.card_keyboard(chinese, scene=scene)['content']['rows'][0]['buttons'][0]
                action = button['action']
                self.assertEqual(action['type'], 2)
                self.assertEqual(action['permission']['type'], 2)
                self.assertEqual(action['enter'], scene == 'c2c')
                self.assertEqual(action['data'], '查卡 英文 ' + code)
                async def render(c, language): return qqbot.render_card(c, language)
                content = ('<@!mockbot> ' if scene == 'group' else '') + action['data']
                ev = event(scene, content, 'mock-command')
                english = qqbot.render_card(card, '英文')
                with patch('qqbot.enrich_card', new=render), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(ev)
                    await bot.dispatch(ev)
                self.assertEqual(bot.send.await_count, 1)
                payload = bot.send.await_args.args[1]
                self.assertEqual(payload['msg_type'], 2)
                self.assertEqual(payload['msg_id'], 'mock-command')
                self.assertIn(english['image_url'], payload['markdown']['content'])
                self.assertIn('【英文】', payload['markdown']['content'])
                self.assertEqual(payload['keyboard']['content']['rows'][0]['buttons'][0]['action']['data'], '查卡 中文 ' + code)
        buttons = qqbot.card_keyboard({'code':'OGN-030/298','language':'双语'})['content']['rows'][0]['buttons']
        self.assertEqual([b['render_data']['label'] for b in buttons], ['中文','English'])

    async def test_invalid_event_id_codes_do_not_retry(self):
        for code in (40034025, 40034026):
            bot = qqbot.Bot('mock', 'mock', [], credentials={})
            bot.request = AsyncMock(return_value={})
            bot.send = AsyncMock(side_effect=qqbot.QQError(400, code))
            bot.materialize_card_images = AsyncMock(side_effect=lambda card, **kwargs: card)
            ev = interaction('inner')
            ev['id'] = 'INTERACTION_CREATE:inner'
            with patch('qqbot.migrated_search', return_value=[CARD]), patch('qqbot.enrich_card', new=AsyncMock(return_value={**CARD, 'language':'英文'})), self.assertLogs('riftref', 'WARNING') as logs:
                await bot.dispatch(ev)
            self.assertEqual(bot.send.await_count, 1)
            self.assertEqual(len(logs.output), 1)
            self.assertIn(str(code), logs.output[0])

    async def test_token_refresh_does_not_hold_up_valid_token(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.token = 'synthetic'
        bot.expires = qqbot.time.monotonic() + 30
        await bot.token_lock.acquire()
        try:
            self.assertEqual(await asyncio.wait_for(bot.access_token(), 0.1), 'synthetic')
        finally:
            bot.token_lock.release()
