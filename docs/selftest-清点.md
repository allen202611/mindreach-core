# selftest 清点（2026-12-24）

仓库根原有 30 个 `selftest_*.py`，每个都要单独敲一遍、还得自己记住哪些能离线跑。现在收成一个入口：

```powershell
python selftest_all.py            # 默认：能离线跑通的那一层
python selftest_all.py --list     # 看全量清单和每一项的状态、原因
python selftest_all.py --all      # 连商业版/待初始化/真机的也一起跑
python selftest_all.py -k l0 -v   # 只跑含 l0 的，透传 -v
python selftest_all.py --json out.json
```

退出码：`0` 全通过（含跳过），`1` 有失败，`2` 参数错。

## 当前结果

默认层 **17 个用例 / 17 通过 / 0 失败 / 36.1 秒**（全局 Python 3.12，已装 pywin32、segno、numpy、pillow、comtypes）。

另外 13 个被分层跳过，各有原因，分四类。

## 一、已知失败待修（1 个，真实缺口）

| 用例 | 现象 | 已做的处理 |
|---|---|---|
| `selftest_routine` | 第 517 行 `routine.cli(["rerun-segment", st1.run_id, "--live"])` 取到的 `st1` 为 `None` | 修了它前面挡住的两处（见下），分段重跑这段用例本身已与当前实现脱节，需要跟着实现一起改 |

跑这个用例途中顺手修掉的两个真实缺陷：

1. **`dp/util.py` 的 `safe_name(s)` 不认 `None`** — `"".join(c for c in s ...)` 直接 `TypeError`。函数本来对空串有 `or "x"` 兜底，唯独漏了 `None`；`dp/runstate.py:220`、`:230` 都会拿 `run_id` 调它。已加 `if not s: return "x"`，不改变任何正常路径的行为。
2. **`selftest_routine.py` 找不到剧本** — 加载器读 `routines/`，开源内核的示例剧本实际在 `examples/routines/`（`dp/routine.py:46` 的 `RDIR`）。已在用例里加回退，产品安装包仍走 `routines/`。

## 二、需商业版模块（6 个）

这些用例 import 的包不在开源内核里，属于机构版/成品能力，跑必然 `ImportError`：

| 用例 | 依赖 |
|---|---|
| `selftest_a11y` / `selftest_sense` / `selftest_visual` | `dp.sense`（元素树） |
| `selftest_guard` | `dp.guard`（自我保护层） |
| `selftest_hygiene` | `dp.im`（即时通讯） |
| `selftest_voice` | `voice` 包（语音层） |

`dp/cli.py` 里 `voice → voice.cli`，而仓库根没有 `voice/` 目录；`dp/` 下也没有 `sense`、`guard`、`im`。这 6 个跟着机构版走：**留在 dev 仓库做回归保护，不随公开包发布，公开 CI 也不跑它们**；公开包里要跑就显式加 `--include-commercial`，跑不动是预期的。

## 三、需环境（4 个）

| 用例 | 缺什么 |
|---|---|
| `selftest_ui` / `selftest_service_secure` | `config.json`（先跑一次初始化或设置页） |
| `selftest_indicator` | `tools/glow.ps1`（提示光脚本是**开发脚本，故意不发布**，见 `NOTICE`） |
| `selftest_demo` | `logs/demo/<run>/` 下的产物（先跑一次 demo 打包） |

## 四、真机（2 个）

`selftest_a11y_live`（记事本多步无障碍语义操作）、`selftest_app_open`（语音第一句「打开某应用并全屏」）。会真的操作桌面，必须有人看着，只能手动 `--live`。

## 五、语言包：曾经漏发的运行期资源（已修）

`selftest_i18n` 原先也挂在「需环境」里，根因不是环境，而是 **`dp/locales/en-US.json` 没随仓库发布**。这个文件不是测试夹具：

```python
# dp/i18n.py:23
_LOCALES_DIR = Path(__file__).with_name("locales")
```

运行时按模块位置读它，缺了不会报错，只会静默回落中文——英文界面在用户机器上直接消失，而且 `compileall` 和任何只跑中文路径的测试都发现不了。

已做的三件事：

1. 把 `dp/locales/en-US.json` 补进仓库（439 条）；
2. 补进后自检立刻报出两个真缺口，一并修掉：一处重复 key（`商店版 Lite` 登记了两次，后一条生效），14 条界面文案没有英文（授权/激活/排行榜那一块）。文件现在 453 条；
3. `selftest_i18n` 自身的比对口径修准了：原来拿源码字面量去比语言包，带 `\n` 的串会被误判成缺译，现在用 `ast.literal_eval` 还原成运行时真值再比。

`tools/pack_check.py` 把这件事变成打包闸门：缺语言包、语言包不是合法 JSON、有空译文、`rules/l0` 少于 10 个、`examples/routines` 一个都没有，都会让脚本以退出码 1 结束。反向验证过——把语言包临时挪走，它确实拦下来。

```powershell
python tools/pack_check.py --text   # 资源齐全，可以打包。 / X 有 N 处问题，不要出包
```

## 建议的下一步

1. `selftest_routine` 的分段重跑段：跟着 `routine.py` 的当前实现改断言。
2. `selftest_ui` / `selftest_service_secure` / `selftest_demo`：先跑一次对应功能生成数据，再把它们移进默认层。
3. `tools/pack_check.py` 接进出包脚本与 CI（CI 那一步要等有 `workflow` 权限的令牌）。
