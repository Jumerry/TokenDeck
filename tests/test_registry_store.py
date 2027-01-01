"""四平台注册表、SQLite 存储层、账号与总览视图测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import accounts, platform_refresh, report, scheduler, store, wb

EXPECTED_PLATFORMS = {
    "trae_cn", "trae_solo_cn", "trae", "trae_solo",
    "workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy",
    "minimaxcode",
    "xiaohuanxiong",
    "doubao",
}
EXPECTED_FAMILIES = ["trae_cn", "workbuddy", "minimaxcode", "xiaohuanxiong", "doubao"]


class PlatformRegistryTests(unittest.TestCase):
    def test_four_families_seven_platforms(self) -> None:
        self.assertEqual(len(report.CONNECTED_FAMILIES), 5)
        self.assertEqual([f["id"] for f in report.CONNECTED_FAMILIES], EXPECTED_FAMILIES)
        family_platforms = {p for f in report.CONNECTED_FAMILIES for p in f["platforms"]}
        self.assertEqual(family_platforms, EXPECTED_PLATFORMS)
        self.assertEqual(set(report.RUNTIME_PLATFORMS), EXPECTED_PLATFORMS)
        self.assertEqual(set(platform_refresh.SUPPORTED), EXPECTED_PLATFORMS)
        self.assertEqual(set(wb.SUPPORTED), {"workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"})
        self.assertEqual(set(scheduler.RO_PLATFORMS), EXPECTED_PLATFORMS - {"trae_cn", "trae_solo_cn", "trae", "trae_solo"})
        self.assertEqual(set(scheduler.ADAPTERS), {"trae_cn", "trae_solo_cn", "trae", "trae_solo"})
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

    def test_imported_and_managed_secrets_are_encrypted_at_rest(self) -> None:
        conn = store.connect()
        try:
            raw_session = {
                "account": {"uid": "u-enc", "nickname": "Enc"},
                "auth": {"accessToken": "secret-access", "refreshToken": "secret-refresh",
                         "expiresAt": 1900000000000, "scope": "custom"},
                "accounts": [], "allAccounts": [],
            }
            store.save_imported_account(conn, "workbuddy", {
                "dedupe_key": "u-enc", "account_id": "wb-enc", "uid": "u-enc",
                "name": "Enc", "access_token": "secret-access",
                "refresh_token": "secret-refresh", "expires_at": 1900000000,
                "extra": {"source": "json", "auth_raw": raw_session,
                          "profile_raw": {"uid": "u-enc", "nickname": "Enc"}},
            })
            raw_con = sqlite3.connect(store.DB_PATH)
            try:
                row = raw_con.execute(
                    "SELECT access_token, refresh_token, extra FROM imported_accounts "
                    "WHERE platform='workbuddy' AND dedupe_key='u-enc'"
                ).fetchone()
            finally:
                raw_con.close()
            self.assertTrue(str(row[0]).startswith("enc:v1:"))
            self.assertTrue(str(row[1]).startswith("enc:v1:"))
            self.assertNotIn("secret-access", str(row[0]))
            self.assertNotIn("secret-refresh", str(row[1]))
            raw_extra = json.loads(row[2])
            self.assertTrue(str(raw_extra.get("auth_raw", "")).startswith("enc:v1:"))
            self.assertNotIn("secret-access", row[2])
            rows = store.imported_accounts(conn, "workbuddy")
            self.assertEqual(rows[0]["access_token"], "secret-access")
            self.assertEqual(rows[0]["extra"]["auth_raw"]["auth"]["accessToken"], "secret-access")
            self.assertEqual(rows[0]["extra"]["profile_raw"]["uid"], "u-enc")
            # token 更新时同步刷新加密原始会话快照内的令牌
            store.update_imported_token(
                conn, "workbuddy",
                {"access_token": "secret-access-2", "refresh_token": "secret-refresh-2",
                 "expires_at": 1900000100}, dedupe_key="u-enc")
            rows = store.imported_accounts(conn, "workbuddy")
            self.assertEqual(rows[0]["extra"]["auth_raw"]["auth"]["accessToken"], "secret-access-2")
            self.assertEqual(rows[0]["extra"]["auth_raw"]["auth"]["refreshToken"], "secret-refresh-2")

            acc = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "trae-enc", "name": "Trae",
                "access_token": "trae-access", "refresh_token": "trae-refresh",
                "device_key": "trae-priv-key",
            })
            raw_con = sqlite3.connect(store.DB_PATH)
            try:
                mrow = raw_con.execute(
                    "SELECT access_token, refresh_token, device_key FROM my_accounts WHERE id=?",
                    (acc["id"],),
                ).fetchone()
            finally:
                raw_con.close()
            for value in mrow:
                self.assertTrue(str(value).startswith("enc:v1:"))
            self.assertNotIn("trae-access", str(mrow[0]))
            self.assertEqual(accounts.get_account(conn, acc["id"])["access_token"], "trae-access")
            accounts.update_account(conn, acc["id"], access_token="trae-access-2")
            raw_con = sqlite3.connect(store.DB_PATH)
            try:
                stored = raw_con.execute("SELECT access_token FROM my_accounts WHERE id=?",
                                         (acc["id"],)).fetchone()[0]
            finally:
                raw_con.close()
            self.assertTrue(stored.startswith("enc:v1:"))
            self.assertEqual(accounts.get_account(conn, acc["id"])["access_token"], "trae-access-2")
            key_path = os.path.join(store.DATA_DIR, ".token_vault_key")
            self.assertTrue(os.path.isfile(key_path))
            if os.name != "nt":
                self.assertEqual(os.stat(key_path).st_mode & 0o777, 0o600)
        finally:
            conn.close()

    def test_token_vault_warns_when_dpapi_unavailable_on_windows(self) -> None:
        import contextlib
        import io
        from wooldash import token_vault, winapi
        key = os.urandom(32)
        path = os.path.join(self.root, "vault-key")
        err = io.StringIO()
        with mock.patch.object(token_vault.os, "name", "nt"), \
                mock.patch.object(winapi, "dpapi_protect", return_value=None), \
                contextlib.redirect_stderr(err):
            token_vault._write_key_file(path, key)
        self.assertIn("DPAPI", err.getvalue())
        with open(path, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"dpapi:"))
        self.assertEqual(token_vault._read_key_file(path), key)

    def test_token_vault_key_creation_is_race_safe(self) -> None:
        from wooldash import token_vault
        path = os.path.join(self.root, "vault-race")
        key_a = b"a" * 32
        key_b = b"b" * 32
        self.assertTrue(token_vault._create_key_file(path, key_a))
        self.assertFalse(token_vault._create_key_file(path, key_b))
        self.assertEqual(token_vault._read_key_file(path), key_a)
        # 并发首启：另一进程在读取前落盘了主密钥时，应使用已落盘的那一把。
        os.remove(path)
        token_vault.clear_cache()

        def _other_process_created(target: str, key: bytes) -> bool:
            token_vault._write_key_file(target, key_b)
            return False

        with mock.patch.object(token_vault, "_key_path", return_value=path), \
                mock.patch.object(token_vault, "_create_key_file", side_effect=_other_process_created):
            self.assertEqual(token_vault._load_key(), key_b)
        token_vault.clear_cache()

    def test_legacy_plaintext_secrets_migrated_on_connect(self) -> None:
        legacy = os.path.join(self.root, "legacy-secrets.db")
        store.DB_PATH = legacy
        store._INITIALIZED.discard(legacy)
        conn = store.connect()
        conn.close()
        raw_con = sqlite3.connect(legacy)
        try:
            raw_con.execute(
                "INSERT INTO imported_accounts (platform, dedupe_key, account_id, uid, name, "
                "email, access_token, refresh_token, token_type, extra, expires_at, "
                "refresh_expires_at, created_at, updated_at) VALUES "
                "('workbuddy','u-legacy','wb-legacy','u-legacy','Legacy','',"
                "'legacy-at','legacy-rt','Bearer','{\"auth_raw\":{\"auth\":{\"accessToken\":\"legacy-at\"}}}',"
                "1900000000,0,'','')"
            )
            raw_con.execute(
                "INSERT INTO my_accounts (id, platform, name, uid, access_token, refresh_token, "
                "device_key, extra) VALUES ('trae-legacy','trae_cn','Legacy','u-t','t-at','t-rt','t-key','{}')"
            )
            raw_con.commit()
        finally:
            raw_con.close()
        store._INITIALIZED.discard(legacy)
        conn2 = store.connect()
        try:
            raw_con = sqlite3.connect(legacy)
            try:
                irow = raw_con.execute(
                    "SELECT access_token, refresh_token, extra FROM imported_accounts WHERE dedupe_key='u-legacy'"
                ).fetchone()
                mrow = raw_con.execute(
                    "SELECT access_token, refresh_token, device_key FROM my_accounts WHERE id='trae-legacy'"
                ).fetchone()
            finally:
                raw_con.close()
            self.assertTrue(str(irow[0]).startswith("enc:v1:"))
            self.assertTrue(str(irow[1]).startswith("enc:v1:"))
            self.assertTrue(str(json.loads(irow[2])["auth_raw"]).startswith("enc:v1:"))
            for value in mrow:
                self.assertTrue(str(value).startswith("enc:v1:"))
            rows = store.imported_accounts(conn2, "workbuddy")
            self.assertEqual(rows[0]["access_token"], "legacy-at")
            self.assertEqual(rows[0]["extra"]["auth_raw"]["auth"]["accessToken"], "legacy-at")
            acc = accounts.get_account(conn2, "trae-legacy")
            self.assertEqual(acc["access_token"], "t-at")
            self.assertEqual(acc["device_key"], "t-key")
        finally:
            conn2.close()

    def test_overview_covers_all_platforms(self) -> None:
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
            self.assertEqual(len(ov["accounts"]), len(EXPECTED_PLATFORMS))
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
