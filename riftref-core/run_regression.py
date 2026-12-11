#!/usr/bin/env python3
"""One-command live regression suite against the shared Judge bridge (127.0.0.1:8092)."""
import argparse
import json
import sys
import time
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8092/v1/judge"

CASES = [
    {
        "id": "orange-rengar-8-might",
        "question": "A玩家7战力单位进攻B玩家控制的有一个迅捷蟹的祖安地沟，B玩家有一个远见面具，A玩家征服成功触发祖安地沟时，B玩家响应打出橙狮子狗到战场，最后橙狮子狗是多少战力？",
        "must_contain": ["8", "雷恩加尔"],
        "must_not_contain": ["无法仅凭", "不能确定"],
    },
    {
        "id": "graves-vs-ahri-legend",
        "question": "男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的",
        "must_contain": ["九尾妖狐", "先结算"],
        "must_not_contain": [],
    },
    {
        "id": "yellow-kennen-vs-gust",
        "question": "翻出待命的黄凯南眩晕对手单位，对手反应罡风凯南，还会眩晕吗？",
        "must_contain": ["不会", "凯南"],
        "must_not_contain": [],
    },
    {
        "id": "unexecutable-card-played",
        "question": "当我使用了一张卡牌，但其所有效果都无法执行，我是否成功打出了它？",
        "must_contain": ["打出", "结算"],
        "must_not_contain": [],
    },
    {
        "id": "lillia-mirror-image-farsight",
        "question": "玩家A操控远见面具和莉莉娅 仙灵小鹿，A的回合中，他移动莉莉娅进攻对手7战力防守的战场a，在移动效果和远见面具结算后，打出镜中幻影指定战场a和莉莉娅和基地的精灵，此后无动作。简述结算过程。",
        "must_contain": ["远见面具", "7"],
        "must_not_contain": ["同句已指明卡名"],
    },
    {
        "id": "falcon-dance-destination",
        "question": "隼舞打出时需要指定移动单位的目的地吗?",
        "must_contain": ["需要", "355.4"],
        "must_not_contain": ["不需要"],
    },
    {
        "id": "malevolent-stranger-vs-gust",
        "question": "翻出待命牌祸心陌客回手对手单位，对手反应罡风他，还能回手吗？",
        "must_contain": ["不能", "811.1.d.3"],
        "must_not_contain": [],
    },
    {
        "id": "abandoned-hall-ride-the-wind",
        "question": "御风从废弃大厅离开加战力吗，还是从别的地方御风到废弃大厅加战力",
        "must_contain": ["废弃大厅", "驭风而行"],
        "must_not_contain": ["离开的那次可以加战力"],
    },
    {
        "id": "void-gate-divided-damage",
        "question": "我使用灼热焦土，对虚空之门上的敌方一个3战力单位分配2点伤害，一个4战力单位分配3点伤害。敌方两个单位会被摧毁吗",
        "must_contain": ["不会"],
        "must_not_contain": ["两个单位都会被摧毁"],
    },
]


def run_case(url, case, timeout):
    req = urllib.request.Request(
        url,
        data=json.dumps({"question": case["question"], "no_cache": True}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    elapsed = time.monotonic() - t0
    text = str(data.get("text") or "")
    missing = [s for s in case["must_contain"] if s not in text]
    forbidden = [s for s in case["must_not_contain"] if s in text]
    ok = not missing and not forbidden and bool(text.strip())
    return ok, elapsed, missing, forbidden, text


def main():
    parser = argparse.ArgumentParser(description="Run live RiftRef Judge regression cases.")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--timeout", type=int, default=150)
    parser.add_argument("--case", default="", help="Run only one case by id")
    args = parser.parse_args()

    selected = [c for c in CASES if not args.case or c["id"] == args.case]
    if not selected:
        print(f"Unknown case id: {args.case}", file=sys.stderr)
        return 2

    passed = 0
    for case in selected:
        try:
            ok, elapsed, missing, forbidden, text = run_case(args.url, case, args.timeout)
        except Exception as exc:
            print(f"[FAIL] {case['id']}: {type(exc).__name__}: {exc}")
            continue
        status = "PASS" if ok else "FAIL"
        if ok:
            passed += 1
        print(f"[{status}] {case['id']} ({elapsed:.1f}s)")
        if missing:
            print(f"       missing: {missing}")
        if forbidden:
            print(f"       forbidden: {forbidden}")
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        print(f"       summary: {first[:140]}")

    print(f"\nResult: {passed}/{len(selected)} passed")
    return 0 if passed == len(selected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
