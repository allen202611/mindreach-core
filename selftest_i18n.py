# -*- coding: utf-8 -*-
"""i18n 离线自检（不启 Tk、不联网、不碰桌面）。

校验口径：
  1. ``dp/locales/en-US.json`` 是合法 JSON，无重复 key，英文值非空；
  2. ``i18n.t("缺译原文")`` 缺 key 时原样返回中文，不抛异常；
  3. 已登记的中文 key 在 en-US 下能取到英文；
  4. 源码里被 ``t()/_()/_i18n()`` 包裹的中文，要么已进语言包，要么回落中文（不崩）。

跑法：
  .venv\\Scripts\\python.exe -X utf8 selftest_i18n.py
退出码：0 全过；1 有失败。
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

LOCALE = ROOT / "dp" / "locales" / "en-US.json"
WRAP_RE = re.compile(r"(?:i18n\.t|_i18n\(|_\(|t\()\s*[\"'“]?$")
STR_PREFIX = re.compile(r"[rRuUbBfF]{0,3}(?:\"\"\"|'''|\"|')(.*)", re.S)
HAN = re.compile(r"[一-鿿]")


def _raw_duplicate_keys(text: str) -> list[str]:
    keys = re.findall(r'^\s*"([^"]+)"\s*:', text, re.M)
    seen, dups = set(), []
    for k in keys:
        if k in seen:
            dups.append(k)
        seen.add(k)
    return dups


def _wrapped_source_strings() -> list[str]:
    out: list[str] = []
    for f in sorted((ROOT / "dp").rglob("*.py")):
        if "locales" in f.parts:
            continue
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
            with f.open("rb") as fh:
                toks = list(tokenize.tokenize(fh.readline))
        except Exception:
            continue
        for tok in toks:
            if tok.type != tokenize.STRING:
                continue
            m = STR_PREFIX.match(tok.string)
            if not m:
                continue
            val = re.sub(r'(?:"""|\'\'\'|["\'])$', "", m.group(1))
            if not HAN.search(val):
                continue
            line = lines[tok.start[0] - 1] if tok.start[0] - 1 < len(lines) else ""
            before = line[: line.find(val[:8])] if val[:8] in line else line
            if WRAP_RE.search(before):
                # 运行时 t() 拿到的是转义后的真值（"\n" 是真的换行），
                # 直接比源码字面量会把带转义的串误判成缺译，所以先还原。
                try:
                    out.append(str(ast.literal_eval(tok.string)).strip())
                except Exception:
                    out.append(val.strip())
    return sorted(set(out))


def main() -> int:
    failures: list[str] = []
    report: dict[str, object] = {}

    # 1) 语言包合法 + 无重复 + 值非空
    raw = LOCALE.read_text(encoding="utf-8")
    try:
        loc = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"FAIL en-US.json 不是合法 JSON: {e}")
        return 1
    dups = _raw_duplicate_keys(raw)
    if dups:
        failures.append(f"重复 key: {dups}")
    empty = [k for k, v in loc.items() if not str(v).strip()]
    if empty:
        failures.append(f"英文值为空: {empty}")
    report["locale_keys"] = len(loc)

    # 2) 缺译回落：不抛、返回原文
    from dp import i18n
    i18n._current = None  # noqa: SLF001  清缓存，确保按环境语言重取
    os.environ["MINDREACH_LANG"] = "zh-CN"
    i18n._current = None
    miss = "这条原文故意没登记 zzz"
    if i18n.t(miss) != miss:
        failures.append("缺译未回落中文原文")
    report["fallback_ok"] = i18n.t(miss) == miss

    # 3) en-US 下已登记 key 取英文
    os.environ["MINDREACH_LANG"] = "en-US"
    i18n._current = None
    sample = "权限不足，没有执行。"
    en = i18n.t(sample)
    report["sample_en"] = en
    if sample in loc and en == sample:
        failures.append(f"en-US 下未取到译文: {sample}")

    # 3b) err.* 错误码：内联 zh 表与 en-US.json 两侧对称登记
    err_keys = i18n.err_keys()
    report["err_total"] = len(err_keys)
    missing_en = [k for k in err_keys if k not in loc]
    if missing_en:
        failures.append(f"err.* 缺英文译文: {missing_en}")

    # 3c) 未知 key 回落不抛：普通中文串原样返回；未知 err 键也不崩、不外泄崩溃
    os.environ["MINDREACH_LANG"] = "zh-CN"
    i18n._current = None
    unknown_zh = "这条原文故意没登记 zzz-err"
    try:
        fb = i18n.t(unknown_zh)
    except Exception as e:  # noqa: BLE001
        failures.append(f"未知中文串 t() 抛异常: {type(e).__name__}")
        fb = ""
    if fb != unknown_zh:
        failures.append("未知中文串未回落原文")
    try:
        unknown_err = i18n.t("err.NO_SUCH_CODE_ZZZ")
    except Exception as e:  # noqa: BLE001
        failures.append(f"未知 err 键 t() 抛异常: {type(e).__name__}")
        unknown_err = ""
    if unknown_err.startswith("err."):
        failures.append("未知 err 键外泄 key 名")

    # 3d) 占位符缺参不抛：回退未格式化原文（保留占位符），不抛 KeyError
    try:
        miss = i18n.t("err.STILL_THERE")  # 故意缺 name
        if "{name}" not in miss:
            failures.append("占位符缺参未回退未格式化原文")
    except Exception as e:  # noqa: BLE001
        failures.append(f"占位符缺参 t() 抛异常: {type(e).__name__}")

    # 3e) 中英切换：en-US 下 err.NO_MODEL 取英文，zh-CN 下取中文
    os.environ["MINDREACH_LANG"] = "en-US"
    i18n._current = None
    en_model = i18n.t("err.NO_MODEL")
    os.environ["MINDREACH_LANG"] = "zh-CN"
    i18n._current = None
    zh_model = i18n.t("err.NO_MODEL")
    report["sample_err_en"] = en_model
    report["sample_err_zh"] = zh_model
    if en_model == zh_model:
        failures.append("err.NO_MODEL 中英未区分")

    # 4) 源码包裹串：已登记或回落，不崩
    wrapped = _wrapped_source_strings()
    missing_locale = [s for s in wrapped if s not in loc]
    report["wrapped_total"] = len(wrapped)
    report["wrapped_missing_locale"] = len(missing_locale)
    if missing_locale:
        failures.append(f"包裹串缺译: {missing_locale}")
    # 回落路径逐条试一遍，确保没有字符串让 t() 抛异常
    boom: list[str] = []
    for s in wrapped:
        try:
            i18n.t(s)
        except Exception as e:  # noqa: BLE001
            boom.append(f"{s}: {type(e).__name__}")
    if boom:
        failures.append(f"t() 抛异常: {boom[:5]}")

    # 5) line31 收口的两条动态串：英文可取到、占位符渲染出路径/关键词
    boundary_zh = ("含：读屏识别、语义点按、键鼠执行、剧本回放、审计记录、托盘值守；"
                   "不含：以管理员提权运行、UAC 弹窗自动点击、后台服务常驻、开机自启带参数；"
                   "原因：商店安装的应用不能申请管理员权限，也不能安装系统服务；"
                   "需要这些能力，请在商店搜索「巧手 Mindreach」安装完整版。")
    path_zh = "主库磁盘文件仍是 {path}，巧手不动它、不迁移。"
    sample_path = r"C:\Apps\PwmVault\密码本.html"
    for zh in (boundary_zh, path_zh):
        if zh not in loc:
            failures.append(f"收口键未进语言包: {zh[:24]}…")

    os.environ["MINDREACH_LANG"] = "en-US"
    i18n._current = None
    en_boundary = i18n.t(boundary_zh)
    en_path = i18n.t(path_zh, path=sample_path)
    if "screen-reader recognition" not in en_boundary or "full version" not in en_boundary:
        failures.append("能力边界英文译文关键词缺失")
    if sample_path not in en_path or "does not touch" not in en_path:
        failures.append("路径占位符英文渲染缺路径/关键词")
    os.environ["MINDREACH_LANG"] = "zh-CN"
    i18n._current = None
    zh_path = i18n.t(path_zh, path=sample_path)
    if sample_path not in zh_path:
        failures.append("路径占位符中文渲染缺路径")

    print(json.dumps(report, ensure_ascii=False, indent=1))
    if failures:
        print("FAIL:", "; ".join(failures))
        return 1
    print("selftest_i18n passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
