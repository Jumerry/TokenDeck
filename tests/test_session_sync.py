"""WorkBuddy 会话同步去重与空间复用回归测试（对齐 Cockpit 合并语义）。"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import wb_session_sync


def _iso_day(day: int, hour: int = 0) -> str:
    return f"2026-01-{day:02d}T{hour:02d}:00:00Z"


class WorkBuddySessionSyncDedupeTests(_support.IsolatedCase):
    # ---------------- 空间复用（Cockpit matching_local_spaces 用例移植） ----------------

    def _make_space_db(self) -> str:
        db = os.path.join(self.root, "workbuddy.db")
        con = sqlite3.connect(db)
        try:
            con.executescript(
                "CREATE TABLE sessions(id TEXT PRIMARY KEY, user_id TEXT, space_id TEXT, "
                "transport TEXT, deleted_at INTEGER);"
                "CREATE TABLE spaces(id TEXT PRIMARY KEY, user_id TEXT, name TEXT, device_id TEXT, "
                "primary_folder_path TEXT, create_folder_path TEXT, source_kind TEXT, created_at INTEGER, "
                "status TEXT, transport TEXT, deleted_at INTEGER);"
                "CREATE TABLE space_folders(space_id TEXT, path TEXT, PRIMARY KEY(space_id, path));"
                "INSERT INTO spaces VALUES "
                "('s1','a','repo','mac','/repo',NULL,'user',1,'active','local',-1),"
                "('s2','b','repo','mac','/repo',NULL,'user',2,'active','local',-1),"
                "('diff','a','repo','mac','/else',NULL,'user',3,'active','local',-1),"
                "('more','a','repo','mac','/repo',NULL,'user',4,'active','local',-1),"
                "('cloud','a','repo','mac','/repo',NULL,'user',5,'active','cloud',-1),"
                "('gone','a','repo','mac','/repo',NULL,'user',6,'active','local',203);"
                "INSERT INTO space_folders VALUES ('s1','/repo'),('s2','/repo'),"
                "('more','/repo'),('more','/docs');"
                "INSERT INTO sessions VALUES "
                "('one','a','s1','local',-1),('two','b','s2','local',NULL),"
                "('other','a','diff','local',-1),('more','a','more','local',-1),"
                "('remote','a','cloud','cloud',-1),('missing','a','gone','local',-1),"
                "('old','b','untouched','local',-1),('foreign','c','s2','local',-1);"
            )
            con.commit()
        finally:
            con.close()
        return db

    def test_local_space_is_reused_on_round_trip_and_cloud_stays_put(self) -> None:
        db = self._make_space_db()
        backup = wb_session_sync._TransferBackup("test", "wb")

        first = wb_session_sync._remap_workbuddy_db(db, ["a"], "b", backup)
        self.assertEqual(first["sessions"], 4)
        self.assertEqual(first["spaces"], 2)
        self.assertEqual(first["orphan_space_ids"], 1)
        with sqlite3.connect(db) as con:
            owner = dict(con.execute(
                "SELECT id, user_id || ':' || COALESCE(space_id, '-') FROM sessions").fetchall())
            space_owner = dict(con.execute("SELECT id, user_id FROM spaces").fetchall())
        self.assertEqual(owner["one"], "b:s2")
        self.assertEqual(owner["two"], "b:s2")
        self.assertEqual(owner["other"], "b:diff")
        self.assertEqual(owner["more"], "b:more")
        self.assertEqual(owner["missing"], "b:-")
        self.assertEqual(owner["old"], "b:untouched")
        self.assertEqual(owner["remote"], "a:cloud")
        self.assertEqual(owner["foreign"], "c:s2")
        # 同键的 s1 复用为 s2，不再搬移；云空间与已删除空间保持原归属
        self.assertEqual(space_owner["s1"], "a")
        self.assertEqual(space_owner["cloud"], "a")
        self.assertEqual(space_owner["gone"], "a")
        self.assertEqual(space_owner["s2"], "b")
        self.assertEqual(space_owner["more"], "b")
        self.assertEqual(space_owner["diff"], "b")

        noop_backup = wb_session_sync._TransferBackup("test", "wb")
        again = wb_session_sync._remap_workbuddy_db(db, ["a"], "b", noop_backup)
        self.assertEqual(again, {"sessions": 0, "spaces": 0, "orphan_space_ids": 0})
        self.assertEqual(noop_backup.path(), "")

        back = wb_session_sync._remap_workbuddy_db(
            db, ["b"], "a", wb_session_sync._TransferBackup("test", "wb"))
        self.assertEqual(back["sessions"], 6)
        with sqlite3.connect(db) as con:
            owner = dict(con.execute(
                "SELECT id, user_id || ':' || COALESCE(space_id, '-') FROM sessions").fetchall())
            space_owner = dict(con.execute("SELECT id, user_id FROM spaces").fetchall())
            total = con.execute("SELECT count(*) FROM sessions").fetchone()[0]
        self.assertEqual(owner["one"], "a:s1")
        self.assertEqual(owner["two"], "a:s1")
        self.assertEqual(owner["foreign"], "c:s2")
        self.assertEqual(space_owner["s2"], "b")
        self.assertEqual(space_owner["more"], "a")
        self.assertEqual(total, 8)

    def test_space_remap_falls_back_without_transport_column(self) -> None:
        db = os.path.join(self.root, "legacy.db")
        con = sqlite3.connect(db)
        try:
            con.executescript(
                "CREATE TABLE sessions(id TEXT PRIMARY KEY, user_id TEXT, space_id TEXT, "
                "deleted_at INTEGER);"
                "CREATE TABLE spaces(id TEXT PRIMARY KEY, user_id TEXT, deleted_at INTEGER);"
                "INSERT INTO spaces VALUES ('sp1','a',-1);"
                "INSERT INTO sessions VALUES ('s1','a','sp1',-1);"
            )
            con.commit()
        finally:
            con.close()
        out = wb_session_sync._remap_workbuddy_db(
            db, ["a"], "b", wb_session_sync._TransferBackup("test", "wb"))
        self.assertEqual(out["sessions"], 1)
        self.assertEqual(out["spaces"], 1)
        with sqlite3.connect(db) as con:
            self.assertEqual(con.execute("SELECT user_id FROM spaces WHERE id='sp1'").fetchone()[0], "b")
            self.assertEqual(con.execute("SELECT space_id FROM sessions WHERE id='s1'").fetchone()[0], "sp1")

    # ---------------- 工作区历史去重（只保留一份最新） ----------------

    def _write_ws(self, ws: str, convs: list[dict], recent: dict | None = None) -> None:
        os.makedirs(ws, exist_ok=True)
        with open(os.path.join(ws, "index.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": 3, "conversations": convs, "current": convs[0]["id"] if convs else ""}, fh)
        if recent is not None:
            with open(os.path.join(ws, "recent.json"), "w", encoding="utf-8") as fh:
                json.dump(recent, fh)
        for conv in convs:
            os.makedirs(os.path.join(ws, conv["id"]), exist_ok=True)

    def _conv(self, cid: str, day: int, title: str) -> dict:
        return {"id": cid, "title": title, "lastMessageAt": _iso_day(day)}

    # ---------------- 迁移范围对齐 Cockpit（仅上一个来源 -> 目标） ----------------

    def _make_home_wb_db(self, home: str) -> str:
        cfg = os.path.join(home, ".workbuddy")
        os.makedirs(cfg, exist_ok=True)
        db = os.path.join(cfg, "workbuddy.db")
        with sqlite3.connect(db) as con:
            con.executescript(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, transport TEXT, "
                "deleted_at INTEGER, space_id TEXT);"
                "INSERT INTO sessions VALUES ('s1', 'a', 'local', -1, NULL);"
                "INSERT INTO sessions VALUES ('s2', 'other-old', 'local', -1, NULL);"
                "INSERT INTO sessions VALUES ('s3', 'b', 'local', -1, NULL);"
            )
            con.commit()
        return db

    def test_sync_only_migrates_explicit_source_account(self) -> None:
        db = self._make_home_wb_db(self.home)
        with mock.patch.object(wb_session_sync, "_home", return_value=self.home):
            res = wb_session_sync.sync_workbuddy_sessions(
                platform="workbuddy", target_uid="b", reason="test", force=True,
                source_uids=["a"])
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("from"), ["a"])
        with sqlite3.connect(db) as con:
            owners = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(owners["s1"], "b")
        self.assertEqual(owners["s2"], "other-old")
        self.assertEqual(owners["s3"], "b")

    def test_maybe_sync_first_observation_records_only_then_migrates_prev_source(self) -> None:
        db = self._make_home_wb_db(self.home)
        with mock.patch.object(wb_session_sync, "_home", return_value=self.home), \
                mock.patch.object(wb_session_sync, "current_account_uid", return_value="a"):
            first = wb_session_sync._maybe_sync_platform("workbuddy")
        self.assertEqual(first.get("last_uid"), "a")
        with sqlite3.connect(db) as con:
            owners = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(owners["s1"], "a")
        self.assertEqual(owners["s2"], "other-old")
        # 模拟官方客户端从 a 切到 b：只迁移 a 的本地会话，不带走 other-old
        with mock.patch.object(wb_session_sync, "_home", return_value=self.home), \
                mock.patch.object(wb_session_sync, "current_account_uid", return_value="b"):
            second = wb_session_sync._maybe_sync_platform("workbuddy")
        self.assertTrue(second.get("ok"), second)
        with sqlite3.connect(db) as con:
            owners = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(owners["s1"], "b")
        self.assertEqual(owners["s2"], "other-old")

    # ---------------- 失败回滚（对齐 Cockpit journal） ----------------

    def test_sync_failure_rolls_back_db_and_history_changes(self) -> None:
        db = self._make_home_wb_db(self.home)
        ext = os.path.join(wb_session_sync._shared_dir(self.home), "WorkBuddyExtension", "Data")
        src_ws = os.path.join(ext, "a", "CodeBuddy", "a", "history", "repo")
        self._write_ws(src_ws, [self._conv("c1", 3, "from-source")])
        with open(os.path.join(src_ws, "c1", "body.txt"), "w", encoding="utf-8") as fh:
            fh.write("source-body")
        dst_ws = os.path.join(ext, "b", "CodeBuddy", "b", "history", "repo")
        with mock.patch.object(wb_session_sync, "_home", return_value=self.home), \
                mock.patch.object(wb_session_sync, "_remap_legacy_db",
                                  side_effect=RuntimeError("boom")):
            res = wb_session_sync.sync_workbuddy_sessions(
                platform="workbuddy", target_uid="b", reason="test", force=True,
                source_uids=["a"])
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("rolled_back"), res)
        self.assertIn("boom", res.get("error") or "")
        with sqlite3.connect(db) as con:
            owners = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(owners["s1"], "a")
        self.assertEqual(owners["s2"], "other-old")
        self.assertFalse(os.path.exists(dst_ws))
        journal = os.path.join(res.get("backup") or "", "journal.json")
        self.assertTrue(os.path.isfile(journal))
        with open(journal, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh).get("state"), "rolled_back")
        # 去掉故障后重试成功，并正常提交清理 journal
        with mock.patch.object(wb_session_sync, "_home", return_value=self.home):
            res2 = wb_session_sync.sync_workbuddy_sessions(
                platform="workbuddy", target_uid="b", reason="test", force=True,
                source_uids=["a"])
        self.assertTrue(res2.get("ok"), res2)
        with sqlite3.connect(db) as con:
            owners = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(owners["s1"], "b")
        self.assertTrue(os.path.isfile(os.path.join(dst_ws, "c1", "body.txt")))
        self.assertFalse(os.path.exists(os.path.join(res2.get("backup") or "", "journal.json")))

    def test_codebuddy_sync_failure_rolls_back_catalog_and_history_changes(self) -> None:
        home = self.home
        catalog = os.path.join(home, ".codebuddy", "codebuddy.db")
        os.makedirs(os.path.dirname(catalog), exist_ok=True)
        with sqlite3.connect(catalog) as con:
            con.executescript(
                "CREATE TABLE conversations (id TEXT PRIMARY KEY, user_id TEXT, revision INTEGER, deleted_at INTEGER);"
                "INSERT INTO conversations VALUES ('c1', 'old-uid', 1, NULL);"
                "INSERT INTO conversations VALUES ('c2', 'other-uid', 1, NULL);"
            )
            con.commit()
        ext = os.path.join(wb_session_sync._codebuddy_extension_data_dir(home))
        src_ws = os.path.join(ext, "old-uid", "CodeBuddy", "old-uid", "history", "repo")
        self._write_ws(src_ws, [self._conv("c1", 3, "from-source")])
        with open(os.path.join(src_ws, "c1", "body.txt"), "w", encoding="utf-8") as fh:
            fh.write("source-body")
        dst_ws = os.path.join(ext, "new-uid", "CodeBuddy", "new-uid", "history", "repo")
        with mock.patch.object(wb_session_sync, "_home", return_value=home), \
                mock.patch.object(wb_session_sync, "_codebuddy_legacy_dbs",
                                  return_value=[os.path.join(home, "legacy.vscdb")]), \
                mock.patch.object(wb_session_sync, "_remap_legacy_db",
                                  side_effect=RuntimeError("boom")):
            res = wb_session_sync.sync_workbuddy_sessions(
                platform="codebuddy_cn", target_uid="new-uid", reason="test", force=True,
                source_uids=["old-uid"])
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("rolled_back"), res)
        with sqlite3.connect(catalog) as con:
            owners = dict(con.execute("SELECT id, user_id FROM conversations").fetchall())
        self.assertEqual(owners["c1"], "old-uid")
        self.assertEqual(owners["c2"], "other-uid")
        self.assertFalse(os.path.exists(dst_ws))

    def test_workspace_merge_keeps_one_latest_entry_per_conversation(self) -> None:
        src_acct = os.path.join(self.root, "src-acct")
        dst_acct = os.path.join(self.root, "dst-acct")
        src_ws = os.path.join(src_acct, "history", "repo")
        dst_ws = os.path.join(dst_acct, "history", "repo")
        self._write_ws(src_ws, [
            self._conv("c1", 3, "new"),
            self._conv("c2", 2, "from-source"),
            self._conv("c3", 1, "older-source"),
        ], {"c1": _iso_day(3), "c2": _iso_day(2)})
        # 目标索引里已经存在重复的 c1（旧记录）以及更新的 c3
        self._write_ws(dst_ws, [
            self._conv("c1", 1, "old-dup"),
            self._conv("c3", 5, "newer-target"),
            self._conv("c1", 2, "older-dup"),
        ], {"c3": _iso_day(5), "c1": _iso_day(2)})

        with open(os.path.join(src_ws, "c1", "body.txt"), "w", encoding="utf-8") as fh:
            fh.write("new-body")
        with open(os.path.join(dst_ws, "c1", "body.txt"), "w", encoding="utf-8") as fh:
            fh.write("old-body")
        with open(os.path.join(dst_ws, "c3", "body.txt"), "w", encoding="utf-8") as fh:
            fh.write("keep-target")

        def merge() -> dict:
            return wb_session_sync._merge_workspace_history(
                src_ws, dst_ws, src_acct, dst_acct, "repo",
                wb_session_sync._TransferBackup("test", "wb"), "history", "CodeBuddy")

        rep = merge()
        self.assertEqual(rep["added"], 1)      # c2
        self.assertEqual(rep["replaced"], 1)   # c1 用更新正文替换
        with open(os.path.join(dst_ws, "index.json"), "r", encoding="utf-8") as fh:
            index = json.load(fh)
        ids = [c["id"] for c in index["conversations"]]
        self.assertEqual(sorted(ids), ["c1", "c2", "c3"])
        by_id = {c["id"]: c for c in index["conversations"]}
        self.assertEqual(by_id["c1"]["title"], "new")
        self.assertEqual(by_id["c3"]["title"], "newer-target")
        with open(os.path.join(dst_ws, "c1", "body.txt"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "new-body")
        with open(os.path.join(dst_ws, "c3", "body.txt"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep-target")
        with open(os.path.join(dst_ws, "recent.json"), "r", encoding="utf-8") as fh:
            recent = json.load(fh)
        self.assertEqual(recent["c1"], _iso_day(3))
        self.assertEqual(recent["c3"], _iso_day(5))
        self.assertEqual(set(recent), {"c1", "c2", "c3"})

        # 再次合并必须幂等：不新增、不替换、不再产生重复索引项
        again = merge()
        self.assertEqual(again["added"], 0)
        self.assertEqual(again["replaced"], 0)
        with open(os.path.join(dst_ws, "index.json"), "r", encoding="utf-8") as fh:
            self.assertEqual([c["id"] for c in json.load(fh)["conversations"]].count("c1"), 1)

    # ---------------- 共享目录（Windows 联接）防重复 ----------------

    def test_same_directory_guard_skips_history_copy(self) -> None:
        ext = os.path.join(self.root, "ext")
        src_outer = os.path.join(ext, "src-uid")
        self._write_ws(os.path.join(src_outer, "ide", "src-uid", "history", "repo"),
                       [self._conv("c1", 1, "x")])
        with mock.patch.object(wb_session_sync, "_same_directory", return_value=True):
            rep = wb_session_sync._sync_history_between_accounts(
                ext, "src-uid", "dst-uid",
                wb_session_sync._TransferBackup("test", "wb"), "test")
        self.assertEqual(rep["added"], 0)
        self.assertEqual(rep["workspaces"], 0)
        self.assertFalse(os.path.exists(os.path.join(ext, "dst-uid")))

    def test_same_directory_detects_symlink_alias(self) -> None:
        if os.name != "posix":
            self.skipTest("符号链接目录别名在 Windows 需要管理员权限")
        real = os.path.join(self.root, "real-dir")
        link = os.path.join(self.root, "link-dir")
        os.makedirs(real)
        try:
            os.symlink(real, link)
        except OSError:
            self.skipTest("当前环境不允许创建符号链接")
        self.assertTrue(wb_session_sync._same_directory(real, link))
        self.assertFalse(wb_session_sync._same_directory(real, os.path.join(self.root, "missing")))

    def test_pending_journal_recovers_after_pid_reuse(self) -> None:
        base = wb_session_sync._backup_base_dir()
        folder = os.path.join(base, "wb-sync-test-20991231-000000-000000")
        os.makedirs(os.path.join(folder, "originals"), exist_ok=True)
        target = os.path.join(self.root, "journal-target.txt")
        with open(os.path.join(folder, "originals", "0000-file-target.txt"), "w", encoding="utf-8") as fh:
            fh.write("old")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("new")
        journal = {
            "version": 1, "state": "pending", "pid": 999999,
            "pid_start": "old-start-token", "created_at": 1,
            "steps": [{"kind": "file", "path": target, "existed": True,
                       "backup": "originals/0000-file-target.txt"}],
        }
        with open(os.path.join(folder, "journal.json"), "w", encoding="utf-8") as fh:
            json.dump(journal, fh)
        # 同 PID 但启动标记不同：视为 PID 复用，正常回滚
        with mock.patch.object(wb_session_sync.proc_utils, "pid_alive", return_value=True), \
                mock.patch.object(wb_session_sync.proc_utils, "pid_start_token",
                                  return_value="new-start-token"):
            wb_session_sync._recover_pending_journals()
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "old")
        # 同 PID 且启动标记一致：视为事务仍在进行，不误回滚
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("new")
        journal["state"] = "pending"
        with open(os.path.join(folder, "journal.json"), "w", encoding="utf-8") as fh:
            json.dump(journal, fh)
        with mock.patch.object(wb_session_sync.proc_utils, "pid_alive", return_value=True), \
                mock.patch.object(wb_session_sync.proc_utils, "pid_start_token",
                                  return_value="old-start-token"):
            wb_session_sync._recover_pending_journals()
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "new")

    def test_active_journal_is_not_recovered_by_parallel_sync(self) -> None:
        target = os.path.join(self.root, "active-journal.txt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("before")
        backup = wb_session_sync.begin_switch_journal("workbuddy", [target])
        try:
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("after")
            wb_session_sync._recover_pending_journals()
            with open(target, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "after")
        finally:
            backup.rollback()
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "before")

    def test_failed_rollback_keeps_journal_pending_for_retry(self) -> None:
        base = wb_session_sync._backup_base_dir()
        folder = os.path.join(base, "wb-sync-test-20991231-000001-000000")
        os.makedirs(folder, exist_ok=True)
        jp = os.path.join(folder, "journal.json")
        target = os.path.join(self.root, "rollback-fail.txt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("new")
        journal = {
            "version": 1, "state": "pending", "pid": 999999,
            "pid_start": "old-start-token", "created_at": 1,
            "steps": [{"kind": "file", "path": target, "existed": True,
                       "backup": "originals/missing.txt"}],
        }
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(journal, fh)
        with mock.patch("sys.stderr", new=io.StringIO()):
            wb_session_sync._recover_pending_journals()
        with open(jp, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh).get("state"), "pending")
        self.assertNotIn(jp, wb_session_sync._ACTIVE_JOURNALS)
        # 补齐备份文件后再次恢复可成功
        os.makedirs(os.path.join(folder, "originals"), exist_ok=True)
        with open(os.path.join(folder, "originals", "missing.txt"), "w", encoding="utf-8") as fh:
            fh.write("old")
        with mock.patch("sys.stderr", new=io.StringIO()):
            wb_session_sync._recover_pending_journals()
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "old")
        with open(jp, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh).get("state"), "rolled_back")


if __name__ == "__main__":
    unittest.main()
