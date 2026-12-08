#!/bin/bash
# Cloudflare へのデプロイが失敗したときに、原因を絞り込むための確認（GitHub Actions 用）。
#
# 使い方: bash .github/scripts/cloudflare_check.sh [wrangler の出力を保存したファイル]
# 環境変数 CLOUDFLARE_API_TOKEN・CLOUDFLARE_ACCOUNT_ID を使う。値そのものは表示しない。
#
# 確かめること:
#   1. アカウント ID とトークンの形式（空白の混入、コピーの欠け）
#   2. トークンが有効か（アカウント用のトークンとして → だめならユーザー用のトークンとして）
#   3. トークンで見えるアカウントに、登録したアカウント ID が含まれるか（一致かどうかだけを出す）
#   4. そのアカウントの Workers を扱えるか（一覧を読むだけ。何も変えない）
#   5. wrangler のエラーの行
# リポジトリが公開の間は実行ログも誰でも読めるので、表示する文はメールアドレス・
# workers.dev のサブドメイン・32桁の ID を伏せてから出す（Secrets の値は GitHub も伏せる）。
# 確認そのものが失敗しても、終了コードは 0（デプロイの失敗の扱いは呼び出し側が決める）。
set -u

API="https://api.cloudflare.com/client/v4"
token="${CLOUDFLARE_API_TOKEN:-}"
account="${CLOUDFLARE_ACCOUNT_ID:-}"
body=$(mktemp)
trap 'rm -f "$body"' EXIT

sanitize() {
  sed -E \
    -e 's/\x1b\[[0-9;]*m//g' \
    -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/<メール>/g' \
    -e 's/[A-Za-z0-9-]+\.workers\.dev/<サブドメイン>.workers.dev/g' \
    -e 's/[0-9a-fA-F]{32}/<ID>/g'
}

# GET して HTTP コードを返す。本文は $body に入る
call() {
  curl -s -o "$body" -w "%{http_code}" --max-time 20 \
    -H "Authorization: Bearer ${token}" "$1" 2> /dev/null || true
}

# Cloudflare API の応答を1行にまとめる（成否・状態・件数・エラーコード）
summary() {
  python3 - "$body" <<'EOF' 2> /dev/null | sanitize
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("（応答を読めません）")
    sys.exit()
parts = []
if "success" in d:
    parts.append("成功" if d["success"] else "失敗")
r = d.get("result")
if isinstance(r, dict) and r.get("status"):
    parts.append(f"状態 {r['status']}")
if isinstance(r, list):
    parts.append(f"{len(r)} 件")
for e in d.get("errors") or []:
    parts.append(f"[code: {e.get('code')}] {e.get('message')}")
print(" / ".join(parts))
EOF
}

has_space() { [[ "$1" =~ [[:space:]] ]] && echo "あり" || echo "なし"; }

echo "── Cloudflare の設定の確認（値は表示しない） ──"

# 1. 形式
if [[ "$account" =~ ^[0-9a-f]{32}$ ]]; then
  echo "アカウント ID: 形式は正しい（英数字32桁）"
else
  echo "アカウント ID: 形式が違う（${#account} 文字、空白・改行 $(has_space "$account")）。英数字32桁のはず。Workers & Pages の Account Details にある Account ID を登録し直す"
fi
if [ -z "$token" ]; then
  echo "API トークン: 空"
elif [[ "$token" =~ [[:space:]] ]]; then
  echo "API トークン: 空白か改行が混じっている（${#token} 文字）。コピーし直して登録し直す"
elif [ "${#token}" -lt 40 ]; then
  echo "API トークン: 短すぎる（${#token} 文字）。全体をコピーできていない可能性"
else
  echo "API トークン: 形式は問題なさそう（${#token} 文字）"
fi

# 2. トークンが有効か
account_ok=false
code=$(call "$API/accounts/${account}/tokens/verify")
echo "アカウント用トークンとしての確認（登録したアカウント ID で）: HTTP ${code} $(summary)"
if [ "$code" = "200" ]; then
  account_ok=true
else
  code=$(call "$API/user/tokens/verify")
  echo "ユーザー用トークンとしての確認: HTTP ${code} $(summary)"
fi

# 3. トークンで見えるアカウントの中に、登録したアカウント ID があるか（一致かどうかだけを出す）
code=$(call "$API/accounts?per_page=50")
accounts=$(python3 - "$body" <<'EOF' 2> /dev/null
import json, os, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit()
if not d.get("success"):
    sys.exit()
ids = [a.get("id") for a in (d.get("result") or []) if isinstance(a, dict)]
print(f"{len(ids)} {'一致' if os.environ.get('CLOUDFLARE_ACCOUNT_ID') in ids else '不一致'}")
EOF
)
if [ -n "$accounts" ]; then
  echo "トークンで見えるアカウント: ${accounts%% *} 件（登録したアカウント ID と ${accounts##* }）"
else
  echo "トークンで見えるアカウント: HTTP ${code} $(summary)"
fi

# 4. Workers を扱えるか（一覧を読むだけ）
code=$(call "$API/accounts/${account}/workers/scripts")
echo "このアカウントの Workers の一覧を読めるか: HTTP ${code} $(summary)"
workers_ok=false
[ "$code" = "200" ] && workers_ok=true

# 見立て
if [ "${accounts##* }" = "不一致" ]; then
  echo "見立て: トークンは有効だが、登録したアカウント ID がトークンのアカウントと違う。トークンを作ったアカウントの Account ID を登録し直す"
elif $account_ok && $workers_ok; then
  echo "見立て: トークンとアカウント ID は正しく、Workers も扱える。原因は下の wrangler のエラーを見る"
elif $account_ok; then
  echo "見立て: トークンは有効だが、Workers を扱う権限が無い。トークンを Edit Cloudflare Workers の雛形で作り直す"
elif $workers_ok; then
  echo "見立て: ユーザー用のトークンで、Workers は扱える。原因は下の wrangler のエラーを見る"
elif [ -n "$accounts" ]; then
  echo "見立て: トークンは有効だが、このアカウントを扱えない。上の結果を見る"
else
  echo "見立て: トークンそのものが無効（値の貼り間違い・コピーの欠け・削除済み）。トークンを作り直して登録し直す"
fi

# 5. wrangler のエラー
if [ -n "${1:-}" ] && [ -f "$1" ]; then
  echo "wrangler のエラー（メール・サブドメイン・ID は伏せてある）:"
  grep -E -A4 "✘|\[ERROR\]|\[code: [0-9]+\]" "$1" | head -n 30 | sanitize
fi
exit 0
