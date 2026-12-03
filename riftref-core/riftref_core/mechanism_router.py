"""Dynamic router for structured RiftRef mechanism cards."""
from __future__ import annotations

import json
from pathlib import Path

CARDS_PATH = Path(__file__).resolve().parent / 'mechanism_cards.json'


def load_mechanism_cards() -> list[dict]:
    if not CARDS_PATH.exists():
        return []
    return json.loads(CARDS_PATH.read_text(encoding='utf-8'))


_CARDS = load_mechanism_cards()


def route_mechanism_cards(question: str, max_cards: int = 3) -> list[dict]:
    q = str(question or '')
    scored = []
    for card in _CARDS:
        hits = sum(1 for kw in card.get('triggers', []) if kw in q)
        if hits >= int(card.get('min_hits', 2)):
            scored.append((hits, card))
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


def extra_rule_numbers(cards: list[dict]) -> str:
    rules = []
    for c in cards:
        for r in c.get('rules', []):
            if r and r not in rules:
                rules.append(r)
    return ' '.join(rules)
