"""本机应用定位与打开：参考 cockpit 的 `open -a <App>` 方式。

每个平台优先在本机 Applications 目录里按 .app 名称查找，找到就启动本机客户端；
找不到时退回用默认浏览器打开平台官网。检测结果缓存 30 秒。
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import time
import webbrowser

# 平台 → (候选 .app 名称, 官网兜底地址)
PLATFORM_APPS = {
    # 不同区域客户端是独立应用，不能用国际版作为国内版的兜底，否则切号会误关另一端。
    "trae_cn": (["Trae CN.app"], "https://www.trae.cn/"),
    "trae": (["Trae.app"], "https://www.trae.ai/"),
    "trae_solo": (["TRAE SOLO.app"], "https://www.trae.ai/"),
    "trae_solo_cn": (["TRAE SOLO CN.app", "Trae Solo CN.app"], "https://www.trae.cn/"),
    "codebuddy_cn": (["WorkBuddy Code CN.app"], "https://www.codebuddy.cn/"),
    "codebuddy": (["CodeBuddy.app", "WorkBuddy Code.app"], "https://www.codebuddy.ai/"),
    "workbuddy": (["WorkBuddy.app"], "https://www.workbuddy.cn/"),
    "workbuddy_ai": (["WorkBuddy AI.app", "WorkBuddyAI.app"], "https://www.workbuddy.ai/"),
    "qoder": (["Qoder IDE.app", "Qoder.app"], "https://qoder.com/"),
    "qoder_cn": (["Qoder CN.app", "Qoder IDE.app", "Qoder.app"], "https://qoder.cn/"),
    "minimaxcode": (["MiniMax Code.app", "MiniMax.app"], "https://agent.minimax.cn/"),
    "xiaohuanxiong": (["商汤小浣熊.app", "办公小浣熊.app", "小浣熊.app", "Raccoon.app", "RaccoonWork.app"], "https://xiaohuanxiong.com/work"),
    "doubao": (["Doubao.app", "豆包.app"], "https://www.doubao.com/"),
    "unisound": (["Unisound.app", "云知声.app"], "https://www.unisound.com/"),
    "phanthywork": (["PhanthyWork.app", "Phanthy.app"], "https://code.phanthy.com/"),
    "haimian": (["海绵音乐.app", "Haimian.app"], ""),
    "meoo": (["Meoo.app", "秒悟.app"], "https://meoo.com/"),
    "modelscope": (["ModelScope.app", "魔搭社区.app"], "https://modelscope.cn/"),
}

_APP_ROOTS = ["/Applications", os.path.expanduser("~/Applications"), "/System/Applications"]
_CACHE: dict[str, tuple[float, str | None]] = {}
_TTL = 30.0


def _find_app(names: list[str]) -> str | None:
    """按名称查找本机应用（macOS .app / Windows .exe 或开始菜单 .lnk）。"""
    if os.name == "nt":
        return _find_app_windows(names)
    for name in names:
        for root in _APP_ROOTS:
            p = os.path.join(root, name)
            if os.path.isdir(p):
                return p
    if shutil.which("mdfind"):
        for name in names:
            try:
                out = subprocess.run(["mdfind", "-name", name], capture_output=True, text=True, timeout=3).stdout
            except Exception:
                continue
            for line in out.splitlines():
                line = line.strip()
                if line.endswith("/" + name) and os.path.isdir(line):
                    return line
    return None


def _windows_app_roots() -> list[str]:
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    roots = [
        os.path.join(local, "Programs"),
        os.environ.get("ProgramFiles") or r"C:\Program Files",
        os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
    ]
    return [r for r in roots if r and os.path.isdir(r)]


_WIN_INDEX: dict[str, tuple[float, dict[str, str]]] = {}
_WIN_INDEX_TTL = 60.0


def _win_app_index() -> dict[str, str]:
    """扫一次 Windows 开始菜单 .lnk 与安装目录 .exe，缓存 60 秒（避免 all_apps 反复扫盘）。"""
    now = time.time()
    hit = _WIN_INDEX.get("index")
    if hit and now - hit[0] < _WIN_INDEX_TTL:
        return hit[1]
    idx: dict[str, str] = {}
    home = os.path.expanduser("~")
    roaming = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    programdata = os.environ.get("ProgramData") or r"C:\ProgramData"
    for d in (
        os.path.join(roaming, "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(programdata, "Microsoft", "Windows", "Start Menu", "Programs"),
    ):
        if not os.path.isdir(d):
            continue
        try:
            for dirpath, _dirs, files in os.walk(d):
                for fn in files:
                    low = fn.lower()
                    if low.endswith(".lnk") and low not in idx:
                        idx[low] = os.path.join(dirpath, fn)
        except OSError:
            continue
    for root in _windows_app_roots():
        for pat in (os.path.join(root, "*", "*.exe"), os.path.join(root, "*", "*", "*.exe")):
            try:
                for p in sorted(glob.glob(pat)):
                    low = os.path.basename(p).lower()
                    if low not in idx:
                        idx[low] = p
            except OSError:
                continue
    _WIN_INDEX["index"] = (now, idx)
    return idx


def _find_app_windows(names: list[str]) -> str | None:
    """Windows 应用定位：优先开始菜单快捷方式（.lnk），其次常见安装目录下的 .exe。"""
    idx = _win_app_index()
    bases: list[str] = []
    for name in names:
        base = name[:-4] if name.lower().endswith(".app") else name
        if base and base not in bases:
            bases.append(base)
    for b in bases:
        hit = idx.get(b.lower() + ".lnk") or idx.get(b.lower() + ".exe")
        if hit:
            return hit
    # 快捷方式 / 可执行文件名可能省略空格（如 "WorkBuddyCodeCN.exe"），按字母数字归一后再匹配一次。
    wanted = {"".join(ch for ch in b.lower() if ch.isalnum()) for b in bases}
    wanted.discard("")
    for key, path in idx.items():
        stem = os.path.splitext(key)[0]
        if "".join(ch for ch in stem.lower() if ch.isalnum()) in wanted:
            return path
    return None


def detect_app(platform: str, force: bool = False) -> str | None:
    names, _ = PLATFORM_APPS.get(platform, ([], ""))
    if not names:
        return None
    now = time.time()
    hit = _CACHE.get(platform)
    if hit and not force and now - hit[0] < _TTL:
        return hit[1]
    found = _find_app(names)
    _CACHE[platform] = (now, found)
    return found


def _usable_override(path: str | None) -> str | None:
    if not path:
        return None
    p = os.path.expanduser(str(path).strip().strip('"'))
    if os.name == "nt":
        if p.lower().endswith((".exe", ".lnk", ".bat", ".cmd")) and os.path.isfile(p):
            return p
        return None
    if p.endswith(".app") and os.path.isdir(p):
        return p
    return None


def current_os() -> str:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def app_info(platform: str, override: str | None = None, force: bool = False) -> dict:
    """平台的本机应用信息：优先使用用户自定义路径，其次自动检测。"""
    names, url = PLATFORM_APPS.get(platform, ([], ""))
    auto = detect_app(platform, force=force)
    custom = _usable_override(override)
    app = custom or auto
    return {
        "platform": platform, "os": current_os(), "app": app,
        "app_name": os.path.splitext(os.path.basename(app))[0] if app else None,
        "auto_app": auto, "auto_app_name": os.path.splitext(os.path.basename(auto))[0] if auto else None,
        "custom": bool(custom),
        "custom_raw": str(override or "").strip(),
        "custom_invalid": bool(str(override or "").strip()) and not custom,
        "fallback_names": names, "url": url,
    }


def _pick_app_windows(prompt: str) -> dict:
    """Windows 应用选择框：PowerShell + OpenFileDialog（临时文件传 UTF-8 路径，不依赖 tkinter）。"""
    def ps_quote(s: str) -> str:
        return "'" + str(s or "").replace("'", "''") + "'"
    body = (
        "$f = New-Object System.Windows.Forms.OpenFileDialog; "
        f"$f.Title = {ps_quote(prompt)}; "
        "$f.Filter = '应用程序 (*.exe;*.lnk)|*.exe;*.lnk'; "
        "$f.CheckFileExists = $true; "
        "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {"
        " [System.IO.File]::WriteAllText($outFile, $f.FileName, (New-Object System.Text.UTF8Encoding($false))) }"
    )
    from . import winapi
    try:
        path = winapi.powershell_pick(body, timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True}
    except Exception as exc:
        return {"ok": False, "error": f"打开应用选择框失败：{exc}"}
    if not path:
        return {"ok": False, "cancelled": True}
    if not os.path.isfile(path):
        return {"ok": False, "error": "选择的应用不存在"}
    return {"ok": True, "path": os.path.normpath(path)}


def pick_app(prompt: str = "选择要关联的应用") -> dict:
    """弹出系统应用选择框：macOS 用 osascript（.app），Windows 用 PowerShell OpenFileDialog（.exe/.lnk）。"""
    if os.name == "nt":
        return _pick_app_windows(prompt)
    if not shutil.which("osascript"):
        return {"ok": False, "error": "当前系统不支持应用选择框"}
    script = f'POSIX path of (choose application with prompt "{prompt}")'
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True}
    except Exception as exc:
        return {"ok": False, "error": f"打开应用选择框失败：{exc}"}
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-128" in err or "canceled" in err.lower() or "cancelled" in err.lower():
            return {"ok": False, "cancelled": True}
        return {"ok": False, "error": err or "未选择应用"}
    path = (r.stdout or "").strip()
    if not path:
        return {"ok": False, "cancelled": True}
    path = path.rstrip("/")
    if not os.path.isdir(path):
        return {"ok": False, "error": "选择的应用不存在"}
    return {"ok": True, "path": path}



def _open_windows_url(url: str) -> None:
    """Windows 上可靠地打开网址：ShellExecute → rundll32 URL 处理器 → explorer → webbrowser。

    任一可用方式成功即返回；全部失败时抛出异常，避免接口误报“已打开”而前端无提示。
    """
    errors: list[str] = []
    try:
        os.startfile(url)  # type: ignore[attr-defined]
        return
    except Exception as exc:
        errors.append(f"startfile: {exc}")
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    candidates = [
        [os.path.join(system_root, "System32", "rundll32.exe"), "url.dll,FileProtocolHandler", url],
        [os.path.join(system_root, "explorer.exe"), url],
    ]
    for args in candidates:
        if not os.path.isfile(args[0]):
            continue
        try:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                code = proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                return
            if code == 0:
                return
            errors.append(f"{os.path.basename(args[0])}: 退出码 {code}")
        except Exception as exc:
            errors.append(f"{os.path.basename(args[0])}: {exc}")
    try:
        if webbrowser.open(url):
            return
        errors.append("webbrowser: 未找到可用浏览器")
    except Exception as exc:
        errors.append(f"webbrowser: {exc}")
    raise OSError("；".join(errors) or "未找到可用的浏览器")


def _open_external(target: str, as_app: bool = False) -> None:
    """跨平台打开网址 / 应用：macOS 用 open，Windows 用系统 URL 处理器，其它用 webbrowser。"""
    if os.name == "nt":
        if not as_app and (target.startswith("http://") or target.startswith("https://")):
            _open_windows_url(target)
            return
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            return
        except OSError as exc:
            raise OSError(f"无法打开 {target}：{exc}")
    if sys.platform == "darwin":
        args = ["open", "-a", target] if as_app else ["open", target]
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return
    if not webbrowser.open(target):
        raise OSError("未找到可用的浏览器")


def open_url(url: str) -> dict:
    url = str(url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        return {"ok": False, "error": "无效的网址"}
    try:
        _open_external(url)
        return {"ok": True, "via": "url", "url": url}
    except Exception as exc:
        return {"ok": False, "error": f"打开网址失败：{exc}"}


COCKPIT_NAMES = ["Cockpit Tools.app", "cockpit-tools.app", "Cockpit.app", "cockpit.app"]


def detect_cockpit() -> str | None:
    now = time.time()
    hit = _CACHE.get("cockpit_tools")
    if hit and now - hit[0] < _TTL:
        return hit[1]
    found = _find_app(COCKPIT_NAMES)
    _CACHE["cockpit_tools"] = (now, found)
    return found


def open_cockpit() -> dict:
    app = detect_cockpit()
    if app:
        try:
            _open_external(app, as_app=True)
            return {"ok": True, "via": "app", "app": app, "name": os.path.splitext(os.path.basename(app))[0]}
        except Exception as exc:
            return {"ok": False, "error": f"启动 {app} 失败：{exc}"}
    return {"ok": False, "error": "未检测到本机 Cockpit Tools 应用"}


def all_apps(overrides: dict | None = None) -> dict:
    overrides = overrides or {}
    return {p: app_info(p, overrides.get(p)) for p in PLATFORM_APPS}


def open_platform(platform: str, override: str | None = None) -> dict:
    names, url = PLATFORM_APPS.get(platform, ([], ""))
    if not names and not url:
        return {"ok": False, "error": "未知平台"}
    app = _usable_override(override) or detect_app(platform)
    if app:
        try:
            _open_external(app, as_app=True)
            return {"ok": True, "via": "app", "app": app, "name": os.path.splitext(os.path.basename(app))[0]}
        except Exception as exc:
            return {"ok": False, "error": f"启动 {app} 失败：{exc}"}
    if url:
        try:
            _open_external(url)
            return {"ok": True, "via": "url", "url": url, "name": names[0].replace(".app", "") if names else url}
        except Exception as exc:
            return {"ok": False, "error": f"打开官网失败：{exc}"}
    return {"ok": False, "error": "未找到本机应用，也没有可用的官网地址"}
