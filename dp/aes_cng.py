# -*- coding: utf-8 -*-
"""用 Windows 自带 CNG（bcrypt.dll）做 AES-128-ECB，替代纯 Python 逐块实现。

为什么要有这个文件：
  纯 Python 的 AES 跑 2.8MB 要 **85 秒**（实测），而 CDN 上传只要 1.35 秒。
  瓶颈在加密，不在网络。系统自带的 bcrypt.dll 是 C 实现，同样的活毫秒级完成，
  且不引入任何第三方包（符合本项目「只用标准库」的约束）。

口径：
  - 只做 AES-128-ECB，PKCS#7 填充（对应 CNG 的 BCRYPT_BLOCK_PADDING）；
  - 加解密结果与 dp/im/media.py 的纯 Python 实现对拍一致（NIST 向量 + 大文件）；
  - 任何一步失败都抛异常，由调用方回退到纯 Python 实现，不影响正确性。
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes as wt

_IS_WIN = sys.platform == "win32"
_BCRYPT = None
_AVAILABLE = False

BCRYPT_BLOCK_PADDING = 0x00000001
NTSTATUS = ctypes.c_long


def _load() -> None:
    global _BCRYPT, _AVAILABLE
    if _BCRYPT is not None:
        return
    if not _IS_WIN:
        _AVAILABLE = False
        return
    try:
        b = ctypes.WinDLL("bcrypt", use_last_error=True)
        b.BCryptOpenAlgorithmProvider.argtypes = [ctypes.POINTER(ctypes.c_void_p),
                                                  wt.LPCWSTR, wt.LPCWSTR, wt.ULONG]
        b.BCryptOpenAlgorithmProvider.restype = NTSTATUS
        b.BCryptCloseAlgorithmProvider.argtypes = [ctypes.c_void_p, wt.ULONG]
        b.BCryptCloseAlgorithmProvider.restype = NTSTATUS
        b.BCryptSetProperty.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.c_char_p,
                                        wt.ULONG, wt.ULONG]
        b.BCryptSetProperty.restype = NTSTATUS
        b.BCryptGetProperty.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p,
                                        wt.ULONG, ctypes.POINTER(wt.ULONG), wt.ULONG]
        b.BCryptGetProperty.restype = NTSTATUS
        b.BCryptGenerateSymmetricKey.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                                 ctypes.c_void_p, wt.ULONG, ctypes.c_char_p,
                                                 wt.ULONG, wt.ULONG]
        b.BCryptGenerateSymmetricKey.restype = NTSTATUS
        b.BCryptEncrypt.argtypes = [ctypes.c_void_p, ctypes.c_char_p, wt.ULONG,
                                    ctypes.c_void_p, ctypes.c_void_p, wt.ULONG,
                                    ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG),
                                    wt.ULONG]
        b.BCryptEncrypt.restype = NTSTATUS
        b.BCryptDecrypt.argtypes = [ctypes.c_void_p, ctypes.c_char_p, wt.ULONG,
                                    ctypes.c_void_p, ctypes.c_void_p, wt.ULONG,
                                    ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG),
                                    wt.ULONG]
        b.BCryptDecrypt.restype = NTSTATUS
        b.BCryptDestroyKey.argtypes = [ctypes.c_void_p]
        b.BCryptDestroyKey.restype = NTSTATUS
        _BCRYPT = b
        _AVAILABLE = True
    except Exception:
        _AVAILABLE = False


def available() -> bool:
    _load()
    return _AVAILABLE


class _Ctx:
    """一次 AES-128-ECB 运算的上下文（算法句柄 + key 句柄 + key object 缓冲）。"""

    def __init__(self, key: bytes):
        if len(key) != 16:
            raise ValueError("AES-128 需要 16 字节 key")
        b = _BCRYPT
        self.alg = ctypes.c_void_p()
        st = b.BCryptOpenAlgorithmProvider(ctypes.byref(self.alg), "AES", None, 0)
        if st < 0:
            raise RuntimeError(f"BCryptOpenAlgorithmProvider 失败 0x{st & 0xFFFFFFFF:08x}")
        self.key = ctypes.c_void_p()
        try:
            mode = "ChainingModeECB".encode("utf-16-le") + b"\x00\x00"
            st = b.BCryptSetProperty(self.alg, "ChainingMode", mode, len(mode), 0)
            if st < 0:
                raise RuntimeError(f"BCryptSetProperty(ECB) 失败 0x{st & 0xFFFFFFFF:08x}")
            cb = wt.ULONG(0)
            st = b.BCryptGetProperty(self.alg, "ObjectLength", ctypes.byref(cb),
                                     ctypes.sizeof(cb), ctypes.byref(wt.ULONG(0)), 0)
            if st < 0:
                raise RuntimeError(f"BCryptGetProperty 失败 0x{st & 0xFFFFFFFF:08x}")
            self.obj = ctypes.create_string_buffer(cb.value)
            st = b.BCryptGenerateSymmetricKey(self.alg, ctypes.byref(self.key), self.obj,
                                              cb.value, key, len(key), 0)
            if st < 0:
                raise RuntimeError(f"BCryptGenerateSymmetricKey 失败 0x{st & 0xFFFFFFFF:08x}")
        except Exception:
            b.BCryptCloseAlgorithmProvider(self.alg, 0)
            raise

    def encrypt(self, data: bytes) -> bytes:
        """AES-128-ECB + PKCS#7。"""
        out = ctypes.create_string_buffer(len(data) + 16)
        n = wt.ULONG(0)
        st = _BCRYPT.BCryptEncrypt(self.key, data, len(data), None, None, 0,
                                   out, len(out), ctypes.byref(n), BCRYPT_BLOCK_PADDING)
        if st < 0:
            raise RuntimeError(f"BCryptEncrypt 失败 0x{st & 0xFFFFFFFF:08x}")
        return out.raw[:n.value]

    def decrypt(self, data: bytes) -> bytes:
        """AES-128-ECB 解密并去掉 PKCS#7 填充。"""
        out = ctypes.create_string_buffer(len(data))
        n = wt.ULONG(0)
        st = _BCRYPT.BCryptDecrypt(self.key, data, len(data), None, None, 0,
                                   out, len(out), ctypes.byref(n), BCRYPT_BLOCK_PADDING)
        if st < 0:
            raise RuntimeError(f"BCryptDecrypt 失败 0x{st & 0xFFFFFFFF:08x}")
        return out.raw[:n.value]

    def close(self) -> None:
        b = _BCRYPT
        if getattr(self, "key", None) and self.key:
            b.BCryptDestroyKey(self.key)
            self.key = ctypes.c_void_p()
        if getattr(self, "alg", None) and self.alg:
            b.BCryptCloseAlgorithmProvider(self.alg, 0)
            self.alg = ctypes.c_void_p()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def encrypt(data: bytes, key: bytes) -> bytes:
    with _Ctx(key) as c:
        return c.encrypt(data)


def decrypt(data: bytes, key: bytes) -> bytes:
    with _Ctx(key) as c:
        return c.decrypt(data)
