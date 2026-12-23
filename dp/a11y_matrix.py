# -*- coding: utf-8 -*-
"""无障碍能力矩阵：动作类型 × 模式支持 × 回读 × 双通道可达 × 脆弱性。

口径（双通道）：
  * 右手鼠标/键盘是保底主通道；语音是加速减负通道。语音失败时老人必须还能自己做完。
  * 每行标注「右手独立可达」与「语音可达（待语音线，先留空）」两条路径。
  * 坐标依赖不进主路径，单列脆弱性清单（按窗口一动就废的风险排序）。

数据同时供 CLI（`a11y matrix`）与 docs/无障碍能力矩阵.md 生成，避免文档和代码各说一套。
"""
from __future__ import annotations

from . import a11y_events, a11y_preset, a11y_narrate

MATRIX = [
    {
        "action": "按钮 / 菜单项触发", "pattern": "InvokePattern",
        "op": "invoke", "supported": True,
        "readback": "目标存在性 + 等待层看树/标题变化（无专属状态位）",
        "kb_path": "Tab 移动到目标 → Enter；顶部菜单可用加速键字母",
        "hand": "是", "voice": "",
        "degrade": "聚焦后键盘 Enter/Space", "fragility": "—",
    },
    {
        "action": "开关勾选", "pattern": "TogglePattern",
        "op": "toggle", "supported": True,
        "readback": "ToggleState 前后差值（On/Off/Indeterminate）",
        "kb_path": "Tab 到开关 → Space 切换",
        "hand": "是", "voice": "",
        "degrade": "聚焦后键盘 Space", "fragility": "—",
    },
    {
        "action": "列表项选择", "pattern": "SelectionItemPattern",
        "op": "select", "supported": True,
        "readback": "IsSelected 回读为 True",
        "kb_path": "方向键定位到项 → Enter",
        "hand": "是", "voice": "",
        "degrade": "方向键定位 + Enter", "fragility": "—",
    },
    {
        "action": "展开 / 折叠", "pattern": "ExpandCollapsePattern",
        "op": "expand / collapse", "supported": True,
        "readback": "ExpandCollapseState 回读（Expanded/Collapsed）",
        "kb_path": "方向键（→ 展开 / ← 折叠）",
        "hand": "是", "voice": "",
        "degrade": "键盘方向键展开", "fragility": "—",
    },
    {
        "action": "文本框赋值", "pattern": "ValuePattern",
        "op": "set", "supported": True,
        "readback": "CurrentValue 回读与目标值比对；先 TextPattern 选区替换",
        "kb_path": "Tab 到输入框 → 逐字 Unicode 输入",
        "hand": "是", "voice": "",
        "degrade": "聚焦后逐字输入", "fragility": "—",
    },
    {
        "action": "滑块 / 进度数值", "pattern": "RangeValuePattern",
        "op": "range-set", "supported": True,
        "readback": "RangeValueValue 回读比对",
        "kb_path": "Tab 到滑块 → 方向键微调",
        "hand": "是", "voice": "",
        "degrade": "方向键微调", "fragility": "—",
    },
    {
        "action": "滚动到可见区", "pattern": "ScrollItemPattern",
        "op": "scroll", "supported": True,
        "readback": "目标存在性回读",
        "kb_path": "滚动条 / 方向键 / PageUp·PageDown",
        "hand": "是", "voice": "",
        "degrade": "滚动条 / 方向键", "fragility": "—",
    },
    {
        "action": "读静态文本", "pattern": "TextPattern",
        "op": "text", "supported": True,
        "readback": "GetText(-1) 片段回读",
        "kb_path": "只读，无需按键",
        "hand": "是", "voice": "",
        "degrade": "Name / HelpText", "fragility": "—",
    },
    {
        "action": "菜单 / 默认按钮（无专属模式）", "pattern": "—（键盘可达）",
        "op": "keyboard:focus+keys", "supported": True,
        "readback": "聚焦后菜单/目标出现（等待层）",
        "kb_path": "Enter / Space / 加速键 / Tab 顺序",
        "hand": "是", "voice": "",
        "degrade": "Enter / Space / 加速键 / Tab 顺序", "fragility": "—",
    },
    {
        "action": "自绘控件 / 无 UIA 节点", "pattern": "第 6 档：视觉兜底（模板 + OCR）",
        "op": "visual: resolve_visual + act_visual", "supported": True,
        "readback": "点后同区域灰度回读（变化 <2.0 判 VISUAL_UNCONFIRMED 并停手）",
        "kb_path": "无可靠键盘路径；优先试 Tab/加速键，走不到才用视觉",
        "hand": "是", "voice": "",
        "degrade": ("有条件覆盖：需先 learn-target 教模板（深浅色各一套）；"
                    "置信度 <0.85 报 LOW_CONFIDENCE 一个字都不点；"
                    "同目标最多重试 1 次；窗口被遮挡报 WINDOW_OCCLUDED，不截全屏"),
        "fragility": "中（依赖外观稳定；主题/DPI/换肤变化需重教模板）",
    },
    {
        "action": "容器多选 / 取消选", "pattern": "SelectionPattern + SelectionItem",
        "op": "selection-add / selection-remove", "supported": "partial",
        "readback": "各项 IsSelected 回读比对",
        "kb_path": "方向键定位 + Ctrl/Shift+方向键 加减选",
        "hand": "是", "voice": "",
        "degrade": "键盘组合键加减选", "fragility": "—",
    },
    {
        "action": "窗口状态（关 / 最小 / 最大 / 还原）", "pattern": "WindowPattern",
        "op": "window-close / window-min / window-max / window-restore",
        "supported": True,
        "readback": "WindowVisualState 回读；关闭以目标消失为准",
        "kb_path": "Alt+Space → 菜单选 还原/最小化/最大化/关闭",
        "hand": "是", "voice": "",
        "degrade": "Alt+Space 系统菜单键盘路径", "fragility": "—",
    },
    {
        "action": "文本选区整段替换（中文 / IME 不掉字）", "pattern": "TextPattern Range",
        "op": "text-replace", "supported": True,
        "readback": "替换后 Value/Text 回读与目标值一致",
        "kb_path": "聚焦 → Ctrl+A → Delete → 逐字 Unicode 输入",
        "hand": "是", "voice": "",
        "degrade": "ValuePattern.SetValue → 键盘逐字退路", "fragility": "—",
    },
    {
        "action": "容器整页滚动", "pattern": "ScrollPattern",
        "op": "scroll-container", "supported": "probe",
        "readback": "只读探针：HasHorizontalScroll/HasVerticalScroll/Offset",
        "kb_path": "滚动条 / 方向键 / PageUp·PageDown",
        "hand": "是", "voice": "",
        "degrade": "ScrollItem 滚到可见区 + 键盘翻页", "fragility": "—",
    },
    {
        "action": "几何移动 / 缩放 / 旋转", "pattern": "TransformPattern",
        "op": "transform-move / transform-resize", "supported": "probe",
        "readback": "只读探针：CanMove/CanResize/CanRotate",
        "kb_path": "系统窗口拖拽 / 边框缩放（不进自动化主路径）",
        "hand": "否", "voice": "",
        "degrade": "不做自动化几何变换；需要时交回人手", "fragility": "高（坐标几何）",
    },
]

# 脆弱性清单：坐标/手势路径，窗口一动就废；不做主路径，按风险从高到低排。
FRAGILE = [
    {
        "path": "桥 `click` 鼠标点控件矩形中心", "risk": "高",
        "why": "落点依赖实时坐标；窗口移位/缩放/滚动后即失效，小目标易错点到相邻控件",
        "channel": "右手鼠标可保底，但不应作为自动化主路径",
    },
    {
        "path": "`act._coord_click` 坐标兜底点击", "risk": "高",
        "why": "同属矩形中心坐标落点，与上面同风险",
        "channel": "旧路径保留，新双通道主路径不调用",
    },
    {
        "path": "物理拖拽（起点→终点手势）", "risk": "中高",
        "why": "起点、终点与轨迹都依赖坐标；控件位置一变拖拽即错位",
        "channel": "降级为「选一次 + 点一次」或 Shift+方向键，见矩阵说明",
    },
    {
        "path": "物理双击", "risk": "中",
        "why": "双击命中位置与控件状态耦合；位置偏移会点空或点到邻项",
        "channel": "降级为两次语义动作 / SelectionItem.Select + Enter，不做物理双击",
    },
]

# 语音通道三行（播报回执 / 听写指令 / 语音确认）。
# 本机无麦：waveInGetNumDevs()=0；听写 / 确认一律标「探针/未覆盖」，不许写覆盖。
VOICE = [
    {"capability": "播报回执", "status": "覆盖",
     "engine": ("Piper 本地离线（models/piper/zh_CN-huayan-medium.onnx）为主；"
                "SAPI 兜底（本机中文音色 Microsoft Huihui）；Edge/Azure 在线默认关"),
     "note": "动作成功/失败话术经 UIA 通知或本地 TTS 退路；短窗口同文本去重"},
    {"capability": "听写指令", "status": "探针/未覆盖",
     "engine": "sherpa-onnx 本地 ASR；本机 waveInGetNumDevs()=0 无麦克风",
     "note": "本机无麦，听写通路未覆盖；待接麦 / 离线模型后回填，不得标覆盖"},
    {"capability": "语音确认", "status": "探针/未覆盖",
     "engine": "依赖听写回执识别确认语；本机无麦",
     "note": "高危动作二次确认语在本机离线不可用；回退键盘 / 鼠标确认"},
]

# Win11 适配项（只读系统状态 + 应用内策略）
WIN11 = [
    {"item": "高对比", "read": "SPI_GETHIGHCONTRAST 读系统开关与方案名；主题切换下次调用重取",
     "app_policy": "预设 high_contrast 仅改巧手自身配色，不改系统主题"},
    {"item": "系统文本缩放 100–225%", "read": "系统 DPI 只读上报百分比",
     "app_policy": "应用内按 target_scale 排版不裁切；不写系统 DPI / 缩放"},
    {"item": "减少动画", "read": "SPI_GETCLIENTAREAANIMATION 只读上报",
     "app_policy": "预设 reduce_animation 收应用内过渡动画"},
    {"item": "焦点环加粗", "read": "IsKeyboardFocusable / AccessKey 探针带出",
     "app_policy": "应用内焦点环加粗描边；只作用巧手自身界面"},
    {"item": "当前焦点行整行高亮", "read": "焦点身份经 data.focus 输出",
     "app_policy": "行高亮跟随焦点，不依赖系统光标"},
    {"item": "Tab 序 / AccessKey 通路", "read": "Tab 序即创建顺序；AccessKey 读取",
     "app_policy": "动作层 Focus() + 加速键退路；不抢鼠标焦点"},
    {"item": "避免重复朗读", "read": "播报层 1.5s 窗口内同文本去重",
     "app_policy": "相同状态变化不连报两遍"},
]


def summary() -> dict:
    """矩阵摘要 + 双通道计数。

    counts 口径（按代码路径数，不拍脑袋）：
      action_types  矩阵覆盖的动作类型数
      supported     已被语义/键盘路径覆盖的类型数（含 partial/probe 单列）
      partial       部分覆盖（组合键 / 直连受限）
      probe         仅只读探针
      hand_ok       右手可独立完成的类型数
      voice_pending 语音可达（待语音线，先留空）的类型数
      fragile       脆弱性清单条数
    """
    rows = MATRIX
    supported = sum(1 for r in rows if r["supported"] is True)
    partial = sum(1 for r in rows if r["supported"] == "partial")
    probe = sum(1 for r in rows if r["supported"] == "probe")
    uncovered = [r for r in rows if r["supported"] is False]
    ev = a11y_events.status()
    return {
        "rows": rows,
        "counts": {
            "action_types": len(rows),
            "supported": supported,
            "partial": partial,
            "probe": probe,
            "uncovered": len(uncovered),
            "hand_ok": sum(1 for r in rows if r["hand"] == "是"),
            "voice_pending": sum(1 for r in rows if r["voice"] == ""),
            "voice_covered": sum(1 for v in VOICE if v["status"] == "覆盖"),
            "voice_probe": sum(1 for v in VOICE if v["status"] != "覆盖"),
            "fragile": len(FRAGILE),
        },
        "fragile": FRAGILE,
        "win11": WIN11,
        "voice": VOICE,
        "presets": a11y_preset.list_presets(),
        "readers": a11y_narrate.READER_NOTES,
        "events": ev,
        "wait": {
            "events": bool(ev.get("ready")),
            "events_note": ("进程内 UIA 事件订阅就绪时事件优先唤醒；"
                            "未就绪 / 超时回退指纹轮询 + 指数退避"),
            "strategy": "event_then_poll" if ev.get("ready") else "poll_fingerprint",
        },
    }
