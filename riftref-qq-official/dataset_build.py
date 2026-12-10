"""Pure dataset builders shared by the loader and the runtime modules.

Keeping the derivation here lets ``datafiles`` try an external dataset before
it is cached: any exception during the trial falls back to built-in data, so
both consumers always see the same cached group.
"""
import re

BASE_RULE_WORDS = {
    '单位', '法术', '装备', '战场', '传奇', '英雄', '回合', '效果', '技能',
    '费用', '能量', '符文', '伤害', '攻击', '防御', '死亡', '消灭', '移动',
    '打出', '触发', '进场', '施放', '休眠', '活跃', '迅捷', '强攻', '急速',
}
EXTRA_RULE_WORDS = {
    '法术对决阶段', '战斗伤害步骤', '开始阶段', '结束阶段', '这个简称',
    '反应牌', '法术牌', '单位牌', '装备牌', '据点', '装备', '手牌', '牌库',
    '主牌堆', '得分', '经验', '战场', '待命',
}


def build_search_data(dataset):
    """Derive riftsearch.DATA from a parsed dataset group."""
    from riftref_core.equipment_patch import apply_equipment_zh_patch
    editions = dataset['rule_editions']
    cards = dataset['cards_zh']['cards']
    apply_equipment_zh_patch(cards)
    en_cards = dataset['cards']['cards']
    zh = dataset['site_zh']['items']
    en = dataset['site_en']['items']
    old = {v['supersedes'] for group in editions.values()
           for v in group.values() if v.get('supersedes')}
    items = [x for x in zh
             if x.get('kind') in ('Rule', 'FAQ', 'Errata', 'Card')
             and (x.get('kind') == 'Card' or x.get('passage'))
             and not any(f'/{v}/' in x.get('href', '') for v in old)]
    core = [x for x in items if x['kind'] == 'Rule' and '核心规则' in x.get('parentTitle', '')]
    tournament = [x for x in items if x['kind'] == 'Rule' and '赛事规则' in x.get('parentTitle', '')]
    index = [x for x in zh + en if not any(f'/{v}/' in x.get('href', '') for v in old)]
    errata = {}
    for x in items:
        if x['kind'] == 'Errata' and '[新文本' in x.get('text', ''):
            errata.setdefault(re.sub(r'[\W_]', '', x.get('title', '')).casefold(), []).append(x)
    return {
        'items': items, 'cards': cards, 'en_cards': en_cards, 'index': index,
        'core': core, 'tournament': tournament, 'errata': errata,
        'editions': editions,
    }


def build_card_indexes(dataset, glossary):
    """Build the card-mention indexes that previously ran at import time."""
    cards = dataset['cards_zh']['cards']
    rule_index = dataset['site_zh']
    rule_words = set(BASE_RULE_WORDS)
    rule_words.update(glossary)
    rule_words.update(term for entry in glossary.values()
                      for term in entry.get('terms', [])
                      if re.fullmatch(r'[一-鿿]{2,}', term))
    rule_words.update(EXTRA_RULE_WORDS)
    for entry in rule_index['items']:
        if entry.get('kind') == 'Rule':
            heading = re.fullmatch(r'\d+\.\s*([一-鿿]{2,10})', entry.get('text', ''))
            if heading:
                rule_words.add(heading.group(1))
    rule_texts = tuple(entry.get('text', '') for entry in rule_index['items']
                       if entry.get('kind') == 'Rule')
    name_lengths = tuple(
        len(name) for card in cards
        for name in [card.get('localizedBaseName') or card.get('name') or ''] if name)
    return {
        'cards': cards,
        'rule_words': rule_words,
        'rule_texts': rule_texts,
        'name_lengths': name_lengths,
    }
