"""安装已经通过发布文件完整性检查的桌面更新。"""
from __future__ import annotations

import base64
import json
import os
import plistlib
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable

_HELPERS = Path(__file__).with_name("update_helpers")
_BUNDLE_ID = "local.tokendeck.app"


@dataclass(frozen=True)
class Desktop:
    kind: str
    target: Path
    quit_app: Callable[[], None]
    parent_pid: int = 0
    all_users: bool = False
    browser_mode: bool = False

    @property
    def suffix(self) -> str:
        return {"macos": "macOS.zip", "windows-setup": "Windows-Setup.exe",
                "windows-portable": "Windows.zip"}[self.kind]


def macos_desktop() -> Desktop | None:
    bundle_path = os.environ.get("TOKENDECK_UPDATE_BUNDLE")
    if sys.platform != "darwin" or not bundle_path:
        return None
    target = Path(bundle_path).resolve()
    pid = os.getppid()
    try:
        with (target / "Contents/Info.plist").open("rb") as stream:
            if plistlib.load(stream).get("CFBundleIdentifier") != _BUNDLE_ID:
                return None
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    if pid <= 1 or target.suffix != ".app":
        return None
    return Desktop("macos", target, lambda: os.kill(pid, signal.SIGUSR1), pid)


def windows_desktop(executable: Path, quit_app: Callable[[], None], *, browser_mode: bool = False) -> Desktop:
    target = executable.resolve().parent
    if not list(target.glob("unins[0-9][0-9][0-9].exe")):
        return Desktop("windows-portable", target, quit_app, browser_mode=browser_mode)
    import winreg
    key_name = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{8F6B4C9A-4C2E-4F7B-9C3D-7A1B5E2D6F30}_is1"
    # Inno Setup 按安装范围写入 HKLM（所有用户）或 HKCU（当前用户）卸载键，
    # 自动更新必须沿用原来的范围，否则静默安装会因权限或目录不一致失败。
    for root, all_users in ((winreg.HKEY_LOCAL_MACHINE, True), (winreg.HKEY_CURRENT_USER, False)):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, key_name, 0, winreg.KEY_READ | view) as key:
                    location, _ = winreg.QueryValueEx(key, "InstallLocation")
            except OSError:
                continue
            if location and Path(location).resolve() == target:
                return Desktop("windows-setup", target, quit_app, all_users=all_users, browser_mode=browser_mode)
    return Desktop("windows-setup", target, quit_app, browser_mode=browser_mode)


def _archive_paths(archive: zipfile.ZipFile, root: str):
    for entry in archive.infolist():
        path = PurePosixPath(entry.filename)
        if (not path.parts or path.parts[0] != root or ".." in path.parts or "\\" in entry.filename
                or any(PureWindowsPath(part).drive or ":" in part for part in path.parts)):
            raise ValueError("更新包包含无效路径")
        yield entry, path


def _stage_bundle(archive: Path, stage: Path, version: str) -> Path:
    with zipfile.ZipFile(archive) as zipped:
        # ditto 生成的 ZIP 可能包含单独的 macOS 元数据目录。
        for entry in zipped.infolist():
            path = PurePosixPath(entry.filename)
            if (not path.parts or path.parts[0] not in ("TokenDeck.app", "__MACOSX")
                    or ".." in path.parts or "\\" in entry.filename):
                raise ValueError("更新包包含无效路径")
            if stat.S_ISLNK(entry.external_attr >> 16):
                destination = PurePosixPath(zipped.read(entry).decode("utf-8"))
                if destination.is_absolute():
                    raise ValueError("更新包包含指向应用外部的链接")
                depth = len(path.parts) - 1
                for part in destination.parts:
                    depth += -1 if part == ".." else 1
                    if depth < 1:
                        raise ValueError("更新包包含指向应用外部的链接")
    subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(stage)], check=True, timeout=120)
    app = stage / "TokenDeck.app"
    with (app / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if (app.is_symlink() or info.get("CFBundleIdentifier") != _BUNDLE_ID
            or info.get("CFBundleShortVersionString") != version or info.get("CFBundleExecutable") != "TokenDeck"
            or not (app / "Contents/MacOS/TokenDeck").is_file()):
        raise ValueError("更新包与 TokenDeck 版本或应用标识不匹配")
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True, timeout=60)
    return app


def _stage_portable(archive: Path, stage: Path) -> Path:
    with zipfile.ZipFile(archive) as zipped:
        for entry, _ in _archive_paths(zipped, "TokenDeck"):
            zipped.extract(entry, stage)
    app = stage / "TokenDeck"
    if not (app / "TokenDeck.exe").is_file() or not (app / "_internal").is_dir():
        raise ValueError("更新包缺少 Windows 便携版运行文件")
    return app


def launch(desktop: Desktop, archive: Path, version: str, result: Path) -> None:
    """启动能在 TokenDeck 退出后独立运行的安装进程。"""
    stage: Path | None = None
    ready = result.with_name("installer-ready")
    ready.unlink(missing_ok=True)
    try:
        if desktop.kind == "macos":
            stage = Path(tempfile.mkdtemp(prefix=".tokendeck-update-", dir=desktop.target.parent))
            app = _stage_bundle(archive, stage, version)
            command = ["/bin/bash", "-c", (_HELPERS / "install-macos.sh").read_text(encoding="utf-8"),
                       "tokendeck-update", str(desktop.parent_pid), str(os.getpid()), str(desktop.target),
                       str(app), str(result), version, str(ready)]
            flags = {"start_new_session": True}
        else:
            mode = desktop.kind
            if mode == "windows-portable":
                stage = Path(tempfile.mkdtemp(prefix=".tokendeck-update-", dir=desktop.target))
                archive = _stage_portable(archive, stage)
            args = json.dumps({"mode": mode, "target": str(desktop.target), "asset": str(archive),
                               "result": str(result), "ready": str(ready), "version": version,
                               "pid": os.getpid(),
                               "all_users": desktop.all_users, "browser_mode": desktop.browser_mode}, ensure_ascii=False)
            encoded = base64.b64encode(args.encode()).decode("ascii")
            script = (f"$update = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')) | ConvertFrom-Json\n"
                      + (_HELPERS / "install-windows.ps1").read_text(encoding="utf-8"))
            exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            command = [str(exe), "-NoProfile", "-NonInteractive", "-EncodedCommand",
                       base64.b64encode(script.encode("utf-16-le")).decode("ascii")]
            flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        with result.with_name("install.log").open("ab") as log:
            helper = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags)
        deadline = time.monotonic() + 15
        while not ready.exists():
            if helper.poll() is not None:
                raise RuntimeError("无法启动更新安装程序，详情见 updates/install.log")
            if time.monotonic() >= deadline:
                helper.terminate()
                raise RuntimeError("更新安装程序启动超时，详情见 updates/install.log")
            time.sleep(0.1)
        ready.unlink(missing_ok=True)
    except Exception:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        raise
    desktop.quit_app()
