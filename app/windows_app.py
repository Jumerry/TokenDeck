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

import http.cookiejar
import json
import os
import shutil
import socket
import sys
import tempfile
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
    try:
        start_i = int(start)
        tries_i = int(tries)
    except (TypeError, ValueError):
        start_i, tries_i = DEFAULT_PORT, 20
    start_i = max(1, min(65535, start_i))
    end = min(65536, start_i + max(1, tries_i))
    for port in range(start_i, end):
        if _port_in_use(port):
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # Windows 的 SO_REUSEADDR 允许抢占已被监听的端口，探测时不能设置
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, port))
                return port
            except (OSError, OverflowError):
                continue
    raise RuntimeError(f"没有可用端口（{start_i}-{end - 1}）")


def _port_in_use(port: int) -> bool:
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    if p <= 0 or p > 65535:
        return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            return s.connect_ex((HOST, p)) == 0
    except (OSError, OverflowError):
        return False


def webview2_runtime_present() -> bool:
    """检测 Windows 是否已安装 Edge WebView2 Runtime（缺它时强制 EdgeChromium 会失败以回退浏览器）。"""
    if os.name != "nt":
        return False
    try:
        import winreg
        guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        keys = [
            (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\" + guid),
            (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\" + guid),
            (winreg.HKEY_CURRENT_USER, "Software\\Microsoft\\EdgeUpdate\\Clients\\" + guid),
        ]
        for root, sub in keys:
            try:
                with winreg.OpenKey(root, sub) as k:
                    pv, _ = winreg.QueryValueEx(k, "pv")
                    if pv and str(pv) not in ("", "0.0.0.0"):
                        return True
            except OSError:
                continue
    except Exception:
        pass
    return False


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


def http_probe(url: str, opener=None) -> tuple[bool, str]:
    try:
        if opener is not None:
            r = opener.open(urllib.request.Request(url), timeout=8)
        else:
            r = urllib.request.urlopen(url, timeout=8)
        with r:
            data = r.read(256)
            ok = r.status == 200 and len(data) > 0
            return ok, f"HTTP {r.status} ({len(data)} bytes)"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def run_selftest(out_path: str | None = None) -> int:
    result: dict = {"ok": False, "python": sys.version, "frozen": bool(getattr(sys, "frozen", False))}
    prev_data_dir = os.environ.get("WOOL_DATA_DIR")
    temp_data_dir = None
    if not prev_data_dir:
        # 自检不应触碰用户真实数据目录，默认使用一次性临时目录
        temp_data_dir = tempfile.mkdtemp(prefix="TokenDeckSelftest-")
        os.environ["WOOL_DATA_DIR"] = temp_data_dir
    try:
        _root, _ddir, log_path = prepare_runtime()
        result["log_path"] = str(log_path)
        # 始终启动自带后端自检，避免默认端口已有实例时误测到别的进程
        port = free_port()
        start_backend(port)
        if not wait_server(port):
            raise RuntimeError("后端服务启动超时")
        result["port"] = port
        checks = {}
        # 先访问首页获取 HttpOnly 会话 Cookie，再验证 /api/overview 等接口
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        for path in ("/api/ping", "/", "/app.js", "/app.css", "/api/overview"):
            ok, info = http_probe(f"http://{HOST}:{port}{path}", opener=opener)
            checks[path] = {"ok": ok, "info": info}
        result["http"] = checks
        result["webview_import"] = "not tested"
        result["edgechromium_import"] = "not tested"
        result["webview2_runtime"] = "n/a"
        try:
            import importlib
            importlib.import_module("webview")
            result["webview_import"] = "ok"
        except Exception as exc:
            result["webview_import"] = f"{type(exc).__name__}: {exc}"
        if os.name == "nt":
            result["webview2_runtime"] = "ok" if webview2_runtime_present() else "missing"
            try:
                importlib.import_module("webview.platforms.edgechromium")
                result["edgechromium_import"] = "ok"
            except Exception as exc:
                result["edgechromium_import"] = f"{type(exc).__name__}: {exc}"
        desktop_ok = result["webview_import"] == "ok"
        if os.name == "nt":
            desktop_ok = (desktop_ok and result["edgechromium_import"] == "ok"
                          and result["webview2_runtime"] == "ok")
        result["ok"] = all(c["ok"] for c in checks.values()) and desktop_ok
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()[-2000:]
    finally:
        if temp_data_dir:
            if prev_data_dir is None:
                os.environ.pop("WOOL_DATA_DIR", None)
            else:
                os.environ["WOOL_DATA_DIR"] = prev_data_dir
            shutil.rmtree(temp_data_dir, ignore_errors=True)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if out_path:
        try:
            Path(out_path).write_text(text, encoding="utf-8")
        except Exception:
            pass
    return 0 if result.get("ok") else 1


def open_in_browser(url: str) -> bool:
    """用系统默认浏览器打开页面；与 /api/open-url 共用多级回退，失败时写入日志。"""
    try:
        from wooldash import apps
        result = apps.open_url(url)
    except Exception as exc:
        print(f"[TokenDeck] 打开浏览器失败：{exc}", flush=True)
        return False
    if result.get("ok"):
        return True
    print(f"[TokenDeck] 打开浏览器失败：{result.get('error') or '未知错误'}", flush=True)
    return False


def force_exit_soon(delay: float = 5.0) -> None:
    """更新安装前关闭窗口时，若 GUI 事件循环未能及时退出，强制结束本进程。"""
    def _exit():
        time.sleep(delay)
        os._exit(0)

    threading.Thread(target=_exit, daemon=True, name="TokenDeckExitWatchdog").start()


def run_browser_fallback(url: str, log_path: Path, exit_requested: threading.Event) -> int:
    """pywebview 不可用时的兜底：默认浏览器打开看板，并保留一个控制小窗口维持后端进程。"""
    print(f"[TokenDeck] 使用系统浏览器模式：{url}", flush=True)
    opened = open_in_browser(url)
    try:
        import tkinter as tk
    except Exception as exc:
        state = "已打开默认浏览器" if opened else "自动打开默认浏览器失败，请手动访问"
        print(f"[TokenDeck] tkinter 不可用（{exc}），{state}并保持服务运行：{url}", flush=True)
        # Use the same exit event for browser mode and for a pending update.
        if os.name == "nt":
            def wait_for_dialog():
                try:
                    import ctypes
                    heading = "TokenDeck 已在默认浏览器中打开" if opened else "TokenDeck 本地服务已启动，请手动在浏览器打开"
                    ctypes.windll.user32.MessageBoxW(
                        None, f"{heading}：\n{url}\n\n点击「确定」将退出 TokenDeck。\n日志：{log_path}",
                        APP_NAME, 0x40 if opened else 0x30,
                    )
                finally:
                    exit_requested.set()

            threading.Thread(target=wait_for_dialog, daemon=True).start()
        try:
            exit_requested.wait()
        except KeyboardInterrupt:
            pass
        return 0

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
        open_in_browser(url)

    tk.Button(frame, text="打开 TokenDeck", width=16, command=open_again).pack(side="left", padx=6)
    tk.Button(frame, text="退出", width=10, command=root.destroy).pack(side="left", padx=6)
    root.protocol("WM_DELETE_WINDOW", root.destroy)

    def check_for_exit():
        if exit_requested.is_set():
            force_exit_soon(4.0)
            root.destroy()
        else:
            root.after(250, check_for_exit)

    root.after(150, open_again)
    root.after(250, check_for_exit)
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
    exit_requested = threading.Event()

    port = DEFAULT_PORT
    if not server_alive(port):
        port = free_port()
        start_backend(port)
        if not wait_server(port):
            fatal_message(f"TokenDeck 本地服务启动失败，请查看日志：\n{log_path}")
            return 1
        if os.name == "nt" and getattr(sys, "frozen", False):
            from wooldash import desktop_update, updater
            updater.configure_desktop(desktop_update.windows_desktop(
                Path(sys.executable), exit_requested.set, browser_mode=force_browser,
            ))
    url = f"http://{HOST}:{port}/"

    if force_browser:
        return run_browser_fallback(url, log_path, exit_requested)

    try:
        import webview
        window = webview.create_window(
            APP_NAME,
            url,
            width=1360,
            height=880,
            min_size=(1080, 720),
        )
        # Windows 必须显式指定 EdgeChromium（WebView2）：不指定 gui 时若缺 WebView2，
        # pywebview 会静默退到 MSHTML（IE 内核），本前端无法运行且不会触发浏览器兜底。
        def close_for_update():
            exit_requested.wait()
            force_exit_soon(5.0)
            try:
                window.destroy()
            except Exception:
                pass

        def watch_for_update():
            threading.Thread(target=close_for_update, daemon=True).start()

        webview.start(watch_for_update, gui="edgechromium" if os.name == "nt" else None)
        return 0
    except Exception as exc:
        print(f"[TokenDeck] pywebview 启动失败，自动回退到系统浏览器：{exc}", file=sys.stderr, flush=True)
        return run_browser_fallback(url, log_path, exit_requested)


if __name__ == "__main__":
    raise SystemExit(main())
