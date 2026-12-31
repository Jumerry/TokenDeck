"""多实例会话：列表、删除与更换工作目录需覆盖默认实例与多实例。"""
from __future__ import annotations

import os
import sqlite3
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import instances, sessions


def _make_wb_db(path: str, rows: list[tuple[str, str]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, title TEXT, "
            "status TEXT, created_at INTEGER, updated_at INTEGER, last_activity_at INTEGER, "
            "deleted_at INTEGER, transport TEXT);"
        )
        for sid, cwd in rows:
            con.execute(
                "INSERT INTO sessions(id, cwd, user_id, title, created_at, updated_at, "
                "last_activity_at, deleted_at, transport) VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, cwd, "u1", sid, 1, 2, 3, None, "local"),
            )
        con.commit()
    finally:
        con.close()


def _db_cwds(path: str) -> dict[str, str]:
    with sqlite3.connect(path) as con:
        return {str(r[0]): str(r[1]) for r in con.execute("SELECT id, cwd FROM sessions")}


class MultiInstanceSessionTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home, exist_ok=True)
        p1 = mock.patch.object(sessions, "_home", return_value=self.home)
        p2 = mock.patch.object(instances, "_home", return_value=self.home)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        self.old_dir = os.path.join(self.root, "old-proj")
        self.new_dir = os.path.join(self.root, "new-proj")
        os.makedirs(self.old_dir, exist_ok=True)
        os.makedirs(self.new_dir, exist_ok=True)
        self.wb_root = os.path.join(self.home, ".workbuddy")
        self.default_db = os.path.join(self.wb_root, "workbuddy.db")
        _make_wb_db(self.default_db, [("s1", self.old_dir)])
        os.makedirs(os.path.join(self.wb_root, "projects", sessions._cwd_slug(self.old_dir)), exist_ok=True)
        with open(os.path.join(self.wb_root, "projects", sessions._cwd_slug(self.old_dir),
                               "s1.jsonl"), "w", encoding="utf-8") as fh:
            fh.write('{"cwd": "%s"}\n' % self.old_dir)
        # 多实例目录（已有目录模式）
        self.inst_dir = os.path.join(self.home, "wb-inst")
        os.makedirs(self.inst_dir, exist_ok=True)
        instances.create_instance({"name": "实例A", "userDataDir": self.inst_dir,
                                   "initMode": "existing"})
        self.inst_db = os.path.join(self.inst_dir, "workbuddy.db")
        _make_wb_db(self.inst_db, [("s2", self.old_dir)])
        self.inst_proj = os.path.join(self.inst_dir, "projects", sessions._cwd_slug(self.old_dir))
        os.makedirs(self.inst_proj, exist_ok=True)
        with open(os.path.join(self.inst_proj, "s2.jsonl"), "w", encoding="utf-8") as fh:
            fh.write('{"cwd": "%s"}\n' % self.old_dir)

    def test_list_sessions_includes_instance_source(self) -> None:
        data = sessions.list_sessions()
        ids = {it["id"]: it for it in data["items"] if it["platform"] == "workbuddy"}
        self.assertIn("s1", ids)
        self.assertIn("s2", ids)
        self.assertGreaterEqual(len(ids["s2"].get("locations") or []), 1)

    def test_rebind_workspace_updates_instance_session(self) -> None:
        res = sessions.rebind_workspace("workbuddy", self.old_dir, self.new_dir)
        self.assertTrue(res["ok"], res)
        new_real = os.path.realpath(self.new_dir)
        self.assertEqual(_db_cwds(self.default_db).get("s1"), new_real)
        self.assertEqual(_db_cwds(self.inst_db).get("s2"), new_real)
        found = []
        for root, _dirs, files in os.walk(self.home):
            for name in files:
                if name in ("s1.jsonl", "s2.jsonl"):
                    found.append(os.path.join(root, name))
        self.assertEqual(len(found), 2, found)

    def test_delete_session_in_instance_removes_row_and_archives_files(self) -> None:
        res = sessions.delete_session("workbuddy", "s2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["deleted"], 1)
        self.assertNotIn("s2", _db_cwds(self.inst_db))
        self.assertIn("s1", _db_cwds(self.default_db))
        self.assertFalse(os.path.exists(os.path.join(self.inst_proj, "s2.jsonl")))
        self.assertTrue(res.get("backup_dir"))

    def test_archive_collision_keeps_both_copies(self) -> None:
        # 两个实例中同名工作区与同名会话文件：归档不能互相覆盖。
        slug = sessions._cwd_slug(self.old_dir)
        root_a = os.path.join(self.home, "inst-a", "projects", slug)
        root_b = os.path.join(self.home, "inst-b", "projects", slug)
        os.makedirs(root_a, exist_ok=True)
        os.makedirs(root_b, exist_ok=True)
        for root, body in ((root_a, "a"), (root_b, "b")):
            with open(os.path.join(root, "dup.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(body)
        with mock.patch.object(sessions, "_source_roots",
                               return_value=[os.path.dirname(root_a), os.path.dirname(root_b)]):
            res = sessions._archive_session_files("workbuddy", {"dup"})
        self.assertEqual(res["files_moved"], 2)
        self.assertEqual(res["dirs_moved"], 0)
        base = res["backup_dir"]
        self.assertTrue(os.path.isfile(os.path.join(base, slug, "dup.jsonl")))
        self.assertTrue(os.path.isfile(os.path.join(base, f"{slug}~2", "dup.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(root_a, "dup.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(root_b, "dup.jsonl")))


if __name__ == "__main__":
    unittest.main()
