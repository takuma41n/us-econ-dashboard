// 決まった時刻に、GitHub Actions の更新ワークフロー（update-data.yml）を起動する Cloudflare Worker。
//
// GitHub の定期実行（schedule）は、混雑で飛ばされたり、何日も始まらなくなったりすることがある
// （2026年12月には4日以上止まった）。そこで Cloudflare の定期実行（Cron Triggers）からも起動する。
// 時刻は wrangler.jsonc の triggers.crons（UTC。update-data.yml の schedule と同じ）。
//
// 毎回やること:
//   1. ワークフローの状態を確かめる
//      - 「60日間リポジトリに動きが無い」として GitHub に止められていたら（disabled_inactivity）、有効に戻す
//      - 手で止めてあれば（disabled_manually）、起動しない（止めた人の判断を優先する）
//   2. 起動する（workflow_dispatch。ブランチは main）
// 起動できなかったときは例外を投げる。Cloudflare のダッシュボードの Cron Events に「失敗」として残る。
// GitHub のトークン（env.GITHUB_TOKEN）は、ログにもエラーの文面にも出さない。

const API = "https://api.github.com";
const RETRY_WAITS_MS = [5000, 15000];   // 一時的なエラー（5xx・429・通信の失敗）のときの再試行の間隔

const REASONS = {
  401: "GitHub のトークンが無効か、期限が切れています（Secret DISPATCH_TOKEN を作り直してください）",
  403: "GitHub のトークンの権限が足りないか、利用回数の上限に達しました（権限は Actions の Read and write が必要）",
  404: "リポジトリかワークフローが見つかりません（トークンの対象リポジトリを確かめてください）",
  422: "ワークフローを起動できません（workflow_dispatch が無い、ブランチが無いなど）",
};

export class TriggerError extends Error {
  constructor(what, status) {
    super(`${what}（HTTP ${status}）。${REASONS[status] || "GitHub 側のエラーです"}`);
    this.status = status;
  }
}

const defaultSleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// GitHub の API を呼ぶ。一時的なエラーのときだけ間を空けて再試行し、最後の応答を返す。
async function request(io, token, method, url, body) {
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "us-econ-dashboard-trigger",
  };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  for (let attempt = 0; ; attempt++) {
    let res, error;
    try {
      res = await io.fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch (e) {
      error = e;
    }
    const transient = error || res.status >= 500 || res.status === 429;
    if (!transient) return res;
    if (attempt >= RETRY_WAITS_MS.length) {
      if (error) throw new Error(`GitHub に接続できませんでした（${error.name || "Error"}）`);
      return res;
    }
    io.log(`一時的なエラー（${error ? error.name || "Error" : `HTTP ${res.status}`}）。${RETRY_WAITS_MS[attempt] / 1000}秒後にやり直します`);
    await io.sleep(RETRY_WAITS_MS[attempt]);
  }
}

// 1回分の処理。結果を { state, enabled, dispatched } で返す（テスト用）。
export async function run(env, io = {}) {
  io = { fetch: (...a) => fetch(...a), sleep: defaultSleep, log: (...a) => console.log(...a), ...io };
  const token = env.GITHUB_TOKEN;
  if (!token) throw new Error("GitHub のトークン（GITHUB_TOKEN）が設定されていません");
  const base = `${API}/repos/${env.GITHUB_REPO}/actions/workflows/${env.WORKFLOW_FILE}`;

  const got = await request(io, token, "GET", base);
  if (got.status !== 200) throw new TriggerError("ワークフローの状態を取得できませんでした", got.status);
  const { state } = await got.json();

  let enabled = false;
  if (state === "disabled_manually") {
    io.log("ワークフローは手で止められているので、起動しません");
    return { state, enabled, dispatched: false };
  }
  if (state === "disabled_inactivity") {
    const res = await request(io, token, "PUT", `${base}/enable`);
    if (res.status !== 204) throw new TriggerError("止められていたワークフローを有効に戻せませんでした", res.status);
    io.log("60日間動きが無いとして止められていたワークフローを、有効に戻しました");
    enabled = true;
  } else if (state !== "active") {
    throw new Error(`ワークフローの状態が想定外です（${state}）`);
  }

  const res = await request(io, token, "POST", `${base}/dispatches`, { ref: env.REF });
  if (res.status !== 204 && res.status !== 200) throw new TriggerError("ワークフローを起動できませんでした", res.status);
  io.log(`更新ワークフローを起動しました（${env.WORKFLOW_FILE}、ブランチ ${env.REF}）`);
  return { state, enabled, dispatched: true };
}

export default {
  // 失敗は waitUntil に渡した Promise の失敗として記録される（Cron Events の状態に出る）
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(run(env));
  },
};
