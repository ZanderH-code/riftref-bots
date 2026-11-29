"""Run simulate.py flows and dump every send payload for diffing.

Usage: snapshot_sim.py <code_dir> <out.json>
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(sys.argv[1]))
from qqbot import Bot

URL_RE = re.compile(r'https?://[^\s<>。！？；，、]+')


def text_of(payload):
    text=payload.get('content',payload.get('markdown',{}).get('content',''))
    return re.sub(r'\\([\\`*_{}\[\]()#+\-.!>|~])',r'\1',text)


async def main():
    bot = Bot('mock-app', 'mock-secret', [], credentials={})
    sent = []
    message_paths = {}
    event_number = 0

    async def mock_send(path, payload):
        sent.append(dict(payload))
        message_paths[payload['msg_id']]=path

    async def mock_send_image(path, image_url, message_id, key, seq, user_openid=None, image_data=None):
        return None

    async def mock_materialize_card_images(card, **kwargs):
        return card

    bot.send = mock_send
    bot.send_image = mock_send_image
    bot.materialize_card_images = mock_materialize_card_images
    bot.interactions.append = lambda event: None

    async def dispatch(content, group=False, member='mock-member'):
        nonlocal event_number
        event_number += 1
        before = len(sent)
        msg_id = f'sim-{event_number}'
        if group:
            event = {'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {
                'id': msg_id, 'group_openid': 'mock-group',
                'author': {'member_openid': member}, 'content': content}}
        else:
            event = {'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': msg_id, 'author': {'user_openid': member}, 'content': content}}
        await bot.dispatch(event)
        return sent[before:]

    checks = []

    def validate_payloads():
        for item in sent:
            limit=4 if '/users/' in message_paths[item['msg_id']] else 5
            assert 1 <= item['msg_seq'] <= limit, item
            content = item.get('content', '')
            assert len(content.encode('utf-8')) <= 1800, len(content.encode('utf-8'))
            if item['msg_type']==2:
                if '![' in item['markdown']['content']:
                    assert item['markdown']['force_verify_image_resource'] is True
                assert 'content' not in item and 'media' not in item
            for url in URL_RE.findall(content):
                assert url in content, url

    async def check(label, action):
        try:
            await action()
            validate_payloads()
            checks.append((label, 'PASS', ''))
        except Exception as error:
            checks.append((label, 'FAIL', f'{type(error).__name__}: {error}'))
        print(f'{checks[-1][1]} {label}' + (f' — {checks[-1][2]}' if checks[-1][2] else ''))

    async def card_variants():
        cases = (
            ('中文全名', '查卡 金克丝 爆破狂人', '金克丝 爆破狂人', 'OGN-030/298'),
            ('英文全名', '查卡 Jinx, Demolitionist', '金克丝 爆破狂人', 'OGN-030/298'),
            ('小写英文', '查卡 jinx, demolitionist', '金克丝 爆破狂人', 'OGN-030/298'),
            ('完整编号', '查卡 OGN-030/298', '金克丝 爆破狂人', 'OGN-030/298'),
            ('小写编号', '查卡 ogn-030/298', '金克丝 爆破狂人', 'OGN-030/298'),
            ('部分编号', '查卡 OGN-030', '金克丝 爆破狂人', 'OGN-030/298'),
        )
        for label, query, title, code in cases:
            rows = await dispatch(query)
            text = '\n'.join(text_of(item) for item in rows)
            assert title in text and code in text, (label, text[:500])

    async def empty_and_missing_card():
        for query in ('查卡', '查卡 ', '查卡 不存在的卡牌名称'):
            rows = await dispatch(query)
            text = '\n'.join(text_of(item) for item in rows)
            assert ('用法：查卡' if not query.strip().partition(' ')[2] else '没有找到') in text, (query, text)

    async def single_character_cards():
        hwei = await dispatch('查卡 彗')
        hwei_text = '\n'.join(text_of(item) for item in hwei)
        assert '找到多个候选' in hwei_text and '彗 焚心绘华' in hwei_text and '彗星坠击' in hwei_text
        selected = await dispatch('2')
        assert any('来源' in text_of(row) for row in selected)
        yi = await dispatch('查卡 易')
        yi_text = '\n'.join(text_of(item) for item in yi)
        assert '找到多个候选' in yi_text and '易 ' in yi_text
        natural = await dispatch('易的效果是什么')
        natural_text = '\n'.join(text_of(item) for item in natural)
        assert '易' in natural_text and ('keyboard' in natural[0] or '回复编号' in natural_text or '来源：' in natural_text)

    async def group_selection_and_isolation():
        rows = await dispatch('查卡 金克丝', group=True, member='member-1')
        prompt = '\n'.join(text_of(item) for item in rows)
        assert '找到多个候选' in prompt and '点按钮后确认 @机器人并发送' in prompt and 'keyboard' in rows[0], prompt
        isolated = await dispatch('1', group=True, member='member-2')
        assert '没有待选择' in isolated[0]['content'], isolated
        invalid = await dispatch('99', group=True, member='member-1')
        assert '编号无效' in invalid[0]['content'], invalid
        selected = await dispatch('<@!bot> 1', group=True, member='member-1')
        assert '金克丝 爆破狂人' in text_of(selected[0]), selected
        assert ('mock-group', 'member-1') not in bot.pending

    async def expired_choice():
        bot.pending[('mock-member',)] = {'expires': 0, 'results': [{'title': '过期卡牌'}]}
        rows = await dispatch('1')
        assert '已过期' in rows[0]['content']

    async def homophone_continuation():
        prompt = await dispatch('金克斯有什么效果')
        text = text_of(prompt[0])
        assert '金克斯」可能是「金克丝' in text
        assert '请在两分钟内请' not in text
        answer = await dispatch('1')
        answer_text = '\n'.join(text_of(item) for item in answer)
        assert '金克丝' in answer_text and re.search(r'\[来源\]\(https://riftref\.org/', answer_text)

    async def decorated_card_greetings_and_invalid_search():
        for query in ('查卡 金克丝😀', '查卡 【金克丝】！'):
            rows = await dispatch(query)
            assert '金克丝' in '\n'.join(text_of(item) for item in rows)
            if ('mock-member',) in bot.pending:
                await dispatch('1')
        for query in ('你好', '在吗', 'hi'):
            rows = await dispatch(query)
            assert '查卡' in text_of(rows[0]) and 'keyboard' in rows[0]
        rows = await dispatch('搜索 <script>x</script>')
        assert '没有找到匹配资料' in rows[0]['content']
        assert ('mock-member',) not in bot.pending

    async def rule_searches():
        exact = await dispatch('搜索 424.1')
        exact_text = '\n'.join(text_of(item) for item in exact)
        assert '规则 424.1' in exact_text and '找到多个' not in exact_text
        keyword = await dispatch('搜索 眩晕')
        keyword_text = '\n'.join(text_of(item) for item in keyword)
        assert '规则 424.1' in keyword_text
        tank = await dispatch('搜索 Tank')
        assert '规则 815.1.b' in text_of(tank[0]), text_of(tank[0])

    async def empty_and_missing_search():
        for query in ('搜索', '搜索 ', '搜索 qzxvnoresult987'):
            rows = await dispatch(query)
            text = '\n'.join(text_of(item) for item in rows)
            assert ('用法：搜索' if not query.strip().partition(' ')[2] else '没有找到') in text, (query, text[:500])

    async def faq_and_errata():
        faq = await dispatch('搜索 FAQ 6.6')
        text = '\n'.join(text_of(item) for item in faq)
        if '找到多个资料' in text:
            chosen = await dispatch('1')
            text += '\n' + '\n'.join(text_of(item) for item in chosen)
        assert '问题 6.6' in text and 'https://riftref.org/zh/faq/' in text, text[:800]
        errata = await dispatch('搜索 勘误 九尾妖狐')
        errata_text = '\n'.join(text_of(item) for item in errata)
        if '找到多个资料' in errata_text:
            chosen = await dispatch('1')
            errata_text += '\n' + '\n'.join(text_of(item) for item in chosen)
        assert 'Nine-Tailed Fox' in errata_text and 'https://openrift.app/cards/' in errata_text, errata_text[:1200]

    async def english_question_and_help():
        answer = await dispatch('Can a stunned unit move?')
        text = '\n'.join(text_of(item) for item in answer)
        assert '[1] 规则 424.1' in text, text[:500]
        assert re.search(r'\[来源\]\(https://riftref\.org/', text)
        help_rows = await dispatch('帮助')
        assert '可用：查卡' in text_of(help_rows[0])

    async def long_reply_preserves_urls_and_limits():
        long_url = 'https://riftref.org/zh/rules/424.1?source=simulation'
        text = '来源：' + long_url + '\n' + ('中文规则文字。' * 2400)
        before = len(sent)
        key = ('C2C_MESSAGE_CREATE', 'mock-user', 'long-reply')
        await bot.send_reply('/v2/users/mock-user/messages', text, 'long-reply', key, 'mock-user')
        rows = sent[before:]
        assert 1 <= len(rows) <= 4
        assert any(long_url in row['content'] for row in rows)
        assert all(len(row['content'].encode('utf-8')) <= 1800 for row in rows)
        assert [row['msg_seq'] for row in rows] == list(range(1, len(rows) + 1))

    scenarios = (
        ('卡牌中文英文编号小写和部分匹配', card_variants),
        ('空卡名与不存在卡名', empty_and_missing_card),
        ('彗和易的单字卡名上下文', single_character_cards),
        ('群内编号选择越界及成员隔离', group_selection_and_isolation),
        ('候选过期', expired_choice),
        ('同音确认后续答', homophone_continuation),
        ('装饰符卡名、寒暄和无效标签查询', decorated_card_greetings_and_invalid_search),
        ('规则编号唯一命中与关键词', rule_searches),
        ('空检索与无结果', empty_and_missing_search),
        ('FAQ与勘误路径', faq_and_errata),
        ('英文问题与帮助', english_question_and_help),
        ('长回复分段与 URL 完整性', long_reply_preserves_urls_and_limits),
    )
    for label, action in scenarios:
        await check(label, action)
    json.dump({'sent': sent, 'paths': message_paths}, open(sys.argv[2], 'w'),
              ensure_ascii=False, indent=1, sort_keys=True)
    passed = sum(status == 'PASS' for _, status, _ in checks)
    print(f'SUMMARY {passed}/{len(checks)} PASS')
    if passed != len(checks):
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
