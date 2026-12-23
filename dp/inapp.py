# -*- coding: utf-8 -*-
"""客户端内审批卡 / 待确认角标：无人值守自动确认模块。

定位
----
豆包客户端的待确认项**不是独立顶层窗口**：审批卡挂在会话流底部，角标挂在左侧
会话列表里，顶层窗口枚举（SetWinEventHook / EnumWindows）只能看到客户端主窗，
看不到卡和按钮。所以本模块必须进进程窗口的 UIA 控件树找按钮；Chromium 系
客户端默认常不开无障碍，UIA 拿不到节点时果断降级 OCR（窗口下半部区域识别），
两条路都在结果里标 ``mode=uia|ocr`` 并记录降级原因。

动作闸门（顺序不可乱）
----------------------
1. 进程 exe 名 / 路径 glob / 签名主体必须命中 targets；签名只认 ``Valid``，
   取不到算「未验证」→ 不动。
2. 窗口标题必须命中 targets.title_regex。
3. 候选按钮名命中 allow_buttons；按钮/卡片文字含 deny_words → 直接 deny，只记录。
4. cancel_words（拒绝/取消/稍后…）一律不点，判 deny 并记录。
5. 冷却（同按钮同窗口 cooldown_s）与每小时限流（max_per_hour）。

安全默认
--------
* ``run`` 默认 **observe**（只判定不点击），带 ``--live`` 才真点。
* 每次动作写 ``data/inapp/audit.jsonl``，prev_hash 哈希链；截图存 ``_cache/inapp/``。
* 点击后复核卡片是否消失 / 角标是否减少；拿不到复核结果记 ``unverified``，不假称成功。

纪律：只返回统一信封 ``util.envelope``；异常不外抛；不读不写 ``rules/popup_kb.json``。
"""
from __future__ import annotations

import argparse
import ctypes
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .util import ROOT, envelope, load_config, now_iso
from . import uia_bridge, elevate
from .control import Control
from . import ocr as ocr_mod

KB_PATH = ROOT / "rules" / "inapp_kb.json"
AUDIT_DIR = ROOT / "data" / "inapp"
AUDIT_PATH = AUDIT_DIR / "audit.jsonl"
STATE_PATH = AUDIT_DIR / "state.json"
SHOT_DIR = ROOT / "_cache" / "inapp"

DEFAULT_KB = {
    "schema_version": 1,
    "kb_version": "builtin-0",
    "targets": [],
    "allow_buttons": ["允许", "继续", "确定"],
    "deny_words": ["删除", "卸载", "清空", "付费", "支付", "格式化", "重置"],
    "cancel_words": ["拒绝", "取消", "稍后"],
    "badge_words": ["待确认", "待审批", "审批"],
    "cooldown_s": 30,
    "max_per_hour": 12,
    "scan": {"uia_depth": 12, "uia_max_nodes": 1200, "ocr_region": "window_lower_half"},
}

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


# ---------------------------------------------------------------- KB 与状态
def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_kb(path: Path | str | None = None) -> dict:
    p = Path(path) if path else KB_PATH
    kb = json.loads(json.dumps(DEFAULT_KB))
    if p.exists():
        try:
            user = json.loads(p.read_text(encoding="utf-8-sig"))
            kb = _deep_merge(kb, user)
        except Exception as e:  # KB 坏了不拖死主流程，按内置默认跑
            sys.stderr.write(f"[inapp] KB 解析失败，用默认值: {e}\n")
    kb.setdefault("scan", {})
    return kb


def _ensure_dirs() -> None:
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"last": {}, "hourly": []}
    try:
        st = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
        st.setdefault("last", {})
        st.setdefault("hourly", [])
        return st
    except Exception:
        return {"last": {}, "hourly": []}


def save_state(state: dict) -> None:
    _ensure_dirs()
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- 进程信息
_SIGNER_MEM: dict[str, dict] = {}


def _signer(path: str) -> dict:
    """Get-AuthenticodeSignature 探测；只认 Valid，取不到算未验证。

    结果只进进程内缓存，不落盘（policy 的磁盘签名缓存曾在文件被占用时
    写入 Unavailable 并长期毒化判定，本模块不复用它）。
    """
    if not path:
        return {"subject": "", "thumbprint": "", "status": "NoPath", "valid": False}
    if path in _SIGNER_MEM:
        return _SIGNER_MEM[path]
    try:
        Path(path).stat()
    except Exception:
        return {"subject": "", "thumbprint": "", "status": "NoFile", "valid": False}
    out = {"subject": "", "thumbprint": "", "status": "Unavailable", "valid": False}
    try:
        cmd = (
            "$s=Get-AuthenticodeSignature -LiteralPath '%s';"
            "if($s){$c=$s.SignerCertificate;"
            "Write-Output ($s.Status.ToString()+'|'+$(if($c){$c.Subject}else{''})"
            "+'|'+$(if($c){$c.Thumbprint}else{''}))}" % path.replace("'", "''")
        )
        # 先 pwsh 再 powershell：本机 Windows PowerShell 5.1 的
        # Microsoft.PowerShell.Security 模块加载失败（Get-AuthenticodeSignature
        # 报 CommandNotFound），只有 pwsh 能拿到状态。两个都试，谁先出结果算谁。
        text = ""
        for host in ("pwsh", "powershell"):
            try:
                proc = subprocess.run(
                    [host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                     "Bypass", "-Command", cmd],
                    capture_output=True, timeout=20, creationflags=0x08000000)
            except Exception:
                continue
            raw = proc.stdout or b""
            for enc in ("utf-8", "gbk", "mbcs"):
                try:
                    text = raw.decode(enc)
                    break
                except Exception:
                    continue
            if text.strip():
                break
        lines = [x for x in text.strip().splitlines() if x.strip()]
        if lines:
            parts = lines[-1].split("|")
            out["status"] = (parts[0] or "Unknown").strip()
            out["subject"] = (parts[1] if len(parts) > 1 else "").strip()
            out["thumbprint"] = (parts[2] if len(parts) > 2 else "").strip()
            out["valid"] = out["status"] == "Valid"
    except Exception as e:
        sys.stderr.write(f"[inapp] 签名探测失败: {type(e).__name__}: {e}\n")
    _SIGNER_MEM[path] = out
    return out


def _exe_path(pid: int) -> str:
    """取进程完整 exe 路径；取不到返回空串（不猜）。"""
    if pid <= 0:
        return ""
    try:
        import win32api
        import win32process
        h = win32api.OpenProcess(0x1F0FFF, False, pid)
        try:
            return win32process.GetModuleFileNameEx(h, 0) or ""
        finally:
            win32api.CloseHandle(h)
    except Exception:
        pass
    try:
        h = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return ""


def _match_target(t: dict, exe_base: str, exe_path: str,
                   signer: dict, title: str) -> tuple[bool, str]:
    """闸门 1/2：进程身份 + 标题。返回 (是否命中, 未命中原因)。"""
    if t.get("exes"):
        want = [x.lower() for x in t["exes"]]
        if exe_base.lower() not in want:
            return False, "exe_mismatch"
    if t.get("path_globs"):
        globs = [g.lower() for g in t["path_globs"]]
        if not any(fnmatch.fnmatch(exe_path.lower(), g) for g in globs):
            return False, "path_mismatch"
    subs = t.get("subject_contains") or []
    if subs:
        # 签名只认 Valid；取不到算「未验证」→ 不动，不把未签名称作无签名放行。
        if not signer.get("valid"):
            return False, "signature_unverified"
        subj = (signer.get("subject") or "").lower()
        if not any(s.lower() in subj for s in subs):
            return False, "signature_subject_mismatch"
    if t.get("title_regex"):
        if not re.search(t["title_regex"], title or ""):
            return False, "title_mismatch"
    return True, "ok"


# ---------------------------------------------------------------- 感知：UIA
def _uia_snapshot(hwnd: int, kb: dict) -> dict:
    """进进程窗口控件树；失败/空树返回 mode=none 并带降级原因。"""
    scan = kb.get("scan") or {}
    depth = str(scan.get("uia_depth", 12))
    maxn = str(scan.get("uia_max_nodes", 1200))
    r = uia_bridge.uia_args(["snapshot", "--hwnd", str(hwnd),
                              "--depth", depth, "--max", maxn])
    if not r.get("ok"):
        err = r.get("error") or {}
        return {"mode": "none", "candidates": [], "node_count": 0,
                "fallback_reason": err.get("code") or "uia_fail",
                "fallback_detail": err.get("msg") or ""}
    nodes = (r.get("data") or {}).get("nodes") or []
    cands: list[dict] = []
    for n in nodes:
        name = (n.get("name") or "").strip()
        rect = n.get("rect")
        if not name or not rect:
            continue
        l, t, rr, b = rect
        if rr <= l or b <= t:
            continue
        cands.append({
            "button": name,
            "card_text": name,
            "rect": [l, t, rr - l, b - t],
            "point": {"x": (l + rr) // 2, "y": (t + b) // 2},
            "type": n.get("type") or "",
            "actionable": (n.get("type") or "") in ACTIONABLE_TYPES,
            "aid": n.get("aid") or "",
        })
    return {"mode": "uia", "candidates": cands, "node_count": len(nodes),
            "fallback_reason": None, "fallback_detail": ""}


# ---------------------------------------------------------------- 感知：OCR
def _ocr_region(win: dict, kb: dict, cfg: dict) -> dict:
    """窗口下半部 OCR；桥不可用返回 mode=none 并带原因。"""
    x, y, w, h = win.get("rect") or [0, 0, 0, 0]
    if w <= 0 or h <= 0:
        return {"mode": "none", "candidates": [],
                "fallback_reason": "no_window_rect", "fallback_detail": ""}
    region = [x, y + h // 2, w, h // 2]
    try:
        data = ocr_mod.ocr_rect(cfg["capture"], rect=region, scale=1.5)
    except ocr_mod.OcrError as e:
        return {"mode": "none", "candidates": [],
                "fallback_reason": e.code, "fallback_detail": str(e)}
    except Exception as e:  # 桥外异常也降级，不抛
        return {"mode": "none", "candidates": [],
                "fallback_reason": "ocr_exc", "fallback_detail": f"{type(e).__name__}: {e}"}
    cands: list[dict] = []
    for ln in data.get("lines") or []:
        text = (ln.get("text") or "").strip()
        if not text:
            continue
        lx, ly, lw, lh = ln.get("rect") or [0, 0, 0, 0]
        cands.append({
            "button": text,
            "card_text": text,
            "rect": [lx, ly, lw, lh],
            "point": {"x": lx + lw // 2, "y": ly + lh // 2},
            "type": "ocr-line",
            "actionable": True,
            "aid": "",
        })
    return {"mode": "ocr", "candidates": cands,
            "fallback_reason": None, "fallback_detail": ""}


# ---------------------------------------------------------------- 判定
def _classify(text: str, kb: dict) -> tuple[str, str]:
    """闸门 3/4：deny_words / cancel_words 优先，其次 allow_buttons。"""
    t = (text or "").lower()
    for w in kb.get("deny_words") or []:
        if w.lower() in t:
            return "deny", f"deny_word:{w}"
    for w in kb.get("cancel_words") or []:
        if w.lower() in t:
            return "deny", f"cancel_word:{w}"
    for w in kb.get("allow_buttons") or []:
        if w.lower() in t:
            return "allow", f"allow_match:{w}"
    return "unknown", "no_allow_keyword"


# 只有这些控件类型才可能被点；Text/Pane/Document/Window 只当"卡片上下文"
# 参与 deny 判定，绝不当按钮点——否则标题里出现"确定"两个字就会被点。
ACTIONABLE_TYPES = {"Button", "SplitButton", "MenuItem", "Hyperlink",
                    "ListItem", "TabItem", "CheckBox", "RadioButton",
                    "ocr-line"}


def _has_signal(cands: list, kb: dict) -> bool:
    """UIA 候选里有没有一个能判成 allow/deny 的（否则视为空壳树，要退 OCR）。"""
    return any(_classify(c.get("button") or "", kb)[0] != "unknown" for c in cands)


_PUNCT = " \t\r\n:：。，,.、!！?？()（）[]【】《》“”\"'`·-—_"


def _exact_hit(text: str, kb: dict) -> bool:
    """OCR 行的严格命中：去掉标点空白后必须**整串等于**某个关键词。

    OCR 是像素级的，容不得"包含即命中"：豆包会话正文里本来就写着
    "允许/继续/确定"这些词，按包含匹配会把正文行当成按钮点掉。
    """
    t = (text or "").strip().strip(_PUNCT).lower()
    if not t or len(t) > 12:
        return False
    keys = []
    for k in ("allow_buttons", "cancel_words", "deny_words", "badge_words"):
        keys.extend(kb.get(k) or [])
    return any(t == str(w).strip().strip(_PUNCT).lower() for w in keys)


def evaluate_window(win: dict, kb: dict, cfg: dict) -> dict:
    """单窗口全闸门评估；不动作。返回候选清单与判定依据。"""
    pid = int(win.get("pid") or 0)
    exe_path = _exe_path(pid)
    exe_base = exe_path.rsplit("\\", 1)[-1] if exe_path else (win.get("exe") or "")
    signer = _signer(exe_path) if exe_path else \
        {"subject": "", "thumbprint": "", "status": "NoPath", "valid": False}
    title = win.get("title") or ""

    hit_target = None
    target_reason = "no_target"
    for t in kb.get("targets") or []:
        ok, reason = _match_target(t, exe_base, exe_path, signer, title)
        if ok:
            hit_target = t
            target_reason = "ok"
            break
        target_reason = reason

    out = {
        "hwnd": int(win.get("hwnd") or 0),
        "pid": pid,
        "title": title,
        "exe": exe_base,
        "exe_path": exe_path,
        "rect": win.get("rect"),
        "signature": {"status": signer.get("status"), "valid": signer.get("valid"),
                       "subject": signer.get("subject")},
        "target_hit": hit_target is not None,
        "target_reason": target_reason,
        "mode": "n/a",
        "fallback_reason": None,
        "candidates": [],
    }

    if hit_target is None:
        # 闸门 1/2 未过：整窗 unknown，不进控件树，不点任何东西。
        out["decision"] = "unknown"
        out["reason"] = f"target_mismatch:{target_reason}"
        return out

    u = _uia_snapshot(out["hwnd"], kb)
    merged = list(u["candidates"])
    out["mode"] = "uia" if u["mode"] == "uia" else "none"
    out["fallback_reason"] = u["fallback_reason"]
    out["fallback_detail"] = u["fallback_detail"]

    # UIA 树是空壳（Chromium 未开无障碍时只剩窗口壳/RootWebArea）→ 退 OCR 找卡片。
    need_ocr = (u["mode"] != "uia") or not _has_signal(merged, kb)
    if need_ocr:
        o = _ocr_region(win, kb, cfg)
        if o["mode"] == "ocr":
            strict = [c for c in o["candidates"] if _exact_hit(c["button"], kb)]
            seen = {c["button"] for c in merged}
            for c in strict:
                if c["button"] not in seen:
                    merged.append(c)
                    seen.add(c["button"])
            out["mode"] = ("uia+ocr" if u["mode"] == "uia" else "ocr")
            out["fallback_reason"] = "uia_stub_fallback_ocr" if u["mode"] == "uia+ocr" \
                else (o["fallback_reason"] or u["fallback_reason"])
            out["fallback_detail"] = ""
            out["ocr_lines"] = len(o["candidates"])
            out["ocr_strict"] = len(strict)
        elif out["mode"] == "none":
            out["mode"] = "none"
            out["fallback_reason"] = o["fallback_reason"] or u["fallback_reason"]
            out["fallback_detail"] = o["fallback_detail"] or u["fallback_detail"]
    perception = {"mode": out["mode"], "candidates": merged}

    # 标题（卡片上下文）命中 deny_words：整窗不许点，理由记到具体词。
    title_l = (title or "").lower()
    title_deny = next((w for w in (kb.get("deny_words") or [])
                       if w.lower() in title_l), None)

    cands: list[dict] = []
    for c in perception["candidates"]:
        decision, reason = _classify(c["button"], kb)
        c = dict(c)
        # 非可点控件（Text/Pane/Window/Document）不许判 allow：卡片说明文字里
        # 往往就写着"允许"两字，判成 allow 就会去点一段文本。
        if decision == "allow" and not c.get("actionable", True):
            decision, reason = "unknown", f"not_actionable:{c.get('type') or '?'}"
        if title_deny and decision != "deny":
            decision, reason = "deny", f"deny_word_title:{title_deny}"
        c["decision"] = decision
        c["reason"] = reason
        cands.append(c)
    out["title_deny_word"] = title_deny
    out["candidates"] = cands
    # 窗口级判定：有可点候选判 allow 即 allow；否则随 deny/unknown。
    if any(c["decision"] == "allow" and c.get("actionable", True) for c in cands):
        out["decision"] = "allow"
    elif any(c["decision"] == "deny" for c in cands):
        out["decision"] = "deny"
    else:
        out["decision"] = "unknown"
    return out


def scan_windows(cfg: dict, kb: dict, hwnd: int | None = None) -> dict:
    ctl = Control(cfg)
    wins = ctl.window_list()
    if hwnd is not None:
        wins = [w for w in wins if int(w["hwnd"]) == int(hwnd)]
    windows = [evaluate_window(w, kb, cfg) for w in wins]
    modes = {w["mode"] for w in windows if w["mode"] != "n/a"}
    return {"windows": windows, "scanned": len(windows),
            "modes": sorted(modes)}


# ---------------------------------------------------------------- 留证 / 审计链
def _last_hash() -> str:
    if not AUDIT_PATH.exists():
        return "0" * 64
    last = ""
    try:
        for line in AUDIT_PATH.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = line
    except Exception:
        return "0" * 64
    if not last:
        return "0" * 64
    try:
        return str(json.loads(last).get("hash") or "0" * 64)
    except Exception:
        return "0" * 64


def audit(kind: str, code: str, body: dict) -> dict:
    _ensure_dirs()
    rec = {"ts": round(time.time(), 3), "iso": now_iso(), "kind": kind,
           "code": code, "prev_hash": _last_hash(), **body}
    rec["hash"] = elevate._sha256_bytes(elevate._canon(rec).encode("utf-8"))
    try:
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        sys.stderr.write(f"[inapp] 审计写入失败: {e}\n")
    return rec


def tail_audit(n: int = 10) -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    try:
        lines = [x for x in AUDIT_PATH.read_text(encoding="utf-8").splitlines()
                 if x.strip()]
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, n):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def verify_audit() -> dict:
    if not AUDIT_PATH.exists():
        return {"ok": True, "count": 0, "msg": "无审计记录"}
    prev = "0" * 64
    count = 0
    try:
        for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            rec = json.loads(ln)
            h = rec.pop("hash", "")
            if rec.get("prev_hash") != prev:
                return {"ok": False, "count": count, "broken_at": count + 1,
                        "reason": "prev_hash 断链"}
            expect = elevate._sha256_bytes(elevate._canon(rec).encode("utf-8"))
            if expect != str(h):
                return {"ok": False, "count": count, "broken_at": count + 1,
                        "reason": "hash 不符"}
            prev = h
            count += 1
    except Exception as e:
        return {"ok": False, "count": count, "reason": f"{type(e).__name__}: {e}"}
    return {"ok": True, "count": count}


# ---------------------------------------------------------------- 截图与复核
def _shot(cfg: dict, win: dict | None, tag: str) -> str | None:
    try:
        from .capture import Screen
        sc = Screen(cfg["capture"])
        if win and win.get("rect"):
            x, y, w, h = win["rect"]
            rect = (x, y, w, h)
        else:
            rect = sc.virtual_rect()
        arr = sc.grab(rect[2], rect[3], rect)
        png = sc._encode_png(arr, 6)
        _ensure_dirs()
        p = SHOT_DIR / f"{tag}.png"
        p.write_bytes(png)
        return str(p)
    except Exception as e:
        sys.stderr.write(f"[inapp] 截图失败: {e}\n")
        return None


def _ensure_hittable(hwnd: int, x: int, y: int) -> str:
    """点之前确认这个坐标真的落在目标窗口上，返回 ok / occluded。

    豆包客户端是全屏的，别的窗口一旦被它盖住，按坐标盲点就会点到豆包身上——
    这正是"看起来点了、其实点到别处"的坑，所以点击前必须用 WindowFromPoint 核对。
    """
    try:
        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)          # SW_RESTORE
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # NOSIZE|NOMOVE|SHOWWINDOW
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.15)

        class _PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _PT(x, y)
        h = user32.WindowFromPoint(pt)
        if not h:
            return "occluded"
        root = user32.GetAncestor(h, 2)  # GA_ROOT
        return "ok" if int(root or h) == int(hwnd) else "occluded"
    except Exception as e:
        sys.stderr.write(f"[inapp] 遮挡核对失败: {type(e).__name__}: {e}\n")
        return "unverified"


def _verify_after(cfg: dict, win: dict, button: str, kb: dict) -> str:
    """点击后复核：卡片/按钮是否还在。拿不到结果记 unverified。"""
    try:
        u = _uia_snapshot(win["hwnd"], kb)
        if u["mode"] == "uia":
            still = any(button == c["button"] or button in c["button"]
                        for c in u["candidates"])
            return "still_present" if still else "resolved"
        o = _ocr_region(win, kb, cfg)
        if o["mode"] == "ocr":
            still = any(button in c["button"] for c in o["candidates"])
            return "still_present" if still else "resolved"
        return "unverified"
    except Exception:
        return "unverified"


# ---------------------------------------------------------------- 冷却 / 限流
def _rate_check(state: dict, kb: dict, key: str) -> str:
    now = time.time()
    state["hourly"] = [t for t in state["hourly"] if now - t < 3600]
    if len(state["hourly"]) >= int(kb.get("max_per_hour", 12)):
        return "rate_limit"
    last = state["last"].get(key)
    if last and now - float(last) < float(kb.get("cooldown_s", 30)):
        return "cooldown"
    return "ok"


def _record_state(state: dict, key: str) -> None:
    state["last"][key] = round(time.time(), 3)
    state["hourly"].append(round(time.time(), 3))
    save_state(state)


# ---------------------------------------------------------------- 运行
def _act_candidate(state: dict, cfg: dict, kb: dict, win: dict,
                   cand: dict, live: bool) -> dict:
    """单个候选走闸门 + 动作；返回动作记录。deny/unknown 只记录不点。"""
    base = {
        "hwnd": win["hwnd"], "title": win["title"], "exe": win["exe"],
        "button": cand["button"], "mode": win["mode"],
        "decision": cand["decision"], "point": cand.get("point"),
        "reason": cand["reason"],
    }
    if cand["decision"] != "allow":
        rec = audit("run", cand["decision"].upper(),
                    {**base, "action": "record", "shot_before": None,
                     "shot_after": None, "verify": "n/a"})
        return {**base, "action": "record", "hash": rec["hash"]}

    if not cand.get("actionable", True):
        rec = audit("run", "SKIPPED",
                    {**base, "action": "skipped", "skip_reason": "not_actionable",
                     "shot_before": None, "shot_after": None, "verify": "n/a"})
        return {**base, "action": "skipped", "skip_reason": "not_actionable",
                "hash": rec["hash"]}

    key = f"{win['hwnd']}|{cand['button']}|{cand.get('point')}"
    gate = _rate_check(state, kb, key)
    if gate != "ok":
        rec = audit("run", "SKIPPED",
                    {**base, "action": "skipped", "skip_reason": gate,
                     "shot_before": None, "shot_after": None, "verify": "n/a"})
        return {**base, "action": "skipped", "skip_reason": gate,
                "hash": rec["hash"]}

    if not live:
        rec = audit("run", "ALLOW_OBSERVE",
                    {**base, "action": "observe", "shot_before": None,
                     "shot_after": None, "verify": "n/a"})
        return {**base, "action": "observe", "hash": rec["hash"]}

    ts = time.strftime("%Y%m%d-%H%M%S")
    shot_before = _shot(cfg, win, f"{ts}_before_{win['hwnd']}")
    ctl = Control(cfg)
    pt = cand.get("point") or {}
    px, py = int(pt.get("x", -1)), int(pt.get("y", -1))
    hit = _ensure_hittable(int(win["hwnd"]), px, py)
    if hit != "ok":
        rec = audit("run", "SKIPPED",
                    {**base, "action": "skipped", "skip_reason": f"{hit}",
                     "shot_before": shot_before, "shot_after": None,
                     "verify": "n/a"})
        return {**base, "action": "skipped", "skip_reason": hit,
                "shot_before": shot_before, "hash": rec["hash"]}
    click_res = ctl.click(px, py)
    shot_after = _shot(cfg, win, f"{ts}_after_{win['hwnd']}")
    verify = _verify_after(cfg, win, cand["button"], kb)
    _record_state(state, key)
    ok_click = bool(click_res.get("ok"))
    rec = audit("run", "EXECUTED" if ok_click else "CLICK_FAIL",
                {**base, "action": "executed" if ok_click else "click_fail",
                 "shot_before": shot_before, "shot_after": shot_after,
                 "verify": verify, "click_ok": ok_click})
    return {**base, "action": rec["action"], "verify": verify,
            "shot_before": shot_before, "shot_after": shot_after,
            "hash": rec["hash"], "click_ok": ok_click}


def run(cfg: dict, kb: dict, hwnd: int | None = None, live: bool = False) -> dict:
    res = scan_windows(cfg, kb, hwnd)
    state = load_state()
    actions: list[dict] = []
    executed = 0

    for win in res["windows"]:
        for cand in win["candidates"]:
            act = _act_candidate(state, cfg, kb, win, cand, live)
            actions.append(act)
            if act.get("action") == "executed":
                executed += 1

    return {"live": live, "scanned": res["scanned"], "modes": res["modes"],
            "executed": executed, "actions": actions}


# ---------------------------------------------------------------- 状态
def status(cfg: dict, kb: dict) -> dict:
    ctl = Control(cfg)
    wins = ctl.window_list()
    exes: set[str] = set()
    for t in kb.get("targets") or []:
        exes |= {x.lower() for x in t.get("exes") or []}
    targets = [w for w in wins if (w.get("exe") or "").lower() in exes] if exes else []

    mode = "none"
    sample = None
    if targets:
        sample = targets[0]
        u = _uia_snapshot(sample["hwnd"], kb)
        if u["mode"] == "uia" and _has_signal(u["candidates"], kb):
            mode = "uia"
        else:
            o = _ocr_region(sample, kb, cfg)
            if o["mode"] == "ocr":
                mode = "ocr" if u["mode"] != "uia" else "uia+ocr"
            else:
                mode = "unavailable"

    today = time.strftime("%Y-%m-%d")
    today_clicks = sum(1 for r in tail_audit(500)
                       if r.get("action") == "executed"
                       and str(r.get("iso") or "").startswith(today))
    state = load_state()
    now = time.time()
    active_cd = [k for k, ts in state["last"].items()
                 if now - float(ts) < float(kb.get("cooldown_s", 30))]
    return {
        "kb_version": kb.get("kb_version"),
        "schema_version": kb.get("schema_version"),
        "target_running": bool(targets),
        "target_windows": [{"hwnd": w["hwnd"], "title": w["title"],
                            "exe": w["exe"]} for w in targets],
        "sample_mode": mode,
        "uia_fallback_reason": (u.get("fallback_reason") if targets else None),
        "today_clicks": today_clicks,
        "cooldown_active": len(active_cd),
        "cooldown_s": kb.get("cooldown_s"),
        "max_per_hour": kb.get("max_per_hour"),
        "audit_path": str(AUDIT_PATH),
    }


# ---------------------------------------------------------------- 自检入口
def _run_selftest(cfg: dict, kb_path: str | None) -> dict:
    probe = ROOT / "_probe" / "inapp_selftest.py"
    if not probe.exists():
        return envelope("inapp.selftest", ok=False, code="NO_PROBE",
                         msg=f"探针不存在: {probe}")
    cmd = [sys.executable, "-X", "utf8", str(probe)]
    if kb_path:
        cmd += ["--kb", kb_path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                              encoding="utf-8", errors="replace",
                              creationflags=0x08000000)
    except subprocess.TimeoutExpired:
        return envelope("inapp.selftest", ok=False, code="TIMEOUT",
                        msg="自检探针超过 180s")
    out = (proc.stdout or "").strip()
    lines = [ln for ln in out.splitlines() if ln.strip()]
    report: dict | None = None
    for ln in reversed(lines):
        try:
            report = json.loads(ln)
            break
        except Exception:
            continue
    if report is None:
        return envelope("inapp.selftest", ok=False, code="BAD_JSON",
                        msg=f"探针无 JSON 报告；stderr={(proc.stderr or '')[:300]}")
    report["probe"] = str(probe)
    return envelope("inapp.selftest", report, ok=bool(report.get("ok")))


# ---------------------------------------------------------------- CLI
def cli(argv: list[str]) -> dict:
    p = argparse.ArgumentParser(prog="dp inapp", add_help=True)
    p.add_argument("action", choices=["status", "scan", "run", "selftest",
                                      "audit", "verify"])
    p.add_argument("--kb", default=None, help="临时 KB 路径（自检用，不污染生产 KB）")
    p.add_argument("--hwnd", type=int, default=None)
    p.add_argument("--live", action="store_true", help="真点击；缺省 observe 只判定")
    p.add_argument("--n", type=int, default=10, help="audit 条数")
    p.add_argument("--exe", action="append", default=[],
                   help="自检追加允许的 exe 基名（并入临时 targets）")
    p.add_argument("--title-regex", default=None, help="自检追加标题正则")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("inapp", ok=False, code="BAD_ARGS")

    cfg = load_config()
    kb = load_kb(a.kb)
    if a.exe or a.title_regex:
        extra = {"exes": list(a.exe), "path_globs": [], "subject_contains": [],
                 "title_regex": a.title_regex or ".*"}
        kb["targets"] = list(kb.get("targets") or []) + [extra]

    if a.action == "status":
        return envelope("inapp.status", status(cfg, kb))
    if a.action == "scan":
        return envelope("inapp.scan", scan_windows(cfg, kb, a.hwnd))
    if a.action == "run":
        return envelope("inapp.run", run(cfg, kb, a.hwnd, live=a.live))
    if a.action == "audit":
        return envelope("inapp.audit", {"records": tail_audit(a.n)})
    if a.action == "verify":
        v = verify_audit()
        return envelope("inapp.verify", v, ok=bool(v.get("ok")))
    if a.action == "selftest":
        return _run_selftest(cfg, a.kb)
    return envelope("inapp", ok=False, code="BAD_OP")


if __name__ == "__main__":
    from .util import emit
    emit(cli(sys.argv[1:]))
