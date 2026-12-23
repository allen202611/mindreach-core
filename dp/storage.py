# -*- coding: utf-8 -*-
"""线6 · 存储治理：配额 LRU 清理、分层保留、图片降质。

治理范围（配额口径）：``data/`` + ``logs/`` 总量。代码、虚拟环境、备份包、规则库
**不在**配额清理范围内。

分层保留策略：
  * 追踪日志 ``trace-YYYYMMDD.jsonl``：尊重 ``trace.keep_days``（默认 14 天），过期切分；
  * 证据目录 ``logs/routine-evidence/<run>``：只留最近 ``evidence_keep_runs``（默认 30）次 run；
    更早的**删图保 JSON**（步骤证据 JSON 保留，截图删除）；
  * 断点 ``logs/state``：只留最近 ``state_keep``（默认 50）个；
  * 心跳 ``logs/routine-heartbeat.json``：单文件，只留最新，不参与 LRU；
  * 审计日志 ``routine.jsonl / ladder.jsonl / auth.jsonl / *.audit``：**永不参与清理**，
    只按保留期切分。

图片降质：宽 > ``storage.image.max_w``（默认 480）的截图统一重采样，JPEG/WebP 质量 70。

安全铁律：
  * 所有清理 / 优化**默认 dry-run**：先出清单与可回收空间，``--apply`` 才真动手；
  * 每次删除前写一条审计记录（``logs/storage-audit.jsonl``）；
  * ``logs/routine.lock`` 存在（有流程在跑）时，``--apply`` 拒绝执行（BUSY）。

对外 CLI（模块自带 ``cli(argv)``，由线1 最后统一接进 cli.py，本线不改 cli.py）::

  python -m dp.storage status
  python -m dp.storage prune [--apply]
  python -m dp.storage optimize-images [--apply]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import i18n
from .util import STATE, envelope, load_config, migrate_state_root, now_iso

# 永不进入清理清单的顶层目录（代码 / 环境 / 备份 / 规则 / 工具链）
PROTECTED_TOP = {
    ".venv", "backups", "rules", "dp", "docs", "routines", "tools",
    "_drafts", "_probe", "_redteam", "__pycache__",
}

IMAGE_EXTS = {".png", ".bmp", ".tiff", ".tif", ".webp", ".jpg", ".jpeg"}
KEEP_EVIDENCE_SUFFIX = ".json"

# 默认保护清单（相对工程根）：唯一一份演示录制，删掉就无法复现那一次交接演示
DEFAULT_PROTECTED = ["data/recordings/notepad-demo"]


# ---------------------------------------------------------------- 数据模型
@dataclass
class Candidate:
    path: Path
    kind: str
    bytes_: int
    mtime: float
    action: str = "delete_file"        # delete_file | delete_dir | prune_images
    keep: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return {"path": str(self.path), "kind": self.kind, "bytes": self.bytes_,
                "mtime": self.mtime, "action": self.action, "keep": self.keep,
                "note": self.note}


class Storage:
    def __init__(self, cfg: dict | None = None, root: Path | None = None):
        self.cfg = cfg or load_config()
        # 可写状态根：打包版落用户目录；显式 root 仅用于离线自检 / 迁移演练
        self.root = Path(root or STATE)
        st = self.cfg.get("storage") or {}
        self.quota_mb = int(st.get("quota_mb", 2048))
        self.evidence_keep = int(st.get("evidence_keep_runs", 30))
        self.state_keep = int(st.get("state_keep", 50))
        self.audit_names = set(st.get("audit_protected",
                                      ["routine.jsonl", "ladder.jsonl", "auth.jsonl"]))
        self.audit_suffixes = tuple(st.get("audit_suffixes", [".audit"]))
        img = st.get("image") or {}
        self.img_max_w = int(img.get("max_w", 480))
        self.img_quality = int(img.get("quality", 70))
        self.img_format = str(img.get("format", "JPEG")).upper()
        self.thumb_yes = set(st.get("thumb_event_types",
                                    ["mouse_down", "mouse_up", "key_down",
                                     "key_up", "click", "dblclick"]))
        self.thumb_no = set(st.get("no_thumb_event_types",
                                   ["mouse_move", "mouse_wheel", "wheel",
                                    "heartbeat", "hover"]))
        self.trace_days = int((self.cfg.get("trace") or {}).get("keep_days", 14))
        # 保护清单（0.13.5）：按"相对工程根的路径"声明，命中的目录/文件永不进清理候选。
        # 默认保一份演示录制——它是唯一一份，删了就再也复现不出来。
        self.protected_paths = list(DEFAULT_PROTECTED) + list(
            st.get("protected_paths") or [])

        self.data_dir = self.root / "data"
        self.logs_dir = self.root / "logs"
        self.evid_dir = self.logs_dir / "routine-evidence"
        self.visual_dir = self.logs_dir / "visual"
        self.rec_dir = self.data_dir / "recordings"
        self.state_dir = self.logs_dir / "state"
        self.screens_dir = self.root / "_cache" / "screens"
        self.lock_file = self.logs_dir / "routine.lock"
        self.audit_log = self.logs_dir / "storage-audit.jsonl"

    # ------------------------------------------------------------ 基础统计
    @staticmethod
    def _dir_bytes(p: Path) -> int:
        if not p.exists():
            return 0
        total = 0
        for f in p.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
        return total

    def _is_audit_protected(self, f: Path) -> bool:
        if f.name in self.audit_names:
            return True
        return any(f.name.endswith(suf) for suf in self.audit_suffixes)

    # ---- 保护清单 ----
    def _rel(self, p: Path) -> str:
        """把绝对路径换成"相对工程根"的 posix 形式，用于与保护清单比对。"""
        try:
            return Path(p).resolve().relative_to(self.root.resolve()).as_posix()
        except (OSError, ValueError):
            return Path(p).as_posix()

    def _protected_hit(self, p: Path) -> str | None:
        """命中的保护条目（自己本身就是受保护路径，或在受保护路径之下）；没命中返回 None。"""
        rel = self._rel(p)
        for entry in self.protected_paths:
            e = str(entry).replace("\\", "/").strip("/")
            if not e:
                continue
            if rel == e or rel.startswith(e + "/"):
                return e
        return None

    def protected_inventory(self) -> list[dict]:
        """保护清单里**确实存在**的条目：给 dry-run 显示"受保护 N 项"用。"""
        out: list[dict] = []
        for entry in self.protected_paths:
            e = str(entry).replace("\\", "/").strip("/")
            if not e:
                continue
            base = self.root / e
            if not base.exists():
                continue
            out.append({"path": e, "exists": True, "bytes": self._dir_bytes(base),
                        "why": "保护清单：不进清理候选"})
        return out

    def usage(self) -> dict:
        """配额口径占用：data/ + logs/。"""
        data_b = self._dir_bytes(self.data_dir)
        logs_b = self._dir_bytes(self.logs_dir)
        quota_b = self.quota_mb * 1024 * 1024
        return {"data_bytes": data_b, "logs_bytes": logs_b,
                "usage_bytes": data_b + logs_b, "quota_bytes": quota_b,
                "over_bytes": max(0, data_b + logs_b - quota_b)}

    def breakdown(self) -> list[dict]:
        rows = []
        for label, p in (("data", self.data_dir), ("logs", self.logs_dir),
                         ("evidence", self.evid_dir), ("visual", self.visual_dir),
                         ("recordings", self.rec_dir),
                         ("state", self.state_dir), ("screens", self.screens_dir)):
            rows.append({"dir": label, "bytes": self._dir_bytes(p), "path": str(p)})
        return rows

    # ------------------------------------------------------------ 候选生成
    def _evidence_runs(self) -> list[Path]:
        if not self.evid_dir.exists():
            return []
        return [d for d in self.evid_dir.iterdir() if d.is_dir()]

    def _runs_in(self, base: Path) -> list[Path]:
        if not base.exists():
            return []
        return [d for d in base.iterdir() if d.is_dir()]

    def _candidates(self) -> list[Candidate]:
        cands: list[Candidate] = []

        # 证据目录：最近 N 次保留；更早的删图保 JSON
        runs = self._evidence_runs()
        runs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        for old in runs[self.evidence_keep:]:
            imgs, keep = [], []
            for f in old.rglob("*"):
                if not f.is_file():
                    continue
                if f.suffix.lower() in IMAGE_EXTS:
                    imgs.append(f)
                else:
                    keep.append(f.name)
            if not imgs:
                continue
            b = sum(f.stat().st_size for f in imgs)
            cands.append(Candidate(old, "evidence", b, old.stat().st_mtime,
                                   action="prune_images", keep=keep,
                                   note=f"超 {self.evidence_keep} 次 run，删图保 JSON"))

        # 视觉证据目录（logs/visual）：与 routine-evidence 同口径——最近 N 次保留，
        # 更早的删图保 JSON；沿用 evidence_keep_runs / 天数轮转，不新造策略。
        v_runs = self._runs_in(self.visual_dir)
        v_runs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        for old in v_runs[self.evidence_keep:]:
            imgs, keep = [], []
            for f in old.rglob("*"):
                if not f.is_file():
                    continue
                if f.suffix.lower() in IMAGE_EXTS:
                    imgs.append(f)
                else:
                    keep.append(f.name)
            if not imgs:
                continue
            b = sum(f.stat().st_size for f in imgs)
            cands.append(Candidate(old, "visual", b, old.stat().st_mtime,
                                   action="prune_images", keep=keep,
                                   note=f"超 {self.evidence_keep} 次 run，删图保 JSON"))

        # 录制目录：LRU 整目录
        if self.rec_dir.exists():
            for d in self.rec_dir.iterdir():
                if not d.is_dir():
                    continue
                b = self._dir_bytes(d)
                cands.append(Candidate(d, "recording", b, d.stat().st_mtime,
                                       action="delete_dir"))

        # 断点：最近 N 个
        if self.state_dir.exists():
            states = [f for f in self.state_dir.iterdir() if f.is_file()]
            states.sort(key=lambda f: f.stat().st_mtime, reverse=True)
            for old in states[self.state_keep:]:
                cands.append(Candidate(old, "state", old.stat().st_size,
                                       old.stat().st_mtime, action="delete_file"))

        # 截图缓存：LRU
        if self.screens_dir.exists():
            for f in self.screens_dir.iterdir():
                if f.is_file():
                    cands.append(Candidate(f, "screen", f.stat().st_size,
                                            f.stat().st_mtime, action="delete_file"))

        # 追踪日志：超保留期切分（审计保护清单除外）
        cutoff = time.time() - self.trace_days * 86400
        if self.logs_dir.exists():
            for f in self.logs_dir.iterdir():
                if not f.is_file() or not f.name.startswith("trace-"):
                    continue
                if self._is_audit_protected(f):
                    continue
                if f.stat().st_mtime < cutoff:
                    cands.append(Candidate(f, "trace", f.stat().st_size,
                                           f.stat().st_mtime, action="delete_file",
                                           note=f"超 {self.trace_days} 天追踪日志"))

        cands.sort(key=lambda c: c.mtime)
        # 保护清单最后过一遍：任何命中条目（自身或在条目之下）都从候选里剔掉
        if self.protected_paths:
            cands = [c for c in cands if not self._protected_hit(c.path)]
        return cands

    # ------------------------------------------------------------ 审计
    def _audit(self, action: str, path: Path, bytes_: int, dry_run: bool, reason: str = "") -> None:
        rec = {"ts": now_iso(), "action": action, "path": str(path),
               "bytes": bytes_, "dry_run": dry_run, "reason": reason}
        try:
            self.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def _busy(self) -> bool:
        return self.lock_file.exists()

    # ------------------------------------------------------------ prune
    def plan_prune(self) -> dict:
        usage = self.usage()
        cands = self._candidates()
        protected = self.protected_inventory()
        reclaim = sum(c.bytes_ for c in cands)
        return {"usage": usage, "reclaimable_bytes": reclaim,
                "busy": self._busy(),
                "candidates": [c.as_dict() for c in cands],
                "protected_count": len(protected),
                "protected": protected,
                "summary": (f"可回收 {len(cands)} 项 / {reclaim} 字节；"
                            f"受保护 {len(protected)} 项（不在清理候选里）")}

    def prune(self, apply: bool = False) -> dict:
        plan = self.plan_prune()
        if apply and plan["busy"]:
            return envelope("storage.prune", ok=False, code="BUSY",
                            msg=i18n.t("logs/routine.lock 存在，有流程在跑，拒绝清理；可先 dry-run 看清单"),
                            data={"plan": plan})
        freed = 0
        done: list[dict] = []
        for c in self._candidates():
            if apply:
                try:
                    freed += self._apply_candidate(c)
                    self._audit("prune", c.path, c.bytes_, False, c.note)
                except OSError as e:
                    done.append({"path": str(c.path), "ok": False, "error": str(e)})
                    continue
            done.append({"path": str(c.path), "kind": c.kind, "action": c.action,
                         "bytes": c.bytes_, "ok": True})
        return envelope("storage.prune",
                        data={"apply": apply, "freed_bytes": freed,
                              "items": done, "plan": plan,
                              "protected_count": plan.get("protected_count", 0),
                              "protected": plan.get("protected", []),
                              "summary": plan.get("summary", "")})

    def _apply_candidate(self, c: Candidate) -> int:
        # 兜底：候选生成阶段已按保护清单过滤，这里再挡一次——真删前绝不允许命中保护条目
        hit = self._protected_hit(c.path)
        if hit:
            raise OSError(f"PROTECTED: {self._rel(c.path)} 命中保护清单 {hit}，拒绝删除")
        if c.action == "delete_dir":
            shutil_rmtree(c.path)
            return c.bytes_
        if c.action == "prune_images":
            removed = 0
            for f in c.path.rglob("*"):
                if f.is_file() and f.suffix.lower() in IMAGE_EXTS:
                    removed += f.stat().st_size
                    f.unlink(missing_ok=True)
            return removed
        # delete_file
        c.path.unlink(missing_ok=True)
        return c.bytes_

    # ------------------------------------------------------------ 图片降质
    def _image_size(self, f: Path) -> tuple[int, int]:
        try:
            from PIL import Image
            with Image.open(f) as im:
                return im.size
        except Exception:
            return (0, 0)

    def plan_optimize(self) -> dict:
        cands: list[dict] = []
        for base in (self.evid_dir, self.visual_dir, self.rec_dir, self.screens_dir):
            if not base.exists():
                continue
            for f in base.rglob("*"):
                if not f.is_file() or f.suffix.lower() not in IMAGE_EXTS:
                    continue
                w, h = self._image_size(f)
                if w == 0:
                    continue
                need = w > self.img_max_w or f.suffix.lower() in {".png", ".bmp", ".tiff", ".tif"}
                if need:
                    cands.append({"path": str(f), "width": w, "height": h,
                                  "bytes": f.stat().st_size,
                                  "target_w": self.img_max_w, "format": self.img_format})
        return {"candidates": cands,
                "estimate_bytes": sum(c["bytes"] for c in cands)}

    def optimize_images(self, apply: bool = False) -> dict:
        plan = self.plan_optimize()
        if apply and self._busy():
            return envelope("storage.optimize", ok=False, code="BUSY",
                            msg=i18n.t("logs/routine.lock 存在，有流程在跑，拒绝优化；可先 dry-run 看清单"),
                            data={"plan": plan})
        done = []
        saved = 0
        for c in plan["candidates"]:
            f = Path(c["path"])
            before = f.stat().st_size
            if apply:
                try:
                    after = self._rewrite_image(f)
                    saved += max(0, before - after)
                    self._audit("optimize", f, before, False,
                                f"重采样宽≤{self.img_max_w} {self.img_format} q{self.img_quality}")
                except Exception as e:  # 单张失败不拖垮整批
                    done.append({"path": str(f), "ok": False, "error": str(e)})
                    continue
            done.append({"path": str(f), "ok": True, "bytes": before})
        return envelope("storage.optimize",
                        data={"apply": apply, "saved_bytes": saved,
                              "items": done, "plan": plan})

    def _rewrite_image(self, f: Path) -> int:
        from PIL import Image
        with Image.open(f) as im:
            im = im.convert("RGB")
            w, h = im.size
            if w > self.img_max_w:
                nh = max(1, round(h * self.img_max_w / w))
                im = im.resize((self.img_max_w, nh), Image.LANCZOS)
            suffix = ".jpg" if self.img_format == "JPEG" else ".webp"
            out = f.with_suffix(suffix)
            kwargs = {"quality": self.img_quality} if self.img_format == "JPEG" else \
                     {"quality": self.img_quality, "method": 6}
            im.save(out, format=self.img_format, **kwargs)
        if out != f:
            f.unlink(missing_ok=True)
        return out.stat().st_size

    # ------------------------------------------------------------ 抓图判定
    def should_thumb(self, event_type: str) -> bool:
        """该事件类型是否需要抓缩略图。move/wheel/心跳类不抓，语义事件才抓。"""
        if event_type in self.thumb_no:
            return False
        if event_type in self.thumb_yes:
            return True
        # 未列入显式清单：保守不抓（避免 move 类刷屏）
        return False

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        usage = self.usage()
        plan = self.plan_prune()
        return envelope("storage.status", data={
            "usage": usage,
            "breakdown": self.breakdown(),
            "reclaimable_bytes": plan["reclaimable_bytes"],
            "busy": plan["busy"],
            "protected_audit": sorted(self.audit_names),
            "protected_count": plan.get("protected_count", 0),
            "protected": plan.get("protected", []),
            "top_candidates": plan["candidates"][:10],
            "trace_keep_days": self.trace_days,
            "evidence_keep_runs": self.evidence_keep,
            "state_keep": self.state_keep,
        })


def shutil_rmtree(p: Path) -> None:
    import shutil
    shutil.rmtree(p, ignore_errors=True)


# ---------------------------------------------------------------- CLI
def cli(argv: list[str] | None = None) -> dict:
    p = argparse.ArgumentParser(prog="dp.storage", description="存储治理（默认 dry-run）")
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("status")
    pr = sub.add_parser("prune")
    pr.add_argument("--apply", action="store_true", help="真删除（默认 dry-run）")
    op = sub.add_parser("optimize-images")
    op.add_argument("--apply", action="store_true", help="真重采样（默认 dry-run）")
    args = p.parse_args(argv)

    migrate_state_root()
    st = Storage()
    if args.op == "status":
        return st.status()
    if args.op == "prune":
        return st.prune(apply=bool(getattr(args, "apply", False)))
    if args.op == "optimize-images":
        return st.optimize_images(apply=bool(getattr(args, "apply", False)))
    return envelope("storage", ok=False, code="BAD_OP", msg=f"未知命令 {args.op}")


def main(argv: list[str] | None = None) -> int:
    out = cli(argv)
    from .util import emit
    emit(out)
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
