"""In-memory SQLite FTS5 index over Riftbound Core Rules for adjacent top-k excerpts."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path

_RULE_NUM_RE = re.compile(r'^规则\s+(\d+(?:\.[0-9a-zA-Z]+)*)')
_CJK_TOKEN_RE = re.compile(r'[\u4e00-\u9fff]{2,}|[a-zA-Z0-9.]{2,}')

_STOPWORDS = {
    '可以', '能否', '是否', '如果', '此时', '时候', '什么', '怎么', '请问',
    '问题', '单位', '一张', '一名', '一个', '这个', '那个', '或者', '还是',
    '因为', '所以', '但是', '然后', '之后', '之前', '对方', '我方', '自己',
}


def _parent_rule(num: str) -> str:
    if '.' not in num:
        return ''
    return num.rsplit('.', 1)[0]


def _extract_query_terms(text: str, limit: int = 16) -> list[str]:
    seen = []
    for tok in _CJK_TOKEN_RE.findall(str(text or '')):
        if tok in _STOPWORDS or tok in seen:
            continue
        # Split long CJK spans into 2-4 char chunks for better FTS5 recall
        if len(tok) > 4 and '\u4e00' <= tok[0] <= '\u9fff':
            for sub in (tok[:2], tok[:3], tok[2:4], tok[-2:]):
                if len(sub) >= 2 and sub not in _STOPWORDS and sub not in seen:
                    seen.append(sub)
        else:
            seen.append(tok)
        if len(seen) >= limit:
            break
    return seen


class RuleExcerptIndex:
    """Fast (~1ms) FTS5 index over all core rules, returning adjacent excerpts + parent clauses."""

    def __init__(self, entries: list[dict] | None = None, data_dir: str | Path | None = None):
        self._lock = threading.Lock()
        self.by_num: dict[str, str] = {}
        self._conn = sqlite3.connect(':memory:', check_same_thread=False)
        self._conn.execute(
            'CREATE VIRTUAL TABLE rules_fts USING fts5(rule_num UNINDEXED, body, tokenize="unicode61")'
        )
        source_items = list(entries or [])
        if not any(_RULE_NUM_RE.match(str(e.get('title') or '')) for e in source_items[:200]):
            d = Path(data_dir or os.environ.get('RIFTREF_DATA_DIR') or '/home/ubuntu/riftref-data/current')
            site_search = d / 'site-search.zh-CN.json'
            if site_search.is_file():
                raw = json.loads(site_search.read_text(encoding='utf-8'))
                source_items = raw if isinstance(raw, list) else (raw.get('items') or raw.get('entries') or [])
        rows = []
        for e in source_items:
            title = str(e.get('title') or '')
            m = _RULE_NUM_RE.match(title)
            if not m:
                continue
            num = m.group(1)
            body = str(e.get('text') or '').strip()
            if not body or num in self.by_num:
                continue
            self.by_num[num] = body
            # Space-separate CJK bigrams for unicode61 FTS5 matching
            spaced = ' '.join(
                body[i:i + 2] for i in range(max(1, len(body) - 1))
                if '\u4e00' <= body[i] <= '\u9fff'
            )
            rows.append((num, f'{num} {body} {spaced}'))
        if rows:
            self._conn.executemany('INSERT INTO rules_fts(rule_num, body) VALUES (?, ?)', rows)

    def __len__(self) -> int:
        return len(self.by_num)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def retrieve(
        self,
        question: str,
        evidence: list[dict] | None = None,
        pinned_rules: list[str] | None = None,
        top_k: int = 6,
    ) -> list[tuple[str, str]]:
        selected: list[str] = []

        def _add(num: str):
            if num in self.by_num and num not in selected:
                selected.append(num)

        # 1. Always include pinned rules from routed mechanism cards
        for r in (pinned_rules or []):
            _add(r)

        # 2. FTS5 BM25 search using question + card texts
        card_texts = ' '.join(
            str(e.get('text') or '')[:200]
            for e in (evidence or [])[:6]
            if 'card' in str(e.get('kind') or '').lower()
        )
        terms = _extract_query_terms(f'{question} {card_texts}', limit=14)
        if terms and len(self.by_num) > 0:
            fts_query = ' OR '.join(f'"{t}"' for t in terms)
            try:
                with self._lock:
                    if self._conn is not None:
                        cur = self._conn.execute(
                            'SELECT rule_num FROM rules_fts WHERE rules_fts MATCH ? ORDER BY bm25(rules_fts) LIMIT ?',
                            (fts_query, top_k),
                        )
                        rows = cur.fetchall()
                    else:
                        rows = []
                for (num,) in rows:
                    _add(num)
            except sqlite3.OperationalError:
                pass

        # 3. Auto-attach parent clauses (e.g. 359.3.e for 359.3.e.10)
        expanded: list[str] = []
        for num in selected[:top_k + 3]:
            parent = _parent_rule(num)
            if parent and parent in self.by_num and parent not in expanded:
                expanded.append(parent)
            if num not in expanded:
                expanded.append(num)

        return [(num, self.by_num[num][:280]) for num in expanded[:top_k + 4]]


def format_rule_excerpts(excerpts: list[tuple[str, str]]) -> str:
    if not excerpts:
        return ''
    lines = ['【重点核心规则原文摘录（就近提示，仍以规则书全文为准）】']
    for num, body in excerpts:
        lines.append(f'- 规则 {num}：{body}')
    return '\n'.join(lines)
