"""fetch_data.py の「取得の再試行」と「前回分の引き継ぎ」のテスト。

外部には接続しない。urlopen を偽物（FakeWeb）に差し替え、URL ごとに決めた応答か
失敗を返す。待ち時間（time.sleep）も差し替えるので、すぐ終わる。

実行:  python3 -m unittest discover -s tests -v
"""
import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch_data  # noqa: E402

FRED_HOST = "api.stlouisfed.org"
CARD_IDS = [sid for sid, _, _ in fetch_data.SERIES]
FORECAST_IDS = [sid for sid, _, _ in fetch_data.FORECAST_SERIES]


# ── 偽の応答 ──────────────────────────────────────────────

class FakeResponse:
    """urlopen の返り値の代わり（with 文で使えて read() できればよい）。"""

    def __init__(self, body):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid/", code, "error", {}, io.BytesIO(b""))


def monthly_observations(n=30, start_value=100.0, step=0.3):
    """2024-01 から n ヶ月分の観測値（FRED の応答と同じく値は文字列）。"""
    out = []
    for i in range(n):
        y, m = 2024 + i // 12, i % 12 + 1
        out.append({"date": f"{y:04d}-{m:02d}-01", "value": f"{start_value + step * i:.3f}"})
    return out


def auction_rows():
    """TreasuryDirect の応答。10年・30年それぞれ実施済み3回と予定1回。

    fetch_auctions は「最新の入札が45日以内か」を今日の日付で判定するので、
    日付は今日からの相対で作る（テストがいつ実行されても同じ結果になる）。
    """
    today = datetime.date.today()
    rows = []
    for term in fetch_data.AUCTION_TERMS:
        for days_ago in (70, 40, 10):
            rows.append({
                "originalSecurityTerm": term,
                "competitiveAuctionCloseDate":
                    (today - datetime.timedelta(days=days_ago)).isoformat() + "T00:00:00",
                "reopening": "No", "inflationProtected": "No", "floatingRate": "No",
                "offeringAmount": "42000000000", "highYield": "5.020",
                "interestRate": "5.000", "bidToCoverRatio": "2.46",
                "primaryDealersCompetitiveParAwarded": "4000000000",
                "indirectBiddersCompetitiveParAwarded": "30000000000",
                "directBiddersCompetitiveParAwarded": "8000000000",
            })
        rows.append({
            "originalSecurityTerm": term,
            "competitiveAuctionCloseDate":
                (today + datetime.timedelta(days=5)).isoformat() + "T00:00:00",
            "reopening": "Yes", "inflationProtected": "No", "floatingRate": "No",
            "offeringAmount": "39000000000", "highYield": "", "interestRate": "",
            "bidToCoverRatio": "",
        })
    return rows


def nowcast_charts():
    return [{
        "chart": {"subcaption": "2026-11", "_comment": "2026-12-04 00:00"},
        "dataset": [
            {"seriesname": "Core CPI Inflation", "data": [{"value": "0.25"}]},
            {"seriesname": "Core PCE Inflation", "data": [{"value": "0.22"}]},
        ],
    }]


class FakeWeb:
    """urlopen の代わり。URL を見て、決めておいた応答を返すか失敗させる。

    fail に入れた対象は毎回失敗する。fail_once に入れた対象は最初の1回だけ失敗する。
    対象の名前: FRED の観測値は "<系列ID>:<units>"（例 "CPILFESL:pc1"）、
    ほかは "release" "release_dates" "usdjpy" "nowcast" "yahoo" "treasurydirect"
    "fiscaldata"、FRED 全体は "fred"。
    """

    def __init__(self):
        self.fail = {}       # 対象 → 例外を作る関数
        self.fail_once = {}  # 同上（1回使ったら消える）
        self.calls = []      # 呼ばれた対象の履歴
        self.urls = []       # 呼ばれた URL の履歴
        self.empty = set()   # 観測値0件で返す "<系列ID>:<units>"

    def target_of(self, url):
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        if parts.netloc == FRED_HOST:
            if parts.path.endswith("/series/observations"):
                return f"{query['series_id'][0]}:{query['units'][0]}"
            return "release" if parts.path.endswith("/series/release") else "release_dates"
        if "frankfurter" in parts.netloc:
            return "usdjpy"
        if "clevelandfed" in parts.netloc:
            return "nowcast"
        if "yahoo" in parts.netloc:
            return "yahoo"
        if "treasurydirect" in parts.netloc:
            return "treasurydirect"
        if "fiscaldata" in parts.netloc:
            return "fiscaldata"
        raise AssertionError(f"想定していないホストへの接続: {parts.netloc}")

    def __call__(self, req, timeout=None):
        url = req.full_url
        target = self.target_of(url)
        self.calls.append(target)
        self.urls.append(url)
        group = "fred" if urllib.parse.urlsplit(url).netloc == FRED_HOST else None
        for key in (target, group):
            if key in self.fail_once:
                raise self.fail_once.pop(key)()
            if key in self.fail:
                raise self.fail[key]()
        return FakeResponse(self.body_for(target, url))

    def body_for(self, target, url):
        if target == "release":
            return {"releases": [{"id": 10, "name": "Test Release"}]}
        if target == "release_dates":
            # 今日より前と後を1つずつ（いつ実行しても last / next が決まる）
            return {"release_dates": [{"date": "2999-01-15"}, {"date": "2000-01-15"}]}
        if target == "usdjpy":
            return {"rates": {"2026-12-01": {"JPY": 150.1}, "2026-12-02": {"JPY": 150.6}}}
        if target == "nowcast":
            return nowcast_charts()
        if target == "yahoo":
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 95.93,
                                                   "regularMarketTime": 1796000000}}]}}
        if target == "treasurydirect":
            # auctioned(Note) / auctioned(Bond) / upcoming の3回呼ばれる。同じ行を返しても
            # 年限と日付で重複を除くので結果は変わらない
            return auction_rows()
        if target == "fiscaldata":
            return {"data": []}
        if target in self.empty:
            return {"observations": []}
        return {"observations": monthly_observations()}


def make_prev():
    """前回の data.json に相当するもの（全部そろっている状態）。"""
    def entry(sid, units):
        return {"series_id": sid, "units": units,
                "observations": [{"date": "2026-09-01", "value": 1.0},
                                 {"date": "2026-10-01", "value": 2.0}]}
    prev = {
        "generated_at": "2026-12-01T00:00:00+00:00",
        "series": {sid: dict(entry(sid, units),
                             release={"name": "Prev", "last_date": "2026-11-01",
                                      "next_date": "2026-12-20"})
                   for sid, units, _ in fetch_data.SERIES},
        "forecast_series": {sid: entry(sid, units)
                            for sid, units, _ in fetch_data.FORECAST_SERIES},
        "nowcast": {"as_of": "2026-11-28", "months": [{"month": "2026-11"}]},
        "ff_futures": {"as_of": "2026-11-28",
                       "contracts": [{"month": "2026-12", "implied": 4.07}]},
        "auctions": {"as_of": "2026-11-28", "source": "prev", "terms": {
            term: {"past": [{"date": "2000-01-01"}], "upcoming": []}
            for term in fetch_data.AUCTION_TERMS}},
    }
    prev["forecast_series"]["USDJPY"] = entry("USDJPY", "lin")
    return prev


class FetchTestCase(unittest.TestCase):
    """urlopen と time.sleep を差し替え、実行をまたいで残る状態を消す。"""

    def setUp(self):
        self.web = FakeWeb()
        self.sleeps = []
        for patcher in (
            mock.patch.object(fetch_data.urllib.request, "urlopen", self.web),
            mock.patch.object(fetch_data.time, "sleep", self.sleeps.append),
            mock.patch("builtins.print"),  # 進行状況のログは出さない
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        fetch_data._host_failures.clear()
        fetch_data.fetch_release_info.__defaults__[0].clear()  # 公開日のメモ

    def retry_waits(self):
        """再試行の待ち時間だけ（取得の間隔を空けるための 0.5秒 などは除く）。"""
        return [s for s in self.sleeps if s in fetch_data.RETRY_WAITS]


# ── 取得の再試行 ────────────────────────────────────────────

class HttpGetJsonTest(FetchTestCase):
    URL = "https://www.treasurydirect.gov/TA_WS/securities/upcoming?format=json"

    def test_success_needs_no_retry(self):
        self.assertEqual(len(fetch_data.http_get_json(self.URL)), len(auction_rows()))
        self.assertEqual(self.web.calls, ["treasurydirect"])
        self.assertEqual(self.sleeps, [])

    def test_retries_after_http_502(self):
        self.web.fail_once["treasurydirect"] = lambda: http_error(502)
        fetch_data.http_get_json(self.URL)
        self.assertEqual(len(self.web.calls), 2)
        self.assertEqual(self.sleeps, [2])

    def test_retries_after_http_429(self):
        self.web.fail_once["treasurydirect"] = lambda: http_error(429)
        fetch_data.http_get_json(self.URL)
        self.assertEqual(len(self.web.calls), 2)

    def test_retries_after_broken_json(self):
        with mock.patch.object(FakeWeb, "body_for",
                               side_effect=[b"<html>Bad Gateway</html>", {"ok": True}]):
            self.assertEqual(fetch_data.http_get_json(self.URL), {"ok": True})
        self.assertEqual(self.sleeps, [2])

    def test_retries_after_connection_error_and_timeout(self):
        for make_error in (lambda: urllib.error.URLError("connection refused"),
                           lambda: TimeoutError("timed out"),
                           lambda: ConnectionResetError("reset")):
            with self.subTest(error=type(make_error()).__name__):
                self.web.calls.clear()
                self.web.fail_once["treasurydirect"] = make_error
                fetch_data.http_get_json(self.URL)
                self.assertEqual(len(self.web.calls), 2)

    def test_waits_2_5_15_then_gives_up(self):
        self.web.fail["treasurydirect"] = lambda: http_error(503)
        with self.assertRaises(urllib.error.HTTPError):
            fetch_data.http_get_json(self.URL)
        self.assertEqual(len(self.web.calls), 4)   # 初回 + 再試行3回
        self.assertEqual(self.sleeps, [2, 5, 15])

    def test_does_not_retry_other_4xx(self):
        for code in (400, 403, 404):
            with self.subTest(code=code):
                self.web.calls.clear()
                self.web.fail["treasurydirect"] = lambda code=code: http_error(code)
                with self.assertRaises(urllib.error.HTTPError):
                    fetch_data.http_get_json(self.URL)
                self.assertEqual(len(self.web.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_retries_argument_limits_attempts(self):
        self.web.fail["treasurydirect"] = lambda: http_error(500)
        with self.assertRaises(urllib.error.HTTPError):
            fetch_data.http_get_json(self.URL, retries=2)
        self.assertEqual(len(self.web.calls), 2)

    def test_stops_retrying_a_host_that_keeps_failing(self):
        self.web.fail["treasurydirect"] = lambda: http_error(503)
        for _ in range(fetch_data.HOST_GIVE_UP_AFTER):
            with self.assertRaises(urllib.error.HTTPError):
                fetch_data.http_get_json(self.URL)
        self.web.calls.clear()
        with self.assertRaises(urllib.error.HTTPError):
            fetch_data.http_get_json(self.URL)
        self.assertEqual(len(self.web.calls), 1)   # もう再試行しない

        # 1回でも成功すれば、再試行する状態に戻る
        del self.web.fail["treasurydirect"]
        fetch_data.http_get_json(self.URL)
        self.web.calls.clear()
        self.web.fail_once["treasurydirect"] = lambda: http_error(503)
        fetch_data.http_get_json(self.URL)
        self.assertEqual(len(self.web.calls), 2)

    def test_error_text_never_contains_the_url(self):
        secret_url = "https://api.stlouisfed.org/fred/x?api_key=SECRETKEY"
        errors = [
            urllib.error.HTTPError(secret_url, 502, f"Bad Gateway {secret_url}", {},
                                   io.BytesIO(b"")),
            urllib.error.URLError(f"cannot connect to {secret_url}"),
            TimeoutError(secret_url),
            json.JSONDecodeError(secret_url, secret_url, 0),
            ValueError(secret_url),
        ]
        for e in errors:
            with self.subTest(error=type(e).__name__):
                self.assertNotIn("SECRETKEY", fetch_data.describe_error(e))


# ── 前回分の引き継ぎ ──────────────────────────────────────────

class BuildBundleTest(FetchTestCase):
    def build(self, prev=None):
        return fetch_data.build_bundle("TESTKEY", prev)

    def test_all_sources_ok(self):
        bundle = self.build(make_prev())
        self.assertEqual(list(bundle["series"]), CARD_IDS)
        self.assertEqual(sorted(bundle["forecast_series"]), sorted(FORECAST_IDS + ["USDJPY"]))
        self.assertEqual(fetch_data.carried_over(bundle), [])
        for sid in CARD_IDS:
            self.assertEqual(bundle["series"][sid]["release"]["next_date"], "2999-01-15")
        self.assertEqual(bundle["nowcast"]["as_of"], "2026-12-04")
        self.assertEqual(len(bundle["ff_futures"]["contracts"]), 13)
        self.assertEqual(bundle["auctions"]["terms"]["10-Year"]["past"][-1]["bid_to_cover"], 2.46)
        self.assertEqual(len(bundle["auctions"]["terms"]["30-Year"]["upcoming"]), 1)

    def test_bundle_carries_definitions_and_derived_values(self):
        bundle = fetch_data.build_bundle("TESTKEY", make_prev(), today="2026-12-07")
        # 系列の定義は data.json に入れて、画面と通知が同じものを使う
        defs = bundle["meta"]["series"]
        self.assertEqual([d["id"] for d in defs], CARD_IDS)
        self.assertEqual([(d["id"], d["units"], d["months"]) for d in defs], fetch_data.SERIES)
        required = {"cat", "fmt", "freq", "goodWhenDown", "id", "months", "name", "note", "short", "units"}
        optional = {"dec", "dateSuffix", "prevLabel", "notify", "optional"}   # 必要な系列だけに付ける項目
        for d in defs:
            self.assertTrue(required <= set(d), d["id"])
            self.assertTrue(set(d) <= required | optional, d["id"])
            self.assertIn(d["fmt"], ("pct", "man10", "man", "num"), d["id"])
            self.assertIn(d["freq"], ("m", "w", "q"), d["id"])
        # 表示できなければ更新を中断する系列（最初からある7つ）は変えていない
        self.assertEqual([d["id"] for d in defs if not d.get("optional")],
                         ["PCEPILFE", "CPILFESL", "UNRATE", "PAYEMS", "ICSA", "ECIWAG", "CES0500000003"])
        # スコアや判定は derive.py の結果がそのまま入る
        derived = bundle["derived"]
        self.assertEqual(derived["today"], "2026-12-07")
        self.assertEqual(sorted(derived),
                         ["auctions", "cards", "daily", "ff_path", "forecast", "market", "params", "rates", "today"])
        self.assertEqual(sorted(derived["forecast"]),
                         ["labor", "market", "momentum", "nikkei", "policy", "wage"])
        json.dumps(bundle, allow_nan=False)   # NaN や無限大が混ざると画面で読めない

    def test_derived_today_defaults_to_utc_date(self):
        bundle = self.build(make_prev())
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        self.assertIn(bundle["derived"]["today"], (today, bundle["generated_at"][:10]))

    def test_transient_failure_recovers_without_carry_over(self):
        self.web.fail_once["UNRATE:lin"] = lambda: http_error(502)
        bundle = self.build(make_prev())
        self.assertNotIn("stale", bundle["series"]["UNRATE"])
        self.assertEqual(len(bundle["series"]["UNRATE"]["observations"]), 30)
        self.assertEqual(self.retry_waits(), [2])

    def test_failed_card_series_is_carried_over(self):
        self.web.fail["CPILFESL:pc1"] = lambda: http_error(502)
        prev = make_prev()
        bundle = self.build(prev)
        carried = bundle["series"]["CPILFESL"]
        self.assertTrue(carried["stale"])
        self.assertEqual(carried["observations"], prev["series"]["CPILFESL"]["observations"])
        self.assertEqual(carried["release"]["next_date"], "2026-12-20")  # 公開日も前回のまま
        self.assertEqual(fetch_data.carried_over(bundle), ["CPILFESL"])
        self.assertNotIn("stale", prev["series"]["CPILFESL"])            # prev は書き換えない
        # 同じ系列IDでも、予測用（units=lin）は別に取得できている
        self.assertNotIn("stale", bundle["forecast_series"]["CPILFESL"])

    def test_empty_observations_are_treated_as_failure(self):
        self.web.empty.add("PAYEMS:chg")
        bundle = self.build(make_prev())
        self.assertTrue(bundle["series"]["PAYEMS"]["stale"])

    def test_card_series_without_previous_data_aborts(self):
        self.web.fail["CPILFESL:pc1"] = lambda: http_error(502)
        with self.assertRaises(SystemExit) as cm:
            self.build(None)
        self.assertIn("CPILFESL", str(cm.exception))

    def test_yen_rate_is_requested_for_more_than_a_year(self):
        # 為替のカードが1年の推移とレンジを出すので、1年分より長く取る
        self.build(make_prev())
        url = next(u for u in self.web.urls if "frankfurter" in u)
        start = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1].split("..")[0]
        days = (datetime.date.today() - datetime.date.fromisoformat(start)).days
        self.assertGreaterEqual(days, 366)

    def test_optional_card_series_without_previous_data_is_left_out(self):
        # 後から足した補助的なカード（optional）は、取れず前回分も無くても更新を止めない。
        # 初めて足した回（前回の data.json にその系列が無い）に取得が失敗した場合がこれに当たる
        self.web.fail["NFCI:lin"] = lambda: http_error(502)
        prev = make_prev()
        del prev["series"]["NFCI"]
        bundle = self.build(prev)
        self.assertNotIn("NFCI", bundle["series"])
        self.assertEqual(list(bundle["series"]), [sid for sid in CARD_IDS if sid != "NFCI"])
        self.assertIn("NFCI", [d["id"] for d in bundle["meta"]["series"]])   # カードは「取得エラー」で出る
        self.assertEqual(fetch_data.carried_over(bundle), [])

    def test_optional_card_series_is_carried_over_when_previous_data_exists(self):
        self.web.fail["GDPNOW:lin"] = lambda: http_error(502)
        bundle = self.build(make_prev())
        self.assertTrue(bundle["series"]["GDPNOW"]["stale"])
        self.assertEqual(fetch_data.carried_over(bundle), ["GDPNOW"])

    def test_previous_data_with_other_units_is_not_carried_over(self):
        self.web.fail["CPILFESL:pc1"] = lambda: http_error(502)
        prev = make_prev()
        prev["series"]["CPILFESL"]["units"] = "lin"
        with self.assertRaises(SystemExit):
            self.build(prev)

    def test_aborts_when_no_card_series_is_fresh(self):
        # FRED 全体が落ちているとき。前回分だけで作り直すと、古いデータなのに
        # 更新時刻だけ新しくなるので、作らずに失敗させる
        self.web.fail["fred"] = lambda: http_error(503)
        with self.assertRaises(SystemExit):
            self.build(make_prev())
        # 落ちているホストに全系列ぶん再試行し続けない
        self.assertLessEqual(len(self.retry_waits()),
                             fetch_data.HOST_GIVE_UP_AFTER * len(fetch_data.RETRY_WAITS))

    def test_invalid_api_key_aborts_without_retry(self):
        self.web.fail["fred"] = lambda: http_error(400)
        with self.assertRaises(SystemExit):
            self.build(make_prev())
        self.assertEqual(self.retry_waits(), [])

    def test_failed_forecast_series_is_carried_over(self):
        self.web.fail["DGS2:lin"] = lambda: http_error(500)
        bundle = self.build(make_prev())
        self.assertTrue(bundle["forecast_series"]["DGS2"]["stale"])
        self.assertEqual(fetch_data.carried_over(bundle), ["DGS2(予測用)"])

    def test_failed_forecast_series_without_previous_data_is_left_out(self):
        self.web.fail["DGS2:lin"] = lambda: http_error(500)
        prev = make_prev()
        del prev["forecast_series"]["DGS2"]
        bundle = self.build(prev)
        self.assertNotIn("DGS2", bundle["forecast_series"])   # 中断はしない
        self.assertIn("EFFR", bundle["forecast_series"])

    def test_release_info_failure_keeps_previous_release_info(self):
        self.web.fail["release"] = lambda: http_error(500)
        bundle = self.build(make_prev())
        entry = bundle["series"]["UNRATE"]
        self.assertNotIn("stale", entry)                       # 観測値は新しい
        self.assertEqual(entry["release"]["next_date"], "2026-12-20")
        # 最初の系列で失敗したら、残りの系列では公開日を取りにいかない
        self.assertEqual(self.web.calls.count("release"), fetch_data.DEFAULT_RETRIES)

    def test_failed_external_sources_are_carried_over(self):
        for target in ("usdjpy", "nowcast", "yahoo", "treasurydirect", "fiscaldata"):
            self.web.fail[target] = lambda: http_error(503)
        bundle = self.build(make_prev())
        self.assertTrue(bundle["forecast_series"]["USDJPY"]["stale"])
        for key in ("nowcast", "ff_futures", "auctions"):
            self.assertTrue(bundle[key]["stale"], key)
            self.assertEqual(bundle[key]["as_of"], "2026-11-28", key)
        self.assertEqual(fetch_data.carried_over(bundle),
                         ["USDJPY(予測用)", "nowcast", "ff_futures", "auctions"])

    def test_failed_external_sources_without_previous_data_degrade(self):
        for target in ("usdjpy", "nowcast", "yahoo", "treasurydirect", "fiscaldata"):
            self.web.fail[target] = lambda: http_error(503)
        bundle = self.build(None)
        self.assertNotIn("USDJPY", bundle["forecast_series"])
        for key in ("nowcast", "ff_futures", "auctions"):
            self.assertIsNone(bundle[key], key)

    def test_older_auction_result_does_not_replace_previous_data(self):
        prev = make_prev()
        newer = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        for term in prev["auctions"]["terms"].values():
            term["past"] = [{"date": newer}]
        bundle = self.build(prev)
        self.assertTrue(bundle["auctions"]["stale"])
        self.assertEqual(bundle["auctions"]["source"], "prev")


class LoadPrevTest(unittest.TestCase):
    def test_missing_or_broken_file_gives_empty_dict(self):
        self.assertEqual(fetch_data.load_prev(None), {})
        self.assertEqual(fetch_data.load_prev("/nonexistent/prev_data.json"), {})
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (("broken.json", "<html>404</html>"), ("list.json", "[1, 2]")):
                path = os.path.join(tmp, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertEqual(fetch_data.load_prev(path), {}, name)

    def test_reads_previous_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "prev.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(make_prev(), f)
            self.assertEqual(list(fetch_data.load_prev(path)["series"]), CARD_IDS)


if __name__ == "__main__":
    unittest.main()
