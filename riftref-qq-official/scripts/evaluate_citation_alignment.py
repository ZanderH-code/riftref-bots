import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.citation_benchmark import evaluate_cases


def main():
    result = evaluate_cases()
    for case in result['cases']:
        status = 'OK' if (case['retained'] if case['label'] == 'correct'
                          else case['fixed']) else 'FAIL'
        after = ', '.join(f"[{number}]" for number in case['after_numbers']) or '（无引用）'
        print(f"{case['id']:22} {case['label']:7} cited=[{case['cited_number']}] "
              f"{case['cited_title'][:28]:28} after={after:18} {status}")
    summary = result['summary']
    print(f"\ncase_count={summary['case_count']} "
          f"correct={summary['correct_count']} wrong={summary['wrong_count']}")
    print(f"before: correct_retained={summary['before']['correct_retained']}/"
          f"{summary['correct_count']} wrong_fixed={summary['before']['wrong_fixed']}/"
          f"{summary['wrong_count']}")
    print(f"after:  correct_retained={summary['after']['correct_retained']}/"
          f"{summary['correct_count']} wrong_fixed={summary['after']['wrong_fixed']}/"
          f"{summary['wrong_count']} wrong_target_hit="
          f"{summary['after']['wrong_target_hit']}/{summary['wrong_count']}")
    return 0 if (summary['after']['correct_retained'] == summary['correct_count']
                 and summary['after']['wrong_fixed'] == summary['wrong_count']
                 and summary['after']['wrong_target_hit'] == summary['wrong_count']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
