# -*- coding: utf-8 -*-
"""D 模块：权限分级引导 + 高权限档位切换确认。

- 切到 background / drive 这类可执行档位前，弹窗说明该档能做什么、风险点，
  用户确认后才落配置；非交互/自检环境按 auto 裁决，不弹真实窗。
- setup 引导：列出可接入的模型供应商、当前模型配置状态、安全模式建议步骤，
  供 CLI `setup` 命令返回给调用方，不在模块内 print。
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Any

from .util import Trace, envelope, load_config
from .planner import PROVIDER_CATALOG
from .safety import MODES

# 各档位说明：分级提示与引导文案的唯一出处
MODE_INFO: dict[str, dict] = {
    "dry-run": {
        "risk": "low",
        "title": "只标注不执行",
        "summary": "记录每一步本应做什么，不触碰键鼠、不启动程序，适合先观察规划结果。",
    },
    "guide": {
        "risk": "low",
        "title": "只说明不执行",
        "summary": "解释将要做的动作，不实际执行。",
    },
    "background": {
        "risk": "medium",
        "title": "后台执行（默认）",
        "summary": "可真实执行；优先用 UIA 语义操作，点完还原光标，尽量不抢占你的鼠标。",
    },
    "drive": {
        "risk": "high",
        "title": "全权接管",
        "summary": "可移动鼠标、全权操作键鼠，风险最高；仅在你明确需要托管时使用。",
    },
}

# 进入这些档位需要二次确认（更接近真实执行侧）
_CONFIRM_MODES = ("background", "drive")

ENV_CONFIRM_AUTO = "DP_CONFIRM_AUTO"


def confirm_mode_change(old_mode: str, new_mode: str,
                        auto: str | None = None) -> dict:
    """切换权限档位前确认。

    返回 {"approved": bool, "old": str, "new": str, "how": str}。
    - 同档切换：直接放行。
    - 切到 background/drive：弹窗说明并等待确认；超时或弹窗失败=拒绝。
    - auto="allow"/"deny" 跳过弹窗直接裁决（自检/无人值守）。
    """
    old_mode = old_mode or ""
    if new_mode not in MODES:
        return {"approved": False, "old": old_mode, "new": new_mode,
                "how": "reject", "reason": f"未知档位: {new_mode}"}
    if old_mode == new_mode:
        return {"approved": True, "old": old_mode, "new": new_mode, "how": "noop"}

    if new_mode not in _CONFIRM_MODES:
        return {"approved": True, "old": old_mode, "new": new_mode, "how": "direct"}

    decision = auto or os.environ.get(ENV_CONFIRM_AUTO)
    if decision in ("allow", "deny"):
        approved = decision == "allow"
        return {"approved": approved, "old": old_mode, "new": new_mode,
                "how": f"auto_{decision}"}

    try:
        return {"approved": _popup_mode(old_mode, new_mode),
                "old": old_mode, "new": new_mode, "how": "popup"}
    except Exception as e:  # 弹窗本身失败按拒绝，不外抛
        sys.stderr.write(f"[mindreach] 档位确认弹窗失败，按拒绝处理: {e}\n")
        return {"approved": False, "old": old_mode, "new": new_mode,
                "how": "popup_fail", "reason": str(e)}


def model_guide(cfg: dict | None = None) -> dict:
    """返回接入引导：供应商目录、当前模型状态、模式建议与落地步骤。"""
    cfg = cfg or load_config()
    llm = cfg.get("llm", {}) or {}
    provider = str(llm.get("provider") or "ollama").lower()
    needs_key = any(p["provider"] == provider and p["needs_key"] for p in PROVIDER_CATALOG)
    key_present = bool(os.environ.get(str(llm.get("api_key_env") or "QIAOSHOU_API_KEY")))  # 历史标识，勿改（改了会断链）：环境变量名
    current = {
        "provider": provider,
        "base_url": llm.get("base_url", ""),
        "model": llm.get("model", ""),
        "api_key_env": llm.get("api_key_env", ""),
        "needs_key": needs_key,
        "key_present": key_present,
    }
    steps = [
        "1. 在 PROVIDER_CATALOG 里选一个 provider，填入 config.json 的 llm.provider。",
        "2. 按供应商填 base_url 与 model；本地 Ollama 用 http://127.0.0.1:11434/v1。",
        "3. needs_key=true 的供应商，把密钥写进 api_key_env 指定的环境变量后再跑。",
        "4. 用 doctor 校验模型项是否通过；未通过前 run 会返回 NO_MODEL/NO_KEY，不空转。",
        "5. 安全模式建议：新手先 dry-run 演练，确认无误再切 background；drive 仅在需要全权托管时用。",
    ]
    return {
        "providers": PROVIDER_CATALOG,
        "current": current,
        "safety_modes": [{"mode": m, **MODE_INFO[m]} for m in MODES],
        "steps": steps,
    }


# ---------------------------------------------------------------- 弹窗
def _popup_mode(old_mode: str, new_mode: str) -> bool:
    import tkinter as tk

    approved = {"ok": False}
    root = tk.Tk()
    root.title("巧手 权限档位切换确认")
    root.attributes("-topmost", True)
    _place_bottom_right(root)

    info = MODE_INFO[new_mode]
    lines = [f"即将从「{old_mode}」切换到「{new_mode}」",
             f"档位: {info['title']}",
             f"说明: {info['summary']}"]
    if new_mode == "drive":
        lines.append("警告：该档可全权操作键鼠，请确认你了解风险。")
    tk.Label(root, text="\n".join(lines), wraplength=380, justify="left").pack(
        padx=16, pady=12)

    def approve() -> None:
        approved["ok"] = True
        root.destroy()

    def reject() -> None:
        approved["ok"] = False
        root.destroy()

    bar = tk.Frame(root)
    bar.pack(pady=8)
    tk.Button(bar, text="确认切换", width=10, command=approve).pack(side="left", padx=8)
    tk.Button(bar, text="取消", width=10, command=reject).pack(side="left", padx=8)
    root.protocol("WM_DELETE_WINDOW", reject)
    root.after(20000, reject)
    root.mainloop()
    return approved["ok"]


def _place_bottom_right(root) -> None:
    """放主屏右下角，不抢用户主屏工作区中心。"""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
        w, h = 440, 210
        x = max(0, sw - w - 24)
        y = max(0, sh - h - 24)
        root.geometry(f"{w}x{h}+{x}+{y}")
    except Exception:
        root.geometry("440x210")


# ---------------------------------------------------------------- 自检
def selftest(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    # 同档切换放行；未知档位拒绝；auto 裁决不弹窗
    same = confirm_mode_change("background", "background", auto="deny")
    bad = confirm_mode_change("dry-run", "not-a-mode", auto="deny")
    auto_allow = confirm_mode_change("dry-run", "drive", auto="allow")
    auto_deny = confirm_mode_change("guide", "drive", auto="deny")
    guide = model_guide(cfg)
    ok = bool(same["approved"] and not bad["approved"] and auto_allow["approved"]
              and not auto_deny["approved"] and guide["providers"] and guide["steps"])
    return {"ok": ok, "result": {
        "same_switch": same, "bad_mode": bad,
        "auto_allow_drive": auto_allow, "auto_deny_drive": auto_deny,
        "provider_count": len(guide["providers"]),
        "has_steps": bool(guide["steps"]),
    }}


if __name__ == "__main__":
    r = selftest()
    print(envelope("selftest_onboard", r, ok=r["ok"]))
    sys.exit(0 if r["ok"] else 1)

