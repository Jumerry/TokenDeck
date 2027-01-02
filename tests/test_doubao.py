"""豆包桌面端接入测试：Cookie 读取、额度、签到、调度、导入导出与前端入口。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import threading
import time
import unittest
from datetime import date, timedelta
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import account_switch, accounts, cockpit, doubao, report, scheduler, store, transfer


def _make_cookie_db(path: str, rows: list[tuple]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
            "path TEXT, expires_utc INTEGER)"
        )
        con.executemany(
            "INSERT INTO cookies (host_key, name, value, encrypted_value, path, expires_utc) "
            "VALUES (?,?,?,?,?,?)",
            rows,
        )
        con.commit()
    finally:
        con.close()


def _exp_utc(unix_ts: int | None) -> int:
    if not unix_ts:
        return 0
    return int((int(unix_ts) + 11644473600) * 1_000_000)


def _write_profile(root: str, profile: str, rows: list[tuple]) -> None:
    _make_cookie_db(os.path.join(root, profile, "Cookies"), rows)


def _cookie_row(host: str, name: str, value: str, expires: int | None = None) -> tuple:
    return (host, name, value, b"", "/", _exp_utc(expires))


def _write_local_state(root: str, info: dict[str, dict], last_used: str = "Default") -> None:
    os.makedirs(root, exist_ok=True)
    state = {"profile": {"info_cache": info, "last_used": last_used}}
    with open(os.path.join(root, "Local State"), "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)


def _headers(uid: str, sid: str | None = None, extra: str = "") -> str:
    sid = sid or f"sid-{uid}"
    return f"sessionid={sid}; sessionid_ss={sid}; sid_guard={sid}|1; uid_tt=uid-{uid}{extra}"


class DoubaoTestBase(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.dc_root = os.path.join(self.root, "doubao-data")
        os.environ["DOUBAO_USER_DATA_DIR"] = self.dc_root
        self._profile_patcher = mock.patch.object(
            doubao, "_fetch_profile", return_value={"auth": False, "error": "offline"})
        self._profile_patcher.start()
        self.addCleanup(self._profile_patcher.stop)

    def make_default_profile(self, uid: str = "1001", sid: str = "sid-1001") -> None:
        _write_profile(self.dc_root, "Default", [
            _cookie_row(".doubao.com", "sessionid", sid),
            _cookie_row(".doubao.com", "sessionid_ss", sid),
            _cookie_row(".doubao.com", "sid_guard", f"{sid}|1"),
            _cookie_row(".doubao.com", "uid_tt", f"uid-{uid}"),
        ])
        _write_local_state(self.dc_root, {"Default": {"name": "工作", "active_time": 10}}, "Default")

    def save_imported(self, uid: str = "1001", name: str = "豆包测试", header: str | None = None,
                      expires_at: int = 0) -> dict:
        header = header or _headers(uid)
        cookies = doubao.parse_cookie_header(header)
        ck, cu = doubao.cookie_fingerprint(cookies)
        item = {
            "dedupe_key": uid, "account_id": uid, "uid": uid, "name": name,
            "email": "", "access_token": header, "refresh_token": "",
            "token_type": "Cookie", "expires_at": expires_at,
            "extra": {"region": "cn", "source": "json", "cookie_key": ck, "cookie_uid": cu},
        }
        conn = store.connect()
        try:
            store.save_imported_account(conn, doubao.PLATFORM, item)
        finally:
            conn.close()
        return item


class DoubaoCookieAndAccountTests(DoubaoTestBase):
    def test_cookie_parsing_and_input_variants(self) -> None:
        ck = doubao.parse_cookie_header("Cookie: sessionid=abc; sid_guard=abc|1; uid_tt=u1")
        self.assertEqual(ck["sessionid"], "abc")
        self.assertEqual(ck["uid_tt"], "u1")
        for raw in (
            "sessionid=abc; uid_tt=u1",
            {"cookie": "sessionid=abc; uid_tt=u1"},
            {"cookies": [{"name": "sessionid", "value": "abc"}, {"name": "uid_tt", "value": "u1"}]},
            {"sessionid": "abc", "uid_tt": "u1"},
            {"id": "42", "uid": "42", "name": "导出账号", "access_token": "sessionid=abc; uid_tt=u1"},
        ):
            acc = doubao.parse_token_input(raw)
            self.assertIsNotNone(acc, raw)
            self.assertEqual(acc["token_type"], "Cookie")
            self.assertIn("sessionid=abc", acc["access_token"])
            self.assertTrue(acc["extra"].get("cookie_key"))
            self.assertEqual(acc["extra"].get("cookie_uid"), "u1")
        acc = doubao.parse_token_input({"id": "42", "name": "N", "access_token": "sessionid=abc"})
        self.assertEqual(acc["uid"], "42")
        self.assertEqual(acc["name"], "N")
        self.assertIsNone(doubao.parse_token_input({"ttwid": "only-anon"}))
        self.assertIsNone(doubao.parse_token_input("ttwid=only-anon"))

    def test_cookie_text_detection_and_access_token_without_sessionid(self) -> None:
        for text in ("sid_tt=abc; uid_tt=u1", "sid_guard=abc|1", "cookie: sid_ucp_v1=abc", "uid_tt=u1"):
            self.assertTrue(doubao.looks_like_cookie_text(text), text)
        self.assertFalse(doubao.looks_like_cookie_text("ttwid=only-anon"))
        acc = doubao.parse_token_input({"id": "42", "name": "N", "access_token": "sid_tt=abc; uid_tt=u1"})
        self.assertIsNotNone(acc)
        self.assertEqual(acc["uid"], "42")
        self.assertIn("sid_tt=abc", acc["access_token"])
        # 豆包不支持直接切号，返回明确提示
        sw = account_switch.switch_account(doubao.PLATFORM, "42")
        self.assertFalse(sw.get("ok"))
        self.assertIn("Cookie", sw.get("error", ""))

    def test_local_profiles_scan_current_and_host_filter(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        _write_profile(self.dc_root, "Profile 3", [
            _cookie_row(".doubao.com", "sessionid", "sid-2002"),
            _cookie_row(".doubao.com", "sid_guard", "sid-2002|1"),
            _cookie_row(".doubao.com", "uid_tt", "uid-2002"),
            _cookie_row(".feishu.cn", "sessionid", "feishu-should-not-read"),
        ])
        _write_local_state(self.dc_root, {
            "Default": {"name": "工作", "active_time": 10},
            "Profile 3": {"name": "Zyc", "active_time": 20},
        }, "Default")
        rows = doubao.read_local_accounts(force=True)
        self.assertEqual(len(rows), 2)
        names = {r["name"] for r in rows}
        self.assertEqual(names, {"工作", "Zyc"})
        headers = " ".join(r["access_token"] for r in rows)
        self.assertNotIn("feishu", headers)
        cur = doubao.current_local_account(force=True)
        self.assertEqual(cur["profile"], "Default")
        self.assertEqual(cur["extra"]["cookie_uid"], "uid-1001")
        # 按 uid_tt 找到当前账号
        cur_ids = doubao.account_ids_for_local(cur)
        self.assertTrue(any(x.startswith(doubao._FALLBACK_UID_PREFIX) for x in cur_ids) or "1001" in cur_ids)

    def test_current_local_account_does_not_fetch_profile(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        doubao.clear_cache()
        with mock.patch.object(doubao, "_fetch_profile", side_effect=AssertionError("unexpected network")):
            cur = doubao.current_local_account(force=True)
        self.assertIsNotNone(cur)
        self.assertEqual(cur["extra"]["cookie_uid"], "uid-1001")
        self.assertEqual(cur["profile"], "Default")

    def test_profile_identity_enrichment_and_fallback(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        with mock.patch.object(doubao, "_fetch_profile", return_value={
            "uid": "77001", "name": "真实昵称", "avatar": "https://a/b.png",
        }):
            rows = doubao.read_local_accounts(force=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uid"], "77001")
        self.assertEqual(rows[0]["id"], "77001")
        self.assertEqual(rows[0]["name"], "真实昵称")
        self.assertEqual(rows[0]["extra"]["avatar"], "https://a/b.png")
        self.assertEqual(rows[0]["extra"]["cookie_uid"], "uid-1001")

        acc = doubao.parse_token_input("sessionid=s1; uid_tt=u99")
        self.assertTrue(doubao._is_fallback_uid(acc["uid"]))
        with mock.patch.object(doubao, "_fetch_profile", return_value={"uid": "88001", "name": "导入昵称"}):
            enriched = doubao.enrich_account(acc)
        self.assertEqual(enriched["uid"], "88001")
        self.assertEqual(enriched["name"], "导入昵称")

    def test_local_and_imported_merge_dedupes_by_cookie_fingerprint(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        self.save_imported("77001", "豆包正式名", _headers("77001", "sid-1001"))
        rows = doubao.read_accounts(force=True)
        self.assertEqual(len(rows), 1)
        acc = rows[0]
        self.assertEqual(acc["uid"], "77001")
        self.assertEqual(acc["name"], "豆包正式名")
        self.assertEqual(acc["source"], "local")
        self.assertTrue(acc["access_token"].startswith("sessionid=sid-1001"))

    def test_expired_session_cookie_marked_not_sent(self) -> None:
        past = int(time.time()) - 3600
        _write_profile(self.dc_root, "Default", [
            _cookie_row(".doubao.com", "sessionid", "sid-old", past),
            _cookie_row(".doubao.com", "uid_tt", "uid-old", int(time.time()) + 3600),
        ])
        _write_local_state(self.dc_root, {"Default": {"name": "旧账号"}}, "Default")
        rows = doubao.read_local_accounts(force=True)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["expired"])
        self.assertNotIn("sessionid=", rows[0]["access_token"])
        self.assertIn("uid_tt=uid-old", rows[0]["access_token"])

    def test_macos_cookie_decrypt_with_host_hash_and_custom_prefix(self) -> None:
        from wooldash import local_crypto
        host = ".doubao.com"
        pw = "secret-key"
        key = hashlib.pbkdf2_hmac("sha1", pw.encode(), b"saltysalt", 1003, 16)

        def enc(plain: bytes) -> bytes:
            return b"v10" + local_crypto.aes128_cbc_encrypt(key, b" " * 16, plain)

        blob1 = enc(hashlib.sha256(host.encode()).digest() + b"my-cookie")
        self.assertEqual(doubao._decrypt_chromium_cookie_macos(blob1, host, pw), "my-cookie")
        blob2 = enc(b"\xff" * 32 + b"custom-prefix-cookie")
        self.assertEqual(doubao._decrypt_chromium_cookie_macos(blob2, host, pw), "custom-prefix-cookie")

    def test_windows_cookie_decrypt_v10_and_v20(self) -> None:
        from wooldash import aesgcm
        key = b"k" * 32

        def fake_key(_root):
            return key

        value = "win-cookie-value"
        nonce = b"n" * 12
        blob = b"v10" + nonce + aesgcm.encrypt(key, nonce, value.encode())
        with mock.patch.object(doubao, "_windows_cookie_key", side_effect=fake_key):
            self.assertEqual(doubao._decrypt_chromium_cookie_windows(blob, ".doubao.com", "/x"), value)
            self.assertEqual(doubao._decrypt_chromium_cookie_windows(b"v20abc", ".doubao.com", "/x"), "")

    def test_windows_user_data_root_detection(self) -> None:
        la = os.path.join(self.root, "win-local")
        dc = os.path.join(la, "Doubao")
        self.make_default_profile_in(dc)
        saved_env = os.environ.get("DOUBAO_USER_DATA_DIR")
        os.environ.pop("DOUBAO_USER_DATA_DIR", None)
        os.environ["LOCALAPPDATA"] = la
        try:
            with mock.patch.object(doubao.os, "name", "nt"), \
                    mock.patch.object(doubao.sys, "platform", "win32"):
                roots = doubao.user_data_roots()
                self.assertTrue(any(os.path.normpath(r) == os.path.normpath(dc) for r in roots), roots)
                dbs = doubao._profile_dbs()
                expected_tail = os.path.normpath(os.path.join("Default", "Cookies"))
                self.assertTrue(any(os.path.normpath(db).endswith(expected_tail) for _p, db, _r in dbs), dbs)
        finally:
            if saved_env is not None:
                os.environ["DOUBAO_USER_DATA_DIR"] = saved_env

    def make_default_profile_in(self, root: str) -> None:
        _write_profile(root, "Default", [
            _cookie_row(".doubao.com", "sessionid", "sid-1001"),
            _cookie_row(".doubao.com", "uid_tt", "uid-1001"),
        ])
        _write_local_state(root, {"Default": {"name": "工作"}}, "Default")


class DoubaoCheckinTests(DoubaoTestBase):
    def _detail(self, checked: bool = False, days: int = 5, reward: int = 200) -> dict:
        data = {
            "tasks": [
                {"campaign_code": "daily_signin", "task_kind": "daily_signin",
                 "task_status": 3, "title": "每日签到",
                 "daily_checkin": {
                     "checked_in_today": checked,
                     "continuous_days": days,
                     "total_days": 11,
                     "last_checkin_date": "2027-01-01",
                     "reward": {"reward_amount": reward, "reward_type": "quota_grant"},
                 }},
            ],
            "progress": {"total_amount": 3400},
        }
        return {"ok": True, "code": 0, "data": data, "raw": {"code": 0, "msg": "", "data": data}}

    def test_status_for_parses_detail_variants(self) -> None:
        with mock.patch.object(doubao, "_request", return_value=self._detail(True)):
            st = doubao.status_for({"id": "1", "access_token": _headers("1")})
        self.assertTrue(st["ok"])
        self.assertTrue(st["today_checked_in"])
        self.assertEqual(st["status"], "already_checked")
        self.assertEqual(st["today_credit"], 200)
        self.assertEqual(st["streak_days"], 5)
        self.assertEqual(st["total_days"], 11)
        self.assertEqual(st["total_earned"], 3400)

        with mock.patch.object(doubao, "_request", return_value=self._detail(False)):
            st2 = doubao.status_for({"id": "1", "access_token": _headers("1")})
        self.assertFalse(st2["today_checked_in"])
        self.assertTrue(st2["active"])
        self.assertEqual(st2["status"], "active")

        no_task = {"ok": True, "code": 0, "data": {"tasks": [], "progress": {}}, "raw": {}}
        with mock.patch.object(doubao, "_request", return_value=no_task):
            st3 = doubao.status_for({"id": "1", "access_token": _headers("1")})
        self.assertTrue(st3["ok"])
        self.assertFalse(st3["active"])
        self.assertEqual(st3["status"], "inactive")
        self.assertTrue(st3["terminal"])

        closed = {"ok": False, "auth": False, "official_client_required": True,
                  "code": 710010702, "message": "closed", "raw": {}}
        with mock.patch.object(doubao, "_request", return_value=closed):
            st4 = doubao.status_for({"id": "1", "access_token": _headers("1")})
        self.assertFalse(st4["ok"])
        self.assertTrue(st4["service_error"])

        auth = {"ok": False, "auth": True, "code": 710012001, "message": "登录已过期", "raw": {}}
        with mock.patch.object(doubao, "_request", return_value=auth):
            st5 = doubao.status_for({"id": "1", "access_token": _headers("1")})
        self.assertFalse(st5["ok"])
        self.assertTrue(st5["auth"])

    def test_checkin_already_checked_skips_write(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        with mock.patch.object(doubao, "_request", side_effect=[self._detail(True)]) as req:
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "already_checked")
        self.assertEqual(req.call_count, 1)

    def test_checkin_success_sends_click_and_one_claim(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        calls: list[tuple[str, str]] = []

        def fake_req(acc_, method, path, body=None, **kw):
            calls.append((method, path))
            if path == doubao.DETAIL_PATH:
                checked = any(p == doubao.CHECKIN_PATH for _m, p in calls)
                return self._detail(checked, days=6)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                self.assertEqual(body, {"scene": doubao.CAMPAIGN_GROUP})
                return {"ok": True, "code": 0, "data": {"checked_in": True, "reward_amount": 200, "checked_in_today": True}, "raw": {}}
            raise AssertionError(path)

        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["credit"], 200)
        self.assertEqual(res["streak_days"], 6)
        self.assertEqual(calls.count(("POST", doubao.CHECKIN_PATH)), 1)
        self.assertEqual(calls.count(("POST", doubao.REPORT_PATH)), 1)

    def test_checkin_idempotent_and_biz_error(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": True, "code": 0, "data": {"idempotent": True, "reward_amount": 200}, "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "already_checked")

        def fake_biz_error(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": True, "code": 0, "data": {"biz_error": {"code": 1234, "message": "活动太火爆"}}, "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_biz_error):
            res2 = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], "failed")
        self.assertTrue(res2["terminal"])
        self.assertIn("活动太火爆", res2["message"])

    def test_checkin_explicit_false_and_reward_only_confirmation(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}

        def fake_false(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": True, "code": 0, "data": {"checked_in": False, "reward_amount": 200}, "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_false) as req:
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertFalse(res["terminal"])
        self.assertEqual(sum(1 for c in req.call_args_list if c[0][2] == doubao.CHECKIN_PATH), 1)

        # 响应只有 reward_amount 且未带入账标志：详情仍显示未签时不能判成功
        with mock.patch.object(doubao, "_request", side_effect=lambda a, m, p, b=None, **kw: (
                self._detail(False) if p == doubao.DETAIL_PATH else
                ({"ok": True, "code": 0, "data": {}, "raw": {}} if p == doubao.REPORT_PATH else
                 {"ok": True, "code": 0, "data": {"reward_amount": 200}, "raw": {}}))):
            res_false = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertFalse(res_false["ok"])
        self.assertEqual(res_false["status"], "failed")

        # 详情确认已签（最终一致）时，reward-only 响应可以复核为成功
        state = {"checked": False}
        def fake_reward(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(state["checked"])
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                state["checked"] = True
                return {"ok": True, "code": 0, "data": {"reward_amount": 200}, "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_reward):
            res_ok = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["status"], "success")
        self.assertEqual(res_ok["credit"], 200)

    def test_biz_error_error_code_fallback_and_official_client_recheck(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        state = {"checked": False}

        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(state["checked"])
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                state["checked"] = True
                return {"ok": True, "code": 0,
                        "data": {"biz_error": {"code": None, "error_code": 710010702, "message": "活动关闭"}},
                        "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "already_checked")
        self.assertEqual(res["message"], "今日已签到")

        state["checked"] = False
        def fake_closed(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": True, "code": 0,
                        "data": {"biz_error": {"error_code": "710010702", "message": "活动关闭"}},
                        "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_closed):
            res_closed = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res_closed["ok"])
        self.assertEqual(res_closed["status"], "inactive")
        self.assertTrue(res_closed["manual_required"])
        self.assertFalse(res_closed["retryable"])
        self.assertTrue(res_closed["terminal"])
        self.assertIn("豆包电脑版", res_closed["message"])

    def test_checkin_official_client_required_and_recheck(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": False, "auth": False, "official_client_required": True,
                        "code": 710010702, "message": "系统错误", "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "inactive")
        self.assertTrue(res["manual_required"])
        self.assertFalse(res["retryable"])
        self.assertTrue(res["terminal"])
        self.assertIn("710010702", res["message"])

        state = {"checked": False, "checkin_called": 0}
        def fake_after(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                if not state["checked"] and state["checkin_called"]:
                    state["checkin_called"] += 1
                return self._detail(state["checked"])
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                state["checked"] = True
                state["checkin_called"] += 1
                return {"ok": False, "auth": False, "official_client_required": True,
                        "code": 710010702, "message": "系统错误", "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_after):
            res2 = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["status"], "already_checked")

    def test_checkin_auth_error_and_network_recheck(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        def fake_auth(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                return self._detail(False)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": False, "auth": True, "code": 710012001, "message": "登录已过期", "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_auth):
            res = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertFalse(res["ok"])
        self.assertTrue(res["auth"])
        self.assertEqual(res["status"], "invalid")

        calls = []
        def fake_net(acc_, method, path, body=None, **kw):
            calls.append(path)
            if path == doubao.DETAIL_PATH:
                return self._detail(any(p == doubao.CHECKIN_PATH for p in calls))
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                return {"ok": False, "network": True, "message": "timeout", "code": 0, "raw": {}}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_net):
            res2 = doubao.checkin_account(doubao.PLATFORM, acc)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["status"], "success")
        self.assertIn("复核", res2["message"])
        self.assertEqual(calls.count(doubao.CHECKIN_PATH), 1)

    def test_checkin_concurrent_lock_single_write(self) -> None:
        acc = {"id": "1001", "uid": "1001", "name": "N", "access_token": _headers("1001")}
        state = {"checked": False, "claims": 0, "lock": threading.Lock()}

        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.DETAIL_PATH:
                time.sleep(0.02)
                with state["lock"]:
                    checked = state["checked"]
                return self._detail(checked)
            if path == doubao.REPORT_PATH:
                return {"ok": True, "code": 0, "data": {}, "raw": {}}
            if path == doubao.CHECKIN_PATH:
                with state["lock"]:
                    state["claims"] += 1
                    state["checked"] = True
                return {"ok": True, "code": 0, "data": {"checked_in": True, "reward_amount": 200}, "raw": {}}
            raise AssertionError(path)

        results = []
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            threads = [threading.Thread(target=lambda: results.append(
                doubao.checkin_account(doubao.PLATFORM, acc))) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(state["claims"], 1)
        self.assertTrue(all(r.get("ok") for r in results))

    def test_persist_status(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, "doubao", [{"id": "1001", "name": "N", "plan": "免费体验", "tags": []}], {})
            doubao.persist_status(conn, {
                "1001": {**self._detail(True), **doubao._parse_detail(self._detail(True)["data"])},
            })
            st = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(st.get("status"), "already_checked")
            self.assertEqual(st.get("credit"), 200)
            doubao.persist_status(conn, {"1001": {"ok": False, "auth": True, "message": "登录已过期"}})
            q = (store.load_accounts(conn).get("doubao") or [{}])[0].get("quota") or {}
            self.assertEqual(q.get("status"), "invalid")
        finally:
            conn.close()

    def test_manual_state_survives_status_refresh_and_legacy_view(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, "doubao", [{"id": "1001", "name": "N", "plan": "免费体验", "tags": []}], {})
            manual = doubao._official_client_required_result(
                doubao.SIGNIN_OFFICIAL_CLIENT_CODE, "系统错误")
            doubao.persist_status(conn, {"1001": manual})
            st = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(st.get("status"), "inactive")
            self.assertTrue(st.get("manual_required"))
            self.assertTrue(st.get("terminal"))
            self.assertFalse(st.get("retryable"))
            self.assertEqual(st.get("message"), doubao.SIGNIN_OFFICIAL_CLIENT_MESSAGE)

            # 账号状态刷新读到「今日未签到、活动可参与」时，不能清掉当天的手动终态。
            doubao.persist_status(conn, {"1001": {
                "ok": True, "active": True, "today_checked_in": False,
                "status": "active", "today_claimable": True, "message": "",
            }})
            st2 = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(st2.get("status"), "inactive")
            self.assertTrue(st2.get("manual_required"))
            self.assertEqual(st2.get("message"), doubao.SIGNIN_OFFICIAL_CLIENT_MESSAGE)

            # 官方客户端手动签到后，状态刷新转为已签到并清掉手动标记。
            doubao.persist_status(conn, {"1001": {
                "ok": True, "active": True, "today_checked_in": True, "today_credit": 200,
                "status": "already_checked", "message": "今日已签到",
            }})
            st3 = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(st3.get("status"), "already_checked")
            self.assertFalse(st3.get("manual_required"))
            self.assertFalse(st3.get("terminal"))

            # 旧版本落库的 710010702（服务端「系统错误」或含错误码文案）按需手动签到展示。
            legacy = {"date": date.today().isoformat(), "status": "inactive", "message": "系统错误"}
            view = doubao.stored_checkin_view(legacy)
            self.assertTrue(view.get("manual_required"))
            self.assertEqual(view.get("message"), doubao.SIGNIN_OFFICIAL_CLIENT_MESSAGE)
            no_task = {"status": "inactive",
                       "message": "该豆包账号没有「每日签到」任务（工作版/企业账号可能不提供）"}
            self.assertFalse(doubao.is_official_client_required_state(no_task))
            self.assertFalse(doubao.stored_checkin_view(no_task).get("manual_required"))
        finally:
            conn.close()


class DoubaoQuotaAndSchedulerTests(DoubaoTestBase):
    def _summary(self) -> dict:
        return {
            "ok": True, "code": 0,
            "data": {
                "quota_remaining_amount": "3,354",
                "quota_blance_usage": [
                    {"category": 3, "title": "赠送", "total_amount": "3,400", "used_amount": "46", "used_percent": 1},
                ],
                "current_subscription": {
                    "display": {"product_name": "个人订阅", "short_name": "免费体验"},
                    "end_time": int(time.time() * 1000) + 30 * 86400 * 1000,
                },
                "member_info": {"hasActiveSubscription": False, "hasEnterpriseSubscription": False, "usr_type": 1},
            },
            "raw": {},
        }

    def _overview(self) -> dict:
        now_ms = int(time.time() * 1000)
        return {
            "ok": True, "code": 0,
            "data": {
                "quota_balance_overview": {
                    "top_items": [
                        {"category": 3, "display_name": "每日签到赠送", "end_time": now_ms + 86400 * 1000,
                         "total_amount": "400", "used_amount": "52"},
                        {"category": 3, "display_name": "每日签到赠送", "end_time": now_ms + 3600 * 1000,
                         "total_amount": "200", "used_amount": "0"},
                        {"category": 3, "display_name": "已过期", "end_time": now_ms - 1000,
                         "total_amount": "100", "used_amount": "0"},
                    ],
                },
            },
            "raw": {},
        }

    def test_quota_parses_summary_and_overview(self) -> None:
        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.QUOTA_SUMMARY_PATH:
                self.assertEqual(body, {"product_line": "membership"})
                return self._summary()
            if path == doubao.QUOTA_OVERVIEW_PATH:
                return self._overview()
            raise AssertionError(path)
        acc = {"id": "1001", "access_token": _headers("1001")}
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            raw = doubao.quota(acc)
        self.assertEqual(raw["quota"]["status"], "available")
        data = raw["quota"]["data"]
        self.assertEqual(data["remainingCredits"], 3354)
        self.assertEqual(data["totalCredits"], 3400)
        self.assertEqual(data["plan"], "免费体验")
        names = [p["name"] for p in data["packages"]]
        self.assertEqual(names, ["每日签到赠送", "每日签到赠送"])
        self.assertGreater(data["expiring_soon"], 0)
        self.assertTrue(data["earliestExpiryAtMs"])
        sq = cockpit.summarize_quota(doubao.PLATFORM, raw)
        self.assertEqual(sq["remaining"], 3354)
        self.assertEqual(sq["total"], 3400)
        self.assertEqual(sq["packages"], 2)
        self.assertTrue(sq["next_expiry"])

    def test_quota_fallback_without_overview_and_errors(self) -> None:
        def fake_req(acc_, method, path, body=None, **kw):
            if path == doubao.QUOTA_SUMMARY_PATH:
                return self._summary()
            if path == doubao.QUOTA_OVERVIEW_PATH:
                return {"ok": False, "auth": False, "code": 500, "message": "overview failed"}
            raise AssertionError(path)
        with mock.patch.object(doubao, "_request", side_effect=fake_req):
            raw = doubao.quota({"id": "1001", "access_token": _headers("1001")})
        self.assertEqual(raw["quota"]["data"]["remainingCredits"], 3354)
        self.assertEqual([p["name"] for p in raw["quota"]["data"]["packages"]], ["赠送"])

        auth_res = {"ok": False, "auth": True, "code": 710012001, "message": "登录已过期"}
        with mock.patch.object(doubao, "_request", return_value=auth_res):
            bad = doubao.quota({"id": "1001", "access_token": _headers("1001")})
        self.assertTrue(bad["auth"])
        self.assertEqual(bad["quota"]["status"], "invalid")

        other = doubao._parse_response({"code": 710022004, "msg": "other"}, 200)
        self.assertFalse(other["ok"])
        self.assertNotIn("risk", other)
        auth = doubao._parse_response({"code": 710012001}, 200)
        self.assertTrue(auth["auth"])
        guard = doubao._parse_response({"code": 710010702, "msg": "系统错误"}, 200)
        self.assertTrue(guard["official_client_required"])
        self.assertIn("豆包电脑版", guard["message"])
        ok = doubao._parse_response({"code": 0, "data": {"x": 1}}, 200)
        self.assertTrue(ok["ok"])

    def test_scheduler_manual_skip_and_official_client_manual_terminal(self) -> None:
        self.save_imported("1001", "豆包测试", _headers("1001"))
        conn = store.connect()
        try:
            mock_sq = {"status": "available", "remaining": 100, "total": 200, "packages": 1,
                       "raw": {"plan": "免费体验"}, "updated_at": "2027-01-01 10:00"}
            with mock.patch.object(doubao, "checkin_account", return_value={
                "ok": True, "status": "success", "active": True, "today_checked_in": True,
                "credit": 200, "streak_days": 6, "total_days": 12, "message": "签到成功 +200 额度",
            }) as claim, mock.patch.object(doubao, "quota", return_value={
                "quota": {"data": {"remainingCredits": 100, "totalCredits": 200, "packages": []}}}), \
                    mock.patch("wooldash.cockpit.summarize_quota", return_value=mock_sq):
                first = scheduler.run_ro_checkin(conn, doubao.PLATFORM, "1001", action="manual")
                second = scheduler.run_ro_checkin(conn, doubao.PLATFORM, "1001", action="manual")
            self.assertTrue(first["ok"])
            self.assertEqual(first["status"], "success")
            self.assertTrue(second.get("skipped"))
            self.assertEqual(claim.call_count, 1)
            state = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(state.get("status"), "success")
            self.assertEqual(state.get("credit"), 200)

            # 官方校验失败落为需手动状态：当天不自动重复请求领取接口。
            today = date.today().isoformat()
            cfg, err = accounts.set_checkin_config(conn, {
                "enabled": True, "window_start": 0, "window_end": 1440,
                "max_retries": 0, "retry_interval": 5,
            }, doubao.PLATFORM)
            self.assertIsNone(err)
            store.meta_set(conn, accounts.RO_SCHEDULE_KEY,
                           json.dumps({"doubao::1001": {"minute": 0, "date": today}}))
            store.clear_ro_checkin_state(conn, doubao.PLATFORM, "1001")
            scheduler.reset_state()
            acc_obj = {
                "id": "1001", "uid": "1001", "name": "豆包测试", "access_token": _headers("1001"),
            }
            with mock.patch.object(scheduler, "_ro_accounts",
                                   side_effect=lambda plat, force=False: [acc_obj] if plat == "doubao" else []), \
                    mock.patch.object(doubao, "checkin_account", return_value={
                        "ok": True, "status": "inactive", "active": False, "today_checked_in": False,
                        "manual_required": True, "retryable": False, "terminal": True,
                        "message": doubao.SIGNIN_OFFICIAL_CLIENT_MESSAGE}) as auto_claim:
                scheduler._tick(conn)
                scheduler._tick(conn)
            self.assertEqual(auto_claim.call_count, 1)
            st2 = store.ro_checkin_state(conn).get("doubao::1001") or {}
            self.assertEqual(st2.get("status"), "inactive")
            self.assertTrue(st2.get("manual_required"))
            self.assertTrue(st2.get("terminal"))
            self.assertFalse(st2.get("retryable"))
            self.assertIn("豆包电脑版", st2.get("message") or "")
            with mock.patch.object(
                    doubao, "checkin_account", side_effect=AssertionError("不应再次请求领取接口")):
                manual = scheduler.run_ro_checkin(
                    conn, doubao.PLATFORM, "1001", action="manual")
            self.assertTrue(manual.get("manual_required"))
            self.assertEqual(manual.get("status"), "inactive")
        finally:
            conn.close()

    def test_legacy_system_error_state_skips_claim_and_returns_manual_hint(self) -> None:
        self.save_imported("1001", "豆包测试", _headers("1001"))
        conn = store.connect()
        try:
            today = date.today().isoformat()
            store.set_ro_checkin_state(conn, doubao.PLATFORM, "1001", today,
                                       "inactive", None, "系统错误")
            with mock.patch.object(
                    doubao, "checkin_account", side_effect=AssertionError("不应再次请求领取接口")):
                manual = scheduler.run_ro_checkin(conn, doubao.PLATFORM, "1001", action="manual")
                out = scheduler.run_ro_all(conn, doubao.PLATFORM, action="manual")
            self.assertTrue(manual.get("ok"))
            self.assertTrue(manual.get("skipped"))
            self.assertTrue(manual.get("manual_required"))
            self.assertEqual(manual.get("status"), "inactive")
            self.assertIn("豆包电脑版", manual.get("message") or "")
            rows = [r for r in out if r.get("account_id") == "1001"]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0].get("manual_required"))
            self.assertIn("手动签到", rows[0].get("message") or "")
        finally:
            conn.close()

    def test_retryable_inactive_is_not_locked_for_day(self) -> None:
        self.save_imported("1001", "豆包测试", _headers("1001"))
        conn = store.connect()
        try:
            store.set_ro_checkin_state(
                conn, doubao.PLATFORM, "1001", date.today().isoformat(),
                "inactive", None, "活动暂未开放",
                extra={"manual_required": False, "terminal": False, "retryable": True})
            self.assertEqual(scheduler._ro_done_status(conn, doubao.PLATFORM, "1001"), "")
            with mock.patch.object(doubao, "checkin_account", return_value={
                    "ok": True, "status": "success", "active": True, "today_checked_in": True,
                    "credit": 200, "message": "签到成功"}) as claim, \
                    mock.patch.object(doubao, "quota", return_value={
                        "quota": {"data": {"remainingCredits": 100, "totalCredits": 200,
                                           "packages": []}}}), \
                    mock.patch("wooldash.cockpit.summarize_quota", return_value={
                        "status": "available", "remaining": 100, "total": 200, "packages": 1,
                        "raw": {"plan": "免费体验"}, "updated_at": "2027-01-01 10:00"}):
                res = scheduler.run_ro_checkin(conn, doubao.PLATFORM, "1001", action="manual")
            self.assertEqual(res.get("status"), "success")
            self.assertEqual(claim.call_count, 1)
        finally:
            conn.close()


class DoubaoTransferReportTests(DoubaoTestBase):
    def _fake_refresh_direct(self, conn, platform):
        rows = store.imported_accounts(conn, platform)
        store.save_accounts(
            conn, platform,
            [{"id": r["account_id"], "name": r["name"], "plan": "免费体验", "tags": []} for r in rows],
            {r["account_id"]: {"status": "available", "remaining": 10, "total": 20} for r in rows},
        )
        return {"refreshed": False, "accounts": len(rows)}

    def test_local_import_list_and_save(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        _write_profile(self.dc_root, "Profile 3", [
            _cookie_row(".doubao.com", "sessionid", "sid-2002"),
            _cookie_row(".doubao.com", "sid_guard", "sid-2002|1"),
            _cookie_row(".doubao.com", "uid_tt", "uid-2002"),
        ])
        _write_local_state(self.dc_root, {
            "Default": {"name": "工作"}, "Profile 3": {"name": "Zyc"},
        }, "Default")
        with mock.patch.object(doubao, "_fetch_profile", side_effect=[
            {"uid": "1001", "name": "工作号"}, {"uid": "2002", "name": "个人号"},
        ]):
            conn = store.connect()
            try:
                info = {"platform": "doubao", "source": "local", "items": []}
                listed = transfer._list_importable_direct(conn, "doubao", info)
                self.assertTrue(listed.get("supported"))
                self.assertEqual(listed.get("total"), 2)
                self.assertEqual(len(listed["items"]), 2)
                self.assertEqual(listed["dir"], self.dc_root)
                ids = [it["cockpit_id"] for it in listed["items"]]
                with mock.patch.object(transfer, "_refresh_direct_after_import",
                                       side_effect=self._fake_refresh_direct):
                    res = transfer._import_direct(conn, "doubao", ids=ids, source="local")
                self.assertTrue(res.get("ok"), res)
                rows = store.imported_accounts(conn, "doubao")
                self.assertEqual(len(rows), 2)
                raw_con = sqlite3.connect(store.DB_PATH)
                try:
                    raw_val = raw_con.execute(
                        "SELECT access_token FROM imported_accounts WHERE platform='doubao' LIMIT 1"
                    ).fetchone()[0]
                finally:
                    raw_con.close()
                self.assertTrue(str(raw_val).startswith("enc:v1:"), "Cookie 应加密存储")
            finally:
                conn.close()

    def test_json_import_variants_export_and_masking(self) -> None:
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_direct_after_import",
                                   side_effect=self._fake_refresh_direct):
                res = transfer.import_payload(conn, "doubao", {
                    "id": "1001", "uid": "1001", "name": "豆包号",
                    "access_token": _headers("1001"),
                })
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(res.get("imported"), 1)
                # 重复导入保持原样
                again = transfer.import_payload(conn, "doubao", {
                    "id": "1001", "uid": "1001", "name": "豆包号",
                    "access_token": _headers("1001"),
                })
                self.assertTrue(again.get("ok"))
                self.assertEqual(again.get("kept"), 1)
                # 原始 Cookie 字符串导入（缺身份时调用 enrich）
                with mock.patch.object(doubao, "enrich_account", side_effect=lambda a, **kw: {**a, "uid": "2002", "id": "2002", "name": "新号"}):
                    raw = transfer.import_payload(conn, "doubao", "sessionid=sid-2002; uid_tt=uid-2002")
                self.assertTrue(raw.get("ok"), raw)
                self.assertEqual(raw.get("imported"), 1)

            exp = transfer.export_accounts(conn, "doubao")
            self.assertTrue(exp.get("sensitive"))
            self.assertEqual(exp.get("count"), 2)
            doc = json.loads(exp["json"])
            self.assertEqual(doc["format"], "tokenwool-accounts-v1")
            self.assertEqual(doc["platform"], "doubao")
            self.assertTrue(any("sessionid=" in (a.get("access_token") or "") for a in doc["accounts"]))
            saved = transfer.save_export(conn, "doubao", masked=True)
            self.assertTrue(saved.get("ok"))
            with open(saved["path"], "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertNotIn("sessionid=sid-1001", text)
        finally:
            conn.close()

    def test_json_import_upgrade_fallback_uid_overwrites_single_row(self) -> None:
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_direct_after_import",
                                   side_effect=self._fake_refresh_direct):
                with mock.patch.object(doubao, "enrich_account", side_effect=lambda a, **kw: a):
                    r1 = transfer.import_payload(conn, "doubao", "sessionid=sid-up; uid_tt=uid-up")
                self.assertTrue(r1.get("ok"), r1)
                rows1 = store.imported_accounts(conn, "doubao")
                self.assertEqual(len(rows1), 1)
                self.assertTrue(doubao._is_fallback_uid(rows1[0]["uid"]))
                r2 = transfer.import_payload(conn, "doubao", {
                    "uid": "77001", "name": "真实昵称",
                    "access_token": "sessionid=sid-up; uid_tt=uid-up",
                })
            self.assertTrue(r2.get("ok"), r2)
            rows2 = store.imported_accounts(conn, "doubao")
            self.assertEqual(len(rows2), 1, rows2)
            self.assertEqual(rows2[0]["uid"], "77001")
            self.assertEqual(rows2[0]["dedupe_key"], rows1[0]["dedupe_key"])
            self.assertEqual(rows2[0]["name"], "真实昵称")
        finally:
            conn.close()

    def test_local_import_upgrade_keeps_single_row(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_direct_after_import",
                                   side_effect=self._fake_refresh_direct):
                with mock.patch.object(doubao, "_fetch_profile",
                                       return_value={"auth": False, "error": "offline"}):
                    listed = transfer._list_importable_direct(
                        conn, "doubao", {"platform": "doubao", "source": "local", "items": []})
                    ids = [it["cockpit_id"] for it in listed["items"]]
                    r1 = transfer._import_direct(conn, "doubao", ids=ids, source="local")
                self.assertTrue(r1.get("ok"), r1)
                rows1 = store.imported_accounts(conn, "doubao")
                self.assertEqual(len(rows1), 1)
                self.assertTrue(doubao._is_fallback_uid(rows1[0]["uid"]))
                doubao.clear_cache()
                with mock.patch.object(doubao, "_fetch_profile",
                                       return_value={"uid": "77001", "name": "真实昵称"}):
                    listed2 = transfer._list_importable_direct(
                        conn, "doubao", {"platform": "doubao", "source": "local", "items": []})
                    ids2 = [it["cockpit_id"] for it in listed2["items"]]
                    r2 = transfer._import_direct(conn, "doubao", ids=ids2, source="local")
            self.assertTrue(r2.get("ok"), r2)
            rows2 = store.imported_accounts(conn, "doubao")
            self.assertEqual(len(rows2), 1, rows2)
            self.assertEqual(rows2[0]["uid"], "77001")
            self.assertEqual(rows2[0]["name"], "真实昵称")
            self.assertEqual(rows2[0]["dedupe_key"], rows1[0]["dedupe_key"])
        finally:
            conn.close()

    def test_report_sync_overview_and_current_account(self) -> None:
        self.make_default_profile("1001", "sid-1001")
        self.save_imported("1001", "豆包测试", _headers("1001", "sid-1001"))
        sq = {"status": "available", "remaining": 88, "total": 200, "packages": 1,
              "next_expiry": "2027-01-10 12:00", "raw": {"plan": "免费体验"}, "updated_at": "2027-01-01 10:00"}
        with mock.patch.object(doubao, "_fetch_profile", return_value={"uid": "1001", "name": "豆包测试"}), \
                mock.patch.object(doubao, "quota", return_value={
                    "quota": {"data": {"remainingCredits": 88, "totalCredits": 200, "packages": []}},
                    "status": "available", "updatedAt": int(time.time())}), \
                mock.patch.object(doubao, "status_for", return_value={
                    "ok": True, "active": True, "today_checked_in": True, "status": "already_checked",
                    "today_credit": 200, "streak_days": 3, "message": "今日已签到"}), \
                mock.patch("wooldash.cockpit.summarize_quota", return_value=sq):
            conn = store.connect()
            try:
                info = report.sync_platform(conn, "doubao", with_quota=True, refresh_status=True)
                self.assertTrue(info.get("ok"))
                self.assertEqual(info.get("accounts"), 1)
                report.clear_current_accounts_cache()
                cur = report.current_account_uids(force=True)
                self.assertIn("1001", cur.get("doubao", set()))
                ov = report.build_overview(conn)
            finally:
                conn.close()
        groups = {g["platform"]: g for g in ov["accounts"]}
        self.assertIn("doubao", groups)
        acc = groups["doubao"]["accounts"][0]
        self.assertEqual(acc["id"], "1001")
        self.assertTrue(acc["current"])
        self.assertEqual(acc["remaining"], 88)
        linked = {p["id"]: p for p in ov["linked_platforms"]}
        self.assertIn("doubao", linked)
        self.assertEqual(linked["doubao"]["accounts"], 1)

    def test_overview_maps_legacy_system_error_to_manual_hint(self) -> None:
        self.save_imported("1001", "豆包测试", _headers("1001"))
        conn = store.connect()
        try:
            store.save_accounts(conn, "doubao", [{"id": "1001", "name": "豆包测试", "plan": "免费体验", "tags": []}], {})
            store.set_ro_checkin_state(conn, doubao.PLATFORM, "1001", date.today().isoformat(),
                                       "inactive", None, "系统错误")
            ov = report.build_overview(conn)
        finally:
            conn.close()
        groups = {g["platform"]: g for g in ov["accounts"]}
        ck = groups["doubao"]["accounts"][0]["checkin"]
        self.assertEqual(ck.get("status"), "inactive")
        self.assertTrue(ck.get("manual_required"))
        self.assertIn("豆包电脑版", ck.get("message") or "")
        self.assertIn("手动签到", ck.get("message") or "")


class DoubaoFrontendTests(unittest.TestCase):
    def test_frontend_and_docs_wiring(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "app.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        with open(os.path.join(root, "web", "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('id: "doubao"', js)
        self.assertIn('"doubao"]', js)
        self.assertIn('doubao: "icons/doubao.png"', js)
        self.assertIn('if (pid === "doubao") return "db"', js)
        self.assertIn("ck.manual_required", js)
        self.assertIn("打开豆包电脑版", js)
        self.assertIn("豆包", html)
        self.assertTrue(os.path.isfile(os.path.join(root, "web", "icons", "doubao.png")))


if __name__ == "__main__":
    unittest.main()
