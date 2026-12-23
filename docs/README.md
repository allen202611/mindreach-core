# 文档索引 / Docs index

先读哪几篇：想搞懂「它是什么、不做什么」→ `定位与边界.md`；想知道「代码怎么分层」→ `02-架构与分层.md`；想接给模型 → `MCP-接入说明.md`。

| 文档 | 一句话 | 给谁看 |
|---|---|---|
| [00-产品总览.md](00-产品总览.md) | 产品全貌：定位、能力、形态、和商业版的边界 | 第一次来的人 |
| [01-功能概述.md](01-功能概述.md) | 每一项能力的状态与「怎么验」（新能力要在这里登记） | 贡献者 |
| [02-架构与分层.md](02-架构与分层.md) | `dp/` 各模块职责、调用链、数据流 | 想改代码的人 |
| [定位与边界.md](定位与边界.md) | 「手和眼，不是大脑」；感知 P1–P4 分级与授权口径；红线（英文版 [.en](定位与边界.en.md)） | 想知道边界的人 |
| [无障碍能力矩阵.md](无障碍能力矩阵.md) | 哪些控件类覆盖、哪些老实说覆盖不了（自绘、纯 Canvas） | 单手用户、读屏用户、评审者 |
| [无障碍键盘走查.md](无障碍键盘走查.md) | 纯键盘路径的逐项走查记录 | 无障碍测试者 |
| [MCP-接入说明.md](MCP-接入说明.md) | 六个工具的工具表、环境变量、验收命令 | 接 Agent 的人 |
| [RESOURCE-BUDGET.md](RESOURCE-BUDGET.md) | 时间 / 内存 / token 预算的实测口径 | 关心成本的人 |
| [DECISIONS.md](DECISIONS.md) | 关键技术决策与当时的取舍理由 | 事后想复盘的人 |
| [selftest-清点.md](selftest-清点.md) | 30 个自测用例的现状、跳过项的原因、统一入口怎么用 | 想跑测试的人 |

## 约定

- 文档正文以中文为主；新写的对外文档请自带一段英文摘要，方便外部贡献者。
- 任何新增能力都要在 `01-功能概述.md` 里写上「怎么验」，并且配一个 `selftest_*.py`（不联网、不依赖真机窗口）。
- 能力边界有变化时，`无障碍能力矩阵.md` 与 `README.md` 的表述要同步改 —— 宁可不写，不写做不到的事。

## Docs in English

The core is documented in Chinese first. English entry points that exist today: [`README.md`](../README.md) (English section), [`SKILL.md`](../SKILL.md) (the agent-facing contract), [`docs/MCP-接入说明.md`](MCP-接入说明.md) (tool table, bilingual), and [`docs/定位与边界.en.md`](定位与边界.en.md) (Positioning and Boundaries, full translation). Translating `无障碍能力矩阵.md` is an open `good first issue` — a native-sounding English pass is worth more than a machine-translated one.
