# -*- coding: utf-8 -*-
"""弹窗广告盾：扫描顶层窗口，按规则识别广告弹窗，默认只记录、可隐藏（可逆），不杀进程、不改注册表。"""
from __future__ import annotations

import ctypes
import hashlib
import json
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path

from .util import ROOT, Trace

# ---- Win32 常量 ----
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
WM_CLOSE = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

_DEFAULT_RULES = {
    "process_blacklist": [],
    "class_blacklist": [],
    "title_keywords": [],
    "strong_title_keywords": [],
    "whitelist_process": [],
    "whitelist_title_keywords": [],
    "min_area": 30000,
    "max_area": 1400000,
    "corner_tolerance": 80,
    # 用户主动唤出的界面（右键菜单、托盘菜单、确认框）一律不拦：
    # 这类窗口和广告弹窗的进程/形态高度重叠，只能靠类名与标题区分。
    "user_ui_class": ["#32768"],
    "user_ui_title_keywords": [
        "contextmenu", "traycontextmenu", "popupmenu", "右键菜单", "菜单",
        "messagebox", "message box", "确认", "提示", "警告",
    ],
}

# 同一个窗口反复出现又被隐藏时，判定为"用户在反复唤起"，停手冷却
_OSC_WINDOW_S = 10.0
_OSC_MAX_HIDES = 3


def _exe_basename(exe: str) -> str:
    """取进程名小写、去扩展名与路径。"""
    if not exe:
        return ""
    name = Path(exe.replace("\\", "/")).name
    if name.lower().endswith(".exe"):
        name = name[:-4]
    return name.lower()


def _pid_of(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _exe_of(pid: int) -> str:
    if not pid:
        return ""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        sz = wt.DWORD(260)
        ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz))
        return buf.value if ok else ""
    finally:
        kernel32.CloseHandle(h)


class AdShield:
    """弹窗广告盾。cfg 为 load_config()["adshield"]，规则文件默认 rules/adshield.json。"""

    def __init__(self, cfg: dict, trace: Trace | None = None, rules_path: Path | None = None):
        self.cfg = dict(cfg or {})
        self.cfg.setdefault("dry_run", True)
        self.cfg.setdefault("action", "hide")
        self.cfg.setdefault("poll_ms", 400)
        self._trace = trace if trace is not None else Trace(kind="adshield")
        rules_path = rules_path or (ROOT / "rules" / "adshield.json")
        self._rules_path = rules_path
        self.rules = self._load_rules(rules_path)
        self._stats = {"rounds": 0, "hits": 0, "actions": 0}
        # 规则/代码指纹基线：规则变了热重载；代码变了只记一次，提示需重启守护
        self._rules_fp = self.rules_fingerprint()
        self._code_fp = self.code_fingerprint()
        self._code_change_noted = False
        # hwnd -> [最近隐藏次数, 首次时间]；用于识别"用户在反复唤出"
        self._osc: dict[int, list] = {}

    # ---------- 规则装载 ----------
    @staticmethod
    def _load_rules(path: Path) -> dict:
        rules = dict(_DEFAULT_RULES)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                for k, v in data.items():
                    if not k.startswith("_"):
                        rules[k] = v
            except Exception as e:  # 规则坏了退默认，不让主流程崩
                import sys
                sys.stderr.write(f"[adshield] 规则文件解析失败，使用默认值: {e}\n")
        return rules

    # ---------- 规则/代码指纹 ----------
    def rules_fingerprint(self) -> dict:
        """规则文件指纹：sha256 截断 + mtime_ns + size；缺失/损坏仍返回结构。"""
        p = self._rules_path
        try:
            data = p.read_bytes()
            st = p.stat()
            return {"sha": hashlib.sha256(data).hexdigest()[:16],
                    "mtime_ns": st.st_mtime_ns, "size": st.st_size, "path": str(p)}
        except Exception:
            return {"sha": None, "mtime_ns": None, "size": None, "path": str(p)}

    def reload_rules(self) -> dict:
        """重新装载规则；统计不清空。返回新指纹。"""
        self.rules = self._load_rules(self._rules_path)
        self._rules_fp = self.rules_fingerprint()
        return {"reloaded": True, "fingerprint": self._rules_fp}

    @staticmethod
    def code_fingerprint() -> str:
        """本模块源文件 hash（截断）；读不到返回空串。"""
        try:
            return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
        except Exception:
            return ""

    def _check_fingerprints(self) -> None:
        """主循环每轮调用：规则变了热重载；代码变了只记一次，不崩、不自动重启。"""
        cur = self.rules_fingerprint()
        if cur != self._rules_fp:
            old = dict(self._rules_fp)
            self.reload_rules()
            self._trace.event("rules.reload", old=old, new=self._rules_fp,
                              path=cur.get("path"))
        code_cur = self.code_fingerprint()
        if code_cur and code_cur != self._code_fp:
            old_code = self._code_fp
            self._code_fp = code_cur
            if not self._code_change_noted:
                self._code_change_noted = True
                self._trace.event("code_changed_restart_required",
                                  old=old_code, new=code_cur)

    # ---------- 窗口枚举 ----------
    def _enum_windows(self) -> list[dict]:
        windows: list[dict] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            title_buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title_buf, 512)
            class_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_buf, 256)
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            rc = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            pid = _pid_of(hwnd)
            exe = _exe_of(pid)
            windows.append({
                "hwnd": hwnd,
                "pid": pid,
                "exe": exe,
                "exe_name": _exe_basename(exe),
                "title": title_buf.value,
                "class": class_buf.value,
                "exstyle": ex,
                "rect": [rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top],
            })
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        return windows

    # ---------- 判定 ----------
    @staticmethod
    def _hit_any(text: str, entries: list[str]) -> str | None:
        low = text.lower()
        for entry in entries:
            if entry.lower() in low:
                return entry
        return None

    def _user_ui_reason(self, w: dict) -> str | None:
        """判断是不是用户主动唤出的界面。是则返回原因串，否则 None。"""
        rules = self.rules
        cls = (w.get("class") or "").lower()
        title = (w.get("title") or "").lower()
        for c in rules.get("user_ui_class") or []:
            if cls == str(c).lower():
                return f"menu_class:{c}"
        kw = self._hit_any(title, rules.get("user_ui_title_keywords") or [])
        if kw:
            return f"menu_title:{kw}"
        # 无标题 + 菜单类 style（WS_POPUP 且无 caption）也算右键菜单
        return None

    def _inspect(self, w: dict) -> dict:
        """返回单窗口判定明细：hit/reasons/skip_reasons。"""
        rules = self.rules
        reasons: list[str] = []
        skip_reasons: list[str] = []
        exe_name = w["exe_name"]
        title = w["title"] or ""
        cls = w["class"] or ""
        ex = w["exstyle"]
        rx, ry, rw, rh = w["rect"]
        area = rw * rh

        # 1. 白名单进程优先放过
        if exe_name and any(exe_name == p.lower() for p in rules["whitelist_process"]):
            skip_reasons.append(f"whitelist_process:{exe_name}")
            return self._detail(w, False, reasons, skip_reasons)

        # 2. 白名单标题优先放过
        wt = self._hit_any(title, rules["whitelist_title_keywords"])
        if wt:
            skip_reasons.append(f"whitelist_title:{wt}")
            return self._detail(w, False, reasons, skip_reasons)

        # 2.5 用户主动唤出的界面（右键菜单/托盘菜单/确认框）一律放过
        #     这一条必须排在进程黑名单之前：douyin_tray 既弹广告也出右键菜单，
        #     只靠进程名会把用户右键唤出的菜单一起关掉。
        ui = self._user_ui_reason(w)
        if ui:
            skip_reasons.append(f"user_ui:{ui}")
            # 2.5.1 推广覆盖（外围判定：不改豁免顺序、不动 user_ui 规则与类名表）：
            # 标题带推广关键词的，即使被 user_ui 豁免放过，也重新判为命中，
            # 兜住“菜单/确认框类名（如 #32768）挂广告标题”的混合形态；
            # 无推广词的纯菜单/确认框仍按 user_ui 放过。
            promo = self._hit_any(title, rules["title_keywords"] + rules["strong_title_keywords"])
            if promo:
                reasons.append(f"promo_override:{promo}")
                skip_reasons.append("promo_override:user_ui")
                return self._detail(w, True, reasons, skip_reasons)
            return self._detail(w, False, reasons, skip_reasons)

        # 3. 进程黑名单
        bl = self._hit_any(exe_name, rules["process_blacklist"])
        if bl:
            reasons.append(f"process_blacklist:{bl}")
            return self._detail(w, True, reasons, skip_reasons)

        # 4. 窗口类名黑名单
        cl = self._hit_any(cls, rules["class_blacklist"])
        if cl:
            reasons.append(f"class_blacklist:{cl}")
            return self._detail(w, True, reasons, skip_reasons)

        # 5. 弹窗形态启发式（三条同时满足）
        topmost = bool(ex & WS_EX_TOPMOST)
        ad_class = any(tok in cls.lower() for tok in ("ad", "popup", "float"))
        c1 = topmost or ad_class

        tool = bool(ex & WS_EX_TOOLWINDOW)
        noact = bool(ex & WS_EX_NOACTIVATE)
        c2 = tool or noact

        in_area = rules["min_area"] <= area <= rules["max_area"]
        title_kw = self._hit_any(title, rules["title_keywords"] + rules["strong_title_keywords"])
        cls_bl = self._hit_any(cls, rules["class_blacklist"])
        c3 = (in_area and title_kw is not None) or (title.strip() == "" and cls_bl is not None)

        if not c1:
            skip_reasons.append("not_popup_form: 非置顶且类名不含 Ad/Popup/Float")
        if not c2:
            skip_reasons.append("not_popup_form: 有任务栏按钮(非 ToolWindow/NoActivate)")
        if not in_area:
            skip_reasons.append(f"area_mismatch:{rw}x{rh}={area}")
        if in_area and title_kw is None and not (title.strip() == "" and cls_bl is not None):
            skip_reasons.append("title_missing: 标题不含推广关键词")

        if c1 and c2 and c3:
            if title_kw:
                reasons.append(f"title_match:{title_kw}")
            if topmost:
                reasons.append("topmost")
            if ad_class:
                reasons.append("ad_class")
            return self._detail(w, True, reasons, skip_reasons)

        return self._detail(w, False, reasons, skip_reasons)

    @staticmethod
    def _detail(w: dict, hit: bool, reasons: list[str], skip_reasons: list[str]) -> dict:
        return {
            "hwnd": w["hwnd"],
            "pid": w["pid"],
            "exe": w["exe"],
            "exe_name": w["exe_name"],
            "title": w["title"],
            "class": w["class"],
            "rect": w["rect"],
            "hit": hit,
            "reasons": reasons,
            "skip_reasons": skip_reasons,
        }

    # ---------- 对外接口 ----------
    def inspect_all(self) -> list[dict]:
        """审计模式：返回所有可见顶层窗口的判定明细（含放过原因）。"""
        return [self._inspect(w) for w in self._enum_windows()]

    def scan(self) -> list[dict]:
        """扫描命中的广告弹窗。"""
        hits: list[dict] = []
        now = time.monotonic()
        for detail in self.inspect_all():
            if detail["hit"]:
                # 防抖：同一窗口短时间被反复隐藏，说明是用户在反复唤出，停手
                rec = self._osc.get(detail["hwnd"])
                if rec and (now - rec[1]) <= _OSC_WINDOW_S and rec[0] >= _OSC_MAX_HIDES:
                    self._trace.event("oscillation_guard", hwnd=detail["hwnd"],
                                      title=detail["title"], hides=rec[0])
                    continue
                hits.append({
                    "hwnd": detail["hwnd"],
                    "pid": detail["pid"],
                    "exe": detail["exe"],
                    "class": detail["class"],
                    "title": detail["title"],
                    "rect": detail["rect"],
                    "reasons": detail["reasons"],
                    "action": self.cfg["action"],
                })
                self._trace.event("hit", hwnd=detail["hwnd"], pid=detail["pid"],
                                  exe=detail["exe_name"], title=detail["title"],
                                  reasons=detail["reasons"], dry_run=self.cfg["dry_run"])
        return hits

    def act(self, hit: dict) -> dict:
        """按 action 隐藏/关闭命中窗口。hide=ShowWindow(SW_HIDE) 可逆；绝不杀进程。"""
        hwnd = hit.get("hwnd")
        how = self.cfg["action"]
        if not user32.IsWindow(hwnd):
            return {"hwnd": hwnd, "done": False, "how": how, "error": "invalid_hwnd"}

        if self.cfg["dry_run"]:
            self._trace.event("dry_run_skip", hwnd=hwnd, title=hit.get("title"),
                              reasons=hit.get("reasons"))
            return {"hwnd": hwnd, "done": False, "how": how, "skipped": "dry_run"}

        done = False
        if how == "hide":
            user32.ShowWindow(hwnd, SW_HIDE)
            done = bool(user32.IsWindow(hwnd)) and not bool(user32.IsWindowVisible(hwnd))
        else:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            done = not bool(user32.IsWindowVisible(hwnd))

        self._trace.event("act", hwnd=hwnd, how=how, done=done, title=hit.get("title"))
        if done:
            rec = self._osc.get(hwnd)
            now = time.monotonic()
            if rec is None or (now - rec[1]) > _OSC_WINDOW_S:
                self._osc[hwnd] = [1, now]
            else:
                rec[0] += 1
        return {"hwnd": hwnd, "done": done, "how": how}

    def run(self, seconds: float | None = None, stop_event: threading.Event | None = None) -> dict:
        """轮询主循环：到点或 stop_event 置位后干净退出，返回统计。"""
        deadline = None if seconds is None else time.monotonic() + seconds
        rounds = 0
        hits = 0
        actions = 0
        poll_s = max(self.cfg.get("poll_ms", 400), 50) / 1000.0

        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if deadline is not None and time.monotonic() >= deadline:
                break

            found = self.scan()
            rounds += 1
            for hit in found:
                hits += 1
                res = self.act(hit)
                if res.get("done"):
                    actions += 1

            try:
                self._check_fingerprints()
            except Exception as e:  # 指纹检查异常不得拖垮主循环
                self._trace.event("fingerprint_check_error",
                                  error=f"{type(e).__name__}: {e}")

            if seconds is None and stop_event is None:
                break  # 单轮模式：扫一次就回

            if stop_event is not None:
                stop_event.wait(poll_s)
            else:
                time.sleep(poll_s)

            if deadline is not None and time.monotonic() >= deadline:
                break

        self._stats = {"rounds": rounds, "hits": hits, "actions": actions}
        return dict(self._stats)

    def stats(self) -> dict:
        return dict(self._stats)

