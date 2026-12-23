import unittest
from unittest.mock import AsyncMock, Mock, patch

import qqbot


IMAGE = 'https://example.org/cards/test.png'
CARD = {
    'kind': 'Card', 'title': '测试 *卡*', 'code': 'TST-001',
    'text': '效果 [强化] _一次_', 'source_url': 'https://example.org/card',
    'image_url': IMAGE,
}


def event(chat, content, msgid='message'):
    if chat == 'group':
        return {'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {
            'id': msgid, 'group_openid': 'group',
            'author': {'member_openid': 'member'}, 'content': content}}
    return {'t': 'C2C_MESSAGE_CREATE', 'd': {
        'id': msgid, 'author': {'user_openid': 'user'}, 'content': content}}


def message_path(chat):
    return '/v2/groups/group/messages' if chat == 'group' else '/v2/users/user/messages'


class CardReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch('qqbot.card_keyboard', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        media = patch.object(qqbot.Bot, 'materialize_card_images', new=AsyncMock(side_effect=lambda card: card))
        media.start()
        self.addCleanup(media.stop)

    def bot(self, mode='markdown'):
        bot = qqbot.Bot('mock', 'mock', [], credentials={}, card_reply_mode=mode)
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info': 'uploaded-image'})
        return bot

    def assert_markdown_card(self, bot, chat, msgid='message'):
        bot.send.assert_awaited_once()
        path, payload = bot.send.await_args.args
        self.assertEqual(path, message_path(chat))
        self.assertEqual(payload['msg_type'], 2)
        self.assertEqual((payload['msg_id'], payload['msg_seq']), (msgid, 1))
        self.assertNotIn('content', payload)
        self.assertNotIn('media', payload)
        markdown = payload['markdown']
        self.assertIs(markdown['force_verify_image_resource'], True)
        text = markdown['content']
        self.assertIn('测试', text)
        self.assertIn(r'\*卡\*', text)
        self.assertIn('[强化]', text)
        self.assertIn(r'\_一次\_', text)
        self.assertIn(IMAGE, text)
        self.assertRegex(text, r'!\[[^\]]*\]\(')
        bot.request.assert_not_awaited()

    async def test_direct_card_group_and_c2c(self):
        for chat in ('group', 'c2c'):
            with self.subTest(chat=chat):
                bot = self.bot()
                with patch('qqbot.migrated_search', return_value=[CARD]), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(event(chat, '查卡 测试'))
                self.assert_markdown_card(bot, chat)

    async def test_choice_card_group_and_c2c(self):
        for chat in ('group', 'c2c'):
            with self.subTest(chat=chat):
                bot = self.bot()
                other = {**CARD, 'title': '另一张卡', 'code': 'TST-002'}
                with patch('qqbot.migrated_search', return_value=[CARD, other]), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(event(chat, '查卡 测试', 'query'))
                    bot.send.reset_mock()
                    await bot.dispatch(event(chat, '1', 'choice'))
                self.assert_markdown_card(bot, chat, 'choice')

    async def test_single_card_search_result(self):
        bot = self.bot()
        def search(kind, **kwargs):
            return [CARD] if kind == 'site_index' else []
        with patch('qqbot.migrated_search', side_effect=search), patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('c2c', '搜索 独特测试卡'))
        self.assert_markdown_card(bot, 'c2c')

    async def test_rejected_markdown_falls_back_to_text_then_uploaded_image(self):
        for chat in ('group', 'c2c'):
            for code in (304036, 40034127, 40034011, 22006, 340069, 40054010, None):
                with self.subTest(chat=chat, code=code):
                    bot = self.bot()
                    calls = []
                    async def send(path, payload):
                        calls.append(('send', path, payload.copy()))
                        if payload['msg_type'] == 2:
                            raise qqbot.QQError(500 if code is None else 400, code)
                    async def request(method, path, **kwargs):
                        calls.append(('request', path, kwargs['json']))
                        return {'file_info': 'uploaded-image'}
                    bot.send.side_effect = send
                    bot.request.side_effect = request
                    with patch('qqbot.migrated_search', return_value=[CARD]), patch.object(bot.interactions, 'append'):
                        await bot.dispatch(event(chat, '查卡 测试'))
                    self.assertEqual([call[0] for call in calls], ['send', 'send', 'request', 'send'])
                    attempted, text, upload, media = calls
                    self.assertEqual(attempted[2]['msg_type'], 2)
                    self.assertEqual(text[2]['msg_type'], 0)
                    self.assertIn('测试', text[2]['content'])
                    self.assertEqual(upload[1], message_path(chat).replace('/messages', '/files'))
                    self.assertEqual(upload[2], {'file_type': 1, 'url': IMAGE, 'srv_send_msg': False})
                    self.assertEqual(media[2]['msg_type'], 7)
                    self.assertEqual(media[2]['media']['file_info'], 'uploaded-image')
                    payloads = [attempted[2], text[2], media[2]]
                    self.assertTrue(all(p['msg_id'] == 'message' for p in payloads))
                    seq = [p['msg_seq'] for p in payloads]
                    self.assertEqual(seq, sorted(set(seq)))
                    self.assertLessEqual(max(seq), 5 if chat=='group' else 4)

    async def test_line_start_and_inline_markdown_characters_are_escaped(self):
        card={**CARD,'text':'*法术 —\n# 标题\n- 项目\n[对象] `文字` _效果_'}
        bot=self.bot()
        with patch('qqbot.migrated_search',return_value=[card]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('c2c','查卡 测试'))
        text=bot.send.await_args.args[1]['markdown']['content']
        for fragment in ('*法术',r'\# 标题',r'\- 项目','[对象]',r'\`文字\`',r'\_效果\_'):
            self.assertIn(fragment,text)

    async def test_tuwen_failure_uses_split_and_increments_sequence(self):
        bot=self.bot('tuwen')
        async def send(path,payload):
            if payload['msg_type']==8: raise qqbot.QQError(403,40034127,message='permission denied')
        bot.send.side_effect=send
        with patch('qqbot.migrated_search',return_value=[CARD]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('c2c','查卡 测试'))
        payloads=[call.args[1] for call in bot.send.await_args_list]
        self.assertEqual([p['msg_type'] for p in payloads],[8,0,7])
        self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3])

    async def test_permission_cache_is_scoped_by_scene_and_expires(self):
        import time
        bot=self.bot()
        async def send(path,payload):
            if payload['msg_type']==2: raise qqbot.QQError(403,304036,message='permission')
        bot.send.side_effect=send
        with patch('qqbot.migrated_search',return_value=[CARD]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('c2c','查卡 测试','first'))
            bot.send.reset_mock()
            await bot.dispatch(event('c2c','查卡 测试','cached'))
            self.assertEqual([c.args[1]['msg_type'] for c in bot.send.await_args_list],[0,7])
            bot.send.reset_mock()
            await bot.dispatch(event('group','查卡 测试','group'))
            self.assertEqual(bot.send.await_args_list[0].args[1]['msg_type'],2)
            bot.card_unavailable_until['c2c']=(time.monotonic()-1,304036)
            bot.send.reset_mock()
            await bot.dispatch(event('c2c','查卡 测试','retry'))
            self.assertEqual(bot.send.await_args_list[0].args[1]['msg_type'],2)

    async def test_fallback_long_card_reserves_image_within_chat_limit(self):
        for chat in ('group','c2c'):
            with self.subTest(chat=chat):
                bot=self.bot()
                async def send(path,payload):
                    if payload['msg_type']==2: raise qqbot.QQError(400,40034011)
                bot.send.side_effect=send
                with patch('qqbot.migrated_search',return_value=[{**CARD,'text':'很长的卡文。'*3000}]), patch.object(bot.interactions,'append'):
                    await bot.dispatch(event(chat,'查卡 测试'))
                payloads=[c.args[1] for c in bot.send.await_args_list]
                seq=[p['msg_seq'] for p in payloads]
                self.assertEqual(seq,sorted(set(seq)))
                self.assertLessEqual(max(seq),5 if chat=='group' else 4)
                self.assertEqual(payloads[-1]['msg_type'],7)
                self.assertTrue(any('内容过长，已截断' in p.get('content','') for p in payloads))

    async def test_card_fallback_follows_already_used_sequence(self):
        for chat in ('group','c2c'):
            with self.subTest(chat=chat):
                bot=self.bot()
                key=('GROUP_AT_MESSAGE_CREATE','group','message') if chat=='group' else ('C2C_MESSAGE_CREATE','user','message')
                bot.sent_parts[key]={1}
                async def send(path,payload):
                    if payload['msg_type']==2: raise qqbot.QQError(400,22006)
                bot.send.side_effect=send
                with patch.object(bot.interactions,'append'):
                    await bot.send_card(message_path(chat),CARD,'卡文','message',key)
                payloads=[c.args[1] for c in bot.send.await_args_list]
                self.assertEqual([p['msg_seq'] for p in payloads],[2,3,4])
                self.assertEqual([p['msg_type'] for p in payloads],[2,0,7])

    async def test_url_rejection_during_split_warns_when_reply_budget_loses_text(self):
        bot=self.bot()
        card={**CARD,'text':'https://example.org/reference\n'+'内容。'*700}
        async def send(path,payload):
            if payload['msg_type']==2: raise qqbot.QQError(400,22006)
            if payload['msg_type']==0 and 'https://' in payload['content']:
                raise qqbot.QQError(400,304023)
        bot.send.side_effect=send
        with patch('qqbot.migrated_search',return_value=[card]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('c2c','查卡 测试'))
        payloads=[c.args[1] for c in bot.send.await_args_list]
        self.assertEqual([p['msg_seq'] for p in payloads],[1,2,3,4])
        self.assertIn('内容过长，已截断',payloads[2]['content'])
        self.assertEqual(payloads[-1]['msg_type'],7)

    async def test_split_mode_sends_text_and_image_without_markdown(self):
        for chat in ('group', 'c2c'):
            with self.subTest(chat=chat):
                bot = self.bot('split')
                with patch('qqbot.migrated_search', return_value=[CARD]), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(event(chat, '查卡 测试'))
                payloads = [call.args[1] for call in bot.send.await_args_list]
                self.assertEqual([p['msg_type'] for p in payloads], [0, 7])
                self.assertEqual([p['msg_seq'] for p in payloads], [1, 2])
                self.assertTrue(all(p['msg_id'] == 'message' for p in payloads))
                bot.request.assert_awaited_once()
                self.assertEqual(bot.request.await_args.args[1], message_path(chat).replace('/messages', '/files'))

    async def test_tuwen_rejects_invalid_source_urls(self):
        for url in ('http://example.org/card','javascript:alert(1)','https://example.org/'+'x'*1024):
            with self.subTest(url=url[:32]):
                bot=self.bot('tuwen')
                with patch('qqbot.migrated_search',return_value=[{**CARD,'source_url':url}]), patch.object(bot.interactions,'append'):
                    await bot.dispatch(event('c2c','查卡 测试'))
                payloads=[c.args[1] for c in bot.send.await_args_list]
                self.assertEqual([p['msg_type'] for p in payloads],[0,7])

    async def test_fallback_log_redacts_tokens_and_records_mode_and_code(self):
        bot=qqbot.Bot('app','test-secret-token',[],credentials={},card_reply_mode='markdown')
        bot.request=AsyncMock(return_value={'file_info':'uploaded-image'})
        async def send(path,payload):
            if payload['msg_type']==2:
                raise qqbot.QQError(400,40034011,message='error test-secret-token Bearer other-token')
        bot.send=AsyncMock(side_effect=send)
        with patch('qqbot.migrated_search',return_value=[CARD]), patch.object(bot.interactions,'append'), self.assertLogs('riftref',level='INFO') as logs:
            await bot.dispatch(event('c2c','查卡 测试'))
        output='\n'.join(logs.output)
        self.assertIn('查卡降级 exception=QQError code=40034011',output)
        self.assertNotIn('test-secret-token',output)
        self.assertNotIn('other-token',output)

    async def test_tuwen_rejects_non_https_image_and_preserves_text(self):
        for image in ('http://example.org/card.png', 'javascript:alert(1)', '//example.org/card.png'):
            with self.subTest(image=image):
                bot = self.bot('tuwen')
                with patch('qqbot.migrated_search', return_value=[{**CARD, 'image_url': image}]), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(event('c2c', '查卡 测试'))
                payloads = [call.args[1] for call in bot.send.await_args_list]
                self.assertTrue(payloads)
                self.assertTrue(all(p['msg_type'] == 0 for p in payloads))
                self.assertIn('测试', ''.join(p['content'] for p in payloads))
                bot.request.assert_not_awaited()

    async def test_long_card_markdown_preserves_complete_card_text(self):
        bot = self.bot()
        long_card = {**CARD, 'text': '内容*' * 1200}
        with patch('qqbot.migrated_search', return_value=[long_card]), patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('c2c', '查卡 测试'))
        bot.send.assert_awaited_once()
        payload = bot.send.await_args.args[1]
        self.assertEqual(payload['msg_type'], 2)
        text = payload['markdown']['content']
        self.assertIn(qqbot.escape_markdown(long_card['text']), text)
        self.assertIn(IMAGE, text)

    async def test_tuwen_truncates_fields_and_uses_https_links(self):
        bot=self.bot('tuwen')
        card={**CARD,'title':'名'*60,'text':'文'*250}
        with patch('qqbot.migrated_search',return_value=[card]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('group','查卡 测试'))
        payload=bot.send.await_args.args[1]
        self.assertEqual(payload['msg_type'],8)
        self.assertEqual(payload['card']['type'],'tuwen')
        content=payload['card']['content']
        self.assertEqual(len(content['title']),50)
        self.assertEqual(len(content['description']),200)
        self.assertEqual(content['url'],card['source_url'])
        self.assertEqual(content['pic_url'],card['image_url'])

    async def test_imageless_card_and_model_reply_are_plain_text(self):
        bot = self.bot()
        with patch('qqbot.migrated_search', return_value=[{**CARD, 'image_url': None}]), \
             patch('qqbot.migrated_ambiguous_card_groups', return_value=[]), \
             patch('qqbot.Judge') as judge, patch.object(bot.interactions, 'append'):
            judge.return_value.reply = AsyncMock(return_value='模型回答')
            await bot.dispatch(event('c2c', '查卡 测试', 'card'))
            await bot.dispatch(event('c2c', '规则问题', 'model'))
        payloads = [call.args[1] for call in bot.send.await_args_list]
        self.assertEqual([p['msg_type'] for p in payloads], [0, 0])
        self.assertIn('测试', payloads[0]['content'])
        self.assertIn('模型回答', payloads[1]['content'])
        bot.request.assert_not_awaited()


class CardLanguageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        media = patch.object(qqbot.Bot, 'materialize_card_images', new=AsyncMock(side_effect=lambda card: card))
        media.start()
        self.addCleanup(media.stop)

    def test_language_detection_and_rendering(self):
        for query, expected in [('EN 灼焰飞龙', ('英文', '灼焰飞龙')),
                                ('双语 Blazing Scorcher', ('双语', 'Blazing Scorcher')),
                                ('OGN-001/298', ('中文', 'OGN-001/298')),
                                ('Blazing Scorcher', ('英文', 'Blazing Scorcher')),
                                ('Blazing 飞龙', ('中文', 'Blazing 飞龙'))]:
            self.assertEqual(qqbot.card_query_language(query), expected)
        card = qqbot.migrated_search('card', card_name='OGN-001/298', limit=1)[0]
        bilingual = qqbot.render_card(card, '双语')
        self.assertEqual(len(bilingual['image_urls']), 2)
        self.assertIn('卡牌类型：单位', bilingual['text'])
        self.assertIn('卡牌类型：Unit', bilingual['text'])
        self.assertIn('无法核实最新勘误', bilingual['text'])
        english = qqbot.render_card(card, '英文')
        self.assertNotIn('让我以活跃状态', english['text'])
        self.assertEqual(english['image_url'], bilingual['image_urls'][1])

    def test_missing_images_fall_back_and_report_actual_order(self):
        zh = {'id':'one', 'publicCode':'T-1', 'name':'卡', 'englishName':'Card',
              'sourceLanguage':'zh-CN', 'abilityText':'效果', 'imageUrl':'https://example.org/zh.png'}
        en = {'id':'one', 'abilityText':'effect', 'imageUrl':'https://example.org/en.png'}
        card = {'code':'T-1', 'source_url':'https://example.org/card'}
        for missing, requested, expected, note in [
            ('zh', '中文', en['imageUrl'], '中文卡图暂缺，改用英文卡图'),
            ('en', '英文', zh['imageUrl'], '英文卡图暂缺，改用中文卡图'),
            ('zh', '双语', en['imageUrl'], '卡图顺序：英文'),
            ('en', '双语', zh['imageUrl'], '卡图顺序：中文')]:
            with self.subTest(missing=missing, requested=requested):
                local_zh, local_en = dict(zh), dict(en)
                (local_zh if missing == 'zh' else local_en)['imageUrl'] = ''
                with patch.dict(qqbot.MIGRATED_DATA, {'cards':[local_zh], 'en_cards':[local_en]}):
                    result=qqbot.render_card(card, requested)
                self.assertEqual(result['image_urls'], [expected])
                self.assertIn(note, result['text'])

    def test_online_errata_source_and_date(self):
        card = qqbot.migrated_search('card', card_name='OGN-001/298', limit=1)[0]
        detail = {'card': {'id': 'ogn-001-298'}, 'related': {
            'currentOfficialText': '新文本', 'currentOfficialTextSourceId': 'errata-1',
            'errata': [{'sourceId': 'errata-1', 'sourceTitle': '勘误文章', 'effectiveAt': '2026-01-02'}]}}
        result = qqbot.render_card(card, '中文', {'中文': detail})
        self.assertIn('【中文·当前勘误】', result['text'])
        self.assertIn('勘误文章（2026-01-02）', result['text'])
        self.assertIn('卡图可能仍显示旧文本', result['text'])

    def test_missing_translation_and_landscape(self):
        data = {'cards': [{'id':'one', 'publicCode':'T-1', 'name':'卡', 'englishName':'Card',
                           'sourceLanguage':'zh-CN', 'abilityText':'', 'englishAbilityText':'English effect',
                           'orientation':'landscape', 'imageUrl':'https://example.org/zh.png'}],
                'en_cards':[{'id':'one', 'abilityText':'English effect', 'cardTypes':['Battlefield'],
                             'imageUrl':'https://example.org/en.png'}]}
        card = {'code':'T-1', 'source_url':'https://example.org/card'}
        with patch.dict(qqbot.MIGRATED_DATA, data):
            result = qqbot.render_card(card, '中文', {'中文': {'card': {'abilityText':'在线中文'}, 'related': {}}})
        self.assertNotIn('在线中文', result['text'])
        self.assertIn('暂无中文文本，以下为英文', result['text'])
        self.assertIn('English effect', result['text'])
        self.assertEqual(result['image_url'], 'https://example.org/zh.png')
        self.assertIn('#440px #315px', qqbot.card_payload(result, 'markdown', 'id', 1)['markdown']['content'])

    async def test_selection_and_switch_keep_language_and_member_isolation(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        bot.request = AsyncMock(return_value={'file_info':'image'})
        other = {**CARD, 'title':'另一个', 'code':'TST-002'}
        async def enrich(card, language):
            return {**card, 'text':language, 'language':language, 'image_urls':[IMAGE]}
        with patch('qqbot.migrated_search', return_value=[CARD, other]), \
             patch('qqbot.enrich_card', side_effect=enrich), patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('group', '查卡 英文 测试', 'first'))
            await bot.dispatch(event('group', '1', 'choice'))
            self.assertIn('英文', bot.send.await_args.args[1]['markdown']['content'])
            await bot.dispatch(event('group', '双语', 'switch'))
            self.assertIn('双语', bot.send.await_args.args[1]['markdown']['content'])
            stranger=event('group', '英文', 'stranger')
            stranger['d']['author']['member_openid']='other'
            await bot.dispatch(stranger)
            self.assertIn('No card is available to switch within two minutes.',
                          bot.send.await_args.args[1]['content'])
            self.assertNotIn(('GROUP_AT_MESSAGE_CREATE', 'group', 'other'), bot.card_history)

    async def test_homophones_ask_only_between_several_cards_and_preserve_language(self):
        first = {**CARD, 'text':'【同音错字候选，需确认】\n效果'}
        second = {**first, 'title':'另一张', 'code':'TST-002'}
        async def enrich(card, language):
            return {**card, 'text':language, 'language':language, 'image_urls':[IMAGE]}
        for results in ([first], [first, second]):
            with self.subTest(candidates=len(results)):
                bot = qqbot.Bot('mock', 'mock', [], credentials={})
                bot.send = AsyncMock()
                with patch('qqbot.migrated_search', return_value=results), patch('qqbot.enrich_card', side_effect=enrich), patch.object(bot.interactions, 'append'):
                    await bot.dispatch(event('c2c', '查卡 英文 金克斯', 'query'))
                    reply = bot.send.await_args.args[1]
                    if len(results) == 1:
                        self.assertIn('没有找到「金克斯」，已按同音卡名查询。', reply['markdown']['content'])
                        self.assertNotIn('需确认', reply['markdown']['content'])
                        self.assertEqual(bot.pending, {})
                    else:
                        self.assertIn('没有找到匹配卡牌，可能是同音错字，请确认：', reply['markdown']['content'])
                        self.assertEqual(reply['keyboard']['content']['rows'][0]['buttons'][0]['action']['data'], '1')
                        await bot.dispatch(event('c2c', '1', 'choice'))
                    self.assertIn('英文', bot.send.await_args.args[1]['markdown']['content'])

    async def test_language_switch_without_card_history_replies_prompt_and_mentions_in_group(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        with patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('c2c', '中文', 'c2c-zh'))
            self.assertIn('两分钟内没有可切换的卡牌，请先发送 查卡 卡名', bot.send.await_args.args[1]['content'])
            self.assertNotIn('@我', bot.send.await_args.args[1]['content'])
            await bot.dispatch(event('group', '英文', 'group-en'))
            self.assertIn('No card is available to switch within two minutes. Please send 查卡 卡名 first. @我',
                          bot.send.await_args.args[1]['content'])
            await bot.dispatch(event('group', '双语', 'group-bi'))
            self.assertIn('两分钟内没有可切换的卡牌，请先发送 查卡 卡名。\nNo card is available to switch within two minutes. Please send 查卡 卡名 first. @我',
                          bot.send.await_args.args[1]['content'])

    async def test_mixed_name_and_expired_state(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = AsyncMock()
        async def enrich(card, language):
            return {**card, 'text':language, 'language':language, 'image_urls':[card['image_url']]}
        with patch('qqbot.enrich_card', side_effect=enrich), patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('c2c', '查卡 Blazing 飞龙', 'query'))
            self.assertIn('中文', bot.send.await_args.args[1]['markdown']['content'])
            history=bot.card_history[('C2C_MESSAGE_CREATE','user','user')]
            history['expires']=0
            await bot.dispatch(event('c2c','英文','expired'))
            self.assertNotIn(('C2C_MESSAGE_CREATE','user','user'),bot.card_history)
            self.assertIn('No card is available to switch within two minutes. Please send 查卡 卡名 first.',
                          bot.send.await_args.args[1]['content'])

    async def test_champion_tag_candidates_and_single_character(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        bot.send=AsyncMock()
        async def enrich(card, language):
            return qqbot.render_card(card, language)
        with patch('qqbot.enrich_card', side_effect=enrich), patch.object(bot.interactions, 'append'):
            await bot.dispatch(event('c2c','查卡 彗','hwei'))
            text=bot.send.await_args.args[1]['markdown']['content']
            self.assertIn('彗 焚心绘华 / Hwei', text)
            self.assertIn('彗星坠击', text)
            self.assertLess(text.index('彗星坠击'), text.index('彗 焚心绘华'))
            await bot.dispatch(event('c2c','2','selected'))
            selected=bot.send.await_args.args[1]['markdown']['content']
            self.assertIn('【彗 焚心绘华 / Hwei', selected)
            self.assertIn('UNL-080/219', selected)
            await bot.dispatch(event('c2c','查卡 金克丝','jinx'))
            text=bot.send.await_args.args[1]['markdown']['content']
            self.assertIn('暴走萝莉', text)
            self.assertIn('超究极死神飞弹', text)
            self.assertIn(' / ', text)
            self.assertIn('[OGN-', text)

    def test_markdown_preserves_card_number_and_parentheses(self):
        text = qqbot.escape_markdown('OGN-001/298 (test)\n- item\n# title\n1. list\n*bold*')
        self.assertIn('OGN-001/298 (test)', text)
        self.assertIn(r'\- item', text)
        self.assertIn(r'\# title', text)
        self.assertIn(r'1\. list', text)
        self.assertIn(r'\*bold\*', text)


class BusinessResponseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch('qqbot.card_keyboard', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        media = patch.object(qqbot.Bot, 'materialize_card_images', new=AsyncMock(side_effect=lambda card: card))
        media.start()
        self.addCleanup(media.stop)

    async def test_http_success_business_failure_reaches_split_fallback(self):
        bot=qqbot.Bot('mock','mock',[],credentials={},card_reply_mode='markdown')
        bot.access_token=AsyncMock(return_value='mock-token')
        calls=[]
        class Response:
            status=200
            headers={}
            def __init__(self,data): self.data=data
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
            async def json(self): return self.data
        class Session:
            def request(self,method,url,**kwargs):
                payload=kwargs['json']; calls.append((url,payload))
                if payload.get('msg_type')==2:
                    return Response({'code':304036,'message':'permission'})
                if url.endswith('/files'):
                    return Response({'file_info':'uploaded-image'})
                return Response({'id':'sent'})
        bot.session=Session()
        with patch('qqbot.migrated_search',return_value=[CARD]), patch.object(bot.interactions,'append'):
            await bot.dispatch(event('c2c','查卡 测试'))
        self.assertEqual([payload.get('msg_type') for _,payload in calls],[2,0,None,7])
        self.assertEqual([payload.get('msg_seq') for _,payload in calls if 'msg_type' in payload],[1,2,3])

    async def test_nonzero_business_code_on_http_success_raises_qq_error(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        for code in (304036,'304036'):
            response = Mock(status=200, headers={})
            response.json = AsyncMock(return_value={'code': code, 'message': 'rejected'})
            with self.assertRaises(qqbot.QQError) as caught:
                await bot.response_data(response)
            self.assertEqual(caught.exception.code, 304036)
            self.assertEqual(bot.state['last_error_code'], 304036)

    async def test_malformed_success_response_is_not_accepted(self):
        bot=qqbot.Bot('mock','mock',[],credentials={})
        response=Mock(status=200,headers={})
        response.json=AsyncMock(side_effect=ValueError('invalid json'))
        with self.assertRaises(RuntimeError):
            await bot.response_data(response)

    async def test_zero_or_absent_business_code_is_success(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        for data in ({'code': 0, 'id': 'ok'}, {'id': 'ok'}):
            with self.subTest(data=data):
                response = Mock(status=200, headers={})
                response.json = AsyncMock(return_value=data)
                self.assertEqual(await bot.response_data(response), data)
