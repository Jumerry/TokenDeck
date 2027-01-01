"""MiniMax Code 账号切换测试（隔离临时目录，不触碰真实客户端）。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import mm, mm_oauth, mm_switch, store, wb_switch


def _record_key(auth_home: str, build_env: str, region: str) -> str:
    digest = hashlib.sha256(f"{auth_home}\0mcode-public".encode("utf-8")).digest()
    component = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"com.minimax.mcode.oauth.{build_env}.{region}\0{component}"


class MiniMaxSwitchTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = int(time.time())
        self.future = self.now + 3600
        self.auth_home = os.path.join(self.home, ".minimax", "auth")
        self.namespace = os.path.join(self.auth_home, "prod", "cn", "mcode-public")
        self.auth_file = os.path.join(self.namespace, "auth.json")
        self.state_file = os.path.join(self.namespace, "auth-state.json")
        os.environ["MINIMAX_AUTH_JSON"] = self.auth_file
        self._app_patch = mock.patch.object(wb_switch, "_resolve_app_path", return_value=None)
        self._app_patch.start()

    def tearDown(self) -> None:
        self._app_patch.stop()
        super().tearDown()

    def _write_initial(self, generation: int = 3) -> str:
        key = _record_key(self.auth_home, "prod", "cn")
        _support.write_json(self.auth_file, {
            "schemaVersion": 1,
            "records": {
                "com.minimax.mcode.oauth.prod.cn\0stale-key": {
                    "clientId": "mcode-public", "accessToken": "stale", "refreshToken": "stale",
                },
                key: {
                    "schemaVersion": 1,
                    "tokenType": "Bearer",
                    "clientId": "mcode-public",
                    "scopes": ["agent.default"],
                    "audience": "agent-backend",
                    "accessToken": "old-access",
                    "refreshToken": "old-refresh",
                    "expiresAtMs": self.future * 1000,
                    "generation": generation,
                },
            },
        })
        _support.write_json(self.state_file, {
            "schemaVersion": 2,
            "status": "authenticated",
            "storeKind": "file",
            "clientId": "mcode-public",
            "scopes": ["agent.default"],
            "audience": "agent-backend",
            "buildEnv": "prod",
            "region": "cn",
            "generation": generation,
            "expiresAtMs": self.future * 1000,
        })
        return key

    def _save_account(self, account_id: str = "mm-acc", *, uid: str = "uid-mm-1",
                      name: str = "MM One", email: str = "mm1@example.test",
                      access_token: str = "new-access-token-0001",
                      refresh_token: str = "new-refresh-token-0001",
                      expires_at: int | None = None, region: str = "cn") -> dict:
        item = {
            "dedupe_key": uid,
            "account_id": account_id,
            "uid": uid,
            "name": name,
            "email": email,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_at": self.future if expires_at is None else expires_at,
            "refresh_expires_at": self.future + 86400,
            "extra": {"source": "json", "region": region},
        }
        conn = store.connect()
        try:
            store.save_imported_account(conn, "minimaxcode", item)
        finally:
            conn.close()
        mm.clear_cache()
        return item

    def _read_json(self, path: str) -> dict:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_record_key_matches_client_layout(self) -> None:
        key = mm_switch._record_key(self.auth_home, "prod", "cn")
        self.assertEqual(key, _record_key(self.auth_home, "prod", "cn"))
        self.assertTrue(key.startswith("com.minimax.mcode.oauth.prod.cn\0"))

    def test_switch_writes_single_record_and_matching_auth_state(self) -> None:
        self._write_initial(generation=3)
        self._save_account()
        res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["already_current"])
        auth = self._read_json(self.auth_file)
        key = _record_key(self.auth_home, "prod", "cn")
        self.assertEqual(list(auth["records"].keys()), [key])
        rec = auth["records"][key]
        self.assertEqual(rec["accessToken"], "new-access-token-0001")
        self.assertEqual(rec["refreshToken"], "new-refresh-token-0001")
        self.assertEqual(rec["generation"], 4)
        self.assertEqual(rec["expiresAtMs"], self.future * 1000)
        state = self._read_json(self.state_file)
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["generation"], 4)
        self.assertEqual(state["buildEnv"], "prod")
        self.assertEqual(state["region"], "cn")
        self.assertNotIn("com.minimax.mcode.oauth.prod.cn\0stale-key", auth["records"])
        self.assertTrue(os.path.isdir(res["backup"]))

    def test_switch_second_call_is_noop(self) -> None:
        self._write_initial()
        self._save_account()
        first = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(first["ok"], first)
        with mock.patch.object(mm_switch, "_write_private") as writer:
            second = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(second["ok"])
        self.assertTrue(second["already_current"])
        writer.assert_not_called()

    def test_switch_repairs_wrong_record_key_instead_of_noop(self) -> None:
        self._write_initial()
        self._save_account()
        wrong_key = "com.minimax.mcode.oauth.prod.cn\0stale-key"
        _support.write_json(self.auth_file, {
            "schemaVersion": 1,
            "records": {
                wrong_key: {
                    "schemaVersion": 1, "tokenType": "Bearer", "clientId": "mcode-public",
                    "scopes": ["agent.default"], "audience": "agent-backend",
                    "accessToken": "new-access-token-0001",
                    "refreshToken": "new-refresh-token-0001",
                    "expiresAtMs": self.future * 1000, "generation": 9,
                },
            },
        })
        _support.write_json(self.state_file, {
            "schemaVersion": 2, "status": "authenticated", "storeKind": "file",
            "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "buildEnv": "prod", "region": "cn",
            "generation": 9, "expiresAtMs": self.future * 1000,
        })
        res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["already_current"])
        auth = self._read_json(self.auth_file)
        key = _record_key(self.auth_home, "prod", "cn")
        self.assertEqual(list(auth["records"].keys()), [key])

    def test_switch_adopts_newer_same_account_client_credentials(self) -> None:
        key = self._write_initial(generation=3)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "client-access-token-0002",
            "refreshToken": "client-refresh-token-0002",
            "expiresAtMs": (self.future + 500) * 1000,
        })
        _support.write_json(self.auth_file, auth)
        self._save_account(access_token="stale-access-token-0001",
                           refresh_token="stale-refresh-token-0001",
                           expires_at=self.future)
        with mock.patch.object(mm_oauth, "_identity",
                               return_value={"uid": "uid-mm-1"}), \
             mock.patch.object(mm_oauth, "refresh_account") as refresh:
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["already_current"])
        refresh.assert_not_called()
        rec = self._read_json(self.auth_file)["records"][key]
        self.assertEqual(rec["accessToken"], "client-access-token-0002")
        self.assertEqual(rec["refreshToken"], "client-refresh-token-0002")
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, "minimaxcode")
        finally:
            conn.close()
        saved = next(r for r in rows if r.get("account_id") == "mm-acc")
        self.assertEqual(saved["access_token"], "client-access-token-0002")
        self.assertEqual(saved["refresh_token"], "client-refresh-token-0002")
        self.assertEqual(saved["expires_at"], self.future + 500)

    def test_switch_overwrites_newer_record_of_other_account(self) -> None:
        key = self._write_initial(generation=3)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "other-access-token-0002",
            "refreshToken": "other-refresh-token-0002",
            "expiresAtMs": (self.future + 500) * 1000,
        })
        _support.write_json(self.auth_file, auth)
        self._save_account()
        with mock.patch.object(mm_oauth, "_identity",
                               return_value={"uid": "uid-other-account"}):
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["already_current"])
        rec = self._read_json(self.auth_file)["records"][key]
        self.assertEqual(rec["accessToken"], "new-access-token-0001")
        self.assertEqual(rec["refreshToken"], "new-refresh-token-0001")

    def test_switch_rejects_missing_refresh_token(self) -> None:
        self._write_initial()
        with open(self.auth_file, "rb") as fh:
            before = fh.read()
        self._save_account(refresh_token="")
        res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertFalse(res["ok"])
        self.assertIn("refreshToken", res["error"])
        with open(self.auth_file, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_switch_rejects_expired_without_refresh_token(self) -> None:
        self._write_initial()
        self._save_account(access_token="expired-access", refresh_token="", expires_at=self.now - 10)
        res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertFalse(res["ok"])
        self.assertIn("登录已过期", res["error"])

    def test_switch_rolls_back_on_verify_failure(self) -> None:
        self._write_initial()
        with open(self.auth_file, "rb") as fh:
            before_auth = fh.read()
        with open(self.state_file, "rb") as fh:
            before_state = fh.read()
        self._save_account()
        with mock.patch.object(mm_switch, "_same_record", return_value=False):
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertFalse(res["ok"])
        with open(self.auth_file, "rb") as fh:
            self.assertEqual(fh.read(), before_auth)
        with open(self.state_file, "rb") as fh:
            self.assertEqual(fh.read(), before_state)

    def test_switch_aborts_when_backup_fails(self) -> None:
        self._write_initial()
        with open(self.auth_file, "rb") as fh:
            before = fh.read()
        self._save_account()
        with mock.patch.object(mm_switch, "_backup", side_effect=OSError("disk full")):
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertFalse(res["ok"])
        self.assertIn("备份", res["error"])
        with open(self.auth_file, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_switch_refreshes_expired_target_before_write(self) -> None:
        self._write_initial()
        self._save_account(expires_at=self.now - 10, access_token="stale-access")

        def _refresh(acc):
            acc["access_token"] = "refreshed-access"
            acc["refresh_token"] = "refreshed-refresh"
            acc["expires_at"] = self.future
            return {"ok": True, "refreshed": True}

        with mock.patch.object(mm_oauth, "refresh_account", side_effect=_refresh):
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        rec = next(iter(self._read_json(self.auth_file)["records"].values()))
        self.assertEqual(rec["accessToken"], "refreshed-access")
        self.assertEqual(rec["refreshToken"], "refreshed-refresh")

    def test_switch_stop_and_launch_client(self) -> None:
        self._write_initial()
        self._save_account()
        with mock.patch.object(wb_switch, "_resolve_app_path", return_value="/Applications/MiniMax Code.app"), \
             mock.patch.object(wb_switch, "_stop_client", return_value=True) as stop, \
             mock.patch.object(wb_switch, "_launch_client", return_value=(True, "")) as launch:
            res = mm_switch.switch_account("mm-acc", launch=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["stopped"])
        self.assertTrue(res["launched"])
        stop.assert_called_once_with("minimaxcode", "/Applications/MiniMax Code.app")
        launch.assert_called_once_with("/Applications/MiniMax Code.app")

    def test_switch_relaunches_old_client_when_aborted_after_stop(self) -> None:
        self._write_initial()
        self._save_account()
        with mock.patch.object(wb_switch, "_resolve_app_path", return_value="/Applications/MiniMax Code.app"), \
             mock.patch.object(wb_switch, "_stop_client", return_value=True), \
             mock.patch.object(mm_switch, "_backup", side_effect=OSError("no space")), \
             mock.patch.object(wb_switch.apps, "_open_external") as launch:
            res = mm_switch.switch_account("mm-acc", launch=True)
        self.assertFalse(res["ok"])
        launch.assert_called_once_with("/Applications/MiniMax Code.app", as_app=True)

    def test_intl_namespace_resolution(self) -> None:
        intl_home = os.path.join(self.auth_home, "prod", "en", "mcode-public")
        intl_file = os.path.join(intl_home, "auth.json")
        _support.write_json(intl_file, {"schemaVersion": 1, "records": {}})
        os.environ.pop("MINIMAX_AUTH_JSON", None)
        with mock.patch.object(mm, "_local_auth_files", return_value=[(intl_file, "intl")]):
            self.assertEqual(mm_switch._resolve_auth_file("intl"), intl_file)
            self.assertEqual(mm_switch._scope_from_file(intl_file), ("prod", "en"))
            self.assertEqual(mm_switch._record_key(
                self.auth_home, "prod", "en"), _record_key(self.auth_home, "prod", "en"))

    def test_local_account_uses_imported_identity_when_identity_is_stale(self) -> None:
        key = self._write_initial()
        self._save_account(uid="uid-target", name="Target", access_token="target-access", refresh_token="target-refresh")
        # 客户端身份配置仍指向旧用户；本地 auth.json 只有目标账号令牌。
        _support.write_json(os.path.join(self.namespace, "auth.json"), {
            "schemaVersion": 1,
            "records": {
                key: {
                    "schemaVersion": 1, "clientId": "mcode-public",
                    "accessToken": "target-access", "refreshToken": "target-refresh",
                    "expiresAtMs": self.future * 1000, "generation": 4,
                },
            },
        })
        with mock.patch.object(mm, "_local_identity", return_value={"realUserID": "uid-old", "name": "Old"}):
            rows = mm.read_local_accounts(force=True)
        self.assertEqual([r["uid"] for r in rows], ["uid-target"])
        self.assertEqual(rows[0]["name"], "Target")
        self.assertEqual(mm.current_local_account(force=True)["uid"], "uid-target")


class MiniMaxSwitchApiTests(unittest.TestCase):
    def test_unsupported_platform_returns_clear_error(self) -> None:
        from wooldash import account_switch
        res = account_switch.switch_account("xiaohuanxiong", "acc")
        self.assertFalse(res["ok"])
        self.assertIn("不支持", res.get("error") or "")


if __name__ == "__main__":
    unittest.main()
