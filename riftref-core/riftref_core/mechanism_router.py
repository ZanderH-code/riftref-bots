"""Dynamic router for structured RiftRef mechanism cards (question + card-text second-pass)."""
from __future__ import annotations

import json
import re
from pathlib import Path

CARDS_PATH = Path(__file__).resolve().parent / 'mechanism_cards.json'

# Generic card-text regexes (match official Riftbound wording across all sets, not card names)
CARD_TEXT_PATTERNS: dict[str, list[str]] = {
    'spell-played-after-resolution': [
        r'当你打出(?:一张|此)?(?:法术|卡牌)时',
        r'每当你打出(?:一张|此)?(?:法术|卡牌)时',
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
        r'交换.{0,12}位置',
    ],
    'hidden-source-leaves-play': [
        r'\{\{待命\}\}|\[待命\]',
    ],
    'replacement-prevents-destroy-trigger': [
        r'改为将其(?:召回|放逐|返回)',
        r'代替.{0,8}被摧毁',
    ],
}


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
            for pat in CARD_TEXT_PATTERNS.get(cid, []):
                if re.search(pat, card_corpus):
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
