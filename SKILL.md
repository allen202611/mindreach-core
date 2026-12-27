---
name: qiaoshou
description: 巧手 Mindreach——让 AI 真正会用你的 Windows 电脑。你只说一句话，它就在 Windows 上点按钮、填表格、走菜单、导出文件；没有接口的老系统（OA、ERP、政务/财务客户端）也能自动化，批量导出、对账、日报这类重复劳动演示一遍就成剧本，定时自己跑、失败自动重试；也能给不方便用键鼠的人当手替。数据不出本机，个人功能永久免费，内核 Apache-2.0 开源可审；支持 MCP、命令行、Skill 三种接入。
---

# 巧手 Mindreach

巧手 Mindreach 是给任何电脑操作模型装的一双巧手。你只说一句话，它就在 Windows 上把活干完：点按钮、填表格、走菜单、导出文件——而不是只给你一段"建议这样操作"。

能达成什么：没有接口的老系统（OA、ERP、政务/财务客户端）也能自动化；批量导出、对账、日报这类重复劳动，演示一遍就成剧本，定时自己跑、失败自动重试；也能给不方便用键鼠的人当手替，一句话说清要做什么即可。

怎么用起来：在 Windows 上装好桌面端，用 MCP、命令行或 Skill 任一种方式接入，就能直接开始干活。个人功能永久免费，数据不出本机，内核 Apache-2.0 开源可审。

## 两种接入方式（选一个即可）

### A. MCP（任何支持 MCP 的客户端）

配置示例（把 `<巧手目录>` 换成实际路径，例如 `C:\Apps\Mindreach`）：

```json
{
  "mcpServers": {
    "qiaoshou": {
      "command": "<巧手目录>\\.venv\\Scripts\\python.exe",
      "args": ["-X", "utf8", "-m", "dp.mcp_server"],
      "env": { "PYTHONIOENCODING": "utf-8" }
    }
  }
}
```

公开六个工具：`peek`（读屏幕结构）、`shot`（截图）、`click`（按名字/坐标点）、`type`（打字）、`press_key`（按键）、`scroll`（滚动）。
动作类工具受安全模式约束：`dry-run` 下一律 `GATE_DENIED`，不会真点。

### B. CLI（最通用，任何能跑命令的 Agent）

```powershell
cd <巧手目录>
.\qiaoshou.cmd info                     # 环境与版本
.\qiaoshou.cmd peek --style blocks      # 当前窗口控件树（省 token）
.\qiaoshou.cmd elements                 # 可交互元素清单（带 ref）
.\qiaoshou.cmd shot --width 1280        # 截图取证，返回文件路径
.\qiaoshou.cmd control click --name 保存 # 语义点击
.\qiaoshou.cmd control type --text 你好  # 输入
.\qiaoshou.cmd control key --keys CTRL+S
.\qiaoshou.cmd find --text 提交          # 找字/找图
.\qiaoshou.cmd ocr --image <png>
.\qiaoshou.cmd script --lines "open notepad|wait 2|type 你好" --mode drive
```

所有命令返回统一信封：`{"ok":true,"cmd":...,"data":{...}}` 或 `{"ok":false,"code":...,"msg":...}`。
**先跑 `--dry-run` 看它打算做什么，再真跑**——这是巧手的既定用法。

## 安全模式（必须知道）

| 模式 | 行为 |
|---|---|
| `dry-run` | 只标注不执行（默认，最安全） |
| `guide` | 高亮目标，等人点 |
| `background` | 在指定窗口内动作，尽量不抢焦点 |
| `drive` | 真执行（含坐标点击） |

切换：`.\qiaoshou.cmd mode drive`。有人在用电脑时巧手会**自动让路**（`HUMAN_TOOK_OVER`），这是设计，不是故障；别反复重试，稍等或换 `background`。

## 常见错误码

- `NO_TARGET`：落点不在目标窗口（被遮挡/切走了）；
- `GATE_DENIED`：当前安全模式不允许动作；
- `HUMAN_TOOK_OVER`：检测到人工输入，巧手退让；
- `NEEDS_ELEVATION`：需要管理员权限（UAC 代点、装服务）；
- `LICENSE_REQUIRED`：该能力属机构形态（批量/审计导出/云端模型）。

## 边界（写进契约，别越界）

- 只在本机跑；不上传截图、不读窗口正文里的账号密码；
- 不内建业务判断，不替用户做"该不该发/该不该付"这类决定；
- 锁屏或非活动会话下桌面 UI 自动化跑不了（Windows 限制，不是巧手缺陷）；
- 不做画面串流、不做键鼠远控。
