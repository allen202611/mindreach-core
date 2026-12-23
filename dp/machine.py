# -*- coding: utf-8 -*-
"""机器指纹：只用于"这台机器是否在已授权名单里"。

取值优先级：
1. HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid（Windows 安装期生成，重装系统才变）
2. 系统盘卷序列号 + 计算机名（MachineGuid 读不到时的兜底）

只做单向哈希（sha256 前 16 位），不保存原始 GUID，不上传、不联网。
隐私口径：设备标识符属于个人信息，会写进 PRIVACY（用途：本机授权校验，不离开本机）。
"""
from __future__ import annotations

import hashlib
import os
import platform
import subprocess
from functools import lru_cache


def _machine_guid() -> str:
    try:
        import winreg  # noqa: PLC0415

        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
        v, _ = winreg.QueryValueEx(k, "MachineGuid")
        winreg.CloseKey(k)
        if isinstance(v, str) and len(v) >= 16:
            return v.strip()
    except Exception:
        pass
    return ""


def _volume_serial() -> str:
    """系统盘卷序列号（wmic 已在新系统里废弃，改用 ctypes 读）。"""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(64)
        serial = ctypes.c_ulong(0)
        if ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(os.environ.get("SystemDrive", "C:") + "\\"),
            buf, 64, ctypes.byref(serial), None, None, None, 0
        ):
            return f"{buf.value}:{serial.value}"
    except Exception:
        pass
    return ""


def _wmic_serial() -> str:
    try:
        out = subprocess.run(
            ["wmic", "csproduct", "get", "uuid"],
            capture_output=True, text=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        return lines[1] if len(lines) > 1 else ""
    except Exception:
        return ""


@lru_cache(maxsize=1)
def raw_id() -> str:
    parts = [_machine_guid(), _volume_serial(), _wmic_serial(), platform.node()]
    return "|".join(p or "" for p in parts)


@lru_cache(maxsize=1)
def device_id() -> str:
    """16 位十六进制设备号；同一台机器稳定，不同机器不同。"""
    return "dev-" + hashlib.sha256(raw_id().encode("utf-8")).hexdigest()[:16]


def describe() -> dict:
    return {"device_id": device_id(), "host": platform.node(),
            "os": platform.system() + " " + platform.release()}
