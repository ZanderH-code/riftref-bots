import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("STATE_DIRECTORY", "/var/tmp")) / "riftref-monitor-failures"

def read_health(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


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
