"""Metadata commands for the recorded CLI replay. No account access."""
import json
import os
import sys
from pathlib import Path


def reply(value):
    print(json.dumps(value), flush=True)


def metadata(provider, args, fault):
    if os.getenv("FAKE_TRACE"):
        with open(os.environ["FAKE_TRACE"], "a") as f:
            f.write(json.dumps([provider, args, [k for k in os.environ if "API_KEY" in k]]) + "\n")
    if provider == "antigravity":
        assert json.loads(args[args.index("--settings") + 1]) == {"useG1Credits": False}
    if fault == "offline":
        sys.exit(1)
    if fault == "logout" and provider != "codex":
        print("Not logged in", file=sys.stderr)
        sys.exit(1)
    paid, limit = fault == "paid", fault == "quota"
    strong = fault not in ("removed", "nostrong")  # 단계별 자동의 강한 모델
    missing, empty = fault == "removed", fault == "badlist"
    if "auth" in args:
        reply(dict(loggedIn=True, apiProvider="firstParty", subscriptionType="pro",
                   authMethod="apiKey" if fault == "api" else "claude.ai"))
    elif provider == "claude" and "--input-format" in args:
        models = [dict(value=k, resolvedModel="claude-" + k + "-5", displayName=k.title(), supportsEffort=True,
                       supportedEffortLevels=["low", "medium", "high"]) for k in ("sonnet", "opus")]
        if missing:
            models.pop()
        else:
            models.append(dict(value="haiku", resolvedModel="claude-haiku-4-5", displayName="Haiku 4.5"))
        limits = dict(extra_usage=dict(is_enabled=paid), five_hour=dict(utilization=100 if limit else 2))
        for line in sys.stdin:
            key = json.loads(line)["request_id"]
            if fault == "noisy":
                print("warning: stray cli stdout line", flush=True)
            result = dict(models=[] if empty else models) if key == "initialize" else dict(
                subscription_type="pro", rate_limits_available=fault != "unknown", rate_limits=limits)
            reply(dict(type="control_response", response=dict(request_id=key, subtype="success", response=result)))
    elif "app-server" in args:
        models = [dict(model="gpt-6-sol", displayName="GPT 6 Sol", inputModalities=["text"],
                       supportedReasoningEfforts=[dict(reasoningEffort=v) for v in ["low", "high"]])]
        if not missing:
            models.append(dict(models[0], model="gpt-6-astra", displayName="GPT 6 Astra",
                               supportedReasoningEfforts=[dict(reasoningEffort="medium")]))
        models.append(dict(models[0], model="gpt-6.2-sol", displayName="GPT-6.2-Sol",
                           supportedReasoningEfforts=[dict(reasoningEffort=v) for v in ["low", "medium", "high"]]))
        if strong:
            models.append(dict(models[0], model="gpt-6.3-astra", displayName="GPT-6.3-Astra",
                               supportedReasoningEfforts=[dict(reasoningEffort=v) for v in ["low", "medium", "high"]]))
        for line in sys.stdin:
            req = json.loads(line)
            if "id" not in req:
                continue
            value = {"initialize": {}, "account/read": dict(account=None if fault == "logout" else dict(type="apiKey" if fault == "api" else "chatgpt", planType="plus")),
                     "account/rateLimits/read": dict(ordinaryUsageAllowed=not limit, rateLimits=dict(
                         credits={} if fault == "unknown" else dict(hasCredits=paid, unlimited=False))),
                     "model/list": dict(data=[] if empty else models)}[req["method"]]
            if fault == "noisy":
                print("warning: stray rpc stdout line", flush=True)
            reply(dict(id=req["id"], result=value))
    elif "models" in args:
        if not empty:
            print("gemini-4-carbon-high\tGemini 4 Carbon (High)")
            print("gemini-4-carbon-low\tGemini 4 Carbon (Low)")
            print("gemini-4-carbon-medium\tGemini 4 Carbon (Medium)")
            print("gemini-pro-orchestrator\tOrchestrator")
            if strong:
                print("gemini-4-neon-medium\tGemini 4 Neon (Medium)")
    elif "usage" in args:
        group = dict(description="Models within this group: Gemini 4 Carbon, Gemini 4 Neon, Orchestrator",
                     buckets=[dict(remaining_fraction=0 if limit else .5)])
        reply(dict(status="SUCCESS", useG1Credits=paid, command=dict(data=dict(groups=[] if fault in ("api","unknown") else [group]))))
    else:
        return
    sys.exit()
