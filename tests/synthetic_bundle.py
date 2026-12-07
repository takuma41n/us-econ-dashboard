"""テスト用の data.json（合成データ）を作る。

実際の統計や市場の値は使わず、式で作った数字だけを入れる（同じ結果が毎回出る）。
形は fetch_data.py の build_bundle() が作るものと同じ。「今日」は TODAY に固定。
"""
import datetime
import math

TODAY = "2026-12-07"


def _monthly(start_ym, n, fn, skip=()):
    """start_ym（"YYYY-MM"）から n ヶ月分。skip に入れた月は欠損にする。"""
    out = []
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    for i in range(n):
        ym = f"{y:04d}-{m:02d}"
        if ym not in skip:
            out.append({"date": ym + "-01", "value": round(fn(i), 4)})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _business_days(start, end):
    d, last = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
    while d <= last:
        if d.weekday() < 5:
            yield d.isoformat()
        d += datetime.timedelta(days=1)


def _daily(start, end, fn):
    return [{"date": day, "value": round(fn(i), 4)}
            for i, day in enumerate(_business_days(start, end))]


def _weekly(end, n, fn):
    last = datetime.date.fromisoformat(end)
    days = [last - datetime.timedelta(days=7 * k) for k in range(n - 1, -1, -1)]
    return [{"date": d.isoformat(), "value": round(fn(i), 1)} for i, d in enumerate(days)]


def _entry(sid, obs, units="lin"):
    return {"series_id": sid, "units": units, "observations": obs}


def _auctions(term_years, base_yield):
    """月1回の入札を10回分と、予定を2回分。"""
    past = []
    for i in range(10):
        month = 2 + i  # 2026-02 〜 2026-11
        past.append({
            "date": f"2026-{month:02d}-{10 + (i % 3):02d}",
            "reopening": i % 3 != 0,
            "amount_bn": 42.0 if i % 3 == 0 else 39.0,
            "high_yield": round(base_yield + 0.03 * i + 0.02 * math.sin(i), 3),
            "coupon": round(base_yield, 3),
            "bid_to_cover": round(2.55 + 0.08 * math.sin(i * 1.3) - (0.12 if i == 9 else 0), 2),
            "dealer_pct": round(9.0 + 2.5 * math.cos(i * 0.9) + (2.2 if i == 9 else 0), 1),
            "indirect_pct": round(68.0 + 3.0 * math.sin(i * 0.7), 1),
            "direct_pct": round(20.0 + 1.5 * math.cos(i * 0.5), 1),
        })
    upcoming = [{"date": "2026-12-08" if term_years == 10 else "2026-12-10",
                 "reopening": True, "amount_bn": 39.0 if term_years == 10 else 22.0},
                {"date": "2027-01-12", "reopening": True, "amount_bn": None}]
    return {"past": past, "upcoming": upcoming, "latest_date": past[-1]["date"]}


def build():
    """合成データの data.json（dict）を返す。"""
    # 指数水準（月次）。2025-10 は欠損にして、基準月の代用（概算）を通す
    cpi = _monthly("2024-06", 30, lambda i: 318.0 * 1.0024 ** i + 0.15 * math.sin(i), skip=("2025-10",))
    pce = _monthly("2024-06", 30, lambda i: 122.0 * 1.0021 ** i + 0.05 * math.cos(i))
    ahe = _monthly("2024-06", 30, lambda i: 35.0 * 1.0031 ** i + 0.01 * math.sin(i * 0.8))
    eci = [o for o in _monthly("2023-07", 40, lambda i: 160.0 * 1.0029 ** i) if int(o["date"][5:7]) % 3 == 1]

    unrate = _monthly("2024-06", 30, lambda i: 4.3 - 0.01 * i + 0.1 * math.sin(i * 0.6), skip=("2025-10",))
    payems = _monthly("2024-06", 30, lambda i: 110 + 90 * math.sin(i * 1.1))
    icsa = _weekly("2026-11-28", 56, lambda i: 222000 + 9000 * math.sin(i * 0.4) - 150 * i)

    daily_start, daily_end = "2025-09-01", "2026-12-04"
    sp = _daily(daily_start, daily_end, lambda i: 5000 * (1 + 0.0005 * i) + 70 * math.sin(i / 9))
    nikkei = _daily(daily_start, daily_end, lambda i: 40000 * (1 + 0.0002 * i) + 900 * math.sin(i / 6))
    usdjpy = _daily("2026-09-01", daily_end, lambda i: 150 + 0.03 * i + 0.8 * math.sin(i / 4))
    hy = _daily("2025-11-20", daily_end, lambda i: 3.1 + 0.4 * math.sin(i / 40) + 0.0008 * i)
    real = _daily("2025-11-20", daily_end, lambda i: 2.2 + 0.3 * math.sin(i / 55) + 0.001 * i)
    dgs10 = _daily("2026-09-01", daily_end, lambda i: 4.4 + 0.2 * math.sin(i / 17))
    dgs2 = _daily("2026-09-01", daily_end, lambda i: 4.1 + 0.15 * math.sin(i / 13))
    # 金利のカード用（DGS2・DGS10 は上の式のまま。変えると移行時の照合用の値が変わる）
    dgs5 = _daily("2026-09-01", daily_end, lambda i: 4.2 + 0.18 * math.sin(i / 15))
    dgs30 = _daily("2026-09-01", daily_end, lambda i: 4.8 + 0.12 * math.sin(i / 19) + 0.002 * i)
    spread = [{"date": a["date"], "value": round(a["value"] - b["value"], 2)} for a, b in zip(dgs10, dgs2)]
    term_premium = _daily("2025-11-20", "2026-11-27", lambda i: 0.5 + 0.2 * math.sin(i / 45) + 0.0006 * i)
    fwd_inflation = _daily("2026-09-01", daily_end, lambda i: 2.2 + 0.05 * math.sin(i / 11))
    vix = _daily("2026-10-01", daily_end, lambda i: 17 + 3 * math.sin(i / 5))
    effr = _daily("2026-09-01", "2026-12-03", lambda i: 3.9)

    # FF金利先物: 12月〜翌年12月の13限月（含意金利を式で置く）
    contracts = []
    for k in range(13):
        y, m = (2026, 12) if k == 0 else (2027, k)
        implied = round(4.08 + 0.055 * k - 0.0022 * k * k, 4)
        contracts.append({"symbol": f"ZQ{'FGHJKMNQUVXZ'[m - 1]}{y % 100}.CBT", "month": f"{y}-{m:02d}",
                          "price": round(100 - implied, 4), "implied": implied})

    return {
        "generated_at": TODAY + "T10:00:00+00:00",
        "series": {
            "UNRATE": _entry("UNRATE", unrate),
            "PAYEMS": _entry("PAYEMS", payems, "chg"),
            "ICSA": _entry("ICSA", icsa),
        },
        "forecast_series": {
            "CPILFESL": _entry("CPILFESL", cpi),
            "PCEPILFE": _entry("PCEPILFE", pce),
            "CES0500000003": _entry("CES0500000003", ahe),
            "ECIWAG": _entry("ECIWAG", eci),
            "EFFR": _entry("EFFR", effr),
            "NROU": _entry("NROU", _monthly("2025-07", 18, lambda i: 4.3)),
            "DGS2": _entry("DGS2", dgs2),
            "DGS10": _entry("DGS10", dgs10),
            "DGS5": _entry("DGS5", dgs5),
            "DGS30": _entry("DGS30", dgs30),
            "T10Y2Y": _entry("T10Y2Y", spread),
            "THREEFYTP10": _entry("THREEFYTP10", term_premium),
            "T5YIFR": _entry("T5YIFR", fwd_inflation),
            "DFII10": _entry("DFII10", real),
            "EXPINF1YR": _entry("EXPINF1YR", _monthly("2026-06", 6, lambda i: 2.7 + 0.05 * i)),
            "SP500": _entry("SP500", sp),
            "VIXCLS": _entry("VIXCLS", vix),
            "BAMLH0A0HYM2": _entry("BAMLH0A0HYM2", hy),
            "NIKKEI225": _entry("NIKKEI225", nikkei),
            "SAHMREALTIME": _entry("SAHMREALTIME", _monthly("2025-06", 18, lambda i: 0.1 + 0.05 * math.sin(i))),
            "USDJPY": _entry("USDJPY", usdjpy),
        },
        "nowcast": None,
        "ff_futures": {"as_of": "2026-12-04", "source": "synthetic", "contracts": contracts},
        "auctions": {"as_of": TODAY, "source": "synthetic",
                     "terms": {"10-Year": _auctions(10, 4.3), "30-Year": _auctions(30, 4.7)}},
    }
