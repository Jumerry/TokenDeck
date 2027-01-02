"""端到端 API 与跨平台 JSON 导入/导出集成测试（5 个平台家族 / 8 个平台端）。"""
from __future__ import annotations

import http.client
import json
import threading
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import accounts, doubao, instances, mm_oauth, scheduler, server, store, transfer, xiaohuanxiong

PLATFORMS = (
    "trae_cn",
    "workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy",
    "minimaxcode", "xiaohuanxiong", "doubao",
)


class ImportExportTests(_support.IsolatedCase):
    def _fake_refresh_direct(self, conn, platform):
        rows = store.imported_accounts(conn, platform)
        store.save_accounts(
            conn, platform,
            [{"id": r["account_id"], "name": r["name"], "plan": "免费版", "tags": []} for r in rows],
            {r["account_id"]: {"status": "available", "remaining": 10, "total": 20} for r in rows},
        )
        return {"refreshed": False, "accounts": len(rows)}

    def test_json_import_export_for_all_platforms(self) -> None:
        future = int(time.time()) + 30 * 86400
        xhx_tok = _support.fake_jwt({"sub": "xhx-json-1", "name": "XHX JSON", "exp": future})
        payloads = {
            "trae_cn": {"accounts": [{
                "uid": "trae-json-1", "name": "Trae JSON", "email": "trae@example.com",
                "access_token": "at-trae-json", "refresh_token": "rt-trae-json",
            }]},
        }
        for plat in ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"):
            payloads[plat] = {"accounts": [{
                "id": f"{plat}-json", "uid": f"{plat}-json", "name": f"{plat} JSON",
                "access_token": f"at-{plat}", "refresh_token": f"rt-{plat}",
                "expires_at": future, "refresh_expires_at": future,
            }]}
        payloads["minimaxcode"] = {"accounts": [{
            "id": "mm-json-1", "uid": "mm-json-1", "name": "MM JSON",
            "access_token": "at-mm", "refresh_token": "rt-mm",
            "expires_at": future, "region": "cn",
        }]}
        payloads["xiaohuanxiong"] = {"accounts": [{
            "id": "xhx-json-1", "uid": "xhx-json-1", "name": "XHX JSON",
            "access_token": xhx_tok, "refresh_token": "rt-xhx",
        }]}
        payloads["doubao"] = {"accounts": [{
            "id": "doubao-json-1", "uid": "doubao-json-1", "name": "Doubao JSON",
            "access_token": "sessionid=doubao-json-1; sessionid_ss=doubao-json-1; "
                            "sid_guard=doubao-json-1|1; uid_tt=uid-doubao-1",
            "expires_at": future, "source": "json",
        }]}

        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_after_import", return_value={}), \
                    mock.patch.object(transfer, "_refresh_direct_after_import",
                                      side_effect=self._fake_refresh_direct):
                for plat in PLATFORMS:
                    res = transfer.import_payload(conn, plat, payloads[plat])
                    self.assertTrue(res.get("ok"), f"{plat} 导入失败: {res}")
                    self.assertEqual(res.get("imported"), 1, f"{plat} 应导入 1 个账号: {res}")

                for plat in PLATFORMS:
                    exp = transfer.export_accounts(conn, plat)
                    self.assertEqual(exp.get("platform"), plat)
                    self.assertGreaterEqual(exp.get("count", 0), 1, f"{plat} 导出账号数为 0")
                    self.assertTrue(exp.get("sensitive"), f"{plat} 应标记含凭据")
                    doc = json.loads(exp["json"])
                    self.assertEqual(doc["format"], "tokenwool-accounts-v1")
                    self.assertTrue(doc.get("accounts"), plat)

                # 导出脱敏：保存文件时隐藏登录凭据
                saved_raw = transfer.save_export(conn, "trae_cn", masked=False)
                self.assertTrue(saved_raw.get("ok"), saved_raw)
                with open(saved_raw["path"], "r", encoding="utf-8") as fh:
                    self.assertIn("at-trae-json", fh.read())
                saved_mask = transfer.save_export(conn, "trae_cn", masked=True)
                self.assertTrue(saved_mask.get("ok"), saved_mask)
                with open(saved_mask["path"], "r", encoding="utf-8") as fh:
                    masked_text = fh.read()
                self.assertNotIn("at-trae-json", masked_text)
                self.assertNotIn("rt-trae-json", masked_text)
        finally:
            conn.close()


class HttpApiIntegrationTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        server.rotate_session_token()
        self.token = server.session_token()
        self.httpd = server._LocalHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.host = f"127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def _req(self, method: str, path: str, body: dict | None = None, auth: bool = True):
        headers = {"Host": self.host}
        if auth:
            headers["X-Token"] = self.token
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
            return resp.status, raw
        finally:
            conn.close()

    def test_minimax_login_peek_and_instance_window_endpoints(self) -> None:
        code, raw = self._req("GET", "/api/accounts/minimax/login/peek?mode=add")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["pending"])

        fake_pending = {
            "ok": True, "login_id": "lid-1", "user_code": "UC-1",
            "verification_uri": "https://account.minimax.cn/oauth",
            "url": "https://account.minimax.cn/oauth", "interval_seconds": 3,
            "reauth": True,
        }
        with mock.patch.object(mm_oauth, "peek_pending_login",
                               return_value=fake_pending) as peek:
            code, raw = self._req(
                "GET", "/api/accounts/minimax/login/peek?mode=reauth&reauth_account_id=acc-9")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertTrue(body["pending"])
        self.assertEqual(body["user_code"], "UC-1")
        self.assertEqual(body["login_id"], "lid-1")
        peek.assert_called_once_with("acc-9", "reauth")

        with mock.patch.object(instances, "open_instance_window",
                               return_value={"ok": True, "pid": 5}) as focus:
            code, raw = self._req(
                "POST", "/api/workbuddy/instances/open-window",
                {"platform": "minimaxcode", "id": "__default__"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["pid"], 5)
        focus.assert_called_once_with(
            {"platform": "minimaxcode", "id": "__default__"}, "minimaxcode")

        with mock.patch.object(instances, "close_all_instances",
                               return_value={"ok": True, "stopped": 2}) as close:
            code, raw = self._req(
                "POST", "/api/workbuddy/instances/close-all",
                {"platform": "minimaxcode"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["stopped"], 2)
        close.assert_called_once_with({"platform": "minimaxcode"}, "minimaxcode")

    def test_trae_auto_checkin_endpoints(self) -> None:
        code, raw = self._req("GET", "/api/trae/auto-checkin/config")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertIn("enabled", body["config"])

        code, raw = self._req("POST", "/api/trae/auto-checkin/config",
                              {"window_start": 600, "window_end": 300})
        self.assertEqual(code, 400)
        self.assertFalse(json.loads(raw)["ok"])

        code, raw = self._req("POST", "/api/trae/auto-checkin/config", {
            "enabled": True, "window_start": 60, "window_end": 120,
            "max_retries": 2, "retry_interval": 15,
        })
        self.assertEqual(code, 200)
        cfg = json.loads(raw)["config"]
        self.assertEqual(
            (cfg["window_start"], cfg["window_end"], cfg["max_retries"], cfg["retry_interval"]),
            (60, 120, 2, 15),
        )

        conn = store.connect()
        try:
            conn.execute(
                "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name,"
                " action, status, message, credit, duration_ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("2026-01-01 09:00:01", "2026-01-01", "trae_cn", "acc-1", "a@example.com",
                 "auto", "success", "", 10, 120),
            )
            conn.execute(
                "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name,"
                " action, status, message, credit, duration_ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("2026-01-01 09:00:02", "2026-01-01", "trae_cn", "acc-1", "a@example.com",
                 "manual", "success", "", 10, 50),
            )
            conn.commit()
        finally:
            conn.close()

        code, raw = self._req("GET", "/api/trae/auto-checkin/logs?limit=10")
        self.assertEqual(code, 200)
        logs = json.loads(raw)
        self.assertTrue(logs["ok"])
        self.assertEqual(len(logs["logs"]), 1)
        day = logs["logs"][0]
        self.assertEqual(day["date"], "2026-01-01")
        self.assertEqual(day["duration_ms"], 120)
        self.assertEqual(day["success_count"], 1)
        self.assertEqual(len(day["details"]), 1)

        with mock.patch.object(
            scheduler, "run_trae_cn_all",
            return_value={"ok": True, "status": "done", "results": []},
        ) as run:
            code, raw = self._req("POST", "/api/trae/auto-checkin/run-now", {"force": True})
        self.assertEqual(code, 200)
        self.assertEqual(run.call_args.kwargs.get("force"), True)
        self.assertEqual(json.loads(raw)["status"], "done")

        code, raw = self._req("POST", "/api/trae/auto-checkin/logs/clear", {})
        self.assertEqual(code, 200)
        cleared = json.loads(raw)
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["cleared"], 1)

        conn = store.connect()
        try:
            rows = conn.execute(
                "SELECT action FROM checkin_logs WHERE platform='trae_cn'"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual([r["action"] for r in rows], ["manual"])

    def test_minimax_auto_checkin_endpoints(self) -> None:
        code, raw = self._req("GET", "/api/minimax/auto-checkin/config")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["config"]["window_start"], 360)
        self.assertEqual(body["config"]["window_end"], 720)

        code, raw = self._req("POST", "/api/minimax/auto-checkin/config",
                              {"window_start": 700, "window_end": 300})
        self.assertEqual(code, 400)
        self.assertFalse(json.loads(raw)["ok"])

        code, raw = self._req("POST", "/api/minimax/auto-checkin/config", {
            "enabled": True, "window_start": 420, "window_end": 660,
            "max_retries": 3, "retry_interval": 10,
        })
        self.assertEqual(code, 200)
        cfg = json.loads(raw)["config"]
        self.assertEqual(
            (cfg["window_start"], cfg["window_end"], cfg["max_retries"], cfg["retry_interval"]),
            (420, 660, 3, 10),
        )

        conn = store.connect()
        try:
            conn.execute(
                "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name,"
                " action, status, message, credit, duration_ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("2026-01-02 09:00:01", "2026-01-02", "minimaxcode", "mm-1", "MM",
                 "auto", "success", "", 30, 150),
            )
            conn.commit()
        finally:
            conn.close()

        code, raw = self._req("GET", "/api/minimax/auto-checkin/logs?limit=10")
        self.assertEqual(code, 200)
        logs = json.loads(raw)
        self.assertTrue(logs["ok"])
        self.assertEqual(len(logs["logs"]), 1)
        day = logs["logs"][0]
        self.assertEqual(day["status"], "success")
        self.assertEqual(day["duration_ms"], 150)
        self.assertEqual(day["success_count"], 1)
        self.assertEqual(day["details"][0]["status"], "success")

        with mock.patch.object(scheduler, "run_ro_all", return_value=[]) as run:
            code, raw = self._req("POST", "/api/minimax/auto-checkin/run-now", {"force": True})
        self.assertEqual(code, 200)
        self.assertTrue(run.called)
        out = json.loads(raw)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["total"], 0)

        code, raw = self._req("POST", "/api/minimax/auto-checkin/logs/clear", {})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])

    def test_xhx_claim_auto_open_setting_and_checkin_open_page(self) -> None:
        code, raw = self._req("GET", "/api/checkin/config")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["xhx_claim_auto_open"])

        code, raw = self._req("POST", "/api/checkin/config", {"xhx_claim_auto_open": False})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["config"]["xhx_claim_auto_open"])
        code, raw = self._req("POST", "/api/checkin/config", {"xhx_claim_auto_open": True})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["config"]["xhx_claim_auto_open"])

        acc = {"id": "7022830", "name": "小浣熊", "access_token": "tok", "refresh_token": "rt"}
        opened = []
        old_port = xiaohuanxiong.runtime_port()
        xiaohuanxiong.set_runtime_port(self.port)
        try:
            with mock.patch.object(scheduler.ro_common, "find_account", return_value=acc), \
                    mock.patch.object(scheduler, "_ro_checkin_account", return_value={
                        "ok": True, "status": "inactive", "active": False, "manual_required": True,
                        "credit": None, "message": xiaohuanxiong.MANUAL_CLAIM_MSG}), \
                    mock.patch.object(xiaohuanxiong, "find_account", return_value=acc), \
                    mock.patch.object(server.apps, "open_url",
                                      side_effect=lambda u: (opened.append(u) or {"ok": True})):
                code, raw = self._req("POST", "/api/ro/checkin",
                                      {"platform": "xiaohuanxiong", "account_id": "7022830"})
            self.assertEqual(code, 200)
            res = json.loads(raw)
            self.assertTrue(res.get("manual_required"))
            self.assertTrue(res.get("claim_auto_opened"))
            self.assertIn("自动打开本机领取页", res.get("message") or "")
            key = res.get("claim_key")
            self.assertTrue(key)
            self.assertEqual(len(opened), 1)
            self.assertEqual(opened[0], f"http://127.0.0.1:{self.port}/xhx-claim?key={key}")
            code, raw = self._req("GET", f"/xhx-claim?key={key}")
            self.assertEqual(code, 200)
            self.assertIn("每日积分领取", raw.decode("utf-8", "ignore"))
            with mock.patch.object(xiaohuanxiong, "find_account", return_value=acc), \
                    mock.patch.object(xiaohuanxiong, "_ensure_token", return_value={"ok": True}):
                code, raw = self._req("GET", f"/api/xhx/claim/config?key={key}")
            self.assertEqual(code, 200)
            cfg = json.loads(raw)
            self.assertTrue(cfg.get("ok"))
            self.assertNotIn("headers", cfg)
            self.assertNotIn("tok", raw.decode("utf-8", "ignore"))
            code, raw = self._req("GET", f"/api/xhx/claim/status?key={key}")
            self.assertEqual(code, 200)
            self.assertFalse(json.loads(raw).get("completed"))
        finally:
            xiaohuanxiong.set_runtime_port(old_port)

    def test_overview_accounts_refresh_config_and_history(self) -> None:
        conn = store.connect()
        try:
            for plat in PLATFORMS:
                aid = f"{plat}_acc"
                store.save_accounts(conn, plat, [{
                    "id": aid, "name": f"{plat} 账号", "plan": "免费版", "tags": []}],
                    {aid: {"status": "available", "remaining": 10, "total": 20}})
            accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-managed", "name": "Managed TRAE",
                "access_token": "tok-m", "refresh_token": "ref-m",
            })
        finally:
            conn.close()
        with mock.patch.object(server.report, "current_account_uids",
                               return_value={"trae_cn": {"u-managed"}}):
            code, raw = self._req("GET", "/api/overview")
            self.assertEqual(code, 200)
            ov = json.loads(raw)
            self.assertEqual(len(ov["accounts"]), len(PLATFORMS))
            self.assertEqual({x["platform"] for x in ov["accounts"]}, set(PLATFORMS))
            for grp in ov["accounts"]:
                self.assertEqual(len(grp["accounts"]), 1)
                self.assertIn("current", grp["accounts"][0])

            code, raw = self._req("GET", "/api/accounts")
            self.assertEqual(code, 200)
            accs = json.loads(raw)
            self.assertEqual(len(accs.get("managed") or []), 1)
            self.assertTrue(accs["managed"][0].get("current"))
            self.assertEqual({g["platform"] for g in accs.get("cockpit") or []}, set(PLATFORMS))
            # 未携带令牌或伪造来源时被拒绝
            self.assertEqual(self._req("GET", "/api/overview", auth=False)[0], 403)

        code, raw = self._req("GET", "/api/platform-refresh/config")
        self.assertEqual(code, 200)
        cfg = json.loads(raw)
        self.assertEqual(set(cfg["platforms"]), set(PLATFORMS))
        code, raw = self._req("GET", "/api/checkin/history")
        self.assertEqual(code, 200)
        self.assertIsInstance(json.loads(raw), dict)
        code, raw = self._req("GET", "/api/checkin/history?platform=workbuddy&account_id=acc")
        self.assertEqual(code, 200)
        self.assertEqual(self._req("GET", "/api/not-exists")[0], 404)

    def test_doubao_legacy_history_is_normalized_to_manual(self) -> None:
        today = time.strftime("%Y-%m-%d")
        conn = store.connect()
        try:
            store.save_accounts(conn, "doubao", [{
                "id": "legacy-acc", "name": "旧豆包记录", "plan": "免费体验", "tags": []}], {})
            store.set_ro_checkin_state(conn, "doubao", "legacy-acc", today,
                                       "inactive", None, "系统错误")
        finally:
            conn.close()
        code, raw = self._req(
            "GET", "/api/checkin/history?platform=doubao&account_id=legacy-acc")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        row = next((h for h in body.get("history") or [] if h.get("date") == today), None)
        self.assertIsNotNone(row)
        self.assertEqual(row.get("status"), "inactive")
        self.assertTrue(row.get("manual_required"))
        self.assertIn("豆包电脑版", row.get("message") or "")

    def test_xhx_claim_request_endpoint_forwards_to_official_api(self) -> None:
        """领取页经本机后端转发官方接口：白名单外的接口与无效会话返回 400，缺令牌返回 403。"""
        from wooldash import xiaohuanxiong
        acc = {"id": "xhx-http", "uid": "xhx-http", "access_token": "tok", "refresh_token": "rt",
               "source": "web", "expires_at": int(time.time()) + 3600}

        def fake_send(account, method, url, data, timeout, heartbeat):
            return {"ok": True, "data": {}, "raw": {"code": 0, "data": {"claim_token": "ct"}}}

        with mock.patch.object(xiaohuanxiong, "find_account", return_value=dict(acc)), \
                mock.patch.object(xiaohuanxiong, "_ensure_token", return_value={"ok": True}), \
                mock.patch.object(xiaohuanxiong, "_send_once", side_effect=fake_send):
            key = xiaohuanxiong.create_claim_session("xhx-http")["key"]
            status, raw = self._req("POST", "/api/xhx/claim/request",
                                    {"key": key, "path": "/api/web/points/v2/daily-claim/prepare"})
            self.assertEqual(status, 200)
            body = json.loads(raw)
            self.assertTrue(body["ok"])
            self.assertEqual(body["payload"]["data"]["claim_token"], "ct")

            status, raw = self._req("POST", "/api/xhx/claim/request",
                                    {"key": key, "path": "/api/web/auth/v1/refresh"})
            self.assertEqual(status, 400)
            self.assertFalse(json.loads(raw)["ok"])

            status, raw = self._req("POST", "/api/xhx/claim/request",
                                    {"key": "no-such-session", "path": "/api/web/points/v2/daily-claim"})
            self.assertEqual(status, 400)

        status, _ = self._req("POST", "/api/xhx/claim/request",
                              {"key": key, "path": "/api/web/points/v2/daily-claim"}, auth=False)
        self.assertEqual(status, 403)

    def test_doubao_api_endpoints(self) -> None:
        def fake_refresh(conn, platform):
            rows = store.imported_accounts(conn, platform)
            store.save_accounts(
                conn, platform,
                [{"id": r["account_id"], "name": r["name"], "plan": "免费体验", "tags": []} for r in rows],
                {r["account_id"]: {"status": "available", "remaining": 10, "total": 20} for r in rows},
            )
            return {"refreshed": False, "accounts": len(rows)}

        cookie = "sessionid=doubao-http; sessionid_ss=doubao-http; sid_guard=doubao-http|1; uid_tt=uid-http"
        with mock.patch.object(transfer, "_refresh_direct_after_import", side_effect=fake_refresh):
            code, raw = self._req("POST", "/api/import/json", {
                "platform": "doubao",
                "text": json.dumps({"id": "d1", "uid": "d1", "name": "Doubao HTTP",
                                    "access_token": cookie}),
            })
            self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
            self.assertEqual(json.loads(raw).get("imported"), 1)
            # 直接粘贴 Cookie 字符串也支持（身份解析由豆包资料接口补全）
            with mock.patch.object(doubao, "enrich_account",
                                   side_effect=lambda a, **kw: {**a, "uid": "d2", "id": "d2", "name": "Raw"}):
                code, raw = self._req("POST", "/api/import/json", {
                    "platform": "doubao",
                    "text": "sessionid=doubao-raw; uid_tt=uid-raw",
                })
            self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
            self.assertEqual(json.loads(raw).get("imported"), 1)

        code, raw = self._req("GET", "/api/checkin/config?platform=doubao")
        self.assertEqual(code, 200)
        cfg = json.loads(raw)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["window_start"], 360)
        self.assertEqual(cfg["window_end"], 720)

        acc = {"id": "d1", "uid": "d1", "name": "Doubao HTTP", "access_token": cookie}
        quota_raw = {
            "accountId": "d1", "platform": "doubao",
            "quota": {"data": {"remainingCredits": 300, "totalCredits": 400, "packages": []},
                      "status": "available", "updatedAt": int(time.time())},
        }
        with mock.patch.object(doubao, "find_account", return_value=acc), \
                mock.patch.object(doubao, "quota", return_value=quota_raw), \
                mock.patch.object(doubao, "status_for", return_value={
                    "ok": True, "active": True, "today_checked_in": False, "status": "active"}):
            code, raw = self._req("POST", "/api/ro/refresh", {"platform": "doubao", "account_id": "d1"})
        self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
        self.assertEqual(json.loads(raw).get("remaining"), 300)

        with mock.patch.object(doubao, "checkin_account", return_value={
                "ok": True, "status": "success", "active": True, "today_checked_in": True,
                "credit": 200, "message": "签到成功 +200 额度"}) as claim, \
                mock.patch.object(doubao, "quota", return_value=quota_raw):
            code, raw = self._req("POST", "/api/ro/checkin", {"platform": "doubao", "account_id": "d1"})
            self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
            self.assertEqual(json.loads(raw).get("status"), "success")
            code, raw = self._req("POST", "/api/ro/checkin", {"platform": "doubao", "account_id": "d1"})
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(raw).get("skipped"))
            self.assertEqual(claim.call_count, 1)

        code, raw = self._req("POST", "/api/accounts/refresh-token", {"platform": "doubao"})
        self.assertEqual(code, 400)
        self.assertIn("Cookie", json.loads(raw).get("error", ""))

    def test_import_export_via_http(self) -> None:
        with mock.patch.object(transfer, "_refresh_after_import", return_value={}):
            payload = {
                "platform": "trae_cn",
                "text": json.dumps({"accounts": [{
                    "uid": "trae-http-1", "name": "Trae HTTP",
                    "access_token": "at-http", "refresh_token": "rt-http"}]}),
            }
            code, raw = self._req("POST", "/api/import/json", payload)
            self.assertEqual(code, 200, raw.decode("utf-8", errors="replace"))
            res = json.loads(raw)
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("imported"), 1)
        code, raw = self._req("GET", "/api/export/accounts?platform=trae_cn")
        self.assertEqual(code, 200)
        exp = json.loads(raw)
        self.assertTrue(exp.get("sensitive"))
        doc = json.loads(exp["json"])
        self.assertTrue(any(a.get("uid") == "trae-http-1" for a in doc["accounts"]))
        # 无令牌的导入请求被拒绝
        code, _ = self._req("POST", "/api/import/json", payload, auth=False)
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main()
