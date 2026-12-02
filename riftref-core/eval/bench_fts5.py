#!/usr/bin/env python3
"""Offline A/B benchmark: current riftsearch.search vs FTS5 Field-Weighted BM25."""
import os
import re
import statistics
import sys
import time

sys.path.insert(0, '/home/ubuntu/codeproject/riftref-qq-official')
os.environ['RIFTREF_DATA_DIR'] = '/home/ubuntu/riftref-data/current'

import riftsearch  # noqa: E402
from riftref_core.fts_search import FieldWeightedFTS  # noqa: E402


def build_faq_eval_cases(items):
    """Extract real FAQ items with explicit questions and create shortened/colloquial queries."""
    cases = []
    for item in items:
        if item.get('kind') != 'FAQ':
            continue
        title = str(item.get('title') or '').strip()
        text = str(item.get('text') or '').strip()
        m = re.search(r'(?:问|Q|问题\s*[\d.]+)\s*[:：]\s*([^？?\n]{6,80}[？?]?)', text)
        if not m:
            continue
        q = m.group(1).strip()
        # Strip quoted card names to simulate colloquial / card-name-missing queries
        q_stripped = re.sub(r'[“"《【][^”"》】]{1,20}[”"》】]', '', q).strip()
        if len(q_stripped) >= 6:
            cases.append((q_stripped, item.get('href') or title))
    return cases


def eval_method(name, fn, cases):
    r1 = r5 = 0
    mrr_sum = 0.0
    latencies = []
    for query, gold_href in cases:
        t0 = time.perf_counter()
        results = fn(query)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        hrefs = [r.get('href') or r.get('source_url', '').removeprefix('https://riftref.org') or r.get('title')
                 for r in results]
        rank = next((i for i, h in enumerate(hrefs, 1) if h == gold_href), None)
        if rank is not None:
            if rank == 1:
                r1 += 1
            if rank <= 5:
                r5 += 1
            mrr_sum += 1.0 / rank
    n = len(cases)
    latencies.sort()
    p50 = statistics.median(latencies) if latencies else 0.0
    p95 = latencies[int(len(latencies) * 0.95)] if latencies else 0.0
    print(f'{name:28s} | n={n:3d} | R@1={r1/n:.3f} | R@5={r5/n:.3f} | MRR={mrr_sum/n:.3f} | p50={p50:.2f}ms | p95={p95:.2f}ms')
    return r1 / n, r5 / n, mrr_sum / n


def main():
    items = riftsearch.DATA.get('items', [])
    t0 = time.perf_counter()
    fts = FieldWeightedFTS(items)
    build_ms = (time.perf_counter() - t0) * 1000.0
    print(f'FTS5 index built in {build_ms:.1f}ms (total items={len(items)})\n')

    cases = build_faq_eval_cases(items)
    print('=== Offline A/B Benchmark: FAQ Queries (card names stripped) ===')
    b_r1, b_r5, b_mrr = eval_method(
        'Baseline (prod riftsearch)',
        lambda q: riftsearch.search('faq', query=q, limit=5),
        cases,
    )
    f_r1, f_r5, f_mrr = eval_method(
        'FTS5 Field-Weighted BM25',
        lambda q: fts.search(q, kind='FAQ', limit=5),
        cases,
    )
    print(f'\nDelta (FTS5 - Baseline): R@1={f_r1-b_r1:+.3f} | R@5={f_r5-b_r5:+.3f} | MRR={f_mrr-b_mrr:+.3f}')
    fts.close()


if __name__ == '__main__':
    main()
