#!/usr/bin/env python3
"""后端打包入口（PyInstaller，macOS 应用内置运行时）。"""
from __future__ import annotations

import os
import sys


def _bootstrap() -> None:
    if getattr(sys, "frozen", False):
        return
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)


_bootstrap()

from wooldash.cli import main  # noqa: E402
from wooldash import desktop_update, updater  # noqa: E402

if __name__ == "__main__":
    updater.configure_desktop(desktop_update.macos_desktop())
    raise SystemExit(main())
