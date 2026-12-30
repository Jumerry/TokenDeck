# -*- mode: python ; coding: utf-8 -*-
"""macOS 内置后端可执行文件（PyInstaller onedir）打包配置。"""
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # SPECPATH = <repo>/app

a = Analysis(
    [str(ROOT / "app" / "backend_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(ROOT / "web"), "web"),
           (str(ROOT / "wooldash" / "update_helpers"), "wooldash/update_helpers")],
    hiddenimports=collect_submodules("wooldash"),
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
    name="TokenDeckBackend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=True,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=True,
    upx=False,
    upx_exclude=[],
    name="TokenDeckBackend",
)
