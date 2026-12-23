# -*- coding: utf-8 -*-
"""提交前密钥扫描。

两种模式：
  * 默认（暂存区 / pre-commit）：只扫 `git diff --cached --name-only` 列出的文件；
    命中即非零退出，拦截提交。
  * `--all`：扫工作区（排除 .venv/data/logs/临时探针等目录），给一份"当前有没有
    明显泄露"的报告，不依赖 git 历史。

安全口径：命中只报文件名 + 行号 + 模式名 + 命中值前 4 位掩码，不打印密钥原文。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("SECRET_SCAN_ROOT") or Path(__file__).resolve().parent.parent)

# 命中值正则：分组 1 为可掩码的密钥本体（没有分组就整段匹配）
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("openai_sk", re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})")),
    ("aliyun_akid", re.compile(r"\b(AKID[0-9A-Z]{13,})")),
    ("aws_akia", re.compile(r"\b(AKIA[0-9A-Z]{16})")),
    ("tokenhub_key", re.compile(r"TOKENHUB_API_KEY\s*=\s*([A-Za-z0-9_\-]{8,})")),
    ("zhipu_key", re.compile(r"ZHIPU_API_KEY\s*=\s*([A-Za-z0-9_\-]{8,})")),
    ("api_key", re.compile(r"(?i)api_key\s*[:=]\s*['\"]?([A-Za-z0-9_\-]{8,})")),
    ("bearer", re.compile(r"Bearer\s+([A-Za-z0-9_\-\.]{8,})")),
    ("password", re.compile(r"(?i)password\s*[:=]\s*['\"]?([^\s'\"]{6,})")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

# 按文件名命中的敏感文件（暂存即拦截）
FILE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("secrets_file", re.compile(r"keys\.local\.txt$")),
    ("env_file", re.compile(r"^\.env(\..*)?$")),
]

# --all 扫描时排除的目录（相对 ROOT）
EXCLUDE_DIRS = {
    ".git", ".venv", "data", "logs", "_probe", "_cache", "_drafts",
    "backups", "redteam", "_redteam", "__pycache__", "node_modules",
}

# 已知测试夹具 / 红队报告里的假密钥样例（非真实凭证），在白名单内放行。
# 一行一个仓库相对路径；`#` 开头为注释。新增白名单条目须写明用途。
ALLOW_FILE = ROOT / "tools" / "secret_scan_allow.txt"


def _load_allowlist() -> list[str]:
    if not ALLOW_FILE.exists():
        return []
    out = []
    for ln in ALLOW_FILE.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln.replace("\\", "/"))
    return out


def _allowed(rel: str, allow: list[str]) -> bool:
    return any(a and (rel == a or rel.startswith(a + "/")) for a in allow)


def mask(secret: str) -> str:
    """只留前 4 位 + 掩码，不回显原文。"""
    if not secret:
        return "****"
    return secret[:4] + "****"


def scan_text(path: Path, text: str) -> list[dict]:
    hits: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, rx in PATTERNS:
            m = rx.search(line)
            if not m:
                continue
            secret = m.group(1) if m.lastindex else m.group(0)
            hits.append({"file": str(path), "line": lineno, "pattern": name,
                         "preview": mask(secret)})
    return hits


def file_name_hit(path: Path) -> list[dict]:
    rel = path.name
    out = []
    for name, rx in FILE_PATTERNS:
        if rx.search(rel):
            out.append({"file": str(path), "line": 0, "pattern": name,
                        "preview": "****"})
    return out


def staged_files() -> list[Path]:
    """暂存区文件列表（含新增/修改，排除已删除）。"""
    try:
        out = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True, cwd=ROOT, check=True)
        return [ROOT / ln for ln in out.stdout.splitlines() if ln.strip()]
    except subprocess.CalledProcessError as e:
        print(f"[secret-scan] 读暂存区失败: {e}", file=sys.stderr)
        return []


def iter_worktree():
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(ROOT).parts
        if any(part in EXCLUDE_DIRS for part in rel_parts[:-1]):
            continue
        yield p


def scan_files(paths: list[Path], allow: list[str] | None = None) -> list[dict]:
    allow = allow or []
    hits: list[dict] = []
    for p in paths:
        rel = p.relative_to(ROOT).as_posix()
        if _allowed(rel, allow):
            continue
        hits.extend(file_name_hit(p))
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        hits.extend(scan_text(p, text))
    return hits


def report(hits: list[dict], label: str) -> int:
    if not hits:
        print(f"[secret-scan] {label}: 0 命中，通过")
        return 0
    print(f"[secret-scan] 拦截：{len(hits)} 处疑似密钥（{label}）")
    for h in hits:
        loc = f"{h['file']}:{h['line']}" if h["line"] else h["file"]
        print(f"  {loc}  [{h['pattern']}] {h['preview']}")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="密钥扫描（暂存区 / 工作区）")
    ap.add_argument("--all", action="store_true", help="扫整个工作区，出泄露报告")
    args = ap.parse_args(argv)

    allow = _load_allowlist()
    if args.all:
        paths = list(iter_worktree())
        hits = scan_files(paths, allow)
        return report(hits, "工作区全量")

    paths = staged_files()
    hits = scan_files(paths, allow)
    return report(hits, f"暂存区 {len(paths)} 个文件")


if __name__ == "__main__":
    sys.exit(main())
