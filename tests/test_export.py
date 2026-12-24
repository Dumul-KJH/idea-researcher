"""Markdown 내보내기 시험. 저장된 응답으로 조사한 뒤 AI 호출 없이 바꾸는지 확인한다."""
import http.client
import json
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

from test_all import BASE, HERE, Case, calls

from idea_researcher import ai, cli, export, pipeline, server, store


def claim(text, quote="", url="https://example.com/a", kind="fact"):
    return {"text": text, "kind": kind, "sources": [{"url": url, "title": "자료", "quote": quote}] if quote else []}


def data(**result):
    base = {"partial": False, "has_report": True, "headline": "결론", "exists": [], "missing": [], "core": [], "sections": []}
    return {"format": cli.FORMAT, "id": "X", "mode": "deep", "level": 1, "idea": "아이디어", "status": "done", "stop": None,
            "intent": {"purpose": "목적", "find": ["찾기"], "exclude": []}, "result": {**base, **result}, "sources": [],
            "usage": {"tokens": 1234, "budget": 5000, "detail": {"input": 1234}, "calls": 2, "searches": 3}}


def run_cli(*args):
    return subprocess.run([sys.executable, "-m", "idea_researcher", "export", *args], cwd=HERE.parent,
                          capture_output=True, encoding="utf-8")


def files(folder):
    return {str(p): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class Render(unittest.TestCase):
    def test_sources_and_quotes_are_written_once(self):
        md = export.markdown(data(exists=[claim("첫 주장", "monitors sites and alerts you"), claim("둘째 주장", "alerts you")],
                                  missing=[claim("셋째 주장", "monitors sites and alerts you")],
                                  core=[{"name": "대상", "kind": "서비스", "status": "active", "what": "설명",
                                         "url": "https://example.com/a/", "match": [claim("넷째", "other line")], "diff": []}]))
        self.assertEqual(md.count("monitors sites and alerts you"), 1)
        self.assertNotIn('"alerts you"', md, "긴 인용문에 통째로 든 인용문은 합친다")
        self.assertIn("첫 주장 [S1.1]", md)
        self.assertIn("둘째 주장 [S1.1]", md)
        self.assertIn('S1.2: "other line"', md)
        self.assertIn("서비스 · 운영 중 · S1 — 설명", md)
        self.assertEqual(md.count("https://example.com/a"), 1)

    def test_uncertainty_status_and_usage(self):
        md = export.markdown(data(missing=[claim("짐작", kind="guess"), claim("모름", kind="unverified")],
                                  not_covered=["유료 자료"], search_end="level_limit", more_directions=2,
                                  failed_pages=[{"url": "https://x.test/p", "reason": "403"}]))
        for text in ("(추측) 짐작", "(확인 못 함) 모름", "추측 1", "유료 자료", "남은 방향 2개", "403: <https://x.test/p>",
                     "토큰: 1,234 / 상한 5,000", "검색 3번", "상태: 완료"):
            self.assertIn(text, md)
        self.assertNotIn("\n## 근거와 출처", md)

    def test_web_text_cannot_break_the_document(self):
        md = export.markdown(data(headline="# 가짜 제목", exists=[claim("줄\n## 자원 사용량\n![x](http://t.test/i) <img>", "q\n- S9: z")]))
        self.assertEqual(md.count("\n## 자원 사용량"), 1)
        self.assertNotIn("\n# 가짜", md)
        self.assertNotIn("![x](", md)
        self.assertNotIn(" <img>", md)
        self.assertNotIn("\n- S9", md)

    def test_rejects_other_files(self):
        for value in ({}, {"format": cli.FORMAT, "id": None, "status": "stopped"}, []):
            with self.assertRaises(ValueError):
                export.markdown(value)


class Stored(Case):
    def test_shallow_and_deep_without_ai_or_changes(self):
        states = [self.go(self.make("shallow")), self.go(self.make("deep", level=1))]
        (BASE / "log").unlink()
        before = files(store.ROOT)
        for state in states:
            done = run_cli(state["id"])
            self.assertEqual(done.returncode, 0, done.stderr)
            md = done.stdout
            for title in ("## 조사 목적", "## 조사 상태", "## 핵심 발견", "## 불확실성과 한계", "## 근거와 출처", "## 자원 사용량"):
                self.assertIn(title, md)
            self.assertIn(f"토큰: {ai.tokens(state['usage']):,}", md)
            self.assertEqual(md, export.markdown(cli.report(state)))
        self.assertIn("추천: **그대로 사용**", run_cli(states[0]["id"]).stdout)
        self.assertEqual((calls(), files(store.ROOT)), ([], before), "AI를 부르거나 원자료를 고치지 않는다")

    def test_result_json_file_and_out(self):
        state = self.go(self.make("shallow"))
        source, out = BASE / "result.json", BASE / "md" / "result.md"
        cli.write(source, cli.report(state))
        raw = source.read_bytes()
        done = run_cli(str(source), "--out", str(out))
        self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)
        self.assertEqual(out.read_text(encoding="utf-8"), export.markdown(cli.report(state)))
        self.assertEqual(run_cli(str(source), "--out", str(source)).returncode, 2)
        self.assertEqual(source.read_bytes(), raw)
        self.assertEqual(run_cli("no-such-id").returncode, 2)

    def test_interrupted_research_is_reported_stopped_but_not_rewritten(self):
        state = self.make("shallow")
        state["status"], state["phase"] = "running", "research"
        store.save(state)
        before = files(store.ROOT)
        md = run_cli(state["id"]).stdout
        self.assertIn("상태: 멈춤", md)
        self.assertIn("덜 끝난 부분: 오픈소스 후보 검색", md)
        self.assertIn("아직 조사 결과가 없다", md)
        self.assertEqual(files(store.ROOT), before)

    def test_server_download(self):
        state = self.go(self.make("shallow"))
        server.Handler.app = server.App()
        web = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        threading.Thread(target=web.serve_forever, daemon=True).start()

        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", web.server_port)
            self.addCleanup(conn.close)
            conn.request("GET", path)
            res = conn.getresponse()
            return res.status, res.headers, res.read().decode()
        status, headers, body = get(f"/api/researches/{state['id']}/markdown")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/markdown; charset=utf-8")
        self.assertEqual(headers["Content-Disposition"], f'attachment; filename="idea-research-{state["id"]}.md"')
        self.assertEqual(body, export.markdown(cli.report(store.load(state["id"]))))
        self.assertEqual(get("/api/researches/none/markdown")[0], 404)
        self.assertTrue(json.loads(get("/api/config")[2])["markdown_export"])


if __name__ == "__main__":
    unittest.main()
