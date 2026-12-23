# MCP 接入说明（六工具薄壳）

> 2026-12-23 · 版本 0.17.0 · 适用：Claude Desktop / Cherry Studio / 自研 Agent 等 stdio 客户端

## 一、它是什么

巧手把「看」和「手」借给别的模型用。对外只开六个工具，每个工具只做一件事：**把入参翻成一条 CLI 命令行**，交给 `dp.cli` 执行，再把 CLI 返回的信封转出去。

所以：

- CLI 是唯一的能力契约，MCP 面永远追得上 CLI，不需要维护第二份实现；
- 完整能力（OCR、模板匹配、元素树、审计、状态、剧本）在 CLI，不在 MCP 面；
- 动作类工具进 CLI 之前先过 `safety.Gate`，被拒时 CLI 一次都不会被调用。

| 工具 | 入参（摘要） | 背后的 CLI |
| --- | --- | --- |
| `peek` | `style`(blocks/clip)、`save` | `peek [--style] [--save]` |
| `shot` | `width`（默认 1280） | `shot --width N` |
| `click` | `name`/`aid`/`ref` 或 `x`+`y`（坐标需 `hwnd`，缺省取前台窗口）、`contains`、`button`、`wait`、`dry_run` | `control click ...` |
| `type` | `text`*、`hwnd` | `control type --text ...` |
| `press_key` | `keys`*（`CTRL+C`、`ALT+TAB`）、`hwnd` | `control key --keys ...` |
| `scroll` | `dx`、`dy`（dy>0 向上） | `control scroll --dx --dy` |

`*` = 必填。返回体固定形状：

```json
{"ok": true,  "tool": "peek", "cmd": "peek", "ms": 77.0, "data": {...}}
{"ok": false, "tool": "press_key", "cmd": null, "code": "GATE_DENIED", "msg": "..."}
```

`ok` 是唯一判据；失败看 `code`，不要读 `msg` 猜。动作被拒时 `data` 一定为空——被拒就是被拒，不会回退成"直接执行"。

## 二、怎么接

启动器（stdio，stdout 只走协议，日志只走 stderr）：

```powershell
cd C:\Apps\Mindreach
.\mcp.cmd
# 等价：.venv\Scripts\python.exe -X utf8 -m dp.mcp_server
```

客户端配置（标准 MCP stdio 写法）：

```json
{"mcpServers": {"qiaoshou": {
  "command": "C:\\Apps\\Mindreach\\.venv\\Scripts\\python.exe",
  "args": ["-X", "utf8", "-m", "dp.mcp_server"],
  "cwd": "C:\\Apps\\Mindreach"}}}
```

可选环境变量：

| 变量 | 作用 |
| --- | --- |
| `QS_MCP_SUBPROC=1` | 改成子进程调 CLI（默认同进程直调，省掉每次约 0.4s 的解释器启动） |
| `MINDREACH_STATE` | 换状态根（自检/多套配置时用） |
| `DP_SAFE=1`、`DP_CONFIRM_AUTO=deny` | 只读演练：高危动作确定性拒绝，不弹窗 |

## 三、怎么验

```powershell
# 离线自检（隔离状态根，不按键、不点鼠标；--live 额外做一次真实只读 peek）
.\.venv\Scripts\python.exe -X utf8 selftest_mcp.py --text --live
# 期望：48/48 通过

# 手工走一条：initialize → tools/list → tools/call(peek)
'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | .\mcp.cmd
```

## 四、边界

- **不提供任何取密码明文的工具**，返回体出站前统一过 `mask_secrets`；
- 工具面源码里不出现任何业务模块引用（`selftest_mcp.py` 有一条断言盯着），能力只能从 CLI 进；
- MCP 是本地 stdio，与 CLI 同域；要挂 HTTP 用 `brain serve`（只绑 127.0.0.1、Bearer token，登记 18 个工具，与 MCP 共用同一张映射表）；
- 锁屏/非活动会话下，Windows 桌面 UI 操作本身就跑不了（巧手一样），这与 MCP 无关。
