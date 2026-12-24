"""Structured judgments, old responses and read-only history (offline)."""
import json
import os
from unittest import mock

import test_all as base
from idea_researcher import ai, pipeline, prompts, store


class Decisions(base.Case):
    def replay(self, data):
        path = base.BASE / "decisions.json"
        path.write_text(json.dumps(data, ensure_ascii=False))
        return mock.patch.dict(os.environ, FAKE_DATA=str(path))

    def test_license_and_use_repos_survive_repair_and_reopen(self):
        data = json.loads((base.HERE / "recorded.json").read_text())
        draft = data["s_judge"]
        first, second, closed = draft["candidates"]
        for c in draft["candidates"]:
            c["license"]["applies_to_code"] = c is not closed
        # An unrelated warning must not veto a confirmed code license.
        first["license"]["text"] = "MIT. 포장 도안의 사용 조건은 확인하지 못함."
        draft["summary"]["use_repos"] = [closed["repo_url"]]
        draft["summary"]["use"] = []
        fixed = data["s_fix"]["summary"]
        fixed["use_repos"] = [first["repo_url"], second["repo_url"]]
        fixed["use"] = []
        fixed["apply"] = ["Kuma로 장애를 알리고 Gatus로 공개 화면을 만든다."]
        with self.replay(data):
            state = self.go(self.make("shallow"))
        self.assertEqual(state["status"], "done", state["stop"])
        self.assertEqual(base.calls(), ["intent", "s_search", "s_judge", "s_fix"])
        saved = store.ROOT / state["id"] / "research.json"
        before = saved.read_bytes()
        result = pipeline.result(store.load(state["id"]))
        self.assertEqual(result, pipeline.result(state))
        self.assertEqual(saved.read_bytes(), before)
        self.assertFalse(result["conflict"])
        self.assertEqual(len(result["summary"]["use"]), 2)
        for c, row in zip((first, second), result["summary"]["use"]):
            self.assertIn(c["repo_url"], row)
            self.assertIn(row, result["summary_text"])
        self.assertNotIn(closed["name"], result["summary_text"])
        self.assertNotIn("use_repos", result["summary"])

        # A quoted name alone cannot overrule the model's negative decision.
        lic = state["steps"]["s_judge"]["candidates"][1]["license"]
        lic["applies_to_code"] = False
        self.assertEqual([c["name"] for c in pipeline.result(state)["candidates"]], [first["name"]])
        lic.update(applies_to_code=True, quote="본문에 없는 허가 문구")
        self.assertEqual([c["name"] for c in pipeline.result(state)["candidates"]], [first["name"]])
        self.assertTrue(lic["applies_to_code"], "Rendering must not mutate the saved decision")

    def test_legacy_named_license_alone_cannot_override_uncertainty(self):
        candidate = json.loads((base.HERE / "recorded.json").read_text())["s_judge"]["candidates"][0]
        quote = "README에서 Apache-2.0을 언급합니다. 이 저장소에 적용되는지는 불분명합니다."
        candidate["license"].update(text=quote, quote=quote)
        self.assertFalse(pipeline.usable(candidate))

    def test_legacy_summary_mixed_row_uses_target_and_application(self):
        draft = json.loads((base.HERE / "recorded.json").read_text())["s_judge"]
        draft["summary"].update(use=["Saas는 빼고 Kuma와 Gatus를 함께 연결한다."],
                                apply=["Kuma로 알림을 보내고 Gatus로 상태 페이지를 표시한다."])
        settled, _ = pipeline.settle(draft)
        self.assertEqual(settled["summary"]["use"],
                         ["Kuma (https://github.com/example/kuma)", "Gatus (https://github.com/example/gatus)"])

    def test_direction_decision_and_exact_queries_are_independent(self):
        first = dict(title="영업 현황", goal="지난해 납품처 수", queries=["first survey"], duplicate=False)
        new = dict(title=first["title"], goal="올해 납품처 수", queries=[" FIRST survey ", "new survey"], duplicate=False)
        repeat = dict(title="거래처", goal="전년도 매출처 규모", queries=["other phrasing"], duplicate=True)
        state = {"steps": {"dirs:1": {"directions": [first]}}}
        kept, skipped, count = pipeline.dedup_directions(state, 2, [repeat, new])
        self.assertEqual(kept, [{**new, "queries": ["new survey"]}])
        self.assertEqual([d["title"] for d in skipped], ["거래처"])
        self.assertEqual(count, 2)
        ai.check(prompts.DIRECTION, new)
        with self.assertRaises(ai.AIError):
            ai.check(prompts.DIRECTION, {**new, "duplicate": "false"})

    def test_same_legacy_title_distinct_goals_before_and_after_deepen(self):
        state = self.make("deep", level=2)
        latest = dict(title="연간 통계", goal="2027년 신규 가입자", queries=["2027 가입자"])
        older = dict(title=latest["title"], goal="2026년 신규 가입자", queries=["2026 가입자"])
        state["steps"].update({"dirs:1": {"directions": [older]}, "review:1": {"duplicates": []},
                               "review:2": {"duplicates": [], "next_directions": [older, latest]}})
        store.save(state)
        state = store.load(state["id"])
        self.assertEqual([d["queries"] for d in pipeline.pending_directions(state)], [latest["queries"]])
        pipeline.deepen(state, 4)
        self.assertNotIn("rereview", state)
        directions = pipeline.Runner(state).round_dirs(3, [older, latest])
        self.assertEqual([d["queries"] for d in directions], [latest["queries"]])
        self.assertEqual(pipeline.skipped_searches(state), 1)

    def test_structured_deepen_searches_new_scope_and_skips_paraphrase(self):
        data = json.loads((base.HERE / "recorded.json").read_text())
        for direction in data["plan"]["directions"]:
            direction["duplicate"] = False
        for review in data["review"]:
            for direction in review["next_directions"]:
                direction["duplicate"] = False
        prior = data["plan"]["directions"][0]
        prior["goal"] = "지난해 국내 사업자"
        new, repeat = data["review"][1]["next_directions"]
        new.update(title=prior["title"], goal="올해 국내 신규 사업자", queries=["새로 진입한 업체"])
        repeat.update(title="사업체 목록", goal="전년도 영업 주체", queries=["another phrasing"], duplicate=True)
        with self.replay(data):
            state = self.go(self.make("deep", level=2))
        self.assertEqual(state["status"], "done", state["stop"])
        self.assertEqual(pipeline.pending_directions(state), [new])
        calls_before = len(base.calls())
        searches = pipeline.executed_queries(state)
        state = store.load(state["id"])
        pipeline.deepen(state, 4)
        # The replay looks up search results by title. Return the new year's pages.
        data["search"][new["title"]] = data["search"]["마지막 확인"]
        with self.replay(data):
            self.go(state)
        self.assertEqual(state["status"], "done", state["stop"])
        self.assertEqual(pipeline.executed_queries(state), searches + new["queries"] + ["elder check-in startup"])
        self.assertEqual(base.calls()[calls_before:].count("search"), 2)
        self.assertIn("Epsilon Call", {row["name"] for row in pipeline.result(state)["core"]})
