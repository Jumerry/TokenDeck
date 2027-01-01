"""TRAE 国内版账号切换测试（隔离临时目录，不触碰真实客户端）。"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import account_switch, accounts, local_crypto, store, trae, trae_switch, wb_switch


class TraeSwitchTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = int(time.time())
        self.future = self.now + 3600
        self.storage_path = os.environ["TRAE_STATE_JSON"]
        self._patches = [
            mock.patch.object(wb_switch, "_resolve_app_path", return_value=None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def _token(self, uid: str, label: str = "acc") -> str:
        return _support.fake_jwt({
            "data": {"id": uid}, "exp": self.future, "label": label,
        })

    def _write_storage(self, uid: str, access: str, refresh: str = "", *,
                       device_id: str = "885550431339267") -> None:
        auth = {
            "token": access,
            "refreshToken": refresh,
            "expiredAt": "2030-01-01T00:00:00.000Z",
            "refreshExpiredAt": "2030-06-01T00:00:00.000Z",
            "userId": uid,
            "host": "https://api.trae.cn",
            "userRegion": {"region": "CN", "_aiRegion": "CN"},
            "account": {
                "username": "old-user", "email": "old@example.test",
                "nonPlainTextMobile": "181******35", "avatar_url": "https://img/old.png",
                "scope": "marscode", "loginScope": "trae", "storeRegion": "CN", "userTag": "cn",
            },
            "uidFusionInfo": {"businessUid": uid, "oldUid": uid, "newUid": uid, "businessStatus": 3},
        }
        priv, pub = local_crypto.generate_p256_keypair_pem()
        storage = {
            "iCubeAuthInfo://icube.cloudide": trae._icube_encrypt_text(
                json.dumps(auth, ensure_ascii=False).encode("utf-8")),
            "iCubeAuthInfo://usertag": trae._icube_encrypt_text(
                json.dumps({uid: "cn"}).encode("utf-8")),
            f"iCubeAuthInfo://icube-dc:{device_id}": trae._icube_encrypt_text(
                json.dumps({"privateKeyPEM": priv, "publicKeyPEM": pub}).encode("utf-8")),
            "iCubeServerData://icube.cloudide": '{"entitlementInfo":{"identityStr":"Free"}}',
            "someOtherSetting": True,
        }
        _support.write_json(self.storage_path, storage)
        return priv, pub

    def _save_account(self, uid: str, *, access: str = "", refresh: str = "",
                      name: str = "TRAE 账号", device_id: str = "885550431339267") -> str:
        conn = store.connect()
        try:
            row = accounts.upsert_account(conn, {
                "platform": trae.PLATFORM, "uid": uid, "name": name,
                "email": "", "access_token": access or self._token(uid),
                "refresh_token": refresh or f"refresh-{uid}",
                "device_id": device_id, "machine_id": "machine-1",
                "device_key": local_crypto.generate_p256_keypair_pem()[0],
                "extra": {"source": "json", "api_host": "https://api.trae.cn"},
            })
        finally:
            conn.close()
        return row["id"]

    @staticmethod
    def _read_json(path: str) -> dict:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    @staticmethod
    def _read_bytes(path: str) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def _decode_storage_auth(self) -> dict:
        storage = self._read_json(self.storage_path)
        return json.loads(trae._icube_decrypt_text(storage["iCubeAuthInfo://icube.cloudide"]))

    def test_switch_writes_auth_usertag_and_device_key(self) -> None:
        old_uid = "old-trae-uid"
        new_uid = "new-trae-uid"
        self._write_storage(old_uid, self._token(old_uid))
        acc_id = self._save_account(new_uid, name="新 TRAE 账号")

        res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("uid"), new_uid)

        storage = self._read_json(self.storage_path)
        auth = json.loads(trae._icube_decrypt_text(storage["iCubeAuthInfo://icube.cloudide"]))
        self.assertEqual(auth["userId"], new_uid)
        self.assertEqual(auth["token"], self._token(new_uid))
        self.assertEqual(auth["accessToken"], self._token(new_uid))
        self.assertEqual(auth["refreshToken"], f"refresh-{new_uid}")
        self.assertEqual(auth["userRegion"], {"region": "CN", "_aiRegion": "CN"})
        self.assertEqual(auth["account"]["username"], "新 TRAE 账号")
        # 旧账号身份字段不得带入目标账号
        self.assertNotIn("uidFusionInfo", auth)
        self.assertNotIn("nonPlainTextMobile", auth["account"])
        self.assertEqual(auth["account"]["avatar_url"], "")
        # 其他设置原样保留
        self.assertTrue(storage.get("someOtherSetting"))
        self.assertIn("iCubeServerData://icube.cloudide", storage)

        tags = json.loads(trae._icube_decrypt_text(storage["iCubeAuthInfo://usertag"]))
        self.assertEqual(tags.get(new_uid), "cn")
        self.assertEqual(tags.get(old_uid), "cn")

        device = json.loads(trae._icube_decrypt_text(
            storage["iCubeAuthInfo://icube-dc:885550431339267"]))
        self.assertIn("BEGIN PRIVATE KEY", device["privateKeyPEM"])
        self.assertIn("BEGIN PUBLIC KEY", device["publicKeyPEM"])

    def test_already_current_account_is_noop(self) -> None:
        uid = "same-trae-uid"
        access = self._token(uid)
        self._write_storage(uid, access, f"refresh-{uid}")
        acc_id = self._save_account(uid, access=access, refresh=f"refresh-{uid}")
        before = self._read_bytes(self.storage_path)

        res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        self.assertEqual(self._read_bytes(self.storage_path), before)

    def test_missing_storage_returns_clear_error(self) -> None:
        acc_id = self._save_account("uid-no-storage")
        res = trae_switch.switch_account(acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("TRAE 国内版客户端数据", res.get("error") or "")

    def test_switch_adopts_newer_same_account_client_token(self) -> None:
        uid = "same-trae-adopt"
        fresh = self._token(uid, "client-fresh")
        self._write_storage(uid, fresh, "client-fresh-refresh")
        expired = _support.fake_jwt({"data": {"id": uid}, "exp": self.now - 10})
        acc_id = self._save_account(uid, access=expired, refresh="old-refresh")
        with mock.patch.object(trae, "_refresh_token",
                               side_effect=AssertionError("不应刷新")):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("already_current"))
        conn = store.connect()
        try:
            saved = accounts.get_account(conn, acc_id)
        finally:
            conn.close()
        self.assertEqual(saved["access_token"], fresh)
        self.assertEqual(saved["refresh_token"], "client-fresh-refresh")
        self.assertEqual(saved["expires_at"], self.future)
        refresh_exp = trae._parse_iso_ts("2030-06-01T00:00:00.000Z")
        self.assertEqual(saved["refresh_expires_at"], refresh_exp)
        saved_extra = json.loads(saved.get("extra") or "{}")
        self.assertEqual(saved_extra.get("expires_at"), self.future)
        self.assertEqual(saved_extra.get("refresh_expires_at"), refresh_exp)
        storage = self._read_json(self.storage_path)
        auth = json.loads(trae._icube_decrypt_text(storage["iCubeAuthInfo://icube.cloudide"]))
        self.assertEqual(auth["token"], fresh)

    def test_switch_rewrites_when_store_token_is_newer(self) -> None:
        uid = "same-trae-store-newer"
        client_token = _support.fake_jwt({"data": {"id": uid}, "exp": self.future})
        self._write_storage(uid, client_token, "client-refresh")
        store_token = _support.fake_jwt({"data": {"id": uid}, "exp": self.future + 500})
        acc_id = self._save_account(uid, access=store_token, refresh="store-refresh")
        before = self._decode_storage_auth()
        res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertFalse(res.get("already_current"))
        after = self._decode_storage_auth()
        self.assertNotEqual(after["token"], before["token"])
        self.assertEqual(after["token"], store_token)
        self.assertEqual(after["refreshToken"], "store-refresh")

    def test_expired_token_is_refreshed_before_write(self) -> None:
        old_uid = "old-trae"
        new_uid = "expired-trae"
        self._write_storage(old_uid, self._token(old_uid))
        expired = _support.fake_jwt({"data": {"id": new_uid}, "exp": self.now - 10})
        acc_id = self._save_account(new_uid, access=expired, refresh="old-refresh")
        refreshed = self._token(new_uid, "fresh")

        def _refresh(acc):
            acc["access_token"] = refreshed
            conn = store.connect()
            try:
                accounts.update_account(conn, acc["id"], access_token=refreshed)
            finally:
                conn.close()
            return True

        with mock.patch.object(trae, "_refresh_token", side_effect=_refresh):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        storage = self._read_json(self.storage_path)
        auth = json.loads(trae._icube_decrypt_text(storage["iCubeAuthInfo://icube.cloudide"]))
        self.assertEqual(auth["token"], refreshed)

    def test_refresh_failure_still_uses_cached_token_with_warning(self) -> None:
        old_uid = "old-trae-2"
        new_uid = "stale-trae"
        self._write_storage(old_uid, self._token(old_uid))
        expired = _support.fake_jwt({"data": {"id": new_uid}, "exp": self.now - 10})
        acc_id = self._save_account(new_uid, access=expired, refresh="stale-refresh")

        with mock.patch.object(trae, "_refresh_token", return_value=False):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertIn("续期失败", res.get("warning") or "")

    def test_rollback_on_verify_failure(self) -> None:
        old_uid = "old-trae-3"
        self._write_storage(old_uid, self._token(old_uid))
        before = self._read_bytes(self.storage_path)
        acc_id = self._save_account("new-trae-3")

        real = trae_switch._decode_auth
        calls = {"n": 0}

        def _flaky(root):
            calls["n"] += 1
            if calls["n"] >= 3:
                return {"userId": "wrong-uid"}
            return real(root)

        with mock.patch.object(trae_switch, "_decode_auth", side_effect=_flaky):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("校验失败", res.get("error") or "")
        self.assertEqual(self._read_bytes(self.storage_path), before)

    def test_running_client_without_app_path_is_refused(self) -> None:
        old_uid = "old-trae-4"
        self._write_storage(old_uid, self._token(old_uid))
        acc_id = self._save_account("new-trae-4")
        with mock.patch.object(trae_switch, "_running_pids", return_value=[4321]):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertFalse(res.get("ok"))
        self.assertIn("正在运行", res.get("error") or "")

    def test_backup_is_written_and_private(self) -> None:
        old_uid = "old-trae-5"
        self._write_storage(old_uid, self._token(old_uid))
        acc_id = self._save_account("new-trae-5")
        res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(os.path.isfile(os.path.join(res["backup"], "storage.json")))
        if os.name != "nt":
            self.assertEqual(os.stat(res["backup"]).st_mode & 0o777, 0o700)

    def test_stop_client_flush_is_not_overwritten(self) -> None:
        old_uid = "old-trae-flush"
        self._write_storage(old_uid, self._token(old_uid))
        acc_id = self._save_account("new-trae-flush")

        def fake_stop(*args, **kwargs):
            data = self._read_json(self.storage_path)
            data["flushedOnExit"] = {"keep": True}
            _support.write_json(self.storage_path, data)
            return True

        with mock.patch.object(wb_switch, "_resolve_app_path",
                               return_value="/Applications/Trae CN.app"), \
                mock.patch.object(trae_switch, "_running_pids", return_value=[4242]), \
                mock.patch.object(wb_switch, "_stop_client", side_effect=fake_stop):
            res = trae_switch.switch_account(acc_id, launch=False)
        self.assertTrue(res.get("ok"), res)
        storage = self._read_json(self.storage_path)
        self.assertEqual(storage.get("flushedOnExit"), {"keep": True})
        backup = self._read_json(os.path.join(res["backup"], "storage.json"))
        self.assertEqual(backup.get("flushedOnExit"), {"keep": True})

    def test_account_switch_dispatch_routes_trae(self) -> None:
        with mock.patch.object(trae_switch, "switch_account", return_value={"ok": True}) as fn:
            res = account_switch.switch_account("trae_cn", "acc-1", launch=False)
        self.assertTrue(res["ok"])
        fn.assert_called_once_with("acc-1", app_override=None, launch=False, platform="trae_cn")
        self.assertIn("trae_cn", account_switch.SUPPORTED)

    def test_icube_encrypt_roundtrip(self) -> None:
        payload = json.dumps({"userId": "u1", "token": "t"}).encode("utf-8")
        text = trae._icube_encrypt_text(payload)
        self.assertEqual(trae._icube_decrypt_text(text), payload)
        # 每次加密使用新的随机种子
        self.assertNotEqual(text, trae._icube_encrypt_text(payload))

    def test_p256_public_key_derivation(self) -> None:
        priv, pub = local_crypto.generate_p256_keypair_pem()
        self.assertEqual(local_crypto.p256_public_pem_from_private_pem(priv).strip(), pub.strip())


if __name__ == "__main__":
    unittest.main()
