# -*- coding: utf-8 -*-
"""demo-pack 离线成片自检：GIF + 单文件 HTML 播放器（离线，不联网、不动桌面）。

用法：
  .venv\\Scripts\\python.exe -X utf8 selftest_demo.py                 # 校验默认产物目录
  .venv\\Scripts\\python.exe -X utf8 selftest_demo.py --dir <dir>     # 校验指定产物目录
  .venv\\Scripts\\python.exe -X utf8 selftest_demo.py --run <run_id>  # 临时目录重建并校验

覆盖断言：
  A 目录里 frames/、output.gif、player.html 同时存在；
  B GIF 能被 PIL 打开，帧数 == frames 目录里的 PNG 数，loop=0；
  C player.html 内嵌帧数与 PNG 数一致，data URI 数量一致；
  D HTML 里没有 http(s):// 外链，不引用外部脚本/样式/图片；
  E 输出字节数与帧数随结果 JSON 一并报告。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import demo_pack  # noqa: E402

DEFAULT_DIR = ROOT / "logs" / "demo" / "segmented-demo-20261220-194724"


def _check_dir(odir: Path) -> dict:
    from PIL import Image

    report: dict = {"dir": str(odir), "ok": False, "checks": {}, "errors": []}
    frames_dir = odir / "frames"
    gif_path = odir / "output.gif"
    html_path = odir / "player.html"

    # A. 三个产物都在
    for name, p in (("frames", frames_dir), ("output.gif", gif_path),
                    ("player.html", html_path)):
        if not p.exists():
            report["errors"].append(f"缺少产物: {name} ({p})")
    if report["errors"]:
        return report

    pngs = sorted(frames_dir.glob("frame-*.png"))
    n_png = len(pngs)
    report["checks"]["png_frames"] = n_png

    # B. GIF 帧数 == PNG 数，loop=0
    with Image.open(gif_path) as gif:
        n_gif = gif.n_frames
        loop = gif.info.get("loop", None)
        duration = gif.info.get("duration", None)
    report["checks"]["gif_frames"] = n_gif
    report["checks"]["gif_loop"] = loop
    report["checks"]["gif_duration_ms"] = duration
    report["checks"]["gif_bytes"] = gif_path.stat().st_size
    if n_gif != n_png:
        report["errors"].append(f"GIF 帧数 {n_gif} != PNG 数 {n_png}")
    if loop != 0:
        report["errors"].append(f"GIF loop={loop}，期望 0（永久循环）")

    # C+D. HTML 内嵌帧数 / data URI / 外链扫描
    html = html_path.read_text(encoding="utf-8")
    report["checks"]["html_bytes"] = html_path.stat().st_size
    m = re.search(r"const DATA = (\{.*?\});\n", html, re.S)
    if not m:
        report["errors"].append("player.html 里找不到内嵌 DATA 对象")
    else:
        try:
            data = json.loads(m.group(1))
            n_html = len(data.get("frames", []))
            report["checks"]["html_frames"] = n_html
            report["checks"]["html_fps"] = data.get("fps")
            if n_html != n_png:
                report["errors"].append(f"HTML 内嵌帧数 {n_html} != PNG 数 {n_png}")
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"解析 HTML DATA 失败: {type(exc).__name__}: {exc}")

    n_data_uri = html.count("data:image/png;base64,")
    report["checks"]["html_data_uris"] = n_data_uri
    if n_data_uri != n_png:
        report["errors"].append(f"HTML data URI 数 {n_data_uri} != PNG 数 {n_png}")

    for bad in ("http://", "https://"):
        if bad in html:
            report["errors"].append(f"HTML 含外链字符串: {bad}")
    for tag in ("<link", "<script src", 'href="http', 'src="http'):
        if tag in html:
            report["errors"].append(f"HTML 引用了外部资源: {tag}")

    report["ok"] = not report["errors"]
    return report


def main(argv: list[str]) -> int:
    run_id = None
    odir: Path | None = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--dir" and i + 1 < len(argv):
            odir = Path(argv[i + 1]); i += 2
        elif a == "--run" and i + 1 < len(argv):
            run_id = argv[i + 1]; i += 2
        else:
            i += 1

    if run_id:
        with tempfile.TemporaryDirectory(prefix="dp_demo_selftest_") as tmp:
            env = demo_pack.build(run_id=run_id, out=str(Path(tmp) / "out"), fps=2)
            data = env.get("data") or {}
            report = _check_dir(Path(data["out_dir"]))
            report["build_envelope"] = {
                "ok": env.get("ok"), "code": (env.get("error") or {}).get("code"),
                "frames": data.get("frames"), "gif": data.get("gif"),
                "player_html": data.get("player_html"),
            }
    else:
        target = odir or DEFAULT_DIR
        report = _check_dir(target)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
