"""WorkBuddy Code（CodeBuddy CN / 国际版）账号切换测试（隔离临时目录）。"""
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

from wooldash import (
    account_switch, codearts_crypto, codebuddy_switch, store, wb, wb_session_sync, wb_switch,
)


class CodeBuddySwitchTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.password = "tokendeck-test-password"
        self.now = int(time.time())
        self.future = self.now + 3600
        self._patches = [
            mock.patch.object(codebuddy_switch.ospaths, "app_support_base", return_value=self.root),
            mock.patch.object(codebuddy_switch, "_mac_password", return_value=self.password),
            mock.patch.object(codebuddy_switch, "_crypto_platform", return_value="darwin"),
            mock.patch.object(wb_switch, "_resolve_app_path", return_value=None),
            mock.patch.object(wb, "_ensure_token", return_value=False),
            mock.patch.object(wb_session_sync, "_home", return_value=self.home),
            mock.patch.object(wb_session_sync, "_codebuddy_running_platforms", return_value=set()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def _db_path(self, platform: str) -> str:
        return codebuddy_switch._db_path(platform)

    def _native_session(self, uid: str, token: str, refresh: str) -> dict:
        acct = {"uid": uid, "nickname": f"nick-{uid}", "type": "personal",
                "pluginEnabled": True, "lastLogin": True}
        return {
            "account": acct,
            "accounts": [dict(acct)],
            "auth": {
                "accessToken": token, "refreshToken": refresh, "tokenType": "Bearer",
                "domain": "www.workbuddy.cn", "expiresAt": self.future * 1000,
                "expiresIn": 3600, "lastRefreshTime": self.now * 1000,
                "refreshExpiresAt": (self.future + 86400) * 1000,
                "refreshExpiresIn": 90000, "sessionState": "state-1",
            },
        }

    def _flat_session(self, uid: str, token: str, refresh: str) -> dict:
        acct = {"id": uid, "uid": uid, "label": f"nick-{uid}", "nickname": f"nick-{uid}",
                "pluginEnabled": True, "lastLogin": True, "type": "personal"}
        return {
            "id": "Tencent-Cloud.genie-ide",
            "token": token,
            "refreshToken": refresh,
            "expiresAt": self.future * 1000,
            "domain": "www.codebuddy.ai",
            "accessToken": f"{uid}+{token}",
            "converted": True,
            "account": acct,
            "accounts": [dict(acct)],
            "auth": {
                "accessToken": token, "refreshToken": refresh, "tokenType": "Bearer",
                "domain": "www.codebuddy.ai", "expiresAt": self.future * 1000,
                "expiresIn": 3600, "lastRefreshTime": self.now * 1000,
                "refreshExpiresAt": (self.future + 86400) * 1000,
                "refreshExpiresIn": 90000, "scope": "openid profile offline_access email",
                "sessionState": "state-1",
            },
        }

    def _write_state_db(self, platform: str, session: dict, old_uid: str) -> str:
        path = self._db_path(platform)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        blob = codearts_crypto.electron_safe_storage_encrypt(
            json.dumps(session, ensure_ascii=False).encode("utf-8"), self.password)
        conn.execute(
            "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
            (codebuddy_switch._CONFIG[platform]["secret_key"],
             json.dumps({"type": "Buffer", "data": list(blob)})),
        )
        conn.execute(
            "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
            (codebuddy_switch._CONFIG[platform]["fingerprint_key"], f"fp\x1fmac\x1f{old_uid}\x1f"),
        )
        conn.commit()
        conn.close()
        return path

    def _save_account(self, platform: str, uid: str, **overrides) -> str:
        item = {
            "dedupe_key": uid,
            "account_id": overrides.pop("account_id", f"{platform}_{uid[:8]}"),
            "uid": uid,
            "name": overrides.pop("name", f"name-{uid[:6]}"),
            "email": overrides.pop("email", ""),
            "access_token": overrides.pop("access_token", f"tok-{uid}"),
            "refresh_token": overrides.pop("refresh_token", f"ref-{uid}"),
            "token_type": "Bearer",
            "expires_at": overrides.pop("expires_at", self.future),
            "refresh_expires_at": overrides.pop("refresh_expires_at", self.future + 86400),
            "extra": overrides.pop("extra", {
                "source": "cockpit_import",
                "domain": "www.workbuddy.cn" if platform == "codebuddy_cn" else "www.codebuddy.ai",
            }),
        }
        item.update(overrides)
        conn = store.connect()
        try:
            store.save_imported_account(conn, platform, item)
        finally:
            conn.close()
        wb.clear_cache(platform)
        rows = wb.read_accounts(platform, force=True)
        for row in rows:
            if str(row.get("uid") or "") == uid:
                return str(row.get("id") or "")
        self.fail(f"未能找到刚保存的账号 {platform}/{uid}")

    def _read_secret_value(self, db_path: str, platform: str) -> dict:
        con = sqlite3.connect(db_path)
        try:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                (codebuddy_switch._CONFIG[platform]["secret_key"],),
            ).fetchone()
        finally:
            con.close()
        return json.loads(row[0])

    @staticmethod
    def _read_bytes(path: str) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def test_codebuddy_cn_switch_keeps_native_nested_layout(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-uid-1"
        new_uid = "new-uid-1"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        acc_id = self._save_account(platform, new_uid, name="新账号")

        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        self.assertEqual(res.get("uid"), new_uid)

        secret = self._read_secret_value(self._db_path(platform), platform)
        blob = bytes(secret["data"])
        plain = codearts_crypto.electron_safe_storage_decrypt(blob, [self.password])
        session = json.loads(plain.decode("utf-8"))
        self.assertEqual(sorted(session.keys()), ["account", "accounts", "auth"])
        self.assertNotIn("converted", session)
        self.assertEqual(session["account"]["uid"], new_uid)
        self.assertEqual(session["auth"]["accessToken"], f"tok-{new_uid}")
        self.assertEqual(session["auth"]["refreshToken"], f"ref-{new_uid}")
        # 当前 auth 上的授权字段（sessionState / scope 等）应保留
        self.assertEqual(session["auth"]["sessionState"], "state-1")
        self.assertEqual(session["accounts"][0]["uid"], new_uid)

        con = sqlite3.connect(self._db_path(platform))
        try:
            fp = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                (codebuddy_switch._CONFIG[platform]["fingerprint_key"],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(fp.split("\x1f")[2], new_uid)

    def test_codebuddy_international_switch_uses_converted_envelope(self) -> None:
        platform = "codebuddy"
        old_uid = "old-uid-2"
        new_uid = "new-uid-2"
        self._write_state_db(platform, self._flat_session(old_uid, "old-tok", "old-ref"), old_uid)
        acc_id = self._save_account(platform, new_uid, name="Intl Account")

        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)

        current = codebuddy_switch._read_session(self._db_path(platform), platform)
        # 国际版走 converted 扁平信封
        self.assertEqual(current["account"]["uid"], new_uid)
        self.assertTrue(current.get("converted"))
        self.assertEqual(current["token"], f"tok-{new_uid}")
        self.assertEqual(current["accessToken"], f"{new_uid}+tok-{new_uid}")
        self.assertEqual(current["auth"]["accessToken"], f"tok-{new_uid}")
        self.assertEqual(current["auth"]["domain"], "www.codebuddy.ai")

    def test_already_current_account_is_noop(self) -> None:
        platform = "codebuddy_cn"
        uid = "same-uid"
        self._write_state_db(platform, self._native_session(uid, f"tok-{uid}", f"ref-{uid}"), uid)
        acc_id = self._save_account(platform, uid)
        before = self._read_bytes(self._db_path(platform))

        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        self.assertEqual(self._read_bytes(self._db_path(platform)), before)

    def test_invalid_target_account_is_rejected(self) -> None:
        platform = "codebuddy_cn"
        self._write_state_db(platform, self._native_session("old", "o", "r"), "old")
        acc_id = self._save_account(platform, "bad-uid", access_token="")

        def _mark_invalid(_platform, acc):
            acc["_wb_refresh_failure"] = {"kind": "auth", "message": "登录已失效"}
            return False

        with mock.patch.object(wb, "_ensure_token", side_effect=_mark_invalid):
            res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        # 写入前即拒绝，登录态保持原样
        current = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(current["account"]["uid"], "old")

    def test_missing_state_db_returns_clear_error(self) -> None:
        platform = "codebuddy_cn"
        acc_id = self._save_account(platform, "uid-nodb")
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("WorkBuddy Code 客户端登录态", res.get("error") or "")

    def test_verify_failure_rolls_back_state_db(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-uid-3"
        db = self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        before = self._read_bytes(db)
        acc_id = self._save_account(platform, "new-uid-3")

        real_read = codebuddy_switch._read_session
        calls = {"n": 0}

        def _flaky(db_path, plat):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise codebuddy_switch.SwitchError("模拟校验失败")
            return real_read(db_path, plat)

        with mock.patch.object(codebuddy_switch, "_read_session", side_effect=_flaky):
            res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("模拟校验失败", res.get("error") or "")
        self.assertEqual(self._read_bytes(db), before)

    def test_shared_auth_files_are_updated(self) -> None:
        platform = "codebuddy_cn"
        self._write_state_db(platform, self._native_session("old", "o", "r"), "old")
        acc_id = self._save_account(platform, "shared-uid")
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        for path in codebuddy_switch._shared_auth_paths(platform):
            self.assertTrue(os.path.isfile(path), path)
            with open(path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            self.assertEqual(codebuddy_switch._session_uid(obj), "shared-uid")

    def test_backup_dir_is_created_with_private_mode(self) -> None:
        platform = "codebuddy_cn"
        self._write_state_db(platform, self._native_session("old", "o", "r"), "old")
        acc_id = self._save_account(platform, "backup-uid")
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(os.path.isdir(res["backup"]))
        self.assertTrue(os.path.isfile(os.path.join(res["backup"], "state.vscdb")))
        if os.name != "nt":
            self.assertEqual(os.stat(res["backup"]).st_mode & 0o777, 0o700)

    def _write_catalog(self, uid: str) -> str:
        catalog = wb_session_sync._codebuddy_catalog_db_path(self.home)
        _support.make_sqlite(
            catalog,
            "CREATE TABLE conversations (id TEXT PRIMARY KEY, user_id TEXT, "
            "revision INTEGER, deleted_at INTEGER);"
            f"INSERT INTO conversations VALUES ('c1', '{uid}', 1, NULL);",
        )
        return catalog

    def _catalog_owner(self, catalog: str) -> str:
        con = sqlite3.connect(catalog)
        try:
            return str(con.execute("SELECT user_id FROM conversations WHERE id='c1'").fetchone()[0])
        finally:
            con.close()

    def test_switch_migrates_codebuddy_catalog_sessions(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-uid-sync"
        new_uid = "new-uid-sync"
        self._write_state_db(platform, self._native_session(old_uid, "o", "r"), old_uid)
        self._save_account(platform, old_uid)
        acc_id = self._save_account(platform, new_uid)
        catalog = self._write_catalog(old_uid)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue((res.get("session_sync") or {}).get("moved_total", 0) >= 1, res)
        self.assertEqual(self._catalog_owner(catalog), new_uid)

    def test_switch_respects_session_sync_disabled(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-uid-sync-off"
        new_uid = "new-uid-sync-off"
        self._write_state_db(platform, self._native_session(old_uid, "o", "r"), old_uid)
        self._save_account(platform, old_uid)
        acc_id = self._save_account(platform, new_uid)
        catalog = self._write_catalog(old_uid)
        wb_session_sync.set_sync_config(False)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("session_sync"), {})
        self.assertEqual(self._catalog_owner(catalog), old_uid)

    def test_switch_aborts_and_rolls_back_when_session_sync_fails(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-uid-sync-fail"
        new_uid = "new-uid-sync-fail"
        db_path = self._write_state_db(platform, self._native_session(old_uid, "o", "r"), old_uid)
        self._save_account(platform, old_uid)
        acc_id = self._save_account(platform, new_uid)
        shared_paths = codebuddy_switch._shared_auth_paths(platform)
        before_db = self._read_bytes(db_path)
        with mock.patch.object(wb_session_sync, "sync_workbuddy_sessions",
                               return_value={"ok": False, "error": "catalog locked"}):
            res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("catalog locked", res.get("error") or "")
        self.assertEqual(self._read_bytes(db_path), before_db)
        for path in shared_paths:
            self.assertFalse(os.path.exists(path), path)
        meta = wb_session_sync._sync_meta_load()
        self.assertEqual(meta["platforms"][platform]["last_uid"], "")

    def test_unsupported_platform_is_rejected(self) -> None:
        res = codebuddy_switch.switch_account("workbuddy", "acc", launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("不支持", res.get("error") or "")

    def test_windows_dpapi_encrypt_roundtrip_only_on_windows(self) -> None:
        from wooldash import winapi
        if os.name != "nt":
            self.skipTest("仅 Windows 支持 DPAPI")
        blob = winapi.dpapi_protect(b"hello")
        self.assertTrue(blob)
        self.assertEqual(winapi.dpapi_unprotect(blob), b"hello")

    def test_account_switch_dispatch_routes_codebuddy(self) -> None:
        with mock.patch.object(codebuddy_switch, "switch_account", return_value={"ok": True}) as fn:
            res = account_switch.switch_account("codebuddy_cn", "acc-1", launch=False)
        self.assertTrue(res["ok"])
        fn.assert_called_once_with("codebuddy_cn", "acc-1", app_override=None, launch=False)
        self.assertIn("codebuddy_cn", account_switch.SUPPORTED)


if __name__ == "__main__":
    unittest.main()
