# -*- coding: utf-8 -*-
"""应用能力图谱 + 磁盘占用画像（只读，不出报告以外的东西）。

为什么放在一起：
  两件事都是"给清单模式和 L0 规则喂数据"的只读扫描：
  知道机器上装了什么（可执行名、窗口标题规律），才能扩"关应用"白名单；
  知道盘上哪儿胖（大文件、空目录），清单模式的候选才有质量。

纪律：只读。不删、不动、不上传；扫描结果落 data/profile/ 下，供人看。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import hygiene
from .util import ROOT, envelope

OUT = ROOT / "data" / "profile"


def apps() -> dict:
    """应用能力图谱：可执行名 + 安装位置 + 能否被规则开关（有明确 exe 的才行）。"""
    rows = []
    for e in hygiene.scan_apps(limit=400, min_mb=0):
        loc = str(e.get("location") or "").strip('"')
        exes: list[str] = []
        if loc and Path(loc).is_dir():
            try:
                for p in Path(loc).glob("*.exe"):
                    exes.append(p.name)
                    if len(exes) >= 3:
                        break
            except Exception:
                pass
        name = e.get("name") or ""
        rows.append({"name": name, "version": e.get("version"), "mb": e.get("mb"),
                     "exe": exes, "can_close": bool(exes),
                     "last_used": e.get("last_used") or "",
                     "location": loc})
    rows.sort(key=lambda r: -(r.get("mb") or 0))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "apps.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return {"n": len(rows), "closable": sum(1 for r in rows if r["can_close"]),
            "path": str(OUT / "apps.json"), "rows": rows[:30]}


def disk(drives: list[str] | None = None, big_mb: float = 500.0,
         limit: int = 60) -> dict:
    """磁盘画像：大盘 + 大文件 + 空目录候选（只出报告）。"""
    import string
    if not drives:
        drives = [f"{d}:\\" for d in string.ascii_uppercase
                  if Path(f"{d}:\\").exists()]
    big, empty = [], []
    for d in drives:
        try:
            for dirpath, dirnames, filenames in os.walk(d, topdown=True):
                depth = dirpath.count(os.sep)
                if depth > 4:
                    dirnames[:] = []
                    continue
                dirnames[:] = [x for x in dirnames
                               if x.lower() not in ("windows", "program files",
                                                    "program files (x86)", "appdata",
                                                    "$recycle.bin", "node_modules")]
                if not dirnames and not filenames:
                    empty.append(dirpath)
                    if len(empty) >= 200:
                        break
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    try:
                        st = fp.stat()
                    except OSError:
                        continue
                    mb = st.st_size / 1048576.0
                    if mb >= big_mb:
                        big.append({"path": str(fp), "mb": round(mb, 1)})
                if len(big) > 4000:
                    break
        except Exception:
            continue
    big.sort(key=lambda x: -x["mb"])
    total = 0.0
    for r in big:
        total += r["mb"]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "disk.json").write_text(json.dumps({"big": big[:limit], "empty": empty[:limit]},
                                              ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return {"big_n": len(big), "big_total_gb": round(total / 1024, 1),
            "empty_n": len(empty), "path": str(OUT / "disk.json"),
            "top": big[:10], "empty_sample": empty[:10]}


def cli(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    sub = (argv[0] if argv else "apps").lower()
    if sub == "apps":
        return envelope("profile.apps", apps())
    if sub == "disk":
        return envelope("profile.disk", disk())
    return envelope("profile", ok=False, code="BAD_ARG", msg="用法: dp profile apps|disk")
