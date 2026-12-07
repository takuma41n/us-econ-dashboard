#!/usr/bin/env python3
"""FRED経済指標ダッシュボード ミニサーバー（手元で見るためのもの）。

index.html を配り、/data.json で「その場で作った data.json」を返す。data.json は
GitHub Actions と同じ fetch_data.build_bundle() で作るので、公開サイトと同じ経路・
同じ計算になる（画面は data.json を表示するだけ）。作ったものは cache/data.json に
保存して1時間使い回す（/data.json?refresh=1 で作り直す）。
依存は Python 標準ライブラリのみ。

起動:  python3 serve.py
"""
import datetime
import json
import os
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import fetch_data

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "index.html")
BUNDLE_PATH = os.path.join(BASE_DIR, "cache", "data.json")
PORT = 8390
CACHE_TTL = 3600  # 秒

# fetch_data の取得は失敗時に待って再試行する（GitHub Actions 向けに最大4回）。
# 手元では画面の表示を長く待たせないよう、再試行は1回だけにする（main() で設定）
LOCAL_RETRIES = 2


def read_cached():
    try:
        with open(BUNDLE_PATH, encoding="utf-8") as f:
            bundle = json.load(f)
        return bundle if isinstance(bundle, dict) and bundle.get("series") else None
    except (OSError, json.JSONDecodeError):
        return None


def write_cached(bundle):
    os.makedirs(os.path.dirname(BUNDLE_PATH), exist_ok=True)
    with open(BUNDLE_PATH, "w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False)


def age_seconds(bundle):
    """data.json が作られてからの秒数。分からなければ None。"""
    try:
        made = datetime.datetime.fromisoformat(bundle["generated_at"])
        return (datetime.datetime.now(datetime.timezone.utc) - made).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None


def get_bundle(force=False):
    """/data.json の応答を (HTTPステータス, 中身) で返す。

    - 保存してあるものが1時間以内なら、取得はせずにそれを返す（force なら作り直す）
    - 作り直すときは、保存してあるものを「前回分」として渡す（取れなかった系列の引き継ぎ用）
    - APIキーが無い・取得に失敗したときは、保存してあるものがあればそれを返す
      （画面の「データ更新」の時刻と、18時間を超えたときの警告で古さが分かる）
    """
    cached = read_cached()
    age = age_seconds(cached) if cached else None
    if cached and not force and age is not None and 0 <= age < CACHE_TTL:
        # 取得はしないが、計算だけはやり直す（日付が変わったときや、derive.py を直したとき用）
        return 200, fetch_data.add_derived(cached)

    api_key = fetch_data.load_api_key()
    if not api_key:
        if cached:
            print("APIキーが無いので、保存してある前回のデータを表示します")
            return 200, fetch_data.add_derived(cached)
        return 503, {"error": "no_api_key"}

    print("データを取得しています…（1分ほどかかります）")
    try:
        bundle = fetch_data.build_bundle(api_key, cached)
    except SystemExit as e:
        # build_bundle は、実績カードを作れないときに sys.exit(理由) で止まる
        detail = e.code if isinstance(e.code, str) else "データを作れませんでした"
    except Exception as e:  # noqa: BLE001 — 取得元の想定外の応答でサーバーごと落とさない
        detail = f"想定外のエラー（{fetch_data.describe_error(e)}）"
    else:
        write_cached(bundle)
        print("データを取得しました")
        return 200, bundle

    print(f"取得に失敗しました: {detail}")
    if cached:
        print("保存してある前回のデータを表示します")
        return 200, fetch_data.add_derived(cached)
    return 502, {"error": "build_failed", "detail": detail}


class Handler(BaseHTTPRequestHandler):
    """配るのは index.html と /data.json だけ。

    フォルダの中身をそのまま配ると、APIキーの入った config.json も読めてしまうので、
    決めたものだけを返す。
    """

    def log_message(self, fmt, *args):
        pass  # アクセスログは出さない（取得の進み具合とエラーだけを出す）

    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, payload):
        self.send_body(status, "application/json; charset=utf-8",
                       json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            with open(INDEX_PATH, "rb") as f:
                self.send_body(200, "text/html; charset=utf-8", f.read())
        elif parsed.path == "/data.json":
            force = (urllib.parse.parse_qs(parsed.query).get("refresh") or ["0"])[0] == "1"
            self.send_json(*get_bundle(force))
        elif parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self.send_json(404, {"error": "not_found"})


def main():
    fetch_data.DEFAULT_RETRIES = LOCAL_RETRIES
    if not fetch_data.load_api_key():
        print("=" * 60)
        print("FRED APIキーが見つかりません。")
        print("1. https://fredaccount.stlouisfed.org/apikeys で無料取得")
        print("2. config.example.json を config.json にコピーしてキーを記入")
        print("   （または環境変数 FRED_API_KEY を設定）")
        print("キー未設定でもページは開けますが、データは取得できません。")
        print("=" * 60)

    server = HTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}/"
    print(f"経済指標ダッシュボード: {url}  (Ctrl+C で停止)")
    threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました。")


if __name__ == "__main__":
    main()
