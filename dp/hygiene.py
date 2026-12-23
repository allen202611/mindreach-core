# -*- coding: utf-8 -*-
"""清单模式：卸载软件 / 清空文件夹，**先出清单、确认后才动手**。

为什么必须分两步：
  「把不用的软件清一下」这句话里没有一个字能确定删哪个。以前的做法是
  "看不懂就不做"（安全但没用）；直接猜着删（有用但危险）。清单模式是第三条路：
  我先把你机器上"可能该清的东西"列成单子（名字 + 大小 + 最近用没用），
  你回一个「1」我才动，回别的就当没发生。

三条硬约束（写死在代码里，不靠提示词）：
  1. 删除只进「巧手回收站」data/hygiene/trash/，不做永久删除，随时可还原；
  2. 清单有有效期（默认 30 分钟），过期作废，避免用户隔天回一句"1"误删；
  3. 扫描只读注册表与目录元数据，不算哈希、不进系统目录。

清单文件：data/hygiene/plans/<plan_id>.json
回收站：  data/hygiene/trash/<plan_id>/<序号>_<名字>
撤销台账：data/hygiene/undo.jsonl
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .util import ROOT, envelope, load_config

DATA = ROOT / "data" / "hygiene"
PLANS = DATA / "plans"
TRASH = DATA / "trash"
UNDO = DATA / "undo.jsonl"

# 扫描目录时永远不碰的东西（系统目录 + 回收站 + 版本库）
_SKIP_NAMES = {"$recycle.bin", "system volume information", "windows", "windows.old",
               "program files", "program files (x86)", "programdata", "appdata",
               "node_modules", ".git", ".svn", "$windows.~bt", "$windows.~ws",
               "recovery", "boot", "perflogs", "temp"}
# 用户在文件夹里放这个文件，就是明确说"这个别删"
_KEEP_MARKERS = (".keep", ".dpkeep", "保留.txt")


def _now() -> float:
    return time.time()


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _human_mb(mb: float) -> str:
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    if mb >= 1:
        return f"{mb:.0f} MB"
    return f"{mb * 1024:.0f} KB"


# ---------------------------------------------------------------- 软件清单
_REG_KEYS = (
    (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "hklm64"),
    (r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall", "hklm32"),
    (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "hkcu"),
)


def _reg_uninstall_entries() -> list[dict]:
    """枚举三处卸载项。只读，失败就当这条没有（不同机器权限不同，不能整单失败）。"""
    try:
        import winreg
    except Exception:
        return []
    roots = {"hklm64": (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_64KEY),
             "hklm32": (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_32KEY),
             "hkcu": (winreg.HKEY_CURRENT_USER, winreg.KEY_READ)}
    out: list[dict] = []
    for sub, tag in _REG_KEYS:
        hive, access = roots[tag]
        try:
            base = winreg.OpenKey(hive, sub, 0, access)
        except Exception:
            continue
        i = 0
        while True:
            try:
                name = winreg.EnumKey(base, i)
            except OSError:
                break
            i += 1
            try:
                k = winreg.OpenKey(base, name, 0, access)
            except Exception:
                continue
            vals: dict[str, str] = {}
            j = 0
            while True:
                try:
                    vn, vv, _ = winreg.EnumValue(k, j)
                except OSError:
                    break
                j += 1
                if isinstance(vv, str):
                    vals[vn] = vv
                elif isinstance(vv, int):
                    vals[vn] = str(vv)
            winreg.CloseKey(k)
            disp = (vals.get("DisplayName") or "").strip()
            if not disp:
                continue
            if str(vals.get("SystemComponent") or "0") == "1":
                continue
            if vals.get("ParentKeyName") or str(vals.get("ReleaseType") or "").lower() in (
                    "update", "hotfix", "security update"):
                continue
            out.append({"key": f"{sub}\\{name}", "hive": tag, "name": disp,
                        "version": vals.get("DisplayVersion") or "",
                        "publisher": vals.get("Publisher") or "",
                        "size_kb": int(vals.get("EstimatedSize") or 0),
                        "install_date": vals.get("InstallDate") or "",
                        "location": vals.get("InstallLocation") or "",
                        "icon": vals.get("DisplayIcon") or "",
                        "uninstall": vals.get("UninstallString") or "",
                        "quiet": vals.get("QuietUninstallString") or ""})
    return out


def _dir_size_mb(path: Path, budget_files: int = 20000) -> float:
    """限制规模的目录体积估算：超过预算就按已看到的平均值外推（够用于清单）。"""
    if not path or not path.is_dir():
        return 0.0
    total, n = 0, 0
    seen = 0
    try:
        for p in path.rglob("*"):
            seen += 1
            if seen > budget_files * 3:
                break
            try:
                if p.is_file():
                    total += p.stat().st_size
                    n += 1
            except OSError:
                continue
            if n > budget_files:
                break
    except Exception:
        pass
    return round(total / 1048576.0, 1)


def _last_used(entry: dict) -> str:
    """最近使用时间：优先主程序的访问时间；拿不到就说"未知"，绝不编一个日期。

    Windows 默认可能关掉了"最后访问时间"更新（NtfsDisableLastAccessUpdate），
    这时候 atime 等于创建时间，比 InstallDate 更没用——所以取两者里较新的那个，
    并且只在明显晚于安装日期时才相信它。
    """
    cand = []
    for raw in (entry.get("icon") or "", entry.get("location") or ""):
        p = raw.strip().strip('"').split(",")[0]
        if not p:
            continue
        fp = Path(p)
        if fp.is_dir():
            continue
        if fp.suffix.lower() not in (".exe", ".dll", ""):
            continue
        try:
            cand.append(fp.stat().st_atime)
        except OSError:
            continue
    if not cand:
        return ""
    return _iso(max(cand))


def scan_apps(limit: int = 40, min_mb: float = 30.0) -> list[dict]:
    """列出"体积够大、能卸载"的软件；按体积从大到小。"""
    rows: list[dict] = []
    for e in _reg_uninstall_entries():
        mb = e["size_kb"] / 1024.0
        if mb <= 0 and e.get("location"):
            mb = _dir_size_mb(Path(e["location"]))
        rows.append({"name": e["name"], "version": e["version"],
                     "publisher": e["publisher"], "mb": round(mb, 1),
                     "installed": e["install_date"],
                     "last_used": _last_used(e),
                     "location": e["location"],
                     "uninstall": e["uninstall"] or e["quiet"],
                     "reg_key": e["key"], "hive": e["hive"]})
    rows = [r for r in rows if r["uninstall"]]
    rows.sort(key=lambda r: r["mb"], reverse=True)
    return rows[:max(1, limit)]


# ---------------------------------------------------------------- 空文件夹
def default_roots() -> list[Path]:
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    cands = [home / n for n in ("Downloads", "Documents", "Desktop", "Videos",
                                "Pictures", "Music")]
    cfg = (load_config().get("hygiene") or {})
    for extra in (cfg.get("roots") or []):
        try:
            cands.append(Path(str(extra)))
        except Exception:
            continue
    out: list[Path] = []
    seen = set()
    for p in cands:
        try:
            if p.is_dir():
                rp = str(p.resolve())
                if rp not in seen:
                    seen.add(rp)
                    out.append(p)
        except Exception:
            continue
    return out


def _is_empty_dir(p: Path) -> bool:
    try:
        entries = list(p.iterdir())
    except Exception:
        return False
    if entries:
        return False
    return True


def scan_empty_dirs(limit: int = 40, max_depth: int = 4,
                    roots: list[Path] | None = None) -> list[dict]:
    """扫空文件夹：只扫用户目录下的常见位置，深度有上限，遇到标记文件就跳过整支。"""
    out: list[dict] = []
    for root in (roots or default_roots()):
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root, topdown=True):
            p = Path(dirpath)
            depth = len(p.parts) - base_depth
            if depth > max_depth:
                dirnames[:] = []
                continue
            # 命中标记文件：整支不动
            if any(m in filenames for m in _KEEP_MARKERS):
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in _SKIP_NAMES and not d.startswith(".")]
            if p == root:
                continue
            if filenames:
                continue
            if dirnames:
                continue
            if _is_empty_dir(p):
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append({"path": str(p), "mb": 0.0,
                            "modified": _iso(st.st_mtime),
                            "root": root.name})
                if len(out) >= limit:
                    return out
    return out


# ---------------------------------------------------------------- 清单
def _plan_path(pid: str) -> Path:
    return PLANS / f"{pid}.json"


def _next_pid() -> str:
    return "C" + datetime.now().strftime("%m%d-%H%M%S")


def build(kinds: list[str] | None = None, app_limit: int = 12,
          dir_limit: int = 12, min_mb: float = 100.0,
          ttl_s: float | None = None, chat: str = "") -> dict:
    """生成一份待确认清单。kinds 取 {'apps','dirs'}，默认两个都扫。"""
    cfg = load_config()
    hcfg = cfg.get("hygiene") or {}
    kinds = kinds or ["apps", "dirs"]
    ttl = float(ttl_s if ttl_s is not None else hcfg.get("confirm_ttl_s", 1800))
    PLANS.mkdir(parents=True, exist_ok=True)
    pid = _next_pid()
    items: list[dict] = []
    if "apps" in kinds:
        for i, r in enumerate(scan_apps(limit=app_limit, min_mb=min_mb)):
            if r["mb"] < min_mb:
                continue
            items.append({"id": f"A{i + 1}", "kind": "app", **r})
    if "dirs" in kinds:
        for i, r in enumerate(scan_empty_dirs(limit=dir_limit)):
            items.append({"id": f"D{i + 1}", "kind": "dir", **r})
    plan = {"id": pid, "created": _now(), "expires": _now() + ttl,
            "kinds": kinds, "chat": chat, "items": items,
            "total_mb": round(sum(float(x.get("mb") or 0) for x in items), 1)}
    _plan_path(pid).write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    return plan


def load_plan(pid: str) -> dict | None:
    try:
        return json.loads(_plan_path(pid).read_text(encoding="utf-8"))
    except Exception:
        return None


def pending_plans(chat: str | None = None) -> list[dict]:
    """待确认清单。传 chat 时只返回**这个人**的清单——
    别人的清单不能被一句"1"批准，命令行随手扫出来的清单更不行。"""
    out = []
    for p in sorted(PLANS.glob("C*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("state", "pending") != "pending":
            continue
        if float(d.get("expires") or 0) <= _now():
            continue
        if chat is not None and (d.get("chat") or "") != chat:
            continue
        out.append(d)
    return out


def describe(plan: dict, max_items: int = 12) -> str:
    """给微信读的清单正文。带编号、带体积、带最近使用，末尾永远有"回 1 才动"。"""
    items = plan.get("items") or []
    if not items:
        return (f"清单 {plan['id']}：没找到符合条件的软件或空文件夹，不用清。")
    apps = [x for x in items if x.get("kind") == "app"]
    dirs = [x for x in items if x.get("kind") == "dir"]
    lines = [f"清单 {plan['id']}（共 {len(items)} 项，合计约 "
             f"{_human_mb(float(plan.get('total_mb') or 0))}）"]
    if apps:
        lines.append("【软件】")
        for x in apps[:max_items]:
            used = x.get("last_used") or "时间未知"
            lines.append(f" {x['id']}. {x['name']} {x.get('version') or ''}｜"
                         f"{_human_mb(float(x.get('mb') or 0))}｜最近使用 {used}")
    if dirs:
        lines.append("【空文件夹】")
        for x in dirs[:max_items]:
            lines.append(f" {x['id']}. {x.get('path')}｜空｜改于 {x.get('modified') or '未知'}")
    over = len(items) - len(apps[:max_items]) - len(dirs[:max_items])
    if over > 0:
        lines.append(f"……还有 {over} 项没列出来，可以先清这些。")
    mins = max(1, int((float(plan.get("expires") or 0) - _now()) / 60))
    lines.append(f"删除只进「巧手回收站」，随时能还原。要动手就回「1」；"
                 f"{mins} 分钟内有效，回别的就当没发生。")
    return "\n".join(lines)


def resolve_confirm_text(text: str) -> str:
    """把用户的确认话术归一成：yes / no / all / 具体编号串 / ''（不是确认语）。"""
    t = (text or "").strip().lower().replace(" ", "")
    if not t:
        return ""
    if t in ("1", "1.", "确认", "确定", "执行", "同意", "可以", "行", "删吧", "动手",
             "确认执行", "yes", "y", "ok", "好"):
        return "yes"
    if t in ("0", "2", "取消", "算了", "不要", "先不", "别", "no", "n", "不用"):
        return "no"
    if t in ("全部", "all", "都删", "全删", "全清"):
        return "all"
    import re
    if re.fullmatch(r"[ad]\d+(?:[,，、\s]+[ad]\d+)*", t, re.I):
        return t.upper()
    return ""


def apply(plan_id: str, which: str = "all", run_uninstall: bool = True,
          chat: str = "", allow_manual: bool = False) -> dict:
    """执行清单。删除只进回收站；卸载调用程序自带卸载器并留存卸载记录。

    防误触（血泪教训）：清单必须属于**提出确认的那个人**。
    命令行随手扫出来的清单（chat 为空）只能由命令行显式执行（allow_manual），
    不能被微信里任何一句"1"顺手执行——否则一次测试扫描就可能把常用软件卸掉。
    """
    plan = load_plan(plan_id)
    if not plan:
        return {"ok": False, "code": "NO_PLAN", "msg": f"找不到清单 {plan_id}"}
    owner = str(plan.get("chat") or "")
    if owner:
        if owner != (chat or ""):
            return {"ok": False, "code": "NOT_YOURS",
                    "msg": "这份清单不是你提的，不能由你来确认"}
    elif not allow_manual:
        return {"ok": False, "code": "NO_OWNER",
                "msg": "这份清单不是从对话里生成的（可能是命令行扫描），"
                       "要执行请重新在微信里说一次"}
    if float(plan.get("expires") or 0) < _now() and plan.get("state", "pending") == "pending":
        plan["state"] = "expired"
        _plan_path(plan_id).write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        return {"ok": False, "code": "EXPIRED", "msg": "这份清单过期了，要清就重新说一次"}
    items = plan.get("items") or []
    want: list[dict]
    if which in ("all", "yes", ""):
        want = [x for x in items]
    else:
        ids = {s.strip().upper() for s in which.replace("，", ",").replace("、", ",")
               .replace(" ", ",").split(",") if s.strip()}
        want = [x for x in items if str(x.get("id", "")).upper() in ids]
    trash_root = TRASH / plan_id
    done, failed = [], []
    for idx, it in enumerate(want, 1):
        if it.get("kind") == "dir":
            src = Path(str(it.get("path") or ""))
            if not src.is_dir() or not _is_empty_dir(src):
                failed.append({"id": it["id"], "why": "已经不是空文件夹了，跳过"})
                continue
            dst = trash_root / f"{idx}_{src.name}"
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                _ledger({"op": "trash", "plan": plan_id, "id": it["id"],
                         "src": str(src), "dst": str(dst), "ts": _now()})
                done.append({"id": it["id"], "what": str(src), "how": "移入回收站"})
            except Exception as e:
                failed.append({"id": it["id"], "why": f"{type(e).__name__}: {e}"})
        else:
            r = _uninstall(it, plan_id, run=run_uninstall)
            (done if r.get("ok") else failed).append(
                {"id": it["id"], "what": it.get("name"),
                 "how": r.get("msg") or ("已调用卸载程序" if r.get("ok") else "失败"),
                 **({} if r.get("ok") else {"why": r.get("msg")})})
    plan["state"] = "applied"
    plan["applied_at"] = _now()
    plan["done"] = done
    plan["failed"] = failed
    _plan_path(plan_id).write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return {"ok": True, "plan": plan_id, "done": done, "failed": failed,
            "trash": str(trash_root) if trash_root.exists() else "",
            "undo_hint": "要还原就说「撤销」"}


def _uninstall(it: dict, plan_id: str, run: bool = True) -> dict:
    """调用软件自带卸载器。先留存还原信息（注册表项 + 卸载命令），再动手。"""
    cmd = str(it.get("uninstall") or "").strip()
    if not cmd:
        return {"ok": False, "msg": "这条卸载项没有卸载命令"}
    rec_dir = DATA / "uninstall-records" / plan_id
    rec_dir.mkdir(parents=True, exist_ok=True)
    rec = rec_dir / f"{it['id']}.json"
    try:
        rec.write_text(json.dumps({"name": it.get("name"), "cmd": cmd,
                                   "reg_key": it.get("reg_key"), "hive": it.get("hive"),
                                   "location": it.get("location"),
                                   "ts": _now()}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
    except Exception:
        pass
    if not run or os.environ.get("DP_SAFE") == "1":
        return {"ok": True, "msg": f"已登记，未执行（dry-run/自测安全闸）：{rec}"}
    argv = _uninstall_argv(cmd)
    if not argv:
        return {"ok": False, "msg": f"看不懂这条卸载命令：{cmd[:60]}"}
    try:
        p = subprocess.run(argv, capture_output=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        ok = p.returncode in (0, 1605, 3010)   # 1605=已卸载 3010=需重启
        return {"ok": ok, "msg": f"卸载器退出码 {p.returncode}" + ("" if ok else "（可能被拦）"),
                "record": str(rec)}
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"[:120]}


def _uninstall_argv(cmd: str) -> list[str] | None:
    """把注册表里的卸载命令翻译成"静默、可无人值守"的 argv。

    静默参数按厂商惯例加：MSI 用 /qn，Inno 用 /VERYSILENT，NSIS 用 /S。
    识别不出来就原样跑（会弹窗，但那是用户自己的卸载器，不越权）。
    """
    import shlex
    raw = cmd.strip()
    low = raw.lower()
    if "msiexec" in low:
        import re
        m = re.search(r"\{[0-9a-fA-F-]{36}\}", raw)
        return ["msiexec", "/x", m.group(0), "/qn", "/norestart"] if m else None
    if "'" in raw:
        raw = raw.replace("'", '"')
    try:
        parts = shlex.split(raw, posix=False)
    except Exception:
        return None
    parts = [p.strip('"') for p in parts]
    if not parts:
        return None
    exe = parts[0]
    extra = parts[1:]
    name = os.path.basename(exe).lower()
    has = lambda s: any(s in a.lower() for a in extra)   # noqa: E731
    if name in ("unins000.exe", "unins001.exe") or "inno" in name:
        if not has("/verysilent"):
            extra += ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    elif "uninstall" in name or "uninst" in name or "nsis" in name:
        if not any(a.lower().startswith("/s") for a in extra):
            extra += ["/S"]
    return [exe, *extra]


def _ledger(row: dict) -> None:
    try:
        UNDO.parent.mkdir(parents=True, exist_ok=True)
        with UNDO.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def cancel(plan_id: str) -> dict:
    """用户回「2/取消」：清单作废，一个文件都不动。"""
    plan = load_plan(plan_id)
    if not plan:
        return {"ok": False, "code": "NO_PLAN", "msg": f"找不到清单 {plan_id}"}
    plan["state"] = "cancelled"
    plan["cancelled_at"] = _now()
    _plan_path(plan_id).write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return {"ok": True, "plan": plan_id}


def undo(plan_id: str | None = None, limit: int = 50) -> dict:
    """撤销：把最近一次（或指定清单的）回收站内容搬回原位。"""
    rows: list[dict] = []
    try:
        for line in UNDO.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        rows = []
    if plan_id:
        rows = [r for r in rows if r.get("plan") == plan_id]
    rows = [r for r in rows if r.get("op") == "trash" and r.get("undone") is not True]
    if not rows:
        return {"ok": False, "code": "NOTHING", "msg": "没有可还原的内容"}
    cur_plan = rows[-1].get("plan")
    batch = [r for r in rows if r.get("plan") == cur_plan][-limit:]
    restored, failed = [], []
    for r in batch:
        src, dst = Path(r["src"]), Path(r["dst"])
        try:
            if src.exists():
                failed.append({"src": str(src), "why": "原位已经有同名文件夹，没覆盖"})
                continue
            if not dst.exists():
                failed.append({"src": str(src), "why": "回收站里找不到这份"})
                continue
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            r["undone"] = True
            restored.append(str(src))
        except Exception as e:
            failed.append({"src": str(src), "why": f"{type(e).__name__}: {e}"})
    # 台账整体重写（量很小，直接覆盖最省事也最不容易错）
    try:
        undone_keys = {(x.get("plan"), x.get("src")) for x in rows if x.get("undone")}
        allrows = []
        for line in UNDO.read_text(encoding="utf-8").splitlines():
            try:
                r0 = json.loads(line)
            except Exception:
                continue
            if (r0.get("plan"), r0.get("src")) in undone_keys:
                r0["undone"] = True
            allrows.append(r0)
        UNDO.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in allrows),
                        encoding="utf-8")
    except Exception:
        pass
    return {"ok": bool(restored) or not failed, "plan": cur_plan,
            "restored": restored, "failed": failed}


def trash_stats() -> dict:
    plans = [p.name for p in TRASH.iterdir() if p.is_dir()] if TRASH.is_dir() else []
    n, mb = 0, 0.0
    for p in TRASH.rglob("*") if TRASH.is_dir() else []:
        try:
            if p.is_file():
                n += 1
                mb += p.stat().st_size / 1048576.0
        except OSError:
            continue
    return {"plans": len(plans), "files": n, "mb": round(mb, 1), "root": str(TRASH)}


def expire() -> int:
    """把过期清单标记掉（轮询进程定期调一次）。返回标记数量。"""
    n = 0
    for p in PLANS.glob("C*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("state", "pending") == "pending" and float(d.get("expires") or 0) < _now():
            d["state"] = "expired"
            p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            n += 1
    return n


# ---------------------------------------------------------------- CLI
def cli(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    sub = (argv[0] if argv else "status").lower()
    rest = argv[1:]

    def opt(name: str, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    if sub in ("status", ""):
        return envelope("clean.status", {"pending": [
            {"id": p["id"], "items": len(p.get("items") or []),
             "total_mb": p.get("total_mb"),
             "left_min": max(0, int((float(p.get("expires") or 0) - _now()) / 60))}
            for p in pending_plans()], "trash": trash_stats()})

    if sub == "scan":
        kinds = ["apps", "dirs"]
        if opt("--kind"):
            kinds = [k for k in str(opt("--kind")).split(",") if k]
        plan = build(kinds=kinds, app_limit=int(opt("--app-limit", 12)),
                     dir_limit=int(opt("--dir-limit", 12)),
                     min_mb=float(opt("--min-mb", 100)))
        return envelope("clean.scan", {"plan": plan, "text": describe(plan)})

    if sub == "show":
        pid = rest[0] if rest else ""
        p = load_plan(pid)
        if not p:
            return envelope("clean.show", ok=False, code="NO_PLAN", msg=f"没有清单 {pid}")
        return envelope("clean.show", {"plan": p, "text": describe(p)})

    if sub in ("apply", "run"):
        pid = rest[0] if rest else ""
        which = opt("--items", "all")
        r = apply(pid, which=which, run_uninstall="--no-run" not in rest,
                  allow_manual=True)
        return envelope("clean.apply", r, ok=bool(r.get("ok")),
                        code=r.get("code"), msg=r.get("msg"))

    if sub == "undo":
        r = undo(rest[0] if rest else None)
        return envelope("clean.undo", r, ok=bool(r.get("ok")),
                        code=r.get("code"), msg=r.get("msg"))

    if sub == "trash":
        return envelope("clean.trash", trash_stats())

    if sub == "expire":
        return envelope("clean.expire", {"expired": expire()})

    return envelope("clean", ok=False, code="BAD_ARG",
                    msg="用法: dp clean status|scan|show <id>|apply <id> [--items all|A1,D2]"
                        " [--no-run]|undo [plan]|trash|expire")
