import json
from pathlib import Path
import unittest

from referee import retrieve_multi_source_evidence


TARGET_CASES = [case for case in json.loads(
    (Path(__file__).parent / 'ruling-regression-draft.json').read_text())
    if case['id'] in ('movement-hidden-open-closed-control', 'hwei-embedded-rune-response',
                      'damage-cleanup', 'continuous-instructions-no-response')]


class InitialEvidenceTests(unittest.TestCase):
    def test_required_evidence_fits_initial_eight_results(self):
        for case in TARGET_CASES:
            with self.subTest(case=case['id']):
                evidence = retrieve_multi_source_evidence(case['question'], total_limit=8)
                self.assertLessEqual(len(evidence), 8)
                for required in case['required_evidence']:
                    self.assertTrue(any(
                        item.get('kind') == required['kind']
                        and item.get('href') == required['href']
                        and (not required.get('code') or item.get('code') == required['code'])
                        and all(token in item.get('text', '') for token in required.get('contains', []))
                        for item in evidence), (case['id'], required))
