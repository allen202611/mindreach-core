# -*- coding: utf-8 -*-
"""收工清场：查残留测试窗口 → 关掉 → 断言干净（记事本进程必须为 0）。

现场纪律两条，焊在这里，不靠自觉：
  1) 测试/验证窗口只许开在竖屏（x∈[-900,0)）。本模块会把"这些应用的窗口出现在主屏"
     当成违例报出来（violations），自检脚本末尾据此判失败。
  2) 收工前必须清干净：记事本（含 Win11"恢复上次会话"拉回来的旧标签）、另存为这类
     对话框、探针窗口。`check()` 里 notepad 进程数必须为 0。

安全线：带未保存改动（标题前缀 `*`）的记事本窗口**不会**被静默关掉（那等于替你丢数据）：
默认只把正文抓下来存到 logs/teardown/，然后列为残留、交给人处理；确实要清才给
--discard-modified。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .control import Control
from .util import ROOT, envelope, load_config, now_iso

CAP_DIR = ROOT / "logs" / "teardown"

# 测试窗口的识别特征（只认这些，绝不碰用户别的东西）
PROBE_TITLES = ("接收台", "自绘面板", "Qiaoshou 探针", "seg-demo", "验收窗口")  # 历史标识，勿改（改了会断链）：探针窗口标题匹配串
DIALOG_TITLES = ("另存为", "Save As", "打开", "Open", "保存", "Save")
DIALOG_CLASSES = ("#32770",)


def _class_of(hwnd: int) -> str:
    try:
        import win32gui
        return win32gui.GetClassName(hwnd) or ""
    except Exception:  # noqa: BLE001
        return ""


def _notepad_windows(ctl: Control) -> list[dict]:
    """记事本窗口：**按 exe 判**（notepad.exe），不按标题里有没有「记事本」。

    英文系统标题是「无标题 - Notepad」，按中文关键字判会 hits=0，
    这正是之前 5 个自检"找不到窗口"的根因，也说明它们其实从没真正跑过内容。
    """
    out = []
    for w in ctl.window_list({"exe": "notepad.exe"}):
        w = dict(w)
        w["modified"] = (w.get("title") or "").startswith("*")
        out.append(w)
    return out


def _probe_windows(ctl: Control) -> list[dict]:
    out = []
    for w in ctl.window_list():
        title = w.get("title") or ""
        exe = str(w.get("exe") or "").lower()
        if any(k in title for k in PROBE_TITLES):
            out.append(w)
        elif "pwsh" in exe or "powershell" in exe:
            # 测试用的 pwsh 靶子/报错框：只认带我们探针标题的，别的一概不动
            if any(k in title for k in PROBE_TITLES):
                out.append(w)
    return out


def _dialogs(ctl: Control, only_pids: set[int] | None = None) -> list[dict]:
    out = []
    for w in ctl.window_list():
        title = (w.get("title") or "").strip()
        cls = _class_of(w["hwnd"])
        if cls not in DIALOG_CLASSES:
            continue
        if not any(title.startswith(k) or title == k for k in DIALOG_TITLES):
            continue
        if only_pids is not None and w["pid"] not in only_pids:
            continue
        out.append(dict(w, cls=cls))
    return out


def _spills_main(w: dict, ws: list[int] | None) -> bool:
    """窗口越过 x=0（右边缘进主屏）或左边跑出工作区 → 违例。"""
    if not ws:
        return int(w["rect"][0]) >= 0
    l, t, r, b = ws
    x, _y, ww, _hh = w["rect"]
    return x + ww > r or x < l


def scan(cfg: dict | None = None, owned_only: bool = False) -> dict:
    """扫残留。owned_only=True 时只认"本工具拉起过的窗口"（归属台账），
    用户自己的记事本一律不算、也永远不会被清掉——这是硬红线。"""
    cfg = cfg or load_config()
    ctl = Control(cfg)
    try:
        from .winlaunch import workspace_rect
        ws = workspace_rect(cfg)
    except Exception:  # noqa: BLE001
        ws = None
    np = _notepad_windows(ctl)
    pr = _probe_windows(ctl)
    pids = {w["pid"] for w in np} | {w["pid"] for w in pr}
    dlg = _dialogs(ctl, only_pids=pids)
    viol = [w for w in np + pr if _spills_main(w, ws)]
    proc = _notepad_proc_count()
    if owned_only:
        try:
            from .winlaunch import owned
            own = owned()
        except Exception:  # noqa: BLE001
            own = {"hwnds": set(), "pids": set(), "items": []}
        np = [w for w in np if w["hwnd"] in own["hwnds"]]
        pr = [w for w in pr if w["hwnd"] in own["hwnds"]]
        dlg = [w for w in dlg if w["hwnd"] in own["hwnds"] or w["pid"] in own["pids"]]
        viol = [w for w in viol if w["hwnd"] in own["hwnds"]]
        proc = _owned_notepad_proc_count(own["pids"])
        # 台账里任何窗口都算我的（不管标题）：探针靶子标题五花八门，按标题白名单会漏
        seen = {w["hwnd"] for w in np + pr + dlg}
        extra = [w for w in ctl.window_list()
                 if w["hwnd"] not in seen
                 and (w["hwnd"] in own["hwnds"] or w["pid"] in own["pids"])]
        live_pids = sorted({w["pid"] for w in extra if w["pid"]})
        return {
            "notepad": np, "probe": pr, "dialogs": dlg, "owned_extra": extra,
            "owned_pids": sorted(own["pids"]), "owned_live_pids": live_pids,
            "violations": viol, "workspace": ws,
            "notepad_proc": proc, "owned_only": True,
        }
    return {
        "notepad": np, "probe": pr, "dialogs": dlg, "owned_extra": [],
        "owned_pids": [], "owned_live_pids": [],
        "violations": viol, "workspace": ws,
        "notepad_proc": proc, "owned_only": False,
    }


def _owned_notepad_proc_count(pids: set[int]) -> int:
    """"我拉起的"记事本进程还剩几个（用户自己的不算）。"""
    if not pids:
        return 0
    try:
        out = __import__("subprocess").run(
            ["tasklist", "/FI", "IMAGENAME eq notepad.exe", "/NH", "/FO", "CSV"],
            capture_output=True, text=True, timeout=15).stdout
        n = 0
        for line in out.splitlines():
            parts = [p.strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[0].lower().endswith("notepad.exe"):
                try:
                    if int(parts[1]) in pids:
                        n += 1
                except ValueError:
                    pass
        return n
    except Exception:  # noqa: BLE001
        return -1


def _notepad_proc_count() -> int:
    try:
        out = __import__("subprocess").run(
            ["tasklist", "/FI", "IMAGENAME eq notepad.exe", "/NH"],
            capture_output=True, text=True, timeout=15).stdout
        return sum(1 for line in out.splitlines() if "notepad.exe" in line.lower())
    except Exception:  # noqa: BLE001
        return -1


def _grab_text(hwnd: int) -> str:
    """尽力抓正文（现代记事本 TextPattern 常返回空，回退 Value/Name）。"""
    try:
        from . import uia_bridge
        nodes, _ = uia_bridge.snapshot_nodes(hwnd, depth=14)
        for n in nodes or []:
            if (n.get("name") or "") in ("文本编辑器", "Text editor"):
                for field in ("value", "name", "text"):
                    v = n.get(field)
                    if v:
                        return str(v)
    except Exception:  # noqa: BLE001
        pass
    return ""


def apply(cfg: dict | None = None, discard_modified: bool = False,
          dry: bool = False, only_hwnds: set[int] | None = None,
          owned_only: bool = False) -> dict:
    """清场。

    owned_only=True（自检脚本用）：只清归属台账里"我拉起的"窗口，用户的记事本绝对不碰。
    only_hwnds：脚本自己知道本次拉起的 hwnd 时更精确，优先用它。
    """
    cfg = cfg or load_config()
    s = scan(cfg, owned_only=owned_only)
    ctl = Control(cfg)
    closed, kept, captured = [], [], []

    def _mine(w: dict) -> bool:
        return only_hwnds is None or w["hwnd"] in only_hwnds

    for w in s["notepad"]:
        if not _mine(w):
            continue
        tag = f'{w["hwnd"]} {w["title"][:40]}'
        if w["modified"] and not discard_modified:
            text = _grab_text(w["hwnd"])
            CAP_DIR.mkdir(parents=True, exist_ok=True)
            p = CAP_DIR / f'{now_iso()[:19].replace(":", "")}-{w["hwnd"]}.txt'
            p.write_text(text or "<抓不到正文>", encoding="utf-8")
            captured.append(str(p))
            kept.append(tag)
            continue
        if not dry:
            ctl.window_close(w["hwnd"])
            time.sleep(0.15)
        closed.append(tag)

    for w in s["probe"]:
        if not _mine(w):
            continue
        if not dry:
            ctl.window_close(w["hwnd"])
            time.sleep(0.1)
        closed.append(f'{w["hwnd"]} {w["title"][:30]}')

    for w in s["dialogs"]:
        if only_hwnds is not None and w["hwnd"] not in only_hwnds \
                and w["pid"] not in {x["pid"] for x in s["notepad"] + s["probe"] if _mine(x)}:
            continue
        if not dry:
            ctl.window_close(w["hwnd"])
            time.sleep(0.1)
        closed.append(f'对话框 {w["hwnd"]} {w["title"][:20]}')

    # 台账里其它"我拉起的"窗口（探针靶子标题不固定，按归属台账关，不看标题）
    for w in s.get("owned_extra") or []:
        if only_hwnds is not None and w["hwnd"] not in only_hwnds:
            continue
        if not dry:
            ctl.window_close(w["hwnd"])
            time.sleep(0.1)
        closed.append(f'我的窗口 {w["hwnd"]} {w["title"][:24]}')

    # 只剩进程没有窗口的残留：给 --discard-modified 才强杀（scratch 靶子一律丢弃）
    killed = []
    if owned_only and discard_modified and not dry:
        import subprocess as _sp
        for pid in s.get("owned_live_pids") or []:
            try:
                _sp.run(["taskkill", "/PID", str(pid), "/F"],
                        capture_output=True, timeout=10)
                killed.append(pid)
            except Exception:  # noqa: BLE001
                pass

    # 兜底复检：WM_CLOSE 遇到"保存改动吗"对话框时会卡住，窗口还活着。
    # 只有 discard_modified（用户已同意丢内容）才直接结束进程，否则留给人工处理。
    time.sleep(0.35)
    if not dry:
        import win32gui as _w
        import win32process as _wp
        import subprocess as _sp
        dead_pids: set[int] = set()
        for tag_list in (s["notepad"], s["probe"], s.get("owned_extra") or []):
            for w in tag_list:
                if not _mine(w) or not _w.IsWindow(w["hwnd"]):
                    continue
                if not discard_modified:
                    continue
                try:
                    _pid = _wp.GetWindowThreadProcessId(w["hwnd"])[1]
                except Exception:  # noqa: BLE001
                    continue
                if _pid in dead_pids:
                    continue
                dead_pids.add(_pid)
                try:
                    _sp.run(["taskkill", "/PID", str(_pid), "/F"],
                            capture_output=True, timeout=10)
                    killed.append(_pid)
                except Exception:  # noqa: BLE001
                    pass

    time.sleep(0.4)
    if not dry:
        try:
            from .winlaunch import forget_owned
            forget_owned(None if owned_only and only_hwnds is None else only_hwnds)
        except Exception:  # noqa: BLE001
            pass
    return envelope("teardown.apply", {
        "closed": closed, "kept_modified": kept, "captured": captured,
        "killed_pids": killed, "owned_only": owned_only,
        "notepad_proc_before": s["notepad_proc"], "notepad_proc_after": _notepad_proc_count()
    }, ok=True)


def check(cfg: dict | None = None, owned_only: bool = False) -> dict:
    s = scan(cfg or {}, owned_only=owned_only)
    ok = (not s["notepad"] and not s["probe"] and not s["dialogs"]
          and not s.get("owned_extra") and s["notepad_proc"] == 0
          and not s["violations"])
    why = []
    if s["notepad"]:
        why.append(f'记事本窗口 {len(s["notepad"])} 个')
    if s["notepad_proc"] != 0:
        why.append(f'notepad 进程 {s["notepad_proc"]} 个')
    if s["probe"]:
        why.append(f'探针窗口 {len(s["probe"])} 个')
    if s.get("owned_extra"):
        why.append(f'我拉起的窗口还开着 {len(s["owned_extra"])} 个')
    if s["dialogs"]:
        why.append(f'对话框 {len(s["dialogs"])} 个')
    if s["violations"]:
        why.append("测试窗口跑到主屏：" + "；".join(
            f'{w["title"][:20]}@{w["rect"]}' for w in s["violations"]))
    return envelope("teardown.check", {
        "clean": ok, "why": "；".join(why) or "干净", "owned_only": owned_only,
        "notepad": [{"hwnd": w["hwnd"], "title": w["title"][:40],
                     "modified": w["modified"], "rect": w["rect"]} for w in s["notepad"]],
        "probe": [{"hwnd": w["hwnd"], "title": w["title"][:40], "rect": w["rect"]}
                  for w in s["probe"]],
        "owned_extra": [{"hwnd": w["hwnd"], "title": w["title"][:40], "rect": w["rect"]}
                        for w in s.get("owned_extra") or []],
        "dialogs": [{"hwnd": w["hwnd"], "title": w["title"][:40], "cls": w["cls"]}
                    for w in s["dialogs"]],
        "violations": [{"hwnd": w["hwnd"], "title": w["title"][:40], "rect": w["rect"]}
                       for w in s["violations"]],
        "notepad_proc": s["notepad_proc"]}, ok=ok)


def cli(argv: list[str]) -> dict:
    op = argv[0] if argv else "check"
    discard = "--discard-modified" in argv
    dry = "--dry" in argv
    owned = "--owned" in argv
    if op == "check":
        return check(owned_only=owned)
    if op == "apply":
        return apply(discard_modified=discard, dry=dry, owned_only=owned)
    if op == "json":
        return envelope("teardown.scan", scan(owned_only=owned), ok=True)
    return envelope("teardown", ok=False, code="BAD_OP",
                    msg="用法：teardown check|apply [--dry] [--owned] [--discard-modified]|json")


if __name__ == "__main__":
    import sys
    print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
