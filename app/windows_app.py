#!/usr/bin/env python3
"""Windows 桌面外壳：pywebview（WebView2）+ 本地 Python 后端。

特点：
- 启动本地后端（仅监听 127.0.0.1，自动选择可用端口）
- 优先用 WebView2 窗口打开看板；pywebview / WebView2 不可用时自动回退到系统默认浏览器
- 数据目录使用 %LOCALAPPDATA%\\TokenDeck\\data（可用 WOOL_DATA_DIR 覆盖）
- 后端输出追加写入 data/app-backend.log，供「日志 → 运行日志」查看
- 支持 `--selftest [report.json]` 自检（CI 打包后验证后端、静态资源与桌面组件）
- 支持 `--browser` 或 TOKENDECK_BROWSER=1 强制使用系统浏览器模式
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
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
        self.encoding = "utf-8"
        self.errors = "replace"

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

    def isatty(self) -> bool:
        return False

    def fileno(self):
        for s in self._streams:
            try:
                return s.fileno()
            except Exception:
                continue
        raise OSError("no fileno")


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
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=1.5) as r:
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


def prepare_runtime() -> tuple[Path, Path, Path]:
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
    return root, ddir, log_path


def start_backend(port: int) -> None:
    from wooldash import server as backend_server

    def run_backend():
        try:
            backend_server.serve(port=port)
        except Exception as exc:
            print(f"[TokenDeck] 后端异常退出：{exc}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)

    threading.Thread(target=run_backend, name="TokenDeckBackend", daemon=True).start()


def wait_server(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if server_alive(port):
            return True
        time.sleep(0.25)
    return False


def http_probe(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            data = r.read(256)
            ok = r.status == 200 and len(data) > 0
            return ok, f"HTTP {r.status} ({len(data)} bytes)"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def run_selftest(out_path: str | None = None) -> int:
    result: dict = {"ok": False, "python": sys.version, "frozen": bool(getattr(sys, "frozen", False))}
    try:
        _root, _ddir, log_path = prepare_runtime()
        result["log_path"] = str(log_path)
        port = DEFAULT_PORT
        if not server_alive(port):
            port = free_port()
            start_backend(port)
            if not wait_server(port):
                raise RuntimeError("后端服务启动超时")
        result["port"] = port
        checks = {}
        for path in ("/api/ping", "/", "/app.js", "/app.css", "/api/overview"):
            ok, info = http_probe(f"http://{HOST}:{port}{path}")
            checks[path] = {"ok": ok, "info": info}
        result["http"] = checks
        result["webview_import"] = "not tested"
        result["edgechromium_import"] = "not tested"
        try:
            import webview  # noqa: F401
            result["webview_import"] = "ok"
        except Exception as exc:
            result["webview_import"] = f"{type(exc).__name__}: {exc}"
        if os.name == "nt":
            try:
                import webview.platforms.edgechromium  # noqa: F401
                result["edgechromium_import"] = "ok"
            except Exception as exc:
                result["edgechromium_import"] = f"{type(exc).__name__}: {exc}"
        result["ok"] = all(c["ok"] for c in checks.values()) and result["webview_import"] == "ok"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()[-2000:]
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if out_path:
        try:
            Path(out_path).write_text(text, encoding="utf-8")
        except Exception:
            pass
    return 0 if result.get("ok") else 1


def run_browser_fallback(url: str, log_path: Path) -> int:
    """pywebview 不可用时的兜底：默认浏览器打开看板，并保留一个控制小窗口维持后端进程。"""
    print(f"[TokenDeck] 使用系统浏览器模式：{url}", flush=True)
    try:
        import tkinter as tk
    except Exception as exc:
        print(f"[TokenDeck] tkinter 不可用（{exc}），已打开默认浏览器，后台服务保持运行：{url}", flush=True)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        while True:
            time.sleep(3600)

    root = tk.Tk()
    root.title(APP_NAME)
    root.geometry("480x190")
    root.resizable(False, False)
    try:
        root.eval("tk::PlaceWindow . center")
    except Exception:
        pass
    tk.Label(root, text="TokenDeck 已在默认浏览器中打开", font=("Microsoft YaHei UI", 12, "bold")).pack(pady=(20, 6))
    tk.Label(root, text="如未自动打开，请点击下方按钮；关闭本窗口将退出 TokenDeck。", fg="#666").pack()
    tk.Label(root, text=f"日志：{log_path}", fg="#888").pack(pady=(4, 0))
    frame = tk.Frame(root)
    frame.pack(pady=14)

    def open_again():
        try:
            webbrowser.open(url)
        except Exception:
            pass

    tk.Button(frame, text="打开 TokenDeck", width=16, command=open_again).pack(side="left", padx=6)
    tk.Button(frame, text="退出", width=10, command=root.destroy).pack(side="left", padx=6)
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.after(150, open_again)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        idx = argv.index("--selftest")
        out = argv[idx + 1] if idx + 1 < len(argv) and not argv[idx + 1].startswith("--") else None
        return run_selftest(out)

    force_browser = "--browser" in argv or os.environ.get("TOKENDECK_BROWSER") == "1"
    _root, _ddir, log_path = prepare_runtime()

    port = DEFAULT_PORT
    if not server_alive(port):
        port = free_port()
        start_backend(port)
        if not wait_server(port):
            fatal_message(f"TokenDeck 本地服务启动失败，请查看日志：\n{log_path}")
            return 1
    url = f"http://{HOST}:{port}/"

    if force_browser:
        return run_browser_fallback(url, log_path)

    try:
        import webview
        webview.create_window(
            APP_NAME,
            url,
            width=1360,
            height=880,
            min_size=(1080, 720),
        )
        webview.start()
        return 0
    except Exception as exc:
        print(f"[TokenDeck] pywebview 启动失败，自动回退到系统浏览器：{exc}", file=sys.stderr, flush=True)
        return run_browser_fallback(url, log_path)


if __name__ == "__main__":
    raise SystemExit(main())
