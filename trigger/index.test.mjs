// trigger/index.mjs（更新ワークフローを起動する Worker）のテスト。
// GitHub には接続しない。fetch を偽物に差し替え、決めておいた応答を順に返す。
// 実行:  node --test trigger/index.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { run, TriggerError } from "./index.mjs";

const TOKEN = "test-token-not-real-0123456789";   // 本物のトークンの形にしない（漏えい検知に誤検知されないように）
const ENV = { GITHUB_TOKEN: TOKEN, GITHUB_REPO: "owner/repo", WORKFLOW_FILE: "update-data.yml", REF: "main" };
const BASE = "https://api.github.com/repos/owner/repo/actions/workflows/update-data.yml";

const json = (status, body) => new Response(JSON.stringify(body), { status });
const empty = status => new Response(null, { status });

// replies: 呼ばれた順に返す応答（Response か、投げる Error）
function fakeIO(replies) {
  const calls = [], waits = [], logs = [];
  const io = {
    fetch: async (url, init) => {
      calls.push({ url, ...init });
      const next = replies.shift();
      assert.ok(next !== undefined, `想定より多く呼ばれた: ${init.method} ${url}`);
      if (next instanceof Error) throw next;
      return next;
    },
    sleep: async ms => { waits.push(ms); },
    log: (...a) => { logs.push(a.join(" ")); },
  };
  return { io, calls, waits, logs };
}

test("有効なら、状態を確かめてから main で起動する", async () => {
  const { io, calls, waits } = fakeIO([json(200, { state: "active" }), empty(204)]);
  assert.deepEqual(await run(ENV, io), { state: "active", enabled: false, dispatched: true });
  assert.deepEqual(calls.map(c => `${c.method} ${c.url}`), [`GET ${BASE}`, `POST ${BASE}/dispatches`]);
  assert.deepEqual(JSON.parse(calls[1].body), { ref: "main" });
  for (const c of calls) {
    assert.equal(c.headers.Authorization, `Bearer ${TOKEN}`);
    assert.equal(c.headers.Accept, "application/vnd.github+json");
    assert.equal(c.headers["User-Agent"], "us-econ-dashboard-trigger");   // GitHub は User-Agent が無いと断る
    assert.ok(c.headers["X-GitHub-Api-Version"]);
  }
  assert.equal(calls[1].headers["Content-Type"], "application/json");
  assert.deepEqual(waits, []);
});

test("起動の応答が 200（実行の情報つき）でも成功とみなす", async () => {
  const { io } = fakeIO([json(200, { state: "active" }), json(200, { workflow_run_id: 1 })]);
  assert.equal((await run(ENV, io)).dispatched, true);
});

test("60日間動きが無いとして止められていたら、有効に戻してから起動する", async () => {
  const { io, calls, logs } = fakeIO([json(200, { state: "disabled_inactivity" }), empty(204), empty(204)]);
  assert.deepEqual(await run(ENV, io), { state: "disabled_inactivity", enabled: true, dispatched: true });
  assert.deepEqual(calls.map(c => `${c.method} ${c.url}`),
                   [`GET ${BASE}`, `PUT ${BASE}/enable`, `POST ${BASE}/dispatches`]);
  assert.ok(logs.some(l => l.includes("有効に戻しました")));
});

test("手で止めてあれば、起動しない（失敗にもしない）", async () => {
  const { io, calls, logs } = fakeIO([json(200, { state: "disabled_manually" })]);
  assert.deepEqual(await run(ENV, io), { state: "disabled_manually", enabled: false, dispatched: false });
  assert.equal(calls.length, 1);
  assert.ok(logs.some(l => l.includes("手で止められている")));
});

test("想定外の状態（削除済みなど）は失敗にする", async () => {
  const { io, calls } = fakeIO([json(200, { state: "deleted" })]);
  await assert.rejects(run(ENV, io), /想定外.*deleted/);
  assert.equal(calls.length, 1);
});

test("トークンが無効（401）なら、やり直さずに失敗にし、原因を書く", async () => {
  const { io, calls, waits } = fakeIO([json(401, { message: "Bad credentials" })]);
  const err = await run(ENV, io).catch(e => e);
  assert.ok(err instanceof TriggerError);
  assert.equal(err.status, 401);
  assert.match(err.message, /期限が切れて/);
  assert.equal(calls.length, 1);
  assert.deepEqual(waits, []);
});

test("権限不足（403）とワークフローが無い（404）も、やり直さずに失敗にする", async () => {
  for (const [status, words] of [[403, /Read and write/], [404, /見つかりません/]]) {
    const { io, calls } = fakeIO([json(200, { state: "active" }), json(status, {})]);
    await assert.rejects(run(ENV, io), err => err.status === status && words.test(err.message));
    assert.equal(calls.length, 2);
  }
});

test("起動できない（422）なら失敗にする", async () => {
  const { io } = fakeIO([json(200, { state: "active" }), json(422, {})]);
  await assert.rejects(run(ENV, io), err => err.status === 422);
});

test("有効に戻せなかったら、起動せずに失敗にする", async () => {
  const { io, calls } = fakeIO([json(200, { state: "disabled_inactivity" }), json(403, {})]);
  await assert.rejects(run(ENV, io), /有効に戻せません/);
  assert.equal(calls.length, 2);
});

test("一時的なエラー（5xx・429・通信の失敗）は、5秒・15秒あけてやり直す", async () => {
  const { io, calls, waits } = fakeIO([
    json(502, {}), new TypeError("network"), json(200, { state: "active" }),
    json(429, {}), empty(204),
  ]);
  assert.equal((await run(ENV, io)).dispatched, true);
  assert.equal(calls.length, 5);
  assert.deepEqual(waits, [5000, 15000, 5000]);
});

test("やり直しても一時的なエラーが続けば、失敗にする", async () => {
  const { io: io1, calls: c1 } = fakeIO([json(503, {}), json(503, {}), json(503, {})]);
  await assert.rejects(run(ENV, io1), err => err.status === 503);
  assert.equal(c1.length, 3);
  const err = new TypeError("network");
  const { io: io2 } = fakeIO([err, err, err]);
  await assert.rejects(run(ENV, io2), /接続できませんでした/);
});

test("トークンが無ければ、GitHub に接続せずに失敗にする", async () => {
  const { io, calls } = fakeIO([]);
  await assert.rejects(run({ ...ENV, GITHUB_TOKEN: "" }, io), /GITHUB_TOKEN/);
  assert.equal(calls.length, 0);
});

test("トークンはログにもエラーの文面にも出さない", async () => {
  const cases = [
    [json(200, { state: "disabled_inactivity" }), empty(204), empty(204)],
    [json(502, {}), json(502, {}), json(502, {})],
    [json(401, {})],
    [new TypeError(`fetch failed ${TOKEN}`), new TypeError("x"), new TypeError("x")],
  ];
  for (const replies of cases) {
    const { io, logs } = fakeIO(replies);
    const err = await run(ENV, io).then(() => null, e => e);
    const text = logs.join("\n") + (err ? err.message : "");
    assert.ok(!text.includes(TOKEN), text);
  }
});

test("定期実行の入口は、処理を waitUntil に渡す（失敗が Cron Events に記録されるように）", async () => {
  const passed = [];
  const original = globalThis.fetch;
  globalThis.fetch = async () => { throw new TypeError("offline"); };
  try {
    await worker.scheduled({ cron: "45 2,8,20 * * *" }, { ...ENV, GITHUB_TOKEN: "" }, { waitUntil: p => passed.push(p) });
    assert.equal(passed.length, 1);
    await assert.rejects(passed[0], /GITHUB_TOKEN/);
  } finally {
    globalThis.fetch = original;
  }
});
