"""WorkBuddy Code（CodeBuddy CN / 国际版）账号切换测试（隔离临时目录）。"""
from __future__ import annotations

import json
import copy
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
    account_switch, local_crypto, codebuddy_switch, store, wb, wb_session_sync, wb_switch,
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
        blob = local_crypto.electron_safe_storage_encrypt(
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

    def test_switch_preserves_target_raw_session_fields(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-raw"
        new_uid = "new-raw"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        raw_target = {
            "account": {"uid": new_uid, "nickname": "Raw Nick", "type": "team",
                        "pluginEnabled": True, "lastLogin": False,
                        "customProfile": "keep-profile"},
            "auth": {
                "accessToken": "old-raw-tok", "refreshToken": "old-raw-ref",
                "tokenType": "Bearer", "domain": "www.workbuddy.cn",
                "expiresAt": self.future * 1000, "lastRefreshTime": self.now * 1000,
                "scope": "custom-scope", "sessionState": "target-session-state",
                "customGrant": "keep-grant",
            },
            "accounts": [{"uid": new_uid, "nickname": "Raw Nick", "type": "team",
                          "pluginEnabled": True, "lastLogin": False}],
        }
        acc_id = self._save_account(
            platform, new_uid, name="Raw Nick", access_token="new-raw-tok",
            refresh_token="new-raw-ref", profile_type="team",
            extra={"source": "json", "domain": "www.workbuddy.cn",
                   "auth_raw": raw_target, "profile_raw": raw_target["account"]},
        )
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        session = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(session["auth"]["accessToken"], "new-raw-tok")
        self.assertEqual(session["auth"]["refreshToken"], "new-raw-ref")
        self.assertEqual(session["auth"]["scope"], "custom-scope")
        self.assertEqual(session["auth"]["sessionState"], "target-session-state")
        self.assertEqual(session["auth"]["customGrant"], "keep-grant")
        self.assertEqual(session["account"]["customProfile"], "keep-profile")
        # 切换后原始会话快照写回账号库（token 同步更新）
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, platform)
        finally:
            conn.close()
        row = next(r for r in rows if r.get("uid") == new_uid)
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["accessToken"], "new-raw-tok")
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["sessionState"], "target-session-state")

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
        plain = local_crypto.electron_safe_storage_decrypt(blob, [self.password])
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

    def test_switch_preserves_source_account_and_migrates_target_metadata(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-local-only"
        new_uid = "new-target-uid"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        new_id = self._save_account(platform, new_uid, name="新账号")
        conn = store.connect()
        try:
            store.set_account_meta(conn, platform, new_id, alias="目标别名", tag="主力")
            store.save_accounts(
                conn, platform,
                [{"id": new_id, "name": "新账号", "plan": "免费版", "tags": []}],
                {new_id: {"status": "available", "remaining": 88, "total": 100}},
            )
        finally:
            conn.close()

        res = codebuddy_switch.switch_account(platform, new_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        rows = wb.read_accounts(platform, force=True)
        by_uid = {r["uid"]: r for r in rows}
        self.assertIn(old_uid, by_uid)
        self.assertEqual(by_uid[old_uid]["id"], f"{platform}_local_{old_uid}")
        self.assertEqual(by_uid[old_uid]["access_token"], "old-tok")
        self.assertEqual(by_uid[old_uid]["refresh_token"], "old-ref")
        target = by_uid[new_uid]
        self.assertEqual(target["id"], f"{platform}_local_{new_uid}")
        conn = store.connect()
        try:
            meta = store.account_meta(conn)
            self.assertEqual(meta[f"{platform}::{target['id']}"]["alias"], "目标别名")
            self.assertEqual(meta[f"{platform}::{target['id']}"]["tag"], "主力")
            cached = {r["account_id"]: r for r in store.load_accounts(conn).get(platform, [])}
            self.assertEqual(cached[target["id"]]["quota"]["remaining"], 88)
        finally:
            conn.close()

    def test_switch_migrates_old_local_metadata_back_to_imported_source(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-imported-source"
        new_uid = "new-target-source"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        old_id = self._save_account(platform, old_uid)
        new_id = self._save_account(platform, new_uid)
        conn = store.connect()
        try:
            store.set_account_meta(conn, platform, f"{platform}_local_{old_uid}", alias="旧别名", tag="旧标")
        finally:
            conn.close()

        res = codebuddy_switch.switch_account(platform, new_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        rows = wb.read_accounts(platform, force=True)
        by_uid = {r["uid"]: r for r in rows}
        self.assertEqual(by_uid[old_uid]["id"], old_id)
        conn = store.connect()
        try:
            meta = store.account_meta(conn)
            self.assertEqual(meta[f"{platform}::{old_id}"]["alias"], "旧别名")
            self.assertEqual(meta[f"{platform}::{old_id}"]["tag"], "旧标")
        finally:
            conn.close()

    def test_switch_adopts_newer_same_account_client_login(self) -> None:
        platform = "codebuddy_cn"
        uid = "same-uid-adopt"
        client_session = self._native_session(uid, "client-new-tok", "client-new-ref")
        client_session["auth"]["expiresAt"] = (self.future + 500) * 1000
        client_session["auth"]["lastRefreshTime"] = (self.now + 100) * 1000
        db_path = self._write_state_db(platform, client_session, uid)
        before = self._read_bytes(db_path)
        acc_id = self._save_account(platform, uid, access_token="lib-old-tok",
                                    refresh_token="lib-old-ref", expires_at=self.future)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        self.assertEqual(self._read_bytes(db_path), before)
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, platform)
        finally:
            conn.close()
        row = next(r for r in rows if r.get("uid") == uid)
        self.assertEqual(row["access_token"], "client-new-tok")
        self.assertEqual(row["refresh_token"], "client-new-ref")
        self.assertEqual(int(row["expires_at"]), self.future + 500)

    def test_switch_rewrites_older_client_token_when_library_is_newer(self) -> None:
        platform = "codebuddy_cn"
        uid = "same-uid-lib-newer"
        self._write_state_db(platform, self._native_session(uid, "client-old-tok", "client-old-ref"), uid)
        acc_id = self._save_account(
            platform, uid,
            access_token=f"tok-{uid}", refresh_token=f"ref-{uid}",
            expires_at=self.future, refresh_expires_at=self.future + 86400,
        )
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        written = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(written["auth"]["accessToken"], f"tok-{uid}")
        self.assertEqual(written["auth"]["refreshToken"], f"ref-{uid}")

    def test_switch_corrects_stale_fingerprint_uid(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-fp"
        new_uid = "new-fp"
        db_path = self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?",
                ("fp\x1fmac\x1fstale-other-uid\x1f", codebuddy_switch._CONFIG[platform]["fingerprint_key"]),
            )
            con.commit()
        finally:
            con.close()
        acc_id = self._save_account(platform, new_uid)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        con = sqlite3.connect(db_path)
        try:
            fp = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                (codebuddy_switch._CONFIG[platform]["fingerprint_key"],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(fp.split("\x1f")[2], new_uid)

    def test_precommit_recheck_rebuilds_with_latest_credentials(self) -> None:
        platform = "codebuddy_cn"
        uid = "recheck-uid"
        old_uid = "old-recheck"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        acc_id = self._save_account(
            platform, uid, access_token="tok-v1", refresh_token="ref-v1")
        first = wb.find_account(platform, acc_id, force=True)
        latest = copy.deepcopy(first)
        latest["access_token"] = "tok-v2"
        latest["refresh_token"] = "ref-v2"
        latest["expires_at"] = self.future + 100
        calls = {"find": 0}

        def fake_find(plat, aid, force=True):
            calls["find"] += 1
            return latest if calls["find"] > 1 else first

        with mock.patch.object(wb, "find_account", side_effect=fake_find), \
                mock.patch.object(wb, "_ensure_token", return_value=False) as ensure:
            res = codebuddy_switch.switch_account(
                platform, acc_id, launch=False, stop_client=False, sync_sessions=False)
        self.assertTrue(res.get("ok"), res)
        self.assertGreaterEqual(ensure.call_count, 2)
        written = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(written["auth"]["accessToken"], "tok-v2")
        self.assertEqual(written["auth"]["refreshToken"], "ref-v2")

    def test_precommit_recheck_aborts_when_target_becomes_reauth_required(self) -> None:
        platform = "codebuddy_cn"
        uid = "recheck-reauth"
        old_uid = "old-recheck"
        self._write_state_db(platform, self._native_session(old_uid, "old-tok", "old-ref"), old_uid)
        acc_id = self._save_account(
            platform, uid, access_token="tok-v1", refresh_token="ref-v1")
        first = wb.find_account(platform, acc_id, force=True)
        latest = copy.deepcopy(first)
        latest["cockpit_status"] = "reauth_required"
        latest["quota_error"] = wb.REAUTH_REQUIRED
        calls = {"find": 0}

        def fake_find(plat, aid, force=True):
            calls["find"] += 1
            return latest if calls["find"] > 1 else first

        with mock.patch.object(wb, "find_account", side_effect=fake_find), \
                mock.patch.object(wb, "_ensure_token", return_value=False):
            res = codebuddy_switch.switch_account(
                platform, acc_id, launch=False, stop_client=False, sync_sessions=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("失效", res.get("error") or "")
        current = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(current["account"]["uid"], old_uid)

    def test_switch_corrects_stale_fingerprint_uid_even_same_uid(self) -> None:
        platform = "codebuddy_cn"
        uid = "same-fp"
        db_path = self._write_state_db(platform, self._native_session(uid, "old-tok", "old-ref"), uid)
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?",
                ("fp\x1fmac\x1fstale-other-uid\x1f", codebuddy_switch._CONFIG[platform]["fingerprint_key"]),
            )
            con.commit()
        finally:
            con.close()
        acc_id = self._save_account(platform, uid)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        con = sqlite3.connect(db_path)
        try:
            fp = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                (codebuddy_switch._CONFIG[platform]["fingerprint_key"],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(fp.split("\x1f")[2], uid)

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

    def test_switch_binds_default_instance_account(self) -> None:
        from wooldash import instances
        platform = "codebuddy_cn"
        old_uid = "old-uid-bind"
        new_uid = "new-uid-bind"
        self._write_state_db(platform, self._native_session(old_uid, "o", "r"), old_uid)
        self._save_account(platform, old_uid)
        acc_id = self._save_account(platform, new_uid)
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        settings = instances.list_instances(platform)["defaultSettings"]
        self.assertEqual(settings.get("bindAccountId"), acc_id)
        self.assertFalse(settings.get("followLocalAccount"))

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


    def test_target_raw_session_rejects_other_profile_or_missing_tenant(self) -> None:
        account = {"uid": "u1", "enterprise_id": "team"}
        good = {"account": {"uid": "u1", "enterpriseId": "team"}, "auth": {}}
        self.assertIs(codebuddy_switch._target_raw_session(
            {**account, "auth_raw": good}), good)
        for bad in (
            {"account": {"uid": "other", "enterpriseId": "team"}, "auth": {}},
            {"account": {"uid": "u1", "enterpriseId": "other"}, "auth": {}},
            {"account": {"uid": "u1"}, "auth": {}},
            {"uid": "u1", "enterprise_id": "other"},
            {"auth": {"scope": "foreign"}},
        ):
            self.assertIsNone(codebuddy_switch._target_raw_session(
                {**account, "auth_raw": bad}), bad)
        hints = {"expiresAt": 1, "refreshExpiresAt": 2}
        self.assertIs(codebuddy_switch._target_raw_session(
            {**account, "auth_raw": hints}), hints)

    def test_switch_ignores_profile_raw_from_other_account(self) -> None:
        platform = "codebuddy_cn"
        old_uid = "old-profile"
        new_uid = "new-profile"
        self._write_state_db(platform, self._native_session(old_uid, "o", "r"), old_uid)
        acc_id = self._save_account(
            platform, new_uid, name="Correct Name",
            extra={"source": "json", "domain": "www.workbuddy.cn",
                   "profile_raw": {"uid": "stranger", "enterpriseId": "",
                                   "nickname": "Stranger", "customProfile": "leak"}},
        )
        res = codebuddy_switch.switch_account(platform, acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        session = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(session["account"]["uid"], new_uid)
        self.assertNotEqual(session["account"].get("nickname"), "Stranger")
        self.assertNotIn("customProfile", session["account"])

    def test_sync_refreshed_login_updates_state_db_and_shared_file(self) -> None:
        platform = "codebuddy_cn"
        uid = "same-refresh"
        session = self._native_session(uid, "old-tok", "old-ref")
        self._write_state_db(platform, session, uid)
        shared = codebuddy_switch._shared_auth_paths(platform)[0]
        os.makedirs(os.path.dirname(shared), exist_ok=True)
        with open(shared, "w", encoding="utf-8") as fh:
            json.dump(session, fh)
        before = {"uid": uid, "enterprise_id": "", "access_token": "old-tok",
                  "refresh_token": "old-ref"}
        after = {"uid": uid, "enterprise_id": "", "access_token": "new-tok",
                 "refresh_token": "new-ref", "expires_at": self.future,
                 "refresh_expires_at": self.future + 100, "token_type": "Bearer",
                 "domain": "www.workbuddy.cn"}
        self.assertTrue(codebuddy_switch.sync_refreshed_login(platform, before, after))
        current = codebuddy_switch._read_session(self._db_path(platform), platform)
        self.assertEqual(current["auth"]["accessToken"], "new-tok")
        self.assertEqual(current["auth"]["refreshToken"], "new-ref")
        with open(shared, "r", encoding="utf-8") as fh:
            shared_session = json.load(fh)
        self.assertEqual(shared_session["auth"]["accessToken"], "new-tok")
        before_db = self._read_bytes(self._db_path(platform))
        stale = {**before, "access_token": "other-tok", "refresh_token": "other-ref"}
        self.assertFalse(codebuddy_switch.sync_refreshed_login(platform, stale, after))
        self.assertEqual(self._read_bytes(self._db_path(platform)), before_db)

    def test_adopt_newer_login_rejects_other_tenant(self) -> None:
        account = {"uid": "u1", "enterprise_id": "team-b", "access_token": "lib",
                   "refresh_token": "lib-r", "expires_at": self.future}
        session = {
            "account": {"uid": "u1", "enterpriseId": "team-a"},
            "auth": {"accessToken": "cli", "refreshToken": "cli-r",
                     "expiresAt": (self.future + 600) * 1000,
                     "lastRefreshTime": (self.now + 100) * 1000},
        }
        self.assertFalse(codebuddy_switch._adopt_newer_client_login(
            "codebuddy_cn", account, session))
        self.assertEqual(account["access_token"], "lib")


if __name__ == "__main__":
    unittest.main()
