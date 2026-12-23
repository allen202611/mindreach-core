# 贡献指南

先说三件最容易被拒的事：

1. **别提交真实密钥、日志、截图里的私人信息。** 提交前跑：
   `.venv\Scripts\python.exe -X utf8 tools\secret_scan.py --all`
2. **别加"绕过验证码/自动登录别人账号"一类剧本。** 这类 PR 直接关。
3. **别用坐标解决本可以用语义解决的问题。** 能用 UIA 就别算像素；确有需要，请在 PR 里写清为什么语义路径走不通。

## 从哪儿开始

不用先把整个仓库读完。挑一条：

| 你想干的 | 去哪儿 |
|---|---|
| 有个东西在某个软件里做错了 | 用 [Bug 模板](.github/ISSUE_TEMPLATE/bug_report.yml) 开 issue，带 JSON 回执与 `logs/` 片段 |
| 想要某个能力 | 用 [Feature 模板](.github/ISSUE_TEMPLATE/feature_request.yml) 写清场景 |
| 想动手改代码 | 看 `good first issue` 标签；找不到合适的就在这里开 Discussion 说「我会 XX，想做 YY」 |
| 只有一只手 / 用读屏 / 手抖 | 你比任何开发者都更有资格评审这个项目，见下方「真机走查」 |
| 想翻译 | 界面文案、`docs/` 英文版、商店描述都缺人 |

## 真机走查（最有价值的一类贡献）

不看代码，只看它做对了没有：

1. 用单手持机、手抖、放大镜、NVDA / 讲述人各试一遍；
2. 记录：目标程序、动作、期望、实际、当时的档位（`dry-run / guide / background / drive`）；
3. 结果写进 issue 或直接补 `docs/无障碍能力矩阵.md` 的表格。

"它在这里做错了" 比 "它应该更聪明" 值钱得多。

## 代码风格

- Python 3.12，`from __future__ import annotations`，不引入重量级依赖（新增依赖请在 PR 里说明体积与必要性）。
- 每个对外子命令返回值必须是 `util.envelope()` 的统一信封，失败也要带 `code` 与 `data`。
- 新能力必须同时带一个**离线自测**（`selftest_*.py`，不联网、不依赖真机窗口），并在 `docs/01-功能概述.md` 里登记状态与"怎么验"。
- 注释和提交信息中英皆可；对外文档请自带英文摘要。

## 提交

```
<type>(<scope>): <summary>
```
type：`feat / fix / docs / selftest / perf / refactor`。
行为变化请在正文写：改了什么、怎么验、失败时怎么报。

提交前请在自己机器上跑这三样不联网的检查：`python -m compileall -q dp`、规则 JSON 逐个 `json.load`、`python tools/secret_scan.py --all`。Windows 专属的 `selftest_l0.py` 与真机套件跑不了 ubuntu runner，提 PR 前请先跑绿。

## 评审节奏

这是一个人在业余时间维护的项目，所以：不承诺 SLA，但每个 PR 和 issue 都会看。两周没动静可以 ping 一次，别重复刷。

## 报告问题

请附三样：命令、返回的 JSON（去掉私人信息）、`logs/` 里对应那几行。没有回执的 bug 报告很难复现。
