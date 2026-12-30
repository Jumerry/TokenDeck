"""会话路径重绑、SQLite 在线备份、自动刷新、调度去重、应用索引与自动更新测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import apps, platform_refresh, report, scheduler, sessions, store, updater


class SessionHelpersTests(_support.IsolatedCase):
    def test_update_json_file_mixed_separators_and_nested(self) -> None:
        cfg = os.path.join(self.root, "cfg.json")
        _support.write_json(cfg, {"recent": ["C:/proj", "C:/proj/sub", "other"],
                                  "key": "C:/proj"})
        changed = sessions._update_json_file(cfg, "C:\\proj", "E:\\proj")
        self.assertEqual(changed, 1)
        data = _support.read_json(cfg)
        self.assertEqual(data["recent"][0], "E:\\proj")
        self.assertEqual(data["recent"][1], "E:\\proj/sub")
        self.assertEqual(data["recent"][2], "other")
        self.assertEqual(data["key"], "E:\\proj")

    def test_update_json_file_windows_case_insensitive(self) -> None:
        cfg = os.path.join(self.root, "cfg-win.json")
        _support.write_json(cfg, {"recent": ["C:/Proj/Sub"]})
        patches = []
        if os.name != "nt":
            from pathlib import PosixPath
            # 模拟 Windows 分支时 pathlib.Path 仍须使用当前宿主实现
            patches.append(mock.patch.object(sessions, "Path", PosixPath))
            patches.append(mock.patch.object(sessions.os, "name", "nt"))
        for p in patches:
            p.start()
        try:
            changed = sessions._update_json_file(cfg, "c:\\proj", "d:\\new")
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(changed, 1)
        data = _support.read_json(cfg)
        self.assertTrue(data["recent"][0].lower().startswith("d:\\new".lower()))
        self.assertTrue(data["recent"][0].endswith("/Sub"))

    def test_replace_cwd_in_jsonl_only_touches_cwd(self) -> None:
        path = os.path.join(self.root, "log.jsonl")
        old = os.path.join(self.root, "oldproj")
        new = os.path.join(self.root, "newproj")
        os.makedirs(old)
        lines = [
            {"cwd": old + os.sep, "content": f"keep {old}{os.sep} inside text"},
            {"cwd": os.path.join(old, "sub"), "content": "nested"},
            {"type": "meta"},
        ]
        with open(path, "w", encoding="utf-8") as fh:
            for row in lines:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        changed = sessions._replace_cwd_in_jsonl(path, old + os.sep, new)
        self.assertTrue(changed)
        with open(path, "r", encoding="utf-8") as fh:
            out = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(out[0]["cwd"], new)
        self.assertEqual(out[0]["content"], lines[0]["content"], "正文中的路径不应被改写")
        self.assertEqual(out[1]["cwd"], os.path.join(old, "sub"))
        self.assertEqual(out[2], {"type": "meta"})

    def test_same_dir_and_cwd_slug(self) -> None:
        self.assertTrue(sessions._same_dir("/tmp/proj/", "/tmp/proj"))
        self.assertFalse(sessions._same_dir("/tmp/proj", "/tmp/proj2"))
        if os.name == "nt":
            self.assertTrue(sessions._same_dir(r"C:\Proj\Sub", "c:/proj/sub"))
        slug = sessions._cwd_slug("C:\\Users\\张三\\My Projects")
        self.assertNotIn("\\", slug)
        self.assertNotIn(":", slug)
        self.assertEqual(slug, sessions._cwd_slug("C:\\Users\\张三\\My Projects"))
        long_slug = sessions._cwd_slug("/very/" + "长目录" * 120)
        self.assertLessEqual(len(long_slug.encode("utf-8")), 255)

    def test_codebuddy_keep_filter_does_not_raise_without_accounts(self) -> None:
        # 空沙箱 / 无本机账号时不应因 local import 顺序抛出 UnboundLocalError
        f = sessions._codebuddy_keep_filter("codebuddy_cn")
        self.assertTrue(f("U1"))
        self.assertIsInstance(sessions._codebuddy_keep_filter("codebuddy")("U1"), bool)

    def test_sqlite_online_backup_wal_consistent(self) -> None:
        src = os.path.join(self.root, "src.db")
        dst = os.path.join(self.root, "dst.db")
        con = sqlite3.connect(src)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
            con.execute("INSERT INTO t (v) VALUES ('wal-row')")
            con.commit()
            # 保持连接打开，验证在线 Backup API 能拿到 WAL 中未 checkpoint 的数据
            sessions._sqlite_online_backup(src, dst)
        finally:
            con.close()
        check = sqlite3.connect(dst)
        try:
            self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(check.execute("SELECT v FROM t").fetchone()[0], "wal-row")
        finally:
            check.close()

    def test_apps_windows_index_and_cache(self) -> None:
        base = os.path.join(self.root, "win-apps")
        roaming = os.path.join(base, "Roaming")
        programdata = os.path.join(base, "ProgramData")
        pf = os.path.join(base, "ProgramFiles")
        local = os.path.join(base, "Local")
        lnk_dir = os.path.join(roaming, "Microsoft", "Windows", "Start Menu", "Programs", "Fake")
        exe_dir = os.path.join(pf, "FakeApp")
        os.makedirs(lnk_dir, exist_ok=True)
        os.makedirs(exe_dir, exist_ok=True)
        os.makedirs(local, exist_ok=True)
        open(os.path.join(lnk_dir, "FakeTool.lnk"), "wb").close()
        open(os.path.join(exe_dir, "FakeExe.exe"), "wb").close()
        apps._WIN_INDEX.clear()
        env = {"APPDATA": roaming, "ProgramData": programdata, "ProgramFiles": pf,
               "ProgramFiles(x86)": os.path.join(base, "none"), "LOCALAPPDATA": local}
        with mock.patch.dict(os.environ, env):
            hit_lnk = apps._find_app_windows(["FakeTool.app"])
            hit_exe = apps._find_app_windows(["FakeExe.app"])
            self.assertTrue(hit_lnk and hit_lnk.lower().endswith("faketool.lnk"))
            self.assertTrue(hit_exe and hit_exe.lower().endswith("fakeexe.exe"))
            self.assertIsNone(apps._find_app_windows(["NoSuchApp.app"]))
            self.assertIn("index", apps._WIN_INDEX)

    def test_updater_assets_and_atom_parsing(self) -> None:
        assets = [
            {"name": "TokenDeck-0.4.4-Windows.zip", "size": 1},
            {"name": "TokenDeck-0.4.4-Windows-Setup.exe", "size": 2},
            {"name": "TokenDeck-0.4.4-macOS.zip", "size": 3},
            {"name": "TokenDeck-0.4.4-macOS.dmg", "size": 4},
        ]
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertEqual(updater.pick_asset(assets)["name"], "TokenDeck-0.4.4-macOS.dmg")
        with mock.patch.object(updater, "platform_info", return_value=("windows", "x86_64")):
            self.assertEqual(updater.pick_asset(assets)["name"], "TokenDeck-0.4.4-Windows-Setup.exe")
        with mock.patch.object(updater, "platform_info", return_value=("linux", "x86_64")):
            self.assertEqual(updater.pick_asset(assets)["name"], assets[0]["name"])

        # 0.4.5 起按芯片拆分 macOS 安装包：按当前设备架构推荐，且不误选另一架构
        split = [
            {"name": "TokenDeck-0.4.5-Windows.zip", "size": 1},
            {"name": "TokenDeck-0.4.5-Windows-Setup.exe", "size": 2},
            {"name": "TokenDeck-0.4.5-macOS-arm64.zip", "size": 3},
            {"name": "TokenDeck-0.4.5-macOS-arm64.dmg", "size": 4},
            {"name": "TokenDeck-0.4.5-macOS-x86_64.zip", "size": 5},
            {"name": "TokenDeck-0.4.5-macOS-x86_64.dmg", "size": 6},
        ]
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertEqual(updater.pick_asset(split)["name"], "TokenDeck-0.4.5-macOS-arm64.dmg")
        with mock.patch.object(updater, "platform_info", return_value=("macos", "x86_64")):
            self.assertEqual(updater.pick_asset(split)["name"], "TokenDeck-0.4.5-macOS-x86_64.dmg")
        with mock.patch.object(updater, "platform_info", return_value=("macos", "aarch64")):
            self.assertEqual(updater.pick_asset(split)["name"], "TokenDeck-0.4.5-macOS-arm64.dmg")
        with mock.patch.object(updater, "platform_info", return_value=("macos", "AMD64")):
            self.assertEqual(updater.pick_asset(split)["name"], "TokenDeck-0.4.5-macOS-x86_64.dmg")
        # 仅保留 zip 时回退到对应架构 zip
        dmg_only = [a for a in split if not a["name"].endswith(".dmg")]
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertEqual(updater.pick_asset(dmg_only)["name"], "TokenDeck-0.4.5-macOS-arm64.zip")
        # 只有另一架构时不应推荐错误架构的包
        x86_only = [a for a in split if "arm64" not in a["name"]]
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertIsNone(updater.pick_asset(x86_only))
        # 混合历史通用包与新拆分包：优先当前架构
        mixed = assets + split
        with mock.patch.object(updater, "platform_info", return_value=("macos", "x86_64")):
            self.assertEqual(updater.pick_asset(mixed)["name"], "TokenDeck-0.4.5-macOS-x86_64.dmg")

        # check() 推荐的安装包按当前设备架构给出
        rel = {"tag": "v9.9.9", "version": "9.9.9", "name": "v9.9.9", "notes": "",
               "published_at": "", "release_url": "", "prerelease": False, "draft": False,
               "assets": split}
        with mock.patch.object(updater, "_fetch_release", return_value=(rel, "")), \
                mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            info = updater.check(force=True)
        self.assertEqual(info["recommended_asset"]["name"], "TokenDeck-0.4.5-macOS-arm64.dmg")
        with mock.patch.object(updater, "_fetch_release", return_value=(rel, "")), \
                mock.patch.object(updater, "platform_info", return_value=("macos", "x86_64")):
            info = updater.check(force=True)
        self.assertEqual(info["recommended_asset"]["name"], "TokenDeck-0.4.5-macOS-x86_64.dmg")

        self.assertTrue(updater.is_newer("0.4.4", "0.4.3"))
        self.assertFalse(updater.is_newer("0.4.3", "0.4.3"))
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>TokenDeck v0.4.4</title>
    <updated>2026-12-30T00:00:00Z</updated>
    <link rel="alternate" href="https://github.com/Jumerry/TokenDeck/releases/tag/v0.4.4"/>
    <content type="html">&lt;p&gt;release notes&lt;/p&gt;</content>
  </entry>
</feed>"""
        rel = updater.parse_release_atom(xml)
        self.assertIsNotNone(rel)
        self.assertEqual(rel["tag"], "v0.4.4")
        self.assertEqual(rel["version"], "0.4.4")
        self.assertEqual(rel["notes"], "release notes")
        self.assertEqual(rel["source"], "atom")
        self.assertTrue(any("macOS.dmg" in a["name"] for a in rel["assets"]))
        self.assertTrue(any("macOS-arm64.dmg" in a["name"] for a in rel["assets"]))
        self.assertTrue(any("macOS-x86_64.dmg" in a["name"] for a in rel["assets"]))


class SchedulerRefreshTests(_support.IsolatedCase):
    def test_platform_refresh_public_and_set_config(self) -> None:
        conn = store.connect()
        try:
            pub = platform_refresh.get_public(conn)
            self.assertTrue(pub["ok"])
            self.assertEqual(set(pub["platforms"]), set(report.RUNTIME_PLATFORMS))
            self.assertEqual(pub["defaults"], {"quota_minutes": 10, "account_minutes": 1})
            res = platform_refresh.set_config(conn, "trae_cn", quota_minutes=5, account_minutes=0)
            self.assertTrue(res.get("ok"))
            pub2 = platform_refresh.get_public(conn)
            self.assertEqual(pub2["platforms"]["trae_cn"]["quota_minutes"], 5)
            self.assertEqual(pub2["platforms"]["trae_cn"]["account_minutes"], 0)
            self.assertFalse(platform_refresh.set_config(conn, "not_a_platform", quota_minutes=5).get("ok"))
        finally:
            conn.close()

    def test_workbuddy_four_ends_uid_dedupe(self) -> None:
        conn = store.connect()
        try:
            calls = []

            def fake_accounts(platform, force=False):
                if platform == "workbuddy":
                    return [{"id": "a1", "uid": "uid-shared", "name": "WB CN"}]
                if platform == "workbuddy_ai":
                    return [{"id": "b1", "uid": "uid-shared", "name": "WB AI"}]
                return []

            def fake_checkin(platform, acc):
                calls.append((platform, acc["id"]))
                return {"ok": True, "status": "success", "credit": 10, "message": "ok"}

            uid_map = {("workbuddy", "a1"): "uid-shared", ("workbuddy_ai", "b1"): "uid-shared"}
            with mock.patch.object(scheduler, "_ro_accounts", side_effect=fake_accounts), \
                    mock.patch.object(scheduler, "_ro_checkin_account", side_effect=fake_checkin), \
                    mock.patch.object(scheduler, "_ro_uid_map", return_value=uid_map), \
                    mock.patch.object(report, "sync_platform", return_value={}):
                r1 = scheduler.run_ro_all(conn, "workbuddy")
                self.assertEqual(r1[0]["status"], "success")
                self.assertEqual(calls, [("workbuddy", "a1")])
                r2 = scheduler.run_ro_all(conn, "workbuddy_ai")
                self.assertTrue(r2[0].get("skipped"))
                self.assertEqual(r2[0]["status"], "already_checked")
                self.assertEqual(calls, [("workbuddy", "a1")], "同一 UID 在其它 WorkBuddy 端应跳过")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
