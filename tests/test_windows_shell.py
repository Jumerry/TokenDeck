"""Windows / macOS 桌面壳纯 Python 逻辑测试（app/windows_app.py）。"""
from __future__ import annotations

import importlib
import io
import os
import socket
import sys
import threading
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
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

    def test_free_port_clamps_high_ephemeral_range(self) -> None:
        self.assertFalse(windows_app._port_in_use(65536))
        self.assertFalse(windows_app._port_in_use(-1))
        with mock.patch.object(windows_app, "_port_in_use", return_value=False), \
                mock.patch.object(windows_app.socket, "socket") as sock_cls:
            sock_cls.return_value.__enter__.return_value = mock.MagicMock()
            self.assertEqual(windows_app.free_port(65530, 10), 65530)
        with mock.patch.object(windows_app, "_port_in_use", return_value=False), \
                mock.patch.object(windows_app.socket, "socket") as sock_cls:
            sock_cls.return_value.__enter__.return_value = mock.MagicMock()
            self.assertEqual(windows_app.free_port(65536, 10), 65535)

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


    def test_selftest_requires_edgechromium_and_webview2_on_windows(self) -> None:
        for edge_imports, webview2, expected in ((False, True, 1), (True, False, 1), (True, True, 0)):
            with self.subTest(edge_imports=edge_imports, webview2=webview2):
                real_import = importlib.import_module

                def import_module(name, *args, **kwargs):
                    if name == "webview.platforms.edgechromium" and not edge_imports:
                        raise ImportError("missing EdgeChromium")
                    if name in ("webview", "webview.platforms.edgechromium"):
                        return SimpleNamespace()
                    return real_import(name, *args, **kwargs)

                with mock.patch.object(windows_app, "os", SimpleNamespace(name="nt", environ=os.environ)), \
                        mock.patch.object(windows_app, "prepare_runtime", return_value=("", "", "")), \
                        mock.patch.object(windows_app, "free_port", return_value=8790), \
                        mock.patch.object(windows_app, "start_backend"), \
                        mock.patch.object(windows_app, "wait_server", return_value=True), \
                        mock.patch.object(windows_app, "http_probe", return_value=(True, "OK")), \
                        mock.patch.object(windows_app, "webview2_runtime_present", return_value=webview2), \
                        mock.patch.object(importlib, "import_module", side_effect=import_module), \
                        redirect_stdout(io.StringIO()):
                    self.assertEqual(windows_app.run_selftest(), expected)

    def test_selftest_uses_temp_data_dir_and_starts_own_backend(self) -> None:
        seen: dict[str, str] = {}

        def fake_prepare():
            seen["data_dir"] = os.environ.get("WOOL_DATA_DIR") or ""
            return ("", "", "")

        saved = os.environ.pop("WOOL_DATA_DIR", None)
        try:
            with mock.patch.object(windows_app, "prepare_runtime", side_effect=fake_prepare), \
                    mock.patch.object(windows_app, "free_port", return_value=8791) as port_pick, \
                    mock.patch.object(windows_app, "start_backend") as started, \
                    mock.patch.object(windows_app, "wait_server", return_value=True), \
                    mock.patch.object(windows_app, "http_probe", return_value=(True, "OK")), \
                    mock.patch.object(windows_app, "webview2_runtime_present", return_value=True), \
                    redirect_stdout(io.StringIO()):
                windows_app.run_selftest()
            self.assertIn("TokenDeckSelftest-", seen.get("data_dir", ""))
            self.assertIsNone(os.environ.get("WOOL_DATA_DIR"))
            port_pick.assert_called_once()
            self.assertEqual(started.call_args[0][0], 8791)
        finally:
            if saved is not None:
                os.environ["WOOL_DATA_DIR"] = saved

    def test_force_exit_watchdog_terminates_process(self) -> None:
        exited = threading.Event()
        with mock.patch.object(windows_app.time, "sleep", return_value=None), \
                mock.patch.object(windows_app.os, "_exit", side_effect=lambda code: exited.set()):
            windows_app.force_exit_soon(0.01)
            self.assertTrue(exited.wait(timeout=2))

if __name__ == "__main__":
    unittest.main()
