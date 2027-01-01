"""WorkBuddy 系列最终对齐回归：签到、延后、扩展回写与多实例边界。"""
from __future__ import annotations

import json
import os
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
    accounts, cockpit, codebuddy_ext, codebuddy_switch, oauth_login, report, scheduler,
    sessions, store, token_keeper, wb, wb_desktop_crypto, wb_session_sync,
)


class WorkbuddyFinalAlignmentTests(_support.IsolatedCase):
    def test_inactive_retry_backoff_sequence_is_not_doubled(self) -> None:
        now = [1_000_000.0]
        today = "2026-12-31"
        key = "workbuddy::acc"
        expected = (300, 600, 1200, 2400, 3600)
        seen: list[int] = []
        with mock.patch.object(scheduler.time, "time", side_effect=lambda: now[0]):
            for delay in expected:
                self.assertTrue(scheduler._due_for_retry(key, today, 3, 300))
                self.assertEqual(scheduler._retry_state[key]["delay"], delay)
                scheduler._retry_defer(key, today, 300)
                state = scheduler._retry_state[key]
                self.assertEqual(state["delay"], delay)
                self.assertEqual(state["next"], now[0] + delay)
                seen.append(delay)
                now[0] += delay + 1
        self.assertEqual(seen, list(expected))

    def test_zero_retry_limit_keeps_backing_off_until_terminal_state(self) -> None:
        now = [1_000_000.0]
        today = "2026-12-31"
        key = "workbuddy::unlimited"
        with mock.patch.object(scheduler.time, "time", side_effect=lambda: now[0]):
            for _ in range(12):
                self.assertTrue(scheduler._due_for_retry(key, today, 0, 300))
                now[0] += scheduler._retry_state[key]["delay"] + 1
            scheduler._retry_stop(key, today, 0)
            self.assertFalse(scheduler._due_for_retry(key, today, 0, 300))

    def test_checkin_account_keeps_status_metadata_on_early_return(self) -> None:
        meta = {
            "checkin_dates": ["2026-12-30", "2026-12-31"],
            "streak_bonus_days": 7,
            "streak_bonus_credit": 20,
        }
        checked = {
            "ok": True, "active": True, "today_checked_in": True,
            "today_credit": 10, "streak_days": 4, **meta,
        }
        with mock.patch.object(wb, "status_for", return_value=checked):
            res = wb.checkin_account("workbuddy", {"access_token": "tok"})
        self.assertEqual(res["status"], "already_checked")
        self.assertEqual(res["streak_days"], 4)
        for key, value in meta.items():
            self.assertEqual(res[key], value)

        inactive = {"ok": True, "active": False, "streak_days": 4, **meta}
        with mock.patch.object(wb, "status_for", return_value=inactive):
            res2 = wb.checkin_account("workbuddy", {"access_token": "tok"})
        self.assertEqual(res2["status"], "inactive")
        for key, value in meta.items():
            self.assertEqual(res2[key], value)

    def test_ai_checkin_retries_transient_claim_and_allows_missing_code(self) -> None:
        pending = {"ok": True, "active": True, "today_checked_in": False}
        calls: list[int] = []
        sleeps: list[int] = []

        def fake_post(acc, platform, path, **kw):
            calls.append(1)
            if len(calls) == 1:
                return 502, {"code": 10000, "message": "busy"}
            return 200, {"data": {"success": True, "credit": 5, "message": "ok"}}

        with mock.patch.object(wb, "status_for", return_value=pending), \
                mock.patch.object(wb, "_post", side_effect=fake_post), \
                mock.patch.object(wb.time, "sleep", side_effect=sleeps.append):
            res = wb.checkin_account("workbuddy_ai", {"access_token": "tok"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["credit"], 5)
        self.assertEqual(sleeps, [2])
        self.assertEqual(len(calls), 2)

        # WorkBuddy AI 签到接口缺省 code 按 0 处理（Cockpit json_code 口径）
        with mock.patch.object(wb, "_post", return_value=(200, {"data": {
                "today_checked_in": False, "active": True, "streak_days": 3}})):
            st = wb.status_for("workbuddy_ai", {"access_token": "tok", "uid": "u1"})
        self.assertTrue(st["ok"])
        self.assertTrue(st["active"])
        self.assertFalse(st["today_checked_in"])

    def test_local_only_account_reads_back_checkin_metadata(self) -> None:
        info = {
            "last_checkin_time": 1_900_000_000,
            "checkin_streak": 6,
            "checkin_rewards": {"credit": 15},
            "checkin_dates": ["2026-12-31"],
            "streak_bonus_days": 7,
            "streak_bonus_credit": 20,
        }
        self.assertTrue(wb.update_checkin_info(
            "workbuddy", "workbuddy_local_u1", info,
            uid="u1", enterprise_id="org-a"))
        local = {
            "id": "workbuddy_local_u1@org-a",
            "uid": "u1",
            "enterprise_id": "org-a",
            "name": "Local",
            "access_token": "tok",
            "refresh_token": "",
            "expires_at": int(time.time()) + 3600,
            "source": "local",
        }
        with mock.patch.object(wb, "_local_client_accounts", return_value=[dict(local)]), \
                mock.patch.object(wb, "_imported", return_value=[]):
            rows = wb.read_accounts("workbuddy", force=True)
        self.assertEqual(len(rows), 1)
        for key, value in info.items():
            self.assertEqual(rows[0].get(key), value)

    def test_ai_daily_reset_falls_back_to_resource_summary(self) -> None:
        now_ms = 1_900_000_000_000
        reset_ms = now_ms + 3_600_000
        summary = {"Packages": [{
            "PackageCode": cockpit.WB_PACKAGES["free"],
            "CycleResetTime": reset_ms,
        }]}
        self.assertEqual(
            cockpit._wb_ai_daily_reset_ms([], now_ms, summary=summary), reset_ms)
        blocked = {"Packages": [{
            "PackageCode": cockpit.WB_PACKAGES["free"],
            "CycleResetTime": reset_ms,
            "Status": 2,
        }]}
        self.assertIsNone(
            cockpit._wb_ai_daily_reset_ms([], now_ms, summary=blocked))

    def test_extension_refresh_writes_even_without_desktop_db(self) -> None:
        ext_root = os.path.join(self.root, "Code")
        os.makedirs(ext_root, exist_ok=True)
        codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE = (ext_root,)
        before = {
            "uid": "u1", "name": "Nick", "access_token": "old-tok",
            "refresh_token": "old-ref", "expires_at": int(time.time()) + 3600,
            "domain": "www.codebuddy.cn",
        }
        after = {**before, "access_token": "new-tok", "refresh_token": "new-ref"}
        with mock.patch.object(codebuddy_switch, "_mac_password", return_value="pw"), \
                mock.patch.object(codebuddy_switch, "_crypto_platform", return_value="darwin"), \
                mock.patch.object(codebuddy_switch, "_db_path",
                                  return_value=os.path.join(self.root, "missing.vscdb")):
            injected = codebuddy_ext.inject_account(before)
            self.assertTrue(injected["ok"], injected)
            self.assertTrue(codebuddy_switch.sync_refreshed_login(
                "codebuddy_cn", before, after))
            stored = json.loads(codebuddy_ext.read_vscode_secret(
                codebuddy_ext._vscode_state_db(ext_root)))
        self.assertEqual(stored["auth"]["accessToken"], "new-tok")
        self.assertEqual(stored["auth"]["refreshToken"], "new-ref")

    def test_extension_refresh_fails_closed_without_old_token_match(self) -> None:
        ext_root = os.path.join(self.root, "Code")
        os.makedirs(ext_root, exist_ok=True)
        codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE = (ext_root,)
        current = {
            "uid": "u1", "name": "Nick", "access_token": "current-tok",
            "refresh_token": "current-ref", "expires_at": int(time.time()) + 3600,
            "domain": "www.codebuddy.cn",
        }
        after = {**current, "access_token": "new-tok", "refresh_token": "new-ref"}
        with mock.patch.object(codebuddy_switch, "_mac_password", return_value="pw"), \
                mock.patch.object(codebuddy_switch, "_crypto_platform", return_value="darwin"):
            codebuddy_ext.inject_account(current)
            res = codebuddy_ext.sync_refreshed(after, {"uid": "u1"})
            stored = json.loads(codebuddy_ext.read_vscode_secret(
                codebuddy_ext._vscode_state_db(ext_root)))
        self.assertFalse(res["written"])
        self.assertEqual(stored["auth"]["accessToken"], "current-tok")

    def test_instance_switch_never_touches_global_extensions(self) -> None:
        with mock.patch.object(codebuddy_ext, "inject_account") as inject:
            res = codebuddy_switch._inject_extensions(
                "codebuddy_cn", {"uid": "u1"},
                user_data_dir=os.path.join(self.root, "instance"))
        self.assertIsNone(res)
        inject.assert_not_called()

    def test_workbuddy_platform_checkin_configs_do_not_overwrite_each_other(self) -> None:
        conn = store.connect()
        try:
            cfg1, err1 = accounts.set_checkin_config(
                conn, {"enabled": True, "window_start": 500, "window_end": 600},
                platform="workbuddy")
            cfg2, err2 = accounts.set_checkin_config(
                conn, {"enabled": False, "window_start": 700, "window_end": 800},
                platform="workbuddy_ai")
            self.assertIsNone(err1)
            self.assertIsNone(err2)
            self.assertEqual(cfg1["window_start"], 500)
            self.assertEqual(cfg2["window_start"], 700)
            self.assertEqual(
                accounts.get_checkin_config(conn, "workbuddy")["window_end"], 600)
            self.assertFalse(
                accounts.get_checkin_config(conn, "workbuddy_ai")["enabled"])
        finally:
            conn.close()

    def test_resource_chain_uses_enterprise_endpoint_and_expected_body(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        def fake_post(acc, platform, path, timeout=20, body=None, extra_headers=None):
            calls.append((path, body))
            if "enterprise" in path:
                return 200, {"code": 0, "data": {"data": {
                    "limit_num": 100, "used_num": 30,
                }}}
            return 200, {"code": 0, "data": {"data": {"resources": [
                {
                    "PackageCode": cockpit.WB_PRO_PACKAGES["proMon"],
                    "Status": 0, "CycleCapacitySize": 100,
                    "CycleCapacityRemain": 70,
                },
                {
                    "PackageCode": cockpit.WB_PRO_PACKAGES["proYear"],
                    "Status": 2, "CycleCapacitySize": 50,
                    "CycleCapacityRemain": 20,
                },
            ]}}}

        with mock.patch.object(wb, "_post", side_effect=fake_post):
            ent_body, ent_err = cockpit._wb_resource_request(
                "workbuddy", {"enterprise_id": "org-1", "access_token": "tok"})
            recs, body, err = cockpit._wb_resource_fetch_raw(
                "workbuddy", {"enterprise_id": "", "access_token": "tok"})
        self.assertIsNone(ent_err)
        self.assertEqual(ent_body["data"]["Response"]["Data"]["Accounts"][0]["CapacityRemain"], 70)
        self.assertIsNone(err)
        self.assertTrue(calls[0][0].endswith("/get-enterprise-user-usage"))
        self.assertEqual(calls[1][0].endswith("/get-user-resource"), True)
        request_body = calls[1][1] or {}
        self.assertEqual(request_body.get("PageNumber"), 1)
        self.assertEqual(request_body.get("PageSize"), 100)
        self.assertEqual(request_body.get("ProductCode"), "p_tcaca")
        self.assertEqual(request_body.get("Status"), [0, 3])
        self.assertIn("PackageEndTimeRangeBegin", request_body)
        self.assertIn("PackageEndTimeRangeEnd", request_body)
        wrapped = cockpit._wb_resource_wrap("workbuddy", {"id": "a1"}, recs, raw_body=body)
        self.assertEqual(wrapped["quota"]["data"]["remainingCredits"], 70)

    def test_refresh_context_fetches_and_persists_profile_dosage_payment(self) -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "workbuddy", {
                "dedupe_key": "u1", "account_id": "acc-1", "uid": "u1",
                "name": "Old", "email": "", "access_token": "tok",
                "refresh_token": "ref", "expires_at": int(time.time()) + 3600,
                "extra": {"source": "json", "enterprise_id": "org-1"},
            })
        finally:
            conn.close()
        acc = {"id": "acc-1", "dedupe_key": "u1", "uid": "u1", "enterprise_id": "org-1",
               "access_token": "tok", "domain": "www.workbuddy.cn"}
        with mock.patch.object(wb, "fetch_account_profiles", return_value=[{
                "uid": "u1", "enterpriseId": "org-1", "nickname": "New",
                "email": "u@example.com", "type": "personal", "editionType": "pro",
            }]), \
                mock.patch.object(wb, "fetch_dosage_notify", return_value={
                    "data": {"dosageNotifyCode": 10, "dosageNotifyZh": "低",
                             "dosageNotifyEn": "low"}}), \
                mock.patch.object(wb, "fetch_payment_type", return_value={
                    "data": {"paymentType": "PAID"}}):
            patch = wb.refresh_account_context(
                "workbuddy", acc, user_resource={"data": {"ok": True}})
        self.assertEqual(patch["profile_raw"]["nickname"], "New")
        self.assertEqual(patch["dosage_notify"]["code"], "10")
        self.assertEqual(patch["payment_type"], "PAID")
        self.assertEqual(patch["usage_raw"], {"data": {"ok": True}})
        rows = wb._imported("workbuddy")
        row = next(r for r in rows if r["uid"] == "u1")
        self.assertEqual(row["quota_raw"]["userResource"]["data"]["ok"], True)
        self.assertEqual(row["dosage_notify"]["en"], "low")
        conn = store.connect()
        try:
            notice = json.loads(store.meta_get(conn, "wb_dosage_notify") or "{}")
        finally:
            conn.close()
        self.assertIn("workbuddy::acc-1", notice)

    def test_ai_plan_groups_and_expiring_credits(self) -> None:
        now = datetime.now()
        expire = (now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        recs = [
            {"PackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
             "PackageName": "Ultimate", "Status": 0,
             "CycleCapacitySize": 300, "CycleCapacityRemain": 200,
             "CycleEndTime": (now + timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")},
            {"PackageCode": cockpit.WB_PACKAGES["bonus29"],
             "PackageName": "活动奖励", "Status": 0,
             "CycleCapacitySize": 50, "CycleCapacityRemain": 20,
             "CycleEndTime": expire, "DeductionEndTime": expire},
            {"PackageCode": cockpit.WB_PACKAGES["extra"],
             "PackageName": "加量包", "Status": 0,
             "CycleCapacitySize": 10, "CycleCapacityRemain": 8,
             "CycleEndTime": expire, "DeductionEndTime": expire},
        ]
        raw = {"data": {"resourceSummary": {
            "SubscriptionPackageName": "Ultimate",
            "SubscriptionPackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
            "IsPaidUser": True,
        }}}
        data = cockpit._wb_resource_wrap(
            "workbuddy_ai", {"id": "a1"}, recs, raw_body=raw)["quota"]["data"]
        self.assertEqual(data["plan"], "Ultimate")
        self.assertEqual(data["plan_style"], "pro")
        self.assertEqual({g["kind"] for g in data["credit_groups"]},
                         {"planBase", "benefit", "addon"})
        self.assertEqual(data["expiring_soon"], 28.0)
        self.assertEqual(len(data["expiring_packages"]), 2)
        self.assertTrue(any(g["expiring"] for g in data["credit_groups"]))

    def test_expiry_priority_and_active_status_match_cockpit(self) -> None:
        now = datetime.now().replace(microsecond=0)
        soon = (now + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        far = (now + timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        reset = (now + timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")

        def ms(text: str) -> int:
            return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)

        # 国内版：到期取 DeductionEndTime（优先于更晚的 CycleEndTime）
        cn_addon = {"PackageCode": cockpit.WB_PACKAGES["extra"], "Status": 0,
                    "CycleCapacitySize": 10, "CycleCapacityRemain": 5,
                    "CycleEndTime": far, "DeductionEndTime": soon}
        cn_base = {"PackageCode": cockpit.WB_PRO_PACKAGES["proMon"], "Status": 0,
                   "PackageName": "Pro",
                   "CycleCapacitySize": 20, "CycleCapacityRemain": 10,
                   "CycleEndTime": far, "CycleResetTime": reset}
        cn = cockpit._wb_resource_wrap("workbuddy", {"id": "cn"}, [cn_addon, cn_base])["quota"]["data"]
        self.assertEqual(cn["expiring_soon"], 5.0)
        cn_addon_g = next(g for g in cn["credit_groups"] if g["kind"] == "addon")
        self.assertEqual(cn_addon_g["packages"][0]["expiresAtMs"], ms(soon))
        cn_base_g = next(g for g in cn["credit_groups"] if g["kind"] == "planBase")
        self.assertEqual(cn_base_g["expiresAtMs"], ms(reset))

        # 国际版：到期只看 DeductionEndTime；refreshAt 固定 CycleEndTime+1000
        intl_addon = {"PackageCode": cockpit.WB_PACKAGES["extra"], "Status": 0,
                      "CycleCapacitySize": 10, "CycleCapacityRemain": 5,
                      "CycleEndTime": soon, "CycleResetTime": reset}
        intl_base = {"PackageCode": cockpit.WB_PRO_PACKAGES["proMon"], "Status": 0,
                     "PackageName": "Pro",
                     "CycleCapacitySize": 20, "CycleCapacityRemain": 10,
                     "CycleEndTime": soon, "CycleResetTime": reset}
        intl = cockpit._wb_resource_wrap("workbuddy_ai", {"id": "ai"}, [intl_addon, intl_base])["quota"]["data"]
        self.assertEqual(intl["expiring_soon"], 0.0)
        self.assertEqual(intl["expiring_packages"], [])
        intl_base_g = next(g for g in intl["credit_groups"] if g["kind"] == "planBase")
        self.assertEqual(intl_base_g["expiresAtMs"], ms(soon) + 1000)

        # 有效资源判定：缺省 Status 无效（与 Cockpit isActiveResource 一致）
        self.assertFalse(cockpit._wb_is_active_resource({}))
        self.assertFalse(cockpit._wb_is_active_resource({"Status": None, "status": None}))
        self.assertFalse(cockpit._wb_is_active_resource({"Status": 2}))
        self.assertTrue(cockpit._wb_is_active_resource({"Status": 0}))
        self.assertTrue(cockpit._wb_is_active_resource({"Status": "3"}))
        self.assertTrue(cockpit._wb_is_active_resource({"status": 0}))
        self.assertTrue(cockpit._wb_is_active_resource({"Unlimited": True}))
        self.assertEqual(cockpit._wb_active_package_code({"PackageCode": cockpit.WB_PACKAGES["free"]}), "")
        no_status = cockpit._wb_resource_wrap(
            "workbuddy", {"id": "x"}, [{"PackageCode": cockpit.WB_PACKAGES["free"],
                                        "CycleCapacitySize": 10, "CycleCapacityRemain": 5}])["quota"]["data"]
        self.assertEqual(no_status["remainingCredits"], 0.0)

    def test_oauth_url_version_and_login_session_id(self) -> None:
        from wooldash import oauth_login
        url = oauth_login._decorate_url(
            "https://www.codebuddy.cn/login?state=abc", "codebuddy",
            oauth_login._FLOWS["codebuddy_cn"], version="4.1.0")
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(query.get("version"), "4.1.0")
        sid = query.get("loginSessionId", "")
        self.assertEqual(len(sid), 36)
        self.assertIn("-", sid)
        ai_url = oauth_login._decorate_url(
            "https://www.workbuddy.ai/login?state=abc", "workbuddy_ai",
            oauth_login._FLOWS["workbuddy_ai"], version="9.9.9")
        ai_query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(ai_url).query))
        self.assertNotIn("version", ai_query)
        self.assertEqual(len(ai_query.get("loginSessionId", "")), 36)

    def test_credit_packages_pagination_and_recent_usage_header(self) -> None:
        calls: list[tuple[str, dict, dict]] = []

        def fake_post(acc, platform, path, timeout=20, body=None, extra_headers=None):
            calls.append((path, body or {}, extra_headers or {}))
            if path.endswith("get-user-request-usage"):
                return 200, {"code": 0, "data": {"data": [{
                    "requestId": "r1", "requestTime": "2026-12-31",
                    "inputTrunc": 1, "input": 2, "credit": 3, "model": "m",
                }]}}
            return 200, {"code": 0, "data": {
                "Accounts": [{"ResourceId": "p1", "CapacityType": 1}],
                "TotalCount": 500,
            }}

        codes = [wb.WB_CREDIT_PAID_CODES[0], wb.WB_CREDIT_FREE_CODES[0]]
        with mock.patch.object(wb, "_post", side_effect=fake_post):
            res = wb.fetch_credit_packages(
                {"access_token": "tok"}, "workbuddy", codes, expired=False, page=2)
            recent = wb.fetch_recent_credit_usage({"access_token": "tok"}, "workbuddy")
        self.assertTrue(res["hasMore"])
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(len(calls), 3)
        for path, body, headers in calls[:2]:
            self.assertIn("packages", path)
            self.assertEqual(body["PageNumber"], 2)
            self.assertEqual(body["Status"], [0, 3])
            self.assertEqual(body["OnlyValidPeriod"], True)
            expected = ([codes[0]] if "paid-packages" in path else [codes[1]])
            self.assertEqual(body["PackageCodes"], expected)
        self.assertEqual(calls[2][2].get("X-Client-Platform"), "workbuddy")
        self.assertEqual(recent[0]["requestId"], "r1")

    def test_token_keeper_skips_readonly_local_and_desktop_owned_accounts(self) -> None:
        conn = store.connect()
        now = 1_700_000_000
        rows = [
            {"id": "local", "source": "local", "refresh_token": "r",
             "expires_at": (now + 60) * 1000, "access_token": "old"},
            {"id": "owned", "source": "json", "refresh_token": "r",
             "expires_at": (now + 60) * 1000, "access_token": "old"},
            {"id": "normal", "source": "json", "refresh_token": "r",
             "expires_at": (now + 60) * 1000, "access_token": "old"},
        ]
        with mock.patch.object(wb, "read_accounts", return_value=rows), \
                mock.patch.object(wb, "desktop_session_owned",
                                  side_effect=lambda plat, acc: acc["id"] == "owned"), \
                mock.patch.object(wb, "find_account",
                                  side_effect=lambda plat, aid, force=True: next(
                                      (a for a in rows if a["id"] == aid), None)), \
                mock.patch.object(wb, "_ensure_token", return_value=True) as ensure:
            res = token_keeper.run_cycle(
                conn, force=True, platform="workbuddy", now=now)
        ensure.assert_called_once()
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(res["skipped"], 2)

    def test_unknown_encrypted_path_is_rejected_and_ai_bundle_is_filtered(self) -> None:
        key = b"k" * 32
        raw = {
            "account": {
                "uid": "u1",
                "secretExtra": wb_desktop_crypto._seal_wrapper("hidden", key),
            },
        }
        with mock.patch.object(wb_desktop_crypto, "get_key", return_value=key):
            self.assertIsNone(wb_desktop_crypto.decode_session(raw, international=False))

        ai_app = "/Applications/WorkBuddy AI.app"
        wb_app = "/Applications/WorkBuddy.app"
        ai_norm = os.path.normpath(ai_app)
        wb_norm = os.path.normpath(wb_app)
        ai_exe = os.path.join("/Applications", "WorkBuddy AI.app", "Contents", "MacOS", "app")
        wb_exe = os.path.join("/Applications", "WorkBuddy.app", "Contents", "MacOS", "app")
        with mock.patch.object(wb_desktop_crypto.os.path, "isdir",
                               side_effect=lambda path: os.path.normpath(path) in (ai_norm, wb_norm)), \
                mock.patch.object(wb_desktop_crypto, "_mac_bundle_id",
                                  side_effect=lambda path: (
                                      "com.workbuddy.workbuddy-ai" if os.path.normpath(path) == ai_norm
                                      else "com.example.other")), \
                mock.patch.object(wb_desktop_crypto, "_mac_app_executable",
                                  side_effect=lambda path: os.path.join(path, "Contents", "MacOS", "app")):
            self.assertEqual(
                wb_desktop_crypto._mac_executables(True),
                [ai_exe])
            self.assertEqual(
                wb_desktop_crypto._mac_executables(False),
                [wb_exe])

    def test_readonly_view_keeps_plan_style_and_credit_groups(self) -> None:
        groups = [{
            "kind": "planBase", "label": "套餐基础额度", "total": 300,
            "remaining": 200, "used": 100, "used_percent": 33.33,
            "expiring": False, "packages": [],
        }]
        row = {
            "account_id": "a1", "name": "Account", "plan": "Ultimate", "uid": "u1",
            "quota": {
                "status": "ok", "remaining": 200, "total": 300,
                "plan_style": "pro", "expiring_soon": 12,
                "credit_groups": groups, "raw": {"packages": []},
            },
        }
        view = report._ro_account_view(
            row, None, True, lambda _row: {}, plat="workbuddy_ai")
        self.assertEqual(view["plan_style"], "pro")
        self.assertEqual(view["credit_groups"], groups)
        self.assertEqual(view["expiring_soon"], 12)

    def test_frontend_consumes_workbuddy_credit_groups_and_plan_style(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "app.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("function workbuddyCreditGroups(account)", js)
        self.assertIn("account?.credit_groups", js)
        self.assertIn("planBadgeClass(a.plan, a.plan_style)", js)
        self.assertIn('["24h 临期积分", fmtC(a.expiring_soon ?? 0)', js)
        self.assertIn("wbGroups.map(cmCreditGroupHtml)", js)


class WorkbuddyAuditRegressionTests(_support.IsolatedCase):
    def _profile(self, **extra):
        profile = {"uid": "u-oauth", "enterpriseId": "ent-1", "type": "personal",
                   "nickname": "Profile", "email": "p@example.com", "pluginEnabled": True}
        profile.update(extra)
        return profile

    def _token(self):
        future = int(time.time()) + 3600
        return {"access_token": "tok", "refresh_token": "ref", "token_type": "Bearer",
                "expires_at": future, "refresh_expires_at": future + 86400,
                "domain": "www.workbuddy.cn"}

    def test_oauth_auth_raw_uses_platform_specific_session_shapes(self) -> None:
        profile = self._profile()
        token = self._token()
        with mock.patch.object(wb, "fetch_account_profiles") as fetch:
            domestic = oauth_login._oauth_auth_raw("workbuddy", token, profile)
        fetch.assert_not_called()
        self.assertEqual(domestic["account"]["uid"], "u-oauth")
        self.assertEqual(domestic["auth"]["accessToken"], "tok")
        self.assertEqual(len(domestic["accounts"]), 1)
        self.assertEqual(len(domestic["allAccounts"]), 1)

        with mock.patch.object(wb, "fetch_account_profiles") as fetch:
            intl_code = oauth_login._oauth_auth_raw("codebuddy", token, profile)
        fetch.assert_not_called()
        self.assertEqual(intl_code["accessToken"], "tok")
        self.assertNotIn("auth", intl_code)

        profiles = [
            {"uid": "u-oauth", "enterpriseId": "ent-1", "type": "personal",
             "pluginEnabled": True, "nickname": "Enabled One"},
            {"uid": "u-oauth", "enterpriseId": "ent-1", "type": "personal",
             "pluginEnabled": True, "nickname": "Enabled Two"},
            {"uid": "u-oauth", "enterpriseId": "ent-1", "type": "team",
             "pluginEnabled": True, "nickname": "Enabled Team"},
            {"uid": "u-oauth", "enterpriseId": "ent-2", "type": "personal",
             "pluginEnabled": False, "nickname": "Disabled Other"},
        ]
        with mock.patch.object(wb, "fetch_account_profiles", return_value=profiles):
            cn = oauth_login._oauth_auth_raw("codebuddy_cn", token, profile)
        self.assertNotIn("allAccounts", cn)
        self.assertEqual([row["nickname"] for row in cn["accounts"]],
                         ["Enabled One", "Enabled Two", "Enabled Team"])
        # 同 UID/租户/版次存在多个启用账号时不能借用其中任意一条资料。
        self.assertEqual(cn["account"]["nickname"], "Profile")

        unique = [profiles[0], profiles[3]]
        with mock.patch.object(wb, "fetch_account_profiles", return_value=unique):
            cn_unique = oauth_login._oauth_auth_raw(
                "codebuddy_cn", token, dict(profile, type="personal"))
        self.assertEqual(cn_unique["account"]["nickname"], "Enabled One")

        with mock.patch.object(wb, "fetch_account_profiles", return_value=profiles):
            ai = oauth_login._oauth_auth_raw("workbuddy_ai", token, profile)
        self.assertEqual([row["nickname"] for row in ai["accounts"]],
                         ["Enabled One", "Enabled Two", "Enabled Team"])
        self.assertEqual(len(ai["allAccounts"]), 4)
        self.assertTrue(any(row.get("pluginEnabled") is False for row in ai["allAccounts"]))

    def test_oauth_identity_matching_uses_email_without_crossing_uid(self) -> None:
        self.assertTrue(oauth_login._identity_matches("UID-1", "", " uid-1 ", ""))
        self.assertTrue(oauth_login._identity_matches(
            "", " same@example.com ", "", "SAME@example.com"))
        self.assertFalse(oauth_login._identity_matches(
            "uid-a", "same@example.com", "uid-b", "same@example.com"))
        self.assertFalse(oauth_login._identity_matches("", "", "", ""))

        res = oauth_login._finish_login(
            {"platform": "workbuddy",
             "target": {"id": "acc", "uid": "", "email": "owner@example.com",
                        "enterprise_id": "ent-1"}},
            {"uid": "other-uid", "email": "intruder@example.com",
             "enterpriseId": "ent-1"}, self._token())
        self.assertEqual(res.get("status"), "error")
        self.assertIn("不一致", res.get("error") or "")

    def test_ai_oauth_start_timeout_and_untrusted_host_validation(self) -> None:
        with mock.patch.object(oauth_login, "_request_json_retry",
                               return_value=(0, {})) as retry:
            with self.assertRaises(oauth_login.OAuthError):
                oauth_login.start_login("workbuddy_ai")
        kwargs = retry.call_args.kwargs
        self.assertEqual(kwargs.get("timeout"), 8)
        self.assertEqual(kwargs.get("total_timeout"), 8)
        self.assertEqual(kwargs.get("attempts"), 2)

        body = {"code": 0, "data": {
            "state": "state-1", "authUrl": "http://evil.example/login?state=state-1"}}
        with mock.patch.object(oauth_login, "_request_json_retry",
                               return_value=(200, body)):
            with self.assertRaises(oauth_login.OAuthError) as ctx:
                oauth_login.start_login("workbuddy_ai")
        self.assertIn("来源不受信任", str(ctx.exception))

    def test_quota_alert_config_is_independent_per_workbuddy_platform(self) -> None:
        conn = store.connect()
        try:
            legacy = wb.quota_alert_config(conn)
            self.assertFalse(legacy["enabled"])
            saved, err = wb.set_quota_alert_config(
                conn, {"enabled": True, "threshold": 40}, platform="workbuddy")
            self.assertIsNone(err)
            self.assertTrue(saved["enabled"])
            self.assertEqual(saved["threshold"], 40)
            saved_ai, err2 = wb.set_quota_alert_config(
                conn, {"enabled": True, "threshold": 15}, platform="workbuddy_ai")
            self.assertIsNone(err2)
            self.assertEqual(saved_ai["threshold"], 15)
            self.assertEqual(wb.quota_alert_config(conn, "workbuddy")["threshold"], 40)
            self.assertEqual(wb.quota_alert_config(conn, "workbuddy_ai")["threshold"], 15)
            self.assertFalse(wb.quota_alert_config(conn, "codebuddy_cn")["enabled"])
            wb.set_quota_alert_config(conn, {"enabled": True, "threshold": 25})
            self.assertTrue(wb.quota_alert_config(conn)["enabled"])
        finally:
            conn.close()

    def test_ai_quota_alert_only_current_account_with_recommendation(self) -> None:
        conn = store.connect()
        try:
            wb.set_quota_alert_config(
                conn, {"enabled": True, "threshold": 20}, platform="workbuddy_ai")
            store.save_accounts(
                conn, "workbuddy_ai",
                [{"id": "a1", "name": "Current"}, {"id": "a2", "name": "Other"},
                 {"id": "a3", "name": "Healthy"}, {"id": "a4", "name": "Broken"}],
                {"a1": {"remaining": 5, "total": 100},
                 "a2": {"remaining": 1, "total": 100},
                 "a3": {"remaining": 90, "total": 100},
                 "a4": {"status": "error", "remaining": 0, "total": 0}},
            )
            identifiers = {
                ("workbuddy_ai", "a1"): ("uid1", ""),
                ("workbuddy_ai", "a2"): ("uid2", ""),
                ("workbuddy_ai", "a3"): ("uid3", ""),
                ("workbuddy_ai", "a4"): ("uid4", ""),
            }
            meta = [
                {"id": "a1", "email": "a1@example.com"},
                {"id": "a2", "email": "a2@example.com"},
                {"id": "a3", "email": "a3@example.com"},
                {"id": "a4", "email": "a4@example.com"},
            ]
            with mock.patch.object(wb, "identity_map", return_value=identifiers), \
                    mock.patch.object(report, "current_account_identities",
                                      return_value={"workbuddy_ai": {("uid1", "")}}), \
                    mock.patch.object(wb, "read_accounts", return_value=meta):
                alerts = wb.run_quota_alert_if_needed(conn)
        finally:
            conn.close()
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["account_id"], "a1")
        self.assertEqual(alert["platform"], "workbuddy_ai")
        self.assertEqual(alert["recommended_account_id"], "a3")
        self.assertEqual(alert["recommended_email"], "a3@example.com")
        self.assertEqual(alert["email"], "a1@example.com")

    def test_ai_summary_only_resource_fallback_builds_plan_base_group(self) -> None:
        now = datetime.now()
        summary = {
            "SubscriptionPackageName": "Ultimate",
            "SubscriptionPackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
            "IsPaidUser": True,
            "Packages": [
                {"PackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
                 "PackageName": "Ultimate", "CycleTotalCapacity": 300,
                 "CycleRemainCapacity": 200, "CycleUsedCapacity": 100,
                 "CycleResetTime": (now + timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")},
                {"PackageCode": cockpit.WB_PACKAGES["bonus29"],
                 "PackageName": "Bonus", "CycleTotalCapacity": 50,
                 "CycleRemainCapacity": 20},
            ],
        }
        data = cockpit._wb_resource_wrap(
            "workbuddy_ai", {"id": "a1"}, [], raw_body={
                "code": 0, "data": {"resourceSummary": summary}})
        quota = data["quota"]["data"]
        self.assertEqual(quota["remainingCredits"], 220.0)
        self.assertEqual(quota["totalCredits"], 350.0)
        self.assertEqual(quota["plan"], "Ultimate")
        self.assertEqual(quota["plan_style"], "pro")
        base = next(group for group in quota["credit_groups"] if group["kind"] == "planBase")
        self.assertEqual(base["total"], 300.0)
        self.assertEqual(base["remaining"], 200.0)
        self.assertEqual(base["packages"][0]["packageCode"],
                         cockpit.WB_PRO_PACKAGES["flagship"])

    def test_ai_summary_total_aligns_with_synthesized_base_group(self) -> None:
        now = datetime.now()
        summary = {
            "SubscriptionPackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
            "Packages": [
                {"PackageCode": cockpit.WB_PRO_PACKAGES["flagship"],
                 "CycleTotalCapacity": 300, "CycleRemainCapacity": 200,
                 "CycleResetTime": (now + timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")},
                {"PackageCode": cockpit.WB_PACKAGES["bonus29"],
                 "CycleTotalCapacity": 50, "CycleRemainCapacity": 20},
            ],
        }
        end = (now + timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        bonus = {"PackageCode": cockpit.WB_PACKAGES["bonus29"], "Status": 0,
                 "CycleTotalCapacity": 50, "CycleRemainCapacity": 20,
                 "CycleEndTime": end, "DeductionEndTime": end}
        quota = cockpit._wb_resource_wrap(
            "workbuddy_ai", {"id": "a1"}, [bonus], raw_body={
                "code": 0, "data": {"resourceSummary": summary}})["quota"]["data"]
        self.assertEqual(quota["remainingCredits"], 220.0)
        self.assertEqual(quota["totalCredits"], 350.0)
        base = next(group for group in quota["credit_groups"] if group["kind"] == "planBase")
        self.assertEqual(base["total"], 300.0)

    def test_raw_post_sends_accept_language_matching_platform(self) -> None:
        seen: list[str] = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(req, timeout=None, context=None):
            seen.append(req.get_header("Accept-language") or "")
            return Response()

        with mock.patch.object(wb.urllib.request, "urlopen", side_effect=fake_urlopen):
            wb._raw_post({"access_token": "tok"}, "workbuddy_ai", "/v2/plugin/test")
            wb._raw_post({"access_token": "tok"}, "workbuddy", "/v2/plugin/test")
        self.assertEqual(seen, ["en", "zh"])

    def test_pin_migration_failure_fails_sync_and_triggers_rollback(self) -> None:
        meta = {"platforms": {"workbuddy": {"last_uid": "old"}}}
        with mock.patch.object(wb_session_sync, "_workbuddy_paths",
                               return_value=(self.home, os.path.join(self.home, "wb.db"), "")), \
                mock.patch.object(wb_session_sync, "_select_extension_data_roots",
                                  return_value=[]), \
                mock.patch.object(wb_session_sync, "_remap_workbuddy_db",
                                  return_value={"sessions": 0, "spaces": 0}), \
                mock.patch.object(wb_session_sync, "_workbuddy_legacy_db_candidates",
                                  return_value=[]), \
                mock.patch.object(wb_session_sync, "_remap_legacy_db", return_value=0), \
                mock.patch.object(wb_session_sync, "_active_backup", return_value=None), \
                mock.patch.object(wb_session_sync, "_transfer_local_pins",
                                  side_effect=RuntimeError("pins corrupt")):
            res = wb_session_sync._sync_workbuddy_like_locked(
                "workbuddy", "new-uid", "manual", True, meta, "old-uid", self.home)
        self.assertFalse(res.get("ok"))
        self.assertIn("pins corrupt", res.get("error") or "")
        self.assertTrue(res.get("rolled_back"))

    def test_client_process_markers_do_not_cross_products(self) -> None:
        with mock.patch.object(sessions, "_configured_app_path", return_value=""), \
                mock.patch.object(sessions.os, "name", "posix"):
            workbuddy = sessions._client_process_markers("workbuddy")
            ai = sessions._client_process_markers("workbuddy_ai")
            cn = sessions._client_process_markers("codebuddy_cn")
            intl = sessions._client_process_markers("codebuddy")
            self.assertIn("/applications/workbuddy.app/", workbuddy)
            self.assertNotIn("/applications/workbuddy.app/", ai)
            self.assertIn("/applications/workbuddy ai.app/", ai)
            self.assertNotIn("/applications/codebuddy.app/", cn)
            self.assertIn("/applications/workbuddy code cn.app/", cn)
            self.assertIn("/applications/codebuddy.app/", intl)
            self.assertNotIn("/applications/workbuddy code cn.app/", intl)
        with mock.patch.object(sessions, "_configured_app_path", return_value=""), \
                mock.patch.object(sessions.os, "name", "nt"):
            workbuddy = sessions._client_process_markers("workbuddy")
            ai = sessions._client_process_markers("workbuddy_ai")
            cn = sessions._client_process_markers("codebuddy_cn")
            intl = sessions._client_process_markers("codebuddy")
            self.assertIn("workbuddy.exe", workbuddy)
            self.assertNotIn("workbuddy.exe", ai)
            self.assertIn("workbuddy ai.exe", ai)
            self.assertNotIn("codebuddy.exe", cn)
            self.assertIn("workbuddy code cn.exe", cn)
            self.assertNotIn("workbuddy code cn.exe", intl)


if __name__ == "__main__":
    unittest.main()
