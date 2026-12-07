"""derive.py（スコア・判定・会合ごとの確率などの計算）のテスト。

外部には接続しない。使うのは式で作った合成データ（tests/synthetic_bundle.py）だけ。

- GoldenTest: 計算を画面の JavaScript から Python に移したときに、移す前の JavaScript で
  合成データを計算した結果（tests/golden_derived.json）と一致することを確かめる。
  計算式を意図して変えたときは、この正解のほうも直すこと。
- それ以外: 手で計算できる小さな入力で、個々の関数と判定の境目を確かめる。

実行:  python3 -m unittest discover -s tests -v
"""
import copy
import json
import math
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import derive  # noqa: E402
import synthetic_bundle  # noqa: E402

TODAY = synthetic_bundle.TODAY


def obs(*pairs):
    return [{"date": d, "value": v} for d, v in pairs]


def levels(start_ym, values, skip=()):
    """start_ym から1ヶ月ごとの指数水準。skip の月は入れない（欠損）。"""
    out = []
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    for v in values:
        ym = f"{y:04d}-{m:02d}"
        if ym not in skip:
            out.append({"date": ym + "-01", "value": v})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


class GoldenTest(unittest.TestCase):
    """移す前の JavaScript の結果と一致すること。"""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "golden_derived.json"), encoding="utf-8") as f:
            cls.golden = json.load(f)
        cls.bundle = synthetic_bundle.build()

    def assert_same(self, want, got, path):
        if isinstance(want, dict):
            self.assertIsInstance(got, dict, path)
            for key, value in want.items():
                self.assertIn(key, got, f"{path}.{key}")
                self.assert_same(value, got[key], f"{path}.{key}")
        elif isinstance(want, list):
            self.assertIsInstance(got, list, path)
            self.assertEqual(len(want), len(got), path)
            for i, (a, b) in enumerate(zip(want, got)):
                self.assert_same(a, b, f"{path}[{i}]")
        elif isinstance(want, bool) or want is None or isinstance(want, str):
            self.assertEqual(want, got, path)
        else:
            self.assertTrue(math.isclose(want, got, rel_tol=1e-9, abs_tol=1e-9),
                            f"{path}: {want!r} != {got!r}")

    def test_matches_previous_javascript(self):
        self.assertEqual(sorted(self.golden), ["2026-12-07", "2026-12-10", "2027-02-01"])
        for today, want in self.golden.items():
            got = json.loads(json.dumps(derive.derive(self.bundle, today)))
            with self.subTest(today=today):
                self.assert_same(want, got, "derived")

    def test_every_card_is_computed(self):
        # 合成データは全カードの材料がそろっている。どれかが None なら比較が素通りになる
        got = derive.derive(self.bundle, TODAY)
        for key, value in got["forecast"].items():
            self.assertIsNotNone(value, key)
        self.assertIsNotNone(got["ff_path"])
        for group in ("daily", "auctions"):
            for key, value in got[group].items():
                self.assertIsNotNone(value, key)

    def test_does_not_modify_bundle(self):
        before = copy.deepcopy(self.bundle)
        derive.derive(self.bundle, TODAY)
        self.assertEqual(before, self.bundle)

    def test_result_is_json_serializable(self):
        text = json.dumps(derive.derive(self.bundle, TODAY), allow_nan=False)
        self.assertIn('"forecast"', text)


class AnnualizedAtTest(unittest.TestCase):
    def test_exact_base_month(self):
        # 毎月1%ずつ上がる指数: 3ヶ月前比の年率は 1.01^12 − 1
        data = levels("2026-01", [100 * 1.01 ** i for i in range(13)])
        got = derive.annualized_at(data, 3)
        self.assertAlmostEqual(got["value"], (1.01 ** 12 - 1) * 100, places=9)
        self.assertFalse(got["approx"])
        self.assertAlmostEqual(derive.annualized_at(data, 12)["value"], (1.01 ** 12 - 1) * 100, places=9)

    def test_missing_base_month_uses_earlier_month(self):
        # 2026-10 から3ヶ月前の 2026-07 が欠損 → 2026-06 を基準に4ヶ月として年率換算（概算）
        data = levels("2026-01", [100, 101, 102, 103, 104, 105, 106, 107, 108, 110], skip=("2026-07",))
        got = derive.annualized_at(data, 3)
        self.assertTrue(got["approx"])
        self.assertAlmostEqual(got["value"], ((110 / 105) ** (12 / 4) - 1) * 100, places=9)

    def test_gap_too_large(self):
        # 基準にできる月が3ヶ月を超えて前にしか無ければ計算しない
        data = obs(("2025-01-01", 100.0), ("2026-10-01", 110.0))
        self.assertIsNone(derive.annualized_at(data, 3))
        self.assertIsNotNone(derive.annualized_at(obs(("2026-03-01", 100.0), ("2026-10-01", 110.0)), 6))

    def test_not_enough_data(self):
        self.assertIsNone(derive.annualized_at([], 3))
        self.assertIsNone(derive.annualized_at(obs(("2026-10-01", 110.0)), 3))
        self.assertIsNone(derive.annualized_at(obs(("2026-07-01", 0.0), ("2026-10-01", 110.0)), 3))


class JudgeTest(unittest.TestCase):
    def labels(self, fn, cases):
        for args, label, cls in cases:
            args = args if isinstance(args, tuple) else (args,)
            with self.subTest(args=args):
                self.assertEqual(fn(*args), {"label": label, "cls": cls})

    def test_policy(self):
        self.labels(derive.judge_policy, [
            (-60.01, "強いハト（利下げ圧力）", "good"), (-60, "ハト寄り（緩和方向）", "good"),
            (-20.01, "ハト寄り（緩和方向）", "good"), (-20, "中立", ""), (20, "中立", ""),
            (20.01, "タカ寄り（引き締め圧力）", "bad"), (60, "タカ寄り（引き締め圧力）", "bad"),
            (60.01, "強いタカ（引き締め圧力）", "bad"),
        ])

    def test_momentum(self):
        self.labels(derive.judge_momentum, [
            ((-0.76, False), "減速中（ディスインフレ）", "good"), ((-0.75, False), "やや減速", "good"),
            ((-0.25, False), "横ばい", ""), ((0.25, False), "横ばい", ""),
            ((0.26, False), "やや加速", "bad"), ((0.75, False), "やや加速", "bad"),
            ((0.76, False), "加速中", "bad"),
            ((-2.0, True), "デフレ圏（物価下落）", "bad"),  # 物価が下がっているときは「減速」を良い意味にしない
        ])

    def test_labor_and_sentiment_are_green_when_high(self):
        self.labels(derive.judge_labor, [
            (-61, "急悪化（後退シグナル）", "bad"), (-21, "軟化（冷え込み）", "bad"), (0, "中立", ""),
            (21, "改善（雇用堅調）", "good"), (61, "強い改善（過熱気味）", "good"),
        ])
        self.labels(derive.judge_sentiment, [
            (-61, "急落恐怖（パニック）", "bad"), (-21, "リスクオフ（警戒）", "bad"), (0, "中立", ""),
            (21, "リスクオン", "good"), (61, "強いモメンタム", "good"),
        ])

    def test_wage(self):
        self.labels(derive.judge_wage, [
            (-0.76, "減速中（賃金圧力後退）", "good"), (-0.26, "やや減速", "good"), (0, "横ばい", ""),
            (0.26, "やや加速", "bad"), (0.76, "加速中（賃金インフレ圧力）", "bad"),
        ])

    def test_real_yield(self):
        self.labels(derive.judge_real_yield, [
            (2.5, "強い引き締め", "bad"), (2.49, "引き締め的", "bad"), (2.0, "引き締め的", "bad"),
            (1.99, "中立圏", ""), (1.0, "中立圏", ""), (0.99, "緩和的", ""), (0, "緩和的", ""),
            (-0.01, "マイナス（超緩和）", ""),
        ])

    def test_high_yield(self):
        # 引数は (水準, 1ヶ月前との差, 1年の最小, 1年の最大)
        self.labels(derive.judge_high_yield, [
            ((7.0, 0.0, 3.0, 7.0), "危機水準（2008年・2020年級）", "bad"),
            ((5.0, 0.0, 3.0, 5.0), "信用ストレス", "bad"),
            ((4.0, 1.0, 3.0, 4.6), "急拡大（要警戒）", "bad"),
            ((4.0, 0.5, 3.0, 4.6), "拡大中（警戒）", "bad"),
            ((4.0, 0.495, 3.0, 4.6), "拡大中（警戒）", "bad"),   # 画面の表示（0.50）と同じ丸めで判定
            ((4.0, 0.494, 3.0, 4.6), "平常", ""),
            ((3.4, 0.1, 2.5, 3.5), "1年レンジ上限付近", ""),      # 3.5%未満でも、レンジの上のほうなら楽観としない
            ((3.3, 0.1, 2.5, 3.5), "1年レンジ上限付近", ""),      # ちょうど80%
            ((3.2, 0.1, 2.5, 3.5), "平常", ""),
            ((2.7, -0.2, 2.5, 3.5), "低水準", "good"),            # ちょうど20%
            ((2.8, -0.2, 2.5, 3.5), "平常", ""),
            ((3.6, -0.2, 3.5, 4.5), "平常", ""),                  # レンジの下でも 3.5% 以上なら低水準としない
            ((3.0, 0.0, 3.0, 3.0), "平常", ""),                   # 1年間まったく動いていない
        ])

    def test_auction_only_weak_is_colored(self):
        self.labels(derive.judge_auction, [
            ((0.3, False), "需要 強め", ""), ((0.29, False), "需要 平均並み", ""),
            ((-0.29, False), "需要 平均並み", ""), ((-0.3, False), "需要 弱め", "bad"),
            ((-0.3, True), "需要 弱め", ""),   # 結果が古いときは色を付けない
            ((0.9, True), "需要 強め", ""),
        ])


class ForecastTest(unittest.TestCase):
    def test_policy_score_by_hand(self):
        # コアPCE が毎月同じ率で上がる → 3ヶ月年率 = 前年比 = π
        growth = 1.03 ** (1 / 12)
        bundle = {
            "series": {"UNRATE": {"observations": obs(("2026-11-01", 4.5))}},
            "forecast_series": {
                "PCEPILFE": {"observations": levels("2025-01", [100 * growth ** i for i in range(23)])},
                "EFFR": {"observations": obs(("2026-12-03", 4.0))},
                "NROU": {"observations": obs(("2026-10-01", 4.3))},
                "DGS2": {"observations": obs(("2026-12-03", 4.3))},
                "EXPINF1YR": {"observations": obs(("2026-11-01", 2.5))},
            },
        }
        p = derive.compute_forecast(bundle)["policy"]
        self.assertAlmostEqual(p["pi"], 3.0, places=9)
        # i* = 3 + 0.5 + 0.5×(3−2) + (4.3−4.5) = 3.8 → テイラー差 −0.2、市場 +0.3、期待インフレ +0.5
        self.assertAlmostEqual(p["istar"], 3.8, places=9)
        self.assertAlmostEqual(p["taylorGap"], -0.2, places=9)
        self.assertAlmostEqual(p["mkt"], 0.3, places=9)
        self.assertAlmostEqual(p["expGap"], 0.5, places=9)
        self.assertAlmostEqual(p["score"], (0.4 * -0.1 + 0.4 * 0.2 + 0.2 * 0.5) * 100, places=9)
        self.assertEqual((p["label"], p["cls"]), ("中立", ""))
        self.assertEqual(p["effrAdj"], 0.0)

        # 利上げ（+0.25）が決まり、誘導目標には出ているが、FF金利の実績にはまだ出ていない
        # → 実績 4.0 ではなく 4.25 で計算する（テイラー差 −0.45、市場 +0.05）
        bundle["forecast_series"].update(target_range(("2026-12-03", 3.75), ("2026-12-04", 4.0)))
        p = derive.compute_forecast(bundle)["policy"]
        self.assertAlmostEqual(p["effr"], 4.25, places=9)
        self.assertEqual(p["effrAdj"], 0.25)
        self.assertAlmostEqual(p["taylorGap"], -0.45, places=9)
        self.assertAlmostEqual(p["mkt"], 0.05, places=9)

    def test_missing_inputs_give_none_not_error(self):
        got = derive.compute_forecast({})
        self.assertEqual(got, {k: None for k in ("momentum", "policy", "market", "nikkei", "wage", "labor")})

    def test_steady_inflation_is_flat(self):
        data = levels("2024-06", [300 * 1.002 ** i for i in range(30)])
        bundle = {"forecast_series": {"CPILFESL": {"observations": data},
                                      "PCEPILFE": {"observations": data}}}
        m = derive.compute_forecast(bundle)["momentum"]
        self.assertAlmostEqual(m["score"], 0.0, places=9)
        self.assertEqual(m["label"], "横ばい")
        self.assertFalse(m["deflation"])

    def test_sahm_falls_back_when_official_value_is_old(self):
        bundle = synthetic_bundle.build()
        official = derive.compute_forecast(bundle)["labor"]
        self.assertTrue(official["sahmOfficial"])
        # 公式値の最新月が失業率より古い → 簡易計算（3ヶ月平均 − 12ヶ月の最小）
        bundle["forecast_series"]["SAHMREALTIME"]["observations"].pop()
        simple = derive.compute_forecast(bundle)["labor"]
        self.assertFalse(simple["sahmOfficial"])
        un = [o["value"] for o in bundle["series"]["UNRATE"]["observations"]]
        self.assertAlmostEqual(simple["sahm"], sum(un[-3:]) / 3 - min(un[-12:]), places=9)

    def test_nikkei_uses_credit_when_yen_is_missing(self):
        bundle = synthetic_bundle.build()
        del bundle["forecast_series"]["USDJPY"]
        nk = derive.compute_forecast(bundle)["nikkei"]
        self.assertTrue(nk["fxFallback"])
        self.assertIn("credit", nk["c"])
        self.assertNotIn("yen", nk["c"])
        self.assertIsNone(nk["jpyLatest"])


def ff_bundle(effr_date, effr, implied_by_month):
    return {
        "forecast_series": {"EFFR": {"observations": obs((effr_date, effr))}},
        "ff_futures": {"as_of": "2026-12-04", "contracts": [
            {"symbol": "ZQ", "month": m, "price": 100 - v, "implied": v}
            for m, v in implied_by_month.items()]},
    }


def target_range(*pairs):
    """政策金利の誘導目標の系列。pairs は (日付, 下限)。上限は下限 + 0.25。"""
    return {"DFEDTARL": {"observations": obs(*pairs)},
            "DFEDTARU": {"observations": obs(*[(d, v + 0.25) for d, v in pairs])}}


class PolicyRateTest(unittest.TestCase):
    """政策金利の今の水準。FF金利の実績に、実績にまだ出ていない誘導目標の変更を足す。"""

    def rate(self, effr_date, effr, *target):
        fs = {"EFFR": {"observations": obs(("2026-12-01", 9.99), (effr_date, effr))}}
        if target:
            fs.update(target_range(*target))
        return derive.policy_rate(fs)

    def test_change_after_the_last_observation_is_added(self):
        # 12/9 に +0.25 を決定（12/10 から有効）。実績は 12/9 分まで
        r = self.rate("2026-12-09", 3.89, ("2026-12-08", 3.75), ("2026-12-09", 3.75), ("2026-12-10", 4.0))
        self.assertAlmostEqual(r["value"], 4.14, places=9)
        self.assertEqual((r["observed"], r["date"], r["adj"], r["targetDate"]),
                         (3.89, "2026-12-09", 0.25, "2026-12-10"))

    def test_cut_is_subtracted(self):
        r = self.rate("2026-12-09", 3.89, ("2026-12-09", 3.75), ("2026-12-10", 3.5))
        self.assertAlmostEqual(r["value"], 3.64, places=9)
        self.assertEqual(r["adj"], -0.25)

    def test_change_already_in_the_observation_is_not_added_again(self):
        # 実績が新しい水準（12/10 分）まで出ている
        r = self.rate("2026-12-10", 4.14, ("2026-12-09", 3.75), ("2026-12-10", 4.0), ("2026-12-11", 4.0))
        self.assertEqual((r["value"], r["adj"], r["targetDate"]), (4.14, 0.0, None))

    def test_unchanged_target_adds_nothing(self):
        r = self.rate("2026-12-09", 3.89, ("2026-12-09", 3.75), ("2026-12-10", 3.75))
        self.assertEqual((r["value"], r["adj"]), (3.89, 0.0))

    def test_target_not_newer_than_the_observation_adds_nothing(self):
        # 誘導目標のデータが実績より古い（引き継いだ前回分など）
        r = self.rate("2026-12-09", 3.89, ("2026-12-01", 3.5), ("2026-12-08", 3.75))
        self.assertEqual((r["value"], r["adj"]), (3.89, 0.0))

    def test_target_without_a_value_on_or_before_the_observation_adds_nothing(self):
        # 比べる元（実績の最終日以前の誘導目標）が無い
        r = self.rate("2026-12-09", 3.89, ("2026-12-10", 4.0))
        self.assertEqual((r["value"], r["adj"]), (3.89, 0.0))

    def test_missing_series(self):
        self.assertEqual(self.rate("2026-12-09", 3.89)["adj"], 0.0)   # 誘導目標が無い
        only_upper = {"EFFR": {"observations": obs(("2026-12-09", 3.89))},
                      "DFEDTARU": {"observations": obs(("2026-12-09", 4.0), ("2026-12-10", 4.25))}}
        self.assertEqual(derive.policy_rate(only_upper)["adj"], 0.0)   # 上限だけでは中心が出せない
        self.assertIsNone(derive.policy_rate({}))                      # FF金利の実績が無い


class FFPathTest(unittest.TestCase):
    IMPLIED = {"2026-12": 4.08, "2027-01": 4.13, "2027-02": 4.18, "2027-03": 4.20, "2027-04": 4.30}

    def test_chain_of_two_meetings(self):
        f = derive.compute_ff_path(ff_bundle("2026-12-03", 3.90, self.IMPLIED), "2026-12-07")
        first, second = f["meetings"]
        # 12/9 の会合: 翌月（1月）にも会合があるので、12月限から日数按分で解く
        end1 = (31 * 4.08 - 9 * 3.90) / 22
        self.assertEqual(first["date"], "2026-12-09")
        self.assertAlmostEqual(first["rStart"], 3.90, places=9)
        self.assertAlmostEqual(first["rEnd"], end1, places=9)
        self.assertEqual([s["moves"] for s in first["scenarios"]], [1, 2])
        self.assertAlmostEqual(first["scenarios"][1]["prob"], (end1 - 3.90) / 0.25 - 1, places=9)
        # 1/27 の会合: 翌月（2月）に会合が無いので、2月限がそのまま会合後の金利。出発点は前の会合の結果
        self.assertEqual(second["date"], "2027-01-27")
        self.assertAlmostEqual(second["rStart"], end1, places=9)
        self.assertAlmostEqual(second["rEnd"], 4.18, places=9)
        self.assertEqual([s["moves"] for s in second["scenarios"]], [0, 1])
        self.assertAlmostEqual(sum(s["prob"] for s in second["scenarios"]), 1.0, places=9)
        # 12ヶ月の織り込みは最も先の限月と今の金利の差
        self.assertAlmostEqual(f["delta12m"], (4.30 - 3.90) * 100, places=9)
        self.assertEqual(f["dir"], "利上げ")
        self.assertEqual([c["month"] for c in f["contracts"]], sorted(self.IMPLIED))

    def test_meeting_not_yet_reflected_in_effr(self):
        # 会合（12/9）は済んだが、FF金利の実績（12/9 まで）にはまだ出ていない → その分だけ出発点を進める
        f = derive.compute_ff_path(ff_bundle("2026-12-09", 3.90, self.IMPLIED), "2026-12-10")
        self.assertEqual(f["meetings"][0]["date"], "2027-01-27")
        self.assertAlmostEqual(f["meetings"][0]["rStart"], (31 * 4.08 - 9 * 3.90) / 22, places=9)
        self.assertEqual(f["effrAdj"], 0.0)

    def test_decided_change_is_used_instead_of_the_futures_estimate(self):
        # 会合（12/9）で +0.25 が決まり、誘導目標には出ているが、FF金利の実績にはまだ出ていない
        # → 先物から解いた推定（4.1536…）ではなく、決定そのもの（3.90 + 0.25）を出発点にする
        bundle = ff_bundle("2026-12-09", 3.90, self.IMPLIED)
        bundle["forecast_series"].update(target_range(("2026-12-09", 3.75), ("2026-12-10", 4.0)))
        f = derive.compute_ff_path(bundle, "2026-12-10")
        self.assertAlmostEqual(f["effr"], 4.15, places=9)
        self.assertEqual(f["effrAdj"], 0.25)
        self.assertEqual(f["meetings"][0]["date"], "2027-01-27")
        self.assertAlmostEqual(f["meetings"][0]["rStart"], 4.15, places=9)
        self.assertAlmostEqual(f["delta12m"], (4.30 - 4.15) * 100, places=9)   # 12ヶ月の織り込みも今の水準から

    def test_unchanged_target_still_uses_the_futures_estimate(self):
        # 誘導目標が動いていない（据え置きか、データがまだ更新されていないだけかは分からない）
        # → これまでどおり先物から解く
        bundle = ff_bundle("2026-12-09", 3.90, self.IMPLIED)
        bundle["forecast_series"].update(target_range(("2026-12-09", 3.75), ("2026-12-10", 3.75)))
        f = derive.compute_ff_path(bundle, "2026-12-10")
        self.assertEqual((f["effr"], f["effrAdj"]), (3.90, 0.0))
        self.assertAlmostEqual(f["meetings"][0]["rStart"], (31 * 4.08 - 9 * 3.90) / 22, places=9)

    def test_meeting_already_reflected_in_effr(self):
        f = derive.compute_ff_path(ff_bundle("2026-12-10", 4.15, self.IMPLIED), "2026-12-11")
        self.assertAlmostEqual(f["meetings"][0]["rStart"], 4.15, places=9)

    def test_unsolvable_meeting_stops_the_chain(self):
        # 12月限も1月限も無い → 12/9 は解けない。出発点が分からないので次の会合も出さない
        f = derive.compute_ff_path(ff_bundle("2026-12-03", 3.90, {"2027-02": 4.18, "2027-03": 4.2}), "2026-12-07")
        self.assertEqual(f["meetings"], [{"date": "2026-12-09", "scenarios": None},
                                         {"date": "2027-01-27", "scenarios": None}])

    def test_cut_and_hold(self):
        cut = derive.compute_ff_path(ff_bundle("2026-12-03", 4.00, {"2026-12": 3.80, "2027-01": 3.70, "2027-02": 3.60}),
                                     "2026-12-07")
        self.assertEqual(cut["dir"], "利下げ")
        self.assertTrue(all(s["moves"] < 0 for s in cut["meetings"][0]["scenarios"]))
        hold = derive.compute_ff_path(ff_bundle("2026-12-03", 4.00, {"2026-12": 4.0, "2027-01": 4.0, "2027-02": 4.0}),
                                      "2026-12-07")
        self.assertEqual(hold["dir"], "据え置き")
        self.assertEqual(hold["meetings"][0]["scenarios"], [{"moves": 0, "prob": 1.0}])

    def test_no_data(self):
        self.assertIsNone(derive.compute_ff_path({}, TODAY))
        self.assertIsNone(derive.compute_ff_path({"ff_futures": {"contracts": []}}, TODAY))
        self.assertIsNone(derive.compute_ff_path({"ff_futures": {"contracts": [{"month": "2026-12", "implied": 4.0}]}},
                                                 TODAY))

    def test_no_meeting_left_in_calendar(self):
        f = derive.compute_ff_path(ff_bundle("2027-12-08", 4.0, {"2027-12": 4.0, "2028-01": 4.0}), "2027-12-09")
        self.assertEqual(f["meetings"], [])


def auction_rows(n, last_b2c, last_dealer):
    rows = [{"date": f"2026-{m:02d}-10", "high_yield": 4.0 + 0.01 * m, "bid_to_cover": 2.5,
             "dealer_pct": 10.0, "indirect_pct": 70.0, "amount_bn": 39.0, "reopening": True}
            for m in range(12 - n, 12)]
    rows[-1].update(bid_to_cover=last_b2c, dealer_pct=last_dealer)
    return rows


class AuctionTest(unittest.TestCase):
    def test_score_and_label(self):
        term = {"past": auction_rows(8, 2.4, 12.5), "latest_date": "2026-11-10",
                "upcoming": [{"date": "2026-12-06", "amount_bn": 1.0}, {"date": "2026-12-08", "amount_bn": 39.0}]}
        a = derive.compute_auction(term, "2026-12-07")
        self.assertEqual(a["n"], 6)
        self.assertAlmostEqual(a["avgB2c"], 2.5, places=9)
        # 応札倍率 −0.1（±0.2でフル）→ −0.5、ディーラー +2.5pt（5ptでフル）→ −0.5
        self.assertAlmostEqual(a["c"]["b2c"], -0.5, places=9)
        self.assertAlmostEqual(a["c"]["dealer"], -0.5, places=9)
        self.assertAlmostEqual(a["score"], -0.5, places=9)
        self.assertEqual((a["label"], a["cls"]), ("需要 弱め", "bad"))
        self.assertEqual(a["next"]["date"], "2026-12-08")   # 過ぎた予定は選ばない
        self.assertFalse(a["outdated"])
        self.assertEqual(a["last"]["date"], "2026-11-10")
        self.assertEqual(a["prev"]["date"], "2026-10-10")

    def test_strong_demand_has_no_color(self):
        a = derive.compute_auction({"past": auction_rows(8, 2.7, 6.0)}, "2026-12-07")
        self.assertAlmostEqual(a["score"], 0.9, places=9)
        self.assertEqual((a["label"], a["cls"]), ("需要 強め", ""))
        self.assertIsNone(a["next"])

    def test_outdated_after_45_days(self):
        term = {"past": auction_rows(8, 2.4, 12.5)}
        self.assertFalse(derive.compute_auction(term, "2026-12-24")["outdated"])   # 44日
        old = derive.compute_auction(term, "2026-12-25")                           # 45日
        self.assertTrue(old["outdated"])
        self.assertEqual((old["label"], old["cls"]), ("需要 弱め", ""))

    def test_needs_two_auctions(self):
        self.assertIsNone(derive.compute_auction(None, TODAY))
        self.assertIsNone(derive.compute_auction({"past": auction_rows(1, 2.5, 10.0)}, TODAY))
        two = derive.compute_auction({"past": auction_rows(2, 2.5, 10.0)}, TODAY)
        self.assertEqual(two["n"], 1)


class DailyStatsTest(unittest.TestCase):
    def series(self, n=300):
        return synthetic_bundle._daily("2025-10-01", "2026-12-04", lambda i: 3.0 + 0.001 * i)[-n:]

    def test_month_ago_is_last_observation_30_days_before(self):
        data = self.series()
        s = derive.daily_stats({"observations": data})
        self.assertEqual(s["last"]["date"], "2026-12-04")
        self.assertEqual(s["mAgo"]["date"], "2026-11-04")   # 12/4 の30日前 = 11/4（水曜）
        self.assertAlmostEqual(s["chg1m"], s["last"]["value"] - s["mAgo"]["value"], places=9)
        self.assertFalse(s["stale"])

    def test_one_year_range_uses_last_260_points(self):
        data = self.series()
        data[0]["value"] = 99.0   # 260点より前の値はレンジに入れない
        s = derive.daily_stats({"observations": data, "stale": True})
        self.assertEqual(s["hi"], data[-1]["value"])
        self.assertEqual(s["lo"], data[-260]["value"])
        self.assertTrue(s["stale"])

    def test_too_short(self):
        self.assertIsNone(derive.daily_stats({"observations": self.series(29)}))
        self.assertIsNone(derive.daily_stats(None))

    def test_real_yield_split_needs_same_day_nominal(self):
        bundle = synthetic_bundle.build()
        real = derive.compute_daily(bundle)["DFII10"]
        nominal = bundle["forecast_series"]["DGS10"]["observations"][-1]["value"]
        self.assertEqual(real["nominal"], nominal)
        bundle["forecast_series"]["DGS10"]["observations"].pop()   # 同じ日の名目が無い
        self.assertIsNone(derive.compute_daily(bundle)["DFII10"]["nominal"])


class RatesTest(unittest.TestCase):
    """イールドカーブ・10年債の変化の内訳・タームプレミアム。"""

    def setUp(self):
        self.bundle = synthetic_bundle.build()
        self.fs = self.bundle["forecast_series"]

    def label(self, d2, d10):
        return derive.judge_curve(d2, d10)["label"]

    def test_curve_names(self):
        # 傾き（10年 − 2年）が広がる = スティープ化、縮む = フラット化。動きの大きい年限が主導
        self.assertEqual(self.label(+0.10, +0.30), "ベア・スティープ（長期金利が主導して上昇）")
        self.assertEqual(self.label(-0.30, -0.10), "ブル・スティープ（短期金利が主導して低下）")
        self.assertEqual(self.label(+0.30, +0.10), "ベア・フラット（短期金利が主導して上昇）")
        self.assertEqual(self.label(-0.10, -0.30), "ブル・フラット（長期金利が主導して低下）")
        # 2年と10年が逆向きに動いたとき
        self.assertEqual(self.label(-0.10, +0.20), "ベア・スティープ（長期金利が主導して上昇）")
        self.assertEqual(self.label(-0.20, +0.10), "ブル・スティープ（短期金利が主導して低下）")
        self.assertEqual(self.label(+0.20, -0.10), "ベア・フラット（短期金利が主導して上昇）")
        self.assertEqual(self.label(+0.10, -0.20), "ブル・フラット（長期金利が主導して低下）")

    def test_curve_parallel_moves(self):
        self.assertEqual(self.label(+0.20, +0.22), "平行に上昇")
        self.assertEqual(self.label(-0.20, -0.18), "平行に低下")
        self.assertEqual(self.label(+0.01, -0.02), "ほぼ変わらず")
        self.assertEqual(self.label(+0.02, +0.06), "ほぼ変わらず")   # 片方しか動いていない

    def test_curve_boundaries(self):
        # 傾きの変化がちょうど 0.05pt から「スティープ化／フラット化」
        self.assertEqual(self.label(+0.10, +0.15), "ベア・スティープ（長期金利が主導して上昇）")
        self.assertEqual(self.label(+0.10, +0.14), "平行に上昇")
        self.assertEqual(self.label(+0.15, +0.10), "ベア・フラット（短期金利が主導して上昇）")
        # 引き算の端数があっても、画面に出る数字（小数2桁）で判定する
        self.assertEqual(self.label(4.86 - 4.76, 5.08 - 4.93), "ベア・スティープ（長期金利が主導して上昇）")
        self.assertEqual(self.label(0.05, 0.0500000001), "平行に上昇")

    def test_curve(self):
        c = derive.compute_curve(self.bundle)
        self.assertEqual((c["asOf"], c["mAgoDate"]), ("2026-12-04", "2026-11-04"))
        self.assertEqual([t["id"] for t in c["tenors"]], ["DGS2", "DGS5", "DGS10", "DGS30"])
        self.assertEqual([t["name"] for t in c["tenors"]], ["2年", "5年", "10年", "30年"])
        for t in c["tenors"]:
            obs = {o["date"]: o["value"] for o in self.fs[t["id"]]["observations"]}
            self.assertEqual(t["value"], obs["2026-12-04"])
            self.assertAlmostEqual(t["chg1m"], obs["2026-12-04"] - obs["2026-11-04"], places=9)
        # 2年10年差は T10Y2Y の値と1年レンジ
        spread = self.fs["T10Y2Y"]["observations"]
        self.assertEqual(c["spread"]["last"], spread[-1])
        self.assertEqual(c["spread"]["mAgo"]["date"], "2026-11-04")
        self.assertAlmostEqual(c["spread"]["chg1m"],
                               spread[-1]["value"] - c["spread"]["mAgo"]["value"], places=9)
        self.assertEqual((c["spread"]["lo"], c["spread"]["hi"]),
                         (min(o["value"] for o in spread), max(o["value"] for o in spread)))
        # 2年 −0.07、10年 −0.24: 長期金利が大きく下がって傾きが縮んだ
        self.assertEqual(c["label"], "ブル・フラット（長期金利が主導して低下）")
        self.assertEqual((c["cls"], c["inverted"], c["stale"]), ("", False, False))

    def test_curve_without_the_spread_series(self):
        del self.fs["T10Y2Y"]
        c = derive.compute_curve(self.bundle)
        d2, d10 = c["tenors"][0], c["tenors"][2]
        self.assertEqual(c["spread"]["last"],
                         {"date": "2026-12-04", "value": round(d10["value"] - d2["value"], 4)})
        self.assertAlmostEqual(c["spread"]["chg1m"], d10["chg1m"] - d2["chg1m"], places=9)
        self.assertEqual(c["spread"]["mAgo"]["date"], "2026-11-04")
        self.assertEqual((c["spread"]["lo"], c["spread"]["hi"]), (None, None))

    def test_curve_uses_a_date_all_tenors_have(self):
        # 30年債だけ1日古い → 全年限がそろっている日の値どうしを比べる
        self.fs["DGS30"]["observations"].pop()
        c = derive.compute_curve(self.bundle)
        self.assertEqual(c["asOf"], "2026-12-03")
        obs = {o["date"]: o["value"] for o in self.fs["DGS10"]["observations"]}
        self.assertEqual(c["tenors"][2]["value"], obs["2026-12-03"])
        self.assertEqual(c["spread"]["last"]["date"], "2026-12-04")   # 2年10年差は新しい日付のまま

    def test_curve_missing_tenor_is_left_out(self):
        del self.fs["DGS5"]
        c = derive.compute_curve(self.bundle)
        self.assertEqual([t["id"] for t in c["tenors"]], ["DGS2", "DGS10", "DGS30"])
        self.assertTrue(c["label"])

    def test_curve_inverted_and_stale(self):
        for o in self.fs["T10Y2Y"]["observations"]:
            o["value"] = round(o["value"] - 0.5, 2)
        self.fs["DGS5"]["stale"] = True
        c = derive.compute_curve(self.bundle)
        self.assertTrue(c["inverted"])
        self.assertTrue(c["stale"])

    def test_curve_needs_two_and_ten_year_and_a_month_of_history(self):
        b = synthetic_bundle.build()
        del b["forecast_series"]["DGS2"]
        self.assertIsNone(derive.compute_curve(b))
        b = synthetic_bundle.build()
        for sid in ("DGS2", "DGS5", "DGS10", "DGS30"):
            b["forecast_series"][sid]["observations"] = b["forecast_series"][sid]["observations"][-10:]
        self.assertIsNone(derive.compute_curve(b))
        self.assertIsNone(derive.compute_curve({}))

    def test_decomp_names(self):
        def label(d_nominal, d_real):
            return derive.judge_decomp(d_nominal, d_real)["label"]

        self.assertEqual(label(+0.20, +0.18), "実質金利が主導して上昇")
        self.assertEqual(label(+0.20, +0.02), "期待インフレが主導して上昇")
        self.assertEqual(label(+0.20, +0.10), "実質金利と期待インフレがともに上昇")
        self.assertEqual(label(-0.20, -0.15), "実質金利が主導して低下")
        self.assertEqual(label(-0.20, -0.10), "実質金利と期待インフレがともに低下")
        # 実質金利と期待インフレが逆向きのとき
        self.assertEqual(label(+0.20, +0.30), "実質金利が主導して上昇")
        self.assertEqual(label(+0.20, -0.10), "期待インフレが主導して上昇")
        # 境目: 変化 0.10pt から、割合 65% から
        self.assertEqual(label(+0.09, +0.09), "ほぼ変わらず")
        self.assertEqual(label(+0.10, +0.10), "実質金利が主導して上昇")
        self.assertEqual(label(-0.0951, -0.09), "実質金利が主導して低下")   # 表示は −0.10
        self.assertEqual(label(+0.20, +0.13), "実質金利が主導して上昇")
        self.assertEqual(label(+0.20, +0.07), "期待インフレが主導して上昇")

    def test_decomp(self):
        d = derive.compute_decomp(self.bundle)
        nominal = {o["date"]: o["value"] for o in self.fs["DGS10"]["observations"]}
        real = {o["date"]: o["value"] for o in self.fs["DFII10"]["observations"]}
        self.assertEqual(d["now"]["date"], "2026-12-04")
        self.assertEqual((d["now"]["nominal"], d["now"]["real"]),
                         (nominal["2026-12-04"], real["2026-12-04"]))
        self.assertAlmostEqual(d["now"]["bei"], nominal["2026-12-04"] - real["2026-12-04"], places=9)
        self.assertEqual((d["m1"]["from"]["date"], d["m3"]["from"]["date"]), ("2026-11-04", "2026-09-04"))
        for key in ("m1", "m3"):
            p = d[key]
            # 名目の変化 = 実質の変化 + 期待インフレの変化
            self.assertAlmostEqual(p["nominal"], p["real"] + p["bei"], places=9)
            self.assertAlmostEqual(p["nominal"], nominal["2026-12-04"] - nominal[p["from"]["date"]], places=9)
            self.assertAlmostEqual(p["real"], real["2026-12-04"] - real[p["from"]["date"]], places=9)
        self.assertEqual((d["label"], d["cls"], d["stale"]), ("期待インフレが主導して低下", "", False))

    def test_decomp_compares_days_that_have_both_yields(self):
        # 実質金利だけ新しい日がある → 名目もそろっている最後の日を使う
        self.fs["DGS10"]["observations"].pop()
        d = derive.compute_decomp(self.bundle)
        self.assertEqual(d["now"]["date"], "2026-12-03")

    def test_decomp_short_history(self):
        # 3ヶ月前が無ければ3ヶ月の行だけ欠ける。1ヶ月前も無ければ全体が欠ける
        self.fs["DGS10"]["observations"] = self.fs["DGS10"]["observations"][-40:]
        d = derive.compute_decomp(self.bundle)
        self.assertIsNone(d["m3"])
        self.assertIsNotNone(d["m1"])
        self.fs["DGS10"]["observations"] = self.fs["DGS10"]["observations"][-10:]
        self.assertIsNone(derive.compute_decomp(self.bundle))
        self.assertIsNone(derive.compute_decomp({}))

    def test_range_position(self):
        def label(value):
            return derive.judge_range_position(value, 0.0, 1.0)["label"]

        self.assertEqual(derive.judge_range_position(0.8, 0.0, 1.0), {"label": "1年レンジ上限付近", "cls": ""})
        self.assertEqual(label(0.79), "1年レンジの中ほど")
        self.assertEqual(label(0.2), "1年レンジ下限付近")
        self.assertEqual(label(0.21), "1年レンジの中ほど")
        self.assertEqual(derive.judge_range_position(0.5, 0.5, 0.5)["label"], "1年レンジの中ほど")
        # 割り算の端数で境目の外に出ない
        self.assertEqual(derive.judge_range_position(0.42 + 0.8 * 0.3, 0.42, 0.72)["label"],
                         "1年レンジ上限付近")

    def test_term_premium(self):
        t = derive.compute_term_premium(self.bundle)
        obs = self.fs["THREEFYTP10"]["observations"]
        by_date = {o["date"]: o["value"] for o in obs}
        self.assertEqual(t["last"], obs[-1])
        self.assertEqual(t["last"]["date"], "2026-11-27")
        self.assertEqual(t["mAgo"]["date"], "2026-10-28")
        self.assertAlmostEqual(t["chg1m"], obs[-1]["value"] - by_date["2026-10-28"], places=9)
        self.assertAlmostEqual(t["chg3m"], obs[-1]["value"] - by_date["2026-08-28"], places=9)
        self.assertEqual((t["label"], t["cls"]), ("1年レンジの中ほど", ""))
        self.assertEqual((t["lo"], t["hi"]), (min(by_date.values()), max(by_date.values())))

    def test_term_premium_short_history(self):
        self.fs["THREEFYTP10"]["observations"] = self.fs["THREEFYTP10"]["observations"][-40:]
        self.assertIsNone(derive.compute_term_premium(self.bundle)["chg3m"])
        self.fs["THREEFYTP10"]["observations"] = self.fs["THREEFYTP10"]["observations"][-10:]
        self.assertIsNone(derive.compute_term_premium(self.bundle))

    def test_forward_inflation(self):
        f = derive.compute_fwd_inflation(self.bundle)
        obs = self.fs["T5YIFR"]["observations"]
        self.assertEqual(f["last"], obs[-1])
        self.assertEqual(f["mAgo"]["date"], "2026-11-04")
        self.assertAlmostEqual(f["chg1m"], obs[-1]["value"] - f["mAgo"]["value"], places=9)
        del self.fs["T5YIFR"]
        self.assertIsNone(derive.compute_fwd_inflation(self.bundle))

    def test_one_broken_part_does_not_stop_the_others(self):
        self.fs["THREEFYTP10"]["observations"][-1]["value"] = None
        with mock.patch("builtins.print") as printed:
            rates = derive.derive(self.bundle, TODAY)["rates"]
        self.assertIsNone(rates["termPremium"])
        self.assertIsNotNone(rates["curve"])
        self.assertIsNotNone(rates["decomp"])
        self.assertIn("rates.termPremium", printed.call_args[0][0])

    def test_output_is_json(self):
        rates = derive.derive(self.bundle, TODAY)["rates"]
        self.assertEqual(sorted(rates), ["curve", "decomp", "fwdInflation", "termPremium"])
        json.dumps(rates, allow_nan=False)


def _months(start_ym, values, skip=()):
    """start_ym からの月次の観測値。skip の月は欠損にする（値は消費する）。"""
    out = []
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    for v in values:
        ym = f"{y:04d}-{m:02d}"
        if ym not in skip:
            out.append({"date": ym + "-01", "value": v})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


class CardExtrasTest(unittest.TestCase):
    """実績カードの下に足す行（総合の前年比、25〜54歳の就業率）。"""

    def bundle(self, core_yoy=2.6, levels=None, core_id="CPILFESL", head_id="CPIAUCSL"):
        # 総合の指数水準: 2025-10 から13ヶ月。前年比は 103/100 − 1 = 3.0%
        if levels is None:
            levels = _months("2025-10", [100.0] * 12 + [103.0])
        return {"series": {core_id: {"observations": [{"date": "2026-09-01", "value": 2.5},
                                                      {"date": "2026-10-01", "value": core_yoy}]}},
                "forecast_series": {head_id: {"observations": levels}}}

    def test_headline_next_to_core(self):
        got = derive.compute_cards(self.bundle())["CPILFESL"]
        self.assertEqual(got, {"id": "CPIAUCSL", "name": "総合CPI", "value": 3.0, "approx": False,
                               "note": "コアより 0.4pt 高い"})
        got = derive.compute_cards(self.bundle(core_id="PCEPILFE", head_id="PCEPI"))
        self.assertEqual((got["PCEPILFE"]["name"], got["PCEPILFE"]["id"]), ("総合PCE", "PCEPI"))
        self.assertIsNone(got["CPILFESL"])

    def test_gap_uses_the_numbers_shown_on_screen(self):
        # コア 2.96 → 画面は 3.0%。総合も 3.0% なので「同じ」
        self.assertEqual(derive.compute_cards(self.bundle(core_yoy=2.96))["CPILFESL"]["note"], "コアと同じ")
        # コア 3.26 → 画面は 3.3%。総合 3.0% は 0.3pt 低い
        self.assertEqual(derive.compute_cards(self.bundle(core_yoy=3.26))["CPILFESL"]["note"],
                         "コアより 0.3pt 低い")

    def test_headline_is_approximate_when_the_base_month_is_missing(self):
        # 前年同月（2025-10）が欠損 → その前の月を基準に、実際の月数（13ヶ月）で年率換算した概算
        levels = _months("2025-09", [100.0] * 13 + [103.0], skip=("2025-10",))
        got = derive.compute_cards(self.bundle(levels=levels))["CPILFESL"]
        self.assertTrue(got["approx"])
        self.assertAlmostEqual(got["value"], round((1.03 ** (12 / 13) - 1) * 100, 1), places=9)

    def test_headline_needs_the_same_month_as_the_card(self):
        # 総合がまだ前の月までしか無い → 違う月の値を並べない
        levels = _months("2025-09", [100.0] * 12 + [103.0])
        self.assertIsNone(derive.compute_cards(self.bundle(levels=levels))["CPILFESL"])
        # 総合のほうが新しい月を持っていても、カードと同じ月の値を使う
        levels = _months("2025-10", [100.0] * 12 + [103.0, 110.0])
        self.assertEqual(derive.compute_cards(self.bundle(levels=levels))["CPILFESL"]["value"], 3.0)
        # 1年前が無ければ出さない
        levels = _months("2026-05", [100.0] * 5 + [103.0])
        self.assertIsNone(derive.compute_cards(self.bundle(levels=levels))["CPILFESL"])

    def test_prime_age_employment_next_to_participation(self):
        b = {"series": {"CIVPART": {"observations": _months("2026-10", [61.9, 61.8])}},
             "forecast_series": {"LNS12300060": {"observations": _months("2026-09", [80.44, 80.65, 80.7])}}}
        self.assertEqual(derive.compute_cards(b)["CIVPART"],
                         {"id": "LNS12300060", "name": "25〜54歳の就業率", "value": 80.7, "approx": False,
                          "note": "前回 80.7%"})
        # 月がそろっていなければ出さない
        b["forecast_series"]["LNS12300060"]["observations"].pop()
        self.assertIsNone(derive.compute_cards(b)["CIVPART"])

    def test_nothing_to_add(self):
        self.assertEqual(derive.compute_cards({}), {"PCEPILFE": None, "CPILFESL": None, "CIVPART": None})
        self.assertEqual(derive.derive({}, TODAY)["cards"],
                         {"PCEPILFE": None, "CPILFESL": None, "CIVPART": None})

    def test_broken_input_does_not_stop_the_rest(self):
        b = synthetic_bundle.build()
        b["series"]["CIVPART"] = {"observations": [{"date": "2026-11-01"}]}   # value が無い
        b["forecast_series"]["LNS12300060"] = {"observations": [{"date": "2026-10-01", "value": None},
                                                                {"date": "2026-11-01", "value": None}]}
        with mock.patch("builtins.print") as printed:
            got = derive.derive(b, TODAY)
        self.assertEqual(got["cards"], {})
        self.assertIsNotNone(got["forecast"]["policy"])
        self.assertIn("cards", printed.call_args[0][0])


class MarketTest(unittest.TestCase):
    """「市場（為替）」のカード。値・1ヶ月の変化率・1年レンジの中での位置。"""

    def bundle(self, fn, stale=False):
        obs = synthetic_bundle._daily("2025-10-01", "2026-12-04", fn)
        entry = {"series_id": "USDJPY", "units": "lin", "observations": obs}
        if stale:
            entry["stale"] = True
        return {"forecast_series": {"USDJPY": entry}}

    def test_change_is_a_percentage_of_the_value_a_month_ago(self):
        got = derive.compute_market(self.bundle(lambda i: 150 + 0.04 * i))["USDJPY"]
        self.assertEqual(got["last"]["date"], "2026-12-04")
        self.assertEqual(got["mAgo"]["date"], "2026-11-04")
        want = (got["last"]["value"] / got["mAgo"]["value"] - 1) * 100
        self.assertAlmostEqual(got["chg1mPct"], want, places=9)
        self.assertGreater(got["chg1mPct"], 0)   # 上がり続けているので円安の向き

    def test_label_is_the_position_in_the_one_year_range_without_colour(self):
        cases = [(lambda i: 150 + 0.04 * i, "1年レンジ上限付近"),
                 (lambda i: 165 - 0.04 * i, "1年レンジ下限付近"),
                 (lambda i: 150 + 5 * math.sin(i / 20), None)]
        for fn, want in cases:
            got = derive.compute_market(self.bundle(fn))["USDJPY"]
            self.assertEqual(got["cls"], "")    # 為替に良い悪いの向きは無い
            if want:
                self.assertEqual(got["label"], want)
            else:
                pos = (got["last"]["value"] - got["lo"]) / (got["hi"] - got["lo"])
                expected = ("1年レンジ上限付近" if pos >= 0.8 else
                            "1年レンジ下限付近" if pos <= 0.2 else "1年レンジの中ほど")
                self.assertEqual(got["label"], expected)

    def test_series_that_is_missing_or_too_short_is_null(self):
        got = derive.compute_market({"forecast_series": {}})
        self.assertEqual(got, {"USDJPY": None, "DTWEXBGS": None})
        short = self.bundle(lambda i: 150.0)
        short["forecast_series"]["USDJPY"]["observations"] = \
            short["forecast_series"]["USDJPY"]["observations"][-29:]
        self.assertIsNone(derive.compute_market(short)["USDJPY"])

    def test_range_is_left_out_when_history_is_shorter_than_a_year(self):
        # 取得できず、約2ヶ月分しかない前回分を引き継いだとき。「1年レンジ」と言わない
        bundle = self.bundle(lambda i: 150 + 0.04 * i)
        obs = bundle["forecast_series"]["USDJPY"]["observations"]
        bundle["forecast_series"]["USDJPY"]["observations"] = obs[-(derive.MARKET_RANGE_MIN_POINTS - 1):]
        got = derive.compute_market(bundle)["USDJPY"]
        self.assertEqual((got["lo"], got["hi"], got["label"], got["cls"]), (None, None, None, ""))
        self.assertGreater(got["chg1mPct"], 0)   # 値と変化率は出す
        bundle["forecast_series"]["USDJPY"]["observations"] = obs[-derive.MARKET_RANGE_MIN_POINTS:]
        self.assertEqual(derive.compute_market(bundle)["USDJPY"]["label"], "1年レンジ上限付近")

    def test_carried_over_data_is_marked(self):
        self.assertTrue(derive.compute_market(self.bundle(lambda i: 150.0, stale=True))["USDJPY"]["stale"])
        self.assertFalse(derive.compute_market(self.bundle(lambda i: 150.0))["USDJPY"]["stale"])

    def test_synthetic_bundle_has_the_yen_card(self):
        got = derive.derive(synthetic_bundle.build(), TODAY)["market"]
        self.assertIsNotNone(got["USDJPY"])
        self.assertIsNone(got["DTWEXBGS"])   # 合成データにはドル指数を入れていない


class DeriveTest(unittest.TestCase):
    def test_empty_bundle(self):
        got = derive.derive({}, TODAY)
        self.assertEqual(got["today"], TODAY)
        self.assertEqual(got["params"], {"auctionAvgN": 6, "auctionStaleDays": 45})
        self.assertTrue(all(v is None for v in got["forecast"].values()))
        self.assertIsNone(got["ff_path"])
        self.assertEqual(got["daily"], {"DFII10": None, "BAMLH0A0HYM2": None})
        self.assertEqual(got["rates"], {"curve": None, "decomp": None, "termPremium": None,
                                        "fwdInflation": None})
        self.assertEqual(got["auctions"], {"10-Year": None, "30-Year": None})
        self.assertEqual(got["market"], {"USDJPY": None, "DTWEXBGS": None})

    def test_sections_can_be_null(self):
        # 取得できなかった取得元は null で入る
        bundle = synthetic_bundle.build()
        bundle.update(nowcast=None, ff_futures=None, auctions=None)
        got = derive.derive(bundle, TODAY)
        self.assertIsNone(got["ff_path"])
        self.assertEqual(got["auctions"], {"10-Year": None, "30-Year": None})
        self.assertIsNotNone(got["forecast"]["policy"])

    def test_broken_section_does_not_stop_the_others(self):
        # 想定外の形のデータが1か所あっても、ほかの計算は続ける（data.json の更新を止めない）
        bundle = synthetic_bundle.build()
        bundle["auctions"]["terms"]["10-Year"]["past"][-1]["bid_to_cover"] = None
        with mock.patch("builtins.print") as printed:
            got = derive.derive(bundle, TODAY)
        self.assertEqual(got["auctions"], {"10-Year": None, "30-Year": None})
        self.assertIsNotNone(got["forecast"]["policy"])
        self.assertIsNotNone(got["ff_path"])
        self.assertIn("auctions", printed.call_args[0][0])

    def test_today_defaults_to_utc_date(self):
        got = derive.derive({})
        self.assertRegex(got["today"], r"^\d{4}-\d{2}-\d{2}$")


if __name__ == "__main__":
    unittest.main()
