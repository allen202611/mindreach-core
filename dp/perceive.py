# -*- coding: utf-8 -*-
"""感知层：帧比对、变化检测、缩略图、给模型看的紧凑字符视图。

业务数据只 return dict/str；调试信息走 stderr。
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

import numpy as np

from .capture import Screen, to_gray
from .util import CACHE

RAMP = " .:-=+*#%@"


def _resize_gray(arr: np.ndarray, w: int, h: int) -> np.ndarray:
    """灰度 ndarray 缩到 (w,h)，返回 uint8。"""
    from PIL import Image
    im = Image.fromarray(arr.astype(np.uint8)).resize((max(1, w), max(1, h)),
                                                      Image.BILINEAR)
    return np.asarray(im, dtype=np.uint8)


def compare_patches(a: np.ndarray | None, b: np.ndarray | None,
                    change_min: float = 2.0) -> dict:
    """两帧回读比对：尺寸不一致先归一到同尺寸再比（红队 B5）。

    旧行为：形状不同直接判 ``changed=True, diff=999`` —— 窗口 resize / 滚动 /
    布局重排导致补丁尺寸变化时会误报"已生效"，跳过 VISUAL_UNCONFIRMED 停手。
    新行为：尺寸抖动 → 两帧都缩到共同尺寸后算平均灰度差；拿不到图时
    ``comparable=False``，调用方必须保守停手，不许冒充变化。

    返回 ``{"changed","diff","comparable","normalized"}``。
    """
    if a is None or b is None or getattr(a, "shape", None) is None \
            or getattr(b, "shape", None) is None:
        return {"changed": False, "diff": 0.0, "comparable": False, "normalized": False}
    normalized = False
    if a.shape != b.shape:
        tw, th = max(a.shape[1], b.shape[1]), max(a.shape[0], b.shape[0])
        a = _resize_gray(a, tw, th)
        b = _resize_gray(b, tw, th)
        normalized = True
    diff = float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())
    return {"changed": diff >= float(change_min), "diff": round(diff, 3),
            "comparable": True, "normalized": normalized}


@dataclass
class Frame:
    """纯数据帧：灰度流、色块、变化判定、变化格、包围盒、短哈希。"""

    ts: float
    grid: np.ndarray
    blocks: np.ndarray
    changed: bool
    ratio: float
    cells: list
    bbox: list | None
    hash: str


class Perceiver:
    """抓帧、与上一帧比对，产出模型可读的紧凑文本视图。"""

    def __init__(self, cfg: dict, size=None):
        cap = cfg.get("capture", cfg) if isinstance(cfg, dict) else cfg
        self.cfg = cap or {}
        self.size = tuple(size) if size else tuple(self.cfg.get("grid", [96, 60]))
        self.screen = Screen(self.cfg)

        self._threshold = float(self.cfg.get("diff_threshold", 0.015))
        self._cell_th = int(self.cfg.get("cell_threshold", 12))
        self._levels = int(self.cfg.get("levels", 4))
        self._heartbeat_s = float(self.cfg.get("heartbeat_s", 2.0))

        self._prev: Frame | None = None
        self._prev_grid: np.ndarray | None = None
        self._prev_blocks: np.ndarray | None = None
        self._last_snap = 0.0
        self._last_change = 0.0

    # ---- 抓帧与比对 ----

    def snapshot(self, rect=None) -> Frame:
        """抓一帧并和上一帧比对，自动更新心跳时间。

        rect 给定时只抓这一块（[l, t, w, h]），用于"只盯竖屏工作区"的场合：
        主屏是用户在用的，整屏比对会被用户的鼠标/滚动误判成变化。
        """
        gw, gh = self.size
        arr = self.screen.grab(gw, gh, rect=rect)
        grid = to_gray(arr)
        blocks = self.screen.blocks_from_gray(grid, 12, 8)

        changed = False
        ratio = 0.0
        cells: list = []
        bbox: list | None = None

        if self._prev_grid is not None:
            if grid.shape != self._prev_grid.shape:
                # 尺寸抖动：归一后再比；bbox/cells 不可靠，留空（红队 B5）
                cmp = compare_patches(grid, self._prev_grid,
                                       change_min=self._threshold * 255.0)
                ratio = min(1.0, cmp["diff"] / 255.0)
                changed = cmp["changed"]
                cells, bbox = [], None
            else:
                diff = np.abs(grid.astype(np.int16) - self._prev_grid.astype(np.int16))
                mask = diff > self._cell_th
                ratio = float(mask.mean())
                changed = ratio >= self._threshold

            if changed and grid.shape == self._prev_grid.shape:
                vx, vy, vw, vh = self.screen.virtual_rect()
                bgw, bgh = blocks.shape[1], blocks.shape[0]
                ys_b = np.linspace(0, gh, bgh + 1).astype(int)
                xs_b = np.linspace(0, gw, bgw + 1).astype(int)
                # 块内多数表决：差异像素占比 >25% 才算该格变化，抑制散点抖动
                for r in range(bgh):
                    for c in range(bgw):
                        blk = mask[ys_b[r]:ys_b[r + 1], xs_b[c]:xs_b[c + 1]]
                        if blk.size and float(blk.mean()) > 0.25:
                            cur_mean = float(grid[ys_b[r]:ys_b[r + 1], xs_b[c]:xs_b[c + 1]].mean())
                            prev_mean = float(self._prev_grid[ys_b[r]:ys_b[r + 1],
                                              xs_b[c]:xs_b[c + 1]].mean())
                            direction = "up" if cur_mean > prev_mean else "down"
                            cells.append((int(c), int(r), direction))
                if cells:
                    bcol = [c for c, _, _ in cells]
                    brow = [r for _, r, _ in cells]
                    x0 = vx + int(round(min(bcol) / bgw * vw))
                    y0 = vy + int(round(min(brow) / bgh * vh))
                    x1 = vx + int(round(max(bcol) / bgw * vw))
                    y1 = vy + int(round(max(brow) / bgh * vh))
                else:
                    ys, xs = np.where(mask)
                    x0 = vx + int(round(xs.min() / gw * vw))
                    y0 = vy + int(round(ys.min() / gh * vh))
                    x1 = vx + int(round(xs.max() / gw * vw))
                    y1 = vy + int(round(ys.max() / gh * vh))
                bbox = [x0, y0, x1, y1]

        ts = time.time()
        frame = Frame(
            ts=ts,
            grid=grid,
            blocks=blocks,
            changed=changed,
            ratio=ratio,
            cells=cells,
            bbox=bbox,
            hash=hashlib.md5(blocks.tobytes()).hexdigest()[:8],
        )

        self._last_snap = ts
        if changed:
            self._last_change = ts
        self._prev = frame
        self._prev_grid = grid
        self._prev_blocks = blocks
        return frame

    def heartbeat_due(self) -> bool:
        """距上次抓帧超过心跳兜底间隔。"""
        if self._last_snap == 0.0:
            return True
        return (time.time() - self._last_snap) >= self._heartbeat_s

    def latest(self) -> Frame | None:
        return self._prev

    def close(self) -> None:
        """释放抓屏 Screen 的 GDI 表面池（红队 C2：Perceiver 此前无 close）。"""
        try:
            self.screen.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- 文本视图 ----

    def _level_to_char(self, level: int) -> str:
        if self._levels <= 1:
            return RAMP[0]
        idx = round(level * (len(RAMP) - 1) / (self._levels - 1))
        return RAMP[min(len(RAMP) - 1, max(0, idx))]

    def describe(self, frame: Frame | None = None, style: str = "blocks") -> str:
        """给模型看的紧凑文本：元信息一行 + 12×8 色块字符画 + 图例。"""
        f = frame or self._prev
        if f is None:
            return ""
        vx, vy, vw, vh = self.screen.virtual_rect()
        if self._last_change > 0.0:
            since_txt = f"{max(0.0, (f.ts - self._last_change) * 1000.0):.0f}ms"
        else:
            since_txt = "从未"
        bbox_txt = "-" if f.bbox is None else str(f.bbox)
        stamp = time.strftime("%H:%M:%S", time.localtime(f.ts))
        head = (f"t={stamp} 分辨率={vw}x{vh} 变化率={f.ratio * 100:.1f}% "
                f"bbox={bbox_txt} 距上次变化={since_txt}")

        if style == "blocks":
            rows = ["".join(self._level_to_char(int(lv)) for lv in row) for row in f.blocks]
        else:
            rows = self._clip_rows(f.grid, self.size[0], self.size[1])

        legend = f"图例: '{RAMP[0]}'=最暗 … '{RAMP[-1]}'=最亮，{len(RAMP)} 级灰度"
        return "\n".join([head, *rows, legend])

    def diff_text(self, frame: Frame | None = None) -> str:
        """只回变化格坐标与方向：`3 处变化: (4,2)↑ (7,5)↓ ...`。"""
        f = frame or self._prev
        if f is None or not f.changed:
            return "无变化"
        parts = [f"({c},{r}){'↑' if d == 'up' else '↓'}" for c, r, d in f.cells]
        if len(parts) > 20:
            parts = parts[:20] + [f"...共{len(f.cells)}格"]
        return f"{len(f.cells)} 处变化: " + " ".join(parts)

    def _clip_rows(self, gray: np.ndarray, gw: int, gh: int) -> list[str]:
        out: list[str] = []
        for row in gray:
            out.append("".join(RAMP[min(len(RAMP) - 1, int(v) * len(RAMP) // 256)] for v in row))
        return out

    def clip_text(self, frame: Frame | None = None, gw: int = 32, gh: int = 18) -> str:
        """32×18 细一点的字符视图（按目标尺寸重新抓帧降采样）。"""
        arr = self.screen.grab(int(gw), int(gh))
        gray = to_gray(arr)
        return "\n".join(self._clip_rows(gray, int(gw), int(gh)))

    # ---- 缩略图落盘 ----

    def save_thumb(self, frame: Frame | None = None) -> str:
        """存 _cache/screens/*.png，返回绝对路径。"""
        frames_dir = CACHE / "screens"
        frames_dir.mkdir(parents=True, exist_ok=True)
        png = self.screen.thumb_png()
        path = frames_dir / f"shot_{int(time.time() * 1000)}.png"
        path.write_bytes(png)
        return str(path)

