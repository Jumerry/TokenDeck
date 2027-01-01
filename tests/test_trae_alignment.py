"""TRAE 对齐 Cockpit 的边界回归测试。"""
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

from wooldash import accounts, instances, scheduler, store, trae, transfer


def _pack(product_type: int, *, quota: dict | None = None,
          usage: dict | None = None, status: int | None = 1) -> dict:
    base = {
        "product_type": product_type,
        "quota": quota or {},
        "product_extra": {},
    }
    pack = {
        "entitlement_base_info": base,
        "usage": usage or {},
    }
    if status is not None:
        pack["status"] = status
    return pack


class TraeAlignmentTests(_support.IsolatedCase):
    def test_usage_model_credits_fast_request_and_usd(self) -> None:
        credits_usage = {
            "is_credits_billing": True,
            "user_entitlement_pack_list": [
                _pack(1, quota={"credits_limit": 100}, usage={"credits_amount": 25}),
                _pack(2, quota={"credits_limit": 50}, usage={"credits_amount": 10}),
            ],
        }
        credits = trae._trae_usage_model(credits_usage, {}, True)
        self.assertEqual(credits["usage_model"], "credits")
        self.assertEqual(credits["credits_used"], 35)
        self.assertEqual(credits["credits_limit"], 150)
        self.assertEqual(credits["credits_remaining"], 115)
        self.assertFalse(credits["credits_unlimited"])
        self.assertFalse(credits["usage_exhausted"])
        self.assertIsNone(credits["fast_request_available"])

        no_flag = trae._trae_usage_model(
            {"user_entitlement_pack_list": credits_usage["user_entitlement_pack_list"]},
            {}, True,
        )
        self.assertNotEqual(no_flag["usage_model"], "credits")
        self.assertIsNone(no_flag["credits_remaining"])

        unlimited = trae._trae_usage_model({
            "is_credits_billing": True,
            "user_entitlement_pack_list": [
                _pack(1, quota={"credits_limit": -1}, usage={"credits_amount": 99}),
            ],
        }, {}, True)
        self.assertTrue(unlimited["credits_unlimited"])
        self.assertIsNone(unlimited["credits_limit"])
        self.assertFalse(unlimited["usage_exhausted"])

        fast = trae._trae_usage_model({
            "user_entitlement_pack_list": [_pack(
                1,
                quota={"premium_model_fast_request_limit": 10},
                usage={"premium_model_fast_amount": 4},
            )],
        }, {}, True)
        self.assertEqual(fast["usage_model"], "fast_request")
        self.assertEqual(
            (fast["fast_request_available"], fast["fast_request_limit"], fast["fast_request_used"]),
            (6, 10, 4),
        )
        self.assertEqual(fast["used_percent"], 40)

        fast_unlimited = trae._trae_usage_model({
            "user_entitlement_pack_list": [_pack(
                1,
                quota={"premium_model_fast_request_limit": -1},
                usage={"premium_model_fast_amount": 4},
            )],
        }, {}, True)
        self.assertEqual(fast_unlimited["fast_request_available"], -1)
        self.assertEqual(fast_unlimited["used_percent"], 0)
        self.assertFalse(fast_unlimited["usage_exhausted"])

        usd = trae._trae_usage_model({
            "user_entitlement_pack_list": [_pack(
                1,
                quota={"basic_usage_limit": 10, "bonus_usage_limit": 5},
                usage={"basic_usage_amount": 5, "bonus_usage_amount": 2},
            )],
        }, {}, False)
        self.assertEqual(usd["usage_model"], "usd")
        self.assertEqual((usd["spent_usd"], usd["total_usd"], usd["used_percent"]), (5, 10, 50))
        self.assertEqual((usd["bonus_quota"], usd["bonus_usage"]), (5, 2))

    def test_usage_error_code_and_empty_payload_fall_back_without_fake_zero(self) -> None:
        failed = trae._trae_usage_model({
            "code": 500,
            "is_credits_billing": True,
            "user_entitlement_pack_list": [
                _pack(1, quota={"credits_limit": 100}, usage={"credits_amount": 25}),
            ],
        }, {}, False)
        self.assertEqual(failed["usage_model"], "usd")
        self.assertIsNone(failed["spent_usd"])
        self.assertIsNone(failed["total_usd"])
        self.assertIsNone(failed["credits_remaining"])
        self.assertFalse(failed["usage_exhausted"])

        empty = trae._trae_usage_model({}, {"identityStr": "Pro"}, False, plan_reset_at=1700000000)
        self.assertEqual(empty["usage_model"], "usd")
        self.assertEqual(empty["identity_str"], "Pro")
        self.assertEqual(empty["reset_at"], 1700000000)
        self.assertIsNone(empty["basic_quota"])
        self.assertFalse(empty["pay_as_you_go_open"])
        self.assertIsNone(empty["pay_as_you_go_usd"])

    def test_usage_dashboard_fast_request_evidence(self) -> None:
        dashboard = {
            "user_current_entitlement_list": {
                "user_entitlement_pack_list": [_pack(1, quota={}, usage={})],
            },
        }
        result = trae._trae_usage_model(dashboard, {}, True)
        self.assertEqual(result["usage_model"], "fast_request")
        self.assertEqual(
            (result["fast_request_available"], result["fast_request_limit"], result["fast_request_used"]),
            (0, 0, 0),
        )
        self.assertTrue(result["usage_exhausted"])

    def test_fast_request_includes_promo_packs_and_clamps_percent(self) -> None:
        result = trae._trae_usage_model({
            "user_entitlement_pack_list": [
                _pack(1, quota={"basic_usage_limit": 10}, usage={"basic_usage_amount": 1}),
                _pack(
                    trae.TRAE_PRODUCT_TYPE["PROMO_CODE"],
                    quota={"premium_model_fast_request_limit": 5},
                    usage={"premium_model_fast_amount": 9},
                ),
            ],
        }, {}, True)
        self.assertEqual(result["usage_model"], "fast_request")
        self.assertEqual(
            (result["fast_request_available"], result["fast_request_limit"],
             result["fast_request_used"]),
            (0, 5, 9),
        )
        self.assertEqual(result["used_percent"], 100)
        self.assertTrue(result["usage_exhausted"])

    def test_routing_whitelist_region_and_cookie(self) -> None:
        acc = {
            "platform": "trae",
            "extra": {
                "trae_auth_raw": {
                    "storeRegion": "singapore-central",
                    "loginHost": "https://growsg-normal.trae.ai",
                    "authClientId": "client-test",
                    "headers": {"Cookie": "sid=abc"},
                },
            },
        }
        routing = trae._account_routing(acc)
        self.assertEqual(routing["store_region"], "SG")
        self.assertEqual(routing["login_host"], "https://growsg-normal.trae.ai")
        self.assertEqual(routing["client_id"], "client-test")
        self.assertEqual(trae._account_cookie(acc), "sid=abc")
        merged = trae._merge_auth_raw(acc, {"Result": {"ok": True}})
        self.assertEqual(merged["AIRegion"], "SG")
        self.assertEqual(merged["storeRegion"], "SG")
        self.assertEqual(merged["authClientId"], "client-test")
        headers = trae._checkin_headers({
            **acc, "uid": "u-route", "access_token": "token",
        })
        self.assertEqual(headers["x-user-region"], "sg")
        self.assertEqual(headers["Cookie"], "sid=abc")
        self.assertEqual(
            trae._origin_from_host("https://user:pass@growsg-normal.trae.ai"),
            "",
        )
        self.assertEqual(trae._origin_from_host("https://evil.example"), "")
        self.assertEqual(trae._origin_from_host("http://growsg-normal.trae.ai"), "")
        self.assertEqual(
            trae._account_origin_for_region("trae", store_region="USTTP"),
            "https://grow-normal.traeapi.us",
        )
        self.assertEqual(
            trae._account_origin_for_region("trae_solo_cn"),
            "https://api.trae.cn",
        )
        self.assertIn(
            "https://api.trae.cn/",
            trae._pay_urls({"platform": "trae_solo_cn"}, "usage")[0],
        )

    def test_pending_login_is_isolated_by_platform_and_reads_legacy_intl(self) -> None:
        base = {
            "id": "login-1", "status": "pending", "created": time.time(),
            "verifier": "v", "private_pem": "private", "public_pem": "public",
            "trace": "trace", "port": 12345, "verification_uri": "https://example.test",
        }
        cn = {**base, "platform": "trae_cn"}
        intl = {**base, "id": "login-2", "platform": "trae"}
        trae._persist_pending(cn)
        trae._persist_pending(intl)
        self.assertIsNotNone(trae._load_pending_for_platform("trae_cn"))
        self.assertEqual(trae._load_pending_for_platform("trae")["id"], "login-2")
        self.assertIsNone(trae._load_pending_for_platform("trae_solo"))
        self.assertNotEqual(
            trae._pending_path("trae_cn"),
            trae._pending_path("trae_solo_cn"),
        )

        legacy_path = os.path.join(trae._pending_dir(), "trae_oauth_pending.json")
        _support.write_json(legacy_path, {
            key: value for key, value in intl.items() if key != "platform"
        })
        legacy = trae._load_pending_for_platform("trae")
        self.assertEqual(legacy["id"], "login-2")
        self.assertEqual(trae._load_pending_for_platform("trae_cn")["id"], "login-1")

    def test_metadata_merge_skips_stale_response_after_credential_change(self) -> None:
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "uid-meta", "name": "Original",
                "access_token": "old-token", "refresh_token": "refresh",
                "extra": {"trae_auth_raw": {"userId": "uid-meta"}},
            })
            acc = accounts.get_account(conn, saved["id"])
            calls = []

            def fake_http(url, body, headers=None, timeout=20, proxy=""):
                calls.append(url)
                if len(calls) == 1:
                    accounts.update_account(conn, saved["id"], access_token="new-token")
                    return 200, {
                        "Result": {
                            "ScreenName": "Stale Name",
                            "NonPlainTextEmail": "stale@example.com",
                            "IsLogin": True,
                        },
                    }
                return 200, {"Result": {"status": "ok", "IsLogin": True}}

            with mock.patch.object(trae, "_http_json", side_effect=fake_http):
                result = trae._post_refresh_profile(acc)
            self.assertTrue(result.get("_merge_skipped"))
            latest = accounts.get_account(conn, saved["id"])
            self.assertEqual(latest["name"], "Original")
            self.assertEqual(latest["access_token"], "new-token")
            self.assertNotIn("trae_profile_raw", json.loads(latest.get("extra") or "{}"))
        finally:
            conn.close()

    def test_idle_storage_repair_does_not_overwrite_network_concurrent_change(self) -> None:
        conn = store.connect()
        try:
            saved = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "uid-repair", "name": "Repair",
                "access_token": "old", "refresh_token": "refresh",
            })
        finally:
            conn.close()
        storage = os.path.join(self.root, "storage.json")
        _support.write_json(storage, {"before": True})

        def refresh(_acc, force=False):
            _support.write_json(storage, {"changed_by_client": True})
            return True

        with mock.patch.object(trae, "_idle_bound_storage", return_value=True), \
                mock.patch.object(trae, "_refresh_token", side_effect=refresh), \
                mock.patch("wooldash.trae_switch.inject_account") as inject:
            self.assertFalse(trae._repair_idle_storage(saved, storage))
            inject.assert_not_called()
        self.assertEqual(_support.read_json(storage), {"changed_by_client": True})

    def test_running_bound_contexts_keep_same_account_in_multiple_instances(self) -> None:
        default_dir = os.path.join(self.root, "default")
        first_dir = os.path.join(self.root, "instance-1")
        second_dir = os.path.join(self.root, "instance-2")
        state = {
            "defaultSettings": {"bindAccountId": "acc-1", "lastPid": 11, "lastPidStart": 1},
            "instances": [
                {"bindAccountId": "acc-1", "userDataDir": first_dir, "lastPid": 12, "lastPidStart": 2},
                {"bindAccountId": "acc-1", "userDataDir": second_dir, "lastPid": 13, "lastPidStart": 3},
            ],
        }
        with mock.patch.object(instances, "_default_user_data_dir", return_value=default_dir), \
                mock.patch.object(instances, "_load", side_effect=lambda plat: state if plat == "trae_cn" else {}), \
                mock.patch.object(instances, "_pid_running", return_value=True):
            contexts = instances.trae_bound_account_contexts()
        self.assertEqual(len(contexts), 3)
        self.assertEqual({item["account_id"] for item in contexts}, {"acc-1"})
        self.assertEqual(len({item["storage_path"] for item in contexts}), 3)
        self.assertTrue(all(item["running"] for item in contexts))

    def test_trae_cn_logs_merge_by_day_and_keep_duration_sum(self) -> None:
        conn = store.connect()
        try:
            rows = [
                ("2027-01-02 09:00:00", "2027-01-02", "trae_cn", "a", "A", "auto", "failed", "retry", None, 100),
                ("2027-01-02 09:01:00", "2027-01-02", "trae_solo_cn", "a", "A", "auto", "success", "ok", 5, 50),
                ("2027-01-02 09:01:00", "2027-01-02", "trae_cn", "b", "B", "auto", "inactive", "off", None, 30),
                ("2027-01-02 10:00:00", "2027-01-02", "trae_cn", "c", "C", "manual", "success", "manual", 1, 999),
                ("2027-01-01 09:00:00", "2027-01-01", "trae_cn", "a", "A", "auto", "failed", "bad", None, 20),
            ]
            conn.executemany(
                "INSERT INTO checkin_logs (ts,date,platform,account_id,account_name,action,status,message,credit,duration_ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
            result = scheduler.trae_cn_checkin_logs(conn, limit=30)
        finally:
            conn.close()
        logs = result["logs"]
        self.assertEqual([item["date"] for item in logs], ["2027-01-02", "2027-01-01"])
        latest = logs[0]
        self.assertEqual(latest["duration_ms"], 180)
        self.assertEqual(latest["success_count"], 1)
        self.assertEqual(latest["inactive_count"], 1)
        self.assertEqual(latest["total_accounts"], 1)
        self.assertEqual(latest["status"], "success")
        self.assertEqual(len(latest["details"]), 2)
        self.assertEqual(
            next(item for item in latest["details"] if item["accountId"] == "a")["status"],
            "success",
        )
        conn = store.connect()
        try:
            cleared = scheduler.clear_trae_cn_checkin_logs(conn)
            remaining = conn.execute(
                "SELECT action FROM checkin_logs WHERE platform IN ('trae_cn','trae_solo_cn')"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(cleared["cleared"], 4)
        self.assertEqual([row["action"] for row in remaining], ["manual"])

    def test_trae_cn_run_deduplicates_uid_and_persists_checkin_metadata(self) -> None:
        conn = store.connect()
        try:
            first = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "same", "name": "A", "access_token": "tok-a",
            })
            second = accounts.upsert_account(conn, {
                "platform": "trae_solo_cn", "uid": "same", "name": "B", "access_token": "tok-b",
            })
            third = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "other", "name": "C", "access_token": "tok-c",
            })
            calls = []

            def fake_run(_conn, account_id, action="manual"):
                calls.append((account_id, action))
                return {
                    "ok": True, "status": "success", "message": "ok",
                    "last_checkin_time": 1700000000, "checkin_streak": 3,
                    "checkin_rewards": {"credit": 20}, "checkin_dates": ["2027-01-01"],
                }

            with mock.patch.object(scheduler, "run_checkin", side_effect=fake_run), \
                    mock.patch.object(scheduler.time, "sleep"):
                result = scheduler.run_trae_cn_all(conn, force=True)
            self.assertEqual(result["status"], "success")
            self.assertEqual({account_id for account_id, _action in calls},
                             {first["id"], third["id"]})
            self.assertTrue(all(action == "auto" for _account_id, action in calls))
            self.assertNotIn(second["id"], {account_id for account_id, _action in calls})
            representative = accounts.get_account(conn, first["id"])
            self.assertIsNotNone(representative)

            scheduler._persist_trae_checkin_info(conn, representative, {
                "status": "success", "last_checkin_time": 1700000000,
                "checkin_streak": 3, "checkin_rewards": {"credit": 20},
                "checkin_dates": ["2027-01-01"],
            })
            persisted = accounts.get_account(conn, first["id"])
            extra = json.loads(persisted.get("extra") or "{}")
            self.assertEqual(extra["checkin_streak"], 3)
            self.assertEqual(extra["checkin_rewards"], {"credit": 20})
            self.assertEqual(extra["checkin_dates"], ["2027-01-01"])
        finally:
            conn.close()

    def test_trae_export_import_roundtrip_keeps_raw_snapshots(self) -> None:
        conn = store.connect()
        try:
            extra = {
                "trae_auth_raw": {"userId": "raw-uid", "scope": "all"},
                "trae_profile_raw": {"nickname": "Raw Profile"},
                "trae_entitlement_raw": {"user_pay_identity_str": "Ultra"},
                "trae_usage_raw": {"is_credits_billing": True},
                "trae_server_raw": {"identityStr": "Ultra"},
                "trae_usertag_raw": "tag-raw",
                "login_region": "sg",
            }
            saved = accounts.upsert_account(conn, {
                "platform": "trae_solo_cn", "uid": "roundtrip", "name": "RT",
                "email": "rt@example.com", "access_token": "at-rt", "refresh_token": "rt",
                "device_id": "1" * 15, "machine_id": "2" * 64, "device_key": "private-key",
                "plan_type": "Ultra", "plan_reset_at": 1700000000,
                "extra": extra,
            })
            exported = transfer.export_accounts(conn, "trae_solo_cn", [saved["id"]])
            exported_doc = json.loads(exported["json"])
            conn.execute("DELETE FROM my_accounts WHERE id=?", (saved["id"],))
            conn.commit()
            with mock.patch.object(transfer, "_refresh_after_import", return_value={}):
                result = transfer.import_payload(conn, "trae_solo_cn", exported_doc)
            self.assertTrue(result.get("ok"))
            restored = accounts.get_by_uid(conn, "trae_solo_cn", "roundtrip")
            self.assertIsNotNone(restored)
            restored_extra = json.loads(restored.get("extra") or "{}")
            for key, value in extra.items():
                self.assertEqual(restored_extra.get(key), value)
            self.assertEqual(restored["plan_type"], "Ultra")
            self.assertEqual(restored["plan_reset_at"], 1700000000)
        finally:
            conn.close()

    def test_frontend_trae_controls_are_wired(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "app.js"), encoding="utf-8") as fh:
            app_js = fh.read()
        with open(os.path.join(root, "web", "index.html"), encoding="utf-8") as fh:
            index_html = fh.read()
        with open(os.path.join(root, "web", "app.css"), encoding="utf-8") as fh:
            app_css = fh.read()
        self.assertIn("traeQuotaMetaHtml(a, true)", app_js)
        self.assertIn('data-act="trae-auto-checkin"', app_js)
        self.assertIn('data-pf-plan="${esc(pid)}"', app_js)
        self.assertIn('data-pf-valid="${esc(pid)}"', app_js)
        self.assertIn('data-pf-group="${esc(pid)}"', app_js)
        self.assertIn('data-pf-view="card"', app_js)
        self.assertIn('data-pf-view="table"', app_js)
        self.assertIn('class="trae-table"', app_js)
        self.assertIn("PF_VIEW[pfView.dataset.pf]", app_js)
        self.assertIn('id="modal-trae-checkin"', index_html)
        self.assertIn(".trae-quota-meta", app_css)
        self.assertIn(".modal-traec", app_css)
        self.assertIn(".trae-table", app_css)
        self.assertIn(".pf-viewswitch", app_css)


if __name__ == "__main__":
    unittest.main()
