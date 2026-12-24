"""화면 없이 명령 한 줄로 조사를 맡긴다. 다른 프로그램(IDEA OS, ADS 등)이 부르는 입구.

예: python3 -m idea_researcher run --mode shallow --idea "..." --out result.json
결과 파일 형식은 README의 '다른 프로그램에서 부르기'에 적혀 있다. 질문 단계는 없다.
"""
import argparse
import json
import signal
import sys
from pathlib import Path

from . import ai, pipeline, store

FORMAT = "idea-researcher-result/1"
# 끝난 상태별 종료 코드. 결과 파일의 stop.reason과 같은 뜻이다.
EXIT = {"done": 0, "error": 1, "blocked": 2, "limit": 3, "budget": 4, "user": 5, "shutdown": 5}


class _BadArgs(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # 잘못된 옵션도 결과 파일(blocked)로 알린다
        raise _BadArgs(message)


def _out_of(argv):
    """옵션을 읽지 못했을 때도 결과 파일을 남길 수 있게 --out 값만 따로 찾는다."""
    for i, arg in enumerate(argv):
        if arg == "--out" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--out="):
            return arg.split("=", 1)[1]
    return None


def parse(argv):
    ap = _Parser(prog="python3 -m idea_researcher run", description="화면 없이 조사를 끝까지 실행하고 결과 파일을 남깁니다.")
    ap.add_argument("--idea", help="아이디어 글")
    ap.add_argument("--idea-file", help="아이디어 글이 든 파일 (UTF-8)")
    ap.add_argument("--mode", choices=("shallow", "deep"), help="조사 방식")
    ap.add_argument("--level", type=int, choices=range(1, 6), help="deep 레벨 1~5 (기본 3)")
    ap.add_argument("--provider", choices=tuple(ai.NAMES), default="claude", help="공급자 (기본 claude)")
    ap.add_argument("--model", default="auto", help="모델 id 또는 auto(단계별 자동, 기본)")
    ap.add_argument("--effort", default="", help="추론 강도 (직접 고른 모델일 때)")
    ap.add_argument("--intent", help='의도 JSON 또는 그 파일 경로: {"purpose": "...", "find": [...], "exclude": [...]}')
    ap.add_argument("--budget", type=int, help="deep 사용량 상한(토큰). 기본은 레벨별 기본 상한")
    ap.add_argument("--resume", metavar="ID", help="멈춘 조사를 같은 설정으로 이어서 한다 (--level을 주면 그 레벨로 올려 이어간다)")
    ap.add_argument("--out", help="결과 파일 경로 (기본: 자료 폴더/<id>/result.json)")
    return ap.parse_args(argv)


def _intent(raw):
    """JSON 글이면 그대로 읽고, 아니면 파일 경로로 본다. 긴 한국어 JSON을 경로로 먼저 확인하면 OS가 거부하므로 순서가 중요하다."""
    text = raw if raw.lstrip().startswith("{") else Path(raw).read_text(encoding="utf-8")
    data = json.loads(text)
    purpose = data.get("purpose") if isinstance(data, dict) else None
    find = [x.strip() for x in data.get("find", []) if isinstance(x, str) and x.strip()] if isinstance(data, dict) else []
    if not isinstance(purpose, str) or not purpose.strip() or not find:
        raise ValueError
    exclude = [x.strip() for x in data.get("exclude", []) if isinstance(x, str) and x.strip()]
    return {"purpose": purpose.strip(), "find": find[:30], "exclude": exclude[:30]}


def report(state):
    """결과 파일 내용. 화면의 결과와 같은 자료에서 만든다."""
    provider = state["settings"]["provider"]
    result = pipeline.result(state) if state["phase"] == "research" else None
    summary = ""
    if result and state["mode"] == "shallow" and not result.get("partial"):
        summary = result["summary_text"]
    elif result and state["mode"] == "deep" and result.get("has_report"):
        summary = result["headline"]
    return {
        "format": FORMAT, "id": state["id"], "idea": state["idea"], "mode": state["mode"], "level": state.get("level"),
        "settings": state["settings"], "status": state["status"],
        "stop": state["stop"] and {k: state["stop"].get(k) for k in ("reason", "message", "resets_at")},
        "remaining": pipeline.remaining(state) if state["status"] != "done" else [],
        "intent": state["intent"], "summary": summary, "result": result,
        "sources": [{"url": p["url"], "title": p["title"]} for p in state["pages"].values() if p["ok"]],
        "usage": {"tokens": ai.tokens(state["usage"], provider), "budget": state["budget"] if state["mode"] == "deep" else None,
                  "detail": state["usage"], "calls": state["calls"], "searches": len(pipeline.executed_queries(state)),
                  "skipped_searches": pipeline.skipped_searches(state), "stages": pipeline.stage_rows(state)},
        "created": state["created"], "updated": state["updated"],
    }


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def fail(out, message):
    """조사를 시작하기 전에 막혔을 때: 이유를 결과 파일과 화면 오류로 남긴다."""
    data = {"format": FORMAT, "id": None, "status": "stopped", "stop": {"reason": "blocked", "message": message, "resets_at": None}}
    if out:
        write(out, data)
    print(f"시작하지 못했습니다: {message}", file=sys.stderr)
    return EXIT["blocked"]


def main(argv):
    try:
        args = parse(argv)
    except _BadArgs as exc:
        return fail(_out_of(argv), f"옵션을 확인해 주세요: {exc}")
    try:
        intent = _intent(args.intent) if args.intent else None
    except (OSError, ValueError, AttributeError, TypeError):
        return fail(args.out, '--intent는 {"purpose": "...", "find": ["..."], "exclude": []} 형식이어야 합니다.')
    if args.resume:
        state = store.load(args.resume)
        if not state:
            return fail(args.out, "이어서 할 조사를 찾을 수 없습니다.")
        if state["status"] in ("understanding", "running") and not store.locked_elsewhere(state["id"]):
            # 진행하던 프로그램이 강제로 끝나 '진행 중'으로 남은 조사는 멈춘 것으로 본다
            state["status"] = "stopped"
            state["stop"] = {"reason": "shutdown", "message": "조사하던 프로그램이 중간에 끝나 멈췄습니다.", "resets_at": None, "at": store.now()}
        if args.level and state["mode"] == "deep" and args.level != state["level"]:
            problem = pipeline.can_deepen(state, args.level)
            if problem:
                return fail(args.out, problem)
            pipeline.deepen(state, args.level)
        elif state["status"] != "stopped":
            return fail(args.out, "멈춘 조사만 이어서 할 수 있습니다." if state["status"] != "done" else "이미 끝난 조사입니다.")
        if args.budget is not None:
            state["budget"] = args.budget
        elif args.level and state["mode"] == "deep":
            state["budget"] = max(state["budget"], pipeline.LEVELS[state["level"]]["budget"])
        note = "명령 한 줄 실행으로 멈춘 곳부터 이어서 합니다."
    else:
        try:
            idea = args.idea or (Path(args.idea_file).read_text(encoding="utf-8") if args.idea_file else "")
        except (OSError, UnicodeDecodeError):
            return fail(args.out, f"--idea-file을 UTF-8 글로 읽을 수 없습니다: {args.idea_file}")
        if not idea.strip() or not args.mode:
            return fail(args.out, "--idea(또는 --idea-file)와 --mode를 주세요.")
        level = (args.level or pipeline.DEFAULT_LEVEL) if args.mode == "deep" else None
        settings = ai.normalize({"provider": args.provider, "model": args.model, "effort": args.effort})
        budget = args.budget if args.budget is not None else pipeline.LEVELS[level or 5]["budget"]
        state = None
        note = "명령 한 줄 실행으로 조사를 시작했습니다."
    if not 100_000 <= (args.budget if args.budget is not None else 100_000) <= 100_000_000:
        return fail(args.out, "사용량 상한은 100,000 이상 100,000,000 이하로 주세요.")
    try:  # 화면과 같은 구독 규칙: 구독 전용으로 실행할 수 있는지 먼저 확인하고, 안 되면 요청을 보내지 않는다
        ai.validate(state["settings"] if state else settings)
    except ai.Blocked as exc:
        return fail(args.out, str(exc))
    if state is None:
        state = store.create(idea.strip(), args.mode, budget, settings, level)
    if state["mode"] == "deep" and ai.tokens(state["usage"], state["settings"]["provider"]) >= state["budget"]:
        return fail(args.out, "이미 쓴 양이 상한 이상입니다. --budget을 더 크게 주세요.")
    if not store.claim(state["id"]):
        return fail(args.out, "이 조사는 다른 곳(화면이나 다른 명령)에서 진행 중입니다.")
    out = args.out or store.ROOT / state["id"] / "result.json"
    runner = pipeline.Runner(state)

    def stop(*_):
        runner.cancel.set()
    previous = [signal.signal(s, stop) for s in (signal.SIGINT, signal.SIGTERM)]
    try:
        state["log"] = (state["log"] + [{"at": store.now(), "text": note}])[-300:]
        state["stop"] = None
        if state["phase"] == "intent":
            if intent:
                state["intent"], state["questions"] = intent, []
                state["log"].append({"at": store.now(), "text": "넘겨받은 의도로 조사합니다."})
            else:
                state["status"] = "understanding"
                runner.run(runner.understand)
                if state["status"] == "stopped":
                    raise _Stopped
                state["questions"] = []  # 질문 단계 없이 파악한 의도로 진행한다
            state["phase"] = "research"
        state["status"] = "running"
        store.save(state)
        runner.run(runner.research)
    except _Stopped:
        pass
    finally:
        for s, handler in zip((signal.SIGINT, signal.SIGTERM), previous):
            signal.signal(s, handler)
        store.save(state)
        store.release(state["id"])
    data = report(state)
    write(out, data)
    reason = "done" if state["status"] == "done" else (state["stop"] or {}).get("reason", "error")
    print(json.dumps({"id": state["id"], "status": state["status"], "reason": reason, "out": str(out),
                      "tokens": data["usage"]["tokens"]}, ensure_ascii=False))
    return EXIT.get(reason, 1)


class _Stopped(Exception):
    pass
