"""WorkBuddy / WorkBuddy 国际版账号切换测试（隔离临时目录，不触碰真实客户端）。"""
from __future__ import annotations

import copy
import http.client
import json
import os
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import (
    aesgcm, server, store, wb, wb_desktop_crypto, wb_session_sync, wb_switch,
)


def _sealed_value(plaintext: str, key: bytes) -> dict:
    return wb_desktop_crypto._seal_wrapper(plaintext, key)


class WorkBuddySwitchTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = int(time.time())
        self.future = self.now + 3600
        self.key = bytes(range(32))
        self.cfg_dir = os.path.join(self.home, ".workbuddy")
        self.auth_path = os.path.join(self.cfg_dir, "auth", "workbuddy-desktop.info")
        self.ai_cfg_dir = os.path.join(self.home, ".workbuddy-ai")
        self.ai_auth_path = os.path.join(self.ai_cfg_dir, "auth", "workbuddy-desktop-ai.info")
        wb.LOCAL_AUTH_PATHS["workbuddy"] = (self.auth_path,)
        wb.LOCAL_AUTH_PATHS["workbuddy_ai"] = (self.ai_auth_path,)
        self._home_patch = mock.patch.object(wb_session_sync, "_home", return_value=self.home)
        self._home_patch.start()
        self._app_patch = mock.patch.object(wb_switch, "_resolve_app_path", return_value=None)
        self._app_patch.start()

    def tearDown(self) -> None:
        self._app_patch.stop()
        self._home_patch.stop()
        super().tearDown()

    def _plain_session(self, uid: str, token: str, refresh: str = "", *, platform: str = "workbuddy",
                       enterprise: str = "", name: str = "", email: str = "") -> dict:
        acct = {
            "uid": uid, "type": "personal", "nickname": name or uid,
            "lastLogin": True, "pluginEnabled": True,
        }
        if enterprise:
            acct["enterpriseId"] = enterprise
            acct["enterpriseName"] = f"Org {enterprise}"
        if email:
            acct["email"] = email
        domain = "www.workbuddy.ai" if platform == "workbuddy_ai" else "www.workbuddy.cn"
        now_ms = int(time.time() * 1000)
        return {
            "account": copy.deepcopy(acct),
            "accounts": [copy.deepcopy(acct)],
            "allAccounts": [copy.deepcopy(acct)],
            "auth": {
                "accessToken": token,
                "refreshToken": refresh,
                "tokenType": "Bearer",
                "domain": domain,
                "expiresAt": self.future * 1000,
                "expiresIn": 3600,
                "refreshExpiresAt": (self.future + 86400) * 1000,
                "refreshExpiresIn": 90000,
                "lastRefreshTime": now_ms,
                "scope": "openid profile offline_access email",
                "sessionState": "source-session-state",
            },
        }

    def _write_auth(self, session: dict, path: str | None = None) -> str:
        target = path or self.auth_path
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(session, fh, ensure_ascii=False, indent=2)
        return target

    def _save_imported(self, account_id: str, uid: str, **overrides) -> None:
        platform = overrides.pop("platform", "workbuddy")
        item = {
            "dedupe_key": uid,
            "account_id": account_id,
            "uid": uid,
            "name": overrides.pop("name", uid),
            "email": overrides.pop("email", ""),
            "access_token": overrides.pop("access_token", f"tok-{uid}"),
            "refresh_token": overrides.pop("refresh_token", f"ref-{uid}"),
            "token_type": "Bearer",
            "expires_at": overrides.pop("expires_at", self.future),
            "refresh_expires_at": overrides.pop("refresh_expires_at", self.future + 86400),
            "extra": {
                "source": "json",
                "domain": "www.workbuddy.ai" if platform == "workbuddy_ai" else "www.workbuddy.cn",
                "enterprise_id": overrides.pop("enterprise_id", ""),
                "enterprise_name": overrides.pop("enterprise_name", ""),
                "profile_type": overrides.pop("profile_type", ""),
            },
        }
        item.update(overrides)
        conn = store.connect()
        try:
            store.save_imported_account(conn, platform, item)
        finally:
            conn.close()
        wb.clear_cache(platform)

    def _imported_rows(self, platform: str = "workbuddy") -> list[dict]:
        conn = store.connect()
        try:
            return store.imported_accounts(conn, platform)
        finally:
            conn.close()

    def _read_bytes(self, path: str | None = None) -> bytes:
        with open(path or self.auth_path, "rb") as fh:
            return fh.read()

    def _read_text(self, path: str | None = None) -> str:
        with open(path or self.auth_path, "r", encoding="utf-8") as fh:
            return fh.read()

    # ---------------- 加密 / 解密 ----------------

    def test_aes_gcm_encrypt_roundtrip_and_tamper(self) -> None:
        key = bytes(range(32))
        nonce = bytes(reversed(range(12)))
        plain = b"workbuddy-secret-payload"
        aad = b"aad-data"
        sealed = aesgcm.encrypt(key, nonce, plain, aad)
        self.assertEqual(aesgcm.decrypt(key, nonce, sealed, aad), plain)
        tampered = bytearray(sealed)
        tampered[0] ^= 0x01
        with self.assertRaises(ValueError):
            aesgcm.decrypt(key, nonce, bytes(tampered), aad)

    def test_crypto_encode_session_roundtrip_and_layouts(self) -> None:
        key = self.key
        session = {
            "account": {"uid": "u1", "nickname": "Nick", "phoneNumber": "13800000000"},
            "accounts": [{"uid": "u1", "nickname": "Nick"}],
            "allAccounts": [{"uid": "u1", "departmentFullName": "Dept"}],
            "auth": {"accessToken": "access", "refreshToken": "refresh", "tokenType": "Bearer"},
        }
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=key):
            encoded = wb_desktop_crypto.encode_session(session)
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(encoded))
            self.assertIsNot(encoded["auth"]["accessToken"], "access")
            self.assertIsInstance(encoded["auth"]["accessToken"], dict)
            self.assertNotIn('"accessToken": "access"', json.dumps(encoded))
            decoded = wb_desktop_crypto.decode_session(encoded, international=False)
            self.assertEqual(decoded, session)

            # 模板根级令牌原本是加密信封时保持加密，不新增未存在的根级令牌
            wrapped_template = {
                "$wbEncrypted": 1, "envelope": "",
                "accessToken": wb_desktop_crypto._seal_wrapper("old", key),
            }
            updated = copy.deepcopy(session)
            updated["accessToken"] = "u1+access"
            mixed = wb_desktop_crypto.encode_session(
                {**updated, "auth": {**session["auth"]}}, template={"accessToken": wrapped_template["accessToken"]})
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(mixed["accessToken"]))
            self.assertNotIn("refreshToken", mixed)
            with mock.patch.object(wb_desktop_crypto, "get_key", return_value=key):
                decoded_mixed = wb_desktop_crypto.decode_session(mixed, international=False)
            self.assertEqual(decoded_mixed["accessToken"], "u1+access")

            # 国际版不加密根级令牌
            intl = wb_desktop_crypto.encode_for_edition(
                {**session, "accessToken": "root-token"}, True)
            self.assertEqual(intl["accessToken"], "root-token")
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(intl["auth"]["accessToken"]))

    # ---------------- 会话构建 ----------------

    def test_build_session_matches_cockpit_layout(self) -> None:
        base = {
            "accessToken": "source-token",
            "access_token": "source-uid+source-legacy-token",
            "refreshToken": "source-refresh",
            "tokenType": "Bearer",
            "domain": "source.example",
            "sessionState": "source-session",
            "uid": "source-uid",
            "email": "source@example.test",
            "expires_at": 42,
            "account": {"uid": "source-uid"},
            "auth": {"accessToken": "source-token", "sessionState": "source-session"},
            "accounts": [{"uid": "source-uid"}],
            "allAccounts": [{"uid": "source-uid"}],
        }
        account = {
            "id": "t1", "uid": "target-uid", "name": "Target Name",
            "email": "Target@Example.Test", "access_token": "target-token",
            "refresh_token": "target-refresh", "expires_at": self.future,
            "domain": "target.example", "enterprise_id": "org",
            "enterprise_name": "Org", "profile_type": "team",
        }
        now_ms = self.future * 1000 - 600_000
        session = wb_switch.build_client_auth_session(
            account, base, platform="workbuddy", now_ms=now_ms)
        self.assertEqual(session["accessToken"], "target-token")
        self.assertEqual(session["access_token"], "target-uid+target-token")
        self.assertEqual(session["refreshToken"], "target-refresh")
        self.assertEqual(session["domain"], "target.example")
        self.assertNotIn("sessionState", session)
        self.assertEqual(session["expires_at"], self.future * 1000)
        self.assertEqual(session["uid"], "target-uid")
        self.assertEqual(session["email"], "target@example.test")
        auth = session["auth"]
        self.assertEqual(auth["accessToken"], "target-token")
        self.assertEqual(auth["refreshToken"], "target-refresh")
        self.assertEqual(auth["tokenType"], "Bearer")
        self.assertEqual(auth["domain"], "target.example")
        self.assertEqual(auth["expiresAt"], self.future * 1000)
        self.assertEqual(auth["expiresIn"], 600)
        self.assertEqual(auth["scope"], "openid profile offline_access email")
        self.assertNotIn("sessionState", auth)
        account_value = session["account"]
        self.assertEqual(account_value["uid"], "target-uid")
        self.assertEqual(account_value["email"], "target@example.test")
        self.assertEqual(account_value["nickname"], "Target Name")
        self.assertEqual(account_value["enterpriseId"], "org")
        self.assertEqual(account_value["type"], "team")
        self.assertTrue(account_value["lastLogin"])
        self.assertTrue(account_value["pluginEnabled"])
        self.assertEqual(account_value["deployStatus"],
                         {"statusCode": 0, "statusMsg": "", "detailMsg": ""})
        self.assertEqual(account_value["sso"], {"domain": "", "domainModifiedTimes": 0})
        for key in ("accounts", "allAccounts"):
            rows = session[key]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["uid"], "target-uid")
            self.assertTrue(rows[0]["lastLogin"])
        # 跨产品互转账号残留的其它产品域名不能写入目标客户端
        convert_account = dict(account, domain="www.codebuddy.cn")
        convert_session = wb_switch.build_client_auth_session(
            convert_account, base, platform="workbuddy", now_ms=now_ms)
        self.assertEqual(convert_session["auth"]["domain"], "www.workbuddy.cn")
        self.assertEqual(convert_session["domain"], "www.workbuddy.cn")

    def test_profiles_merges_same_profile_edition_and_plugin_filter(self) -> None:
        target = {
            "uid": "bob", "enterpriseId": "org", "type": "personal",
            "nickname": "Bob", "lastLogin": True, "pluginEnabled": True,
        }
        raw = {
            "accounts": [
                {"uid": "bob", "enterpriseId": "org", "type": "Personal", "nickname": "old",
                 "lastLogin": True, "pluginEnabled": True},
                {"uid": "bob", "enterpriseId": "org", "type": "team", "lastLogin": False,
                 "pluginEnabled": True},
                {"uid": "bob", "enterpriseId": "org", "type": "personal", "pluginEnabled": False},
                {"uid": "alice", "type": "personal", "pluginEnabled": True},
            ],
            "allAccounts": [
                {"uid": "bob", "enterpriseId": "org", "type": "personal", "nickname": "old"},
                {"uid": "bob", "enterpriseId": "org", "type": "team"},
            ],
        }
        accounts = wb_switch._profiles(raw, "accounts", target)
        self.assertEqual(len(accounts), 3)
        bob_personal = [r for r in accounts
                        if r.get("uid") == "bob" and r.get("type", "").lower() == "personal"]
        self.assertEqual(len(bob_personal), 1)
        self.assertEqual(bob_personal[0]["nickname"], "Bob")
        self.assertTrue(bob_personal[0]["lastLogin"])
        self.assertEqual(sum(1 for r in accounts if r.get("lastLogin") is True), 1)
        self.assertFalse(any(r.get("pluginEnabled") is False for r in accounts))
        all_accounts = wb_switch._profiles(raw, "allAccounts", target)
        self.assertEqual(len(all_accounts), 2)
        self.assertEqual(sum(1 for r in all_accounts if r.get("lastLogin") is True), 1)
        # 企业不同不能复用旧资料
        other_org = dict(target, enterpriseId="other")
        rows = wb_switch._profiles(raw, "accounts", other_org)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["enterpriseId"], "other")
        # 目标被禁用时不重新启用/追加
        disabled = dict(target, pluginEnabled=False)
        rows = wb_switch._profiles(raw, "accounts", disabled)
        self.assertEqual(len(rows), 3)
        self.assertFalse(any(r.get("nickname") == "Bob" for r in rows))
        self.assertFalse(any(r.get("uid") == "bob" and r.get("type") == "team"
                             and r.get("lastLogin") is True for r in rows))

    # ---------------- 切号写入 ----------------

    def test_switch_plaintext_writes_target_clears_marker_and_snapshots_source(self) -> None:
        source = self._plain_session("source-uid", "source-access", "source-refresh")
        self._write_auth(source)
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        self._save_imported("wb-target", "target-uid", name="Target", email="t@example.com",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        raw = _support.read_json(self.auth_path)
        self.assertEqual(raw["account"]["uid"], "target-uid")
        self.assertEqual(raw["account"]["nickname"], "Target")
        self.assertEqual(raw["auth"]["accessToken"], "target-access")
        self.assertEqual(raw["auth"]["refreshToken"], "target-refresh")
        self.assertEqual(raw["auth"]["domain"], "www.workbuddy.cn")
        self.assertEqual(raw["accounts"][0]["uid"], "target-uid")
        self.assertFalse(os.path.exists(self.auth_path + ".logged-out"))
        self.assertTrue(res.get("backup"))
        self.assertTrue(os.path.isdir(res["backup"]))
        self.assertEqual(wb._read_shared_auth_uid(self.auth_path, platform="workbuddy"),
                         "target-uid")
        # 登出标记场景不保存无有效登录的来源快照；原有来源文件备份仍在
        backup_file = os.path.join(res["backup"], os.path.basename(self.auth_path))
        self.assertEqual(_support.read_json(backup_file), source)

    def test_switch_plaintext_no_marker_snapshots_source_account(self) -> None:
        source = self._plain_session("source-uid", "source-access", "source-refresh")
        self._write_auth(source)
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        rows = self._imported_rows()
        snap = next((r for r in rows if r.get("uid") == "source-uid"), None)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["access_token"], "source-access")
        self.assertEqual(snap["refresh_token"], "source-refresh")
        self.assertEqual(snap["account_id"], "workbuddy_local_source-uid")
        self.assertEqual((snap.get("extra") or {}).get("source"), "local_snapshot")
        self.assertEqual(_support.read_json(self.auth_path)["account"]["uid"], "target-uid")

    def test_switch_is_noop_when_already_current(self) -> None:
        source = self._plain_session("same-uid", "same-access", "same-refresh")
        self._write_auth(source)
        before = self._read_bytes()
        self._save_imported("wb-same", "same-uid", access_token="same-access")
        res = wb_switch.switch_account("workbuddy", "workbuddy_local_same-uid",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        self.assertEqual(self._read_bytes(), before)

    def test_switch_records_last_used_and_last_switched(self) -> None:
        source = self._plain_session("used-uid", "used-access", "used-refresh")
        self._write_auth(source)
        self._save_imported("wb-used", "used-uid", access_token="used-access")
        res = wb_switch.switch_account("workbuddy", "workbuddy_local_used-uid",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        conn = store.connect()
        try:
            rec = store.account_recency(conn).get("workbuddy::workbuddy_local_used-uid") or {}
        finally:
            conn.close()
        self.assertGreater(int(rec.get("last_used") or 0), 0)
        self.assertGreater(int(rec.get("last_switched_at") or 0), 0)

    def test_switch_same_identity_with_newer_token_rewrites(self) -> None:
        source = self._plain_session("same-uid", "old-access", "old-refresh")
        self._write_auth(source)
        self._save_imported("wb-same", "same-uid", access_token="new-access",
                            refresh_token="new-refresh")
        res = wb_switch.switch_account("workbuddy", "workbuddy_local_same-uid",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        raw = _support.read_json(self.auth_path)
        self.assertEqual(raw["auth"]["accessToken"], "new-access")
        self.assertEqual(raw["auth"]["refreshToken"], "new-refresh")

    def test_switch_same_identity_with_newer_local_token_is_noop(self) -> None:
        source = self._plain_session("same-uid", "client-access", "client-refresh")
        source["auth"]["expiresAt"] = (self.future + 5000) * 1000
        source["auth"]["refreshExpiresAt"] = (self.future + 90000) * 1000
        self._write_auth(source)
        self._save_imported("wb-same", "same-uid", access_token="library-access",
                            refresh_token="library-refresh", expires_at=self.future)
        before = self._read_bytes()
        res = wb_switch.switch_account("workbuddy", "workbuddy_local_same-uid",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        self.assertEqual(self._read_bytes(), before)
        rows = self._imported_rows()
        same = next(r for r in rows if r.get("uid") == "same-uid")
        self.assertEqual(same["access_token"], "library-access")

    def test_switch_preserves_target_raw_session_fields(self) -> None:
        source = self._plain_session("source-uid", "source-access", "source-refresh")
        self._write_auth(source)
        raw_target = {
            "account": {
                "uid": "target-raw-uid", "nickname": "Target Raw", "type": "team",
                "pluginEnabled": True, "lastLogin": False, "customProfile": "keep-profile",
            },
            "auth": {
                "accessToken": "old-target-access", "refreshToken": "old-target-refresh",
                "tokenType": "Bearer", "domain": "www.workbuddy.cn",
                "expiresAt": self.future * 1000, "scope": "custom-scope",
                "sessionState": "target-session-state", "customGrant": "keep-grant",
            },
            "accounts": [{"uid": "target-raw-uid", "nickname": "Target Raw",
                          "type": "team", "lastLogin": False}],
            "allAccounts": [{"uid": "target-raw-uid", "nickname": "Target Raw",
                             "type": "team", "lastLogin": False}],
        }
        self._save_imported(
            "wb-target-raw", "target-raw-uid", name="Target Raw",
            access_token="new-target-access", refresh_token="new-target-refresh",
            profile_type="team",
            extra={"source": "json", "domain": "www.workbuddy.cn",
                   "enterprise_id": "", "enterprise_name": "", "profile_type": "team",
                   "auth_raw": raw_target, "profile_raw": raw_target["account"]},
        )
        res = wb_switch.switch_account("workbuddy", "wb-target-raw", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        raw = _support.read_json(self.auth_path)
        self.assertEqual(raw["auth"]["accessToken"], "new-target-access")
        self.assertEqual(raw["auth"]["refreshToken"], "new-target-refresh")
        self.assertEqual(raw["auth"]["scope"], "custom-scope")
        self.assertEqual(raw["auth"]["sessionState"], "target-session-state")
        self.assertEqual(raw["auth"]["customGrant"], "keep-grant")
        self.assertEqual(raw["account"]["customProfile"], "keep-profile")
        self.assertEqual(raw["accounts"][0]["lastLogin"], True)
        # 切换成功后原始会话快照回写到账号库，并同步为新令牌
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-raw-uid")
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["accessToken"], "new-target-access")
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["sessionState"], "target-session-state")

    def test_switch_refreshes_existing_imported_source_snapshot(self) -> None:
        source = self._plain_session("source-uid", "fresh-access", "fresh-refresh")
        self._write_auth(source)
        self._save_imported("wb-source-imp", "source-uid", name="Old Source",
                            access_token="stale-access", refresh_token="stale-refresh",
                            expires_at=self.future - 100)
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        rows = self._imported_rows()
        snap = next(r for r in rows if r.get("uid") == "source-uid")
        self.assertEqual(snap["account_id"], "wb-source-imp")
        self.assertEqual(snap["name"], "Old Source")
        self.assertEqual(snap["access_token"], "fresh-access")
        self.assertEqual(snap["refresh_token"], "fresh-refresh")
        self.assertEqual(snap["expires_at"], self.future)
        self.assertEqual(snap["extra"]["auth_raw"]["auth"]["accessToken"], "fresh-access")
        self.assertEqual(snap["extra"]["profile_raw"]["uid"], "source-uid")

    def test_snapshot_does_not_overwrite_other_enterprise_same_uid(self) -> None:
        source = self._plain_session("shared-uid", "org-a-access", "org-a-refresh",
                                     enterprise="org-a")
        self._write_auth(source)
        self._save_imported("wb-shared", "shared-uid", access_token="org-b-access",
                            refresh_token="org-b-refresh", enterprise_id="org-b",
                            enterprise_name="Org B", name="Org B")
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        row = next(r for r in self._imported_rows() if r.get("uid") == "shared-uid")
        self.assertEqual(row["access_token"], "org-b-access")
        self.assertEqual(row["refresh_token"], "org-b-refresh")
        self.assertEqual((row.get("extra") or {}).get("enterprise_id"), "org-b")

    def test_switch_same_uid_other_enterprise_is_not_already_current(self) -> None:
        source = self._plain_session("shared-uid", "org-a-access", "org-a-refresh",
                                     enterprise="org-a")
        self._write_auth(source)
        target = {
            "id": "wb-org-b", "uid": "shared-uid", "name": "Org B",
            "access_token": "org-b-access", "refresh_token": "org-b-refresh",
            "expires_at": self.future, "enterprise_id": "org-b",
            "enterprise_name": "Org B", "profile_type": "team",
        }
        with mock.patch.object(wb, "find_account", return_value=target), \
                mock.patch.object(wb, "_ensure_token", lambda *a, **k: None):
            res = wb_switch.switch_account("workbuddy", "wb-org-b",
                                           launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        raw = _support.read_json(self.auth_path)
        self.assertEqual(raw["account"]["enterpriseId"], "org-b")
        self.assertEqual(raw["auth"]["accessToken"], "org-b-access")

        # 同企业租户才判定为当前账号
        self._write_auth(self._plain_session(
            "shared-uid", "org-b-access", "org-b-refresh", enterprise="org-b"))
        before = self._read_bytes()
        with mock.patch.object(wb, "find_account", return_value=target), \
                mock.patch.object(wb, "_ensure_token", lambda *a, **k: None):
            res2 = wb_switch.switch_account("workbuddy", "wb-org-b",
                                            launch=False, stop_client=False)
        self.assertTrue(res2.get("ok"), res2)
        self.assertTrue(res2.get("already_current"))
        self.assertEqual(self._read_bytes(), before)

    def test_switch_rewrites_same_account_when_logged_out_marker(self) -> None:
        source = self._plain_session("same-uid", "old-access", "old-refresh")
        self._write_auth(source)
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        self._save_imported("wb-same", "same-uid", access_token="new-access",
                            refresh_token="new-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-same", launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        self.assertEqual(_support.read_json(self.auth_path)["auth"]["accessToken"], "new-access")
        self.assertFalse(os.path.exists(self.auth_path + ".logged-out"))

    def test_switch_encrypted_roundtrip_and_preserves_root_template(self) -> None:
        plain = self._plain_session("source-uid", "source-access", "source-refresh",
                                    name="Source Name")
        plain["accessToken"] = "source-uid+source-access"
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            template = {"accessToken": _sealed_value("source-uid+source-access", self.key)}
            encoded = wb_desktop_crypto.encode_session(plain, template=template)
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(encoded["accessToken"]))
            self._write_auth(encoded)
        self._save_imported("wb-target", "target-uid", name="Target Encrypted",
                            email="target@example.com", access_token="target-access",
                            refresh_token="target-refresh")
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            res = wb_switch.switch_account("workbuddy", "wb-target", launch=False, stop_client=False)
            self.assertTrue(res.get("ok"), res)
            raw = _support.read_json(self.auth_path)
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(raw))
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(raw["accessToken"]))
            text = self._read_text()
            self.assertNotIn("target-access", text)
            self.assertNotIn("Target Encrypted", text)
            decoded = wb_desktop_crypto.decode_session(raw, international=False)
            self.assertEqual(decoded["account"]["uid"], "target-uid")
            self.assertEqual(decoded["account"]["nickname"], "Target Encrypted")
            self.assertEqual(decoded["auth"]["accessToken"], "target-access")
            self.assertEqual(decoded["auth"]["refreshToken"], "target-refresh")
            self.assertEqual(decoded["accessToken"], "target-uid+target-access")
            self.assertNotIn("sessionState", decoded)
            self.assertNotIn("sessionState", decoded["auth"])
            self.assertEqual(decoded["accounts"][0]["uid"], "target-uid")
            self.assertEqual(decoded["allAccounts"][0]["uid"], "target-uid")

    def test_switch_encrypted_template_without_existing_client_file(self) -> None:
        plain = self._plain_session("target-uid", "target-access", "target-refresh",
                                    name="Target Name")
        plain["accessToken"] = "target-uid+target-access"
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            encrypted_auth = wb_desktop_crypto.encode_session(
                plain, template={"accessToken": _sealed_value("target-uid+target-access", self.key)})
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(encrypted_auth["accessToken"]))
        target = {
            "id": "wb-enc", "uid": "target-uid", "name": "Target Name",
            "access_token": "target-access", "refresh_token": "target-refresh",
            "expires_at": self.future, "enterprise_id": "",
            "auth_raw": encrypted_auth,
            "profile_raw": encrypted_auth.get("account"),
        }
        with mock.patch.object(wb, "find_account", return_value=target), \
                mock.patch.object(wb, "_ensure_token", lambda *a, **k: None):
            with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
                res = wb_switch.switch_account("workbuddy", "wb-enc",
                                               launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        # 没有实例登录文件时会写入共享登录文件
        auth_path = wb_switch._auth_path("workbuddy")
        self.assertNotEqual(auth_path, self.auth_path)
        raw = _support.read_json(auth_path)
        self.assertTrue(wb_desktop_crypto.has_encrypted_marker(raw))
        self.assertTrue(wb_desktop_crypto.has_encrypted_marker(raw["accessToken"]))
        text = self._read_text(auth_path)
        self.assertNotIn("target-access", text)
        self.assertNotIn("Target Name", text)
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            decoded = wb_desktop_crypto.decode_session(raw, international=False)
        self.assertEqual(decoded["accessToken"], "target-uid+target-access")
        self.assertEqual(decoded["auth"]["accessToken"], "target-access")
        self.assertEqual(decoded["account"]["uid"], "target-uid")

    def test_switch_workbuddy_ai_encrypted_edition(self) -> None:
        plain = self._plain_session("ai-source", "ai-source-access", "ai-source-refresh",
                                    platform="workbuddy_ai", name="AI Source")
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            encoded = wb_desktop_crypto.encode_for_edition(plain, True)
            self._write_auth(encoded, path=self.ai_auth_path)
        self._save_imported("wba-target", "ai-target", platform="workbuddy_ai",
                            name="AI Target", access_token="ai-target-access",
                            refresh_token="ai-target-refresh")
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            res = wb_switch.switch_account("workbuddy_ai", "wba-target",
                                           launch=False, stop_client=False)
            self.assertTrue(res.get("ok"), res)
            raw = _support.read_json(self.ai_auth_path)
            self.assertTrue(wb_desktop_crypto.has_encrypted_marker(raw))
            self.assertNotIn("accessToken", raw)
            decoded = wb_desktop_crypto.decode_session(raw, international=True)
            self.assertEqual(decoded["account"]["uid"], "ai-target")
            self.assertEqual(decoded["auth"]["accessToken"], "ai-target-access")
            self.assertEqual(decoded["auth"]["domain"], "www.workbuddy.ai")
            self.assertNotIn("accessToken", decoded)
            self.assertEqual(decoded["accounts"][0]["uid"], "ai-target")

    def test_switch_rejects_unknown_encrypted_field(self) -> None:
        source = self._plain_session("source-uid", "source-access", "source-refresh")
        source["account"]["secretExtra"] = _sealed_value("hidden", self.key)
        self._write_auth(source)
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=self.key):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("加密字段", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    # ---------------- 凭据校验 / 续期 ----------------

    def test_switch_refreshes_expired_target_token(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="old-access", refresh_token="old-refresh",
                            expires_at=self.now - 100)
        new_tok = {
            "access_token": "refreshed-access", "refresh_token": "refreshed-refresh",
            "expires_at": self.future, "refresh_expires_at": self.future + 86400,
            "token_type": "Bearer", "domain": "www.workbuddy.cn",
        }
        with mock.patch.object(wb, "_refresh_token", return_value=new_tok) as refresh:
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(refresh.called)
        raw = _support.read_json(self.auth_path)
        self.assertEqual(raw["auth"]["accessToken"], "refreshed-access")
        self.assertEqual(raw["auth"]["refreshToken"], "refreshed-refresh")
        row = next(r for r in self._imported_rows() if r["uid"] == "target-uid")
        self.assertEqual(row["access_token"], "refreshed-access")

    def test_switch_rejects_revoked_or_missing_target_credentials(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="old-access",
                            refresh_token="old-refresh", expires_at=self.now - 100)
        before = self._read_bytes()

        def fake_refresh(platform, acc):
            acc["_wb_refresh_failure"] = {"kind": "auth", "message": "HTTP 401 revoked"}
            return None

        with mock.patch.object(wb, "_refresh_token", side_effect=fake_refresh):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("失效", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

        self._save_imported("wb-empty", "empty-uid", access_token="", refresh_token="rt-empty",
                            expires_at=0)
        with mock.patch.object(wb, "_refresh_token", return_value=None):
            res = wb_switch.switch_account("workbuddy", "wb-empty",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("access_token", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    # ---------------- 会话同步 ----------------

    def _make_sessions_db(self, uid: str = "source-uid") -> str:
        db_path = os.path.join(self.cfg_dir, "workbuddy.db")
        os.makedirs(self.cfg_dir, exist_ok=True)
        con = sqlite3.connect(db_path)
        try:
            con.executescript(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, transport TEXT, "
                "deleted_at INTEGER, space_id TEXT);"
                f"INSERT INTO sessions VALUES ('s1', '{uid}', 'local', -1, NULL);"
                "INSERT INTO sessions VALUES ('s2', 'other-old', 'cloud', -1, NULL);"
            )
            con.commit()
        finally:
            con.close()
        return db_path

    def test_switch_migrates_local_sessions_to_target(self) -> None:
        db_path = self._make_sessions_db()
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue((res.get("session_sync") or {}).get("moved_total", 0) >= 1)
        with closing(sqlite3.connect(db_path)) as con:
            rows = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(rows["s1"], "target-uid")
        self.assertEqual(rows["s2"], "other-old")
        meta = wb_session_sync._sync_meta_load()
        self.assertEqual(meta["platforms"]["workbuddy"]["last_uid"], "target-uid")

    def test_switch_respects_session_sync_disabled(self) -> None:
        db_path = self._make_sessions_db()
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        wb_session_sync.set_sync_config(False)
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        with closing(sqlite3.connect(db_path)) as con:
            owner = con.execute("SELECT user_id FROM sessions WHERE id='s1'").fetchone()[0]
        self.assertEqual(owner, "source-uid")
        self.assertEqual(_support.read_json(self.auth_path)["account"]["uid"], "target-uid")

    def test_switch_aborts_when_session_sync_fails(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        with mock.patch.object(wb_session_sync, "sync_workbuddy_sessions",
                               return_value={"ok": False, "error": "db locked"}):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("db locked", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)
        self.assertTrue(os.path.exists(self.auth_path + ".logged-out"))

    def test_switch_migrates_card_metadata_quota_and_history(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        # 来源账号也有库内 ID（例如互转账号），切走后应从当前 local ID 恢复为该库内 ID
        self._save_imported("wb-source-imp", "source-uid", name="Source",
                            access_token="source-access", refresh_token="source-refresh")
        conn = store.connect()
        try:
            store.save_accounts(conn, "workbuddy", [
                {"id": "wb-target", "name": "Target", "plan": "免费版", "tags": []},
                {"id": "workbuddy_local_source-uid", "name": "Source", "plan": "免费版", "tags": []},
            ], {
                "wb-target": {"status": "available", "remaining": 42, "total": 100},
                "workbuddy_local_source-uid": {"status": "available", "remaining": 7, "total": 100},
            })
            store.set_account_meta(conn, "workbuddy", "wb-target", "Target Alias", "tag-t")
            store.set_account_meta(conn, "workbuddy", "workbuddy_local_source-uid", "Source Alias", "tag-s")
            store.set_ro_checkin_state(conn, "workbuddy", "wb-target",
                                       time.strftime("%Y-%m-%d"), "success", 5, "ok")
            store.log_checkin(conn, "workbuddy", "wb-target", "Target", "success", "ok", 5)
        finally:
            conn.close()
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        conn = store.connect()
        try:
            meta = store.account_meta(conn)
            target_new = "workbuddy_local_target-uid"
            target_meta = meta.get(f"workbuddy::{target_new}") or {}
            self.assertEqual(target_meta.get("alias"), "Target Alias")
            self.assertEqual(target_meta.get("tag"), "tag-t")
            self.assertEqual(target_meta.get("tags"), ["tag-t"])
            source_meta = meta.get("workbuddy::wb-source-imp") or {}
            self.assertEqual(source_meta.get("alias"), "Source Alias")
            self.assertEqual(source_meta.get("tag"), "tag-s")
            self.assertEqual(source_meta.get("tags"), ["tag-s"])
            rows = {r["account_id"]: r for r in (store.load_accounts(conn).get("workbuddy") or [])}
            self.assertEqual((rows.get(target_new) or {}).get("quota", {}).get("remaining"), 42)
            self.assertEqual((rows.get("wb-source-imp") or {}).get("quota", {}).get("remaining"), 7)
            self.assertTrue((store.ro_checkin_state(conn).get(f"workbuddy::{target_new}") or {}).get("status"))
            logs = store.account_checkin_logs(conn, target_new)
            self.assertTrue(logs)
        finally:
            conn.close()

    # ---------------- 回滚 / 并发 / 进程 ----------------

    def test_switch_rolls_back_when_post_write_verify_fails(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        real_verify = wb_switch._verify_session_object
        calls = {"n": 0}

        def flaky_verify(obj, account, platform):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise wb_switch.SwitchError("校验失败")
            return real_verify(obj, account, platform)

        with mock.patch.object(wb_switch, "_verify_session_object", side_effect=flaky_verify):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("校验失败", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)
        self.assertTrue(os.path.exists(self.auth_path + ".logged-out"))

    def test_switch_handles_concurrent_auth_file_change(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()

        def mutate_auth(*args, **kwargs):
            with open(self.auth_path, "wb") as fh:
                fh.write(b'{"changed": true}')

        with mock.patch.object(wb_switch, "_backup_switch", side_effect=mutate_auth):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("修改", res.get("error") or "")
        # 并发修改的文件不被覆盖（回滚只恢复我们写入的内容）
        self.assertEqual(self._read_bytes(), b'{"changed": true}')
        self.assertNotEqual(before, b'{"changed": true}')

    def test_switch_rolls_back_when_session_sync_raises(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        with mock.patch.object(wb_session_sync, "sync_after_switch",
                               side_effect=RuntimeError("sync exploded")):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("sync exploded", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    def test_switch_does_not_migrate_sessions_when_login_write_conflicts(self) -> None:
        db_path = self._make_sessions_db()
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")

        def mutate(*args, **kwargs):
            with open(self.auth_path, "wb") as fh:
                fh.write(b'{"changed": true}')

        with mock.patch.object(wb_switch, "_backup_switch", side_effect=mutate), \
                mock.patch.object(wb_session_sync, "sync_workbuddy_sessions") as sync:
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        sync.assert_not_called()
        with closing(sqlite3.connect(db_path)) as con:
            owner = con.execute("SELECT user_id FROM sessions WHERE id='s1'").fetchone()[0]
        self.assertEqual(owner, "source-uid")

    def test_switch_aborts_when_backup_fails(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        with mock.patch.object(wb_switch, "_backup_switch",
                               side_effect=wb_switch.SwitchError("备份失败")):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("备份失败", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    def test_switch_reports_write_failure_without_raising(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        before = self._read_bytes()
        real_write = wb_switch._atomic_write_private

        def flaky_write(path, data):
            if path == self.auth_path:
                raise OSError("disk full")
            return real_write(path, data)

        with mock.patch.object(wb_switch, "_atomic_write_private", side_effect=flaky_write):
            res = wb_switch.switch_account("workbuddy", "wb-target",
                                           launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("写入登录信息失败", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)
        self.assertTrue(res.get("backup"))

    def test_switch_stop_and_launch_client(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access")
        with mock.patch.object(wb_switch, "_resolve_app_path", return_value="/fake/WorkBuddy.app"), \
                mock.patch.object(wb_switch, "_stop_client", return_value=True) as stop, \
                mock.patch.object(wb_switch, "_launch_client", return_value=(True, "")) as launch:
            res = wb_switch.switch_account("workbuddy", "wb-target")
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("stopped"))
        self.assertTrue(res.get("launched"))
        self.assertTrue(stop.called)
        self.assertTrue(launch.called)
        self.assertIn("重启客户端", res.get("message") or "")

    def test_switch_relaunches_old_client_when_aborted_after_stop(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", access_token="target-access")
        with mock.patch.object(wb_switch, "_resolve_app_path", return_value="/fake/WorkBuddy.app"), \
                mock.patch.object(wb_switch, "_stop_client", return_value=True), \
                mock.patch.object(wb_switch, "_launch_client") as launch, \
                mock.patch.object(wb_switch, "_verify_session_object",
                                  side_effect=wb_switch.SwitchError("boom")), \
                mock.patch.object(wb_switch.apps, "_open_external") as open_ext:
            res = wb_switch.switch_account("workbuddy", "wb-target")
        self.assertFalse(res.get("ok"))
        self.assertTrue(open_ext.called)
        open_ext.assert_called_with("/fake/WorkBuddy.app", as_app=True)
        launch.assert_not_called()

    def test_switch_rejects_unsupported_platform_and_concurrent_call(self) -> None:
        res = wb_switch.switch_account("codebuddy_cn", "x")
        self.assertFalse(res.get("ok"))
        self.assertIn("WorkBuddy Code", res.get("error") or "")
        wb_switch._SWITCH_LOCK.acquire()
        try:
            res = wb_switch.switch_account("workbuddy", "x")
        finally:
            wb_switch._SWITCH_LOCK.release()
        self.assertFalse(res.get("ok"))
        self.assertIn("正在切换", res.get("error") or "")

    def test_unknown_encrypted_paths_detection(self) -> None:
        raw = {
            "account": {"uid": "u1", "nickname": _sealed_value("n", self.key),
                        "secretExtra": _sealed_value("s", self.key)},
            "auth": {"accessToken": _sealed_value("t", self.key)},
        }
        bad = wb_switch._unknown_encrypted_paths(raw, "workbuddy")
        self.assertEqual(bad, ["account.secretExtra"])

    # ---------------- Cookpit 对齐：掉线来源 / reauth / 续期回写 ----------------

    def test_switch_uses_backup_identity_after_logout_without_main_file(self) -> None:
        backup = self.auth_path + ".bak"
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"),
                         path=backup)
        os.makedirs(os.path.dirname(self.auth_path), exist_ok=True)
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        db_path = self._make_sessions_db("source-uid")
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue((res.get("session_sync") or {}).get("moved_total", 0) >= 1, res)
        with closing(sqlite3.connect(db_path)) as con:
            rows = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(rows["s1"], "target-uid")
        self.assertEqual(_support.read_json(self.auth_path)["account"]["uid"], "target-uid")

    def test_switch_prefers_remembered_identity_over_stale_backup(self) -> None:
        a = self._plain_session("uid-a", "tok-a", "ref-a")
        self._write_auth(a)
        backup = self.auth_path + ".bak"
        self._write_auth(a, path=backup)
        self._save_imported("wb-b", "uid-b", name="B",
                            access_token="tok-b", refresh_token="ref-b")
        res1 = wb_switch.switch_account("workbuddy", "wb-b",
                                        launch=False, stop_client=False)
        self.assertTrue(res1.get("ok"), res1)
        # 第一次切号后记录的身份是 B，而 .info.bak 仍是切号前 A 的旧备份。
        os.remove(self.auth_path)
        with open(self.auth_path + ".logged-out", "w", encoding="utf-8") as fh:
            fh.write("logged out")
        db_path = os.path.join(self.cfg_dir, "workbuddy.db")
        os.makedirs(self.cfg_dir, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as con:
            con.executescript(
                "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, user_id TEXT, "
                "transport TEXT, deleted_at INTEGER, space_id TEXT);"
                "DELETE FROM sessions;"
                "INSERT INTO sessions VALUES ('a1', 'uid-a', 'local', -1, NULL);"
                "INSERT INTO sessions VALUES ('b1', 'uid-b', 'local', -1, NULL);"
            )
            con.commit()
        self._save_imported("wb-c", "uid-c", name="C",
                            access_token="tok-c", refresh_token="ref-c")
        res2 = wb_switch.switch_account("workbuddy", "wb-c",
                                        launch=False, stop_client=False)
        self.assertTrue(res2.get("ok"), res2)
        sync = res2.get("session_sync") or {}
        self.assertEqual(sync.get("from"), ["uid-b"])
        with closing(sqlite3.connect(db_path)) as con:
            rows = dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
        self.assertEqual(rows["a1"], "uid-a")
        self.assertEqual(rows["b1"], "uid-c")

    def test_switch_binds_default_instance_and_instance_switch_is_isolated(self) -> None:
        from wooldash import instances
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        settings = instances.list_instances("workbuddy")["defaultSettings"]
        self.assertEqual(settings.get("bindAccountId"), "wb-target")
        self.assertFalse(settings.get("followLocalAccount"))

        # 带实例目录的切号（多实例绑定）不应改写默认实例的绑定账号
        self._save_imported("wb-other", "other-uid", name="Other",
                            access_token="other-access", refresh_token="other-refresh")
        inst_dir = os.path.join(self.home, "wb-inst")
        os.makedirs(inst_dir, exist_ok=True)
        res2 = wb_switch.switch_account("workbuddy", "wb-other",
                                        launch=False, stop_client=False,
                                        config_dir=inst_dir, sync_sessions=False)
        self.assertTrue(res2.get("ok"), res2)
        settings2 = instances.list_instances("workbuddy")["defaultSettings"]
        self.assertEqual(settings2.get("bindAccountId"), "wb-target")

    def test_switch_workbuddy_ai_prefers_target_raw_session_layout(self) -> None:
        source = self._plain_session("ai-source", "src-acc", "src-ref",
                                     platform="workbuddy_ai")
        source["sourceRootField"] = "source"
        self._write_auth(source, path=self.ai_auth_path)
        target_raw = {
            "auth": {"accessToken": "old-acc", "refreshToken": "old-ref",
                     "scope": "ai-scope", "customGrant": "keep-grant"},
            "account": {"uid": "ai-target", "nickname": "Target AI", "type": "personal",
                        "pluginEnabled": True, "lastLogin": False},
            "accounts": [{"uid": "ai-target", "type": "personal", "pluginEnabled": True}],
            "allAccounts": [{"uid": "ai-target", "type": "personal"}],
            "targetRootField": "keep",
        }
        self._save_imported(
            "wba-target", "ai-target", platform="workbuddy_ai", name="Target AI",
            access_token="ai-acc", refresh_token="ai-ref",
            extra={"source": "json", "domain": "www.workbuddy.ai",
                   "enterprise_id": "", "enterprise_name": "",
                   "auth_raw": target_raw, "profile_raw": target_raw["account"]},
        )
        res = wb_switch.switch_account("workbuddy_ai", "wba-target",
                                       launch=False, stop_client=False)
        self.assertTrue(res.get("ok"), res)
        raw = _support.read_json(self.ai_auth_path)
        self.assertEqual(raw.get("targetRootField"), "keep")
        self.assertNotIn("sourceRootField", raw)
        self.assertEqual(raw["auth"]["accessToken"], "ai-acc")
        self.assertEqual(raw["auth"]["scope"], "ai-scope")
        self.assertEqual(raw["auth"]["customGrant"], "keep-grant")
        self.assertEqual(raw["account"]["uid"], "ai-target")

    def test_switch_blocks_account_marked_reauth_required(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="target-access", refresh_token="target-refresh")
        conn = store.connect()
        try:
            store.update_imported_extra(
                conn, "workbuddy",
                {"reauth_required": True, "quota_error": "WORKBUDDY_REAUTH_REQUIRED"},
                dedupe_key="target-uid", account_id="wb-target")
        finally:
            conn.close()
        wb.clear_cache("workbuddy")
        before = self._read_bytes()
        res = wb_switch.switch_account("workbuddy", "wb-target",
                                       launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("失效", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    def test_refresh_failure_marks_reauth_and_success_clears(self) -> None:
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="old-access", refresh_token="old-refresh",
                            expires_at=self.now - 100)
        acc = wb.find_account("workbuddy", "wb-target")
        self.assertIsNotNone(acc)

        def fake_fail(platform, a):
            a["_wb_refresh_failure"] = {"kind": "auth", "message": "HTTP 401 revoked"}
            return None

        with mock.patch.object(wb, "_refresh_token", side_effect=fake_fail):
            wb._ensure_token("workbuddy", acc)
        self.assertEqual(acc.get("quota_error"), "WORKBUDDY_REAUTH_REQUIRED")
        wb.clear_cache("workbuddy")
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        self.assertTrue((row.get("extra") or {}).get("reauth_required"))
        self.assertEqual((row.get("extra") or {}).get("quota_error"), "WORKBUDDY_REAUTH_REQUIRED")
        acc2 = wb.find_account("workbuddy", "wb-target")
        self.assertEqual(acc2.get("quota_error"), "WORKBUDDY_REAUTH_REQUIRED")

        new_tok = {
            "access_token": "fresh-access", "refresh_token": "fresh-refresh",
            "expires_at": self.future, "refresh_expires_at": self.future + 86400,
            "token_type": "Bearer", "domain": "www.workbuddy.cn",
        }
        with mock.patch.object(wb, "_refresh_token", return_value=new_tok):
            wb._ensure_token("workbuddy", acc2)
        self.assertEqual(acc2.get("access_token"), "fresh-access")
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        extra = row.get("extra") or {}
        self.assertFalse(extra.get("reauth_required"))
        self.assertFalse(extra.get("quota_error"))

    def test_successful_quota_query_clears_reauth_required(self) -> None:
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="good-access", refresh_token="good-refresh")
        conn = store.connect()
        try:
            store.update_imported_extra(
                conn, "workbuddy",
                {"reauth_required": True, "quota_error": "WORKBUDDY_REAUTH_REQUIRED"},
                dedupe_key="target-uid", account_id="wb-target")
        finally:
            conn.close()
        wb.clear_cache("workbuddy")
        acc = wb.find_account("workbuddy", "wb-target")
        self.assertEqual(acc.get("quota_error"), "WORKBUDDY_REAUTH_REQUIRED")
        with mock.patch.object(wb, "_raw_post", return_value=(200, {"code": 0, "data": {}})):
            code, _body = wb._post(acc, "workbuddy", "/v2/billing/meter/get-user-resource")
        self.assertEqual(code, 200)
        self.assertEqual(acc.get("quota_error") or "", "")
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        extra = row.get("extra") or {}
        self.assertFalse(extra.get("reauth_required"))
        self.assertFalse(extra.get("quota_error"))

    def test_refresh_account_token_rotates_imported_credentials(self) -> None:
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="old-access", refresh_token="old-refresh")
        new_tok = {
            "access_token": "fresh-access", "refresh_token": "fresh-refresh",
            "expires_at": self.future + 100, "refresh_expires_at": self.future + 86400,
            "token_type": "Bearer", "domain": "www.workbuddy.cn",
        }
        responses = [(401, {"code": 401, "message": "unauthorized"}),
                     (200, {"code": 0, "data": {}})]
        with mock.patch.object(wb, "_raw_post", side_effect=responses), \
                mock.patch.object(wb, "_refresh_token", return_value=new_tok) as refresh:
            res = wb.refresh_account_token("workbuddy", "wb-target")
        refresh.assert_called_once()
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("refreshed"))
        self.assertEqual(res.get("message"), "登录凭据已刷新")
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        self.assertEqual(row.get("access_token"), "fresh-access")

    def test_refresh_account_token_keeps_valid_credentials_without_rotation(self) -> None:
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="good-access", refresh_token="good-refresh")
        with mock.patch.object(wb, "_raw_post", return_value=(200, {"code": 0, "data": {}})), \
                mock.patch.object(wb, "_refresh_token") as refresh:
            res = wb.refresh_account_token("workbuddy", "wb-target")
        refresh.assert_not_called()
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("refreshed"))
        self.assertEqual(res.get("message"), "登录凭据有效")
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        self.assertEqual(row.get("access_token"), "good-access")
        self.assertEqual(row.get("refresh_token"), "good-refresh")

    def test_refresh_account_token_recovers_reauth_when_credentials_still_valid(self) -> None:
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="good-access", refresh_token="good-refresh")
        conn = store.connect()
        try:
            store.update_imported_extra(
                conn, "workbuddy",
                {"reauth_required": True, "quota_error": "WORKBUDDY_REAUTH_REQUIRED"},
                dedupe_key="target-uid", account_id="wb-target")
        finally:
            conn.close()
        wb.clear_cache("workbuddy")
        with mock.patch.object(wb, "_raw_post", return_value=(200, {"code": 0, "data": {}})):
            res = wb.refresh_account_token("workbuddy", "wb-target")
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("recovered"))
        row = next(r for r in self._imported_rows() if r.get("uid") == "target-uid")
        self.assertFalse((row.get("extra") or {}).get("reauth_required"))

    def test_refresh_syncs_new_tokens_to_desktop_and_raw_session(self) -> None:
        session = self._plain_session("same-uid", "old-access", "old-refresh")
        session["auth"]["expiresAt"] = (self.now - 100) * 1000
        session["auth"]["scope"] = "custom-scope"
        self._write_auth(session)
        raw = copy.deepcopy(session)
        self._save_imported(
            "wb-same", "same-uid", name="Same",
            access_token="old-access", refresh_token="old-refresh",
            expires_at=self.now - 100,
            extra={"source": "json", "domain": "www.workbuddy.cn", "auth_raw": raw},
        )
        acc = next(a for a in wb._imported("workbuddy") if a.get("uid") == "same-uid")
        new_tok = {
            "access_token": "new-access", "refresh_token": "new-refresh",
            "expires_at": self.future, "refresh_expires_at": self.future + 86400,
            "token_type": "Bearer", "domain": "www.workbuddy.cn",
            "last_refresh_time": self.now,
        }
        with mock.patch.object(wb, "_refresh_token", return_value=new_tok):
            changed = wb._ensure_token("workbuddy", acc)
        self.assertTrue(changed)
        # 原始会话快照随刷新令牌一起更新，保留自定义授权字段。
        self.assertEqual(acc["auth_raw"]["auth"]["accessToken"], "new-access")
        self.assertEqual(acc["auth_raw"]["auth"]["refreshToken"], "new-refresh")
        self.assertEqual(acc["auth_raw"]["auth"]["scope"], "custom-scope")
        self.assertEqual(acc["auth_raw"]["auth"]["expiresAt"], self.future * 1000)
        self.assertGreater(int(acc["auth_raw"]["auth"].get("lastRefreshTime") or 0), 0)
        # 客户端登录文件仍使用旧凭据时，回写新的登录态避免客户端继续持有失效 refresh_token。
        raw_file = _support.read_json(self.auth_path)
        self.assertEqual(raw_file["auth"]["accessToken"], "new-access")
        self.assertEqual(raw_file["auth"]["refreshToken"], "new-refresh")
        self.assertEqual(raw_file["auth"]["scope"], "custom-scope")
        self.assertEqual(raw_file["account"]["uid"], "same-uid")
        row = next(r for r in self._imported_rows() if r.get("uid") == "same-uid")
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["accessToken"], "new-access")
        self.assertEqual(row["extra"]["auth_raw"]["auth"]["refreshExpiresAt"],
                         (self.future + 86400) * 1000)
        wb.clear_cache("workbuddy")

    def test_refresh_rotated_token_drops_stale_refresh_expiry(self) -> None:
        raw = {
            "account": {"uid": "u-rot"},
            "auth": {"accessToken": "a0", "refreshToken": "r0",
                     "refreshExpiresAt": 1, "refreshExpiresIn": 1},
        }
        self._save_imported("wb-rot", "u-rot", access_token="a0", refresh_token="r0",
                            refresh_expires_at=self.future + 86400)
        conn = store.connect()
        try:
            store.update_imported_extra(conn, "workbuddy", {"auth_raw": raw},
                                        dedupe_key="u-rot", account_id="wb-rot")
            store.update_imported_token(
                conn, "workbuddy",
                {"access_token": "a1", "refresh_token": "r1", "expires_at": self.future,
                 "refresh_expires_at": 0},
                dedupe_key="u-rot", account_id="wb-rot")
            row = next(r for r in store.imported_accounts(conn, "workbuddy")
                       if r.get("uid") == "u-rot")
        finally:
            conn.close()
        auth = row["extra"]["auth_raw"]["auth"]
        self.assertEqual(auth["accessToken"], "a1")
        self.assertEqual(auth["refreshToken"], "r1")
        self.assertNotIn("refreshExpiresAt", auth)
        self.assertNotIn("refreshExpiresIn", auth)

    def test_cross_process_lock_blocks_concurrent_switch(self) -> None:
        with wb_switch._cross_process_switch_lock("workbuddy"):
            with mock.patch.object(wb_switch, "_SWITCH_FILE_LOCK_TIMEOUT", 0.05):
                res = wb_switch.switch_account(
                    "workbuddy", "any-account", launch=False, stop_client=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("占用", res.get("error") or "")

    def test_precommit_recheck_rebuilds_with_latest_target_credentials(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="token-v1", refresh_token="ref-v1")
        first = wb.find_account("workbuddy", "wb-target", force=True)
        latest = copy.deepcopy(first)
        latest["access_token"] = "token-v2"
        latest["refresh_token"] = "ref-v2"
        latest["expires_at"] = self.future + 100
        calls = {"find": 0}

        def fake_find(platform, account_id, force=True):
            calls["find"] += 1
            return latest if calls["find"] > 1 else first

        ensured: list[dict] = []
        with mock.patch.object(wb, "find_account", side_effect=fake_find), \
                mock.patch.object(wb, "_ensure_token",
                                  side_effect=lambda _p, acc: ensured.append(dict(acc)) or True):
            res = wb_switch.switch_account(
                "workbuddy", "wb-target", launch=False, stop_client=False,
                sync_sessions=False)
        self.assertTrue(res.get("ok"), res)
        written = _support.read_json(self.auth_path)
        self.assertEqual(written["auth"]["accessToken"], "token-v2")
        self.assertEqual(written["auth"]["refreshToken"], "ref-v2")
        self.assertTrue(any(acc.get("access_token") == "token-v2" for acc in ensured))

    def test_precommit_recheck_aborts_when_target_identity_changed(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target")
        original = wb.find_account("workbuddy", "wb-target", force=True)
        changed = copy.deepcopy(original)
        changed["uid"] = "different-uid"
        changed["dedupe_key"] = "different-uid"
        calls = {"find": 0}

        def fake_find(platform, account_id, force=True):
            calls["find"] += 1
            return changed if calls["find"] > 1 else original

        before = self._read_bytes()
        with mock.patch.object(wb, "find_account", side_effect=fake_find), \
                mock.patch.object(wb, "_ensure_token", return_value=True):
            res = wb_switch.switch_account(
                "workbuddy", "wb-target", launch=False, stop_client=False,
                sync_sessions=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("身份", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)

    def test_precommit_recheck_aborts_when_target_becomes_reauth_required(self) -> None:
        self._write_auth(self._plain_session("source-uid", "source-access", "source-refresh"))
        self._save_imported("wb-target", "target-uid", name="Target",
                            access_token="token-v1", refresh_token="ref-v1")
        original = wb.find_account("workbuddy", "wb-target", force=True)
        changed = copy.deepcopy(original)
        changed["cockpit_status"] = "reauth_required"
        changed["quota_error"] = wb.REAUTH_REQUIRED
        calls = {"find": 0}

        def fake_find(platform, account_id, force=True):
            calls["find"] += 1
            return changed if calls["find"] > 1 else original

        before = self._read_bytes()
        with mock.patch.object(wb, "find_account", side_effect=fake_find), \
                mock.patch.object(wb, "_ensure_token", return_value=True):
            res = wb_switch.switch_account(
                "workbuddy", "wb-target", launch=False, stop_client=False,
                sync_sessions=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("失效", res.get("error") or "")
        self.assertEqual(self._read_bytes(), before)


class WorkBuddySwitchApiTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        server.rotate_session_token()
        self.token = server.session_token()
        self.httpd = server._LocalHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.host = f"127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def _req(self, method: str, path: str, body: dict | None = None, auth: bool = True):
        headers = {"Host": self.host}
        if auth:
            headers["X-Token"] = self.token
        data = None
        if body is not None:
            headers.update({
                "Content-Type": "application/json",
                "Origin": f"http://{self.host}",
                "Sec-Fetch-Site": "same-origin",
            })
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_wb_switch_route_auth_validation_and_response(self) -> None:
        code, _ = self._req("POST", "/api/wb/switch",
                            {"platform": "workbuddy", "account_id": "acc"}, auth=False)
        self.assertEqual(code, 403)
        code, raw = self._req("POST", "/api/wb/switch", {"platform": "workbuddy"})
        self.assertEqual(code, 400)
        self.assertIn("缺少", json.loads(raw).get("error") or "")

        with mock.patch.object(server.account_switch, "switch_account",
                               return_value={"ok": True, "message": "已切换"}) as sw:
            code, raw = self._req("POST", "/api/wb/switch",
                                  {"platform": "workbuddy", "account_id": "acc"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw).get("ok"))
        sw.assert_called_once_with(
            "workbuddy", "acc", app_override=None, launch=True)

        with mock.patch.object(server.account_switch, "switch_account",
                               return_value={"ok": False, "error": "登录已失效"}):
            code, raw = self._req("POST", "/api/wb/switch",
                                  {"platform": "workbuddy", "account_id": "acc"})
        self.assertEqual(code, 400)
        self.assertIn("失效", json.loads(raw).get("error") or "")

    def test_accounts_switch_route_uses_unified_dispatch(self) -> None:
        with mock.patch.object(server.account_switch, "switch_account",
                               return_value={"ok": True, "message": "已切换"}) as sw:
            code, raw = self._req("POST", "/api/accounts/switch",
                                  {"platform": "codebuddy_cn", "account_id": "acc-cn"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw).get("ok"))
        sw.assert_called_once_with("codebuddy_cn", "acc-cn", app_override=None, launch=True)


if __name__ == "__main__":
    unittest.main()
