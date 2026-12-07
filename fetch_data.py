#!/usr/bin/env python3
"""FREDから全指標を取得して data.json を生成する（GitHub Actions用）。

ローカルの serve.py はライブプロキシで動くのでこのスクリプトは不要。
GitHub Pages 版はこの出力（静的JSON）を読む。

使い方:  FRED_API_KEY=xxx python3 fetch_data.py --out _site/data.json --prev prev_data.json

外部の取得元が一時的に落ちても止まらないよう、取得は待ってから再試行し
（http_get_json）、それでも取れない系列は前回の data.json の値を stale=True 付きで
引き継ぐ（build_bundle）。
"""
import argparse
import datetime
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import derive

FRED_URL ="https://api.stlouisfed.org/fred/series/observations"
FRED_SERIES_RELEASE_URL = "https://api.stlouisfed.org/fred/series/release"
FRED_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"

# 実績カードの系列の定義。定義はここだけに置き、data.json の meta.series として
# 画面（index.html）と通知（notify_update.py）にも渡す。
#   name: カードの名前   short: 通知での短い名前   cat: 画面のセクション
#   units: FRED の単位（pc1=前年比、lin=水準、chg=前月差）   months: 取得する月数
#   freq: m=月次 w=週次 q=四半期   fmt: pct=% / man10=千人→万人 / man=件→万件 / num=単位なしの指数
#   goodWhenDown: 前回より下がったときに「良い（緑）」とするか。賃金系はインフレ圧力の
#                 観点で下がるのが良い。雇用者数・労働参加率・成長率は上がるのが良い
#   note: カードの補足
# 以下は必要な系列だけに付ける:
#   dec: 表示する小数の桁数（省略すると1桁）
#   dateSuffix: 日付の後ろに付ける言葉（省略すると「時点」）。予測値は「分の予測」
#   prevLabel: 1つ前の値の呼び名（省略すると「前回」）
#   notify: False にすると、値が更新されても通知しない（週に何度も更新される系列）
#   optional: True にすると、取得できず前回分も無いときに、全体の更新を止めずにそのカードだけ
#             「取得エラー」にする（付けていない系列は、表示できなければ更新を中断する）
SERIES_DEFS = [
    {"id": "PCEPILFE", "name": "コアPCE", "short": "コアPCE", "cat": "インフレ動向",
     "units": "pc1", "months": 30, "freq": "m", "fmt": "pct", "goodWhenDown": True,
     "note": "前年比・食品/エネルギー除く"},
    {"id": "CPILFESL", "name": "コアCPI", "short": "コアCPI", "cat": "インフレ動向",
     "units": "pc1", "months": 30, "freq": "m", "fmt": "pct", "goodWhenDown": True,
     "note": "前年比・食品/エネルギー除く"},
    {"id": "UNRATE", "name": "失業率", "short": "失業率", "cat": "雇用状況",
     "units": "lin", "months": 30, "freq": "m", "fmt": "pct", "goodWhenDown": True,
     "note": ""},
    {"id": "PAYEMS", "name": "非農業部門雇用者数", "short": "非農業雇用", "cat": "雇用状況",
     "units": "chg", "months": 30, "freq": "m", "fmt": "man10", "goodWhenDown": False,
     "note": "前月差"},
    {"id": "ICSA", "name": "新規失業保険申請", "short": "新規失業保険申請", "cat": "雇用状況",
     "units": "lin", "months": 14, "freq": "w", "fmt": "man", "goodWhenDown": True,
     "note": "週次"},
    {"id": "CIVPART", "name": "労働参加率", "short": "労働参加率", "cat": "雇用状況",
     "units": "lin", "months": 30, "freq": "m", "fmt": "pct", "goodWhenDown": False,
     "optional": True,
     "note": "16歳以上で、働いているか仕事を探している人の割合"},
    {"id": "ECIWAG", "name": "雇用コスト指数（賃金）", "short": "ECI賃金", "cat": "賃金インフレ",
     "units": "pc1", "months": 42, "freq": "q", "fmt": "pct", "goodWhenDown": True,
     "note": "前年比・四半期"},
    {"id": "CES0500000003", "name": "平均時給（民間）", "short": "平均時給", "cat": "賃金インフレ",
     "units": "pc1", "months": 30, "freq": "m", "fmt": "pct", "goodWhenDown": True,
     "note": "前年比"},
    {"id": "GDPNOW", "name": "GDPナウ（成長率の予測）", "short": "GDPNow", "cat": "景気",
     "units": "lin", "months": 42, "freq": "q", "fmt": "pct", "goodWhenDown": False,
     "dateSuffix": "分の予測", "prevLabel": "前の四半期", "notify": False, "optional": True,
     "note": "実質GDP・前期比年率（アトランタ連銀）"},
    {"id": "NFCI", "name": "金融環境指数", "short": "金融環境指数", "cat": "景気",
     "units": "lin", "months": 14, "freq": "w", "fmt": "num", "dec": 2, "goodWhenDown": True,
     "notify": False, "optional": True,
     "note": "シカゴ連銀。0が平均、プラスは引き締まり"},
]

# (series_id, units, 遡り月数)
SERIES = [(d["id"], d["units"], d["months"]) for d in SERIES_DEFS]

# 予測セクション用の系列（カード表示なし・リリース日不要）
FORECAST_SERIES = [
    ("PCEPILFE", "lin", 30),      # コアPCE指数水準 → 3m/6m年率換算
    ("CPILFESL", "lin", 30),      # コアCPI指数水準 → 同上
    ("EFFR", "lin", 3),           # 実効FF金利
    ("NROU", "lin", 18),          # 自然失業率（CBO・四半期）
    ("DGS2", "lin", 5),           # 2年債利回り（政策バイアス、イールドカーブ）
    ("DGS5", "lin", 5),           # 5年債利回り（イールドカーブ）
    ("DGS10", "lin", 13),         # 10年債利回り（カーブ、変化の内訳、実質金利カードの名目分解。1年推移）
    ("DGS30", "lin", 5),          # 30年債利回り（イールドカーブ）
    ("T10Y2Y", "lin", 13),        # 2年10年差（イールドカーブのカードに1年推移）
    ("DFII10", "lin", 13),        # 10年実質金利（TIPS利回り。専用カードに1年推移）
    ("T5YIFR", "lin", 3),         # 5年先5年の期待インフレ率（実質金利カードの副表示）
    ("THREEFYTP10", "lin", 13),   # 10年債のタームプレミアム（FRB の Kim-Wright モデル。約1週間遅れ）
    ("EXPINF1YR", "lin", 6),      # 1年期待インフレ（クリーブランド連銀モデル）
    ("SP500", "lin", 15),         # S&P500（125日MA・52週高値の計算に約14ヶ月必要）
    ("VIXCLS", "lin", 2),         # VIX
    ("BAMLH0A0HYM2", "lin", 13),  # ハイイールド債OAS（信用ストレス。専用カードに1年推移）
    ("NIKKEI225", "lin", 15),     # 日経225（125日MA・52週高値・実現ボラ用）
    ("CES0500000003", "lin", 30), # 平均時給の水準 → 賃金モメンタム
    ("ECIWAG", "lin", 42),        # ECI指数水準（四半期） → 賃金モメンタム
    ("SAHMREALTIME", "lin", 18),  # サームルール（リアルタイム公式値） → 雇用モメンタム
    ("CPIAUCSL", "lin", 30),      # 総合CPIの指数水準 → コアCPIのカードに総合の前年比を並べる
    ("PCEPI", "lin", 30),         # 総合PCEの指数水準 → コアPCEのカードに総合の前年比を並べる
    ("LNS12300060", "lin", 6),    # 25〜54歳の就業率 → 労働参加率のカードの副表示
    ("DTWEXBGS", "lin", 13),      # 広義ドル指数（FRB の H.10。約1週間遅れ）→ 「市場（為替）」のカード
    # 政策金利の誘導目標（上限・下限。当日分まで入る）→ FOMC が金利を変えた直後、FF金利の実績
    # （EFFR。1営業日遅れ）にまだ出ていない変更幅を足すのに使う
    ("DFEDTARU", "lin", 2),
    ("DFEDTARL", "lin", 2),
]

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
AUCTION_TERMS = derive.AUCTION_TERMS  # 当初の年限（リオープンも同じ値）
# 10年債・30年債は毎月入札がある。最新の結果がこれより古ければ取得元の停止を疑う
# （画面の「データ古い」と同じ基準。定義は derive.py）
AUCTION_STALE_DAYS = derive.AUCTION_STALE_DAYS

# 取得1件あたりの試行回数の上限（初回を含む）。serve.py は画面を待たせないよう減らす
DEFAULT_RETRIES = 4
# 一時的な失敗のあと、再試行までに待つ秒数（1回目・2回目・3回目の失敗後）
RETRY_WAITS = (2, 5, 15)
# 同じホストで試行を使い切った回数がこれに達したら、以後そのホストへは再試行しない
# （相手が落ちているときに、全系列で待ち続けて実行時間を使い切らないため）。
# 1回でも成功すれば元に戻す。
HOST_GIVE_UP_AFTER = 2
_host_failures = {}

UA_SCRIPT = {"User-Agent": "econ-dashboard/1.0"}
# サイト側がスクリプトUAを弾くことがあるためブラウザ相当を名乗る
UA_BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
              "Accept": "application/json"}


def describe_error(e):
    """例外をログ用の短い文字列にする。

    例外の文面はそのまま出さない（FRED の URL は API キーを含むので、URL が
    紛れ込む余地を残さない）。
    """
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, TimeoutError):
        return "タイムアウト"
    if isinstance(e, urllib.error.URLError):
        timed_out = isinstance(e.reason, TimeoutError)
        return "タイムアウト" if timed_out else f"接続エラー {type(e.reason).__name__}"
    if isinstance(e, json.JSONDecodeError):
        return "JSON として読めない応答"
    return type(e).__name__


def http_get_json(url, headers=None, timeout=30, retries=None, label=None):
    """URL を GET して JSON を返す。一時的な失敗は待ってから再試行する。

    再試行するのは HTTP 429・5xx、接続エラー、タイムアウト、JSON として読めない応答
    （FRED は実際に 502 と壊れた JSON を返したことがある）。それ以外の 4xx
    （API キーの誤り、存在しない限月など）は再試行しても直らないので、すぐ例外を出す。
    retries は試行回数の上限（省略時は DEFAULT_RETRIES）。使い切ったら最後の例外を
    そのまま出す。label はログに出す名前（省略時はホスト名）。
    """
    host = urllib.parse.urlsplit(url).netloc
    label = label or host
    retries = max(1, retries or DEFAULT_RETRIES)
    if _host_failures.get(host, 0) >= HOST_GIVE_UP_AFTER:
        retries = 1
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers or UA_SCRIPT)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            _host_failures.pop(host, None)
            return data
        except urllib.error.HTTPError as e:  # OSError の派生なので先に受ける
            if e.code != 429 and e.code < 500:
                raise
            error = e
        except (OSError, http.client.HTTPException, json.JSONDecodeError,
                UnicodeDecodeError) as e:
            # OSError は接続エラー（URLError）、タイムアウト、接続の切断、TLS のエラーを含む
            error = e
        if attempt == retries:
            _host_failures[host] = _host_failures.get(host, 0) + 1
            raise error
        wait = RETRY_WAITS[min(attempt - 1, len(RETRY_WAITS) - 1)]
        print(f"  [retry] {label}: {describe_error(error)} — {wait}秒後に再試行"
              f"（{attempt}/{retries - 1}）")
        time.sleep(wait)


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


def fred_get(url, params, label="FRED"):
    return http_get_json(f"{url}?{urllib.parse.urlencode(params)}", label=label)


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
    data = fred_get(FRED_URL, params, label=series_id)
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
    }, label=f"{series_id} の公開日")["releases"][0]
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
    }, label=f"{series_id} の公開日")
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
        charts = http_get_json(url, headers=UA_BROWSER, label=f"ナウキャスト({kind})")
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
    """ドル円の直近約13ヶ月をFRED系列と同じ形で返す。失敗時は None。

    日経センチメントの円成分（25日の変化率）と、「市場（為替）」のカードの1年推移に使う。
    """
    start = (datetime.date.today() - datetime.timedelta(days=400)).isoformat()
    rates = http_get_json(f"{FRANKFURTER_URL}/{start}..?base=USD&symbols=JPY",
                          label="USDJPY").get("rates", {})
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
            # 13限月を順に取るので、限月ごとの再試行は1回だけにする
            meta = http_get_json(YAHOO_CHART_URL.format(symbol=symbol), headers=UA_BROWSER,
                                 timeout=15, retries=2,
                                 label=symbol)["chart"]["result"][0]["meta"]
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
        return http_get_json(f"{TREASURYDIRECT_URL}/{path}?{qs}", headers=UA_BROWSER,
                             label="TreasuryDirect")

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
    rows = http_get_json(f"{AUCTIONS_URL}?{params}", label="Fiscal Data").get("data", [])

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


def load_prev(path):
    """前回の data.json を読む。無い・壊れているときは {}（初回デプロイと同じ扱い）。"""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return prev if isinstance(prev, dict) else {}


def _carry_over(section):
    """前回の値を stale=True 付きで返す。無ければ None。

    as_of や観測日は前回のままなので、画面でいつのデータかが分かる。
    """
    if not isinstance(section, dict) or not section:
        return None
    return dict(section, stale=True)


def _carry_series(group, series_id, units):
    """前回の系列（group は prev の "series" か "forecast_series"）を引き継ぐ。"""
    entry = (group or {}).get(series_id)
    if (not isinstance(entry, dict) or not entry.get("observations")
            or entry.get("units") != units):
        return None
    return _carry_over(entry)


def _fetch_series(api_key, series_id, units, months_back, prev_group, tag=""):
    """FRED 系列を取得する。取れなければ前回分を引き継ぐ。どちらも無ければ None。"""
    try:
        entry = fetch(api_key, series_id, units, months_back)
        if entry["observations"]:
            return entry
        reason = "観測値が0件"
    except Exception as e:
        reason = f"取得失敗（{describe_error(e)}）"
    carried = _carry_series(prev_group, series_id, units)
    print(f"  {tag}{series_id}: {reason} → "
          f"{'前回分を引き継ぎ' if carried else '前回分なし'}")
    return carried


def build_bundle(api_key, prev=None, today=None):
    """全データを取得して data.json の中身（dict）を作る。

    最後に derive.py でスコアや判定を計算して "derived" に入れる（画面は表示するだけ）。
    today（YYYY-MM-DD）は、その計算で「今日」とする日付。省略すると UTC の今日。

    prev は前回の data.json（load_prev の返り値）。再試行しても取れなかった系列・
    取得元は、前回の値を stale=True 付きで引き継ぐ（画面に「キャッシュ」と出る）。
    中断するのは、実績カードの系列が新旧どちらも無いときと、実績カードの系列を
    1つも新しく取れなかったとき（FRED 全体の障害か API キーの問題。前回分だけで
    作り直すと、古いデータなのに更新時刻だけ新しくなって異常に気づけない）。
    """
    prev = prev or {}
    bundle = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc)
                        .isoformat(timespec="seconds"),
        "series": {},
    }
    prev_cards = prev.get("series") or {}
    fresh_cards = 0
    release_ok = True
    for d in SERIES_DEFS:
        sid, units, months_back = d["id"], d["units"], d["months"]
        entry = _fetch_series(api_key, sid, units, months_back, prev_cards)
        if entry is None:
            if d.get("optional"):
                # 後から足した補助的なカードは、取れなくても全体の更新を止めない
                print(f"  {sid}: 取得できず前回分もありません → このカードだけ「取得エラー」と表示します")
                time.sleep(0.5)
                continue
            sys.exit(f"{sid}: 取得できず前回分もありません — 実績カードを表示できないので中断します")
        bundle["series"][sid] = entry
        time.sleep(0.5)  # FREDレート制限への配慮
        if entry.get("stale"):
            continue  # 公開日も前回分のまま（entry に含まれている）
        fresh_cards += 1
        n = len(entry["observations"])
        # 公開日はおまけ情報なので、取れなければ前回分を使って続行する。1回失敗したら、
        # この実行では残りの系列でも取りにいかない（観測値は取れるのに公開日だけ
        # 落ちている場合に、系列ごとに再試行で待ち続けないため）
        error = "省略"
        if release_ok:
            try:
                release = fetch_release_info(api_key, sid)
                entry["release"] = release
                print(f"  {sid}: {n} obs, 公開 {release['last_date']} / 次回 {release['next_date']}")
                time.sleep(0.5)
                continue
            except Exception as e:
                release_ok = False
                error = describe_error(e)
        prev_release = (prev_cards.get(sid) or {}).get("release")
        if prev_release:
            entry["release"] = prev_release
        print(f"  {sid}: {n} obs, リリース日取得失敗（{error}）"
              f"{' → 前回分を引き継ぎ' if prev_release else ''}")
        time.sleep(0.5)
    if fresh_cards == 0:
        sys.exit("実績カードの系列を1つも取得できませんでした"
                 "（FRED の障害か API キーの問題）— 中断します")

    # 予測セクション用の系列（units違いの再取得があるため別名前空間に格納）
    bundle["forecast_series"] = {}
    prev_forecast = prev.get("forecast_series") or {}
    for sid, units, months_back in FORECAST_SERIES:
        entry = _fetch_series(api_key, sid, units, months_back, prev_forecast, "[forecast] ")
        if entry is not None:
            bundle["forecast_series"][sid] = entry
            if not entry.get("stale"):
                print(f"  [forecast] {sid}: {len(entry['observations'])} obs")
        time.sleep(0.5)

    # 前年同月の欠損で FRED が前年比を返さない月を、指数水準から補う
    for sid, dates in patch_yoy_from_levels(bundle):
        print(f"  [patch] {sid}: 前年比を指数水準から補完 "
              f"{', '.join(d[:7] for d in dates)}")

    # ドル円（取れなければ前回分。それも無ければクライアントがHY OASで代替）
    try:
        usdjpy = fetch_usdjpy()
        reason = "取得0件"
    except Exception as e:
        usdjpy, reason = None, f"取得失敗（{describe_error(e)}）"
    if usdjpy:
        print(f"  [forecast] USDJPY: {len(usdjpy['observations'])} obs "
              f"(ECB, latest {usdjpy['observations'][-1]['value']})")
    else:
        usdjpy = _carry_series(prev_forecast, "USDJPY", "lin")
        print(f"  [forecast] USDJPY: {reason} → "
              f"{'前回分を引き継ぎ' if usdjpy else '円成分はHY OASで代替表示'}")
    if usdjpy:
        bundle["forecast_series"]["USDJPY"] = usdjpy

    # クリーブランド連銀ナウキャスト（取れなければ前回分。それも無ければ簡易外挿）
    try:
        nowcast = fetch_nowcast()
        reason = "解析失敗"
    except Exception as e:
        nowcast, reason = None, f"取得失敗（{describe_error(e)}）"
    if nowcast:
        print(f"  [nowcast] as of {nowcast['as_of']}, {len(nowcast['months'])} months")
    else:
        nowcast = _carry_over(prev.get("nowcast"))
        print(f"  [nowcast] {reason} → "
              f"{'前回分を引き継ぎ' if nowcast else 'フォールバック表示になります'}")
    bundle["nowcast"] = nowcast

    # FF金利先物（取れなければ前回分。それも無ければカードのみ縮退）
    try:
        ff = fetch_ff_futures()
    except Exception:
        ff = None
    if ff:
        print(f"  [ff_futures] {len(ff['contracts'])} 限月, as of {ff['as_of']}")
    else:
        ff = _carry_over(prev.get("ff_futures"))
        print(f"  [ff_futures] 取得失敗 → {'前回分を引き継ぎ' if ff else 'カードは縮退表示'}")
    bundle["ff_futures"] = ff

    # 国債入札結果（取れなければ前回分。それも無ければカードのみ縮退）
    try:
        auctions = fetch_auctions()
    except Exception:
        auctions = None
    prev_auctions = _carry_over(prev.get("auctions"))
    reason = "取得失敗"
    if (auctions and prev_auctions
            and _auctions_latest(prev_auctions) > _auctions_latest(auctions)):
        # 主な取得元が落ちて予備が古い結果しか返さないときは、前回分のほうが新しい
        auctions, reason = None, "取得結果が前回分より古い"
    if auctions:
        print(f"  [auctions] {auctions['source']} / " + ", ".join(
            f"{t}: {len(v['past'])}回・最新 {v['latest_date']} / 予定{len(v['upcoming'])}"
            for t, v in auctions["terms"].items()))
    else:
        auctions = prev_auctions
        print(f"  [auctions] {reason} → {'前回分を引き継ぎ' if auctions else 'カードは縮退表示'}")
    bundle["auctions"] = auctions

    return add_derived(bundle, today)


def add_derived(bundle, today=None):
    """bundle に、系列の定義（meta）と計算結果（derived）を入れて返す。

    スコア・判定・会合ごとの確率などの計算は derive.py が行う（画面は表示するだけ）。
    保存済みの data.json に対しても使える（--rederive。取得はしない）。
    """
    bundle["meta"] = {"series": SERIES_DEFS}
    bundle["derived"] = derive.derive(bundle, today)
    missing = [k for k, v in bundle["derived"]["forecast"].items() if v is None]
    if missing:
        print(f"  [derive] 材料が足りず計算できなかったもの: {', '.join(missing)}")
    return bundle


def carried_over(bundle):
    """前回分を引き継いだ系列・取得元の名前を返す（ログ用）。"""
    names = [sid for sid, e in bundle["series"].items() if e.get("stale")]
    names += [f"{sid}(予測用)" for sid, e in bundle["forecast_series"].items()
              if e.get("stale")]
    names += [key for key in ("nowcast", "ff_futures", "auctions")
              if (bundle.get(key) or {}).get("stale")]
    return names


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data.json")
    ap.add_argument("--prev", default=None,
                    help="前回の data.json。取得できなかった系列・取得元の引き継ぎ用")
    ap.add_argument("--today", default=None, metavar="YYYY-MM-DD",
                    help="スコアや FOMC の確率の計算で「今日」とする日付（省略時は UTC の今日）")
    ap.add_argument("--rederive", default=None, metavar="DATA_JSON",
                    help="取得はせず、保存済みの data.json の計算結果（derived）と"
                         "系列の定義（meta）だけを作り直して --out に書く")
    args = ap.parse_args()
    if args.today:
        try:
            datetime.date.fromisoformat(args.today)
        except ValueError:
            sys.exit("--today は YYYY-MM-DD の形で指定してください")

    if args.rederive:
        with open(args.rederive, encoding="utf-8") as f:
            bundle = add_derived(json.load(f), args.today)
    else:
        api_key = load_api_key()
        if not api_key:
            sys.exit("FRED_API_KEY が設定されていません")
        bundle = build_bundle(api_key, load_prev(args.prev), args.today)

    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False)
    print(f"wrote {args.out}")

    stale = carried_over(bundle)
    if stale:
        # GitHub Actions では実行結果のページに警告として出る（実行自体は成功扱い）
        prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") else ""
        print(f"{prefix}取得できず前回分を引き継いだもの: {', '.join(stale)}")


if __name__ == "__main__":
    main()
