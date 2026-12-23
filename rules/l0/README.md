# rules/l0 —— L0 确定性规则库

这里是 Qiaoshou 三级分层的**最底层**：把"已知怎么做"的操作写成数据，命中即执行，
一步模型都不调、一个包都不出网。格式与校验规则见 `docs/L0-RULES-DESIGN.md`。

## 文件分组

| 文件 | 内容 | 例子 |
| --- | --- | --- |
| `00_core.json` | Windows 通用键位（WIN 系列、截图、锁屏） | `key WIN+R` |
| `10_system.json` | 系统工具与管理台（msc / cpl / winver / dxdiag） | `open taskmgr` |
| `20_settings.json` | 设置页（`ms-settings:` URI） | `open ms-settings:display` |
| `30_tools.json` | 自带小工具与固定文件夹 | `open mspaint` |
| `40_files.json` | 资源管理器里的文件操作 | `key CTRL+SHIFT+N` |
| `50_edit.json` | 通用编辑动作 | `key CTRL+S` |
| `60_browser.json` | 浏览器键位（必须 `title_regex` 限定浏览器） | `key CTRL+T` |
| `70_apps.json` | 已安装第三方（必须核实安装，带 `preconditions`） | `open <exe>` |
| `INDEX.md` | 自动生成的索引（勿手改） | — |

## 一条规则的形状

触发 → 多步计划 → checks 验收 → 结论。四段缺一段就不许进库：

```json
{
  "id": "settings.display.open",
  "match": {"goal_regex": "^(?:请|帮我)?(?:打开|进入)?\\s*(?:系统)?\\s*显示设置$"},
  "steps": ["open ms-settings:display", "waitfor 设置 8"],
  "checks": [{"kind": "window", "regex": "设置|Settings", "timeout_s": 8}],
  "conclusion": "已打开显示设置"
}
```

## 改规则的流程

```powershell
# 1) 改草稿 → 只校验
.venv\Scripts\python.exe -X utf8 tools\l0_build.py --check
# 2) 合并进本目录并生成 INDEX.md
.venv\Scripts\python.exe -X utf8 tools\l0_build.py
# 3) 复核：0 错误才允许交付
.\.venv\Scripts\python.exe dp\cli.py l0 doctor
# 4) 抽验：看这个目标会命中哪条、展开成什么步骤
.\.venv\Scripts\python.exe dp\cli.py l0 match "打开显示设置"
# 5) 真跑一条（先干跑，再 --live）
.\.venv\Scripts\python.exe dp\cli.py l0 run settings.display.open
```

## 硬规矩

- 不许坐标动作（`click/drag/move`），定位一律走窗口标题、进程名、URI、快捷键。
- 每条必须有 `checks`：动作发出去了不算成功，读回状态才算。
- 每条必须有 `source`：官方文档或本机实测记录，写不出来就不进库。
- 写键位/输入的规则必须有 `title_regex`/`exe_regex`，否则焦点被抢会误投。
- 一条规则只做一件事；需要"打开再输入"就写在同一条里，别指望两条接龙。
