# -*- coding: utf-8 -*-
"""L0 规则库：加载 / 校验 / 匹配 / 验收 / 命令行。

设计说明见 docs/L0-RULES-DESIGN.md（schema v1）。三个原则：

1. **零成本**：命中即执行，不出网、不调模型。本模块不 import 任何网络库。
2. **可校验**：规则是数据，不是代码。每条都要过 doctor 的 12 项检查，
   并且自带 hit/miss 样本——正则写宽了当场就能看出来。
3. **不越权**：L0 只决定"做什么"，不决定"能不能做"。每一步仍然逐条走
   planner 的安全门（Gate）；本模块也不碰别人的窗口（弹窗归 policy）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .util import LOGDIR, ROOT, VERSION, envelope, now_iso

SCHEMA = 1

# 行协议白名单：只允许"确定性、不猜坐标"的动作
VERBS = {"open", "key", "type", "wait", "waitfor", "focus", "clipboard",
         "shot", "done"}
# 明确禁止：坐标类、交互类、外部通道类（理由见设计说明 §5）
BANNED_VERBS = {"click", "dclick", "rclick", "drag", "scroll", "move",
                "ask", "ext", "uia", "clickref", "actref"}
#: 动词 -> 授权能力（远程执行时按此过四级闸门；本地控制台不拦）
VERB_CAP = {"open": "rule", "key": "action", "type": "action", "wait": "rule",
            "waitfor": "rule", "focus": "action", "clipboard": "action",
            "shot": "screenshot", "done": "digest"}


def is_known_verb(verb: str | None) -> bool:
    """动词必须在白名单内；未知 / 空动词一律判否（fail-closed，不静默通过）。"""
    return bool(verb) and verb in VERBS and verb not in BANNED_VERBS
CHECK_KINDS = {"window", "window_gone", "clipboard", "file", "process"}
# 验收通道（对齐 OpenAdapt 的"每条动作标注怎么验的"）
CHECK_VIA = {"same_screen", "reopened", "separate_session",
             "system_of_record", "caller_check"}

ID_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
# 危险命令：一旦进规则库，等于给了零成本路径一个后门
DANGER_RE = re.compile(
    r"(?:^|[\s\"'/])(?:format|diskpart|shutdown|bcdedit|vssadmin|cipher\s+/w|"
    r"net\s+user|reg\s+delete|del\s+/[fsq]|rd\s+/s|taskkill\s+/f\s+/im\s+explorer)",
    re.I)
# 会执行任意命令的目标：槽位不许喂进这些
SHELL_TARGETS = ("cmd", "powershell", "pwsh", "wt", "bash", "wsl", "cscript",
                 "wscript", "mshta", "rundll32", "regsvr32")
# 嵌套量词的灾难性回溯形态（旧版静态正则，只认「组内量词 + 组后量词」一种写法，
# 会漏 (?:a|a)*、((?:a|a))*、{0,} 这些形态；保留它只为向后兼容，判定已改用
# 下面的 catastrophic() 结构扫描——见 _probe/redteam/finding.md C2）。
CATA_RE = re.compile(r"\((?:[^()]*[*+]|(?:\?:)?[^()]*\|[^()]*)\)\s*[*+]")
# 入库压测：22 字符对抗串超过这个毫秒数即判慢正则（实测 (?:a|a)* 形态在 22 字符约 400ms）
SLOW_MS = 50.0


# ------------------------------------------------ 灾难性回溯：结构扫描
# 把一个「会被重复量词修饰的分组」拆出组体，组体满足任一条件即判危险：
#   1) 顶层交替（a|a、a|b）——每次迭代多种切法，回溯指数级；
#   2) 组体可匹配空串（a*、a?、空组）——迭代次数不受字符数约束；
#   3) 组体里有被重复量词修饰的原子（(a+)+、(\w+\s?)+）——嵌套量词；
#   4) 组体里嵌着带顶层交替的分组（((?:a|a))*）——交替被外层重复放大。
# 环视（?= ?! ?<= ?<!）、注释 (?#)、内联旗标 (?i:…) 是零宽/元信息，既不算
# 「可重复分组」，也不计入组体原子（否则 (?:(?!然后|再)[^\r\n])+ 会误报）。

def _class_end(p: str, i: int) -> int:
    """p[i]=='[' → 返回字符类结束的 ']' 下标；不闭合返回 -1。"""
    j = i + 1
    if j < len(p) and p[j] == "^":
        j += 1
    if j < len(p) and p[j] == "]":          # []a] 里的第一个 ] 是字面字符
        j += 1
    while j < len(p):
        if p[j] == "\\":
            j += 2
            continue
        if p[j] == "]":
            return j
        j += 1
    return -1


def _group_end(p: str, i: int) -> int:
    """p[i]=='(' → 返回配对的 ')' 下标；不闭合返回 -1。"""
    depth = 0
    j = i
    while j < len(p):
        c = p[j]
        if c == "\\":
            j += 2
            continue
        if c == "[":
            e = _class_end(p, j)
            if e < 0:
                return -1
            j = e + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return -1


def _quant_at(p: str, i: int) -> tuple[str, int]:
    """读一个量词（含懒惰后缀），返回 (量词, 新下标)；没有量词返回 ("", i)。"""
    if i >= len(p):
        return "", i
    c = p[i]
    if c in "*+?":
        q, i = c, i + 1
    elif c == "{":
        e = p.find("}", i)
        if e < 0:
            return "", i
        q, i = p[i:e + 1], e + 1
    else:
        return "", i
    if i < len(p) and p[i] == "?":
        q, i = q + "?", i + 1
    return q, i


def _quant_repeat(q: str) -> bool:
    """量词是否可能重复多次（? 与 {0,1} 不算）。"""
    if not q:
        return False
    if q[0] in "*+":
        return True
    if q[0] == "{":
        body = q[1:q.find("}")] if "}" in q else ""
        try:
            if "," in body:
                hi = body.split(",", 1)[1].strip()
                return hi == "" or int(hi) > 1
            return int(body.strip()) > 1
        except Exception:
            return False
    return False


def _quant_min0(q: str) -> bool:
    """量词是否允许零次（* ? {0,n}）→ 该原子不强制消耗字符。"""
    if not q:
        return False
    if q[0] in "*?":
        return True
    if q[0] == "{":
        body = q[1:q.find("}")] if "}" in q else ""
        try:
            return int(body.split(",", 1)[0].strip()) == 0
        except Exception:
            return False
    return False


def _split_alt(body: str) -> list[str]:
    """按顶层 '|' 切分支（组、字符类、转义整体跳过）。"""
    out: list[str] = []
    cur: list[str] = []
    j = 0
    while j < len(body):
        c = body[j]
        if c == "\\":
            cur.append(body[j:j + 2])
            j += 2
            continue
        if c == "[":
            e = _class_end(body, j)
            e = len(body) - 1 if e < 0 else e
            cur.append(body[j:e + 1])
            j = e + 1
            continue
        if c == "(":
            e = _group_end(body, j)
            e = len(body) - 1 if e < 0 else e
            cur.append(body[j:e + 1])
            j = e + 1
            continue
        if c == "|":
            out.append("".join(cur))
            cur = []
            j += 1
            continue
        cur.append(c)
        j += 1
    out.append("".join(cur))
    return out


def _atoms(branch: str) -> list[tuple[str, str]]:
    """拆顶层原子 → [(token, quant)]；token 为 '(...)' / '[...]' / '\\x' / 单字符。"""
    items: list[tuple[str, str]] = []
    j = 0
    while j < len(branch):
        c = branch[j]
        if c == "\\":
            tok, j = branch[j:j + 2], j + 2
        elif c == "[":
            e = _class_end(branch, j)
            e = len(branch) - 1 if e < 0 else e
            tok, j = branch[j:e + 1], e + 1
        elif c == "(":
            e = _group_end(branch, j)
            e = len(branch) - 1 if e < 0 else e
            tok, j = branch[j:e + 1], e + 1
        elif c in "^$":
            items.append((c, ""))
            j += 1
            continue
        else:
            tok, j = c, j + 1
        q, j = _quant_at(branch, j)
        items.append((tok, q))
    return items


def _group_kind(tok: str) -> str:
    """'look'（环视/注释/旗标/反向引用）还是 'cap'（真会消费字符的分组）。"""
    inner = tok[1:] if tok.startswith("(") else ""
    if inner.startswith("?:") or inner.startswith("?P<") or inner.startswith("?<"):
        return "cap"
    return "look" if inner.startswith("?") else "cap"


def _branch_empty(branch: str) -> bool:
    """这一分支能否不消耗字符就跑完（全是可空量词 / 零宽结构）。"""
    for tok, q in _atoms(branch):
        if tok in ("^", "$"):
            continue
        if tok.startswith("(") and _group_kind(tok) == "look":
            continue
        if _quant_min0(q):
            continue
        if tok.startswith("(") and _body_stats(tok[1:-1])["may_empty"]:
            continue
        return False
    return True


def _body_stats(body: str) -> dict:
    """组体风险画像：顶层交替 / 可空 / 内含重复量词 / 内含带交替的分组。"""
    branches = _split_alt(body)
    stats = {"alt": len(branches) > 1, "may_empty": any(_branch_empty(b) for b in branches),
             "has_quant": False, "nested_alt": False}
    for b in branches:
        for tok, q in _atoms(b):
            if tok in ("^", "$"):
                continue
            if tok.startswith("(") and _group_kind(tok) == "look":
                continue
            if _quant_repeat(q):
                stats["has_quant"] = True
            if tok.startswith("("):
                inner = _body_stats(tok[1:-1])
                if inner["alt"] or inner["nested_alt"]:
                    stats["nested_alt"] = True
    return stats


def catastrophic(pattern: str) -> str | None:
    """找出第一个「被重复量词修饰且有回溯风险」的分组并返回片段；没发现返回 None。"""
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            e = _class_end(pattern, i)
            if e < 0:
                return None
            i = e + 1
            continue
        if c != "(":
            i += 1
            continue
        e = _group_end(pattern, i)
        if e < 0:
            return None
        tok = pattern[i:e + 1]
        q, nxt = _quant_at(pattern, e + 1)
        if _group_kind(tok) == "cap" and _quant_repeat(q):
            st = _body_stats(tok[1:-1])
            if st["alt"] or st["nested_alt"] or st["may_empty"] or st["has_quant"]:
                return pattern[i:nxt]
        i += 1                      # 进组继续扫：未量词化的外层里也可能藏着坏分组
    return None


def regex_is_slow(pattern: str, sample: str = "a", n: int = 22,
                  budget_ms: float = SLOW_MS) -> float | None:
    """跑一次对抗串，返回耗时（ms）；超预算返回耗时，编译失败返回 None。"""
    try:
        rx = re.compile(pattern)
    except re.error:
        return None
    s = sample * n + "!"
    t0 = time.perf_counter()
    try:
        rx.search(s)
    except Exception:
        return 0.0
    return (time.perf_counter() - t0) * 1000.0

MAX_GOAL = 4000          # 目标句截断，挡住超长输入引发的正则抖动
SLOT_DEFAULT_MAX = 200


# ---------------------------------------------------------------- 加载
def rules_dir(cfg: dict | None = None) -> Path:
    conf = ((cfg or {}).get("ladder") or {})
    rel = str(conf.get("l0_rules_dir") or "rules/l0")
    p = Path(rel)
    return p if p.is_absolute() else ROOT / rel


def load(rules_path: Path | None = None) -> tuple[list[dict], list[dict]]:
    """读全部 *.json，返回 (rules, errors)。坏文件只记录，不抛异常。"""
    path = Path(rules_path or rules_dir())
    rules: list[dict] = []
    errors: list[dict] = []
    if not path.exists():
        errors.append({"file": str(path), "level": "error", "code": "NO_DIR",
                       "msg": "规则目录不存在"})
        return rules, errors
    for p in sorted(path.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as e:
            errors.append({"file": p.name, "level": "error", "code": "BAD_JSON",
                           "msg": f"{type(e).__name__}: {e}"})
            continue
        if isinstance(doc, dict) and "entries" in doc:
            meta = {k: doc.get(k) for k in ("schema", "kb_version", "updated_at")}
            entries = doc.get("entries")
            if doc.get("schema") != SCHEMA:
                errors.append({"file": p.name, "level": "error",
                               "code": "BAD_SCHEMA",
                               "msg": f"文件 schema={doc.get('schema')!r}，要求 {SCHEMA}"})
        elif isinstance(doc, list):
            meta, entries = {}, doc
        else:
            errors.append({"file": p.name, "level": "error", "code": "BAD_DOC",
                           "msg": "顶层既不是 {entries:[...]} 也不是 [...]"})
            continue
        if not isinstance(entries, list):
            errors.append({"file": p.name, "level": "error", "code": "BAD_ENTRIES",
                           "msg": "entries 不是数组"})
            continue
        for i, e in enumerate(entries):
            if not isinstance(e, dict):
                errors.append({"file": p.name, "level": "error",
                               "code": "BAD_ENTRY", "msg": f"第 {i} 条不是对象"})
                continue
            e = dict(e)
            e["_file"] = p.name
            e["_meta"] = meta
            e["_index"] = i
            rules.append(e)
    return rules, errors


# ---------------------------------------------------------------- 编译与匹配
def _compile(pattern: str | None, flags: str = "") -> re.Pattern | None:
    if not pattern:
        return None
    f = 0
    if "i" in (flags or ""):
        f |= re.I
    if "m" in (flags or ""):
        f |= re.M
    if "s" in (flags or ""):
        f |= re.S
    return re.compile(pattern, f)


def prepare(rules: list[dict]) -> list[dict]:
    """预编译正则并按 (priority↓, 约束条数↓, id↑) 排好序，保证匹配确定。"""
    out = []
    for r in rules:
        m = r.get("match") or {}
        try:
            r["_goal_re"] = _compile(m.get("goal_regex"), m.get("goal_flags", ""))
            r["_title_re"] = _compile(m.get("title_regex"), m.get("title_flags", ""))
            r["_exe_re"] = _compile(m.get("exe_regex"), m.get("exe_flags", "i"))
            r["_not_title_re"] = _compile(m.get("not_title_regex"),
                                          m.get("not_title_flags", m.get("title_flags", "")))
        except re.error:
            r["_goal_re"] = None
        n_con = sum(1 for k in ("goal_regex", "title_regex", "exe_regex") if m.get(k))
        r["_constraints"] = n_con
        out.append(r)
    out.sort(key=lambda r: (-int(r.get("priority", 50) or 0), -r["_constraints"],
                            str(r.get("id"))))
    return out


def _slot_specs(rule: dict) -> dict:
    s = rule.get("slots") or {}
    return s if isinstance(s, dict) else {}


def extract_slots(rule: dict, goal: str) -> dict | None:
    """按 slots.regex 从 goal 抽取；抽取失败/越界/带换行一律判不适用。"""
    out: dict[str, str] = {}
    goal = (goal or "")[:MAX_GOAL]
    for name, spec in _slot_specs(rule).items():
        rx = (spec or {}).get("regex")
        if not rx:
            return None
        try:
            m = re.search(rx, goal, re.S)
        except re.error:
            return None
        if not m:
            if (spec or {}).get("required", True):
                return None
            out[name] = ""
            continue
        val = m.group(1) if m.groups() else m.group(0)
        val = (val or "").strip()
        if not val:
            return None
        if len(val) > int((spec or {}).get("max", SLOT_DEFAULT_MAX)):
            return None
        if "\r" in val or "\n" in val:
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in val):   # 控制字符一律拒收
            return None
        enum = (spec or {}).get("enum")
        if enum and val not in enum:
            return None
        # 终止词：槽位里出现「然后/再/顺便」这类后续意图标记，说明这句不止一条指令
        # 例子：`在记事本里输入你好世界然后关掉` 不该把「然后关掉」当正文写进去
        deny = (spec or {}).get("deny")
        if deny and any(str(w) and str(w) in val for w in deny):
            return None
        out[name] = val
    return out


def match_one(rule: dict, goal: str, wins: str = "", exe: str = "",
              skip_ctx: bool = False) -> dict | None:
    """单条匹配；返回 {"rule":…, "slots":{…}} 或 None。

    skip_ctx=True 只校验目标句（校验器跑样本时用），不看窗口/进程约束——
    样本是"用户这句话该不该归这条规则"，窗口上下文另由 tests.wins/exe 或运行期判。
    """
    if rule.get("disabled") or rule.get("enabled") is False:
        return None
    if rule.get("deprecated") is True:        # 留着可查、但永不匹配（对齐 ESLint deprecated）
        return None
    goal = (goal or "")[:MAX_GOAL]
    gre = rule.get("_goal_re")
    if gre is None:
        return None
    if not gre.search(goal):
        return None
    if not skip_ctx:
        if rule.get("_not_title_re") is not None and wins and rule["_not_title_re"].search(wins):
            return None
        if rule.get("_title_re") is not None and not rule["_title_re"].search(wins or ""):
            return None
        if rule.get("_exe_re") is not None and not rule["_exe_re"].search(exe or ""):
            return None
    slots = extract_slots(rule, goal)
    if slots is None:
        return None
    return {"rule": rule, "slots": slots}


def match(rules: list[dict], goal: str, wins: str = "", exe: str = "") -> dict | None:
    for r in rules:
        hit = match_one(r, goal, wins, exe)
        if hit:
            return hit
    return None


def match_all(rules: list[dict], goal: str, wins: str = "", exe: str = "",
              limit: int = 5) -> list[dict]:
    out = []
    for r in rules:
        hit = match_one(r, goal, wins, exe)
        if hit:
            out.append({"id": r.get("id"), "title": r.get("title"),
                        "priority": r.get("priority", 50)})
            if len(out) >= limit:
                break
    return out


def render(text: str, slots: dict) -> str | None:
    """把 {name} 换成槽位值；有未定义占位符就返回 None（宁可不跑）。"""
    if not isinstance(text, str):
        return None

    def _sub(m):
        k = m.group(1)
        if k not in slots:
            raise KeyError(k)
        return slots[k]

    try:
        return re.sub(r"\{([a-z0-9_]+)\}", _sub, text)
    except KeyError:
        return None


def render_steps(rule: dict, slots: dict) -> list[str] | None:
    out = []
    for line in rule.get("steps") or []:
        s = render(line, slots)
        if s is None:
            return None
        out.append(s)
    return out


# ---------------------------------------------------------------- 前置条件
PRE_KINDS = {"exe_present", "file_exists", "dir_exists", "env_set"}


def check_preconditions(rule: dict) -> list[str]:
    """前置条件：不满足记"不适用"（跳过这条规则），不算失败、不记失败计数。

    典型用途：这台机器上没装 QQ 就别让"打开 QQ"的规则去抢目标句。
    """
    unmet: list[str] = []
    for pre in rule.get("preconditions") or []:
        if not isinstance(pre, dict):
            unmet.append(f"BAD_PRE:{pre!r}")
            continue
        kind = str(pre.get("kind") or "")
        arg = os.path.expandvars(str(pre.get("path") or pre.get("name") or ""))
        try:
            if kind == "exe_present":
                unmet += [] if _exe_present(arg) else [kind]
            elif kind == "file_exists":
                unmet += [] if os.path.isfile(arg) else [kind]
            elif kind == "dir_exists":
                unmet += [] if os.path.isdir(arg) else [kind]
            elif kind == "env_set":
                unmet += [] if os.environ.get(arg) else [kind]
            else:
                unmet.append(f"BAD_PRE_KIND:{kind}")
        except Exception as e:
            unmet.append(f"PRE_EXC:{type(e).__name__}")
    return unmet


def _exe_present(name: str) -> bool:
    """exe_present：接受绝对路径或裸文件名（查 PATH）。"""
    if not name:
        return False
    if os.path.sep in name or "/" in name:
        return os.path.isfile(name)
    import shutil
    return bool(shutil.which(name))


# ---------------------------------------------------------------- 验收
class LocalEnv:
    """验收用的最小现场读取：窗口列表 / 剪贴板 / 进程名。不依赖 aiuia。"""

    def __init__(self):
        self._proc_cache: tuple[float, set[str]] = (0.0, set())

    def windows(self) -> list[dict]:
        try:
            from .control import Control
            return Control({"safety": {}}).window_list()
        except Exception:
            return []

    def clipboard(self) -> str:
        try:
            import win32clipboard  # type: ignore
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                    return str(win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT))
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            pass
        return ""

    def processes(self) -> set[str]:
        t, names = self._proc_cache
        if time.time() - t < 1.5 and names:
            return names
        names = set()
        try:
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, timeout=8,
                                 encoding="mbcs", errors="replace")
            for line in (out.stdout or "").splitlines():
                parts = line.split('","')
                if len(parts) >= 1:
                    names.add(parts[0].strip('"').lower())
        except Exception:
            pass
        self._proc_cache = (time.time(), names)
        return names

    def foreground(self) -> dict:
        """当前前台窗口 {"title","exe"}；拿不到就返回空串（调用方按"不确定"处理）。"""
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            hwnd = int(u32.GetForegroundWindow() or 0)
            if not hwnd:
                return {"title": "", "exe": ""}
            n = u32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = ""
            h = k32.OpenProcess(0x1000, False, pid.value)     # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                try:
                    size = wintypes.DWORD(1024)
                    path = ctypes.create_unicode_buffer(1024)
                    if k32.QueryFullProcessImageNameW(h, 0, path, ctypes.byref(size)):
                        exe = path.value.rsplit("\\", 1)[-1]
                finally:
                    k32.CloseHandle(h)
            return {"title": buf.value, "exe": exe}
        except Exception:
            return {"title": "", "exe": ""}


def _windows_text(env) -> str:
    try:
        return " | ".join((w.get("title") or "") for w in env.windows())
    except Exception:
        return ""


def _rx_list(chk: dict, slots: dict) -> list[re.Pattern]:
    """check.regex 支持单串或数组；数组按 conj(默认 and) 组合。"""
    raw = chk.get("regex")
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for it in items:
        s = render(str(it or ""), slots)
        if s is None:
            raise ValueError("render")
        out.append(re.compile(s))
    return out


def _match_rx(chk: dict, slots: dict, text: str) -> bool:
    pats = _rx_list(chk, slots)
    if not pats:
        return False
    if str(chk.get("conj") or "and").lower() == "or":
        return any(p.search(text) for p in pats)
    return all(p.search(text) for p in pats)


def check_once(chk: dict, slots: dict, env) -> bool:
    kind = chk.get("kind")
    try:
        if kind == "window":
            text = " | ".join((w.get("title") or "") for w in env.windows())
            return _match_rx(chk, slots, text)
        if kind == "window_gone":
            text = " | ".join((w.get("title") or "") for w in env.windows())
            return not _match_rx(chk, slots, text)
        if kind == "clipboard":
            return _match_rx(chk, slots, env.clipboard() or "")
        if kind == "file":
            p = os.path.expandvars(render(chk["path"], slots) or "")
            if not p:
                return False
            probe = getattr(env, "path_exists", None)
            exists = probe(p) if probe else os.path.exists(p)
            return exists if (chk.get("must", "exists") == "exists") else (not exists)
        if kind == "process":
            names = env.processes()
            hit = [n for n in names if (chk.get("name") or "").lower() in n]
            return len(hit) >= int(chk.get("min", 1) or 1)
    except Exception:
        return False
    return False


def evaluate_checks(rule: dict, slots: dict, env=None, timeout_s: float = 0.0) -> dict:
    """按 checks 顺序验收；任一不过即失败。timeout_s>0 时轮询等待。

    默认第一条不起眼、但很关键：**动作发出去了不算成功**，只有 read-back 过才算。
    每条 check 的 via（验收通道）会带进明细与审计，回答"这条是怎么验成功的"。
    """
    env = env or LocalEnv()
    by_kind = {"window": "same_screen", "window_gone": "same_screen",
               "clipboard": "same_screen", "file": "system_of_record",
               "process": "system_of_record"}
    detail = []
    all_ok = True
    for chk in rule.get("checks") or []:
        t = float(chk.get("timeout_s", 0) or 0)
        end = time.time() + t
        ok = False
        while True:
            ok = check_once(chk, slots, env)
            if ok or time.time() >= end:
                break
            time.sleep(0.25)
        detail.append({"kind": chk.get("kind"), "ok": ok,
                       "via": chk.get("via") or by_kind.get(chk.get("kind"), "")})
        if not ok:
            all_ok = False
            break
    return {"ok": all_ok, "checks": detail,
            "via": sorted({d["via"] for d in detail if d.get("via")})}


# ---------------------------------------------------------------- 校验
class FakeEnv:
    """离线验收夹具：用声明式的假现场跑 evaluate_checks，不碰真桌面。

    tests.checks 里写 {"env": {"windows": ["标题", …], "clipboard": "…",
    "processes": ["notepad.exe"], "files": {"C:/x.txt": true}}, "expect": "pass|fail"}
    """

    def __init__(self, spec: dict | None = None):
        spec = spec or {}
        self._wins = [str(t) for t in (spec.get("windows") or [])]
        self._cb = str(spec.get("clipboard") or "")
        self._procs = {str(n).lower() for n in (spec.get("processes") or [])}
        self._files = {str(k): bool(v) for k, v in (spec.get("files") or {}).items()}

    def windows(self) -> list[dict]:
        return [{"title": t} for t in self._wins]

    def clipboard(self) -> str:
        return self._cb

    def processes(self) -> set[str]:
        return self._procs

    def foreground(self) -> dict:
        return {"title": self._wins[0] if self._wins else "", "exe": ""}

    def path_exists(self, p: str) -> bool:
        return bool(self._files.get(p, self._files.get(os.path.normpath(p), False)))


def _step_lines(rule: dict) -> list[str]:
    return [str(s) for s in (rule.get("steps") or []) if isinstance(s, str)]


def _sample_for_tests(rule: dict) -> str:
    tests = rule.get("tests") or {}
    hits = tests.get("hit") or []
    return str(hits[0]) if hits else "样本"


def validate_rule(rule: dict, seen_ids: set[str] | None = None) -> list[dict]:
    """单条校验，返回 issue 列表（level=error 即不许进库）。"""
    from .planner import parse_line          # 延迟导入：避免与 planner 循环依赖

    issues: list[dict] = []
    rid = str(rule.get("id") or "")

    def err(code: str, msg: str) -> None:
        issues.append({"id": rid, "file": rule.get("_file"), "level": "error",
                       "code": code, "msg": msg})

    def warn(code: str, msg: str) -> None:
        issues.append({"id": rid, "file": rule.get("_file"), "level": "warn",
                       "code": code, "msg": msg})

    # 1 必填
    for key in ("id", "title", "conclusion", "source"):
        if not str(rule.get(key) or "").strip():
            err("MISSING", f"缺字段 {key}")
    # 2 id 形态与唯一
    if rid and not ID_RE.match(rid):
        err("BAD_ID", f"id 必须形如 域.对象.动作（小写点分）: {rid!r}")
    if seen_ids is not None:
        if rid in seen_ids:
            err("DUP_ID", f"id 重复: {rid}")
        else:
            seen_ids.add(rid)
    # 3 优先级 / 预算
    try:
        pri = int(rule.get("priority", 50))
        if not 0 <= pri <= 100:
            warn("PRIORITY_RANGE", f"priority={pri} 超出 0..100，按 50 处理")
    except Exception:
        err("BAD_PRIORITY", "priority 必须是整数")
    if rule.get("max_seconds") is not None:
        try:
            if not 1 <= int(rule["max_seconds"]) <= 600:
                err("BAD_BUDGET", "max_seconds 取 1..600")
        except Exception:
            err("BAD_BUDGET", "max_seconds 必须是整数")
    # 4 goal 正则
    m = rule.get("match") or {}
    gr = str(m.get("goal_regex") or "")
    if not gr:
        err("NO_GOAL", "match.goal_regex 必填（L0 靠目标句触发）")
    else:
        if not (gr.startswith("^") and gr.rstrip().endswith("$")):
            err("NOT_ANCHORED", f"goal_regex 必须首尾锚定: {gr!r}")
        frag = catastrophic(gr)
        if frag:
            err("CATA_BACKTRACK", f"正则含嵌套量词/重复交替，可能灾难性回溯: {frag!r}")
        try:
            re.compile(gr)
        except re.error as e:
            err("BAD_REGEX", f"goal_regex 编译失败: {e}")
        # 慢正则的实测压测在 tools/l0_cata.py 里做（子进程带超时）：
        # 本函数据要跑几百条，不能在这里执行可能指数爆炸的匹配。
    for k in ("title_regex", "exe_regex", "not_title_regex"):
        if m.get(k):
            try:
                re.compile(str(m[k]))
            except re.error as e:
                err("BAD_REGEX", f"match.{k} 编译失败: {e}")
    # 5 steps
    steps = _step_lines(rule)
    if not steps:
        err("NO_STEPS", "steps 不能为空")
    slot_names = set(_slot_specs(rule).keys())
    used_slots = set()
    for i, line in enumerate(steps):
        for name in re.findall(r"\{([a-z0-9_]+)\}", line):
            used_slots.add(name)
            if name not in slot_names:
                err("UNDEFINED_SLOT", f"第 {i + 1} 步用了未定义槽位 {{{name}}}")
        filled = re.sub(r"\{([a-z0-9_]+)\}", "X", line)
        try:
            parsed = parse_line(filled)
        except ValueError as e:
            err("BAD_STEP", f"第 {i + 1} 步不是合法行协议: {line!r}（{e}）")
            continue
        verb = parsed.get("verb")
        if verb in BANNED_VERBS:
            err("BANNED_VERB", f"第 {i + 1} 步用了禁止动词 {verb}: {line!r}")
        elif not is_known_verb(verb):
            err("UNKNOWN_VERB", f"第 {i + 1} 步动词不在白名单: {verb}")
        if DANGER_RE.search(line):
            err("DANGER_CMD", f"第 {i + 1} 步命中危险命令黑名单: {line!r}")
    for name in slot_names - used_slots:
        warn("UNUSED_SLOT", f"槽位 {name} 定义了但没用到")
    # 6 checks
    checks = rule.get("checks")
    if not isinstance(checks, list) or not checks:
        err("NO_CHECKS", "checks 至少 1 条（没验收等于没成功）")
    else:
        for i, chk in enumerate(checks):
            if not isinstance(chk, dict) or chk.get("kind") not in CHECK_KINDS:
                err("BAD_CHECK", f"第 {i + 1} 条 check 的 kind 不合法: {chk!r}")
                continue
            k = chk["kind"]
            if k in ("window", "window_gone", "clipboard"):
                rx = chk.get("regex")
                if not rx:
                    err("BAD_CHECK", f"check#{i + 1} 缺 regex")
                else:
                    for one in (rx if isinstance(rx, list) else [rx]):
                        try:
                            re.compile(str(one))
                        except re.error as e:
                            err("BAD_CHECK", f"check#{i + 1} regex 编译失败: {e}")
                    if isinstance(rx, list) and str(chk.get("conj") or "and").lower() \
                            not in ("and", "or"):
                        err("BAD_CHECK", f"check#{i + 1} conj 只能是 and/or")
            if k == "file" and not chk.get("path"):
                err("BAD_CHECK", f"check#{i + 1} 缺 path")
            if k == "process" and not chk.get("name"):
                err("BAD_CHECK", f"check#{i + 1} 缺 name")
            if chk.get("via") and str(chk["via"]) not in CHECK_VIA:
                err("BAD_VIA", f"check#{i + 1} via 只能是 {'/'.join(sorted(CHECK_VIA))}")
    # 6b 前置条件（不满足只在运行期跳过，不进库前先把格式卡死）
    pres = rule.get("preconditions")
    if pres is not None:
        if not isinstance(pres, list):
            err("BAD_PRE", "preconditions 必须是数组")
        else:
            for i, pre in enumerate(pres):
                if not isinstance(pre, dict):
                    err("BAD_PRE", f"preconditions[{i}] 不是对象")
                    continue
                kind = str(pre.get("kind") or "")
                if kind not in PRE_KINDS:
                    err("BAD_PRE", f"preconditions[{i}].kind 只能是 {'/'.join(sorted(PRE_KINDS))}")
                if not str(pre.get("path") or pre.get("name") or "").strip():
                    err("BAD_PRE", f"preconditions[{i}] 缺 path/name")
    # 6c 元数据：废弃链与冷却
    for k in ("deprecated",):
        if k in rule and not isinstance(rule[k], bool):
            err("BAD_META", f"{k} 必须是 true/false")
    if rule.get("supersedes") and not ID_RE.match(str(rule["supersedes"])):
        err("BAD_META", f"supersedes 必须是被替代规则的 id: {rule['supersedes']!r}")
    if rule.get("cooldown_after_fail_s") is not None:
        try:
            if not 0 <= int(rule["cooldown_after_fail_s"]) <= 3600:
                err("BAD_META", "cooldown_after_fail_s 取 0..3600")
        except Exception:
            err("BAD_META", "cooldown_after_fail_s 必须是整数")
    # 7 槽位注入防护
    shell_steps = [s for s in steps
                   if re.match(r"^\s*open\s+(?:[\"']?)(\S+)", s, re.I)
                   and any(t in s.lower() for t in SHELL_TARGETS)]
    for s in steps:
        if not re.match(r"^\s*type\b", s, re.I):
            continue
        names = re.findall(r"\{([a-z0-9_]+)\}", s)
        if names and shell_steps:
            err("SLOT_INTO_SHELL",
                "规则里既有 open 命令解释器、又把槽位喂给 type：等于任意命令执行")
    for s in steps:
        mm = re.match(r"^\s*open\s+(.+)$", s, re.I)
        if not mm:
            continue
        names = re.findall(r"\{([a-z0-9_]+)\}", mm.group(1))
        for name in names:
            spec = _slot_specs(rule).get(name) or {}
            if not spec.get("enum"):
                err("OPEN_SLOT_NO_ENUM",
                    f"open 用了槽位 {{{name}}} 但该槽位没有 enum 白名单")
    # 8 tests
    tests = rule.get("tests") or {}
    hits = tests.get("hit") or []
    miss = tests.get("miss") or []
    if len(hits) < 2 or len(miss) < 2:
        err("WEAK_TESTS", "tests.hit / tests.miss 各至少 2 条")
    else:
        try:
            prep = prepare([dict(rule)])
            wins = str(tests.get("wins") or "")
            exe = str(tests.get("exe") or "")
            for g in hits:
                if match_one(prep[0], str(g), wins, exe, skip_ctx=True) is None:
                    err("TEST_HIT_FAIL", f"样本应当命中却没命中: {g!r}")
            for g in miss:
                if match_one(prep[0], str(g), wins, exe, skip_ctx=True) is not None:
                    err("TEST_MISS_FAIL", f"样本应当不命中却命中了: {g!r}")
            # 写了窗口样本就再验一遍带上下文的匹配
            if wins or exe:
                for g in hits[:1]:
                    if match_one(prep[0], str(g), wins, exe) is None:
                        err("TEST_CTX_FAIL",
                            f"tests.wins/exe 下样本命中不了: {g!r} wins={wins!r} exe={exe!r}")
        except Exception as e:
            err("TEST_EXC", f"跑样本时异常: {e}")
    # 8b 验收夹具：拿假现场真跑 evaluate_checks，对齐 ESLint invalid 用例
    fixtures = tests.get("checks") or []
    if fixtures and isinstance(fixtures, list):
        bad_slots = extract_slots(rule, str(hits[0]) if hits else "")
        for i, fx in enumerate(fixtures):
            if not isinstance(fx, dict) or str(fx.get("expect")) not in ("pass", "fail"):
                err("BAD_FIXTURE", f"tests.checks[{i}] 需 {{env:…, expect: pass|fail}}")
                continue
            try:
                env = FakeEnv(fx.get("env") or {})
                # 夹具只验「验收逻辑对不对」，不真等：把每条 check 的 timeout_s 摘掉，
                # 否则 expect=fail 的夹具会按 timeout_s 睡满（75 条规则能拖到十分钟）
                probe = dict(rule)
                probe["checks"] = [{k: v for k, v in (c or {}).items() if k != "timeout_s"}
                                   for c in (rule.get("checks") or [])]
                got = evaluate_checks(probe, bad_slots or {}, env=env,
                                      timeout_s=0.0).get("ok")
            except Exception as e:
                err("FIXTURE_EXC", f"tests.checks[{i}] 跑夹具异常: {e}")
                continue
            want = fx["expect"] == "pass"
            if bool(got) != want:
                err("FIXTURE_FAIL",
                    f"tests.checks[{i}] 期望 {'pass' if want else 'fail'}，实得 {'pass' if got else 'fail'}")
    elif fixtures:
        err("BAD_FIXTURE", "tests.checks 必须是数组")
    # 8c 键盘/文本动作要有窗口约束，否则焦点被抢就误投（对齐 winapp-cli / SendKeys 教训）
    if not (m.get("title_regex") or m.get("exe_regex")):
        # 纯全局热键（Win+R、截图、媒体键）触发时没有可锁定窗口，规则可用
        # tags 里的 ack:global-hotkey 显式声明豁免，不再报 NO_WINDOW_GUARD。
        _ack = "ack:global-hotkey" in [str(t) for t in (rule.get("tags") or [])]
        for i, line in enumerate(steps):
            if re.match(r"^\s*(?:key|type)\b", line, re.I):
                if not _ack:
                    warn("NO_WINDOW_GUARD",
                         f"第 {i + 1} 步是 {line.split()[0]} 但规则没有 title_regex/exe_regex 兜底")
                break
    # 9 元数据
    if str(rule.get("risk") or "") not in ("low", "medium", "high"):
        err("BAD_RISK", "risk 取 low/medium/high")
    if not str(rule.get("tags") or []):
        warn("NO_TAGS", "没有 tags，统计会不便")
    return issues


def validate_all(rules_path: Path | None = None) -> dict:
    rules, load_errors = load(rules_path)
    issues = list(load_errors)
    seen: set[str] = set()
    for r in rules:
        issues.extend(validate_rule(r, seen))
    errors = [i for i in issues if i.get("level") == "error"]
    warns = [i for i in issues if i.get("level") == "warn"]
    return {"ok": not errors, "rules": len(rules), "files":
            sorted({r.get("_file") for r in rules if r.get("_file")}),
            "errors": errors, "warnings": warns}


# ---------------------------------------------------------------- 统计
def stats(audit_path: Path | None = None, rules_path: Path | None = None) -> dict:
    """L0 占比与命中统计（诚实口径，见 _probe/redteam/finding.md D 节）。

    分子只算「tier=L0 且 ok=True 且 err 为空且不是计划行」——真跑通、真验过才算；
    不适用（根本没执行）、验收失败、执行失败、计划建立行各自单列，不进分子。
    """
    audit = Path(audit_path or (LOGDIR / "ladder.jsonl"))
    total = l0 = ok_steps = na = chk_fail = exec_fail = plan_rows = other = 0
    per_ok: dict[str, int] = {}
    fail: dict[str, int] = {}
    tasks: set[str] = set()
    ok_tasks: set[str] = set()
    _CHK_FAIL = ("CHECK_FAIL", "L0_CHECK_FAIL", "RENDER_FAIL", "BAD_L0_LINE",
                 "FOREGROUND_NOT_TARGET", "L1_CHECK_FAIL")
    _EXEC_FAIL = ("EXEC_FAIL", "SCRIPT_FAIL", "L0_BUDGET", "L2_BUDGET",
                  "L0_ENGINE_ERROR", "L1_ENTRY_FAIL", "L1_BUDGET_STEPS",
                  "L1_BUDGET_SECONDS", "L1_BUDGET_CALLS", "L1_STALL")
    try:
        with audit.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                total += 1
                tid = str(r.get("task_id") or "")
                if tid:
                    tasks.add(tid)
                if r.get("tier") != "L0":
                    continue
                l0 += 1
                rid = str(r.get("rule_hit") or "(none)")
                err = r.get("err")
                if r.get("ok") is False:
                    fail[rid] = fail.get(rid, 0) + 1
                if r.get("phase") == "plan":       # 计划建立行（step=0）：还没跑完，不算成功
                    plan_rows += 1
                elif err == "NOT_APPLICABLE":
                    na += 1
                elif err in _CHK_FAIL:
                    chk_fail += 1
                elif err in _EXEC_FAIL:
                    exec_fail += 1
                elif err:                          # 其他非空 err 一律单列，绝不进分子
                    other += 1
                elif r.get("ok") is True:
                    ok_steps += 1
                    per_ok[rid] = per_ok.get(rid, 0) + 1
                    if tid:
                        ok_tasks.add(tid)
                else:
                    other += 1
    except Exception:
        pass
    rules, _ = load(rules_path)
    top = sorted(per_ok.items(), key=lambda kv: -kv[1])[:10]
    return {"audit_lines": total, "l0_steps": l0, "l0": l0,
            "l0_ok": ok_steps, "not_applicable": na,
            "check_fail": chk_fail, "exec_fail": exec_fail,
            "plan_rows": plan_rows, "other": other,
            "tasks": len(tasks), "l0_tasks": len(ok_tasks),
            "l0_ratio": round(ok_steps / total, 4) if total else None,
            "l0_ratio_loose": round(l0 / total, 4) if total else None,
            "l0_ratio_by_task": round(len(ok_tasks) / len(tasks), 4) if tasks else None,
            "rules": len(rules), "top_rules": top, "failed_rules": fail}


# ---------------------------------------------------------------- 命令行
def _cmd_list(args) -> dict:
    rules, errs = load()
    rows = [{"id": r.get("id"), "title": r.get("title"),
             "priority": r.get("priority", 50), "risk": r.get("risk"),
             "tags": r.get("tags") or [], "source": r.get("source"),
             "file": r.get("_file")}
            for r in prepare(rules)]
    if args.tag:
        rows = [r for r in rows if args.tag in (r["tags"] or [])]
    return envelope("l0.list", {"count": len(rows), "rules": rows,
                                "load_errors": errs})


def _cmd_doctor(args) -> dict:
    rep = validate_all()
    if args.text:
        print(f"L0 规则体检：{rep['rules']} 条，错误 {len(rep['errors'])}，警告 {len(rep['warnings'])}")
        for i in rep["errors"]:
            print(f" !! {i.get('id') or i.get('file')} [{i['code']}] {i['msg']}")
        for i in rep["warnings"]:
            print(f"  ~ {i.get('id') or i.get('file')} [{i['code']}] {i['msg']}")
    return envelope("l0.doctor", rep, ok=bool(rep["ok"]),
                    code=None if rep["ok"] else "L0_INVALID",
                    msg=None if rep["ok"] else f"{len(rep['errors'])} 处错误")


def _cmd_match(args) -> dict:
    rules = prepare(load()[0])
    goal = args.goal
    hit = match(rules, goal, args.wins or "", args.exe or "")
    cands = match_all(rules, goal, args.wins or "", args.exe or "")
    data = {"goal": goal, "candidates": cands, "hit": None}
    if not hit:
        # 目标句命中了、但窗口/进程约束不满足时，必须说清楚，不能只回一个空
        for r in rules:
            loose = match_one(r, goal, "", "", skip_ctx=True)
            if not loose:
                continue
            m = r.get("match") or {}
            data["blocked_by_context"] = {
                "id": r.get("id"),
                "title_regex": m.get("title_regex") or "",
                "exe_regex": m.get("exe_regex") or "",
                "not_title_regex": m.get("not_title_regex") or "",
                "hint": "目标句对上了，但需要前台/窗口满足上面这些约束；"
                        "用 --wins / --exe 传现场标题与进程名再试"}
            break
    if hit:
        r = hit["rule"]
        unmet = check_preconditions(r)
        data["hit"] = {"id": r.get("id"), "title": r.get("title"),
                       "slots": hit["slots"],
                       "steps": render_steps(r, hit["slots"]),
                       "checks": r.get("checks"),
                       "preconditions_unmet": unmet,
                       "applicable": not unmet,
                       "conclusion": render(str(r.get("conclusion")), hit["slots"])}
    return envelope("l0.match", data)


def _cmd_run(args, principal: dict | None = None) -> dict:
    """真跑一条规则：先过四级闸门，再走 planner 安全门与执行器，最后 checks 验收。"""
    if principal:
        from . import auth as auth_mod
        from . import i18n
        g = auth_mod.gate(str(principal.get("sender") or ""), "rule",
                          str(principal.get("text") or ""))
        if not g.get("ok"):
            return envelope("l0.run", ok=False, code=g.get("code") or "FORBIDDEN",
                            msg=g.get("msg") or i18n.t("权限不足，没有执行。"))
    rules = prepare(load()[0])
    rid = args.id
    rule = next((r for r in rules if r.get("id") == rid), None)
    if rule is None:
        return envelope("l0.run", ok=False, code="NO_RULE", msg=f"没有这条规则: {rid}")
    goal = args.goal or _sample_for_tests(rule)
    unmet = check_preconditions(rule)
    if unmet:
        return envelope("l0.run", {"rule": rid, "unmet": unmet}, ok=False,
                        code="PRE_NOT_MET",
                        msg=f"前置条件不满足，这条规则在本机不适用：{', '.join(unmet)}")
    slots = extract_slots(rule, goal) or {}
    lines = render_steps(rule, slots)
    if not lines:
        return envelope("l0.run", ok=False, code="RENDER_FAIL",
                        msg=f"槽位渲染失败（goal={goal!r}，slots={slots}）")
    from .ladder import Ladder
    from .planner import Planner
    from .util import load_config
    cfg = load_config()
    dry_run = not bool(getattr(args, "live", False))
    cfg.setdefault("safety", {})["mode"] = "dry-run" if dry_run else cfg["safety"]["mode"]
    t0 = time.perf_counter()
    p = Planner(cfg)
    res = p.run_script(lines, max_steps=len(lines) + 1)
    ran_ok = bool(res.get("ok"))
    steps = (res.get("data") or {}).get("steps") or []
    step_fail = [{"step": s.get("step"), "verb": s.get("verb"),
                  "why": ((s.get("result") or {}).get("error") or {}).get("code")
                  if isinstance(s.get("result"), dict) else None}
                 for s in steps
                 if (not s.get("allowed")) or
                 (isinstance(s.get("result"), dict) and s["result"].get("ok") is False)]
    verdict = {"ok": False, "checks": [], "skipped": "steps_failed"}
    if ran_ok and not dry_run:
        verdict = evaluate_checks(rule, slots, timeout_s=args.checks_timeout)
    elif dry_run:
        verdict = {"ok": False, "checks": [], "skipped": "dry_run"}
    bad_check = next((c for c in (verdict.get("checks") or []) if not c.get("ok")), None)
    ok = bool(ran_ok and (verdict.get("ok") or dry_run))
    code = msg = None
    if not ran_ok:
        code, msg = "SCRIPT_FAIL", f"步骤执行中断: {(res.get('error') or {}).get('msg')}"
    elif not dry_run and not verdict.get("ok"):
        code = "L0_CHECK_FAIL"
        msg = (f"checks 没过（{bad_check.get('kind')}），步骤失败 {len(step_fail)} 处；"
               "按 L0 语义交回 L1，不向用户报成功")
    ms = (time.perf_counter() - t0) * 1000
    if not dry_run:                      # 真跑必须留审计，否则"怎么验的"无从追
        try:
            lad = Ladder(cfg)
            lad.begin_task(f"l0run-{int(time.time())}")
            lad.audit(tier="L0", ok=ok, rule_hit=rid, step=len(steps),
                      err=code, latency_ms=ms, checks=verdict.get("checks"))
        except Exception:
            pass
    return envelope("l0.run", {"rule": rid, "goal": goal, "slots": slots,
                               "lines": lines, "dry_run": dry_run,
                               "steps": steps, "steps_failed": step_fail,
                               "checks": verdict},
                    ok=ok, code=code, msg=msg, ms=ms)


def _cmd_stats(args) -> dict:
    return envelope("l0.stats", stats())


def cli(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    ap = argparse.ArgumentParser(prog="qiaoshou l0", description="L0 规则库")  # 历史标识，勿改（改了会断链）：CLI 子命令名
    ap.add_argument("--text", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--as", dest="sender", default="",
                        help="远程调用方标识（四级授权闸门，仅 run 生效）")
    sub = ap.add_subparsers(dest="op")

    p = sub.add_parser("list", parents=[common], help="列出规则")
    p.add_argument("--tag")
    p.set_defaults(fn=_cmd_list)

    p = sub.add_parser("doctor", parents=[common], help="校验全部规则（12 项）")
    p.set_defaults(fn=_cmd_doctor)

    p = sub.add_parser("match", parents=[common], help="看一个目标句会命中哪条规则")
    p.add_argument("goal")
    p.add_argument("--wins", default="")
    p.add_argument("--exe", default="")
    p.set_defaults(fn=_cmd_match)

    p = sub.add_parser("run", parents=[common], help="跑一条规则（默认只干跑，--live 才真动）")
    p.add_argument("id")
    p.add_argument("--goal", default="")
    p.add_argument("--live", action="store_true",
                   help="真执行（会走安全门与 checks 验收）；不加只干跑看步骤")
    p.add_argument("--checks-timeout", type=float, default=8.0)
    p.set_defaults(fn=_cmd_run)

    p = sub.add_parser("stats", parents=[common], help="L0 占比与命中统计")
    p.set_defaults(fn=_cmd_stats)

    try:
        args = ap.parse_args(argv)
    except SystemExit:
        return envelope("l0", {}, ok=False, code="BAD_ARGS", msg="参数错误")
    if not getattr(args, "fn", None):
        args = ap.parse_args(["list", *argv])
    args.text = getattr(args, "text", False) or ("--text" in argv)
    principal = None
    if getattr(args, "sender", ""):
        principal = {"sender": str(args.sender), "text": ""}
    if principal and args.fn is _cmd_run:
        return args.fn(args, principal=principal)
    return args.fn(args)


if __name__ == "__main__":
    from .util import emit
    emit(cli(sys.argv[1:]))
