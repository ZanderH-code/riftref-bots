import asyncio
import hashlib
import io
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

import qqbot


class CardMediaTests(unittest.IsolatedAsyncioTestCase):
    def png(self, size):
        output = io.BytesIO()
        Image.new('RGB', size, 'red').save(output, 'PNG')
        return output.getvalue()

    def test_rotation_is_expanded_and_rejects_untrusted_hosts(self):
        source = self.png((2, 5))
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()
            def geturl(self): return 'https://cmsassets.rgpub.io/card.png'
        class Opener:
            def open(self, *args, **kwargs): return Response(source)
        with patch('urllib.request.build_opener', return_value=Opener()):
            result = qqbot.load_card_image('https://cmsassets.rgpub.io/card.png', True)
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.size, (5, 2))
        with self.assertRaises(qqbot.CardMaterialError):
            qqbot.load_card_image('https://attacker.invalid/card.png', True)

    async def test_prepare_upload_complete_and_sliding_cache(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        class Uploaded:
            status = 200
            headers = {'ETag': hashlib.md5(b'image').hexdigest()}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        class Session:
            def put(self, *args, **kwargs): return Uploaded()
        bot.session = Session()
        bot.request = AsyncMock(side_effect=[{'upload_id': 'u', 'presigned_url': 'https://upload.invalid/signed'},
                                               {'image_id': 'i', 'url': 'media-token'}])
        card = {'code': 'C1', 'image_url': 'https://cmsassets.rgpub.io/card.png',
                'image_urls': ['https://cmsassets.rgpub.io/card.png'], 'orientation': 'landscape',
                'language': '中文'}
        with patch('qqbot.load_card_image', return_value=b'image') as loader:
            first = await bot.materialize_card_images(card)
            self.assertEqual(first['image_url'], 'qqbot-media://image/v1/media-token')
            expires = bot.card_media_cache[('C1', card['image_url'])][0]
            second = await bot.materialize_card_images(card)
        loader.assert_called_once_with(card['image_url'], True)
        self.assertEqual(second['image_url'], first['image_url'])
        self.assertGreaterEqual(bot.card_media_cache[('C1', card['image_url'])][0], expires)
        self.assertEqual(bot.request.await_count, 2)

    async def test_bilingual_upload_makes_room_without_evicting_current_media(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        for index in range(100):
            bot.card_media_cache[(f'old-{index}', f'https://cmsassets.rgpub.io/{index}.png')] = (
                9999999999, f'uri-{index}', f'id-{index}')
        class Uploaded:
            status = 200
            headers = {'ETag': hashlib.md5(b'image').hexdigest()}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        class Session:
            def put(self, *args, **kwargs): return Uploaded()
        bot.session = Session()
        calls = []
        async def request(method, path, **kwargs):
            calls.append((method, path))
            if method == 'POST' and path.endswith('/prepare'):
                return {'upload_id': f'u{sum(m == "POST" and p.endswith("/prepare") for m, p in calls)}',
                        'presigned_url': 'https://upload.invalid/signed'}
            if method == 'POST' and path.endswith('/complete'):
                return {'image_id': f'new-{sum(m == "POST" and p.endswith("/complete") for m, p in calls)}',
                        'url': f'token-{sum(m == "POST" and p.endswith("/complete") for m, p in calls)}'}
            return {}
        bot.request = AsyncMock(side_effect=request)
        card = {'code': 'DUAL', 'image_urls': ['https://cmsassets.rgpub.io/a.png', 'https://cmsassets.rgpub.io/b.png'],
                'orientation': 'landscape', 'language': '双语'}
        with patch('qqbot.load_card_image', return_value=b'image'):
            cooked = await bot.materialize_card_images(card)
        deleted = [path for method, path in calls if method == 'DELETE']
        self.assertEqual(deleted, ['/v2/media-images/id-0/delete', '/v2/media-images/id-1/delete'])
        self.assertEqual(cooked['image_urls'], ['qqbot-media://image/v1/token-1', 'qqbot-media://image/v1/token-2'])
        self.assertIn(('DUAL', card['image_urls'][0]), bot.card_media_cache)
        self.assertIn(('DUAL', card['image_urls'][1]), bot.card_media_cache)
        self.assertEqual(len(bot.card_media_cache), 100)

    async def test_quota_failure_lists_deletes_then_retries_prepare(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        calls = []
        async def request(method, path, **kwargs):
            calls.append((method, path))
            if method == 'POST' and path.endswith('/prepare'):
                if sum(1 for m, p in calls if m == 'POST' and p.endswith('/prepare')) == 1:
                    raise qqbot.QQError(400, 400000, message='media quota limit reached')
                return {'upload_id': 'retry-id', 'presigned_url': 'https://upload.invalid/signed'}
            if method == 'GET':
                return {'data': [{'image_id': 'oldest', 'expires_at': '2027-01-01T00:00:00Z'}]}
            return {}
        bot.request = AsyncMock(side_effect=request)
        result = await bot.prepare_card_media({'file_name': 'card.png'}, set())
        self.assertEqual(result['upload_id'], 'retry-id')
        self.assertEqual(calls, [('POST', '/v2/media-images/prepare'),
                                 ('GET', '/v2/media-images'),
                                 ('DELETE', '/v2/media-images/oldest/delete'),
                                 ('POST', '/v2/media-images/prepare')])

    async def test_split_uploads_rotated_binary_as_base64_file_data(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode='split')
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info': 'uploaded'})
        key = ('C2C_MESSAGE_CREATE', 'user', 'message')
        card = {'kind': 'Card', 'code': 'C1', 'title': '中文卡', 'text': '内容',
                'source_url': 'https://example.org/card', 'image_url': 'https://cmsassets.rgpub.io/card.png',
                'image_urls': ['https://cmsassets.rgpub.io/card.png'], 'orientation': 'landscape', 'language': '中文'}
        rotated = self.png((20, 5))
        with patch('qqbot.load_card_image', return_value=rotated) as loader, patch.object(bot.interactions, 'append'):
            await bot.send_card('/v2/users/user/messages', card, '卡片详情', 'message', key)
        upload = bot.request.await_args.kwargs['json']
        self.assertEqual(upload['file_name'], 'card-image.png')
        decoded = __import__('base64').b64decode(upload['file_data'])
        self.assertEqual(decoded, rotated)
        with Image.open(io.BytesIO(decoded)) as result_image:
            self.assertGreater(result_image.width, result_image.height)
        self.assertLessEqual(len(decoded), 5 * 1024 * 1024)
        self.assertEqual([call.args[1]['msg_type'] for call in bot.send.await_args_list], [0, 7])
        loader.assert_called_once_with(card['image_url'], True)

    async def test_cache_evicts_oldest_remote_image_at_one_hundred(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        for index in range(100):
            key = (str(index), 'https://cmsassets.rgpub.io/card.png')
            bot.card_media_cache[key] = (9999999999, 'uri', str(index))
        bot.request = AsyncMock()
        await bot.evict_card_media_cache()
        self.assertEqual(len(bot.card_media_cache), 99)
        self.assertNotIn(('0', 'https://cmsassets.rgpub.io/card.png'), bot.card_media_cache)
        bot.request.assert_awaited_once_with('DELETE', '/v2/media-images/0/delete')

    async def test_failed_upright_conversion_falls_back_with_notice(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode='markdown')
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info': 'uploaded'})
        key = ('C2C_MESSAGE_CREATE', 'user', 'message')
        card = {'kind': 'Card', 'code': 'C1', 'title': '中文卡', 'text': '内容',
                'source_url': 'https://example.org/card', 'image_url': 'https://cmsassets.rgpub.io/card.png',
                'image_urls': ['https://cmsassets.rgpub.io/card.png'], 'orientation': 'landscape', 'language': '中文'}
        with patch('qqbot.load_card_image', side_effect=ValueError('bad image')), patch.object(bot.interactions, 'append'):
            await bot.send_card('/v2/users/user/messages', card, '卡片详情', 'message', key)
        bot.send.assert_awaited_once()
        payload = bot.send.await_args.args[1]
        self.assertEqual(payload['msg_type'], 2)
        self.assertIn('卡图为竖向原图', payload['markdown']['content'])
        self.assertIn(card['image_url'], payload['markdown']['content'])
        self.assertIn('keyboard', payload)
        self.assertIn(' #315px #440px](', payload['markdown']['content'])
        bot.request.assert_not_awaited()

    async def test_material_api_failure_falls_back_to_original_vertical_url(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode='markdown')
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info': 'uploaded'})
        bot.materialize_card_images = AsyncMock(side_effect=RuntimeError('material upload failed'))
        key = ('C2C_MESSAGE_CREATE', 'user', 'message')
        card = {'kind': 'Card', 'code': 'C1', 'title': '中文卡', 'text': '内容',
                'source_url': 'https://example.org/card', 'image_url': 'https://cmsassets.rgpub.io/card.png',
                'image_urls': ['https://cmsassets.rgpub.io/card.png'], 'orientation': 'landscape', 'language': '中文'}
        with patch('qqbot.load_card_image') as load, patch.object(bot.interactions, 'append'):
            await bot.send_card('/v2/users/user/messages', card, '卡片详情', 'message', key)
        load.assert_not_called()
        bot.request.assert_not_awaited()
        bot.send.assert_awaited_once()
        payload = bot.send.await_args.args[1]
        self.assertEqual(payload['msg_type'], 2)
        self.assertIn('卡图为竖向原图', payload['markdown']['content'])
        self.assertIn(card['image_url'], payload['markdown']['content'])
        self.assertIn('keyboard', payload)
        self.assertIn(' #315px #440px](', payload['markdown']['content'])

    async def test_image_processing_runs_off_event_loop_and_failures_propagate(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        card = {'code': 'C1', 'image_url': 'https://cmsassets.rgpub.io/card.png',
                'image_urls': ['https://cmsassets.rgpub.io/card.png'],
                'orientation': 'landscape', 'language': '中文'}
        entered = asyncio.Event()
        def blocked(*args):
            import time
            time.sleep(0.08)
            return b'x' * (qqbot.CARD_IMAGE_LIMIT + 1)
        with patch('qqbot.load_card_image', side_effect=blocked):
            task = asyncio.create_task(bot.materialize_card_images(card))
            await asyncio.sleep(0)
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
