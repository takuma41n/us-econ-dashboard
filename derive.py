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
    effr, nrou = _last(fs.get("EFFR")), _last(fs.get("NROU"))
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
                  "effr": effr, "exp1": exp1, **judge_policy(score)}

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


# ── FF金利先物からの織り込みパス ──────────────────────────
# ZQ先物は「当該月のEFFR日次平均」で決済されるため、含意金利=100−価格。
# 会合のない月の含意金利は、その時点の政策金利の織り込みそのものになる。

def compute_ff_path(bundle, today):
    ff = bundle.get("ff_futures")
    contracts = (ff or {}).get("contracts") or []
    if not contracts:
        return None
    effr_obs = _obs((bundle.get("forecast_series") or {}).get("EFFR"))
    if not effr_obs:
        return None
    effr_last = effr_obs[-1]
    effr = effr_last["value"]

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
    # 決定日の翌日、その実績が公表されるのはさらに翌営業日）は、その会合の分を
    # 先に解いて出発点を進めておく。
    for dec in FOMC_DECISIONS:
        if effr_last["date"] <= dec < today:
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
            "points": points, "effr": effr, "delta12m": delta12m, "moves": delta12m / 25,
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
        "auctions": _guard("auctions", lambda: compute_auctions(bundle, today),
                           {k: None for k in AUCTION_TERMS}),
    }
