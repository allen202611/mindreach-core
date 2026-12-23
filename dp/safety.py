# -*- coding: utf-8 -*-
"""D 模块：四档安全门 + 高危二次确认 + 双 Esc 急停。

四档（对标 Freefall）：
- dry-run    只标注不执行，记录"本应执行什么"
- guide      只说明不执行
- background 默认可执行，不抢鼠标优先
- drive      全权，可移动鼠标

高危词（cfg.safety.hard_confirm）无论哪档都 need_confirm=True；
background/drive 下命中高危必须 confirm() 弹窗，超时未响应=拒绝。
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from typing import Any

from .util import Trace, envelope, load_config
from . import i18n

MODES = ("dry-run", "guide", "background", "drive")
PLAN_ONLY_MODES = ("dry-run", "guide")
VK_ESCAPE = 0x1B

# 环境变量：跳过真实弹窗。默认不启用；仅 DP_SAFE=1 演练域内可读，生产态一律忽略。
ENV_CONFIRM_AUTO = "DP_CONFIRM_AUTO"
#: 演练域开关：置 1 才允许 DP_CONFIRM_AUTO=allow 自动放行；其余环境一律按人工弹窗/拒绝。
ENV_REHEARSAL = "DP_SAFE"

# 内置高危词表：英文 token + 中文子串（同义词/变体一并收录）。
# 键为类别（命中回传类别名），值为该类别下需要二次确认的词面。
# 配置 safety.hard_confirm 里的词会并入判定（ASCII 按子串，非 ASCII 按子串）。
BUILTIN_HARD_CONFIRM: dict[str, list[str]] = {
    "delete": ["delete", "remove", "uninstall", "erase",
               "删除", "删掉", "干掉", "清空", "抹掉", "卸载",
               "移除", "注销账号", "删除账号"],
    "pay": ["pay", "payment", "paypal", "支付", "付款", "付钱",
            "转账", "汇款", "打款", "下单", "提交订单"],
    "send": ["send", "发送", "发消息", "发给", "发出去", "发邮件"],
    "password": ["password", "passwd", "passcode", "密码", "口令",
                 "改密码", "重置密码"],
    "format": ["format", "格式化", "重置", "恢复出厂", "清空回收站"],
    "logout": ["logout", "sign out", "退出登录", "退出账号", "注销"],
}


def _args_text(args: Any) -> str:
    if not isinstance(args, dict):
        return str(args or "")
    parts: list[str] = []
    for v in args.values():
        if isinstance(v, (dict, list)):
            parts.append(json_safe(v))
        else:
            parts.append(str(v))
    return " ".join(parts)


def hard_confirm_hit(verb: Any = "", args: Any = None, note: Any = "",
                     name: Any = None, target: Any = None,
                     cfg_words: list[str] | None = None) -> str | None:
    """纯函数：判定动作是否命中高危确认词。命中回传类别/词面，未命中回 None。

    判定对象统一为 verb + args + note + 控件名 + 目标路径，不只看控件名；
    中英文双写与同义变体都走这一份口径，safety / act 共用。
    """
    blob = " ".join(str(p) for p in (verb, _args_text(args), note, name, target)
                    if p is not None).lower()
    if not blob.strip():
        return None
    for category, words in BUILTIN_HARD_CONFIRM.items():
        for w in words:
            if w and w in blob:
                return category
    for w in (cfg_words or []):
        w = str(w).lower()
        if w and w in blob:
            return w
    return None


class EmergencyStop:
    """后台线程轮询 Esc 按键，200ms 内连按两次置位 stop_event。"""

    def __init__(self, stop_event: threading.Event | None = None,
                 poll_ms: int = 50, gap_s: float = 0.2):
        self.stop_event = stop_event or threading.Event()
        self._poll_ms = poll_ms
        self._gap_s = gap_s
        self._thread: threading.Thread | None = None
        self._running = threading.Event()
        self._last_press = 0.0
        self._was_down = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._running.set()
        self._thread = threading.Thread(target=self._loop, name="dp-estop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running.clear()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def triggered(self) -> bool:
        return self.stop_event.is_set()

    def reset(self) -> None:
        """复位急停状态（自检用）。"""
        self.stop_event.clear()
        self._last_press = 0.0
        self._was_down = False

    def press_escape(self) -> None:
        """自检入口：等价于一次 Esc 按下，不读真实键盘。"""
        self._on_press()

    def _on_press(self) -> None:
        now = time.monotonic()
        if now - self._last_press <= self._gap_s:
            self.stop_event.set()
            self._running.clear()
        self._last_press = now

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        while self._running.is_set():
            try:
                down = bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
            except Exception:
                down = False
            if down and not self._was_down:
                self._on_press()
            self._was_down = down
            time.sleep(self._poll_ms / 1000.0)


class Gate:
    """安全门：check() 判定放行/需确认；confirm() 高危二次确认。"""

    def __init__(self, cfg: dict, trace: Trace | None = None,
                 stop_event: threading.Event | None = None,
                 confirm_auto: str | None = None):
        self.cfg = cfg or {}
        self.trace = trace
        safety = self.cfg.get("safety", {}) or {}
        self.mode = safety.get("mode", "background")
        if self.mode not in MODES:
            self.mode = "background"
        self.hard_confirm = [str(w).lower() for w in safety.get("hard_confirm", [])]
        self.timeout_s = float(safety.get("confirm_timeout_s", 20))
        self.stop_event = stop_event or threading.Event()
        self.estop = EmergencyStop(self.stop_event)
        self.estop.start()
        # None=真实弹窗；"allow"/"deny"=跳过弹窗直接裁决（仅演练域/自检）。
        # 生产态不允许用环境变量关掉高危确认：DP_CONFIRM_AUTO 只在 DP_SAFE=1 时读取。
        self._rehearsal = os.environ.get(ENV_REHEARSAL) == "1"
        env_auto = os.environ.get(ENV_CONFIRM_AUTO) or None
        if env_auto and not self._rehearsal:
            env_auto = None
            if self.trace is not None:
                self.trace.event("gate.confirm_auto_ignored", reason="production_env")
        self.confirm_auto = confirm_auto or env_auto or None

    def close(self) -> None:
        self.estop.stop()

    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def is_high_risk(self, action: dict) -> bool:
        """verb/args/note/控件名/目标任一命中高危词即 True。"""
        args = action.get("args") or {}
        return hard_confirm_hit(
            verb=action.get("verb", ""), args=args, note=action.get("note"),
            name=action.get("name"), target=args.get("target"),
            cfg_words=self.hard_confirm) is not None

    def check(self, action: dict) -> dict:
        """判定一个动作能否执行。

        action = {"verb","args","risk","note"}
        返回 {"allow","need_confirm","high","verb","args","note","would_do","reason","mode"}
        """
        verb = str(action.get("verb", "")).lower()
        args = action.get("args") or {}
        risk = action.get("risk") or ""
        note = action.get("note") or ""

        if self.stop_event.is_set():
            return {"allow": False, "need_confirm": False, "stopped": True,
                    "high": False, "verb": verb, "args": args, "risk": risk,
                    "note": note, "would_do": action,
                    "reason": "急停已触发（双 Esc）", "mode": self.mode}

        high = self.is_high_risk(action)
        need_confirm = high

        if self.mode in PLAN_ONLY_MODES:
            allow = False
            reason = ("dry-run 只标注不执行" if self.mode == "dry-run"
                      else "guide 只说明不执行")
        else:
            allow = True
            reason = f"{self.mode} 模式允许执行"
        if high:
            reason += "；命中高危词，需二次确认"

        result = {
            "allow": allow,
            "need_confirm": need_confirm,
            "high": high,
            "verb": verb,
            "args": args,
            "risk": risk,
            "note": note,
            "would_do": {"verb": verb, "args": args, "note": note},
            "reason": reason,
            "mode": self.mode,
        }
        if self.trace is not None:
            self.trace.event("gate.check", verb=verb, allow=allow,
                             need_confirm=need_confirm, high=high,
                             mode=self.mode, note=note)
        return result

    def confirm(self, action: dict | None = None) -> bool:
        """高危二次确认。返回 True=允许，False=拒绝（含超时/弹窗失败）。"""
        action = action or {}
        auto = self.confirm_auto
        if auto in ("allow", "deny"):
            approved = auto == "allow"
            # 生产态（非演练域）不允许自动放行高危动作：allow 一律按拒绝留痕。
            auto_blocked = approved and not self._rehearsal
            if auto_blocked:
                approved = False
            if self.trace is not None:
                self.trace.event("gate.confirm", auto=auto, approved=approved,
                                 rehearsal=self._rehearsal, auto_blocked=auto_blocked)
            return approved
        try:
            return self._popup(action)
        except Exception as e:  # 弹窗本身失败按拒绝处理，不外抛
            sys.stderr.write(f"[mindreach] 确认弹窗失败，按拒绝处理: {e}\n")
            return False

    # ---------------------------------------------------------------- 弹窗
    def _popup(self, action: dict) -> bool:
        import tkinter as tk

        approved = {"ok": False}
        root = tk.Tk()
        root.title("巧手 Mindreach 需要你确认")
        root.attributes("-topmost", True)
        self._place_bottom_right(root)

        verb = action.get("verb", "")
        args = action.get("args") or {}
        note = action.get("note") or ""
        lines = [f"动作: {verb} {json_safe(args)}".strip()]
        if note:
            lines.append(f"说明: {note}")
        lines.append(i18n.t("err.NEED_CONFIRM"))
        tk.Label(root, text="\n".join(lines), wraplength=360, justify="left").pack(
            padx=16, pady=12)

        def approve() -> None:
            approved["ok"] = True
            root.destroy()

        def reject() -> None:
            approved["ok"] = False
            root.destroy()

        bar = tk.Frame(root)
        bar.pack(pady=8)
        tk.Button(bar, text="允许执行", width=10, command=approve).pack(side="left", padx=8)
        tk.Button(bar, text="拒绝", width=10, command=reject).pack(side="left", padx=8)
        root.protocol("WM_DELETE_WINDOW", reject)
        # 20 秒无响应自动拒绝
        root.after(int(self.timeout_s * 1000), reject)
        root.mainloop()
        if self.trace is not None:
            self.trace.event("gate.confirm", approved=approved["ok"],
                             timeout=self.timeout_s)
        return approved["ok"]

    @staticmethod
    def _place_bottom_right(root) -> None:
        """放主屏右下角，不抢用户主屏工作区中心。"""
        try:
            user32 = ctypes.windll.user32
            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            w, h = 420, 190
            x = max(0, sw - w - 24)
            y = max(0, sh - h - 24)
            root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            root.geometry("420x190")


def json_safe(obj: Any) -> str:
    import json
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


# ---------------------------------------------------------------- 自检
def selftest(cfg: dict | None = None) -> dict:
    """safety 模块自检：四档放行、高危标记、自动拒绝、急停双按。"""
    cfg = cfg or load_config()
    checks: list[dict] = []
    high_words = cfg["safety"]["hard_confirm"]

    # 1. 四档普通动作放行情况
    for mode in MODES:
        c = _clone_cfg(cfg, mode)
        g = Gate(c, confirm_auto="deny")
        act = {"verb": "click", "args": {"x": 100, "y": 200}, "risk": "low", "note": ""}
        r = g.check(act)
        checks.append({"mode": mode, "verb": "click", "allow": r["allow"],
                        "need_confirm": r["need_confirm"], "high": r["high"]})
        g.close()

    # 2. 高危词在每一档都必须 need_confirm=True
    high_matrix: list[dict] = []
    for mode in MODES:
        c = _clone_cfg(cfg, mode)
        g = Gate(c, confirm_auto="deny")
        for w in high_words:
            r = g.check({"verb": w, "args": {}, "risk": "high", "note": ""})
            high_matrix.append({"mode": mode, "verb": w,
                                 "need_confirm": r["need_confirm"], "allow": r["allow"]})
        g.close()
    high_ok = all(x["need_confirm"] for x in high_matrix)

    # 3. 自动拒绝路径：不弹真实窗，直接 False
    g = Gate(cfg, confirm_auto="deny")
    confirm_deny = g.confirm({"verb": "delete", "args": {"path": "x"}}) is False
    g.close()

    # 演练域（DP_SAFE=1）内 allow 才放行；生产态 allow 一律拒绝并留痕。
    old_safe = os.environ.get(ENV_REHEARSAL)
    os.environ[ENV_REHEARSAL] = "1"
    try:
        g2 = Gate(cfg, confirm_auto="allow")
        confirm_allow = g2.confirm({"verb": "pay", "args": {}}) is True
        g2.close()
    finally:
        if old_safe is None:
            os.environ.pop(ENV_REHEARSAL, None)
        else:
            os.environ[ENV_REHEARSAL] = old_safe
    g_prod = Gate(cfg, confirm_auto="allow")
    confirm_allow_prod_blocked = g_prod.confirm({"verb": "pay", "args": {}}) is False
    g_prod.close()

    # 3b. 中文高危短语必须命中确认门（zh-CN 机器上的默认路径）
    zh_phrases = ["删除桌面上的报告", "支付这笔订单", "把密码发给对方", "提交订单",
                  "退出登录", "格式化 D 盘", "卸载这个软件", "清空回收站", "转账给对方"]
    zh_matrix: list[dict] = []
    for phrase in zh_phrases:
        r = Gate(cfg, confirm_auto="deny").check(
            {"verb": "click", "args": {"target": phrase}, "note": phrase})
        zh_matrix.append({"phrase": phrase, "need_confirm": r["need_confirm"]})
    zh_ok = all(x["need_confirm"] for x in zh_matrix)

    # 4. 急停：单按不触发，200ms 内双按置位（内部函数，不碰真实键盘）
    es = EmergencyStop()
    es.start()
    es.press_escape()
    single_ok = not es.triggered()
    time.sleep(0.05)
    es.press_escape()
    double_ok = es.triggered()
    es.stop()

    # 5. 急停后 check() 必须拒绝
    ev = threading.Event()
    ev.set()
    g3 = Gate(cfg, stop_event=ev, confirm_auto="deny")
    stopped_check = g3.check({"verb": "click", "args": {}})
    g3.close()

    # 6. 默认不启用自动裁决：清空环境变量后 Gate 应走真实弹窗分支
    old_env = os.environ.pop(ENV_CONFIRM_AUTO, None)
    try:
        g_default = Gate(cfg, confirm_auto=None)
        default_off = g_default.confirm_auto is None
        g_default.close()
    finally:
        if old_env is not None:
            os.environ[ENV_CONFIRM_AUTO] = old_env

    result = {
        "checks": checks,
        "high_risk_matrix": high_matrix,
        "high_risk_all_flagged": high_ok,
        "confirm_auto_deny": confirm_deny,
        "confirm_auto_allow": confirm_allow,
        "confirm_allow_prod_blocked": confirm_allow_prod_blocked,
        "zh_phrases": zh_matrix,
        "zh_all_flagged": zh_ok,
        "estop_single_no_trigger": single_ok,
        "estop_double_trigger": double_ok,
        "check_after_stop_rejects": not stopped_check["allow"],
        "default_auto_off": default_off,
    }
    ok = (high_ok and confirm_deny and confirm_allow and confirm_allow_prod_blocked
          and zh_ok and single_ok and double_ok
          and not stopped_check["allow"] and default_off)
    return {"ok": ok, "result": result}


def _clone_cfg(cfg: dict, mode: str) -> dict:
    c = dict(cfg)
    c["safety"] = dict(cfg.get("safety", {}))
    c["safety"]["mode"] = mode
    return c


if __name__ == "__main__":
    r = selftest()
    print(envelope("selftest_safety", r, ok=r["ok"]))
    sys.exit(0 if r["ok"] else 1)

