"""Dynamic router for structured RiftRef mechanism cards (question + card-text second-pass)."""
from __future__ import annotations

import json
import re
from pathlib import Path

CARDS_PATH = Path(__file__).resolve().parent / 'mechanism_cards.json'

# Generic card-text regexes (match official Riftbound wording across all sets, not card names)
CARD_TEXT_PATTERNS: dict[str, list[str]] = {
    'spell-played-after-resolution': [
        r'打出(?:一张|一个|此)?(?:法术|卡牌)时',
    ],
    'divided-extra-damage': [
        r'在多名.{0,10}之间分摊',
        r'(?:分摊|分配).{0,8}伤害',
    ],
    'replayed-to-same-location': [
        r'将其打出到同一位置',
        r'打出到同一位置',
    ],
    'movement-destination-on-play': [
        r'移动一名.{0,10}单位',
        r'将.{0,12}移动至',
    ],
    'swap-is-move-and-cleanup-timing': [
        r'(?:交换|互换).{0,6}位置',
    ],
    'hidden-source-leaves-play': [
        r'\{\{待命\}\}|\[待命\]',
    ],
    'replacement-prevents-destroy-trigger': [
        r'改为.{0,10}(?:召回|放逐|返回)',
        r'代替.{0,8}被摧毁',
    ],
}

_COMPILED_CARD_TEXT_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    cid: tuple(re.compile(pat) for pat in pats)
    for cid, pats in CARD_TEXT_PATTERNS.items()
}


# Compact 8-line atomic table of verified Riftbound != MTG rules (every line bound to a rule number)
RIFTBOUND_VS_MTG_CORE_TABLE = (
    '【符文战场核心差异速查（每条均对应现行规则号，严禁套用万智牌直觉）】\n'
    '- 359.3.e.10：法术须【结算完毕】才算完成打出，“当你打出法术/卡牌时”晚于该法术结算（≠MTG 施放即触发）。\n'
    '- 715.3 / 715.4.a：分摊伤害获得额外+1 时，+1 加进总分摊池一次（如 5+1=6），不是每个目标各+1。\n'
    '- 355.2.b：效果明确指示将单位打出到某处战场时，该战场变为有效位置；但任何情况下都不能打出到非控制者的基地。\n'
    '- 355.4：能够移动单位的法术/技能，在打出确认阶段就须选定移动终点，不等结算时再选。\n'
    '- 359.3.f.2：能力文本中的“此处”按结算时来源所在位置检查；来源已离场/回手则“此处”引用失效。\n'
    '- 811.1.d.3.a：待命牌的打出效果结算时若来源已离场，无法引用其原待命战场，目标指定失效。\n'
    '- 370.1.a.1：替换效果（改为召回/放逐等）取代原摧毁事件，原摧毁未发生，不触发“被摧毁时”。\n'
    '- 191.2 / 337.1：常驻牌确认即进场；结算期间被指示打出另一张牌先以待处理项目入链，待当前效果结束后再依次确认。\n'
    '- 447 / 359.3.f.3：交换/互换位置构成移动；法术结算后先执行清理确立攻防身份与独自触发，再结算链上触发（非同时进场）。'
)


def load_mechanism_cards() -> list[dict]:
    if not CARDS_PATH.exists():
        return []
    return json.loads(CARDS_PATH.read_text(encoding='utf-8'))


_CARDS = load_mechanism_cards()


def _card_text_corpus(evidence: list[dict] | None) -> str:
    if not evidence:
        return ''
    parts = []
    for item in evidence[:10]:
        kind = str(item.get('kind') or '').lower()
        if 'card' in kind or not kind:
            parts.append(str(item.get('text') or ''))
    return '\n'.join(parts)


def route_mechanism_cards(
    question: str,
    evidence: list[dict] | None = None,
    max_cards: int = 3,
) -> list[dict]:
    q = str(question or '')
    card_corpus = _card_text_corpus(evidence)
    scored = []
    for card in _CARDS:
        cid = card.get('id', '')
        q_hits = sum(1 for kw in card.get('triggers', []) if kw in q)
        c_hits = 0
        if card_corpus:
            for pat in _COMPILED_CARD_TEXT_PATTERNS.get(cid, ()):
                if pat.search(card_corpus):
                    c_hits += 1
        # Card-text regex hit alone is sufficient (weight +3); question needs min_hits
        if c_hits > 0 or q_hits >= int(card.get('min_hits', 2)):
            score = c_hits * 3 + q_hits
            scored.append((score, card))
    scored.sort(key=lambda pair: -pair[0])
    return [card for _, card in scored[:max_cards]]


def format_mechanism_block(cards: list[dict]) -> str:
    if not cards:
        return ''
    lines = ['【机制锚点（裁定前请先核对以下通则与易错点，再结合卡面作答）】']
    for i, c in enumerate(cards, 1):
        lines.append(
            f"{i}. {c['title']}\n"
            f"   - 通则：{c['principle']}\n"
            f"   - 易错对比：{c['mtg_diff']}"
        )
    return '\n'.join(lines)


def extra_rule_numbers(cards: list[dict]) -> list[str]:
    rules = []
    for c in cards:
        for r in c.get('rules', []):
            if r and r not in rules:
                rules.append(r)
    return rules
