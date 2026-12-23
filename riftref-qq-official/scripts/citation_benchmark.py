"""Small, deterministic citation-alignment benchmark.

Each case starts with one sentence and one citation.  Correct cases cite a
supporting source; wrong cases cite another source from the same question.
The benchmark reports whether alignment keeps correct citations and removes
or replaces wrong ones.  It uses no model calls.
"""
import json
from pathlib import Path

import referee
from riftsearch import search


ROOT = Path(__file__).resolve().parent.parent
CASES_PATH = ROOT / 'tests' / 'citation-alignment-cases.json'


def load_cases(path=None):
    return json.loads(Path(path or CASES_PATH).read_text())


def build_evidence(question, extras=()):
    evidence = referee.retrieve_multi_source_evidence(question, total_limit=referee.INITIAL_EVIDENCE_LIMIT)
    for code in extras:
        found = search('rule', rule_number=code, limit=1)
        if found:
            evidence.extend(found[:1])
    return evidence


def identifier_index(evidence, identifier):
    kind, value = identifier.split(':', 1)
    for index, item in enumerate(evidence):
        if kind == 'code' and str(item.get('code', '')).casefold() == value.casefold():
            return index
        if kind == 'title' and value in str(item.get('title', '')):
            return index
    available = [(item.get('code'), item.get('title')) for item in evidence]
    raise KeyError(f'{identifier} not found in {available}')


def evaluate_cases(path=None):
    data = load_cases(path)
    questions = data['questions']
    cache = {}
    results = []
    for case in data['cases']:
        key = (case['question'], tuple(case.get('extras', ())))
        if key not in cache:
            cache[key] = build_evidence(questions[case['question']],
                                        case.get('extras', ()))
        evidence = cache[key]
        cited_index = identifier_index(evidence, case['cited'])
        cited_number = cited_index + 1
        expected_numbers = [identifier_index(evidence, item) + 1
                            for item in case['expected']]
        text = case['sentence'] + f'[{cited_number}]'
        aligned, refs = referee.align_citations(text, evidence)
        correct = case['cited'] in case['expected']
        retained = cited_number in refs
        fixed = cited_number not in refs
        target_hit = any(number in refs for number in expected_numbers)
        results.append({
            'id': case['id'],
            'label': 'correct' if correct else 'wrong',
            'cited_number': cited_number,
            'cited_title': str(evidence[cited_index].get('title') or ''),
            'expected_numbers': expected_numbers,
            'after_numbers': list(refs),
            'after_titles': [f"[{number}] {evidence[number - 1].get('title') or ''}"
                             for number in refs],
            'retained': retained,
            'fixed': fixed,
            'target_hit': target_hit,
        })
    correct_cases = [item for item in results if item['label'] == 'correct']
    wrong_cases = [item for item in results if item['label'] == 'wrong']
    summary = {
        'case_count': len(results),
        'correct_count': len(correct_cases),
        'wrong_count': len(wrong_cases),
        'before': {
            'correct_retained': len(correct_cases),
            'wrong_fixed': 0,
        },
        'after': {
            'correct_retained': sum(item['retained'] for item in correct_cases),
            'wrong_fixed': sum(item['fixed'] for item in wrong_cases),
            'wrong_target_hit': sum(item['target_hit'] for item in wrong_cases),
        },
    }
    return {'cases': results, 'summary': summary}
