"""Shared answer formatting: sequential citation renumbering & 3-section layout."""
import re

_CITATION_BRACKET = re.compile(r'\[(\d+(?:\s*,\s*\d+)*)\]')
_DISCLAIMER_SPLIT = re.compile(r'[；;，,]\s*(若(?:你)?指(?:的是)?其他[^。！？\n]*[。！？]?)')


def renumber_citations(body, sources=None):
    """Remap sparse citation numbers like [29], [1, 13] to sequential [1], [2], ...

    Returns ``(new_body, ordered_sources)`` where ``ordered_sources`` is a list
    of ``(new_num, source_dict)`` for sources actually cited (if ``sources`` is
    a list/dict indexed by 1-based ref number).
    """
    body = str(body or '')
    source_map = {}
    if isinstance(sources, dict):
        for k, v in sources.items():
            try:
                source_map[int(k)] = v
            except (TypeError, ValueError):
                pass
    elif isinstance(sources, (list, tuple)):
        for i, item in enumerate(sources, 1):
            if isinstance(item, dict):
                ref = item.get('n') or item.get('ref') or item.get('number') or item.get('id')
                try:
                    key = int(ref) if ref is not None else i
                except (TypeError, ValueError):
                    key = i
                source_map[key] = item

    mapping = {}
    order = []

    def _replace(match):
        nums = [int(n.strip()) for n in match.group(1).split(',') if n.strip().isdigit()]
        mapped = []
        for n in nums:
            if n not in mapping:
                mapping[n] = len(order) + 1
                order.append(n)
            mapped.append(str(mapping[n]))
        return '[' + ', '.join(mapped) + ']'

    new_body = _CITATION_BRACKET.sub(_replace, body)
    ordered_sources = []
    for old_num in order:
        if old_num in source_map:
            ordered_sources.append((mapping[old_num], source_map[old_num]))
    return new_body, ordered_sources


def format_ruling_answer(body, sources=None, *, max_sources=4, include_sources=True):
    """Format a ruling answer into 【结论】 / 【结算依据】 / 【参考来源】."""
    new_body, ordered_sources = renumber_citations(body, sources)
    lines = [ln.strip() for ln in new_body.splitlines() if ln.strip()]
    if not lines:
        return new_body.strip()

    conclusion = lines[0]
    rest = lines[1:]
    note = ''

    # Move inline "若指其他版本请告知" disclaimer out of the headline conclusion
    m = _DISCLAIMER_SPLIT.search(conclusion)
    if m:
        note = m.group(1).strip()
        conclusion = (conclusion[:m.start()] + conclusion[m.end():]).strip()
        if conclusion and conclusion[-1] not in '。！？':
            conclusion += '。'

    if not conclusion.startswith('【结论】'):
        conclusion = '【结论】' + conclusion

    parts = [conclusion]
    if rest:
        parts.append('【结算依据】\n' + '\n'.join(rest))
    if note:
        parts.append('注：' + note)

    if include_sources and ordered_sources:
        src_lines = []
        seen_urls = set()
        for num, item in ordered_sources:
            if not isinstance(item, dict):
                continue
            title = str(item.get('title') or '').strip()
            url = str(item.get('url') or '').strip()
            dedup_key = url or title
            if dedup_key in seen_urls:
                continue
            seen_urls.add(dedup_key)
            line = f'[{num}] {title} {url}'.strip() if url else f'[{num}] {title}'.strip()
            src_lines.append(line)
            if max_sources and len(src_lines) >= max_sources:
                break
        if src_lines:
            parts.append('【参考来源】\n' + '\n'.join(src_lines))

    return '\n\n'.join(parts)
