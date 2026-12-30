"""跨平台路径与 SQLite 只读连接工具（Windows / macOS / Linux）。

集中处理两类最容易在 Windows 上踩坑的逻辑：
1. 应用数据目录（macOS `~/Library/Application Support`、Windows `%APPDATA%`）；
2. SQLite 只读 URI —— SQLite 的 URI 文件名只接受正斜杠，Windows 下直接拼
   `f"file:{path}?mode=ro"` 会得到 `file:C:\\Users\\...`，导致打不开数据库。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path, PureWindowsPath


def home_dir(home: str | None = None) -> str:
    return os.path.expanduser(home or "~")


def app_support_base(home: str | None = None) -> str:
    """跨平台「应用数据」根目录。

    - macOS: `~/Library/Application Support`
    - Windows: `%APPDATA%`（Electron 的 userData 也在这里）
    - Linux/其它: `$XDG_CONFIG_HOME` 或 `~/.config`
    """
    h = home_dir(home)
    if os.name == "nt":
        return os.environ.get("APPDATA") or os.path.join(h, "AppData", "Roaming")
    if sys.platform == "darwin":
        return os.path.join(h, "Library", "Application Support")
    return os.environ.get("XDG_CONFIG_HOME") or os.path.join(h, ".config")


def local_app_data(home: str | None = None) -> str:
    """Windows `%LOCALAPPDATA%`（浏览器 Cookie/缓存目录）；其它系统回退到 home。"""
    h = home_dir(home)
    if os.name == "nt":
        return os.environ.get("LOCALAPPDATA") or os.path.join(h, "AppData", "Local")
    return h


def shared_data_base(home: str | None = None) -> str:
    """扩展 / 共享数据根目录（WorkBuddyExtension、CodeBuddyExtension 等）。

    - macOS: `~/Library/Application Support`
    - Windows: `%LOCALAPPDATA%`
    - Linux/其它: `~/.local/share`
    """
    h = home_dir(home)
    if os.name == "nt":
        return os.environ.get("LOCALAPPDATA") or os.path.join(h, "AppData", "Local")
    if sys.platform == "darwin":
        return os.path.join(h, "Library", "Application Support")
    return os.path.join(h, ".local", "share")


def windows_sqlite_file_uri(path: str, mode: str = "ro") -> str:
    """把 Windows 风格路径转成 SQLite `file:` URI（纯路径运算，可在任意系统单测）。"""
    raw = str(path).strip()
    if raw.lower().startswith("file:"):
        raw = raw[5:]
    wp = PureWindowsPath(raw)
    if not wp.is_absolute():
        wp = PureWindowsPath(os.path.abspath(str(wp)))
    return wp.as_uri() + f"?mode={mode}"


def sqlite_file_uri(path: str, mode: str = "ro") -> str:
    """把本地路径转成跨平台可用的 SQLite `file:` URI（Windows 下自动为正斜杠）。"""
    p = os.path.expanduser(str(path))
    if os.name == "nt":
        if not os.path.isabs(p):
            p = os.path.abspath(p)
        return windows_sqlite_file_uri(p, mode)
    if not os.path.isabs(p):
        p = os.path.abspath(p)
    return Path(p).as_uri() + f"?mode={mode}"


def sqlite_connect_ro(path: str, timeout: float = 3, rows: bool = False) -> sqlite3.Connection:
    """以只读 URI 模式打开 SQLite 连接（兼容带空格/中文/反斜杠的 Windows 路径）。"""
    conn = sqlite3.connect(sqlite_file_uri(path, "ro"), uri=True, timeout=timeout)
    if rows:
        conn.row_factory = sqlite3.Row
    return conn
