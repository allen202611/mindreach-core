# -*- coding: utf-8 -*-
"""无人值守应答器：把桌面上的弹窗按策略点掉/放行，客户不需要动手。

职责边界（与用户要求一致）
--------------------------
* 客户机器上同时在跑剪辑、上传、别的 Agent，它们的弹窗分两类：
  - "要不要继续/允许/登录" 这类确认框：属于可信软件时，帮他点"允许/继续"；
  - 流氓推广弹窗：关掉；同一个反复复现到阈值再结束进程。
* 判定一律走 dp.policy（同一份知识库、同一条审计链），本模块只负责"看窗口 + 动手"。
* 三档模式：
  monitor     只判定不动作（默认安全档，台账仍然记）
  kb          按知识库动作（客户默认档）
  aggressive  未知也关（**默认不开放**：未知即动作会把客户自己的正经弹窗关掉，
              设置页里这一档置灰，只留 CLI 给排障用）
* 动作只有四种：leave / close / kill / click_allow。没有"删文件、改注册表、改设置"。

为什么要单独一个循环而不是塞进 adshield
--------------------------------------
adshield 的动作只有 hide（移出屏幕），且判定是进程名字符串包含；客户要的是
"关掉/结束进程/帮他点允许"，还要能回滚与解释。混在一起会让 0.7.x 已经验过的
广告盾行为漂移，所以新行为单独一层，判定与审计共用 policy。
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path

from .util import CONFIG_PATH, Trace, envelope, load_config
from . import policy

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x8
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
WM_CLOSE = 0x0010

MODE_MONITOR = "monitor"
MODE_KB = "kb"
MODE_AGGRESSIVE = "aggressive"
MODES = (MODE_MONITOR, MODE_KB, MODE_AGGRESSIVE)


def _write_consent(patch: dict) -> dict:
    """原子改 config.json 的 consent 段（设置页与守护共用；守护每轮重读）。"""
    path = CONFIG_PATH
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as e:
        return {"ok": False, "code": "BAD_CONFIG", "msg": str(e)}
    consent_cfg = cfg.setdefault("consent", {})
    consent_cfg.update(patch)
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        import os as _os
        _os.replace(tmp, path)
    except Exception as e:
        return {"ok": False, "code": "WRITE_FAIL", "msg": str(e)}
    policy.audit("config", "CONSENT", patch)
    return {"ok": True, **patch}


def _exe_of(pid: int) -> str:
    if not pid:
        return ""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        sz = wt.DWORD(520)
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)) else ""
    finally:
        kernel32.CloseHandle(h)


def _has_edit_field(hwnd: int) -> bool | None:
    """窗口里是否有输入控件（Edit/RichEdit/TextBox/PasswordBox）。

    枚举成功返回 True/False；枚举失败返回 None（不确定）。上层护栏必须把
    None 当作"有输入框"处理：宁可晚一轮，也不打断正在打字的用户。
    """
    found = {"hit": False}
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(child, _l):
        try:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(child, buf, 256)
            cls = buf.value.lower()
            if any(t in cls for t in ("edit", "richedit", "textbox", "passwordbox",
                                      "combobox", "spinedit")):
                found["hit"] = True
                return False
        except Exception:
            pass
        return True

    try:
        user32.EnumChildWindows(hwnd, WNDENUMPROC(_cb), 0)
    except Exception:
        return None
    return bool(found["hit"])


def enum_windows() -> list[dict]:
    """枚举可见顶层窗口，带前台标记与输入控件探测（只在疑似对话框上探）。"""
    out: list[dict] = []
    fg = user32.GetForegroundWindow()
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _l):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            tbuf = ctypes.create_unicode_buffer(512)
            cbuf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, tbuf, 512)
            user32.GetClassNameW(hwnd, cbuf, 256)
            rc = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = _exe_of(pid.value)
            out.append({
                "hwnd": hwnd, "pid": pid.value, "exe": exe,
                "exe_name": (Path(exe.replace("\\", "/")).name.lower() if exe else ""),
                "title": tbuf.value, "class": cbuf.value,
                "exstyle": user32.GetWindowLongW(hwnd, GWL_EXSTYLE),
                "rect": [rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top],
                "foreground": hwnd == fg,
            })
        except Exception:
            pass
        return True

    user32.EnumWindows(EnumProc(_cb), 0)
    return out


def describe(hwnd: int) -> dict | None:
    """单个 hwnd -> 窗口特征字典（事件驱动路径用；窗口已消失返回 None）。"""
    hwnd = int(hwnd or 0)
    if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return None
    tbuf = ctypes.create_unicode_buffer(512)
    cbuf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, tbuf, 512)
    user32.GetClassNameW(hwnd, cbuf, 256)
    rc = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rc))
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = _exe_of(pid.value)
    return {
        "hwnd": hwnd, "pid": pid.value, "exe": exe,
        "exe_name": (Path(exe.replace("\\", "/")).name.lower() if exe else ""),
        "title": tbuf.value, "class": cbuf.value,
        "exstyle": user32.GetWindowLongW(hwnd, GWL_EXSTYLE),
        "rect": [rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top],
        "foreground": hwnd == user32.GetForegroundWindow(),
    }


def window_count_of_pid(pid: int) -> int:
    """该进程当前有几个可见顶层窗口（>1 说明是宿主程序，杀它会带走用户的东西）。"""
    n = 0
    for w in enum_windows():
        if w["pid"] == pid:
            n += 1
    return n


def list_buttons(hwnd: int) -> list[dict]:
    """UIA 取一个窗口里的按钮（name/aid/rect）。取不到返回空列表，不猜。"""
    try:
        from . import uia_bridge
        r = uia_bridge.uia_batch([{"cmd": "snapshot", "hwnd": int(hwnd),
                                   "depth": 6, "max": 400}], timeout=15)
    except Exception:
        return []
    if not isinstance(r, dict) or not r.get("ok", True):
        return []
    nodes = []
    for item in r.get("results") or []:
        if isinstance(item, dict) and item.get("cmd") == "snapshot" and item.get("ok"):
            nodes = (item.get("data") or {}).get("nodes") or []
    out = []
    for n in nodes:
        ctype = str(n.get("type") or n.get("control_type") or "").lower()
        name = str(n.get("name") or "").strip()
        if "button" in ctype and name:
            out.append({"name": name, "aid": n.get("aid"), "rect": n.get("rect")})
    return out


class ConsentGuard:
    def __init__(self, cfg: dict | None = None, trace: Trace | None = None):
        cfg = cfg or load_config()
        self.cfg = cfg
        self.pcfg = dict(cfg.get("consent") or {})
        self.pcfg.setdefault("mode", MODE_KB)
        self.pcfg.setdefault("poll_ms", 700)
        self.pcfg.setdefault("allow_click", True)
        self.pcfg.setdefault("click_window_s", 300)
        self.pcfg.setdefault("max_actions_per_hour", 6)
        self._trace = trace or Trace("consent")
        self._kb = policy.load_kb()
        self._kb_fp = policy.kb_fingerprint()
        self._clicks: dict[int, float] = {}
        self._btn_cache: dict[int, tuple] = {}
        self._hourly: dict[str, list[float]] = {}
        self._stats = {"rounds": 0, "denied": 0, "closed": 0, "killed": 0,
                       "clicked": 0, "unknown": 0, "skipped_guard": 0}
        self.perception = "poll"
        from . import budget as _budget
        self.budget = _budget.load(cfg)
        self.metrics = _budget.Metrics()
        self.rate = _budget.RateGate(
            per_min=int(self.budget["events_per_min"]),
            burst=int(self.budget["burst_per_s"]),
            cool_s=float(self.budget["backpressure_s"]))
        self.esc = _budget.EscalationGate(
            cooldown_s=float(self.budget["esc_cooldown_s"]),
            per_exe=int(self.budget["esc_per_exe"]),
            exe_window_s=float(self.budget["esc_exe_window_s"]))
        self._need_reconcile = False

    # ---------- 知识库热更新 ----------
    def reload(self) -> None:
        """每轮重读 config.json 的 consent 段：设置页改档位/暂停不必重启守护。"""
        try:
            c = dict((load_config().get("consent") or {}))
            for k, v in c.items():
                self.pcfg[k] = v
        except Exception:
            pass

    def effective_mode(self) -> str:
        """暂停窗口内一律 monitor；到点自动恢复原档位并清掉暂停标记。"""
        try:
            until = float(self.pcfg.get("pause_until") or 0)
        except Exception:
            until = 0.0
        if until and time.time() < until:
            return MODE_MONITOR
        if until and time.time() >= until:
            self.resume()
        return str(self.pcfg.get("mode") or MODE_KB).lower()

    def pause(self, minutes: float = 30.0) -> dict:
        return _write_consent({"pause_until": round(time.time() + max(1.0, minutes) * 60, 3),
                               "resume_mode": self.effective_mode()})

    def resume(self) -> dict:
        return _write_consent({"pause_until": 0})

    def _refresh_kb(self) -> None:
        fp = policy.kb_fingerprint()
        if fp != self._kb_fp:
            self._kb = policy.load_kb()
            self._kb_fp = fp
            self._trace.event("kb.reload", version=self._kb.get("kb_version"))

    # ---------- 候选预筛 ----------
    def _cheap_candidate(self, w: dict) -> bool:
        """不开 PowerShell 就能排除的窗口先排掉，避免每轮把 50 个进程的签名都算一遍。"""
        try:
            r = w.get("rect") or [0, 0, 0, 0]
            area = int(r[2]) * int(r[3])
        except Exception:
            area = 0
        if area < 5000 or area > 2000000:
            return False
        ex = int(w.get("exstyle") or 0)
        if ex & (WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE):
            return True
        title = str(w.get("title") or "")
        legacy = (self._kb.get("defaults") or {}).get("legacy_title_keywords") or []
        if title and any(str(k) in title for k in legacy):
            return True
        return False

    def _buttons_cached(self, hwnd: int) -> list[dict]:
        """UIA 取按钮，按窗口缓存 30s：一轮里不重复起 aiuia 进程。"""
        rec = self._btn_cache.get(hwnd)
        now = time.time()
        if rec and now - rec[0] < 30.0:
            return rec[1]
        btns = list_buttons(hwnd)
        self._btn_cache[hwnd] = (now, btns)
        if len(self._btn_cache) > 200:
            self._btn_cache.clear()
        return btns

    # ---------- 单窗口处理（分级） ----------
    def handle(self, w: dict, act: bool = True) -> dict:
        """L1 只取窗口元数据判定；只有"不确定"才升到 L2 取签名/版本资源。

        资源口径见 dp/budget.py：L1 硬超时 300ms，L2 硬超时 1500ms，超时一律降级
        成 unknown（只记录不动作），绝不让一个窗口把循环卡住。
        """
        from . import budget as _budget
        mode = self.effective_mode()
        if not self.rate.allow(1):
            return {"hwnd": w.get("hwnd"), "state": "backpressure", "action": "leave"}
        cheap = dict(w)
        if self._cheap_candidate(cheap) and self.pcfg.get("allow_click"):
            btns = self._buttons_cached(cheap["hwnd"])
            if btns:
                cheap = {**cheap, "buttons": [x["name"] for x in btns]}
        if cheap.get("foreground") or self._looks_like_dialog(cheap):
            cheap = {**cheap, "has_edit_field": _has_edit_field(cheap["hwnd"])}

        with _budget.Timer(self.budget["l1_ms_hard"], "l1") as t1:
            f = policy.features(cheap, with_signer=False)
            v = policy.decide(f, policy.NS_WINDOW, kb=self._kb)
        self.metrics.add("l1", t1.elapsed_ms)
        self.metrics.events += 1
        if t1.over:
            self.metrics.timeouts += 1
            self._trace.event("l1_timeout", hwnd=w.get("hwnd"), ms=t1.elapsed_ms)
            return {"hwnd": w.get("hwnd"), "state": policy.STATE_UNKNOWN,
                    "action": "leave", "reason": "l1_timeout"}

        # L2：只有在 L1 拿不准、且这是候选弹窗、且没超过升级冷却时，才去取签名
        if v["state"] == policy.STATE_UNKNOWN and self._cheap_candidate(cheap) \
                and self.esc.allow(int(cheap.get("hwnd") or 0), str(cheap.get("exe") or "")):
            with _budget.Timer(self.budget["l2_ms_hard"], "l2") as t2:
                f2 = policy.features(cheap, with_signer=True)
                v2 = policy.decide(f2, policy.NS_WINDOW, kb=self._kb)
            self.metrics.add("l2", t2.elapsed_ms)
            self.metrics.escalations += 1
            if t2.over:
                self.metrics.timeouts += 1
                self._trace.event("l2_timeout", hwnd=cheap.get("hwnd"), ms=t2.elapsed_ms)
                policy.push_pending(f, v)
                return {"hwnd": w.get("hwnd"), "state": policy.STATE_UNKNOWN,
                        "action": "leave", "reason": "l2_timeout"}
            if v2["state"] != policy.STATE_UNKNOWN:
                f, v = f2, v2

        if v["state"] == policy.STATE_ALLOW and str(v.get("action")) == policy.ACTION_CLICK_ALLOW:
            if not act or mode == MODE_MONITOR:
                return {"hwnd": w.get("hwnd"), "state": v["state"], "action": "would_click",
                        "verdict": v}
            return self._click(cheap, v)
        if v["state"] == policy.STATE_DENY:
            self._stats["denied"] += 1
            if not act or mode == MODE_MONITOR:
                return {"hwnd": w.get("hwnd"), "state": v["state"],
                        "action": "would_" + str(v["action"]), "verdict": v}
            return self._act_on(cheap, f, v)
        if v["state"] == policy.STATE_UNKNOWN:
            self._stats["unknown"] += 1
            if mode == MODE_AGGRESSIVE and act and self._cheap_candidate(cheap):
                return self._act_on(cheap, f, {**v, "action": policy.ACTION_CLOSE,
                                               "entry_id": None})
            policy.push_pending(f, v)
            return {"hwnd": w.get("hwnd"), "state": v["state"], "action": "leave",
                    "verdict": v}
        if v.get("priority") == 1:
            self._stats["skipped_guard"] += 1
        return {"hwnd": w.get("hwnd"), "state": v["state"], "action": "leave", "verdict": v}

    @staticmethod
    def _looks_like_dialog(w: dict) -> bool:
        ex = int(w.get("exstyle") or 0)
        return bool(ex & 0x00000001) or str(w.get("class") or "").lower() in ("#32770",)

    def _act_on(self, w: dict, f: dict, v: dict) -> dict:
        action = str(v.get("action") or policy.ACTION_CLOSE)
        key = policy.strike_key(v.get("entry_id"), f)
        strikes = policy.note_strike(key, float((self._kb.get("defaults") or {})
                                                .get("strike_window_s") or 600))
        need = int(v.get("strikes_needed") or (self._kb.get("defaults") or {})
                   .get("strikes_to_kill") or 3)
        # 每小时动作上限（同一个键），防止对同一个窗口死磕
        now = time.time()
        hist = [t for t in self._hourly.get(key, []) if now - t < 3600]
        cap = int(self.pcfg.get("max_actions_per_hour") or 6)
        if len(hist) >= cap:
            self._trace.event("rate_limited", hwnd=w["hwnd"], key=key, hits=len(hist))
            return {"hwnd": w["hwnd"], "state": v["state"], "action": "rate_limited",
                    "verdict": v}

        how = action
        if action == policy.ACTION_KILL and strikes < need:
            how = policy.ACTION_CLOSE
        if how == policy.ACTION_KILL:
            ok, why = policy.can_kill(f)
            if not ok:
                how = policy.ACTION_CLOSE
                self._trace.event("kill_refused", hwnd=w["hwnd"], reason=why)
            elif window_count_of_pid(int(w.get("pid") or 0)) > 1:
                # 还有别的可见窗口 = 宿主程序，杀它会把用户正在用的东西一起带走
                how = policy.ACTION_CLOSE
                self._trace.event("kill_refused", hwnd=w["hwnd"], reason="host_process")

        done, detail = self._do(w, how)
        hist.append(now)
        self._hourly[key] = hist
        rec = policy.record_action(f, v, done, how, extra=detail)
        if done and how == policy.ACTION_CLOSE:
            self._stats["closed"] += 1
        elif done and how == policy.ACTION_KILL:
            self._stats["killed"] += 1
        self._trace.event("act", hwnd=w["hwnd"], exe=w.get("exe_name"),
                          entry=v.get("entry_id"), how=how, done=done,
                          strikes=strikes, need=need, action_id=rec.get("id"))
        return {"hwnd": w["hwnd"], "state": v["state"], "action": how, "done": done,
                "strikes": strikes, "action_id": rec.get("id"), "verdict": v}

    def _do(self, w: dict, how: str) -> tuple[bool, dict]:
        hwnd = int(w["hwnd"])
        if not user32.IsWindow(hwnd):
            return False, {"error": "invalid_hwnd"}
        if how == policy.ACTION_KILL:
            try:
                import psutil
                p = psutil.Process(int(w.get("pid") or 0))
                cmdline = p.cmdline()
                cwd = ""
                try:
                    cwd = p.cwd()
                except Exception:
                    pass
                p.terminate()
                try:
                    p.wait(timeout=2.0)
                except Exception:
                    p.kill()
                return True, {"args": cmdline[1:] if len(cmdline) > 1 else [], "cwd": cwd}
            except Exception as e:
                return False, {"error": f"{type(e).__name__}: {e}"}
        if how == "hide":
            user32.ShowWindow(hwnd, SW_HIDE)
            return (not user32.IsWindowVisible(hwnd)), {"via": "hide"}
        # close：先礼后兵，WM_CLOSE 无效就隐藏（可逆），永不杀进程
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        for _ in range(10):
            if not user32.IsWindowVisible(hwnd):
                return True, {"via": "wm_close"}
            time.sleep(0.05)
        user32.ShowWindow(hwnd, SW_HIDE)
        if not user32.IsWindowVisible(hwnd):
            return True, {"via": "hide_after_close_timeout"}
        return False, {"error": "still_visible"}

    def _click(self, w: dict, v: dict) -> dict:
        hwnd = int(w["hwnd"])
        title = str(w.get("title") or "")
        if any(k in title for k in policy.DENY_CLICK_KEYWORDS):
            return {"hwnd": hwnd, "action": "leave", "reason": "destructive_title"}
        if not policy.features(w, with_signer=True).get("signed"):
            return {"hwnd": hwnd, "action": "leave", "reason": "unsigned_click_refused"}
        last = self._clicks.get(hwnd, 0.0)
        if time.time() - last < float(self.pcfg.get("click_window_s") or 300):
            return {"hwnd": hwnd, "action": "leave", "reason": "click_cooldown"}
        buttons = self._buttons_cached(hwnd)
        pick = None
        for b in buttons:
            name = str(b.get("name") or "").strip()
            if any(t == name or t in name for t in policy.ALLOW_BUTTON_TEXTS):
                pick = b
                break
        if not pick:
            return {"hwnd": hwnd, "action": "leave", "reason": "no_allow_button"}
        try:
            from . import uia_bridge
            r = uia_bridge.uia_batch([{"cmd": "act", "hwnd": hwnd, "name": pick["name"],
                                       "op": "invoke"}], timeout=15)
        except Exception as e:
            return {"hwnd": hwnd, "action": "leave", "reason": f"click_error:{e}"}
        ok = bool(isinstance(r, dict) and r.get("ok", True) and
                  all(x.get("ok") for x in (r.get("results") or []) if isinstance(x, dict)))
        self._clicks[hwnd] = time.time()
        f = policy.features(w)
        policy.record_action(f, v, ok, policy.ACTION_CLICK_ALLOW,
                             extra={"args": [], "cwd": ""})
        if ok:
            self._stats["clicked"] += 1
        self._trace.event("click_allow", hwnd=hwnd, title=title, button=pick["name"], ok=ok)
        return {"hwnd": hwnd, "state": v["state"], "action": policy.ACTION_CLICK_ALLOW,
                "done": ok, "button": pick["name"]}

    # ---------- 扫描 / 循环 ----------
    def scan(self, act: bool = True) -> list[dict]:
        self.metrics.scans += 1
        out = []
        for w in enum_windows():
            try:
                if not str(w.get("exe") or ""):
                    continue
                r = self.handle(w, act=act)
                if r.get("state") != policy.STATE_ALLOW or r.get("action") != "leave":
                    out.append(r)
            except Exception as e:
                self._trace.event("handle_error", hwnd=w.get("hwnd"),
                                  err=f"{type(e).__name__}: {e}")
        return out

    def run(self, seconds: float | None = None,
            stop_event: threading.Event | None = None,
            evented: bool = True, idle_only: bool = False) -> dict:
        """主循环：**纯事件驱动**。空闲时进程睡在事件队列上，零轮询、零窗口枚举。

        分工：
          * 钩子可用：阻塞等事件 → 只处理事件里的 hwnd；收到"前台切换"事件时顺带做
            一次可见窗口对账（事件驱动，不是定时器），用来兜住钩子掉线与开机前
            就已经存在的弹窗。
          * 钩子不可用（服务会话/权限/系统版本不支持）：退回轮询，并把 perception
            标成 poll，设置页显示"已降级"——这是缺陷状态，不是正常态。
        """
        deadline = None if seconds is None else time.monotonic() + seconds
        poll = max(int(self.pcfg.get("poll_ms") or 700), 200) / 1000.0
        _hb_write(state="running")
        _last_hb = time.monotonic()

        watcher = None
        if evented and stop_event is not None and not idle_only:
            try:
                from . import watch as _watch
                watcher = _watch.WinEventWatcher()
                st = watcher.start()
                self._trace.event("watch.start", **st)
                if not st.get("ok"):
                    watcher = None
            except Exception as e:
                self._trace.event("watch.start_failed", err=f"{type(e).__name__}: {e}")
                watcher = None
        self.perception = "event" if watcher else "poll"
        if watcher is None and not idle_only:
            self._trace.event("poll_fallback", reason="event_hooks_unavailable")

        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if time.monotonic() - _last_hb >= 5.0:      # 心跳节流，别每轮都写盘
                    _last_hb = time.monotonic()
                    _hb_write(state="running", perception=self.perception,
                              rounds=self._stats.get("rounds"))
                if watcher is not None and watcher.healthy():
                    evs = watcher.take(timeout=None)   # 无事件就一直睡，CPU 为 0
                    if not evs:
                        continue
                    self.reload()
                    self._refresh_kb()
                    for ev in evs:
                        w = describe(ev["hwnd"])
                        if not w or not w.get("exe"):
                            continue
                        try:
                            self.handle(w, act=True)
                            self._stats["rounds"] += 1
                        except Exception as e:
                            self._trace.event("handle_error", hwnd=ev.get("hwnd"),
                                              err=f"{type(e).__name__}: {e}")
                    if any(e.get("event") == 0x0003 for e in evs):   # 前台切换 = 对账节拍
                        self.scan(act=True)
                        self.metrics.reconciles += 1
                else:
                    if idle_only:
                        time.sleep(min(0.5, max(0.05, poll)))
                        continue
                    self.reload()
                    self._refresh_kb()
                    self.scan(act=True)
                    self._stats["rounds"] += 1
                    if seconds is None and stop_event is None:
                        break
                    time.sleep(poll)
                if seconds is None and stop_event is None:
                    break
        finally:
            _hb_write(state="stopped", perception=self.perception)
            if watcher is not None:
                try:
                    self._trace.event("watch.stats", **watcher.stats())
                    watcher.stop()
                except Exception:
                    pass
        return {**dict(self._stats), "perception": self.perception}

    def stats(self) -> dict:
        return {**self._stats, "mode": self.pcfg.get("mode"),
                "perception": self.perception,
                "metrics": self.metrics.stats(),
                "rate": self.rate.stats(), "esc": self.esc.stats(),
                "kb_version": self._kb.get("kb_version")}


# ---------------------------------------------------------------- 状态 / CLI
def _hb_path() -> Path:
    from .util import DATA
    return Path(DATA) / "consent" / "guard.json"


def _hb_write(**kw) -> None:
    """值守进程心跳：每轮写一次 pid + 时间戳，异常退出也会留最后一条。"""
    import json
    try:
        p = _hb_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {"pid": os.getpid(), "epoch": round(time.time(), 3), **kw}
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _hb_read() -> dict:
    import json
    try:
        p = _hb_path()
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guard_state(fresh_s: float = 30.0) -> dict:
    """在跑 = 心跳在 30 秒内（进程被强杀时靠超时自然判死）。"""
    hb = _hb_read()
    if not hb:
        return {"running": False, "pid": None, "age_s": None}
    age = round(time.time() - float(hb.get("epoch") or 0), 1)
    alive = age <= fresh_s and str(hb.get("state") or "") != "stopped"
    return {"running": alive, "pid": hb.get("pid"), "age_s": age,
            "perception": hb.get("perception"), "state": hb.get("state")}


def status(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    p = policy.status(cfg)
    ccfg = dict(cfg.get("consent") or {})
    until = float(ccfg.get("pause_until") or 0)
    paused = bool(until and time.time() < until)
    return {"mode": ccfg.get("mode") or MODE_KB,
            "effective_mode": MODE_MONITOR if paused else (ccfg.get("mode") or MODE_KB),
            "paused": paused, "pause_left_s": round(max(0.0, until - time.time()), 1) if paused else 0,
            "poll_ms": ccfg.get("poll_ms"), "allow_click": ccfg.get("allow_click"),
            "kb": {"version": p["kb_version"], "entries": p["entries"],
                   "trusted": p["trusted_publishers"]},
            "today": p["today"], "pending": p["pending"], "audit": p["audit"],
            "guard": guard_state()}


def set_mode(mode: str) -> dict:
    """改运行档位（写 config.json，守护下一轮读到即可生效）。"""
    mode = str(mode or "").lower()
    if mode not in MODES:
        return {"ok": False, "code": "BAD_MODE", "msg": f"可选 {MODES}"}
    r = _write_consent({"mode": mode, "pause_until": 0})
    return {"ok": bool(r.get("ok")), "mode": mode, **({"msg": r.get("msg")} if not r.get("ok") else {})}


def cli(argv: list[str]) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp consent", add_help=True)
    p.add_argument("action", choices=["status", "run", "once", "mode", "inspect",
                                      "selftest", "pause", "resume", "budget"])
    p.add_argument("--seconds", type=float, default=None)
    p.add_argument("--mode", default="")
    p.add_argument("--minutes", type=float, default=30.0)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("consent", ok=False, code="BAD_ARGS")
    if a.action == "status":
        return envelope("consent.status", status())
    if a.action == "pause":
        r = _write_consent({"pause_until": round(time.time() + a.minutes * 60, 3),
                            "resume_mode": str((load_config().get("consent") or {})
                                               .get("mode") or MODE_KB)})
        return envelope("consent.pause", r, ok=bool(r.get("ok")))
    if a.action == "resume":
        r = _write_consent({"pause_until": 0})
        return envelope("consent.resume", r, ok=bool(r.get("ok")))
    if a.action == "budget":
        from . import budget as _budget
        r = _budget.measure(float(a.seconds or 60.0))
        return envelope("consent.budget", r, ok=bool(r.get("ok")))
    if a.action == "mode":
        r = set_mode(a.mode)
        return envelope("consent.mode", r, ok=bool(r.get("ok")))
    if a.action == "inspect":
        g = ConsentGuard()
        rows = g.scan(act=False)
        return envelope("consent.inspect", {"count": len(rows), "rows": rows,
                                            "stats": g.stats()})
    if a.action in ("run", "once"):
        g = ConsentGuard()
        if a.action == "once":
            st = g.run(seconds=0.0)
        else:
            # 常驻值守 + 单实例：已经有一个在跑就不要再起第二个（会重复清窗）
            gd = guard_state()
            if gd.get("running"):
                return envelope("consent.run", {"stats": {}, "skipped": "already_running",
                                                "guard": gd})
            # 必须带 stop_event，否则 run() 跑一轮就 break（旧 bug）
            st = g.run(seconds=a.seconds, stop_event=threading.Event(), evented=True)
        return envelope("consent.run", {"stats": st})
    if a.action == "selftest":
        r = selftest()
        return envelope("consent.selftest", r, ok=bool(r.get("ok")))
    return envelope("consent", ok=False, code="BAD_OP")


# ---------------------------------------------------------------- 自检
def selftest() -> dict:
    """不动作的自检：只验证枚举/特征/判定链路能跑通，模式为 monitor 时不点任何东西。"""
    g = ConsentGuard(cfg={**load_config(), "consent": {"mode": MODE_MONITOR}})
    wins = enum_windows()
    rows = g.scan(act=False)
    states = {}
    for r in rows:
        st = str((r.get("verdict") or {}).get("state") or r.get("state"))
        states[st] = states.get(st, 0) + 1
    return {"ok": bool(wins), "windows": len(wins), "judged": len(rows),
            "states": states, "mode": MODE_MONITOR, "stats": g.stats()}


if __name__ == "__main__":
    # 关键：`-m dp.consent run` 必须真的去跑值守，不能一律当自检。
    # （2026-12-23 真机查到的问题：设置页「只开值守」拉起的进程做完自检就退出，
    #   于是第 3 步永远显示"未在跑"。）
    import sys as _sys
    if len(_sys.argv) > 1:
        print(json.dumps(cli(_sys.argv[1:]), ensure_ascii=False, indent=2))
    else:
        r = selftest()
        print(json.dumps(r, ensure_ascii=False, indent=2))
