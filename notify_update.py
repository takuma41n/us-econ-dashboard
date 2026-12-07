#!/usr/bin/env python3
"""指標の新値が出たときだけ ntfy.sh にプッシュ通知を送る（GitHub Actions用）。

前回の data.json（旧）と今回生成した data.json（新）を比較し、
最新観測日が進んだ系列があれば1通にまとめて通知する。

使い方:  NTFY_TOPIC=xxx python3 notify_update.py --new _site/data.json --old prev_data.json
通知をタップしたときに開く URL は、環境変数 DASHBOARD_URL で差し替えられる。

失敗してもデプロイを壊さないよう、常に exit 0 で終わる。
"""
import argparse
import json
import os
import sys
import urllib.request

NTFY_URL = "https://ntfy.sh"
DEFAULT_DASHBOARD_URL = "https://takuma41n.github.io/us-econ-dashboard/"


def dashboard_url():
    """通知をタップしたときに開く URL。

    環境変数 DASHBOARD_URL（ワークフローがリポジトリの変数から渡す）があればそれを使う。
    配信先を変えるときに、コードを変えずに差し替えられるようにするため。
    """
    return os.environ.get("DASHBOARD_URL", "").strip() or DEFAULT_DASHBOARD_URL


def series_info(bundle):
    """通知する系列の {系列ID: (通知での名前, 書式, 頻度)}。

    定義は fetch_data.py の SERIES_DEFS だけに置いてあり、data.json の meta.series として
    渡ってくる（画面と同じ定義を使う）。
    """
    defs = (bundle.get("meta") or {}).get("series") or []
    # notify: False の系列（週に何度も更新されるもの）は通知しない
    return {d["id"]: (d.get("short") or d["name"], d["fmt"], d["freq"])
            for d in defs if d.get("notify", True)}


def fmt_value(fmt, v):
    if fmt == "man10":   # 千人 → 万人（前月差なので符号付き）
        x = round(v / 10, 1)
        return f"{x:+g}万人"
    if fmt == "man":     # 件 → 万件
        return f"{round(v / 10000, 1):g}万件"
    if fmt == "num":     # 単位なしの指数
        return f"{round(v, 2):g}"
    return f"{round(v, 1):g}%"


def fmt_date(freq, date):
    return date if freq == "w" else date[:7]  # 週次は日まで、月次/四半期は年月


def latest(series_entry):
    obs = series_entry.get("observations") or []
    return obs[-1] if obs else None


def build_message(old_bundle, new_bundle):
    lines = []
    for sid, (name, fmt, freq) in series_info(new_bundle).items():
        new_s = (new_bundle.get("series") or {}).get(sid)
        old_s = (old_bundle.get("series") or {}).get(sid)
        if not new_s or not old_s:
            continue
        nl, ol = latest(new_s), latest(old_s)
        if not nl or not ol or nl["date"] <= ol["date"]:
            continue
        # approx: 前年同月が欠損していて fetch_data.py が指数水準から補った概算値
        approx = "・概算" if nl.get("approx") else ""
        lines.append(f"{name}: {fmt_value(fmt, nl['value'])}"
                     f"（{fmt_date(freq, nl['date'])}{approx}、前回 {fmt_value(fmt, ol['value'])}）")
    return "\n".join(lines)


def send(topic, message):
    body = json.dumps({
        "topic": topic,
        "title": "米経済指標 更新",
        "message": message,
        "click": dashboard_url(),
        "tags": ["bar_chart"],
    }).encode("utf-8")
    req = urllib.request.Request(NTFY_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--new", dest="new_path", default="_site/data.json")
    ap.add_argument("--old", dest="old_path", default="prev_data.json")
    args = ap.parse_args()

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("NTFY_TOPIC 未設定 — 通知をスキップ")
        return

    try:
        with open(args.old_path, encoding="utf-8") as f:
            old_bundle = json.load(f)
    except (OSError, json.JSONDecodeError):
        print("旧 data.json が読めない（初回デプロイ等）— 通知をスキップ")
        return

    with open(args.new_path, encoding="utf-8") as f:
        new_bundle = json.load(f)
    if not series_info(new_bundle):
        print("新しい data.json に系列の定義（meta.series）が無い — 通知をスキップ")
        return

    message = build_message(old_bundle, new_bundle)
    if not message:
        print("新しい観測値なし — 通知しない")
        return

    try:
        send(topic, message)
        print("通知を送信:\n" + message)
    except Exception as e:  # 通知失敗でもデプロイは成功扱い
        print(f"ntfy送信失敗（デプロイには影響なし）: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
