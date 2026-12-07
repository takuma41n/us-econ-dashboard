#!/usr/bin/env python3
"""FREDから全指標を取得して data.json を生成する（GitHub Actions用）。

ローカルの serve.py はライブプロキシで動くのでこのスクリプトは不要。
GitHub Pages 版はこの出力（静的JSON）を読む。

使い方:  FRED_API_KEY=xxx python3 fetch_data.py --out _site/data.json
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_SERIES_RELEASE_URL = "https://api.stlouisfed.org/fred/series/release"
FRED_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"

# (series_id, units, 遡り月数) — index.html の SERIES 定義と対応
SERIES = [
    ("PCEPILFE", "pc1", 30),
    ("CPILFESL", "pc1", 30),
    ("UNRATE", "lin", 30),
    ("PAYEMS", "chg", 30),
    ("ICSA", "lin", 14),
    ("ECIWAG", "pc1", 42),
    ("CES0500000003", "pc1", 30),
]

# 予測セクション用の系列（カード表示なし・リリース日不要）
# index.html の FORECAST_SERIES 定義と対応
FORECAST_SERIES = [
    ("PCEPILFE", "lin", 30),      # コアPCE指数水準 → 3m/6m年率換算
    ("CPILFESL", "lin", 30),      # コアCPI指数水準 → 同上
    ("EFFR", "lin", 3),           # 実効FF金利
    ("NROU", "lin", 18),          # 自然失業率（CBO・四半期）
    ("DGS2", "lin", 3),           # 2年債利回り
    ("DGS10", "lin", 3),          # 10年債利回り（実質金利カードの名目分解用）
    ("DFII10", "lin", 13),        # 10年実質金利（TIPS利回り。専用カードに1年推移）
    ("EXPINF1YR", "lin", 6),      # 1年期待インフレ（クリーブランド連銀モデル）
    ("SP500", "lin", 15),         # S&P500（125日MA・52週高値の計算に約14ヶ月必要）
    ("VIXCLS", "lin", 2),         # VIX
    ("BAMLH0A0HYM2", "lin", 13),  # ハイイールド債OAS（信用ストレス。専用カードに1年推移）
    ("NIKKEI225", "lin", 15),     # 日経225（125日MA・52週高値・実現ボラ用）
    ("CES0500000003", "lin", 30), # 平均時給の水準 → 賃金モメンタム
    ("ECIWAG", "lin", 42),        # ECI指数水準（四半期） → 賃金モメンタム
    ("SAHMREALTIME", "lin", 18),  # サームルール（リアルタイム公式値） → 雇用モメンタム
]

# 取得できなくてもビルドを止めない予測用系列（index.html 側に代替計算がある）
OPTIONAL_FORECAST_SERIES = {"SAHMREALTIME"}

# 前年比カードの系列のうち、指数水準も取得しているもの。FRED の units=pc1 は
# 前年同月が欠損していると値を返さない（例: 2025年10月分が公表されていないため、
# 2026年10月のコアCPI前年比が出ない）ので、水準から補う。
YOY_PATCH_SERIES = ("PCEPILFE", "CPILFESL", "CES0500000003", "ECIWAG")

# ドル円（日経センチメントの円成分）。FREDのDEXJPUSは週次公表で約1週間
# 遅れるため、ECB公式参照レートを日次で返す frankfurter.dev を使う。
FRANKFURTER_URL = "https://api.frankfurter.dev/v1"

# クリーブランド連銀インフレ・ナウキャスト（公開JSON・認証不要）
NOWCAST_URLS = {
    "mom": "https://www.clevelandfed.org/-/media/files/webcharts/inflationnowcasting/nowcast_month.json?sc_lang=en",
    "yoy": "https://www.clevelandfed.org/-/media/files/webcharts/inflationnowcasting/nowcast_year.json?sc_lang=en",
}
NOWCAST_MEASURES = {
    "CPI Inflation": "cpi",
    "Core CPI Inflation": "cpi_core",
    "PCE Inflation": "pce",
    "Core PCE Inflation": "pce_core",
}

# CME 30日FF金利先物（ZQ）。CME公式APIはボット対策で自動取得不可のため、
# Yahoo Finance のチャートAPI（無認証・遅延データ）から限月ごとに取得する。
# 決済価格 = 100 −（当該月のEFFR日次平均）なので、含意金利 = 100 − 価格。
YAHOO_CHART_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/"
                   "{symbol}?range=5d&interval=1d")
FF_MONTH_CODES = "FGHJKMNQUVXZ"  # 限月コード: F=1月 … Z=12月

# 米国債の入札結果（無認証・公式）。TreasuryDirect（財務省の入札システム）を主に使い、
# 取得できないか古いときは Fiscal Data の auctions_query も試す。Fiscal Data は
# 2026年10月下旬の入札分でデータセット全体の更新が止まり、単独では古さに気づけなかった。
# どちらも発表済みで未実施の入札を含むので「次回入札」にも使える。
TREASURYDIRECT_URL = "https://www.treasurydirect.gov/TA_WS/securities"
AUCTIONS_URL = ("https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
                "v1/accounting/od/auctions_query")
AUCTION_TERMS = ("10-Year", "30-Year")  # 当初の年限（リオープンも同じ値）
# 10年債・30年債は毎月入札がある。最新の結果がこれより古ければ取得元の停止を疑う
# （index.html の AUCTION_STALE_DAYS と対応）
AUCTION_STALE_DAYS = 45


def load_api_key():
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "config.json"), encoding="utf-8") as f:
            key = json.load(f).get("fred_api_key", "").strip()
            if key and key != "YOUR_API_KEY_HERE":
                return key
    except (OSError, json.JSONDecodeError):
        pass
    return None


def start_date(months_back):
    d = datetime.date.today()
    y, m = d.year, d.month - months_back
    while m <= 0:
        y -= 1
        m += 12
    return f"{y:04d}-{m:02d}-01"


def fred_get(url, params):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{qs}",
                                 headers={"User-Agent": "econ-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch(api_key, series_id, units, months_back):
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "units": units,
        "observation_start": start_date(months_back),
    }
    if series_id == "NROU":
        # CBO推計は将来四半期の予測値も返すため、今日までに限定する
        params["observation_end"] = datetime.date.today().isoformat()
    data = fred_get(FRED_URL, params)
    return {
        "series_id": series_id,
        "units": units,
        "observations": [
            {"date": o["date"], "value": float(o["value"])}
            for o in data.get("observations", [])
            if o.get("value") not in (".", "", None)
        ],
    }


def fetch_release_info(api_key, series_id, _memo={}):
    """系列の公開日(直近)と次回公開予定日を返す。取得失敗は None。"""
    rel = fred_get(FRED_SERIES_RELEASE_URL, {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
    })["releases"][0]
    rid = rel["id"]
    if rid in _memo:
        return _memo[rid]
    time.sleep(0.5)
    data = fred_get(FRED_RELEASE_DATES_URL, {
        "release_id": rid,
        "api_key": api_key,
        "file_type": "json",
        "include_release_dates_with_no_data": "true",
        "realtime_end": "9999-12-31",
        "sort_order": "desc",
        "limit": 60,
    })
    today = datetime.date.today().isoformat()
    dates = [d["date"] for d in data.get("release_dates", [])]  # 降順
    info = {
        "name": rel.get("name", ""),
        "last_date": next((d for d in dates if d <= today), None),
        "next_date": min((d for d in dates if d > today), default=None),
    }
    _memo[rid] = info
    return info


def _last_value(dataset_entry):
    """FusionCharts系列の最後の非空値を float で返す。なければ None。"""
    for point in reversed(dataset_entry.get("data") or []):
        v = point.get("value")
        if v not in ("", None):
            try:
                return float(v)
            except ValueError:
                return None
    return None


def _parse_nowcast_charts(charts, kind, months):
    """クリーブランド連銀ナウキャストJSON（月別チャートの配列）を months に集約する。

    kind は "mom"（前月比）か "yoy"（前年比）。直近4ヶ月分だけ見る。
    """
    for chart in charts[-4:]:
        sub = chart.get("chart", {}).get("subcaption", "")  # 例 "2026-7"
        try:
            y, m = sub.split("-")
            month = f"{int(y):04d}-{int(m):02d}"
        except ValueError:
            continue
        entry = months.setdefault(month, {})
        for ds in chart.get("dataset", []):
            name = ds.get("seriesname", "")
            actual = name.startswith("Actual ")
            key = NOWCAST_MEASURES.get(name.removeprefix("Actual "))
            if key is None:
                continue
            v = _last_value(ds)
            if v is None:
                continue
            measure = entry.setdefault(key, {})
            measure["actual_" + kind if actual else kind] = round(v, 2)


def fetch_nowcast():
    """クリーブランド連銀のインフレ・ナウキャストを取得して整形する。

    返り値: {"as_of": "YYYY-MM-DD", "months": [{"month": "YYYY-MM",
             "cpi": {"mom": x, "yoy": y, ...}, "cpi_core": ..., ...}]}
    取得・解析に失敗したら None（呼び出し側でフォールバック）。
    """
    months = {}
    as_of = None
    for kind, url in NOWCAST_URLS.items():
        req = urllib.request.Request(url, headers={
            # サイト側がスクリプトUAを弾くことがあるためブラウザ相当を名乗る
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=30) as resp:
            charts = json.loads(resp.read().decode("utf-8"))
        if not isinstance(charts, list) or not charts:
            return None
        comment = charts[-1].get("chart", {}).get("_comment", "")  # 例 "2026-07-10 00:00"
        as_of = comment.split(" ")[0] or as_of
        _parse_nowcast_charts(charts, kind, months)
    if not months:
        return None
    return {
        "as_of": as_of,
        "source": "Federal Reserve Bank of Cleveland, Inflation Nowcasting",
        "months": [dict(month=k, **v) for k, v in sorted(months.items())],
    }


def fetch_usdjpy():
    """ドル円の直近約2ヶ月をFRED系列と同じ形で返す。失敗時は None。"""
    start = (datetime.date.today() - datetime.timedelta(days=65)).isoformat()
    req = urllib.request.Request(
        f"{FRANKFURTER_URL}/{start}..?base=USD&symbols=JPY",
        headers={"User-Agent": "econ-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rates = json.loads(resp.read().decode("utf-8")).get("rates", {})
    obs = [{"date": d, "value": float(v["JPY"])}
           for d, v in sorted(rates.items()) if "JPY" in v]
    if not obs:
        return None
    return {"series_id": "USDJPY", "units": "lin", "observations": obs}


def _ff_symbols(n=13):
    """当月から n ヶ月分の (月 "YYYY-MM", Yahooシンボル) を返す。年またぎ対応。"""
    d = datetime.date.today()
    y, m = d.year, d.month
    out = []
    for _ in range(n):
        out.append((f"{y:04d}-{m:02d}", f"ZQ{FF_MONTH_CODES[m - 1]}{y % 100:02d}.CBT"))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def fetch_ff_futures():
    """FF金利先物の含意金利パス（当月から13限月）を取得する。

    返り値: {"as_of": "YYYY-MM-DD", "source": ...,
             "contracts": [{"month", "symbol", "price", "implied"}]}
    取得できた限月が6未満なら None（呼び出し側でフォールバック）。
    """
    contracts, latest_ts = [], 0
    for month, symbol in _ff_symbols():
        try:
            req = urllib.request.Request(
                YAHOO_CHART_URL.format(symbol=symbol),
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                         "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                meta = json.loads(resp.read())["chart"]["result"][0]["meta"]
            price = meta.get("regularMarketPrice")
            # FF金利が0〜15%相当の範囲外なら異常値としてスキップ
            if isinstance(price, (int, float)) and 85 < price < 100.5:
                latest_ts = max(latest_ts, meta.get("regularMarketTime") or 0)
                contracts.append({"month": month, "symbol": symbol,
                                  "price": round(float(price), 4),
                                  "implied": round(100 - float(price), 3)})
        except Exception:
            pass  # 遠い限月は無出来のことがあるため、限月単位の欠落は許容
        time.sleep(0.3)
    if len(contracts) < 6:
        return None
    as_of = (datetime.datetime.fromtimestamp(latest_ts, datetime.timezone.utc)
             .date().isoformat()) if latest_ts else datetime.date.today().isoformat()
    return {"as_of": as_of,
            "source": "CME 30-Day Federal Funds Futures (Yahoo Finance, 遅延データ)",
            "contracts": contracts}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None  # API は欠損を文字列 "null" で返す


def _add_auction(terms, seen, term, date, reopening, amount, high, coupon,
                 bid_to_cover, dealer, indirect, direct):
    """入札1件を年限別のリストに加える。同じ年限・同じ日の入札は最初の1件だけ使う。

    high（落札利回り）が無ければ発表済み・未実施として upcoming に入れる。
    落札者の内訳（dealer/indirect/direct）は競争入札落札額に占める%にする。
    """
    if not date or (term, date) in seen:
        return
    base = {"date": date, "reopening": reopening,
            "amount_bn": round(amount / 1e9, 1) if amount else None}
    if high is None:
        seen.add((term, date))
        terms[term]["upcoming"].append(base)
        return
    comp = dealer + indirect + direct
    if comp <= 0 or bid_to_cover is None:
        return
    seen.add((term, date))
    terms[term]["past"].append(dict(base,
        high_yield=high,
        coupon=coupon,
        bid_to_cover=bid_to_cover,
        dealer_pct=round(dealer / comp * 100, 1),
        indirect_pct=round(indirect / comp * 100, 1),
        direct_pct=round(direct / comp * 100, 1)))


def _finish_auctions(terms, source):
    """年限ごとに日付順へ並べ、最新入札日を添える。実施済み3回未満の年限があれば None。"""
    for v in terms.values():
        v["past"].sort(key=lambda r: r["date"])
        v["upcoming"].sort(key=lambda r: r["date"])
        v["latest_date"] = v["past"][-1]["date"] if v["past"] else None
    if any(len(v["past"]) < 3 for v in terms.values()):
        return None
    return {"as_of": datetime.date.today().isoformat(), "source": source, "terms": terms}


def _fetch_auctions_treasurydirect(days_back):
    """TreasuryDirect から取得する。数値はすべて文字列で、未実施の項目は空文字。"""
    def get(path, **params):
        qs = urllib.parse.urlencode(dict(params, format="json"))
        req = urllib.request.Request(f"{TREASURYDIRECT_URL}/{path}?{qs}", headers={
            # サイト側がスクリプトUAを弾くことがあるためブラウザ相当を名乗る
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # 実施済み（結果あり）を先に並べ、同じ入札が upcoming にも残っていたら結果を優先する
    rows = (get("auctioned", type="Note", days=days_back)
            + get("auctioned", type="Bond", days=days_back)
            + get("upcoming"))
    terms = {t: {"past": [], "upcoming": []} for t in AUCTION_TERMS}
    seen = set()
    for r in rows:
        term = r.get("originalSecurityTerm")
        if term not in terms:
            continue
        if r.get("inflationProtected") == "Yes" or r.get("floatingRate") == "Yes":
            continue
        # primaryDealerBidsAccepted などは Yes/空文字のフラグで金額ではない。
        # 落札額は *CompetitiveParAwarded を使う（Fiscal Data の値と一致）。
        _add_auction(
            terms, seen, term,
            date=(r.get("competitiveAuctionCloseDate") or "")[:10],
            reopening=r.get("reopening") == "Yes",
            amount=_num(r.get("offeringAmount")),
            high=_num(r.get("highYield")),
            coupon=_num(r.get("interestRate")),
            bid_to_cover=_num(r.get("bidToCoverRatio")),
            dealer=_num(r.get("primaryDealersCompetitiveParAwarded")) or 0.0,
            indirect=_num(r.get("indirectBiddersCompetitiveParAwarded")) or 0.0,
            direct=_num(r.get("directBiddersCompetitiveParAwarded")) or 0.0)
    return _finish_auctions(terms, "U.S. Treasury, TreasuryDirect (Auction Query)")


def _fetch_auctions_fiscaldata(days_back):
    """Fiscal Data の auctions_query から取得する。欠損は文字列 "null"。"""
    since = (datetime.date.today() - datetime.timedelta(days=days_back)).isoformat()
    params = urllib.parse.urlencode({
        "filter": f"security_type:in:(Note,Bond),inflation_index_security:eq:No,"
                  f"auction_date:gte:{since}",
        "sort": "auction_date",
        "page[size]": 500,
    })
    req = urllib.request.Request(f"{AUCTIONS_URL}?{params}",
                                 headers={"User-Agent": "econ-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rows = json.loads(resp.read().decode("utf-8")).get("data", [])

    terms = {t: {"past": [], "upcoming": []} for t in AUCTION_TERMS}
    seen = set()
    for r in rows:
        term = r.get("original_security_term")
        if term not in terms:
            continue
        _add_auction(
            terms, seen, term,
            date=r.get("auction_date") or "",
            reopening=r.get("reopening") == "Yes",
            amount=_num(r.get("offering_amt")),
            high=_num(r.get("high_yield")),
            coupon=_num(r.get("int_rate")),
            bid_to_cover=_num(r.get("bid_to_cover_ratio")),
            dealer=_num(r.get("primary_dealer_accepted")) or 0.0,
            indirect=_num(r.get("indirect_bidder_accepted")) or 0.0,
            direct=_num(r.get("direct_bidder_accepted")) or 0.0)
    return _finish_auctions(
        terms, "U.S. Treasury, Fiscal Data (Treasury Securities Auctions Data)")


def _auctions_latest(auctions):
    """全年限がそろっている最新入札日（年限別の最新日のうち古いほう）。無ければ ""。

    latest_date を持たない古い形式（前回の data.json）にも使えるよう past から求める。
    """
    try:
        return min(v["past"][-1]["date"] for v in auctions["terms"].values())
    except (KeyError, IndexError, TypeError, ValueError):
        return ""


def fetch_auctions(days_back=400):
    """10年債・30年債（名目、TIPS除く）の入札結果と発表済みの次回入札を返す。

    返り値: {"as_of", "source", "terms": {"10-Year": {"past": [...昇順],
             "upcoming": [...], "latest_date": "YYYY-MM-DD"}, "30-Year": ...}}
    落札者の内訳（dealer/indirect/direct）は競争入札落札額に占める%。
    TreasuryDirect → Fiscal Data の順に試し、結果が AUCTION_STALE_DAYS より古ければ
    次の取得元も試して新しいほうを返す。どちらも使えなければ None
    （呼び出し側でフォールバック）。
    """
    stale_before = (datetime.date.today()
                    - datetime.timedelta(days=AUCTION_STALE_DAYS)).isoformat()
    best = None
    for fetcher in (_fetch_auctions_treasurydirect, _fetch_auctions_fiscaldata):
        try:
            result = fetcher(days_back)
        except Exception:
            result = None  # 取得元ごとの失敗は許容し、次を試す
        if result and (best is None or _auctions_latest(result) > _auctions_latest(best)):
            best = result
        if best and _auctions_latest(best) >= stale_before:
            break
    return best


def _month_index(iso_date):
    return int(iso_date[:4]) * 12 + int(iso_date[5:7]) - 1


def yoy_from_levels(levels, date, max_gap=3):
    """指数水準の観測値（昇順）から date 時点の前年比(%)を求める。

    返り値は (値, 概算かどうか)。12ヶ月前の観測が無ければ、それより前で最も近い
    観測を基準にして実際の月数で年率換算し、概算扱いにする（index.html の
    annualizedAt と同じ考え方）。基準が max_gap ヶ月を超えて離れる場合と、
    date の観測が無い場合は None。
    """
    cur = next((o for o in levels if o["date"] == date), None)
    if cur is None:
        return None
    target = _month_index(date) - 12
    base = None
    for o in levels:
        if _month_index(o["date"]) > target:
            break
        base = o
    if base is None or base["value"] <= 0:
        return None
    months = _month_index(date) - _month_index(base["date"])
    if months > 12 + max_gap:
        return None
    return ((cur["value"] / base["value"]) ** (12 / months) - 1) * 100, months != 12


def patch_yoy_from_levels(bundle):
    """前年比系列（series）で抜けている月を、指数水準（forecast_series）から補う。

    補った観測には基準月を代用した場合 approx=True を付ける（画面で「概算」と表示）。
    返り値は [(系列ID, [補った日付, ...]), ...]。
    """
    patched = []
    for sid in YOY_PATCH_SERIES:
        yoy = (bundle.get("series") or {}).get(sid)
        lv = (bundle.get("forecast_series") or {}).get(sid)
        if not yoy or not lv or yoy.get("units") != "pc1" or not yoy.get("observations"):
            continue
        obs, levels = yoy["observations"], lv.get("observations") or []
        have = {o["date"] for o in obs}
        added = []
        for o in levels:
            if o["date"] < obs[0]["date"] or o["date"] in have:
                continue
            result = yoy_from_levels(levels, o["date"])
            if result is None:
                continue
            entry = {"date": o["date"], "value": result[0]}
            if result[1]:
                entry["approx"] = True
            added.append(entry)
        if added:
            yoy["observations"] = sorted(obs + added, key=lambda o: o["date"])
            patched.append((sid, [e["date"] for e in added]))
    return patched


def _prev_section(prev_path, key):
    """前回の data.json から key の値を stale 付きで返す。無ければ None。"""
    if not prev_path:
        return None
    try:
        with open(prev_path, encoding="utf-8") as f:
            prev = json.load(f).get(key)
    except (OSError, json.JSONDecodeError):
        return None
    if prev:
        prev["stale"] = True  # as_of は前回のまま → 画面で古さが分かる
    return prev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data.json")
    ap.add_argument("--prev", default=None,
                    help="前回の data.json。取得失敗した外部ソースの縮退用")
    args = ap.parse_args()

    api_key = load_api_key()
    if not api_key:
        sys.exit("FRED_API_KEY が設定されていません")

    bundle = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc)
                        .isoformat(timespec="seconds"),
        "series": {},
    }
    for sid, units, months_back in SERIES:
        bundle["series"][sid] = fetch(api_key, sid, units, months_back)
        n = len(bundle["series"][sid]["observations"])
        if n == 0:
            sys.exit(f"{sid} の観測値が0件 — 異常なので中断します")
        time.sleep(0.5)  # FREDレート制限への配慮
        try:
            release = fetch_release_info(api_key, sid)
            bundle["series"][sid]["release"] = release
            print(f"  {sid}: {n} obs, 公開 {release['last_date']} / 次回 {release['next_date']}")
        except Exception as e:  # 公開日はおまけ情報なので失敗しても続行
            print(f"  {sid}: {n} obs, リリース日取得失敗: {e}")
        time.sleep(0.5)

    # 予測セクション用の系列（units違いの再取得があるため別名前空間に格納）
    bundle["forecast_series"] = {}
    for sid, units, months_back in FORECAST_SERIES:
        optional = sid in OPTIONAL_FORECAST_SERIES
        try:
            entry = fetch(api_key, sid, units, months_back)
        except Exception as e:
            if not optional:
                raise
            print(f"  [forecast] {sid}: 取得失敗: {e}（代替計算で表示）")
            time.sleep(0.5)
            continue
        n = len(entry["observations"])
        print(f"  [forecast] {sid}: {n} obs")
        if n == 0:
            if not optional:
                sys.exit(f"{sid} の観測値が0件 — 異常なので中断します")
            time.sleep(0.5)
            continue
        bundle["forecast_series"][sid] = entry
        time.sleep(0.5)

    # 前年同月の欠損で FRED が前年比を返さない月を、指数水準から補う
    for sid, dates in patch_yoy_from_levels(bundle):
        print(f"  [patch] {sid}: 前年比を指数水準から補完 "
              f"{', '.join(d[:7] for d in dates)}")

    # ドル円（失敗してもビルドは止めない。クライアントがHY OASにフォールバック）
    try:
        usdjpy = fetch_usdjpy()
        if usdjpy:
            bundle["forecast_series"]["USDJPY"] = usdjpy
            print(f"  [forecast] USDJPY: {len(usdjpy['observations'])} obs "
                  f"(ECB, latest {usdjpy['observations'][-1]['value']})")
        else:
            print("  [forecast] USDJPY: 取得0件（円成分はHY OASで代替表示）")
    except Exception as e:
        print(f"  [forecast] USDJPY: 取得失敗: {e}（円成分はHY OASで代替表示）")

    # クリーブランド連銀ナウキャスト（失敗してもビルドは止めない）
    try:
        bundle["nowcast"] = fetch_nowcast()
        if bundle["nowcast"]:
            print(f"  [nowcast] as of {bundle['nowcast']['as_of']}, "
                  f"{len(bundle['nowcast']['months'])} months")
        else:
            print("  [nowcast] 解析失敗（フォールバック表示になります）")
    except Exception as e:
        bundle["nowcast"] = None
        print(f"  [nowcast] 取得失敗: {e}（フォールバック表示になります）")

    # FF金利先物（失敗してもビルドは止めない。前回バンドルがあれば引き継ぐ）
    try:
        bundle["ff_futures"] = fetch_ff_futures()
    except Exception:
        bundle["ff_futures"] = None
    if bundle["ff_futures"]:
        print(f"  [ff_futures] {len(bundle['ff_futures']['contracts'])} 限月, "
              f"as of {bundle['ff_futures']['as_of']}")
    else:
        bundle["ff_futures"] = _prev_section(args.prev, "ff_futures")
        state = "前回分を引き継ぎ" if bundle["ff_futures"] else "カードは縮退表示"
        print(f"  [ff_futures] 取得失敗（{state}）")

    # 国債入札結果（失敗してもビルドは止めない。前回バンドルがあれば引き継ぐ）
    try:
        bundle["auctions"] = fetch_auctions()
    except Exception:
        bundle["auctions"] = None
    prev_auctions = _prev_section(args.prev, "auctions")
    reason = "取得失敗"
    if (bundle["auctions"] and prev_auctions
            and _auctions_latest(prev_auctions) > _auctions_latest(bundle["auctions"])):
        # 主な取得元が落ちて予備が古い結果しか返さないときは、前回分のほうが新しい
        bundle["auctions"] = None
        reason = "取得結果が前回分より古い"
    if bundle["auctions"]:
        print(f"  [auctions] {bundle['auctions']['source']} / " + ", ".join(
            f"{t}: {len(v['past'])}回・最新 {v['latest_date']} / 予定{len(v['upcoming'])}"
            for t, v in bundle["auctions"]["terms"].items()))
    else:
        bundle["auctions"] = prev_auctions
        state = "前回分を引き継ぎ" if bundle["auctions"] else "カードは縮退表示"
        print(f"  [auctions] {reason}（{state}）")

    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
