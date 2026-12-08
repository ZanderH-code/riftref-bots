#!/usr/bin/env python3
"""Sub-second, zero-LLM routing & FTS5 regression tests for RiftRef."""
import json
import sys
from pathlib import Path

sys.path.insert(0, '/home/ubuntu/riftref-core')
from riftref_core.mechanism_router import (
    RIFTBOUND_VS_MTG_CORE_TABLE,
    extra_rule_numbers,
    route_mechanism_cards,
)
from riftref_core.rule_excerpt_index import RuleExcerptIndex

CASES = [
    (
        '向导机器人无关键词（靠卡面二次路由）',
        '皮城向导机器人0攻，我用换换乐选它和对面2攻，最后几攻',
        [{'kind': 'Card', 'text': '当你打出一张卡牌时，你可以选择让我的基础战力在本回合内变为等同于该卡牌的法力费用。'}],
        'spell-played-after-resolution',
        '359.3.e.10',
    ),
    (
        '黛安娜打出一个法术时（靠卡面二次路由）',
        '黛安娜在场，我用驭风，顺序怎么算',
        [{'kind': 'Card', 'text': '每当你打出一个法术时，获得+1战力。'}],
        'spell-played-after-resolution',
        '359.3.e.10',
    ),
    (
        '沃利贝尔 + 虚空之门分摊伤害',
        '我方沃利贝尔震怒天声进攻敌方战场虚空之门，进攻时一共可以分配几点伤害',
        [{'kind': 'Card', 'text': '对此处的敌方单位造成共计5点伤害，可在多名敌方单位之间分摊。'}],
        'divided-extra-damage',
        '715.3',
    ),
    (
        '时空裂隙 + 据为己有战场',
        '上一回合据为己有来的绿奥恩，这回合我将他移动到战场上，此时打出时空裂隙，能触发打出时效果吗？',
        [{'kind': 'Card', 'text': '放逐一名单位，然后让其拥有者将其打出到同一位置，无视其费用。'}],
        'replayed-to-same-location',
        '355.2.b',
    ),
    (
        '隼舞移动目的地',
        '隼舞打出时需要指定移动单位的目的地吗?',
        [{'kind': 'Card', 'text': '对战场上最多一名敌方单位造成2点伤害，然后移动一名友方单位。'}],
        'movement-destination-on-play',
        '355.4',
    ),
    (
        '腕豪替换召回',
        '腕豪被致命伤害时用技能召回，会触发被摧毁时效果吗',
        [{'kind': 'Card', 'text': '改为以休眠状态将其召回。'}],
        'replacement-prevents-destroy-trigger',
        '370.1.a.1',
    ),
    (
        '蓝莉莉娅 + 镜中幻影 + 远见面具（清理早于链上触发 4+3）',
        '对蓝莉莉娅镜中幻影生效时会触发远见面具的效果吗，即出来的2个精力战力一个是4一个是3吗',
        [{'kind': 'Card', 'text': '从两个不同的位置各选择一名受你控制的单位，交换它们的位置。'}],
        'swap-is-move-and-cleanup-timing',
        '447.1',
    ),
]


def main():
    idx = RuleExcerptIndex()
    assert len(idx) >= 2000, f'Expected >=2000 rules, got {len(idx)}'
    assert '359.3.e.10' in RIFTBOUND_VS_MTG_CORE_TABLE

    for name, q, ev, expected_card, expected_rule in CASES:
        cards = route_mechanism_cards(q, evidence=ev, max_cards=3)
        card_ids = [c['id'] for c in cards]
        assert expected_card in card_ids, f'[{name}] expected card {expected_card}, got {card_ids}'
        excerpts = idx.retrieve(q, evidence=ev, pinned_rules=extra_rule_numbers(cards), top_k=6)
        rule_nums = [n for n, _ in excerpts]
        assert expected_rule in rule_nums, f'[{name}] expected rule {expected_rule}, got {rule_nums}'
        print(f'PASS: {name} -> cards={card_ids}, rule={expected_rule} in excerpts')

    print(f'\nALL {len(CASES)} ROUTING & FTS5 REGRESSION TESTS PASSED (rules_fts={len(idx)})!')


if __name__ == '__main__':
    main()
