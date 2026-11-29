"""Refresh a standalone search index from public RiftRef and OpenRift sources."""
import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import aiohttp
from referee import parse_document

ROOT = 'https://riftref.org'


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []
    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.hrefs.append(dict(attrs).get('href', ''))


def index_links(html, kind):
    parser = Links()
    parser.feed(html)
    matches = set()
    for href in parser.hrefs:
        url = urljoin(ROOT, href)
        parts = urlparse(url)
        if parts.scheme == 'https' and parts.netloc == 'riftref.org' and re.fullmatch(r'/' + kind + r'/[^/]+/', parts.path):
            matches.add(ROOT + parts.path)
    return sorted(matches)


def catalog_entries(data, date):
    cards, printings = data['cards'], data['printings']
    chosen = {}
    chinese = {}
    for printing in printings.values():
        card_id = printing.get('cardId')
        if card_id not in cards:
            continue
        if printing.get('language') == 'SC':
            chinese.setdefault(card_id, []).append(printing)
        if printing.get('language') != 'EN':
            continue
        if card_id not in chosen or (printing.get('canonicalRank') or 9999) < (chosen[card_id].get('canonicalRank') or 9999):
            chosen[card_id] = printing
    entries = []
    for card_id, printing in chosen.items():
        card = cards[card_id]
        if not card.get('name') or not card.get('slug'):
            continue
        text = printing.get('printedRulesText') or printing.get('printedEffectText') or '无印刷规则文本。'
        details = '类型：' + ', '.join(card.get('types') or []) + '；领域：' + ', '.join(card.get('domains') or [])
        if card.get('errata'):
            details += '\n勘误信息：' + str(card['errata'])
        code = printing.get('publicCode') or ''
        translations = sorted(chinese.get(card_id, []), key=lambda p: p.get('canonicalRank') or 9999)
        names = list(dict.fromkeys(p['printedName'] for p in translations if p.get('printedName')))
        translated_text = next((p.get('printedRulesText') or p.get('printedEffectText') for p in translations if p.get('printedRulesText') or p.get('printedEffectText')), None)
        if names:
            details += '\n中文印刷名：' + '、'.join(names)
        if translated_text:
            details += '\n中文印刷文本：' + translated_text
        codes = [p.get('publicCode') for p in translations]
        entries.append({'title': card['name'], 'text': details + '\n英文印刷文本：' + text, 'keywords': [x for x in [card['name'], code, *names, *codes] if x], 'url': 'https://openrift.app/cards/' + card['slug'], 'version': 'OpenRift 卡牌目录抓取 ' + date})
    return entries


async def refresh(path):
    timeout = aiohttp.ClientTimeout(total=40)
    headers = {'User-Agent': os.getenv('RIFTREF_USER_AGENT', 'riftref-qq-official/1.0')}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async def get(url):
            async with session.get(url) as response:
                response.raise_for_status()
                return await response.text()
        rules, faq, errata, catalog = await asyncio.gather(get(ROOT + '/rules/'), get(ROOT + '/faq/'), get(ROOT + '/errata/'), get('https://openrift.app/api/v1/catalog?langs=EN,SC'))
        # RiftRef marks editions in the server-rendered current group.
        current = rules.split('data-rule-group="current"', 1)[1].split('data-rule-group="upcoming"', 1)[0]
        rule_paths = sorted(set(re.findall(r'href="(/pages/riftbound-(?:core|tournament)-rules-[^"/]+/)"', current)))
        if len(rule_paths) != 2:
            raise ValueError('无法识别两份现行规则，拒绝替换现有索引')
        documents = [(ROOT + p, 'rules') for p in rule_paths]
        documents += [(u, 'faq') for u in index_links(faq, 'faq')]
        documents += [(u, 'errata') for u in index_links(errata, 'errata')]
        if len(documents) < 4:
            raise ValueError('FAQ 或勘误目录为空，拒绝替换现有索引')
        semaphore = asyncio.Semaphore(3)
        async def load(item):
            async with semaphore:
                url, kind = item
                entries = parse_document(await get(url), url, kind)
                if not entries:
                    raise ValueError('无法解析资料：' + url)
                return entries
        pages = await asyncio.gather(*(load(item) for item in documents))
    date = datetime.now(timezone.utc).date().isoformat()
    cards = catalog_entries(json.loads(catalog), date)
    if len(cards) < 100:
        raise ValueError('卡牌目录不完整，拒绝替换现有索引')
    entries = [entry for page in pages for entry in page] + cards
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.sources-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    print(f'已更新 {len(documents)} 个文档、{len(cards)} 张卡，共 {len(entries)} 条资料：{path}')


if __name__ == '__main__':
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), 'data', 'sources.json')
    asyncio.run(refresh(target))
