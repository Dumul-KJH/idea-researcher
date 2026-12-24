"""내 컴퓨터에서만 열리는 작은 웹 서버."""
import argparse
import os
import json
import re
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ai, cli, export, pipeline, store

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
ACTIVE = ("understanding", "running")
GONE = "조사하던 프로그램(명령 한 줄 실행 등)이 중간에 끝나 멈췄습니다."
MIN_BUDGET = 100_000
MAX_IDEA = 20_000

REMOTE_HOST = os.environ.get("IDEA_RESEARCHER_ALLOWED_HOST", "").strip().lower()
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
if REMOTE_HOST:
    ALLOWED_HOSTS.add(REMOTE_HOST)


class Bad(Exception):
    def __init__(self, message, code=400, stale=False):
        super().__init__(message)
        self.code = code
        self.stale = stale


class App:
    def __init__(self):
        self.lock = threading.Lock()
        self.runners = {}

    def recover(self):
        """도구가 꺼지면서 끊긴 조사를 '멈춤'으로 바꿔 이어서 할 수 있게 한다. 명령 한 줄 실행이 진행 중인 것은 건드리지 않는다."""
        for state in store.all_states():
            self.settle(state)

    def settle(self, state, message="조사 중에 도구가 꺼져 멈췄습니다."):
        """진행 중으로 저장돼 있지만 이 서버도 다른 프로세스(명령 한 줄 실행)도 맡고 있지 않은 조사를 '멈춤'으로 바꾼다.
        명령이 강제로 끝나 진행 중으로 남은 조사도 화면에서 이어서 할 수 있게 된다."""
        with self.lock:
            if state["status"] in ACTIVE and state["id"] not in self.runners and not store.locked_elsewhere(state["id"]):
                state["status"] = "stopped"
                state["stop"] = {"reason": "shutdown", "message": message, "resets_at": None, "at": store.now()}
                store.save(state)
        return state

    def start(self, state, work, note=None):
        runner = pipeline.Runner(state)
        with self.lock:
            if state["id"] in self.runners or not store.claim(state["id"]):
                raise Bad("이미 조사하고 있습니다.", 409)
            self.runners[state["id"]] = runner
        state["status"] = "understanding" if state["phase"] == "intent" else "running"
        state["stop"] = None
        if note:
            state["log"] = (state["log"] + [{"at": store.now(), "text": note}])[-300:]
        store.save(state)

        def go():
            try:
                runner.run(getattr(runner, work))
            finally:
                with self.lock:
                    self.runners.pop(state["id"], None)
                    store.release(state["id"])
        threading.Thread(target=go, daemon=True).start()

    def idle(self, rid, *statuses):
        state = store.load(rid)
        if not state:
            raise Bad("조사를 찾을 수 없습니다.", 404)
        self.settle(state, GONE)
        with self.lock:
            busy = rid in self.runners or store.locked_elsewhere(rid)
        if busy or state["status"] not in statuses:
            raise Bad("지금은 할 수 없는 일입니다. 화면을 새로 고쳐 주세요.", 409)
        return state

    def stop_all(self):
        with self.lock:
            runners = list(self.runners.values())
        for runner in runners:
            runner.shutdown = True
            runner.cancel.set()


def level_of(body):
    value = body.get("level", pipeline.DEFAULT_LEVEL)
    if value not in pipeline.LEVELS or isinstance(value, bool):
        raise Bad("deep 레벨은 1부터 5까지 골라 주세요.")
    return value


def budget_of(body, state=None, level=None):
    value = body.get("budget")
    if value is None:
        return state["budget"] if state else pipeline.LEVELS[level or 5]["budget"]
    if not isinstance(value, int) or isinstance(value, bool) or not MIN_BUDGET <= value <= 100_000_000:
        raise Bad(f"사용량 상한은 {MIN_BUDGET:,} 이상 100,000,000 이하의 정수로 적어 주세요.")
    return value


def text_of(body, key, limit=MAX_IDEA):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        return ""
    if len(value) > limit:
        raise Bad(f"글이 너무 깁니다. {limit:,}자 안으로 줄여 주세요.")
    return value.strip()


def lines_of(value):
    if not isinstance(value, list):
        return []
    return [v.strip()[:1000] for v in value if isinstance(v, str) and v.strip()][:30]


def brief(state):
    return {"id": state["id"], "idea": state["idea"][:120], "mode": state["mode"], "level": state.get("level"),
            "status": state["status"], "created": state["created"]}


def view(state):
    out = {k: state[k] for k in ("id", "idea", "mode", "level", "settings", "budget", "created", "updated", "status", "phase", "stop",
                                 "intent", "questions", "answers", "usage", "calls", "log")}
    out["tokens"] = ai.tokens(state["usage"], state["settings"]["provider"])
    out["pages_opened"] = sum(p["ok"] for p in state["pages"].values())
    out["pages_tried"] = len(state["pages"])
    out["sources"] = [{"url": p["url"], "title": p["title"]} for p in state["pages"].values() if p["ok"]]
    out["searches"] = len(pipeline.executed_queries(state))
    out["skipped_searches"] = pipeline.skipped_searches(state)
    out["repeated_searches"] = pipeline.repeated_searches(state)
    out["stages"] = pipeline.stage_rows(state)
    out["deepened"] = [{"level": h["level"], "at": h["at"]} for h in state.get("history", [])]
    out["nothing_more"] = state["mode"] == "deep" and pipeline.can_deepen(state) == pipeline.NOTHING_MORE
    out["remaining"] = pipeline.remaining(state) if state["status"] == "stopped" else []
    out["result"] = pipeline.result(state) if state["status"] in ("done", "stopped") else None
    return out


def config():
    levels = [{"level": n, "directions": "6~12" if n == 5 else str(lv["plan"]), "rounds": lv["rounds"],
               "searches": lv["searches"], "pages": lv["pages"], "expected": lv["expected"], "budget": lv["budget"]}
              for n, lv in pipeline.LEVELS.items()]
    stages = [{"kind": k, "label": label, "role": "smart" if role == ai.SMART else "fast", "effort": effort}
              for k, (label, role, effort) in pipeline.STAGES.items()]
    return {"default_budget": pipeline.LEVELS[pipeline.DEFAULT_LEVEL]["budget"], "min_budget": MIN_BUDGET,
            "default_level": pipeline.DEFAULT_LEVEL, "levels": levels, "stages": stages, "claude": ai.available(),
            "markdown_export": True}


class Handler(BaseHTTPRequestHandler):
    app = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, body, kind="application/json", filename=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def handle_with(self, work):
        try:
            # 다른 웹사이트가 이 도구를 몰래 부르지 못하게 한다.
            host = re.sub(r":\d+$", "", self.headers.get("Host") or "").lower()
            if host not in ALLOWED_HOSTS:
                raise Bad("이 주소로는 열 수 없습니다.", 403)
            work()
        except Bad as error:
            self.reply(error.code, {"error": str(error), **({"stale": True} if error.stale else {})})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            import traceback
            traceback.print_exc()
            self.reply(500, {"error": "도구 안에서 문제가 생겼습니다."})

    def do_GET(self):
        self.handle_with(self.get)

    def do_POST(self):
        self.handle_with(self.post)

    def get(self):
        path = self.path.split("?")[0]
        if path == "/api/config":
            return self.reply(200, config())
        if path.startswith("/api/providers/"):
            provider = path.removeprefix("/api/providers/")
            if provider not in ai.NAMES:
                raise Bad("지원하지 않는 공급자입니다.")
            info = ai.probe(provider)
            auto = ai.LEGACY if provider == "claude" else {"provider": provider, "model": "auto", "effort": ""}
            try:
                ai.validate(auto, info)
                info["auto_reason"] = ""
            except ai.Blocked as exc:
                info["auto_reason"] = str(exc)
            info["auto"] = [{"role": "smart" if role == ai.SMART else "fast", "model": model, "effort": effort}
                            for role, model, effort in ai.auto_plan(provider, info)]
            if provider == "claude":
                info["legacy_reason"] = info["auto_reason"]
            return self.reply(200, info)
        if path == "/api/researches":
            return self.reply(200, [brief(self.app.settle(s, GONE)) for s in store.all_states()])
        match = re.fullmatch(r"/api/researches/([\w-]+)/markdown", path)
        if match:
            state = store.load(match[1])
            if not state:
                raise Bad("조사를 찾을 수 없습니다.", 404)
            text = export.markdown(cli.report(self.app.settle(state, GONE)))
            return self.reply(200, text.encode("utf-8", "replace"), "text/markdown", f"idea-research-{state['id']}.md")
        match = re.fullmatch(r"/api/researches/([\w-]+)", path)
        if match:
            state = store.load(match[1])
            if not state:
                raise Bad("조사를 찾을 수 없습니다.", 404)
            return self.reply(200, view(self.app.settle(state, GONE)))
        name = "index.html" if path == "/" else path.removeprefix("/static/")
        file = STATIC / name
        if "/" in name or file.suffix not in TYPES or not file.is_file():
            raise Bad("없는 주소입니다.", 404)
        self.reply(200, file.read_bytes(), TYPES[file.suffix])

    def post(self):
        origin = self.headers.get("Origin")
        if origin and not (
            urllib.parse.urlsplit(origin).hostname in ("127.0.0.1", "localhost")
            or (REMOTE_HOST and origin == f"https://{REMOTE_HOST}")
        ):
            raise Bad("다른 사이트에서는 요청할 수 없습니다.", 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise Bad("잘못된 요청입니다.")
        if length < 0:
            raise Bad("잘못된 요청입니다.")
        if length > 1_000_000:
            self.close_connection = True
            raise Bad("보낸 내용이 너무 큽니다.", 413)
        raw = self.rfile.read(length)
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise Bad("잘못된 요청입니다.", 415)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Bad("잘못된 요청입니다.")
        if self.path == "/api/researches":
            return self.create(body)
        match = re.fullmatch(r"/api/researches/([\w-]+)/(answer|start|stop|resume|deepen)", self.path)
        if not match:
            raise Bad("없는 주소입니다.", 404)
        getattr(self, "do_" + match[2])(match[1], body)
        self.reply(200, {"ok": True})

    def create(self, body):
        idea = text_of(body, "idea")
        if not idea:
            raise Bad("아이디어를 적어 주세요.")
        if body.get("mode") not in ("shallow", "deep"):
            raise Bad("조사 방식을 골라 주세요.")
        level = level_of(body) if body["mode"] == "deep" else None
        budget = budget_of(body, level=level)
        settings = ai.normalize(body.get("settings", ai.LEGACY))
        try:
            ai.validate(settings)
        except ai.Blocked as exc:
            raise Bad(str(exc), stale=True)
        state = store.create(idea, body["mode"], budget, settings, level)
        self.app.start(state, "understand")
        self.reply(201, {"id": state["id"]})

    def do_answer(self, rid, body):
        state = self.app.idle(rid, "intent_ready")
        answers = body.get("answers")
        if not state["questions"] or not isinstance(answers, list):
            raise Bad("답할 질문이 없습니다.")
        given = [(a.strip()[:2000] if isinstance(a, str) else "") for a in answers] + [""] * len(state["questions"])
        if not any(given):
            raise Bad("질문에 하나 이상 답해 주세요.")
        state["answers"] = [{"question": q["question"], "answer": a} for q, a in zip(state["questions"], given)]
        self.app.start(state, "understand", "답을 반영해 의도를 다시 정리하고 있습니다.")

    def do_start(self, rid, body):
        state = self.app.idle(rid, "intent_ready")
        intent = body.get("intent")
        if not isinstance(intent, dict) or not text_of(intent, "purpose", 5000) or not lines_of(intent.get("find")):
            raise Bad("진짜 목적과 찾아야 할 것은 비워 둘 수 없습니다.")
        budget = budget_of(body, state)
        used = ai.tokens(state["usage"], state["settings"]["provider"])
        if state["mode"] == "deep" and budget <= used:
            raise Bad(f"이미 {used:,} 토큰을 썼습니다. 상한을 그보다 크게 정해 주세요.")
        state["intent"] = {"purpose": text_of(intent, "purpose", 5000), "find": lines_of(intent["find"]),
                           "exclude": lines_of(intent.get("exclude"))}
        state["budget"] = budget
        state["phase"] = "research"
        self.app.start(state, "research", "조사를 시작했습니다.")

    def do_stop(self, rid, body):
        with self.app.lock:
            runner = self.app.runners.get(rid)
        if not runner:
            if store.locked_elsewhere(rid):
                raise Bad("이 조사는 명령 한 줄 실행에서 진행 중입니다. 그 명령을 Ctrl+C로 멈춰 주세요.", 409)
            raise Bad("이미 멈춰 있습니다.", 409)
        runner.cancel.set()

    def do_resume(self, rid, body):
        state = self.app.idle(rid, "stopped")
        state["budget"] = budget_of(body, state)
        used = ai.tokens(state["usage"], state["settings"]["provider"])
        if state["mode"] == "deep" and state["budget"] <= used:
            raise Bad(f"이미 {used:,} 토큰을 썼습니다. 상한을 그보다 크게 정해 주세요.")
        self.app.start(state, "understand" if state["phase"] == "intent" else "research", "멈춘 곳부터 이어서 합니다.")

    def do_deepen(self, rid, body):
        state = self.app.idle(rid, "done", "stopped")
        level = body.get("level")
        problem = pipeline.can_deepen(state, level)
        if problem:
            raise Bad(problem)
        budget = budget_of(body, None, level) if body.get("budget") is not None else max(state["budget"], pipeline.LEVELS[level]["budget"])
        used = ai.tokens(state["usage"], state["settings"]["provider"])
        if budget <= used:
            raise Bad(f"이미 {used:,} 토큰을 썼습니다. 상한을 그보다 크게 정해 주세요.")
        old = state["level"]
        pipeline.deepen(state, level)
        state["budget"] = budget
        self.app.start(state, "research", f"레벨 {old}에서 레벨 {level}로 올려 이어서 조사합니다. 끝난 검색과 연 자료는 다시 하지 않습니다.")


def main():
    parser = argparse.ArgumentParser(prog="idea_researcher", description="아이디어와 관련해 이미 있는 것을 찾아주는 조사 도구")
    parser.add_argument("--port", type=int, default=8765, help="사용할 포트 (기본 8765)")
    parser.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    args = parser.parse_args()
    app = Handler.app = App()
    ThreadingHTTPServer.daemon_threads = True
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        raise SystemExit(f"포트 {args.port}을(를) 쓸 수 없습니다. 이미 켜져 있으면 브라우저에서 http://127.0.0.1:{args.port} 을 여세요. "
                         "다른 포트로 켜려면 --port 8766 처럼 적으세요.")
    app.recover()
    address = f"http://127.0.0.1:{server.server_port}"
    print(f"Idea Researcher가 켜졌습니다: {address}\n끄려면 Ctrl+C를 누르세요. 조사 중에 꺼도 나중에 이어서 할 수 있습니다.", flush=True)
    if not args.no_browser:
        threading.Thread(target=webbrowser.open, args=(address,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop_all()
        for _ in range(50):  # 실행 중인 CLI를 끊고 상태를 저장할 시간
            if not app.runners:
                break
            threading.Event().wait(0.1)
