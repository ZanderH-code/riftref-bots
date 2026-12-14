import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/tmp")) / "riftref-monitor-failures"
OUTBOX_DIR = Path(os.environ.get("X_OUTBOX_DIR", "/home/ubuntu/riftref-bot/x-outbox"))


def read_health(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def check_heartbeat(path, max_age_seconds, label, now=None):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ts = float(data["ts"])
        ok = bool(data.get("ok"))
    except (OSError, ValueError, KeyError, TypeError):
        return f"{label}心跳异常"
    current = time.time() if now is None else float(now)
    if not ok:
        return f"{label}运行报错"
    if current - ts > max_age_seconds:
        return f"{label}心跳超时"
    return None


def problems():
    result = []
    if not read_health("http://127.0.0.1:8080/monitor/health"):
        result.append("机器人或 QQ 连接异常")
    if os.environ.get("RIFTREF_SEARCH_API", "").strip().lower() != "inprocess":
        if not read_health("http://127.0.0.1:8091/v1/health"):
            result.append("资料查询服务异常")
    bridge_health = os.environ.get("JUDGE_BRIDGE_HEALTH_URL", "http://127.0.0.1:8092/v1/health").strip()
    if bridge_health and not read_health(bridge_health):
        result.append("共享裁判桥接服务异常")
    for fname, max_age, label in (
        ("discord-heartbeat.json", 600, "Discord 监控"),
        ("x-heartbeat.json", 3600, "X 监控"),
    ):
        issue = check_heartbeat(OUTBOX_DIR / fname, max_age, label)
        if issue:
            result.append(issue)
    return result


def main():
    url = os.environ.get("RIFTREF_HEARTBEAT_URL", "").strip().rstrip("/")
    if not url.startswith("https://"):
        print("监控地址未配置或不是 HTTPS", file=sys.stderr)
        return 1
    issues = problems()
    if issues:
        try:
            failures = int(STATE.read_text()) + 1
        except (OSError, ValueError):
            failures = 1
        STATE.write_text(str(failures))
        if failures < 2:
            return 0
    else:
        STATE.unlink(missing_ok=True)
    endpoint = url + "/fail" if issues else url
    request = urllib.request.Request(endpoint, data="\n".join(issues).encode("utf-8") if issues else None)
    try:
        with urllib.request.urlopen(request, timeout=10):
            pass
    except (OSError, ValueError):
        print("监控平台连接失败", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
