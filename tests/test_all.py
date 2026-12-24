"""로그인이나 인터넷 없이 도는 시험. 실행: python3 -m unittest discover -s tests"""
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
TEMP = tempfile.TemporaryDirectory()
BASE = Path(TEMP.name)
os.environ.update(IDEA_RESEARCHER_CLAUDE=f"{sys.executable} {HERE / 'fake_claude.py'}", IDEA_RESEARCHER_WEB=str(HERE / "web.json"),
                  IDEA_RESEARCHER_DATA=str(BASE / "data"), FAKE_LOG=str(BASE / "log"), FAKE_FAULT=str(BASE / "fault"))

from idea_researcher import ai, pipeline, store, web  # noqa: E402

CLEAR = "혼자 사는 부모님께 매일 아침 안부 전화를 걸고, 안 받으시면 가족에게 알려주는 서비스"


def fault(**kinds):
    (BASE / "fault").write_text(json.dumps(kinds))


def calls():
    log = BASE / "log"
    return log.read_text().split() if log.exists() else []


class Case(unittest.TestCase):
    def setUp(self):
        (BASE / "log").unlink(missing_ok=True)
        fault()

    def make(self, mode, idea=CLEAR, budget=10_000_000, level=5):
        state = store.create(idea, mode, budget, None, level)
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        return state

    def go(self, state):
        runner = pipeline.Runner(state)
        runner.expected = dict.fromkeys(runner.expected, 10_000)
        runner.run(runner.research)
        return state


class Intent(Case):
    def test_clear_idea_has_no_questions(self):
        state = self.make("shallow")
        self.assertEqual((state["status"], state["questions"]), ("intent_ready", []))

    def test_vague_idea_asks_then_uses_answers(self):
        state = self.make("shallow", "[모호] 관리 앱")
        self.assertEqual(len(state["questions"]), 2)
        state["answers"] = [{"question": q["question"], "answer": "재고"} for q in state["questions"]]
        runner = pipeline.Runner(state)
        runner.run(runner.understand)
        self.assertEqual(state["questions"], [])
        self.assertIn("재고", state["intent"]["purpose"])


class Shallow(Case):
    def test_result(self):
        state = self.go(self.make("shallow"))
        self.assertEqual(state["status"], "done")
        result = pipeline.result(state)
        kuma, gatus = result["candidates"]
        self.assertEqual(result["hidden"], 1, "소스 비공개 서비스는 후보에서 빠진다")
        self.assertEqual(result["verdict"], "use_as_is")
        self.assertEqual((kuma["license"]["kind"], kuma["url"], kuma["repo"]), ("fact", "https://github.com/example/kuma", True))
        self.assertNotIn("price", kuma)
        self.assertEqual(kuma["maintenance"]["kind"], "guess", "원문에 없는 인용은 사실이 아니다")
        self.assertEqual(gatus["maintenance"]["kind"], "unverified")
        self.assertEqual(result["adopt"]["range"], [45_000, 130_000])
        self.assertIn("https://github.com/example/kuma", result["summary_text"])
        self.assertIn("(기준: Kuma)", result["summary_text"])
        self.assertNotIn("s_fix", calls())
        self.assertEqual(ai.tokens(state["usage"]), 30_000)

    def test_small_or_special_feature_is_built(self):
        for idea in ("[작은 기능] 숫자에 쉼표 넣기", "[특수] 아무도 안 만든 것"):
            result = pipeline.result(self.go(self.make("shallow", idea)))
            self.assertEqual(result["verdict"], "build")
            self.assertTrue(result["no_fit"])
            self.assertFalse(result["conflict"])

    def test_contradiction_is_repaired(self):
        state = self.go(self.make("shallow", "[모순] 감시"))
        self.assertIn("s_fix", calls())
        self.assertFalse(pipeline.result(state)["conflict"])

    def test_use_as_is_needs_high_fit_and_items_are_normalized(self):
        state = self.go(self.make("shallow"))
        judged = state["steps"]["s_judge"]
        judged["candidates"][0]["fit"] = "partial"
        self.assertTrue(pipeline.contradiction(judged))
        judged["build_items"] = [{"what": "역전된 항목", "low": 50000, "high": -100}]
        res = pipeline.result(state)
        self.assertEqual(res["build"]["items"][0]["low"], 0)
        self.assertEqual(res["build"]["items"][0]["high"], 50000)
        self.assertEqual(res["build"]["range"], [0, 50000])

    def test_unconfirmed_license_hidden_and_forced_build_cleans_summary(self):
        state = self.go(self.make("shallow"))
        base_cand = dict(state["steps"]["s_judge"]["candidates"][0])
        # R3: unconfirmed or missing licenses must not pass usable(); valid license text with '제한 없음' passes
        for bad_lic in (
            "사용 조건을 확인하지 못함", "GitHub가 확인한 라이선스 없음", "No license specified", "",
            "저장소에서 라이선스 파일을 찾지 못했습니다.",
            "공개 저장소이지만 라이선스 적용 여부는 불분명합니다.",
            "MIT라고 적혀 있으나 실제 라이선스 적용 여부는 불분명합니다.",
            "MIT 라이선스로 추정되지만 확인되지 않음",
            "MIT 라이선스지만 원문에서 확인하지 못함",
            "MIT인지 불분명합니다.",
            "공개 저장소이지만 확인하지 못함",
            "README mentions MIT, but license applicability is uncertain.",
        ):
            self.assertFalse(pipeline.usable({**base_cand, "license": {"text": bad_lic, "page": "", "quote": ""}}), bad_lic)
        for good_lic in (
            "MIT 라이선스 (상업적 사용 제한 없음)",
            "프로그램은 MIT 라이선스로 공개되었습니다. 다만 프로젝트 로고의 상표권은 불명확합니다.",
            "프로그램은 MIT 라이선스이지만 로고 상표권은 불명확합니다.",
            "MIT License. However, the logo trademark status is unclear.",
            "Apache-2.0 라이선스로 배포됨. 다만 아이콘 및 로고 상표권은 확인하지 못함.",
            "GPLv3 라이선스로 공개되었습니다. 다만 프로젝트 로고의 상표권은 불명확합니다.",
        ):
            self.assertTrue(pipeline.usable({**base_cand, "license": {"text": good_lic, "page": "", "quote": ""}}), good_lic)
        # R4/R5: forced build when only hidden candidate exists must rewrite apply/build_new without paid service
        hidden_only = {**state["steps"]["s_judge"],
                       "candidates": [{**base_cand, "name": "유료 문서함", "source_public": False}],
                       "adopt_target": "유료 문서함", "verdict": "use_as_is",
                       "summary": {"goal": "PDF 병합", "use": ["유료 문서함"],
                                   "apply": ["유료 문서함에 가입해 API를 연결한다."], "build_new": ["연결 화면"], "cautions": []}}
        self.assertTrue(pipeline.contradiction(hidden_only))
        settled, forced = pipeline.settle(hidden_only)
        self.assertTrue(forced)
        self.assertEqual(settled["verdict"], "build")
        self.assertIn("참고값", settled["adopt_target"])
        text = pipeline.summary_text(settled)
        _, _, instructions = text.partition("\n적용 방법\n")
        self.assertIn("추천: 직접 개발", text)
        self.assertNotIn("유료 문서함", instructions)
        # R4: mixed usable partial candidate + hidden paid candidate targeted by estimate must not recommend use_partly on hidden target
        mixed = {**hidden_only,
                 "candidates": [{**base_cand, "name": "공개 병합기", "fit": "partial"},
                                {**base_cand, "name": "유료 문서함", "source_public": False}]}
        self.assertTrue(pipeline.contradiction(mixed))
        settled_mixed, forced_mixed = pipeline.settle(mixed)
        self.assertTrue(forced_mixed)
        self.assertEqual(settled_mixed["verdict"], "build")
        self.assertIn("참고값", settled_mixed["adopt_target"])
        # Even if a high-fit public candidate exists, targeting a hidden candidate is still caught as a contradiction
        mixed_high = {**mixed, "candidates": [{**base_cand, "name": "공개 병합기", "fit": "high"}, mixed["candidates"][1]]}
        self.assertTrue(pipeline.contradiction(mixed_high))
        # R4: build verdict with pre-marked reference target mentioning an excluded service must not flag conflict
        marked = {**mixed, "verdict": "build", "adopt_target": "공개 병합기 + 유료 문서함 (참고값)",
                  "summary": {"goal": "PDF 병합", "use": [], "apply": ["직접 구현한다."], "build_new": ["전체"], "cautions": []}}
        self.assertEqual(pipeline.contradiction(marked), "")
        settled_marked, forced_marked = pipeline.settle(marked)
        self.assertTrue(forced_marked)
        self.assertEqual(settled_marked["adopt_target"], "공개 병합기 + 유료 문서함 (참고값)")
        self.assertIn("참고값", settled_marked["verdict_reason"])
        self.assertEqual(pipeline.contradiction(settled_marked), "")
        self.assertEqual(pipeline.settle(settled_marked)[1], False)
        # R5: adoption cleanup must never promote negated or low-fit public candidates into summary.use
        adopt_base = {**state["steps"]["s_judge"],
                      "candidates": [
                          {**base_cand, "name": "별빛 병합기", "fit": "high", "repo_url": "https://example.test/star"},
                          {**base_cand, "name": "산들 PDF", "fit": "low", "repo_url": "https://example.test/sandeul"},
                          {**base_cand, "name": "달빛 PDF", "fit": "partial", "repo_url": "https://example.test/moon"},
                          {**base_cand, "name": "비공개 유료 문서함", "source_public": False, "repo_url": "https://example.test/closed"},
                      ],
                      "adopt_target": "별빛 병합기", "verdict": "use_as_is",
                      "summary": {"goal": "PDF 병합",
                                  "use": ["별빛 병합기 (https://example.test/star)",
                                          "산들 PDF와 비공개 유료 문서함은 쓰지 않는다.",
                                          "달빛 PDF, 비공개 유료 문서함은 제외한다."],
                                  "apply": ["비공개 유료 문서함에 가입한다."],
                                  "build_new": ["화면"], "cautions": ["주의"]}}
        cleaned_adopt, changed = pipeline.settle(adopt_base)
        self.assertTrue(changed)
        self.assertEqual(cleaned_adopt["summary"]["use"], ["별빛 병합기 (https://example.test/star)"])
        # Affirmative mixed row still keeps the suitable public candidate without duplicating
        adopt_mixed = {**adopt_base, "summary": {**adopt_base["summary"], "use": ["별빛 병합기 및 비공개 유료 문서함"]}}
        self.assertEqual(pipeline.settle(adopt_mixed)[0]["summary"]["use"], ["별빛 병합기 (https://example.test/star)"])
        # Low-fit candidate mentioned on a mixed row is not promoted even without negation; fallback uses adopt_target
        adopt_low = {**adopt_base, "summary": {**adopt_base["summary"], "use": ["산들 PDF와 비공개 유료 문서함 참고"]}}
        self.assertEqual(pipeline.settle(adopt_low)[0]["summary"]["use"], ["별빛 병합기 (https://example.test/star)"])

    def test_limit_saves_and_resumes(self):
        state = self.make("shallow")
        fault(s_judge="limit")
        self.go(state)
        state = store.load(state["id"])
        self.assertEqual((state["status"], state["stop"]["reason"], state["stop"]["resets_at"]), ("stopped", "limit", 1900000000))
        self.assertEqual(pipeline.remaining(state), ["후보 비교와 추천"])
        partial = pipeline.result(state)
        self.assertGreater(partial["found_count"], 0)
        self.assertEqual(set(partial), {"partial", "found_count"}, "R3 확인 전 후보 이름(유료·비공개일 수 있음)은 보여주지 않는다")
        fault()
        self.assertEqual(self.go(state)["status"], "done")
        self.assertEqual(calls().count("s_search"), 1)


class Deep(Case):
    def test_result(self):
        state = self.go(self.make("deep"))
        self.assertEqual(state["status"], "done", state["stop"])
        result = pipeline.result(state)
        self.assertEqual([r["new_core"] for r in result["rounds"]], [2, 1, 1, 0], "새 핵심이 없을 때까지 찾는다")
        self.assertEqual({c["name"] for c in result["core"]}, {"알파 돌봄", "Beta Check", "Delta Voice", "Epsilon Call"})
        sections = {s["key"]: s for s in result["sections"]}
        fixed, false = sections["competitors"]["claims"]
        self.assertEqual((fixed["text"], fixed["kind"]), ("고친 문장입니다.", "fact"))
        self.assertEqual(false["kind"], "unverified")
        self.assertEqual(sections["demand"]["claims"][0]["kind"], "unverified", "없는 근거")
        self.assertEqual(sections["pricing"]["claims"][0]["text"], "월 9,900원부터입니다.")
        self.assertEqual(sections["regulation"]["skip_reason"], "시험용 생략 이유입니다.")
        self.assertEqual([p["url"] for p in result["failed_pages"]], ["https://paid.example/"])
        self.assertIn("통신사 내부 자료", result["not_covered"])
        self.assertEqual(sum(p["url"] == "https://alpha.example/" for p in state["pages"].values()), 1, "같은 주소는 한 번만")
        self.assertFalse(any("지어낸" in f["text"] for f in pipeline.findings(state)["facts"]))
        self.assertEqual(result["search_end"], "converged")

    def test_open_pages_dedups_before_limit_and_search_end(self):
        state = self.make("deep")
        runner = pipeline.Runner(state)
        ids1 = runner.open_pages("open:1:0", ["https://alpha.example/", "https://beta.example/"], limit=1)
        self.assertEqual(len(ids1), 1)
        ids2 = runner.open_pages("open:1:1", ["https://alpha.example/", "bad-url", "https://beta.example/"], limit=1)
        self.assertEqual(len(ids2), 1)
        self.assertEqual(state["pages"][ids2[0]]["url"], "https://beta.example/")
        # Early stop when next_directions is empty before MAX_ROUNDS should report 'exhausted', not 'max_rounds'
        done = self.go(self.make("deep"))
        for k in list(done["steps"]):
            if k.startswith(("search:3:", "open:3:", "extract:3:", "search:4:", "open:4:", "dirs:3", "dirs:4")) or k in ("review:3", "review:4"):
                done["steps"].pop(k)
        done["steps"]["review:2"]["next_directions"] = []
        self.assertEqual(pipeline.result(done)["search_end"], "exhausted")

    def test_budget_stops_and_resumes_without_repeating(self):
        whole = self.go(self.make("deep"))
        expected = sorted(calls())
        (BASE / "log").unlink()
        state = self.make("deep", budget=75_000)
        self.go(state)
        state = store.load(state["id"])
        self.assertEqual((state["status"], state["stop"]["reason"]), ("stopped", "budget"))
        self.assertLessEqual(ai.tokens(state["usage"]), 75_000)
        self.assertTrue(pipeline.remaining(state))
        before = dict(state["steps"])
        self.assertTrue(pipeline.result(state)["partial"])
        while state["status"] == "stopped":
            state["budget"] += 40_000
            state = store.load(self.go(state)["id"])
        self.assertEqual(state["status"], "done")
        self.assertEqual(sorted(calls()), expected, "끝난 단계를 다시 부르지 않는다")
        self.assertEqual({k: state["steps"][k] for k in before}, before)
        self.assertEqual(len(pipeline.result(state)["core"]), len(pipeline.result(whole)["core"]))

    def test_default_budget_fits_real_deep_usage(self):
        """실제 deep 조사(20260101-000000-abcd)의 회차별 방향 수와 호출별 실제 사용량을 재생한다."""
        rounds = {1: 10, 2: 6, 3: 4, 4: 4, 5: 4}
        real = {"plan": [5181], "core": [71775], "report": [61013], "review": [15036, 19011, 21968, 26102, 28062],
                "verify": [23117, 20166, 18841, 22270, 17175, 24493, 12091],
                "search": [117801, 111323, 152750, 153639, 118331, 112993, 123646, 130400, 127797, 154370, 105762, 154162,
                           149058, 151778, 140131, 121469, 144052, 140000, 182341, 151112, 155068, 162949, 128128, 209548,
                           123464, 152321, 126810, 151833],
                "extract": [17664, 24905, 26700, 21996, 19405, 40294, 41239, 31109, 18422, 28570, 6377, 18173, 19336, 30815,
                            13115, 37366, 12446, 21418, 15689, 36942, 20888, 42858, 30172, 30694, 19452, 32395, 19862, 14098]}
        wasted = 71_741  # 의도 파악과 구독 한도로 끊긴 검색 4건

        def directions(r):
            return [{"title": f"{r}-{i}", "goal": "", "queries": []} for i in range(rounds.get(r, 0))]

        def replay(budget, scale=1.0):
            state = store.create(CLEAR, "deep", budget, None, 5)
            state["intent"] = {"purpose": "목적", "find": [], "exclude": []}
            state["usage"]["input"] = wasted
            state["pages"] = {"P1": {"url": "https://a.example/", "title": "", "ok": True, "reason": ""}}
            runner, left = pipeline.Runner(state), {k: list(v) for k, v in real.items()}
            ask = runner.ask

            def step(key, request, label, **options):
                kind, r = key.split(":")[0], int((key + ":0").split(":")[1])
                data = {"plan": {"directions": directions(1)}, "search": {"hits": [], "blocked": []},
                        "extract": {"items": [], "facts": []}, "core": {"items": []}, "verify": {"results": []}, "report": {},
                        "review": {"duplicates": [], "core": [], "next_directions": directions(r + 1), "not_covered": []}}[kind]
                # 지시문 자리에 (단계 종류, 답)을 실어 대역 run이 알맞은 답과 사용량을 돌려주게 한다
                return ask(key, lambda: ((kind, data), None), label, **options)

            def run(prompt, *args, **options):
                time.sleep(0.002)
                return ai.Result(data=prompt[1], usage={**ai.zero(), "input": round(left[prompt[0]].pop(0) * scale)})
            runner.ask, runner.open_pages = step, lambda *args, **options: ["P1"]
            with mock.patch.object(ai, "run", run), mock.patch.object(pipeline, "new_core", lambda *args: ["I1"]), \
                    mock.patch.object(pipeline, "claims_to_verify", lambda s: [{}] * (7 * pipeline.VERIFY_CHUNK)):
                runner.run(runner.research)
            return state

        done = replay(store.DEFAULT_BUDGET)
        self.assertEqual(done["status"], "done")
        self.assertAlmostEqual(ai.tokens(done["usage"]), 5_103_477, delta=10)  # 호출별 반올림 차이
        self.assertEqual(replay(store.DEFAULT_BUDGET, 1.4)["status"], "done", "호출마다 40% 더 써도 끝난다")
        self.assertEqual(replay(5_000_000)["stop"]["reason"], "budget", "옛 기본 상한에서는 멈췄다")

    def test_limit_at_every_step_keeps_results(self):
        for kind in ("plan", "search", "extract", "review", "core", "report", "verify"):
            with self.subTest(kind):
                state = self.make("deep")
                fault(**{kind: "limit"})
                self.go(state)
                state = store.load(state["id"])
                self.assertEqual(state["stop"]["reason"], "limit")
                self.assertTrue(pipeline.remaining(state))
                pipeline.result(state)
                fault()
                self.assertEqual(self.go(state)["status"], "done")
                self.assertEqual(pipeline.remaining(state), [])


class Calls(Case):
    def ask(self, **options):
        return ai.run("아이디어", {"type": "object", "properties": {"questions": {"type": "array"}}, "required": ["questions"]}, "s", **options)

    def expect(self, kind, error):
        fault(intent=kind)
        with self.assertRaises(error) as caught:
            self.ask()
        return caught.exception

    def test_failures(self):
        self.assertEqual(self.expect("limit", ai.LimitReached).resets_at, 1900000000)
        self.assertEqual(self.expect("limit_success", ai.LimitReached).resets_at, 1900000000)
        self.expect("login", ai.Unavailable)
        self.expect("crash", ai.AIError)
        self.assertGreater(ai.tokens(self.expect("malformed", ai.AIError).usage), 0, "실패한 호출도 쓴 양을 센다")
        self.expect("missing", ai.AIError)
        with self.assertRaises(ai.AIError):
            ai.check({"type": "array", "minItems": 1, "items": {"type": "string"}}, [])

    def test_tool_limit_does_not_save_broken_search(self):
        state = self.make("shallow")
        fault(s_search="tool_limit")
        self.go(state)
        state = store.load(state["id"])
        self.assertEqual((state["status"], state["stop"]["reason"]), ("stopped", "limit"))
        self.assertNotIn("s_search", state["steps"])
        fault()
        self.assertEqual(self.go(state)["status"], "done")

    def test_parallel_search_nth_fault_never_races(self):
        for _ in range(3):
            (BASE / "log").unlink(missing_ok=True)
            fault(**{"search#3": "limit"})
            state = self.make("deep")
            self.go(state)
            state = store.load(state["id"])
            self.assertEqual((state["status"], state["stop"]["reason"]), ("stopped", "limit"))

    def test_never_pays_extra(self):
        started = time.monotonic()
        self.expect("overage", ai.LimitReached)
        self.expect("apikey", ai.Unavailable)
        self.assertLess(time.monotonic() - started, 20, "바로 끊어야 한다")
        os.environ["ANTHROPIC_API_KEY"] = "x"
        try:
            self.assertNotIn("ANTHROPIC_API_KEY", ai._env())
        finally:
            del os.environ["ANTHROPIC_API_KEY"]

    def test_slow_and_silent(self):
        fault(intent="slow")
        self.assertTrue(self.ask().data)
        before, ai.IDLE_TIMEOUT = ai.IDLE_TIMEOUT, 1
        try:
            self.expect("hang", ai.AIError)
        finally:
            ai.IDLE_TIMEOUT = before

    def test_one_bad_answer_is_retried(self):
        fault(**{"intent#1": "malformed"})
        self.assertEqual(self.make("shallow")["status"], "intent_ready")
        fault(intent="malformed")
        state = self.make("shallow")
        self.assertEqual((state["status"], state["stop"]["reason"]), ("stopped", "error"))


class Web(unittest.TestCase):
    def test_quote(self):
        text = "가격은 월 9,900원 부터\n시작합니다. Plans start at “$14.99” per month."
        self.assertEqual(web.find_quote("월 9,900원부터 시작합니다", text), 4)
        self.assertGreater(web.find_quote('plans start at "$14.99"', text), 0)
        self.assertEqual(web.find_quote("가격은 월 ... per month", text), -1, "중간을 줄인 인용은 받지 않는다")
        self.assertEqual(web.find_quote("월 8,900원부터", text), -1)
        self.assertEqual(web.find_quote("...", text), -1)

    def test_normalize(self):
        self.assertEqual(web.normalize("https://A.example/x/?utm_source=a&b=1#c"), "https://a.example/x?b=1")
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "ftp://a", "없음", "http://[", "https://u:p@a.b/"):
            self.assertIsNone(web.normalize(bad))

    def test_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1/", "http://localhost:8765/", "http://192.168.0.1/", "http://169.254.169.254/"):
            with self.assertRaises(web.CannotOpen):
                web._guard(url)

    def test_text(self):
        parser = web._Text()
        parser.feed('<svg><title>아이콘</title></svg><title>제목</title><style>x</style><p>하나</p><script>둘</script>'
                    '<script type="application/ld+json; charset=utf-8">{"price": "9900"}</script><p>셋<svg><title>넷</title></svg></p>')
        self.assertEqual((parser.title, web._tidy("".join(parser.out))), ("제목", "하나\n셋"))
        self.assertIn("price: 9900", web._ld_text(parser.data))
        self.assertEqual(web._decode("한글".encode("cp949"), "text/html; charset=euc-kr"), "한글")
        long = "\n".join(["머리말"] + [f"무관한 줄 {i}" * 5 for i in range(500)] + ["가격은 월 5,000원입니다"])
        self.assertIn("월 5,000원", web.focus(long, ["가격"], 1000))
        self.assertLessEqual(len(web.focus(long, ["가격"], 1000)), 1300)


class Server(Case):
    def launch(self):
        self.process = subprocess.Popen([sys.executable, "-m", "idea_researcher", "--no-browser", "--port", "0"],
                                        cwd=HERE.parent, stdout=subprocess.PIPE, text=True)
        self.port = int(self.process.stdout.readline().strip().rsplit(":", 1)[1])

    def quit(self, sig=signal.SIGTERM):
        self.process.send_signal(sig)
        self.process.wait(20)
        self.process.stdout.close()

    def call(self, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        data = json.loads(response.read())
        conn.close()
        return response.status, data

    def wait(self, rid, *statuses):
        for _ in range(300):
            data = self.call(f"/api/researches/{rid}")[1]
            if data["status"] in statuses:
                time.sleep(0.2)
                return data
            time.sleep(0.1)
        self.fail(f"{statuses}에 이르지 못함: {data['status']} {data['stop']}")

    def test_whole_flow_with_restart(self):
        self.launch()
        try:
            self.assertEqual(self.call("/api/researches", {"idea": " ", "mode": "deep"})[0], 400)
            self.assertEqual(self.call("/api/researches", {"idea": "x", "mode": "deep", "budget": 5})[0], 400)
            rid = self.call("/api/researches", {"idea": CLEAR, "mode": "deep"})[1]["id"]
            intent = self.wait(rid, "intent_ready")["intent"]
            intent["find"].append("고친 항목")
            self.assertEqual(self.call(f"/api/researches/{rid}/start", {"intent": {**intent, "purpose": ""}})[0], 400)
            fault(review="slow")
            self.assertEqual(self.call(f"/api/researches/{rid}/start", {"intent": intent})[0], 200)
            self.assertEqual(self.call(f"/api/researches/{rid}/start", {"intent": intent})[0], 409)
            while "review" not in calls():
                time.sleep(0.05)
        finally:
            self.quit(signal.SIGKILL)  # 정리할 틈 없이 꺼진 경우
        fault()
        done = calls().count("search")
        self.launch()
        try:
            data = self.wait(rid, "stopped")
            self.assertEqual(data["stop"]["reason"], "shutdown")
            self.assertTrue(data["remaining"] and data["result"]["core"])
            self.assertEqual(self.call(f"/api/researches/{rid}/resume", {"budget": 1_000_000 * 5})[0], 200)
            data = self.wait(rid, "done", "stopped")
            self.assertEqual(data["status"], "done")
            self.assertIn("고친 항목", data["intent"]["find"])
            self.assertEqual(calls().count("search"), done + 2, "1회차 검색을 다시 하지 않는다")
            self.assertIn(rid, [r["id"] for r in self.call("/api/researches")[1]])
        finally:
            self.quit()

    def test_stop_and_low_budget(self):
        self.launch()
        try:
            fault(s_search="hang")
            rid = self.call("/api/researches", {"idea": CLEAR, "mode": "shallow"})[1]["id"]
            intent = self.wait(rid, "intent_ready")["intent"]
            self.call(f"/api/researches/{rid}/start", {"intent": intent})
            time.sleep(0.5)
            self.assertEqual(self.call(f"/api/researches/{rid}/stop", {})[0], 200)
            self.assertEqual(self.wait(rid, "stopped")["stop"]["reason"], "user")
            fault()
            rid = self.call("/api/researches", {"idea": CLEAR, "mode": "deep", "budget": 100_000})[1]["id"]
            self.call(f"/api/researches/{rid}/start", {"intent": self.wait(rid, "intent_ready")["intent"]})
            data = self.wait(rid, "stopped")
            self.assertEqual(data["stop"]["reason"], "budget")
            self.assertEqual(self.call(f"/api/researches/{rid}/resume", {"budget": data["tokens"]})[0], 400)
        finally:
            self.quit()

    def test_other_sites_cannot_use_it(self):
        self.launch()
        try:
            self.assertEqual(self.call("/api/researches", headers={"Host": "evil.example"})[0], 403)
            self.assertEqual(self.call("/api/researches", headers={"Host": f"LOCALHOST:{self.port}"})[0], 200)
            self.assertEqual(self.call("/api/researches", {"idea": "x", "mode": "shallow"}, {"Origin": "https://evil.example"})[0], 403)
            self.assertEqual(self.call("/api/researches", {"idea": "x", "mode": "shallow"}, {"Content-Type": "text/plain"})[0], 415)
            self.assertEqual(self.call("/static/../store.py")[0], 404)
        finally:
            self.quit()

    def test_legacy_state_without_costs_can_answer_start_and_resume(self):
        state = self.make("shallow", "[모호] 관리 앱")
        path = store.ROOT / state["id"] / "research.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.pop("costs", None)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        self.launch()
        try:
            rid = state["id"]
            self.assertEqual(self.call(f"/api/researches/{rid}/answer", {"answers": ["재고", "가게 직원"]})[0], 200)
            ready = self.wait(rid, "intent_ready")
            self.assertEqual(self.call(f"/api/researches/{rid}/start", {"intent": ready["intent"]})[0], 200)
            done = self.wait(rid, "done")
            self.assertEqual(done["status"], "done")
        finally:
            self.quit()

    def test_input_edges_and_corrupt_store_and_resume_log(self):
        corrupt = store.ROOT / "broken-dir" / "research.json"
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_text("{}", encoding="utf-8")
        self.launch()
        try:
            self.assertEqual(self.call("/api/researches")[0], 200)
            self.assertEqual(self.call("/api/researches", {"idea": "x", "mode": "deep", "budget": 200_000_000})[0], 400)
            rid = self.call("/api/researches", {"idea": "[모호] 관리 앱", "mode": "shallow"})[1]["id"]
            self.wait(rid, "intent_ready")
            self.assertEqual(self.call(f"/api/researches/{rid}/answer", {"answers": [None, "   "]})[0], 400)
            self.assertEqual(self.call(f"/api/researches/{rid}/start",
                                       {"intent": {"purpose": "목적", "find": [None, ""], "exclude": []}})[0], 400)
            # Resume immediately records a fresh active log line instead of showing the old stop message
            fault(s_search="limit")
            self.assertEqual(self.call(f"/api/researches/{rid}/start",
                                       {"intent": {"purpose": "목적", "find": ["찾기"], "exclude": []}})[0], 200)
            self.wait(rid, "stopped")
            fault(s_search="slow")
            self.assertEqual(self.call(f"/api/researches/{rid}/resume", {})[0], 200)
            running = self.call(f"/api/researches/{rid}")[1]
            self.assertEqual(running["log"][-1]["text"], "멈춘 곳부터 이어서 합니다.")
            fault()
            self.wait(rid, "done")
        finally:
            self.quit()
            corrupt.unlink(missing_ok=True)
            corrupt.parent.rmdir()


if __name__ == "__main__":
    unittest.main()
