"""跨系统路径 / SQLite URI 兼容性测试（macOS / Windows / Linux 行为）。"""
from __future__ import annotations

import os
import sqlite3
import sys
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:  # python -m unittest discover -s tests
    import _support

from wooldash import mm, ospaths, sessions, trae, xiaohuanxiong


class OspathsTests(unittest.TestCase):
    def test_app_support_base_windows_branch(self) -> None:
        base = os.path.join(os.path.abspath(os.sep), "tmp", "roaming-fake")
        local = os.path.join(os.path.abspath(os.sep), "tmp", "local-fake")
        with mock.patch.object(ospaths.os, "name", "nt"), \
                mock.patch.dict(os.environ, {"APPDATA": base, "LOCALAPPDATA": local}):
            self.assertEqual(ospaths.app_support_base("/ignored"), base)
            self.assertEqual(ospaths.shared_data_base("/ignored"), local)
            self.assertEqual(ospaths.local_app_data("/ignored"), local)

    def test_app_support_base_macos_and_linux_branches(self) -> None:
        home = os.path.join(os.path.abspath(os.sep), "tmp", "home-fake")
        with mock.patch.object(ospaths.os, "name", "posix"), \
                mock.patch.object(ospaths.sys, "platform", "darwin"):
            self.assertEqual(ospaths.app_support_base(home),
                             os.path.join(home, "Library", "Application Support"))
            self.assertEqual(ospaths.shared_data_base(home),
                             os.path.join(home, "Library", "Application Support"))
            self.assertEqual(ospaths.local_app_data(home), home)
        with mock.patch.object(ospaths.os, "name", "posix"), \
                mock.patch.object(ospaths.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/tmp/xdg-fake"}):
            self.assertEqual(ospaths.app_support_base(home), "/tmp/xdg-fake")
            self.assertEqual(ospaths.shared_data_base(home),
                             os.path.join(home, ".local", "share"))
            self.assertEqual(ospaths.local_app_data(home), home)

    def test_windows_sqlite_uri_cross_platform(self) -> None:
        uri = ospaths.windows_sqlite_file_uri(r"C:\Users\张三\AppData\Local\a b.db")
        self.assertEqual(
            uri,
            "file:///C:/Users/%E5%BC%A0%E4%B8%89/AppData/Local/a%20b.db?mode=ro",
        )
        self.assertNotIn("\\", uri)
        self.assertEqual(ospaths.windows_sqlite_file_uri(r"D:\x y\z.db", mode="rw"),
                         "file:///D:/x%20y/z.db?mode=rw")

    def test_sqlite_connect_ro_real_file(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="tokendeck uri 中文-") as d:
            db_path = os.path.join(d, "sample db.db")
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE t (k TEXT, v INTEGER)")
                conn.execute("INSERT INTO t VALUES ('a', 1)")
                conn.commit()
            finally:
                conn.close()
            uri = ospaths.sqlite_file_uri(db_path)
            self.assertNotIn("\\", uri)
            self.assertTrue(uri.startswith("file:"))
            ro = ospaths.sqlite_connect_ro(db_path, rows=True)
            try:
                row = ro.execute("SELECT k, v FROM t").fetchone()
                self.assertEqual((row["k"], row["v"]), ("a", 1))
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO t VALUES ('b', 2)")
            finally:
                ro.close()


class PlatformPathBranchTests(unittest.TestCase):
    def test_trae_storage_paths_per_os(self) -> None:
        home = os.path.join(os.path.abspath(os.sep), "tmp", "trae-home")
        roaming = os.path.join(os.path.abspath(os.sep), "tmp", "roaming-x")
        env = {"TRAE_STATE_JSON": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("TRAE_STATE_JSON", None)
            with mock.patch.object(trae.os, "name", "nt"), \
                    mock.patch.object(ospaths.os, "name", "nt"), \
                    mock.patch.dict(os.environ, {"APPDATA": roaming}):
                paths = trae.local_storage_paths()
                self.assertTrue(paths[0].startswith(roaming))
                self.assertIn(os.path.join(roaming, "Trae CN"), paths[0])
                self.assertNotIn("Library", paths[0])
            with mock.patch.object(trae.os, "name", "posix"), \
                    mock.patch.object(ospaths.os, "name", "posix"), \
                    mock.patch.object(ospaths.sys, "platform", "darwin"), \
                    mock.patch.object(trae.os.path, "expanduser", return_value=home):
                paths = trae.local_storage_paths()
                self.assertIn(os.path.join(home, "Library", "Application Support"), paths[0])
            xdg = os.path.join(home, ".config")
            with mock.patch.object(trae.os, "name", "posix"), \
                    mock.patch.object(ospaths.os, "name", "posix"), \
                    mock.patch.object(ospaths.sys, "platform", "linux"), \
                    mock.patch.object(trae.os.path, "expanduser", return_value=home), \
                    mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg}):
                paths = trae.local_storage_paths()
                self.assertIn(os.path.join(xdg, "Trae CN"), paths[0])

    def test_minimax_identity_path_windows_and_macos(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            home = os.path.join(d, "home")
            os.makedirs(home)
            win_base = os.path.join(d, "Roaming")
            _support.write_json(os.path.join(win_base, "MiniMax", "minimax-agent-cn-config.json"),
                                {"sharedUser": {"realUserID": "mm-win-1", "subUserName": "WinUser"}})
            mac_base = os.path.join(home, "Library", "Application Support")
            _support.write_json(os.path.join(mac_base, "MiniMax", "minimax-agent-cn-config.json"),
                                {"user": {"realUserID": "mm-mac-1", "userName": "MacUser"}})
            old = os.environ.pop("MINIMAX_IDENTITY_JSON", None)
            try:
                with mock.patch.object(mm.os, "name", "nt"), \
                        mock.patch.object(ospaths.os, "name", "nt"), \
                        mock.patch.dict(os.environ, {"APPDATA": win_base}), \
                        mock.patch.object(mm.os.path, "expanduser", return_value=home):
                    self.assertEqual(mm._local_identity("cn").get("realUserID"), "mm-win-1")
                with mock.patch.object(mm.os, "name", "posix"), \
                        mock.patch.object(ospaths.os, "name", "posix"), \
                        mock.patch.object(ospaths.sys, "platform", "darwin"), \
                        mock.patch.object(mm.os.path, "expanduser", return_value=home):
                    self.assertEqual(mm._local_identity("cn").get("realUserID"), "mm-mac-1")
                with mock.patch.object(mm.os, "name", "posix"), \
                        mock.patch.object(ospaths.os, "name", "posix"), \
                        mock.patch.object(ospaths.sys, "platform", "linux"), \
                        mock.patch.object(mm.os.path, "expanduser", return_value=home):
                    self.assertFalse(os.path.basename(mm._local_identity("cn").get("realUserID") or "") == "Library")
            finally:
                if old is not None:
                    os.environ["MINIMAX_IDENTITY_JSON"] = old

    def test_browser_cookie_dbs_windows_and_macos(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            local = os.path.join(d, "Local")
            cookie = os.path.join(local, "Google", "Chrome", "User Data", "Default", "Network", "Cookies")
            os.makedirs(os.path.dirname(cookie), exist_ok=True)
            open(cookie, "wb").close()
            with mock.patch.object(xiaohuanxiong.os, "name", "nt"), \
                    mock.patch.object(xiaohuanxiong.os.path, "expanduser", return_value=os.path.join(d, "home")), \
                    mock.patch.dict(os.environ, {"LOCALAPPDATA": local}):
                dbs = xiaohuanxiong._chromium_cookie_dbs()
                self.assertTrue(any(os.path.normcase(p) == os.path.normcase(cookie) for p, _, _ in dbs))

            home = os.path.join(d, "mac-home")
            support = os.path.join(home, "Library", "Application Support")
            mac_cookie = os.path.join(support, "Google", "Chrome", "Default", "Cookies")
            os.makedirs(os.path.dirname(mac_cookie), exist_ok=True)
            open(mac_cookie, "wb").close()
            with mock.patch.object(xiaohuanxiong.os, "name", "posix"), \
                    mock.patch.object(xiaohuanxiong.sys, "platform", "darwin"), \
                    mock.patch.object(ospaths.os, "name", "posix"), \
                    mock.patch.object(ospaths.sys, "platform", "darwin"), \
                    mock.patch.object(xiaohuanxiong.os.path, "expanduser", return_value=home):
                dbs = xiaohuanxiong._chromium_cookie_dbs()
                hit = [dbs_item for dbs_item in dbs
                       if os.path.normcase(dbs_item[0]) == os.path.normcase(mac_cookie)]
                self.assertTrue(hit)
                self.assertEqual(hit[0][1], "Chrome Safe Storage")

    def test_sessions_windows_vscdb_path_uses_appdata(self) -> None:
        appdata = os.path.join(os.path.abspath(os.sep), "tmp", "win-appdata")
        with mock.patch.object(sessions.os, "name", "nt"), \
                mock.patch.object(ospaths.os, "name", "nt"), \
                mock.patch.dict(os.environ, {"APPDATA": appdata}), \
                mock.patch.object(sessions, "_home", return_value="/tmp/win-home"):
            cfg = sessions._plat_cfg("workbuddy")
            self.assertTrue(cfg["vscdb"].lower().startswith(appdata.lower()))
            self.assertNotIn("Library", cfg["vscdb"])
            cfg_cb = sessions._plat_cfg("codebuddy")
            self.assertIn("CodeBuddy", cfg_cb["vscdb"])

    def test_state_db_path_uses_override_and_windows_default(self) -> None:
        from wooldash import huaweiyundao

        with mock.patch.dict(os.environ, {"CODEARTS_STATE_DB": "/tmp/custom-state.vscdb"}):
            self.assertEqual(huaweiyundao._state_db_path(), "/tmp/custom-state.vscdb")
        if os.name == "nt":
            self.assertNotIn("Library", huaweiyundao.DEFAULT_STATE_DB)
        elif sys.platform == "darwin":
            self.assertIn("Library", huaweiyundao.DEFAULT_STATE_DB)
        else:
            # Linux 也不应写死 macOS Library 路径
            self.assertNotIn("Library", huaweiyundao.DEFAULT_STATE_DB)


if __name__ == "__main__":
    unittest.main()
