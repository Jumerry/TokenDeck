#!/usr/bin/env python3
"""Windows 桌面外壳：pywebview（WebView2）+ 本地 Python 后端。

与 macOS 原生 Swift/WKWebView 壳等价：
- 启动本地后端（仅监听 127.0.0.1，自动选择可用端口）
- 用 WebView2 窗口打开看板
- 数据目录使用 %LOCALAPPDATA%\\TokenDeck\\data（可用 WOOL_DATA_DIR 覆盖）
- 后端输出追加写入 data/app-backend.log，供「日志 → 运行日志」查看
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

APP_NAME = "TokenDeck"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    env = os.environ.get("WOOL_DATA_DIR")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or Path.home())
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / APP_NAME / "data"


class _Tee:
    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, data):
        for s in self._streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass
        return len(data)

    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass


def fatal_message(msg: str) -> None:
    print(f"[TokenDeck] {msg}", file=sys.stderr, flush=True)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, APP_NAME, 0x10)
        except Exception:
            pass


def server_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/overview", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def free_port(start: int = DEFAULT_PORT, tries: int = 20) -> int:
    for port in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, port))
                return port
            except OSError:
                continue
    raise RuntimeError("没有可用端口（8765-8784）")


def main() -> int:
    root = app_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    ddir = data_dir()
    ddir.mkdir(parents=True, exist_ok=True)
    os.environ["WOOL_DATA_DIR"] = str(ddir)

    log_path = ddir / "app-backend.log"
    logf = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.__stdout__, logf)
    sys.stderr = _Tee(sys.__stderr__, logf)

    port = DEFAULT_PORT
    if not server_alive(port):
        port = free_port()
        from wooldash import server as backend_server

        def run_backend():
            try:
                backend_server.serve(port=port)
            except Exception as exc:
                print(f"[TokenDeck] 后端异常退出：{exc}", file=sys.stderr, flush=True)
                traceback.print_exc(file=sys.stderr)

        threading.Thread(target=run_backend, name="TokenDeckBackend", daemon=True).start()
        deadline = time.time() + 20
        while time.time() < deadline:
            if server_alive(port):
                break
            time.sleep(0.25)
        else:
            fatal_message(f"TokenDeck 本地服务启动失败，请查看日志：\n{log_path}")
            return 1

    try:
        import webview
    except Exception as exc:
        fatal_message(f"无法加载桌面组件 pywebview：{exc}\n请确认已安装 WebView2 Runtime。")
        return 1

    try:
        webview.create_window(
            APP_NAME,
            f"http://{HOST}:{port}",
            width=1360,
            height=880,
            min_size=(1080, 720),
        )
        webview.start()
    except Exception as exc:
        fatal_message(f"TokenDeck 窗口启动失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
