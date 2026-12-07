"""serve.py（手元で見るためのサーバー）のテスト。

外部には接続しない。データの取得（fetch_data.build_bundle）は偽物に差し替え、
保存先は一時フォルダにする。サーバーの応答は、このパソコンの中だけで確かめる。

実行:  python3 -m unittest discover -s tests -v
"""
import datetime
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import fetch_data  # noqa: E402
import serve  # noqa: E402
import synthetic_bundle  # noqa: E402


def bundle_made(minutes_ago):
    b = synthetic_bundle.build()
    made = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_ago)
    b["generated_at"] = made.isoformat(timespec="seconds")
    return b


class ServeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "cache", "data.json")
        self.built = []          # build_bundle に渡された「前回分」
        self.build_result = None
        self.api_key = "TESTKEY"

        def fake_build(api_key, prev=None, today=None):
            self.built.append(prev)
            if isinstance(self.build_result, BaseException):
                raise self.build_result
            return self.build_result

        for patch in (mock.patch.object(serve, "BUNDLE_PATH", self.path),
                      mock.patch.object(fetch_data, "build_bundle", fake_build),
                      mock.patch.object(fetch_data, "load_api_key", lambda: self.api_key),
                      mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, bundle):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(bundle, f)


class GetBundleTest(ServeTestCase):
    def test_builds_and_saves_when_nothing_is_cached(self):
        self.build_result = fetch_data.add_derived(bundle_made(0))
        status, body = serve.get_bundle()
        self.assertEqual(status, 200)
        self.assertIs(body, self.build_result)
        self.assertEqual(self.built, [None])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["generated_at"], body["generated_at"])

    def test_fresh_cache_is_served_without_fetching(self):
        cached = bundle_made(30)          # 定義も計算結果も入っていない、取得しただけのデータ
        self.save(cached)
        status, body = serve.get_bundle()
        self.assertEqual(status, 200)
        self.assertEqual(self.built, [])
        self.assertEqual(body["generated_at"], cached["generated_at"])
        # 取得はしなくても、定義と計算結果は今のコードで付け直す
        self.assertEqual(body["meta"]["series"], fetch_data.SERIES_DEFS)
        self.assertIsNotNone(body["derived"]["forecast"]["policy"])

    def test_refresh_rebuilds_and_passes_the_cache_as_previous_data(self):
        cached = bundle_made(30)
        self.save(cached)
        self.build_result = fetch_data.add_derived(bundle_made(0))
        status, body = serve.get_bundle(force=True)
        self.assertEqual(status, 200)
        self.assertIs(body, self.build_result)
        self.assertEqual(self.built[0]["generated_at"], cached["generated_at"])

    def test_cache_older_than_one_hour_is_rebuilt(self):
        self.save(bundle_made(61))
        self.build_result = fetch_data.add_derived(bundle_made(0))
        _, body = serve.get_bundle()
        self.assertIs(body, self.build_result)
        self.assertEqual(len(self.built), 1)

    def test_no_api_key(self):
        self.api_key = None
        self.assertEqual(serve.get_bundle(), (503, {"error": "no_api_key"}))
        self.assertEqual(self.built, [])
        # 保存してあるものがあれば、古くてもそれを見せる
        old = bundle_made(600)
        self.save(old)
        status, body = serve.get_bundle()
        self.assertEqual(status, 200)
        self.assertEqual(body["generated_at"], old["generated_at"])

    def test_build_failure_without_cache_reports_the_reason(self):
        self.build_result = SystemExit("実績カードの系列を1つも取得できませんでした")
        status, body = serve.get_bundle()
        self.assertEqual(status, 502)
        self.assertEqual(body, {"error": "build_failed",
                                "detail": "実績カードの系列を1つも取得できませんでした"})
        self.assertFalse(os.path.exists(self.path))

    def test_build_failure_falls_back_to_the_cache(self):
        old = bundle_made(600)
        self.save(old)
        for failure in (SystemExit("中断します"), RuntimeError("SECRETKEY を含むかもしれない文面")):
            self.build_result = failure
            status, body = serve.get_bundle()
            self.assertEqual(status, 200)
            self.assertEqual(body["generated_at"], old["generated_at"])

    def test_unexpected_error_text_is_not_passed_on(self):
        # 例外の文面には URL（APIキー入り）が紛れ込みうるので、そのまま返さない
        self.build_result = RuntimeError("https://example.invalid/?api_key=SECRETKEY")
        status, body = serve.get_bundle()
        self.assertEqual(status, 502)
        self.assertNotIn("SECRETKEY", json.dumps(body, ensure_ascii=False))

    def test_broken_cache_file_is_ignored(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{ こわれた JSON")
        self.build_result = fetch_data.add_derived(bundle_made(0))
        status, body = serve.get_bundle()
        self.assertEqual((status, body), (200, self.build_result))


class HandlerTest(ServeTestCase):
    def setUp(self):
        super().setUp()
        self.server = HTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, res.getheader("Content-Type"), res.read()

    def test_serves_the_page(self):
        for path in ("/", "/index.html", "/?today=2026-12-07"):
            status, ctype, body = self.get(path)
            self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"), path)
            self.assertIn("米国経済指標ダッシュボード", body.decode("utf-8"))

    def test_serves_data_json(self):
        self.save(bundle_made(5))
        status, ctype, body = self.get("/data.json")
        self.assertEqual((status, ctype), (200, "application/json; charset=utf-8"))
        data = json.loads(body)
        self.assertIn("derived", data)
        self.assertEqual(self.built, [])
        # ?refresh=1 で作り直す
        self.build_result = fetch_data.add_derived(bundle_made(0))
        status, _, body = self.get("/data.json?refresh=1&t=123")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["generated_at"], self.build_result["generated_at"])
        self.assertEqual(len(self.built), 1)

    def test_no_api_key_gives_503(self):
        self.api_key = None
        status, _, body = self.get("/data.json")
        self.assertEqual((status, json.loads(body)), (503, {"error": "no_api_key"}))

    def test_other_files_are_not_served(self):
        # フォルダの中身は配らない（config.json には APIキーが入っている）
        for path in ("/config.json", "/config.example.json", "/fetch_data.py", "/cache/data.json",
                     "/.git/config", "/api/series?id=UNRATE", "/../config.json"):
            status, _, body = self.get(path)
            self.assertEqual((status, json.loads(body)), (404, {"error": "not_found"}), path)


class ImportTest(unittest.TestCase):
    def test_importing_serve_does_not_change_retry_count(self):
        # 再試行の回数を減らすのは serve.py を起動したときだけ（テストや Actions には影響させない）
        self.assertEqual(fetch_data.DEFAULT_RETRIES, 4)
        self.assertEqual(serve.LOCAL_RETRIES, 2)


if __name__ == "__main__":
    unittest.main()
