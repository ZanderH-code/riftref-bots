"""Zero-dependency SQLite FTS5 field-weighted BM25 search for FAQ & Errata."""
import re
import sqlite3
import threading

_NEW_TEXT_RE = re.compile(r'\[新文本[^\]]*\]')
_FAQ_Q_RE = re.compile(r'(?:^|\n)\s*(?:Q[:：]|问[:：]|问题\s*[\d.]+\s*[:：])([^\n]{4,200})')
_TOKEN_RE = re.compile(r'[A-Za-z0-9.-]+|[\u4e00-\u9fff]{2,}')


def _extract_fields(item):
    """Extract (title, question_field, body_field) for weighted FTS5 indexing."""
    kind = str(item.get('kind') or '')
    title = str(item.get('title') or '').strip()
    parent = str(item.get('parentTitle') or '').strip()
    raw_text = str(item.get('text') or '').strip()

    # For Errata, index only [新文本] so outdated pre-errata text never pollutes matches.
    if kind == 'Errata' and _NEW_TEXT_RE.search(raw_text):
        body = _NEW_TEXT_RE.split(raw_text, 1)[1].split('▲', 1)[0].strip()
    else:
        body = raw_text

    q_match = _FAQ_Q_RE.search(raw_text)
    question = q_match.group(1).strip() if q_match else (title if kind == 'FAQ' else '')
    full_title = f'{title} {parent}'.strip()
    return full_title, question, body


class FieldWeightedFTS:
    """In-memory SQLite FTS5 index with BM25 column weights (title=4, question=3, body=1)."""

    def __init__(self, items):
        self._lock = threading.Lock()
        self._items = list(items)
        self._conn = sqlite3.connect(':memory:', check_same_thread=False)
        self._conn.execute(
            "CREATE VIRTUAL TABLE docs USING fts5("
            "idx UNINDEXED, kind UNINDEXED, title, question, body, tokenize='trigram')"
        )
        rows = []
        for idx, item in enumerate(self._items):
            kind = str(item.get('kind') or '')
            if kind not in ('FAQ', 'Errata'):
                continue
            title, question, body = _extract_fields(item)
            rows.append((idx, kind, title, question, body))
        self._conn.executemany(
            'INSERT INTO docs(idx, kind, title, question, body) VALUES (?, ?, ?, ?, ?)',
            rows,
        )

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def search(self, query, *, kind='FAQ', limit=5):
        """Return top-k items ranked by field-weighted BM25 (title=4, question=3, body=1)."""
        q = str(query or '').strip()
        if not q or limit <= 0:
            return []

        raw_terms = _TOKEN_RE.findall(q.casefold())
        # Build trigram-compatible terms (>=3 chars); also split long CJK runs into overlapping 3-grams
        fts_terms = []
        for t in raw_terms:
            if len(t) >= 3:
                if t.isascii():
                    fts_terms.append(t)
                elif len(t) <= 6:
                    fts_terms.append(t)
                else:
                    # For long Chinese phrases, use 3-char sliding chunks so partial matches hit
                    for i in range(0, min(len(t) - 2, 12), 2):
                        fts_terms.append(t[i:i + 3])
        fts_terms = list(dict.fromkeys(fts_terms))[:12]

        candidates = []
        if fts_terms:
            match_expr = ' OR '.join('"' + t.replace('"', '""') + '"' for t in fts_terms)
            try:
                with self._lock:
                    if self._conn is not None:
                        rows = self._conn.execute(
                            'SELECT idx, bm25(docs, 0.0, 0.0, 4.0, 3.0, 1.0) AS score '
                            'FROM docs WHERE docs MATCH ? AND kind = ? '
                            'ORDER BY score ASC LIMIT ?',
                            (match_expr, kind, max(limit * 4, 20)),
                        ).fetchall()
                        candidates = [(row[0], -float(row[1])) for row in rows]
            except sqlite3.Error:
                candidates = []

        # Supplement with 2-char CJK / exact substring bonus when query has short terms
        short_terms = [t for t in raw_terms if len(t) == 2]
        if not candidates and short_terms:
            scored = []
            for idx, item in enumerate(self._items):
                if item.get('kind') != kind:
                    continue
                title, question, body = _extract_fields(item)
                tl, ql, bl = title.casefold(), question.casefold(), body.casefold()
                s = sum((4.0 if t in tl else 0.0) + (3.0 if t in ql else 0.0) + (1.0 if t in bl else 0.0)
                        for t in short_terms)
                if s > 0:
                    scored.append((idx, s))
            scored.sort(key=lambda pair: -pair[1])
            candidates = scored[:limit]

        return [self._items[idx] for idx, _ in candidates[:limit] if 0 <= idx < len(self._items)]
