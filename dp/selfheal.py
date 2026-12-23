# -*- coding: utf-8 -*-
"""干扰分类与处置决策（routine 线独占，纯离线可测）。

本线自愈只做两档（其余干扰不擅自处理，交回剧本既有等待/超时口径）：

  * ``popup``  能识别的独立关闭类对话框（知道了/取消/确定…）→ ``close``：点关闭控件；
  * ``unknown_dialog`` / ``permission`` / ``account_switch`` 认不出或带授权语义
    → ``stop``：fail-closed，停手留证据，绝不自动授权、绝不切账号。

安全口径（真机事故后收紧）：
  * 只认**独立顶层对话框**：``hwnd`` 不等于绑定窗口，且 class ``#32770`` 或标题带
    dialog/模态语义；绑定窗口自身控件树里的「关闭/取消/最小化/最大化」一律不当弹窗。
  * 候选控件必须落在那个独立对话框里；**永远不允许**点绑定窗口自己的标题栏按钮。
  * 认不出的一律 ``stop`` 留证，不确认为弹窗就不动。

本模块只**判类、给决策**，自己不点任何东西；动作由 routine 主循环执行。
输入全部可注入（windows / nodes），不依赖真桌面。
"""
from __future__ import annotations

import re

# 处置动作
CLOSE = "close"
STOP = "stop"
NONE = "none"

PERMISSION_RX = re.compile(
    r"权限|允许|拒绝|管理员|uac|账户控制|用户账户控制|是否允许|授权|access", re.I)
ACCOUNT_RX = re.compile(r"切换账号|是否要切换账号|切换身份", re.I)

# 对话框常见关闭按钮文案（不含标题栏系统按钮，避免点到窗口自己的关闭/最小化/最大化）
CLOSE_LABELS = ["知道了", "我知道了", "取消", "确定", "不再提示", "不再显示"]
# 标题栏系统控件：任何情况下都不得当成弹窗关闭钮
TITLEBAR_NAMES = {"关闭", "最小化", "最大化", "×", "minimize", "maximize", "close"}
DIALOG_TITLE_RX = re.compile(
    r"提示|确认|错误|警告|弹窗|dialog|alert|confirm|warning|error", re.I)
DIALOG_CLASS = "#32770"


def _is_dialog(w: dict) -> bool:
    """独立顶层对话框：class #32770，或标题带 dialog/模态语义。"""
    cls = str(w.get("class") or w.get("cls") or "")
    if cls.lower() == DIALOG_CLASS.lower():
        return True
    return bool(DIALOG_TITLE_RX.search(str(w.get("title") or "")))


def _match_close_button(nodes: list[dict], dialog_hwnd, target_hwnd) -> dict | None:
    """在对话框节点里找关闭类按钮。

    - 绑定窗口（target_hwnd）自身的节点一律跳过，防止点到目标窗口标题栏；
    - 标题栏系统按钮（关闭/最小化/最大化/×）不参与匹配。
    """
    for n in nodes or []:
        name = str(n.get("name") or "").strip()
        if not name:
            continue
        if name.lower() in TITLEBAR_NAMES:
            continue
        nhwnd = n.get("hwnd")
        if target_hwnd is not None and nhwnd is not None and int(nhwnd) == int(target_hwnd):
            continue
        # 节点带了所属窗口时，必须属于当前对话框，不拿别的窗口的按钮凑数
        if dialog_hwnd is not None and nhwnd is not None and int(nhwnd) != int(dialog_hwnd):
            continue
        if any(label.lower() in name.lower() for label in CLOSE_LABELS):
            return {"hwnd": nhwnd or dialog_hwnd, "name": name,
                    "aid": n.get("aid"), "rect": n.get("rect")}
    return None


def inspect(windows: list[dict] | None = None, nodes: list[dict] | None = None,
            target_hwnd: int | None = None) -> dict:
    """分类当前干扰并给决策。

    windows: [{"hwnd","title","exe","class","rect"}]；nodes: 对话框/目标窗口 UIA 节点。
    返回 {"kind","action","target","reason"}。无干扰时 action=none。
    """
    windows = windows or []
    nodes = nodes or []
    foreign = [w for w in windows
               if target_hwnd is None or int(w.get("hwnd") or 0) != int(target_hwnd)]

    # 1) 带授权/切账号语义的外来窗口：必须停手，不自动点
    for w in foreign:
        title = str(w.get("title") or "")
        if ACCOUNT_RX.search(title):
            return {"kind": "account_switch", "action": STOP,
                    "target": {"hwnd": w.get("hwnd"), "title": title},
                    "reason": "出现切换账号确认框，交回 routine 既有分支判断"}
        if PERMISSION_RX.search(title):
            return {"kind": "permission", "action": STOP,
                    "target": {"hwnd": w.get("hwnd"), "title": title},
                    "reason": "出现权限/UAC 类提示，不自动授权，停手留证据"}

    # 2) 只认独立顶层对话框；绑定窗口自己的控件树不参与弹窗判定
    dialogs = [w for w in foreign if _is_dialog(w)]
    if not dialogs:
        return {"kind": "none", "action": NONE, "target": None,
                "reason": "无已知外来干扰（不把目标窗口自身控件当弹窗）"}

    # 3) 逐个对话框：能在其内部认到关闭按钮 → close；认不出 → stop 留证
    for w in dialogs:
        title = str(w.get("title") or "")
        dhwnd = w.get("hwnd")
        btn = _match_close_button(nodes, dhwnd, target_hwnd)
        if btn:
            return {"kind": "popup", "action": CLOSE,
                    "target": {"hwnd": dhwnd, "title": title, **btn},
                    "reason": f"识别到可关闭对话框：{title!r}"}
        return {"kind": "unknown_dialog", "action": STOP,
                "target": {"hwnd": dhwnd, "title": title},
                "reason": f"认不出的对话框：{title!r}，停手留证据"}

    return {"kind": "none", "action": NONE, "target": None, "reason": "无已知干扰"}


# ---------------------------------------------------------------- 僵死分类（线十二）
#: 看门狗处置动作：restart 交回看门狗拉起；watch 继续观察；none 正常
RESTART = "restart"
WATCH = "watch"


def classify_hang(alive: bool, heartbeat_age_s: float | None,
                  cpu_ticks: int | None, prev_cpu_ticks: int | None,
                  grace_s: float) -> dict:
    """把看门狗采样结论归类为处置决策（纯函数，不碰进程、可离线测）。

    判据：
      * 进程已退出 → dead / restart；
      * 心跳超时且 CPU 时间跨采样无进展 → hung / restart；
      * 心跳超时但 CPU 仍在走 → stale_but_progressing / watch；
      * 心跳新鲜 → alive / none。
    返回 ``{"verdict","action","reason"}``。
    """
    if not alive:
        return {"verdict": "dead", "action": RESTART, "reason": "进程已退出，需拉起"}
    if heartbeat_age_s is not None and heartbeat_age_s > grace_s:
        if cpu_ticks is not None and prev_cpu_ticks is not None and cpu_ticks == prev_cpu_ticks:
            return {"verdict": "hung", "action": RESTART,
                    "reason": "心跳超时且 CPU 无进展，判定卡死，需留证后拉起"}
        return {"verdict": "stale_but_progressing", "action": WATCH,
                "reason": "心跳超时但 CPU 仍在走，继续观察"}
    return {"verdict": "alive", "action": NONE, "reason": "心跳新鲜"}
