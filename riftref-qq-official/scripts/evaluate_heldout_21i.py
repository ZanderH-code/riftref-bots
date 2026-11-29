"""Score the frozen 21i held-out set against rule-layer recognition only."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from card_mentions import resolve_mentions, can_skip_semantic_recognition
from scripts.evaluate_card_semantics import canonical_forms, normalize_card_name, blocks_for_confirmation

DATA = ROOT / 'tests' / 'held-out-card-recognition-21i.json'
BASELINE = ROOT / 'reports' / 'held-out-card-recognition-21i-baseline.json'
REPORT = ROOT / 'reports' / 'held-out-card-recognition-21i-final.json'
rows = json.loads(DATA.read_text(encoding='utf-8'))
baseline = json.loads(BASELINE.read_text(encoding='utf-8'))
baseline_rows = {row['id']: row for row in baseline['rows']}
results = []
for row in rows:
    mentions = resolve_mentions(row['question'])
    expected = {normalize_card_name(name) for name in row['expected']}
    found = set()
    false_positive = 0
    for mention in mentions:
        candidates = mention.get('candidates') or []
        forms = set().union(*(canonical_forms(card) for card in candidates)) if candidates else set()
        span = normalize_card_name(mention.get('mention', ''))
        matched = expected.intersection(forms | {span})
        found.update(matched)
        if row['kind'] == 'card' and candidates and not matched:
            false_positive += 1
    blocked = any(blocks_for_confirmation(row['question'], mention) for mention in mentions)
    prior_mentions = baseline_rows[row['id']]['mentions']
    old_skip = bool(prior_mentions) and all(
        mention['status'] == 'resolved' and bool(mention['candidates'])
        for mention in prior_mentions)
    old_requests = int(not old_skip)
    current_old_gate_request = int(not can_skip_semantic_recognition(mentions))
    new_requests = int(not can_skip_semantic_recognition(mentions, row['question']))
    results.append({
        'id': row['id'], 'kind': row['kind'], 'tp': len(found),
        'fp': false_positive, 'fn': len(expected - found),
        'false_interruption': int(row['kind'] == 'ordinary' and blocked),
        'old_strategy_request': old_requests,
        'current_old_gate_request': current_old_gate_request,
        'new_strategy_request': new_requests,
        'mentions': [{'mention': m['mention'], 'status': m['status'],
                      'candidates': [c.get('title') for c in m.get('candidates', [])]}
                     for m in mentions],
    })
summary = {
    'case_count': len(rows),
    'card_cases': sum(row['kind'] == 'card' for row in rows),
    'ordinary_cases': sum(row['kind'] == 'ordinary' for row in rows),
    'card_metrics': {key: sum(row[key] for row in results if row['kind'] == 'card')
                     for key in ('tp', 'fp', 'fn')},
    'ordinary_false_interruptions': sum(row['false_interruption'] for row in results),
    'semantic_skip_policy': {
        'end_to_end_before_after': {
            'request_count_before': sum(row['old_strategy_request'] for row in results),
            'request_count_after': sum(row['new_strategy_request'] for row in results),
            'card_fn_before': baseline['card_fn'],
            'card_fn_after': sum(row['fn'] for row in results if row['kind'] == 'card'),
        },
        'gate_only_on_current_mentions': {
            'old_request_count': sum(row['current_old_gate_request'] for row in results),
            'new_request_count': sum(row['new_strategy_request'] for row in results),
            'card_fn_old': sum(row['fn'] for row in results if row['kind'] == 'card'),
            'card_fn_new': sum(row['fn'] for row in results if row['kind'] == 'card'),
        },
        'old': {'request_count': sum(row['old_strategy_request'] for row in results),
                'skip_count': len(rows) - sum(row['old_strategy_request'] for row in results),
                'card_fn': baseline['card_fn'],
                'card_tp': baseline['card_tp'],
                'card_fp': sum(row['fp'] for row in baseline['rows'])},
        'new': {'request_count': sum(row['new_strategy_request'] for row in results),
                'skip_count': len(rows) - sum(row['new_strategy_request'] for row in results),
                'card_fn': sum(row['fn'] for row in results if row['kind'] == 'card'),
                'card_tp': sum(row['tp'] for row in results if row['kind'] == 'card'),
                'card_fp': sum(row['fp'] for row in results if row['kind'] == 'card')},
    },
    'rows': results,
}
REPORT.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps({key: value for key, value in summary.items() if key != 'rows'}, ensure_ascii=False))
