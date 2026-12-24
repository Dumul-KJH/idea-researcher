"use strict";
const main = document.getElementById("main");
const MODES = { shallow: "shallow", deep: "deep" };
const STATUS = { understanding: "의도 파악 중", intent_ready: "의도 확인 필요", running: "조사 중", stopped: "멈춤", done: "완료" };
const ITEM_STATUS = { active: "운영 중", ended: "종료·중단", unknown: "" };
const FIT = { high: "거의 그대로 맞음", partial: "일부 맞음", low: "맞지 않음" };
let config = { default_budget: 4500000, min_budget: 100000, default_level: 3, levels: [], stages: [] };
let timer = null, shown = "", drawn = "";

// 화면 조각을 만든다. 글은 언제나 글로만 넣어 자료 속 코드가 실행되지 않게 한다.
function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") Object.assign(node.style, value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false && c !== ""));
  return node;
}
const num = (n) => Number(n).toLocaleString("ko-KR");
const range = ([a, b]) => `${num(a)}~${num(b)} 토큰`;
const when = (iso) => new Date(iso).toLocaleString("ko-KR", { month: "long", day: "numeric", hour: "2-digit", minute: "2-digit" });
const host = (url) => { try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return url; } };
const link = (url, text, props) => /^https?:\/\//.test(url) ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer", ...props }, text) : h("span", {}, text);

let toastTimer;
function toast(text) {
  const box = document.getElementById("toast");
  box.textContent = text;
  box.className = "on";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, 4500);
}
function hideToast() {
  clearTimeout(toastTimer);
  const box = document.getElementById("toast");
  box.className = "";
  box.textContent = "";
}

async function api(path, body) {
  let res;
  try {
    res = await fetch("/api" + path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch {
    throw new Error("도구에 연결할 수 없습니다. 터미널에서 도구가 켜져 있는지 확인해 주세요.");
  }
  const data = await res.json();
  if (!res.ok) {
    const err = new Error(data.error || "요청을 처리하지 못했습니다.");
    err.stale = !!data.stale;
    throw err;
  }
  return data;
}

// 누르는 동안 버튼을 잠그고, 실패하면 이유를 알려준다.
async function act(event, work) {
  event.preventDefault();
  const button = event.submitter || event.currentTarget;
  button.disabled = true;
  try { await work(); } catch (error) { toast(error.message); } finally { button.disabled = false; }
}

// ── 공통 조각 ──────────────────────────────────

function claim(c, tag = "li") {
  const label = { guess: "추측", unverified: "확인 못 함" }[c.kind];
  return h(tag, {}, label && h("span", { className: "kind " + c.kind }, label), c.text,
    (c.sources || []).map((s) => link(s.url, host(s.url), { className: "src", title: `${s.title}\n“${s.quote}”` })));
}
const claims = (list) => h("ul", { className: "claims" }, list.map((c) => claim(c)));
const legend = () => h("p", { className: "hint" }, "표시가 없는 문장은 옆의 출처를 직접 열어 확인한 사실입니다. 출처에 마우스를 올리면 근거가 된 원문이 보입니다. ",
  h("span", { className: "kind guess" }, "추측"), "은 자료를 바탕으로 한 판단, ", h("span", { className: "kind unverified" }, "확인 못 함"), "은 근거를 찾지 못한 것입니다.");

function usageText(r) {
  const u = r.usage;
  const cache = r.settings.provider === "claude" ? "의 1/10" : "";
  const estimate = u.estimated ? ` · 중단 등으로 미집계된 호출의 추정량 ${num(u.estimated)} 토큰 포함` : "";
  const skipped = ` · 중복이라 건너뛴 검색 ${num(r.skipped_searches || 0)}번`;
  return h("p", { className: "meta usage" }, "쓴 양 ", h("b", {}, num(r.tokens)), " 토큰", r.mode === "deep" && [" / 상한 ", h("b", {}, num(r.budget))],
    `  (CLI 집계 · 입력 ${num(u.input)}, 캐시 저장 ${num(u.cache_write)}, 출력 ${num(u.output)}, 캐시 읽기 ${num(u.cache_read)}${cache})${estimate} · 검색 ${num(r.searches)}번${skipped} · 직접 열어 확인한 자료 ${num(r.pages_opened)}개`);
}

// 단계별 사용량: 단계, 모델과 추론 강도, 호출 수, 토큰, 실제 집계와 추정의 구분.
function stageTable(r) {
  if (!r.stages) return h("p", { className: "hint stages-none" }, "단계별 사용량 기록이 없습니다. 이 기능이 생기기 전에 한 조사입니다.");
  const rows = r.stages.map((s) => h("tr", {}, h("td", {}, s.label), h("td", {}, s.model ? `${s.model} · ${strength(s.effort)}` : "—"),
    h("td", { className: "n" }, num(s.calls)), h("td", { className: "n" }, num(s.tokens)),
    h("td", {}, s.estimated ? `실제 ${num(s.measured)} + 추정 ${num(s.estimated)}` : "실제 집계")));
  const total = r.stages.reduce((a, s) => a + s.tokens, 0), calls = r.stages.reduce((a, s) => a + s.calls, 0);
  return h("div", { className: "scroll" }, h("table", { className: "stages" },
    h("thead", {}, h("tr", {}, h("th", {}, "단계"), h("th", {}, "모델 · 추론 강도"), h("th", {}, "호출"), h("th", {}, "토큰"), h("th", {}, "집계"))),
    h("tbody", {}, rows), h("tfoot", {}, h("tr", {}, h("td", {}, "합계"), h("td", {}, ""), h("td", { className: "n" }, num(calls)), h("td", { className: "n" }, num(total)), h("td", {}, "")))),
    h("p", { className: "hint" }, r.settings.provider === "claude" ? "Claude Code의 캐시 읽기는 1/10로 셉니다." : "이 공급자는 캐시 읽기를 모두 셉니다. 같은 일도 Claude Code보다 크게 보일 수 있습니다."));
}

const levelText = (r) => r.mode === "deep" && r.level ? ` · 레벨 ${r.level}` : "";
function head(r, title) {
  return [h("p", { className: "meta" }, `${MODES[r.mode]} 조사${levelText(r)} · ${when(r.created)} · ${settingsText(r.settings, r.mode)}`), h("h1", {}, title)];
}

function intentBox(r) {
  if (!r.intent) return null;
  return h("details", { className: "panel" }, h("summary", {}, "아이디어와 조사한 의도"),
    h("p", { style: { whiteSpace: "pre-wrap" } }, r.idea), h("h3", {}, "진짜 목적"), h("p", {}, r.intent.purpose),
    h("h3", {}, "찾아야 할 것"), h("ul", { className: "plainlist" }, r.intent.find.map((x) => h("li", {}, x))),
    r.intent.exclude.length > 0 && [h("h3", {}, "제외할 것"), h("ul", { className: "plainlist" }, r.intent.exclude.map((x) => h("li", {}, x)))]);
}

function koTokens(raw) {
  const n = Number(raw);
  if (raw === "" || raw === null || raw === undefined || !Number.isFinite(n) || n <= 0) return "";
  let unit = "";
  if (n >= 1e8) {
    const eok = Math.floor(n / 1e8), man = Math.round((n % 1e8) / 1e4);
    unit = man ? `${num(eok)}억 ${num(man)}만` : `${num(eok)}억`;
  } else if (n >= 1e4) {
    unit = n % 1e4 === 0 ? `${num(n / 1e4)}만`
      : n % 1000 === 0 ? `${(n / 1e4).toFixed(1)}만`
      : `약 ${(n / 1e4).toFixed(1)}만`;
  }
  return unit ? `${num(n)} 토큰 (${unit})` : `${num(n)} 토큰`;
}

function budgetField(value, extra) {
  const readout = h("span", { className: "meta budget-readout", "aria-live": "polite" }, koTokens(value));
  const input = h("input", {
    type: "number", name: "budget", id: "budget", min: config.min_budget, max: 100000000, step: 1, value, required: true, ...extra,
    oninput: () => { readout.textContent = koTokens(input.value); },
  });
  return h("div", { className: "row budget-row" }, input, readout);
}

// ── 새 조사 ────────────────────────────────────

const PROVIDERS = { claude: "Claude Code", codex: "Codex", antigravity: "Antigravity" };
const EFFORT = { none: "사용 안 함", minimal: "최소", low: "낮음", medium: "보통", high: "높음", xhigh: "매우 높음", max: "최대", ultra: "울트라", persistent: "지속" };
const CHECK = { ready: "사용 가능", failed: "확인 실패", missing: "미설치", login: "로그인 필요", unavailable: "사용 불가", limit: "한도 소진" };
const strength = (value) => value ? `${EFFORT[value] || value} (${value})` : "조절 불가";
function resetNote(raw) {
  const at = typeof raw === "number" ? (raw > 1e12 ? raw : raw * 1000) : raw;
  return at && Number.isFinite(new Date(at).getTime()) ? " 해제 예정 " + when(at) : "";
}
function settingsText(s, mode) {
  return s.model === "legacy" ? "기존 Claude 방식 · Sonnet 낮음 / 보통" + (mode === "deep" ? " · Opus 보통" : "")
    : s.model === "auto" ? `${PROVIDERS[s.provider] || s.provider} · 단계별 자동`
    : `${PROVIDERS[s.provider] || s.provider} · ${s.model} · 추론 강도 ${strength(s.effort)}`;
}

// 단계별 자동에서 어느 단계에 어떤 모델과 강도를 쓰는지.
function autoPlan(info) {
  const pick = (role, effort) => (info.auto || []).find((a) => a.role === role && a.effort === effort);
  const groups = new Map();
  for (const st of config.stages) {
    const a = pick(st.role, st.effort);
    if (!a) continue;
    const key = `${a.model} · ${strength(a.effort)}`;
    groups.set(key, [...(groups.get(key) || []), st.label]);
  }
  return [...groups].map(([key, labels]) => h("li", {}, h("b", {}, key), " — " + labels.join(", ")));
}

function providerFields(submit) {
  const pick = (id) => h("select", { name: id, id });
  const option = (value, text, disabled) => h("option", { value, disabled }, text);
  const provider = pick("provider"), model = pick("model"), effort = pick("effort");
  const refresh = h("button", { type: "button", className: "plain refresh", onclick: () => load(true) }, "새로고침");
  const status = h("div", { className: "hint", role: "status" });
  const details = h("div", { className: "hint" });
  const plan = h("div", { className: "hint auto-plan" });
  let current = {};
  const rows = new Map();
  let seq = 0;
  for (const [id, label] of Object.entries(PROVIDERS)) provider.append(option(id, label));

  function sync() {
    const row = rows.get(model.value);
    submit.disabled = model.disabled || !row || !!row.reason;
  }

  function showPlan() {
    const auto = model.value === "legacy" || model.value === "auto";
    const row = rows.get(model.value);
    plan.replaceChildren(...(auto && current.auto ? [h("p", {}, "단계별 자동: 같은 구독 안에서 가벼운 단계는 가벼운 모델, deep의 계획·검토·핵심 비교·보고서는 강한 모델을 씁니다."),
      h("ul", { className: "plainlist" }, autoPlan(current)), row && row.reason && h("p", { className: "issue" }, "시작할 수 없습니다: " + row.reason)] : []));
  }

  function showEfforts(keep) {
    const row = rows.get(model.value);
    const levels = row?.efforts || [];
    effort.replaceChildren(...(levels.length ? levels.map((v) => option(v, strength(v))) :
      [option("", model.value === "legacy" || model.value === "auto" ? "단계별 자동" : row ? "조절 불가" : "—")]));
    if (levels.includes(keep)) effort.value = keep;
    effort.disabled = model.disabled || !levels.length;
    showPlan();
    sync();
  }

  async function load(preserve = false) {
    const request = ++seq;
    const id = provider.value, prev = preserve && model.value, level = preserve && effort.value;
    rows.clear();
    model.replaceChildren(option("", "확인 중…"));
    model.disabled = refresh.disabled = true;
    showEfforts();
    status.textContent = `${PROVIDERS[id]} 설치와 구독을 확인하고 있습니다.`;
    details.replaceChildren();
    let info;
    try { info = await api("/providers/" + id); }
    catch (err) { info = { status: "failed", message: err.message, models: [] }; }
    if (seq !== request) return;
    current = info;
    refresh.disabled = false;
    const login = info.logged_in ? "구독 로그인 완료" : info.logged_in === false ? "" : "로그인 미확인";
    const summary = [info.installed && "설치됨", info.installed && login, CHECK[info.status]].filter(Boolean).join(" · ");
    const reset = resetNote(info.resets_at);
    status.replaceChildren(h("span", { className: info.status === "ready" ? "ready" : "issue" }, summary),
      info.message && h("p", {}, info.message + reset));
    if (id === "claude") rows.set("legacy", { name: "기존 Claude 방식 (단계별 자동)", efforts: [], reason: info.legacy_reason || info.message });
    else rows.set("auto", { name: "단계별 자동", efforts: [], reason: info.status === "ready" ? info.auto_reason || "" : info.message });
    for (const row of info.models) rows.set(row.id, row);
    model.replaceChildren();
    const unavailable = [];
    for (const [value, row] of rows) {
      model.append(option(value, row.name + (row.reason ? " · 사용 불가" : ""), !!row.reason));
      if (row.reason && row.reason !== info.message && value !== "auto" && value !== "legacy") unavailable.push(h("li", {}, row.name + " — " + row.reason + resetNote(row.resets_at)));
    }
    if (unavailable.length) details.append(h("details", {}, h("summary", {}, "사용할 수 없는 모델과 이유"),
      h("ul", { className: "plainlist" }, unavailable)));
    if (!rows.size) model.append(option("", "목록 없음"));
    // 단계별 자동은 막혀도 선택을 그대로 두어 막힌 이유를 보여 준다(다른 모델로 바꿔 쓰지 않는다).
    const keepAuto = (prev === "auto" || prev === "legacy") && rows.has(prev);
    if (prev && !keepAuto && info.status === "ready" && (!rows.has(prev) || rows.get(prev).reason || (level && !rows.get(prev).efforts.includes(level)))) {
      model.prepend(option("", "다시 선택해 주세요", true));
      model.value = "";
    } else if (prev && rows.has(prev)) model.value = prev;
    else if (id === "claude") model.value = "legacy";
    else if (rows.has("auto")) model.value = "auto";
    else if (!model.value && rows.size) {
      model.prepend(option("", "사용할 수 있는 모델 없음", true));
      model.value = "";
    }
    model.disabled = info.status !== "ready";
    showEfforts(level);
    if (model.disabled) submit.disabled = effort.disabled = true;
  }
  provider.onchange = () => load();
  model.onchange = () => showEfforts();
  load();
  const field = (el, title) => h("div", {}, h("label", { htmlFor: el.id }, title), el);
  const el = h("div", { className: "settings" },
    h("div", { className: "selectors" }, field(provider, "공급자"), field(model, "모델"), field(effort, "추론 강도")),
    h("div", { className: "status-row" }, status, refresh), plan, details);
  return { el, refresh: () => load(true), sync };
}

const short = (n) => n >= 1e4 ? `${num(Math.round(n / 1e4))}만` : num(n);
function levelTable(current, onpick, min = 0) {
  const rows = config.levels.filter((l) => l.level > min).map((l) => h("tr", {},
    h("td", {}, h("label", { className: "level-pick" }, h("input", { type: "radio", name: "level", value: l.level, checked: l.level === current, onchange: () => onpick(l) }), ` 레벨 ${l.level}`)),
    h("td", {}, l.level === 5 ? "6~12개" : `약 ${l.directions}개`), h("td", {}, `최대 ${l.rounds}회차`), h("td", {}, `${l.searches}번`),
    h("td", {}, `${short(l.expected[0])}~${short(l.expected[1])} 토큰`), h("td", {}, `${short(l.budget)} 토큰`)));
  return h("div", { className: "scroll" }, h("table", { className: "levels" },
    h("thead", {}, h("tr", {}, h("th", {}, "레벨"), h("th", {}, "찾아볼 방향"), h("th", {}, "회차"), h("th", {}, "방향마다 검색"), h("th", {}, "예상 사용량"), h("th", {}, "기본 상한"))),
    h("tbody", {}, rows)));
}

function showNew() {
  const submit = h("button", { type: "submit", disabled: true }, "의도 파악하기");
  const fields = providerFields(submit);
  const budgetRow = budgetField(config.default_budget, { disabled: true });
  const budgetInput = budgetRow.querySelector("input");
  const setBudget = (l) => { budgetInput.value = l.budget; budgetInput.dispatchEvent(new Event("input")); };
  const budget = h("div", { hidden: true, className: "stack deep-only" }, h("div", {}, h("h3", {}, "deep 레벨"),
    h("p", { className: "hint" }, "레벨이 높을수록 더 많은 방향을 더 여러 회차에 걸쳐 찾습니다. 레벨 5는 예전 deep과 같은 깊이로, 새 핵심 대상이 나오지 않을 때까지 찾습니다. 예상 사용량은 Claude Code 기준 어림값입니다."),
    levelTable(config.default_level, setBudget)),
    h("div", {}, h("label", { htmlFor: "budget" }, "사용량 상한 (토큰)"), budgetRow,
      h("p", { className: "hint" }, "여기에 닿으면 그때까지의 결과를 저장하고 멈춥니다. 나중에 상한을 올려 이어서 할 수 있습니다.")));
  const option = (value, name, text) => h("label", {}, h("input", { type: "radio", name: "mode", value, checked: value === "shallow", onchange: () => { const hide = form.elements.mode.value !== "deep"; budget.hidden = hide; budgetInput.disabled = hide; } }),
    h("strong", {}, name), h("p", {}, text));
  const form = h("form", {
    className: "stack", onsubmit: (e) => act(e, async () => {
      const deep = form.elements.mode.value === "deep";
      const { provider, model, effort } = form.elements;
      const settings = { provider: provider.value, model: model.value, effort: effort.value };
      try {
        const made = await api("/researches", { settings, idea: form.elements.idea.value, mode: form.elements.mode.value, ...(deep && { level: Number(form.elements.level.value), budget: Number(form.elements.budget.value) }) });
        location.hash = "#/r/" + made.id;
      } catch (error) {
        if (error.stale) fields.refresh();
        throw error;
      }
    }).finally(fields.sync),
  },
  h("div", {}, h("label", { htmlFor: "idea" }, "아이디어"), h("textarea", { id: "idea", name: "idea", className: "idea", required: true, maxLength: 20000, placeholder: "누구의 어떤 불편을 어떻게 풀고 싶은지 편하게 적어 주세요." })),
  h("fieldset", {}, h("legend", {}, "조사 방식"), h("div", { className: "modes" },
    option("shallow", "shallow · 오픈소스 탐색", "만들려는 기능을 대신할 오픈소스(소스 공개, 사용 조건 명시)를 찾고, 활용하는 편이 직접 개발보다 토큰을 아끼는지 판단합니다. 유료·비공개 서비스는 넣지 않습니다. 몇 분 걸립니다."),
    option("deep", "deep · 레벨 1~5", "사업 아이템의 초기 조사를 합니다. 국내외의 비슷한 시도, 수요, 가격, 규제, 실패 사례까지 찾습니다. 레벨에 따라 몇 분에서 수십 분 걸립니다."))),
  budget, fields.el, h("div", {}, submit));
  main.replaceChildren(h("h1", {}, "이미 있는지 먼저 찾아봅니다"),
    h("p", { className: "lead" }, "아이디어를 적으면 조사하기 전에 파악한 의도를 보여드립니다. 확인하고 고친 다음 조사를 시작합니다."),
    form);
}

// ── 의도 확인 ──────────────────────────────────

function showIntent(r) {
  const lines = (text) => text.split("\n").map((x) => x.replace(/^[-•]\s*/, "").trim()).filter(Boolean);
  const area = (name, label, value, rows, hint) => h("div", {}, h("label", { htmlFor: name }, label, hint && h("span", { className: "hint" }, "  " + hint)), h("textarea", { id: name, name, rows, value }));
  const parts = [...head(r, "이렇게 이해했습니다"), h("p", { className: "lead", style: { whiteSpace: "pre-wrap" } }, r.idea)];
  if (r.questions.length) {
    const form = h("form", { className: "panel stack", onsubmit: (e) => act(e, async () => { await api(`/researches/${r.id}/answer`, { answers: r.questions.map((_, i) => form.elements["q" + i].value) }); open(); }) },
      h("h2", {}, "먼저 확인하고 싶은 것이 있습니다"), h("p", { className: "hint" }, "답에 따라 찾을 대상이 달라집니다."),
      r.questions.map((q, i) => h("div", {}, h("label", { htmlFor: "q" + i }, q.question),
        h("div", { className: "row", style: { marginTop: "6px" } }, q.options.map((o) => h("button", { type: "button", className: "option", onclick: () => { form.elements["q" + i].value = o; } }, o))),
        h("input", { type: "text", id: "q" + i, name: "q" + i, placeholder: "보기를 누르거나 직접 적어 주세요" }))),
      h("button", { type: "submit" }, "답을 반영해 의도 다시 정리하기"));
    parts.push(form);
  }
  const form = h("form", { className: "panel stack", onsubmit: (e) => act(e, async () => {
    const el = form.elements;
    await api(`/researches/${r.id}/start`, { intent: { purpose: el.purpose.value, find: lines(el.find.value), exclude: lines(el.exclude.value) }, ...(r.mode === "deep" && { budget: Number(el.budget.value) }) });
    open();
  }) },
  h("h2", {}, r.questions.length ? "지금까지 짐작한 의도" : "파악한 의도"), h("p", { className: "hint" }, "틀린 곳이 있으면 고쳐 주세요. 고친 내용대로 조사합니다."),
  area("purpose", "진짜 목적", r.intent.purpose, 3), area("find", "찾아야 할 것", r.intent.find.join("\n"), 5, "한 줄에 하나"), area("exclude", "제외할 것", r.intent.exclude.join("\n"), 4, "한 줄에 하나"),
  r.mode === "deep" && h("p", { className: "hint" }, `deep 레벨 ${r.level}로 조사합니다.`),
  r.mode === "deep" && h("div", {}, h("label", { htmlFor: "budget" }, "사용량 상한 (토큰)"), budgetField(r.budget)),
  h("button", { type: "submit", className: r.questions.length ? "plain" : "" }, r.questions.length ? "답하지 않고 이대로 조사하기" : `${MODES[r.mode]} 조사 시작하기`));
  parts.push(form);
  main.replaceChildren(...parts);
}

// ── 진행 중, 멈춤 ──────────────────────────────

const logList = (r) => h("ul", { className: "log" }, [...r.log].reverse().map((l) => h("li", {}, h("time", {}, new Date(l.at).toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false })), h("span", {}, l.text))));

function showRunning(r) {
  const deep = r.mode === "deep" && r.status === "running";
  main.replaceChildren(...head(r, r.status === "understanding" ? "의도를 파악하고 있습니다" : "조사하고 있습니다"),
    h("p", { className: "lead", style: { whiteSpace: "pre-wrap" } }, r.idea),
    h("section", { className: "panel stack" }, h("p", { className: "busy" }, r.log.length ? r.log.at(-1).text : "시작했습니다."),
      deep && h("div", { className: "meter" }, h("i", { style: { width: Math.min(100, 100 * r.tokens / r.budget) + "%" } })), usageText(r),
      h("p", { className: "hint" }, "이 창을 닫아도 도구가 켜져 있으면 계속 조사합니다."),
      h("button", { className: "plain", onclick: (e) => act(e, async () => { await api(`/researches/${r.id}/stop`, {}); toast("멈추고 저장하는 중입니다."); }) }, "멈추기")),
    ...(r.log.length ? [h("section", { className: "panel" }, h("h2", {}, "지금까지 한 일"), logList(r))] : []));
}

function stopBox(r) {
  const resetAt = r.stop.resets_at;
  const resetDate = resetAt ? new Date(typeof resetAt === "number" ? (resetAt > 1e12 ? resetAt : resetAt * 1000) : resetAt) : null;
  const validReset = resetDate && !Number.isNaN(resetDate.getTime());
  const limit = validReset && (resetDate.getTime() <= Date.now()
    ? `한도는 ${when(resetDate.toISOString())}에 풀렸습니다. 지금 이어서 조사할 수 있습니다.`
    : `한도는 ${when(resetDate.toISOString())}에 풀립니다. 그 뒤에 이어서 해 주세요.`);
  const raise = r.mode === "deep";
  const bump = Math.max(500000, Math.round(config.default_budget / 2 / 10000) * 10000);
  const suggested = r.stop.reason === "budget" || r.budget <= r.tokens
    ? Math.min(100000000, Math.ceil((Math.max(r.budget, r.tokens) + bump) / 10000) * 10000) : r.budget;
  const form = h("form", { className: "notice stack", onsubmit: (e) => act(e, async () => { await api(`/researches/${r.id}/resume`, raise ? { budget: Number(form.elements.budget.value) } : {}); open(); }) },
    h("h2", {}, r.stop.message), limit && h("p", {}, limit),
    h("p", {}, "끝난 부분은 모두 저장했습니다. 이어서 하면 끝난 부분은 다시 하지 않습니다."),
    h("div", {}, h("h3", {}, "덜 끝난 부분"), h("ul", { className: "plainlist" }, r.remaining.map((x) => h("li", {}, x)))),
    raise && h("div", {}, h("label", { htmlFor: "budget" }, "사용량 상한 (토큰)"), budgetField(suggested), h("p", { className: "hint" }, `지금까지 ${num(r.tokens)} 토큰을 썼습니다. 이 양을 포함한 전체 상한입니다.`)),
    h("button", { type: "submit" }, "이어서 조사하기"));
  return form;
}

// ── shallow 결과 ───────────────────────────────

function copy(text) {
  const fallback = () => {
    const area = h("textarea", { value: text });
    document.body.append(area); area.select(); document.execCommand("copy"); area.remove();
  };
  return (navigator.clipboard ? navigator.clipboard.writeText(text).catch(fallback) : Promise.resolve(fallback())).then(() => toast("요약을 복사했습니다."));
}

function candidate(c) {
  const rows = [...(c.price ? [["가격", c.price]] : []), ["사용 조건", c.license], ["관리 상태", c.maintenance]];
  return h("article", { className: "item" }, h("header", {}, h("h3", {}, c.url ? link(c.url, c.name) : c.name), h("span", {}, `${c.repo ? "오픈소스 " : ""}${c.kind} · ${FIT[c.fit]}`)),
    h("div", { className: "pair" }, h("div", {}, h("h4", {}, "충족하는 부분"), claims(c.meets)), h("div", {}, h("h4", {}, "부족한 부분"), claims(c.lacks))),
    h("dl", { className: "facts" }, c.repo && [h("dt", {}, "저장소"), h("dd", {}, c.url ? link(c.url, c.url) : "확인 못 함")],
      rows.map(([name, c2]) => [h("dt", {}, name), claim(c2, "dd")])));
}

function estimateTable(title, items) {
  return h("div", { className: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, title), h("th", {}, "토큰"))),
    h("tbody", {}, items.map((i) => h("tr", {}, h("td", {}, i.category ? `[${i.category}] ${i.what}` : i.what), h("td", {}, `${num(i.low)}~${num(i.high)}`))))));
}

function shallowResult(r) {
  const x = r.result;
  if (x.partial) return [h("section", { className: "panel stack" }, h("h2", {}, "지금까지 찾은 후보"),
    h("p", {}, x.found_count ? `검색으로 후보 ${num(x.found_count)}개를 찾았지만, 소스가 공개된 오픈소스인지와 사용 조건을 아직 확인하지 못했습니다. 유료 전용이나 소스 비공개 서비스가 섞여 있을 수 있어 비교가 끝난 뒤에 후보를 보여 드립니다.` : "아직 찾은 후보가 없습니다."))];
  const good = x.candidates.filter((c) => c.fit !== "low"), far = x.candidates.filter((c) => c.fit === "low");
  const top = Math.max(x.build.range[1], x.adopt.range[1], r.tokens, 1);
  const bar = (name, [a, b], color, text) => [h("span", {}, name), h("div", { className: "track", role: "img", "aria-label": `${name} ${text}` }, h("i", { style: { left: Math.min(99, 100 * a / top) + "%", width: 100 * Math.max(0, b - a) / top + "%", background: color } })), h("div", { className: "value" }, text)];
  return [
    h("section", { className: "panel" }, h("p", { className: "meta" }, "추천"), h("p", { className: "verdict" }, x.verdict_name), h("p", {}, x.verdict_reason),
      x.conflict && h("p", {}, h("span", { className: "kind guess" }, "주의"), "추천과 토큰 예상이 서로 맞지 않습니다. 참고만 해 주세요.")),
    h("section", { className: "panel" }, h("div", { className: "row", style: { justifyContent: "space-between" } }, h("h2", {}, "요약"), h("button", { className: "plain", onclick: () => copy(x.summary_text) }, "요약 복사")), h("pre", { className: "summary" }, x.summary_text)),
    h("section", { className: "panel stack" }, h("h2", {}, "예상 토큰 비교"), h("p", { className: "hint" }, "직접 개발과 대체는 Claude Code 기준 추정량입니다. 이번 조사는 선택한 공급자의 사용량입니다."),
      h("div", { className: "ranges" }, bar("직접 개발", x.build.range, "var(--build)", range(x.build.range)), bar("대체", x.adopt.range, "var(--adopt)", range(x.adopt.range)), bar("이번 조사", [0, r.tokens], "var(--soft)", `${num(r.tokens)} 토큰 (${r.usage.estimated ? "추정 포함" : "이미 씀"})`)),
      h("p", {}, x.estimate_basis), h("p", { className: "hint" }, `대체는 ${x.adopt.target} 기준입니다. 실제로 재어 본 값이 아니라 Claude Code로 개발할 때를 가정한 어림값이라, 차이가 1/4 안이면 비슷한 것으로 봅니다.`),
      h("details", {}, h("summary", {}, "무엇을 더한 값인지 보기"), estimateTable("직접 개발", x.build.items), estimateTable("대체", x.adopt.items))),
    h("section", { className: "panel" }, h("h2", {}, good.length ? "대신 쓸 수 있는 후보 (오픈소스)" : "적합한 오픈소스가 없습니다"), !good.length && h("p", {}, x.no_fit || "찾아본 범위에서는 이 기능을 대신할 만한 오픈소스를 찾지 못했습니다."), good.length > 0 && legend(), good.map(candidate),
      x.hidden > 0 && h("p", { className: "hint" }, `소스가 공개되지 않았거나 유료 전용이거나 사용 조건을 확인하지 못해 후보에서 뺀 것이 ${x.hidden}개 있습니다.`)),
    far.length > 0 && h("details", { className: "panel" }, h("summary", {}, `살펴봤지만 맞지 않는 것 ${far.length}개`), !good.length && legend(), far.map(candidate)),
  ];
}

// ── deep 결과 ──────────────────────────────────

function deepResult(r) {
  const x = r.result;
  const core = h("section", { className: "panel" }, h("h2", {}, x.has_report ? `핵심 목록 ${x.core.length}개` : `지금까지 찾은 대상 ${x.core.length}개`),
    x.core.length ? [h("p", { className: "hint" }, "내 의도와 맞는 점과 다른 점을 비교했습니다."),
      x.core.map((c) => h("article", { className: "item" }, h("header", {}, h("h3", {}, c.url ? link(c.url, c.name) : c.name), h("span", {}, [c.kind, c.kind !== "실패·중단" && ITEM_STATUS[c.status]].filter(Boolean).join(" · "))), h("p", {}, c.what),
        h("div", { className: "pair" }, h("div", {}, h("h4", {}, "맞는 점"), claims(c.match)), h("div", {}, h("h4", {}, "다른 점"), claims(c.diff)))))]
      : h("p", { className: "hint" }, x.has_report ? "핵심으로 꼽을 만한 대상을 찾지 못했습니다." : "아직 정리한 대상이 없습니다."));
  const endNote = { converged: ". 더 찾아도 새로운 핵심 대상이 나오지 않아 조사를 마쳤습니다.",
    exhausted: ". 추가로 찾아볼 새 방향이 없어 조사를 마쳤습니다.",
    max_rounds: ". 정해 둔 회차까지 모두 찾아봤습니다. 마지막까지 새 대상이 나왔으므로 빠진 것이 더 있을 수 있습니다.",
    level_limit: `. 레벨 ${x.level}의 최대 회차(${x.rounds.length}회)까지 찾아보고 레벨 한도 때문에 멈췄습니다. ${x.more_directions ? `아직 찾아볼 방향이 ${x.more_directions}개 남아 있어 ` : ""}더 높은 레벨로 올려 이어서 하면 더 찾을 수 있습니다.` }[x.search_end] || ".";
  const scope = h("section", { className: "panel stack" }, h("h2", {}, "어디까지 찾아봤나"),
    x.rounds.length > 0 && h("p", {}, x.rounds.map((n) => `${n.round}회차 새 핵심 대상 ${n.new_core}개`).join(", "), endNote),
    h("details", {}, h("summary", {}, `찾아본 방향 ${x.directions.length}개`), x.directions.map((d) => h("div", { className: "item" }, h("h3", {}, `${d.title}`), h("p", { className: "hint" }, `${d.round}회차 · ${d.goal} · 자료 ${d.opened}개 확인`), h("p", { className: "hint" }, "검색어: " + d.queries.join(" / "))))),
    h("h3", {}, "확인하지 못한 영역"), x.not_covered.length ? h("ul", { className: "plainlist" }, x.not_covered.map((t) => h("li", {}, t))) : h("p", {}, "따로 적을 것이 없습니다."),
    x.failed_pages.length > 0 && h("details", {}, h("summary", {}, `열지 못한 자료 ${x.failed_pages.length}개`), h("ul", { className: "plainlist" }, x.failed_pages.map((p) => h("li", {}, link(p.url, p.url), " — " + p.reason)))),
    (x.skipped_directions || []).length > 0 && h("details", {}, h("summary", {}, `이미 찾아본 것과 겹쳐 건너뛴 방향 ${x.skipped_directions.length}개`), h("ul", { className: "plainlist" }, x.skipped_directions.map((d) => h("li", {}, `${d.round}회차 ${d.title} — ${d.reason}`)))),
    x.others.length > 0 && h("details", {}, h("summary", {}, `그 밖에 찾은 것 ${x.others.length}개`), h("p", { className: "hint" }, "목적이 일부 겹치는 대상입니다."), h("ul", { className: "plainlist" }, x.others.map((o) => h("li", {}, o.url ? link(o.url, o.name) : o.name, ` (${o.kind}) ${o.what}`)))),
    (x.dropped || []).length > 0 && h("details", { className: "dropped" }, h("summary", {}, `의도와 달라 뺀 것 ${x.dropped.length}개`), h("p", { className: "hint" }, "같은 기술이나 같은 사용자층만 겹치고 목적이 다르거나 '제외할 것'에 해당해 목록에서 뺐습니다."), h("ul", { className: "plainlist" }, x.dropped.map((o) => h("li", {}, o.url ? link(o.url, o.name) : o.name, ` — ${o.reason}`)))),
    h("details", {}, h("summary", {}, `직접 열어 확인한 자료 ${r.sources.length}개`), h("ul", { className: "plainlist" }, r.sources.map((s) => h("li", {}, link(s.url, s.title || s.url), ` ${host(s.url)}`)))));
  if (!x.has_report) return [core, x.facts.length > 0 && h("section", { className: "panel" }, h("h2", {}, `지금까지 모은 사실 ${x.facts.length}개`), legend(), h("ul", { className: "claims" }, x.facts.map((f) => claim({ ...f, text: `[${f.topic}] ${f.text}` })))), scope];
  return [
    h("section", { className: "panel" }, h("p", { className: "meta" }, "결론"), h("p", { style: { fontSize: "1.25rem", fontWeight: 650, lineHeight: 1.5 } }, x.headline),
      h("div", { className: "two" }, h("div", {}, h("h2", {}, "이미 있는 것"), claims(x.exists)), h("div", {}, h("h2", {}, "아직 없는 것"), claims(x.missing))),
      h("div", { style: { marginTop: "16px" } }, legend(), x.partial && h("p", { className: "hint" }, "출처 재확인이 아직 끝나지 않은 보고서입니다."))),
    core,
    ...x.sections.map((s) => h("section", { className: "panel sections" }, h("h2", {}, s.title), s.applies ? claims(s.claims) : h("p", {}, "생략: " + s.skip_reason))),
    scope];
}

// ── 화면 전환 ──────────────────────────────────

// 끝났거나 멈춘 deep을 더 높은 레벨로 올려 이어간다. 끝난 검색과 연 자료는 다시 하지 않는다.
function deepenBox(r) {
  if (r.mode !== "deep" || r.phase !== "research" || !r.level || r.level >= 5) return null;
  if (r.nothing_more) return h("section", { className: "panel stack" }, h("h2", {}, "더 깊게 이어가기"),
    h("p", { className: "hint" }, "더 찾아볼 방향이 남지 않아 끝난 조사라 레벨을 올려도 새로 찾을 것이 없습니다. 다른 관점이 필요하면 의도를 바꿔 새 조사를 해 주세요."));
  const higher = config.levels.find((l) => l.level === r.level + 1);
  const pickBudget = (l) => Math.max(r.budget, l.budget, Math.ceil((r.tokens + 100000) / 10000) * 10000);
  const row = budgetField(pickBudget(higher));
  const input = row.querySelector("input");
  input.id = input.name = "deepen-budget";
  const form = h("form", { className: "panel stack deepen", onsubmit: (e) => act(e, async () => {
    await api(`/researches/${r.id}/deepen`, { level: Number(form.elements.level.value), budget: Number(input.value) });
    open();
  }) }, h("h2", {}, "더 깊게 이어가기"),
  h("p", { className: "hint" }, `지금은 레벨 ${r.level}입니다. 레벨을 올리면 이미 한 검색과 열어 본 자료, 끝난 단계는 다시 하지 않고 회차를 더 이어 찾은 뒤, 새로 찾은 것까지 반영해 보고서를 다시 만듭니다. 사용량은 지금까지 쓴 ${num(r.tokens)} 토큰에 더해집니다.`),
  levelTable(r.level + 1, (l) => { input.value = pickBudget(l); input.dispatchEvent(new Event("input")); }, r.level),
  h("div", {}, h("label", { htmlFor: "deepen-budget" }, "사용량 상한 (토큰, 지금까지 쓴 양 포함)"), row),
  h("button", { type: "submit" }, "레벨 올려 이어서 조사하기"));
  return form;
}

function showResult(r) {
  const body = r.result ? (r.mode === "shallow" ? shallowResult(r) : deepResult(r)) : [];
  const title = r.status === "stopped" ? "조사가 멈췄습니다" : r.mode === "shallow" ? "대체 판단" : "초기 조사 보고서";
  const deepened = (r.deepened || []).length ? h("p", { className: "hint" }, r.deepened.map((d) => `레벨 ${d.level}에서 더 깊게 이어감 (${when(d.at)})`).join(" · ")) : null;
  // 이 기능을 모르는 서버(재시작 전)에서는 config에 표시가 없어 링크를 그리지 않는다
  const exportLink = config.markdown_export && r.result ? h("p", {}, h("a", { className: "export", href: `/api/researches/${r.id}/markdown`, download: `idea-research-${r.id}.md` }, "Markdown 내보내기")) : null;
  main.replaceChildren(...[head(r, title), h("p", { className: "lead" }, r.intent ? r.intent.purpose : r.idea), deepened, exportLink, r.status === "stopped" && stopBox(r), body, deepenBox(r), intentBox(r),
    h("section", { className: "panel stack" }, h("h2", {}, "이번 조사에 쓴 양"), usageText(r), h("h3", {}, "단계별 사용량"), stageTable(r), h("details", {}, h("summary", {}, "진행 기록"), logList(r)))].flat(Infinity).filter(Boolean));
}

async function past() {
  const list = await api("/researches");
  const current = location.hash.split("/")[2];
  document.getElementById("past").replaceChildren(...(list.length ? list.map((r) => h("a", { href: "#/r/" + r.id, "aria-current": r.id === current ? "page" : null }, h("span", {}, r.idea), h("small", {}, `${MODES[r.mode]}${levelText(r)} · ${STATUS[r.status]}`))) : [h("p", {}, "아직 없습니다.")]));
}

async function open() {
  clearTimeout(timer);
  const hash = location.hash, id = hash.startsWith("#/r/") ? hash.slice(4) : "";
  try {
    const r = id && await api("/researches/" + encodeURIComponent(id));
    if (location.hash !== hash) return;
    const key = id ? `${id}:${r.status}` : "new";
    if (!id) showNew();
    else if (r.status === "intent_ready") showIntent(r);
    else if (r.status === "understanding" || r.status === "running") {
      if (key !== shown || drawn !== r.updated) { // 바뀐 것이 있을 때만 다시 그려 누르던 버튼이 사라지지 않게 한다
        const pressed = document.activeElement?.textContent === "멈추기";
        showRunning(r);
        drawn = r.updated;
        if (pressed) main.querySelector("button").focus();
      }
      timer = setTimeout(open, 1500);
    }
    else showResult(r);
    if (key !== shown) { hideToast(); shown = key; window.scrollTo(0, 0); main.focus({ preventScroll: true }); past().catch(() => {}); }
  } catch (error) {
    if (location.hash !== hash) return;
    if (id && shown.startsWith(id)) { toast(error.message); timer = setTimeout(open, 4000); }
    else main.replaceChildren(h("h1", {}, "열 수 없습니다"), h("p", {}, error.message));
  }
}

addEventListener("hashchange", () => { hideToast(); open(); });
api("/config").then((c) => { config = c; }).catch(() => {}).finally(open);
