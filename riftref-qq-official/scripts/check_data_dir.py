"""Preflight an external RIFTREF_DATA_DIR before switching the bot.

Usage: check_data_dir.py <dir>

The argument may be the directory holding the five files, or a staging
directory that contains a ``current`` symlink.  Only counts, paths and status
lines are printed; card text is never echoed.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import datafiles

REPORT = ROOT / 'reports' / 'held-out-card-recognition-21i-final.json'


def count_of(path):
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ('cards', 'items'):
        if isinstance(payload.get(key), list):
            return len(payload[key])
    return None


def read_group(directory):
    parsed = {}
    problems = []
    for key, name in datafiles.FILES.items():
        path = directory / name
        if not path.is_file():
            problems.append(f'{name}: 文件不存在')
            continue
        if path.stat().st_size > datafiles.MAX_FILE_BYTES:
            problems.append(f'{name}: 超过 64 MB')
            continue
        try:
            parsed[key] = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, RecursionError):
            problems.append(f'{name}: 无法读取或 JSON 无效')
    return parsed, problems


def resolve_target(argument):
    target = Path(argument)
    if not (target / 'cards-catalog.json').is_file() and (target / 'current').exists():
        target = target / 'current'
    return target.resolve(strict=True)


def run(command, env):
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True,
                            text=True, timeout=600)
    return result.returncode, result.stdout, result.stderr


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print('用法: check_data_dir.py <dir>')
        return 2
    try:
        directory = resolve_target(argv[0])
    except (OSError, RuntimeError):
        print(f'data_dir=无法解析: {argv[0]}')
        return 1
    print(f'data_dir={directory}')
    print(f'revision={directory.name}')

    baseline, baseline_problems = read_group(ROOT / 'data')
    if baseline_problems:
        print('builtin=invalid ' + '; '.join(baseline_problems))
        return 1
    dataset, problems = read_group(directory)
    if problems:
        print('validation=failed')
        for problem in problems:
            print(f'problem={problem}')
        return 1

    for key, name in datafiles.FILES.items():
        external = count_of(directory / name)
        builtin = count_of(ROOT / 'data' / name)
        if external is None:
            print(f'file={name} count=n/a builtin={builtin}')
        else:
            print(f'file={name} count={external} builtin={builtin}')

    reasons = datafiles.validate_dataset(dataset, baseline)
    if reasons:
        print('validation=failed')
        for reason in reasons:
            print(f'problem={reason}')
        return 1
    print('validation=ok')

    env = os.environ.copy()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['RIFTREF_DATA_DIR'] = str(directory)
    probe = ("import json,datafiles;"
             "print(json.dumps(datafiles.load_dataset()['source'],ensure_ascii=False))")
    code, stdout, stderr = run([sys.executable, '-c', probe], env)
    if code != 0:
        print('loader=failed')
        print(stderr.strip().splitlines()[-1] if stderr.strip() else 'unknown')
        return 1
    source = json.loads(stdout.strip().splitlines()[-1])
    if source.get('kind') != 'external' or source.get('revision') != directory.name:
        print(f"loader=fallback reason={source.get('fallback_reason')}")
        return 1
    print(f"loader=external revision={source['revision']}")

    code, stdout, _ = run([sys.executable, 'scripts/simulate.py'], env)
    summary = next((line for line in reversed(stdout.splitlines())
                    if line.startswith('SUMMARY ')), 'SUMMARY missing')
    print(f'simulate={summary}')
    if code != 0 or summary != 'SUMMARY 12/12 PASS':
        return 1

    original = REPORT.read_bytes() if REPORT.exists() else None
    original_sha = hashlib.sha256(original or b'').hexdigest()
    backup = None
    if original is not None:
        handle = tempfile.NamedTemporaryFile(delete=False)
        handle.write(original)
        handle.close()
        backup = Path(handle.name)
    try:
        code, stdout, _ = run([sys.executable, 'scripts/evaluate_heldout_21i.py'], env)
        summary = {}
        for line in reversed(stdout.splitlines()):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict) and 'card_metrics' in candidate:
                summary = candidate
                break
        metrics = summary.get('card_metrics', {})
        false_interruptions = summary.get('ordinary_false_interruptions')
        print(f"heldout=TP{metrics.get('tp')}/FP{metrics.get('fp')}/FN{metrics.get('fn')} "
              f"false_interruptions={false_interruptions}")
        if code != 0 or metrics != {'tp': 49, 'fp': 0, 'fn': 0} or false_interruptions != 0:
            return 1
        current_sha = (hashlib.sha256(REPORT.read_bytes()).hexdigest()
                       if REPORT.exists() else hashlib.sha256(b'').hexdigest())
        if backup is not None:
            shutil.copyfile(backup, REPORT)
        restored_sha = (hashlib.sha256(REPORT.read_bytes()).hexdigest()
                        if REPORT.exists() else hashlib.sha256(b'').hexdigest())
        print(f'report_sha_unchanged={str(current_sha == original_sha).lower()} '
              f'restored={str(restored_sha == original_sha).lower()}')
        if current_sha != original_sha or restored_sha != original_sha:
            return 1
    finally:
        if backup is not None:
            current = hashlib.sha256(REPORT.read_bytes()).hexdigest() if REPORT.exists() else hashlib.sha256(b'').hexdigest()
            if current != original_sha:
                shutil.copyfile(backup, REPORT)
            backup.unlink(missing_ok=True)

    code, stdout, _ = run([sys.executable, 'scripts/evaluate_citation_alignment.py'], env)
    tail = '\n'.join(stdout.splitlines()[-3:])
    print('citation=' + ' | '.join(line.strip() for line in tail.splitlines()))
    if (code != 0 or 'case_count=24' not in stdout
            or 'after:  correct_retained=12/12 wrong_fixed=12/12 wrong_target_hit=12/12'
            not in stdout):
        return 1
    print('result=PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
