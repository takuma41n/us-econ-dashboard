"""notify_update.py のテスト（通知の文面と、通知をタップしたときに開く URL）。

外部には接続しない。urlopen を差し替えて、送ろうとした内容だけを確かめる。

実行:  python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch_data  # noqa: E402
import notify_update  # noqa: E402


def bundle(series):
    """{系列ID: [(日付, 値), ...]} から data.json と同じ形を作る。"""
    return {
        "meta": {"series": fetch_data.SERIES_DEFS},
        "series": {
            sid: {"observations": [{"date": d, "value": v} for d, v in obs]}
            for sid, obs in series.items()
        },
    }


class FakeResponse:
    def read(self):
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DashboardUrlTest(unittest.TestCase):
    def test_default_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(notify_update.dashboard_url(),
                             notify_update.DEFAULT_DASHBOARD_URL)

    def test_default_when_empty(self):
        # リポジトリの変数が未設定だと、ワークフローからは空文字が渡される
        for value in ("", "   "):
            with mock.patch.dict(os.environ, {"DASHBOARD_URL": value}):
                self.assertEqual(notify_update.dashboard_url(),
                                 notify_update.DEFAULT_DASHBOARD_URL)

    def test_env_overrides(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_URL": " https://example.invalid/d/ "}):
            self.assertEqual(notify_update.dashboard_url(), "https://example.invalid/d/")

    def test_send_uses_env_url(self):
        sent = []

        def fake_urlopen(req, timeout=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse()

        with mock.patch.dict(os.environ, {"DASHBOARD_URL": "https://example.invalid/d/"}), \
                mock.patch("urllib.request.urlopen", fake_urlopen):
            notify_update.send("test-topic", "本文")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["click"], "https://example.invalid/d/")
        self.assertEqual(sent[0]["topic"], "test-topic")
        self.assertEqual(sent[0]["message"], "本文")


class BuildMessageTest(unittest.TestCase):
    def test_new_observation_is_reported(self):
        old = bundle({"UNRATE": [("2026-10-01", 4.1)]})
        new = bundle({"UNRATE": [("2026-10-01", 4.1), ("2026-11-01", 4.0)]})
        self.assertEqual(notify_update.build_message(old, new),
                         "失業率: 4%（2026-11、前回 4.1%）")

    def test_no_message_when_nothing_is_newer(self):
        old = bundle({"UNRATE": [("2026-11-01", 4.0)], "ICSA": [("2026-11-28", 215000)]})
        self.assertEqual(notify_update.build_message(old, old), "")

    def test_series_missing_on_either_side_is_skipped(self):
        old = bundle({"UNRATE": [("2026-10-01", 4.1)]})
        new = bundle({"ICSA": [("2026-11-28", 215000)]})
        self.assertEqual(notify_update.build_message(old, new), "")
        self.assertEqual(notify_update.build_message({}, new), "")

    def test_weekly_date_and_units(self):
        old = bundle({"ICSA": [("2026-11-21", 221000)], "PAYEMS": [("2026-10-01", 144)]})
        new = bundle({"ICSA": [("2026-11-28", 215000)], "PAYEMS": [("2026-11-01", -6)]})
        self.assertEqual(notify_update.build_message(old, new),
                         "非農業雇用: -0.6万人（2026-11、前回 +14.4万人）\n"
                         "新規失業保険申請: 21.5万件（2026-11-28、前回 22.1万件）")

    def test_names_come_from_the_definitions_in_the_new_bundle(self):
        # 定義は新しい data.json の meta.series から読む（通知用の短い名前 short を使う）
        self.assertEqual(notify_update.series_info(bundle({}))["PAYEMS"],
                         ("非農業雇用", "man10", "m"))
        old = bundle({"UNRATE": [("2026-10-01", 4.1)]})
        new = bundle({"UNRATE": [("2026-10-01", 4.1), ("2026-11-01", 4.0)]})
        new["meta"] = {"series": [{"id": "UNRATE", "name": "失業率（長い名前）", "fmt": "pct", "freq": "m"}]}
        self.assertEqual(notify_update.build_message(old, new),
                         "失業率（長い名前）: 4%（2026-11、前回 4.1%）")
        # 前回の data.json に定義が無くても（この変更より前に作られたもの）比べられる
        del old["meta"]
        self.assertEqual(notify_update.build_message(old, bundle(
            {"UNRATE": [("2026-10-01", 4.1), ("2026-11-01", 4.0)]})),
            "失業率: 4%（2026-11、前回 4.1%）")

    def test_no_definitions_means_no_message(self):
        old = bundle({"UNRATE": [("2026-10-01", 4.1)]})
        new = bundle({"UNRATE": [("2026-10-01", 4.1), ("2026-11-01", 4.0)]})
        del new["meta"]
        self.assertEqual(notify_update.series_info(new), {})
        self.assertEqual(notify_update.build_message(old, new), "")

    def test_series_marked_not_to_notify_are_skipped(self):
        # 週に何度も更新される系列（GDPナウ・金融環境指数）は、値が新しくなっても通知しない
        old = bundle({"GDPNOW": [("2026-07-01", 3.27)], "NFCI": [("2026-11-20", -0.42)],
                      "CIVPART": [("2026-10-01", 61.9)]})
        new = bundle({"GDPNOW": [("2026-10-01", 3.10)], "NFCI": [("2026-11-27", -0.41)],
                      "CIVPART": [("2026-11-01", 61.8)]})
        self.assertEqual(notify_update.build_message(old, new),
                         "労働参加率: 61.8%（2026-11、前回 61.9%）")
        info = notify_update.series_info(new)
        self.assertNotIn("GDPNOW", info)
        self.assertNotIn("NFCI", info)

    def test_index_values_have_no_unit(self):
        self.assertEqual(notify_update.fmt_value("num", -0.407), "-0.41")
        self.assertEqual(notify_update.fmt_value("pct", 61.8), "61.8%")

    def test_approx_marker(self):
        old = bundle({"CPILFESL": [("2026-09-01", 2.6)]})
        new = bundle({"CPILFESL": [("2026-09-01", 2.6)]})
        new["series"]["CPILFESL"]["observations"].append(
            {"date": "2026-10-01", "value": 2.65, "approx": True})
        self.assertEqual(notify_update.build_message(old, new),
                         "コアCPI: 2.6%（2026-10・概算、前回 2.6%）")


class MainTest(unittest.TestCase):
    def test_skips_without_topic(self):
        # トピック未設定なら、ファイルを読む前に何もせず終わる（失敗もしない）
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, "argv", ["notify_update.py"]), \
                mock.patch("builtins.print"), \
                mock.patch("urllib.request.urlopen") as urlopen:
            notify_update.main()
        urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
