"""本轮审查修复的回归测试：额度合并、WB 合并续期、HTML 转义、缓存与接口契约。"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import _support
from wooldash import (
    accounts, apps, cockpit, mm, platform_refresh, report, ro_common,
    scheduler, server, sessions, store, trae, transfer, updater, wb, wb_session_sync,
    xiaohuanxiong,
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

    def test_ro_account_view_reset_at_prefers_monthly_time(self) -> None:
        view = report._ro_account_view(
            {"account_id": "a1", "name": "A", "plan": "免费版",
             "quota": {"status": "available", "reset_at": "2027-01-17",
                       "monthly": {"label": "基础体验包", "remaining": 0, "total": 0,
                                   "expire_at": "2027-01-17 00:00"}}},
            "", True, lambda r: {}, "minimaxcode")
        self.assertEqual(view["reset_at"], "2027-01-17 00:00")
        self.assertEqual(view["monthly"]["expire_at"], "2027-01-17 00:00")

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


class ReviewFixTests(_support.IsolatedCase):
    def test_session_delete_failed_commit_rolls_back_both_wal_databases(self) -> None:
        main = Path(self.root) / "client.db"
        legacy = Path(self.root) / "legacy.vscdb"
        scripts = {
            main: "CREATE TABLE sessions (id TEXT); INSERT INTO sessions VALUES ('session-1');",
            legacy: "CREATE TABLE ItemTable (key TEXT, value TEXT); "
                    "INSERT INTO ItemTable VALUES ('session:session-1', '{}');",
        }
        for path, script in scripts.items():
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                conn.executescript(script)
        cfg = {"db": str(main), "vscdb": str(legacy), "table": "sessions"}

        class BrokenCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("test commit failure")

        connect = sqlite3.connect

        def failing_connect(path, *args, **kwargs):
            if path == sessions._sqlite_uri(str(main), "rw"):
                kwargs["factory"] = BrokenCommit
            return connect(path, *args, **kwargs)

        with mock.patch.object(sessions, "_plat_cfg", return_value=cfg):
            with mock.patch.object(sessions.sqlite3, "connect", side_effect=failing_connect):
                result = sessions._delete_sessions_impl("workbuddy", {"session-1"})
            self.assertFalse(result["ok"])
            self.assertIn("test commit failure", result["error"])
            self.assertEqual(len(result["backups"]), 2)
            for path, table in ((main, "sessions"), (legacy, "ItemTable")):
                with closing(connect(path)) as conn:
                    self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            result = sessions._delete_sessions_impl("workbuddy", {"session-1"})
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["db_rows"], result["legacy_rows"]), (1, 1))
        for path, table in ((main, "sessions"), (legacy, "ItemTable")):
            with closing(connect(path)) as conn:
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_codebuddy_records_first_account_and_only_syncs_on_switch(self) -> None:
        with mock.patch.object(wb_session_sync, "codebuddy_catalog_owner", return_value="codebuddy_cn"), \
                mock.patch.object(wb_session_sync, "current_account_uid", side_effect=["uid-a", "uid-a", "uid-b"]), \
                mock.patch.object(wb_session_sync, "_sync_family_platform", return_value={"ok": True}) as sync:
            first = wb_session_sync._maybe_sync_platform("codebuddy_cn")
            self.assertEqual(first["last_uid"], "uid-a")
            wb_session_sync._maybe_sync_platform("codebuddy_cn")
            sync.assert_not_called()
            wb_session_sync._maybe_sync_platform("codebuddy_cn")
        sync.assert_called_once_with("codebuddy_cn", target_uid="uid-b", reason="account_switch",
                                     force=False, source_uids=["uid-a"])

    def test_trae_import_iso_and_refresh_only_account(self) -> None:
        seed = {"uid": "trae-1", "refresh_token": "test-refresh", "expires_at": "2035-01-01T00:00:00Z",
                "refresh_expires_at": "2036-01-01T00:00:00+00:00"}
        with closing(store.connect()) as conn, mock.patch.object(trae, "refresh_account_credits") as quota:
            quota.return_value = {"total": 5}
            result = transfer.import_payload(conn, trae.PLATFORM, seed)
            self.assertTrue(result["ok"], result)
            account = accounts.get_by_uid(conn, trae.PLATFORM, "trae-1")
            self.assertFalse(account.get("access_token"))
            quota.assert_called_once()
            quota.reset_mock()
            result = report.sync_platform(conn, trae.PLATFORM, with_quota=True)
            self.assertEqual(result["refreshed"], 1)
            quota.assert_called_once()
            with mock.patch.object(trae, "get_status", return_value={"ok": True}) as status:
                platform_refresh._do_account(conn, trae.PLATFORM)
                status.assert_called_once()

    def test_trae_refresh_only_token_is_exchanged_before_checkin_or_quota(self) -> None:
        def refresh(account):
            account["access_token"] = "test-access"
            return True

        with mock.patch.object(trae, "_refresh_token", side_effect=refresh) as renew, \
                mock.patch.object(trae, "_http_json", return_value=(200, {"checked_in": True})):
            self.assertTrue(trae.get_status({"id": "test-1", "refresh_token": "test-refresh"})["ok"])
            result = trae._v2_pay({"id": "test-2", "refresh_token": "test-refresh"}, trae.ENT_USAGE_V2, {})
            self.assertNotIn("__error__", result)
            self.assertEqual(renew.call_count, 2)

    def test_scheduler_rechecks_disabled_queued_refresh(self) -> None:
        cfg = {pid: {"account_minutes": 0, "quota_minutes": 0} for pid in platform_refresh.SUPPORTED}
        for pid in ("workbuddy", "trae_cn"):
            cfg[pid]["account_minutes"] = 1
        with closing(store.connect()) as conn:
            store.meta_set(conn, platform_refresh.CONFIG_KEY, json.dumps(cfg))
            store.meta_set(conn, platform_refresh.STATUS_KEY,
                           json.dumps({"workbuddy": {"account_next_ms": 1}, "trae_cn": {"account_next_ms": 2}}))

            def work(conn, platform):
                self.assertEqual(platform, "workbuddy")
                platform_refresh.set_config(conn, "trae_cn", account_minutes=0)
                return "done"

            with mock.patch.object(platform_refresh, "_do_account", side_effect=work) as refresh:
                results = platform_refresh._tick(conn, now_ms=500000)
            refresh.assert_called_once_with(conn, "workbuddy")
            self.assertTrue(results[-1]["skipped"])
            self.assertEqual(results[-1]["next_ms"], 0)

    def test_update_rejects_truncated_file_and_forces_same_size_redownload(self) -> None:
        asset = {"name": "TokenDeck-test.dmg", "size": 5, "download_url": "https://example.invalid/fixture"}
        dest = updater._updates_dir() / asset["name"]
        with mock.patch.object(updater, "_state", dict(updater._state)), \
                mock.patch.object(updater, "_fetch_release", return_value=({"assets": [asset]}, "")):
            short = io.BytesIO(b"bad")
            short.headers = {"Content-Length": "5"}
            with mock.patch.object(updater.urllib.request, "urlopen", return_value=short):
                updater._download_worker(asset, dest)
            self.assertEqual(updater.download_status()["state"]["status"], "error")
            self.assertFalse(dest.exists())
            dest.write_bytes(b"short")
            self.assertIsNone(updater._downloaded_info(asset["name"], 6))
            self.assertIsNone(updater._downloaded_info(asset["name"]))
            self.assertTrue(updater.start_download(asset["name"])["already"])
            complete = io.BytesIO(b"fresh")
            complete.headers = {"Content-Length": "5"}
            with mock.patch.object(updater.urllib.request, "urlopen", return_value=complete):
                self.assertTrue(updater.start_download(asset["name"], force=True)["started"])
                updater._download_thread.join(timeout=3)
            self.assertEqual(updater.download_status()["state"]["status"], "done")
            self.assertEqual(dest.read_bytes(), b"fresh")
            self.assertEqual(updater._downloaded_info(asset["name"])["size"], 5)


class WindowsCompatibilityTests(_support.IsolatedCase):
    def test_open_url_windows_falls_back_to_rundll32(self) -> None:
        import os
        from pathlib import Path
        from types import SimpleNamespace
        from wooldash import apps

        exe = Path(self.root) / "SystemRoot" / "System32" / "rundll32.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("fixture", encoding="utf-8")
        calls = []

        class _Process:
            def wait(self, timeout=None):
                return 0

        def fake_popen(args, **kwargs):
            calls.append(args)
            return _Process()

        fake_os = SimpleNamespace(name="nt", path=os.path, environ={"SystemRoot": str(Path(self.root) / "SystemRoot")},
                                  startfile=mock.Mock(side_effect=OSError("blocked")))
        with mock.patch.object(apps, "os", fake_os), \
                mock.patch.object(apps.subprocess, "Popen", side_effect=fake_popen):
            result = apps.open_url("https://example.com/portal/authorize?x=1")
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0], str(exe))
        self.assertEqual(calls[0][1], "url.dll,FileProtocolHandler")
        self.assertEqual(calls[0][2], "https://example.com/portal/authorize?x=1")

    def test_open_url_windows_reports_failure_when_all_browsers_fail(self) -> None:
        import os
        from pathlib import Path
        from types import SimpleNamespace
        from wooldash import apps

        exe = Path(self.root) / "SystemRoot" / "System32" / "rundll32.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("fixture", encoding="utf-8")

        class _Process:
            def wait(self, timeout=None):
                return 1

        fake_os = SimpleNamespace(name="nt", path=os.path, environ={"SystemRoot": str(Path(self.root) / "SystemRoot")},
                                  startfile=mock.Mock(side_effect=OSError("blocked")))
        with mock.patch.object(apps, "os", fake_os), \
                mock.patch.object(apps.subprocess, "Popen", return_value=_Process()), \
                mock.patch.object(apps.webbrowser, "open", return_value=False):
            result = apps.open_url("https://example.com/portal/authorize")
        self.assertFalse(result["ok"])
        self.assertIn("打开网址失败", result["error"])

    def test_loopback_http_server_bind_skips_reverse_dns(self) -> None:
        from http.server import BaseHTTPRequestHandler
        from wooldash.local_http import LoopbackHTTPServer

        with mock.patch("socket.getfqdn", side_effect=AssertionError("不应调用反向 DNS")):
            srv = LoopbackHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertEqual(srv.server_name, "127.0.0.1")
            self.assertEqual(srv.server_port, srv.server_address[1])
        finally:
            srv.server_close()

class XhxClaimAutoOpenTests(_support.IsolatedCase):
    ACC = {"id": "7022830", "name": "小浣熊 A", "access_token": "tok", "refresh_token": "rt"}
    MANUAL_RES = {"ok": True, "status": "inactive", "active": False,
                  "manual_required": True, "credit": None,
                  "message": xiaohuanxiong.MANUAL_CLAIM_MSG}
    MANUAL_STATUS = {"ok": True, "today_checked_in": False, "today_claimable": True,
                     "manual_required": True, "active": False,
                     "message": xiaohuanxiong.MANUAL_CLAIM_MSG}

    def _persist_manual_status(self, conn) -> None:
        from datetime import date
        xiaohuanxiong.persist_status(conn, {"7022830": dict(self.MANUAL_STATUS)},
                                     date.today().isoformat())

    def test_checkin_config_xhx_auto_open_default_and_toggle(self) -> None:
        conn = store.connect()
        try:
            self.assertTrue(accounts.get_checkin_config(conn)["xhx_claim_auto_open"])
            cfg, err = accounts.set_checkin_config(conn, {"xhx_claim_auto_open": False})
            self.assertIsNone(err)
            self.assertFalse(cfg["xhx_claim_auto_open"])
            self.assertFalse(accounts.get_checkin_config(conn)["xhx_claim_auto_open"])
            bad, err2 = accounts.set_checkin_config(conn, {"xhx_claim_auto_open": "maybe"})
            self.assertIsNone(bad)
            self.assertIn("xhx_claim_auto_open", err2 or "")
        finally:
            conn.close()

    def test_auto_open_claim_page_once_per_day(self) -> None:
        calls = []
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                mock.patch.object(apps, "open_url",
                                  side_effect=lambda url: (calls.append(url) or {"ok": True})), \
                mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
            first = xiaohuanxiong.auto_open_claim_page("7022830")
            second = xiaohuanxiong.auto_open_claim_page("7022830")
        self.assertTrue(first.get("opened"))
        self.assertTrue(first.get("key"))
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("http://127.0.0.1:8765/xhx-claim?key="))
        self.assertIn(first["key"], calls[0])
        self.assertFalse(second.get("opened"))
        self.assertTrue(second.get("skipped"))
        self.assertEqual(len(calls), 1)

    def test_auto_open_failure_allows_retry(self) -> None:
        results = [{"ok": False, "error": "没有浏览器"}, {"ok": True}]
        calls = []
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                mock.patch.object(apps, "open_url",
                                  side_effect=lambda url: (calls.append(url) or results.pop(0))), \
                mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
            failed = xiaohuanxiong.auto_open_claim_page("7022830")
            self.assertFalse(failed.get("ok"))
            self.assertFalse(failed.get("opened"))
            self.assertEqual(len(calls), 1)
            retried = xiaohuanxiong.auto_open_claim_page("7022830")
        self.assertTrue(retried.get("opened"))
        self.assertEqual(len(calls), 2)

    def test_run_ro_checkin_auto_opens_xhx_claim_page(self) -> None:
        conn = store.connect()
        try:
            opened = []
            with mock.patch.object(ro_common, "find_account", return_value=self.ACC), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      return_value=dict(self.MANUAL_RES)), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                res = scheduler.run_ro_checkin(conn, "xiaohuanxiong", "7022830", action="auto")
            self.assertTrue(res.get("manual_required"))
            self.assertTrue(res.get("claim_auto_opened"))
            self.assertTrue(res.get("claim_key"))
            self.assertIn("自动打开本机领取页", res.get("message") or "")
            self.assertEqual(len(opened), 1)
            state = store.ro_checkin_state(conn).get("xiaohuanxiong::7022830") or {}
            self.assertEqual(state.get("status"), "inactive")
            self.assertIn("自动打开本机领取页", state.get("message") or "")
        finally:
            conn.close()

    def test_run_ro_checkin_respects_xhx_auto_open_setting_off(self) -> None:
        conn = store.connect()
        try:
            accounts.set_checkin_config(conn, {"xhx_claim_auto_open": False})
            opened = []
            with mock.patch.object(ro_common, "find_account", return_value=self.ACC), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      return_value=dict(self.MANUAL_RES)), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})):
                res = scheduler.run_ro_checkin(conn, "xiaohuanxiong", "7022830", action="auto")
            self.assertFalse(res.get("claim_auto_opened"))
            self.assertNotIn("claim_key", res)
            self.assertEqual(opened, [])
            self.assertEqual(res.get("message"), xiaohuanxiong.MANUAL_CLAIM_MSG)
        finally:
            conn.close()

    def test_scheduler_tick_opens_xhx_claim_page_once(self) -> None:
        conn = store.connect()
        try:
            opened = []
            def fake_accounts(platform, force=False):
                return [self.ACC] if platform == "xiaohuanxiong" else []

            with mock.patch.object(scheduler, "_ro_accounts", side_effect=fake_accounts), \
                    mock.patch.object(accounts, "ensure_ro_schedule", return_value=0), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      return_value=dict(self.MANUAL_RES)), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                scheduler._tick(conn)
                scheduler._tick(conn)
            self.assertEqual(len(opened), 1)
            self.assertTrue(opened[0].startswith("http://127.0.0.1:8765/xhx-claim?key="))
            state = store.ro_checkin_state(conn).get("xiaohuanxiong::7022830") or {}
            self.assertEqual(state.get("status"), "inactive")
            self.assertIn("自动打开本机领取页", state.get("message") or "")
        finally:
            conn.close()

    def test_status_refresh_manual_required_then_checkin_auto_opens(self) -> None:
        conn = store.connect()
        try:
            self._persist_manual_status(conn)
            state = store.ro_checkin_state(conn).get("xiaohuanxiong::7022830") or {}
            self.assertEqual(state.get("status"), "inactive")
            self.assertTrue(state.get("manual_required"))
            opened = []
            with mock.patch.object(ro_common, "find_account", return_value=self.ACC), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      side_effect=AssertionError("不应重复请求官方签到接口")), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                res = scheduler.run_ro_checkin(conn, "xiaohuanxiong", "7022830", action="manual")
                again = scheduler.run_ro_checkin(conn, "xiaohuanxiong", "7022830", action="manual")
            self.assertTrue(res.get("manual_required"))
            self.assertTrue(res.get("claim_auto_opened"))
            self.assertTrue(res.get("claim_key"))
            self.assertIn(res["claim_key"], opened[0])
            self.assertEqual(len(opened), 1)
            self.assertTrue(again.get("manual_required"))
            self.assertFalse(again.get("claim_auto_opened"))
            self.assertNotIn("claim_key", again)
            self.assertEqual(len(opened), 1)
        finally:
            conn.close()

    def test_scheduler_tick_auto_opens_after_status_refresh_inactive(self) -> None:
        conn = store.connect()
        try:
            self._persist_manual_status(conn)
            opened = []

            def fake_accounts(platform, force=False):
                return [self.ACC] if platform == "xiaohuanxiong" else []

            with mock.patch.object(scheduler, "_ro_accounts", side_effect=fake_accounts), \
                    mock.patch.object(accounts, "ensure_ro_schedule", return_value=0), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      side_effect=AssertionError("不应重复请求官方签到接口")), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                scheduler._tick(conn)
                scheduler._tick(conn)
            self.assertEqual(len(opened), 1)
            self.assertTrue(opened[0].startswith("http://127.0.0.1:8765/xhx-claim?key="))
        finally:
            conn.close()

    def test_account_refresh_manual_required_then_tick_auto_opens(self) -> None:
        conn = store.connect()
        try:
            opened = []

            def fake_accounts(platform, force=False):
                return [self.ACC] if platform == "xiaohuanxiong" else []

            with mock.patch.object(report, "sync_platform", return_value={"ok": True, "accounts": 1}), \
                    mock.patch.object(xiaohuanxiong, "read_accounts", return_value=[self.ACC]), \
                    mock.patch.object(xiaohuanxiong, "_welfare_state",
                                      return_value=dict(self.MANUAL_STATUS)):
                platform_refresh._do_account(conn, "xiaohuanxiong")
            state = store.ro_checkin_state(conn).get("xiaohuanxiong::7022830") or {}
            self.assertEqual(state.get("status"), "inactive")
            self.assertTrue(state.get("manual_required"))
            with mock.patch.object(scheduler, "_ro_accounts", side_effect=fake_accounts), \
                    mock.patch.object(accounts, "ensure_ro_schedule", return_value=0), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      side_effect=AssertionError("不应重复请求官方签到接口")), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                scheduler._tick(conn)
            self.assertEqual(len(opened), 1)
        finally:
            conn.close()

    def test_run_ro_all_auto_opens_after_status_refresh_inactive(self) -> None:
        conn = store.connect()
        try:
            self._persist_manual_status(conn)
            opened = []

            def fake_accounts(platform, force=False):
                return [self.ACC] if platform == "xiaohuanxiong" else []

            with mock.patch.object(scheduler, "_ro_accounts", side_effect=fake_accounts), \
                    mock.patch.object(scheduler, "_ro_checkin_account",
                                      side_effect=AssertionError("不应重复请求官方签到接口")), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                    mock.patch.object(apps, "open_url",
                                      side_effect=lambda url: (opened.append(url) or {"ok": True})), \
                    mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
                out = scheduler.run_ro_all(conn, "xiaohuanxiong", action="manual")
            manual = [r for r in out if r.get("manual_required")]
            self.assertEqual(len(manual), 1)
            self.assertTrue(manual[0].get("claim_key"))
            self.assertEqual(len(opened), 1)
        finally:
            conn.close()

    def test_claim_session_persisted_across_restart(self) -> None:
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC):
            created = xiaohuanxiong.create_claim_session("7022830")
        self.assertTrue(created.get("ok"))
        key = created["key"]
        # 模拟进程重启：清空内存缓存，只保留 SQLite 中的持久化会话
        xiaohuanxiong._CLAIM_SESSIONS.clear()
        self.assertTrue(xiaohuanxiong.claim_session_valid(key))
        st = xiaohuanxiong.claim_status(key)
        self.assertTrue(st.get("ok"))
        self.assertFalse(st.get("completed"))
        self.assertEqual(st.get("account_id"), "7022830")

    def test_claim_completion_persisted_across_restart(self) -> None:
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC):
            key = xiaohuanxiong.create_claim_session("7022830")["key"]
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                mock.patch.object(xiaohuanxiong, "quota", return_value={"quota": {"data": {}}}), \
                mock.patch.object(cockpit, "summarize_quota", return_value={"status": "ok"}):
            res = xiaohuanxiong.complete_claim(key, granted_points=300)
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("status"), "success")
        xiaohuanxiong._CLAIM_SESSIONS.clear()
        st = xiaohuanxiong.claim_status(key)
        self.assertTrue(st.get("completed"))
        self.assertEqual(st.get("granted_points"), 300)
        conn = store.connect()
        try:
            state = store.ro_checkin_state(conn).get("xiaohuanxiong::7022830") or {}
        finally:
            conn.close()
        self.assertEqual(state.get("status"), "success")
        self.assertFalse(state.get("manual_required"))

    def test_auto_open_record_persisted_across_restart(self) -> None:
        calls = []
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                mock.patch.object(apps, "open_url",
                                  side_effect=lambda url: (calls.append(url) or {"ok": True})), \
                mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
            first = xiaohuanxiong.auto_open_claim_page("7022830")
            xiaohuanxiong._CLAIM_SESSIONS.clear()
            second = xiaohuanxiong.auto_open_claim_page("7022830", retry_interval=300)
        self.assertTrue(first.get("opened"))
        self.assertFalse(second.get("opened"))
        self.assertEqual(second.get("reason"), "already_opened_today")
        self.assertEqual(len(calls), 1)

    def test_auto_open_failure_retry_cooldown(self) -> None:
        calls = []
        with mock.patch.object(xiaohuanxiong, "find_account", return_value=self.ACC), \
                mock.patch.object(apps, "open_url",
                                  side_effect=lambda url: (calls.append(url) or {"ok": False, "error": "没有浏览器"})), \
                mock.patch.object(xiaohuanxiong, "runtime_port", return_value=8765):
            failed = xiaohuanxiong.auto_open_claim_page("7022830", retry_interval=300)
            cooled = xiaohuanxiong.auto_open_claim_page("7022830", retry_interval=300)
            manual = xiaohuanxiong.auto_open_claim_page("7022830")
        self.assertFalse(failed.get("ok"))
        self.assertTrue(cooled.get("skipped"))
        self.assertEqual(cooled.get("reason"), "retry_cooldown")
        self.assertFalse(manual.get("ok"))
        self.assertEqual(len(calls), 2)

    def test_claim_page_url_uses_runtime_port(self) -> None:
        old = xiaohuanxiong.runtime_port()
        try:
            xiaohuanxiong.set_runtime_port(18765)
            self.assertEqual(xiaohuanxiong.claim_page_url("k 1"),
                             "http://127.0.0.1:18765/xhx-claim?key=k%201")
        finally:
            xiaohuanxiong.set_runtime_port(old)

    def test_serve_records_actual_port_for_claim_page(self) -> None:
        class FakeServer:
            def __init__(self, addr, handler):
                self.server_port = 18766
                self.server_address = ("127.0.0.1", 18766)

            def serve_forever(self):
                return None

            def server_close(self):
                return None

        old_port = xiaohuanxiong.runtime_port()
        old_env = os.environ.get("TOKENDECK_NO_BACKGROUND")
        os.environ["TOKENDECK_NO_BACKGROUND"] = "1"
        try:
            with mock.patch.object(server, "_LocalHTTPServer", FakeServer), \
                    mock.patch.object(server, "rotate_session_token"), \
                    mock.patch("builtins.print"):
                server.serve(0)
            self.assertEqual(xiaohuanxiong.runtime_port(), 18766)
            self.assertEqual(xiaohuanxiong.claim_page_url("k"),
                             "http://127.0.0.1:18766/xhx-claim?key=k")
        finally:
            xiaohuanxiong.set_runtime_port(old_port)
            if old_env is None:
                os.environ.pop("TOKENDECK_NO_BACKGROUND", None)
            else:
                os.environ["TOKENDECK_NO_BACKGROUND"] = old_env


if __name__ == "__main__":
    unittest.main()
