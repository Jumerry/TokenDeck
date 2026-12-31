"""跨平台进程存活检测。

Windows 上 ``os.kill(pid, 0)`` 会调用 TerminateProcess 直接终止目标进程，不能用于探活；
这里统一封装 Windows（tasklist）与 POSIX（signal 0）的判定逻辑。
"""
from __future__ import annotations

import os
import subprocess

_SELF_START: dict[int, str] = {}


def pid_alive(pid) -> bool:
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pid_start_token(pid) -> str:
    """返回进程启动时间标记，用于识别 PID 是否被复用；无法获取时返回空字符串。"""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return ""
    if pid <= 0:
        return ""
    if os.name == "nt":
        return _windows_pid_start(pid)
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=3,
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def same_process(pid, start_token: str = "") -> bool:
    """进程仍存活且（在能获取启动标记时）不是复用 PID 的其他进程。"""
    if not pid_alive(pid):
        return False
    token = str(start_token or "").strip()
    if not token:
        return True
    current = pid_start_token(pid)
    return not current or current == token


def self_start_token() -> str:
    """当前进程的启动标记（同一进程内缓存，避免频繁调用系统命令）。"""
    pid = os.getpid()
    if pid not in _SELF_START:
        _SELF_START[pid] = pid_start_token(pid)
    return _SELF_START[pid]


def _windows_pid_alive(pid: int) -> bool:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=3, creationflags=creationflags,
        )
    except Exception:
        return False
    return str(pid) in (proc.stdout or "").split()


def _windows_pid_start(pid: int) -> str:
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            creation = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            ok = kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel_time), ctypes.byref(user_time),
            )
            if not ok:
                return ""
            return str((int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""
