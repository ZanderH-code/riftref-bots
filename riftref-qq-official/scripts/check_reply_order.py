"""End-to-end reply-order check with mocked QQ sends.

Usage: check_reply_order.py <code_dir> <out.json> [--model]

Local/search cases use fake user/group IDs. Model cases use the protected
loopback model config with the group/bot chain only; no real QQ send happens.
"""
import asyncio
import json
import os
import sys
import tempfile
from urllib.parse import urlsplit

os.environ['RIFTREF_INTERACTION_LOG_DIR'] = tempfile.mkdtemp()
CODE, OUT = sys.argv[1], sys.argv[2]
USE_MODEL = '--model' in sys.argv[3:]
sys.path.insert(0, CODE)
import aiohttp
import qqbot

LOCAL = [
    ('rule-424.1', '规则 424.1'),
    ('rule-424.1-long', '规则 424.1 的内容是什么？'),
    ('search-faq', '搜索 FAQ 6.6'),
    ('search-errata', '搜索 勘误 九尾妖狐'),
    ('local-cn', '眩晕的单位能移动吗？'),
    ('local-order', '攻击时先后顺序如何？'),
    ('local-en', 'Can a stunned unit move?'),
]
MODEL = [
    ('Q2', '当我使用了一张卡牌，但其所有效果都无法执行，我是否成功打出了它？'),
    ('Q3', '一个结算项目的效果是抽一张牌，然后弃置一张手牌，可以在抽牌和弃牌之间响应吗？'),
    ('K2', '什么情况下会出现平局？'),
    ('EN', 'Can a unit be stunned more than once in the same turn?'),
]


def text_of(payload):
    return payload.get('content', payload.get('markdown', {}).get('content', ''))


def normalize(text):
    return text.replace('\\[', '[').replace('\\]', ']')


def is_source(chunk):
    return chunk.startswith('来源：') or ('链接无法发送' in chunk and '（引用' in chunk)


def source_index(chunks):
    for index, chunk in enumerate(chunks):
        if is_source(chunk):
            return index
    return None


class Guard:
    """Allow only the loopback model endpoint, never a fallback model."""

    def __init__(self, real, origin):
        self.real, self.origin = real, origin

    def post(self, url, **kwargs):
        if not str(url).startswith(self.origin):
            raise RuntimeError('blocked non-loopback model request')
        body = kwargs.get('json', {})
        if 'gemini' in str(body.get('model', '')).casefold():
            raise RuntimeError('blocked Gemini model')
        return self.real.post(url, **kwargs)

    def __getattr__(self, name):
        raise RuntimeError('blocked session.' + name)


async def main():
    if USE_MODEL:
        config = qqbot.load_model_config()
        base = config.get('LLM_BASE_URL', '').strip()
        parsed = urlsplit(base)
        if not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')):
            raise SystemExit('model config is not a loopback http endpoint')
        config['LLM_MODEL'] = 'group/bot'
        config['LLM_FALLBACK_MODELS'] = ''
        config['LLM_MODEL_EFFORTS'] = ''
        config['LLM_REASONING_EFFORT_POLICIES'] = ''
        origin = base.rstrip('/') + '/'
    else:
        config = {}
        origin = None
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=280))

    def make_bot(credentials, with_session):
        created = qqbot.Bot('fake-app', 'fake-secret', [], credentials=credentials)
        created.session = Guard(session, origin) if with_session else None
        created.sent = []

        async def send(path, payload):
            created.sent.append(dict(payload))

        created.send = send
        created.interactions.append = lambda event: None
        return created

    local_bot = make_bot({}, False)
    model_bot = make_bot(config, True) if USE_MODEL else None
    results = []
    counter = 0

    async def run(bot, label, content, group=True):
        nonlocal counter
        counter += 1
        sent = bot.sent
        before = len(sent)
        if group:
            event = {'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {
                'id': f'fake-msg-{counter}', 'group_openid': 'fake-group',
                'author': {'member_openid': 'fake-member'}, 'content': content}}
            limit = 5
        else:
            event = {'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': f'fake-msg-{counter}', 'author': {'user_openid': 'fake-user'},
                'content': content}}
            limit = 4
        await bot.dispatch(event)
        payloads = sent[before:]
        chunks = [normalize(text_of(payload)) for payload in payloads]
        seqs = [payload.get('msg_seq', 0) for payload in payloads]
        src = source_index(chunks)
        invalid = any(marker in '\n'.join(chunks)
                      for marker in ('处理超时', '服务故障', '模型服务暂时不可用',
                                     '无法生成裁定', '额度耗尽', '模型不可用'))
        order_ok = True
        if src is not None:
            order_ok = src > 0 and not any(is_source(chunk) for chunk in chunks[:src])
        record = {
            'case': label, 'ok': bool(payloads) and not invalid and order_ok
                    and seqs == list(range(1, len(seqs) + 1)) and max(seqs or [0]) <= limit,
            'invalid': invalid, 'source_index': src,
            'payloads': [{'seq': payload.get('msg_seq'), 'type': payload.get('msg_type'),
                          'bytes': len(text_of(payload).encode('utf-8')),
                          'source': is_source(chunk)}
                         for payload, chunk in zip(payloads, chunks)],
        }
        results.append(record)
        print(label, 'OK' if record['ok'] else 'FAIL', record['payloads'], flush=True)

    for label, content in LOCAL:
        await run(local_bot, label, content, group=True)
    if USE_MODEL:
        for label, content in MODEL:
            await run(model_bot, label, content, group=False)
    await session.close()
    json.dump(results, open(OUT, 'w'), ensure_ascii=False, indent=1)
    if not all(record['ok'] for record in results):
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
