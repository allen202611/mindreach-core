# -*- coding: utf-8 -*-
"""可选增强依赖探针。

设计原则（见 CONTRACT 第 7 条）：核心只依赖 numpy/pillow/pywin32/comtypes；
其余包"有则加速、无则降级"。本模块只做**探测与登记**，不导入即崩溃。
"""
from __future__ import annotations

import importlib
import sys

# 名字 -> (pip 包名, 用途, 缺失影响)
OPTIONAL = {
    "cv2": ("opencv-python", "模板匹配走 OpenCV TM_CCOEFF_NORMED，比纯 numpy FFT 快数倍",
            "自动降级为 numpy-fft，功能不缺，只是慢"),
    "mcp": ("mcp", "官方 MCP Python SDK；用官方 SDK 可复用客户端生态与协议升级",
            "用内置 stdio JSON-RPC 实现（dp/mcp_server.py），已能对接 Claude/Cursor 等"),
    "dxcam": ("dxcam", "DXGI Desktop Duplication 抓屏，1080p 帧耗时可到 2-5ms",
              "用 GDI 复用表面（96x60 约 49ms），够用但慢一档"),
    "onnxruntime": ("onnxruntime", "本地跑小模型（如 UI 元素检测、OCR 后处理）",
                    "只能走规则 + Windows 自带 OCR"),
    "psutil": ("psutil", "更细的进程/句柄观测，辅助安全审计",
               "用 win32 API 兜底，信息略少"),
    "pyautogui": ("pyautogui", "跨平台备用输入通道",
                  "只用 win32 SendInput，够用"),
    "uiautomation": ("uiautomation", "UIA 树更省事的遍历封装",
                     "用 comtypes 直连 UIAutomationCore，已实现"),
}


def probe() -> dict:
    """返回每项是否可用、版本、缺失时的替代方案。"""
    rows = []
    for mod, (pkg, why, fallback) in OPTIONAL.items():
        try:
            m = importlib.import_module(mod)
            ver = getattr(m, "__version__", "") or getattr(m, "VERSION", "") or "已安装"
            rows.append({"module": mod, "pip": pkg, "installed": True,
                         "version": str(ver), "use": why, "fallback": ""})
        except Exception as e:  # noqa: BLE001
            rows.append({"module": mod, "pip": pkg, "installed": False,
                         "version": "", "use": why,
                         "fallback": fallback, "error": type(e).__name__})
    have = [r["pip"] for r in rows if r["installed"]]
    miss = [r["pip"] for r in rows if not r["installed"]]
    return {
        "python": sys.version.split()[0],
        "have": have,
        "missing": miss,
        "rows": rows,
        "install_hint": "" if not miss else
                        "pip install -i https://mirrors.aliyun.com/pypi/simple " + " ".join(miss),
    }

