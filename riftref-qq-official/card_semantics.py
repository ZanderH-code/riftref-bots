"""Hard-validated merge of model-suggested card mentions and local rule signals."""
import re
import unicodedata

from card_mentions import _approximate, _dedup


def normalize_card_name(value):
    """Compare names without punctuation, whitespace, or case distinctions."""
    if not isinstance(value, str):
        return ''
    return ''.join(char.casefold() for char in value
                   if not char.isspace() and not unicodedata.category(char).startswith('P'))


def _exact_cards(name, cards):
    target = normalize_card_name(name)
    if not target:
        return []
    matches = []
    for card in cards:
        fields = ('name', 'localizedBaseName', 'englishName', 'publicCode', 'title', 'code')
        if any(normalize_card_name(card.get(field, '')) == target for field in fields):
            matches.append(card)
    return _dedup(matches)


def _valid_span(text, value):
    return isinstance(value, str) and bool(value.strip()) and value in text


def _overlaps(left, right):
    return left[0] < right[1] and right[0] < left[1]


def merge_semantic_mentions(text, rule_mentions, semantic, cards):
    """Merge strict model JSON with rules-layer output after catalog validation.

    Invalid/non-object model responses are treated as unavailable and preserve the
    complete rules-layer result. Model-proposed identities never bypass catalog
    exact or approximate matching.
    """
    if not isinstance(semantic, dict):
        return list(rule_mentions)
    suggested = semantic.get('mentions')
    ordinary_spans = semantic.get('ordinary_spans')
    if not isinstance(suggested, list) or not isinstance(ordinary_spans, list):
        return list(rule_mentions)

    ordinary = [span for span in ordinary_spans if _valid_span(text, span)]
    semantic_cards = [item['span'] for item in suggested if isinstance(item, dict)
                      and item.get('ordinary_word') is not True
                      and _valid_span(text, item.get('span'))
                      and isinstance(item.get('card_name'), str) and item['card_name'].strip()]
    merged = []
    for item in rule_mentions:
        mention = dict(item)
        span = mention.get('mention', '')
        span_range = (text.find(span), text.find(span) + len(span)) if span and text.find(span) >= 0 else None
        is_strong = bool(mention.get('candidates')) and mention.get('status') in ('resolved', 'ambiguous', 'unknown')
        if not is_strong and span_range and any(_overlaps(span_range, (text.find(value), text.find(value) + len(value)))
                                                for value in ordinary):
            continue
        if mention.get('status') == 'unknown' and not mention.get('candidates'):
            if not span_range or not any(_overlaps(span_range, (text.find(value), text.find(value) + len(value)))
                                         for value in semantic_cards):
                continue
            mention['semantic_card_mention'] = True
        merged.append(mention)

    positions = {mention.get('mention', '') for mention in merged}
    for item in suggested:
        if not isinstance(item, dict):
            continue
        span = item.get('span')
        name = item.get('card_name')
        if not _valid_span(text, span) or not isinstance(name, str) or not name.strip():
            continue
        if item.get('ordinary_word') is True:
            continue
        start = text.find(span)
        span_range = (start, start + len(span))
        if any(_overlaps(span_range, (text.find(value), text.find(value) + len(value)))
               for value in ordinary):
            continue
        if any(mention.get('status') in ('resolved', 'ambiguous') and mention.get('candidates')
               and _overlaps(span_range, (text.find(mention.get('mention', '')),
                                          text.find(mention.get('mention', '')) +
                                          len(mention.get('mention', ''))))
               for mention in merged):
            # A local exact name/alias has a safer span boundary than a model
            # expansion that also captures nearby action/location grammar.
            continue
        existing = None
        if span in positions:
            # Existing exact/code signals remain authoritative; otherwise a
            # semantic card identity may refine the same local unknown mention.
            existing = next((mention for mention in merged if mention.get('mention') == span), None)
            if existing and existing.get('status') in ('resolved', 'ambiguous'):
                continue

        exact = _exact_cards(name, cards)
        span_exact = _exact_cards(span, cards)
        if span_exact:
            candidates = span_exact
            status = 'resolved' if len(candidates) == 1 else 'ambiguous'
        elif exact:
            # The model's spelling is accepted only when the original span is
            # independently a catalog near-match to that exact card.
            near = _approximate(span, cards)[2]
            near_ids = {candidate.get('code') or candidate.get('title') for candidate in near}
            candidates = [candidate for candidate in exact
                          if (candidate.get('code') or candidate.get('title')) in near_ids]
            if not candidates:
                continue
            # Approximate spellings always require user confirmation, even if
            # the best local match is unique.
            status = 'unknown'
        else:
            # A model's unsupported card name is not promoted to a candidate.
            continue

        if existing:
            merged.remove(existing)
        if item.get('relation') == 'same_card':
            identities = {candidate.get('code') or candidate.get('title') for candidate in candidates}
            already_present = any(
                identities & {candidate.get('code') or candidate.get('title')
                             for candidate in previous.get('candidates', [])}
                for previous in merged)
            if already_present:
                continue

        candidates_with_text = [candidate for candidate in candidates
                                if str(candidate.get('text', '')).strip()]
        if not candidates_with_text:
            merged.append({'mention': span, 'status': 'unknown', 'candidates': [],
                           'semantic_card_mention': True,
                           'interpretation': '卡面资料缺失'})
        else:
            marked = [dict(candidate, _semantic_card_verified=True)
                      for candidate in candidates_with_text]
            merged.append({'mention': span, 'status': status, 'candidates': marked,
                           'semantic_card_mention': True,
                           'interpretation': '语义识别后经卡库核验'})
        positions.add(span)

    # Deduplicate repeated spans while preserving first occurrence order.
    result = []
    seen = set()
    for mention in sorted(merged, key=lambda value: text.find(value.get('mention', ''))):
        key = mention.get('mention', '').casefold().strip()
        if key and key not in seen:
            seen.add(key)
            result.append(mention)
    return result
