# Mindreach Core

**Where thought becomes touch.** Mindreach gives an agent a pair of hands and eyes — a local-first Windows automation core: read the screen semantically, act through UI Automation and keyboard, and leave an auditable trail for every step.

This repository is the **open core** of [巧手 / Mindreach](https://mindreach.app) — the execution layer that lets a person say one sentence and have the computer do the work itself. The commercial app (voice layer, unattended daemon, store package) is not in this repo; everything needed to *understand, audit, or build on* the core is.

> Status: early but working. Windows 10 2004+ / Python 3.12 / 64-bit.

> **Spend tokens on thinking, not on screenshots and clicks.**
> A cloud Computer Use loop ships a screenshot back to the model on every click; a routine with thirty clicks is thirty multimodal round-trips. Mindreach Core finishes with local rules and visual localization whatever it can, and asks a model only when a judgement is actually needed.

## Why I built this

It started from one specific problem. A family member lives with the after-effects of a stroke: the left side has almost no control, the right hand works normally. He can hold the mouse and click, but he cannot press Ctrl+C, Ctrl+V, Alt+Tab or Ctrl+S, because his left hand cannot lift. The hard part is not the pointer — it is the two-handed chord: one hand holds the modifier, the other presses the letter.

Two technical decisions came out of that:

- **It has to run locally.** The screen may hold a password box; frames and keystrokes should not leave the machine. Works offline, no cloud account.
- **It has to press the chord for him.** The MCP face exposes exactly six tools, and `press_key` is the one tool among them that cannot be dropped.

I am an individual developer without a computer-science degree or a software-company background, building this with AI-assisted learning.

## Why another automation tool

Most Windows automation grabs a screenshot and asks a model to guess pixel coordinates. That fails on DPI changes, theme changes, and any app that moves a button by two pixels — and it can never tell you *why* it clicked there.

Mindreach Core does the opposite:

| Principle | What it means in code |
|---|---|
| **Semantics before pixels** | UI Automation tree first (`dp/a11y*.py`), five fallback levels (automation id → exact name → substring → type path → anchor). Coordinates are the last resort, not the first. |
| **Read back after every action** | Each action (`invoke/toggle/set/range/scroll`) re-reads state; if nothing changed it reports `PATTERN_NO_EFFECT` and degrades to keyboard instead of clicking blindly. |
| **Cheap perception** | 96×60 grayscale + 12×8 color blocks + thumbnail, ~74–116 ms per frame, no giant screenshots leaving the machine. |
| **Everything is replayable** | Every step writes a JSONL record; routines write per-step evidence with the control that matched, the strategy used, and the outcome. |
| **Stop instead of guessing** | Unrecognized dialogs, permission prompts, account switches → halt and leave evidence. Never click into an unknown box. |
| **Yields to the human** | Before every step it checks keyboard/mouse idle; if you are using the machine it waits and returns `USER_BUSY` without sending a single event. |

## What you can use it for

The official Codex Computer Use page lists seven good fits; this core covers each of them: testing a desktop app, tasks that need a real browser, reproducing GUI-only bugs, changing settings that only exist behind a UI, data sources a plugin cannot reach, workflows spanning several apps, and turning a worked-through sequence into a reusable skill (Mindreach does not record-and-replay; the step list is a text routine you can diff and review).

It also leans into jobs a cloud agent handles awkwardly:

1. **Unattended runs** — Task Scheduler starts the routine on time, checkpoint resume after a failure, watchdog heartbeat records where it stopped.
2. **Remote dispatch** — one line in WeChat and the home PC does the work (local channel and local bridge self-tested; real-device end-to-end still being verified).
3. **Elevated actions** — desktop work that needs admin runs through a LocalSystem service; installing the service takes admin once, after that no UAC click each time.
4. **Legacy systems** — old OA / ERP / government / finance software with a GUI and no API: type rows of Excel data in, export reports out.
5. **Batch work** — dozens of files opened and archived one by one; dozens of accounts switched one by one.
6. **Single-hand accessibility** — press the chord the other hand cannot reach: Ctrl+C, Ctrl+V, Alt+Tab, Ctrl+S.

Difference from a cloud Computer Use loop:

| Dimension | Mindreach (local) | Cloud Computer Use |
|---|---|---|
| Runs on | your Windows machine | a cloud VM |
| Billing | zero token cost for execution | billed per token |
| Screenshots | never leave the machine | sent to the cloud |
| Unattended | scheduled start, resume after failure | needs an active desktop session |
| Remote dispatch | one WeChat line (end-to-end in verification) | cloud task from a phone app |
| Elevation | service runs it | a human clicks UAC |

Two boundaries, stated up front. With the screen locked or the session inactive, desktop UI automation cannot run — for either side. "Unattended" here means it starts on schedule with nobody watching, resumes after failure, and can run elevated actions; it does not mean driving the desktop while locked. And Mindreach is hands and eyes, the execution layer: the brain is attached from outside (Claude Code, Codex CLI, 任何支持 MCP 的客户端, local Ollama), and the core ships no business logic. The legacy and batch entries are scenarios, not customer cases.

## What's inside

```
dp/                  execution core (capture, UIA bridge, act, wait, routine, recorder, safety)
rules/l0/            deterministic rule library — zero model calls, zero network
rules/l1/            single-model multi-step scripts
templates/           UI templates for visual fallback
selftest_*.py        offline self-tests (no network, no real machine state)
docs/                architecture, boundaries, accessibility matrix
examples/routines/   sample routine JSON
tools/secret_scan.py pre-commit credential scanner
```

### Core capabilities

- **Perception** — grayscale stream, color blocks, thumbnails, change detection with heartbeat fallback
- **Injection** — `SendInput` keyboard/mouse, Unicode text (verified by clipboard read-back)
- **UI Automation** — resolve, act, wait, matrix self-check (10 action classes; 9 covered without coordinates)
- **Routines** — JSON verbs (`click / click_until / wait_elem / expect / key / window / shot / sleep`), state machine with post-step read-back, checkpoint resume, per-step evidence, watchdog heartbeat
- **Safety** — four modes (`dry-run / guide / background / drive`), second confirmation for destructive/payment/password/send actions, double-Esc emergency stop
- **Knowledge base** — local SQLite memory; sensitive keys and values refused at write time (`REFUSED_SENSITIVE`)

## Quick start

```powershell
git clone https://github.com/<you>/mindreach-core
cd mindreach-core
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -X utf8 dp\cli.py --text doctor   # environment check
.venv\Scripts\python.exe -X utf8 dp\cli.py --text peek     # look at the screen as blocks
.venv\Scripts\python.exe -X utf8 selftest_l0.py            # offline self-test
```

Every command returns one line of JSON (`{"ok":true,"cmd":"...","data":{...}}`); add `--text` for humans.

## Safety model

This tool operates *your* computer. It is built to be boring about that:

- destructive / payment / credential / send actions always ask twice, in every mode;
- unrecognized windows are never touched;
- an audit trail (JSONL) is written for every step, including the matched control and strategy;
- emergency stop: double `Esc` within 200 ms.

Do not use it to bypass authentication, CAPTCHAs, or another person's accounts. See `SECURITY.md`.

## MCP: six tools, one CLI underneath

The MCP face exposes exactly six tools: `peek` (look), `shot` (screenshot), `click`, `type`, `press_key` (keyboard chords), `scroll` — local stdio, every action through the same safety gate. The full capability still lives in one CLI: MCP is a thin shell, it opens no extra permission and exposes no extra power.

`press_key` is the one that cannot be dropped: it is how a hand that cannot hold Ctrl still gets Ctrl+C.

```json
{
  "mcpServers": {
    "mindreach": { "command": "C:\\path\\to\\mindreach-core\\mcp.cmd" }
  }
}
```

Tool table, environment variables and acceptance commands: `docs/MCP-接入说明.md`.

## Accessibility

The commercial app targets people who cannot use a keyboard and mouse together — stroke survivors, people with one-sided motor loss. Typically they keep one working hand: they can hold the mouse and click, but cannot press a chord that needs both hands. The core is where that promise is kept or broken: no coordinate guessing, no surprises, always stoppable — and a `press_key` layer that performs "left hand holds Ctrl, right hand presses C" on their behalf. `docs/无障碍能力矩阵.md` lists exactly which control classes are covered and which are honestly not (owner-drawn controls, pure Canvas UI).

## License & brand

Code: **Apache-2.0** (see `LICENSE`, `NOTICE`). The names 巧手 / Mindreach, icons, and store listing assets are **not** licensed — see `TRADEMARK.md`.

Contributions welcome: `CONTRIBUTING.md`.

## Ecosystem

Mindreach stores **no credentials**. Paired with **PwmVault** — a single-file, locally encrypted (Argon2id + AES-256-GCM) password book with no cloud and no account — it can fetch a secret once, type it, and forget it. Both projects share one rule: nothing leaves your machine.

---

## 生态

巧手**不保存任何密码**。配套的**密码保险柜 PwmVault** 是一个单文件网页密码保险柜：本机加密（Argon2id + AES-256-GCM）、无云端无账号、导出仍是密文。需要填密码时，巧手从密码保险柜取一次、用完即弃。两个项目同一条底线：什么都不离开你的电脑。
## 给 Agent 用（MCP / CLI / Skill）

这个仓库就是一个可以直接插给模型当「手和眼」的执行层：

- **MCP**：`python -m dp.mcp_server`，公布 `peek / shot / click / type / press_key / scroll` 六个工具，动作类默认 `dry-run` 闸门挡住；
- **CLI**：`qiaoshou.cmd` 全部子命令，统一 JSON 信封，先 `--dry-run` 再看真跑；
- **Skill**：仓库根 `SKILL.md` 是给 Claude Code / Codex / 任何支持 Skill 或 MCP 的客户端看的操作契约（能力边界、安全模式、常见错误码）。

接入配置示例、错误码、边界都在 `SKILL.md` 与 `docs/MCP-接入说明.md` 里。
