"""Levels, deepen, exclusions, stage usage, dedup, headless CLI, auto models and old-format data (offline)."""
import json
import os
import shutil
import subprocess
import sys
from unittest import mock

import test_all as base
from idea_researcher import ai, cli, pipeline, prompts, server, store

FAKE = f"{sys.executable} {base.HERE / 'fake_claude.py'}"
TRACE = base.BASE / "trace.jsonl"
AUTO = {"codex": {"provider": "codex", "model": "auto", "effort": ""},
        "antigravity": {"provider": "antigravity", "model": "auto", "effort": ""}}
OLD_L5 = "intent plan search search search search extract extract extract extract review search extract review search review core report verify"


class Levels(base.Case):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, IDEA_RESEARCHER_CODEX=FAKE + " codex", IDEA_RESEARCHER_ANTIGRAVITY=FAKE + " antigravity",
                              FAKE_TRACE=str(TRACE))
        env.start()
        self.addCleanup(env.stop)
        TRACE.write_text("")

    def deep(self, level, settings=None, budget=10_000_000, idea=base.CLEAR):
        state = store.create(idea, "deep", budget, settings, level)
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        state["phase"] = "research"
        runner = pipeline.Runner(state)
        runner.run(runner.research)
        return state

    def traces(self):
        return [json.loads(x) for x in TRACE.read_text().splitlines()
                if "--json-schema" in x or "--output-schema" in x]

    # R18 / R9
    def test_levels_grow_and_level5_matches_old_deep(self):
        rows = []
        for level in range(1, 6):
            (base.BASE / "log").write_text("")
            state = self.deep(level)
            view = server.view(state)
            res = view["result"]
            self.assertEqual(state["status"], "done", state["stop"])
            self.assertEqual({s["key"] for s in res["sections"]}, set(prompts.SECTIONS), "R7 보고서 항목이 모든 레벨에 있다")
            rows.append((len(res["directions"]), len(res["rounds"]), view["searches"], view["pages_opened"]))
            lv = pipeline.LEVELS[level]
            self.assertLessEqual(len(res["rounds"]), lv["rounds"])
            self.assertLessEqual(len(pipeline.round_directions(state, 1)), lv["plan"])
            if level < 4:
                self.assertEqual(res["search_end"], "level_limit")
                self.assertGreater(res["more_directions"], 0, "레벨 한도로 멈추면 더 찾을 방향이 남았다고 알린다")
        for a, b in zip(rows, rows[1:]):
            self.assertTrue(all(x <= y for x, y in zip(a, b)), rows)
        self.assertEqual(res["search_end"], "converged")
        self.assertEqual([r["new_core"] for r in res["rounds"]], [2, 1, 1, 0], "레벨 5는 새 핵심이 없을 때까지 찾는다")
        five = pipeline.LEVELS[5]
        self.assertEqual((five["rounds"], five["pages"], five["searches"], five["plan_text"], five["budget"]),
                         (pipeline.MAX_ROUNDS, 9, "4~6", 10, store.DEFAULT_BUDGET))
        self.assertEqual([lv["budget"] for lv in pipeline.LEVELS.values()], sorted(lv["budget"] for lv in pipeline.LEVELS.values()))
        # 레벨 5는 예전 deep과 같은 단계 순서와 횟수(예전 기록 자료로 재생)
        (base.BASE / "log").write_text("")
        with mock.patch.dict(os.environ, FAKE_DATA=str(base.HERE / "fixtures" / "recorded_before_levels.json")):
            self.deep(5)
        self.assertEqual(" ".join(base.calls()), OLD_L5)

    # R19
    def test_deepen_reuses_searches_and_adds_usage(self):
        state = self.deep(2)
        before = server.view(state)
        self.assertNotIn("Epsilon Call", {c["name"] for c in before["result"]["core"]})
        done_keys = {k for k in state["steps"] if k.split(":")[0] in ("search", "open", "extract")}
        (base.BASE / "log").write_text("")
        state = store.load(state["id"])  # 도구를 껐다 켠 것과 같다
        self.assertEqual(pipeline.can_deepen(state, 2), "지금보다 높은 레벨을 골라 주세요.")
        self.assertTrue(pipeline.deepen(state, 4))
        runner = pipeline.Runner(state)
        runner.run(runner.research)
        after = server.view(store.load(state["id"]))
        self.assertEqual((after["status"], after["level"]), ("done", 4))
        self.assertEqual(base.calls(), ["search", "extract", "review", "search", "review", "core", "report", "verify"],
                         "앞서 한 검색과 자료 읽기는 다시 하지 않는다")
        self.assertTrue(done_keys <= set(state["steps"]))
        self.assertIn("Epsilon Call", {c["name"] for c in after["result"]["core"]})
        self.assertEqual(after["tokens"], before["tokens"] + 8 * 10_000)
        self.assertEqual(sum(s["tokens"] for s in after["stages"]), after["tokens"])
        self.assertEqual(state["history"][0]["level"], 2)
        self.assertEqual(server.view(store.load(state["id"]))["result"], after["result"], "다시 열어도 같다")

    def test_deepen_after_convergence_continues(self):
        state = self.deep(5)
        self.assertEqual(pipeline.can_deepen(state, 5), "지금보다 높은 레벨을 골라 주세요.")
        state = self.deep(3)
        # 3회차까지 찾고 레벨 한도로 멈춘 조사를 4로 올리면 4회차가 돌고 새 핵심이 없어 끝난다
        pipeline.deepen(state, 4)
        runner = pipeline.Runner(state)
        runner.run(runner.research)
        self.assertEqual(pipeline.search_end(state), "converged")

    def test_deepen_without_directions_asks_again_at_higher_level(self):
        state = self.deep(4)  # 4회차 검토가 다음 방향을 내지 않았다
        self.assertFalse(pipeline.has_more(state))
        self.assertEqual(pipeline.can_deepen(state, 5), "", "R19 끝난 낮은 레벨은 방향이 없어도 올릴 수 있다")
        self.assertFalse(server.view(state)["nothing_more"])
        before = server.view(state)
        (base.BASE / "log").write_text("")
        pipeline.deepen(state, 5)
        runner = pipeline.Runner(state)
        runner.run(runner.research)
        after = server.view(store.load(state["id"]))
        # 다시 한 검토도 새 방향을 내지 않으면 검토 한 번만 하고 보고서는 그대로 둔다
        self.assertEqual(base.calls(), ["review"])
        self.assertEqual((after["status"], after["level"], after["result"]["search_end"]), ("done", 5, "exhausted"))
        self.assertEqual(after["result"]["headline"], before["result"]["headline"])
        self.assertIn("rereview", {s["kind"] for s in after["stages"]})
        self.assertEqual(after["tokens"], before["tokens"] + 10_000)
        self.assertEqual(state["history"][0]["level"], 4)
        state = self.deep(3)
        self.assertTrue(pipeline.has_more(state))
        self.assertEqual(pipeline.can_deepen(state, 4), "")
        self.assertFalse(server.view(state)["nothing_more"])

    # R20
    def test_adjacent_fields_are_dropped_with_reasons(self):
        state = self.deep(3)
        res = pipeline.result(state)
        core = {c["name"] for c in res["core"]}
        dropped = {d["name"]: d["reason"] for d in res["dropped"]}
        self.assertNotIn("메디콜 예약", core, "검토가 핵심으로 골라도 제외할 것이면 뺀다")
        self.assertEqual(set(dropped), {"VoiceMate", "들림 보청 앱", "메디콜 예약"})
        self.assertTrue(all(dropped.values()))
        self.assertEqual([o["name"] for o in res["others"]], ["Zeta 가족 알림"])
        text, schema = prompts.intent(state)
        self.assertIn("인접 분야", text)
        self.assertNotIn("인접 분야", prompts.intent({**state, "mode": "shallow"})[0])
        extract = prompts.deep_extract(state, {"title": "t", "goal": "g"}, [])[1]
        self.assertIn("excluded", extract["properties"]["items"]["items"]["properties"]["relevance"]["enum"])
        self.assertIn("excluded", prompts.deep_review(state, 1, [], [], {}, [], pipeline.LEVELS[3])[1]["properties"])

    def test_post_core_stop_honors_core_comparison_exclusions(self):
        state = self.deep(1)
        # Simulate core comparison dropping both a core item and a related item, then stopping before report
        found = pipeline.findings(state)
        cores = pipeline.core_groups(state, found)
        others = pipeline.other_groups(state, found, cores)
        drop_core = cores[-1]
        drop_other = others[0]
        state["steps"]["core"]["items"] = [i for i in state["steps"]["core"]["items"] if i["id"] != drop_core["id"]]
        state["steps"]["core"]["dropped"] = [
            {"id": drop_core["id"], "reason": "기기 감지 중심이라 제외"},
            {"id": drop_other["id"], "reason": "목적이 일부만 겹치고 제외 방식 중심"},
        ]
        for k in list(state["steps"]):
            if k in ("report", "verified") or k.startswith("verify:"):
                state["steps"].pop(k)
        res = pipeline.result(state)
        kept_names = {x["name"] for x in res["core"] + res["others"]}
        dropped = {x["name"]: x["reason"] for x in res["dropped"]}
        self.assertNotIn(drop_core["name"], kept_names)
        self.assertNotIn(drop_other["name"], kept_names)
        self.assertIn(drop_core["name"], dropped)
        self.assertIn(drop_other["name"], dropped)
        self.assertIn("facts", res)

    def test_final_round_duplicate_review_log_agrees_with_exhausted_result(self):
        state = store.create(base.CLEAR, "deep", 10_000_000, None, 1)
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        state["phase"] = "research"
        # Level 1 finishes after 1 round; make review:1 propose only an already-searched direction
        orig_ask = runner.ask

        def fake_ask(key, request, label, search=False):
            out = orig_ask(key, request, label, search=search)
            if key == "review:1":
                first = state["steps"]["dirs:1"]["directions"][0]
                out["next_directions"] = [dict(first)]
            return out

        runner.ask = fake_ask
        runner.run(runner.research)
        self.assertEqual(state["status"], "done", state["stop"])
        self.assertEqual(pipeline.result(state)["search_end"], "exhausted")
        logs = "\n".join(row["text"] for row in state["log"])
        self.assertIn("추가로 찾아볼 새 방향이 없어", logs)
        self.assertNotIn("더 높은 레벨에서 더 찾을 수 있습니다", logs)

    # R21
    def test_stage_usage_matches_total_for_each_provider(self):
        for settings in (None, AUTO["codex"], AUTO["antigravity"]):
            for mode in ("shallow", "deep"):
                with self.subTest(settings=settings, mode=mode):
                    state = store.create(base.CLEAR, mode, 10_000_000, settings, 2)
                    (base.BASE / "log").write_text("")
                    base.fault(**{"intent#1": "malformed"}) if mode == "shallow" else base.fault()
                    runner = pipeline.Runner(state)
                    runner.run(runner.understand)
                    state["phase"] = "research"
                    runner.run(runner.research)
                    view = server.view(store.load(state["id"]))
                    self.assertEqual(sum(r["tokens"] for r in view["stages"]), view["tokens"])
                    self.assertEqual(sum(r["calls"] for r in view["stages"]), view["calls"])
                    self.assertTrue(all(r["model"] and r["tokens"] == r["measured"] + r["estimated"] for r in view["stages"]))
                    if mode == "shallow":
                        self.assertEqual(view["stages"][0]["calls"], 2, "재시도도 그 단계의 호출로 센다")
        state = store.create(base.CLEAR, "shallow", 10_000_000, AUTO["codex"])
        with mock.patch.dict(os.environ, FAKE_TOKENS="12345"):
            runner = pipeline.Runner(state)
            runner.run(runner.understand)
            state["phase"] = "research"
            base.fault(s_judge="unmetered")
            runner.run(runner.research)
        rows = {r["kind"]: r for r in server.view(state)["stages"]}
        self.assertGreater(rows["s_judge"]["estimated"], 0, "집계되지 않은 호출은 추정으로 구분한다")
        self.assertEqual(sum(r["tokens"] for r in rows.values()), server.view(state)["tokens"])

    # R22
    def test_duplicate_queries_and_directions_are_skipped(self):
        state = self.deep(3)
        dirs2, dirs3 = state["steps"]["dirs:2"], state["steps"]["dirs:3"]
        self.assertEqual(dirs2["directions"][0]["queries"], ["open source elder check-in"])
        self.assertEqual(dirs2["skipped_queries"], 1)
        self.assertEqual([d["title"] for d in dirs3["skipped"]], ["국내 서비스 재확인"])
        self.assertEqual(pipeline.skipped_searches(state), 3)
        self.assertEqual(server.view(state)["skipped_searches"], 3)
        run = [pipeline.qkey(q) for q in pipeline.executed_queries(state)]
        self.assertEqual(len(run), len(set(run)), "실행한 검색어가 겹치지 않는다")
        prompt = prompts.deep_search(state, dirs3["directions"][0], [], pipeline.executed_queries(state), pipeline.LEVELS[3])[0]
        self.assertIn("부모님 안부 전화 서비스", prompt.split("이미 실행한 검색어")[1])
        (base.BASE / "log").write_text("")
        base.fault(**{"search#5": "repeat"})
        state = self.deep(3)
        self.assertEqual(server.view(state)["repeated_searches"], 1, "AI가 되풀이한 검색은 따로 센다")
        self.assertEqual(sum(p["url"] == "https://alpha.example/" for p in state["pages"].values()), 1)
        # Paraphrased direction goal with different title is skipped, while distinct numeric/scope directions stay
        dummy = {"steps": {"dirs:1": {"directions": [
            {"title": "전화 돌봄 영역 1", "goal": "지역 1의 전화 돌봄 비교", "queries": ["care 1 evidence 1"]},
            {"title": "국내 가격 조사", "goal": "한국 안부 전화 서비스 가격과 요금제 비교", "queries": ["kr price"]},
        ]}}}
        raw = [
            {"title": "1번 지역 안부 서비스 다시 보기 30", "goal": "첫 번째 지역에서 안부 전화 서비스들을 서로 대조",
             "queries": ["care 30 evidence 1"]},
            {"title": "전화 돌봄 영역 30", "goal": "지역 30의 전화 돌봄 비교", "queries": ["care 30 evidence 1"]},
            {"title": "해외 가격 조사", "goal": "영어권 안부 전화 서비스 가격과 요금제 비교", "queries": ["en price"]},
        ]
        kept, skipped, count = pipeline.dedup_directions(dummy, 2, raw)
        self.assertEqual([d["title"] for d in skipped], ["1번 지역 안부 서비스 다시 보기 30"])
        self.assertEqual([d["title"] for d in kept], ["전화 돌봄 영역 30", "해외 가격 조사"])
        self.assertEqual(kept[0]["queries"], ["care 30 evidence 1"], "건너뛴 방향의 검색어가 뒤의 새 방향을 막지 않는다")
        self.assertEqual(count, 1)
        # R9/R22: distinct year or region scope in title is kept even with an identical goal; same year is still skipped
        same_goal = "국내 독거노인 정기 안부전화 민간 사업자 보급 현황 확인"
        scoped_dummy = {"steps": {"dirs:1": {"directions": [
            {"title": "국내 민간 안부전화 보급 조사 (2024)", "goal": same_goal, "queries": ["2024 보급 현황"]},
            {"title": "국내 요금제 비교", "goal": "월 요금제와 수익 구조 확인", "queries": ["국내 요금제"]},
        ]}}}
        scoped_raw = [
            {"title": "국내 민간 안부전화 보급 조사 (2025)", "goal": same_goal, "queries": ["2025 보급 현황"]},
            {"title": "안부전화 보급 현황 다시 보기 (2024)", "goal": same_goal, "queries": ["2024 보급 재확인"]},
            {"title": "미국 요금제 비교", "goal": "월 요금제와 수익 구조 확인", "queries": ["us pricing"]},
        ]
        kept2, skipped2, count2 = pipeline.dedup_directions(scoped_dummy, 2, scoped_raw)
        self.assertEqual([d["title"] for d in kept2], ["국내 민간 안부전화 보급 조사 (2025)", "미국 요금제 비교"])
        self.assertEqual([d["title"] for d in skipped2], ["안부전화 보급 현황 다시 보기 (2024)"])
        self.assertEqual(count2, 1)

    # R24
    def test_auto_models_per_stage_and_block_when_missing(self):
        expect = {"codex": ("gpt-6.2-sol", "gpt-6.3-astra"), "antigravity": ("gemini-4-carbon", "gemini-4-neon")}
        for provider, (fast, smart) in expect.items():
            with self.subTest(provider=provider):
                TRACE.write_text("")
                (base.BASE / "log").write_text("")
                shallow = store.create(base.CLEAR, "shallow", 10_000_000, AUTO[provider])
                for state in (shallow, None):
                    if state is None:
                        state = store.create(base.CLEAR, "deep", 10_000_000, AUTO[provider], 2)
                    runner = pipeline.Runner(state)
                    runner.run(runner.understand)
                    state["phase"] = "research"
                    runner.run(runner.research)
                    self.assertEqual(state["status"], "done", state["stop"])
                for kind, (prov, args, _) in zip(base.calls(), self.traces(), strict=True):
                    self.assertEqual(prov, provider)
                    _, role, effort = pipeline.STAGES[kind]
                    model = smart if role == ai.SMART else fast
                    if provider == "codex":
                        got = (args[args.index("-m") + 1], next(a for a in args if a.startswith("model_reasoning_effort")))
                        self.assertEqual(got, (model, f'model_reasoning_effort="{effort}"'), kind)
                    else:
                        self.assertEqual((args[args.index("--model") + 1], args[args.index("--effort") + 1]), (f"{model}-{effort}", effort), kind)
                self.assertEqual(set(ai.auto_plan(provider)), {(ai.FAST, fast, "low"), (ai.FAST, fast, "medium"), (ai.SMART, smart, "medium")})
                (base.BASE / "log").write_text("")
                base.fault(**{provider: "nostrong"})
                with self.assertRaises(ai.Blocked) as caught:
                    ai.validate(AUTO[provider])
                self.assertIn(smart, str(caught.exception))
                state = store.create(base.CLEAR, "shallow", 10_000_000, AUTO[provider])
                runner = pipeline.Runner(state)
                runner.run(runner.understand)
                self.assertEqual((state["stop"]["reason"], base.calls()), ("error", []), "다른 모델로 바꿔 쓰지 않는다")
                base.fault()
        self.assertEqual(ai.normalize({"provider": "claude", "model": "auto", "effort": ""}), ai.LEGACY)
        with self.assertRaises(ai.Blocked):
            ai.validate({"provider": "codex", "model": "auto", "effort": "low"})


class OldData(base.Case):
    """R16: genuine files written by the previous versions (fixtures generated from the pre-level code)."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, IDEA_RESEARCHER_CODEX=FAKE + " codex", IDEA_RESEARCHER_ANTIGRAVITY=FAKE + " antigravity",
                              FAKE_TRACE=str(TRACE))
        env.start()
        self.addCleanup(env.stop)
        TRACE.write_text("")
        self.index = json.loads((base.HERE / "fixtures" / "old" / "index.json").read_text())
        for rid in self.index.values():
            shutil.rmtree(store.ROOT / rid, ignore_errors=True)
            shutil.copytree(base.HERE / "fixtures" / "old" / rid, store.ROOT / rid)
        self.addCleanup(lambda: [shutil.rmtree(store.ROOT / r, ignore_errors=True) for r in self.index.values()])

    def raw(self, name):
        return json.loads((store.ROOT / self.index[name] / "research.json").read_text())

    def test_old_results_open_unchanged_and_resume(self):
        files = {n: (store.ROOT / rid / "research.json").read_bytes() for n, rid in self.index.items()}
        for name, rid in self.index.items():
            raw, view = self.raw(name), server.view(store.load(rid))
            self.assertEqual(view["settings"], raw.get("settings", ai.LEGACY))
            self.assertEqual((view["usage"], view["budget"], view["calls"]), (raw["usage"], raw["budget"], raw["calls"]))
            self.assertEqual(view["sources"], [{"url": p["url"], "title": p["title"]} for p in raw["pages"].values() if p["ok"]])
            self.assertIsNone(view["stages"], "예전 조사는 단계별 기록이 없다고 표시한다")
            if raw["mode"] == "deep":
                self.assertEqual(view["level"], 5)
                if raw["status"] == "done":
                    self.assertEqual(view["result"]["search_end"], "converged")
                    self.assertEqual(len(view["result"]["core"]), 3)
                    self.assertEqual(view["result"]["dropped"], [])
            elif raw["status"] == "done":
                names = [c["name"] for c in view["result"]["candidates"]]
                self.assertEqual(names, ["Kuma", "Saas"], "예전 shallow는 유료 서비스 후보도 그대로 보여준다")
                self.assertEqual(view["result"]["candidates"][1]["price"]["text"], "유료는 월 7달러부터입니다.")
        # 새 조사를 해도 예전 파일은 그대로
        state = store.create(base.CLEAR, "shallow", 10_000_000, AUTO["codex"])
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        runner.run(runner.research)
        self.assertEqual(files, {n: (store.ROOT / rid / "research.json").read_bytes() for n, rid in self.index.items()})
        # 멈춘 조사는 저장된 설정(없으면 기존 Claude 방식)으로 끝난 곳부터
        for name, settings, rest in (("v1_deep_stopped", ai.LEGACY, ["report", "verify"]),
                                     ("v2_deep_stopped", self.raw("v2_deep_stopped")["settings"], ["verify"]),
                                     ("v1_shallow_stopped", ai.LEGACY, ["s_judge"]),
                                     ("v2_shallow_stopped", self.raw("v2_shallow_stopped")["settings"], ["s_judge"])):
            with self.subTest(name):
                TRACE.write_text("")
                (base.BASE / "log").write_text("")
                state = store.load(self.index[name])
                tokens = ai.tokens(state["usage"], state["settings"]["provider"])
                runner = pipeline.Runner(state)
                runner.run(runner.research)
                self.assertEqual(state["status"], "done", state["stop"])
                self.assertEqual(base.calls(), rest)
                self.assertEqual({t[0] for t in self.traces()}, {settings["provider"]})
                view = server.view(state)
                self.assertEqual(view["stages"][-1]["label"], "업데이트 전(단계별 기록 없음)")
                self.assertEqual(view["stages"][-1]["tokens"], tokens)
                self.assertEqual(sum(r["tokens"] for r in view["stages"]), view["tokens"])
                if state["mode"] == "deep":
                    self.assertEqual(state["level"], 5)

    traces = Levels.traces


class Headless(base.Case):
    """R23: one command, no screen, no questions; result file and exit codes."""

    def run_cli(self, *args):
        out = base.BASE / "cli-out.json"
        out.unlink(missing_ok=True)
        proc = subprocess.run([sys.executable, "-m", "idea_researcher", "run", *args, "--out", str(out)],
                              cwd=base.HERE.parent, capture_output=True, text=True, timeout=120)
        return proc.returncode, json.loads(out.read_text())

    def test_cli_runs_without_questions_and_reports(self):
        code, data = self.run_cli("--mode", "shallow", "--idea", "[모호] 웹사이트 감시")
        self.assertEqual((code, data["status"], data["format"]), (0, "done", cli.FORMAT))
        self.assertTrue(data["summary"].startswith("[기능 대체 조사 요약]"))
        self.assertEqual(data["result"]["verdict"], "use_as_is")
        self.assertTrue(data["sources"] and data["usage"]["stages"])
        self.assertEqual(sum(s["tokens"] for s in data["usage"]["stages"]), data["usage"]["tokens"])
        self.assertEqual(store.load(data["id"])["questions"], [], "질문 단계 없이 끝까지 간다")
        intent = {"purpose": "넘겨받은 목적", "find": ["안부 전화"], "exclude": ["병원 예약"]}
        (base.BASE / "log").write_text("")
        code, data = self.run_cli("--mode", "deep", "--level", "1", "--idea", base.CLEAR, "--intent", json.dumps(intent, ensure_ascii=False))
        self.assertEqual((code, data["level"], data["intent"]), (0, 1, intent))
        self.assertNotIn("intent", base.calls(), "의도를 넘기면 의도 파악을 하지 않는다")
        self.assertTrue(data["result"]["has_report"] and data["summary"])
        for keys in ("id", "idea", "mode", "settings", "status", "stop", "remaining", "intent", "result", "sources", "usage"):
            self.assertIn(keys, data)
        base.fault(report="limit")
        code, data = self.run_cli("--mode", "deep", "--level", "1", "--idea", base.CLEAR)
        self.assertEqual((code, data["status"], data["stop"]["reason"]), (3, "stopped", "limit"))
        self.assertIn("보고서 작성", data["remaining"])
        base.fault()
        rid = data["id"]
        code, data = self.run_cli("--mode", "deep", "--level", "2", "--idea", base.CLEAR, "--budget", "100000")
        self.assertEqual((code, data["stop"]["reason"]), (4, "budget"))
        code, data = self.run_cli("--mode", "shallow", "--idea", "x", "--provider", "codex", "--model", "nope")
        self.assertEqual((code, data["stop"]["reason"], data["id"]), (2, "blocked", None))
        # 같은 조사를 화면 쪽(서버 API)에서 열고 이어서 끝낸다
        app = base.Server()
        app.launch()
        try:
            self.assertIn(rid, [r["id"] for r in app.call("/api/researches")[1]])
            self.assertEqual(app.call(f"/api/researches/{rid}/resume", {})[0], 200)
            self.assertEqual(app.wait(rid, "done", "stopped")["status"], "done")
        finally:
            app.quit()

    def test_locked_research_is_not_taken_twice(self):
        state = self.make("shallow")
        state["status"] = "running"
        store.save(state)
        store._lock(state["id"]).write_text(str(os.getppid()))  # 살아 있는 다른 프로세스가 맡고 있음
        try:
            app = base.Server()
            app.launch()
            try:
                self.assertEqual(app.call(f"/api/researches/{state['id']}")[1]["status"], "running", "진행 중인 명령 실행을 멈춤으로 바꾸지 않는다")
            finally:
                app.quit()
            code = subprocess.run([sys.executable, "-m", "idea_researcher", "run", "--resume", state["id"]],
                                  cwd=base.HERE.parent, capture_output=True, timeout=60).returncode
            self.assertEqual(code, 2)
        finally:
            store._lock(state["id"]).unlink()

    def test_lock_left_behind_with_a_reused_process_number_is_ignored(self):
        state = self.make("shallow")
        rid, other = state["id"], os.getppid()  # 살아 있는 다른 프로세스 번호
        self.assertTrue(store.claim(rid))
        self.assertEqual(store._lock(rid).read_text(), f"{os.getpid()} {store._started(os.getpid())}", "시작 시각을 함께 적는다")
        store.release(rid)
        self.assertFalse(store._lock(rid).exists())
        store._lock(rid).write_text(f"{other} {store._started(other)}")
        self.assertTrue(store.locked_elsewhere(rid), "잠금을 건 프로세스가 살아 있으면 맡지 않는다")
        store._lock(rid).write_text(f"{other} 1")  # WSL을 다시 켜서 같은 번호를 다른 프로세스가 쓰는 경우
        self.assertFalse(store.locked_elsewhere(rid), "시작 시각이 다르면 남은 잠금으로 본다")
        self.assertTrue(store.claim(rid))
        store.release(rid)

    def test_bad_input_still_writes_blocked_result(self):
        bad = base.BASE / "bad-idea.txt"
        bad.write_bytes(b"\xff\xfe\x00bad")
        for args in (["--mode", "shallow", "--idea-file", str(base.BASE / "missing.txt")],
                     ["--mode", "shallow", "--idea-file", str(bad)],
                     ["--mode", "deep", "--level", "6", "--idea", base.CLEAR],
                     ["--mode", "deep", "--budget", "abc", "--idea", base.CLEAR]):
            with self.subTest(args=args):
                code, data = self.run_cli(*args)
                self.assertEqual((code, data["status"], data["stop"]["reason"], data["id"]), (2, "stopped", "blocked", None))
                self.assertTrue(data["stop"]["message"])
        self.assertEqual(base.calls(), [], "잘못된 입력이면 조사 요청을 보내지 않는다")

    def test_research_left_running_by_a_killed_process_can_be_continued(self):
        dead = int(subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True).stdout)
        state = self.make("shallow")
        rid = state["id"]
        state["status"] = "running"
        store.save(state)
        store._lock(rid).write_text(str(dead))  # 명령이 강제로 끝나 잠금과 '진행 중'만 남았다
        code, data = self.run_cli("--resume", rid)
        self.assertEqual((code, data["status"]), (0, "done"), "명령으로 바로 이어서 할 수 있다")
        app = base.Server()
        app.launch()  # 서버가 켜진 뒤에 명령이 강제로 끝난 경우
        try:
            state = store.load(rid)
            state["status"] = "running"
            store.save(state)
            store._lock(rid).write_text(str(dead))
            seen = app.call(f"/api/researches/{rid}")[1]
            self.assertEqual((seen["status"], seen["stop"]["reason"]), ("stopped", "shutdown"), "서버가 켜진 채로도 멈춤으로 보인다")
            self.assertIn("중간에 끝나", seen["stop"]["message"])
            self.assertEqual(app.call(f"/api/researches/{rid}/resume", {})[0], 200)
            self.assertEqual(app.wait(rid, "done", "stopped")["status"], "done")
            # 살아 있는 명령이 진행 중이면 화면의 멈추기는 그 사실을 알려 준다
            state = store.load(rid)
            state["status"] = "running"
            store.save(state)
            store._lock(rid).write_text(str(os.getppid()))
            code, body = app.call(f"/api/researches/{rid}/stop", {})
            self.assertEqual(code, 409)
            self.assertIn("명령 한 줄 실행에서 진행 중", body["error"])
            self.assertEqual(app.call(f"/api/researches/{rid}")[1]["status"], "running")
        finally:
            app.quit()
            store._lock(rid).unlink(missing_ok=True)


if __name__ == "__main__":
    import unittest
    unittest.main()
