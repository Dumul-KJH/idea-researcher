"""Offline subscription protocol, configuration and resume tests."""
import json
import os
import signal
import sys
import time
from unittest import mock

import test_all as base
from idea_researcher import ai, pipeline, server, store

MODELS = [
    dict(provider="claude", model="claude-opus-5", effort="high"),
    dict(provider="codex", model="gpt-6-astra", effort="medium"),
    dict(provider="antigravity", model="gemini-4-neon", effort="medium"),
]
TRACE = base.BASE / "trace.jsonl"


class Providers(base.Case):
    def setUp(self):
        super().setUp()
        fake = f"{sys.executable} {base.HERE / 'fake_claude.py'}"
        env = mock.patch.dict(os.environ, IDEA_RESEARCHER_CODEX=fake + " codex",
                              IDEA_RESEARCHER_ANTIGRAVITY=fake + " antigravity",
                              FAKE_TRACE=str(TRACE), ANTHROPIC_API_KEY="x", OPENAI_API_KEY="x", GEMINI_API_KEY="x")
        env.start()
        self.addCleanup(env.stop)
        self.reset()

    def reset(self):
        TRACE.write_text("")
        (base.BASE / "log").write_text("")
        base.fault()

    def assert_trace(self, settings):
        actual = []
        for line in TRACE.read_text().splitlines():
            provider, args, keys = json.loads(line)
            self.assertFalse(keys)
            self.assertEqual(provider, settings["provider"])
            if "--json-schema" not in args and "--output-schema" not in args:
                continue
            model, effort = settings["model"], settings["effort"]
            if settings == ai.LEGACY:
                actual.append((args[args.index("--model")+1], args[args.index("--effort")+1]))
                continue
            if provider == "codex":
                self.assertEqual(args[args.index("-m")+1], model)
                self.assertIn(f'model_reasoning_effort="{effort}"', args)
                self.assertIn('forced_login_method="chatgpt"', args)
                self.assertIn("--ignore-user-config", args)
            else:
                if provider == "antigravity":
                    model += "-" + effort
                    self.assertEqual(json.loads(args[args.index("--settings")+1]), {"useG1Credits": False})
                self.assertEqual(args[args.index("--model")+1], model)
                self.assertEqual(args[args.index("--effort")+1], effort)
        if settings == ai.LEGACY:
            for kind, pair in zip(base.calls(), actual, strict=True):
                model = "opus" if kind in ("plan", "review", "report", "core") else "sonnet"
                level = "low" if kind in ("search", "extract", "s_search") else "medium"
                self.assertEqual(pair, (model, level))

    def test_all_stages_retries_and_usage(self):
        for settings in MODELS + [ai.LEGACY]:
            with self.subTest(settings=settings):
                self.reset()
                base.fault(**{"intent#1": "malformed"})
                for mode in ("shallow", "deep"):
                    state = store.create("[모호][모순] 재고 관리", mode, store.DEFAULT_BUDGET, settings)
                    runner = pipeline.Runner(state)
                    runner.run(runner.understand)
                    self.assertEqual(len(state["questions"]), 2, state["stop"])
                    state["answers"] = [dict(question="대상", answer="가게 직원")]
                    runner.run(runner.understand)
                    self.assertFalse(state["questions"])
                    runner.run(runner.research)
                    saved = server.view(store.load(state["id"]))
                    self.assertEqual(saved["settings"], settings)
                    self.assertEqual(saved["status"], "done", saved["stop"])
                    self.assertEqual(saved["tokens"], saved["calls"] * 10000)
                    self.assertGreater(saved["searches"], 0)
                    self.assertTrue(saved["sources"])
                self.assertEqual(base.calls().count("intent"), 5)
                self.assertTrue({"s_fix", "verify", "review", "report", "extract"} <= set(base.calls()))
                self.assert_trace(settings)

    def test_subscription_only_before_any_request(self):
        for settings in MODELS:
            provider = settings["provider"]
            self.reset()
            for problem in ("paid", "unknown", "api", "logout", "offline", "quota", "badlist"):
                with self.subTest(provider=provider, problem=problem):
                    base.fault(**{provider: problem})
                    with self.assertRaises(ai.AIError):
                        ai.run("test", {}, "", settings=settings)
                    self.assertEqual(base.calls(), [])
            self.assert_trace(settings)
            with mock.patch.dict(os.environ, {"IDEA_RESEARCHER_" + provider.upper(): "/missing/cli"}):
                self.assertEqual(ai.probe(provider)["status"], "missing")
            base.fault(**{provider: "logout"})
            self.assertEqual(ai.probe(provider)["status"], "login")
            base.fault()
            info = ai.validate(settings)
            with self.assertRaises(ai.Blocked):
                ai.validate(dict(settings, effort="bogus"), info)
            if provider == "claude":
                ai.validate(dict(settings, model="claude-haiku-4-5", effort=""), info)
            if provider == "antigravity":
                with self.assertRaises(ai.Blocked):
                    ai.validate(dict(settings, model="gemini-pro-orchestrator", effort=""), info)

    def test_unavailable_search_and_unmetered_answer(self):
        for settings in MODELS:
            self.reset()
            state = store.create(base.CLEAR, "shallow", store.DEFAULT_BUDGET, settings)
            runner = pipeline.Runner(state)
            runner.run(runner.understand)
            base.fault(**{settings["provider"]: "removed"})
            runner.run(runner.research)
            self.assertEqual(state["stop"]["reason"], "error")
            self.assertEqual(base.calls(), ["intent"])
            for problem in ("nosearch", "unmetered", "limit"):
                base.fault(s_search=problem)
                runner.run(runner.research)
                self.assertEqual(state["stop"]["reason"], "limit" if problem == "limit" else "error")
                self.assertNotIn("s_search", state["steps"])
            self.assertEqual(base.calls().count("s_search"), 3)
            self.assertGreater(state["usage"]["estimated"], 0)
            base.fault()
            runner.run(runner.research)
            self.assertEqual(state["status"], "done")
            self.assert_trace(settings)

    def test_interrupt_even_if_parent_ignores_sigint(self):
        app = base.Server()
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            app.launch()
        finally:
            signal.signal(signal.SIGINT, previous)
        try:
            base.fault(intent="hang")
            rid = app.call("/api/researches", dict(idea=base.CLEAR, mode="deep", settings=MODELS[1]))[1]["id"]
            for _ in range(100):
                if base.calls():
                    break
                time.sleep(.05)
            self.assertEqual(base.calls(), ["intent"])
            app.process.send_signal(signal.SIGINT)
            self.assertEqual(app.process.wait(5), 0)
            self.assertEqual(store.load(rid)["stop"]["reason"], "shutdown")
        finally:
            if app.process.poll() is None:
                app.process.kill()
                app.process.wait()
            app.process.stdout.close()

    def test_retry_cannot_exceed_remaining_budget(self):
        with mock.patch.dict(os.environ, FAKE_TOKENS="65000"):
            for settings in MODELS:
                self.reset()
                state = store.create(base.CLEAR, "deep", 100000, settings)
                base.fault(**{"intent#1": "malformed"})
                runner = pipeline.Runner(state)
                runner.run(runner.understand)
                self.assertEqual(state["stop"]["reason"], "budget")
                self.assertEqual(base.calls(), ["intent"])
                self.assertEqual(server.view(state)["tokens"], 65000)

    def test_restart_after_budget_stop_cancel_and_limit(self):
        for settings in MODELS:
            self.reset()
            app = base.Server()
            app.launch()
            try:
                body = dict(settings=settings, idea=base.CLEAR, mode="deep", budget=100000)
                self.assertEqual(app.call("/api/researches", dict(body, settings=dict(settings, effort="wrong")))[0], 400)
                rid = app.call("/api/researches", body)[1]["id"]
                url = "/api/researches/" + rid
                ready = app.wait(rid, "intent_ready")
                app.call(url + "/start", {"intent": ready["intent"]})
                stopped = app.wait(rid, "stopped")
                self.assertEqual(stopped["stop"]["reason"], "budget")
                base.fault(search="hang")
                app.call(url + "/resume", {"budget": store.DEFAULT_BUDGET})
                for _ in range(100):
                    if "search" in base.calls():
                        break
                    time.sleep(.05)
                self.assertIn("search", base.calls())
                app.call(url + "/stop", {})
                self.assertEqual(app.wait(rid, "stopped")["stop"]["reason"], "user")
                base.fault(report="limit")
                app.call(url + "/resume", {})
                limited = app.wait(rid, "stopped", "done")
                self.assertEqual(limited["stop"]["reason"], "limit")
                self.assertTrue(limited["remaining"] and limited["result"]["core"])
                self.assertGreater(limited["tokens"], stopped["tokens"])
                app.quit()
                base.fault()
                app.launch()
                app.call(url + "/resume", {"settings": {"provider":"wrong"}})
                done = app.wait(rid, "done", "stopped")
                self.assertEqual(done["settings"], settings)
                self.assertEqual(done["status"], "done", done["stop"])
                self.assertGreater(done["tokens"], limited["tokens"])
                self.assertEqual(base.calls().count("core"), 1)
                self.assertEqual(base.calls().count("plan"), 1)
                self.assert_trace(settings)
            finally:
                app.quit()

    def test_legacy_completed_and_stopped_are_independent(self):
        for finished in (True, False):
            old = self.make("shallow", budget=345678)
            if not finished:
                base.fault(s_judge="limit")
            self.go(old)
            old.pop("settings")
            store.save(old)
            path = store.ROOT / old["id"] / "research.json"
            before = path.read_bytes()
            view = server.view(store.load(old["id"]))
            self.assertEqual(view["settings"], ai.LEGACY)
            self.assertEqual(view["usage"], old["usage"])
            self.assertEqual(view["budget"], 345678)
            self.assertTrue(view["sources"])
            self.assertEqual(view["result"], pipeline.result(old))
            base.fault()
            other = store.create(base.CLEAR, "shallow", store.DEFAULT_BUDGET, MODELS[1])
            runner = pipeline.Runner(other)
            runner.run(runner.understand)
            runner.run(runner.research)
            self.assertEqual(other["status"], "done")
            self.assertEqual(path.read_bytes(), before)
            if not finished:
                self.reset()
                resumed = self.go(store.load(old["id"]))
                self.assertEqual(resumed["status"], "done")
                self.assertEqual(base.calls(), ["s_judge"])
                self.assert_trace(ai.LEGACY)

    def test_env_allowlist_and_agy_guards(self):
        with mock.patch.dict(os.environ, CODEX_SQLITE_HOME="/tmp/codex-db",
                             OPENAI_BASE_URL="https://evil.example", ANTHROPIC_BASE_URL="https://evil.example"):
            env = ai._env()
            self.assertEqual(env.get("CODEX_SQLITE_HOME"), "/tmp/codex-db")
            for forbidden in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                              "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
                self.assertNotIn(forbidden, env)
        info = ai.probe("antigravity")
        carbon = next(m for m in info["models"] if m["id"] == "gemini-4-carbon")
        self.assertEqual(carbon["efforts"], ["low", "medium", "high"])
        base.fault(intent="noinit")
        with self.assertRaises(ai.Unavailable):
            ai.run("test", {"type": "object", "properties": {"questions": {"type": "array"}}}, "", settings=MODELS[2])

    def test_final_deep_step_over_budget_still_completes(self):
        state = store.create(base.CLEAR, "deep", 200_000, MODELS[1])
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        runner.expected = dict.fromkeys(runner.expected, 10_000)
        # First finish up to report, then leave budget tight so verify runs (pre-check passes) and exceeds budget slightly.
        base.fault(verify="limit")
        runner.run(runner.research)
        self.assertEqual(state["status"], "stopped")
        self.assertIn("report", state["steps"])
        self.assertNotIn("verified", state["steps"])
        used = ai.tokens(state["usage"], "codex")
        state["budget"] = used + 10_000
        base.fault()
        with mock.patch.dict(os.environ, FAKE_TOKENS="25000"):
            runner = pipeline.Runner(state)
            runner.expected = dict.fromkeys(runner.expected, 10_000)
            runner.run(runner.research)
        self.assertEqual(state["status"], "done", state["stop"])
        self.assertEqual(pipeline.remaining(state), [])
        self.assertGreater(ai.tokens(state["usage"], "codex"), state["budget"])

    def test_provider_isolation_via_api(self):
        app = base.Server()
        app.launch()
        try:
            base.fault(claude="logout", codex="badlist")
            self.assertEqual(app.call("/api/providers/claude")[1]["status"], "login")
            self.assertEqual(app.call("/api/providers/codex")[1]["status"], "failed")
            agy = app.call("/api/providers/antigravity")[1]
            self.assertEqual(agy["status"], "ready")
            code, created = app.call("/api/researches", dict(idea=base.CLEAR, mode="shallow", settings=MODELS[2]))
            self.assertEqual(code, 201)
            ready = app.wait(created["id"], "intent_ready")
            self.assertEqual(ready["settings"], MODELS[2])
        finally:
            app.quit()

    def test_partial_vs_all_search_failure(self):
        schema = {"type": "object", "properties": {"candidates": {"type": "array"}}, "required": ["candidates"]}
        for settings in MODELS:
            with self.subTest(settings=settings):
                self.reset()
                base.fault(s_search="partial_search_error")
                res = ai.run(base.CLEAR, schema, "", search=True, settings=settings)
                self.assertEqual(res.queries, ["대역 검색어"])
                base.fault(s_search="all_search_error")
                with self.assertRaises(ai.Unavailable):
                    ai.run(base.CLEAR, schema, "", search=True, settings=settings)

    def test_noisy_metadata_corrupt_settings_and_stale_or_low_budget_start(self):
        for provider in ("claude", "codex"):
            base.fault(**{provider: "noisy"})
            self.assertEqual(ai.probe(provider)["status"], "ready")
        base.fault()
        # Partial/corrupt settings in stored research.json falls back cleanly to LEGACY
        for bad_settings in (None, {}, {"provider": "claude"}, {"provider": "claude", "model": 123, "effort": ""}):
            st = store.create(base.CLEAR, "shallow", store.DEFAULT_BUDGET)
            st["settings"] = bad_settings
            store.save(st)
            loaded = store.load(st["id"])
            self.assertEqual(loaded["settings"], ai.LEGACY)
            self.assertEqual(server.view(loaded)["settings"], ai.LEGACY)
        # Stale flag on blocked create vs normal validation error; start rejects deep budget <= spent
        with mock.patch.dict(os.environ, FAKE_TOKENS="120000"):
            app = base.Server()
            app.launch()
            try:
                code, err = app.call("/api/researches", dict(idea="   ", mode="shallow", settings=MODELS[1]))
                self.assertEqual(code, 400)
                self.assertFalse(err.get("stale"))
                base.fault(codex="logout")
                code, err = app.call("/api/researches", dict(idea=base.CLEAR, mode="shallow", settings=MODELS[1]))
                self.assertEqual(code, 400)
                self.assertTrue(err.get("stale"))
                base.fault()
                rid = app.call("/api/researches", dict(idea=base.CLEAR, mode="deep", budget=500_000, settings=MODELS[1]))[1]["id"]
                ready = app.wait(rid, "intent_ready")
                self.assertEqual(ready["tokens"], 120_000)
                code, err = app.call(f"/api/researches/{rid}/start", dict(intent=ready["intent"], budget=100_000))
                self.assertEqual(code, 400)
                self.assertIn("이미", err["error"])
                still = app.call(f"/api/researches/{rid}")[1]
                self.assertEqual((still["status"], still["phase"]), ("intent_ready", "intent"))
            finally:
                app.quit()
