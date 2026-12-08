"""更新ワークフローの起動時刻が、GitHub 側と Cloudflare 側でそろっていることのテスト。

- .github/workflows/update-data.yml の schedule（GitHub の定期実行。曜日は 0=日曜、1=月曜）
- trigger/wrangler.jsonc の triggers.crons（Cloudflare の定期実行。曜日は 1=日曜なので名前で書く）
片方だけ時刻を変えると、起動が1日に何回か抜けたり増えたりするので、ここで照合する。
Worker の設定（URL を持たない、起動するワークフロー）も確かめる。

実行:  python3 -m unittest discover -s tests -v
"""
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def load_jsonc(text):
    """行頭の // コメントだけを除いて JSON として読む（この設定ファイルの書き方に合わせた簡易版）。"""
    return json.loads(re.sub(r"(?m)^\s*//.*$", "", text))


def github_crons():
    """update-data.yml の schedule の cron 式（YAML を読む代わりに、cron の行だけを拾う）。"""
    block = read(".github", "workflows", "update-data.yml").split("schedule:", 1)[1].split("workflow_dispatch:", 1)[0]
    return re.findall(r'^\s*-\s*cron:\s*"([^"]+)"', block, re.M)


def expand_days(field, numbered):
    """曜日の欄を、曜日名の集合にする。numbered=True は GitHub の数え方（0 と 7 が日曜）。"""
    if field == "*":
        return frozenset(DAYS)
    days = set()
    for part in field.lower().split(","):
        lo, _, hi = part.partition("-")
        if numbered:
            a, b = int(lo) % 7, int(hi or lo) % 7
        else:
            a, b = DAYS.index(lo), DAYS.index(hi or lo)
        days.update(DAYS[i] for i in range(a, b + 1))
    return frozenset(days)


def normalize(expr, numbered):
    minute, hour, dom, month, dow = expr.split()
    return (minute, hour, dom, month, expand_days(dow, numbered))


class TriggerConfigTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_jsonc(read("trigger", "wrangler.jsonc"))

    def test_same_times_as_github_schedule(self):
        github = github_crons()
        cloudflare = self.cfg["triggers"]["crons"]
        self.assertEqual(len(github), 3)
        self.assertEqual({normalize(c, True) for c in github}, {normalize(c, False) for c in cloudflare})

    def test_days_are_written_as_names(self):
        # Cloudflare は 1=日曜。数字で書くと GitHub（1=月曜）とずれるので、名前で書く
        for expr in self.cfg["triggers"]["crons"]:
            self.assertNotRegex(expr.split()[4], r"\d", expr)

    def test_weekday_and_weekend_runs(self):
        # 平日11回・土日4回（1日に何回起動するかを数える）
        def runs_on(day):
            n = 0
            for expr in self.cfg["triggers"]["crons"]:
                minute, hour, _, _, days = normalize(expr, False)
                if day in days:
                    hours = sum(int(b or a) - int(a) + 1 for a, _, b in (h.partition("-") for h in hour.split(",")))
                    n += hours * len(minute.split(","))
            return n
        self.assertEqual(runs_on("mon"), 11)
        self.assertEqual(runs_on("fri"), 11)
        self.assertEqual(runs_on("sat"), 4)
        self.assertEqual(runs_on("sun"), 4)

    def test_cron_count_fits_the_free_plan(self):
        # Cloudflare の無料プランは、定期実行がアカウント全体で5件まで
        self.assertLessEqual(len(self.cfg["triggers"]["crons"]), 5)

    def test_worker_has_no_url_and_targets_the_update_workflow(self):
        self.assertIs(self.cfg["workers_dev"], False)
        self.assertIs(self.cfg["preview_urls"], False)
        self.assertNotIn("routes", self.cfg)
        self.assertNotIn("route", self.cfg)
        self.assertEqual(self.cfg["vars"]["WORKFLOW_FILE"], "update-data.yml")
        self.assertEqual(self.cfg["vars"]["REF"], "main")
        self.assertTrue(os.path.exists(os.path.join(ROOT, ".github", "workflows", self.cfg["vars"]["WORKFLOW_FILE"])))
        self.assertIn("workflow_dispatch:", read(".github", "workflows", "update-data.yml"))
        self.assertTrue(os.path.exists(os.path.join(ROOT, "trigger", self.cfg["main"])))
        # トークンは Secret で渡す。設定ファイル（公開されている）には書かない
        self.assertNotIn("GITHUB_TOKEN", self.cfg.get("vars", {}))

    def test_day_expansion(self):
        self.assertEqual(expand_days("1-5", True), frozenset(["mon", "tue", "wed", "thu", "fri"]))
        self.assertEqual(expand_days("0,6", True), frozenset(["sun", "sat"]))
        self.assertEqual(expand_days("mon-fri", False), expand_days("1-5", True))
        self.assertEqual(expand_days("sat,sun", False), expand_days("0,6", True))
        self.assertEqual(expand_days("*", True), frozenset(DAYS))


if __name__ == "__main__":
    unittest.main()
