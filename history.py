#!/usr/bin/env python3
"""data.json の毎日の記録（履歴）を貯める。

data.json は実行のたびに上書きされるので、「1ヶ月前のスコアはいくつだったか」
「雇用者数は後からどう改定されたか」が分からない。そこで1日1行の記録を別の場所
（GitHub の data-history ブランチ）に貯め、画面には直近の分だけを history.json で渡す。

    <履歴フォルダ>/history/2026.jsonl    1日1行。同じ日にもう一度実行したら、その日の行を置き換える
    <履歴フォルダ>/vintages/PAYEMS.jsonl 雇用者数（前月差）の直近3ヶ月。値が変わったときだけ1行足す

使い方:  python3 history.py --data _site/data.json --dir _history --out _site/history.json

履歴には第三者のデータ（株価指数など）に由来する値が入るので、リポジトリとサイトを
非公開にするまでは貯めない（ワークフローの側で、公開の間はこのスクリプトを呼ばない）。
通信はしない。依存は Python 標準ライブラリのみ。
"""
import argparse
import datetime
import json
import os
import sys

EXPORT_DAYS = 400        # 画面に渡す日数
MONTH_AGO_DAYS = 30      # 「1ヶ月前」= この日数だけ前の日、またはそれ以前で最も新しい記録
VINTAGE_SERIES = "PAYEMS"
VINTAGE_MONTHS = 3       # 改定を追う月数（雇用統計は、発表のたびに前の2ヶ月分が改定される）
SCORE_KEYS = ("policy", "momentum", "labor", "wage", "market", "nikkei")


# ── 1日分の行を作る ───────────────────────────────────────

def _latest(entry):
    obs = (entry or {}).get("observations") or []
    return {"date": obs[-1]["date"], "value": obs[-1]["value"]} if obs else None


def _round(v, digits=4):
    return None if v is None else round(v, digits)


def _nowcast(nc):
    """ナウキャストのうち、実績がまだ出ていない最初の月（＝次に発表される分）の予測。"""
    if not nc:
        return None
    out = {"as_of": nc.get("as_of")}
    for key in ("cpi_core", "pce_core"):
        out[key] = None
        for month in nc.get("months") or []:
            v = month.get(key)
            if v and v.get("yoy") is not None and v.get("actual_yoy") is None and v.get("actual_mom") is None:
                out[key] = {"month": month.get("month"), "yoy": v["yoy"], "mom": v.get("mom")}
                break
    return out


def make_row(bundle):
    """data.json（derived 入り）から、その日の記録（dict）を作る。"""
    derived = bundle["derived"]
    forecast = derived.get("forecast") or {}
    row = {
        "date": derived["today"],
        "generated_at": bundle.get("generated_at"),
        "scores": {k: _round((forecast.get(k) or {}).get("score")) for k in SCORE_KEYS},
        "labels": {k: (forecast.get(k) or {}).get("label") for k in SCORE_KEYS},
    }

    ff = derived.get("ff_path")
    row["ff"] = None if not ff else {
        "as_of": ff.get("asOf"),
        "effr": ff.get("effr"),
        "delta12m": _round(ff.get("delta12m"), 2),
        "implied": {c["month"]: c["implied"] for c in ff.get("contracts") or []},
        "meetings": [{"date": m["date"], "r_start": _round(m.get("rStart")), "r_end": _round(m.get("rEnd")),
                      "diff_bp": _round(m.get("diffBp"), 2)} for m in ff.get("meetings") or []],
    }

    # 実績カードの系列（前年比・前月差など、カードに出している単位）と、予測用の系列（水準）の最新値
    row["series"] = {sid: _latest(e) for sid, e in (bundle.get("series") or {}).items()}
    row["levels"] = {sid: _latest(e) for sid, e in (bundle.get("forecast_series") or {}).items()}
    row["nowcast"] = _nowcast(bundle.get("nowcast"))

    # 金利のカードの判定（値そのものは levels に入っている）
    rates = derived.get("rates") or {}
    row["rates"] = {key: (rates.get(key) or {}).get("label") for key in ("curve", "decomp", "termPremium")}

    row["daily"] = {
        sid: None if not v else {"date": v["last"]["date"], "value": v["last"]["value"],
                                 "chg1m": _round(v.get("chg1m")), "label": v.get("label")}
        for sid, v in (derived.get("daily") or {}).items()}
    row["auctions"] = {
        term: None if not a else {"date": a["last"]["date"], "high_yield": a["last"]["high_yield"],
                                  "score": _round(a.get("score")), "label": a.get("label"),
                                  "outdated": a.get("outdated")}
        for term, a in (derived.get("auctions") or {}).items()}
    return row


# ── ファイルの読み書き ────────────────────────────────────

def read_jsonl(path):
    """1行1件の JSON を読む。ファイルが無ければ空。読めない行は飛ばす（1行の破損で全部を失わない）。"""
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    print(f"  [history] {os.path.basename(path)}: 読めない行を飛ばしました")
    except OSError:
        pass
    return rows


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def year_path(history_dir, year):
    return os.path.join(history_dir, "history", f"{year}.jsonl")


def upsert(rows, row):
    """rows（日付の昇順）に row を入れる。同じ日付の行があれば置き換える。"""
    kept = [r for r in rows if r.get("date") != row["date"]]
    kept.append(row)
    kept.sort(key=lambda r: r.get("date") or "")
    return kept


def _without_time(row):
    return {k: v for k, v in row.items() if k != "generated_at"}


def record(history_dir, row):
    """その日の行を、その年のファイルに書く。内容が変わったら True。

    生成時刻（generated_at）だけが違うときは書き換えない（1日に何度も実行するので、
    値が同じなら履歴のコミットを増やさない）。
    """
    path = year_path(history_dir, row["date"][:4])
    before = read_jsonl(path)
    same_day = next((r for r in before if r.get("date") == row["date"]), None)
    if same_day is not None and _without_time(same_day) == _without_time(row):
        return False
    write_jsonl(path, upsert(before, row))
    return True


# ── 改定の記録（ビンテージ） ──────────────────────────────

def vintage_path(history_dir):
    return os.path.join(history_dir, "vintages", f"{VINTAGE_SERIES}.jsonl")


def record_vintage(history_dir, bundle):
    """雇用者数（前月差）の直近3ヶ月を、前回の記録から変わっていれば1行足す。足したら True。"""
    obs = ((bundle.get("series") or {}).get(VINTAGE_SERIES) or {}).get("observations") or []
    if not obs:
        return False
    current = {o["date"]: o["value"] for o in obs[-VINTAGE_MONTHS:]}
    path = vintage_path(history_dir)
    rows = read_jsonl(path)
    if rows and rows[-1].get("obs") == current:
        return False
    rows.append({"recorded": bundle["derived"]["today"], "obs": current})
    write_jsonl(path, rows)
    return True


def revisions(vintages):
    """最新の記録で、前の記録から値が変わった月（＝改定された月）を新しい順に返す。

    最新の記録で初めて現れた月（新しく発表された月）は、改定ではないので含めない。
    """
    if len(vintages) < 2:
        return []
    new, old = vintages[-1]["obs"], vintages[-2]["obs"]
    return [{"date": d, "old": old[d], "new": new[d], "recorded": vintages[-1]["recorded"]}
            for d in sorted(new, reverse=True) if d in old and old[d] != new[d]]


# ── 画面に渡す分 ──────────────────────────────────────────

def load_recent(history_dir, today, days=EXPORT_DAYS):
    """today までの days 日分の行（日付の昇順）。年をまたぐので、前の年のファイルも読む。"""
    last = datetime.date.fromisoformat(today)
    first = (last - datetime.timedelta(days=days)).isoformat()
    rows = []
    for year in range(int(first[:4]), last.year + 1):
        rows += read_jsonl(year_path(history_dir, year))
    return [r for r in rows if first < (r.get("date") or "") <= today]


def export(history_dir, today):
    """画面に渡す history.json の中身を作る。

    scores[名前] = {"points": [{date, value}, …], "monthAgo": {date, value} か None}
      points は直近 EXPORT_DAYS 日分。monthAgo は30日前かそれ以前で最も新しい記録。
    """
    rows = load_recent(history_dir, today)
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=MONTH_AGO_DAYS)).isoformat()
    scores = {}
    for key in SCORE_KEYS:
        points = [{"date": r["date"], "value": r["scores"][key]}
                  for r in rows if (r.get("scores") or {}).get(key) is not None]
        month_ago = next((p for p in reversed(points) if p["date"] <= cut), None)
        scores[key] = {"points": points, "monthAgo": month_ago}
    ff = [{"date": r["date"], "value": r["ff"]["delta12m"]}
          for r in rows if (r.get("ff") or {}).get("delta12m") is not None]
    return {
        "as_of": today,
        "days": len(rows),
        "first_date": rows[0]["date"] if rows else None,
        "scores": scores,
        "ff_delta12m": {"points": ff,
                        "monthAgo": next((p for p in reversed(ff) if p["date"] <= cut), None)},
        "payems_revisions": revisions(read_jsonl(vintage_path(history_dir))),
    }


def update(bundle, history_dir):
    """その日の行と改定の記録を書き、画面に渡す中身を返す。(中身, 変更があったか)"""
    row = make_row(bundle)
    changed = record(history_dir, row)
    changed = record_vintage(history_dir, bundle) or changed
    return export(history_dir, row["date"]), changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="_site/data.json", help="今回作った data.json")
    ap.add_argument("--dir", default="_history", help="履歴フォルダ（data-history ブランチの中身）")
    ap.add_argument("--out", default="_site/history.json", help="画面に渡す history.json の出力先")
    args = ap.parse_args()

    with open(args.data, encoding="utf-8") as f:
        bundle = json.load(f)
    if not (bundle.get("derived") or {}).get("today"):
        sys.exit("data.json に計算結果（derived）がありません")

    payload, changed = update(bundle, args.dir)
    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"履歴: {payload['days']} 日分（{payload['first_date']} 〜 {payload['as_of']}）、"
          f"{'更新あり' if changed else '変更なし'} → {args.out}")


if __name__ == "__main__":
    main()
