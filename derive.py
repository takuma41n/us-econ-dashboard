#!/usr/bin/env python3
"""data.json の「導出値」（スコア・判定・会合ごとの確率など）を計算する。

取得したデータ（bundle）と「今日」の日付だけから計算する純粋関数で、通信もファイルの
読み書きもしない。同じ入力なら同じ結果になるので、tests/test_derive.py で確かめられる。
結果は data.json の "derived" に入り、index.html はそれを表示するだけにする。

    derived = {
      "today":    計算に使った日付（UTC）,
      "params":   画面の説明文に出す設定値（入札を比べる回数、「データ古い」とする日数）,
      "forecast": {policy, momentum, labor, wage, market, nikkei},   # ゲージのカード
      "ff_path":  FF金利先物の織り込みパスと、会合ごとの確率,
      "daily":    {"DFII10": …, "BAMLH0A0HYM2": …},                   # 実質金利・ハイイールド債
      "auctions": {"10-Year": …, "30-Year": …},                       # 国債入札の需要判定
    }

各項目は、材料が足りないときは None（画面ではそのカードが「取得エラー」になる）。
判定は {"label": 表示する文言, "cls": 色} の形で付ける。cls は "good"（緑）/ "bad"（赤）/
""（色なし）。
"""
import calendar
import datetime
import math

# FOMC決定日（会合2日目）。出典: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# 静的に登録しているので、毎年、翌年分の公表後にここへ追記が必要（2027年分は暫定日程）。
FOMC_DECISIONS = [
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-08",
]
FOMC_SHOWN = 2            # 確率を出す会合の数（次回・その次）
ANNUALIZE_MAX_GAP = 3     # 年率換算で、基準月の代用を認める最大のずれ（ヶ月）
AUCTION_AVG_N = 6         # 入札の需要判定で比べる過去の回数
AUCTION_STALE_DAYS = 45   # 最新の入札結果がこの日数以上前なら「データ古い」
DAILY_RANGE_POINTS = 260  # 日次系列の「1年レンジ」に使う点数（約1年分の営業日）

AUCTION_TERMS = ("10-Year", "30-Year")
DAILY_SERIES = ("DFII10", "BAMLH0A0HYM2")

# イールドカーブに出す年限（FRED の系列ID、表示名）
CURVE_TENORS = (("DGS2", "2年"), ("DGS5", "5年"), ("DGS10", "10年"), ("DGS30", "30年"))
CURVE_MOVE_MIN = 0.05    # 1ヶ月の変化がこの幅（pt）以上なら「動いた」とみなす（傾き・水準とも）
DECOMP_MOVE_MIN = 0.10   # 10年債利回りの1ヶ月の変化がこの幅（pt）未満なら「ほぼ変わらず」
DECOMP_LEAD_SHARE = 0.65 # 変化のうち、この割合以上を占めた側を「主導」とする
RATES_KEYS = ("curve", "decomp", "termPremium", "fwdInflation")

# 「市場（為替）」のカードの系列。観測値がこの件数に満たないときは「1年レンジ」と言わない
MARKET_SERIES = ("USDJPY", "DTWEXBGS")
MARKET_RANGE_MIN_POINTS = 200

# 実績カードの下に足す行。（カードの系列ID、並べる系列ID、表示名）
HEADLINE_OF = (("PCEPILFE", "PCEPI", "総合PCE"), ("CPILFESL", "CPIAUCSL", "総合CPI"))
PRIME_AGE = ("CIVPART", "LNS12300060", "25〜54歳の就業率")


# ── 小道具 ────────────────────────────────────────────────

def _obs(entry):
    return (entry or {}).get("observations") or []


def _last(entry):
    obs = _obs(entry)
    return obs[-1]["value"] if obs else None


def _avg(values):
    return sum(values) / len(values)


def _clamp1(v):
    return max(-1.0, min(1.0, v))


def _round_half_up(v, digits):
    """表示と同じ丸め（四捨五入）。判定の境目を、画面に出る数字と合わせるために使う。"""
    p = 10 ** digits
    return math.floor(v * p + 0.5) / p


def _judge(label, cls=""):
    return {"label": label, "cls": cls}


def _month_index(iso):
    return int(iso[:4]) * 12 + int(iso[5:7]) - 1


def _add_months(ym, k):
    y, m = int(ym[:4]), int(ym[5:7]) + k
    while m > 12:
        y, m = y + 1, m - 12
    return f"{y}-{m:02d}"


def _days_between(a, b):
    """日付（YYYY-MM-DD）どうしの日数差 b − a。"""
    return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days


def annualized_at(obs, back):
    """指数水準の観測値（日付の昇順）について、最新の月から back ヶ月前までの変化を年率換算（%）する。

    配列の位置ではなく日付で基準月を探すので、途中に欠損月があっても期間がずれない。
    基準月そのものが欠損しているときは、それより前で最も近い月を基準にして実際の月数で
    年率換算し、approx=True（概算）を返す（fetch_data.py の yoy_from_levels と同じ考え方）。
    """
    if not obs:
        return None
    last = obs[-1]
    target = _month_index(last["date"]) - back
    base = None
    for o in obs:
        if _month_index(o["date"]) > target:
            break
        base = o
    if base is None or base["value"] <= 0:
        return None
    months = _month_index(last["date"]) - _month_index(base["date"])
    if months <= 0 or months > back + ANNUALIZE_MAX_GAP:
        return None
    value = ((last["value"] / base["value"]) ** (12 / months) - 1) * 100
    return {"value": value, "approx": months != back}


def _momentum_of(obs):
    """月次の指数水準 → 3ヶ月年率・6ヶ月年率・前年比。approx は概算になった項目。"""
    a3, a6, a12 = annualized_at(obs, 3), annualized_at(obs, 6), annualized_at(obs, 12)
    if not (a3 and a6 and a12):
        return None
    return {"ann3": a3["value"], "ann6": a6["value"], "yoy": a12["value"],
            "approx": {"ann3": a3["approx"], "ann6": a6["approx"], "yoy": a12["approx"]}}


# ── 判定（スコア → 文言と色） ─────────────────────────────

def judge_policy(score):
    if score < -60:
        return _judge("強いハト（利下げ圧力）", "good")
    if score < -20:
        return _judge("ハト寄り（緩和方向）", "good")
    if score <= 20:
        return _judge("中立")
    if score <= 60:
        return _judge("タカ寄り（引き締め圧力）", "bad")
    return _judge("強いタカ（引き締め圧力）", "bad")


def judge_momentum(score, deflation):
    if deflation:
        return _judge("デフレ圏（物価下落）", "bad")
    if score < -0.75:
        return _judge("減速中（ディスインフレ）", "good")
    if score < -0.25:
        return _judge("やや減速", "good")
    if score <= 0.25:
        return _judge("横ばい")
    if score <= 0.75:
        return _judge("やや加速", "bad")
    return _judge("加速中", "bad")


def judge_labor(score):
    if score < -60:
        return _judge("急悪化（後退シグナル）", "bad")
    if score < -20:
        return _judge("軟化（冷え込み）", "bad")
    if score <= 20:
        return _judge("中立")
    if score <= 60:
        return _judge("改善（雇用堅調）", "good")
    return _judge("強い改善（過熱気味）", "good")


def judge_wage(score):
    if score < -0.75:
        return _judge("減速中（賃金圧力後退）", "good")
    if score < -0.25:
        return _judge("やや減速", "good")
    if score <= 0.25:
        return _judge("横ばい")
    if score <= 0.75:
        return _judge("やや加速", "bad")
    return _judge("加速中（賃金インフレ圧力）", "bad")


def judge_sentiment(score):
    if score < -60:
        return _judge("急落恐怖（パニック）", "bad")
    if score < -20:
        return _judge("リスクオフ（警戒）", "bad")
    if score <= 20:
        return _judge("中立")
    if score <= 60:
        return _judge("リスクオン", "good")
    return _judge("強いモメンタム", "good")


def judge_real_yield(value):
    if value >= 2.5:
        return _judge("強い引き締め", "bad")
    if value >= 2.0:
        return _judge("引き締め的", "bad")
    if value >= 1.0:
        return _judge("中立圏")
    if value >= 0:
        return _judge("緩和的")
    return _judge("マイナス（超緩和）")


def judge_high_yield(value, chg1m, lo, hi):
    """ハイイールド債スプレッドの判定。

    水準（7%・5%）と1ヶ月の拡大幅（+1.0pt・+0.5pt）で警戒を出し、それ以外は1年レンジの
    中での位置で言い分ける。以前は「3.5%未満なら低水準（楽観）」としていたが、1年レンジの
    上限に近い 3.48% でも「楽観」になっていたので、レンジ内の位置を見るようにした。
    """
    chg = _round_half_up(chg1m, 2)  # 画面に出る「1ヶ月前との差」と同じ丸め
    if value >= 7:
        return _judge("危機水準（2008年・2020年級）", "bad")
    if value >= 5:
        return _judge("信用ストレス", "bad")
    if chg >= 1.0:
        return _judge("急拡大（要警戒）", "bad")
    if chg >= 0.5:
        return _judge("拡大中（警戒）", "bad")
    pos = (value - lo) / (hi - lo) if hi > lo else 0.5
    eps = 1e-9  # 割り算の誤差で、ちょうど 80%・20% の値が境目の外に出ないようにする
    if pos >= 0.8 - eps:
        return _judge("1年レンジ上限付近")
    if pos <= 0.2 + eps and value < 3.5:
        return _judge("低水準", "good")
    return _judge("平常")


def judge_auction(score, outdated):
    """入札の需要判定。警告として色を付けるのは「弱め」だけ（「強め」は色なし）。

    最新の結果が古いとき（outdated）は、どの判定にも色を付けない。
    """
    if score >= 0.3:
        return _judge("需要 強め")
    if score <= -0.3:
        return _judge("需要 弱め", "" if outdated else "bad")
    return _judge("需要 平均並み")


# ── ゲージのカード ────────────────────────────────────────

def compute_forecast(bundle):
    """政策バイアス・各モメンタム・センチメントを計算する。"""
    series = bundle.get("series") or {}
    fs = bundle.get("forecast_series") or {}

    cpi = _momentum_of(_obs(fs.get("CPILFESL")))
    pce = _momentum_of(_obs(fs.get("PCEPILFE")))
    momentum = None
    if cpi and pce:
        score = ((cpi["ann3"] - cpi["yoy"]) + (pce["ann3"] - pce["yoy"])) / 2  # pp
        deflation = (cpi["ann3"] + pce["ann3"]) / 2 < 0
        momentum = {"cpi": cpi, "pce": pce, "score": score, "deflation": deflation,
                    **judge_momentum(score, deflation)}

    un_obs = _obs(series.get("UNRATE"))
    unrate = un_obs[-1]["value"] if un_obs else None
    rate = policy_rate(fs)   # FF金利の実績。金利が変わった直後は、決定済みの変更幅を足した水準
    effr, nrou = rate["value"] if rate else None, _last(fs.get("NROU"))
    dgs2, exp1 = _last(fs.get("DGS2")), _last(fs.get("EXPINF1YR"))
    pi = pce["yoy"] if pce else None  # コアPCE前年比をインフレ率とする

    policy = None
    if all(v is not None for v in (pi, unrate, effr, nrou, dgs2, exp1)):
        # テイラールール: i* = π + r*(0.5) + 0.5(π−2) + (u*−u)
        istar = pi + 0.5 + 0.5 * (pi - 2) + (nrou - unrate)
        taylor_gap = istar - effr   # +なら引き締め不足 = タカ圧力
        mkt = dgs2 - effr           # +なら利上げ織り込み
        exp_gap = exp1 - 2          # 期待インフレの2%超過
        raw = 0.4 * (taylor_gap / 2) + 0.4 * (mkt / 1.5) + 0.2 * (exp_gap / 1)
        score = _clamp1(raw) * 100
        policy = {"score": score, "istar": istar, "taylorGap": taylor_gap, "mkt": mkt,
                  "expGap": exp_gap, "pi": pi, "unrate": unrate, "nrou": nrou,
                  "effr": effr, "effrAdj": rate["adj"], "exp1": exp1, **judge_policy(score)}

    # 株式市場センチメント: モメンタム相場=+100 ↔ 急落恐怖=−100
    # CNN Fear & Greed と同系の成分をFREDデータで自前計算（アンカーは歴史的水準の固定値）
    market = None
    sp = [o["value"] for o in _obs(fs.get("SP500"))]
    vix, hyoas = _last(fs.get("VIXCLS")), _last(fs.get("BAMLH0A0HYM2"))
    if len(sp) >= 252 and vix is not None and hyoas is not None:
        price = sp[-1]
        ma125 = _avg(sp[-125:])
        hi52 = max(sp[-252:])
        mom_pct = (price / ma125 - 1) * 100   # 125日線乖離（%）
        dd_pct = (price / hi52 - 1) * 100     # 52週高値からの下落率（%）
        c = {
            "momentum": _clamp1(mom_pct / 8),         # ±8%乖離でフルスケール
            "drawdown": _clamp1(1 + dd_pct / 10),     # 高値圏=+1、−10%調整=0、−20%弱気=−1
            "vix": _clamp1((22 - vix) / 10),          # VIX12=+1、22=0、32=−1
            "credit": _clamp1((4.5 - hyoas) / 2),     # OAS2.5%=+1、4.5%=0、6.5%=−1
        }
        score = 100 * (0.3 * c["momentum"] + 0.2 * c["drawdown"] + 0.3 * c["vix"] + 0.2 * c["credit"])
        market = {"score": score, "c": c, "price": price, "ma125": ma125, "hi52": hi52,
                  "momPct": mom_pct, "ddPct": dd_pct, "vix": vix, "hyoas": hyoas,
                  **judge_sentiment(score)}

    # 日経225センチメント: 構成は米国版と同系。日経VI・日本の信用スプレッドは
    # 無料日次ソースが無いため、実現ボラ+米VIXと円レート（急円高=リスクオフ）で代替。
    nikkei = None
    nk = [o["value"] for o in _obs(fs.get("NIKKEI225"))]
    jpy = [o["value"] for o in _obs(fs.get("USDJPY"))]
    if len(nk) >= 252 and vix is not None:
        price = nk[-1]
        ma125 = _avg(nk[-125:])
        hi52 = max(nk[-252:])
        mom_pct = (price / ma125 - 1) * 100
        dd_pct = (price / hi52 - 1) * 100
        rets = [math.log(nk[i] / nk[i - 1]) for i in range(len(nk) - 20, len(nk))]
        mean = _avg(rets)
        rv = (math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
              * math.sqrt(250) * 100)  # 20日実現ボラ（年率%）
        fx_pct = (jpy[-1] / jpy[-26] - 1) * 100 if len(jpy) >= 26 else None  # 25日円変化率
        c = {
            "momentum": _clamp1(mom_pct / 10),    # 日経は高ボラのため±10%でフルスケール
            "drawdown": _clamp1(1 + dd_pct / 12),  # 高値=+1、−12%=0、−24%=−1
            "rvol": _clamp1((20 - rv) / 8),       # 実現ボラ12%=+1、20%=0、28%=−1
            "vix": _clamp1((22 - vix) / 10),
        }
        # 円成分（+円安=追い風）。取得不可時は米HY OASで代替
        fifth, fx_fallback = None, False
        if fx_pct is not None:
            c["yen"] = fifth = _clamp1(fx_pct / 4)
        elif hyoas is not None:
            c["credit"] = fifth = _clamp1((4.5 - hyoas) / 2)
            fx_fallback = True
        if fifth is not None:
            score = 100 * (0.3 * c["momentum"] + 0.2 * c["drawdown"] + 0.15 * c["rvol"]
                           + 0.15 * c["vix"] + 0.2 * fifth)
            nikkei = {"score": score, "c": c, "price": price, "momPct": mom_pct, "ddPct": dd_pct,
                      "rv": rv, "vix": vix, "fxPct": fx_pct, "hyoas": hyoas,
                      "fxFallback": fx_fallback, "jpyLatest": jpy[-1] if jpy else None,
                      **judge_sentiment(score)}

    # 賃金モメンタム: 平均時給(月次)とECI(四半期)の「直近年率 − 前年比」の平均
    # （インフレ・モメンタムと同じ2系列構成。ECI欠損時は平均時給のみ）
    wage = None
    ahe = _momentum_of(_obs(fs.get("CES0500000003")))
    # ECIは四半期（観測日は四半期初月）。3ヶ月前比の年率=QoQ年率、12ヶ月前比=前年比
    eci = None
    eci_q = annualized_at(_obs(fs.get("ECIWAG")), 3)
    eci_y = annualized_at(_obs(fs.get("ECIWAG")), 12)
    if eci_q and eci_y:
        eci = {"annQ": eci_q["value"], "yoy": eci_y["value"],
               "approx": {"annQ": eci_q["approx"], "yoy": eci_y["approx"]}}
    if ahe:
        ahe_score = ahe["ann3"] - ahe["yoy"]
        eci_score = eci["annQ"] - eci["yoy"] if eci else None
        score = (ahe_score + eci_score) / 2 if eci_score is not None else ahe_score
        wage = {"ahe": ahe, "eci": eci, "aheScore": ahe_score, "eciScore": eci_score,
                "score": score, **judge_wage(score)}

    # 雇用モメンタム: 雇用者数の増勢+サームルール+失業保険申請の複合
    # （+100=雇用堅調 ↔ −100=急悪化）
    labor = None
    pay_obs = _obs(series.get("PAYEMS"))  # 前月差（千人）
    ic_obs = _obs(series.get("ICSA"))     # 週次（件）
    if len(pay_obs) >= 12 and len(un_obs) >= 12 and len(ic_obs) >= 26:
        pay = [o["value"] for o in pay_obs]
        un = [o["value"] for o in un_obs]
        ic = [o["value"] for o in ic_obs]
        p3, p12 = _avg(pay[-3:]), _avg(pay[-12:])
        # サームルールはFREDのリアルタイム公式値（失業率の3ヶ月平均 − その過去12ヶ月の
        # 最小値）を使う。最新の失業率と同じ月の値がまだ無いときだけ簡易計算で代替する
        # （簡易計算は「3ヶ月平均 − 単月の12ヶ月最小」で、公式値より大きく出やすい）。
        sahm_obs = _obs(fs.get("SAHMREALTIME"))
        sahm_last = sahm_obs[-1] if sahm_obs else None
        sahm_official = bool(sahm_last) and sahm_last["date"][:7] >= un_obs[-1]["date"][:7]
        sahm = sahm_last["value"] if sahm_official else _avg(un[-3:]) - min(un[-12:])
        ic4, ic26 = _avg(ic[-4:]), _avg(ic[-26:])
        ic_pct = (ic4 / ic26 - 1) * 100
        c = {
            "payroll": _clamp1((p3 - p12) / 100),    # 増勢±10万人（千人単位）でフルスケール
            "sahm": _clamp1((0.25 - sahm) / 0.25),   # 0pp=+1、0.25=0、0.5pp（後退シグナル）=−1
            "claims": _clamp1(-ic_pct / 10),         # 4週平均が26週平均±10%でフルスケール
        }
        score = 100 * (0.4 * c["payroll"] + 0.3 * c["sahm"] + 0.3 * c["claims"])
        labor = {"score": score, "c": c, "p3": p3, "p12": p12, "sahm": sahm,
                 "sahmOfficial": sahm_official, "ic4": ic4, "ic26": ic26, "icPct": ic_pct,
                 **judge_labor(score)}

    return {"momentum": momentum, "policy": policy, "market": market,
            "nikkei": nikkei, "wage": wage, "labor": labor}


# ── 政策金利の今の水準 ────────────────────────────────────

def policy_rate(fs):
    """政策金利の今の水準。FF金利の実績（EFFR）に、実績にまだ出ていない誘導目標の変更を足す。

    FF金利の実績は1営業日遅れて公表される。FOMC が金利を変えた直後の1〜2日は実績が古い水準の
    ままなので、誘導目標の中心（上限 DFEDTARU と下限 DFEDTARL の平均。当日分まで入る）が、
    実績の最終日より後に動いていれば、その幅を足す。
    誘導目標が動いていないときは何も足さない（据え置きなのか、誘導目標のデータがまだ更新されて
    いないだけなのかを、データからは区別できないため）。

    返り値: {"value": 補正後の水準, "observed": 実績, "date": 実績の日付,
             "adj": 足した幅（%pt。足していなければ 0.0）, "targetDate": 補正に使った誘導目標の日付}
    FF金利の実績が無ければ None。
    """
    effr_obs = _obs(fs.get("EFFR"))
    if not effr_obs:
        return None
    last = effr_obs[-1]
    out = {"value": last["value"], "observed": last["value"], "date": last["date"],
           "adj": 0.0, "targetDate": None}
    lower = {o["date"]: o["value"] for o in _obs(fs.get("DFEDTARL"))}
    mids = [{"date": o["date"], "value": (o["value"] + lower[o["date"]]) / 2}
            for o in _obs(fs.get("DFEDTARU")) if o["date"] in lower]
    base = _on_or_before(mids, last["date"])
    if base and mids[-1]["date"] > last["date"]:
        adj = round(mids[-1]["value"] - base["value"], 4)
        if adj:
            out.update(value=last["value"] + adj, adj=adj, targetDate=mids[-1]["date"])
    return out


# ── FF金利先物からの織り込みパス ──────────────────────────
# ZQ先物は「当該月のEFFR日次平均」で決済されるため、含意金利=100−価格。
# 会合のない月の含意金利は、その時点の政策金利の織り込みそのものになる。

def compute_ff_path(bundle, today):
    ff = bundle.get("ff_futures")
    contracts = (ff or {}).get("contracts") or []
    if not contracts:
        return None
    now = policy_rate(bundle.get("forecast_series") or {})
    if not now:
        return None
    effr = now["value"]   # 金利が変わった直後は、決定済みの変更幅を足した水準

    cs = sorted(contracts, key=lambda c: c["month"])
    by_month = {c["month"]: c for c in cs}
    delta12m = (cs[-1]["implied"] - effr) * 100  # bp
    points = [{"date": c["month"] + "-01", "value": c["implied"]} for c in cs]

    # 会合ごとの変更確率。会合前の金利 r_start から会合後の金利 r_end を1会合ずつ解き、
    # r_end を次の会合の r_start に引き継ぐ（連鎖）。
    def has_meeting(ym):
        return any(d.startswith(ym) for d in FOMC_DECISIONS)

    def solve_end(dec, r_start):
        ym = dec[:7]
        next_ym = _add_months(ym, 1)
        # 翌月に会合が無ければ、翌月の限月がそのまま会合後の水準（最も素直）
        if not has_meeting(next_ym) and next_ym in by_month:
            return by_month[next_ym]["implied"]
        # 翌月にも会合があるときは、会合月の限月（月平均）から日数按分で解く。
        # 新しい金利は決定日の翌日から効くので implied(M) = (d×r_start + (N−d)×r_end)/N。
        # 月末の会合は分母 N−d が小さくノイズを増幅するため算出しない。
        if ym in by_month:
            d = int(dec[8:10])
            n_days = calendar.monthrange(int(dec[:4]), int(dec[5:7]))[1]
            if n_days - d >= 5:
                return (n_days * by_month[ym]["implied"] - d * r_start) / (n_days - d)
        return None

    rate = effr
    # 会合は済んだがFF金利の実績にまだ反映されていない場合（新しい金利が効くのは
    # 決定日の翌日、その実績が公表されるのはさらに翌営業日）は、その会合の分だけ出発点を
    # 進めておく。決定の結果が誘導目標に出ていれば、それは上の effr にもう足してある。
    # 出ていなければ、先物から会合後の水準を解いて進める。
    for dec in FOMC_DECISIONS:
        if now["date"] <= dec < today:
            if now["adj"] and dec < now["targetDate"]:
                continue
            r_end = solve_end(dec, rate)
            if r_end is not None:
                rate = r_end

    meetings = []
    chain_ok = True
    for dec in [d for d in FOMC_DECISIONS if d >= today][:FOMC_SHOWN]:
        r_end = solve_end(dec, rate) if chain_ok else None
        if r_end is None:
            # 1つ解けないと会合前の水準が分からないので、以降の会合も算出しない
            chain_ok = False
            meetings.append({"date": dec, "scenarios": None})
            continue
        # 変更幅を25bp刻みの隣り合う2シナリオに配分（例: +17bp → 据え置き32% / +25bp 68%）
        n = (r_end - rate) / 0.25
        k = math.floor(n + 1e-9)
        frac = n - k
        scenarios = [s for s in ({"moves": k, "prob": 1 - frac}, {"moves": k + 1, "prob": frac})
                     if s["prob"] >= 0.005]
        meetings.append({"date": dec, "rStart": rate, "rEnd": r_end,
                         "diffBp": (r_end - rate) * 100, "scenarios": scenarios})
        rate = r_end

    direction = "利上げ" if delta12m > 12.5 else "利下げ" if delta12m < -12.5 else "据え置き"
    return {"asOf": ff.get("as_of"), "stale": bool(ff.get("stale")), "contracts": cs,
            "points": points, "effr": effr, "effrAdj": now["adj"], "delta12m": delta12m,
            "moves": delta12m / 25,
            "dir": direction, "meetings": meetings}


# ── 日次系列（実質金利・ハイイールド債） ──────────────────

def daily_stats(entry):
    """日次系列の直近値・約1ヶ月前（暦30日前以前の最後の観測）との差・1年レンジ。"""
    obs = _obs(entry)
    if len(obs) < 30:
        return None
    last = obs[-1]
    cut = (datetime.date.fromisoformat(last["date"]) - datetime.timedelta(days=30)).isoformat()
    m_ago = next((o for o in reversed(obs) if o["date"] <= cut), obs[0])
    year = [o["value"] for o in obs[-DAILY_RANGE_POINTS:]]
    return {"last": last, "mAgo": m_ago, "chg1m": last["value"] - m_ago["value"],
            "lo": min(year), "hi": max(year), "stale": bool(entry.get("stale"))}


def compute_daily(bundle):
    fs = bundle.get("forecast_series") or {}
    out = {}

    real = daily_stats(fs.get("DFII10"))
    if real:
        # 名目 = 実質 + 期待インフレ（同じ日の名目10年債利回りで分解）
        nominal = next((o["value"] for o in _obs(fs.get("DGS10"))
                        if o["date"] == real["last"]["date"]), None)
        real.update(nominal=nominal, **judge_real_yield(real["last"]["value"]))
    out["DFII10"] = real

    hy = daily_stats(fs.get("BAMLH0A0HYM2"))
    if hy:
        hy.update(judge_high_yield(hy["last"]["value"], hy["chg1m"], hy["lo"], hy["hi"]))
    out["BAMLH0A0HYM2"] = hy
    return out


# ── 金利（イールドカーブ・10年債の変化の内訳・タームプレミアム） ──

def _on_or_before(obs, date):
    """date 以前で最も新しい観測。無ければ None。"""
    return next((o for o in reversed(obs) if o["date"] <= date), None)


def _days_before(iso, days):
    return (datetime.date.fromisoformat(iso) - datetime.timedelta(days=days)).isoformat()


def _diff(a, b):
    """利回りどうしの差。元の値は小数2〜4桁なので、引き算の端数（0.15000000000000036 など）を落とす。"""
    return round(a - b, 4)


def judge_curve(d2, d10):
    """2年債と10年債の利回りの変化（pt）から、カーブの形の変化を呼び分ける。

    傾き（10年 − 2年）が広がればスティープ化、縮めばフラット化。動きの大きいほうの年限が
    主導したとみて、それが上昇ならベア（債券安）、低下ならブル（債券高）。
    傾きがほとんど変わらないときは、全体の上下だけを言う。
    """
    d2, d10 = _round_half_up(d2, 2), _round_half_up(d10, 2)  # 画面に出る数字と同じ丸め
    slope = _round_half_up(d10 - d2, 2)
    eps = 1e-9
    if abs(slope) < CURVE_MOVE_MIN - eps:
        if min(d2, d10) >= CURVE_MOVE_MIN - eps:
            return _judge("平行に上昇")
        if max(d2, d10) <= -CURVE_MOVE_MIN + eps:
            return _judge("平行に低下")
        return _judge("ほぼ変わらず")
    lead = d10 if abs(d10) >= abs(d2) else d2
    if slope > 0:
        return _judge("ベア・スティープ（長期金利が主導して上昇）" if lead > 0
                      else "ブル・スティープ（短期金利が主導して低下）")
    return _judge("ベア・フラット（短期金利が主導して上昇）" if lead > 0
                  else "ブル・フラット（長期金利が主導して低下）")


def compute_curve(bundle):
    """イールドカーブ。各年限の利回りと1ヶ月の変化、2年10年差、形の変化の呼び名。

    年限ごとの値は、全年限がそろっている最も新しい日（asOf）のもの。1ヶ月前は、
    その30日前以前で最も新しい日（10年債の観測日に合わせる）。
    2年10年差（spread）は T10Y2Y があればそれを使う。年限ごとの系列より1営業日早く
    更新されるので、日付が asOf より新しいことがある。
    """
    fs = bundle.get("forecast_series") or {}
    series = {sid: _obs(fs.get(sid)) for sid, _ in CURVE_TENORS}
    if not series["DGS2"] or not series["DGS10"]:
        return None
    as_of = min(obs[-1]["date"] for obs in series.values() if obs)
    base = _on_or_before(series["DGS10"], _days_before(as_of, 30))
    if base is None:
        return None  # 1ヶ月前と比べられるだけの長さが無い

    tenors, by_id = [], {}
    for sid, name in CURVE_TENORS:
        now, ago = _on_or_before(series[sid], as_of), _on_or_before(series[sid], base["date"])
        if not now or not ago:
            continue
        item = {"id": sid, "name": name, "value": now["value"], "chg1m": _diff(now["value"], ago["value"])}
        tenors.append(item)
        by_id[sid] = item
    if "DGS2" not in by_id or "DGS10" not in by_id:
        return None

    spread = daily_stats(fs.get("T10Y2Y"))
    if spread is None:  # 取れていないときは、年限ごとの値から計算する（1年レンジは出せない）
        now = _diff(by_id["DGS10"]["value"], by_id["DGS2"]["value"])
        chg = _diff(by_id["DGS10"]["chg1m"], by_id["DGS2"]["chg1m"])
        spread = {"last": {"date": as_of, "value": now},
                  "mAgo": {"date": base["date"], "value": _diff(now, chg)},
                  "chg1m": chg, "lo": None, "hi": None, "stale": False}
    else:
        spread["chg1m"] = _diff(spread["last"]["value"], spread["mAgo"]["value"])
    stale = spread["stale"] or any((fs.get(sid) or {}).get("stale") for sid, _ in CURVE_TENORS)
    return {"asOf": as_of, "mAgoDate": base["date"], "tenors": tenors, "spread": spread,
            "inverted": spread["last"]["value"] < 0, "stale": bool(stale),
            **judge_curve(by_id["DGS2"]["chg1m"], by_id["DGS10"]["chg1m"])}


def judge_decomp(d_nominal, d_real):
    """10年債利回りの変化を、実質金利と期待インフレのどちらが主導したかで呼び分ける。"""
    n = _round_half_up(d_nominal, 2)
    eps = 1e-9
    if abs(n) < DECOMP_MOVE_MIN - eps:
        return _judge("ほぼ変わらず")
    way = "上昇" if n > 0 else "低下"
    share = d_real / d_nominal  # 実質金利の変化が占める割合（逆向きなら負、名目より大きければ1超）
    if share >= DECOMP_LEAD_SHARE - eps:
        return _judge(f"実質金利が主導して{way}")
    if share <= 1 - DECOMP_LEAD_SHARE + eps:
        return _judge(f"期待インフレが主導して{way}")
    return _judge(f"実質金利と期待インフレがともに{way}")


def compute_decomp(bundle):
    """10年債利回りの変化を「実質金利の変化 + 期待インフレの変化」に分ける（1ヶ月・3ヶ月）。

    期待インフレ = 名目10年債利回り − 10年実質金利（ブレークイーブン・インフレ率）。
    名目と実質の両方がそろっている日どうしで比べる。判定は1ヶ月の変化で付ける。
    """
    fs = bundle.get("forecast_series") or {}
    nominal = {o["date"]: o["value"] for o in _obs(fs.get("DGS10"))}
    real = [o for o in _obs(fs.get("DFII10")) if o["date"] in nominal]
    if not real:
        return None

    def at(o):
        n = nominal[o["date"]]
        return {"date": o["date"], "nominal": n, "real": o["value"], "bei": _diff(n, o["value"])}

    now = at(real[-1])
    periods = {}
    for key, days in (("m1", 30), ("m3", 91)):
        base = _on_or_before(real, _days_before(now["date"], days))
        if base is None:
            periods[key] = None
            continue
        b = at(base)
        periods[key] = {"from": b, "nominal": _diff(now["nominal"], b["nominal"]),
                        "real": _diff(now["real"], b["real"]), "bei": _diff(now["bei"], b["bei"])}
    if periods["m1"] is None:
        return None
    stale = any((fs.get(sid) or {}).get("stale") for sid in ("DGS10", "DFII10"))
    return {"now": now, **periods, "stale": bool(stale),
            **judge_decomp(periods["m1"]["nominal"], periods["m1"]["real"])}


def judge_range_position(value, lo, hi):
    """1年レンジ（最小〜最大）の中での位置を言う。色は付けない。"""
    pos = (value - lo) / (hi - lo) if hi > lo else 0.5
    eps = 1e-9
    if pos >= 0.8 - eps:
        return _judge("1年レンジ上限付近")
    if pos <= 0.2 + eps:
        return _judge("1年レンジ下限付近")
    return _judge("1年レンジの中ほど")


def compute_term_premium(bundle):
    """10年債のタームプレミアム（FRB の Kim-Wright モデルの推計値）。3ヶ月前との差も出す。"""
    entry = (bundle.get("forecast_series") or {}).get("THREEFYTP10")
    tp = daily_stats(entry)
    if tp is None:
        return None
    base = _on_or_before(_obs(entry), _days_before(tp["last"]["date"], 91))
    tp["chg1m"] = _diff(tp["last"]["value"], tp["mAgo"]["value"])
    tp["chg3m"] = _diff(tp["last"]["value"], base["value"]) if base else None
    tp.update(judge_range_position(tp["last"]["value"], tp["lo"], tp["hi"]))
    return tp


def compute_fwd_inflation(bundle):
    """5年先5年の期待インフレ率（5年後から5年間の期待インフレ。目先の原油などの影響を受けにくい）。"""
    stats = daily_stats((bundle.get("forecast_series") or {}).get("T5YIFR"))
    if stats:
        stats["chg1m"] = _diff(stats["last"]["value"], stats["mAgo"]["value"])
    return stats


def compute_rates(bundle):
    return {
        "curve": _guard("rates.curve", lambda: compute_curve(bundle), None),
        "decomp": _guard("rates.decomp", lambda: compute_decomp(bundle), None),
        "termPremium": _guard("rates.termPremium", lambda: compute_term_premium(bundle), None),
        "fwdInflation": _guard("rates.fwdInflation", lambda: compute_fwd_inflation(bundle), None),
    }


# ── 市場（為替） ──────────────────────────────────────────

def compute_market(bundle):
    """為替のカード（ドル円・ドル指数）。直近値、約1ヶ月前からの変化率、1年レンジの中での位置。

    履歴が1年分に足りないとき（取得できず、短い前回分を引き継いだときなど）は、
    レンジと位置を出さない（lo・hi・label が None）。
    """
    fs = bundle.get("forecast_series") or {}
    out = {}
    for sid in MARKET_SERIES:
        stats = daily_stats(fs.get(sid))
        if stats:
            stats["chg1mPct"] = (stats["last"]["value"] / stats["mAgo"]["value"] - 1) * 100
            if len(_obs(fs.get(sid))) >= MARKET_RANGE_MIN_POINTS:
                stats.update(judge_range_position(stats["last"]["value"], stats["lo"], stats["hi"]))
            else:
                stats.update(lo=None, hi=None, label=None, cls="")
        out[sid] = stats
    return out


# ── 実績カードの下に足す行（総合インフレ・25〜54歳の就業率） ──

def compute_cards(bundle):
    """実績カードの下に足す行。{カードの系列ID: {"id", "name", "value", "approx", "note"} か None}。

    コアCPI・コアPCE のカードには総合の前年比（指数水準から計算。基準月が欠けていれば概算）、
    労働参加率のカードには25〜54歳の就業率を並べる。どちらも、カードの最新月と同じ月の値が
    あるときだけ出す（違う月の値を並べない）。value は画面に出す桁（小数1桁）に丸めてある。
    """
    series, fs = bundle.get("series") or {}, bundle.get("forecast_series") or {}
    out = {}
    for card_id, sid, name in HEADLINE_OF:
        out[card_id] = None
        card, levels = _obs(series.get(card_id)), _obs(fs.get(sid))
        if not card or not levels:
            continue
        upto = [o for o in levels if o["date"] <= card[-1]["date"]]
        if not upto or upto[-1]["date"] != card[-1]["date"]:
            continue
        yoy = annualized_at(upto, 12)
        if yoy is None:
            continue
        value = _round_half_up(yoy["value"], 1)
        gap = round(value - _round_half_up(card[-1]["value"], 1), 1)  # 画面に出る数字どうしの差
        note = "コアと同じ" if gap == 0 else f"コアより {abs(gap):.1f}pt {'高い' if gap > 0 else '低い'}"
        out[card_id] = {"id": sid, "name": name, "value": value, "approx": yoy["approx"], "note": note}

    card_id, sid, name = PRIME_AGE
    out[card_id] = None
    card, obs = _obs(series.get(card_id)), _obs(fs.get(sid))
    if card and len(obs) >= 2 and obs[-1]["date"] == card[-1]["date"]:
        out[card_id] = {"id": sid, "name": name, "value": _round_half_up(obs[-1]["value"], 1),
                        "approx": False, "note": f"前回 {_round_half_up(obs[-2]['value'], 1):.1f}%"}
    return out


# ── 国債入札 ──────────────────────────────────────────────

def compute_auction(term, today):
    """直近の入札の需要を、同じ年限の過去 AUCTION_AVG_N 回の平均と比べて判定する。"""
    past = (term or {}).get("past") or []
    if len(past) < 2:
        return None
    last, prev = past[-1], past[-2]
    base = past[-1 - AUCTION_AVG_N:-1]  # 直近を除く過去N回

    def avg(key):
        return sum(r[key] for r in base) / len(base)

    avg_b2c, avg_dealer = avg("bid_to_cover"), avg("dealer_pct")
    c = {
        "b2c": _clamp1((last["bid_to_cover"] - avg_b2c) / 0.2),    # 平均比±0.2倍でフルスケール
        "dealer": _clamp1((avg_dealer - last["dealer_pct"]) / 5),  # 平均比−5pt=+1（受け皿依存が少ない）
    }
    score = 0.5 * c["b2c"] + 0.5 * c["dealer"]
    upcoming = next((u for u in (term.get("upcoming") or []) if u["date"] >= today), None)
    latest_date = term.get("latest_date") or last["date"]
    outdated = _days_between(latest_date, today) >= AUCTION_STALE_DAYS
    return {"last": last, "prev": prev, "n": len(base), "avgB2c": avg_b2c,
            "avgDealer": avg_dealer, "avgIndirect": avg("indirect_pct"), "c": c,
            "score": score, "next": upcoming, "latestDate": latest_date,
            "outdated": outdated, **judge_auction(score, outdated)}


def compute_auctions(bundle, today):
    terms = (bundle.get("auctions") or {}).get("terms") or {}
    return {key: compute_auction(terms.get(key), today) for key in AUCTION_TERMS}


# ── まとめ ────────────────────────────────────────────────

def _guard(name, fn, fallback):
    """1つの計算の想定外の失敗で、data.json 全体の更新を止めない（その項目だけ欠ける）。"""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — どんな入力でも更新は続ける
        print(f"  [derive] {name}: 計算できませんでした（{type(e).__name__}: {e}）")
        return fallback


def derive(bundle, today=None):
    """bundle から導出値を計算して返す（bundle は書き換えない）。today は YYYY-MM-DD（UTC）。"""
    today = today or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    empty_forecast = {k: None for k in ("momentum", "policy", "market", "nikkei", "wage", "labor")}
    return {
        "today": today,
        "params": {"auctionAvgN": AUCTION_AVG_N, "auctionStaleDays": AUCTION_STALE_DAYS},
        "forecast": _guard("forecast", lambda: compute_forecast(bundle), empty_forecast),
        "ff_path": _guard("ff_path", lambda: compute_ff_path(bundle, today), None),
        "daily": _guard("daily", lambda: compute_daily(bundle), {k: None for k in DAILY_SERIES}),
        "rates": _guard("rates", lambda: compute_rates(bundle), {k: None for k in RATES_KEYS}),
        "cards": _guard("cards", lambda: compute_cards(bundle), {}),
        "market": _guard("market", lambda: compute_market(bundle), {k: None for k in MARKET_SERIES}),
        "auctions": _guard("auctions", lambda: compute_auctions(bundle, today),
                           {k: None for k in AUCTION_TERMS}),
    }
