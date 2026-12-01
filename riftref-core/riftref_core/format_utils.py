"""Shared answer formatting: sequential citation renumbering & 3-section layout."""
import re

_CITATION_BRACKET = re.compile(r'(?<!!)\[(\d+(?:\s*(?:,|-)\s*\d+)*)\]')
_DISCLAIMER_SPLIT = re.compile(r'[；;，,]\s*(若(?:你)?指(?:的是)?其他[^。！？\n]*[。！？]?)')
_PREAMBLE_LINE = re.compile(
    r'^(?:本次只按已确认卡牌|已确认卡牌|同句已指明卡名|注：|[^\n]{1,20}按[A-Za-z\u4e00-\u9fff]+域理解为|这里将[^\n]{1,30}认定为)'
)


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
        nums = []
        for part in re.split(r'\s*,\s*', match.group(1)):
            token = part.strip()
            bounds = re.fullmatch(r'(\d+)\s*-\s*(\d+)', token)
            if bounds:
                start, end = int(bounds.group(1)), int(bounds.group(2))
                # Only expand ranges that match valid source_map keys (avoids rewriting years/damage ranges)
                if (source_map and start in source_map and end in source_map
                        and start <= end and (end - start) <= 20 and end < 1000):
                    nums.extend(range(start, end + 1))
                else:
                    return match.group(0)
            elif token.isdigit():
                n = int(token)
                if source_map and n not in source_map:
                    return match.group(0)
                nums.append(n)
        mapped = []
        for n in nums:
            if n not in mapping:
                mapping[n] = len(order) + 1
                order.append(n)
            mapped.append(str(mapping[n]))
        return '[' + ', '.join(mapped) + ']' if mapped else match.group(0)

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

    preamble_notes = []
    idx = 0
    while idx < len(lines) - 1 and _PREAMBLE_LINE.search(lines[idx]):
        preamble_notes.append(lines[idx])
        idx += 1

    conclusion = lines[idx]
    rest = lines[idx + 1:]
    notes = list(preamble_notes)

    # Move inline "若指其他版本请告知" disclaimer out of the headline conclusion
    m = _DISCLAIMER_SPLIT.search(conclusion)
    if m:
        notes.append(m.group(1).strip())
        conclusion = (conclusion[:m.start()] + conclusion[m.end():]).strip()
        if conclusion and conclusion[-1] not in '。！？':
            conclusion += '。'

    if not conclusion.startswith('【结论】'):
        conclusion = '【结论】' + conclusion

    parts = [conclusion]
    if rest:
        parts.append('【结算依据】\n' + '\n'.join(rest))
    if notes:
        parts.append('注：' + ' '.join(n.removeprefix('注：').strip() for n in notes))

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
