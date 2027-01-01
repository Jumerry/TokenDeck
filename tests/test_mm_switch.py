"""MiniMax Code 账号切换测试（隔离临时目录，不触碰真实客户端）。"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import threading
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import instances, mm, mm_oauth, mm_switch, store, wb_switch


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

    def test_same_record_and_is_current_check_expiry_generation_and_token_type(self) -> None:
        expect = {
            "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "tokenType": "Bearer",
            "accessToken": "acc-1", "refreshToken": "ref-1",
            "expiresAtMs": self.future * 1000, "generation": 4,
        }
        rec = dict(expect)
        self.assertTrue(mm_switch._same_record(rec, expect))
        for key, value in (("tokenType", "Basic"),
                           ("expiresAtMs", self.future * 1000 + 1),
                           ("generation", 3)):
            mutated = dict(rec)
            mutated[key] = value
            self.assertFalse(mm_switch._same_record(mutated, expect), key)

        key = _record_key(self.auth_home, "prod", "cn")
        account = self._save_account(access_token="acc-1", refresh_token="ref-1",
                                     expires_at=self.future)
        _support.write_json(self.auth_file, {"records": {key: {
            "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "tokenType": "Bearer",
            "accessToken": "acc-1", "refreshToken": "ref-1",
            "expiresAtMs": self.future * 1000, "generation": 4,
        }}})
        _support.write_json(self.state_file, {
            "status": "authenticated", "generation": 4,
            "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "storeKind": "file",
            "buildEnv": "prod", "region": "cn",
            "expiresAtMs": self.future * 1000,
        })
        self.assertTrue(mm_switch._is_current(self.auth_file, self.state_file, account, key))
        expired = {
            "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "tokenType": "Bearer",
            "accessToken": "acc-1", "refreshToken": "ref-1",
            "expiresAtMs": (self.now - 60) * 1000, "generation": 4,
        }
        _support.write_json(self.auth_file, {"records": {key: expired}})
        self.assertFalse(mm_switch._is_current(self.auth_file, self.state_file, account, key))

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

    def test_switch_repairs_incomplete_auth_state_instead_of_noop(self) -> None:
        self._write_initial()
        self._save_account()
        first = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(first["ok"], first)
        state = self._read_json(self.state_file)
        state["clientId"] = "wrong-client"
        _support.write_json(self.state_file, state)
        repaired = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(repaired["ok"], repaired)
        self.assertFalse(repaired["already_current"])
        self.assertEqual(self._read_json(self.state_file)["clientId"], "mcode-public")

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

    def test_adopt_fresher_record_can_confirm_owner_by_email_without_local_uid(self) -> None:
        key = self._write_initial(generation=3)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "client-email-access-0002",
            "refreshToken": "client-email-refresh-0002",
            "expiresAtMs": (self.future + 500) * 1000,
        })
        _support.write_json(self.auth_file, auth)
        self._save_account()
        account = mm.find_account("mm-acc", force=True)
        account["uid"] = ""
        with mock.patch.object(mm_oauth, "_identity",
                               return_value={"uid": "remote-uid", "email": "mm1@example.test"}):
            adopted = mm_switch._adopt_fresher_record(
                account, auth["records"][key], "cn")
        self.assertTrue(adopted)
        self.assertEqual(account["access_token"], "client-email-access-0002")
        self.assertEqual(account["refresh_token"], "client-email-refresh-0002")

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
             mock.patch.object(wb_switch, "_launch_client", return_value=(True, "")) as launch, \
             mock.patch.object(wb_switch, "_find_running_pids", return_value=[9988]), \
             mock.patch.object(instances, "bind_default_account") as bind, \
             mock.patch.object(instances, "record_default_pid") as record:
            res = mm_switch.switch_account("mm-acc", launch=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["stopped"])
        self.assertTrue(res["launched"])
        stop.assert_called_once_with("minimaxcode", "/Applications/MiniMax Code.app")
        launch.assert_called_once_with("/Applications/MiniMax Code.app")
        bind.assert_called_once_with("minimaxcode", "mm-acc")
        record.assert_called_once_with(9988, platform="minimaxcode")

    def test_switch_binds_default_instance_without_launch(self) -> None:
        self._write_initial()
        self._save_account()
        with mock.patch.object(instances, "bind_default_account") as bind, \
             mock.patch.object(instances, "record_default_pid") as record:
            res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False)
        self.assertTrue(res["ok"], res)
        bind.assert_called_once_with("minimaxcode", "mm-acc")
        record.assert_not_called()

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

    def test_prepare_recheck_and_finish_release_credentials_lock(self) -> None:
        import threading

        key = self._write_initial(generation=3)
        self._save_account()
        prepared = mm_switch.prepare_client_switch("mm-acc")
        self.assertTrue(prepared["ok"], prepared)
        try:
            lock = mm._account_lock("mm-acc")
            probed = []

            def probe() -> None:
                got = lock.acquire(blocking=False)
                probed.append(got)
                if got:
                    lock.release()

            worker = threading.Thread(target=probe)
            worker.start()
            worker.join(5)
            self.assertEqual(probed, [False])

            # 客户端退出时刷新了同账号记录：recheck 复核并采纳，不释放准备阶段的锁。
            auth = self._read_json(self.auth_file)
            auth["records"][key].update({
                "accessToken": "client-exit-access-0003",
                "refreshToken": "client-exit-refresh-0003",
                "expiresAtMs": (self.future + 900) * 1000,
            })
            _support.write_json(self.auth_file, auth)
            with mock.patch.object(mm_oauth, "_identity", return_value={"uid": "uid-mm-1"}):
                again = mm_switch.recheck_client_switch(prepared)
            self.assertTrue(again["ok"], again)
            self.assertTrue(again["adopted"])
            conn = store.connect()
            try:
                rows = store.imported_accounts(conn, "minimaxcode")
            finally:
                conn.close()
            saved = next(r for r in rows if r.get("account_id") == "mm-acc")
            self.assertEqual(saved["access_token"], "client-exit-access-0003")
        finally:
            mm_switch.finish_client_switch(prepared)
        self.assertTrue(mm._account_lock("mm-acc").acquire(blocking=False))
        mm._account_lock("mm-acc").release()

    def test_switch_writes_into_instance_data_dir_only(self) -> None:
        self._write_initial(generation=3)
        with open(self.auth_file, "rb") as fh:
            default_before = fh.read()
        self._save_account()
        inst_root = os.path.join(self.root, "mm-instance")
        os.makedirs(os.path.join(inst_root, "auth", "prod", "cn", "mcode-public"), exist_ok=True)
        saved_env = os.environ.pop("MINIMAX_AUTH_JSON", None)
        try:
            with mock.patch.object(instances, "bind_default_account") as bind, \
                 mock.patch.object(instances, "record_default_pid") as record:
                res = mm_switch.switch_account("mm-acc", launch=False, stop_client=False,
                                               user_data_dir=inst_root)
        finally:
            if saved_env is not None:
                os.environ["MINIMAX_AUTH_JSON"] = saved_env
        bind.assert_not_called()
        record.assert_not_called()
        self.assertTrue(res["ok"], res)
        inst_file = os.path.join(inst_root, "auth", "prod", "cn", "mcode-public", "auth.json")
        self.assertTrue(os.path.isfile(inst_file))
        self.assertEqual(res.get("auth_file"), inst_file)
        written = self._read_json(inst_file)
        rec = next(iter(written["records"].values()))
        self.assertEqual(rec["accessToken"], "new-access-token-0001")
        with open(self.auth_file, "rb") as fh:
            self.assertEqual(fh.read(), default_before)

    # —— 续期后回写客户端（解决官方客户端因 refresh token 轮换而每天掉线） ——

    def _push(self, **overrides) -> dict:
        kwargs = {
            "old_access": "old-access", "old_refresh": "old-refresh",
            "new_access": "pushed-access", "new_refresh": "pushed-refresh",
            "expires_at": self.future + 200, "token_type": "Bearer",
        }
        kwargs.update(overrides)
        return mm_switch.push_refreshed_credentials(
            {"access_token": kwargs["old_access"], "refresh_token": kwargs["old_refresh"],
             "region": "cn"}, **kwargs)

    def test_push_refreshed_credentials_updates_record_and_state(self) -> None:
        key = self._write_initial(generation=3)
        auth = self._read_json(self.auth_file)
        auth["records"]["other-account"] = {
            "clientId": "mcode-public", "accessToken": "other-access",
            "refreshToken": "other-refresh", "expiresAtMs": (self.future - 100) * 1000,
            "generation": 2,
        }
        auth["records"]["newer-overlap"] = {
            "clientId": "mcode-public", "accessToken": "old-access",
            "refreshToken": "old-refresh", "expiresAtMs": (self.future + 900) * 1000,
            "generation": 5,
        }
        _support.write_json(self.auth_file, auth)
        res = self._push()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["updated"], [self.auth_file])
        self.assertEqual(res["errors"], [])
        written = self._read_json(self.auth_file)
        rec = written["records"][key]
        self.assertEqual(rec["accessToken"], "pushed-access")
        self.assertEqual(rec["refreshToken"], "pushed-refresh")
        self.assertEqual(rec["generation"], 4)
        self.assertEqual(rec["expiresAtMs"], (self.future + 200) * 1000)
        self.assertEqual(written["records"]["other-account"]["accessToken"], "other-access")
        self.assertEqual(written["records"]["newer-overlap"]["accessToken"], "old-access")
        self.assertEqual(written["records"]["newer-overlap"]["generation"], 5)
        state = self._read_json(self.state_file)
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["generation"], 4)
        self.assertEqual(state["expiresAtMs"], (self.future + 200) * 1000)
        self.assertFalse(os.path.exists(mm_switch._client_lock_dir(self.auth_file)))

    def test_push_replaces_refresh_transaction_state_with_clean_authenticated_state(self) -> None:
        self._write_initial(generation=3)
        state = self._read_json(self.state_file)
        state["status"] = "expired"
        state["rotationConflictGeneration"] = 3
        state["refresh"] = {"id": "tx-1", "owner": {"pid": os.getpid(), "startedAtMs": 1}}
        state["authorization"] = {"leaseId": "lease-1", "leaseExpiresAtMs": 1}
        _support.write_json(self.state_file, state)
        res = self._push()
        self.assertTrue(res["ok"], res)
        written = self._read_json(self.state_file)
        self.assertEqual(written["status"], "authenticated")
        self.assertEqual(written["generation"], 4)
        self.assertNotIn("rotationConflictGeneration", written)
        self.assertNotIn("refresh", written)
        self.assertNotIn("authorization", written)

    def test_push_skips_while_client_refresh_transaction_is_alive(self) -> None:
        self._write_initial(generation=3)
        state = self._read_json(self.state_file)
        state["status"] = "refreshing"
        state["generation"] = 4
        state["refresh"] = {"id": "tx-live", "owner": {"pid": os.getpid(), "startedAtMs": 1}}
        _support.write_json(self.state_file, state)
        self.assertTrue(mm_switch.client_refresh_in_progress(
            {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn"}))
        res = self._push()
        self.assertFalse(res["ok"])
        self.assertTrue(res["errors"])
        self.assertEqual(res["updated"], [])
        # 事务进程已退出（客户端崩溃遗留）时允许恢复为干净状态。
        state["refresh"]["owner"]["pid"] = 999999
        _support.write_json(self.state_file, state)
        self.assertFalse(mm_switch.client_refresh_in_progress(
            {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn"}))
        res = self._push()
        self.assertTrue(res["ok"], res)
        written = self._read_json(self.state_file)
        self.assertEqual(written["status"], "authenticated")
        self.assertEqual(written["generation"], 4)

    def test_push_respects_client_auth_lock(self) -> None:
        self._write_initial(generation=3)
        lock_dir = mm_switch._client_lock_dir(self.auth_file)
        os.mkdir(lock_dir)
        try:
            with mock.patch.object(mm_switch, "_AUTH_LOCK_TIMEOUT_SECONDS", 0.05):
                busy = self._push()
            self.assertFalse(busy["ok"])
            self.assertEqual(busy["updated"], [])
            self.assertEqual(self._read_json(self.auth_file)["records"][
                _record_key(self.auth_home, "prod", "cn")]["accessToken"], "old-access")
            self.assertTrue(mm_switch.client_refresh_in_progress(
                {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn"}))
        finally:
            os.rmdir(lock_dir)
        res = self._push()
        self.assertTrue(res["ok"], res)
        self.assertFalse(os.path.exists(lock_dir))

    def test_push_recovers_refreshing_state_without_owner_pid(self) -> None:
        self._write_initial(generation=3)
        state = self._read_json(self.state_file)
        state["status"] = "refreshing"
        state["generation"] = 4
        state["refresh"] = {"id": "legacy-tx"}
        _support.write_json(self.state_file, state)
        self.assertFalse(mm_switch.client_refresh_in_progress(
            {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn"}))
        res = self._push()
        self.assertTrue(res["ok"], res)
        written = self._read_json(self.state_file)
        self.assertEqual(written["status"], "authenticated")
        self.assertEqual(written["generation"], 4)

    def test_push_covers_instance_auth_file(self) -> None:
        self._write_initial(generation=3)
        inst_dir = os.path.join(self.root, "mm-inst", "auth", "prod", "cn", "mcode-public")
        os.makedirs(inst_dir, exist_ok=True)
        inst_file = os.path.join(inst_dir, "auth.json")
        inst_key = _record_key(os.path.join(self.root, "mm-inst", "auth"), "prod", "cn")
        _support.write_json(inst_file, {"schemaVersion": 1, "records": {
            inst_key: {"clientId": "mcode-public", "accessToken": "old-access",
                       "refreshToken": "old-refresh", "expiresAtMs": self.future * 1000,
                       "generation": 1},
        }})
        res = mm_switch.push_refreshed_credentials(
            {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn",
             "auth_file": inst_file},
            old_access="old-access", old_refresh="old-refresh",
            new_access="pushed-access", new_refresh="pushed-refresh",
            expires_at=self.future + 200, token_type="Bearer")
        self.assertTrue(res["ok"], res)
        self.assertEqual(sorted(res["updated"]), sorted([self.auth_file, inst_file]))
        self.assertEqual(self._read_json(inst_file)["records"][inst_key]["accessToken"],
                         "pushed-access")

    def test_push_without_new_expiry_keeps_record_expiry(self) -> None:
        self._write_initial(generation=3)
        res = self._push(expires_at=0)
        self.assertTrue(res["ok"], res)
        rec = self._read_json(self.auth_file)["records"][_record_key(self.auth_home, "prod", "cn")]
        self.assertEqual(rec["accessToken"], "pushed-access")
        self.assertEqual(rec["expiresAtMs"], self.future * 1000)
        self.assertEqual(self._read_json(self.state_file)["expiresAtMs"], self.future * 1000)

    def test_push_backfills_missing_auth_state_only_for_single_record(self) -> None:
        key = _record_key(self.auth_home, "prod", "cn")
        _support.write_json(self.auth_file, {"schemaVersion": 1, "records": {
            key: {"schemaVersion": 1, "tokenType": "Bearer", "clientId": "mcode-public",
                  "scopes": ["agent.default"], "audience": "agent-backend",
                  "accessToken": "old-access", "refreshToken": "old-refresh",
                  "expiresAtMs": self.future * 1000, "generation": 3},
        }})
        self.assertFalse(os.path.exists(self.state_file))
        res = self._push()
        self.assertTrue(res["ok"], res)
        state = self._read_json(self.state_file)
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["generation"], 4)
        self.assertEqual(state["expiresAtMs"], (self.future + 200) * 1000)
        # 多记录且没有 auth-state.json：无法确定当前账号，不擅自补建状态。
        auth = self._read_json(self.auth_file)
        auth["records"]["other-account"] = {
            "clientId": "mcode-public", "accessToken": "other-access",
            "refreshToken": "other-refresh", "expiresAtMs": self.future * 1000, "generation": 1,
        }
        _support.write_json(self.auth_file, auth)
        os.remove(self.state_file)
        res2 = self._push(old_access="pushed-access", old_refresh="pushed-refresh",
                          new_access="pushed2-access", new_refresh="pushed2-refresh")
        self.assertTrue(res2["ok"], res2)
        self.assertFalse(os.path.exists(self.state_file))

    def _client_refreshing_state(self) -> None:
        state = self._read_json(self.state_file)
        state["status"] = "refreshing"
        state["generation"] = 4
        state["refresh"] = {"id": "tx-live", "owner": {"pid": os.getpid(), "startedAtMs": 1}}
        _support.write_json(self.state_file, state)

    def _refresh_ok_result(self) -> tuple[int, dict]:
        return 200, {"access_token": "rotated-access", "refresh_token": "rotated-refresh",
                     "expires_in": 3600, "token_type": "Bearer"}

    def test_refresh_account_pushes_rotated_tokens_back_to_client(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 100)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form",
                               return_value=self._refresh_ok_result()) as post, \
                mock.patch.object(mm, "local_client_running", return_value=False):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["refreshed"])
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args[0][1]["refresh_token"], "old-refresh")
        self.assertTrue(res["client_sync"]["ok"], res["client_sync"])
        self.assertEqual(res["client_sync"]["updated"], [self.auth_file])
        key = _record_key(self.auth_home, "prod", "cn")
        rec = self._read_json(self.auth_file)["records"][key]
        self.assertEqual(rec["accessToken"], "rotated-access")
        self.assertEqual(rec["refreshToken"], "rotated-refresh")
        self.assertEqual(rec["generation"], 4)
        self.assertEqual(rec["expiresAtMs"], res["expires_at"] * 1000)
        state = self._read_json(self.state_file)
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["generation"], 4)
        self.assertEqual(state["expiresAtMs"], res["expires_at"] * 1000)
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "rotated-access")
        self.assertEqual(saved["refresh_token"], "rotated-refresh")

    def test_refresh_account_adopts_fresher_client_credentials_without_posting(self) -> None:
        key = self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.now + 300)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "client-new-access", "refreshToken": "client-new-refresh",
            "expiresAtMs": (self.future + 600) * 1000, "generation": 4, "userId": "uid-mm-1",
        })
        _support.write_json(self.auth_file, auth)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_local"), res)
        post.assert_not_called()
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "client-new-access")
        self.assertEqual(saved["refresh_token"], "client-new-refresh")
        self.assertEqual(saved["expires_at"], self.future + 600)

    def test_refresh_account_adopts_client_credentials_without_refresh_token(self) -> None:
        key = self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="",
                           expires_at=self.now + 300)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "client-new-access", "refreshToken": "client-new-refresh",
            "expiresAtMs": (self.future + 600) * 1000, "generation": 4, "userId": "uid-mm-1",
        })
        _support.write_json(self.auth_file, auth)
        acc = mm.find_account("mm-acc", force=True)
        self.assertEqual(acc["refresh_token"], "")
        with mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_local"), res)
        post.assert_not_called()
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "client-new-access")
        self.assertEqual(saved["refresh_token"], "client-new-refresh")

    def test_ensure_token_adopts_client_credentials_without_refresh_token(self) -> None:
        key = self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="",
                           expires_at=self.now - 10)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "client-new-access", "refreshToken": "client-new-refresh",
            "expiresAtMs": (self.future + 600) * 1000, "generation": 4, "userId": "uid-mm-1",
        })
        _support.write_json(self.auth_file, auth)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm._ensure_token(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_local"), res)
        self.assertEqual(acc["access_token"], "client-new-access")
        post.assert_not_called()

    def test_refresh_account_adopts_peer_refresh_when_access_token_unchanged(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="same-access", refresh_token="old-refresh",
                           expires_at=self.now + 300)
        acc = mm.find_account("mm-acc", force=True)
        self._save_account(access_token="same-access", refresh_token="peer-refresh",
                           expires_at=self.future + 600)
        with mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_peer"), res)
        self.assertEqual(acc["refresh_token"], "peer-refresh")
        self.assertEqual(acc["expires_at"], self.future + 600)
        post.assert_not_called()

    def test_refresh_account_adopts_rotated_credentials_from_bound_instance(self) -> None:
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.now + 100)
        inst_root = os.path.join(self.root, "mm-bind")
        os.makedirs(inst_root, exist_ok=True)
        created = instances.create_instance({
            "name": "mm-bind", "userDataDir": inst_root,
            "initMode": "existing", "bindAccountId": "mm-acc",
        }, "minimaxcode")
        self.assertEqual(created["instance"]["bindAccountId"], "mm-acc")
        inst_ns = os.path.join(inst_root, "auth", "prod", "cn", "mcode-public")
        os.makedirs(inst_ns, exist_ok=True)
        inst_file = os.path.join(inst_ns, "auth.json")
        inst_key = _record_key(os.path.join(inst_root, "auth"), "prod", "cn")
        _support.write_json(inst_file, {"schemaVersion": 1, "records": {
            inst_key: {
                "schemaVersion": 1, "tokenType": "Bearer", "clientId": "mcode-public",
                "scopes": ["agent.default"], "audience": "agent-backend",
                "accessToken": "inst-rotated-access", "refreshToken": "inst-rotated-refresh",
                "expiresAtMs": (self.future + 900) * 1000, "generation": 2,
            },
        }})
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_identity",
                               return_value={"uid": "uid-mm-1"}) as ident, \
                mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_local"), res)
        post.assert_not_called()
        self.assertTrue(ident.called)
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "inst-rotated-access")
        self.assertEqual(saved["refresh_token"], "inst-rotated-refresh")

    def test_refresh_account_reuses_running_client_shared_session(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form") as post, \
                mock.patch.object(mm, "local_client_running", return_value=True):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["refreshed"])
        self.assertIn("正在运行", res.get("warning") or "")
        post.assert_not_called()

    def test_refresh_account_waits_for_client_rotation_and_adopts(self) -> None:
        key = self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.now + 10)
        self._client_refreshing_state()
        original_read = mm.read_local_accounts
        state = {"calls": 0}

        def fake_read(force: bool = False):
            state["calls"] += 1
            if state["calls"] == 1:
                return []
            if state["calls"] == 2:
                auth = self._read_json(self.auth_file)
                auth["records"][key].update({
                    "accessToken": "client-rotated-access",
                    "refreshToken": "client-rotated-refresh",
                    "expiresAtMs": (self.future + 1200) * 1000,
                    "generation": 4,
                    "userId": "uid-mm-1",
                })
                _support.write_json(self.auth_file, auth)
            return original_read(force=True)

        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm, "read_local_accounts", side_effect=fake_read), \
                mock.patch.object(mm, "local_client_running", return_value=True), \
                mock.patch.object(mm_oauth, "_CLIENT_REFRESH_WAIT_SECONDS", 1.0), \
                mock.patch.object(mm_oauth, "_post_form") as post:
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("from_local"), res)
        post.assert_not_called()
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "client-rotated-access")
        self.assertEqual(saved["refresh_token"], "client-rotated-refresh")

    def test_refresh_account_still_succeeds_when_client_push_fails(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 100)
        acc = mm.find_account("mm-acc", force=True)
        failure = {"ok": False, "updated": [], "errors": ["写入失败"]}
        with mock.patch.object(mm_oauth, "_post_form",
                               return_value=self._refresh_ok_result()), \
                mock.patch.object(mm, "local_client_running", return_value=False), \
                mock.patch.object(mm_switch, "push_refreshed_credentials", return_value=failure):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["refreshed"])
        self.assertEqual(res["client_sync"]["errors"], ["写入失败"])
        saved = mm.find_account("mm-acc", force=True)
        self.assertEqual(saved["access_token"], "rotated-access")

    def test_refresh_account_holds_client_lock_across_rotation_and_writeback(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 100)
        acc = mm.find_account("mm-acc", force=True)
        seen = {}

        def fake_post(url, values, timeout=20):
            seen["lock_held"] = os.path.isdir(mm_switch._client_lock_dir(self.auth_file))
            seen["busy"] = mm_switch.client_refresh_in_progress(
                {"access_token": "old-access", "refresh_token": "old-refresh", "region": "cn"})
            return self._refresh_ok_result()

        with mock.patch.object(mm_oauth, "_post_form", side_effect=fake_post), \
                mock.patch.object(mm, "local_client_running", return_value=False):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertTrue(seen.get("lock_held"))
        self.assertTrue(seen.get("busy"))
        self.assertFalse(os.path.exists(mm_switch._client_lock_dir(self.auth_file)))
        self.assertEqual(self._read_json(self.auth_file)["records"][
            _record_key(self.auth_home, "prod", "cn")]["accessToken"], "rotated-access")

    def test_refresh_account_releases_client_lock_when_post_fails(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 100)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form",
                               return_value=(0, {"error": "network_error"})), \
                mock.patch.object(mm, "local_client_running", return_value=False):
            res = mm_oauth.refresh_account(acc)
        self.assertFalse(res["ok"])
        self.assertFalse(os.path.exists(mm_switch._client_lock_dir(self.auth_file)))
        self.assertEqual(self._read_json(self.auth_file)["records"][
            _record_key(self.auth_home, "prod", "cn")]["accessToken"], "old-access")

    def test_refresh_account_reuses_when_client_holds_lock_and_token_valid(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future)
        lock_dir = mm_switch._client_lock_dir(self.auth_file)
        os.mkdir(lock_dir)
        try:
            acc = mm.find_account("mm-acc", force=True)
            with mock.patch.object(mm_oauth, "_post_form") as post, \
                    mock.patch.object(mm_oauth, "_CLIENT_REFRESH_WAIT_SECONDS", 0.0), \
                    mock.patch.object(mm, "local_client_running", return_value=False):
                res = mm_oauth.refresh_account(acc)
            self.assertTrue(res["ok"], res)
            self.assertFalse(res["refreshed"])
            self.assertIn("正在续期", res.get("warning") or "")
            post.assert_not_called()
            self.assertTrue(os.path.isdir(lock_dir))
        finally:
            os.rmdir(lock_dir)

    def test_refresh_account_realigns_stale_client_record_after_failed_writeback(self) -> None:
        key = self._write_initial(generation=5)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "stale-client-access", "refreshToken": "stale-client-refresh",
            "expiresAtMs": (self.now + 600) * 1000, "generation": 5, "userId": "uid-mm-1",
        })
        _support.write_json(self.auth_file, auth)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 300)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form",
                               return_value=self._refresh_ok_result()) as post, \
                mock.patch.object(mm, "local_client_running", return_value=False):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        self.assertEqual(post.call_count, 1)
        self.assertTrue(res["client_sync"]["ok"], res["client_sync"])
        self.assertEqual(res["client_sync"]["updated"], [self.auth_file])
        rec = self._read_json(self.auth_file)["records"][key]
        self.assertEqual(rec["accessToken"], "rotated-access")
        self.assertEqual(rec["refreshToken"], "rotated-refresh")
        self.assertEqual(rec["generation"], 6)
        state = self._read_json(self.state_file)
        self.assertEqual(state["status"], "authenticated")
        self.assertEqual(state["generation"], 6)

    def test_refresh_account_does_not_align_other_account_client_record(self) -> None:
        key = self._write_initial(generation=5)
        auth = self._read_json(self.auth_file)
        auth["records"][key].update({
            "accessToken": "other-client-access", "refreshToken": "other-client-refresh",
            "expiresAtMs": (self.now + 600) * 1000, "userId": "uid-other",
        })
        _support.write_json(self.auth_file, auth)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 300)
        acc = mm.find_account("mm-acc", force=True)
        with mock.patch.object(mm_oauth, "_post_form", return_value=self._refresh_ok_result()), \
                mock.patch.object(mm, "local_client_running", return_value=False):
            res = mm_oauth.refresh_account(acc)
        self.assertTrue(res["ok"], res)
        rec = self._read_json(self.auth_file)["records"][key]
        self.assertEqual(rec["accessToken"], "other-client-access")
        self.assertEqual(rec["refreshToken"], "other-client-refresh")
        self.assertEqual(rec["generation"], 5)

    def test_client_file_label_distinguishes_instances(self) -> None:
        self._write_initial(generation=3)
        self.assertTrue(mm_switch._client_file_label(self.auth_file).endswith("/cn"))
        inst_file = os.path.join(self.root, "mm-inst", "auth", "prod", "cn",
                                 "mcode-public", "auth.json")
        label = mm_switch._client_file_label(inst_file)
        self.assertIn("mm-inst", label)
        self.assertTrue(label.endswith("/cn"))

    def test_refresh_account_end_to_end_over_local_http(self) -> None:
        self._write_initial(generation=3)
        self._save_account(access_token="old-access", refresh_token="old-refresh",
                           expires_at=self.future + 100)
        captured: dict = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                captured["body"] = self.rfile.read(length).decode("utf-8")
                captured["path"] = self.path
                payload = json.dumps({
                    "access_token": "live-access-0001", "refresh_token": "live-refresh-0001",
                    "expires_in": 3600, "token_type": "Bearer",
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            acc = mm.find_account("mm-acc", force=True)
            with mock.patch.dict(mm_oauth.ACCOUNT_ORIGINS, {"cn": base, "intl": base}), \
                    mock.patch.object(mm, "local_client_running", return_value=False):
                res = mm_oauth.refresh_account(acc)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["refreshed"])
        self.assertEqual(captured.get("path"), "/oauth2/token")
        self.assertIn("grant_type=refresh_token", captured.get("body") or "")
        self.assertIn("refresh_token=old-refresh", captured.get("body") or "")
        self.assertEqual(res["client_sync"]["updated"], [self.auth_file])
        self.assertFalse(os.path.exists(mm_switch._client_lock_dir(self.auth_file)))
        rec = self._read_json(self.auth_file)["records"][_record_key(self.auth_home, "prod", "cn")]
        self.assertEqual(rec["accessToken"], "live-access-0001")
        self.assertEqual(rec["refreshToken"], "live-refresh-0001")
        self.assertEqual(self._read_json(self.state_file)["generation"], 4)


class MiniMaxSwitchApiTests(unittest.TestCase):
    def test_unsupported_platform_returns_clear_error(self) -> None:
        from wooldash import account_switch
        res = account_switch.switch_account("xiaohuanxiong", "acc")
        self.assertFalse(res["ok"])
        self.assertIn("不支持", res.get("error") or "")


if __name__ == "__main__":
    unittest.main()
