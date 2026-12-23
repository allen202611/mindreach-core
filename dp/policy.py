# -*- coding: utf-8 -*-
"""统一策略引擎：弹窗特征知识库 + 三态判定 + 打击升级 + 回滚 + 哈希链审计。

为什么要有这一层
----------------
0.8.0 之前，判定散在三处：adshield 按进程名/类名/标题子串，elevate 按「意图 exe +
参数指纹」，jobs 完全另开一条通道。三处各有各的白名单，用户要放行一个软件得改三个
文件，误杀时也无从解释是谁下的判断。

这一层把「一个窗口/一个提权框该不该动、动到什么程度」收成**一个函数、一份库、一条审计**：

    features(窗口) -> decide(features) -> state ∈ {allow, deny, unknown}
                                         -> action ∈ {leave, close, kill, click_allow}

设计口径（与用户要求一致）
--------------------------
* 只落特征不落截图：进程路径 + 文件哈希 + Authenticode 签名主体 + 公司/产品 + 窗口类名
  + 标题模板 + 按钮文案 + 安装目录模式 + 落地域名。截图只在本机排障时临时存在。
* 白名单优先：签名有效且发布者在 trusted_publishers 里的软件，默认放行；黑名单只处理
  「命中具体家族条目」与「无签名 + 弹窗形态」的确定性流氓。
* 默认只关窗口；同一特征在窗口期内复现到 strikes 次才升级结束进程，且升级还要过
  「非前台 / 无输入控件 / 不是宿主进程 / 可重启」四道前置。
* unknown 一律不动作，只进待判定队列，由设置页一键教成白或黑。
* 所有动作留痕：data/policy/actions.jsonl 记动作与重启参数，可 rollback。
* 审计与 elevate/jobs 同构：data/policy/audit.jsonl，prev_hash 哈希链，verify 可校验。

命名空间
--------
namespace="window"  普通桌面窗口治理（adshield / consent 用）
namespace="uac"     安全桌面提权确认（elevate 用）。uac 命名空间下 deny 只允许"取消"，
                    绝不允许 kill；unknown 在宽限期后也只许 cancel，不许 allow。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .util import DATA, ROOT, load_config
from . import elevate

DATA_DIR = DATA / "policy"
KB_PATH = ROOT / "rules" / "popup_kb.json"
AUDIT_PATH = DATA_DIR / "audit.jsonl"
ACTIONS_PATH = DATA_DIR / "actions.jsonl"
PENDING_PATH = DATA_DIR / "pending.jsonl"
CACHE_PATH = DATA_DIR / "feature_cache.json"

NS_WINDOW = "window"
NS_UAC = "uac"

STATE_ALLOW = "allow"
STATE_DENY = "deny"
STATE_UNKNOWN = "unknown"

ACTION_LEAVE = "leave"
ACTION_CLOSE = "close"
ACTION_KILL = "kill"
ACTION_CLICK_ALLOW = "click_allow"

# 标题里出现这些词，一律不动手：它们是"用户正在做事"的信号
GUARD_TITLE_KEYWORDS = [
    "另存为", "保存", "打开", "打印", "上传", "下载文件", "登录", "密码", "验证码",
    "安装", "卸载", "格式化", "删除", "支付", "付款", "确认订单", "导出", "渲染",
    "保存更改", "是否保存", "退出保存", "覆盖",
]
# 这些类名是系统/安全对话框，交给人或 elevate，不由窗口治理碰
GUARD_CLASSES = [
    "credential dialog xaml host", "consent ui", "#32770", "#32768",
    "cabinetwclass", "progman", "shell_traywnd", "windows.ui.core.corewindow",
]
# 结束进程的永久禁区：宿主/外壳，杀了会连带用户的东西
NEVER_KILL_BASENAMES = {
    "explorer", "dwm", "winlogon", "csrss", "services", "lsass", "svchost",
    "taskhostw", "sihost", "startmenuexperiencehost", "shellexperiencehost",
    "searchhost", "runtimebroker", "applicationframehost", "python", "pythonw",
    "qiaoshou", "cmd", "powershell", "pwsh", "conhost",  # 历史标识，勿改（改了会断链）：受保护进程名
}
# 允许点击的"同意"类按钮文案（白名单发布者的对话框才允许点）
ALLOW_BUTTON_TEXTS = ["允许", "是", "继续", "确定", "同意", "我知道了", "知道了",
                      "好的", "仍要继续", "打开", "登录", "上传", "开始"]
# 出现这些文案的对话框即使发布者可信也不点允许（避免替用户提交不可逆动作）
DENY_CLICK_KEYWORDS = ["删除", "卸载", "格式化", "支付", "付款", "转账", "注销", "重置",
                       "覆盖", "永久", "清空", "取消订单"]

_DEFAULT_KB = {
    "schema_version": 1,
    "kb_version": "0",
    "updated_at": "",
    "source": "builtin",
    "defaults": {"strikes_to_kill": 3, "strike_window_s": 600.0,
                 "max_actions_per_hour": 6, "unknown_policy": "leave"},
    "trusted_publishers": [],
    "entries": [],
}


def _err(msg: str) -> None:
    try:
        if sys.stderr is not None:
            sys.stderr.write(msg)
    except Exception:
        pass


def _ensure() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 知识库
def load_kb(path: Path | None = None) -> dict:
    """读知识库；坏文件不抛异常，退回空库并记录（宁可不动手，也不乱动手）。"""
    p = path or KB_PATH
    kb = json.loads(json.dumps(_DEFAULT_KB))
    if not p.exists():
        return kb
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception as e:
        _err(f"[policy] 知识库解析失败，按空库处理: {e}\n")
        return kb
    for k, v in data.items():
        if k in kb:
            kb[k] = v
    kb["entries"] = [e for e in (kb.get("entries") or []) if isinstance(e, dict)]
    return kb


def kb_fingerprint(path: Path | None = None) -> dict:
    p = path or KB_PATH
    try:
        raw = p.read_bytes()
        st = p.stat()
        return {"sha": hashlib.sha256(raw).hexdigest()[:16], "size": st.st_size,
                "mtime_ns": st.st_mtime_ns, "path": str(p)}
    except Exception:
        return {"sha": None, "size": None, "mtime_ns": None, "path": str(p)}


def kb_diff(old: dict, new: dict) -> dict:
    """两条库的条目级差异：只比 id/kind/action/命中条件，便于客户机看更新内容。"""
    def _index(kb: dict) -> dict:
        return {str(e.get("id")): e for e in (kb.get("entries") or []) if e.get("id")}

    a, b = _index(old), _index(new)
    added = [i for i in b if i not in a]
    removed = [i for i in a if i not in b]
    changed = [i for i in b if i in a and elevate._canon(a[i]) != elevate._canon(b[i])]
    return {"old_version": old.get("kb_version"), "new_version": new.get("kb_version"),
            "added": sorted(added), "removed": sorted(removed), "changed": sorted(changed),
            "count": {"added": len(added), "removed": len(removed), "changed": len(changed)}}


def save_kb(kb: dict, path: Path | None = None, bump: bool = True) -> dict:
    """原子写回知识库；默认把 kb_version 追加一个修订号。"""
    p = path or KB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    if bump:
        base = str(kb.get("kb_version") or "0")
        head, _, tail = base.partition("-")
        try:
            n = int(tail or "0") + 1
        except ValueError:
            n = 1
        kb["kb_version"] = f"{head}-{n}"
    kb["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(kb, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return {"ok": True, "kb_version": kb.get("kb_version"), "fingerprint": kb_fingerprint(p)}


# ---------------------------------------------------------------- 特征
_CACHE: dict[str, dict] = {}
_FILE_SHA: dict[str, str] = {}
_SIGNER: dict[str, dict] = {}


def _cache_load() -> None:
    if _CACHE:
        return
    try:
        if CACHE_PATH.exists():
            _CACHE.update(json.loads(CACHE_PATH.read_text(encoding="utf-8-sig")))
    except Exception:
        pass


def _cache_save() -> None:
    try:
        _ensure()
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_CACHE, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
    except Exception as e:
        _err(f"[policy] 特征缓存写入失败: {e}\n")


def title_template(title: str) -> str:
    """标题归一化：数字→#、去掉括号里的一次性串（版本号/文件名/时间/计数）。"""
    t = str(title or "")
    t = re.sub(r"[\(（\[【][^\)）\]】]{0,40}[\)）\]】]", "()", t)
    t = re.sub(r"\d+", "#", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t[:120]


def file_sha256(path: str) -> str:
    """按 (路径, mtime, size) 缓存的 sha256；大文件/读不到返回空串。"""
    if not path:
        return ""
    try:
        p = Path(path)
        st = p.stat()
    except Exception:
        return ""
    key = f"{path}|{st.st_mtime_ns}|{st.st_size}"
    if key in _FILE_SHA:
        return _FILE_SHA[key]
    if st.st_size > 200 * 1024 * 1024:
        return ""
    try:
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        val = h.hexdigest()
    except Exception:
        val = ""
    _FILE_SHA[key] = val
    return val


def signer_info(path: str) -> dict:
    """取 Authenticode 签名主体与状态（PowerShell 一次，按文件缓存到磁盘）。

    返回 {"subject": str, "thumbprint": str, "status": str, "valid": bool}。
    取不到一律 status="Unavailable"、valid=False——**没验证成功就不算有签名**。
    """
    if not path:
        return {"subject": "", "thumbprint": "", "status": "NoPath", "valid": False}
    try:
        st = Path(path).stat()
        key = f"{path}|{st.st_mtime_ns}|{st.st_size}"
    except Exception:
        return {"subject": "", "thumbprint": "", "status": "NoFile", "valid": False}
    if key in _SIGNER:
        return _SIGNER[key]
    _cache_load()
    if key in _CACHE:
        _SIGNER[key] = _CACHE[key]
        return _SIGNER[key]
    out = {"subject": "", "thumbprint": "", "status": "Unavailable", "valid": False}
    try:
        cmd = (
            "$s=Get-AuthenticodeSignature -LiteralPath '%s';"
            "if($s){ $c=$s.SignerCertificate; "
            "Write-Output ($s.Status.ToString() + '|' + $(if($c){$c.Subject}else{''}) "
            "+ '|' + $(if($c){$c.Thumbprint}else{''})) }" % str(path).replace("'", "''")
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", cmd],
            capture_output=True, timeout=20, creationflags=0x08000000)
        raw = proc.stdout or b""
        text = ""
        for enc in ("utf-8", "mbcs", "gbk"):
            try:
                text = raw.decode(enc)
                break
            except Exception:
                continue
        line = [x for x in text.strip().splitlines() if x.strip()]
        if line:
            parts = line[-1].split("|")
            out["status"] = (parts[0] or "Unknown").strip()
            out["subject"] = (parts[1] if len(parts) > 1 else "").strip()
            out["thumbprint"] = (parts[2] if len(parts) > 2 else "").strip()
            out["valid"] = out["status"] == "Valid"
    except Exception as e:
        _err(f"[policy] 取签名失败 {path}: {type(e).__name__}: {e}\n")
    _SIGNER[key] = out
    _CACHE[key] = out
    _cache_save()
    return out


def file_meta(path: str) -> dict:
    """版本资源里的公司名/产品名/文件版本（读不到给空串，不猜）。"""
    if not path:
        return {"company": "", "product": "", "version": ""}
    try:
        import win32api
        info = win32api.GetFileVersionInfo(path, "\\")
        ms, ls = info["FileVersionMS"], info["FileVersionLS"]
        version = "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        version = ""
    out = {"company": "", "product": "", "version": version}
    for field, key in (("CompanyName", "company"), ("ProductName", "product")):
        try:
            import win32api
            out[key] = str(win32api.GetFileVersionInfo(
                path, "\\StringFileInfo\\040904b0\\" + field) or "")
        except Exception:
            try:
                import win32api
                trans = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")[0]
                code = "%04x%04x" % (trans[0], trans[1])
                out[key] = str(win32api.GetFileVersionInfo(
                    path, f"\\StringFileInfo\\{code}\\{field}") or "")
            except Exception:
                out[key] = ""
    return out


def features(window: dict, with_signer: bool = True) -> dict:
    """把一个窗口 dict 归一成判定特征。缺项给空值，不编造。"""
    exe = str(window.get("exe") or "")
    title = str(window.get("title") or "")
    f = {
        "hwnd": window.get("hwnd"),
        "pid": window.get("pid"),
        "exe": exe,
        "exe_name": (Path(exe.replace("\\", "/")).name.lower()
                     if exe else str(window.get("exe_name") or "")),
        "sha256": file_sha256(exe),
        "class": str(window.get("class") or ""),
        "title": title,
        "title_template": title_template(title),
        "buttons": window.get("buttons") or [],
        "domain": window.get("domain") or "",
        "exstyle": window.get("exstyle") or 0,
        "rect": window.get("rect") or [0, 0, 0, 0],
        "foreground": bool(window.get("foreground")),
    }
    # 输入控件探测结果：True/False/None(枚举失败=不确定)；只有探测跑过才带这个字段，
    # 未探测的窗口不臆造"无输入框"；护栏对 True 与显式 None(不确定)从严处理。
    if "has_edit_field" in window:
        f["has_edit_field"] = window["has_edit_field"]
    if with_signer:
        sig = signer_info(exe)
        f["signer_subject"] = sig.get("subject", "")
        f["signer_thumbprint"] = sig.get("thumbprint", "")
        f["signature_status"] = sig.get("status", "Unavailable")
        f["signed"] = bool(sig.get("valid"))
        meta = file_meta(exe)
        f["company"] = meta.get("company", "")
        f["product"] = meta.get("product", "")
        f["file_version"] = meta.get("version", "")
    return f


# ---------------------------------------------------------------- 匹配
def _as_list(value) -> list:
    """把 "a" / ["a","b"] 统一成 list；字符串按整串处理，绝不当字符序列拆开。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [v for v in value if str(v)]
    return [value] if str(value) else []


def _glob_any(value: str, patterns) -> bool:
    v = str(value or "").lower()
    for p in _as_list(patterns):
        if fnmatch.fnmatch(v, str(p).lower()):
            return True
    return False


def _contains_any(value: str, needles) -> bool:
    v = str(value or "").lower()
    return any(str(n).lower() in v for n in _as_list(needles))


def _regex_any(value: str, patterns) -> bool:
    v = str(value or "")
    for p in _as_list(patterns):
        try:
            if re.search(str(p), v, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def match_entry(entry: dict, f: dict) -> list[str]:
    """条目是否命中；返回命中理由（空列表=未命中）。所有声明的条件必须同时成立。"""
    m = entry.get("match") or {}
    if not m:
        return []
    hits: list[str] = []
    if m.get("exe_glob") and not _glob_any(f.get("exe") or f.get("exe_name"), m["exe_glob"]):
        return []
    if m.get("exe_glob"):
        hits.append("exe_glob")
    if m.get("sha256"):
        want = {str(x).lower() for x in (m["sha256"] if isinstance(m["sha256"], list) else [m["sha256"]])}
        if (f.get("sha256") or "").lower() not in want:
            return []
        hits.append("sha256")
    if m.get("signer_subject") and not _contains_any(f.get("signer_subject"), m["signer_subject"]):
        return []
    if m.get("signer_subject"):
        hits.append("signer_subject")
    if m.get("signer_thumbprint"):
        want = {str(x).upper() for x in (m["signer_thumbprint"] if isinstance(m["signer_thumbprint"], list) else [m["signer_thumbprint"]])}
        if str(f.get("signer_thumbprint") or "").upper() not in want:
            return []
        hits.append("signer_thumbprint")
    if m.get("company") and not _contains_any(f.get("company"), m["company"]):
        return []
    if m.get("company"):
        hits.append("company")
    if m.get("product") and not _contains_any(f.get("product"), m["product"]):
        return []
    if m.get("product"):
        hits.append("product")
    if m.get("class_regex") and not _regex_any(f.get("class"), m["class_regex"]):
        return []
    if m.get("class_regex"):
        hits.append("class_regex")
    if m.get("title_regex") and not _regex_any(f.get("title"), m["title_regex"]):
        return []
    if m.get("title_regex"):
        hits.append("title_regex")
    if m.get("title_template") and not _contains_any(f.get("title_template"), m["title_template"]):
        return []
    if m.get("title_template"):
        hits.append("title_template")
    if m.get("install_dir_glob") and not _glob_any(f.get("exe"), m["install_dir_glob"]):
        return []
    if m.get("install_dir_glob"):
        hits.append("install_dir_glob")
    if m.get("domain_glob"):
        if not f.get("domain") or not _glob_any(f.get("domain"), m["domain_glob"]):
            return []
        hits.append("domain_glob")
    buttons = [str(b).lower() for b in (f.get("buttons") or [])]
    if m.get("buttons_all"):
        if not all(str(b).lower() in buttons for b in _as_list(m["buttons_all"])):
            return []
        hits.append("buttons_all")
    if m.get("buttons_any"):
        if not any(str(b).lower() in buttons for b in _as_list(m["buttons_any"])):
            return []
        hits.append("buttons_any")
    return hits or ["match?"]


# ---------------------------------------------------------------- 硬护栏
def _area(f: dict) -> int:
    try:
        r = f.get("rect") or [0, 0, 0, 0]
        return int(r[2]) * int(r[3])
    except Exception:
        return 0


def guard(f: dict, kb: dict | None = None) -> str | None:
    """硬护栏：返回不许动手的理由，None 表示可以进入判定。

    这些条件与知识库无关——再确定的广告，只要用户正在它上面打字、或它是前台窗口，
    这一轮就不动。宁可晚一轮，也不打断用户。
    """
    if f.get("foreground"):
        return "guard:foreground"
    cls = str(f.get("class") or "").lower()
    for c in GUARD_CLASSES:
        if c in cls:
            return f"guard:class:{c}"
    title = str(f.get("title") or "")
    for kw in GUARD_TITLE_KEYWORDS:
        if kw in title:
            return f"guard:title:{kw}"
    ef = f.get("has_edit_field")
    # True=有输入框；显式 None=枚举失败/不确定，从严处理；字段缺失=未探测，不臆断
    if ef is True or ("has_edit_field" in f and ef is None):
        return "guard:input_field"
    area = _area(f)
    lo = int((kb or {}).get("defaults", {}).get("min_area") or 5000)
    hi = int((kb or {}).get("defaults", {}).get("max_area") or 2000000)
    if area < lo:
        return "guard:too_small"
    if area > hi:
        return "guard:too_big"
    return None


# ---------------------------------------------------------------- 三态判定
def _publisher_allowed(f: dict, kb: dict) -> str | None:
    """签名有效且发布者在可信列表 → 返回命中的发布者串。"""
    if not f.get("signed"):
        return None
    subject = str(f.get("signer_subject") or "")
    for tp in kb.get("trusted_publishers") or []:
        needle = str(tp.get("subject_contains") or "")
        if needle and needle.lower() in subject.lower():
            return needle
    return None


def decide(features: dict, namespace: str = NS_WINDOW, kb: dict | None = None,
           context: dict | None = None) -> dict:
    """三态判定。返回 {state, action, priority, entry_id, reasons, strikes_needed}。

    优先级（数字越小越先赢；同权重多条命中取 confidence 高者，再取 id 字典序，保证可复现）：
      1  硬护栏              -> allow/leave
      10 allow 条目（具体）   -> allow/leave
      20 deny 条目（具体）    -> deny
      30 可信发布者（签名有效）-> allow（uac 下还需条目显式授予 click_allow）
      40 deny 启发式（无签名 + 弹窗形态）-> deny
      90 unknown              -> leave + 待判定队列
    """
    kb = kb or load_kb()
    f = dict(features or {})
    if not f.get("title_template") and f.get("title"):
        # 允许调用方只给原始标题：判定层自己补模板，避免各处口径不一
        f["title_template"] = title_template(f["title"])
    ctx = context or {}
    reasons: list[str] = []

    g = guard(f, kb)
    if g:
        return {"state": STATE_ALLOW, "action": ACTION_LEAVE, "priority": 1,
                "entry_id": None, "reasons": [g]}

    entries = [e for e in (kb.get("entries") or [])
               if str(e.get("namespace") or NS_WINDOW) == namespace]

    hits: list[tuple[int, dict, list[str]]] = []
    for e in entries:
        mh = match_entry(e, f)
        if not mh:
            continue
        kind = str(e.get("kind") or "deny")
        conf = str(e.get("confidence") or "medium")
        if kind == "allow":
            prio = 10 if conf != "low" else 45
        else:
            prio = 20 if conf in ("high", "critical") else 40
        hits.append((prio, e, mh))

    if hits:
        hits.sort(key=lambda t: (t[0], 0 if str(t[1].get("confidence")) in ("critical",) else 1,
                                 str(t[1].get("id"))))
        prio, entry, mh = hits[0]
        kind = str(entry.get("kind") or "deny")
        action = str(entry.get("action") or (ACTION_LEAVE if kind == "allow" else ACTION_CLOSE))
        if namespace == NS_UAC and action == ACTION_KILL:
            action = "cancel"   # uac 命名空间永不允许杀进程
        state = STATE_ALLOW if kind == "allow" else STATE_DENY
        return {"state": state, "action": action, "priority": prio,
                "entry_id": entry.get("id"), "reasons": mh,
                "strikes_needed": int(entry.get("strikes") or
                                      (kb.get("defaults") or {}).get("strikes_to_kill") or 3),
                "entry_rationale": entry.get("rationale", "")}

    pub = _publisher_allowed(f, kb)
    if pub:
        if namespace == NS_UAC and not ctx.get("uac_click_allow"):
            # 提权框：可信发布者也只能进 unknown（要条目显式授权才点允许）
            return {"state": STATE_UNKNOWN, "action": ACTION_LEAVE, "priority": 30,
                    "entry_id": None, "reasons": [f"trusted_publisher:{pub}", "uac 需条目授权"]}
        return {"state": STATE_ALLOW, "action": ACTION_LEAVE, "priority": 30,
                "entry_id": None, "reasons": [f"trusted_publisher:{pub}"]}

    # 40：无签名 + 弹窗形态（顶置/工具窗口/无标题或推广标题），确定性流氓的通用形态。
    #     只在窗口命名空间用：提权框的"该不该点是"由 elevate 的宽限/取消逻辑管，
    #     这里若给 deny+close，等于让策略去关 UAC 框，越界。
    #     注意：只有"确认无签名"（signed is False 且签名状态已知）才算，没取过签名
    #     （None）不能当无签名——否则 L1 阶段会把有签名的正经软件判成流氓。
    if namespace == NS_WINDOW and f.get("signed") is False:
        ex = int(f.get("exstyle") or 0)
        topmost = bool(ex & 0x8)
        tool = bool(ex & 0x80)
        noact = bool(ex & 0x08000000)
        low_title = str(f.get("title_template") or "")
        ad_form = (topmost or tool or noact) and 5000 <= _area(f) <= 1400000
        if ad_form and not low_title:
            return {"state": STATE_DENY, "action": ACTION_CLOSE, "priority": 40,
                    "entry_id": None, "reasons": ["heuristic:unsigned+adform+untitled"],
                    "strikes_needed": 2}
        if ad_form:
            return {"state": STATE_UNKNOWN, "action": ACTION_LEAVE, "priority": 41,
                    "entry_id": None,
                    "reasons": ["heuristic:unsigned+adform", "标题非空，需人工教一次"]}

    return {"state": STATE_UNKNOWN, "action": ACTION_LEAVE, "priority": 90,
            "entry_id": None, "reasons": ["no_entry_match"]}


def decide_uac(prompt_features: dict, kb: dict | None = None) -> dict:
    """提权框判定：只认 uac 命名空间条目；没有条目就是 unknown（→ 宽限后取消）。"""
    return decide(prompt_features, namespace=NS_UAC, kb=kb, context={"uac_click_allow": True})


# ---------------------------------------------------------------- 打击次数
_STRIKES: dict[str, list[float]] = {}


def strike_key(entry_id: str | None, f: dict) -> str:
    return "|".join([str(entry_id or "heuristic"),
                     str(f.get("sha256") or f.get("exe_name") or ""),
                     str(f.get("title_template") or "")])


def note_strike(key: str, window_s: float = 600.0) -> int:
    now = time.time()
    rec = [t for t in _STRIKES.get(key, []) if now - t <= window_s]
    rec.append(now)
    _STRIKES[key] = rec
    return len(rec)


def strikes_seen(key: str) -> int:
    return len(_STRIKES.get(key, []))


def can_kill(f: dict) -> tuple[bool, str]:
    """结束进程前的四道前置：非前台 / 无输入控件 / 非宿主 / 可重启。"""
    if f.get("foreground"):
        return False, "foreground"
    ef = f.get("has_edit_field")
    # True=有输入框；显式 None=枚举失败/不确定，从严处理；字段缺失=未探测，不臆断
    if ef is True or ("has_edit_field" in f and ef is None):
        return False, "input_field"
    if str(f.get("exe_name") or "") in NEVER_KILL_BASENAMES:
        return False, f"never_kill:{f.get('exe_name')}"
    if not f.get("exe") or not Path(str(f.get("exe"))).exists():
        return False, "exe_missing"
    if f.get("is_host_process"):
        return False, "host_process"
    return True, "ok"


# ---------------------------------------------------------------- 审计链
def _last_hash(path: Path) -> str:
    if not path.exists():
        return "0" * 64
    last = ""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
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
    """追加一条与 elevate/jobs 同构的哈希链审计。"""
    _ensure()
    rec = {"ts": round(time.time(), 3), "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "kind": kind, "code": code, "prev_hash": _last_hash(AUDIT_PATH), **body}
    rec["hash"] = elevate._sha256_bytes(elevate._canon(rec).encode("utf-8"))
    try:
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        # 审计写失败不能静默吞掉：信封留 audit_lost 标记并带错误码，便于上层交人
        rec["audit_lost"] = True
        rec["audit_code"] = "AUDIT_WRITE_FAIL"
        rec["audit_err"] = f"{type(e).__name__}: {e}"
        _err(f"[policy] 审计写入失败: {e}\n")
    return rec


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
            if elevate._sha256_bytes(elevate._canon(rec).encode("utf-8")) != str(h):
                return {"ok": False, "count": count, "broken_at": count + 1,
                        "reason": "hash 不符"}
            prev = h
            count += 1
    except Exception as e:
        return {"ok": False, "count": count, "reason": f"{type(e).__name__}: {e}"}
    return {"ok": True, "count": count}


def tail_audit(n: int = 20) -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    try:
        lines = [x for x in AUDIT_PATH.read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, n):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


# ---------------------------------------------------------------- 动作与回滚
def record_action(f: dict, verdict: dict, done: bool, how: str,
                  extra: dict | None = None) -> dict:
    """记一条可回滚动作。kill 必须带 exe/args/cwd 才可能重启。"""
    _ensure()
    rec = {
        "id": new_action_id(),
        "ts": round(time.time(), 3),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "hwnd": f.get("hwnd"), "pid": f.get("pid"),
        "exe": f.get("exe"), "exe_name": f.get("exe_name"),
        "title": f.get("title"), "class": f.get("class"),
        "entry_id": verdict.get("entry_id"), "state": verdict.get("state"),
        "action": how, "done": bool(done),
        "args": (extra or {}).get("args") or [],
        "cwd": (extra or {}).get("cwd") or "",
        "rollback": None,
    }
    try:
        with ACTIONS_PATH.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        _err(f"[policy] 动作记录写入失败: {e}\n")
    audit("action", "DONE" if done else "FAILED", {k: rec[k] for k in
          ("id", "action", "entry_id", "exe", "title", "hwnd", "pid")})
    return rec


def new_action_id() -> str:
    import secrets
    return secrets.token_hex(8)


def actions(n: int = 20) -> list[dict]:
    if not ACTIONS_PATH.exists():
        return []
    try:
        lines = [x for x in ACTIONS_PATH.read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, n):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def find_action(action_id: str) -> dict | None:
    for rec in actions(2000):
        if rec.get("id") == action_id:
            return rec
    return None


def rollback(action_id: str) -> dict:
    """撤回一次动作：隐藏/关闭的窗口重新显示；已结束的进程按记录重启。"""
    rec = find_action(action_id)
    if not rec:
        return {"ok": False, "code": "NOT_FOUND", "id": action_id}
    if rec.get("rollback"):
        return {"ok": False, "code": "ALREADY", "id": action_id,
                "rollback": rec.get("rollback")}

    how = rec.get("action")
    result = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ok": False, "how": how}
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = int(rec.get("hwnd") or 0)
        pid_alive = _pid_alive(int(rec.get("pid") or 0))
        if how in (ACTION_CLOSE, "hide") and hwnd and user32.IsWindow(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)
            result.update(ok=bool(user32.IsWindowVisible(hwnd)), via="show_window")
        elif how == ACTION_KILL or (how == ACTION_CLOSE and not pid_alive):
            exe = str(rec.get("exe") or "")
            if not exe or not Path(exe).exists():
                result.update(error="exe_missing")
            else:
                args = [str(a) for a in (rec.get("args") or [])]
                cwd = str(rec.get("cwd") or "") or str(Path(exe).parent)
                subprocess.Popen([exe, *args], cwd=cwd, close_fds=True,
                                 creationflags=0x00000008 | 0x08000000)  # DETACHED|NO_WINDOW
                result.update(ok=True, via="relaunch", args=args, cwd=cwd)
        else:
            result.update(error="window_gone_and_pid_dead")
    except Exception as e:
        result.update(error=f"{type(e).__name__}: {e}")

    try:
        with ACTIONS_PATH.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps({"id": action_id, "ts": round(time.time(), 3),
                                 "rollback": result}, ensure_ascii=False) + "\n")
    except Exception:
        pass
    audit("rollback", "OK" if result.get("ok") else "FAIL",
          {"action_id": action_id, "how": how, "result": result})
    return {"ok": bool(result.get("ok")), "id": action_id, "rollback": result}


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        import psutil
        return psutil.Process(pid).is_running()
    except Exception:
        return False


# ---------------------------------------------------------------- 待判定队列
def push_pending(f: dict, verdict: dict) -> None:
    _ensure()
    _cache_load()
    sig = elevate._sha256_bytes(elevate._canon(
        {"exe": f.get("exe"), "title": f.get("title_template"),
         "class": f.get("class")}).encode("utf-8"))[:16]
    rec = {"sig": sig, "ts": round(time.time(), 3),
           "exe": f.get("exe"), "exe_name": f.get("exe_name"),
           "title": f.get("title"), "class": f.get("class"),
           "sha256": f.get("sha256"), "signer": f.get("signer_subject"),
           "signed": f.get("signed"), "reasons": verdict.get("reasons")}
    seen = {r.get("sig") for r in pending(500)}
    if sig in seen:
        return
    try:
        with PENDING_PATH.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        _err(f"[policy] 待判定写入失败: {e}\n")


def pending(n: int = 50) -> list[dict]:
    if not PENDING_PATH.exists():
        return []
    try:
        lines = [x for x in PENDING_PATH.read_text(encoding="utf-8").splitlines() if x.strip()]
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, n):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def prune_pending(kb: dict | None = None) -> int:
    """把"已经能判出来"的待判定清掉。

    为什么要这一步：pending 是历史流水，知识库一更新（比如把旧白名单导进来），
    昨天认不出的正经软件今天就能认出是 allow。不清理的话设置页会一直摆着一堆
    早就不是问题的条目，客户以为自己在被骚扰。
    """
    recs = pending(5000)
    if not recs:
        return 0
    kb = kb or load_kb()
    keep = []
    for r in recs:
        f = {"exe": r.get("exe"), "exe_name": r.get("exe_name"),
             "title": r.get("title"), "class": r.get("class"),
             "rect": [0, 0, 400, 300], "exstyle": 0,
             "buttons": [], "signer_subject": r.get("signer") or "",
             "signed": r.get("signed")}
        v = decide(f, NS_WINDOW, kb=kb)
        if v["state"] == STATE_UNKNOWN:
            keep.append(r)
    if len(keep) != len(recs):
        _ensure()
        try:
            PENDING_PATH.write_text("".join(
                json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in keep),
                encoding="utf-8")
        except Exception:
            pass
    return len(keep)


def clear_pending(sig: str | None = None) -> int:
    recs = pending(5000)
    if sig:
        recs = [r for r in recs if r.get("sig") != sig]
    else:
        recs = []
    _ensure()
    try:
        PENDING_PATH.write_text("".join(
            json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in recs),
            encoding="utf-8")
    except Exception:
        pass
    return len(recs)


def teach(sig: str, kind: str, action: str | None = None, note: str = "") -> dict:
    """把一条待判定教成白或黑：写成知识库条目（exe 绝对路径 + 标题模板）。"""
    rec = next((r for r in pending(5000) if r.get("sig") == sig), None)
    if not rec:
        return {"ok": False, "code": "NOT_FOUND", "sig": sig}
    kb = load_kb()
    eid = f"{kind}.taught.{rec.get('exe_name') or 'unknown'}.{sig[:6]}"
    entry = {
        "id": eid, "kind": kind, "namespace": NS_WINDOW,
        "match": {"exe_glob": str(rec.get("exe") or rec.get("exe_name") or "")},
        "action": action or (ACTION_LEAVE if kind == "allow" else ACTION_CLOSE),
        "strikes": 3 if kind == "deny" else 0,
        "confidence": "high", "expires_at": None,
        "rationale": note or f"用户从待判定队列教成 {kind}",
        "evidence_ref": f"pending#{sig}",
    }
    if rec.get("title_template"):
        entry["match"]["title_template"] = rec["title_template"]
    kb["entries"] = [e for e in kb["entries"] if e.get("id") != eid] + [entry]
    res = save_kb(kb)
    clear_pending(sig)
    audit("teach", kind.upper(), {"sig": sig, "entry": eid, "exe": rec.get("exe")})
    return {"ok": True, "entry": entry, **res}


# ---------------------------------------------------------------- 状态视图
def status(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    kb = load_kb()
    pcfg = (cfg.get("policy") or {})
    today = time.strftime("%Y-%m-%d")
    acts = [a for a in actions(500) if str(a.get("iso", "")).startswith(today) and a.get("action")]
    return {
        "kb_version": kb.get("kb_version"),
        "kb_fingerprint": kb_fingerprint(),
        "entries": len(kb.get("entries") or []),
        "trusted_publishers": len(kb.get("trusted_publishers") or []),
        "namespace_counts": {
            ns: sum(1 for e in kb.get("entries") or []
                    if str(e.get("namespace") or NS_WINDOW) == ns)
            for ns in (NS_WINDOW, NS_UAC)},
        "pending": len(pending(200)),
        "today": {"actions": len(acts),
                  "closed": sum(1 for a in acts if a.get("action") in (ACTION_CLOSE, "hide")),
                  "killed": sum(1 for a in acts if a.get("action") == ACTION_KILL),
                  "clicked": sum(1 for a in acts if a.get("action") == ACTION_CLICK_ALLOW)},
        "mode": str(pcfg.get("mode") or "kb"),
        "audit": verify_audit(),
        "recent": tail_audit(5),
    }


# ---------------------------------------------------------------- CLI
def cli(argv: list[str]) -> dict:
    import argparse
    from .util import envelope
    p = argparse.ArgumentParser(prog="dp policy", add_help=True)
    p.add_argument("action", choices=["status", "kb", "decide", "pending", "teach",
                                      "actions", "rollback", "audit", "verify", "import",
                                      "prune"])
    p.add_argument("--sig", default="")
    p.add_argument("--kind", default="deny")
    p.add_argument("--note", default="")
    p.add_argument("--id", default="")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--exe", default="")
    p.add_argument("--title", default="")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("policy", ok=False, code="BAD_ARGS")

    if a.action == "status":
        return envelope("policy.status", status())
    if a.action == "kb":
        kb = load_kb()
        return envelope("policy.kb", {"kb_version": kb.get("kb_version"),
                                      "entries": len(kb["entries"]),
                                      "fingerprint": kb_fingerprint(),
                                      "trusted": kb.get("trusted_publishers")})
    if a.action == "decide":
        w = {"exe": a.exe, "title": a.title}
        f = features(w)
        v = decide(f)
        return envelope("policy.decide", {"features": f, "verdict": v})
    if a.action == "pending":
        return envelope("policy.pending", {"records": pending(a.n)})
    if a.action == "teach":
        if not a.sig:
            return envelope("policy.teach", ok=False, code="SIG_REQUIRED")
        r = teach(a.sig, a.kind, note=a.note)
        return envelope("policy.teach", r, ok=bool(r.get("ok")))
    if a.action == "actions":
        return envelope("policy.actions", {"records": actions(a.n)})
    if a.action == "rollback":
        if not a.id:
            return envelope("policy.rollback", ok=False, code="ID_REQUIRED")
        r = rollback(a.id)
        return envelope("policy.rollback", r, ok=bool(r.get("ok")))
    if a.action == "audit":
        return envelope("policy.audit", {"records": tail_audit(a.n)})
    if a.action == "verify":
        v = verify_audit()
        return envelope("policy.verify", v, ok=bool(v.get("ok")))
    if a.action == "import":
        r = import_legacy()
        return envelope("policy.import", r, ok=bool(r.get("ok")))
    if a.action == "prune":
        n = prune_pending()
        return envelope("policy.prune", {"kept": n})
    return envelope("policy", ok=False, code="BAD_OP")


# ---------------------------------------------------------------- 迁移旧规则
def import_legacy(path: Path | None = None) -> dict:
    """把 rules/adshield.json 的老名单迁成知识库条目（不删原文件，可回退）。

    迁移口径：
      * process_blacklist -> deny 条目，match.exe_glob="*<name>.exe"，action=close
      * class_blacklist   -> deny 条目，match.class_regex
      * whitelist_process -> allow 条目，match.exe_glob
      * title_keywords    -> 不进条目（太宽），只并入 defaults.legacy_title_keywords，
                             由 consent 的启发式层使用
    """
    src = path or (ROOT / "rules" / "adshield.json")
    if not src.exists():
        return {"ok": False, "code": "NO_LEGACY"}
    try:
        old = json.loads(src.read_text(encoding="utf-8-sig"))
    except Exception as e:
        return {"ok": False, "code": "BAD_LEGACY", "msg": str(e)}
    kb = load_kb()
    have = {str(e.get("id")) for e in kb["entries"]}
    added = 0
    for name in old.get("process_blacklist") or []:
        eid = f"deny.legacy.{name}"
        if eid in have:
            continue
        # 迁移口径要保守：老名单是按进程名命中的 hide（移出屏幕，可逆）；
        # 迁过来仍用 hide + medium（优先级 40），不因为搬了家就升级成 close。
        kb["entries"].append({
            "id": eid, "kind": "deny", "namespace": NS_WINDOW,
            "match": {"exe_glob": f"*{name}.exe"}, "action": "hide",
            "strikes": 0, "confidence": "medium", "expires_at": None,
            "rationale": "由 rules/adshield.json 的 process_blacklist 迁入（保持原 hide 动作）",
            "evidence_ref": "rules/adshield.json#process_blacklist"})
        added += 1
    for name in old.get("class_blacklist") or []:
        eid = f"deny.legacy.class.{name}"
        if eid in have:
            continue
        kb["entries"].append({
            "id": eid, "kind": "deny", "namespace": NS_WINDOW,
            "match": {"class_regex": f"(?i)^{re.escape(name)}$"}, "action": ACTION_CLOSE,
            "strikes": 3, "confidence": "high", "expires_at": None,
            "rationale": "由 rules/adshield.json 的 class_blacklist 迁入（广告类名，命中即可关）",
            "evidence_ref": "rules/adshield.json#class_blacklist"})
        added += 1
    for name in old.get("whitelist_process") or []:
        eid = f"allow.legacy.{name}"
        if eid in have:
            continue
        kb["entries"].append({
            "id": eid, "kind": "allow", "namespace": NS_WINDOW,
            "match": {"exe_glob": f"*{name}.exe"}, "action": ACTION_LEAVE,
            "strikes": 0, "confidence": "high", "expires_at": None,
            "rationale": "由 rules/adshield.json 的 whitelist_process 迁入",
            "evidence_ref": "rules/adshield.json#whitelist_process"})
        added += 1
    defaults = kb.setdefault("defaults", {})
    defaults["legacy_title_keywords"] = list(old.get("title_keywords") or []) + \
        list(old.get("strong_title_keywords") or [])
    defaults["legacy_whitelist_title"] = list(old.get("whitelist_title_keywords") or [])
    if old.get("min_area"):
        defaults["min_area"] = int(old["min_area"])
    if old.get("max_area"):
        defaults["max_area"] = int(old["max_area"])
    if not kb.get("trusted_publishers"):
        kb["trusted_publishers"] = [
            {"subject_contains": "Microsoft Corporation", "note": "内置：系统组件"},
            {"subject_contains": "Microsoft Windows", "note": "内置：Windows 组件"},
        ]
    kb.setdefault("source", "import:rules/adshield.json")
    if not str(kb.get("kb_version") or "0").startswith(time.strftime("%Y.%m.%d")):
        kb["kb_version"] = f"{time.strftime('%Y.%m.%d')}-0"
    res = save_kb(kb, bump=added > 0)
    audit("import", "LEGACY", {"added": added, "kb_version": res.get("kb_version")})
    return {"ok": True, "added": added, **res}


# ---------------------------------------------------------------- 自检
def selftest() -> dict:
    """纯离线：构造特征字典，断言三态与优先级，不依赖真实弹窗。"""
    kb = {
        "kb_version": "t-1",
        "defaults": {"strikes_to_kill": 3, "unknown_policy": "leave"},
        "trusted_publishers": [{"subject_contains": "Adobe Inc."}],
        "entries": [
            {"id": "deny.tray", "kind": "deny", "namespace": NS_WINDOW,
             "match": {"exe_glob": "*douyin_tray.exe"}, "action": ACTION_CLOSE,
             "strikes": 3, "confidence": "high"},
            {"id": "allow.edit", "kind": "allow", "namespace": NS_WINDOW,
             "match": {"exe_glob": "*premiere*.exe"}, "action": ACTION_LEAVE,
             "confidence": "high"},
            {"id": "uac.mspaint", "kind": "allow", "namespace": NS_UAC,
             "match": {"exe_glob": "*mspaint.exe"}, "action": ACTION_CLICK_ALLOW,
             "confidence": "high"},
        ],
    }
    base = {"rect": [0, 0, 400, 200], "exstyle": 0x8, "buttons": ["是", "否"]}
    cases = []

    def run(name, f, ns=NS_WINDOW, expect_state=None, expect_action=None):
        v = decide(f, ns, kb=kb)
        ok = (expect_state is None or v["state"] == expect_state) and \
             (expect_action is None or v["action"] == expect_action)
        cases.append({"case": name, "ok": ok, "got": {"state": v["state"],
                                                      "action": v["action"],
                                                      "prio": v["priority"],
                                                      "reasons": v["reasons"]}})
        return v

    run("blacklist_close", {**base, "exe": r"C:\x\douyin_tray.exe"},
        expect_state=STATE_DENY, expect_action=ACTION_CLOSE)
    run("whitelist_entry_wins", {**base, "exe": r"C:\x\premiere.exe",
                                 "title": "限时福利 立即下载"},
        expect_state=STATE_ALLOW)
    run("trusted_publisher", {**base, "exe": r"C:\y\a.exe",
                              "signed": True, "signer_subject": "CN=Adobe Inc., O=Adobe"},
        expect_state=STATE_ALLOW)
    run("guard_foreground", {**base, "exe": r"C:\x\douyin_tray.exe", "foreground": True},
        expect_state=STATE_ALLOW, expect_action=ACTION_LEAVE)
    run("guard_save_title", {**base, "exe": r"C:\x\douyin_tray.exe", "title": "另存为"},
        expect_state=STATE_ALLOW)
    run("guard_input_field", {**base, "exe": r"C:\x\douyin_tray.exe",
                              "has_edit_field": True}, expect_state=STATE_ALLOW)
    run("unsigned_adform_untitled", {**base, "exe": r"C:\z\b.exe", "title": "",
                                     "signed": False},
        expect_state=STATE_DENY, expect_action=ACTION_CLOSE)
    run("unsigned_titled_adform", {**base, "exe": r"C:\z\c.exe", "title": "每日签到",
                                   "signed": False}, expect_state=STATE_UNKNOWN)
    run("unknown_plain", {**base, "exe": r"C:\z\d.exe", "title": "记事本",
                          "signed": False, "exstyle": 0},
        expect_state=STATE_UNKNOWN, expect_action=ACTION_LEAVE)
    run("uac_allow_entry", {**base, "exe": r"C:\Windows\System32\mspaint.exe"},
        ns=NS_UAC, expect_state=STATE_ALLOW, expect_action=ACTION_CLICK_ALLOW)
    run("uac_unknown_publisher", {**base, "exe": r"C:\Windows\System32\cmd.exe",
                                  "signed": True,
                                  "signer_subject": "CN=Microsoft Windows"},
        ns=NS_UAC, expect_state=STATE_UNKNOWN)
    run("uac_never_kill", {**base, "exe": r"C:\x\douyin_tray.exe",
                           "title_template": ""}, ns=NS_UAC,
        expect_state=STATE_UNKNOWN)

    # 打击计数
    k = strike_key("deny.tray", {"sha256": "aa", "title_template": "t"})
    n1 = note_strike(k, 600)
    n2 = note_strike(k, 600)
    cases.append({"case": "strike_counter", "ok": n1 == 1 and n2 == 2, "got": [n1, n2]})
    # 杀进程前置
    ok1, why1 = can_kill({"foreground": True, "exe": __file__, "exe_name": "x"})
    ok2, why2 = can_kill({"exe": __file__, "exe_name": "x"})
    cases.append({"case": "kill_guard_foreground", "ok": (not ok1) and why1 == "foreground",
                  "got": why1})
    cases.append({"case": "kill_guard_host", "ok": not can_kill(
        {"exe": __file__, "exe_name": "explorer"})[0], "got": "explorer"})
    cases.append({"case": "kill_ok", "ok": ok2, "got": why2})
    # 标题模板
    cases.append({"case": "title_template",
                  "ok": title_template("今日特惠 12:30 (v3.2)") == "今日特惠 #:# ()",
                  "got": title_template("今日特惠 12:30 (v3.2)")})
    # 差异
    d = kb_diff(kb, {**kb, "kb_version": "t-2", "entries": kb["entries"][:2]})
    cases.append({"case": "kb_diff", "ok": d["count"]["removed"] == 1,
                  "got": d["count"]})
    bad = [c for c in cases if not c["ok"]]
    return {"ok": not bad, "total": len(cases), "failed": len(bad), "cases": cases}


if __name__ == "__main__":
    r = selftest()
    print(json.dumps({"ok": r["ok"], "total": r["total"], "failed": r["failed"],
                      "cases": [c for c in r["cases"] if not c["ok"]]},
                     ensure_ascii=False, indent=2))
    sys.exit(0 if r["ok"] else 1)
