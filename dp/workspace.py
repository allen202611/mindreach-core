# -*- coding: utf-8 -*-
"""线6 · 工作区 / 保护区配置化（ADR-07 修订落地）。

背景：旧代码把「x<0 = 副屏 = 可操作」写成硬判定，换屏、换分辨率、任务栏位置一变就错。
本模块把「哪块屏能操作、哪块屏绝不碰」变成**配置声明**；几何一律按矩形重叠判断，
代码里不出现任何按 x 正负 / 左右位置的启发式（禁止 ``x < 0`` 这类写法）。

配置（config.json 顶层段，均可缺省）::

  "workspace":  {"displays": [<选择器>...], "min_overlap": 0.5}
  "protected": {"displays": [<选择器>...]}

选择器：
  * 整数            —— 显示器序号（枚举排序后的 index）；
  * 字符串          —— 设备名（相等或后缀匹配，如 ``"DISPLAY2"``）；
  * {"index": 1}    —— 按序号；
  * {"device": "DISPLAY1"} —— 按设备名。

安全退化：配置缺失 / 读不懂 / 枚举不到显示器时，一律返回 ``code=WORKSPACE_UNKNOWN``
（或 CONFIG_INVALID / WORKSPACE_EMPTY），判定为「不确定」，调用方**不得据此操作**。

矩形口径：本模块内部一律 ``[x, y, w, h]``；入参可传 ``[l, t, r, b]``，用
``rect_format="ltrb"`` 指定。

对外入口（供 routine / recorder / control / act 后续接入，本线不改它们）：
  * ``resolved(cfg, monitors=None)`` —— 解析工作区 / 保护区矩形；
  * ``is_workspace_rect(cfg, rect, ...)`` / ``is_protected_rect(...)``；
  * ``filter_windows(cfg, windows)``；
  * ``ensure_window_onscreen(cfg, hwnd, control_obj)``。
"""
from __future__ import annotations

from typing import Any

# 保守退化的错误码（调用方见到这些码必须停手，不得放行）
UNKNOWN = "WORKSPACE_UNKNOWN"
CONFIG_INVALID = "CONFIG_INVALID"
EMPTY = "WORKSPACE_EMPTY"
BAD_RECT = "BAD_RECT"


# ---------------------------------------------------------------- 几何工具
def _norm(rect: list[int] | tuple[int, ...], rect_format: str = "wh") -> list[int]:
    """归一化为 [x, y, w, h]。"""
    if rect is None or len(rect) != 4:
        raise ValueError("矩形必须是 4 元素")
    x, y, a, b = (int(v) for v in rect)
    if rect_format == "ltrb":
        return [x, y, max(0, a - x), max(0, b - y)]
    return [x, y, max(0, a), max(0, b)]


def _area(r: list[int]) -> int:
    return max(0, r[2]) * max(0, r[3])


def _inter(a: list[int], b: list[int]) -> list[int] | None:
    """两矩形交集 [x,y,w,h]；不相交返回 None。"""
    x = max(a[0], b[0])
    y = max(a[1], b[1])
    r = min(a[0] + a[2], b[0] + b[2])
    t = min(a[1] + a[3], b[1] + b[3])
    if r <= x or t <= y:
        return None
    return [x, y, r - x, t - y]


def _mrect(mon: dict) -> list[int]:
    """显示器字典 → [x,y,w,h]。capture 给出 wh；control 给出 ltrb，按尺寸猜测归一化。"""
    rect = mon.get("rect") or [0, 0, 0, 0]
    if len(rect) != 4:
        return [0, 0, 0, 0]
    x, y, a, b = (int(v) for v in rect)
    # control 口径 ltrb：右下坐标一般 ≥ 左上；wh 口径宽高也为正，无法纯数值区分。
    # 约定：monitor 字典带 "size" 或 "primary" 时按 capture 口径 wh；带 "ltrb" 标记按 ltrb。
    if mon.get("rect_format") == "ltrb":
        return [x, y, max(0, a - x), max(0, b - y)]
    return [x, y, max(0, a), max(0, b)]


def _enum_monitors() -> list[dict] | None:
    """枚举物理显示器；后端不可用时返回 None（保守退化）。测试可注入 monitors。"""
    try:
        from .capture import Screen
        return Screen({}).monitors()
    except Exception:
        return None


# ---------------------------------------------------------------- 选择器
def _match(mon: dict, sel: Any) -> bool:
    if isinstance(sel, bool):  # bool 是 int 子类，先拦掉
        raise ValueError(f"非法显示器选择器: {sel!r}")
    if isinstance(sel, int):
        return mon.get("index") == sel
    if isinstance(sel, str):
        dev = str(mon.get("device") or "")
        return dev == sel or dev.endswith(sel)
    if isinstance(sel, dict):
        if "index" in sel and mon.get("index") != sel["index"]:
            return False
        if "device" in sel:
            dev = str(mon.get("device") or "")
            want = str(sel["device"])
            if not (dev == want or dev.endswith(want)):
                return False
        return True
    raise ValueError(f"非法显示器选择器: {sel!r}")


def _selectors(section: dict) -> list[Any]:
    if not isinstance(section, dict):
        raise ValueError("workspace/protected 段必须是对象")
    sel = section.get("displays")
    if sel is None:
        return []
    if not isinstance(sel, list):
        raise ValueError("displays 必须是数组")
    return sel


def _unknown(reason: str, code: str = UNKNOWN) -> dict:
    return {"ok": False, "code": code, "inside": False, "reason": reason,
            "workspace": [], "protected": [], "mode": "unknown", "source": "none"}


# ---------------------------------------------------------------- 解析
def resolved(cfg: dict | None, monitors: list[dict] | None = None) -> dict:
    """解析工作区 / 保护区矩形。

    返回::

      {"ok": bool, "code": "OK" | 退化码, "mode": "single"|"multi"|"unknown",
       "source": "config"|"default"|"none",
       "workspace": [[x,y,w,h]...], "protected": [[x,y,w,h]...], "monitors": [...]}
    """
    cfg = cfg or {}
    mons = monitors if monitors is not None else _enum_monitors()
    if mons is None:
        return _unknown("拿不到显示器枚举")
    if not mons:
        return _unknown("零显示器")

    ws_cfg = cfg.get("workspace") or {}
    pr_cfg = cfg.get("protected") or {}
    explicit = (isinstance(ws_cfg, dict) and ws_cfg.get("displays") is not None) or \
               (isinstance(pr_cfg, dict) and pr_cfg.get("displays") is not None)

    if explicit:
        try:
            ws_sel = _selectors(ws_cfg)
            pr_sel = _selectors(pr_cfg)
            ws_m = [m for m in mons if any(_match(m, s) for s in ws_sel)]
            pr_m = [m for m in mons if any(_match(m, s) for s in pr_sel)]
            if ws_sel and not ws_m:
                return _unknown("workspace 选择器未匹配到任何显示器", CONFIG_INVALID)
            if pr_sel and not pr_m:
                return _unknown("protected 选择器未匹配到任何显示器", CONFIG_INVALID)
            source = "config"
        except ValueError as e:
            return _unknown(f"配置解析失败: {e}", CONFIG_INVALID)
    else:
        if len(mons) == 1:
            ws_m, pr_m = list(mons), []
            mode = "single"
        else:
            # 默认：主屏（primary）保护区，其余工作区。不按左右/正负坐标猜。
            pr_m = [m for m in mons if m.get("primary")]
            ws_m = [m for m in mons if not m.get("primary")]
            mode = "multi"
        source = "default"

    ws_rects = [_mrect(m) for m in ws_m]
    pr_rects = [_mrect(m) for m in pr_m]
    if not ws_rects:
        return _unknown("配置后工作区为空（保守：不操作）", EMPTY)
    mode = "single" if len(ws_rects) == 1 and not pr_rects else "multi"
    return {"ok": True, "code": "OK", "mode": mode, "source": source,
            "workspace": ws_rects, "protected": pr_rects, "monitors": mons}


# ---------------------------------------------------------------- 判定
def _classify(cfg: dict | None, rect: list[int] | tuple[int, ...], side: str,
              min_overlap: float | None = None, rect_format: str = "wh") -> dict:
    res = resolved(cfg)
    if res["code"] != "OK":
        return {"ok": False, "code": res["code"], "inside": False, "reason": res.get("reason")}
    try:
        r = _norm(rect, rect_format)
    except ValueError as e:
        return {"ok": False, "code": BAD_RECT, "inside": False, "reason": str(e)}
    if min_overlap is None:
        ws_cfg = (cfg or {}).get("workspace") or {}
        min_overlap = float(ws_cfg.get("min_overlap", 0.5))
    rects = res["workspace"] if side == "workspace" else res["protected"]
    inside = False
    for m in rects:
        inter = _inter(r, m)
        if inter and _area(inter) / _area(r) >= min_overlap:
            inside = True
            break
    code = "OK" if inside else ("NOT_WORKSPACE" if side == "workspace" else "NOT_PROTECTED")
    return {"ok": True, "code": code, "inside": inside}


def is_workspace_rect(cfg: dict | None, rect: list[int] | tuple[int, ...],
                      min_overlap: float | None = None,
                      rect_format: str = "wh") -> dict:
    """矩形是否落在工作区内（重叠比例 ≥ 阈值）。退化时 inside=False，带退化码。"""
    return _classify(cfg, rect, "workspace", min_overlap, rect_format)


def is_protected_rect(cfg: dict | None, rect: list[int] | tuple[int, ...],
                      min_overlap: float | None = None,
                      rect_format: str = "wh") -> dict:
    """矩形是否落在保护区内。退化时 inside=False，带退化码。"""
    return _classify(cfg, rect, "protected", min_overlap, rect_format)


def filter_windows(cfg: dict | None, windows: list[dict] | None,
                   rect_format: str = "wh") -> dict:
    """按工作区筛窗口：返回 {kept, dropped}。保护区 / 不确定 / 无矩形的窗口进 dropped。"""
    kept: list[dict] = []
    dropped: list[dict] = []
    for w in windows or []:
        rect = w.get("rect")
        if not rect:
            dropped.append({"window": w, "code": "NO_RECT"})
            continue
        c = is_workspace_rect(cfg, rect, rect_format=rect_format)
        if c["inside"]:
            kept.append(w)
        else:
            dropped.append({"window": w, "code": c["code"]})
    return {"kept": kept, "dropped": dropped}


# ---------------------------------------------------------------- 窗口归位
def ensure_window_onscreen(cfg: dict | None, hwnd: int, control_obj: Any = None,
                           rect_format: str = "wh") -> dict:
    """把窗口归位到工作区（集中 routine 里的归位逻辑，供后续接入）。

    判定顺序：先看是否落在保护区（保护区 → 拒绝移动，PROTECTED_REJECT）；
    已在工作区 → 不动；否则挪进最大的工作区矩形。拿不到任何信息一律保守返回。

    ``control_obj`` 需要提供 ``window_list()``（返回含 hwnd/rect 的字典列表），
    有 ``_monitors()`` 更好；不提供则返回 WORKSPACE_UNKNOWN，不操作。
    """
    if control_obj is None or not getattr(control_obj, "window_list", None):
        return {"moved": False, "code": UNKNOWN, "reason": "拿不到控制对象"}

    res = resolved(cfg)
    if res["code"] != "OK":
        return {"moved": False, "code": res["code"], "reason": res.get("reason")}

    win = None
    for w in control_obj.window_list():
        if int(w.get("hwnd") or 0) == int(hwnd):
            win = w
            break
    if win is None or not win.get("rect"):
        return {"moved": False, "code": UNKNOWN, "reason": "拿不到窗口矩形"}

    try:
        rect = _norm(win["rect"], rect_format)
    except ValueError as e:
        return {"moved": False, "code": BAD_RECT, "reason": str(e)}

    prot = is_protected_rect(cfg, rect, rect_format=rect_format)
    if prot["inside"]:
        return {"moved": False, "code": "PROTECTED_REJECT",
                "reason": "窗口落在保护区，拒绝移动/最大化"}
    if is_workspace_rect(cfg, rect, rect_format=rect_format)["inside"]:
        return {"moved": False, "code": "ALREADY_WORKSPACE", "rect": rect}

    # 选面积最大的工作区矩形作为落点
    targets = sorted(res["workspace"], key=_area, reverse=True)
    if not targets:
        return {"moved": False, "code": EMPTY, "reason": "无工作区可归位"}
    tl, tt, tw, th = targets[0]
    l, t, w, h = rect
    nw, nh = min(w, tw), min(h, th)
    nx = max(tl, min(l, tl + tw - nw))
    ny = max(tt, min(t, tt + th - nh))

    try:
        import ctypes
        u32 = ctypes.windll.user32
        u32.SetWindowPos(int(hwnd), 0, nx, ny, nw, nh, 0x0040)  # SWP_NOZORDER | SWP_NOACTIVATE
    except Exception as e:  # 归位失败不抛断主流程
        return {"moved": False, "code": "MOVE_FAIL", "reason": str(e)}
    return {"moved": True, "code": "MOVED", "from": rect, "to": [nx, ny, nw, nh]}
