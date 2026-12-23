# -*- coding: utf-8 -*-
"""OCR 感知：走 Windows 自带 Windows.Media.Ocr（免装第三方包）。

实现方式是子进程桥：PowerShell 5.1 + tools/ocr_win.ps1（PS7 无法投影 WinRT 类型）。
坐标始终换算回虚拟桌面物理像素，调用方不需要知道桥的存在。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from .util import ROOT, CACHE

PS51 = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
BRIDGE = ROOT / "tools" / "ocr_win.ps1"
OUTDIR = CACHE / "ocr"
_CREATE_NO_WINDOW = 0x08000000


class OcrError(RuntimeError):
    """桥不可用或识别失败；code 供上层转成信封错误码。"""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def _ps_exe() -> str:
    if PS51.exists():
        return str(PS51)
    import shutil
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        raise OcrError("NO_PS", "找不到 powershell.exe，无法启动 OCR 桥")
    return exe


def available() -> dict:
    """探测 OCR 桥与可用语言包（不识别图片）。"""
    if not BRIDGE.exists():
        return {"ok": False, "why": f"缺少桥脚本 {BRIDGE}"}
    # 直接问引擎：跑一张 1x1 白图成本最低，但更省事的是列出语言
    probe = (
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null;"
        "try { $null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
        "( [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages |"
        " ForEach-Object { $_.LanguageTag }) -join ',' } catch { 'ERR:' + $_.Exception.Message }"
    )
    try:
        r = subprocess.run([_ps_exe(), "-NoProfile", "-NonInteractive", "-Command", probe],
                           capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="replace",
                           creationflags=_CREATE_NO_WINDOW)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}
    out = (r.stdout or "").strip()
    if out.startswith("ERR:") or not out:
        return {"ok": False, "why": out or (r.stderr or "").strip()[:200]}
    return {"ok": True, "langs": [s for s in out.split(",") if s]}


def ocr_image(path, lang: str = "", timeout: int = 60) -> dict:
    """识别单张图片，返回 {ok,lang,width,height,text,lines,bridgem_ms,ms}。"""
    p = Path(path)
    if not p.exists():
        raise OcrError("NO_FILE", f"图片不存在: {p}")
    OUTDIR.mkdir(parents=True, exist_ok=True)
    out = OUTDIR / f"ocr_{int(time.time() * 1000)}.json"
    cmd = [_ps_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(BRIDGE), "-ImagePath", str(p), "-Out", str(out)]
    if lang:
        cmd += ["-Lang", lang]
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace",
                           creationflags=_CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise OcrError("TIMEOUT", f"OCR 超时（>{timeout}s）")
    elapsed = int((time.time() - t0) * 1000)
    if not out.exists():
        raise OcrError("NO_OUTPUT", f"桥没有产出结果；stderr={(r.stderr or '').strip()[:300]}")
    raw = out.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        raise OcrError("BAD_JSON", f"桥输出不是 JSON: {e}")
    finally:
        out.unlink(missing_ok=True)
    if not data.get("ok"):
        raise OcrError("OCR_FAIL", str(data.get("error") or "未知错误"))
    data["ms"] = elapsed
    return data


def ocr_rect(cfg_capture: dict, rect=None, lang: str = "", max_w: int = 0,
             scale: float = 1.0, timeout: int = 60) -> dict:
    """抓一块屏幕再识别；rect=None 表示整虚拟屏。

    max_w>0 先缩到该宽度（提速但伤小字）；scale>1 先放大再识别（小字提准确率，
    代价是耗时线性上升，2 倍一般够用）。
    返回的 line/word 坐标已经换算成虚拟桌面物理像素。
    """
    from .capture import Screen

    sc = Screen(cfg_capture)
    try:
        rx, ry, rw, rh = rect or sc.virtual_rect()
        gw, gh = int(rw), int(rh)
        if max_w and gw > max_w:
            gh = max(1, round(rh * max_w / gw))
            gw = int(max_w)
        arr = sc.grab(gw, gh, (rx, ry, rw, rh))
        png = sc._encode_png(arr, 6)

        up = float(scale or 1.0)
        if up > 1.01:
            import io
            from PIL import Image
            im = Image.open(io.BytesIO(png))
            im = im.resize((int(im.width * up), int(im.height * up)), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="PNG", compress_level=3)
            png = buf.getvalue()

        OUTDIR.mkdir(parents=True, exist_ok=True)
        img = OUTDIR / f"cap_{int(time.time() * 1000)}.png"
        img.write_bytes(png)
        try:
            data = ocr_image(img, lang=lang, timeout=timeout)
        finally:
            img.unlink(missing_ok=True)
    finally:
        # 红队 C2：Screen 用完即关，释放 DC/DIB，不随每次调用泄漏一套 GDI 表面
        try:
            sc.close()
        except Exception:  # noqa: BLE001
            pass

    sx = rw / max(gw, 1) / (up if up > 1.01 else 1.0)
    sy = rh / max(gh, 1) / (up if up > 1.01 else 1.0)
    for ln in data.get("lines") or []:
        for node in (ln, ) + tuple(ln.get("words") or []):
            x, y, w, h = node.get("rect") or [0, 0, 0, 0]
            node["rect"] = [int(round(rx + x * sx)), int(round(ry + y * sy)),
                            int(round(w * sx)), int(round(h * sy))]
    data["region"] = [rx, ry, rw, rh]
    data["scale"] = up
    return data


def find_text(needle: str, data: dict, contains: bool = True) -> list[dict]:
    """在 OCR 结果里按文字找元素，返回命中行（含中心点），供语义点击用。"""
    key = (needle or "").strip().lower()
    if not key:
        return []
    hits = []
    for ln in data.get("lines") or []:
        text = (ln.get("text") or "").replace(" ", "").lower()
        target = key.replace(" ", "")
        if (target in text) if contains else (text == target):
            x, y, w, h = ln.get("rect") or [0, 0, 0, 0]
            hits.append({"text": ln.get("text"), "rect": [x, y, w, h],
                         "center": {"x": x + w // 2, "y": y + h // 2}})
    return hits


def selftest() -> dict:
    """模块自检：语言包、真识别一张自造图，回报耗时。"""
    from PIL import Image, ImageDraw

    report: dict = {"bridge": str(BRIDGE), "exists": BRIDGE.exists()}
    report["available"] = available()
    img = OUTDIR / "selftest_ocr.png"
    OUTDIR.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (900, 220), (255, 255, 255))
    d = ImageDraw.Draw(im)
    font = None
    for name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
        try:
            from PIL import ImageFont
            font = ImageFont.truetype(name, 40)
            break
        except Exception:  # noqa: BLE001
            continue
    d.text((24, 40), "Qiaoshou OCR 12345", fill=(0, 0, 0), font=font)
    d.text((24, 120), "保存 取消 确定", fill=(0, 0, 0), font=font)
    im.save(img)
    try:
        data = ocr_image(img, lang="zh-Hans-CN")
        report["ocr"] = {"ok": True, "lang": data.get("lang"), "ms": data.get("ms"),
                         "text": (data.get("text") or "").replace("\n", " ")[:120],
                         "lines": len(data.get("lines") or [])}
        report["find_12345"] = find_text("12345", data)
    except OcrError as e:
        report["ocr"] = {"ok": False, "code": e.code, "msg": str(e)}
    finally:
        img.unlink(missing_ok=True)
    return report


if __name__ == "__main__":
    from .util import emit
    emit({"ok": True, "cmd": "ocr.selftest", "data": selftest()})
    sys.exit(0)

