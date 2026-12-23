# -*- coding: utf-8 -*-
"""求助大脑：巧手自己搞不定时，把现场打包成一份"求助单"，等 AI/Agent 回来给方案。

为什么要有它（2026-12-23 用户口径）：
  巧手连着微信就能收指令，但它不认识"当前设备上那个 AI/Agent"。
  遇到本地规则全都不认识的句子，它不应该硬猜，也不应该只回一句"我不认识"，
  而是把「原话 + 现场（前台窗口/窗口表/最近失败步骤）+ 我试过什么」落成文件，
  人（或 Agent 读目录）一眼就能看懂，回一份方案就能把它教会。

落盘位置：logs/need_agent/<日期时间>-<slug>.md
回方案：把答案写成同名 .answer.md（或直接往知识库补条目），本模块只负责读写不负责学习。

对外函数（都不抛异常，统一信封）：
  ask(question, ctx=None, why="") -> dict    落一份求助单，返回 path
  pending(limit=20) -> dict                  列出还没人回应的求助单
  answers(limit=20) -> dict                  列出已回应的答案文件
  main(argv)                                  CLI：ask / pending / answers
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from .util import LOGDIR, envelope, now_iso

NEED_DIR = LOGDIR / "need_agent"
_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def _slug(text: str, n: int = 18) -> str:
    s = _SLUG_RE.sub("-", (text or "").strip())[:n].strip("-")
    if not s:
        s = hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:8]
    return s


def _scene() -> dict:
    """现场采样：前台窗口 + 窗口表前几条。取不到就给空，不影响求助单本身。"""
    out: dict = {"foreground": None, "windows": []}
    try:
        import win32gui
        import win32process
        hwnd = int(win32gui.GetForegroundWindow())
        pid = int(win32process.GetWindowThreadProcessId(hwnd)[1])
        out["foreground"] = {"hwnd": hwnd, "title": win32gui.GetWindowText(hwnd),
                             "pid": int(pid)}
    except Exception:
        pass
    try:
        wins = []
        def _cb(h, _):
            if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h):
                wins.append({"hwnd": int(h), "title": win32gui.GetWindowText(h)[:60]})
            return True
        win32gui.EnumWindows(_cb, None)
        out["windows"] = wins[:12]
    except Exception:
        pass
    return out


def ask(question: str, ctx: dict | None = None, why: str = "") -> dict:
    """落一份求助单。返回 {"ok": True, "path": <md 绝对路径>}。"""
    try:
        NEED_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        slug = _slug(question)
        p = NEED_DIR / f"{stamp}-{slug}.md"
        scene = _scene()
        body = [
            f"# 求助：{question.strip()[:80]}",
            "",
            f"- 时间：{now_iso()}",
            f"- 来源：{(ctx or {}).get('source') or (ctx or {}).get('channel') or 'unknown'}",
            f"- 我为什么停下来：{why or (ctx or {}).get('reason') or '本地规则全没命中'}",
            "",
            "## 用户原话",
            "",
            "```",
            (question or "").strip(),
            "```",
            "",
            "## 现场",
            "",
            "```json",
            json.dumps({"scene": scene, "ctx": ctx or {}}, ensure_ascii=False, indent=2, default=str),
            "```",
            "",
            "## 我要的回答",
            "",
            "1) 要么给一条能落进 `rules/l0` 的行协议规则（id / goal_regex / steps / checks）；",
            "2) 要么直接给一句人话处理意见（我去改本地规则）。",
            "",
            "把答案写成同名 `.answer.md` 放回本目录即可，我会在下一轮读到。",
            "",
        ]
        p.write_text("\n".join(body), encoding="utf-8")
        return envelope("brain.ask", {"path": str(p), "slug": slug})
    except Exception as e:
        return envelope("brain.ask", ok=False, code="ASK_FAIL",
                        msg=f"{type(e).__name__}: {e}")


def _items(pattern: str, limit: int) -> list[dict]:
    if not NEED_DIR.exists():
        return []
    files = sorted(NEED_DIR.glob(pattern), key=lambda x: x.stat().st_mtime, reverse=True)
    return [{"path": str(f), "mtime": time.strftime("%Y-%m-%d %H:%M",
                                                   time.localtime(f.stat().st_mtime))}
            for f in files[:limit]]


def pending(limit: int = 20) -> dict:
    """还没回应的求助单（有同名 .answer.md 的算已回应）。"""
    answered = {p["path"][:-len(".answer.md")]
                for p in _items("*.answer.md", 500)}
    items = [x for x in _items("*.md", 500)
             if not x["path"].endswith(".answer.md")
             and x["path"][:-len(".md")] not in answered]
    return envelope("brain.pending", {"count": len(items), "items": items[:limit]})


def answers(limit: int = 20) -> dict:
    return envelope("brain.answers", {"count": len(_items("*.answer.md", limit)),
                                      "items": _items("*.answer.md", limit)})


def main(argv: list[str] | None = None) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp brain", add_help=True)
    sub = p.add_subparsers(dest="op")
    a = sub.add_parser("ask")
    a.add_argument("text", nargs="+")
    a.add_argument("--why", default="")
    sub.add_parser("pending")
    sub.add_parser("answers")
    args = p.parse_args(argv or [])
    if args.op == "ask":
        return ask(" ".join(args.text), why=args.why)
    if args.op == "answers":
        return answers()
    return pending()


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))

# dp.cli 的扩展命令派发约定：模块提供 cli(argv) -> dict
cli = main
