import unittest

from scripts.citation_benchmark import evaluate_cases


class CitationBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = evaluate_cases()

    def test_benchmark_has_balanced_cases_and_meets_rates(self):
        summary = self.result['summary']
        self.assertGreaterEqual(summary['case_count'], 15)
        self.assertEqual(summary['correct_count'], summary['wrong_count'])
        self.assertEqual(summary['after']['correct_retained'],
                         summary['correct_count'])
        # Floors at the production evidence limit; raise them when alignment improves.
        self.assertGreaterEqual(summary['after']['wrong_fixed'], 11)
        self.assertGreaterEqual(summary['after']['wrong_target_hit'], 10)

    def test_long_rule_case_is_corrected_to_core_rule(self):
        case = next(item for item in self.result['cases']
                    if item['id'] == 'q3_long_wrong')
        self.assertEqual(case['label'], 'wrong')
        self.assertNotIn(case['cited_number'], case['after_numbers'])
        self.assertEqual(case['after_numbers'], case['expected_numbers'])


if __name__ == '__main__':
    unittest.main()
