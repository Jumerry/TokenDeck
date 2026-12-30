# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（Windows 桌面壳）。在仓库根目录执行：
python -m PyInstaller --noconfirm --clean --distpath dist_windows --workpath build_windows app/TokenDeck.spec
"""
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # SPECPATH = <repo>/app

datas = [(str(ROOT / "web"), "web"),
           (str(ROOT / "wooldash" / "update_helpers"), "wooldash/update_helpers")]
binaries = []
hiddenimports = collect_submodules("wooldash")
for pkg in ("webview",):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

if sys.platform == "win32":
    hiddenimports += [
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
        "webview.platforms.win32",
        "clr",
        "clr_loader",
        "tkinter",
        "tkinter.ttk",
        "tkinter.filedialog",
        "tkinter.messagebox",
    ]

a = Analysis(
    [str(ROOT / "app" / "windows_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TokenDeck",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icons" / "AppIcon.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="TokenDeck",
)
