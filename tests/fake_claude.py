#!/usr/bin/env python3
"""Replay recorded answers in Claude, Codex or Antigravity CLI format.

환경변수
  FAKE_LOG    부른 단계 이름을 한 줄씩 적는 파일
  FAKE_FAULT  {"단계": "limit|overage|malformed|missing|slow|hang|login|apikey|crash"} 가 든 JSON 파일 경로.
              파일을 지우거나 비우면 정상으로 돌아온다. "단계#2"처럼 적으면 그 단계의 2번째 호출에만 적용한다.
  FAKE_TOKENS 호출 한 번이 쓴 것으로 칠 토큰 (기본 10000)
  FAKE_DATA   recorded.json 대신 재생할 기록 파일
"""
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

from fake_status import metadata, reply

data = json.loads(Path(os.environ.get("FAKE_DATA") or Path(__file__).parent / "recorded.json").read_text())
args = sys.argv[1:]
provider = args.pop(0) if args[0] in ("codex", "antigravity", "claude") else "claude"
faults = {}
try:
    faults = json.loads(Path(os.environ["FAKE_FAULT"]).read_text() or "{}")
except (KeyError, FileNotFoundError):
    pass
metadata(provider, args, faults.get(provider))
prompt = sys.stdin.read()
if provider == "antigravity":
    prompt = json.loads(prompt)["message"]["content"]
spec = Path(args[args.index("--output-schema")+1]).read_text() if provider == "codex" else args[args.index("--json-schema")+1]
keys = json.loads(spec)["properties"].keys()
KIND = [("questions", "intent"), ("no_fit", "s_judge"), ("candidates", "s_search"), ("build_items", "s_fix"),
        ("directions", "plan"), ("hits", "search"), ("facts", "extract"), ("duplicates", "review"),
        ("exists", "report"), ("results", "verify"), ("items", "core")]
kind = next(name for key, name in KIND if key in keys)
count = 1
if os.environ.get("FAKE_LOG"):
    with open(os.environ["FAKE_LOG"], "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0, os.SEEK_END)
        f.write(kind + "\n")
        f.flush()
        f.seek(0)
        count = f.read().split().count(kind)


def pick_answer():
    if kind == "intent":
        if "사용자의 답" in prompt:
            return data["intent_answered"]
        return data["intent_vague" if "[모호]" in prompt else "intent_clear"]
    if kind in ("s_search", "s_judge"):
        name = kind + ("_tiny" if "[작은 기능]" in prompt else "_none" if "[특수]" in prompt else "")
        answer = data.get(name, data[kind])
        if kind == "s_judge" and "[모순]" in prompt:
            answer = {**answer, "adopt_items": answer["build_items_x"]}
        return {k: v for k, v in answer.items() if k != "build_items_x"}
    if kind == "search":
        return data["search"].get(re.search(r"맡은 조사 방향: (.+)", prompt)[1], {"hits": [], "blocked": []})
    if kind == "extract":
        out = {"items": [], "facts": []}
        for pid, url in re.findall(r'<page id="(P\d+)" url="([^"]+)">', prompt):
            filled = json.loads(json.dumps(data["extract"].get(url, {})).replace("PAGE", pid))
            out["items"] += [{"reason": "", **i} for i in filled.get("items", [])]
            out["facts"] += filled.get("facts", [])
        return out
    if kind == "review":
        rows = [r.split(" | ") for r in re.findall(r"^I\d+ \| .+$", prompt, re.M)]
        by_name = {}
        for row in rows:
            by_name.setdefault(row[1], []).append(row[0])
        answer = data["review"][min(int(re.search(r"조사 (\d+)회차", prompt)[1]), len(data["review"])) - 1]
        out = {**answer, "duplicates": [ids for ids in by_name.values() if len(ids) > 1],
               "core": [ids[0] for name, ids in by_name.items() if name in data["core_names"]]}
        if "excluded" in keys:
            out["excluded"] = [{"id": ids[0], "reason": data.get("excluded_names", {})[name]}
                               for name, ids in by_name.items() if name in data.get("excluded_names", {})]
        return out
    if kind == "core":
        cores = json.loads(re.search(r"핵심 대상과 확인된 근거다\.\n(.+)", prompt)[1])
        point = {"text": "목적이 같습니다.", "kind": "fact"}
        out = {"items": [{"id": c["id"], "what": c["what"], "match": [{**point, "refs": c["refs"][:1]}],
                          "diff": [{"text": "대상 고객이 다른 것으로 보입니다.", "kind": "guess", "refs": []}]} for c in cores]}
        if "dropped" in keys:
            out["dropped"] = []
        return out
    if kind == "verify":
        return {"results": [{"n": int(n), "verdict": "unsupported" if "[거짓]" in text else "fix" if "[과장]" in text else "ok",
                             "text": "고친 문장입니다." if "[과장]" in text else ""}
                            for n, text in re.findall(r'<claim n="(\d+)">\n주장: (.+)', prompt)]}
    return data[kind]


fault = faults.get(f"{kind}#{count}") or faults.get(kind) or faults.get("*")
# 검색 단계는 맡은 방향의 시작 검색어를 실행한 것으로 보고한다(없으면 대역 검색어 하나).
start = re.search(r"시작 검색어: (\[.*\])", prompt)
queries = (json.loads(start[1]) if start and kind == "search" else []) or ["대역 검색어"]
if fault == "repeat":  # 이미 실행한 검색어를 또 실행한 경우
    queries = queries + queries[:1]
amount = int(os.environ.get("FAKE_TOKENS", "10000"))


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def finish(**extra):
    emit({"type": "result", "subtype": "success", "is_error": False, "api_error_status": None, "result": "",
          "usage": {"input_tokens": 10, "output_tokens": 10}, "modelUsage": {
              "claude-sonnet-5-5": {"inputTokens": amount // 2, "outputTokens": amount // 4, "cacheReadInputTokens": amount,
                                    "cacheCreationInputTokens": amount - amount // 2 - amount // 4 - amount // 10}}, **extra})


if provider != "claude":
    if fault in ("hang", "slow"):
        time.sleep(600 if fault == "hang" else float(os.environ.get("FAKE_SLOW", "3")))
    codex = provider == "codex"
    if fault == "limit":
        reply({"type":"turn.failed","error":{"message":"usage limit"}} if codex else
              {"event":"result","result":{"status":"ERROR","error":"quota exceeded"}})
        sys.exit(1)
    if not codex and fault != "noinit":
        reply(dict(event="init", init=dict(model=args[args.index("--model")+1], tools=["search_web"])))
    if kind in ("search","s_search") and fault != "nosearch":
        if codex:
            assert "--search" in args
            if fault in ("partial_search_error", "all_search_error"):
                reply(dict(type="item.completed", item=dict(type="web_search", query="실패 검색어", error="transient error", action=dict(type="search"))))
            if fault != "all_search_error":
                for q in queries:
                    reply(dict(type="item.completed", item=dict(type="web_search", query=q, action=dict(type="search"))))
        else:
            if fault in ("partial_search_error", "all_search_error"):
                reply(dict(event="step_update", step_update=dict(state="ERROR", tool_name="search_web", error="transient error")))
            if fault != "all_search_error":
                for q in queries:
                    reply(dict(event="step_update", step_update=dict(state="DONE", tool_name="search_web",
                                                                     tool_info=dict(parameters=dict(query=q)))))
    answer = {} if fault == "malformed" else pick_answer()
    usage = dict(input_tokens=amount-2000,output_tokens=2000,cached_input_tokens=500) if codex else dict(
        input_tokens=amount-2500,cache_read_tokens=500,output_tokens=2000,thinking_tokens=1200)
    if fault == "unmetered":
        usage = {}
    if codex:
        reply(dict(type="item.completed",item=dict(type="agent_message",text=json.dumps(answer))))
        reply(dict(type="turn.completed",usage=usage))
    else:
        reply(dict(event="result",result=dict(status="SUCCESS",structured_output=answer,usage=usage)))
    sys.exit()

if fault == "unmetered":
    finish(modelUsage={}, usage={}, structured_output=pick_answer())
    sys.exit()
emit({"type": "system", "subtype": "init", "apiKeySource": "user" if fault == "apikey" else "none", "tools": ["StructuredOutput"]})
if fault == "apikey":
    time.sleep(60)
if fault == "crash":
    print("boom", file=sys.stderr)
    sys.exit(1)
if fault == "hang":
    time.sleep(600)
if fault == "login":
    finish(is_error=True, result="Not logged in · Please run /login")
    sys.exit(1)
if fault == "limit":
    emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1900000000, "rateLimitType": "five_hour", "isUsingOverage": False}})
    emit({"type": "assistant", "error": "rate_limit", "message": {"id": "x", "content": [{"type": "text", "text": "You've hit your session limit"}]}})
    finish(is_error=True, api_error_status=429, result="You've hit your session limit · resets 3pm", modelUsage={})
    sys.exit(1)
emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1900000000, "rateLimitType": "five_hour", "isUsingOverage": fault == "overage"}})
if fault == "overage":
    time.sleep(60)
if fault == "slow":
    time.sleep(float(os.environ.get("FAKE_SLOW", "3")))
if "WebSearch" in args and fault != "nosearch":
    if fault in ("partial_search_error", "all_search_error"):
        emit({"type": "assistant", "message": {"id": "m0", "usage": {"input_tokens": 5}, "content": [{"type": "tool_use", "id": "tu_bad", "name": "WebSearch", "input": {"query": "실패 검색어"}}]}})
        emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_bad", "is_error": True, "content": "temporary search timeout"}]}})
    if fault != "all_search_error":
        for n, q in enumerate(queries):
            emit({"type": "assistant", "message": {"id": f"m1{n}", "usage": {"input_tokens": 5}, "content": [{"type": "tool_use", "id": "tu_ok" if n == 0 else f"tu{n}", "name": "WebSearch", "input": {"query": q}}]}})
        if fault == "tool_limit":
            emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_ok", "is_error": True, "content": "You've hit your 5-hour limit · resets 9:30pm (Asia/Seoul)"}]}})
            finish(structured_output=pick_answer())
            sys.exit(0)
if fault == "limit_success":
    emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1900000000, "rateLimitType": "five_hour", "isUsingOverage": False}})
    finish(structured_output=pick_answer())
    sys.exit(0)
if fault == "malformed":
    print("{이건 JSON이 아님", flush=True)
    finish(result="죄송하지만 답을 만들지 못했습니다.")
elif fault == "missing":
    finish(structured_output={})
else:
    finish(structured_output=pick_answer())
