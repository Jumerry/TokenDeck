"""四平台家族 / 7 个平台端功能测试（TRAE / WorkBuddy 四端 / MiniMax / 商汤小浣熊）。

所有网络调用均使用 mock，本机路径均指向临时目录；纯算法与解析逻辑在各系统
（macOS / Windows / Linux）上结果一致。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import (
    cockpit, mm, oauth_login, store, transfer, wb, wb_desktop_crypto,
    wb_session_sync, xiaohuanxiong,
)
from wooldash import trae

# 由 TRAE iCube `tc` 信封算法（AES-128-CBC + SHA-512）生成的静态测试夹具
TRAE_USERTAG_ENC = (
    "dGMFEAAAMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWa6FljWOEU0JcJQyoHO0xvEgexu9o+tbrP0uPVZa5Nx2ACpIZJuXaaoS2Nk"
    "5xG+g8PG9qJeipb/zeXbQRCuolzRM0AbjlBquti826up1z5c+ndxctIyeVsVMirssiA5BDXA6SlWgwx/gJybRQ4mZq4004KnYN+AARaAsw7xcBmsCg=="
)
TRAE_AUTH_ENC = (
    "dGMFEAAAMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWaEi9W1h//NL3AIJsr4oBMSYLC0TjVDThr2+K4HfYLknGOxV5QWq/ac12CqOgCuhOJg6eQm8QZaZ4A1L9kXXLMBeUGIjE7un0b/VGASWBsMhK/kg1cp3T/yvjRikSXZwBDTMMXFXou/n7U9MJwOfN7usDvve/DtKfvjuzTedXPtg32HqIFhGWnQy7tqyohCR0LPlfvo9LwBz7qwxnv+4HMFX850ipyXhQgMrDdLhB/PQuqHzwaM5pn94y79cqUgi5SIMo55CP4jSzH3Qh359Vg6/2/tUyAqSowmVZemtvvdkMJMvja6Wm9r1nYzDujdGAeWq8i1lH4Zci809yoDriFL5GlIPlk1LxqF65sdQqTqoG/2Hv7B8sRdWFxpTlYmsXYPW2hkWq/CyjZK+YJZ9Bm355HwCI9GBuqV2slSROcAkKvWIX4Mu7h5PSUFHZTwAsZwazQojqDcHK3KtKBFA5DkaQQ7YhXdr+iaJQ+JogxSmQ=="
)


def _future(days: int = 30) -> int:
    return int(time.time()) + days * 86400


def _seal_wb_field(plaintext: str, key: bytes) -> dict:
    """测试用 WorkBuddy 桌面端字段加密（复用生产 AES-GCM 原语合成信封）。"""
    from wooldash import aesgcm
    rk = aesgcm._expand_key(key)
    h = int.from_bytes(aesgcm._encrypt_block(rk, b"\x00" * 16), "big")
    nonce = bytes(range(12))
    key_id = hashlib.sha256(key).hexdigest()[:16]
    aad = b"WB-AAD\x00\x01"
    for value in (b"WBEV1", b"sym-v1"):
        aad += len(value).to_bytes(4, "big") + value
    aad += (1).to_bytes(4, "big") + len(key_id).to_bytes(4, "big")
    aad += key_id.encode("ascii") + bytes([2, 0, 0])
    pt = plaintext.encode("utf-8")
    ct = bytearray()
    ctr = 2
    for i in range(0, len(pt), 16):
        ks = aesgcm._encrypt_block(rk, nonce + ctr.to_bytes(4, "big"))
        chunk = pt[i:i + 16]
        ct.extend(a ^ b for a, b in zip(chunk, ks))
        ctr += 1
    s0 = aesgcm._encrypt_block(rk, nonce + b"\x00\x00\x00\x01")
    gh = int.from_bytes(aesgcm._ghash(h, aad, bytes(ct)), "big")
    tag = bytes(a ^ b for a, b in zip(s0, gh.to_bytes(16, "big")))
    env = {
        "suite": 1, "keyId": key_id,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "authTag": base64.b64encode(tag).decode("ascii"),
        "ciphertext": base64.b64encode(bytes(ct)).decode("ascii"),
    }
    return {"$wbEncrypted": 1,
            "envelope": base64.b64encode(json.dumps(env, separators=(",", ":")).encode()).decode("ascii")}


class TraeTests(_support.IsolatedCase):
    def test_icube_decrypt_fixture(self) -> None:
        plain = trae._icube_decrypt_text(TRAE_AUTH_ENC)
        self.assertIsNotNone(plain)
        self.assertIn(b"1160001", plain)
        self.assertIsNone(trae._icube_decrypt_text("not-a-valid-envelope"))

    def test_local_accounts_and_current_single_selection(self) -> None:
        state = os.path.join(self.root, "trae-storage.json")
        _support.write_json(state, {
            "iCubeAuthInfo://icube.cloudide": TRAE_AUTH_ENC,
            "iCubeAuthInfo://usertag": TRAE_USERTAG_ENC,
            "iCubeServerData://icube.cloudide": json.dumps({
                "identityStr": "Pro", "fast_request_per": 5}),
            "iCubeEntitlementInfo://icube.cloudide": json.dumps({
                "solo_agent_parallel_limit": 3}),
        })
        with mock.patch.dict(os.environ, {"TRAE_STATE_JSON": state}):
            trae._LOCAL_CACHE.clear()
            accs = trae.read_local_accounts(force=True)
            self.assertEqual(len(accs), 1)
            self.assertEqual(accs[0]["uid"], "1160001")
            self.assertEqual(accs[0]["name"], "Trae CN User")
            self.assertEqual(accs[0]["email"], "trae@example.com")
            self.assertIsInstance(accs[0]["extra"].get("trae_server_raw"), dict)
            self.assertEqual(accs[0]["extra"]["trae_server_raw"].get("fast_request_per"), 5)
            self.assertIsInstance(accs[0]["extra"].get("trae_entitlement_raw"), dict)
            self.assertEqual(
                accs[0]["extra"]["trae_entitlement_raw"].get("solo_agent_parallel_limit"), 3)
            # 登录缓存优先，即使 usertag 中还有多个 UID 也只返回当前一个
            self.assertEqual(trae.current_local_uids(), {"1160001"})

        only_tag = os.path.join(self.root, "trae-usertag-only.json")
        _support.write_json(only_tag, {"iCubeAuthInfo://usertag": TRAE_USERTAG_ENC})
        with mock.patch.dict(os.environ, {"TRAE_STATE_JSON": only_tag}):
            trae._LOCAL_CACHE.clear()
            self.assertEqual(trae.read_local_accounts(force=True), [])
            # 夹具中 cn 标签有两个 UID（1160001 / 1160003），只取最后一个，intl 被忽略
            self.assertEqual(trae.current_local_uids(), {"1160003"})

        bad = os.path.join(self.root, "trae-bad.json")
        _support.write_json(bad, {"iCubeAuthInfo://usertag": "corrupted"})
        with mock.patch.dict(os.environ, {"TRAE_STATE_JSON": bad}):
            trae._LOCAL_CACHE.clear()
            self.assertEqual(trae.current_local_uids(), set())

    def test_machine_id_reads_telemetry_storage_field(self) -> None:
        state = os.path.join(self.root, "trae-telemetry.json")
        machine_id = "a" * 64
        _support.write_json(state, {"telemetry.machineId": machine_id})
        with mock.patch.dict(os.environ, {"TRAE_STATE_JSON": state}):
            self.assertEqual(trae._machine_from_storage("trae_cn"), machine_id)

    def test_guidance_host_only_returns_official_origin(self) -> None:
        with mock.patch.object(trae, "_http_json", return_value=(
                200, {"Result": {"LoginHost": "https://evil.example.com/login"}})):
            self.assertEqual(trae._guidance_host("trace", "trae_cn"), "https://www.trae.cn")
        with mock.patch.object(trae, "_http_json", return_value=(
                200, {"Result": {"LoginHost": "https://api.trae.cn/login"}})):
            self.assertEqual(trae._guidance_host("trace", "trae_cn"), "https://api.trae.cn")

    def test_icube_account_uid_fallbacks(self) -> None:
        token = _support.fake_jwt({"sub": "jwt-sub", "exp": _future()})
        from_claim = trae._account_from_icube({"token": token}, "storage.json")
        self.assertEqual(from_claim["uid"], "jwt-sub")
        from_account = trae._account_from_icube({
            "token": token, "account": {"uid": "account-uid"}}, "storage.json")
        self.assertEqual(from_account["uid"], "account-uid")

    def test_add_with_token_uses_auth_origin_for_profile(self) -> None:
        from wooldash import accounts, store
        uid = "u-add-intl"
        token = _support.fake_jwt({"data": {"id": uid}, "exp": _future()})
        conn = store.connect()
        try:
            with mock.patch.object(trae, "_get_user_info", return_value={
                    "Result": {"UserID": uid, "ScreenName": "Intl User"}}) as user_info, \
                    mock.patch.object(trae, "refresh_account_credits", return_value={}):
                res = trae.add_with_token(conn, "trae", token)
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(user_info.call_args.args[1], "https://api.trae.ai")
            saved = accounts.get_by_uid(conn, "trae", uid)
            self.assertEqual(saved["name"], "Intl User")
        finally:
            conn.close()

    def test_plan_priority_and_earliest_expiry(self) -> None:
        usage = {"user_entitlement_pack_list": [
            {"product_type": 0, "display_desc": "Free"},
            {"product_type": 1, "display_desc": "Pro 会员"},
            {"product_type": 100, "display_desc": "CNExpress 套餐"},
        ]}
        self.assertEqual(trae._trae_plan_from_usage(usage, prefer_cn=True), "CNExpress 套餐")
        self.assertEqual(trae._trae_plan_from_usage({"user_entitlement_pack_list": [
            {"product_type": 1, "display_desc": "Pro 会员"}]}), "Pro 会员")
        self.assertEqual(trae._trae_plan_from_usage({}), "")
        detail = {"groups": [{"items": [
            {"remaining": 0, "expire_at": "2020-01-01"},
            {"remaining": 5, "expire_at": "2099-02-03"},
            {"remaining": 1, "expire_at": "2098-01-01"},
            {"remaining": 100, "expire_at": "2020-01-01", "unlimited": True},
        ]}]}
        self.assertEqual(trae.earliest_expiry(detail), "2098-01-01")

    def test_checkin_headers_and_device_id(self) -> None:
        acc = {"uid": "1160001", "name": "T", "access_token": "tok-demo"}
        h = trae._checkin_headers(acc)
        self.assertEqual(h["Authorization"], "Cloud-IDE-JWT tok-demo")
        self.assertEqual(h["Origin"], "https://www.trae.cn")
        self.assertTrue(h["x-device-id"].isdigit())
        self.assertEqual(len(h["x-device-id"]), 16)
        self.assertEqual(trae._checkin_device_id(acc), h["x-device-id"])

    def test_mac_info_and_auth_url_device_type(self) -> None:
        info = trae._mac_info()
        self.assertEqual(len(info), 4)
        self.assertTrue(all(isinstance(x, str) for x in info))
        url = trae._build_auth_url("https://example.test", "trace", "http://127.0.0.1:1/cb",
                                   "challenge", "dev", "machine", "Microsoft", "Windows 11", "win")
        self.assertIn("x_device_type=win", url)
        self.assertIn("x_device_brand=Microsoft", url)
        if os.name == "nt":
            self.assertEqual(info[0], "win")

    def test_fetch_credits_mocked(self) -> None:
        usage = {
            "user_entitlement_pack_list": [
                {"display_desc": "Pro 会员", "group_name": "每月基础体验包", "product_type": 1,
                 "entitlement_base_info": {"quota": {"credits_limit": 500}, "end_time": 1893456000},
                 "usage": {"credits_amount": 100}},
                {"display_desc": "活动奖励", "group_name": "奖励积分", "product_type": 2,
                 "entitlement_base_info": {"quota": {"credits_limit": 300}, "end_time": 1893456000},
                 "usage": {"credits_amount": 50}},
            ],
            "usage_summary": {"total_amount": 800, "consumed_amount": 150},
            "total_balance": 650,
        }

        def fake_pay(acc, url, body, retry=True):
            if "ide_user_ent_usage" in url:
                return usage
            return {"user_pay_identity_str": "pro"}

        with mock.patch.object(trae, "_v2_pay", side_effect=fake_pay), \
                mock.patch.object(trae, "get_status", return_value={"ok": True, "checked_in": True}):
            res = trae.fetch_credits({"id": "a1", "platform": "trae_cn", "access_token": "tok", "uid": "u1"})
        self.assertEqual(res["total"], 650)
        self.assertTrue(res["checked_in"])
        self.assertEqual(res["plan"], "Pro 会员")
        self.assertEqual(len(res["groups"]), 2)
        self.assertEqual(res["groups"][0]["total"], 500)
        self.assertEqual(res["groups"][0]["remaining"], 400)
        self.assertEqual(res["monthly"]["label"], "基础体验包")

        with mock.patch.object(trae, "_v2_pay", return_value={"__error__": "auth", "__message__": "登录失效"}):
            with self.assertRaises(trae.TraeAuthError):
                trae.fetch_credits({"id": "a1", "platform": "trae_cn", "access_token": "tok"})

    def test_pay_call_skips_network_failure_and_route_forbidden(self) -> None:
        acc = {"id": "a-pay", "platform": "trae_cn", "access_token": "tok", "uid": "u-pay"}
        calls = []

        def fake_http(url, body, headers=None, timeout=20, proxy=""):
            calls.append(url)
            if url.startswith("https://api.trae.cn/"):
                raise OSError("connection reset")
            if url.startswith("https://api.trae.com.cn/"):
                return 403, {"_raw": "路由已封禁"}
            if url.startswith("https://www.trae.cn/"):
                return 200, {"code": 0, "data": {"ok": True}}
            return 404, {}

        with mock.patch.object(trae, "_http_json", side_effect=fake_http):
            res = trae._pay_call(acc, "usage", body_v1={}, body_v2={})
        self.assertEqual(res.get("code"), 0)
        self.assertTrue(calls[0].startswith("https://api.trae.cn/"))
        self.assertTrue(any(url.startswith("https://api.trae.com.cn/") for url in calls))
        self.assertTrue(any(url.startswith("https://www.trae.cn/") for url in calls))

        with mock.patch.object(trae, "_http_json", return_value=(403, {"_raw": "路由已封禁"})):
            blocked = trae._pay_call(acc, "usage", body_v1={}, body_v2={})
        self.assertEqual(blocked.get("__error__"), "http")
        self.assertIn("路由已封禁", blocked.get("__message__") or "")

        with mock.patch.object(trae, "_http_json", return_value=(401, {"code": 1001})), \
                mock.patch.object(trae, "_refresh_token", return_value=False) as renew:
            denied = trae._pay_call(acc, "usage", body_v1={}, body_v2={})
        self.assertEqual(denied.get("__error__"), "auth")
        self.assertEqual(renew.call_count, 1)

        refreshed_acc = dict(acc)
        responses = []

        def rotate_then_fail(account, force=False):
            account["access_token"] = "new-access"
            account["refresh_token"] = "new-refresh"
            return True

        def fake_http_after_refresh(url, body, headers=None, timeout=20, proxy=""):
            responses.append(url)
            if len(responses) == 1:
                return 401, {"code": 1001}
            if len(responses) == 2:
                return 404, {"message": "not found"}
            return 401, {"code": 1001}

        with mock.patch.object(trae, "_http_json", side_effect=fake_http_after_refresh), \
                mock.patch.object(trae, "_refresh_token", side_effect=rotate_then_fail) as renew:
            rotated = trae._pay_call(
                refreshed_acc, "usage", body_v1={}, body_v2={})
        self.assertEqual(rotated.get("__error__"), "auth")
        self.assertEqual(renew.call_count, 1)

    def test_platform_variants_device_ids_and_auth_url(self) -> None:
        cn_dev = trae._generate_device_id(True)
        self.assertEqual(len(cn_dev), 15)
        self.assertTrue(cn_dev.isdigit() and not cn_dev.startswith("0"))
        intl_dev = trae._generate_device_id(False)
        self.assertEqual(len(intl_dev), 19)
        self.assertTrue(intl_dev.isdigit() and not intl_dev.startswith("0"))
        cn_mid = trae._generate_machine_id(True)
        self.assertEqual(len(cn_mid), 64)
        int(intl_mid := trae._generate_machine_id(False), 16)
        self.assertEqual(len(intl_mid), 32)
        url = trae._build_auth_url(
            "https://www.trae.cn", "trace", "http://127.0.0.1:1/authorize", "ch",
            "dev", "mach", "Apple", "macOS", "mac", platform_id="trae_solo",
            client={"client_id": trae.SOLO_CLIENT_ID, "app_version": "9.9.9",
                    "plugin_version": "p1", "app_type": "quality"})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(q.get("client_id"), trae.SOLO_CLIENT_ID)
        self.assertEqual(q.get("auth_from"), "solo")
        self.assertEqual(q.get("hide_saas_login"), "true")
        self.assertEqual(q.get("x_app_version"), "9.9.9")

    def test_oauth_callback_error_and_manual_param_parsing(self) -> None:
        params = trae._merge_query_params("/authorize?authCode=abc&x=1#userTag=cn")
        self.assertEqual(params.get("authCode"), "abc")
        self.assertEqual(params.get("userTag"), "cn")
        with self.assertRaises(RuntimeError):
            trae._finish_login({"platform": "trae_cn"}, {"error": "access_denied"})
        with self.assertRaises(RuntimeError):
            trae._finish_login({"platform": "trae_cn"}, {"isRedirect": "false", "authCode": "x"})
        code_info = base64.urlsafe_b64encode(json.dumps({
            "AuthCode": "code-1", "ExpireAt": int(time.time() * 1000) + 60000}).encode()).decode()
        self.assertEqual(trae._auth_code_from_params({"authCodeInfo": code_info}), "code-1")
        expired = base64.urlsafe_b64encode(json.dumps({
            "AuthCode": "code-2", "ExpireAt": int(time.time() * 1000) - 1000}).encode()).decode()
        with self.assertRaises(RuntimeError):
            trae._auth_code_from_params({"authCodeInfo": expired})

    def test_refresh_token_official_device_proof_with_legacy_fallback(self) -> None:
        from wooldash import accounts, store
        priv, _pub = trae._device_keypair()
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-ref", "name": "R",
                "access_token": "old-access", "refresh_token": "old-refresh",
                "device_id": "1" * 15, "machine_id": "a" * 64, "device_key": priv,
                "extra": {"client_id": "cid-test", "app_version": "9.9.9"},
            })
        finally:
            conn.close()
        acc = dict(saved)
        acc["extra"] = {
            "client_id": "cid-test", "app_version": "9.9.9",
        }
        calls = []

        def fake_http(url, body, headers=None, timeout=20):
            calls.append((url, body))
            if url.endswith(trae.AUTH_CODE_EXCHANGE):
                self.assertIn("DeviceProof", body)
                return 500, {}
            if url.endswith(trae.REFRESH_EXCHANGE):
                return 200, {"Result": {
                    "AccessToken": "new-access", "RefreshToken": "new-refresh",
                    "TokenExpireAt": int(time.time()) + 3600}}
            return 404, {}

        with mock.patch.object(trae, "_http_json", side_effect=fake_http), \
                mock.patch.object(trae, "read_local_accounts", return_value=[]):
            ok = trae._refresh_token(acc, force=True)
        self.assertTrue(ok)
        self.assertEqual(acc["access_token"], "new-access")
        self.assertEqual(acc["refresh_token"], "new-refresh")
        conn = store.connect()
        try:
            row = accounts.get_account(conn, saved["id"])
        finally:
            conn.close()
        self.assertEqual(row["access_token"], "new-access")
        self.assertEqual(row["refresh_token"], "new-refresh")
        extra = json.loads(row.get("extra") or "{}")
        self.assertIn("expires_at", extra)
        self.assertIn("refresh_expires_at", extra)
        paths = [c[0] for c in calls]
        self.assertTrue(any(p.endswith(trae.AUTH_CODE_EXCHANGE) for p in paths))
        official = next(c[1] for c in calls if c[0].endswith(trae.AUTH_CODE_EXCHANGE))
        self.assertTrue(official["DeviceProof"].get("Signature"))
        self.assertTrue(any(p.endswith(trae.REFRESH_EXCHANGE) for p in paths))

    def test_refresh_account_credits_accepts_internal_token_rotation(self) -> None:
        from wooldash import accounts, store
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-internal", "name": "Internal",
                "access_token": "old-access", "refresh_token": "old-refresh",
                "extra": {"trae_auth_raw": {"userId": "u-internal"}},
            })
            full = accounts.get_account(conn, saved["id"])

            def fake_fetch(acc):
                accounts.update_account(
                    conn, saved["id"], access_token="new-access", refresh_token="new-refresh")
                acc["access_token"] = "new-access"
                acc["refresh_token"] = "new-refresh"
                return {"total": 12, "plan": "Pro",
                        "updated_at": "2027-01-01T00:00:00"}

            with mock.patch.object(trae, "fetch_credits", side_effect=fake_fetch):
                detail = trae.refresh_account_credits(conn, saved["id"], full)
            self.assertEqual(detail["total"], 12)
            latest = accounts.get_account(conn, saved["id"])
            self.assertEqual(latest["access_token"], "new-access")
            self.assertEqual(latest["refresh_token"], "new-refresh")
        finally:
            conn.close()

    def test_refresh_account_credits_rejects_external_token_change(self) -> None:
        from wooldash import accounts, store
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-external", "name": "External",
                "access_token": "old-access", "refresh_token": "old-refresh",
            })
            full = accounts.get_account(conn, saved["id"])

            def fake_fetch(_acc):
                accounts.update_account(
                    conn, saved["id"], access_token="external-access",
                    refresh_token="external-refresh")
                return {"total": 1, "plan": "Pro"}

            with mock.patch.object(trae, "fetch_credits", side_effect=fake_fetch):
                with self.assertRaisesRegex(RuntimeError, "登录凭据已更新"):
                    trae.refresh_account_credits(conn, saved["id"], full)
            latest = accounts.get_account(conn, saved["id"])
            self.assertEqual(latest["access_token"], "external-access")
        finally:
            conn.close()

    def test_manual_refresh_reports_internal_rotation(self) -> None:
        from wooldash import accounts, store
        uid = "u-manual-internal"
        token = _support.fake_jwt({"data": {"id": uid}, "exp": _future(2)})
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": uid, "name": "Manual",
                "access_token": token, "refresh_token": "old-refresh",
            })
            runtime = {"uid": uid, "access_token": token, "refresh_token": "old-refresh",
                       "expires_at": _future(2)}

            def fake_credits(c, aid, account=None, **kwargs):
                accounts.update_account(
                    c, aid, access_token="new-access", refresh_token="new-refresh")
                if isinstance(account, dict):
                    account["access_token"] = "new-access"
                    account["refresh_token"] = "new-refresh"
                return {"total": 5, "plan": "Pro"}

            with mock.patch.object(trae, "_runtime_account_record", return_value=runtime), \
                    mock.patch.object(trae, "_post_refresh_profile",
                                      return_value={"_login_valid": True}), \
                    mock.patch.object(trae, "refresh_account_credits", side_effect=fake_credits):
                res = trae.refresh_account_token(conn, saved["id"])
            self.assertTrue(res.get("ok"), res)
            self.assertTrue(res.get("refreshed"))
            self.assertEqual(res.get("message"), "登录凭据已刷新")
        finally:
            conn.close()

    def test_manual_refresh_rotates_expired_runtime_account_before_profile(self) -> None:
        from wooldash import accounts, store
        uid = "u-manual-expired"
        token = _support.fake_jwt({"data": {"id": uid}, "exp": int(time.time()) - 60})
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": uid, "name": "Expired",
                "access_token": token, "refresh_token": "old-refresh",
            })
            runtime = {"uid": uid, "access_token": token, "refresh_token": "old-refresh",
                       "expires_at": int(time.time()) - 60}
            calls = []

            def fake_refresh(account, force=False):
                calls.append(bool(force))
                accounts.update_account(
                    conn, saved["id"], access_token="rotated-access",
                    refresh_token="rotated-refresh")
                account["access_token"] = "rotated-access"
                account["refresh_token"] = "rotated-refresh"
                return True

            with mock.patch.object(trae, "_runtime_account_record", return_value=runtime), \
                    mock.patch.object(trae, "_refresh_token", side_effect=fake_refresh), \
                    mock.patch.object(trae, "_post_refresh_profile",
                                      return_value={"_login_valid": True}), \
                    mock.patch.object(trae, "refresh_account_credits",
                                      return_value={"total": 5, "plan": "Pro"}):
                res = trae.refresh_account_token(conn, saved["id"])
            self.assertTrue(res.get("ok"), res)
            self.assertTrue(res.get("refreshed"))
            self.assertEqual(calls, [False])
        finally:
            conn.close()

    def test_checkin_device_id_16_digit_persisted_and_claim_failure_recheck(self) -> None:
        from wooldash import accounts, store
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-did", "name": "D",
                "access_token": "tok", "refresh_token": "ref",
            })
            did = trae.ensure_checkin_device_id(conn, saved)
            self.assertEqual(len(did), 16)
            self.assertTrue(did.isdigit())
            row = accounts.get_account(conn, saved["id"])
            self.assertEqual(json.loads(row.get("extra") or "{}").get("checkin_device_id"), did)
            self.assertEqual(trae._checkin_device_id(row), did)
        finally:
            conn.close()
        acc = {"id": "a1", "platform": "trae_cn", "access_token": "tok", "uid": "u1"}
        urls = []
        status_calls = 0

        def fake(url, body, headers=None, timeout=20):
            nonlocal status_calls
            urls.append(url)
            if url == trae.CHECKIN_CLAIM:
                return 200, {"code": 500, "message": "server busy"}
            status_calls += 1
            if status_calls == 1:
                return 200, {"code": 0, "checked_in": False, "credits": 0, "enable": True}
            return 200, {"code": 0, "checked_in": True, "credits": 30, "enable": True}

        with mock.patch.object(trae, "_http_json", side_effect=fake):
            res = trae.claim(acc)
        self.assertEqual(res.get("status"), "already_checked")
        self.assertEqual(res.get("credits"), 30)
        self.assertEqual(urls, [trae.CHECKIN_STATUS, trae.CHECKIN_CLAIM, trae.CHECKIN_STATUS])

    def test_trae_checkin_config_defaults_and_shared_family(self) -> None:
        from wooldash import accounts, store
        conn = store.connect()
        try:
            cfg = accounts.get_checkin_config(conn, "trae_cn")
            self.assertFalse(cfg["enabled"])
            self.assertEqual((cfg["window_start"], cfg["window_end"]), (360, 720))
            self.assertEqual(accounts.get_checkin_config(conn, "trae_solo_cn"), cfg)
            new_cfg, err = accounts.set_checkin_config(conn, {"enabled": True, "window_start": 480, "window_end": 600}, "trae_cn")
            self.assertIsNone(err)
            self.assertTrue(accounts.get_checkin_config(conn, "trae_solo_cn")["enabled"])
            self.assertEqual(accounts.get_checkin_config(conn, "trae_solo_cn")["window_start"], 480)
        finally:
            conn.close()

    def test_raw_storage_json_import_for_trae_platform(self) -> None:
        from wooldash import accounts, store, transfer
        auth_obj = {
            "token": "at-storage", "refreshToken": "rt-storage",
            "userId": "u-storage",
            "account": {"email": "s@example.com", "username": "Storage User"},
            "deviceInfo": {"DeviceID": "1" * 15, "MachineID": "b" * 64},
            "deviceKeyPair": {"privateKeyPEM": "-----BEGIN PRIVATE KEY-----\nxx\n-----END PRIVATE KEY-----"},
            "host": "https://api.trae.cn",
        }
        root = {
            "iCubeAuthInfo://icube.cloudide": trae._icube_encrypt_text(
                json.dumps(auth_obj).encode()),
            "iCubeServerData://icube.cloudide": json.dumps({
                "identityStr": "Pro", "fast_request_per": 5}),
            "iCubeEntitlementInfo://icube.cloudide": json.dumps({
                "solo_agent_parallel_limit": 3}),
        }
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_after_import", return_value={}):
                res = transfer.import_payload(conn, "trae_solo_cn", root)
            self.assertTrue(res.get("ok"))
            row = accounts.get_by_uid(conn, "trae_solo_cn", "u-storage")
            self.assertIsNotNone(row)
            self.assertEqual(row["email"], "s@example.com")
            self.assertEqual(row["device_id"], "1" * 15)
            row_extra = json.loads(row.get("extra") or "{}")
            self.assertIsInstance(row_extra.get("trae_server_raw"), dict)
            self.assertEqual(row_extra["trae_server_raw"].get("fast_request_per"), 5)
            self.assertIsInstance(row_extra.get("trae_entitlement_raw"), dict)
            self.assertEqual(
                row_extra["trae_entitlement_raw"].get("solo_agent_parallel_limit"), 3)
        finally:
            conn.close()

    def test_trae_cn_sibling_uid_dedupe_representative(self) -> None:
        from wooldash import scheduler
        rows = [
            {"id": "trae_b", "platform": "trae_solo_cn", "uid": "same-uid"},
            {"id": "trae_a", "platform": "trae_cn", "uid": "same-uid"},
            {"id": "trae_c", "platform": "trae_cn", "uid": "other-uid"},
            {"id": "trae_i", "platform": "trae", "uid": "same-uid"},
        ]
        reps = scheduler._trae_cn_representatives(rows)
        self.assertEqual(reps.get("same-uid"), "trae_a")
        self.assertEqual(reps.get("other-uid"), "trae_c")
        self.assertFalse(scheduler._is_trae_cn_duplicate(rows[1], reps))
        self.assertTrue(scheduler._is_trae_cn_duplicate(rows[0], reps))
        self.assertFalse(scheduler._is_trae_cn_duplicate(rows[3], reps))

    def test_nested_usage_response_and_pay_fallback(self) -> None:
        usage = {"code": 0, "data": {
            "user_entitlement_pack_list": [
                {"display_desc": "Pro 会员", "group_name": "每月基础体验包", "product_type": 1,
                 "entitlement_base_info": {"quota": {"credits_limit": 500}, "end_time": 1893456000},
                 "usage": {"credits_amount": 100}},
            ],
            "usage_summary": {"total_amount": 800, "consumed_amount": 150},
            "total_balance": 650,
        }}
        calls = []

        def fake_pay(acc, url, body, retry=True):
            calls.append((url, body))
            if "ide_user_ent_usage" in url:
                return {"code": 0, "data": {
                    "user_entitlement_pack_list": usage["data"]["user_entitlement_pack_list"],
                    "usage_summary": usage["data"]["usage_summary"],
                    "total_balance": 650,
                    "user_current_entitlement_list": {"user_entitlement_pack_list": []},
                }}
            if "ide_user_pay_status" in url and "/v1/" in url:
                return {"__error__": "http", "__status__": 404, "__message__": "not found"}
            return {"user_pay_identity_str": "pro"}

        with mock.patch.object(trae, "_v2_pay", side_effect=fake_pay), \
                mock.patch.object(trae, "get_status", return_value={"ok": True, "checked_in": True}):
            res = trae.fetch_credits({"id": "a1", "platform": "trae_cn", "access_token": "tok", "uid": "u1"})
        self.assertEqual(res["total"], 650)
        self.assertEqual(res["plan"], "Pro 会员")
        self.assertEqual(len(res["groups"]), 1)
        self.assertEqual(res["groups"][0]["key"], "monthly")
        self.assertEqual(res["groups"][0]["total"], 500)
        self.assertTrue(any("/v2/pay/ide_user_pay_status" in u for u, _ in calls))
        session = {"trace": "trace-1", "login_host": "https://api.trae.cn"}
        self.assertIn("trace", trae._callback_origin_error(
            session, {"loginTraceID": "other", "host": "https://api.trae.cn"}))
        self.assertIn("域名", trae._callback_origin_error(
            session, {"loginTraceID": "trace-1", "host": "https://evil.example.com"}))
        self.assertIn("不匹配", trae._callback_origin_error(
            session, {"loginTraceID": "trace-1", "host": "https://api.trae.com.cn"}))
        self.assertEqual("", trae._callback_origin_error(
            session, {"loginTraceID": "trace-1", "host": "https://api.trae.cn"}))

    def test_masked_export_redacts_nested_trae_tokens(self) -> None:
        doc = {"accounts": [{"extra": {"trae_auth_raw": {
            "accessToken": "secret-a", "refreshToken": "secret-r",
            "cookie": "session=secret-c",
            "exchangeResponse": {"Result": {"AccessToken": "secret-x"}},
        }, "trae_server_raw": {"token": "secret-t"}}}]}
        red = transfer._redact_doc(doc)
        raw = json.dumps(red)
        for secret in ("secret-a", "secret-r", "secret-c", "secret-x", "secret-t"):
            self.assertNotIn(secret, raw)

    def test_run_all_specific_trae_platform_is_not_skipped_by_sibling(self) -> None:
        from wooldash import accounts, scheduler, store
        conn = store.connect()
        try:
            accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "same-uid", "name": "CN",
                "access_token": "a", "refresh_token": "r"})
            accounts.upsert_account(conn, {
                "platform": "trae_solo_cn", "uid": "same-uid", "name": "Solo CN",
                "access_token": "a", "refresh_token": "r"})
            solo = accounts.get_by_uid(conn, "trae_solo_cn", "same-uid")
            calls = []

            def fake_checkin(c, aid, action="manual"):
                calls.append(aid)
                return {"ok": True, "status": "success", "message": "ok"}

            with mock.patch.object(scheduler, "run_checkin", side_effect=fake_checkin), \
                    mock.patch.object(scheduler, "RO_PLATFORMS", ()), \
                    mock.patch.object(scheduler.time, "sleep"):
                res = scheduler.run_all(conn, platform="trae_solo_cn")
            self.assertEqual(calls, [solo["id"]])
            self.assertEqual(len(res), 1)
            self.assertTrue(res[0].get("ok"))
        finally:
            conn.close()

    def test_checkin_status_and_claim_mocked(self) -> None:
        acc = {"id": "a1", "platform": "trae_cn", "access_token": "tok", "uid": "1160001", "name": "T"}
        with mock.patch.object(trae, "_http_json", return_value=(
                200, {"code": 0, "checked_in": False, "credits": 20, "enable": True})):
            st = trae.get_status(acc)
            self.assertTrue(st.get("ok"))
            self.assertFalse(st.get("checked_in"))
            self.assertEqual(st.get("credits"), 20)

        claimed = {"done": False}

        def fake_checkin_json(url, body, headers=None, timeout=20):
            if url == trae.CHECKIN_CLAIM:
                claimed["done"] = True
                return 200, {"code": 0, "message": "签到成功"}
            return 200, {"code": 0, "checked_in": claimed["done"], "credits": 25,
                         "extra_credits": 5, "enable": True}

        with mock.patch.object(trae, "_http_json", side_effect=fake_checkin_json):
            res = trae.claim(acc)
        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("credits"), 25)
        self.assertIn("25", res.get("message", ""))


class WorkBuddyTests(_support.IsolatedCase):
    def test_account_from_data_and_plan_mapping(self) -> None:
        acc = wb._account_from_data({
            "id": "wb-1", "access_token": "tok", "refresh_token": "ref",
            "uid": "u-wb", "nickname": "WB One", "email": "wb@example.com",
            "profile_raw": {"type": "ultimate"},
        }, "/tmp/anything.json")
        self.assertEqual(acc["id"], "wb-1")
        self.assertEqual(acc["uid"], "u-wb")
        self.assertEqual(acc["name"], "WB One")
        self.assertEqual(acc["source"], "cockpit")
        self.assertEqual(wb._account_from_data({"id": "x"}, "/tmp/x.json"), None)
        self.assertEqual(cockpit._wb_plan_from_resources(
            "workbuddy", [{"PackageCode": cockpit.WB_PRO_PACKAGES["proMon"], "Status": 0}]), "专业版")
        self.assertEqual(cockpit._wb_plan_from_resources(
            "workbuddy", [{"PackageCode": cockpit.WB_PACKAGES["gift"], "Status": 0}]), "体验版")
        self.assertEqual(cockpit._wb_plan_from_resources(
            "workbuddy", [{"PackageCode": cockpit.WB_PACKAGES["free"], "Status": 0}]), "免费版")
        self.assertEqual(cockpit._wb_plan_from_resources(
            "workbuddy", [], {"profile_type": "ultimate"}), "企业版")
        self.assertEqual(cockpit._wb_plan_from_resources(
            "codebuddy_cn", [{"PackageCode": cockpit.WB_PRO_PACKAGES["advanced"], "Status": 0}]), "高级版")

    def test_checkin_mocked(self) -> None:
        acc = {"id": "wb-1", "uid": "u-wb", "name": "WB", "access_token": "tok", "expires_at": _future()}
        state = {"checked": False}

        def fake_post(a, platform, path, timeout=20):
            if path.endswith("checkin-activity-status"):
                return 200, {"code": 0, "data": {
                    "active": True, "today_checked_in": state["checked"],
                    "daily_credit": 20, "today_credit": 20, "streak_days": 3}}
            if path.endswith("daily-checkin"):
                state["checked"] = True
                return 200, {"code": 0, "data": {"success": True, "credit": 20, "message": "签到成功"}}
            return 404, {}

        with mock.patch.object(wb, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(wb, "_post", side_effect=fake_post):
            st = wb.status_for("workbuddy", acc)
            self.assertTrue(st["ok"])
            self.assertFalse(st["today_checked_in"])
            res = wb.checkin_account("workbuddy", acc)
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["credit"], 20)
            again = wb.checkin_account("workbuddy", acc)
            self.assertEqual(again["status"], "already_checked")
        for plat in wb.SUPPORTED:
            self.assertTrue(wb.PLATFORM_DIRS[plat])

    def test_current_account_uid_sources(self) -> None:
        cfg = os.path.join(self.root, "wb-config")
        _support.write_json(os.path.join(cfg, "storage", "skeleton", "account-snapshot.json"),
                            {"primary": {"uid": "wb-uid-snap"}})
        self.assertEqual(wb_session_sync._current_workbuddy_like_uid(cfg), "wb-uid-snap")
        # logged-out 标记优先（不能再用快照猜测）
        os.makedirs(os.path.join(cfg, "auth"), exist_ok=True)
        open(os.path.join(cfg, "auth", "workbuddy-desktop.info.logged-out"), "w").close()
        self.assertEqual(wb_session_sync._current_workbuddy_like_uid(cfg), "")

        home = os.path.join(self.root, "codebuddy-home")
        db = wb_session_sync._codebuddy_state_db_path("codebuddy_cn", home)
        _support.make_sqlite(db, "CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT);")
        import sqlite3
        con = sqlite3.connect(db)
        try:
            con.execute("INSERT INTO ItemTable VALUES (?, ?)", (
                "genie.auth.deviceReportFingerprint",
                "hash\x1fMy Mac\x1f11111111-2222-3333-4444-555555555555\x1f"))
            con.commit()
        finally:
            con.close()
        self.assertEqual(wb_session_sync._current_codebuddy_fingerprint_uid("codebuddy_cn", home),
                         "11111111-2222-3333-4444-555555555555")

    def test_frozen_parallel_decrypt_does_not_spawn(self) -> None:
        had = hasattr(sys, "frozen")
        old = getattr(sys, "frozen", None)
        sys.frozen = True  # type: ignore[attr-defined]
        try:
            with mock.patch("subprocess.run", side_effect=AssertionError("不应启动子进程")):
                self.assertEqual(wb._decrypt_many_parallel([], "key"), {})
        finally:
            if had:
                sys.frozen = old  # type: ignore[attr-defined]
            else:
                delattr(sys, "frozen")

    def test_desktop_auth_nested_and_legacy_token_parsing(self) -> None:
        future = int(time.time()) + 3600
        nested = os.path.join(self.root, "nested-auth.info")
        _support.write_json(nested, {
            "token": "stale-top", "refreshToken": "stale-refresh", "expiresAt": 123,
            "enterpriseId": "stale-ent",
            "auth": {"accessToken": "new-access", "refreshToken": "new-refresh",
                     "expiresAt": future * 1000, "enterpriseId": "provider-ent",
                     "lastRefreshTime": future * 1000},
            "account": {"uid": "u-nested", "nickname": "Nested", "email": "n@example.com",
                        "enterpriseId": "team", "enterpriseName": "Team"},
        })
        uid, creds = wb._read_shared_auth_file(nested, platform="workbuddy")
        self.assertEqual(uid, "u-nested")
        self.assertEqual(creds["access_token"], "new-access")
        self.assertEqual(creds["refresh_token"], "new-refresh")
        self.assertEqual(creds["expires_at"], future)
        self.assertEqual(creds["enterprise_id"], "team")
        self.assertEqual(creds["enterprise_name"], "Team")
        self.assertEqual(creds["last_refresh_time"], future)
        self.assertEqual(wb._read_shared_auth_uid(nested, platform="workbuddy"), "u-nested")

        # 嵌套 auth 缺少 refresh/expiry/enterprise 时不能拼接顶层旧登录字段
        minimal = os.path.join(self.root, "nested-min.info")
        _support.write_json(minimal, {
            "token": "stale-top", "refreshToken": "wrong", "expiresAt": 123,
            "enterpriseId": "old-ent",
            "auth": {"accessToken": "only-access"},
            "account": {"uid": "personal"},
        })
        uid2, creds2 = wb._read_shared_auth_file(minimal, platform="workbuddy")
        self.assertEqual(uid2, "personal")
        self.assertEqual(creds2["access_token"], "only-access")
        self.assertIsNone(creds2.get("refresh_token"))
        self.assertEqual(creds2["expires_at"], 0)
        self.assertEqual(creds2["enterprise_id"], "")
        self.assertEqual(creds2["refresh_expires_at"], 0)

        # 旧版扁平 uid+token：只切第一个 +，保留 token 自身其它 +
        flat = os.path.join(self.root, "flat-plus.info")
        _support.write_json(flat, {"access_token": "uid-legacy+tok+part"})
        uid3, creds3 = wb._read_shared_auth_file(flat, platform="workbuddy")
        self.assertEqual(uid3, "uid-legacy")
        self.assertEqual(creds3["access_token"], "tok+part")
        self.assertEqual(creds3["uid"], "uid-legacy")
        self.assertEqual(wb._read_shared_auth_uid(flat, platform="workbuddy"), "uid-legacy")

        # CodeBuddy CN 嵌套 grant 是 opaque token，不能按 + 切分
        cn_nested = os.path.join(self.root, "cn-nested-plus.info")
        _support.write_json(cn_nested, {
            "auth": {"accessToken": "opaque+token+value"},
            "account": {"uid": "u-cn"},
        })
        uid4, creds4 = wb._read_shared_auth_file(cn_nested, platform="codebuddy_cn")
        self.assertEqual(uid4, "u-cn")
        self.assertEqual(creds4["access_token"], "opaque+token+value")

    def test_local_auth_path_resolution_avoids_stale_shared(self) -> None:
        future = int(time.time()) + 3600
        local_wb = wb.LOCAL_AUTH_PATHS["workbuddy"][0]
        shared_dir = wb.SHARED_AUTH_DIR
        os.makedirs(shared_dir, exist_ok=True)
        shared_file = os.path.join(shared_dir, "workbuddy-desktop.info")
        _support.write_json(shared_file, {"uid": "shared-uid", "auth": {
            "accessToken": "shared-tok", "expiresAt": future * 1000}})
        # 本地实例文件不存在时读取共享目录旧副本
        self.assertIn(shared_file, wb._local_auth_paths("workbuddy"))
        self.assertEqual([a["uid"] for a in wb._local_client_accounts("workbuddy")], ["shared-uid"])
        # 本地实例文件存在后只使用本地文件，忽略共享目录里的旧账号
        os.makedirs(os.path.dirname(local_wb), exist_ok=True)
        _support.write_json(local_wb, {"uid": "local-uid", "auth": {
            "accessToken": "local-tok", "expiresAt": future * 1000}})
        self.assertEqual(wb._local_auth_paths("workbuddy"), [local_wb])
        self.assertEqual([a["uid"] for a in wb._local_client_accounts("workbuddy")], ["local-uid"])
        # 登出标记变化必须立即生效（不能命中旧文件缓存）
        open(local_wb + ".logged-out", "w").close()
        self.assertEqual(wb._local_client_accounts("workbuddy"), [])
        os.remove(local_wb + ".logged-out")
        self.assertEqual([a["uid"] for a in wb._local_client_accounts("workbuddy")], ["local-uid"])
        # 迁移标记存在但本地文件缺失时，也不能复活共享目录旧副本
        os.remove(local_wb)
        open(local_wb + ".migrated", "w").close()
        self.assertEqual(wb._local_auth_paths("workbuddy"), [local_wb])
        self.assertEqual(wb._local_client_accounts("workbuddy"), [])
        # 默认路径包含 WorkBuddy 国际版真实实例文件名 workbuddy-desktop-ai.info
        orig_ai = self._saved_wb[1]["workbuddy_ai"]
        expected = os.path.join(".workbuddy-ai", "auth", "workbuddy-desktop-ai.info")
        self.assertTrue(any(os.path.normpath(p).endswith(expected) for p in orig_ai))

    def test_enterprise_headers_and_refresh_contract(self) -> None:
        future = int(time.time()) + 3600
        captured = []

        class _Resp:
            def __init__(self, body):
                self._body = json.dumps(body).encode("utf-8")
                self.status = 200

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=20, context=None):
            captured.append(req)
            if "refresh" in req.full_url:
                return _Resp({"code": 0, "data": {
                    "accessToken": "new-access", "refreshToken": "new-refresh",
                    "expiresAt": future * 1000}})
            return _Resp({"code": 0, "data": {"active": True}})

        acc = {"id": "wb1", "uid": "u1", "name": "N", "access_token": "tok",
               "expires_at": future, "enterprise_id": "team-1", "enterprise_name": "Team"}
        with mock.patch.object(wb.urllib.request, "urlopen", side_effect=fake_urlopen):
            wb._raw_post(acc, "workbuddy", "/v2/billing/meter/checkin-activity-status")
            wb._raw_post(acc, "workbuddy_ai", "/v2/billing/meter/checkin-activity-status")
            res = wb._refresh_token("codebuddy_cn", {
                "access_token": "old", "refresh_token": "old-ref", "domain": "",
                "enterprise_id": "team-1"})
        self.assertEqual(len(captured), 3)
        h1 = {k.lower(): v for k, v in captured[0].header_items()}
        self.assertEqual(h1.get("x-enterprise-id"), "team-1")
        self.assertEqual(h1.get("x-tenant-id"), "team-1")
        self.assertEqual(h1.get("x-domain"), "www.workbuddy.cn")
        self.assertEqual(h1.get("x-user-id"), "u1")
        h2 = {k.lower(): v for k, v in captured[1].header_items()}
        self.assertEqual(h2.get("x-product"), "SaaS")
        self.assertEqual(h2.get("x-ide-type"), "WorkBuddy")
        self.assertEqual(h2.get("user-agent"), "WorkBuddy/5.12.4")
        self.assertEqual(h2.get("x-enterprise-id"), "team-1")
        self.assertEqual(captured[2].full_url,
                         "https://copilot.tencent.com/v2/plugin/auth/token/refresh")
        h3 = {k.lower(): v for k, v in captured[2].header_items()}
        self.assertEqual(h3.get("x-domain"), "copilot.tencent.com")
        self.assertEqual(h3.get("x-enterprise-id"), "team-1")
        self.assertEqual(h3.get("x-tenant-id"), "team-1")
        self.assertEqual(h3.get("x-auth-refresh-source"), "ide-main")
        self.assertIsNotNone(res)
        self.assertEqual(res["access_token"], "new-access")
        self.assertEqual(res["refresh_token"], "new-refresh")
        self.assertEqual(res["expires_at"], future)
        self.assertGreater(res["last_refresh_time"], 0)

    def test_adopt_newer_local_login_enterprise_and_last_refresh(self) -> None:
        future = int(time.time()) + 7200
        local = wb.LOCAL_AUTH_PATHS["workbuddy"][0]
        os.makedirs(os.path.dirname(local), exist_ok=True)
        _support.write_json(local, {
            "auth": {"accessToken": "local-tok", "refreshToken": "local-ref",
                     "expiresAt": (future + 3600) * 1000, "lastRefreshTime": future * 1000},
            "account": {"uid": "u-adopt", "enterpriseId": "team"},
        })
        stamp = 1_700_000_000
        os.utime(local, (stamp, stamp))
        size = os.path.getsize(local)
        same = {"uid": "u-adopt", "enterprise_id": "team", "access_token": "old",
                "refresh_token": "old-ref", "expires_at": future - 100,
                "refresh_expires_at": future, "source": "oauth"}
        self.assertTrue(wb._adopt_newer_local_login("workbuddy", same))
        self.assertEqual(same["access_token"], "local-tok")
        self.assertEqual(same["enterprise_id"], "team")
        self.assertEqual(same["last_refresh_time"], future)

        other = {"uid": "u-adopt", "enterprise_id": "other", "access_token": "old",
                 "refresh_token": "old-ref", "expires_at": future - 100,
                 "refresh_expires_at": future, "source": "oauth"}
        self.assertFalse(wb._adopt_newer_local_login("workbuddy", other))
        self.assertEqual(other["access_token"], "old")

        # 仅 lastRefreshTime 更新（access 过期时间不更晚、refresh 过期也不更晚）也能采纳
        _support.write_json(local, {
            "auth": {"accessToken": "fresh-tok", "refreshToken": "fresh-ref",
                     "expiresAt": (future + 100) * 1000, "lastRefreshTime": future * 1000},
            "account": {"uid": "u-adopt", "enterpriseId": "team"},
        })
        # A same-size rewrite can keep the timestamp on a coarse-resolution filesystem.
        os.utime(local, (stamp, stamp))
        self.assertEqual(os.path.getsize(local), size)
        only_refresh = {"uid": "u-adopt", "enterprise_id": "team", "access_token": "old",
                        "refresh_token": "old-ref", "expires_at": future + 9000,
                        "refresh_expires_at": future + 9000, "last_refresh_time": 100,
                        "source": "oauth"}
        self.assertTrue(wb._adopt_newer_local_login("workbuddy", only_refresh))
        self.assertEqual(only_refresh["access_token"], "fresh-tok")

    def test_quota_slice_reset_and_alternate_resource_shapes(self) -> None:
        end_dt = datetime.now() + timedelta(hours=5)
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        reset_dt = datetime.now() + timedelta(days=10)
        reset_str = reset_dt.strftime("%Y-%m-%d %H:%M:%S")
        rec = {
            "PackageCode": cockpit.WB_PACKAGES["free"],
            "PackageName": "Free Plan Subscription",
            "Status": 0, "CapacityType": 4,
            "CycleCapacitySizePrecise": 500, "CycleCapacityRemainPrecise": 400,
            "CycleEndTime": "2099-01-01 00:00:00",
            "SlicePeriodUsageDetails": [{
                "SlicePeriodCapacitySizePrecise": 100,
                "SlicePeriodCapacityRemainPrecise": 40,
                "SlicePeriodEndTime": end_str,
            }],
        }
        data = cockpit._wb_resource_wrap("workbuddy_ai", {"id": "a1"}, [rec])["quota"]["data"]
        self.assertEqual(data["remainingCredits"], 40.0)
        self.assertEqual(data["totalCredits"], 100.0)
        self.assertEqual(len(data["packages"]), 1)
        pkg = data["packages"][0]
        self.assertTrue(pkg["monthly"])
        self.assertEqual(pkg["remaining"], 40.0)
        self.assertEqual(pkg["total"], 100.0)
        self.assertEqual(pkg["expiresAtMs"], int(end_dt.replace(microsecond=0).timestamp() * 1000))
        self.assertEqual(data["monthly"]["remaining"], 40.0)
        self.assertEqual(data["monthly"]["total"], 100.0)
        self.assertEqual(data["monthly"]["reset_at"], data["monthly"]["expire_at"])
        sq = cockpit.summarize_quota("workbuddy_ai", {"quota": {
            "data": data, "status": "available", "updatedAt": 1}})
        self.assertEqual(sq["reset_at"], data["monthly"]["expire_at"])

        # 月度包优先展示 CycleResetTime（计费重置），而非更晚的 CycleEndTime
        rec_reset = {
            "PackageCode": cockpit.WB_PACKAGES["free"],
            "PackageName": "体验版", "Status": 0,
            "CycleCapacitySizePrecise": 200, "CycleCapacityRemainPrecise": 50,
            "CycleEndTime": "2099-01-01 00:00:00", "CycleResetTime": reset_str,
        }
        data2 = cockpit._wb_resource_wrap("workbuddy", {"id": "a2"}, [rec_reset])["quota"]["data"]
        self.assertEqual(data2["packages"][0]["expiresAtMs"],
                         int(reset_dt.replace(microsecond=0).timestamp() * 1000))
        self.assertEqual(data2["monthly"]["reset_at"], reset_str[:16])
        sq2 = cockpit.summarize_quota("workbuddy", {"quota": {
            "data": data2, "status": "available", "updatedAt": 1}})
        self.assertEqual(sq2["reset_at"], reset_str[:16])
        # 只有日期的 resetDate 不覆盖月度基础包带时间的重置时间
        sq3 = cockpit.summarize_quota("minimaxcode", {"quota": {"data": {
            "resetDate": "2027-01-17",
            "monthly": {"label": "基础体验包", "remaining": 0, "total": 0,
                        "expire_at": "2027-01-17 00:00", "reset_at": "2027-01-17 00:00"},
        }, "status": "available", "updatedAt": 1}})
        self.assertEqual(sq3["reset_at"], "2027-01-17 00:00")

        # 兼容新版 resources 结构与摘要 Packages 兜底
        body_wrap = {"code": 0, "data": {"data": {"resources": [{
            "commodity_code": cockpit.WB_PRO_PACKAGES["proMon"], "name": "Pro",
            "total": 300, "remaining": 120, "expire_at": "2099-01-01 00:00:00"}]}}}
        with mock.patch.object(wb, "_post", return_value=(200, body_wrap)):
            recs, err = cockpit._wb_resource_fetch("workbuddy", {"id": "a3"})
        self.assertIsNone(err)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["PackageCode"], cockpit.WB_PRO_PACKAGES["proMon"])
        self.assertEqual(recs[0]["CapacitySize"], 300)
        self.assertEqual(recs[0]["CapacityRemain"], 120)
        body_summary = {"code": 0, "data": {"resourceSummary": {"Packages": [{
            "PackageCode": cockpit.WB_PACKAGES["free"],
            "CycleTotalCapacity": 10, "CycleRemainCapacity": 7}]}}}
        rows = cockpit._wb_extract_resource_records(body_summary)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["CycleCapacitySize"], 10)
        self.assertEqual(rows[0]["CycleCapacityRemain"], 7)
        self.assertEqual(rows[0]["Status"], 0)

    def test_oauth_login_enterprise_and_reauth_guard(self) -> None:
        future = int(time.time()) + 3600
        self.assertEqual(oauth_login._profile_enterprise(
            {"enterpriseId": "team", "enterpriseName": "Team"}), ("team", "Team"))
        self.assertEqual(oauth_login._profile_enterprise(
            {"account": {"enterprise_id": "t2", "enterprise_name": "T2"}}), ("t2", "T2"))
        res = oauth_login._finish_login(
            {"platform": "workbuddy", "target": {
                "id": "acc1", "uid": "u1", "name": "A", "enterprise_id": "team"}},
            {"uid": "u1", "nickname": "A", "enterpriseId": "other"},
            {"access_token": "tok", "refresh_token": "ref", "expires_at": future,
             "refresh_expires_at": future, "domain": "www.workbuddy.cn", "token_type": "Bearer"})
        self.assertEqual(res["status"], "error")
        self.assertIn("企业", res["error"])

        conn = store.connect()
        try:
            oauth_login._save_overlay(
                conn, "workbuddy", uid="u-ent", account_id="acc-ent", name="Ent",
                email="e@example.com", token={
                    "access_token": "tok", "refresh_token": "ref", "token_type": "Bearer",
                    "expires_at": future, "refresh_expires_at": future,
                    "domain": "www.workbuddy.cn"},
                enterprise_id="team", enterprise_name="Team")
        finally:
            conn.close()
        wb.clear_cache()
        row = next(a for a in wb._imported("workbuddy") if a["id"] == "acc-ent")
        self.assertEqual(row["enterprise_id"], "team")
        self.assertEqual(row["enterprise_name"], "Team")

    def test_transfer_export_and_import_keep_enterprise(self) -> None:
        future = int(time.time()) + 3600
        fake_acc = {"id": "a-transfer", "uid": "u-transfer", "name": "Trans",
                    "email": "t@example.com", "access_token": "tok", "refresh_token": "ref",
                    "token_type": "Bearer", "expires_at": future, "refresh_expires_at": future,
                    "domain": "www.workbuddy.cn", "enterprise_id": "team",
                    "enterprise_name": "Team", "source": "local", "expires_at": future}
        conn = store.connect()
        try:
            with mock.patch.object(wb, "read_accounts", return_value=[fake_acc]):
                exported = transfer.export_accounts(conn, "workbuddy")
            doc = json.loads(exported["json"])
            self.assertEqual(doc["accounts"][0]["enterprise_id"], "team")
            self.assertEqual(doc["accounts"][0]["enterprise_name"], "Team")
            payload = [{
                "kind": "wb", "uid": "u-imp", "name": "Imp", "email": "i@example.com",
                "access_token": "tok2", "refresh_token": "ref2",
                "expires_at": future, "refresh_expires_at": future,
                "domain": "www.workbuddy.cn", "enterprise_id": "team",
                "enterprise_name": "Team"}]
            with mock.patch.object(wb, "read_accounts", return_value=[]), \
                    mock.patch.object(transfer, "_refresh_direct_after_import", return_value={}):
                res = transfer._import_payload_direct(conn, "workbuddy", payload)
            self.assertTrue(res["ok"])
        finally:
            conn.close()
        wb.clear_cache()
        row = next(a for a in wb._imported("workbuddy") if a["id"] == "u-imp")
        self.assertEqual(row["enterprise_id"], "team")
        self.assertEqual(row["enterprise_name"], "Team")

    def test_encrypted_desktop_session_decode(self) -> None:
        key = bytes(range(32))
        future = int(time.time()) + 3600
        session = {
            "auth": {
                "accessToken": _seal_wb_field("secret-access", key),
                "refreshToken": _seal_wb_field("secret-refresh", key),
                "expiresAt": future * 1000, "lastRefreshTime": future * 1000,
                "domain": "www.workbuddy.cn", "tokenType": "Bearer",
            },
            "account": {
                "uid": "u-enc", "type": "personal",
                "nickname": _seal_wb_field("Encoded Name", key),
            },
        }
        self.assertTrue(wb_desktop_crypto.contains_encrypted_wrapper(session))
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=key):
            decoded = wb_desktop_crypto.decode_session(session, international=False)
            self.assertEqual(decoded["auth"]["accessToken"], "secret-access")
            self.assertEqual(decoded["auth"]["refreshToken"], "secret-refresh")
            self.assertEqual(decoded["account"]["nickname"], "Encoded Name")
            path = os.path.join(self.root, "local-workbuddy-auth.info")
            _support.write_json(path, session)
            uid, creds = wb._read_shared_auth_file(path, platform="workbuddy")
        self.assertEqual(uid, "u-enc")
        self.assertEqual(creds["name"], "Encoded Name")
        self.assertEqual(creds["access_token"], "secret-access")
        self.assertEqual(creds["refresh_token"], "secret-refresh")
        self.assertEqual(creds["expires_at"], future)
        self.assertEqual(creds["last_refresh_time"], future)
        # 密钥不匹配时刷新一次仍失败应安静返回 None
        bad_key = b"\x55" * 32
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=bad_key) as gk:
            self.assertIsNone(wb_desktop_crypto.decode_session(session, international=False))
        self.assertGreaterEqual(gk.call_count, 2)

    @unittest.skipIf(os.name == "nt", "POSIX shell script helper test")
    def test_key_helper_reads_bounded_line(self) -> None:
        key = b"k" * 32
        encoded = base64.b64encode(key).decode("ascii")
        script = os.path.join(self.root, "fake-electron")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nprintf '%s\\n' '" + encoded + "'\nexit 0\n")
        os.chmod(script, 0o755)
        self.assertEqual(wb_desktop_crypto._read_key_from_executable(script), key)
        bad = os.path.join(self.root, "bad-electron")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nprintf 'truncated\\n'\nexit 0\n")
        os.chmod(bad, 0o755)
        self.assertIsNone(wb_desktop_crypto._read_key_from_executable(bad))

    def test_windows_versioned_node_selection(self) -> None:
        base = os.path.join(self.root, "WB")
        versions = os.path.join(base, "versions")
        for ver in ("1.2.0", "1.10.0"):
            os.makedirs(os.path.join(versions, ver), exist_ok=True)
            open(os.path.join(versions, ver, "WorkBuddy-app.exe"), "w").close()
        launcher = os.path.join(base, "WorkBuddy.exe")
        open(launcher, "w").close()
        got = wb_desktop_crypto._windows_versioned_node(launcher, "WorkBuddy-app.exe")
        self.assertEqual(os.path.basename(os.path.dirname(got)), "1.10.0")
        self.assertEqual(
            wb_desktop_crypto._windows_versioned_node(launcher, "Missing-app.exe"), launcher)

    def test_checkin_status_parsing_and_ai_special_codes(self) -> None:
        acc = {"id": "wb", "uid": "u1", "name": "WB", "access_token": "tok",
               "expires_at": _future()}
        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "_post", return_value=(200, {"code": 0, "data": {
                    "active": 0, "todayCheckedIn": "true", "dailyCredit": 20,
                    "todayCredit": 5, "streakDays": 4, "isStreakDay": "1",
                }})):
            st = wb.status_for("workbuddy", acc)
        self.assertTrue(st["ok"])
        self.assertFalse(st["active"])
        self.assertTrue(st["today_checked_in"])
        self.assertEqual(st["daily_credit"], 20)
        self.assertEqual(st["today_credit"], 5)
        self.assertEqual(st["streak_days"], 4)
        self.assertTrue(st["is_streak_day"])

        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "_post", return_value=(200, {"code": 1001, "message": "已签到"})):
            st = wb.status_for("workbuddy_ai", acc)
        self.assertTrue(st["ok"])
        self.assertTrue(st["today_checked_in"])

        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "_post", return_value=(200, {
                    "code": 1002, "message": "denied bearer secret-token"})):
            st = wb.status_for("workbuddy_ai", {**acc, "access_token": "secret-token"})
        self.assertFalse(st["ok"])
        self.assertTrue(st.get("terminal"))
        self.assertFalse(st.get("auth"))
        self.assertNotIn("secret-token", st.get("message") or "")

    def test_checkin_ai_already_terminal_and_client_probe(self) -> None:
        acc = {"id": "ai", "uid": "u1", "name": "AI", "access_token": "secret-token",
               "expires_at": _future()}
        pending = {"ok": True, "active": True, "today_checked_in": False}
        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "status_for", return_value=pending), \
                mock.patch.object(wb, "_post", return_value=(200, {"code": 1001, "message": "今日已签到"})):
            res = wb.checkin_account("workbuddy_ai", acc)
        self.assertEqual(res["status"], "already_checked")

        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "status_for", return_value=pending), \
                mock.patch.object(wb, "_post", return_value=(200, {"code": 1002, "message": "活动不可用"})):
            res = wb.checkin_account("workbuddy_ai", acc)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("terminal"))

        # 401 且资源汇总仍可用：判定为需要官方客户端，不标登录失效
        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "status_for", return_value=pending), \
                mock.patch.object(wb, "_post", return_value=(401, {"message": "unauthorized"})), \
                mock.patch.object(wb, "_raw_post", return_value=(200, {"code": 0, "data": {}})):
            res = wb.checkin_account("workbuddy_ai", acc)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("terminal"))
        self.assertIn("官方客户端", res.get("message") or "")
        self.assertFalse(res.get("auth"))

        with mock.patch.object(wb, "_ensure_token", return_value=False), \
                mock.patch.object(wb, "status_for", return_value=pending), \
                mock.patch.object(wb, "_post", return_value=(401, {"message": "unauthorized"})), \
                mock.patch.object(wb, "_raw_post", return_value=(500, {})):
            res = wb.checkin_account("workbuddy_ai", acc)
        self.assertEqual(res["status"], "invalid")
        self.assertTrue(res.get("auth"))

    def test_runtime_api_base_and_ai_checkin_origin(self) -> None:
        captured = []

        class _Resp:
            status = 200

            def __init__(self):
                self._body = json.dumps({"code": 0, "data": {}}).encode("utf-8")

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=20, context=None):
            captured.append(req)
            return _Resp()

        with mock.patch.object(wb.urllib.request, "urlopen", side_effect=fake_urlopen):
            wb._raw_post({"access_token": "t"}, "workbuddy",
                         "/v2/billing/meter/checkin-activity-status")
            wb._raw_post({"access_token": "t"}, "workbuddy",
                         "/v2/billing/meter/get-user-resource")
            wb._raw_post({"access_token": "t"}, "codebuddy_cn",
                         "/v2/billing/meter/get-user-resource")
            wb._raw_post({"access_token": "t", "domain": "mycorp.sso.copilot.tencent.com"},
                         "workbuddy_ai", "/v2/billing/meter/checkin-activity-status")
            wb._raw_post({"access_token": "t", "domain": "tencent.sso.copilot.tencent.com"},
                         "workbuddy_ai", "/v2/billing/meter/checkin-activity-status")
            wb._raw_post({"access_token": "t", "domain": "mycorp.sso.copilot.tencent.com"},
                         "workbuddy_ai", "/v2/billing/meter/get-user-resource")
        urls = [req.full_url for req in captured]
        self.assertEqual(urls, [
            "https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status",
            "https://copilot.tencent.com/v2/billing/meter/get-user-resource",
            "https://www.codebuddy.cn/v2/billing/meter/get-user-resource",
            "https://mycorp.sso.copilot.tencent.com/v2/billing/meter/checkin-activity-status",
            "https://www.workbuddy.ai/v2/billing/meter/checkin-activity-status",
            "https://www.workbuddy.ai/v2/billing/meter/get-user-resource",
        ])
        hdr = {k.lower(): v for k, v in captured[0].header_items()}
        self.assertEqual(hdr.get("x-domain"), "www.workbuddy.cn")

    def test_bare_token_file_and_state_db_local_discovery(self) -> None:
        from wooldash import codebuddy_switch
        bare_path = wb.LOCAL_AUTH_PATHS["workbuddy"][0]
        os.makedirs(os.path.dirname(bare_path), exist_ok=True)
        with open(bare_path, "w", encoding="utf-8") as fh:
            fh.write("uid-bare+opaque-token")
        rows = wb._local_client_accounts("workbuddy")
        self.assertEqual([(r["uid"], r["access_token"]) for r in rows],
                         [("uid-bare", "opaque-token")])
        os.remove(bare_path)
        wb.clear_cache("workbuddy")

        db_path = os.path.join(self.root, "cb-state.vscdb")
        with open(db_path, "w", encoding="utf-8") as fh:
            fh.write("")
        session = {
            "account": {"uid": "u-cb", "nickname": "CB Local", "type": "team",
                        "enterpriseId": "team"},
            "auth": {"accessToken": "opaque+token", "refreshToken": "cb-ref",
                     "expiresAt": _future() * 1000, "domain": "www.codebuddy.cn"},
            "accounts": [],
        }
        wb.STATE_DB_OVERRIDE = {"codebuddy_cn": (db_path,)}
        with mock.patch.object(codebuddy_switch, "_read_session", return_value=session):
            rows = wb._local_client_accounts("codebuddy_cn")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["uid"], "u-cb")
        # 同 UID 多企业租户需要可区分的本地卡片 ID（对齐 Cockpit 的 subject+tenant 身份）。
        self.assertEqual(row["id"], "codebuddy_cn_local_u-cb@team")
        self.assertEqual(row["access_token"], "opaque+token")
        self.assertEqual(row["enterprise_id"], "team")
        self.assertEqual(row["auth_raw"]["auth"]["refreshToken"], "cb-ref")
        self.assertEqual(row["profile_raw"]["uid"], "u-cb")
        wb.STATE_DB_OVERRIDE = {}

    def test_local_import_persists_workbuddy_account_and_raw_fields(self) -> None:
        future = _future()
        local_acc = {
            "id": "workbuddy_local_u-imp", "uid": "u-imp", "name": "Imp Local",
            "email": "imp@example.com", "access_token": "tok-imp",
            "refresh_token": "ref-imp", "token_type": "Bearer",
            "expires_at": future, "refresh_expires_at": future + 1000,
            "source": "local", "domain": "www.workbuddy.cn",
            "enterprise_id": "team", "enterprise_name": "Team", "profile_type": "team",
            "auth_raw": {"account": {"uid": "u-imp", "enterpriseId": "team"},
                         "auth": {"accessToken": "tok-imp", "refreshToken": "ref-imp",
                                  "expiresAt": future * 1000}},
            "profile_raw": {"uid": "u-imp", "enterpriseId": "team", "type": "team"},
        }

        def fake_refresh(conn, platform):
            rows = store.imported_accounts(conn, platform)
            store.save_accounts(
                conn, platform,
                [{"id": r["account_id"], "name": r["name"], "plan": "免费版", "tags": []}
                 for r in rows],
                {r["account_id"]: {"status": "available", "remaining": 10} for r in rows},
            )
            return {"refreshed": False, "accounts": len(rows)}

        conn = store.connect()
        try:
            with mock.patch.object(wb, "read_local_accounts", return_value=[local_acc]), \
                    mock.patch.object(wb, "build_login_from_token", return_value={}), \
                    mock.patch.object(transfer, "_refresh_direct_after_import", side_effect=fake_refresh):
                res = transfer.import_from_cockpit(conn, "workbuddy", source="local")
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("imported"), 1, res)
            rows = store.imported_accounts(conn, "workbuddy")
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["uid"], "u-imp")
            self.assertEqual(row["access_token"], "tok-imp")
            self.assertEqual(row["refresh_token"], "ref-imp")
            extra = row["extra"]
            self.assertEqual(extra.get("source"), "local_import")
            self.assertEqual(extra.get("enterprise_id"), "team")
            self.assertEqual(extra.get("profile_type"), "team")
            self.assertEqual(extra["auth_raw"]["auth"]["accessToken"], "tok-imp")
            self.assertEqual(extra["profile_raw"]["uid"], "u-imp")
        finally:
            conn.close()
        wb.clear_cache("workbuddy")
        with mock.patch.object(wb, "read_local_accounts", return_value=[]):
            accounts_after = wb.read_accounts("workbuddy", force=True)
        kept = next((a for a in accounts_after if a.get("uid") == "u-imp"), None)
        self.assertIsNotNone(kept)
        self.assertEqual(kept["access_token"], "tok-imp")
        self.assertEqual(kept["source"], "local_import")

    def test_json_import_export_raw_session_and_masked_redaction(self) -> None:
        future = _future()
        session = {
            "account": {"uid": "u-json-raw", "enterpriseId": "team", "type": "team",
                        "nickname": "Raw Nick"},
            "auth": {
                "accessToken": "secret-raw-at", "refreshToken": "secret-raw-rt",
                "tokenType": "Bearer", "domain": "www.workbuddy.cn",
                "expiresAt": future * 1000, "refreshExpiresAt": (future + 999) * 1000,
                "lastRefreshTime": int(time.time()) * 1000, "scope": "custom-scope",
            },
        }
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_direct_after_import", return_value={}):
                res = transfer.import_payload(conn, "workbuddy", [
                    {"uid": "u-json-raw", "name": "Raw Nick", "auth_raw": session},
                ])
            self.assertTrue(res.get("ok"), res)
            row = store.imported_accounts(conn, "workbuddy")[0]
            self.assertEqual(row["access_token"], "secret-raw-at")
            self.assertEqual(row["refresh_token"], "secret-raw-rt")
            self.assertEqual(row["uid"], "u-json-raw")
            self.assertEqual(row["expires_at"], future)
            self.assertEqual(row["refresh_expires_at"], future + 999)
            extra = row["extra"]
            self.assertEqual(extra.get("domain"), "www.workbuddy.cn")
            self.assertEqual(extra.get("enterprise_id"), "team")
            self.assertEqual(extra.get("profile_type"), "team")
            self.assertEqual(extra["auth_raw"]["auth"]["scope"], "custom-scope")
            self.assertEqual(extra["profile_raw"]["uid"], "u-json-raw")
            exported = transfer.export_accounts(conn, "workbuddy")
            doc = json.loads(exported["json"])
            item = doc["accounts"][0]
            self.assertEqual(item["auth_raw"]["auth"]["accessToken"], "secret-raw-at")
            self.assertEqual(item["profile_raw"]["uid"], "u-json-raw")
            self.assertEqual(item["profile_type"], "team")
            masked = transfer.save_export(conn, "workbuddy", masked=True)
            self.assertTrue(masked.get("ok"), masked)
            with open(masked["path"], "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertNotIn("secret-raw-at", text)
            self.assertNotIn("secret-raw-rt", text)
            masked_doc = json.loads(text)
            self.assertEqual(masked_doc["accounts"][0]["auth_raw"]["auth"]["accessToken"], "")
        finally:
            conn.close()

    def test_oauth_finish_login_saves_raw_snapshot_and_strict_tenant(self) -> None:
        from wooldash import oauth_login, report
        future = _future()
        profile = {"uid": "u-oauth", "nickname": "OAuth Nick",
                   "email": "oauth@example.com", "enterpriseId": "team",
                   "enterpriseName": "Team"}
        token = {
            "access_token": "oa-at", "refresh_token": "oa-rt", "token_type": "Bearer",
            "expires_at": future, "refresh_expires_at": future + 1000,
            "domain": "www.workbuddy.cn",
            "raw": {"accessToken": "oa-at", "refreshToken": "oa-rt",
                    "tokenType": "Bearer", "scope": "scope-x"},
        }
        bad = oauth_login._finish_login(
            {"platform": "workbuddy", "target": {"id": "acc", "uid": "u-oauth",
                                                 "enterprise_id": "team"}},
            {"uid": "u-oauth", "nickname": "OAuth Nick"}, token)
        self.assertEqual(bad.get("status"), "error")
        self.assertIn("企业", bad.get("error") or "")

        with mock.patch.object(report, "sync_platform", return_value={"accounts": 1}), \
                mock.patch.object(oauth_login, "_refresh_quota",
                                  return_value={"ok": False, "error": "skip"}), \
                mock.patch.object(oauth_login, "_mirror_accounts", return_value=[]):
            res = oauth_login._finish_login({"platform": "workbuddy"}, profile, token)
        self.assertEqual(res.get("status"), "done", res)
        row = next(r for r in wb._imported("workbuddy") if r.get("uid") == "u-oauth")
        self.assertEqual(row.get("enterprise_id"), "team")
        self.assertEqual(row["auth_raw"]["auth"]["accessToken"], "oa-at")
        self.assertEqual(row["auth_raw"]["auth"]["scope"], "scope-x")
        self.assertEqual(row["auth_raw"]["account"]["uid"], "u-oauth")
        self.assertEqual(row["profile_raw"]["enterpriseId"], "team")
        self.assertEqual(row["refresh_expires_at"], future + 1000)

    def test_convert_copies_raw_session_fields(self) -> None:
        from wooldash import convert, report
        future = _future()
        source_acc = {
            "id": "wb-src", "uid": "u-conv", "name": "Conv", "email": "conv@example.com",
            "access_token": "conv-at", "refresh_token": "conv-rt",
            "expires_at": future, "refresh_expires_at": future + 100, "token_type": "Bearer",
            "domain": "www.workbuddy.cn", "enterprise_id": "team",
            "enterprise_name": "Team", "profile_type": "team",
            "auth_raw": {"account": {"uid": "u-conv", "enterpriseId": "team"},
                         "auth": {"accessToken": "conv-at", "refreshToken": "conv-rt"}},
            "profile_raw": {"uid": "u-conv", "enterpriseId": "team", "type": "team"},
        }
        conn = store.connect()
        try:
            with mock.patch.object(wb, "read_accounts",
                                   side_effect=lambda plat, **kw: [source_acc] if plat == "workbuddy" else []), \
                    mock.patch.object(report, "sync_platform",
                                      return_value={"ok": True, "accounts": 1}):
                res = convert.sync_accounts(conn, "workbuddy", with_quota=False)
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("synced"), 1)
            row = store.imported_accounts(conn, "codebuddy_cn")[0]
            extra = row["extra"]
            self.assertEqual(extra["auth_raw"]["auth"]["accessToken"], "conv-at")
            self.assertEqual(extra["profile_raw"]["uid"], "u-conv")
            self.assertEqual(extra.get("profile_type"), "team")
            self.assertEqual(extra.get("enterprise_id"), "team")
        finally:
            conn.close()


class MiniMaxTests(_support.IsolatedCase):
    def test_local_accounts_and_current_selection(self) -> None:
        auth_path = os.path.join(self.root, "auth", "prod", "cn", "mcode-public", "auth.json")
        _support.write_json(auth_path, {
            "schemaVersion": 1,
            "records": {
                "key-old": {"clientId": "mcode-public", "accessToken": "tok-old",
                            "refreshToken": "ref-old", "expiresAtMs": _future() * 1000,
                            "userId": "u-old", "generation": 1},
                "key-new": {"clientId": "mcode-public", "accessToken": "tok-new",
                            "refreshToken": "ref-new", "expiresAtMs": _future(60) * 1000,
                            "userId": "u-new", "generation": 9},
            },
        })
        with mock.patch.dict(os.environ, {"MINIMAX_AUTH_JSON": auth_path}), \
                mock.patch.object(mm, "_local_identity", return_value={}):
            mm._LOCAL_CACHE.clear()
            rows = mm.read_local_accounts(force=True)
            self.assertEqual({r["uid"] for r in rows}, {"u-old", "u-new"})
            self.assertTrue(all(r["source"] == "local" for r in rows))
            best = mm.current_local_account(force=True)
            self.assertIsNotNone(best)
            self.assertEqual(best["uid"], "u-new")
            self.assertEqual(best["generation"], 9)

    def test_plan_tier_and_checkin_mocked(self) -> None:
        self.assertEqual(mm._normalize_minimax_tier("ultra"), "Ultra")
        self.assertEqual(mm._normalize_minimax_tier("Weird"), "Weird")
        acc = {"id": "mm1", "uid": "u1", "access_token": "tok", "expires_at": _future()}
        response = {"claimed": False}

        def fake_signed(a, method, path, extra_query=None, body=None, timeout=30):
            if "signin/status" in path:
                st = 3 if response["claimed"] else 2
                return 200, {"base_resp": {"status_code": 0}, "data": {"days": [
                    {"is_today": True, "status": st, "points": 30, "bonus_points": 5,
                     "day_no": 1}]}}
            if "signin/claim" in path:
                response["claimed"] = True
                return 200, {"base_resp": {"status_code": 0}, "data": {
                    "claim_result": 1, "points": 30,
                    "panel": {"days": [
                        {"is_today": True, "status": 3, "points": 30, "bonus_points": 5,
                         "day_no": 1}]}}}
            return 200, {"base_resp": {"status_code": 0}, "data": {}}

        with mock.patch.object(mm, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(mm, "_signed_req", side_effect=fake_signed), \
                mock.patch.object(mm, "quota", return_value={"quota": {"status": "available", "data": {}}}):
            st = mm.status_for(acc)
            self.assertTrue(st["ok"] and st["today_claimable"] and st["active"])
            self.assertEqual(st["today_credit"], 35)
            res = mm.checkin_account("minimaxcode", acc)
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["credit"], 30)
            again = mm.checkin_account("minimaxcode", acc)
            self.assertEqual(again["status"], "already_checked")

    def test_quota_mocked(self) -> None:
        acc = {"id": "mm1", "uid": "u1", "access_token": "tok", "expires_at": _future()}
        now_ms = int(time.time() * 1000)
        details = [
            {"remaining_amount": 10, "granted_amount": 50, "consumed_amount": 40,
             "expire_at_ms": now_ms + 10 * 86400 * 1000, "credit_type": 1},
            {"remaining_amount": 2, "granted_amount": 5, "consumed_amount": 3,
             "expire_at_ms": now_ms - 1000, "credit_type": 0},
        ]
        snapshot = {
            "userResource": {"data": {"details": details}},
            "membership": {
                "subscription_type": "monthly", "token_plan_tier": "Plus",
                "op_credit_summary": {"total_remaining_amount": 10,
                                      "purchased_remaining_amount": 10,
                                      "free_remaining_amount": 0},
            },
            "workspace": {"workspace_id": 1},
            "errors": {"workspace": "", "membership": "", "credits": ""},
        }
        with mock.patch.object(mm, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(mm, "fetch_usage_snapshot", return_value=snapshot):
            q = mm.quota(acc)
        self.assertNotIn("error", q)
        data = (q.get("quota") or {}).get("data") or {}
        self.assertEqual(data.get("remainingCredits"), 10.0)
        self.assertEqual(data.get("plan"), "Plus")
        self.assertEqual(data.get("purchasedCredits"), 10.0)
        self.assertEqual(data.get("totalCredits"), 50.0)
        self.assertEqual(len(data.get("packages") or []), 1)
        self.assertEqual(data["packages"][0]["remaining"], 10.0)


class XiaohuanxiongTests(_support.IsolatedCase):
    def test_account_from_payload_and_token_parsing(self) -> None:
        tok = _support.fake_jwt({"sub": "x-sub-1", "exp": _future(), "name": "Raccoon"})
        acc = xiaohuanxiong._account_from_payload({"access_token": tok, "refresh_token": "rt"},
                                                   source="local")
        self.assertEqual(acc["uid"], "x-sub-1")
        self.assertEqual(acc["name"], "Raccoon")
        self.assertEqual(acc["source"], "local")
        self.assertEqual(acc["dedupe_key"], "x-sub-1")
        web = xiaohuanxiong.parse_token_input(tok)
        self.assertEqual(web["uid"], "x-sub-1")
        self.assertEqual(web["source"], "web")
        self.assertIsNone(xiaohuanxiong._account_from_payload({"foo": "bar"}))

    def test_plan_claim_status_and_cookie_helpers(self) -> None:
        cases = [
            ({"active_plan": {"type": "none"}}, "免费版"),
            ({"active_plan": {"type": "edu", "university_expired_at": "2099-01-01"}}, "教育版"),
            ({"active_plan": {"type": "edu", "university_expired_at": "2020-01-01"}}, "免费版"),
            ({"active_plan": {"type": "enterprise"}}, "企业版"),
            ({"active_plan": {"type": "subscription", "subscription_expired_at": "2099-01-01"}}, "个人升级版"),
            ({"active_plan": {"type": "subscription", "subscription_expired_at": "2020-01-01"}}, "免费版"),
            ({"active_plan": {"name": "个人升级版"}}, "个人升级版"),
        ]
        for office, expected in cases:
            self.assertEqual(xiaohuanxiong._plan_label_from_office(office), expected)
        self.assertEqual(xiaohuanxiong._claim_status(
            {"daily_point_claim": {"enabled": True, "status": "claimable", "points": 300}}),
            ("claimable", 300.0))
        self.assertEqual(xiaohuanxiong._claim_status(
            {"daily_point_claim": {"enabled": False, "status": "claimable"}}), ("", None))
        import hashlib
        host = ".xiaohuanxiong.com"
        plain = hashlib.sha256(host.encode()).digest() + b"secret-cookie"
        self.assertEqual(xiaohuanxiong._strip_cookie_host_hash(plain, host), b"secret-cookie")
        self.assertEqual(xiaohuanxiong._strip_cookie_host_hash(b"raw", host), b"raw")
        self.assertEqual(xiaohuanxiong._decrypt_chromium_cookie_windows(b"v20abc", host, ""), "")

    def test_headers_for_local_and_web(self) -> None:
        acc = {"id": "x1", "uid": "u1", "access_token": "tok", "source": "local"}
        h = xiaohuanxiong._headers(acc)
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["X-Stainless-OS"], xiaohuanxiong._stainless_os())
        self.assertIn("X-Stainless-Arch", h)
        self.assertTrue(xiaohuanxiong._device_id(acc).startswith("dev"))
        web = xiaohuanxiong._headers({**acc, "source": "web"})
        self.assertEqual(web["authorization"], "Bearer tok")
        self.assertEqual(web["cookie"], "xhx_token=tok")

    def test_claim_api_request_proxies_with_full_headers_and_refreshes_once(self) -> None:
        """领取页经本机后端转发官方接口：请求头需带 Cookie 与网页端身份，鉴权失败先续期再重试。"""
        tok = _support.fake_jwt({"sub": "x-claim", "exp": _future()})
        acc = {"id": "x-claim", "uid": "x-claim", "access_token": tok, "refresh_token": "rt",
               "source": "web", "expires_at": _future()}
        calls = []

        def fake_send(account, method, url, data, timeout, heartbeat):
            calls.append({"account": dict(account), "method": method, "url": url, "data": data})
            return {"ok": True, "data": {}, "raw": {"code": 0, "data": {"claim_token": "ct"}}}

        ensure_calls = []

        def fake_ensure(account, force=False):
            ensure_calls.append(force)
            return {"ok": True, "refreshed": force}

        with mock.patch.object(xiaohuanxiong, "_send_once", side_effect=fake_send), \
                mock.patch.object(xiaohuanxiong, "find_account", return_value=dict(acc)), \
                mock.patch.object(xiaohuanxiong, "_ensure_token", side_effect=fake_ensure):
            key = xiaohuanxiong.create_claim_session("x-claim")["key"]
            res = xiaohuanxiong.claim_api_request(key, "/api/web/points/v2/daily-claim/prepare", {})

        self.assertTrue(res["ok"])
        self.assertEqual(res["payload"]["data"]["claim_token"], "ct")
        self.assertFalse(res["auth_failed"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertTrue(calls[0]["url"].endswith("/api/web/points/v2/daily-claim/prepare"))
        # 浏览器无法设置的 Cookie / 网页端身份由后端补齐，官方才能校验通过。
        headers = xiaohuanxiong._headers(calls[0]["account"])
        self.assertEqual(headers["cookie"], f"xhx_token={tok}")
        self.assertEqual(headers["origin"], xiaohuanxiong.ORIGIN)

        # 会话无效与接口白名单
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=dict(acc)):
            self.assertFalse(xiaohuanxiong.claim_api_request("bad-key", "/api/web/points/v2/daily-claim", {})["ok"])
            self.assertFalse(xiaohuanxiong.claim_api_request(
                key, "/api/web/auth/v1/refresh", {})["ok"])

    def test_claim_config_does_not_expose_account_credentials(self) -> None:
        tok = _support.fake_jwt({"sub": "x-config", "exp": _future()})
        acc = {"id": "x-config", "uid": "x-config", "access_token": tok, "source": "local",
               "expires_at": _future()}
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=dict(acc)), \
                mock.patch.object(xiaohuanxiong, "_ensure_token", return_value={"ok": True}):
            key = xiaohuanxiong.create_claim_session("x-config")["key"]
            cfg = xiaohuanxiong.get_claim_config(key)
        self.assertTrue(cfg["ok"])
        self.assertNotIn("headers", cfg)
        raw = json.dumps(cfg, ensure_ascii=False)
        self.assertNotIn(tok, raw)
        self.assertNotIn("Bearer", raw)

    def test_claim_api_request_retries_after_auth_failure(self) -> None:
        """官方返回 200003 时先强制续期再重试一次；仍失败则标记 auth_failed 交由页面提示。"""
        acc = {"id": "x-claim2", "uid": "x-claim2", "access_token": "tok", "refresh_token": "rt",
               "source": "web", "expires_at": _future()}
        auth_fail = {"ok": False, "auth": True, "code": 200003,
                     "message": "小浣熊登录已过期", "raw": {"code": 200003, "message": "authorization_verify_error"}}
        ok_resp = {"ok": True, "data": {}, "raw": {"code": 0, "data": {"status": "claimed"}}}
        ensure_calls = []

        def fake_ensure(account, force=False):
            ensure_calls.append(force)
            return {"ok": True, "refreshed": force}

        with mock.patch.object(xiaohuanxiong, "find_account", return_value=dict(acc)), \
                mock.patch.object(xiaohuanxiong, "_ensure_token", side_effect=fake_ensure):
            with mock.patch.object(xiaohuanxiong, "_send_once", side_effect=[auth_fail, ok_resp]) as send:
                key = xiaohuanxiong.create_claim_session("x-claim2")["key"]
                res = xiaohuanxiong.claim_api_request(key, "/api/web/points/v2/daily-claim", {"claim_token": "ct"})
                self.assertTrue(res["ok"])
                self.assertEqual(res["payload"]["code"], 0)
                self.assertEqual(send.call_count, 2)
                self.assertIn(True, ensure_calls)  # 鉴权失败后强制续期一次

            with mock.patch.object(xiaohuanxiong, "_send_once", side_effect=[auth_fail, auth_fail]) as send:
                res = xiaohuanxiong.claim_api_request(key, "/api/web/points/v2/daily-claim", {"claim_token": "ct"})
                self.assertTrue(res["ok"])
                self.assertTrue(res["auth_failed"])
                self.assertEqual(res["payload"]["code"], 200003)
                self.assertEqual(send.call_count, 2)

    def test_local_auth_files_and_current_selection(self) -> None:
        old_path = os.path.join(self.root, "office-raccoon", "auth.json")
        new_path = os.path.join(self.root, "box-agent", "auth.json")
        _support.write_json(old_path, {
            "access_token": _support.fake_jwt({"sub": "u-old", "name": "Old", "exp": _future()}),
            "refresh_token": "rt-old",
        })
        _support.write_json(new_path, {
            "access_token": _support.fake_jwt({"sub": "u-new", "name": "New", "exp": _future()}),
            "refresh_token": "rt-new",
        })
        os.utime(old_path, (time.time() - 100, time.time() - 100))
        os.utime(new_path, (time.time(), time.time()))
        with mock.patch.object(xiaohuanxiong, "local_auth_paths", return_value=[old_path, new_path]):
            xiaohuanxiong._LOCAL_CACHE.clear()
            rows = xiaohuanxiong._read_auth_file_accounts(force=True)
            self.assertEqual({r["uid"] for r in rows}, {"u-old", "u-new"})
            best = xiaohuanxiong.current_local_account(force=True)
            self.assertEqual(best["uid"], "u-new")
            # 反转 mtime 后选择旧路径里的账号（仍只返回一个）
            os.utime(old_path, (time.time() + 5, time.time() + 5))
            xiaohuanxiong._LOCAL_CACHE.clear()
            best2 = xiaohuanxiong.current_local_account(force=True)
            self.assertEqual(best2["uid"], "u-old")

    def test_quota_mocked(self) -> None:
        acc = {"id": "xhx1", "uid": "xhx1", "access_token": "tok", "source": "local",
               "expires_at": _future()}

        def fake_req(a, method, path, body=None, timeout=20, heartbeat=False):
            if "balance" in path:
                return {"ok": True, "data": {"available_points": 123.5, "enterprise_topup_points": 0}}
            if "entitlement" in path:
                return {"ok": True, "data": {"office": {"active_plan": {
                    "type": "subscription", "subscription_expired_at": "2099-01-01"}}}}
            return {"ok": True, "data": {}}

        with mock.patch.object(xiaohuanxiong, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(xiaohuanxiong, "_request", side_effect=fake_req), \
                mock.patch.object(xiaohuanxiong, "_bills_items", return_value=([], "")), \
                mock.patch.object(xiaohuanxiong, "_account_created_ms", return_value=None):
            q = xiaohuanxiong.quota(acc)
        self.assertNotIn("error", q)
        data = (q.get("quota") or {}).get("data") or {}
        self.assertEqual(data.get("remainingCredits"), 123.5)
        self.assertEqual(data.get("plan"), "个人升级版")


if __name__ == "__main__":
    unittest.main()
