# selftest 清点（2026-12-24）

仓库根原有 30 个 `selftest_*.py`，每个都要单独敲一遍、还得自己记住哪些能离线跑。现在收成一个入口：

```powershell
python selftest_all.py            # 默认：能离线跑通的那一层
python selftest_all.py --list     # 看全量清单和每一项的状态、原因
python selftest_all.py --all      # 连商业版/待初始化/真机的一起跑
python selftest_all.py -k l0 -v   # 只跑含 l0 的，透传 -v
python selftest_all.py --json out.json
```

退出码：`0` 全通过（含跳过），`1` 有失败，`2` 参数错。

## 当前结果

默认层 **16 个用例 / 16 通过 / 0 失败 / 34.3 秒**（全局 Python 3.12，已装 pywin32、segno）。

另外 14 个被分层跳过，各有原因，分四类。

## 一、已知失败待修（1 个，真实缺口）

| 用例 | 现象 | 已做的处理 |
|---|---|---|
| `selftest_routine` | 第 517 行 `routine.cli(["rerun-segment", st1.run_id, "--live"])` 取到的 `st1` 为 `None` | 修了它前面挡住的两处（见下），分段重跑这段用例本身已与当前实现脱节，需要跟着实现一起改 |

跑这个用例途中顺手修掉的两个真实缺陷：

1. **`dp/util.py` `safe_name(s)` 不认 `None`** — `"".join(c for c in s ...)` 直接 `TypeError`。函数本来对空串有 `or "x"` 兜底，唯独漏了 `None`；`dp/runstate.py:220`、`:230` 都会拿 `run_id` 调它。已加 `if not s: return "x"`，不改变任何正常路径的行为。
2. **`selftest_routine.py` 找不到剧本** — 加载器读 `routines/`，开源内核的示例剧本实际在 `examples/routines/`（`dp/routine.py:46` 的 `RDIR`）。已在用例里加回退，产品安装包仍走 `routines/`。

## 二、需商业版模块（6 个）

这些用例 import 的包不在开源内核里，按 README 的定位属于成品能力（语音层、常驻服务等），跑必然 `ImportError`：

| 用例 | 依赖 |
|---|---|
| `selftest_a11y` / `selftest_sense` / `selftest_visual` | `dp.sense`（元素树） |
| `selftest_guard` | `dp.guard`（自我保护层） |
| `selftest_hygiene` | `dp.im`（即时通讯） |
| `selftest_voice` | `voice` 包（语音层） |

`dp/cli.py` 里 `voice → voice.cli`，而仓库根没有 `voice/` 目录；`dp/` 下也没有 `sense`、`guard`、`im`。这 6 个是跟着商业版走的测试资产。

**待定**：是随商业版一起移出本仓库，还是留在原地标注 `--include-commercial` 才跑（当前做法）。留着的代价是 clone 后跑一次就会看到 6 个 ImportError，容易让人误判内核坏了。

## 三、需环境（5 个）

| 用例 | 缺什么 |
|---|---|
| `selftest_i18n` | `dp/locales/*.json`（语言包未随仓库提供） |
| `selftest_ui` / `selftest_service_secure` | `config.json`（先跑一次初始化或设置页） |
| `selftest_indicator` | `tools/glow.ps1`（提示光脚本未随仓库提供，`tools/` 现在只有 `secret_scan.py` 和 `secret_scan_allow.txt`） |
| `selftest_demo` | `logs/demo/<run>/` 下的产物（先跑一次 demo 打包） |

这五个先跑一次对应功能就能过，不需要改代码。

## 四、真机（2 个）

`selftest_a11y_live`（记事本多步无障碍语义操作）、`selftest_app_open`（语音第一句「打开某应用并全屏」）。会真的操作桌面，必须有人看着，只能手动 `--live`。

## 建议的下一步

1. 6 个商业版用例：决定移出还是留仓标注，别让 clone 后首跑就红。
2. `selftest_routine` 的分段重跑段：跟着 `routine.py` 的当前实现改断言。
3. `tools/glow.ps1` 与 `dp/locales/`：确认是故意不随仓库发布还是漏了，决定删用例还是补文件。
