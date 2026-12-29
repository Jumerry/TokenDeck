"""本机应用定位与打开：参考 cockpit 的 `open -a <App>` 方式。

每个平台优先在本机 Applications 目录里按 .app 名称查找，找到就启动本机客户端；
找不到时退回用默认浏览器打开平台官网。检测结果缓存 30 秒。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import webbrowser

# 平台 → (候选 .app 名称, 官网兜底地址)
PLATFORM_APPS = {
    "trae_cn": (["Trae CN.app", "Trae.app"], "https://www.trae.cn/"),
    "trae": (["Trae.app"], "https://www.trae.ai/"),
    "trae_solo_cn": (["Trae Solo CN.app", "Trae CN.app"], "https://www.trae.cn/"),
    "codebuddy_cn": (["WorkBuddy Code CN.app", "WorkBuddy Code.app", "CodeBuddy CN.app"], "https://www.codebuddy.cn/"),
    "codebuddy": (["WorkBuddy Code.app", "CodeBuddy.app"], "https://www.codebuddy.ai/"),
    "workbuddy": (["WorkBuddy.app"], "https://www.workbuddy.cn/"),
    "workbuddy_ai": (["WorkBuddy AI.app", "WorkBuddy.app"], "https://www.workbuddy.ai/"),
    "qoder": (["Qoder IDE.app", "Qoder.app"], "https://qoder.com/"),
    "qoder_cn": (["Qoder CN.app", "Qoder IDE.app", "Qoder.app"], "https://qoder.cn/"),
    "minimaxcode": (["MiniMax Code.app", "MiniMax.app"], "https://agent.minimax.cn/"),
    "huaweiyundao": (["CodeArts.app", "Huawei CodeArts.app", "CodeArts Agent.app"], "https://codearts.huaweicloud.com/"),
    "xiaohuanxiong": (["商汤小浣熊.app", "办公小浣熊.app", "小浣熊.app", "Raccoon.app", "RaccoonWork.app"], "https://xiaohuanxiong.com/work"),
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
    """按名称在 Applications 目录里找 .app；找不到再用 Spotlight 索引兜底。"""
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
    p = os.path.expanduser(str(path).strip())
    if p.endswith(".app") and os.path.isdir(p):
        return p
    return None


def app_info(platform: str, override: str | None = None, force: bool = False) -> dict:
    """平台的本机应用信息：优先使用用户自定义路径，其次自动检测。"""
    names, url = PLATFORM_APPS.get(platform, ([], ""))
    auto = detect_app(platform, force=force)
    custom = _usable_override(override)
    app = custom or auto
    return {
        "platform": platform, "app": app,
        "app_name": os.path.splitext(os.path.basename(app))[0] if app else None,
        "auto_app": auto, "auto_app_name": os.path.splitext(os.path.basename(auto))[0] if auto else None,
        "custom": bool(custom),
        "custom_raw": str(override or "").strip(),
        "custom_invalid": bool(str(override or "").strip()) and not custom,
        "fallback_names": names, "url": url,
    }


def pick_app(prompt: str = "选择要关联的应用") -> dict:
    """弹出 macOS 原生应用选择框（osascript），返回用户选中的 .app 路径。"""
    if os.name == "nt":
        return {"ok": False, "error": "Windows 版暂不支持手动选择本机应用，可直接打开官网访问"}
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



def _open_external(target: str, as_app: bool = False) -> None:
    """跨平台打开网址 / 应用：macOS 用 open，Windows 用 os.startfile，其它用 webbrowser。"""
    if os.name == "nt":
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            return
        except OSError:
            pass
    if sys.platform == "darwin":
        args = ["open", "-a", target] if as_app else ["open", target]
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return
    webbrowser.open(target)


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
            subprocess.Popen(["open", "-a", app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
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