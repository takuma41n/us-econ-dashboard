"""history.py（毎日の記録を貯める）のテスト。

外部には接続しない。合成データ（tests/synthetic_bundle.py）と一時フォルダを使う。

実行:  python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import fetch_data  # noqa: E402
import history  # noqa: E402
import synthetic_bundle  # noqa: E402


def bundle_on(today, policy_score=None):
    """「今日」を指定した合成データ（計算結果つき）。policy_score で政策バイアスの値を差し替えられる。"""
    with mock.patch("builtins.print"):
        b = fetch_data.add_derived(synthetic_bundle.build(), today)
    b["generated_at"] = today + "T10:00:00+00:00"
    if policy_score is not None:
        b["derived"]["forecast"]["policy"]["score"] = policy_score
    return b


class HistoryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "_history")
        printer = mock.patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)

    def rows(self, year):
        return history.read_jsonl(history.year_path(self.dir, year))


class MakeRowTest(HistoryTestCase):
    def test_row_contents(self):
        b = bundle_on("2026-12-07")
        row = history.make_row(b)
        self.assertEqual(row["date"], "2026-12-07")
        self.assertEqual(row["generated_at"], b["generated_at"])
        self.assertEqual(sorted(row["scores"]), sorted(history.SCORE_KEYS))
        for key in history.SCORE_KEYS:
            self.assertAlmostEqual(row["scores"][key], b["derived"]["forecast"][key]["score"], places=4)
            self.assertEqual(row["labels"][key], b["derived"]["forecast"][key]["label"])
        # FF先物: 限月ごとの含意金利と、会合ごとの結果
        self.assertEqual(len(row["ff"]["implied"]), 13)
        self.assertEqual(row["ff"]["implied"]["2026-12"], 4.08)
        self.assertEqual([m["date"] for m in row["ff"]["meetings"]], ["2026-12-09", "2027-01-27"])
        # 系列の最新値（カードの単位と、水準）
        self.assertEqual(row["series"]["UNRATE"], b["series"]["UNRATE"]["observations"][-1])
        self.assertEqual(row["levels"]["SP500"], b["forecast_series"]["SP500"]["observations"][-1])
        self.assertEqual(row["daily"]["DFII10"]["label"], b["derived"]["daily"]["DFII10"]["label"])
        # 金利のカード: 値は levels に、判定は rates に入る
        self.assertEqual(row["levels"]["T10Y2Y"], b["forecast_series"]["T10Y2Y"]["observations"][-1])
        self.assertEqual(row["levels"]["THREEFYTP10"]["date"], "2026-11-27")
        self.assertEqual(row["rates"], {"curve": "ブル・フラット（長期金利が主導して低下）",
                                        "decomp": "期待インフレが主導して低下",
                                        "termPremium": "1年レンジの中ほど"})
        self.assertEqual(row["auctions"]["10-Year"]["label"], "需要 弱め")
        json.dumps(row, allow_nan=False)

    def test_missing_parts_become_null(self):
        b = bundle_on("2026-12-07")
        b.update(nowcast=None, ff_futures=None, auctions=None)
        with mock.patch("builtins.print"):
            b = fetch_data.add_derived(b, "2026-12-07")
        b["derived"]["forecast"]["nikkei"] = None
        row = history.make_row(b)
        self.assertIsNone(row["ff"])
        self.assertIsNone(row["nowcast"])
        self.assertEqual(row["auctions"], {"10-Year": None, "30-Year": None})
        self.assertIsNone(row["scores"]["nikkei"])
        self.assertIsNone(row["labels"]["nikkei"])
        self.assertIsNotNone(row["scores"]["policy"])

    def test_nowcast_takes_the_first_month_without_actuals(self):
        nc = {"as_of": "2026-12-04", "months": [
            {"month": "2026-10", "cpi_core": {"yoy": 2.6, "mom": 0.2, "actual_yoy": 2.58},
             "pce_core": {"yoy": 3.2, "mom": 0.2, "actual_yoy": 3.26}},
            {"month": "2026-11", "cpi_core": {"yoy": 2.87, "mom": 0.21},
             "pce_core": {"yoy": 3.38, "mom": 0.27}},
            {"month": "2026-12", "cpi_core": {"yoy": 2.9, "mom": 0.25}, "pce_core": {"yoy": 3.4, "mom": 0.3}},
        ]}
        got = history._nowcast(nc)
        self.assertEqual(got, {"as_of": "2026-12-04",
                               "cpi_core": {"month": "2026-11", "yoy": 2.87, "mom": 0.21},
                               "pce_core": {"month": "2026-11", "yoy": 3.38, "mom": 0.27}})


class RecordTest(HistoryTestCase):
    def test_one_row_per_day(self):
        self.assertTrue(history.record(self.dir, history.make_row(bundle_on("2026-12-07", 10.0))))
        self.assertTrue(history.record(self.dir, history.make_row(bundle_on("2026-12-08", 20.0))))
        # 同じ日にもう一度実行して値が変わったら、その日の行を置き換える（増やさない）
        self.assertTrue(history.record(self.dir, history.make_row(bundle_on("2026-12-08", 25.0))))
        rows = self.rows(2026)
        self.assertEqual([r["date"] for r in rows], ["2026-12-07", "2026-12-08"])
        self.assertEqual([r["scores"]["policy"] for r in rows], [10.0, 25.0])

    def test_same_values_are_not_rewritten(self):
        first = history.make_row(bundle_on("2026-12-07"))
        self.assertTrue(history.record(self.dir, first))
        again = copy.deepcopy(first)
        again["generated_at"] = "2026-12-07T15:45:00+00:00"   # 生成時刻だけが違う
        self.assertFalse(history.record(self.dir, again))
        self.assertEqual(self.rows(2026)[0]["generated_at"], first["generated_at"])

    def test_files_are_split_by_year_and_kept_sorted(self):
        for day in ("2027-01-02", "2026-12-31", "2027-01-01"):
            history.record(self.dir, history.make_row(bundle_on(day)))
        self.assertEqual([r["date"] for r in self.rows(2026)], ["2026-12-31"])
        self.assertEqual([r["date"] for r in self.rows(2027)], ["2027-01-01", "2027-01-02"])

    def test_broken_line_does_not_lose_the_rest(self):
        history.record(self.dir, history.make_row(bundle_on("2026-12-07")))
        with open(history.year_path(self.dir, 2026), "a", encoding="utf-8") as f:
            f.write("{ こわれた行\n")
        history.record(self.dir, history.make_row(bundle_on("2026-12-08")))
        self.assertEqual([r["date"] for r in self.rows(2026)], ["2026-12-07", "2026-12-08"])


def with_payems(today, values):
    """雇用者数（前月差）の直近の値を差し替えた合成データ。values は {日付: 値}。"""
    b = bundle_on(today)
    b["series"]["PAYEMS"]["observations"] = [{"date": d, "value": v} for d, v in sorted(values.items())]
    return b


class VintageTest(HistoryTestCase):
    def test_records_only_when_values_change(self):
        nov = {"2026-08-01": 186, "2026-09-01": 3, "2026-10-01": 144}
        self.assertTrue(history.record_vintage(self.dir, with_payems("2026-11-06", nov)))
        self.assertFalse(history.record_vintage(self.dir, with_payems("2026-11-07", nov)))
        # 12月の発表: 11月分が加わり、9月・10月が改定された
        dec = {"2026-09-01": -12, "2026-10-01": 120, "2026-11-01": -6}
        self.assertTrue(history.record_vintage(self.dir, with_payems("2026-12-04", dec)))
        vintages = history.read_jsonl(history.vintage_path(self.dir))
        self.assertEqual([v["recorded"] for v in vintages], ["2026-11-06", "2026-12-04"])
        self.assertEqual(vintages[-1]["obs"], dec)
        self.assertEqual(history.revisions(vintages), [
            {"date": "2026-10-01", "old": 144, "new": 120, "recorded": "2026-12-04"},
            {"date": "2026-09-01", "old": 3, "new": -12, "recorded": "2026-12-04"},
        ])

    def test_only_last_three_months_are_tracked(self):
        values = {f"2026-{m:02d}-01": m * 10 for m in range(1, 12)}
        history.record_vintage(self.dir, with_payems("2026-12-04", values))
        vintages = history.read_jsonl(history.vintage_path(self.dir))
        self.assertEqual(sorted(vintages[0]["obs"]), ["2026-09-01", "2026-10-01", "2026-11-01"])

    def test_no_revision_without_a_previous_record_or_change(self):
        self.assertEqual(history.revisions([]), [])
        one = [{"recorded": "2026-11-06", "obs": {"2026-10-01": 144}}]
        self.assertEqual(history.revisions(one), [])
        # 新しい月が加わっただけ（前の月の値は同じ）なら、改定は無い
        two = one + [{"recorded": "2026-12-04", "obs": {"2026-10-01": 144, "2026-11-01": -6}}]
        self.assertEqual(history.revisions(two), [])

    def test_no_data(self):
        b = bundle_on("2026-12-07")
        del b["series"]["PAYEMS"]
        self.assertFalse(history.record_vintage(self.dir, b))
        self.assertFalse(os.path.exists(history.vintage_path(self.dir)))


class ExportTest(HistoryTestCase):
    def fill(self, days_and_scores):
        for day, score in days_and_scores:
            history.record(self.dir, history.make_row(bundle_on(day, score)))

    def test_month_ago_is_the_latest_record_at_least_30_days_back(self):
        self.fill([("2026-11-01", 10.0), ("2026-11-06", 20.0), ("2026-11-08", 30.0), ("2026-12-07", 40.0)])
        out = history.export(self.dir, "2026-12-07")
        policy = out["scores"]["policy"]
        self.assertEqual([p["value"] for p in policy["points"]], [10.0, 20.0, 30.0, 40.0])
        # 12/7 の30日前は 11/7。記録が無い日なので、それより前で最も新しい 11/6 を使う
        self.assertEqual(policy["monthAgo"], {"date": "2026-11-06", "value": 20.0})
        self.assertEqual((out["as_of"], out["days"], out["first_date"]), ("2026-12-07", 4, "2026-11-01"))
        self.assertEqual(len(out["ff_delta12m"]["points"]), 4)

    def test_no_month_ago_while_history_is_short(self):
        self.fill([("2026-12-01", 10.0), ("2026-12-07", 40.0)])
        out = history.export(self.dir, "2026-12-07")
        self.assertIsNone(out["scores"]["policy"]["monthAgo"])
        self.assertEqual(len(out["scores"]["policy"]["points"]), 2)

    def test_window_spans_years_and_drops_old_rows(self):
        self.fill([("2025-12-01", 1.0), ("2026-01-05", 2.0), ("2026-12-31", 3.0), ("2027-01-10", 4.0)])
        out = history.export(self.dir, "2027-01-10")
        # 400日より前（2025-12-01）は渡さない
        self.assertEqual([p["date"] for p in out["scores"]["policy"]["points"]],
                         ["2026-01-05", "2026-12-31", "2027-01-10"])

    def test_missing_scores_are_skipped(self):
        b = bundle_on("2026-12-06")
        b["derived"]["forecast"]["nikkei"] = None
        history.record(self.dir, history.make_row(b))
        self.fill([("2026-12-07", 40.0)])
        out = history.export(self.dir, "2026-12-07")
        self.assertEqual([p["date"] for p in out["scores"]["nikkei"]["points"]], ["2026-12-07"])
        self.assertEqual(len(out["scores"]["policy"]["points"]), 2)

    def test_empty_history(self):
        out = history.export(self.dir, "2026-12-07")
        self.assertEqual((out["days"], out["first_date"], out["payems_revisions"]), (0, None, []))
        self.assertEqual(out["scores"]["policy"], {"points": [], "monthAgo": None})


class UpdateTest(HistoryTestCase):
    def test_running_twice_does_not_duplicate(self):
        b = bundle_on("2026-12-07")
        first, changed1 = history.update(b, self.dir)
        b2 = copy.deepcopy(b)
        b2["generated_at"] = "2026-12-07T15:45:00+00:00"
        second, changed2 = history.update(b2, self.dir)
        self.assertEqual((changed1, changed2), (True, False))
        self.assertEqual(first, second)
        self.assertEqual(len(self.rows(2026)), 1)
        self.assertEqual(len(history.read_jsonl(history.vintage_path(self.dir))), 1)

    def test_command_line(self):
        data = os.path.join(self.tmp.name, "data.json")
        out = os.path.join(self.tmp.name, "site", "history.json")
        with open(data, "w", encoding="utf-8") as f:
            json.dump(bundle_on("2026-12-07"), f)
        with mock.patch.object(sys, "argv", ["history.py", "--data", data, "--dir", self.dir, "--out", out]):
            history.main()
        with open(out, encoding="utf-8") as f:
            payload = json.load(f)
        self.assertEqual(payload["days"], 1)
        self.assertEqual(sorted(payload), ["as_of", "days", "ff_delta12m", "first_date",
                                           "payems_revisions", "scores"])

    def test_command_line_needs_derived_values(self):
        data = os.path.join(self.tmp.name, "data.json")
        with open(data, "w", encoding="utf-8") as f:
            json.dump(synthetic_bundle.build(), f)   # derived が無い
        with mock.patch.object(sys, "argv", ["history.py", "--data", data, "--dir", self.dir]):
            with self.assertRaises(SystemExit):
                history.main()
        self.assertFalse(os.path.exists(self.dir))


if __name__ == "__main__":
    unittest.main()
