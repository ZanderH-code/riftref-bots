import json
import unittest

from scripts.evaluate_card_semantics import (
    DATASET, clarification_totals, clarification_totals_by_kind, evaluate_case, ideal_semantic, score,
    score_clarifications,
)


class CardEvaluationMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = {row['id']: row for row in json.loads(DATASET.read_text(encoding='utf-8'))}

    def test_unknown_must_actually_trigger_confirmation(self):
        for case_id in ('card-27', 'card-28'):
            row = self.rows[case_id]
            span = row['expected_clarifications'][0]['span']
            unknown = {'mention': span, 'status': 'unknown', 'candidates': [],
                       'semantic_card_mention': True}
            result = evaluate_case(row, [unknown])
            self.assertEqual(result['metrics'], {'tp': 0, 'fp': 0, 'fn': 0})
            self.assertEqual(result['clarifications'], {'correct': 1, 'total': 1})
            self.assertEqual(result['false_interruption'], 0)
            self.assertEqual(evaluate_case(row, [])['clarifications']['correct'], 0)
            unknown['status'] = 'resolved'
            self.assertEqual(evaluate_case(row, [unknown])['clarifications']['correct'], 0)

    def test_prefix_requires_both_candidates_and_confirmation(self):
        row = self.rows['card-20']
        gold = row['expected_clarifications']
        candidates = [{'title': name, 'code': str(index)}
                      for index, name in enumerate(gold[0]['candidates'])]
        mention = {'mention': '魅惑', 'status': 'ambiguous', 'candidates': candidates}
        self.assertEqual(score_clarifications(row['question'], [mention], gold)['correct'], 1)
        self.assertEqual(evaluate_case(row, [mention])['metrics'], {'tp': 0, 'fp': 0, 'fn': 1})
        mention['candidates'] = candidates[:1]
        self.assertEqual(score_clarifications(row['question'], [mention], gold)['correct'], 0)
        mention['candidates'] = candidates
        mention['status'] = 'resolved'
        self.assertEqual(score_clarifications(row['question'], [mention], gold)['correct'], 0)
        self.assertEqual(evaluate_case(row, [mention])['metrics'], {'tp': 0, 'fp': 1, 'fn': 1})
        self.assertEqual(score([], row['expected_cards']), {'tp': 0, 'fp': 0, 'fn': 1})

    def test_identity_scoring_and_ordinary_interruptions_remain_independent(self):
        card = {'title': '回音击', 'code': '1'}
        wrong = {'title': '增援', 'code': '2'}
        mentions = [{'mention': '回音击', 'status': 'resolved', 'candidates': [card]},
                    {'mention': '增援', 'status': 'resolved', 'candidates': [wrong]}]
        self.assertEqual(score(mentions, ['回音击', '魔腾']), {'tp': 1, 'fp': 1, 'fn': 1})
        ordinary = self.rows['rule-01']
        self.assertEqual(evaluate_case(ordinary, [{'mention': '法术', 'status': 'ambiguous',
                                                   'candidates': []}])['false_interruption'], 1)

    def test_ideal_semantics_preserves_expected_unknown_span(self):
        row = self.rows['card-27']
        local = [{'mention': '冰霜射手', 'status': 'unknown', 'candidates': []},
                 {'mention': '普通词', 'status': 'unknown', 'candidates': []}]
        self.assertEqual(ideal_semantic(row, local)['ordinary_spans'], ['普通词'])

    def test_kind_breakdown_counts_each_annotation_independently(self):
        unknown_row = self.rows['card-27']
        unknown = {'mention': '冰霜射手', 'status': 'unknown', 'candidates': [],
                   'semantic_card_mention': True}
        results = [evaluate_case(unknown_row, [unknown]),
                   evaluate_case(self.rows['card-28'], []),
                   evaluate_case(self.rows['card-20'], [])]
        self.assertEqual(clarification_totals(results),
                         {'correct': 1, 'total': 3, 'accuracy': 1 / 3})
        self.assertEqual(clarification_totals_by_kind(results), {
            'unknown': {'correct': 1, 'total': 2, 'accuracy': 0.5},
            'ambiguous_prefix': {'correct': 0, 'total': 1, 'accuracy': 0.0},
        })
        empty = clarification_totals_by_kind([])
        self.assertIsNone(empty['unknown']['accuracy'])
        self.assertEqual(empty['ambiguous_prefix']['total'], 0)

    def test_aggregate_accuracy_and_empty_denominator(self):
        self.assertEqual(clarification_totals([
            {'clarifications': {'correct': 1, 'total': 1}},
            {'clarifications': {'correct': 0, 'total': 2}},
        ]), {'correct': 1, 'total': 3, 'accuracy': 1 / 3})
        self.assertEqual(clarification_totals([]), {'correct': 0, 'total': 0, 'accuracy': None})


if __name__ == '__main__':
    unittest.main()
