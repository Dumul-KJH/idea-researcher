"""AI 명령은 이곳에서만 실행한다. 구독과 모델을 먼저 확인하고 조사 요청은 한 공급자에만 보낸다."""
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import prompts

# 단계의 성격별 모델. 많이 부르는 일은 가벼운 쪽, 판단이 중요한 일은 좋은 쪽.
FAST = "sonnet"
SMART = "opus"

IDLE_TIMEOUT = float(os.environ.get("IDEA_RESEARCHER_IDLE_TIMEOUT", "420"))
USAGE_KEYS = ("input", "output", "cache_write", "cache_read")


class AIError(Exception):
    """다시 시도해 볼 만한 실패."""
    usage = None
    model = ""
    effort = ""


class LimitReached(AIError):
    """구독 사용 한도에 닿음."""
    def __init__(self, message, resets_at=None):
        super().__init__(message)
        self.resets_at = resets_at


class Unavailable(AIError):
    """설치나 로그인 문제처럼 다시 시도해도 소용없는 실패."""


class Cancelled(AIError):
    pass


@dataclass
class Result:
    data: dict
    usage: dict = field(default_factory=dict)
    queries: list = field(default_factory=list)
    model: str = ""
    effort: str = ""


# ── 구독과 모델 조회 (아이디어는 보내지 않음) ───────────────────────────

NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
COMMANDS = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
LEGACY = {"provider": "claude", "model": "legacy", "effort": ""}
# 단계별 자동: 가벼운 단계(FAST)와 판단이 중요한 단계(SMART)에 쓸 모델. Claude는 기존 방식(sonnet/opus 별칭)이다.
# Codex와 Antigravity는 2026-12 기준 실제 목록에서 골랐다(설명 'Fast, go-to' / 'most capable', 추론 강도 범위).
AUTO = {"claude": {FAST: "sonnet", SMART: "opus"},
        "codex": {FAST: "gpt-6.2-sol", SMART: "gpt-6.3-astra"},
        "antigravity": {FAST: "gemini-4-carbon", SMART: "gemini-4-neon"}}
AUTO_NEEDS = ((FAST, "low"), (FAST, "medium"), (SMART, "medium"))
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
CLAUDE_FLAGS = ["--restricted", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"]
CODEX_FLAGS = ["-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"']
AGY_FLAGS = ["--settings", '{"useG1Credits": false}']
LOGIN = re.compile(r"not (?:logged|signed) in|login required|sign in|please log in|agy login|unauthenticated|/login", re.I)
UNSAFE = "추가 결제가 차단됐는지 확인할 수 없습니다. 계정에서 초과 사용과 추가 크레딧을 끄고 새로고침해 주세요."
UNSUPPORTED = "웹 검색이나 조사에 필요한 기능을 확인할 수 없는 모델입니다."
# 검색 단계에서 검색이 실행되지 않았을 때. 검색을 못 쓰는 모델은 시작 전 모델 확인(UNSUPPORTED)에서 걸러지므로,
# 여기서는 검색을 시도했다 실패한 경우와 이번 호출에서 검색하지 않은 경우를 나눈다.
SEARCH_FAILED = ("웹 검색을 시도했지만 모두 실패했습니다. 일시적인 검색 오류일 수 있으니 잠시 뒤 이 화면의 '이어서 조사하기'"
                 "(명령은 --resume)로 같은 조사를 다시 시도해 주세요.")
NO_SEARCH = ("이번 호출에서 AI가 웹 검색을 하지 않고 답해 그 답을 쓰지 않았습니다. 같은 설정으로 끝난 조사가 있다면 모델 문제는 아닙니다. "
             "이 화면의 '이어서 조사하기'(명령은 --resume)로 같은 조사를 다시 시도하고, 계속되면 다른 모델로 새 조사를 해 주세요.")
LIMIT = "구독 사용 한도에 닿았습니다. 한도가 풀린 뒤 다시 시도해 주세요."


class Blocked(Exception):
    def __init__(self, message, status="unavailable", reset=None):
        super().__init__(message)
        self.status, self.reset = status, reset


def command(provider="claude"):
    custom = os.getenv("IDEA_RESEARCHER_" + provider.upper())
    if custom:
        return shlex.split(custom)
    if os.getenv("IDEA_RESEARCHER_WEB"):  # Offline replay must never contact a real account
        return []
    return [COMMANDS[provider]]


def available(provider="claude"):
    args = command(provider)
    return bool(args and shutil.which(args[0]))


def _env():
    # Do not inherit API credentials, endpoint overrides or parent agent settings.
    keep = {"PATH", "HOME", "USER", "LANG", "LC_ALL", "TERM", "SHELL", "TMPDIR",
            "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CODEX_SQLITE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "SSL_CERT_FILE"}
    return {k: v for k, v in os.environ.items() if k in keep or k.startswith("FAKE_")}


def terminate(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def _login(provider):
    cmd = {"claude": "claude auth login", "codex": "codex login",
           "antigravity": """agy --settings '{"useG1Credits": false}' login"""}[provider]
    raise Blocked(f"터미널에서 {cmd} 명령으로 구독에 로그인하고 새로고침해 주세요.", "login")


def _metadata(provider, args, cwd, stdin=""):
    with subprocess.Popen(command(provider) + args, cwd=cwd, env=_env(), start_new_session=True,
                          text=True, stdin=-1, stdout=-1, stderr=-1) as proc:
        try:
            out, err = proc.communicate(stdin, timeout=20)
        finally:
            terminate(proc)
    if proc.returncode:
        if LOGIN.search(out + err) or re.search(r'"loggedIn"\s*:\s*false', out):
            _login(provider)
        raise ValueError
    return out


def _model(key, name, efforts, reason="", reset=None):
    if not re.fullmatch(r"[a-zA-Z0-9][\w.:-]*", key):
        raise ValueError
    if not isinstance(efforts, list) or not isinstance(name, str) or not name.strip():
        raise ValueError
    choices = [x for x in efforts if x in EFFORTS]
    if efforts and not choices:
        reason = UNSUPPORTED
    return dict(id=key, name=name, efforts=choices, reason=reason, resets_at=reset)


def _claude(cwd, info):
    account = json.loads(_metadata("claude", ["--restricted", "--safe-mode", "auth", "status", "--json"], cwd))
    if account.get("loggedIn") is False:
        _login("claude")
    if (account.get("loggedIn") is not True or account.get("authMethod") != "claude.ai"
            or account.get("apiProvider") != "firstParty" or account.get("subscriptionType") not in ("pro", "max")
            or account.get("apiKeySource") not in (None, "none", "oauth")):
        raise Blocked("개인 Claude 구독 로그인을 확인할 수 없습니다. claude auth status에서 로그인 방식을 확인해 주세요.")
    info["logged_in"] = True
    control = "".join(json.dumps(dict(type="control_request", request_id=k, request={"subtype": k})) + "\n"
                      for k in ("initialize", "get_usage"))
    raw = _metadata("claude", ["-p", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json",
                          *CLAUDE_FLAGS], cwd, control)
    replies = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("type") == "control_response" and msg["response"]["subtype"] == "success":
            reply = msg["response"]
            replies[reply["request_id"]] = reply["response"]
    usage = replies["get_usage"]
    limits = usage.get("rate_limits") or {}
    extra, spend = limits.get("extra_usage") or {}, limits.get("spend") or {}
    if (usage.get("rate_limits_available") is not True or usage.get("subscription_type") != account["subscriptionType"]
            or extra.get("is_enabled") is not False or extra.get("credits_can_pay") not in (None, "no", False)
            or spend.get("enabled") or spend.get("auto_reload") or usage.get("isUsingOverage")
            or limits.get("promo_credits") or not limits.get("five_hour")):
        raise Blocked(UNSAFE)
    exhausted = None
    for key in ("five_hour", "seven_day", "seven_day_oauth_apps"):
        window = limits.get(key)
        if window and (window.get("utilization") or 0) >= 100:
            exhausted = window
    models = {}
    for row in replies["initialize"]["models"]:
        key = row.get("resolvedModel") or row["value"]
        if key == "default" or row["value"] == "default":
            continue
        reason, reset = "", None
        family = key.split("-")[1] if key.startswith("claude-") else ""
        window = exhausted or limits.get("seven_day_" + family)
        if family not in ("haiku", "sonnet", "opus", "fable") or row.get("supportsWebSearch") is False:
            reason = UNSUPPORTED
        elif row.get("requiresExtraUsage") or row.get("available") is False:
            reason = "현재 구독으로 사용할 수 없습니다."
        elif window and (window.get("utilization") or 0) >= 100:
            reason, reset = LIMIT, window.get("resets_at")
        efforts = row["supportedEffortLevels"] if row.get("supportsEffort") else []
        models[key] = _model(key, row["displayName"], efforts, reason, reset)
        if row["value"] in ("opus", "sonnet"):
            info["aliases"][row["value"]] = key
    if exhausted:
        info["models"] = list(models.values())
        raise Blocked(LIMIT, "limit", exhausted.get("resets_at"))
    return list(models.values())


def _rpc(proc):
    inbox = queue.Queue()

    def read():
        for line in proc.stdout:
            inbox.put(line)
        inbox.put(None)

    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + 20

    def call(method, **params):
        request = dict(method=method, params=params)
        if method != "initialized":
            request["id"] = method
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        while "id" in request:
            delay = deadline - time.monotonic()
            if delay <= 0:
                raise TimeoutError
            raw = inbox.get(timeout=delay)
            if raw is None:
                raise ValueError
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("id") == method:
                if "error" in event:
                    if LOGIN.search(str(event["error"])):
                        _login("codex")
                    raise ValueError
                return event["result"]
    return call


def _codex(cwd, info):
    with subprocess.Popen(command("codex") + ["app-server", "-c", 'model_provider="openai"'], cwd=cwd, env=_env(), start_new_session=True,
                          text=True, stdin=-1, stdout=-1, stderr=subprocess.DEVNULL) as proc:
        try:
            call = _rpc(proc)
            call("initialize", clientInfo={"name": "idea_researcher", "version": "1"})
            call("initialized")
            account = call("account/read")["account"]
            if not account:
                _login("codex")
            if account.get("type") != "chatgpt" or account.get("planType") not in ("plus", "pro", "go", "prolite"):
                raise Blocked("개인 ChatGPT 구독을 확인할 수 없습니다. codex login status에서 로그인 방식을 확인해 주세요.")
            info["logged_in"] = True
            usage = call("account/rateLimits/read")
            limits = usage["rateLimits"]
            credits = limits.get("credits") or {}
            for window in (usage.get("rateLimitsByLimitId") or {}).values():
                other = window.get("credits") or {}
                if other.get("hasCredits") or other.get("unlimited") or float(other.get("balance") or 0) != 0:
                    raise Blocked(UNSAFE)
            if (credits.get("hasCredits") is not False or credits.get("unlimited") is not False
                    or float(credits.get("balance") or 0) != 0):
                raise Blocked(UNSAFE)
            exhausted = None
            for window in ("primary", "secondary"):
                bucket = limits.get(window)
                if bucket and (bucket.get("usedPercent") or 0) >= 100:
                    exhausted = bucket
            limited = exhausted or usage.get("ordinaryUsageAllowed") is False or limits.get("rateLimitReachedType")
            if not limited and (usage.get("ordinaryUsageAllowed") is not True or limits.get("spendControlReached")):
                raise Blocked(UNSAFE)
            reset = (exhausted or {}).get("resetsAt") if limited else None
            models, cursor = [], None
            while True:
                page = call("model/list", cursor=cursor)
                for row in page["data"]:
                    if row.get("hidden"):
                        continue
                    key = row["model"]
                    usable = (re.match(r"gpt-(?:[5-9]|[1-9]\d)(?:\.|-)", key) and "text" in row["inputModalities"]
                              and row.get("supportsWebSearch") is not False and row.get("available") is not False)
                    efforts = [e["reasoningEffort"] for e in row["supportedReasoningEfforts"]]
                    reason = (LIMIT if limited else "") if usable else UNSUPPORTED
                    models.append(_model(key, row["displayName"], efforts, reason, reset if reason == LIMIT else None))
                cursor = page.get("nextCursor")
                if not cursor:
                    if limited:
                        info["models"] = models
                        raise Blocked(LIMIT, "limit", reset)
                    return models
        finally:
            terminate(proc)


def _agy(cwd, info):
    def query(*args):
        return _metadata("antigravity", [*AGY_FLAGS, *args], cwd)
    with ThreadPoolExecutor(2) as pool:
        listing = pool.submit(query, "models")
        usage = json.loads(query("usage", "--json"))
        if usage.get("status") != "SUCCESS":
            if LOGIN.search(str(usage.get("error"))):
                _login("antigravity")
            raise ValueError
        groups = usage["command"]["data"]["groups"]
        if (not groups or usage.get("useG1Credits") or usage.get("command", {}).get("data", {}).get("useG1Credits")
                or usage.get("apiKeySource") not in (None, "none")):
            raise Blocked(UNSAFE)
        info["logged_in"] = True
        lines = listing.result().splitlines()
    models = {}
    for line in lines:
        if "\t" not in line:
            continue
        key, label = (part.strip() for part in line.split("\t", 1))
        base, _, effort = key.rpartition("-")
        if effort not in EFFORTS:
            base, effort = key, ""
        name = re.sub(r" \(" + effort + r"\)$", "", label, flags=re.I) if effort else label
        if base not in models:
            group = next((g for g in groups if name in [x.strip() for x in g["description"].split(":", 1)[-1].split(",")]), None)
            reason, reset = "", None
            if not re.match(r"(gemini-\d|claude-(opus|sonnet|haiku)|gpt-\d)", base):
                reason = UNSUPPORTED
            elif not group or not group.get("buckets"):
                reason = "이 모델의 구독 한도를 확인할 수 없습니다."
            else:
                for bucket in group["buckets"]:
                    frac = bucket.get("remaining_fraction")
                    if not isinstance(frac, (int, float)) or isinstance(frac, bool) or frac <= 0:
                        reason, reset = LIMIT, bucket.get("reset_time")
                        break
            models[base] = _model(base, name, [], reason, reset)
        if effort and effort not in models[base]["efforts"]:
            models[base]["efforts"].append(effort)
    for row in models.values():
        row["efforts"].sort(key=EFFORTS.index)
    return list(models.values())


def probe(provider):
    info = dict(provider=provider, installed=False, logged_in=None, status="failed", models=[], aliases={},
                message="구독 상태나 모델 목록 확인에 실패했습니다. 연결과 CLI 버전을 확인하고 새로고침해 주세요.")
    try:
        if not available(provider):
            raise Blocked(f"{NAMES[provider]}를 설치하고 터미널에서 {COMMANDS[provider]} 명령을 확인해 주세요.", "missing")
        info["installed"] = True
        with tempfile.TemporaryDirectory() as tmp:
            cwd = None if os.getenv("IDEA_RESEARCHER_" + provider.upper()) else tmp
            models = {"claude": _claude, "codex": _codex, "antigravity": _agy}[provider](cwd, info)
        if not models:
            raise ValueError
        info["models"] = models
        if all(m["reason"] for m in models):
            if any(m["reason"] == LIMIT for m in models):
                raise Blocked(LIMIT, "limit", next(m["resets_at"] for m in models if m["reason"] == LIMIT))
            raise Blocked("사용할 수 있는 모델이 없습니다. 모델별 제한을 확인해 주세요.")
        info.update(status="ready", message="")
    except Blocked as error:
        info.update(status=error.status, message=str(error), resets_at=error.reset)
        if error.status == "login":
            info["logged_in"] = False
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, queue.Empty, subprocess.SubprocessError):
        pass
    return info


def is_auto(settings):
    """단계별 자동인지. Claude는 기존 방식(legacy), 다른 공급자는 auto."""
    return settings == LEGACY or (settings.get("provider") in ("codex", "antigravity")
                                  and settings.get("model") == "auto" and settings.get("effort") == "")


def normalize(settings):
    """Claude의 auto는 기존 Claude 방식과 같다."""
    if isinstance(settings, dict) and settings.get("provider") == "claude" and settings.get("model") == "auto" \
            and settings.get("effort", "") == "":
        return dict(LEGACY)
    return settings


def resolve(settings, role, effort, info=None):
    """이 단계에 실제로 보낼 (모델, 추론 강도). 직접 고른 모델은 모든 단계에 그대로 쓴다."""
    if not is_auto(settings):
        return settings["model"], settings["effort"]
    model = AUTO[settings["provider"]][role]
    return ((info or {}).get("aliases") or {}).get(model, model), effort


def auto_plan(provider, info=None):
    """선택 화면에 보일 단계별 자동 구성: [(역할, 모델, 추론 강도)]."""
    return [(role, resolve(LEGACY if provider == "claude" else {"provider": provider, "model": "auto", "effort": ""},
                           role, effort, info)[0], effort) for role, effort in AUTO_NEEDS]


def validate(settings, info=None):
    if not isinstance(settings, dict) or settings.keys() != LEGACY.keys() or not all(isinstance(v, str) for v in settings.values()):
        raise Blocked("공급자와 모델, 추론 강도를 확인해 주세요.")
    provider = settings["provider"]
    if provider not in NAMES:
        raise Blocked("지원하지 않는 공급자입니다.")
    if settings["model"] in ("legacy", "auto") and not is_auto(settings):
        raise Blocked("단계별 자동에서는 추론 강도를 따로 고를 수 없습니다.")
    info = info or probe(provider)
    if info["status"] != "ready":
        raise Blocked(info["message"], info["status"], info.get("resets_at"))
    choices = [(settings["model"], settings["effort"])]
    if is_auto(settings):
        choices = [(info["aliases"].get(m, None if provider == "claude" else m), e) for _, m, e in auto_plan(provider)]
    for key, effort in choices:
        row = next((m for m in info["models"] if m["id"] == key), None)
        if not row:
            if is_auto(settings):
                raise Blocked(f"단계별 자동에 필요한 모델({key or '확인 안 됨'})을 사용할 수 없습니다. 다른 모델로 바꿔 쓰지 않습니다. "
                              "모델 목록을 새로고침하거나 모델을 직접 골라 주세요.")
            raise Blocked("선택한 모델을 사용할 수 없습니다. 구독과 모델 목록을 확인해 주세요.")
        if row["reason"]:
            prefix = f"단계별 자동에 필요한 {row['name']}: " if is_auto(settings) and settings != LEGACY else ""
            raise Blocked(prefix + row["reason"], "limit" if row["reason"] == LIMIT else "unavailable", row["resets_at"])
        if effort not in (row["efforts"] or [""]):
            if is_auto(settings) and settings != LEGACY:
                raise Blocked(f"단계별 자동에 필요한 {row['name']}의 추론 강도({effort})를 쓸 수 없습니다. 모델을 직접 골라 주세요.")
            raise Blocked("이 모델에서 지원하지 않는 추론 강도입니다. 모델 목록을 새로고침해 주세요.")
    return info


# ── 조사 요청과 사용량 집계 ──────────────────────────────────────────

def zero():
    return dict.fromkeys(USAGE_KEYS, 0)


def add(a, b):
    total = {k: a.get(k, 0) + (b or {}).get(k, 0) for k in USAGE_KEYS}
    estimate = a.get("estimated", 0) + (b or {}).get("estimated", 0)
    if estimate:
        total["estimated"] = estimate
    return total


def tokens(usage, provider="claude"):
    """Claude의 기존 가중치만 유지한다. 다른 공급자의 캐시 읽기는 전부 한 번씩 센다."""
    cached = usage["cache_read"] / 10 if provider == "claude" else usage["cache_read"]
    return round(usage["input"] + usage["output"] + usage["cache_write"] + cached) + usage.get("estimated", 0)


def _usage_of(raw):
    return {"input": raw.get("input_tokens") or 0, "output": raw.get("output_tokens") or 0,
            "cache_write": raw.get("cache_creation_input_tokens") or 0,
            "cache_read": raw.get("cache_read_input_tokens") or raw.get("cache_read_tokens") or 0}


LIMIT_TEXT = re.compile(r"(hit|reached|exceeded) your .{0,40}limit|usage limit|limit reached|out of .{0,20}usage|rate.?limit|quota|resource.exhausted|\b429\b", re.I)
TOOL_LIMIT_TEXT = re.compile(r"you've hit your .{0,30}limit\s*[·•-]\s*resets|web search error:.*(?:limit|429)", re.I)
LOGIN_TEXT = re.compile(r"not logged in|/login|invalid api key|authentication|oauth", re.I)


def check(schema, value, path="답"):
    """JSON 스키마 중 이 도구가 쓰는 만큼만 검사한다. 틀리면 AIError."""
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}
    kind = schema.get("type")
    if kind and (not isinstance(value, kinds[kind]) or (kind in ("integer", "number") and isinstance(value, bool))):
        raise AIError(f"AI의 답 형식이 잘못됐습니다: {path}")
    if "enum" in schema and value not in schema["enum"]:
        raise AIError(f"AI의 답에 알 수 없는 값이 있습니다: {path}")
    if kind == "object":
        for key in schema.get("required", []):
            if key not in value:
                raise AIError(f"AI의 답에 빠진 항목이 있습니다: {path}.{key}")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                check(sub, value[key], f"{path}.{key}")
    elif kind == "array":
        if schema.get("minItems") and not value:
            raise AIError(f"AI의 답에 필요한 항목이 비어 있습니다: {path}")
        for i, item in enumerate(value):
            check(schema.get("items", {}), item, f"{path}[{i}]")


def run(prompt, schema, system, model=FAST, effort="low", search=False, cancel=None, settings=None):
    selected = LEGACY if settings is None else settings
    try:
        info = validate(selected)
    except Blocked as exc:
        if exc.status == "limit":
            raise LimitReached(str(exc), exc.reset)
        raise Unavailable(str(exc))
    if cancel and cancel.is_set():
        raise Cancelled("사용자가 멈췄습니다.")
    provider = selected["provider"]
    role = SMART if model == SMART else FAST
    model, effort = resolve(selected, role, effort)
    if provider == "claude" and selected == LEGACY:
        sent_model = info["aliases"].get(model, model)
    else:
        sent_model = model
    try:
        result = _run(provider, model, effort, prompt, schema, system, search, cancel, info)
    except AIError as error:
        error.model, error.effort = sent_model, effort
        raise
    result.model, result.effort = sent_model, effort
    return result


def _run(provider, model, effort, prompt, schema, system, search, cancel, info):
    with tempfile.TemporaryDirectory() as tmp:
        run_cwd = None if os.getenv("IDEA_RESEARCHER_" + provider.upper()) else tmp
        args = command(provider)
        spec = json.dumps(schema, ensure_ascii=False)
        if provider == "claude":
            tool = "WebSearch" if search else ""
            args += ["-p", "--output-format", "stream-json", "--verbose", "--model", model,
                     *CLAUDE_FLAGS, "--disable-slash-commands", "--tools", tool,
                     "--system-prompt", system, "--json-schema", spec]
            if effort:
                args += ["--effort", effort]
            if search:
                args += ["--allowedTools", tool]
            model = info["aliases"].get(model, model)
        else:
            instruction = ("반드시 내장 웹 검색 도구로 검색하라. 다른 도구는 쓰지 마라." if search
                           else "도구를 사용하지 마라. 제공된 자료만 분석하라.")
            prompt = system + "\n" + instruction + "\n" + prompt
            if provider == "codex":
                path = Path(tmp) / "schema.json"
                path.write_text(spec, encoding="utf-8")
                if search:
                    args += ["--search"]
                args += ["exec", "--ignore-user-config", "--ignore-rules", "--ephemeral", "--skip-git-repo-check",
                         "--json", "-s", "read-only", *CODEX_FLAGS, "-m", model, "--output-schema", str(path)]
                if not search:
                    args += ["-c", 'web_search="disabled"']
                if effort:
                    args += ["-c", f'model_reasoning_effort="{effort}"']
                args += ["-"]
            else:
                if effort:
                    model += "-" + effort
                    args += ["--effort", effort]
                args += [*AGY_FLAGS, "--no-server", "--sandbox", "--disable-slash-commands", "--model", model,
                         "--output-format", "stream-json", "--input-format", "stream-json",
                         "--json-schema", spec, "-p", ""]
                prompt = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}},
                                    ensure_ascii=False) + "\n"
        return _invoke(provider, args, run_cwd, prompt, schema, search, cancel, model)


def _invoke(provider, args, run_cwd, prompt, schema, search, cancel, model):
    name = NAMES[provider]
    errfile = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errfile,
                                env=_env(), cwd=run_cwd, start_new_session=True)
    except OSError:
        errfile.close()
        raise Unavailable(f"{name} 명령을 실행할 수 없습니다. 설치와 입력 크기를 확인해 주세요.")

    lines = queue.Queue()

    def read():
        with proc.stdout:
            for raw in proc.stdout:
                lines.put(raw)
        lines.put(None)

    def write():
        try:
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
        except OSError:
            pass

    threading.Thread(target=read, daemon=True).start()
    threading.Thread(target=write, daemon=True).start()

    partial, final, queries, limit = {}, None, [], None
    answer, failure, saw_init, claude_searches = "", "", False, []
    search_errors = 0  # 실패한 검색 수

    def metered():
        if not final:
            return None
        try:
            if provider == "claude":
                usage = _model_usage(final)
            else:
                raw = final["usage"]
                usage = _usage_of(raw)
                if provider == "codex":
                    usage["cache_read"] = raw.get("cached_input_tokens") or 0
                    usage["input"] -= usage["cache_read"]
                if not all(type(raw.get(k)) is int and raw[k] >= 0 for k in ("input_tokens", "output_tokens")):
                    return None
            if usage and all(type(n) is int and n >= 0 for n in usage.values()) and any(usage.values()):
                return usage
        except (AttributeError, KeyError, TypeError):
            pass
        return None

    def fail(error):
        usage = metered()
        if not usage:
            usage = zero()
            for one in partial.values():
                if all(type(n) is int and n >= 0 for n in one.values()):
                    usage = add(usage, one)
        error.usage = usage if any(usage.values()) else {}
        return error

    try:
        last = time.monotonic()
        while True:
            if cancel and cancel.is_set():
                raise fail(Cancelled("사용자가 멈췄습니다."))
            try:
                raw = lines.get(timeout=0.3)
            except queue.Empty:
                if time.monotonic() - last > IDLE_TIMEOUT:
                    raise fail(Unavailable(f"{name} 응답 시간이 초과됐습니다."))
                continue
            if raw is None:
                break
            last = time.monotonic()
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if provider == "codex":
                item = event.get("item") or {}
                if kind == "model.rerouted" or (event.get("model") and event["model"] != model):
                    raise fail(Unavailable("선택한 모델과 실행 모델이 달라 멈췄습니다."))
                if kind == "item.completed" and item.get("type") == "web_search":
                    action = item.get("action") or {}
                    if action.get("type") == "search" and not item.get("error"):
                        queries.extend(action.get("queries") or [item.get("query") or action.get("query")])
                    if item.get("error"):
                        search_errors += 1
                        if LIMIT_TEXT.search(str(item["error"])):
                            limit = LimitReached(f"{name} {LIMIT}")
                elif kind == "item.completed" and item.get("type") == "agent_message":
                    answer = item.get("text")
                elif kind == "turn.completed":
                    final = {**event, "result": answer}
                elif kind in ("turn.failed", "error"):
                    failure = str(event.get("error") or event.get("message"))
                    if LIMIT_TEXT.search(failure):
                        limit = LimitReached(f"{name} {LIMIT}")
                continue
            if provider == "antigravity":
                step = event.get("step_update") or {}
                if event.get("event") == "init":
                    saw_init = True
                    init = event["init"]
                    if init.get("model") != model or init.get("useG1Credits"):
                        raise fail(Unavailable("Antigravity 모델 또는 크레딧 설정을 확인할 수 없습니다."))
                    if search and "search_web" not in init.get("tools", []):
                        raise fail(Unavailable(UNSUPPORTED))
                if step.get("usage"):
                    partial[step.get("step_index")] = _usage_of(step["usage"])
                if step.get("tool_name") == "search_web":
                    if step.get("state") == "DONE":
                        queries.append(((step.get("tool_info") or {}).get("parameters") or {}).get("query"))
                    elif step.get("state") in ("ERROR", "FAILED"):
                        search_errors += 1
                        failure = str(step.get("error"))
                        if LIMIT_TEXT.search(failure):
                            limit = LimitReached(f"{name} {LIMIT}")
                if event.get("event") == "result":
                    final = event["result"]
                    if final.get("status") != "SUCCESS":
                        failure = str(final.get("error") or final.get("response") or "error")
                        final["is_error"] = True
                continue
            if kind == "system" and event.get("subtype") == "init":
                if event.get("model") and event["model"] != model:
                    raise fail(Unavailable("선택한 Claude 모델과 실행 모델이 달라 멈췄습니다."))
                if event.get("apiKeySource") not in (None, "none", "oauth"):
                    raise fail(Unavailable("Claude Code가 구독이 아닌 API 키로 실행되려 해서 멈췄습니다. 구독으로 로그인해 주세요."))
            elif kind == "rate_limit_event":
                info = event.get("rate_limit_info") or {}
                if info.get("status") == "rejected" or info.get("isUsingOverage"):
                    limit = LimitReached("Claude Code 구독의 사용 한도에 닿았습니다.", info.get("resetsAt"))
                    if info.get("isUsingOverage"):  # 한도를 넘어 추가 결제로 이어지기 전에 끊는다
                        raise fail(limit)
            elif kind == "assistant":
                message = event.get("message") or {}
                if message.get("usage"):
                    partial[message.get("id")] = _usage_of(message["usage"])
                if event.get("error") == "rate_limit":
                    limit = limit or LimitReached("Claude Code 구독의 사용 한도에 닿았습니다.")
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "WebSearch":
                        query = (block.get("input") or {}).get("query")
                        if query:
                            claude_searches.append((block.get("id"), query))
            elif kind == "user":
                # WebSearch 보조 호출이 한도에 걸려도 바깥 응답은 성공으로 끝날 수 있어 도구 결과를 직접 확인한다.
                tool_res = event.get("tool_use_result")
                if isinstance(tool_res, str) and (TOOL_LIMIT_TEXT.search(tool_res) or LIMIT_TEXT.match(tool_res)):
                    raise fail(limit or LimitReached("Claude Code 구독의 사용 한도에 닿았습니다."))
                for block in (event.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        content = block.get("content")
                        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                        if (block.get("is_error") and LIMIT_TEXT.search(text)) or TOOL_LIMIT_TEXT.search(text):
                            raise fail(limit or LimitReached("Claude Code 구독의 사용 한도에 닿았습니다."))
                        if block.get("is_error"):
                            search_errors += 1
                            tid = block.get("tool_use_id")
                            if tid is not None:
                                claude_searches = [pair for pair in claude_searches if pair[0] != tid]
                            elif claude_searches:
                                claude_searches.pop()
            elif kind == "result":
                final = event
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    except (TypeError, KeyError, AttributeError, IndexError):
        raise fail(Unavailable(f"{name} 응답을 확인할 수 없습니다. CLI 버전을 확인해 주세요."))
    finally:
        terminate(proc)
        errfile.seek(0)
        stderr = errfile.read().decode("utf-8", "replace").strip()
        errfile.close()

    if not isinstance(final, dict):
        final = None
    if limit or proc.returncode or final is None or final.get("is_error") or final.get("subtype", "success") != "success":
        text = failure or str((final or {}).get("result") or "") or stderr
        if limit or LIMIT_TEXT.search(text) or (final or {}).get("api_error_status") == 429:
            raise fail(limit or LimitReached(f"{name} {LIMIT}"))
        if LOGIN_TEXT.search(text) or LOGIN.search(text):
            raise fail(Unavailable(f"{name} 구독에 다시 로그인해 주세요."))
        raise fail(Unavailable(f"{name}에서 답을 받지 못했습니다. 모델 사용 가능 여부와 구독 상태를 확인해 주세요."))
    if provider == "antigravity" and not saw_init:
        raise fail(Unavailable("Antigravity 모델 또는 크레딧 설정을 확인할 수 없습니다."))
    if not metered():
        raise fail(Unavailable("사용량을 확인할 수 없어 멈췄습니다. CLI의 토큰 보고 기능을 확인해 주세요."))
    if provider == "claude":
        queries = [q for _, q in claude_searches]
    queries = [q for q in queries if isinstance(q, str) and q.strip()]
    if search and not queries:
        raise fail(Unavailable(SEARCH_FAILED if search_errors else NO_SEARCH))
    data = final.get("structured_output")
    if data is None:
        try:
            data = json.loads(final.get("result") or final.get("response") or "")
        except (ValueError, TypeError):
            raise fail(AIError("AI의 답을 읽을 수 없습니다."))
    try:
        # 녹화된 웹 자료와 함께 쓰는 응답은 이전 형식일 수 있다. 실제 호출에는 요청한 스키마 그대로 적용한다.
        check(prompts.recorded_schema(schema, data) if os.getenv("IDEA_RESEARCHER_WEB") else schema, data)
    except AIError as error:
        raise fail(error)
    return Result(data, metered(), queries)


def _model_usage(final):
    """검색에 쓰인 보조 모델까지 포함한 사용량."""
    models = final.get("modelUsage") or {}
    if models:
        if not all(type(m.get(k)) is int and m[k] >= 0 for m in models.values() for k in ("inputTokens", "outputTokens")):
            return None
        return {"input": sum(m.get("inputTokens", 0) for m in models.values()),
                "output": sum(m.get("outputTokens", 0) for m in models.values()),
                "cache_write": sum(m.get("cacheCreationInputTokens", 0) for m in models.values()),
                "cache_read": sum(m.get("cacheReadInputTokens", 0) for m in models.values())}
    raw = final.get("usage") or {}
    if all(type(raw.get(k)) is int and raw[k] >= 0 for k in ("input_tokens", "output_tokens")):
        return _usage_of(raw)
    return None
