"""本轮审查修复的回归测试：额度合并、WB 合并续期、HTML 转义、缓存与接口契约。"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest
from unittest import mock

import _support
from wooldash import (
    cockpit, huaweiyundao, mm, report, ro_common, scheduler, server, store, wb,
)


class MergeAndQuotaTests(_support.IsolatedCase):
    def test_wb_merge_local_live_borrows_imported_refresh(self) -> None:
        now = time.time()
        local = [{"id": "local-1", "uid": "u1", "name": "Local", "access_token": "live",
                  "expires_at": int(now) + 3600, "source": "local"}]
        imported = [{"id": "imp-1", "uid": "u1", "name": "Imp", "dedupe_key": "dk-u1",
                     "access_token": "old", "refresh_token": "rt-1",
                     "expires_at": int(now) - 100, "refresh_expires_at": int(now) + 86400,
                     "source": "json"}]
        rows = wb._merge_accounts(local, imported, now)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], "local-1")
        self.assertEqual(row["refresh_token"], "rt-1")
        # 借用了导入副本的 refresh_token 后，不能再停在只读 local 分支
        self.assertEqual(row["source"], "json")
        self.assertEqual(row["dedupe_key"], "dk-u1")

        new_tok = {"access_token": "live-new", "refresh_token": "rt-2",
                   "expires_at": int(now) + 7200, "refresh_expires_at": int(now) + 86400,
                   "token_type": "Bearer", "domain": "www.workbuddy.cn"}
        with mock.patch.object(wb, "_reload_local_account", side_effect=AssertionError("should not reload local")), \
                mock.patch.object(wb, "_refresh_token", return_value=new_tok) as refresh, \
                mock.patch.object(wb, "_persist_imported") as persist:
            changed = wb._ensure_token("workbuddy", row, force_refresh=True, failed_token="live")
        self.assertTrue(changed)
        self.assertTrue(refresh.called)
        self.assertTrue(persist.called)
        self.assertEqual(row["access_token"], "live-new")

    def test_merge_quota_result_keeps_old_balance_on_failure(self) -> None:
        oldq = {"status": "available", "remaining": 100, "total": 200, "packages": 2}
        merged = cockpit.merge_quota_result(oldq, {"status": "error", "error": "timeout"}, 123)
        self.assertEqual(merged["remaining"], 100)
        self.assertEqual(merged["total"], 200)
        self.assertEqual(merged["status"], "error")
        self.assertEqual(merged["error"], "timeout")
        self.assertEqual(merged["checked_at"], 123)
        ok = cockpit.merge_quota_result(oldq, {"status": "available", "remaining": 80}, 456)
        self.assertEqual(ok["remaining"], 80)

    def test_report_sync_failure_preserves_saved_balance(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, mm.PLATFORM, [{"id": "mm1", "name": "A", "plan": "Plus"}],
                                {"mm1": {"status": "available", "remaining": 50, "total": 100}})
            with mock.patch.object(mm, "read_accounts", return_value=[{"id": "mm1", "name": "A"}]), \
                    mock.patch.object(mm, "quota", return_value={"error": "boom"}):
                report.sync_platform(conn, mm.PLATFORM, with_quota=True, refresh_status=False)
            row = store.load_accounts(conn)[mm.PLATFORM][0]
        finally:
            conn.close()
        self.assertEqual(row["quota"].get("remaining"), 50)
        self.assertEqual(row["quota"].get("status"), "error")

    def test_update_account_quota_upserts_missing_row(self) -> None:
        conn = store.connect()
        try:
            store.update_account_quota(conn, "workbuddy", "acc-new", {"status": "available", "remaining": 9})
            rows = store.load_accounts(conn).get("workbuddy") or []
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["account_id"], "acc-new")
            self.assertEqual(rows[0]["quota"]["remaining"], 9)
            store.update_account_quota(conn, "workbuddy", "acc-new", {"status": "available", "remaining": 7})
            rows = store.load_accounts(conn).get("workbuddy") or []
            self.assertEqual(rows[0]["quota"]["remaining"], 7)
        finally:
            conn.close()

    def test_store_log_checkin_dedupes_success_atomically(self) -> None:
        conn = store.connect()
        try:
            store.log_checkin(conn, "workbuddy", "a1", "A", "success", "ok", 10)
            store.log_checkin(conn, "workbuddy", "a1", "A", "already_checked", "again", 10)
            store.log_checkin(conn, "workbuddy", "a1", "A", "failed", "bad", None)
            n = conn.execute("SELECT COUNT(*) FROM checkin_logs WHERE account_id='a1'").fetchone()[0]
            self.assertEqual(n, 2)
        finally:
            conn.close()


class SecurityAndApiTests(_support.IsolatedCase):
    def test_huawei_success_html_escapes_untrusted_error(self) -> None:
        body = huaweiyundao._web_success_html(False, "<script>alert(1)</script>")
        self.assertNotIn(b"<script>", body)
        self.assertIn(b"&lt;script&gt;", body)

    def test_local_http_server_records_assigned_port(self) -> None:
        from http.server import BaseHTTPRequestHandler
        srv = server._LocalHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertEqual(srv.server_port, srv.server_address[1])
            self.assertGreater(srv.server_port, 0)
        finally:
            srv.server_close()

    def test_checkin_evidence_cache_refreshes_when_db_changes(self) -> None:
        old_data = cockpit.DATA_DIR
        cockpit.DATA_DIR = self.data
        try:
            db = os.path.join(self.data, "checkin_history.sqlite")
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE history (scope TEXT, timestamp INTEGER, payload TEXT)")
            con.commit()
            con.close()

            def _write(payload_json: str) -> None:
                c = sqlite3.connect(db)
                c.execute("INSERT INTO history (scope, timestamp, payload) VALUES (?,?,?)",
                          ("workbuddy", int(time.time()), payload_json))
                c.commit()
                c.close()

            _write('{"date":"2026-12-30","details":[{"accountId":"a1","status":"failed"}]}')
            first = cockpit.checkin_evidence(days=2)
            self.assertEqual(first["workbuddy"]["accounts"]["a1"]["status"], "failed")
            time.sleep(0.01)
            _write('{"date":"2026-12-30","details":[{"accountId":"a1","status":"success"}]}')
            second = cockpit.checkin_evidence(days=2)
            self.assertEqual(second["workbuddy"]["accounts"]["a1"]["status"], "success")
        finally:
            cockpit.DATA_DIR = old_data

    def test_run_ro_checkin_respects_wb_family_done(self) -> None:
        conn = store.connect()
        try:
            today = time.strftime("%Y-%m-%d")
            store.set_ro_checkin_state(conn, "workbuddy", "acc-1", today, "success", 10, "ok")
            acc = {"id": "acc-2", "uid": "u-fam", "name": "Fam", "access_token": "tok", "source": "local"}
            with mock.patch.object(wb, "uid_map", return_value={("workbuddy", "acc-1"): "u-fam"}), \
                    mock.patch.object(ro_common, "find_account", return_value=acc), \
                    mock.patch.object(ro_common, "checkin_account", side_effect=AssertionError("should skip")):
                res = scheduler.run_ro_checkin(conn, "workbuddy_ai", "acc-2")
        finally:
            conn.close()
        self.assertTrue(res.get("skipped"))
        self.assertEqual(res.get("status"), "already_checked")


if __name__ == "__main__":
    unittest.main()
