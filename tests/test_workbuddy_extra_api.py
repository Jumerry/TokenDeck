"""WorkBuddy 系列新增接口集成测试（token / 批量删除 / 标签 / 导出 / 保活 / 预警 / 多实例 / 模型探测）。"""
from __future__ import annotations

import http.client
import json
import os
import threading
import time
import unittest
from datetime import date
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import (accounts, checkin_migration, instances, model_probe, oauth_login, server,
                      store, token_keeper, transfer, wb)


class WorkbuddyExtraApiTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        server.rotate_session_token()
        self.token = server.session_token()
        self.httpd = server._LocalHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.host = f"127.0.0.1:{self.port}"
        self.future = int(time.time()) + 30 * 86400

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def _req(self, method: str, path: str, body: dict | None = None):
        headers = {"Host": self.host, "X-Token": self.token}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://{self.host}"
            headers["Sec-Fetch-Site"] = "same-origin"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw or b"{}")
        finally:
            conn.close()

    def _save_imported(self, acc_id: str, name: str = "") -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "workbuddy", {
                "dedupe_key": acc_id, "account_id": acc_id, "uid": acc_id,
                "name": name or acc_id, "access_token": f"at-{acc_id}",
                "refresh_token": f"rt-{acc_id}", "expires_at": self.future, "extra": {},
            })
        finally:
            conn.close()

    def test_account_token_add(self) -> None:
        with mock.patch.object(oauth_login, "add_with_token",
                               return_value={"status": "done", "name": "New", "account_id": "a1"}):
            code, res = self._req("POST", "/api/accounts/token",
                                  {"platform": "workbuddy", "access_token": "tok"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        with mock.patch.object(oauth_login, "add_with_token",
                               return_value={"status": "error", "error": "bad token"}):
            code2, res2 = self._req("POST", "/api/accounts/token",
                                    {"platform": "workbuddy", "access_token": "bad"})
        self.assertEqual(code2, 400)
        self.assertFalse(res2["ok"])

    def test_refresh_token_endpoint(self) -> None:
        with mock.patch.object(wb, "refresh_all_tokens",
                               return_value={"ok": True, "platform": "workbuddy", "total": 1,
                                             "refreshed": 1, "failed": 0, "items": []}) as bulk:
            code, res = self._req("POST", "/api/accounts/refresh-token", {"platform": "workbuddy"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        bulk.assert_called_once_with("workbuddy")
        with mock.patch.object(wb, "refresh_account_token",
                               return_value={"ok": True, "account_id": "acc-1",
                                             "message": "登录凭据已刷新"}) as one:
            code2, res2 = self._req("POST", "/api/accounts/refresh-token",
                                    {"platform": "workbuddy", "account_id": "acc-1"})
        self.assertEqual(code2, 200)
        self.assertTrue(res2["ok"])
        one.assert_called_once_with("workbuddy", "acc-1")
        with mock.patch.object(wb, "refresh_account_token",
                               return_value={"ok": False, "error": "登录已失效，请重新授权"}):
            code3, res3 = self._req("POST", "/api/accounts/refresh-token",
                                    {"platform": "workbuddy", "account_id": "acc-1"})
        self.assertEqual(code3, 400)
        self.assertFalse(res3["ok"])

    def test_export_selection_and_report(self) -> None:
        self._save_imported("acc-1", "A1")
        self._save_imported("acc-2", "A2")
        code, res = self._req("GET", "/api/export/accounts?platform=workbuddy&ids=acc-1")
        self.assertEqual(code, 200)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["requestedIds"], ["acc-1"])
        self.assertEqual(res["exportedIds"], ["acc-1"])
        self.assertIn("acc-2", res["excludedIds"])
        self.assertEqual(res["failedIds"], [])
        doc = json.loads(res["json"])
        self.assertNotIn("requestedIds", doc)
        self.assertNotIn("failedIds", doc)

        code2, res2 = self._req("GET", "/api/export/accounts?platform=workbuddy&ids=missing,acc-2")
        self.assertEqual(code2, 200)
        self.assertEqual(res2["failedIds"], ["missing"])
        self.assertEqual(res2["exportedIds"], ["acc-2"])

        code3, res3 = self._req("POST", "/api/export/save",
                                {"platform": "workbuddy", "masked": True, "ids": ["acc-1"]})
        self.assertEqual(code3, 200)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["count"], 1)

    def test_batch_delete_imported_accounts(self) -> None:
        self._save_imported("acc-1")
        self._save_imported("acc-2")
        code, res = self._req("POST", "/api/accounts/delete",
                              {"platform": "workbuddy", "ids": ["acc-1", "missing"]})
        self.assertEqual(code, 200)
        self.assertEqual(res["deleted"], ["acc-1"])
        self.assertEqual(res["missing"], ["missing"])
        conn = store.connect()
        try:
            ids = {r["account_id"] for r in store.imported_accounts(conn, "workbuddy")}
        finally:
            conn.close()
        self.assertEqual(ids, {"acc-2"})

    def test_batch_delete_managed_account_requires_platform(self) -> None:
        conn = store.connect()
        try:
            acc = accounts.upsert_account(conn, {
                "platform": "workbuddy", "uid": "u-managed", "name": "M",
                "access_token": "t", "refresh_token": "r"})
        finally:
            conn.close()
        aid = acc["id"]
        code, res = self._req("POST", "/api/accounts/delete",
                              {"platform": "workbuddy_ai", "ids": [aid]})
        self.assertEqual(code, 200)
        self.assertFalse(res["ok"])
        self.assertIn(aid, res["missing"])
        conn = store.connect()
        try:
            self.assertIsNotNone(accounts.get_account(conn, aid))
        finally:
            conn.close()
        code2, res2 = self._req("POST", "/api/accounts/delete",
                                {"platform": "workbuddy", "ids": [aid]})
        self.assertEqual(code2, 200)
        self.assertEqual(res2["deleted"], [aid])

    def test_checkin_history_is_scoped_by_platform(self) -> None:
        conn = store.connect()
        try:
            store.log_checkin(conn, "workbuddy", "same-id", "WB", "success", "ok", 1)
            store.log_checkin(conn, "workbuddy_ai", "same-id", "WBAI", "success", "ok", 2)
            store.log_checkin(conn, "codebuddy_cn", "same-id", "CB", "success", "ok", 3)
            wb_logs = store.account_checkin_logs(conn, "same-id", 10, platform="workbuddy")
            all_logs = store.account_checkin_logs(conn, "same-id", 10)
        finally:
            conn.close()
        self.assertEqual({r["platform"] for r in wb_logs}, {"workbuddy"})
        self.assertEqual(len(all_logs), 3)
        code, res = self._req("GET",
                              "/api/checkin/history?platform=workbuddy&account_id=same-id")
        self.assertEqual(code, 200)
        self.assertEqual(len(res["history"]), 1)
        self.assertEqual(res["history"][0]["date"], date.today().isoformat())
        self.assertEqual(res["history"][0]["credit"], 1)

    def test_account_meta_multiple_tags(self) -> None:
        code, res = self._req("POST", "/api/account-meta",
                              {"platform": "workbuddy", "account_id": "a1",
                               "alias": "主号", "tags": ["主号", "公司"]})
        self.assertEqual(code, 200)
        self.assertEqual(res["meta"]["tags"], ["主号", "公司"])
        self.assertEqual(res["meta"]["tag"], "主号")

    def test_quota_alert_and_token_keeper(self) -> None:
        code, res = self._req("POST", "/api/quota-alert/config",
                              {"enabled": True, "threshold": 30})
        self.assertEqual(code, 200)
        self.assertEqual(res["config"]["threshold"], 30)
        conn = store.connect()
        try:
            store.save_accounts(conn, "workbuddy", [
                {"id": "a1", "name": "A1", "plan": "免费版", "tags": []}],
                {"a1": {"status": "available", "remaining": 5, "total": 100}})
        finally:
            conn.close()
        code, run = self._req("POST", "/api/quota-alert/run", {})
        self.assertEqual(code, 200)
        self.assertTrue(run["alerts"])
        code, lst = self._req("GET", "/api/quota-alert/list")
        self.assertTrue(lst["alerts"])
        self._req("POST", "/api/quota-alert/clear", {})
        code, lst2 = self._req("GET", "/api/quota-alert/list")
        self.assertEqual(lst2["alerts"], [])

        code, st = self._req("GET", "/api/token-keeper/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["ok"])
        code, cfg = self._req("POST", "/api/token-keeper/config", {"enabled": False})
        self.assertFalse(cfg["config"]["enabled"])
        with mock.patch.object(wb, "read_accounts", return_value=[]):
            code, run2 = self._req("POST", "/api/token-keeper/run", {"force": True})
        self.assertEqual(code, 200)
        self.assertTrue(run2["ok"])
        with mock.patch.object(token_keeper, "run_cycle", return_value={"ok": True}) as run3:
            code, _ = self._req("POST", "/api/token-keeper/run", {"force": "false"})
        self.assertEqual(code, 200)
        run3.assert_called_once_with(force=False)

    def test_instances_api(self) -> None:
        with mock.patch.object(instances, "_home", return_value=self.root), \
                mock.patch.object(instances, "_default_config_dir",
                                  side_effect=lambda platform="workbuddy": os.path.join(self.root, "def")), \
                mock.patch.object(instances, "_default_user_data_dir",
                                  side_effect=lambda platform="workbuddy": os.path.join(self.root, "def", "app")):
            code, res = self._req("GET", "/api/workbuddy/instances?platform=workbuddy")
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"])
            target = os.path.join(self.root, "api-inst")
            code, created = self._req("POST", "/api/workbuddy/instances",
                                      {"platform": "workbuddy", "name": "AI1",
                                       "userDataDir": target, "initMode": "empty"})
            self.assertEqual(code, 200)
            iid = created["instance"]["id"]
            code, upd = self._req("POST", "/api/workbuddy/instances/update",
                                  {"platform": "workbuddy", "id": iid, "bindAccountId": "acc-1"})
            self.assertEqual(upd["instance"]["bindAccountId"], "acc-1")
            code, deleted = self._req("POST", "/api/workbuddy/instances/delete",
                                      {"platform": "workbuddy", "id": iid})
            self.assertEqual(code, 200)
            self.assertTrue(deleted["ok"])
            self.assertFalse(os.path.exists(target))

    def test_checkin_logs_clear_and_migrate(self) -> None:
        conn = store.connect()
        try:
            store.log_checkin(conn, "workbuddy", "a1", "A1", "success", "ok", 1)
        finally:
            conn.close()
        code, res = self._req("POST", "/api/checkin/logs/clear", {})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(res["deleted"], 1)
        legacy = os.path.join(self.root, "legacy-ck")
        os.makedirs(legacy, exist_ok=True)
        with open(os.path.join(legacy, "workbuddy_auto_checkin_config.json"), "w", encoding="utf-8") as fh:
            json.dump({"enabled": True, "startTime": "08:00", "endTime": "09:00"}, fh)
        with mock.patch.object(checkin_migration, "LEGACY_ROOT", legacy):
            code, mig = self._req("POST", "/api/checkin/migrate-legacy", {})
        self.assertEqual(code, 200)
        self.assertTrue(mig["ok"])

    def test_usage_and_model_endpoints(self) -> None:
        acc = {"id": "a1", "uid": "a1", "access_token": "tok"}
        with mock.patch.object(wb, "find_account", return_value=acc), \
                mock.patch.object(wb, "fetch_recent_credit_usage", return_value=[{"model": "m"}]):
            code, res = self._req("POST", "/api/accounts/usage/recent",
                                  {"platform": "workbuddy", "account_id": "a1"})
        self.assertEqual(code, 200)
        self.assertEqual(len(res["items"]), 1)
        with mock.patch.object(wb, "find_account", return_value=acc), \
                mock.patch.object(wb, "fetch_enterprise_usage", return_value={"data": {}}):
            code, res = self._req("POST", "/api/accounts/usage/enterprise",
                                  {"platform": "workbuddy", "account_id": "a1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])

        with mock.patch.object(model_probe, "fetch_cloud_models",
                               return_value={"ok": True, "models": [{"id": "m1"}]}):
            code, res = self._req("POST", "/api/models/cloud",
                                  {"platform": "workbuddy", "account_id": "a1"})
        self.assertEqual(code, 200)
        with mock.patch.object(model_probe, "probe_model",
                               return_value={"status": "available", "reply": "OK"}):
            code, res = self._req("POST", "/api/models/probe",
                                  {"platform": "workbuddy", "account_id": "a1", "model": "m1"})
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "available")
        with mock.patch.object(model_probe, "probe_model",
                               return_value={"status": "available"}) as probe:
            code, _ = self._req("POST", "/api/models/probe",
                                {"platform": "workbuddy", "account_id": "a1",
                                 "model": "m1", "keepConversation": "false"})
        self.assertEqual(code, 200)
        probe.assert_called_once_with("workbuddy", "a1", "m1", keep_conversation=False)

    def test_workbuddy_ai_session_sources_no_warning(self) -> None:
        from wooldash import sessions
        warnings: list[str] = []
        sources = sessions._session_sources("workbuddy_ai", warnings)
        self.assertEqual(warnings, [])
        self.assertTrue(sources)

    def test_build_login_from_token_keeps_plus(self) -> None:
        seen: dict = {}

        def _http(url, *, method="GET", headers=None, timeout=20, body=None):
            seen["auth"] = (headers or {}).get("Authorization")
            return 200, {"data": {"accounts": [{"uid": "u1", "nickname": "n1"}]}}

        with mock.patch.object(wb, "_http_json", side_effect=_http):
            res = wb.build_login_from_token("codebuddy_cn", "opaque+token+value")
        self.assertEqual(seen["auth"], "Bearer opaque+token+value")
        self.assertEqual(res["access_token"], "opaque+token+value")
        self.assertEqual(res["uid"], "u1")

    def test_export_empty_selection_exports_nothing(self) -> None:
        fake = [{"id": "a1", "uid": "u1", "name": "A1", "access_token": "tok"}]
        conn = store.connect()
        try:
            with mock.patch.object(wb, "read_accounts", return_value=fake):
                all_res = transfer.export_accounts(conn, "workbuddy", ids=None)
                empty_res = transfer.export_accounts(conn, "workbuddy", ids=[])
        finally:
            conn.close()
        self.assertEqual(all_res["count"], 1)
        self.assertEqual(empty_res["count"], 0)
        self.assertEqual(empty_res["exported"], 0)

    def test_quota_alert_strict_bool(self) -> None:
        code, res = self._req("POST", "/api/quota-alert/config", {"enabled": "false"})
        self.assertEqual(code, 200)
        self.assertFalse(res["config"]["enabled"])
        conn = store.connect()
        try:
            store.meta_set(conn, wb.QUOTA_ALERT_CONFIG_KEY,
                           json.dumps({"enabled": "false", "threshold": 20}))
            self.assertFalse(wb.quota_alert_config(conn)["enabled"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
