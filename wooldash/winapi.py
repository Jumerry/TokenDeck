"""Windows 原生 API 的轻量封装（ctypes，零第三方依赖）。

目前用于读取浏览器 Cookie 与 Electron safeStorage 的 DPAPI 密文。
"""
from __future__ import annotations

import os


def dpapi_unprotect(blob: bytes) -> bytes | None:
    """调用 Windows CryptUnprotectData 解密当前用户 DPAPI 数据；非 Windows 或失败返回 None。"""
    if os.name != "nt" or not blob:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(blob, len(blob))
        in_blob = _DataBlob(len(blob), buf)
        out_blob = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32 = ctypes.windll.kernel32
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def dpapi_protect(blob: bytes) -> bytes | None:
    """调用 Windows CryptProtectData 用当前用户 DPAPI 加密；非 Windows 或失败返回 None。"""
    if os.name != "nt" or not blob:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(blob, len(blob))
        in_blob = _DataBlob(len(blob), buf)
        out_blob = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32 = ctypes.windll.kernel32
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def powershell_pick(script_body: str, timeout: int = 300) -> str:
    """运行一个 PowerShell 选择对话框脚本，返回用户选中的路径（取消/超时返回空串）。

    script_body 可直接使用 $outFile；确认后应把选中路径以 UTF-8 写入该文件。
    用临时文件传结果，避免 PowerShell 管道编码（GBK/UTF-16）导致中文路径乱码。
    """
    import subprocess
    import tempfile

    fd, out_path = tempfile.mkstemp(prefix="td-pick-", suffix=".txt")
    os.close(fd)
    try:
        quoted = "'" + out_path.replace("'", "''") + "'"
        prelude = (
            "$ErrorActionPreference = 'Stop'; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            f"$outFile = {quoted}; "
        )
        cmd = ["powershell", "-NoProfile", "-STA", "-Command", prelude + script_body]
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            encoding="utf-8", errors="replace",
        )
        if r.returncode != 0:
            err = ((r.stderr or r.stdout or "").strip() or "PowerShell 执行失败")[:300]
            raise RuntimeError(err)
        try:
            with open(out_path, "r", encoding="utf-8-sig") as fh:
                return fh.read().strip().strip('"')
        except OSError:
            return ""
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
