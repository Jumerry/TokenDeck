"""MiniMax Code 对齐 Cockpit 的回归测试（协议签名、额度快照、签到、多实例、预警与前端入口）。"""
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

from wooldash import instances, mm, mm_oauth, mm_switch, report, scheduler, store, transfer, wb


def _future(offset: int = 3600) -> int:
    return int(time.time()) + offset


def _acc(**overrides) -> dict:
    acc = {
        "id": "mm-acc", "account_id": "mm-acc", "uid": "uid-mm-1",
        "access_token": "tok", "refresh_token": "rt", "region": "cn",
        "expires_at": _future(),
    }
    acc.update(overrides)
    return acc


class MiniMaxProtocolTests(_support.IsolatedCase):
    def test_identity_accepts_user_id_fallback(self) -> None:
        payload = {
            "base_resp": {"status_code": 0},
            "data": {"userInfo": {"userID": "uid-only", "subUserName": "MM User"}},
        }

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                import json
                return json.dumps(payload).encode("utf-8")

        with mock.patch.object(mm_oauth.urllib.request, "urlopen", return_value=Response()) as opened:
            ident = mm_oauth._identity_once("token-1", "https://agent.minimax.cn")
        self.assertEqual(ident["uid"], "uid-only")
        self.assertEqual(ident["name"], "MM User")
        request = opened.call_args[0][0]
        self.assertIn("/v1/api/user/info?", request.full_url)
        self.assertIn("device_platform=mcode", request.full_url)
        self.assertNotIn("x-signature", {key.lower() for key in request.headers})

    def test_oauth_supports_user_code_authorization(self) -> None:
        future_ms = int((time.time() + 600) * 1000)
        body = {
            "user_code": "USER-CODE",
            "expired_in": future_ms,
            "verification_uri": "https://account.minimax.cn/oauth",
            "interval": 1500,
        }
        with mock.patch.object(mm_oauth, "_post_form", return_value=(200, body)):
            started = mm_oauth.start_login(region="cn")
        self.assertTrue(started["ok"], started)
        self.assertEqual(started["url"], "https://account.minimax.cn/oauth")
        self.assertEqual(started["interval_seconds"], 2)
        session = mm_oauth._SESSIONS[started["login_id"]]
        self.assertEqual(session["polling_kind"], "user")
        captured = {}

        def fake_post(_url, values, **_kwargs):
            captured.update(values)
            return 400, {"error": "authorization_pending"}

        with mock.patch.object(mm_oauth, "_post_form", side_effect=fake_post):
            kind, _ = mm_oauth._poll_token_once(session)
        self.assertEqual(kind, "pending")
        self.assertEqual(captured.get("user_code"), "USER-CODE")
        self.assertNotIn("device_code", captured)

    def test_peek_pending_login_resumes_and_filters(self) -> None:
        future_ms = int((time.time() + 600) * 1000)
        body = {
            "user_code": "PEEK-1",
            "expired_in": future_ms,
            "verification_uri": "https://account.minimax.cn/oauth",
            "interval": 1500,
        }
        with mock.patch.object(mm_oauth, "_post_form", return_value=(200, body)):
            started = mm_oauth.start_login(region="cn")
        session = mm_oauth._SESSIONS[started["login_id"]]
        session["reauth"] = {
            "requested_id": "acc-target", "account_id": "acc-target",
            "dedupe_key": "uid-target", "uid": "uid-target",
        }
        peeked = mm_oauth.peek_pending_login()
        self.assertIsNotNone(peeked)
        self.assertEqual(peeked["login_id"], started["login_id"])
        self.assertEqual(peeked["user_code"], "PEEK-1")
        self.assertTrue(peeked["reauth"])
        self.assertIsNone(mm_oauth.peek_pending_login(mode="add"))
        self.assertIsNone(mm_oauth.peek_pending_login("acc-other", mode="reauth"))
        matched = mm_oauth.peek_pending_login("uid-target", mode="reauth")
        self.assertEqual((matched or {}).get("login_id"), started["login_id"])
        with mock.patch.object(mm_oauth, "_post_form", return_value=(200, body)):
            added = mm_oauth.start_login(region="cn")
        add_only = mm_oauth.peek_pending_login(mode="add")
        self.assertEqual((add_only or {}).get("login_id"), added["login_id"])

    def test_poll_login_refreshes_account_after_save(self) -> None:
        future_ms = int((time.time() + 600) * 1000)
        body = {
            "user_code": "POLL-1",
            "expired_in": future_ms,
            "verification_uri": "https://account.minimax.cn/oauth",
            "interval": 1,
        }
        with mock.patch.object(mm_oauth, "_post_form", return_value=(200, body)):
            started = mm_oauth.start_login(region="cn")
        token_body = {
            "access_token": "access-poll-1", "refresh_token": "refresh-poll-1",
            "token_type": "Bearer", "expires_in": 3600,
        }
        identity = {"uid": "uid-poll-1", "name": "Poll User",
                    "email": "poll@example.test", "raw": {}}
        with mock.patch.object(mm_oauth, "_poll_token_once",
                               return_value=("token", token_body)), \
                mock.patch.object(mm_oauth, "_identity", return_value=identity), \
                mock.patch.object(mm, "refresh_account",
                                  return_value={"ok": True, "warning": ""}) as refresh:
            res = mm_oauth.poll_login(started["login_id"])
        self.assertEqual(res.get("status"), "done", res)
        self.assertEqual(res.get("uid"), "uid-poll-1")
        refresh.assert_called_once_with(res["account_id"])

    def test_poll_login_slow_down_adds_five_seconds(self) -> None:
        session = {
            "id": "login-slow", "provider": "minimax", "region": "cn",
            "account_origin": "https://account.minimax.cn", "verifier": "v",
            "polling_kind": "device", "device_code": "dc", "user_code": "uc",
            "verification_uri": "https://account.minimax.cn/oauth",
            "verification_uri_complete": "", "interval": 5,
            "created_at": time.time(), "expires_at": time.time() + 600,
            "reauth": None, "result": None, "finished_at": 0.0,
            "sync_claimed": False, "poll_lock": mock.MagicMock(),
        }
        mm_oauth._SESSIONS["login-slow"] = session
        try:
            with mock.patch.object(mm_oauth, "_poll_token_once",
                                   return_value=("slow_down", {})):
                first = mm_oauth.poll_login("login-slow")
                second = mm_oauth.poll_login("login-slow")
        finally:
            mm_oauth._SESSIONS.pop("login-slow", None)
        self.assertEqual(first["interval_seconds"], 10)
        self.assertEqual(second["interval_seconds"], 15)
        self.assertEqual(session["interval"], 15)

    def test_signed_params_match_client_format(self) -> None:
        get_sig = mm._signed_params("/api/x", [("a", "1")], "acc1", "u1", False,
                                    timestamp=1700000000, timezone_offset=-480)
        post_sig = mm._signed_params("/api/x", [], "acc1", "u1", True,
                                     timestamp=1700000000, timezone_offset=-480)
        self.assertEqual(get_sig["timestamp"], 1700000000)
        self.assertEqual(get_sig["signature"], mm._md5_hex("1700000000I*7Cf%WZ#S&%1RlZJ&C2"))
        self.assertEqual(post_sig["signature"], mm._md5_hex("1700000000I*7Cf%WZ#S&%1RlZJ&C2{}"))
        q = get_sig["path_with_query"]
        for needle in ("device_platform=web", "biz_id=3", "app_id=3001", "version_code=22201",
                       "timezone_offset=-480", "is_desktop=1",
                       f"desktop_version={mm.MINIMAX_DESKTOP_VERSION}", "a=1"):
            self.assertIn(needle, q)
        self.assertTrue(q.endswith("client=desktop"))
        expected_yy = mm._md5_hex(
            f"{mm._encode_uri_component(q)}{{}}{mm._md5_hex('1700000000')}ooui")
        self.assertEqual(get_sig["yy"], expected_yy)

    def test_signed_req_get_retries_origins_but_post_only_404(self) -> None:
        acc = _acc()
        calls = []

        def fake_send(a, method, path, body=None, timeout=30, *, origin=None, extra_headers=None):
            calls.append((method, origin))
            return 502, {"message": "bad gateway"}

        with mock.patch.object(mm, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(mm, "_send_req", side_effect=fake_send):
            code, _ = mm._signed_req(acc, "GET", "/api/x")
            self.assertEqual(code, 502)
            self.assertEqual(len(calls), 4)  # 两个 origin × 两轮
            calls.clear()
            code, _ = mm._signed_req(acc, "POST", "/api/x")
            self.assertEqual(code, 502)
            self.assertEqual(len(calls), 1)  # POST 只在 404 时换 origin，避免重复领取

    def test_signed_req_refreshes_once_on_401(self) -> None:
        acc = _acc()
        state = {"n": 0}

        def fake_send(a, method, path, body=None, timeout=30, *, origin=None, extra_headers=None):
            state["n"] += 1
            if state["n"] == 1:
                return 401, {"message": "unauthorized"}
            return 200, {"base_resp": {"status_code": 0}, "data": {"ok": True}}

        ensure_calls = []

        def fake_ensure(a, force=False):
            ensure_calls.append(force)
            return {"ok": True, "refreshed": bool(force)}

        with mock.patch.object(mm, "_ensure_token", side_effect=fake_ensure), \
                mock.patch.object(mm, "_send_req", side_effect=fake_send):
            code, body = mm._signed_req(acc, "GET", "/api/x")
        self.assertEqual(code, 200)
        self.assertEqual(ensure_calls, [False, True])
        self.assertEqual(state["n"], 2)
        self.assertEqual(body["data"], {"ok": True})

    def test_signed_req_401_without_refresh_token_adopts_client(self) -> None:
        acc = _acc(refresh_token="")
        state = {"n": 0}

        def fake_send(a, method, path, body=None, timeout=30, *, origin=None, extra_headers=None):
            state["n"] += 1
            if state["n"] == 1:
                return 401, {"message": "unauthorized"}
            return 200, {"base_resp": {"status_code": 0}, "data": {"ok": True}}

        ensure_calls = []

        def fake_ensure(a, force=False):
            ensure_calls.append(force)
            return {"ok": True, "refreshed": bool(force), "from_local": bool(force)}

        with mock.patch.object(mm, "_ensure_token", side_effect=fake_ensure), \
                mock.patch.object(mm, "_send_req", side_effect=fake_send):
            code, _body = mm._signed_req(acc, "GET", "/api/x")
        self.assertEqual(code, 200)
        self.assertEqual(ensure_calls, [False, True])
        self.assertEqual(state["n"], 2)

    def test_base_ok_and_api_error_envelopes(self) -> None:
        self.assertTrue(mm._base_ok({"base_resp": {"status_code": 0}}))
        self.assertFalse(mm._base_ok({"base_resp": {"status_code": 1004, "status_msg": "bad"}}))
        self.assertFalse(mm._base_ok({"statusInfo": {"code": 1, "message": "nope"}}))
        self.assertFalse(mm._base_ok({"error": "boom"}))
        self.assertFalse(mm._base_ok({"error": {"code": "X", "message": "dict"}}))
        self.assertIn("statusInfo", mm._api_error(
            200, {"statusInfo": {"code": 7, "message": "m"}}, "接口"))
        self.assertIn("base_resp", mm._api_error(
            200, {"base_resp": {"status_code": 9, "status_msg": "m"}}, "接口"))
        self.assertIn("HTTP 500", mm._api_error(500, {"message": "err"}, "接口"))


class MiniMaxCheckinTests(_support.IsolatedCase):
    _STATUS_BODY = {
        "base_resp": {"status_code": 0},
        "data": {"days": [{"is_today": True, "status": 2, "points": 10,
                           "bonus_points": 0, "day_no": 1}]},
    }

    def _claim(self, payload: dict) -> dict:
        acc = _acc()

        def fake_signed(a, method, path, extra_query=None, body=None, timeout=30):
            if "signin/status" in path:
                return 200, self._STATUS_BODY
            return 200, {"base_resp": {"status_code": 0}, "data": payload}

        with mock.patch.object(mm, "_signed_req", side_effect=fake_signed):
            return mm.checkin_account("minimaxcode", acc)

    def test_claim_requires_valid_result_points_and_panel(self) -> None:
        days = [{"is_today": True, "status": 3, "points": 10, "day_no": 1}]
        cases = [
            {"claim_result": 0, "points": 10, "panel": {"days": days}},
            {"claim_result": 1, "points": -1, "panel": {"days": days}},
            {"claim_result": 1, "panel": {"days": days}},
            {"claim_result": 1, "points": 10, "panel": {}},
            {"claim_result": 1, "points": 10},
        ]
        for payload in cases:
            res = self._claim(payload)
            self.assertFalse(res["ok"], payload)
            self.assertEqual(res["status"], "failed", payload)
            self.assertTrue(res["terminal"], payload)

    def test_claim_result_two_is_already_checked(self) -> None:
        days = [{"is_today": True, "status": 3, "points": 10, "bonus_points": 2, "day_no": 1}]
        with mock.patch.object(mm, "quota", return_value={"quota": {"status": "available"}}):
            res = self._claim({"claim_result": 2, "points": 10, "panel": {"days": days}})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "already_checked")
        self.assertEqual(res["credit"], 10)

    def test_claim_counts_bonus_and_persists_extra_fields(self) -> None:
        days = [{"is_today": True, "status": 3, "points": 10, "bonus_points": 5, "day_no": 1}]
        captured: dict = {}

        def fake_update(_acc, info):
            captured.update(info)
            return True

        payload = {
            "claim_result": 1, "points": 10, "bonus_points": 5,
            "checkin_dates": ["2026-12-31", "2027-01-01"],
            "streak_bonus_days": 7, "streak_bonus_credit": 15,
            "panel": {"days": days},
        }
        with mock.patch.object(mm, "update_checkin_info", side_effect=fake_update), \
                mock.patch.object(mm, "quota", return_value={"quota": {"status": "available"}}):
            res = self._claim(payload)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["credit"], 15)
        self.assertEqual(res["bonus_points"], 5)
        self.assertIn("+15", res["message"])
        self.assertEqual(captured["checkin_rewards"], {"credit": 15})
        self.assertEqual(captured["checkin_dates"], ["2026-12-31", "2027-01-01"])
        self.assertEqual(captured["streak_bonus_days"], 7)
        self.assertEqual(captured["streak_bonus_credit"], 15)

    def test_status_rejects_missing_points(self) -> None:
        acc = _acc()
        body = {"base_resp": {"status_code": 0},
                "data": {"days": [{"is_today": True, "status": 2, "day_no": 1}]}}
        with mock.patch.object(mm, "_signed_req", return_value=(200, body)):
            st = mm.status_for(acc)
        self.assertFalse(st["ok"])
        self.assertIn("积分", st["message"])

    def test_non_bool_is_today_is_not_treated_as_today(self) -> None:
        days = [{"is_today": "true", "status": 3, "points": 10, "day_no": 1},
                {"is_today": 1, "status": 3, "points": 10, "day_no": 2}]
        self.assertEqual(mm._compute_checkin_streak(days), 0)
        body = {"base_resp": {"status_code": 0}, "data": {"days": days}}
        res = mm._parse_checkin_status(body)
        self.assertFalse(res["today_checked_in"])
        self.assertEqual(res["points"], 0)
        self.assertEqual(res["streak_days"], 0)

    def test_manual_run_all_records_duration_in_logs(self) -> None:
        conn = store.connect()
        try:
            _support_rows = [{"id": "mm-acc", "name": "MM", "uid": "uid-mm-1"}]
            with mock.patch.object(scheduler, "_ro_accounts", return_value=_support_rows), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      return_value={"ok": True, "status": "success",
                                                    "credit": 30, "message": "签到成功"}):
                out = scheduler.run_ro_all(conn, "minimaxcode", action="manual", force=True)
                self.assertEqual(len(out), 1)
                logs = scheduler.minimax_checkin_logs(conn, 5)
        finally:
            conn.close()
        self.assertTrue(logs["ok"])
        self.assertEqual(len(logs["logs"]), 1)
        day = logs["logs"][0]
        self.assertEqual(day["status"], "success")
        self.assertEqual(day["details"][0]["status"], "success")
        self.assertIsInstance(day["duration_ms"], int)

    def test_auto_run_without_accounts_logs_no_accounts(self) -> None:
        conn = store.connect()
        try:
            with mock.patch.object(scheduler, "_ro_accounts", return_value=[]):
                out = scheduler.run_ro_all(conn, "minimaxcode", action="auto", force=True)
            logs = scheduler.minimax_checkin_logs(conn, 5)
        finally:
            conn.close()
        self.assertEqual(out, [])
        self.assertEqual(logs["total"], 1)
        self.assertEqual(logs["logs"][0]["status"], "no_accounts")
        self.assertEqual(logs["logs"][0]["details"], [])


class MiniMaxQuotaTests(_support.IsolatedCase):
    def test_refresh_snapshot_updates_profile_fields(self) -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "minimaxcode", {
                "dedupe_key": "uid-profile", "account_id": "mm-profile", "uid": "uid-profile",
                "name": "Old Name", "email": "old@example.test",
                "access_token": "tok", "refresh_token": "rt", "expires_at": _future(),
                "extra": {"region": "cn"},
            })
        finally:
            conn.close()
        acc = mm.find_account("mm-profile", force=True)
        ident = {"uid": "uid-profile", "name": "New Name", "email": "new@example.test",
                 "raw": {"userID": "uid-profile", "subUserName": "New Name"}}
        snapshot = {
            "workspace": {}, "membership": {"subscription_type": "monthly", "token_plan_tier": "Plus"},
            "userResource": {"details": []}, "errors": {},
        }
        with mock.patch.object(mm_oauth, "_identity", return_value=ident), \
                mock.patch.object(mm, "_fetch_usage_snapshot_raw", return_value=snapshot):
            result = mm.refresh_account_snapshot(acc, with_profile=True)
        self.assertEqual(result["error"], "")
        refreshed = mm.find_account("mm-profile", force=True)
        self.assertEqual(refreshed["name"], "New Name")
        self.assertEqual(refreshed["email"], "new@example.test")
        self.assertEqual((refreshed.get("profile_raw") or {}).get("userID"), "uid-profile")

    def test_refresh_snapshot_rejects_mismatched_identity_without_overwrite(self) -> None:
        old_raw = {
            "workspace": {"workspace_id": 1},
            "membership": {"subscription_type": "monthly", "token_plan_tier": "Plus"},
            "userResource": {"details": [{"credit_type": 1, "granted_amount": 100,
                                          "consumed_amount": 10, "remaining_amount": 90}]},
        }
        conn = store.connect()
        try:
            store.save_imported_account(conn, "minimaxcode", {
                "dedupe_key": "uid-safe", "account_id": "mm-safe", "uid": "uid-safe",
                "name": "Safe Name", "email": "safe@example.test",
                "access_token": "tok", "refresh_token": "rt", "expires_at": _future(),
                "extra": {"region": "cn", "plan_type": "Plus", "quota_raw": old_raw,
                          "profile_raw": {"userID": "uid-safe"}},
            })
        finally:
            conn.close()
        acc = mm.find_account("mm-safe", force=True)
        fetcher = mock.Mock(return_value={"errors": {}})
        with mock.patch.object(mm_oauth, "_identity",
                               return_value={"uid": "uid-other", "email": "other@example.test",
                                             "name": "Other", "raw": {"userID": "uid-other"}}), \
                mock.patch.object(mm, "_fetch_usage_snapshot_raw", fetcher):
            result = mm.refresh_account_snapshot(acc, with_profile=True)
        self.assertIn("身份", result["error"])
        fetcher.assert_not_called()
        preserved = mm.find_account("mm-safe", force=True)
        self.assertEqual(preserved["name"], "Safe Name")
        self.assertEqual(preserved["email"], "safe@example.test")
        self.assertEqual(preserved.get("plan_type"), "Plus")
        self.assertEqual(preserved.get("quota_raw"), old_raw)

    def test_refresh_account_does_not_rotate_fresh_token(self) -> None:
        acc = _acc(expires_at=_future(3600))
        with mock.patch.object(mm, "find_account", return_value=acc), \
                mock.patch.object(mm_oauth, "refresh_account") as oauth_refresh, \
                mock.patch.object(mm, "refresh_account_snapshot", return_value={"error": ""}):
            result = mm.refresh_account("mm-acc")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["refreshed"])
        oauth_refresh.assert_not_called()

    def test_refresh_account_retries_once_after_unauthorized_snapshot(self) -> None:
        acc = _acc(expires_at=_future(3600))
        renewed = _acc(access_token="tok-new", refresh_token="rt-new", expires_at=_future())
        with mock.patch.object(mm, "find_account", side_effect=[acc, acc, renewed]), \
                mock.patch.object(mm_oauth, "refresh_account",
                                  return_value={"ok": True, "refreshed": True}) as oauth_refresh, \
                mock.patch.object(mm, "refresh_account_snapshot",
                                  side_effect=[{"error": "HTTP 401 unauthorized"}, {"error": ""}]) as snapshot:
            result = mm.refresh_account("mm-acc")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["refreshed"])
        oauth_refresh.assert_called_once_with(acc)
        self.assertEqual(snapshot.call_count, 2)

    def test_expiring_credits_use_twenty_four_hour_horizon(self) -> None:
        now_ms = int(time.time() * 1000)
        details = [
            {"credit_type": 2, "granted_amount": 100, "consumed_amount": 0,
             "remaining_amount": 30, "expire_at_ms": now_ms + 23 * 3600 * 1000},
            {"credit_type": 2, "granted_amount": 100, "consumed_amount": 0,
             "remaining_amount": 40, "expire_at_ms": now_ms + 25 * 3600 * 1000},
        ]
        data = mm._plan_snapshot_components({"userResource": {"details": details}})
        self.assertEqual(data["expiring_soon"], 30.0)
        self.assertEqual(len(data["expiring_packages"]), 1)
        flags = {pkg["remaining"]: pkg["expiringSoon"] for pkg in data["packages"]}
        self.assertTrue(flags[30.0])
        self.assertFalse(flags[40.0])

    def test_credit_packages_without_total_uses_raw_page_length(self) -> None:
        now_ms = int(time.time() * 1000)
        body = {"data": {"details": [
            {"credit_type": 1, "granted_amount": 100, "consumed_amount": 10,
             "remaining_amount": 90, "expire_at_ms": now_ms + 86400 * 1000},
            {"credit_type": 0, "granted_amount": 50, "consumed_amount": 50,
             "remaining_amount": 0, "expire_at_ms": now_ms - 1000},
        ]}}
        with mock.patch.object(mm, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(mm, "fetch_credit_details_page", return_value=(200, body)):
            page = mm.credit_packages(_acc(), page_size=2, expired=False)
        self.assertEqual(len(page["items"]), 1)
        self.assertTrue(page["hasMore"])

    def test_merge_snapshot_keeps_previous_failed_sections(self) -> None:
        prev = {"workspace": {"workspace_id": 1},
                "membership": {"subscription_type": "monthly"},
                "userResource": {"data": {"details": [{"credit_type": 1}]}}}
        snap = {"workspace": {}, "membership": {"subscription_type": "none"},
                "userResource": {},
                "errors": {"workspace": "boom", "membership": "", "credits": "timeout"}}
        merged = mm._merge_snapshot(prev, snap)
        self.assertEqual(merged["workspace"], prev["workspace"])
        self.assertEqual(merged["membership"], snap["membership"])
        self.assertEqual(merged["userResource"], prev["userResource"])

    def test_refresh_snapshot_keeps_old_quota_on_failure(self) -> None:
        old = {"membership": {"subscription_type": "monthly"}, "workspace": {"workspace_id": 1}}
        captured = {}
        acc = _acc(quota_raw=old, plan_type="Plus")
        with mock.patch.object(mm, "_persist_account_meta",
                               side_effect=lambda a, patch, **kw: captured.update(patch) or True), \
                mock.patch.object(mm, "_fetch_usage_snapshot_raw",
                                  side_effect=RuntimeError("network")):
            res = mm.refresh_account_snapshot(acc, with_profile=False)
        self.assertTrue(res["error"])
        self.assertEqual(captured.get("quota_raw"), old)
        self.assertEqual(captured.get("plan_type"), "Plus")
        self.assertEqual(captured.get("status"), "quota_error")
        self.assertNotIn("usage_updated_at", captured)

    def test_credit_packages_has_more_uses_total_count(self) -> None:
        now_ms = int(time.time() * 1000)
        body = {"base_resp": {"status_code": 0}, "data": {"total_count": 45, "details": [
            {"credit_type": 1, "granted_amount": 100, "consumed_amount": 10,
             "remaining_amount": 90, "expire_at_ms": now_ms + 86400 * 1000},
            {"credit_type": 1, "granted_amount": 100, "consumed_amount": 100,
             "remaining_amount": 0, "expire_at_ms": now_ms - 1000},
        ]}}
        with mock.patch.object(mm, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(mm, "fetch_credit_details_page", return_value=(200, body)):
            valid = mm.credit_packages(_acc(), expired=False, page=1, page_size=20)
            expired = mm.credit_packages(_acc(), expired=True, page=1, page_size=20)
        self.assertEqual(len(valid["items"]), 1)
        self.assertTrue(valid["hasMore"])
        self.assertEqual(len(expired["items"]), 1)
        self.assertTrue(expired["hasMore"])
        self.assertEqual(valid["items"][0]["CapacityRemainPrecise"], "90.0")

    def test_refresh_account_without_refresh_token_skips_oauth(self) -> None:
        acc = _acc(refresh_token="")
        with mock.patch.object(mm, "find_account", side_effect=[acc, acc]), \
                mock.patch.object(mm_oauth, "refresh_account") as oauth_refresh, \
                mock.patch.object(mm, "refresh_account_snapshot", return_value={"error": ""}):
            res = mm.refresh_account("mm-acc")
        oauth_refresh.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertFalse(res["refreshed"])

    def test_ensure_token_refreshes_within_sixty_second_window(self) -> None:
        soon = _acc(expires_at=_future(50))
        with mock.patch.object(mm_oauth, "refresh_account",
                               return_value={"ok": True, "refreshed": True}) as refresh:
            res = mm._ensure_token(soon)
        self.assertTrue(res["ok"])
        self.assertTrue(res["refreshed"])
        refresh.assert_called_once_with(soon)
        later = _acc(expires_at=_future(90))
        with mock.patch.object(mm_oauth, "refresh_account") as refresh:
            res = mm._ensure_token(later)
        self.assertTrue(res["ok"])
        self.assertFalse(res["refreshed"])
        refresh.assert_not_called()

    def test_json_roundtrip_keeps_checkin_extension_fields(self) -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "minimaxcode", {
                "dedupe_key": "uid-ext", "account_id": "mm-ext", "uid": "uid-ext",
                "name": "Ext", "email": "ext@example.test",
                "access_token": "tok-ext", "refresh_token": "rt-ext",
                "expires_at": _future(),
                "extra": {"region": "cn", "last_checkin_time": 1700000000,
                          "checkin_streak": 5, "checkin_rewards": {"credit": 12},
                          "checkin_dates": ["2026-12-31", "2027-01-01"],
                          "streak_bonus_days": 7, "streak_bonus_credit": 20,
                          "last_used": 1700000100},
            })
            exported = transfer.export_accounts(conn, "minimaxcode")
            doc = json.loads(exported["json"])
            item = doc["accounts"][0]
            self.assertEqual(item["checkin_dates"], ["2026-12-31", "2027-01-01"])
            self.assertEqual(item["streak_bonus_days"], 7)
            self.assertEqual(item["streak_bonus_credit"], 20)
            self.assertEqual(item["checkin_streak"], 5)
            self.assertEqual(item["last_checkin_time"], 1700000000)
            payload = [{"uid": "uid-new", "name": "New", "access_token": "tok-new",
                        "refresh_token": "rt-new", "expires_at": _future(),
                        "region": "cn", "checkin_dates": ["2027-01-01"],
                        "streak_bonus_days": 7, "streak_bonus_credit": 20}]
            with mock.patch.object(transfer, "_refresh_direct_after_import", return_value={}):
                res = transfer._import_payload_direct(conn, "minimaxcode", payload)
            self.assertTrue(res["ok"], res)
            rows = store.imported_accounts(conn, "minimaxcode")
            new_row = next(r for r in rows if r.get("uid") == "uid-new")
            self.assertEqual(new_row["extra"].get("checkin_dates"), ["2027-01-01"])
            self.assertEqual(new_row["extra"].get("streak_bonus_days"), 7)
            self.assertEqual(new_row["extra"].get("streak_bonus_credit"), 20)
        finally:
            conn.close()

    def test_add_with_token_persists_account(self) -> None:
        ident = {"uid": "u-token", "name": "Token User", "email": "t@example.test",
                 "raw": {"user": {"id": "u-token"}}}
        with mock.patch.object(mm_oauth, "_identity", return_value=ident), \
                mock.patch.object(mm, "refresh_account_snapshot", return_value={"error": ""}):
            res = mm.add_with_token("tok-abc", "intl")
        self.assertTrue(res["ok"], res)
        rows = mm.read_accounts(force=True)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["uid"], "u-token")
        self.assertEqual(row["region"], "intl")
        self.assertEqual(row["access_token"], "tok-abc")
        self.assertEqual((row.get("profile_raw") or {}).get("user"), {"id": "u-token"})

    def test_minimax_quota_alert_config_and_percent(self) -> None:
        conn = store.connect()
        try:
            cfg = wb.minimax_quota_alert_config(conn)
            self.assertEqual(cfg, {"enabled": False, "threshold": 20})
            saved, err = wb.set_minimax_quota_alert_config(
                conn, {"enabled": True, "threshold": 30})
            self.assertIsNone(err)
            self.assertTrue(saved["enabled"])
            self.assertEqual(saved["threshold"], 30)
        finally:
            conn.close()
        self.assertAlmostEqual(wb._minimax_quota_percent(
            {"raw": {"packages": [{"total": 100, "remaining": 10},
                                  {"total": 50, "remaining": 40}]}}), 10.0)
        self.assertAlmostEqual(wb._minimax_quota_percent(
            {"raw": {"data": {"details": [{"granted_amount": 100, "remaining_amount": 5}]}}}), 5.0)
        self.assertAlmostEqual(wb._minimax_quota_percent({"remaining": 5, "total": 100}), 5.0)
        self.assertIsNone(wb._minimax_quota_percent({"remaining": 5, "total": 0}))

    def test_minimax_quota_alert_triggered_below_threshold(self) -> None:
        conn = store.connect()
        try:
            wb.set_minimax_quota_alert_config(conn, {"enabled": True, "threshold": 20})
            store.save_accounts(
                conn, "minimaxcode",
                [{"id": "mm-acc", "name": "MM", "plan": "Plus"}],
                {"mm-acc": {"remaining": 5, "total": 100, "raw": {"packages": [
                    {"total": 100, "remaining": 5}]}}},
            )
            alerts = wb.run_quota_alert_if_needed(conn)
            again = wb.run_quota_alert_if_needed(conn)
        finally:
            conn.close()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["platform"], "minimaxcode")
        self.assertIn("MiniMax Code 配额即将耗尽", alerts[0]["message"])
        self.assertEqual(again, [])


class MiniMaxInstanceTests(_support.IsolatedCase):
    def _bound_instance(self) -> tuple[str, str]:
        target = os.path.join(self.root, "mm-bound")
        os.makedirs(target, exist_ok=True)
        created = instances.create_instance({
            "name": "bound-instance", "userDataDir": target,
            "initMode": "existing", "bindAccountId": "mm-acc",
        }, "minimaxcode")
        return created["instance"]["id"], target

    def test_start_aborts_when_prepare_fails_before_stopping_client(self) -> None:
        instance_id, _target = self._bound_instance()
        with mock.patch.object(instances.apps, "detect_app", return_value="/Applications/MiniMax Code.app"), \
                mock.patch.object(mm_switch, "prepare_client_switch",
                                  return_value={"ok": False, "error": "prepare failed"}), \
                mock.patch.object(instances, "_stop_pid") as stop:
            with self.assertRaisesRegex(ValueError, "prepare failed"):
                instances.start_instance({"id": instance_id}, "minimaxcode")
        stop.assert_not_called()

    def test_start_aborts_when_recheck_fails(self) -> None:
        instance_id, _target = self._bound_instance()
        with mock.patch.object(instances.apps, "detect_app", return_value="/Applications/MiniMax Code.app"), \
                mock.patch.object(mm_switch, "prepare_client_switch",
                                  return_value={"ok": True, "account_id": "mm-acc"}), \
                mock.patch.object(mm_switch, "recheck_client_switch",
                                  return_value={"ok": False, "error": "recheck failed"}), \
                mock.patch.object(mm_switch, "finish_client_switch") as finish, \
                mock.patch.object(instances, "_launch_process") as launch:
            with self.assertRaisesRegex(ValueError, "recheck failed"):
                instances.start_instance({"id": instance_id}, "minimaxcode")
        launch.assert_not_called()
        finish.assert_called_once()

    def test_minimax_instances_registered(self) -> None:
        res = instances.list_instances("minimaxcode")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["platform"], "minimaxcode")
        self.assertEqual(res["instances"][0]["id"], instances.DEFAULT_INSTANCE_ID)
        target = os.path.join(self.root, "mm-inst")
        self.assertEqual(instances.resolve_runtime_dirs(target, "minimaxcode"), (target, target))

    def test_launch_uses_data_dir_argument(self) -> None:
        captured = {}

        class FakeProc:
            pid = 4242

        def fake_popen(cmd, **kw):
            captured["cmd"] = list(cmd)
            captured["env"] = kw.get("env") or {}
            return FakeProc()

        with mock.patch.object(instances, "_app_executable", return_value="/opt/minimax-code"), \
                mock.patch.object(instances.subprocess, "Popen", side_effect=fake_popen):
            pid = instances._launch_process("/Applications/MiniMax Code.app", "/tmp/mm-data",
                                            "/tmp/mm-data", "--foo bar", None, "minimaxcode")
        self.assertEqual(pid, 4242)
        cmd = captured["cmd"]
        self.assertTrue(any(str(x).startswith("--data-dir") for x in cmd), cmd)
        self.assertTrue(any("/tmp/mm-data" in str(x) for x in cmd), cmd)
        self.assertNotIn("--user-data-dir", cmd)
        self.assertEqual(captured["env"]["MINIMAX_DATA_DIR"], "/tmp/mm-data")

    def test_local_scan_honors_data_dir_env(self) -> None:
        custom_root = os.path.join(self.root, "custom-mm-data")
        custom_auth = os.path.join(
            custom_root, "auth", "prod", "cn", "mcode-public", "auth.json")
        _support.write_json(custom_auth, {"records": {
            "custom-key": {
                "clientId": "mcode-public",
                "accessToken": "custom-access-token-0001",
                "refreshToken": "custom-refresh-token-0001",
                "expiresAtMs": _future() * 1000,
                "userId": "uid-custom-env",
            },
        }})
        default_auth = os.path.join(
            self.home, ".minimax", "auth", "prod", "cn", "mcode-public", "auth.json")
        _support.write_json(default_auth, {"records": {
            "default-key": {
                "clientId": "mcode-public",
                "accessToken": "default-access-token-0001",
                "refreshToken": "default-refresh-token-0001",
                "expiresAtMs": _future() * 1000,
                "userId": "uid-default-home",
            },
        }})
        os.environ.pop("MINIMAX_AUTH_JSON", None)
        os.environ["MINIMAX_DATA_DIR"] = custom_root
        mm.clear_cache()
        files = mm._local_auth_files()
        self.assertEqual([os.path.abspath(p) for p, _ in files],
                         [os.path.abspath(custom_auth)])
        rows = mm.read_local_accounts(force=True)
        self.assertEqual([row["uid"] for row in rows], ["uid-custom-env"])

    def test_open_window_and_close_all_instances(self) -> None:
        target = os.path.join(self.root, "mm-focus")
        os.makedirs(target, exist_ok=True)
        inst = instances.create_instance({
            "name": "focus-instance", "userDataDir": target,
            "initMode": "existing", "bindAccountId": "mm-acc",
        }, "minimaxcode")["instance"]
        data = instances._load("minimaxcode")
        data["defaultSettings"]["lastPid"] = 5151
        data["defaultSettings"]["lastPidStart"] = "s-default"
        for item in data["instances"]:
            if item.get("id") == inst["id"]:
                item["lastPid"] = 6262
                item["lastPidStart"] = "s-inst"
        instances._save(data, "minimaxcode")

        with mock.patch.object(instances, "_pid_running", return_value=True), \
                mock.patch.object(instances, "_focus_pid", return_value=True) as focus:
            res = instances.open_instance_window({"id": inst["id"]}, "minimaxcode")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["pid"], 6262)
        focus.assert_called_once_with(6262)

        with mock.patch.object(instances, "_pid_running", return_value=False):
            with self.assertRaisesRegex(ValueError, "未运行"):
                instances.open_instance_window({"id": inst["id"]}, "minimaxcode")

        with mock.patch.object(instances, "_pid_running", return_value=True), \
                mock.patch.object(instances, "_stop_pid", return_value=True) as stop:
            closed = instances.close_all_instances({}, "minimaxcode")
        self.assertTrue(closed["ok"], closed)
        self.assertEqual(closed["stopped"], 2)
        self.assertEqual(stop.call_count, 2)
        after = instances._load("minimaxcode")
        self.assertIsNone(after["defaultSettings"]["lastPid"])
        self.assertIsNone(after["instances"][0]["lastPid"])


class MiniMaxFeatureCoverageTests(_support.IsolatedCase):
    @staticmethod
    def _no_network_refresh(conn, platform):
        report.sync_platform(conn, platform, with_quota=False, refresh_status=False)
        return {}

    def test_oauth_cancel_removes_pending_session(self) -> None:
        body = {
            "device_code": "dc", "user_code": "UC",
            "verification_uri": "https://account.minimax.cn/oauth",
            "expires_in": 600, "interval": 5,
        }
        with mock.patch.object(mm_oauth, "_post_form", return_value=(200, body)):
            started = mm_oauth.start_login(region="cn")
        self.assertTrue(started["ok"], started)
        lid = started["login_id"]
        self.assertIn(lid, mm_oauth._SESSIONS)
        res = mm_oauth.cancel_login(lid)
        self.assertTrue(res["ok"] and res["cancelled"])
        self.assertNotIn(lid, mm_oauth._SESSIONS)
        self.assertFalse(mm_oauth.cancel_login(lid)["ok"])

    def test_enrich_local_account_fills_identity_and_quota(self) -> None:
        acc = {"id": "legacy", "uid": "old", "region": "cn",
               "access_token": "tok-1", "extra": {"region": "cn"}}
        identity = {"uid": "real-uid", "name": "Real User",
                    "email": "real@example.test", "raw": {"user": {"id": "real-uid"}}}
        snapshot = {
            "userResource": {},
            "membership": {"subscription_type": "monthly", "token_plan_tier": "Plus",
                           "op_credit_summary": {}},
            "workspace": {},
            "errors": {"workspace": "", "membership": "", "credits": ""},
        }
        with mock.patch.object(mm_oauth, "_identity", return_value=identity), \
                mock.patch.object(mm, "_fetch_usage_snapshot_raw", return_value=snapshot):
            out = mm.enrich_local_account(dict(acc))
        self.assertEqual(out["uid"], "real-uid")
        self.assertEqual(out["dedupe_key"], "real-uid")
        self.assertEqual(out["name"], "Real User")
        self.assertEqual(out["email"], "real@example.test")
        self.assertEqual(out["extra"].get("plan_type"), "Plus")
        self.assertEqual(out["extra"].get("profile_raw"), {"user": {"id": "real-uid"}})
        self.assertEqual(out["extra"].get("quota_raw"), snapshot)

    def test_local_import_persists_enriched_account(self) -> None:
        local = {"id": "minimax_code_abc", "account_id": "minimax_code_abc",
                 "uid": "uid-local-real", "name": "Local Real", "email": "l@example.test",
                 "access_token": "tok-local-0001", "refresh_token": "rt-local-0001",
                 "expires_at": _future(), "region": "cn", "source": "local",
                 "extra": {"region": "cn", "plan_type": "Plus",
                           "quota_raw": {"membership": {"token_plan_tier": "Plus"}}}}
        with mock.patch.object(mm, "read_local_accounts", return_value=[dict(local)]), \
                mock.patch.object(mm, "enrich_local_account", side_effect=lambda a: dict(a)), \
                mock.patch.object(transfer, "_refresh_direct_after_import",
                                  side_effect=self._no_network_refresh):
            conn = store.connect()
            try:
                res = transfer._import_direct(conn, "minimaxcode")
                rows = store.imported_accounts(conn, "minimaxcode")
            finally:
                conn.close()
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["uid"], "uid-local-real")
        self.assertEqual((row["extra"] or {}).get("source"), "local")
        self.assertEqual((row["extra"] or {}).get("plan_type"), "Plus")
        self.assertEqual((row["extra"] or {}).get("region"), "cn")

    def test_cockpit_import_persists_account_fields(self) -> None:
        cockpit_acc = {
            "id": "minimax_code_cp", "account_id": "minimax_code_cp",
            "uid": "uid-cockpit", "name": "Cockpit Account",
            "email": "cp@example.test", "access_token": "tok-cp-0001",
            "refresh_token": "rt-cp-0001", "expires_at": _future(),
            "refresh_expires_at": _future(7200), "region": "intl",
            "plan_type": "Max", "last_used": 1700000200,
            "extra": {"region": "intl", "source": "cockpit"},
        }
        with mock.patch.object(mm, "read_cockpit_accounts", return_value=[dict(cockpit_acc)]), \
                mock.patch.object(transfer, "_refresh_direct_after_import",
                                  side_effect=self._no_network_refresh):
            conn = store.connect()
            try:
                res = transfer._import_direct(conn, "minimaxcode", source="cockpit")
                rows = store.imported_accounts(conn, "minimaxcode")
            finally:
                conn.close()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res.get("imported"), 1, res)
        self.assertEqual(len(rows), 1)
        extra = rows[0]["extra"] or {}
        self.assertEqual(rows[0]["uid"], "uid-cockpit")
        self.assertEqual(extra.get("source"), "cockpit_import")
        self.assertEqual(extra.get("region"), "intl")
        self.assertEqual(extra.get("plan_type"), "Max")
        self.assertEqual(extra.get("last_used"), 1700000200)

    def test_refresh_all_accounts_aggregates_results(self) -> None:
        with mock.patch.object(mm, "read_accounts", return_value=[{"id": "a1"}, {"id": "a2"}]), \
                mock.patch.object(mm, "refresh_account",
                                  side_effect=[{"ok": True}, {"ok": False, "error": "boom"}]):
            res = mm.refresh_all_accounts()
        self.assertFalse(res["ok"])
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["refreshed"], 1)
        self.assertIn("1 个账号刷新失败", res.get("error") or "")

    def test_touch_last_used_updates_account_recency(self) -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "minimaxcode", {
                "dedupe_key": "uid-recency", "account_id": "mm-recency",
                "uid": "uid-recency", "name": "Recency",
                "access_token": "tok-recency-0001", "refresh_token": "rt-recency-0001",
                "expires_at": _future(), "extra": {"region": "cn"},
            })
        finally:
            conn.close()
        acc = mm.find_account("mm-recency", force=True)
        self.assertTrue(mm.touch_last_used(acc, switched=True))
        after = mm.find_account("mm-recency", force=True)
        self.assertGreater(int(after.get("last_used") or 0), 0)
        self.assertGreater(int(after.get("last_switched_at") or 0), 0)


class MiniMaxFrontendTests(unittest.TestCase):
    def test_frontend_minimax_alignment_entries(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "app.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn('const TOKEN_PLATFORMS = [...OAUTH_PLATFORMS, ...TRAE_PLATFORMS, "minimaxcode"];', js)
        self.assertIn('const INSTANCE_PLATFORMS = ["workbuddy", "codebuddy_cn", "codebuddy", ...TRAE_PLATFORMS, "minimaxcode"];', js)
        self.assertIn('const base = state.pid === "minimaxcode" ? "/api/minimax/auto-checkin" : "/api/trae/auto-checkin";', js)
        self.assertIn('isTraeCnPlatform(pid) || pid === "minimaxcode") ? `<button class="pf-act" type="button" data-act="trae-auto-checkin"', js)
        self.assertIn('if (!WB_PROBE_PLATFORMS.includes(platform) && platform !== "minimaxcode") return;', js)
        self.assertIn('if (!WB_PROBE_PLATFORMS.includes(platform) && !isMm) { el.innerHTML = ""; return; }', js)
        self.assertIn('const tblView = isTrae || pid === "minimaxcode";', js)
        self.assertIn('if (pid === "minimaxcode") payload.region =', js)
        self.assertIn('id="set-qa-mm-enabled"', js)
        self.assertIn('platform: "minimaxcode", enabled: !!enabledEl.checked', js)
        self.assertIn('/api/accounts/minimax/login/peek?', js)
        self.assertIn('data-ps-act="inst-open-window"', js)
        self.assertIn('data-ps-act="inst-close-all"', js)
        self.assertIn('/api/workbuddy/instances/open-window', js)
        self.assertIn('/api/workbuddy/instances/close-all', js)


if __name__ == "__main__":
    unittest.main()
