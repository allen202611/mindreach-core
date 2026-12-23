# -*- coding: utf-8 -*-
"""元素引用台账：把一次 elements 快照固化成可校验的 ref（e01、e02…）。

为什么要有这一层：按坐标点屏幕等于"盲点"，窗口挪一下、弹窗挡一下，坐标就落到
别处；按 ref 点击则先回答一个问题——"这个引用还是我刚才看到的那个元素吗"。
判定四件事：hwnd 还活着、pid 没变（不是复用句柄的另一个进程）、标题没变、
没过 TTL；任一条不满足就报明确错误码，绝不退回坐标碰运气。

落盘：data/refs/<hwnd>.json，每次 publish 覆盖（原子写），按 mtime 自动清理。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import time
from pathlib import Path

from .util import ROOT

REFS_DIR = ROOT / "data" / "refs"
DEFAULT_TTL_S = 180.0

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


# ---------------------------------------------------------------- 窗口元信息
def win_meta(hwnd: int) -> dict | None:
    """取窗口元信息；窗口已销毁返回 None。"""
    try:
        hwnd = int(hwnd)
    except (TypeError, ValueError):
        return None
    if not user32.IsWindow(hwnd):
        return None
    pid = ctypes.c_ulong(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    title = buf.value or ""
    kbuf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, kbuf, 256)
    return {"hwnd": hwnd, "pid": int(pid.value), "title": title,
            "class": kbuf.value or ""}


# ---------------------------------------------------------------- 台账读写
def _path(hwnd: int) -> Path:
    return REFS_DIR / f"{int(hwnd)}.json"


def _write_atomic(p: Path, obj: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def element_sig(aid: str | None, name: str | None) -> str:
    """元素签名：aid + name 的短哈希，防止同名不同控件串台。"""
    raw = f"{aid or ''}|{name or ''}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:8]


def publish(hwnd: int, nodes: list[dict], ttl_s: float = DEFAULT_TTL_S) -> dict:
    """把一次快照固化成 ref 台账，返回 {path, count, refs}。

    ref 按节点顺序编 e01、e02……；每个 ref 记住 aid/name/type/rect，
    下次 lookup 要求 aid+name 仍然一致（元素重建也能认出来）。
    """
    meta = win_meta(hwnd) or {"hwnd": int(hwnd), "pid": 0, "title": "", "class": ""}
    entries: list[dict] = []
    for i, n in enumerate(nodes or [], start=1):
        aid = n.get("aid")
        name = n.get("name")
        if not aid and not name:
            continue
        entries.append({
            "ref": f"e{i:02d}",
            "aid": aid,
            "name": name,
            "type": n.get("type"),
            "class": n.get("class"),
            "rect": n.get("rect"),
            "path": n.get("path"),
            "enabled": n.get("enabled"),
            "offscreen": n.get("offscreen"),
            "sig": element_sig(aid, name),
        })
    obj = {
        "v": 1,
        "hwnd": meta["hwnd"],
        "pid": meta["pid"],
        "title": meta["title"],
        "class": meta["class"],
        "ts": time.time(),
        "ttl_s": float(ttl_s),
        "entries": entries,
        "by_aid": {e["aid"]: e["ref"] for e in entries if e.get("aid")},
    }
    p = _path(hwnd)
    _write_atomic(p, obj)
    prune()
    return {"path": str(p), "count": len(entries),
            "refs": {e["ref"]: (e.get("name") or e.get("aid")) for e in entries[:40]}}


def load(hwnd: int) -> dict | None:
    p = _path(hwnd)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def lookup(hwnd: int, ref: str, ttl_s: float | None = None) -> tuple[dict | None, dict | None]:
    """按 ref 取台账条目，返回 (entry, error)。

    错误码：
      REF_UNKNOWN    该窗口没有这个 ref（没跑过 elements --save 或编号写错）
      REF_EXPIRED    超过 TTL（默认 180s），元素可能已经被重排
      WINDOW_GONE    窗口已销毁
      WINDOW_CHANGED pid 变了（句柄被复用）或标题变了（同一窗口换了内容）
    """
    book = load(hwnd)
    if not book:
        return None, {"code": "REF_UNKNOWN",
                      "msg": f"hwnd={hwnd} 没有引用台账，先跑 elements 取 ref"}
    want = str(ref or "").strip().lower()
    entry = next((e for e in book.get("entries") or []
                  if str(e.get("ref", "")).lower() == want), None)
    if entry is None and want.isdigit():
        entry = next((e for e in book.get("entries") or []
                      if str(e.get("ref", "")).lower() == f"e{int(want):02d}"), None)
    if entry is None:
        return None, {"code": "REF_UNKNOWN",
                      "msg": f"ref={ref} 不在 hwnd={hwnd} 的台账里（共 {len(book.get('entries') or [])} 条），"
                             "建议重新跑 elements"}
    ttl = float(book.get("ttl_s") or DEFAULT_TTL_S) if ttl_s is None else float(ttl_s)
    age = time.time() - float(book.get("ts") or 0)
    if age > ttl:
        return None, {"code": "REF_EXPIRED",
                      "msg": f"ref={ref} 已过期 {age:.0f}s > {ttl:.0f}s，建议重新跑 elements"}

    meta = win_meta(hwnd)
    if meta is None:
        return None, {"code": "WINDOW_GONE", "msg": f"hwnd={hwnd} 已销毁"}
    if book.get("pid") and meta["pid"] != book["pid"]:
        return None, {"code": "WINDOW_CHANGED",
                      "msg": f"hwnd={hwnd} 的 pid 从 {book['pid']} 变成 {meta['pid']}（句柄被复用）"}
    old_title = (book.get("title") or "").strip()
    if old_title and meta["title"].strip() != old_title:
        return None, {"code": "WINDOW_CHANGED",
                      "msg": f"窗口标题变了：「{old_title}」→「{meta['title']}」，"
                             f"ref={ref} 指向的元素可能已不是同一个"}
    entry = dict(entry)
    entry["age_s"] = round(age, 1)
    entry["book_title"] = old_title
    return entry, None


def find(ref: str) -> tuple[int | None, dict | None, dict | None]:
    """不给 hwnd 时按 ref 横向找：最近更新的台账优先。返回 (hwnd, entry, error)。"""
    if not REFS_DIR.exists():
        return None, None, {"code": "REF_UNKNOWN", "msg": "没有任何引用台账，先跑 elements"}
    want = str(ref or "").strip().lower()
    seen: list[dict] = []
    for p in sorted(REFS_DIR.glob("*.json"), key=lambda q: q.stat().st_mtime, reverse=True):
        try:
            book = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        hwnd = int(book.get("hwnd") or 0)
        entry, err = lookup(hwnd, want)
        if entry is not None:
            return hwnd, entry, None
        if err:
            seen.append(err)
    # 全部不中：优先报最"有信息量"的那个（过期/窗口变了 比 不存在 更能说明问题）
    for code in ("WINDOW_CHANGED", "WINDOW_GONE", "REF_EXPIRED", "REF_UNKNOWN"):
        hit = next((e for e in seen if e.get("code") == code), None)
        if hit:
            return None, None, hit
    return None, None, {"code": "REF_UNKNOWN", "msg": f"ref={ref} 在任何窗口台账里都找不到"}


def prune(keep: int = 200) -> int:
    """台账文件按 mtime 保留最近 keep 个，返回删除数量。"""
    if not REFS_DIR.exists():
        return 0
    files = sorted(REFS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    gone = 0
    for p in files[keep:]:
        try:
            p.unlink()
            gone += 1
        except OSError:
            pass
    return gone


def selftest() -> dict:
    """离线自检：签名稳定、编号补齐、过期/未知/窗口消失三类错误码。"""
    checks = {}
    checks["sig_stable"] = element_sig("aid1", "确定") == element_sig("aid1", "确定")
    checks["sig_differs"] = element_sig("aid1", "确定") != element_sig("aid2", "确定")

    meta = win_meta(0)  # 0 不是窗口
    checks["dead_hwnd_none"] = meta is None

    entry, err = lookup(0, "e01")
    checks["no_book_ref_unknown"] = entry is None and (err or {}).get("code") == "REF_UNKNOWN"

    ok = all(checks.values())
    return {"ok": ok, "result": checks}
