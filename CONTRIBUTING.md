# 贡献指南

先说三件最容易被拒的事：

1. **别提交真实密钥、日志、截图里的私人信息。** 提交前跑：
   `.venv\Scripts\python.exe -X utf8 tools\secret_scan.py --all`
2. **别加"绕过验证码/自动登录别人账号"一类剧本。** 这类 PR 直接关。
3. **别用坐标解决本可以用语义解决的问题。** 能用 UIA 就别算像素；确有需要，请在 PR 里写清为什么语义路径走不通。

## 代码风格

- Python 3.12，`from __future__ import annotations`，不引入重量级依赖（新增依赖请在 PR 里说明体积与必要性）。
- 每个对外子命令返回值必须是 `util.envelope()` 的统一信封，失败也要带 `code` 与 `data`。
- 新能力必须同时带一个**离线自测**（`selftest_*.py`，不联网、不依赖真机窗口），并在 `docs/01-功能概述.md` 里登记状态与"怎么验"。

## 提交

```
<type>(<scope>): <summary>
```
type：`feat / fix / docs / selftest / perf / refactor`。
行为变化请在正文写：改了什么、怎么验、失败时怎么报。

## 报告问题

请附三样：命令、返回的 JSON（去掉私人信息）、`logs/` 里对应那几行。没有回执的 bug 报告很难复现。
