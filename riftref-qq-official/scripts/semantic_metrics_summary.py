"""Print anonymous aggregate semantic-recognition metrics from this service journal."""
import json
import math
import re
import subprocess

LINE = re.compile(
    r'\bstage=semantic status=(ok|skipped|fallback) reason=([a-z_]+) elapsed_ms=([0-9]+(?:\.[0-9]+)?)\b'
)


def percentile(values, fraction):
    values = sorted(values)
    return values[max(0, math.ceil(fraction * len(values)) - 1)] if values else 0.0


def summarize(lines):
    durations = []
    counts = {'ok': 0, 'skipped': 0, 'timeout': 0, 'error': 0}
    for line in lines:
        match = LINE.search(line)
        if not match:
            continue
        status, reason, raw_elapsed = match.groups()
        elapsed = float(raw_elapsed)
        if status == 'ok':
            counts['ok'] += 1
            durations.append(elapsed)
        elif status == 'skipped':
            counts['skipped'] += 1
        elif reason == 'timeout':
            counts['timeout'] += 1
            durations.append(elapsed)
        elif reason != 'unconfigured':
            counts['error'] += 1
            durations.append(elapsed)
    return {
        **counts,
        'measured_requests': len(durations),
        'p50_ms': percentile(durations, 0.50),
        'p95_ms': percentile(durations, 0.95),
    }


def main():
    result = subprocess.run(
        ['journalctl', '--user', '-u', 'riftref-qq-official', '--since', '24 hours ago',
         '--no-pager', '-o', 'cat'],
        check=False, capture_output=True, text=True)
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    print(json.dumps(summarize(lines), ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
