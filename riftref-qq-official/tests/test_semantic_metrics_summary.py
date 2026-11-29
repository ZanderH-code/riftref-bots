import json
import unittest
from unittest.mock import patch

from scripts.semantic_metrics_summary import main, summarize


class SemanticMetricsSummaryTests(unittest.TestCase):
    def test_summarize_counts_anonymous_stage_metrics(self):
        rows = [
            'stage=semantic status=ok reason=none elapsed_ms=120.0',
            'stage=semantic status=ok reason=none elapsed_ms=240.0',
            'stage=semantic status=fallback reason=timeout elapsed_ms=12000.0',
            'stage=semantic status=fallback reason=invalid_json elapsed_ms=300.0',
            'stage=semantic status=skipped reason=all_rule_mentions_exact elapsed_ms=0.0',
            'unrelated raw question=do not parse this',
        ]
        summary = summarize(rows)
        self.assertEqual(summary, {
            'ok': 2, 'skipped': 1, 'timeout': 1, 'error': 1,
            'measured_requests': 4, 'p50_ms': 240.0, 'p95_ms': 12000.0,
        })
        self.assertNotIn('question', json.dumps(summary))

    def test_main_only_prints_aggregates(self):
        completed = type('Result', (), {
            'returncode': 0,
            'stdout': 'stage=semantic status=ok reason=none elapsed_ms=40.0\n',
        })()
        with patch('scripts.semantic_metrics_summary.subprocess.run', return_value=completed):
            with patch('builtins.print') as output:
                main()
        result = json.loads(output.call_args.args[0])
        self.assertEqual(result['ok'], 1)
        self.assertEqual(set(result), {
            'ok', 'skipped', 'timeout', 'error', 'measured_requests', 'p50_ms', 'p95_ms'
        })


if __name__ == '__main__':
    unittest.main()
