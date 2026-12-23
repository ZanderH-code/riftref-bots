import unittest
from unittest.mock import AsyncMock, patch

import qqbot


class CardMaterialFallbackTests(unittest.IsolatedAsyncioTestCase):
    def bot(self, scene):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info': 'mock-file'})
        if scene == 'group':
            key = ('GROUP_AT_MESSAGE_CREATE', 'group', 'message')
            path = '/v2/groups/group/messages'
        else:
            key = ('C2C_MESSAGE_CREATE', 'user', 'message')
            path = '/v2/users/user/messages'
        return bot, key, path

    def card(self, *, orientation='landscape', language='中文'):
        return {
            'kind': 'Card', 'title': '故障回归卡 / Fallback Card', 'code': 'TST-001',
            'text': '卡文', 'source_url': 'https://example.org/card',
            'image_url': 'https://cdn.playloltcg.com/card.png',
            'image_urls': ['https://cdn.playloltcg.com/card.png'],
            'orientation': orientation, 'language': language,
        }

    async def test_portrait_chinese_skips_material_api(self):
        cases = ((self.card(orientation='portrait'), '#315px #440px'),)
        for card, dimensions in cases:
            bot, key, path = self.bot('group')
            bot.materialize_card_images = AsyncMock(side_effect=AssertionError('material API should not run'))
            with patch.object(bot.interactions, 'append'):
                await bot.send_card(path, card, '卡文', 'message', key)
            bot.materialize_card_images.assert_not_awaited()
            bot.request.assert_not_awaited()
            payload = bot.send.await_args.args[1]
            self.assertEqual(payload['msg_type'], 2)
            self.assertIn(card['image_url'], payload['markdown']['content'])
            self.assertIn(f' {dimensions}](', payload['markdown']['content'])

    async def test_landscape_success_uses_material_reference(self):
        media = 'qqbot-media://image/v1/mock-token'
        for language in ('中文', '英文'):
            bot, key, path = self.bot('c2c')
            card = self.card(language=language)
            bot.materialize_card_images = AsyncMock(return_value={**card, 'image_url': media, 'image_urls': [media]})
            with patch.object(bot.interactions, 'append'):
                await bot.send_card(path, card, '卡文', 'message', key)
            bot.materialize_card_images.assert_awaited_once()
            payload = bot.send.await_args.args[1]
            self.assertEqual(payload['msg_type'], 2)
            self.assertIn(media, payload['markdown']['content'])
            self.assertIn('keyboard', payload)

    async def test_material_failures_keep_markdown_keyboard_for_both_scenes(self):
        cases = (
            ('prepare', RuntimeError('prepare failed')),
            ('prepare', qqbot.QQError(503, 510, message='prepare unavailable')),
            ('put', RuntimeError('PUT https://upload.invalid/signed?token=secret-token failed')),
            ('put', qqbot.QQError(502, 511, message='PUT unavailable')),
            ('complete', RuntimeError('complete failed')),
            ('complete', qqbot.QQError(503, 512, message='complete unavailable')),
        )
        for scene in ('group', 'c2c'):
            for stage, error in cases:
                with self.subTest(scene=scene, stage=stage, error=type(error).__name__):
                    bot, key, path = self.bot(scene)
                    bot.materialize_card_images = AsyncMock(
                        side_effect=qqbot.CardMaterialError(stage, error))
                    with patch.object(bot.interactions, 'append'):
                        await bot.send_card(path, self.card(), '卡文', 'message', key)
                    bot.send.assert_awaited_once()
                    payload = bot.send.await_args.args[1]
                    self.assertEqual(payload['msg_type'], 2)
                    self.assertEqual(payload['msg_seq'], 1)
                    self.assertIn('keyboard', payload)
                    markdown = payload['markdown']['content']
                    self.assertIn(self.card()['image_url'], markdown)
                    self.assertIn('卡图为竖向原图', markdown)
                    self.assertIn(' #315px #440px](', markdown)
                    bot.request.assert_not_awaited()

    async def test_material_stage_logs_redact_presigned_url_and_token(self):
        bot, key, path = self.bot('group')
        signed = 'https://upload.invalid/put?X-Signature=secret-token-fragment'
        error = qqbot.CardMaterialError('put', RuntimeError(f'PUT failed for {signed}'))
        with self.assertLogs('riftref', level='WARNING') as captured:
            bot.log_card_pipeline_error('materialize', error)
        output = '\n'.join(captured.output)
        self.assertIn('stage=put', output)
        self.assertIn('exception=RuntimeError', output)
        self.assertIn('stack=', output)
        self.assertNotIn('upload.invalid', output)
        self.assertNotIn('secret-token-fragment', output)

    async def test_runtime_markdown_send_failure_logs_then_splits(self):
        bot, key, path = self.bot('c2c')
        bot.materialize_card_images = AsyncMock(return_value=self.card())
        async def fail_markdown(send_path, payload):
            if payload['msg_type'] == 2:
                raise RuntimeError('mock send failed')
        bot.send.side_effect = fail_markdown
        with patch.object(bot.interactions, 'append'), patch('qqbot.load_card_image', return_value=b'rotated'), \
             self.assertLogs('riftref', level='WARNING') as captured:
            await bot.send_card(path, self.card(), '卡文', 'message', key)
        output = '\n'.join(captured.output)
        self.assertIn('exception=RuntimeError', output)
        self.assertIn('stage=markdown-send', output)
        self.assertEqual([call.args[1]['msg_type'] for call in bot.send.await_args_list], [2, 0, 7])
