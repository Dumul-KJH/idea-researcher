"""조사 흐름.

AI 호출과 페이지 열기는 모두 이름 붙은 '단계'이고, 끝난 단계의 결과는 state["steps"]에 저장된다.
이어서 하기는 흐름을 처음부터 다시 실행하는 것이다. 끝난 단계는 저장된 결과를 그대로 돌려주므로 다시 하지 않는다.
"""
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from . import ai, prompts, store, web

MAX_ROUNDS = 5
PARALLEL = 4
PAGES_PER_DIRECTION = 9
VERIFY_CHUNK = 25

# deep 레벨. plan: 처음 정할 방향 수, rounds: 최대 회차, next: 검토가 낼 새 방향 수 한도, searches: 방향마다 검색 수,
# pages: 방향마다 직접 열 자료 수, expected: Claude Code 기준 예상 사용량, budget: 기본 상한. 레벨 5는 예전 deep 그대로다.
LEVELS = {
    1: dict(n=1, plan=3, min_plan=3, rounds=1, next=3, searches="2~3", pages=5, expected=[300_000, 900_000], budget=1_500_000),
    2: dict(n=2, plan=5, min_plan=4, rounds=2, next=3, searches="3~4", pages=6, expected=[600_000, 1_800_000], budget=3_000_000),
    3: dict(n=3, plan=7, min_plan=5, rounds=3, next=4, searches="3~5", pages=7, expected=[1_000_000, 3_000_000], budget=4_500_000),
    4: dict(n=4, plan=10, min_plan=6, rounds=4, next=5, searches="4~6", pages=8, expected=[1_800_000, 4_500_000], budget=6_500_000),
    5: dict(n=5, plan=12, min_plan=6, rounds=MAX_ROUNDS, next=6, searches="4~6", pages=PAGES_PER_DIRECTION,
            expected=[3_000_000, 6_500_000], budget=8_000_000),
}
LEVELS[5]["plan_text"] = 10  # 예전 deep은 10개를 부탁하고 6~12개를 받았다
DEFAULT_LEVEL = 3

# 단계 종류 → (화면 이름, 역할, 추론 강도). 단계별 자동(기존 Claude 방식 포함)에서 쓰는 구성이다.
STAGES = {
    "intent": ("의도 파악", ai.FAST, "medium"), "intent2": ("답변 반영", ai.FAST, "medium"),
    "s_search": ("오픈소스 검색", ai.FAST, "low"), "s_judge": ("후보 비교와 추천", ai.FAST, "medium"),
    "s_fix": ("추천 수정", ai.FAST, "medium"), "plan": ("조사 계획", ai.SMART, "medium"),
    "search": ("검색", ai.FAST, "low"), "extract": ("자료 읽기", ai.FAST, "low"), "review": ("회차 검토", ai.SMART, "medium"),
    "rereview": ("레벨 올려 다음 방향 다시 정하기", ai.SMART, "medium"),
    "core": ("핵심 비교", ai.SMART, "medium"), "report": ("보고서 작성", ai.SMART, "medium"),
    "verify": ("출처 재확인", ai.FAST, "medium"),
}

# 상한을 넘기지 않도록 시작 전에 잡아 두는 단계별 예상 사용량. 실제로 더 쓰면 그 값으로 올린다.
EXPECTED = {"intent": 15_000, "intent2": 15_000, "plan": 15_000, "search": 120_000, "extract": 45_000, "review": 40_000, "rereview": 40_000,
            "core": 50_000, "report": 60_000, "verify": 30_000}


class BudgetReached(Exception):
    pass


class Runner:
    def __init__(self, state):
        self.state = state
        self.provider = state["settings"]["provider"]
        self.level = LEVELS.get(state.get("level") or 5, LEVELS[5])
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.shutdown = False
        self.reserved = 0
        costs = state.setdefault("costs", {})
        self.expected = {k: max([n, *costs.get(k, [])]) for k, n in EXPECTED.items()}

    # ── 바탕 ────────────────────────────────────────

    def save(self):
        with self.lock:
            store.save(self.state)

    def log(self, text):
        with self.lock:
            self.state["log"] = (self.state["log"] + [{"at": store.now(), "text": text}])[-300:]
            store.save(self.state)

    def ask(self, key, request, label, search=False):
        """AI 단계 하나. request는 (지시문, 스키마)를 만드는 함수. 모델과 추론 강도는 STAGES에서 정한다."""
        steps = self.state["steps"]
        if key in steps:
            return steps[key]
        kind = key.split(":")[0]
        _, role, effort = STAGES[kind]
        options = dict(model=role, effort=effort, search=search)
        guess = self.expected.get(kind, 0)
        with self.lock:
            if self.cancel.is_set():
                raise ai.Cancelled("사용자가 멈췄습니다.")
            if self.state["mode"] == "deep" and kind in EXPECTED:
                if ai.tokens(self.state["usage"], self.provider) + self.reserved + guess > self.state["budget"]:
                    raise BudgetReached
            self.reserved += guess
        try:
            prompt, schema = request()
            for attempt in (1, 2):
                try:
                    result = ai.run(prompt, schema, prompts.SYSTEM, cancel=self.cancel, settings=self.state["settings"], **options)
                    break
                except ai.AIError as error:
                    if error.usage is not None:
                        self._spend(kind, error.usage or {**ai.zero(), "estimated": guess or 15_000}, error.model, error.effort)
                        self.save()
                    if attempt == 2 or isinstance(error, (ai.LimitReached, ai.Unavailable, ai.Cancelled)):
                        raise
                    with self.lock:
                        if self.state["mode"] == "deep":
                            extra = max(0, self.expected[kind] - guess)
                            if ai.tokens(self.state["usage"], self.provider) + self.reserved + extra > self.state["budget"]:
                                raise BudgetReached
                            self.reserved += extra
                            guess += extra
                    self.log(f"{label}: 답이 올바르지 않아 한 번 더 시도합니다.")
            with self.lock:
                data = dict(result.data)
                if search:
                    data["queries"] = result.queries
                self._spend(kind, result.usage, result.model, result.effort)
                steps[key] = data
            self.log(label)
            return data
        finally:
            with self.lock:
                self.reserved -= guess

    def _spend(self, kind, usage, model="", effort=""):
        with self.lock:
            self.state["usage"] = ai.add(self.state["usage"], usage)
            self.state["calls"] += 1
            row = self.state.setdefault("stages", {}).setdefault(
                f"{kind}|{model}|{effort}", {"kind": kind, "model": model, "effort": effort, "calls": 0, "usage": ai.zero()})
            row["calls"] += 1
            row["usage"] = ai.add(row["usage"], usage)
            if usage:
                self.state.setdefault("costs", {}).setdefault(kind, []).append(ai.tokens(usage, self.provider))
            if usage and kind in self.expected:
                self.expected[kind] = max(self.expected[kind], ai.tokens(usage, self.provider))

    def each(self, jobs):
        """여러 단계를 함께 실행한다. 하나라도 멈추면 새로 시작하지 않고, 이미 시작한 것은 마저 저장한다."""
        stop = threading.Event()

        def guarded(job):
            if stop.is_set():
                return None
            try:
                return job()
            except BaseException:
                stop.set()
                raise
        with ThreadPoolExecutor(PARALLEL) as pool:
            futures = [pool.submit(guarded, job) for job in jobs]
        errors = [f.exception() for f in futures if f.exception()]
        if errors:
            rank = lambda e: 0 if isinstance(e, ai.LimitReached) else 1 if isinstance(e, ai.Cancelled) else 2 if isinstance(e, BudgetReached) else 3
            errors.sort(key=rank)
            raise errors[0]
        return [f.result() for f in futures]

    def open_pages(self, key, urls, limit=None):
        """주소들을 직접 연다. 같은 조사에서 한 번 연 주소는 다시 열지 않는다. 페이지 id 목록을 돌려준다."""
        steps = self.state["steps"]
        if key in steps:
            return steps[key]
        pages = self.state["pages"]
        queue = list(urls)
        fresh = []

        def take(n):
            """아직 열지 않은 주소를 n개까지 골라 자리를 잡는다."""
            picked = []
            with self.lock:
                known = {web.normalize(p["url"]) or p["url"] for p in pages.values()}
                while queue and (n is None or len(picked) < n):
                    url = web.normalize(queue.pop(0))
                    if url and url not in known:
                        known.add(url)
                        pid = f"P{len(pages) + 1}"
                        pages[pid] = {"url": url, "title": "", "ok": False, "reason": "아직 열지 않음"}
                        picked.append(pid)
            return picked

        def visit(pid):
            if self.cancel.is_set():
                return
            try:
                page = web.open_page(pages[pid]["url"])
                store.save_page(self.state["id"], {"id": pid, **page})
                found = {"url": page["url"], "title": page["title"], "ok": True, "reason": ""}
            except web.CannotOpen as error:
                found = {**pages[pid], "reason": str(error)}
            except Exception:  # 깨진 페이지 하나 때문에 조사 전체가 멈추지 않게 한다
                found = {**pages[pid], "reason": "페이지를 읽지 못함"}
            with self.lock:
                pages[pid] = found
        # 열지 못한 페이지가 있으면 다음 주소로 채운다. 한도는 실제로 연 자료 수이고, 시도는 한도의 두 배까지만 한다.
        batch = take(limit)
        while batch:
            fresh += batch
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(visit, batch))
            if limit is None or self.cancel.is_set():
                break
            need = min(limit - sum(pages[p]["ok"] for p in fresh), 2 * limit - len(fresh))
            batch = take(need) if need > 0 else []
        with self.lock:
            if self.cancel.is_set():
                for pid in fresh:
                    pages.pop(pid, None)
                raise ai.Cancelled("사용자가 멈췄습니다.")
            steps[key] = fresh
        return fresh

    def excerpts(self, ids, terms, limit):
        out = []
        for pid in ids:
            if self.state["pages"][pid]["ok"]:
                page = store.load_page(self.state["id"], pid)
                out.append({"id": pid, "url": page["url"], "title": page["title"],
                            "excerpt": web.focus(page["text"], terms, limit)})
        return out

    # ── 실행 ────────────────────────────────────────

    def run(self, work):
        state = self.state
        try:
            work()
            state["stop"] = None
        except BudgetReached:
            self._stop("budget", f"정해 둔 사용량 상한({state['budget']:,} 토큰)에 닿아 멈췄습니다. 다음 단계를 하면 상한을 넘을 수 있습니다.")
        except ai.LimitReached as error:
            self._stop("limit", str(error), error.resets_at)
        except ai.Cancelled:
            if self.shutdown:
                self._stop("shutdown", "조사 중에 도구가 꺼져 멈췄습니다.")
            else:
                self._stop("user", "직접 멈췄습니다.")
        except ai.AIError as error:
            self._stop("error", str(error))
        except Exception as error:
            import traceback
            traceback.print_exc()
            self._stop("error", f"예상하지 못한 문제가 생겼습니다: {type(error).__name__}")
        self.save()

    def _stop(self, reason, message, resets_at=None):
        self.state["status"] = "stopped"
        self.state["stop"] = {"reason": reason, "message": message, "resets_at": resets_at, "at": store.now()}
        self.log("멈춤: " + message)

    def understand(self):
        state = self.state
        answers = state["answers"]
        found = self.ask("intent2" if answers else "intent", lambda: prompts.intent(state, answers),
                         "답을 반영해 의도를 정리했습니다." if answers else "의도를 파악했습니다.")
        state["intent"] = {k: found[k] for k in ("purpose", "find", "exclude")}
        state["questions"] = [] if answers else found["questions"][:3]
        state["status"] = "intent_ready"

    def research(self):
        self.state["status"], self.state["phase"] = "running", "research"
        (self.shallow if self.state["mode"] == "shallow" else self.deep)()
        self.state["status"] = "done"
        self.log("조사를 마쳤습니다.")

    # ── shallow ─────────────────────────────────────

    def shallow(self):
        state = self.state
        found = self.ask("s_search", lambda: prompts.shallow_search(state), "오픈소스 후보를 검색했습니다.", search=True)
        ids = self.open_pages("s_open", [u for c in found["candidates"] for u in c["urls"][:3]], limit=12)
        pages = state["pages"]
        self.log(f"저장소와 공식 페이지 {sum(pages[i]['ok'] for i in ids)}개를 직접 열었습니다.")
        terms = state["intent"]["find"] + found["queries"]  # 검색어가 영어 페이지에서 볼 곳을 알려준다
        failed = [{"url": pages[i]["url"], "reason": pages[i]["reason"]} for i in ids if not pages[i]["ok"]]
        judged = self.ask("s_judge", lambda: prompts.shallow_judge(
            state, found, self.excerpts(ids, terms, 3500), failed), "후보를 비교하고 판단했습니다.")
        judged = _checked_licenses(state, judged, {})
        problem = contradiction(judged)
        if problem:
            hidden = [c["name"] for c in judged["candidates"] if not usable(c)]
            self.ask("s_fix", lambda: prompts.shallow_fix(state, judged, problem, hidden), "추천과 토큰 비교를 다시 맞췄습니다.")

    # ── deep ────────────────────────────────────────

    def deep(self):
        state, steps, level = self.state, self.state["steps"], self.level
        plan = self.ask("plan", lambda: prompts.plan(state, {**level, "plan": level.get("plan_text", level["plan"])}),
                        "조사 방향을 정했습니다.")
        directions = plan["directions"][:level["plan"]]
        forced = set(state.get("forced_rounds", []))
        for r in range(1, level["rounds"] + 1):
            directions = self.round_dirs(r, directions)
            if not directions:
                self.log(f"{r}회차에 찾아볼 방향이 모두 이미 찾아본 것과 같아 검색을 마칩니다.")
                break
            if not any(k.startswith(f"search:{r}:") for k in steps):
                self.archive_finals()  # 새 회차를 찾으면 앞의 보고서는 새로 찾은 것까지 반영해 다시 만든다
            self.deep_round(r, directions)
            found = findings(state)
            review = self.ask(f"review:{r}", lambda: self._review(r, found), f"{r}회차 결과를 검토했습니다.")
            review = self.rereview(r, review, found)
            fresh = new_core(state, r)
            directions = review["next_directions"][:level["next"]]
            if r > 1:
                self.log(f"{r}회차에서 새로 나온 핵심 대상: {len(fresh)}개")
            if r > 1 and not fresh and r not in forced or not directions:
                break
        else:
            if level["rounds"] < MAX_ROUNDS and "core" not in steps:
                if pending_directions(state):
                    self.log(f"레벨 {level['n']}의 최대 회차({level['rounds']}회)까지 찾아봤습니다. 더 높은 레벨에서 더 찾을 수 있습니다.")
                else:
                    self.log("추가로 찾아볼 새 방향이 없어 검색을 마칩니다.")
        found = findings(state)
        cores = core_groups(state, found)
        evidence = evidence_rows(state, found)
        core = self.ask("core", lambda: prompts.deep_core(state, cores, evidence, other_groups(state, found, cores)),
                        "핵심 대상을 비교했습니다.")
        dropped_ids = {d["id"] for d in core.get("dropped", []) if isinstance(d, dict)}
        short = [{"id": c["id"], "name": c["name"], "what": c["what"], "status": c["status"]} for c in cores
                 if c["id"] in {i["id"] for i in core["items"]} and c["id"] not in dropped_ids]
        self.ask("report", lambda: prompts.deep_report(state, short, evidence, not_covered(state)), "보고서를 썼습니다.")
        claims = claims_to_verify(state)
        chunks = [claims[i:i + VERIFY_CHUNK] for i in range(0, len(claims), VERIFY_CHUNK)]
        self.each([lambda n=n, chunk=chunk: self.ask(
            f"verify:{n}", lambda: prompts.deep_verify(chunk), f"출처를 다시 확인했습니다 ({n}/{len(chunks)}).")
            for n, chunk in enumerate(chunks, 1)])
        steps["verified"] = True

    def archive_finals(self):
        steps = self.state["steps"]
        finals = [k for k in steps if k in ("core", "report", "verified") or k.startswith("verify:")]
        if finals:
            with self.lock:
                history = self.state.setdefault("history", [])
                if not history:
                    history.append({"level": self.state.get("level") or 5, "at": store.now(), "steps": {}})
                history[-1]["steps"].update({k: steps.pop(k) for k in finals})

    def rereview(self, r, review, found):
        """다음 방향 없이 끝난 조사를 레벨을 올려 이어갈 때: r회차 검토를 높은 레벨의 한도로 한 번 더 해 다음 방향만 새로 받는다.
        핵심·중복·제외 판단은 앞의 검토를 그대로 쓴다."""
        again = self.state.get("rereview")
        if not again or again.get("round") != r:
            return review
        extra = self.ask(f"rereview:{r}", lambda: self._review(r, found), f"레벨을 올려 {r}회차 뒤에 더 찾아볼 방향을 다시 정했습니다.")
        with self.lock:
            review = {**review, "next_directions": extra["next_directions"]}
            self.state["steps"][f"review:{r}"] = review
            self.state.pop("rereview", None)
        self.log(f"새로 찾아볼 방향 {len(pending_directions(self.state))}개")
        return review

    def round_dirs(self, r, raw):
        """r회차에 실제로 찾을 방향. 이미 찾아본 방향과 실행한 검색어는 빼고, 한 번 정하면 저장해 이어하기에도 같게 한다."""
        steps, key = self.state["steps"], f"dirs:{r}"
        if key in steps:
            return steps[key]["directions"]
        if any(k.startswith(f"search:{r}:") for k in steps):  # 중복 줄이기 전에 시작한 회차는 그대로 잇는다
            return raw
        kept, skipped, count = dedup_directions(self.state, r, raw)
        with self.lock:
            steps[key] = {"directions": kept, "skipped": skipped, "skipped_queries": count}
        if count:
            self.log(f"{r}회차: 이미 찾아본 것과 겹치는 검색 {count}개" + (f"(방향 {len(skipped)}개 포함)" if skipped else "")
                     + "를 건너뜁니다.")
        else:
            self.save()
        return kept

    def deep_round(self, r, directions):
        state, level = self.state, self.level
        known = [i["name"] for i in findings(state)["items"]][:120]
        done_by_key = {}
        for q in executed_queries(state):
            done_by_key.setdefault(qkey(q), q)
        done = list(done_by_key.values())[-80:]

        def avoid(i):
            extra = [q for j, other in enumerate(directions) if j != i for q in other["queries"]
                     if qkey(q) and qkey(q) not in done_by_key]
            return (done + extra)[-80:]

        hits = self.each([lambda i=i, d=d: self.ask(
            f"search:{r}:{i}", lambda: prompts.deep_search(state, d, known, avoid(i), level), f"{r}회차 검색: {d['title']}",
            search=True) for i, d in enumerate(directions)])
        jobs = []
        for i, d in enumerate(directions):
            ids = self.open_pages(f"open:{r}:{i}", [h["url"] for h in hits[i]["hits"]], limit=level["pages"])
            if any(state["pages"][p]["ok"] for p in ids):
                jobs.append(lambda i=i, d=d, ids=ids: self.ask(
                    f"extract:{r}:{i}", lambda: prompts.deep_extract(state, d, self.excerpts(
                        ids, [d["title"], d["goal"], *d["queries"], *state["intent"]["find"]], 5500)),
                    f"{r}회차 자료 읽기: {d['title']}"))
        self.log(f"{r}회차: 지금까지 자료 {sum(p['ok'] for p in state['pages'].values())}개를 직접 열었습니다.")
        self.each(jobs)

    def _review(self, r, found):
        state = self.state
        counts = {name: sum(f["topic"] == key for f in found["facts"]) for key, name in prompts.TOPICS.items()}
        names = {web.normalize(h["url"]): h["name"] for key, s in state["steps"].items()
                 if key.startswith("search:") for h in s["hits"]}
        opened = {p["url"] for p in state["pages"].values() if p["ok"]}
        unopened = [n for u, n in names.items() if u not in opened][:60]
        searched = [{"방향": d["title"], "알아낼 것": d["goal"], "검색어": d["queries"]} for d in searched_directions(state)]
        return prompts.deep_review(state, r, found["items"], searched, counts, unopened, self.level)


# ── 저장된 단계에서 결과를 만들어 내는 함수들 (AI를 부르지 않는다) ──────────

def _norm_items(items):
    return [{**i, "low": max(0, min(i["low"], i["high"])), "high": max(0, i["low"], i["high"])} for i in items]


def total(items):
    norm = _norm_items(items)
    return [sum(i["low"] for i in norm), sum(i["high"] for i in norm)]


def _mentions(text, candidate):
    """text가 해당 후보의 이름이나 저장소 주소를 가리키는지 확인한다."""
    hay = _key(text or "")
    if not hay:
        return False
    name = _key(candidate.get("name") or "")
    if name and (name == hay or (len(name) >= 2 and name in hay)):
        return True
    base = _key(re.sub(r"\s*\([^)]*\)", "", candidate.get("name") or ""))
    if len(base) >= 3 and base in hay:
        return True
    url = web.normalize(candidate.get("repo_url") or candidate.get("url") or "")
    if url and url.lower() in (text or "").lower():
        return True
    # 약칭: 대상 문구의 단어가 모두 후보 이름의 단어인 경우(예: 'Kuma' → 'Uptime Kuma')
    words = lambda s: {w for w in re.findall(r"[0-9a-z가-힣]+", s.casefold()) if len(w) >= 2}
    said, named = words(text or ""), words(candidate.get("name") or "")
    return bool(said and named and said < named and max(map(len, said)) >= 3)


def _clean_rows(rows, hidden):
    return [r for r in (rows or []) if isinstance(r, str) and r.strip() and not any(_mentions(r, c) for c in hidden)]


def _forced_build_summary(judged, hidden, reason_note):
    orig = judged.get("summary") or {}
    goal = (orig.get("goal") or "").strip()
    build_items = _norm_items(judged.get("build_items") or [])
    build_what = _clean_rows([i.get("what", "") for i in build_items], hidden)
    apply = ["표준 기능과 범용 라이브러리를 사용해 직접 개발한다."]
    apply += [f"구현 항목: {w}" for w in build_what] if build_what else ["핵심 기능을 직접 구현하고 시험한다."]
    build_new = build_what or _clean_rows(orig.get("build_new"), hidden) or ["기능 전체 직접 구현"]
    cautions = _clean_rows(orig.get("cautions"), hidden)
    if reason_note and reason_note not in cautions:
        cautions.append(reason_note)
    return {"goal": goal, "use": [], "apply": apply, "build_new": build_new, "cautions": cautions}


def _adopt_apply(judged, hidden, selected):
    """후보에서 빠진 대상에 관한 적용 지시를 뺀 뒤 남은 지시. 하나도 없으면 대체 기준 후보와 연결·수정 항목으로 다시 만든다."""
    summary = judged.get("summary") or {}
    kept = _clean_rows(summary.get("apply"), hidden)
    if kept:
        return kept
    rows = [f"{_ref(c)}을(를) 내려받아 사용 조건(라이선스)을 확인한 뒤 기능에 연결한다." for c in selected]
    items = _norm_items(judged.get("adopt_items") or [])
    for i in items:
        what = _clean_rows([i.get("what", "")], hidden)
        if what:
            rows.append(f"{i.get('category') or '작업'}: {what[0]}")
    return rows or ["활용할 오픈소스를 내려받아 사용 조건을 확인한 뒤 기능에 연결한다."]


def _ref(c):
    url = web.normalize(c.get("repo_url") or c.get("url") or "")
    return f"{c['name']} ({url})" if url else c["name"]


def _selected_repos(summary, fits):
    """실제로 활용하기로 한 저장소만 선택 순서대로 돌려준다. 이전 형식은 선택 목록이 없다."""
    if "use_repos" not in summary:
        return None
    by_url = {web.normalize(c["repo_url"]): c for c in fits if c.get("repo_url")}
    urls = dict.fromkeys(web.normalize(url) for url in summary["use_repos"])
    return [by_url[url] for url in urls if url in by_url]


def _legacy_adopt_use(judged, hidden, fits):
    summary = judged["summary"]
    # 이전 요약에 채택·제외 대상이 섞였으면 온전한 행을 보존하고,
    # 대체 기준 또는 적용 단계에서도 지목한 공개 후보만 복원한다.
    raw = summary["use"]
    rows = _clean_rows(raw, hidden)
    apply = _clean_rows(summary["apply"], hidden)
    for c in fits:
        if any(_mentions(row, c) for row in rows):
            continue
        if _mentions(judged["adopt_target"], c) or (
                any(_mentions(row, c) for row in raw) and any(_mentions(row, c) for row in apply)):
            rows.append(_ref(c))
    return list(dict.fromkeys(rows))


def _adopt_summary(judged, hidden, fits, selected):
    summary = judged["summary"]
    if selected is None:
        use = _legacy_adopt_use(judged, hidden, fits)
        selected = [c for c in fits if _mentions(judged["adopt_target"], c)]
    else:
        use = [f"{_ref(c)} · {c['license']['text']}" for c in selected]
        summary = {**summary, "use_repos": [c["repo_url"] for c in selected]}
    return {**summary,
            "use": use,
            "apply": _adopt_apply(judged, hidden, selected),
            "build_new": _clean_rows(summary.get("build_new"), hidden),
            "cautions": _clean_rows(summary.get("cautions"), hidden)}


def contradiction(judged):
    """추천, 후보의 적합도, 토큰 비교가 서로 맞지 않으면 그 설명, 맞으면 빈 문자열."""
    shown = [c for c in judged["candidates"] if usable(c)]
    hidden = [c for c in judged["candidates"] if not usable(c)]
    fits = [c for c in shown if c["fit"] in ("high", "partial")]
    target = (judged.get("adopt_target") or "").strip()
    matched_fits = [c for c in fits if _mentions(target, c)]
    matched_hidden = [c for c in hidden if _mentions(target, c)]
    summary = judged.get("summary") or {}
    use_text = "\n".join(summary.get("use") or [])
    apply_text = "\n".join(summary.get("apply") or [])
    use_hidden = [c for c in hidden if _mentions(use_text, c)]
    build, adopt = sum(total(judged["build_items"])), sum(total(judged["adopt_items"]))
    if judged["verdict"] != "build":
        if not fits:
            return "활용할 만한 오픈소스 후보가 하나도 없는데 활용을 추천했다. 이 경우 추천은 build여야 한다."
        selected = _selected_repos(summary, fits)
        if selected is not None and (not selected or len(selected) != len(summary["use_repos"])
                                     or not all(c in selected for c in matched_fits)):
            return "summary.use_repos에 대체 기준을 포함해 실제로 활용할 적합한 공개 후보의 저장소 주소만 한 번씩 넣어야 한다."
        if matched_hidden or use_hidden or any(_mentions(apply_text, c) for c in hidden):
            return ("후보에서 빠지는 대상을 대체 기준(adopt_target)이나 요약의 활용할 것(summary.use), "
                    "적용 방법(summary.apply)으로 추천했다. "
                    "공개된 오픈소스 후보를 기준으로 다시 계산하고 적용 방법도 그 후보 기준으로 고치거나 직접 개발(build)로 고쳐야 한다.")
        if not matched_fits:
            return "활용을 추천했지만 대체 기준(adopt_target)이 적합한 공개 오픈소스 후보(fit이 high 또는 partial)와 맞지 않는다."
        if judged["verdict"] == "use_as_is" and not any(c["fit"] == "high" for c in matched_fits):
            return "거의 그대로 맞는(high) 후보가 없는데 그대로 사용(use_as_is)을 추천했다. 일부 활용(use_partly)이 맞다."
        if adopt > build * 0.75:
            return "활용을 추천했는데 대체 쪽 예상 토큰이 직접 개발보다 뚜렷하게 적지 않다."
    else:
        if use_hidden or any(_mentions(apply_text, c) for c in hidden):
            return "직접 개발을 추천했지만 요약에 후보에서 빠지는 대상이 남아 있다."
        if adopt < build * 0.75 and not (matched_hidden and "참고값" in target):
            return "직접 개발을 추천했는데 대체 쪽 예상 토큰이 훨씬 적다."
    return ""


def settle(judged):
    """수정 뒤에도 추천이 보여줄 후보와 맞지 않으면 규칙대로 바로잡는다. (판단, 바로잡았는지).
    공개된 오픈소스 후보를 기준으로 한 유효한 대체 근거가 없으면 직접 개발로 보정하고 요약도 직접 개발 기준으로 다시 만든다."""
    shown = [c for c in judged["candidates"] if usable(c)]
    hidden = [c for c in judged["candidates"] if not usable(c)]
    fits = [c for c in shown if c["fit"] in ("high", "partial")]
    target = (judged.get("adopt_target") or "").strip()
    matched_fits = [c for c in fits if _mentions(target, c)]
    matched_hidden = [c for c in hidden if _mentions(target, c)]
    verdict = judged["verdict"]
    selected = _selected_repos(judged["summary"], fits) if verdict != "build" else None
    if selected is not None:
        matched_fits = [c for c in matched_fits if c in selected]
    if verdict != "build" and (not fits or matched_hidden or not matched_fits):
        if not fits:
            reason = ("소스가 공개되고 사용 조건이 확인된 오픈소스 후보 중 이 기능을 대신할 것이 없어 직접 개발을 추천합니다."
                      + (" 대체 쪽 예상 토큰은 후보에서 뺀 대상을 기준으로 한 참고값이라 추천의 근거로 쓰지 않습니다."
                         if hidden else ""))
            note = "소스가 공개되고 사용 조건이 확인된 대체 오픈소스가 없어 직접 개발 기준으로 정리했습니다."
        elif matched_hidden:
            reason = ("대체 쪽 예상 토큰과 추천이 후보에서 뺀 대상을 기준으로 계산되어 있어 공개된 오픈소스 기준의 검증된 대체 근거가 없습니다. "
                      "직접 개발로 보정했으며, 아래 공개 후보의 활용 여부는 별도로 확인해 주세요.")
            note = "추천과 대체 추정 기준이 후보에서 뺀 대상을 가리켜 직접 개발 기준으로 보정했습니다."
        else:
            reason = "대체 쪽 예상 토큰의 기준이 적합한 공개 오픈소스 후보와 맞지 않아 직접 개발로 보정했습니다."
            note = "대체 추정 기준이 적합한 공개 오픈소스 후보와 맞지 않아 직접 개발 기준으로 보정했습니다."
        ref_target = (f"{target} (후보에서 뺀 것, 참고값)" if target and (matched_hidden or (not fits and hidden))
                      and "참고값" not in target else target)
        summary = _forced_build_summary(judged, hidden, note)
        return {**judged, "verdict": "build", "verdict_reason": reason, "summary": summary,
                "adopt_target": ref_target}, True
    summary = judged["summary"]
    mentions_hidden = any(_mentions(row, c) for field in ("use", "apply", "build_new", "cautions")
                          for row in summary.get(field, []) for c in hidden)
    if verdict != "build":
        partial = verdict == "use_as_is" and not any(c["fit"] == "high" for c in matched_fits)
        if selected is not None or mentions_hidden or (partial and hidden):
            summary = _adopt_summary(judged, hidden, fits, selected)
        return {**judged, "verdict": "use_partly" if partial else verdict, "summary": summary}, partial or mentions_hidden
    if mentions_hidden:
        summary = _forced_build_summary(judged, hidden, "후보에서 뺀 대상은 요약에서 제외했습니다.")
    if matched_hidden and target:
        # 직접 개발을 추천하면서 후보에서 뺀 대상을 대체 기준으로(공개 후보와 함께라도) 남긴 경우:
        # 그 추정은 참고값일 뿐 비교 근거가 아니다
        note = ("대체 쪽 예상 토큰은 후보에서 뺀 대상을 기준으로 한 참고값이라 추천의 근거로 쓰지 않습니다."
                if not matched_fits else
                "대체 쪽 예상 토큰은 후보에서 뺀 대상을 함께 기준으로 한 참고값이라 추천의 근거로 쓰지 않습니다.")
        reason = (judged.get("verdict_reason") or "").strip()
        new_reason = f"{reason} {note}".strip() if note not in reason else reason
        ref_target = target if "참고값" in target else (
            f"{target} (후보에서 뺀 것, 참고값)" if not matched_fits else
            f"{target} (후보에서 뺀 {', '.join(c['name'] for c in matched_hidden)} 포함, 참고값)")
        if new_reason != reason or ref_target != target:
            return {**judged, "verdict_reason": new_reason, "adopt_target": ref_target, "summary": summary}, True
    return {**judged, "summary": summary}, mentions_hidden


# 이전 저장본과 녹화본에는 라이선스 판단이 따로 없다. 당시의 표시 규칙은
# 이 형식에만 사용한다. 새 답은 아래의 applies_to_code와 인용 검사를 거친다.
_LICENSE_EMPTY = re.compile(r"^(?:없음|미상|불명|미확인|unknown|none|n/?a)\.?$", re.I)
_LICENSE_CLAUSE_SPLIT = re.compile(
    r"(?<!\d)\.(?!\d)|[。!?\n;()]+"
    r"|\s*(?:다만|하지만|그러나|반면|단,)\s*"
    r"|\s*\b(?:however|although|though|but|whereas)\b\s*"
    r"|(?<=[가-힣])(?:이지만|지만|으나|이나|인데)(?=\s)"
    r"|\s*,\s*",
    re.I,
)
_LICENSE_MISSING = re.compile(
    r"(?:라이[선센]스|사용\s*조건|사용\s*허가|이용\s*조건|배포\s*조건)\s*(?:(?:문서|파일|정보|표기|명시)\s*)?(?:이|가|은|는|를|을)?\s*"
    r"(?:없|미명시|미표기|불명|명시되어\s*있지\s*않|명시되지\s*않|표기되어\s*있지\s*않|표기되지\s*않)"
    r"|\b(?:no\s+licen[cs]e|unlicensed|none\s+specified|not\s+specified|"
    r"licen[cs]e\s+(?:is\s+)?(?:not\s+(?:found|specified|stated)|unknown|missing))\b"
    # 라이선스(파일)를 찾거나 보거나 포함하지 못했다는 말. '제한하지 않는다'처럼 사용 조건의 내용인 부정문은 고르지 않는다
    r"|(?:라이[선센]스|licen[cs]e|사용\s*조건|사용\s*허가|저작권\s*고지)[^.。\n;]{0,30}?"
    r"(?:(?:찾|발견하|발견되|보이|존재하|포함하|포함되|포함되어\s*있|들어\s*있|있|두|제공하|제공되|첨부하|첨부되|기재하|기재되|올리|올라\s*있)\s*지\s*(?:못|않)"
    r"|찾을\s*수\s*없|볼\s*수\s*없|누락|빠져\s*있)"
    r"|\b(?:could\s*not|couldn't|cannot|can't|did\s*not|didn't|unable\s+to)\s+(?:find|locate|confirm|determine|identify)"
    r"[^.\n;]{0,30}?licen[cs]e\b"
    r"|\blicen[cs]e\s+file\s+(?:is\s+)?(?:not\s+found|missing|absent)|\bno\s+licen[cs]e\s+file\b",
    re.I,
)
_LICENSE_NON_CODE_TERMS = re.compile(
    r"(?:로고|상표|상표권|트레이드마크|브랜드|아이콘|폰트)(?:\s*(?:및|와|과)\s*[가-힣a-zA-Z]+)*\s*"
    r"(?:의\s*)?(?:사용\s*조건|사용\s*허가|이용\s*조건|저작권)",
    re.I,
)
_LICENSE_TERM = re.compile(
    r"라이[선센]스|\blicen[cs](?:e|ing)\b|사용\s*조건|사용\s*허가|이용\s*조건|배포\s*조건|저작권\s*고지|적용\s*여부|오픈소스\s*여부",
    re.I,
)
_LICENSE_UNCERTAIN = re.compile(
    r"확인하지\s*못|확인되지\s*않|확인\s*불가|확인할\s*수\s*없|확인\s*안\s*됨|미확인|알\s*수\s*없"
    r"|불분명|불명확|불확실|모호|애매|(?:분명|명확|확실)하지\s*않|(?:분명|명확|확실)치\s*않"
    r"|\b(?:unclear|uncertain|ambiguous|not\s+clear|unconfirmed|unverified|unknown)\b",
    re.I,
)
_LICENSE_TENTATIVE = re.compile(
    r"추정|추측|예상|가능성|보이(?:나|며|고|지만|지만서도)|보임|알려져\s*있|언급(?:만|되어|돼|하)"
    r"|\b(?:maybe|possibly|presumably|likely|appears?\s+to|seems?\s+to|allegedly|reportedly|mentions?)\b",
    re.I,
)
_LICENSE_BARE_FILLER = re.compile(
    r"^(?:실제(?:로)?|아직|정확히|정확하게|직접|원문에서|저장소에서|페이지에서|공식\s*페이지에서|문서에서|여부는?|그\s*여부는?|"
    r"it\s+is|this\s+is|still|currently|actually|directly|in\s+the\s+repo(?:sitory)?|from\s+the\s+page|\s)+$",
    re.I,
)


def _legacy_license_stated(candidate):
    lic = candidate.get("license")
    text = (lic.get("text") if isinstance(lic, dict) else "").strip()
    if not text or _LICENSE_EMPTY.match(text):
        return False
    clauses = [c.strip() for c in _LICENSE_CLAUSE_SPLIT.split(text) if c.strip()]
    uncertain = []
    for cl in clauses:
        if _LICENSE_MISSING.search(cl):
            return False
        if _LICENSE_UNCERTAIN.search(cl):
            if _LICENSE_TERM.search(_LICENSE_NON_CODE_TERMS.sub(" ", cl)):
                return False
            rest = _LICENSE_UNCERTAIN.sub(" ", cl)
            rest = re.sub(
                r"(?:했|하|되|됐|았|었|이)?(?:습니다|어요|아요|네요|다|요|음)|(?<!\S)(?:함|됨|임|않음|못함)(?!\S)|(?:는|은|이|가|을|를)(?=\s|$)|\W+",
                " ", rest,
            ).strip()
            if not rest or _LICENSE_BARE_FILLER.match(rest):
                return False
            uncertain.append(cl)
    if not uncertain:
        return True
    # 이전 형식의 혼합 문구 예외는 사용 조건에 관한 절에만 적용한다. 이름만으로 예외를 두지 않는다.
    return any(
        not _LICENSE_UNCERTAIN.search(cl)
        and not _LICENSE_TENTATIVE.search(cl)
        and _LICENSE_TERM.search(cl)
        for cl in clauses
    )


def _checked_licenses(state, judged, cache):
    """코드에 적용된다는 판단과 실제 원문 인용이 모두 있어야 한다. 저장된 응답은 바꾸지 않는다."""
    candidates = []
    for c in judged["candidates"]:
        lic = c.get("license") or {}
        if lic.get("applies_to_code") is True and not _check_point(state, cache, lic):
            c = {**c, "license": {**lic, "applies_to_code": False}}
        candidates.append(c)
    return {**judged, "candidates": candidates}


def _license_stated(candidate):
    lic = candidate.get("license") or {}
    if "applies_to_code" not in lic:
        return _legacy_license_stated(candidate)
    return lic["applies_to_code"] is True and all(lic.get(key, "").strip() for key in ("text", "page", "quote"))


def usable(candidate):
    """shallow 후보로 보여줄지. 예전 형식(가격 포함)은 그대로 두고, 새 형식은 소스가 공개되고 사용 조건이 확인된 저장소만."""
    if "repo_url" not in candidate:
        return True
    return (candidate.get("source_public") is True
            and bool(web.normalize(candidate["repo_url"] or ""))
            and _license_stated(candidate))


def qkey(text):
    """검색어 비교용: 띄어쓰기와 대소문자를 무시한다."""
    return re.sub(r"\s+", "", str(text)).lower()


def executed_queries(state):
    """이 조사에서 실제로 실행한 검색어(실행 순서)."""
    out = []
    for key in ["s_search"] + _round_keys(state, "search"):
        step = state["steps"].get(key)
        if isinstance(step, dict):
            out += [q for q in step.get("queries", []) if isinstance(q, str)]
    return out


def round_directions(state, r):
    """r회차에 실제로 검색한(또는 검색할) 방향 목록. 저장된 dirs:r가 없으면 예전 방식(검토가 낸 그대로)."""
    steps = state["steps"]
    if f"dirs:{r}" in steps:
        return steps[f"dirs:{r}"]["directions"]
    if r == 1:
        return steps.get("plan", {}).get("directions", [])
    return steps.get(f"review:{r - 1}", {}).get("next_directions", [])


# 중복 판정 필드가 없던 이전 저장본과 녹화본의 방향 비교.
_ORDINALS = (
    (re.compile(r"첫\s*번\s*째"), "1"), (re.compile(r"두\s*번\s*째"), "2"),
    (re.compile(r"세\s*번\s*째"), "3"), (re.compile(r"네\s*번\s*째"), "4"),
    (re.compile(r"다섯\s*번\s*째"), "5"), (re.compile(r"여섯\s*번\s*째"), "6"),
    (re.compile(r"일곱\s*번\s*째"), "7"), (re.compile(r"여덟\s*번\s*째"), "8"),
    (re.compile(r"아홉\s*번\s*째"), "9"), (re.compile(r"열\s*번\s*째"), "10"),
    (re.compile(r"\bfirst\b"), "1"), (re.compile(r"\bsecond\b"), "2"),
    (re.compile(r"\bthird\b"), "3"), (re.compile(r"\bfourth\b"), "4"),
    (re.compile(r"\bfifth\b"), "5"),
)
_PARTICLES = ("에서는", "으로는", "에서의", "에서도", "부터는", "까지는", "들을", "들이", "들은", "들의",
              "에서", "으로", "에게", "한테", "까지", "부터", "보다", "처럼", "만큼", "마다", "라도",
              "이나", "든지", "하고", "이며", "에는", "에도", "의", "을", "를", "이", "가", "은", "는",
              "에", "로", "과", "와", "도", "만", "들")
_DIR_STOP = {"비교", "대조", "조사", "확인", "탐색", "파악", "분석", "검토", "정리", "찾기", "보기",
             "살펴보기", "알아보기", "알아내기", "서로", "다시", "재확인", "재조사", "추가", "영역",
             "분야", "방향", "측면", "관련", "대상", "서비스", "항목", "내용", "자료", "정보",
             "찾는다", "확인한다", "파악한다", "알아낸다", "비교한다", "대조한다", "조사한다",
             "있는지", "무엇", "어떻게", "check", "compare", "research", "review", "recheck",
             "again", "find", "explore", "verify", "service", "services"}
_SCOPE = {
    "한국": "kr", "국내": "kr", "대한민국": "kr", "korea": "kr", "korean": "kr",
    "해외": "foreign", "외국": "foreign", "영어권": "foreign", "글로벌": "foreign",
    "overseas": "foreign", "global": "foreign", "english": "foreign",
    "미국": "us", "usa": "us", "일본": "jp", "japan": "jp", "유럽": "eu", "europe": "eu",
    "중국": "cn", "china": "cn", "영국": "uk",
}
_SYNONYMS = {"국내": "한국", "대한민국": "한국", "경쟁사": "경쟁", "경쟁자": "경쟁", "업체": "경쟁",
             "기업": "경쟁", "회사": "경쟁", "사업자": "경쟁"}
# 같은 조사 목적을 다른 말로 적어도 같은 개념으로 비교하도록 흔한 동의어와 합성어를 개념 묶음으로 바꾼다
_CONCEPTS = {
    "노인": ("노인",), "어르신": ("노인",), "고령자": ("노인",), "고령층": ("노인",), "노년층": ("노인",),
    "시니어": ("노인",), "실버": ("노인",), "senior": ("노인",), "seniors": ("노인",), "elderly": ("노인",),
    "elder": ("노인",), "독거": ("독거",), "홀몸": ("독거",), "혼자": ("독거",), "1인가구": ("독거",),
    "독거노인": ("독거", "노인"), "홀몸노인": ("독거", "노인"), "독거어르신": ("독거", "노인"),
    "정기": ("정기",), "정기적": ("정기",), "주기": ("정기",), "주기적": ("정기",), "매일": ("정기",),
    "안부": ("안부",), "안부전화": ("안부", "전화"), "안부콜": ("안부", "전화"), "안심콜": ("안부", "전화"),
    "안부확인": ("안부",), "전화": ("전화",), "통화": ("전화",), "콜": ("전화",), "call": ("전화",),
    "calls": ("전화",), "phone": ("전화",), "민간": ("민간",), "사설": ("민간",), "private": ("민간",),
    "가격": ("가격",), "요금": ("가격",), "요금제": ("가격",), "비용": ("가격",), "price": ("가격",),
    "pricing": ("가격",), "대체재": ("대체",), "대안": ("대체",), "대체": ("대체",),
    "후기": ("후기",), "리뷰": ("후기",), "만족도": ("후기",), "review": ("후기",), "reviews": ("후기",),
    "규제": ("규제",), "법": ("규제",), "법률": ("규제",), "법규": ("규제",), "제도": ("규제",), "인허가": ("규제",),
    "시장규모": ("시장",), "점유율": ("시장",), "특허": ("특허",), "투자": ("투자",), "펀딩": ("투자",),
}
# 같은 대상이라도 이 측면이 다르면 다른 방향이다(예: 서비스 비교 대 가격 비교)
_ASPECTS = {"가격", "후기", "규제", "시장", "특허", "투자"}
# 방향의 대상이 아니라 문장을 잇는 흔한 동사·관형어 어간
_DIR_VERBS = {"걸어", "거는", "걸기", "보내", "보내기", "확인하", "제공하", "제공", "하는", "위한", "대한", "통한",
              "있는", "주는", "해주", "해주는", "이용하", "이용", "운영하", "운영"}


def _dir_tokens(text):
    t = str(text or "").lower()
    for pat, rep in _ORDINALS:
        t = pat.sub(f" {rep} ", t)
    t = re.sub(r"제\s*(\d+)", r" \1 ", t)
    t = re.sub(r"(\d+)\s*(?:번(?:째)?|호|차|의|을|를|에|에서|과|와|st|nd|rd|th\b)", r" \1 ", t)
    out = set()
    for tok in re.findall(r"[가-힣a-z0-9]+", t):
        if tok.isdigit():
            out.add(tok)
            continue
        if re.fullmatch(r"[가-힣]+", tok):
            for p in _PARTICLES:
                if tok.endswith(p) and len(tok) - len(p) >= 2:
                    tok = tok[:-len(p)]
                    break
        tok = _SYNONYMS.get(tok, tok)
        if tok in _CONCEPTS:
            out.update(_CONCEPTS[tok])
        elif tok and tok not in _DIR_STOP and tok not in _DIR_VERBS and len(tok) >= 2:
            out.add(tok)
    return out


def _dir_scopes(text):
    toks = _dir_tokens(text)
    raw = set(re.findall(r"[가-힣a-z0-9]+", str(text or "").lower()))
    return {_SCOPE[t] for t in (toks | raw) if t in _SCOPE}


_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _dir_years(d):
    return set(_YEAR.findall(f"{d.get('title', '')} {d.get('goal', '')}"))


def _diff_scope(prev, cand):
    """제목이나 목적에 적힌 연도나 지역 범위가 서로 다르면 다른 조사 범위다."""
    py, cy = _dir_years(prev), _dir_years(cand)
    if py and cy and py != cy:
        return True
    ps = _dir_scopes(f"{prev.get('title', '')} {prev.get('goal', '')}")
    cs = _dir_scopes(f"{cand.get('title', '')} {cand.get('goal', '')}")
    if ps and cs and not (ps & cs):
        return True
    return False


def _similar_direction(prev, cand):
    """표현이나 제목을 바꿔 사실상 같은 조사 목적을 되풀이하려는 방향인지 확인한다."""
    pg, cg = _dir_tokens(prev.get("goal")), _dir_tokens(cand.get("goal"))
    if not pg or not cg:
        return False
    pn, cn = {x for x in pg if x.isdigit()}, {x for x in cg if x.isdigit()}
    if (pn or cn) and pn != cn:
        return False
    # 제목의 작은 번호는 목록 순번일 뿐이라 목적 비교에 쓰지 않는다(목적에 적힌 번호만 구분 기준).
    # 다만 제목이나 목적에 적힌 연도·지역은 조사 범위이므로 양쪽이 다르면 다른 방향이다
    if _diff_scope(prev, cand):
        return False
    if (pg & _ASPECTS) != (cg & _ASPECTS):
        return False
    inter = pg & cg
    if len(inter) < 2:
        return False
    cont = len(inter) / min(len(pg), len(cg))
    jacc = len(inter) / len(pg | cg)
    return cont >= 0.75 and jacc >= 0.55


def _legacy_duplicate(previous, direction):
    goal = qkey(direction.get("goal", ""))
    return any((goal and qkey(prev.get("goal", "")) == goal and not _diff_scope(prev, direction))
               or _similar_direction(prev, direction) for prev in previous)


def dedup_directions(state, r, raw):
    """이미 찾아본 방향과 실행했거나 정해 둔 검색어를 뺀다. (남은 방향, 건너뛴 방향, 건너뛴 검색어 수)."""
    seen_q = {qkey(q) for q in executed_queries(state)}
    seen_dirs = []
    for earlier in range(1, r):
        for d in round_directions(state, earlier):
            seen_dirs.append(d)
            seen_q.update(qkey(q) for q in d["queries"])
    kept, skipped, count = [], [], 0
    for d in raw:
        fresh = []
        for q in d["queries"]:
            if qkey(q) and qkey(q) not in seen_q and qkey(q) not in {qkey(x) for x in fresh}:
                fresh.append(q)
        duplicate = d.get("duplicate")
        if duplicate is None:
            # 판단이 없는 이전 계획·검토의 호환 처리. 제목만으로는 중복을 확정할 수 없다.
            duplicate = _legacy_duplicate(seen_dirs, d)
        # 첫 계획에서는 서로 다른 방향에 같은 시작 검색어만 적혔어도
        # 겹치는 검색어만 빼고 각 목표에 맞는 새 검색어로 찾게 한다.
        if duplicate or (r > 1 and d["queries"] and not fresh):
            reason = "이미 찾아본 방향과 목적이 사실상 같음" if duplicate else "검색어가 모두 이미 실행됨"
            skipped.append({"title": d["title"], "queries": d["queries"], "reason": reason})
            count += max(1, len(d["queries"]))
            continue
        direction = {**d, "queries": fresh}
        if "duplicate" not in d and any(qkey(prev["title"]) == qkey(d["title"]) for prev in seen_dirs):
            # 예전 답의 동명 방향은 검색·자료 읽기·결과에서 목표의 연도로 구분한다.
            years = _dir_years(d) - _dir_years({"title": d["title"]})
            if years:
                direction["title"] += f" ({', '.join(sorted(years))})"
        kept.append(direction)
        count += len(d["queries"]) - len(fresh)
        seen_dirs.append(d)
        seen_q.update(qkey(q) for q in fresh)
    return kept, skipped, count


def skipped_searches(state):
    return sum(s.get("skipped_queries", 0) for k, s in state["steps"].items() if k.startswith("dirs:"))


def repeated_searches(state):
    """실제로 실행된 검색어 중 앞에서 이미 실행한 것과 같은 것의 수."""
    seen, repeated = set(), 0
    for q in executed_queries(state):
        repeated += qkey(q) in seen
        seen.add(qkey(q))
    return repeated


def _round_keys(state, prefix):
    keys = [k for k in state["steps"] if k.startswith(prefix + ":")]
    return sorted(keys, key=lambda k: [int(x) for x in k.split(":")[1:]])


def _check_point(state, cache, point, loose=False):
    """인용문이 저장된 본문에 실제로 있으면 근거 정보를, 없으면 None을 돌려준다."""
    pid = point["page"].strip()
    page = state["pages"].get(pid)
    if not page or not page["ok"] or not point["quote"].strip():
        return None
    if pid not in cache:
        cache[pid] = store.load_page(state["id"], pid)["text"]
    quote, text = point["quote"], cache[pid]
    if not (web.loose_quote(quote, text) if loose else web.find_quote(quote, text) >= 0):
        return None
    return {"page": pid, "url": page["url"], "title": page["title"], "quote": point["quote"].strip()}


def findings(state):
    """모든 회차에서 뽑은 대상과 사실. 인용문이 원문에 있는 것만 근거(F번호)가 된다."""
    items, facts, cache = [], [], {}

    number = 0

    def keep(point, topic, name=""):
        nonlocal number
        # 번호는 예전 대조로 센다. 거절된 인용이 있어도 저장된 보고서의 F번호가 다른 근거를 가리키지 않는다.
        if not _check_point(state, cache, point, loose=True):
            return None
        number += 1
        source = _check_point(state, cache, point)
        if not source:
            return None
        facts.append({"id": f"F{number}", "topic": topic, "name": name, "text": point["text"], "source": source})
        return facts[-1]["id"]
    for key in _round_keys(state, "extract"):
        step = state["steps"][key]
        for item in step["items"]:
            points = {side: [{"text": p["text"], "fact": keep(p, "item", item["name"])} for p in item[side]]
                      for side in ("match", "diff")}
            items.append({**item, **points, "id": f"I{len(items) + 1}", "round": int(key.split(":")[1])})
        for fact in step["facts"]:
            keep(fact, fact["topic"])
    return {"items": items, "facts": facts}


def _same(state):
    """중복으로 묶인 id → 대표 id."""
    parent = {}

    def top(x):
        while x in parent:
            x = parent[x]
        return x
    for key in _round_keys(state, "review"):
        for group in state["steps"][key]["duplicates"]:
            for other in group[1:]:
                a, b = top(group[0]), top(other)
                if a != b:
                    parent[b] = a
    return top


def excluded(state, found):
    """의도와 달라 뺀 대상: 대표 id → 이유. 같은 기술이나 사용자층만 겹치거나 '제외할 것'에 해당하는 것."""
    top, out, members = _same(state), {}, {}
    for item in found["items"]:
        members.setdefault(top(item["id"]), []).append(item)
    for cid, group in members.items():
        if all(i.get("relevance") == "excluded" for i in group):
            out[cid] = next((i.get("reason") for i in group if i.get("reason")), "") or "의도와 목적이 다릅니다."
    for key in _round_keys(state, "review"):
        for row in state["steps"][key].get("excluded", []):
            if isinstance(row, dict) and top(str(row.get("id", ""))) in members:
                out[top(row["id"])] = row.get("reason") or "의도와 목적이 다릅니다."
    return out


def new_core(state, r):
    """r회차에서 처음 나온 핵심 대상. 앞 회차에서 본 것과 같은 대상은 세지 않는다."""
    found = findings(state)
    top, off = _same(state), excluded(state, found)
    first = {}
    for item in found["items"]:
        first.setdefault(top(item["id"]), item["round"])
    core = state["steps"].get(f"review:{r}", {}).get("core", [])
    return sorted({top(i) for i in core if first.get(top(i)) == r and top(i) not in off})


def core_groups(state, found):
    """마지막 검토가 고른 핵심 대상에, 같은 대상에서 나온 근거를 합친다."""
    reviews = _round_keys(state, "review")
    if not reviews:
        return []
    top, groups, off = _same(state), {}, excluded(state, found)
    for item in found["items"]:
        groups.setdefault(top(item["id"]), []).append(item)
    out, seen = [], set()
    for cid in (top(i) for i in state["steps"][reviews[-1]]["core"]):
        if cid not in groups or cid in seen or cid in off:
            continue
        seen.add(cid)
        group = sorted(groups[cid], key=lambda i: i["id"] != cid)
        head = group[0]
        status = next((i["status"] for i in group if i["status"] != "unknown"), "unknown")
        out.append({"id": cid, "name": head["name"], "kind": head["kind"], "what": head["what"], "status": status,
                    "url": next((i["url"] for i in group if i["url"]), ""),
                    "refs": [p["fact"] for i in group for p in i["match"] + i["diff"] if p["fact"]],
                    "judged_diffs": [p["text"] for i in group for p in i["diff"] if not p["fact"]][:4]})
    return out


def other_groups(state, found, cores):
    """핵심 비교에서 의도와 한 번 더 대조할 '그 밖에 찾은 것'(대표 id, 이름, 설명)."""
    top, off, seen = _same(state), excluded(state, found), {c["id"] for c in cores}
    out = []
    for item in found["items"]:
        cid = top(item["id"])
        if cid not in seen and cid not in off:
            seen.add(cid)
            out.append({"id": cid, "name": item["name"], "what": item["what"]})
    return out[:80]


def evidence_rows(state, found):
    rows = []
    for fact in found["facts"]:
        host = fact["source"]["url"].split("/")[2]
        topic = fact["name"] or prompts.TOPICS.get(fact["topic"], "기타")
        rows.append(f"{fact['id']} | {topic} | {host} | {fact['text']}")
    return "\n".join(rows)


def searched_directions(state):
    out = []
    for key in _round_keys(state, "search"):
        r, i = (int(x) for x in key.split(":")[1:])
        source = round_directions(state, r)
        ids = state["steps"].get(f"open:{r}:{i}", [])
        out.append({"round": r, "title": source[i]["title"], "goal": source[i]["goal"],
                    "queries": state["steps"][key]["queries"],
                    "opened": sum(state["pages"][p]["ok"] for p in ids)})
    return out


def skipped_directions(state):
    return [{**d, "round": int(k.split(":")[1])} for k in _round_keys(state, "dirs") for d in state["steps"][k]["skipped"]]


def search_end(state):
    """조사를 끝낸 이유. converged(새 핵심 없음), exhausted(더 찾을 방향 없음), level_limit(레벨 한도), max_rounds."""
    steps = state["steps"]
    if "verified" not in steps:
        return ""
    rounds = len(_round_keys(state, "review"))
    last = steps.get(f"review:{rounds}") if rounds else None
    nxt = steps.get(f"dirs:{rounds + 1}")
    if nxt is not None and not nxt["directions"]:
        return "exhausted"
    if rounds > 1 and not new_core(state, rounds) and rounds not in state.get("forced_rounds", []):
        return "converged"
    if last and not pending_directions(state):  # 다음 방향이 없거나 모두 이미 찾아본 것과 겹친다
        return "exhausted" if rounds < MAX_ROUNDS else "max_rounds"
    if rounds >= MAX_ROUNDS:
        return "max_rounds"
    if rounds >= LEVELS.get(state.get("level") or 5, LEVELS[5])["rounds"]:
        return "level_limit"
    return "exhausted"


def not_covered(state):
    reviews = _round_keys(state, "review")
    areas = list(state["steps"][reviews[-1]]["not_covered"]) if reviews else []
    blocked = [b for k in _round_keys(state, "search") for b in state["steps"][k]["blocked"]]
    return list(dict.fromkeys(areas + blocked))[:25]


def _report_claims(state):
    """핵심 대상과 보고서의 모든 주장을 정해진 순서로 돌려준다(원본 객체)."""
    steps = state["steps"]
    for item in steps.get("core", {}).get("items", []):
        yield from item["match"] + item["diff"]
    report = steps.get("report")
    if report:
        yield from report["exists"] + report["missing"]
        for key in prompts.SECTIONS:
            yield from report["sections"][key]["claims"]


def claims_to_verify(state):
    facts = {f["id"]: f for f in findings(state)["facts"]}
    out, cache = [], {}
    for n, claim in enumerate(_report_claims(state)):
        refs = [facts[r] for r in claim["refs"] if r in facts]
        if claim["kind"] != "fact" or not refs:
            continue
        sources = []
        for fact in refs[:3]:
            pid = fact["source"]["page"]
            if pid not in cache:
                cache[pid] = store.load_page(state["id"], pid)["text"]
            sources.append({"title": fact["source"]["title"], "url": fact["source"]["url"],
                            "context": web.around(fact["source"]["quote"], cache[pid], 300)})
        out.append({"n": n, "text": claim["text"], "sources": sources})
    return out


def final_claims(state, facts):
    """재확인 결과를 반영한 주장들. 근거가 없거나 뒷받침되지 않은 사실은 '확인 못 함'으로 내린다."""
    verdicts = {r["n"]: r for k in _round_keys(state, "verify") for r in state["steps"][k]["results"]}
    done = state["steps"].get("verified")
    out = {}
    for n, claim in enumerate(_report_claims(state)):
        refs = [r for r in dict.fromkeys(claim["refs"]) if r in facts]
        text, kind, verdict = claim["text"], claim["kind"], verdicts.get(n)
        if kind == "fact":
            if verdict and verdict["verdict"] == "fix" and verdict["text"].strip():
                text = verdict["text"].strip()
            elif not refs or (verdict and verdict["verdict"] != "ok") or (done and not verdict):
                kind, refs = "unverified", []
        text = re.sub(r"\s*[\[(](?:[FI]\d+(?:,\s*)?)+[\])]", "", text).strip()
        sources, seen_src = [], set()
        for r in refs:
            src = facts[r]["source"]
            sig = (src["url"], src["quote"])
            if sig not in seen_src:
                seen_src.add(sig)
                sources.append(src)
        out[id(claim)] = {"text": text, "kind": kind, "sources": sources}
    return out


def result(state):
    """화면에 보일 결과. 조사가 끝나지 않았으면 그때까지 모은 것."""
    return shallow_result(state) if state["mode"] == "shallow" else deep_result(state)


def shallow_result(state):
    steps = state["steps"]
    if "s_search" not in steps:
        return None
    if "s_judge" not in steps:
        # 오픈소스인지(소스 공개, 사용 조건) 확인하기 전의 검색 후보는 유료·비공개 서비스일 수 있어 이름을 보여주지 않는다
        return {"partial": True, "found_count": len(steps["s_search"]["candidates"])}
    cache = {}
    judged = _checked_licenses(state, {**steps["s_judge"], **steps.get("s_fix", {})}, cache)
    # 업데이트 전 형식(저장소 주소 없는 후보)의 비교는 저장된 추천과 요약을 그대로 보여 준다
    legacy_result = any("repo_url" not in c for c in judged["candidates"])
    judged, forced = (judged, False) if legacy_result else settle(judged)

    def point(p):
        source = _check_point(state, cache, p)
        unknown = not source and re.search(r"확인하지 못|확인되지 않|확인 불가|알 수 없", p["text"])
        return {"text": p["text"], "kind": "fact" if source else "unverified" if unknown else "guess",
                "sources": [source] if source else []}
    candidates, hidden = [], 0
    for c in judged["candidates"]:
        if not usable(c):
            hidden += 1
            continue
        legacy = "repo_url" not in c  # 업데이트 전 결과는 가격과 서비스 후보까지 그대로 보여준다
        candidates.append({"name": c["name"], "url": web.normalize(c["url"] if legacy else c["repo_url"]) or "",
                           "kind": c["kind"], "fit": c["fit"], "repo": not legacy,
                           "meets": [point(p) for p in c["meets"]], "lacks": [point(p) for p in c["lacks"]],
                           **{k: point(c[k]) for k in (("price",) if legacy else ()) + ("license", "maintenance")}})
    verdict = judged["verdict"]
    build_items, adopt_items = _norm_items(judged["build_items"]), _norm_items(judged["adopt_items"])
    summary = {k: v for k, v in judged["summary"].items() if k != "use_repos"}
    return {"partial": False, "verdict": verdict, "verdict_name": prompts.VERDICTS[verdict],
            "verdict_reason": judged["verdict_reason"], "conflict": not forced and contradiction(judged) != "",
            "candidates": candidates, "hidden": hidden, "no_fit": judged["no_fit"],
            "build": {"items": build_items, "range": total(build_items)},
            "adopt": {"items": adopt_items, "range": total(adopt_items), "target": judged["adopt_target"]},
            "estimate_basis": judged["estimate_basis"], "summary": summary,
            "summary_text": summary_text(judged)}


def summary_text(judged):
    summary = judged["summary"]
    low, high = total(judged["build_items"])
    low2, high2 = total(judged["adopt_items"])
    target = (judged.get("adopt_target") or "").strip()
    lines = [f"[기능 대체 조사 요약] 추천: {prompts.VERDICTS[judged['verdict']]}", "", f"만들려는 것: {summary['goal']}",
             f"추천 이유: {judged['verdict_reason']}",
             f"예상 토큰(어림값): 직접 개발 {low:,}~{high:,} / 대체 {low2:,}~{high2:,}" + (f" (기준: {target})" if target else "")]
    for title, rows in (("활용할 것", summary["use"] or ["없음 (직접 만드는 편이 낫다)"]),
                        ("적용 방법", summary["apply"]), ("새로 만들 것", summary["build_new"] or ["없음"]),
                        ("주의점", summary["cautions"])):
        if rows:
            lines += ["", title] + [f"- {re.sub(r'^[0-9]+[.)] *', '', r)}" for r in rows]
    return "\n".join(lines)


def deep_result(state):
    steps = state["steps"]
    if "plan" not in steps:
        return None
    found = findings(state)
    facts = {f["id"]: f for f in found["facts"]}
    pages = state["pages"]
    rounds = len(_round_keys(state, "review"))
    round_rows = [{"round": r, "new_core": len(new_core(state, r))} for r in range(1, rounds + 1)]
    level = state.get("level") or 5
    end = search_end(state)
    out = {"partial": "verified" not in steps, "has_report": "report" in steps,
           "directions": searched_directions(state), "skipped_directions": skipped_directions(state),
           "not_covered": not_covered(state),
           "failed_pages": [{"url": p["url"], "reason": p["reason"]} for p in pages.values() if not p["ok"]],
           "rounds": round_rows, "search_end": end, "level": level,
           "more_directions": len(pending_directions(state)) if end == "level_limit" else 0,
           "counts": {"items": len(found["items"]), "facts": len(facts)}}
    groups = core_groups(state, found)
    core_ids = {g["id"] for g in groups}
    top, others, dropped = _same(state), {}, {}
    off = excluded(state, found)
    core_step = steps.get("core")
    if core_step and "dropped" in core_step:  # 핵심 비교에서 뺀 것(새 형식에서만)
        kept = {top(str(i["id"])) for i in core_step["items"]}
        reasons = {top(str(d.get("id"))): d.get("reason") for d in core_step["dropped"] if isinstance(d, dict)}
        for g in groups:
            if g["id"] not in kept or g["id"] in reasons:
                off[g["id"]] = reasons.get(g["id"]) or "핵심 비교에서 의도와 목적이 달라 뺐습니다."
        members = {top(i["id"]) for i in found["items"]}
        for cid, reason in reasons.items():  # '그 밖에 찾은 것'을 의도와 다시 대조해 뺀 것
            if cid in members and cid not in core_ids and cid not in off:
                off[cid] = reason or "핵심 비교에서 의도와 목적이 달라 뺐습니다."
    if core_step or "report" in steps:
        final = final_claims(state, facts)

        def use(claims):
            return [final[id(c)] for c in claims]
    if core_step:
        names = {g["id"]: g for g in groups if g["id"] not in off}
        out["core"] = [{"name": names[top(i["id"])]["name"], "kind": names[top(i["id"])]["kind"],
                        "status": names[top(i["id"])]["status"],
                        "url": web.normalize(names[top(i["id"])]["url"]) or "", "what": i["what"],
                        "match": use(i["match"]), "diff": use(i["diff"])}
                       for i in core_step["items"] if top(i["id"]) in names]
    else:
        chosen = [g["id"] for g in groups if g["id"] not in off]
        rows = {i["id"]: i for i in found["items"]}
        if _round_keys(state, "review"):  # 검토가 끝났으면 검토가 고른 핵심만(제외한 것은 core_groups에서 이미 빠진다)
            shown = [rows[c] for c in chosen]
        else:  # 아직 검토 전이면 자료 읽기의 1차 분류를 쓰되, 의도와 달라 뺀 것은 넣지 않는다
            shown = [i for i in found["items"] if i["relevance"] == "core" and top(i["id"]) not in off]

        def points(ps):
            return [{"text": p["text"], "kind": "fact" if p["fact"] else "guess",
                     "sources": [facts[p["fact"]]["source"]] if p["fact"] else []} for p in ps]
        out["core"] = [{"name": i["name"], "kind": i["kind"], "status": i["status"], "url": web.normalize(i["url"]) or "",
                        "what": i["what"], "match": points(i["match"]), "diff": points(i["diff"])} for i in shown]
    if "report" in steps:
        report = steps["report"]
        out.update(headline=report["headline"], exists=use(report["exists"]), missing=use(report["missing"]),
                   sections=[{"key": k, "title": t, "applies": report["sections"][k]["applies"],
                              "skip_reason": report["sections"][k]["skip_reason"],
                              "claims": use(report["sections"][k]["claims"])} for k, t in prompts.SECTIONS.items()])
    else:
        out["facts"] = [{"topic": prompts.TOPICS.get(f["topic"], "기타"), "text": f["text"], "kind": "fact",
                         "sources": [f["source"]]} for f in found["facts"] if f["topic"] != "item"]
    core_names = {_key(c["name"]) for c in out["core"]}
    for item in found["items"]:
        cid = top(item["id"])
        url = web.normalize(item["url"]) or next(
            (facts[p["fact"]]["source"]["url"] for p in item["match"] + item["diff"] if p["fact"]), "")
        row = {"name": item["name"], "kind": item["kind"], "what": item["what"], "url": url}
        if cid in off:
            if _key(item["name"]) not in core_names:
                dropped.setdefault(_key(item["name"]), {**row, "reason": off[cid]})
        elif cid not in core_ids and _key(item["name"]) not in core_names:
            others.setdefault(_key(item["name"]), row)
    out["others"] = [o for k, o in others.items() if k not in dropped]
    out["dropped"] = list(dropped.values())
    return out


def _key(name):
    return re.sub(r"\W", "", name).lower()


def remaining(state):
    """아직 끝나지 않은 일들. 멈췄을 때 보여준다."""
    steps = state["steps"]
    if state["phase"] == "intent":
        return ["의도 파악", "조사 전체"]
    if state["mode"] == "shallow":
        return [label for key, label in (("s_search", "오픈소스 후보 검색"), ("s_open", "저장소 확인"),
                                         ("s_judge", "후보 비교와 추천")) if key not in steps] \
            or ([] if state["status"] == "done" else ["추천과 토큰 비교 다시 맞추기"])
    if "plan" not in steps:
        return ["조사 방향 정하기", "검색과 자료 읽기", "보고서 작성", "출처 재확인"]
    if state.get("rereview"):
        return ["높은 레벨로 더 찾아볼 방향 다시 정하기", "새 방향이 나오면 검색과 자료 읽기, 보고서 다시 만들기"]
    level = LEVELS.get(state.get("level") or 5, LEVELS[5])
    out, directions, finished = [], steps["plan"]["directions"][:level["plan"]], False
    forced = state.get("forced_rounds", [])
    for r in range(1, level["rounds"] + 1):
        if f"dirs:{r}" in steps:
            directions = steps[f"dirs:{r}"]["directions"]
            if not directions:
                finished = True
                break
        for i, d in enumerate(directions):
            if f"search:{r}:{i}" not in steps:
                out.append(f"{r}회차 검색: {d['title']}")
            elif f"extract:{r}:{i}" not in steps and (f"open:{r}:{i}" not in steps or any(
                    state["pages"][p]["ok"] for p in steps[f"open:{r}:{i}"])):
                out.append(f"{r}회차 자료 읽기: {d['title']}")
        review = steps.get(f"review:{r}")
        if not review:
            out.append(f"{r}회차 검토와 빠진 것 다시 찾기")
            break
        directions = review["next_directions"][:level["next"]]
        if r > 1 and not new_core(state, r) and r not in forced or not directions:
            finished = True
            break
    if finished or f"review:{level['rounds']}" in steps:
        out = []
    for key, label in (("core", "핵심 대상 비교"), ("report", "보고서 작성"), ("verified", "출처 재확인")):
        if key not in steps:
            out.append(label)
    return out


# ── 단계별 사용량 ────────────────────────────────────

def _raw_tokens(usage, provider):
    cached = usage.get("cache_read", 0) / 10 if provider == "claude" else usage.get("cache_read", 0)
    return usage.get("input", 0) + usage.get("output", 0) + usage.get("cache_write", 0) + cached + usage.get("estimated", 0)


def stage_rows(state):
    """화면과 결과 파일에 보일 단계별 사용량. 기록이 없는 예전 조사는 None.
    토큰은 반올림 차이까지 나눠 합계가 전체 사용량과 정확히 같게 한다."""
    stages = state.get("stages")
    if stages is None:
        return None
    provider = state["settings"]["provider"]
    order = list(STAGES)
    rows = sorted(stages.values(), key=lambda r: (order.index(r["kind"]) if r["kind"] in order else 99, r["model"], r["effort"]))
    raws = [_raw_tokens(r["usage"], provider) for r in rows]
    total = ai.tokens(state["usage"], provider)
    recorded = round(sum(raws))
    floors = [int(x) for x in raws]
    for i in sorted(range(len(raws)), key=lambda i: floors[i] - raws[i])[:max(0, recorded - sum(floors))]:
        floors[i] += 1
    out = []
    for row, n in zip(rows, floors):
        est = row["usage"].get("estimated", 0)
        out.append({"kind": row["kind"], "label": STAGES.get(row["kind"], (row["kind"],))[0], "model": row["model"],
                    "effort": row["effort"], "calls": row["calls"], "tokens": n, "measured": n - est, "estimated": est})
    missing = total - sum(floors)
    if missing > 0:  # 업데이트 전에 쓴 양은 단계별 기록이 없다
        out.append({"kind": "", "label": "업데이트 전(단계별 기록 없음)", "model": "", "effort": "",
                    "calls": max(0, state["calls"] - sum(r["calls"] for r in rows)), "tokens": missing,
                    "measured": missing - max(0, state["usage"].get("estimated", 0) - sum(r["usage"].get("estimated", 0) for r in rows)),
                    "estimated": max(0, state["usage"].get("estimated", 0) - sum(r["usage"].get("estimated", 0) for r in rows))})
    return out


# ── 더 깊게 이어가기 ─────────────────────────────────

NOTHING_MORE = "더 찾아볼 방향이 남지 않아 끝난 조사라 레벨을 올려도 새로 찾을 것이 없습니다."


def pending_directions(state):
    """마지막 검토가 낸 다음 방향 중 이미 찾아본 방향·검색어와 겹치지 않아 실제로 찾을 것."""
    steps = state["steps"]
    rounds = len(_round_keys(state, "review"))
    last = steps.get(f"review:{rounds}") if rounds else None
    if not last:
        return []
    nxt = steps.get(f"dirs:{rounds + 1}")
    if nxt is not None:
        return nxt["directions"]
    level = LEVELS.get(state.get("level") or 5, LEVELS[5])
    return dedup_directions(state, rounds + 1, last["next_directions"][:level["next"]])[0]


def has_more(state):
    """아직 찾아보지 않은 다음 방향이 남아 있는가."""
    return bool(pending_directions(state))


def can_deepen(state, level=None):
    """레벨을 올려 이어갈 수 있으면 빈 문자열, 아니면 이유. level이 없으면 바로 위 레벨로 본다."""
    if state["mode"] != "deep":
        return "deep 조사만 레벨을 올릴 수 있습니다."
    current = state.get("level") or 5
    level = current + 1 if level is None else level
    if level not in LEVELS or level <= current:
        return "지금보다 높은 레벨을 골라 주세요."
    if state["status"] not in ("done", "stopped") or state["phase"] != "research":
        return "끝났거나 멈춘 조사만 레벨을 올려 이어갈 수 있습니다."
    # 다음 방향이 없어 끝났어도 높은 레벨의 검토로 더 찾을 방향을 다시 정할 수 있다. 검토한 회차가 없을 때만 막는다.
    if state["status"] == "done" and not _round_keys(state, "review"):
        return NOTHING_MORE
    return ""


def deepen(state, level):
    """레벨을 올린다. 새 회차를 찾게 되면 앞의 보고서 단계는 기록으로 옮겨 새로 찾은 것까지 반영해 다시 만든다.
    끝난 검색, 연 자료, 자료 읽기는 그대로 두어 다시 하지 않는다."""
    old = state.get("level") or 5
    steps = state["steps"]
    rounds = len(_round_keys(state, "review"))
    more = rounds > 0 and rounds < LEVELS[level]["rounds"]
    if more and has_more(state):
        finals = [k for k in steps if k in ("core", "report", "verified") or k.startswith("verify:")]
        if finals:
            state.setdefault("history", []).append(
                {"level": old, "at": store.now(), "steps": {k: steps.pop(k) for k in finals}})
        if rounds > 1 and not new_core(state, rounds):
            state["forced_rounds"] = sorted(set(state.get("forced_rounds", [])) | {rounds})
    elif more and not state.get("rereview"):
        # 찾아볼 방향이 남지 않았다: 마지막 검토를 높은 레벨의 한도로 다시 해 다음 방향만 새로 받는다.
        # 보고서는 새 회차를 실제로 찾을 때 기록으로 옮기고 다시 만든다(새 방향이 없으면 그대로 둔다).
        if rounds > 1 and not new_core(state, rounds):
            state["forced_rounds"] = sorted(set(state.get("forced_rounds", [])) | {rounds})
        moved = {k: steps.pop(k) for k in (f"rereview:{rounds}", f"dirs:{rounds + 1}") if k in steps}
        moved[f"review:{rounds}"] = dict(steps[f"review:{rounds}"])
        state["rereview"] = {"round": rounds}
        state.setdefault("history", []).append({"level": old, "at": store.now(), "steps": moved})
    state["level"] = level
    return more
