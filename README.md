# Mindreach Core · 巧手（开源内核）

<img src="assets/icon_256.png" width="96" align="left" alt="Mindreach" />

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Platform: Windows 10+](https://img.shields.io/badge/platform-Windows%2010%2B-0078D6)](#)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB)](#)
[![MCP: 6 tools](https://img.shields.io/badge/MCP-6%20tools-8A2BE2)](docs/MCP-接入说明.md)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

**中文** | [English](#mindreach-core-at-a-glance)

> **给 Agent 装一双巧手，也给按不了 Ctrl+C 的人把电脑还回去。**
> 巧手在本机读懂屏幕、按语义点控件、打字按键、滚动、截图取证；每一步都能回放、能撤销，截图不回传云端。它把 token 花在思考上，不花在"看截图猜坐标"上。

> **状态：能用，但还在早期。** Windows 10 2004+ / Python 3.12 / 64 位。能力矩阵见 `docs/无障碍能力矩阵.md`，路线见 `ROADMAP.md`。

这个仓库是 [巧手 / Mindreach](https://allen202611.github.io/mindreach/) 的**开源内核**：把人说的一句话落到电脑上真正执行的那一层。商业版里的语音层、无人值守常驻、商店安装包不在这个仓库；用来理解它、审计它、在它上面做二次开发的东西，都在。

<p align="center"><img src="assets/demo.gif" width="460" alt="巧手实跑：dry-run 只报矩形，act 才真动手，每步一条 JSONL" /></p>

<p align="center"><sub>竖屏上的一次实跑，没有剪辑：dry-run 只算出「除以」的矩形，act 才真点下去，每一步都落一条 JSONL。</sub></p>

14 秒实跑，没剪掉任何一步：`control click --name 除以 --dry-run` 只算出「除以」这个按钮的矩形，一个字都不点；换成 `control act --ref` 才真动手，回执里带 `changed: true` 和新旧界面指纹；每一步都写进 `logs/trace-YYYYMMDD.jsonl`，`replay --summary` 能把这串事件重走一遍。认的是控件名和控件树，不是像素坐标——换 DPI、换主题、按钮挪位置都还认得出来。

## 这个仓库给谁用

| 你是谁 | 你能拿走什么 |
|---|---|
| **用手不方便的人，和他们的家人** | 一个能替另一只手按 `Ctrl+C / Ctrl+V / Alt+Tab / Ctrl+S` 的执行层——不是录屏回放，是按语义点控件，不认识就停手 |
| **Agent / MCP 开发者** | 一个现成的 Windows「手和眼」：六个 MCP 工具 + 一套 CLI + 一份 `SKILL.md` 契约，接 Claude Code、Codex CLI、本地 Ollama 或任何支持 MCP 的客户端 |
| **要对付老系统的人** | 只有图形界面、没有 API 的老 OA / ERP / 政务 / 财务客户端：把 Excel 一行行录进去，把报表导出来 |
| **想审计自动化行为的人** | 每步一条 JSONL，命中控件、用的策略、成败都落盘；`replay` 可回放，脚本可 diff |

**不是给谁用的**：不做画面串流、不做键鼠远控、不绕验证码、不驱动锁屏或非活动会话、不做云端多机并发。宁可失败，也不假装成功。

## 为什么不直接「截屏 + 让模型猜坐标」

多数 Windows 自动化是「截屏 → 模型猜像素坐标 → 点」。换 DPI 会错位、换主题会错位、按钮挪两个像素就点空，而且事后没人能说清它当时为什么点那里。云端 Computer Use 还有第二笔账：每点一次都要把截图送回模型，一个三十步的流程就是三十次多模态往返。

| 维度 | 巧手（本机执行层） | 截屏猜坐标的 Cloud CU |
|---|---|---|
| 定位方式 | UI Automation 控件树优先，五档回退（自动化 ID → 精确名 → 包含名 → 类型路径 → 锚点），坐标是兜底 | 视觉坐标 |
| 一次动作的 token 成本 | 执行零 token；只在真需要判断时才调模型 | 每次点击一次多模态往返 |
| 截图去向 | 不出本机 | 送云端 |
| 事后能不能解释 | 每步落盘：命中哪个控件、用哪档策略、成没成 | 只能看到一张图 |
| UI 变了怎么办 | 回读状态 → `PATTERN_NO_EFFECT` → 降级键盘路径 | 点空，然后重试 |
| 人在用电脑时 | 查键鼠空闲，让路并返回 `USER_BUSY`，一个事件都不发 | 继续抢 |
| 无人值守 | 计划任务到点起、断点续跑、看门狗记心跳（锁屏时两边都跑不了） | 需要活动会话 |

代价也说清楚：语义路径依赖目标程序「讲规矩」——自绘界面、纯 Canvas、老国产软件覆盖不到，这些在 `docs/无障碍能力矩阵.md` 里一条条列着，不美化。

## 五分钟跑起来

**A. 先装成品试手感**（含语音层与常驻服务；个人与非商业永久免费）

到 [Releases](https://github.com/allen202611/mindreach/releases/latest) 下载 `Mindreach-Qiaoshou-Setup-*.exe`，旁边有 `.sha256`，装之前先核一遍。

**B. 只用开源内核**（从源码）

```powershell
git clone https://github.com/allen202611/mindreach-core
cd mindreach-core
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -X utf8 dp\cli.py --text doctor   # 环境体检
.venv\Scripts\python.exe -X utf8 dp\cli.py --text peek      # 把屏幕当作文本看
.venv\Scripts\python.exe -X utf8 selftest_all.py            # 全部离线自测，一条命令
```

`selftest_all.py` 会一次跑完所有 `selftest_*.py` 并汇总成一张表；`--list` 看每项状态，`-k` 只跑含关键词的，`--json` 出机读结果。默认只跑在开源核心里能自洽的那一层，其余会明确标出原因（见 [docs/selftest-清点.md](docs/selftest-清点.md)）。

出包之前再跑一次资源断言——缺语言包、规则库不够数这类问题 `compileall` 是看不见的：

```powershell
.venv\Scripts\python.exe -X utf8 tools\pack_check.py --text
```

**机构自检不在公开包内**：有 6 个用例依赖机构版模块（元素树、自我保护、即时通讯、语音层），默认跳过、公开包和公开 CI 都不跑它们；在开发仓库里要回归就显式加 `--include-commercial`。

每条命令返回一行 JSON（`{"ok":true,"cmd":"...","data":{...}}`），加 `--text` 给人看。示例（真实返回形状）：

```json
{"ok":true,"cmd":"peek","data":{"window":"...","blocks":[...],"ms":96}}
```

**C. 接给 Agent**：把 `mcp.cmd` 指给你的客户端即可。

```json
{
  "mcpServers": {
    "mindreach": { "command": "C:\\path\\to\\mindreach-core\\mcp.cmd" }
  }
}
```

## 里面有什么

```
dp/                 执行内核（感知、UIA 桥、动作、等待、剧本、录制、安全）
rules/l0/           确定性规则库 —— 零模型、零出网（13 个规则表 + INDEX）
rules/l1/           单模型多步剧本
templates/          视觉兜底用的界面模板
selftest_*.py       离线自测（不联网、不依赖真机窗口）
selftest_all.py     全部自测的统一入口（分层、汇总、机读结果）
docs/               架构、边界、无障碍能力矩阵、MCP 接入
examples/routines/  示例剧本 JSON
tools/secret_scan.py 提交前密钥扫描
tools/pack_check.py  出包前资源断言（缺语言包/规则库就失败）
SKILL.md            给 Agent 看的操作契约
```

**核心能力**

- **感知**：96×60 灰度 + 12×8 色块 + 缩略图，一帧 74–116 ms；变化检测带心跳兜底
- **注入**：`SendInput` 键鼠、Unicode 文本（用剪贴板回读校验）
- **UI Automation**：解析、动作、等待、矩阵自检（10 类动作，9 类不靠坐标）
- **剧本**：JSON 动词（`click / click_until / wait_elem / expect / key / window / shot / sleep`），状态机 + 步后回读 + 断点续跑 + 每步证据 + 看门狗心跳
- **安全**：四档模式（`dry-run / guide / background / drive`），删除/付款/密码/发送类动作任何档位都要二次确认，200 ms 内连按两次 `Esc` 急停
- **记忆**：本地 SQLite，敏感键值写入即拒（`REFUSED_SENSITIVE`）

## 安全模型

这东西操作的是**你自己的**电脑，所以在设计上尽量无趣：

- 删除 / 付款 / 密码 / 发送类动作，任何档位都要二次确认；
- 不认识的窗口一律不碰；
- 每步写审计（含命中控件与策略），可回放；
- 急停：200 ms 内连按两次 `Esc`。

**不要**用它绕过登录、验证码或别人的账号。细则见 `SECURITY.md`，漏洞请走私密 Security Advisory。

## MCP：六个工具，能力全走 CLI

`peek`（看屏幕结构）、`shot`（截图）、`click`（按名字/坐标点）、`type`（打字）、`press_key`（按组合键）、`scroll`（滚动），本地 stdio，每个动作都过同一道安全门。MCP 是薄壳：不另开权限、不另放能力，完整能力只有一套 CLI。

`press_key` 是六个里不能省的一个——它对应的正是「左手抬不起来、按不住修饰键」这件事。

工具表、环境变量、验收命令见 `docs/MCP-接入说明.md`；给模型看的操作契约见 `SKILL.md`。

## 无障碍

商业版面向用手不方便的人——脑梗后遗症、单侧肢体失能、手部损伤。他们往往只剩一只手：能握鼠标、能单击，却按不了需要两手配合的组合键。内核决定这份承诺能不能兑现：不猜坐标、不出意外、随时能停，并且有一层 `press_key` 能把「左手按住 Ctrl、右手按 C」整件事替他做完。

哪些控件覆盖、哪些老实说覆盖不了（自绘控件、纯 Canvas 界面），见 `docs/无障碍能力矩阵.md`。

## 参与进来

这个项目一个人做不完，也不需要你是科班出身：

- **报问题**：用 [Bug 模板](.github/ISSUE_TEMPLATE/bug_report.yml) 开 issue，写清用的读屏软件、哪个程序、期望与实际；
- **用真手试**：单手持机、手抖、放大镜、NVDA / 讲述人各试一遍，把真话写回来；
- **翻译**：界面文案、文档、商店描述，每多一种语言就少一道墙；
- **写文档和演示剧本**：很多人是看别人跑通了才敢装；
- **提 PR**：planner、UIA 动词映射、OCR 兜底、安全护栏，小而可读的 PR 最受欢迎。

不会写代码也能帮上忙。看 `good first issue` 与 `help wanted` 标签，或者直接开 Discussion 打个招呼。规则先读 `CONTRIBUTING.md`。

## 生态

巧手**不保存任何密码**。配套的 [PwmVault](https://allen202611.github.io/pwmvault/)（[源码](https://github.com/allen202611/pwmvault)）是一个单文件本地加密密码保险柜（Argon2id + AES-256-GCM，无云端无账号，导出仍是密文）。需要填密码时，巧手拿到的是**一次性票据**——哪个身份、填到哪个窗口、60 秒内、只能用一次，票据里没有一个字符的密码。两个项目同一条底线：什么都不离开你的电脑。

## 许可与品牌

代码 **Apache-2.0**（见 `LICENSE`、`NOTICE`）。「巧手 / Mindreach」名称、图标、商店素材**不随代码授权**，见 `TRADEMARK.md`。

个人与非商业用途永久免费。

---

# Mindreach Core at a glance

**Mindreach gives an agent a pair of hands — and gives the computer back to people who can no longer use theirs.**
It reads the screen locally, clicks controls by meaning, types, scrolls and captures evidence. Every step is replayable and reversible; screenshots never leave the machine. Spend tokens on thinking, not on screenshot round-trips.

This repository is the **open core** of [巧手 / Mindreach](https://allen202611.github.io/mindreach/): the execution layer that turns one sentence into work actually done on a Windows desktop. The commercial app (voice layer, unattended daemon, store package) is not in this repo; everything needed to *understand, audit, or build on* the core is.

> Status: early but working. Windows 10 2004+ / Python 3.12 / 64-bit.

## Why I built this

It started from one specific problem. A family member lives with the after-effects of a stroke: the left side has almost no control, the right hand works normally. He can hold the mouse and click, but he cannot press Ctrl+C, Ctrl+V, Alt+Tab or Ctrl+S, because his left hand cannot lift. The hard part is not the pointer — it is the two-handed chord: one hand holds the modifier, the other presses the letter.

Two technical decisions came out of that:

- **It has to run locally.** The screen may hold a password box; frames and keystrokes should not leave the machine. Works offline, no cloud account.
- **It has to press the chord for him.** The MCP face exposes exactly six tools, and `press_key` is the one among them that cannot be dropped.

I am an individual developer without a computer-science degree or a software-company background, building this with AI-assisted learning.

## Semantics before pixels

| Principle | What it means in code |
|---|---|
| **Semantics before pixels** | UI Automation tree first (`dp/a11y*.py`), five fallback levels (automation id → exact name → substring → type path → anchor). Coordinates are the last resort. |
| **Read back after every action** | Each action (`invoke/toggle/set/range/scroll`) re-reads state; if nothing changed it reports `PATTERN_NO_EFFECT` and degrades to keyboard instead of clicking blindly. |
| **Cheap perception** | 96×60 grayscale + 12×8 color blocks + thumbnail, ~74–116 ms per frame, no giant screenshots leaving the machine. |
| **Everything is replayable** | Every step writes a JSONL record; routines write per-step evidence with the control that matched, the strategy used, and the outcome. |
| **Stop instead of guessing** | Unrecognized dialogs, permission prompts, account switches → halt and leave evidence. Never click into an unknown box. |
| **Yields to the human** | Before every step it checks keyboard/mouse idle; if you are using the machine it waits and returns `USER_BUSY` without sending a single event. |

<p align="center"><img src="assets/demo.gif" width="460" alt="Real capture: --dry-run reports only the target rectangle, act --ref performs the click, every step lands in a JSONL trail" /></p>

A 14-second capture from a real machine with nothing cut out: `control click --name 除以 --dry-run` only reports the rectangle of that button; `control act --ref` performs the click and verifies the UI actually changed (`changed: true`); every step is appended to `logs/trace-YYYYMMDD.jsonl` and `replay --summary` walks the same event chain again. It finds controls by name and by the UIA tree, not by guessed pixels, so a DPI or theme change does not break it.

## Who it is for

- **People whose hands or eyes stopped cooperating** — one working hand, tremor, low vision: the core is where the promise "Ctrl+C without two hands" is kept or broken.
- **Agent builders** — a ready Windows body for any MCP client (Claude Code, Codex CLI, local Ollama…): six tools, one CLI, one `SKILL.md` contract.
- **Legacy-software work** — OA / ERP / government / finance clients with a GUI and no API: type rows in, export reports out.
- **Anyone who has to audit a robot** — every step is a JSONL record with the matched control and strategy; routines are text you can diff.

**Not for**: screen streaming, remote keyboard/mouse control, CAPTCHA bypass, driving a locked or inactive session, or cloud-scale parallelism.

## Try it in five minutes

**A. The packaged app** (voice layer + daemon; free for personal and non-commercial use) — grab `Mindreach-Qiaoshou-Setup-*.exe` plus its `.sha256` from [Releases](https://github.com/allen202611/mindreach/releases/latest).

**B. The core from source**

```powershell
git clone https://github.com/allen202611/mindreach-core
cd mindreach-core
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -X utf8 dp\cli.py --text doctor
.venv\Scripts\python.exe -X utf8 dp\cli.py --text peek
.venv\Scripts\python.exe -X utf8 selftest_l0.py
```

**C. Wire it to an agent**

```json
{
  "mcpServers": {
    "mindreach": { "command": "C:\\path\\to\\mindreach-core\\mcp.cmd" }
  }
}
```

Six tools: `peek`, `shot`, `click`, `type`, `press_key`, `scroll`. Details in `docs/MCP-接入说明.md`; the agent-facing contract is `SKILL.md`.

## Contribution

Bug reports with a JSON envelope and the matching `logs/` lines are worth more than ten feature requests. Start from `CONTRIBUTING.md`, pick up a `good first issue`, or open a Discussion and say hello — I read everything.

## License & brand

Code: **Apache-2.0** (`LICENSE`, `NOTICE`). The names 巧手 / Mindreach, icons and store assets are **not** licensed — see `TRADEMARK.md`. Free for personal and non-commercial use.

---
