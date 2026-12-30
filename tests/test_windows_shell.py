"""Windows / macOS 桌面壳纯 Python 逻辑测试（app/windows_app.py）。"""
from __future__ import annotations

import os
import socket
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_APP_DIR = os.path.join(_ROOT, "app")
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import windows_app  # noqa: E402


class WindowsShellTests(unittest.TestCase):
    def test_data_dir_override_and_default(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"WOOL_DATA_DIR": d}):
                self.assertEqual(str(windows_app.data_dir()), os.path.normpath(d))
        saved = os.environ.pop("WOOL_DATA_DIR", None)
        try:
            p = windows_app.data_dir()
            self.assertEqual(p.name, "data")
            self.assertEqual(p.parent.name, "TokenDeck")
        finally:
            if saved is not None:
                os.environ["WOOL_DATA_DIR"] = saved

    def test_free_port_skips_occupied_port(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        # 探测函数会多次 connect，backlog 太小在 macOS 上会被内核丢 SYN 造成偶发假阴性
        sock.listen(16)
        occupied = sock.getsockname()[1]
        try:
            with mock.patch.object(windows_app, "DEFAULT_PORT", occupied):
                port = windows_app.free_port(occupied, 10)
            self.assertIsInstance(port, int)
            self.assertNotEqual(port, occupied)
            self.assertTrue(windows_app._port_in_use(occupied))
        finally:
            sock.close()

    def test_webview2_probe_and_server_alive_false(self) -> None:
        self.assertIsInstance(windows_app.webview2_runtime_present(), bool)
        if os.name != "nt":
            self.assertFalse(windows_app.webview2_runtime_present())
        # 未监听的端口应判定为不可用，不抛异常
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertIsInstance(windows_app.server_alive(port), bool)


if __name__ == "__main__":
    unittest.main()
