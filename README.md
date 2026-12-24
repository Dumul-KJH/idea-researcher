# Idea Researcher

A local tool that checks what already exists before you build something. It drives the official coding-agent CLI you already subscribe to (Claude Code, Codex, or Antigravity) — no API key.

- **Shallow (open-source discovery):** finds open-source projects that could replace a feature, checks their licence text, and recommends *use as is*, *use partly*, or *build*, with rough token estimates.
- **Deep (levels 1–5):** a first-pass research report on a business idea, with quoted sources.

> [!IMPORTANT]
> - **The interface, CLI messages and reports are Korean only.** Prompts ask the model to write Korean, even if you type your idea in English. Quotes stay in their original language.
> - **Check your provider's terms before using it.** Whether a third-party tool may drive a subscription CLI is not clearly settled for every provider. See [Provider terms](#provider-terms).
> - **The billing guard and quote check have limits.** See [Limits](#limits-you-should-know).

한국어 안내서: [README.ko.md](README.ko.md)

## Requirements

- Linux, or Windows with WSL. Developed and tested on WSL2 with Python 3.12. The code targets Python 3.10+, but older versions were not tested. macOS and native Windows are not supported.
- No Python packages. Standard library only.
- One of these CLIs, installed from its vendor and logged in with your own account (one is enough):

| Provider | Accepted accounts | Log in | Version on the development machine |
| --- | --- | --- | --- |
| Claude Code | Pro, Max | `claude auth login` | 2.1.358 |
| Codex | ChatGPT Plus, Pro, Go, Pro Lite | `codex login` (choose the ChatGPT account) | 0.177.4 |
| Antigravity | An account with Antigravity access (the plan is not checked) | `agy --settings '{"useG1Credits": false}' login` | 1.6.3 |

- Optional: `pdftotext` (Poppler) to read PDF sources.

The tool depends on the output formats of these CLIs. A CLI update can break it.

## Install and run

```bash
git clone https://github.com/Dumul-KJH/idea-researcher.git
cd idea-researcher
python3 -m idea_researcher            # web UI at http://127.0.0.1:8765
```

Options: `--port 8766`, `--no-browser`.

In the UI: enter an idea, pick **shallow** or **deep**, press **의도 파악하기** (understand intent), correct the purpose / find / exclude fields, then start. **지난 조사** lists past runs, and **Markdown 내보내기** downloads a report.

## Command line

```bash
# Run to completion without the UI (spends your subscription allowance)
python3 -m idea_researcher run --mode shallow --idea "Alert me when my website goes down" --out shallow.json
python3 -m idea_researcher run --mode deep --level 1 --provider codex --idea-file idea.txt --out deep.json

# Continue a stopped run
python3 -m idea_researcher run --resume <id>

# Convert a saved run to Markdown (no AI call, no login, no network)
python3 -m idea_researcher export <id> --out report.md
python3 -m idea_researcher export deep.json
```

| `run` option | Meaning |
| --- | --- |
| `--idea` / `--idea-file` | The idea (file must be UTF-8) |
| `--mode shallow\|deep` | Research type |
| `--level 1-5` | Deep level (default 3) |
| `--provider claude\|codex\|antigravity` | Default `claude` |
| `--model`, `--effort` | Default `auto` picks a lighter or stronger model per step |
| `--intent` | Skip the intent step: `{"purpose": "...", "find": [...], "exclude": [...]}` or a path to that JSON |
| `--budget` | Token ceiling for deep runs |
| `--resume ID`, `--out` | Continue a run; result file path |

`run` prints one JSON line (`id`, `status`, `reason`, `out`, `tokens`) and exits with:

| Exit code | Meaning |
| --- | --- |
| 0 | Done |
| 1 | Other error |
| 2 | Blocked before any research request (login, billing check, limit already reached, bad input) |
| 3 | Subscription limit reached during the run |
| 4 | Token ceiling reached |
| 5 | Interrupted |

The result file uses `"format": "idea-researcher-result/1"`. `export` exits 0 on success and 2 if the input cannot be read.

### Deep levels

| Level | Directions | Max rounds | Estimated tokens (Claude Code) | Default ceiling |
| --- | --- | --- | --- | --- |
| 1 | ~3 | 1 | 300k–900k | 1.5M |
| 2 | ~5 | 2 | 600k–1.8M | 3M |
| 3 | ~7 | 3 | 1M–3M | 4.5M |
| 4 | ~10 | 4 | 1.8M–4.5M | 6.5M |
| 5 | 6–12 | 5 | 3M–6.5M | 8M |

These are estimates, not guarantees. Codex and Antigravity count all cache reads, so their numbers can be higher.

## Example output

[docs/example-export.md](docs/example-export.md) is a shallow report exported by the real code path from **entirely synthetic data**: the products, pages, quotes and token counts are invented and no model was called.

| Heading in the file | Meaning |
| --- | --- |
| 조사 목적 | Original idea, purpose, what to find and exclude |
| 조사 상태 | Done or stopped, and how complete |
| 핵심 발견 | Recommendation, candidates, token estimates |
| 불확실성과 한계 | Count of facts / guesses / unverified, and what was not covered |
| 근거와 출처 | Sources (`S1`) and quotes (`S1.1`) referenced by the text |
| 자원 사용량 | Provider, models, tokens, calls |

Claims marked `(추측)` are guesses, `(확인 못 함)` unverified, `(할 일)` suggested actions.

## Limits you should know

### Billing guard

Before every AI call the tool asks the CLI for the account state and refuses to continue unless it passes:

- **Claude Code:** personal Pro/Max login, extra usage explicitly off, no spend limit, auto-reload or promotional credits.
- **Codex:** personal ChatGPT login with credits explicitly absent (not unlimited, balance 0).
- **Antigravity:** always run with `useG1Credits: false`; refused if the CLI reports credits or an API key in use.

API keys and endpoint overrides are not passed to the CLI process.

This is a client-side check, **not a billing guarantee**:

- It relies on what each CLI reports, in formats that are not a documented contract. It cannot see server-side billing.
- The Antigravity check only rejects credits the CLI reports. A missing field passes.
- Settings can change between the check and the call. Overage during a call is detected for Claude Code only (the call is then stopped, but usage up to that point may already count). Codex gives no in-call signal.
- The token ceiling for deep runs is based on estimates and reported usage. A long call can exceed it.

Turn off extra usage and paid credits in your provider account. That is the control that actually protects you.

### Quote verification

A claim is shown as a fact only if its quoted string is found in the text of a page the tool opened itself. That proves less than it sounds:

- The quote must appear as one unbroken passage; quotes shortened with `...` are rejected. Case, spacing and most punctuation are ignored, and four letters or digits are enough.
- Decimal points, minus signs, ranges, `%` and currency symbols are compared, and a quote cannot take only part of a number ("15" does not match "1.5" or "150").
- **A quote can still be cut so that it loses meaning**: leaving out a preceding "not", or a following unit or magnitude ("15" from "15 million"), is not detected.
- **A matching quote does not mean it supports the sentence.** Shallow runs never check that. Deep runs ask a model to re-read the text around up to three quotes per claim, only for the core list and report sections; the model can be wrong, its rewritten sentences are not re-checked, and a stopped run may skip this step.
- The headline, verdict, recommendations, target descriptions and token estimates are not quote-checked.
- The page itself may be wrong, outdated or marketing copy. Bot-protection pages have been captured as quoted text.
- Licence detection is not legal review. Read the licence yourself before using a project.

Verify anything you act on against the linked source.

## Privacy and security

- Your idea, the confirmed intent and excerpts of fetched pages are sent to the provider you choose, under that provider's data policy. Its search tool runs the queries.
- Pages are fetched from your machine, so sites see your IP address. GitHub repositories are read through the public API. **robots.txt is not consulted.**
- Runs and the full text of opened pages are stored unencrypted in `data/` (change with `IDEA_RESEARCHER_DATA`). Nothing is uploaded by the tool itself.
- The web server listens on `127.0.0.1` only and checks the `Host` and `Origin` headers. **It has no authentication**: any local user or process can use it. `IDEA_RESEARCHER_ALLOWED_HOST` allows one extra host name for a reverse proxy; anyone who can reach that proxy can use the tool and read your research. Do not expose it publicly.
- Outbound page requests are limited to public IP addresses, and the connection is made to the address that was checked, which blocks DNS rebinding. **With `http_proxy`/`https_proxy` set, the proxy resolves names and this protection does not apply.**
- Web pages are untrusted input to the model (prompt injection). Claude Code runs with no tools except web search. Codex runs in its read-only sandbox, which can still read local files. Antigravity tool use is limited by the prompt and its `--sandbox` flag, not by an allow-list.

## Provider terms

Checked on 2026-12-24. This is a summary, not legal advice. Terms change; read the current text. You are responsible for your account.

| Provider | What the official text says | Status |
| --- | --- | --- |
| Anthropic | The [Claude Code legal page](https://code.claude.com/docs/en/legal-and-compliance) allows an end user to sign in to the unmodified Claude Code binary with their own subscription. It also says developers of products or services should use API keys, and that third parties may not route requests through subscription credentials on behalf of users. The [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) restrict automated access unless explicitly permitted. | **Unclear** |
| OpenAI | The [Terms of Use](https://openai.com/policies/terms-of-use/) prohibit automatically or programmatically extracting output, with no stated exception. Codex [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) is documented, but API keys are the recommended default for automation. | **Unclear** |
| Google | The [Antigravity Additional Terms](https://antigravity.google/terms) expressly permit running the unmodified CLI in headless mode from other tools, and forbid extracting its credentials or using it as a raw model proxy. | **Permitted** for this usage |

This tool never reads, stores or forwards login tokens; it starts the CLI you installed and reads its output. It is not affiliated with or endorsed by Anthropic, OpenAI or Google. Product names belong to their owners.

## Development

```bash
python3 -m unittest discover -s tests     # offline, uses stand-in CLIs, no login
```

AI calls are made only in `idea_researcher/ai.py`; page fetching in `web.py`; the research steps in `pipeline.py`; Markdown export in `export.py`. Test hooks `IDEA_RESEARCHER_CLAUDE`, `IDEA_RESEARCHER_CODEX`, `IDEA_RESEARCHER_ANTIGRAVITY` and `IDEA_RESEARCHER_WEB` replace the CLI or the web, so do not set them in normal use.

There are no vendored third-party libraries or Python dependencies. The provider CLIs and `pdftotext` are not distributed with this project. Much of the code was written by AI coding agents under human direction.

## License

[MIT](LICENSE). Copyright (c) 2026 Dumul-KJH. It covers both Shallow and Deep research and everything else in this repository.

The license covers this project only. It grants no rights to any provider's CLI, service or models: your use of them is governed by that provider's terms, including the points under [Provider terms](#provider-terms) that are not settled. Third-party web content quoted in your reports remains its owners'. The software comes with no warranty, and the [limits above](#limits-you-should-know) apply.
