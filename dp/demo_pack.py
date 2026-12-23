# -*- coding: utf-8 -*-
"""演示包装（接口 + 帧渲染）：把证据截图串成带高亮框和字幕的成片。

  * 有 ffmpeg（PATH 里能找到）→ 直接出 mp4（行为保持不变）；
  * 没有 ffmpeg（本机当前就没有）→ 返回 NO_RENDERER，除了现有的 frames/ +
    render_cmd.txt，再用现有依赖 PIL 额外产出两份离线成片：
      - output.gif：逐帧合成的循环 GIF（loop=0，duration 按 fps 换算）；
      - player.html：完全离线自包含的单文件播放器（帧以 base64 data URI 内嵌，
        逐帧播放 + 字幕条 + 播放/暂停/上一帧/下一帧），双击 file:// 即可观看。
  * 绝不在线下载 ffmpeg，也不下载任何新包；播放器不引用 CDN 或外部文件。

用法：
    dp.cli demo-pack <run_id>                 # 用 routine 证据（有多少图串多少图）
    dp.cli demo-pack --visual <glob>          # 用 logs/visual 的截图 + win_rect 当高亮框
    dp.cli demo-pack <run_id> --out <dir> --fps 2

帧来源约定：每条素材是 {"png": 路径, "rect": [l,t,r,b] 或 null, "caption": 文本}。
高亮框坐标按"整屏坐标"给，本模块自己换算到截图内的像素位置（截图是窗口局部的）。
"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path

from .util import ROOT, envelope, now_iso

EVID_DIR = ROOT / "logs" / "routine-evidence"
VIS_DIR = ROOT / "logs" / "visual"
OUT_DIR = ROOT / "logs" / "demo"
FPS_MIN, FPS_MAX = 1, 6

# 离线播放器模板：__TOTAL__ / __FPS__ / __PAYLOAD__ 由 _player_html 替换。
# 注意：整份文件不得出现任何 http(s):// 外链，也不引用外部脚本/样式/图片。
_PLAYER_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Demo Pack 播放器</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; background: #101218; color: #f0f0f0;
         font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif; }
  header { text-align: center; padding: 18px 12px 6px; }
  h1 { font-size: 18px; margin: 0 0 6px; }
  .meta { font-size: 13px; color: #9aa0ad; }
  main { max-width: 960px; margin: 0 auto; padding: 12px 16px 32px; }
  .stage { background: #1c1f27; border: 1px solid #2a2e38; border-radius: 10px;
           padding: 10px; text-align: center; }
  .stage img { max-width: 100%; max-height: 70vh; border-radius: 6px; }
  .caption { margin-top: 10px; background: #16181f; border: 1px solid #262a33;
             border-radius: 8px; padding: 10px 12px; font-size: 14px; line-height: 1.6;
             min-height: 44px; word-break: break-word; }
  .controls { margin-top: 12px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  button { background: #2b313d; color: #f0f0f0; border: 1px solid #3a4150;
           border-radius: 8px; padding: 8px 14px; font-size: 14px; cursor: pointer; }
  button:hover { background: #363e4c; }
  .pos { margin-left: auto; font-size: 13px; color: #9aa0ad; }
</style>
</head>
<body>
<header>
  <h1>Demo Pack 播放器</h1>
  <div class="meta">总帧数：<span id="total">__TOTAL__</span> 帧 · FPS：<span id="fps">__FPS__</span></div>
</header>
<main>
  <div class="stage"><img id="frame" alt="当前帧"></div>
  <div class="caption" id="caption"></div>
  <div class="controls">
    <button id="prev" type="button">&#9198; 上一帧</button>
    <button id="play" type="button">&#9654; 播放 / 暂停</button>
    <button id="next" type="button">下一帧 &#9197;</button>
    <span class="pos" id="pos"></span>
  </div>
</main>
<script>
const DATA = __PAYLOAD__;
const frames = DATA.frames;
const total = frames.length;
let cur = 0, playing = false, timer = null;
const img = document.getElementById("frame");
const cap = document.getElementById("caption");
const pos = document.getElementById("pos");

function show(i) {
  cur = (i + total) % total;
  img.src = frames[cur].src;
  cap.textContent = frames[cur].caption;
  pos.textContent = "第 " + (cur + 1) + " / " + total + " 帧";
}
function tick() { show(cur + 1); }
function play() {
  if (playing) { pause(); return; }
  playing = true;
  timer = setInterval(tick, Math.max(1, Math.round(1000 / DATA.fps)));
}
function pause() {
  playing = false;
  if (timer) { clearInterval(timer); timer = null; }
}
document.getElementById("prev").onclick = function () { pause(); show(cur - 1); };
document.getElementById("next").onclick = function () { pause(); show(cur + 1); };
document.getElementById("play").onclick = play;
document.addEventListener("keydown", function (e) {
  if (e.code === "ArrowLeft") { pause(); show(cur - 1); }
  else if (e.code === "ArrowRight") { pause(); show(cur + 1); }
  else if (e.code === "Space") { e.preventDefault(); play(); }
});
show(0);
</script>
</body>
</html>
"""


def _find_ffmpeg() -> str | None:
    for name in ("ffmpeg.exe", "ffmpeg"):
        p = shutil.which(name)
        if p:
            return p
    return None


def frames_from_run(run_id: str) -> list[dict]:
    """routine 证据目录 → 帧清单。没存截图的步骤只出字幕卡（灰底）。"""
    d = EVID_DIR / run_id
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("step-*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  坏一个文件不该毁整条证据链
            continue
        png = None
        for cand in sorted(d.glob(f"step-{int(rec.get('step') or 0):02d}*.png")):
            png = cand
        files = rec.get("files") or {}
        for v in files.values():
            if isinstance(v, str) and v.lower().endswith(".png"):
                png = Path(v)
        seg = rec.get("segment") or ""
        cap = (f"#{rec.get('step')} {seg + ' ' if seg else ''}"
               f"{rec.get('op')} {rec.get('name') or ''} → "
               f"{'ok' if rec.get('ok') else (rec.get('error') or {}).get('code', 'fail')}")
        out.append({"png": str(png) if png else None, "rect": rec.get("rect"),
                    "caption": cap.strip()})
    return out


def frames_from_visual(pattern: str = "*.json") -> list[dict]:
    """视觉层证据 → 帧清单：用 win_rect 当高亮框，desc 当字幕。"""
    if not VIS_DIR.exists():
        return []
    out = []
    for p in sorted(VIS_DIR.glob(pattern)):
        if not p.name.endswith(".json"):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        png = p.with_name(p.stem.replace("-tpl", "-shot").replace("-ocr", "-shot") + ".png")
        shot = d.get("shot") or d.get("screenshot")
        png = Path(shot) if shot else (png if png.exists() else None)
        desc = d.get("desc") or {}
        cap = (f"{p.stem} | "
               f"{'template=' + str(desc.get('template')) if desc.get('template') else 'text=' + str(desc.get('text'))}"
               f" | conf={d.get('confidence') if d.get('confidence') is not None else d.get('template_score')}")
        out.append({"png": str(png) if png else None, "rect": d.get("hit_rect") or d.get("rect"),
                    "caption": cap})
    return out


def _wrap(text: str, n: int = 34) -> list[str]:
    lines, cur = [], ""
    for ch in text:
        cur += ch
        if len(cur) >= n:
            lines.append(cur)
            cur = ""
    if cur:
        lines.append(cur)
    return lines[:3]


def render_frames(frames: list[dict], out_dir: Path) -> dict:
    """把帧清单渲染成 PNG（高亮框 + 底部字幕条）。无截图的步骤画成纯字幕卡。"""
    from PIL import Image, ImageDraw, ImageFont

    try:
        font = ImageFont.truetype("msyh.ttc", 22)
    except Exception:  # noqa: BLE001  没微软雅黑就用默认位图字体
        font = ImageFont.load_default()

    out_dir.mkdir(parents=True, exist_ok=True)
    written, missing = [], []
    for idx, fr in enumerate(frames, 1):
        png = fr.get("png")
        if png and Path(png).exists():
            img = Image.open(png).convert("RGB")
            # 窗口局部截图 → 高亮框按整屏坐标换算
            rect = fr.get("rect")
            win = fr.get("win_rect")
            if rect and win:
                dx, dy = rect[0] - win[0], rect[1] - win[1]
                box = [dx, dy, dx + (rect[2] - rect[0]), dy + (rect[3] - rect[1])]
                ImageDraw.Draw(img).rectangle(box, outline=(255, 60, 60), width=3)
        else:
            missing.append(idx)
            img = Image.new("RGB", (900, 300), (28, 30, 36))

        band = 34 + 26 * len(_wrap(fr.get("caption") or ""))
        canvas = Image.new("RGB", (img.width, img.height + band), (16, 18, 24))
        canvas.paste(img, (0, 0))
        dr = ImageDraw.Draw(canvas)
        y = img.height + 8
        for line in _wrap(fr.get("caption") or ""):
            dr.text((12, y), line, fill=(240, 240, 240), font=font)
            y += 26
        p = out_dir / f"frame-{idx:03d}.png"
        canvas.save(p)
        written.append(str(p))
    return {"frames": written, "no_screenshot": missing}


def _list_pngs(frames_dir: Path) -> list[Path]:
    return sorted(frames_dir.glob("frame-*.png"))


def _gif_from_frames(frames_dir: Path, fps: int, gif_path: Path) -> dict:
    """用 PIL 把 frames/ 下的 PNG 合成循环 GIF（不依赖 ffmpeg）。

    统一尺寸（取最大宽高，不足铺深色底），首帧自适应调色板量化后其余帧共用该
    调色板；duration 按 fps 换算成毫秒，loop=0 永久循环。
    """
    from PIL import Image

    pngs = _list_pngs(frames_dir)
    if not pngs:
        return {"path": None, "frames": 0, "bytes": 0}
    duration_ms = max(1, round(1000 / fps))
    rgb_frames, w, h = [], 0, 0
    for p in pngs:
        im = Image.open(p).convert("RGB")
        w, h = max(w, im.width), max(h, im.height)
        rgb_frames.append(im)
    padded = []
    for im in rgb_frames:
        canvas = Image.new("RGB", (w, h), (16, 18, 24))
        canvas.paste(im, (0, 0))
        padded.append(canvas)
    palette = padded[0].quantize(colors=256, method=Image.MEDIANCUT)
    pal_frames = [palette]
    for im in padded[1:]:
        pal_frames.append(im.quantize(palette=palette, dither=Image.FLOYDSTEINBERG))
    pal_frames[0].save(gif_path, save_all=True, append_images=pal_frames[1:],
                       duration=duration_ms, loop=0, optimize=True, disposal=2)
    return {"path": str(gif_path), "frames": len(pngs), "bytes": gif_path.stat().st_size}


def _player_html(frames_dir: Path, captions: list[str], fps: int,
                 html_path: Path) -> dict:
    """生成完全离线自包含的单文件 HTML 播放器（帧以 base64 data URI 内嵌）。"""
    pngs = _list_pngs(frames_dir)
    items = []
    total = len(pngs)
    for idx, p in enumerate(pngs, 1):
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        cap = (captions[idx - 1] or "").strip() if idx - 1 < len(captions) else ""
        if not cap:
            cap = f"第 {idx} 帧 / 共 {total} 帧"
        items.append({"src": f"data:image/png;base64,{b64}", "caption": cap})
    payload = json.dumps({"frames": items, "fps": fps, "total": total},
                         ensure_ascii=False)
    # 防止字符串里的 "</script>" 截断脚本：把 "</" 转义成 "<\/"（JS 字符串里等价）
    payload = payload.replace("</", "<\\/")
    html = (_PLAYER_TEMPLATE
            .replace("__TOTAL__", str(total))
            .replace("__FPS__", str(fps))
            .replace("__PAYLOAD__", payload))
    html_path.write_text(html, encoding="utf-8")
    return {"path": str(html_path), "frames": total, "bytes": html_path.stat().st_size}


def build(run_id: str | None = None, visual: str | None = None,
          out: str | None = None, fps: int = 2) -> dict:
    if not run_id and not visual:
        return envelope("demo.pack", ok=False, code="BAD_ARGS",
                        msg="要给 run_id 或 --visual <glob>")
    frames = frames_from_run(run_id) if run_id else frames_from_visual(visual or "*.json")
    if not frames:
        return envelope("demo.pack", ok=False, code="NO_FRAMES",
                        msg="没有可用素材（run 证据里没有图，或视觉证据目录为空）")
    fps = max(FPS_MIN, min(FPS_MAX, int(fps or 2)))
    odir = Path(out) if out else OUT_DIR / (run_id or f"visual-{now_iso()[:19].replace(':', '')}")
    rendered = render_frames(frames, odir / "frames")
    mp4 = odir / "demo.mp4"
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        cmd = (f"{ffmpeg or 'ffmpeg'} -y -framerate {fps} -i \"{odir / 'frames' / 'frame-%03d.png'}\" "
               f"-vf \"pad=ceil(iw/2)*2:ceil(ih/2)*2\" -pix_fmt yuv420p \"{mp4}\"")
        (odir / "render_cmd.txt").write_text(cmd + "\n", encoding="utf-8")
        captions = [fr.get("caption") or "" for fr in frames]
        gif: dict = {"path": None, "frames": 0, "bytes": 0}
        gif_error = None
        html: dict = {"path": None, "frames": 0, "bytes": 0}
        html_error = None
        try:
            gif = _gif_from_frames(odir / "frames", fps, odir / "output.gif")
        except Exception as exc:  # noqa: BLE001  GIF 出问题不拖累已落盘的帧
            gif_error = f"{type(exc).__name__}: {exc}"
        try:
            html = _player_html(odir / "frames", captions, fps, odir / "player.html")
        except Exception as exc:  # noqa: BLE001
            html_error = f"{type(exc).__name__}: {exc}"
        return envelope("demo.pack", {
            "out_dir": str(odir), "frames": len(rendered["frames"]),
            "no_screenshot": rendered["no_screenshot"], "mp4": None,
            "renderer": "none", "render_cmd": cmd,
            "fps": fps,
            "gif": gif["path"], "gif_frames": gif["frames"], "gif_bytes": gif["bytes"],
            "gif_error": gif_error,
            "player_html": html["path"], "html_frames": html["frames"],
            "html_bytes": html["bytes"], "html_error": html_error},
            ok=False, code="NO_RENDERER",
            msg="本机没有 ffmpeg：已产出 frames/、output.gif 与离线 player.html，"
                "双击 player.html 即可观看；装好 ffmpeg 后也可照 render_cmd.txt 出 mp4")
    r = subprocess.run([ffmpeg, "-y", "-framerate", str(fps), "-i",
                        str(odir / "frames" / "frame-%03d.png"),
                        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
                        str(mp4)], capture_output=True, text=True)
    return envelope("demo.pack", {
        "out_dir": str(odir), "frames": len(rendered["frames"]),
        "no_screenshot": rendered["no_screenshot"], "mp4": str(mp4),
        "renderer": ffmpeg, "rc": r.returncode}, ok=r.returncode == 0,
        code=None if r.returncode == 0 else "FFMPEG_FAILED",
        msg="" if r.returncode == 0 else (r.stderr or "")[-300:])


def cli(argv: list[str]) -> dict:
    run_id = argv[0] if argv and not argv[0].startswith("--") else None
    visual = out = None
    fps = 2
    if run_id and run_id.startswith("visual:"):
        # 顶层 argparse 的 REMAINDER 吃不到首个 --xxx，所以视觉素材用 visual:<glob> 这种写法
        visual, run_id = run_id[len("visual:"):], None
    for j, a in enumerate(argv):
        if a == "--visual" and j + 1 < len(argv):
            visual = argv[j + 1]
        if a == "--out" and j + 1 < len(argv):
            out = argv[j + 1]
        if a == "--fps" and j + 1 < len(argv):
            fps = int(argv[j + 1])
    return build(run_id=run_id, visual=visual, out=out, fps=fps)


if __name__ == "__main__":
    import sys
    print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
