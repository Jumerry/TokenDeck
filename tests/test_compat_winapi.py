"""Windows 原生能力封装测试：DPAPI 与 PowerShell 选择框（跨系统可运行）。"""
from __future__ import annotations

import os
import re
import subprocess
import unittest
from unittest import mock

from wooldash import winapi


class PowerShellPickTests(unittest.TestCase):
    def _fake_run(self, output_path_text: str, returncode: int = 0):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            m = re.search(r"\$outFile = '((?:[^']|'')*)'", " ".join(cmd))
            if m and returncode == 0:
                out_file = m.group(1).replace("''", "'")
                with open(out_file, "w", encoding="utf-8-sig") as fh:
                    fh.write(output_path_text)
            return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr="boom" if returncode else "")

        return fake_run, calls

    def test_utf8_temp_file_roundtrip_and_cleanup(self) -> None:
        fake, calls = self._fake_run(' "/tmp/中文 目录/项目" \n')
        with mock.patch("subprocess.run", side_effect=fake):
            got = winapi.powershell_pick("$dialog.ShowDialog()")
        self.assertEqual(got, "/tmp/中文 目录/项目")
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(cmd[0], "powershell")
        self.assertIn("-NoProfile", cmd)
        self.assertIn("-STA", cmd)
        self.assertEqual(kwargs.get("encoding"), "utf-8")
        m = re.search(r"\$outFile = '((?:[^']|'')*)'", " ".join(cmd))
        self.assertIsNotNone(m)
        out_file = m.group(1).replace("''", "'")
        self.assertFalse(os.path.exists(out_file), "临时结果文件应被清理")

    def test_nonzero_exit_raises_and_cleans_temp(self) -> None:
        fake, _ = self._fake_run("", returncode=1)
        captured = []

        def run(cmd, **kwargs):
            captured.append(" ".join(cmd))
            return fake(cmd, **kwargs)

        with mock.patch("subprocess.run", side_effect=run):
            with self.assertRaises(RuntimeError) as ctx:
                winapi.powershell_pick("exit 1")
        self.assertIn("boom", str(ctx.exception))
        m = re.search(r"\$outFile = '((?:[^']|'')*)'", captured[0])
        self.assertIsNotNone(m)
        self.assertFalse(os.path.exists(m.group(1).replace("''", "'")))

    def test_cancel_returns_empty_string(self) -> None:
        fake, _ = self._fake_run("")
        with mock.patch("subprocess.run", side_effect=fake):
            self.assertEqual(winapi.powershell_pick("cancel"), "")


class DpapiTests(unittest.TestCase):
    def test_non_windows_returns_none(self) -> None:
        self.assertIsNone(winapi.dpapi_unprotect(b"not-dpapi"))
        self.assertIsNone(winapi.dpapi_unprotect(b""))

    @unittest.skipUnless(os.name == "nt", "仅在 Windows 上验证真实 DPAPI")
    def test_dpapi_roundtrip_on_windows(self) -> None:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        raw = "TokenDeck-DPAPI-中文".encode("utf-8")
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = DATA_BLOB(len(raw), buf)
        out_blob = DATA_BLOB()
        crypt32 = ctypes.windll.crypt32
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), ctypes.c_wchar_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        ok = crypt32.CryptProtectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
        self.assertTrue(ok)
        try:
            blob = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            ctypes.windll.kernel32.LocalFree.restype = ctypes.c_void_p
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
        self.assertEqual(winapi.dpapi_unprotect(blob), raw)
        self.assertIsNone(winapi.dpapi_unprotect(b"corrupted-dpapi-blob"))


if __name__ == "__main__":
    unittest.main()
