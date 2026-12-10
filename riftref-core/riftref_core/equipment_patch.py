"""Auto-merge verified Chinese granted-ability text for Equipment cards missing it upstream."""
from __future__ import annotations

import json
from pathlib import Path

PATCH_PATH = Path(__file__).resolve().parent / 'equipment_zh_patch.json'


def load_equipment_zh_patch() -> dict[str, str]:
    if not PATCH_PATH.is_file():
        return {}
    return json.loads(PATCH_PATH.read_text(encoding='utf-8'))


_PATCH = load_equipment_zh_patch()


def patch_card_ability_text(card: dict) -> str:
    """Return patched Chinese abilityText if card is an Equipment missing its granted text."""
    text = str(card.get('abilityText') or '').strip()
    cid = str(card.get('id') or '').strip().lower()
    # Also match alternate printings like sfd-115a-221 -> sfd-115-221
    base_cid = cid
    if cid not in _PATCH and '-' in cid:
        parts = cid.split('-')
        if len(parts) == 3 and parts[1].endswith(('a', 'b', 's')):
            base_cid = f'{parts[0]}-{parts[1][:-1]}-{parts[2]}'
    granted = _PATCH.get(cid) or _PATCH.get(base_cid)
    if not granted:
        return text
    # Only append if upstream hasn't already fixed it
    probe = granted.replace('{{', '').replace('}}', '')[:8]
    if probe and probe in text.replace('{{', '').replace('}}', ''):
        return text
    return f'{text}\n\n{granted}' if text else granted


def apply_equipment_zh_patch(cards: list[dict]) -> int:
    """In-place patch abilityText and searchText for cards in a catalog list."""
    count = 0
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        old = str(c.get('abilityText') or '').strip()
        new = patch_card_ability_text(c)
        if new != old:
            c['abilityText'] = new
            st = str(c.get('searchText') or '')
            if old and old in st and new not in st:
                c['searchText'] = st.replace(old, new, 1)
            count += 1
    return count
