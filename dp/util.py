# -*- coding: utf-8 -*-
"""qiaoshou 公共层：JSON 信封、配置、日志、路径。所有模块只依赖本文件。"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

VERSION = "0.17.0"
ROOT = Path(__file__).resolve().parent.parent          # 程序根（MSIX 包内为只读）


def _is_packaged() -> bool:
    """判断是否在只读安装包（MSIX）里跑。

    三条依据，任一命中即视为打包：显式开关、包内带 AppxManifest.xml、
    或程序根实际不可写（商店安装目录 ACL 只给读+执行）。
    """
    if os.environ.get("MINDREACH_PACKAGED") == "1":
        return True
    if (ROOT / "AppxManifest.xml").exists():
        return True
    probe = ROOT / ".write_probe"
    try:
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        return False
    except OSError:
        return True


PACKAGED = _is_packaged()
# 版本渠道：同一套代码两个发行版，界面/关于页/日志都要能分清
EDITION = "store" if PACKAGED else "full"
EDITION_LABEL = "商店版 Lite" if PACKAGED else "完整版"
VERSION_LABEL = VERSION + (" Lite" if PACKAGED else "")
# 可写状态根：开发机就是程序根（行为与旧版一致）；打包安装则落用户目录
STATE = (Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
         / "Mindreach") if (PACKAGED or os.environ.get("MINDREACH_STATE")) else ROOT
if os.environ.get("MINDREACH_STATE"):                  # 显式指定优先
    STATE = Path(os.environ["MINDREACH_STATE"]).expanduser()
STATE.mkdir(parents=True, exist_ok=True)
LOGDIR = STATE / "logs"
CACHE = STATE / "_cache"
DATA = STATE / "data"
CONFIG_PATH = STATE / "config.json"

for _d in (LOGDIR, CACHE, DATA):
    _d.mkdir(parents=True, exist_ok=True)


#: 旧状态根（开发期写在程序根）需要搬到新根的相对条目；代码 / 规则库 / 缓存不搬
MIGRATE_REL = (
    "config.json", "license.json",
    "data/auth", "data/bindings.json", "data/policy", "data/guard",
    "data/kb", "data/workbench", "data/memory.db",
    "logs/commercial.jsonl", "logs/routine-evidence", "routines",
)
MIGRATE_MARKER = DATA / ".state-migrated.json"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _dir_count(p: Path) -> int:
    try:
        return sum(1 for f in p.rglob("*") if f.is_file())
    except OSError:
        return 0


def _rm_soft(p: Path) -> None:
    """失败回退：尽量删掉刚复制坏的目标；删不掉不抛异常（源文件仍在，不丢数据）。"""
    import shutil
    try:
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    except OSError:
        pass


def migrate_state_root(force: bool = False) -> dict:
    """把旧程序根里的可写状态平滑搬到 STATE；幂等、可重跑、失败回退不丢数据。

    - 只复制不删除：源条目保留为备份，核验通过后由后续清理 / 用户自行处理；
    - 目标已存在则跳过（不覆盖新根里更新过的状态）；
    - 每条复制后比对大小（文件）/ 文件数（目录），不一致则回滚该目标并记入 failed；
    - 写清单 MIGRATE_MARKER；``force=True`` 忽略清单重跑。
    返回 ``{state, moved, skipped, failed, same_root}``。
    """
    moved: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    if STATE == ROOT:
        return {"state": str(STATE), "moved": moved, "skipped": skipped,
                "failed": failed, "same_root": True}
    if MIGRATE_MARKER.exists() and not force:
        return {"state": str(STATE), "moved": moved, "skipped": ["marker"],
                "failed": failed, "same_root": False}

    import shutil
    for rel in MIGRATE_REL:
        src, dst = ROOT / rel, STATE / rel
        if not src.exists():
            continue
        if dst.exists():
            skipped.append(rel)
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst)
                ok = _dir_count(dst) >= _dir_count(src)
            else:
                shutil.copy2(src, dst)
                ok = dst.stat().st_size == src.stat().st_size
            if not ok:
                _rm_soft(dst)
                failed.append(rel)
            else:
                moved.append(rel)
        except OSError as e:
            _rm_soft(dst)
            failed.append(f"{rel}:{type(e).__name__}")

    manifest = {"ts": now_iso(), "state": str(STATE), "moved": moved,
                 "skipped": skipped, "failed": failed}
    try:
        MIGRATE_MARKER.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
    except OSError:
        pass
    return {"state": str(STATE), "moved": moved, "skipped": skipped,
            "failed": failed, "same_root": False}


def _migrate_legacy_state() -> dict:
    """首次在打包环境启动时，把老版本写在程序根里的状态搬过来（兼容旧调用）。

    只搬配置与少量关键数据，不搬日志（日志没有迁移价值），不覆盖已存在的文件。
    """
    return migrate_state_root()


_migrate_legacy_state()


def is_packaged() -> bool:
    """当前是否在只读安装包（MSIX / 商店包）里跑。"""
    return PACKAGED


# ------------------------------------------------------------------ DPI 纯函数校验
#: 逻辑像素↔物理像素换算容差（px）；混合缩放下四舍五入误差允许 1px
DPI_ROUND_TRIP_TOL = 1

#: 配置里按名剥离的敏感字段（打包 / 商店版不带明文密钥）
SECRET_KEY_NAMES = {"api_key", "apikey", "secret", "password", "passwd",
                    "token", "private_key", "key"}


def strip_secrets(obj):
    """递归剥离配置里的明文密钥字段；非 dict/list 原样返回。"""
    if isinstance(obj, dict):
        return {k: strip_secrets(v) for k, v in obj.items()
                if str(k).lower() not in SECRET_KEY_NAMES}
    if isinstance(obj, list):
        return [strip_secrets(v) for v in obj]
    return obj


def scale_from_dpi(dpi: int) -> float:
    """按每屏 DPI 算缩放比例（96 DPI = 100%）；非法输入回落 100%。"""
    try:
        return max(0.5, float(dpi) / 96.0)
    except (TypeError, ValueError, ZeroDivisionError):
        return 1.0


def logical_to_physical(x: float, scale: float) -> int:
    return int(round(float(x) * scale))


def physical_to_logical(x: float, scale: float) -> int:
    return int(round(float(x) / scale))


def round_trip_point(px: int, scale: float, tol: int = DPI_ROUND_TRIP_TOL) -> dict:
    """物理像素 → 逻辑 → 物理 往返；返回 ``{ok, err, physical, logical, back}``。"""
    logical = physical_to_logical(px, scale)
    back = logical_to_physical(logical, scale)
    err = abs(back - int(px))
    return {"ok": err <= tol, "err": err, "physical": int(px),
            "logical": logical, "back": back}


def monitor_test_points(rect: list[int], n: int = 6) -> list[tuple[int, int]]:
    """一块屏幕矩形上取 n 个确定性测点：四角 + 左右边中点 + 中心（默认 6 点）。"""
    l, t, r, b = (int(v) for v in rect)
    pts = [(l, t), (r - 1, t), (l, b - 1), (r - 1, b - 1),
           ((l + r) // 2, t), ((l + r) // 2, b - 1), ((l + r) // 2, (t + b) // 2)]
    return pts[:max(1, n)]


def validate_monitor_points(monitors: list[dict],
                           tol: int = DPI_ROUND_TRIP_TOL) -> dict:
    """对每屏测点做逻辑↔物理往返校验；不碰 Win32，可脱机跑。

    monitors: ``[{"device","rect":[l,t,r,b],"dpi":int,"scale":float}]``
    返回 ``{ok, tol, worst_err, monitors:[{device,dpi,scale,points,worst_err}]}``。
    """
    report: list[dict] = []
    worst = 0
    ok_all = True
    for m in monitors:
        scale = m.get("scale") or scale_from_dpi(int(m.get("dpi") or 96))
        pts: list[dict] = []
        m_err = 0
        for x, y in monitor_test_points(m.get("rect", [0, 0, 1, 1])):
            rx = round_trip_point(x, scale, tol)
            ry = round_trip_point(y, scale, tol)
            err = max(rx["err"], ry["err"])
            m_err = max(m_err, err)
            pts.append({"x": x, "y": y, "err": err, "ok": err <= tol})
        worst = max(worst, m_err)
        if m_err > tol:
            ok_all = False
        report.append({"device": m.get("device", "?"), "dpi": int(m.get("dpi") or 96),
                       "scale": round(scale, 3), "points": pts, "worst_err": m_err})
    return {"ok": ok_all, "tol": tol, "worst_err": worst, "monitors": report}


def envelope(cmd: str, data=None, ok: bool = True, code: str | None = None,
             msg: str | None = None, ms: float | None = None) -> dict:
    """统一返回信封：{"ok":bool,"v":ver,"cmd":str,"ms":float,"data":{},"error":{}}

    失败时也保留 data（若有）——排障要靠 steps_failed / checks 这些明细，
    只给一个错误码等于让调用方自己猜哪一步断了。
    """
    env = {"ok": ok, "v": VERSION, "cmd": cmd, "ms": round(ms, 1) if ms is not None else None}
    if data is not None or ok:
        env["data"] = data if data is not None else {}
    if not ok:
        env["error"] = {"code": code or "ERROR", "msg": msg or ""}
    return env


def emit(env: dict) -> None:
    """单行 JSON 输出（UTF-8 不转义），给模型/脚本解析。"""
    sys.stdout.write(json.dumps(env, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def jprint(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


DEFAULT_CONFIG = {
    "version": VERSION,
    "capture": {
        "grid": [96, 60],            # 灰度流尺寸（对齐 Freefall）
        "blocks": [12, 8],           # 色块网格
        "levels": 4,                 # 灰度量化级数
        "thumb_w": 480,              # 缩略图宽
        "heartbeat_s": 2.0,          # 心跳兜底
        "diff_threshold": 0.015,     # 变化率阈值（占比）
        "cell_threshold": 12,        # 单格灰度差阈值
    },
    "safety": {
        "mode": "background",        # dry-run | guide | background | drive
        "confirm_timeout_s": 20,     # 高危确认弹窗超时=拒绝
        "restore_cursor": True,
        "kill_hotkey": "ESC ESC",
        "hard_confirm": ["delete", "pay", "password", "send", "submit_order", "format"],
    },
    "llm": {
        "provider": "ollama",        # ollama | openai | anthropic | custom
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "",
        "api_key_env": "QIAOSHOU_API_KEY",  # 历史标识，勿改（改了会断链）：环境变量名
        "max_steps": 40,
        "timeout_s": 60,
        "temperature": 0.1,
        "parse_retries": 2,
    },
    "adshield": {
        "enabled": True,
        "dry_run": True,             # True=只记录不动作
        "action": "hide",            # hide | close
        "poll_ms": 400,
        "min_hits_to_act": 1,
    },
    "trace": {"keep_days": 14, "screens_dir": "_cache/screens"},
    "ui": {
        "glow_show": True,           # 显示操作提示光（黄=别的 AI 在动，红=巧手在动）
    },
    "idle": {
        "human_window_s": 120,       # 这么久内有键鼠输入 = 人在
        "soak_idle_s": 300,          # 连续空闲这么久 = 人走开，可跑真机压测
        "yield_window_s": 2,         # 这么久内有输入 = 用户回来，立刻让路
    },
    "vision_llm": {
        "enabled": True,             # 第 6 档"看不清"时是否复核
        "base_url": "http://127.0.0.1:8899",   # 任何 OpenAI 兼容地址（不接云端）
        "model": "qwen2.5-vl-3b",
        "timeout_s": 30,             # 超时视同失败，直接降级
        "long_side": 640,            # 预处理：长边上限
        "jpeg_quality": 75,
        "max_per_task": 6,           # 单任务最多问几次
        "auto_start": True,          # 服务没起就先跑 start-vision.ps1
        "start_script": "C:\\Apps\\llama\\start-vision.ps1",
    },
    # 模型总闸（红队 E2）：关闭后所有模型调用在出站前被拦，run 直接返 NO_MODEL。
    # 只能关不能开的环境变量：DP_NO_MODEL=1。确定性规则库（dp l0）不受此闸影响。
    "model_gate": {
        "enabled": True,
        "audit_max_rows": 2000,
    },
    # 密码保险柜（红队 E1）：默认 fill 必须人确认；allow_unattended 只在明确需要无人值守时打开。
    "vault": {
        "enabled": True,
        "backup_dir": "C:\\Apps\\Mindreach\\vault",  # 迁移后路径：pwm-backup.json / -2.json / … 落此目录（旧路径 C:\Apps\Qiaoshou\vault 随迁移作废）
        "allow_unattended": False,          # 默认关：fill 每一步都要人确认
        "port": 47851,                      # PwmVault 回环桥
        "watch_interval_s": 2.0,
        "session_idle_s": 300,              # 空闲多久自动 lock
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None = None) -> dict:
    """读 config.json，缺失字段用默认值补齐（不做写入）。"""
    p = Path(path or CONFIG_PATH)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if p.exists():
        try:
            user = json.loads(p.read_text(encoding="utf-8-sig"))
            cfg = _deep_merge(cfg, user)
        except Exception as e:  # 配置坏了不能拖死主流程
            sys.stderr.write(f"[mindreach] config.json 解析失败，使用默认值: {e}\n")
    return cfg


def write_default_config(path: Path | None = None, force: bool = False) -> Path:
    p = Path(path or CONFIG_PATH)
    if p.exists() and not force:
        return p
    p.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


_DPI_AWARE_STATE = {"done": False, "mode": ""}


def dpi_aware() -> str:
    """开启 Per-Monitor V2 DPI 感知，保证坐标/像素与物理屏幕一致。幂等：只进一次系统 API。"""
    # 红队 D3：二次 SetProcessDpiAware* 会让进程 DPI 感知态回退/不一致，
    # 这里做进程级短路，重复调用直接返回首次结果。
    if _DPI_AWARE_STATE["done"]:
        return _DPI_AWARE_STATE["mode"] or "already"
    try:
        import ctypes
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PMv2
            mode = "pmv2"
        except Exception:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            mode = "shcore"
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
            mode = "system"
        except Exception:
            mode = "failed"
    _DPI_AWARE_STATE["done"] = True
    _DPI_AWARE_STATE["mode"] = mode
    return mode


def safe_name(s: str | None, limit: int = 40) -> str:
    if not s:
        return "x"
    keep = "".join(c for c in s if c.isalnum() or c in "-_.")
    return (keep[:limit] or "x")


class Trace:
    """JSONL 全链路记录：logs/trace-YYYYMMDD.jsonl，一行一个事件。"""

    def __init__(self, kind: str = "agent", path: Path | None = None):
        self.kind = kind
        if path is None:
            path = LOGDIR / f"trace-{datetime.now():%Y%m%d}.jsonl"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0

    def event(self, name: str, **fields) -> dict:
        self._seq += 1
        rec = {"ts": now_iso(), "seq": self._seq, "kind": self.kind, "ev": name}
        rec.update({k: v for k, v in fields.items() if v is not None})
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        return rec


def read_trace(path: Path, limit: int | None = None) -> list[dict]:
    recs = []
    with Path(path).open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except Exception:
                continue
    return recs[-limit:] if limit else recs


def latest_trace() -> Path | None:
    files = sorted(LOGDIR.glob("trace-*.jsonl"))
    return files[-1] if files else None


class Timer:
    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.ms = (time.perf_counter() - self.t0) * 1000
        return False

