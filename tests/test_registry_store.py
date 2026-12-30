"""五平台注册表、SQLite 存储层、账号与总览视图测试。"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest

try:
    from . import _support
except ImportError:
    import _support

from wooldash import accounts, platform_refresh, report, scheduler, store, wb

EXPECTED_PLATFORMS = {
    "trae_cn",
    "workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy",
    "minimaxcode",
    "huaweiyundao",
    "xiaohuanxiong",
}
EXPECTED_FAMILIES = ["trae_cn", "workbuddy", "minimaxcode", "huaweiyundao", "xiaohuanxiong"]


class PlatformRegistryTests(unittest.TestCase):
    def test_five_families_eight_platforms(self) -> None:
        self.assertEqual(len(report.CONNECTED_FAMILIES), 5)
        self.assertEqual([f["id"] for f in report.CONNECTED_FAMILIES], EXPECTED_FAMILIES)
        family_platforms = {p for f in report.CONNECTED_FAMILIES for p in f["platforms"]}
        self.assertEqual(family_platforms, EXPECTED_PLATFORMS)
        self.assertEqual(set(report.RUNTIME_PLATFORMS), EXPECTED_PLATFORMS)
        self.assertEqual(set(platform_refresh.SUPPORTED), EXPECTED_PLATFORMS)
        self.assertEqual(set(wb.SUPPORTED), {"workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"})
        self.assertEqual(set(scheduler.RO_PLATFORMS), EXPECTED_PLATFORMS - {"trae_cn"})
        self.assertEqual(set(scheduler.ADAPTERS), {"trae_cn"})
        for plat in EXPECTED_PLATFORMS:
            self.assertTrue(report.PLATFORM_LABEL.get(plat))
            self.assertTrue(report.label(plat))
        for fam in report.CONNECTED_FAMILIES:
            self.assertTrue(fam.get("label") and fam.get("short"))

    def test_platform_refresh_config_defaults_and_clamp(self) -> None:
        self.assertEqual(platform_refresh._sanitize_minutes(0, 10), 0)
        self.assertEqual(platform_refresh._sanitize_minutes(-5, 10), 0)
        self.assertEqual(platform_refresh._sanitize_minutes(1, 10), 1)
        self.assertEqual(platform_refresh._sanitize_minutes(999999, 10), platform_refresh.MAX_MINUTES)
        self.assertEqual(platform_refresh._sanitize_minutes("bad", 10), 10)


class StoreTests(_support.IsolatedCase):
    def test_init_wal_permissions_and_second_connect(self) -> None:
        conn = store.connect()
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"my_accounts", "imported_accounts", "checkin_logs", "meta", "accounts"} <= tables)
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            if os.name != "nt":
                self.assertEqual(os.stat(store.DB_PATH).st_mode & 0o777, 0o600)
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('t', '1')")
            conn.commit()
        finally:
            conn.close()
        conn2 = store.connect()
        try:
            self.assertEqual(store.meta_get(conn2, "t"), "1")
            # 二次连接只设置 busy_timeout，不再重复建表
            self.assertTrue(store.DB_PATH in store._INITIALIZED)
            conn2.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('t2', '2')")
            conn2.commit()
        finally:
            conn2.close()

    def test_migration_adds_missing_columns(self) -> None:
        legacy = os.path.join(self.root, "legacy.db")
        store.DB_PATH = legacy
        store._INITIALIZED.discard(legacy)
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE my_accounts (id TEXT PRIMARY KEY, platform TEXT, name TEXT, access_token TEXT, refresh_token TEXT)")
        conn.commit()
        conn.close()
        c = store.connect()
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(my_accounts)")}
            self.assertIn("schedule_date", cols)
            self.assertIn("window_start", cols)
            self.assertIn("credits_json", cols)
        finally:
            c.close()

    def test_accounts_crud_meta_and_hidden(self) -> None:
        conn = store.connect()
        try:
            acc = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-1", "name": "Trae One",
                "email": "t@example.com", "access_token": "tok-a",
                "refresh_token": "ref-a", "device_key": "priv",
            })
            rows = accounts.list_accounts(conn)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["has_token"])
            for k in ("access_token", "refresh_token", "device_key"):
                self.assertNotIn(k, rows[0])
            accounts.update_account(conn, acc["id"], name="Trae Renamed")
            self.assertEqual(accounts.get_account(conn, acc["id"])["name"], "Trae Renamed")
            store.set_account_meta(conn, "trae_cn", acc["id"], alias="别名", tag="主号")
            meta = store.account_meta(conn)
            self.assertEqual(meta[f"trae_cn::{acc['id']}"]["alias"], "别名")
            self.assertEqual(meta[f"trae_cn::{acc['id']}"]["tag"], "主号")

            store.set_ro_hidden(conn, "xiaohuanxiong", "xhx-1", True)
            self.assertIn("xiaohuanxiong::xhx-1", store.hidden_ro_accounts(conn))
            store.set_ro_hidden(conn, "xiaohuanxiong", "xhx-1", False)
            self.assertNotIn("xiaohuanxiong::xhx-1", store.hidden_ro_accounts(conn))
            self.assertTrue(accounts.delete_account(conn, acc["id"]))
            self.assertIsNone(accounts.get_account(conn, acc["id"]))
        finally:
            conn.close()

    def test_ro_checkin_state_retention_and_logs(self) -> None:
        conn = store.connect()
        try:
            old_day = "2020-01-01"
            today = time.strftime("%Y-%m-%d")
            store.set_ro_checkin_state(conn, "trae_cn", "old", old_day, "success", 1, "old")
            store.set_ro_checkin_state(conn, "workbuddy", "a1", today, "success", 20, "ok")
            state = store.ro_checkin_state(conn)
            self.assertIn("workbuddy::a1", state)
            self.assertNotIn("trae_cn::old", state)
            store.clear_ro_checkin_state(conn, "workbuddy", "a1")
            self.assertNotIn("workbuddy::a1", store.ro_checkin_state(conn))
            store.log_checkin(conn, "workbuddy", "a1", "WB", status="success",
                              message="ok", credit=20, action="manual")
            logs = store.account_checkin_logs(conn, "a1", limit=5)
            self.assertEqual(logs[0]["platform"], "workbuddy")
            self.assertEqual(logs[0]["status"], "success")
        finally:
            conn.close()

    def test_imported_accounts_roundtrip(self) -> None:
        conn = store.connect()
        try:
            item = {
                "account_id": "xhx-1", "uid": "xhx-1", "dedupe_key": "xhx-1",
                "name": "小浣熊 A", "email": "", "access_token": "at",
                "refresh_token": "rt", "expires_at": 1900000000, "extra": {"source": "local"},
            }
            store.save_imported_account(conn, "xiaohuanxiong", item)
            rows = store.imported_accounts(conn, "xiaohuanxiong")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["access_token"], "at")
            store.update_imported_token(conn, "xiaohuanxiong", {
                "access_token": "at2", "expires_at": 1900000100}, dedupe_key="xhx-1")
            rows = store.imported_accounts(conn, "xiaohuanxiong")
            self.assertEqual(rows[0]["access_token"], "at2")
            store.save_imported_account(conn, "xiaohuanxiong", {**item, "name": "小浣熊 B"})
            self.assertEqual(len(store.imported_accounts(conn, "xiaohuanxiong")), 1)
        finally:
            conn.close()

    def test_overview_covers_all_eight_platforms(self) -> None:
        conn = store.connect()
        try:
            for plat in sorted(EXPECTED_PLATFORMS):
                aid = f"{plat}_acc1"
                store.save_accounts(
                    conn, plat,
                    [{"id": aid, "name": f"{plat} 账号", "plan": "免费版", "tags": []}],
                    {aid: {"status": "available", "remaining": 100, "total": 200,
                           "raw": {"plan": "免费版"}, "updated_at": "2026-12-30 10:00"}},
                )
            ov = report.build_overview(conn)
            self.assertEqual(len(ov["accounts"]), 8)
            by_plat = {x["platform"]: x for x in ov["accounts"]}
            self.assertEqual(set(by_plat), EXPECTED_PLATFORMS)
            for plat in EXPECTED_PLATFORMS:
                grp = by_plat[plat]
                self.assertEqual(grp["count"], 1)
                self.assertTrue(grp["checkin_supported"])
                acc = grp["accounts"][0]
                self.assertIn("current", acc)
                self.assertIsInstance(acc["current"], bool)
                self.assertEqual(acc["plan"], "免费版")
            text = report.digest(conn)
            self.assertIn("TRAE", text)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
