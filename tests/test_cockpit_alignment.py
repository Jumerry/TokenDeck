"""对齐 Cockpit 的四项行为回归：同 UID 多租户、last_used 排序、细粒度回滚、手动刷新额度缓存。"""
from __future__ import annotations

import os
import sqlite3
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import cockpit, report, store, transfer, wb, wb_session_sync, wb_switch


def _future() -> int:
    return int(time.time()) + 3600


class MultiTenantIdentityTests(_support.IsolatedCase):
    def _save_imported(self, uid: str, eid: str, account_id: str, token: str,
                       platform: str = "workbuddy") -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, platform, {
                "dedupe_key": wb.identity_dedupe_key(uid, eid),
                "account_id": account_id,
                "uid": uid,
                "name": f"{uid}-{eid or 'personal'}",
                "email": "",
                "access_token": token,
                "refresh_token": f"ref-{token}",
                "token_type": "Bearer",
                "expires_at": _future(),
                "refresh_expires_at": _future() + 3600,
                "extra": {"source": "json", "enterprise_id": eid},
            })
        finally:
            conn.close()
        wb.clear_cache(platform)

    def test_same_uid_two_tenants_are_two_accounts(self) -> None:
        self._save_imported("u1", "org-a", "acc-a", "tok-a")
        self._save_imported("u1", "org-b", "acc-b", "tok-b")
        rows = wb.read_accounts("workbuddy", force=True)
        self.assertEqual(len(rows), 2)
        by_eid = {wb.account_enterprise(a): a for a in rows}
        self.assertEqual(by_eid["org-a"]["id"], "acc-a")
        self.assertEqual(by_eid["org-b"]["id"], "acc-b")
        self.assertEqual(by_eid["org-a"]["access_token"], "tok-a")
        self.assertEqual(by_eid["org-b"]["access_token"], "tok-b")

    def test_local_snapshot_creates_new_tenant_instead_of_rejecting(self) -> None:
        self._save_imported("u1", "org-b", "acc-b", "tok-b")
        item = {
            "id": wb.local_account_id("workbuddy", "u1", "org-a"),
            "uid": "u1", "enterprise_id": "org-a", "enterprise_name": "Org A",
            "name": "Org A", "email": "",
            "access_token": "tok-a", "refresh_token": "ref-a",
            "expires_at": _future(), "refresh_expires_at": _future() + 3600,
            "token_type": "Bearer", "domain": "www.workbuddy.cn",
        }
        self.assertTrue(wb_switch._save_local_snapshot("workbuddy", item))
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, "workbuddy")
        finally:
            conn.close()
        by_eid = {str((r.get("extra") or {}).get("enterprise_id") or ""): r for r in rows}
        self.assertEqual(set(by_eid), {"org-a", "org-b"})
        self.assertEqual(by_eid["org-b"]["access_token"], "tok-b")
        self.assertEqual(by_eid["org-a"]["access_token"], "tok-a")

    def test_snapshot_source_never_falls_back_to_other_tenant(self) -> None:
        org_b = {"id": "loc-b", "uid": "u1", "enterprise_id": "org-b", "name": "B"}
        with mock.patch.object(wb, "_local_client_accounts", return_value=[org_b]), \
                mock.patch.object(wb_switch, "_save_local_snapshot", return_value=True) as save:
            self.assertFalse(wb_switch._snapshot_source_account("workbuddy", "u1", "org-a"))
        save.assert_not_called()

        org_a = {"id": "loc-a", "uid": "u1", "enterprise_id": "org-a", "name": "A"}
        with mock.patch.object(wb, "_local_client_accounts", return_value=[org_b, org_a]), \
                mock.patch.object(wb_switch, "_save_local_snapshot", return_value=True) as save:
            self.assertTrue(wb_switch._snapshot_source_account("workbuddy", "u1", "org-a"))
        save.assert_called_once_with("workbuddy", org_a)

    def test_snapshot_only_json_import_matches_same_tenant(self) -> None:
        self._save_imported("u1", "org-a", "acc-a", "tok-a")
        self._save_imported("u1", "org-b", "acc-b", "tok-b")
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_refresh_direct_after_import", return_value={}):
                res = transfer.import_payload(conn, "workbuddy", [
                    {"uid": "u1", "enterprise_id": "org-a", "name": "A"},
                    {"uid": "u1", "enterprise_id": "org-b", "name": "B"},
                ])
        finally:
            conn.close()
        self.assertTrue(res.get("ok"), res)
        self.assertEqual([r["id"] for r in res.get("results") or []], ["acc-a", "acc-b"])

    def test_delete_imported_account_only_removes_matching_tenant(self) -> None:
        self._save_imported("u1", "org-a", "acc-a", "tok-a")
        self._save_imported("u1", "org-b", "acc-b", "tok-b")
        conn = store.connect()
        try:
            res = store.delete_imported_accounts(conn, "workbuddy", ["acc-a"])
            rows = store.imported_accounts(conn, "workbuddy")
            # 传入 UID 时不能把同 UID 的其它租户一起删掉
            res2 = store.delete_imported_accounts(conn, "workbuddy", ["u1"])
            rows2 = store.imported_accounts(conn, "workbuddy")
        finally:
            conn.close()
        self.assertEqual(res["deleted"], ["acc-a"])
        self.assertEqual([r["account_id"] for r in rows], ["acc-b"])
        self.assertEqual(res2["deleted"], [])
        self.assertEqual(len(rows2), 1)

    def test_import_preview_and_selection_use_tenant_identity(self) -> None:
        self._save_imported("u1", "org-a", "acc-a", "tok-a")
        candidates = [
            {"id": "cockpit-a", "uid": "u1", "enterprise_id": "org-a", "name": "Org A",
             "access_token": "tok-a1", "refresh_token": "r", "expires_at": _future()},
            {"id": "cockpit-b", "uid": "u1", "enterprise_id": "org-b", "name": "Org B",
             "access_token": "tok-b", "refresh_token": "r", "expires_at": _future()},
        ]
        live = [{"id": "acc-b", "uid": "u1", "enterprise_id": "org-b", "name": "Org B"}]
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_direct_accounts", return_value=candidates), \
                    mock.patch.object(wb, "read_accounts", return_value=live):
                info = transfer._list_importable_direct(conn, "workbuddy", {"items": []})
        finally:
            conn.close()
        by_id = {it["cockpit_id"]: it for it in info["items"]}
        # 本机只登录了 org-b；org-a 不能被同 UID 的 org-b 误标为“已存在”。
        self.assertFalse(by_id["cockpit-a"]["exists"])
        self.assertTrue(by_id["cockpit-b"]["exists"])
        picked = transfer._match_selected_accounts("workbuddy", candidates, ["cockpit-a"])
        self.assertEqual([c["id"] for c in picked], ["cockpit-a"])
        # 仅传 UID 时保留历史兼容回退（命中全部租户），但精确 ID 优先。
        self.assertEqual(len(transfer._match_selected_accounts("workbuddy", candidates, ["u1"])), 2)

    def test_local_import_keeps_same_uid_tenants_separate(self) -> None:
        candidates = [
            {"id": "local-a", "uid": "u1", "enterprise_id": "org-a", "name": "Org A",
             "access_token": "tok-a", "refresh_token": "r", "expires_at": _future()},
            {"id": "local-b", "uid": "u1", "enterprise_id": "org-b", "name": "Org B",
             "access_token": "tok-b", "refresh_token": "r", "expires_at": _future()},
        ]
        conn = store.connect()
        try:
            with mock.patch.object(transfer, "_direct_accounts", return_value=candidates), \
                    mock.patch.object(wb, "read_accounts", return_value=[]), \
                    mock.patch.object(wb, "build_login_from_token", return_value={}), \
                    mock.patch.object(transfer, "_refresh_direct_after_import",
                                      return_value={"refreshed": False}):
                transfer._import_direct(conn, "workbuddy", source="local")
            rows = store.imported_accounts(conn, "workbuddy")
        finally:
            conn.close()
        self.assertEqual(
            {str((r.get("extra") or {}).get("enterprise_id") or "") for r in rows},
            {"org-a", "org-b"})

    def test_current_account_matches_tenant_not_just_uid(self) -> None:
        cur_uids = {"workbuddy": {"u1"}}
        cur_idents = {"workbuddy": {("u1", "org-a")}}
        self.assertTrue(report.account_is_current(
            "workbuddy", "acc-a", "u1", cur_uids,
            enterprise_id="org-a", current_identities=cur_idents))
        self.assertFalse(report.account_is_current(
            "workbuddy", "acc-b", "u1", cur_uids,
            enterprise_id="org-b", current_identities=cur_idents))
        # 未提供身份信息时保持旧的按 UID 匹配语义
        self.assertTrue(report.account_is_current("workbuddy", "acc-b", "u1", cur_uids))

    def test_migrate_identity_moves_recency(self) -> None:
        conn = store.connect()
        try:
            store.touch_account_recency(conn, "workbuddy", "old-id", ts=100, switched=True)
            store.migrate_account_identity(conn, "workbuddy", "old-id", "new-id")
            rec = store.account_recency(conn)
        finally:
            conn.close()
        self.assertNotIn("workbuddy::old-id", rec)
        self.assertEqual(rec["workbuddy::new-id"]["last_used"], 100)
        self.assertEqual(rec["workbuddy::new-id"]["last_switched_at"], 100)

    def test_oauth_account_id_distinguishes_tenants(self) -> None:
        from wooldash import oauth_login
        personal = oauth_login._new_account_id("workbuddy", "u1", "n", "")
        org_a = oauth_login._new_account_id("workbuddy", "u1", "n", "org-a")
        org_b = oauth_login._new_account_id("workbuddy", "u1", "n", "org-b")
        self.assertEqual(len({personal, org_a, org_b}), 3)


class LastUsedOrderingTests(_support.IsolatedCase):
    def test_overview_orders_accounts_by_last_used(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, "workbuddy", [
                {"id": "acc-a", "name": "A", "plan": "免费版", "tags": []},
                {"id": "acc-b", "name": "B", "plan": "免费版", "tags": []},
                {"id": "acc-c", "name": "C", "plan": "免费版", "tags": []},
            ], {})
            store.touch_account_recency(conn, "workbuddy", "acc-a", ts=100)
            store.touch_account_recency(conn, "workbuddy", "acc-c", ts=300)
            store.touch_account_recency(conn, "workbuddy", "acc-b", ts=200)
            with mock.patch.object(report, "_evidence_index", return_value={}), \
                    mock.patch.object(report, "current_account_uids", return_value={}), \
                    mock.patch.object(report, "current_account_identities", return_value={}):
                ov = report.build_overview(conn)
        finally:
            conn.close()
        grp = next(g for g in ov["accounts"] if g["platform"] == "workbuddy")
        self.assertEqual([a["id"] for a in grp["accounts"]], ["acc-c", "acc-b", "acc-a"])
        self.assertEqual([a["last_used"] for a in grp["accounts"]], [300, 200, 100])

    def test_untouched_accounts_keep_original_order(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, "workbuddy", [
                {"id": "acc-1", "name": "1", "plan": "免费版", "tags": []},
                {"id": "acc-2", "name": "2", "plan": "免费版", "tags": []},
            ], {})
            with mock.patch.object(report, "_evidence_index", return_value={}), \
                    mock.patch.object(report, "current_account_uids", return_value={}), \
                    mock.patch.object(report, "current_account_identities", return_value={}):
                ov = report.build_overview(conn)
        finally:
            conn.close()
        grp = next(g for g in ov["accounts"] if g["platform"] == "workbuddy")
        self.assertEqual([a["id"] for a in grp["accounts"]], ["acc-1", "acc-2"])


class SessionRollbackGranularityTests(_support.IsolatedCase):
    def test_rollback_restores_only_rows_still_matching_post_image(self) -> None:
        cfg = os.path.join(self.home, ".workbuddy")
        os.makedirs(cfg, exist_ok=True)
        db = os.path.join(cfg, "workbuddy.db")
        with sqlite3.connect(db) as con:
            con.executescript(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, transport TEXT, "
                "deleted_at INTEGER, space_id TEXT, title TEXT);"
                "INSERT INTO sessions VALUES ('s1','a','local',-1,NULL,'one');"
                "INSERT INTO sessions VALUES ('s2','a','local',-1,NULL,'two');"
                "INSERT INTO sessions VALUES ('s3','other','local',-1,NULL,'three');"
            )
            con.commit()

        def concurrent_edit_then_fail(*args, **kwargs):
            with sqlite3.connect(db) as con:
                con.execute("UPDATE sessions SET title='later' WHERE id='s2'")
                con.commit()
            raise RuntimeError("boom")

        with mock.patch.object(wb_session_sync, "_home", return_value=self.home), \
                mock.patch.object(wb_session_sync, "_remap_legacy_db",
                                  side_effect=concurrent_edit_then_fail):
            res = wb_session_sync.sync_workbuddy_sessions(
                platform="workbuddy", target_uid="b", reason="test", force=True,
                source_uids=["a"])
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("rolled_back"), res)
        with sqlite3.connect(db) as con:
            rows = {r[0]: (r[1], r[2]) for r in
                    con.execute("SELECT id, user_id, title FROM sessions")}
        # 未被并发改动的行恢复到来源账号；并发改写的行保留客户端的最新内容。
        self.assertEqual(rows["s1"], ("a", "one"))
        self.assertEqual(rows["s2"], ("b", "later"))
        self.assertEqual(rows["s3"], ("other", "three"))

    def test_schema_change_skips_table_instead_of_full_snapshot_restore(self) -> None:
        cfg = os.path.join(self.home, ".workbuddy")
        os.makedirs(cfg, exist_ok=True)
        db = os.path.join(cfg, "workbuddy.db")
        with sqlite3.connect(db) as con:
            con.executescript(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, transport TEXT, "
                "deleted_at INTEGER, space_id TEXT);"
                "INSERT INTO sessions VALUES ('s1','a','local',-1,NULL);"
            )
            con.commit()

        def client_upgrade_then_fail(*args, **kwargs):
            # 客户端升级替换了表结构（新增列），随后同步失败。
            with sqlite3.connect(db) as con:
                con.execute("ALTER TABLE sessions ADD COLUMN client_new TEXT")
                con.execute("UPDATE sessions SET client_new='keep' WHERE id='s1'")
                con.commit()
            raise RuntimeError("boom")

        with mock.patch.object(wb_session_sync, "_home", return_value=self.home), \
                mock.patch.object(wb_session_sync, "_remap_legacy_db",
                                  side_effect=client_upgrade_then_fail):
            res = wb_session_sync.sync_workbuddy_sessions(
                platform="workbuddy", target_uid="b", reason="test", force=True,
                source_uids=["a"])
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("rolled_back"), res)
        with sqlite3.connect(db) as con:
            cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
            row = con.execute("SELECT user_id, client_new FROM sessions WHERE id='s1'").fetchone()
        # 表结构变化时跳过该表（不退回整库快照），客户端升级后的列与数据都保留。
        self.assertIn("client_new", cols)
        self.assertEqual(row, ("b", "keep"))


class ManualRefreshQuotaCacheTests(_support.IsolatedCase):
    def _seed_account(self) -> None:
        conn = store.connect()
        try:
            store.save_imported_account(conn, "workbuddy", {
                "dedupe_key": "u-refresh",
                "account_id": "acc-refresh",
                "uid": "u-refresh",
                "name": "R",
                "email": "",
                "access_token": "tok",
                "refresh_token": "ref",
                "token_type": "Bearer",
                "expires_at": _future(),
                "refresh_expires_at": _future() + 3600,
                "extra": {"source": "json", "domain": "www.workbuddy.cn", "enterprise_id": ""},
            })
        finally:
            conn.close()
        wb.clear_cache("workbuddy")

    def _body(self) -> dict:
        return {"code": 0, "data": {"data": {"resources": [{
            "commodity_code": cockpit.WB_PRO_PACKAGES["proMon"], "name": "Pro",
            "total": 300, "remaining": 120, "expire_at": "2099-01-01 00:00:00"}]}}}

    def _quota_row(self) -> dict:
        conn = store.connect()
        try:
            rows = {r["account_id"]: r for r in (store.load_accounts(conn).get("workbuddy") or [])}
        finally:
            conn.close()
        return rows.get("acc-refresh") or {}

    def test_success_saves_quota_cache_and_plan(self) -> None:
        self._seed_account()
        with mock.patch.object(wb, "_post", return_value=(200, self._body())):
            res = wb.refresh_account_token("workbuddy", "acc-refresh")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("remaining"), 120)
        row = self._quota_row()
        self.assertEqual((row.get("quota") or {}).get("remaining"), 120)
        self.assertEqual(row.get("plan"), "专业版")

    def test_failure_keeps_previous_quota_cache(self) -> None:
        self._seed_account()
        with mock.patch.object(wb, "_post", return_value=(200, self._body())):
            self.assertTrue(wb.refresh_account_token("workbuddy", "acc-refresh").get("ok"))
        with mock.patch.object(wb, "_post", return_value=(0, {"message": "网络请求失败"})):
            res = wb.refresh_account_token("workbuddy", "acc-refresh")
        self.assertFalse(res.get("ok"))
        row = self._quota_row()
        self.assertEqual((row.get("quota") or {}).get("remaining"), 120)


if __name__ == "__main__":
    unittest.main()
