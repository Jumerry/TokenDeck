"""「当前使用」账号识别：单账号约束、缓存与总览标记测试。"""
from __future__ import annotations

import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import mm, report, store, trae, wb_session_sync, xiaohuanxiong


class CurrentAccountTests(_support.IsolatedCase):
    def test_single_current_per_platform_and_cache(self) -> None:
        calls = {"wb": 0, "trae": 0, "mm": 0, "xhx": 0}

        def fake_wb(plat):
            calls["wb"] += 1
            return {"workbuddy": "u-workbuddy"}.get(plat, "")

        def fake_trae(platform="trae_cn"):
            calls["trae"] += 1
            return {"u-trae"} if platform == "trae_cn" else set()

        def fake_mm():
            calls["mm"] += 1
            return {"uid": "u-mm", "id": "minimax_code_abc"}

        def fake_xhx():
            calls["xhx"] += 1
            return {"uid": "u-xhx", "id": "u-xhx"}

        report.clear_current_accounts_cache()
        with mock.patch.object(wb_session_sync, "current_account_uid", side_effect=fake_wb), \
                mock.patch.object(trae, "current_local_uids", side_effect=fake_trae), \
                mock.patch.object(mm, "current_local_account", side_effect=fake_mm), \
                mock.patch.object(xiaohuanxiong, "current_local_account", side_effect=fake_xhx):
            out = report.current_account_uids()
            self.assertEqual(out["workbuddy"], {"u-workbuddy"})
            self.assertNotIn("workbuddy_ai", out)
            self.assertEqual(out["trae_cn"], {"u-trae"})
            self.assertEqual(out["minimaxcode"], {"u-mm", "minimax_code_abc"})
            self.assertEqual(out["xiaohuanxiong"], {"u-xhx"})
            self.assertEqual(len(out["minimaxcode"]), 2, "同一账号的 uid + id 别名不应视为多个账号")

            snap = dict(calls)
            again = report.current_account_uids()
            self.assertEqual(again["trae_cn"], {"u-trae"})
            self.assertEqual(calls, snap, "5 秒内应命中内存缓存，不重复读本机文件")

            forced = report.current_account_uids(force=True)
            self.assertEqual(forced["xiaohuanxiong"], {"u-xhx"})
            self.assertTrue(all(calls[k] > snap[k] for k in calls if snap[k] or calls[k]))

            # 返回值是副本，外部修改不应污染缓存
            again["trae_cn"].add("u-injected")
            self.assertEqual(report.current_account_uids()["trae_cn"], {"u-trae"})

    def test_account_is_current_matching_rules(self) -> None:
        cur = {"trae_cn": {"u-1"}, "xiaohuanxiong": {"7022830"}}
        self.assertTrue(report.account_is_current("trae_cn", "trae_cn_local_u-1", "", cur))
        self.assertTrue(report.account_is_current("trae_cn", "acc-name_u-1", None, cur))
        self.assertTrue(report.account_is_current("trae_cn", "anything", "u-1", cur))
        self.assertFalse(report.account_is_current("trae_cn", "other", "u-2", cur))
        self.assertFalse(report.account_is_current("minimaxcode", "x", "y", cur))
        self.assertFalse(report.account_is_current("trae_cn", "u-1", "u-1", {}))

    def test_overview_marks_only_current_account(self) -> None:
        conn = store.connect()
        try:
            store.save_accounts(conn, "trae_cn", [
                {"id": "trae_a", "name": "A", "plan": "免费版", "tags": []},
                {"id": "trae_b", "name": "B", "plan": "免费版", "tags": []},
            ], {"trae_a": {"status": "available", "remaining": 1, "total": 2},
                "trae_b": {"status": "available", "remaining": 1, "total": 2}})
            store.save_accounts(conn, "minimaxcode", [
                {"id": "minimax_code_1", "name": "MM 1", "plan": "免费版", "tags": []},
                {"id": "minimax_code_2", "name": "MM 2", "plan": "免费版", "tags": []},
            ], {"minimax_code_1": {"status": "available", "remaining": 1, "total": 2},
                "minimax_code_2": {"status": "available", "remaining": 1, "total": 2}})
            report.clear_current_accounts_cache()
            with mock.patch.object(wb_session_sync, "current_account_uid", return_value=""), \
                    mock.patch.object(trae, "current_local_uids", return_value={"u-trae-b"}), \
                    mock.patch.object(mm, "current_local_account", return_value={
                        "uid": "u-mm-1", "id": "minimax_code_1"}), \
                    mock.patch.object(xiaohuanxiong, "current_local_account", return_value=None):
                ov = report.build_overview(conn)
            by_plat = {g["platform"]: g["accounts"] for g in ov["accounts"]}
            # trae_b 的 uid 来自 my_accounts/imported_accounts；此用例中仅 mm 有明确 id 匹配
            current_mm = [a for a in by_plat["minimaxcode"] if a.get("current")]
            self.assertEqual([a["id"] for a in current_mm], ["minimax_code_1"])
            self.assertEqual(sum(1 for a in by_plat["trae_cn"] if a.get("current")), 0)
        finally:
            conn.close()

    def test_xhx_current_account_matches_numeric_id_through_jwt_subject(self) -> None:
        sub = "pu-01a1365b-92d0-7424-9109-e22663e2b7e9"
        token = _support.fake_jwt({"sub": sub, "exp": 4102444800})
        local = xiaohuanxiong._account_from_payload(
            {"access_token": token, "source": "local"}, path="/tmp/xhx-auth.json", source="local")
        web = xiaohuanxiong._account_from_payload(
            {"access_token": token, "uid": "7022830", "source": "web"}, source="web")
        merged = xiaohuanxiong._merge_accounts([local], [web], 0)
        self.assertEqual(merged[0]["id"], "7022830")
        self.assertEqual(merged[0]["subject"], sub)

        conn = store.connect()
        try:
            store.save_imported_account(conn, "xiaohuanxiong", {
                "dedupe_key": "7022830", "account_id": "7022830", "uid": "7022830",
                "name": "Jumerry", "access_token": token, "refresh_token": "",
                "expires_at": 4102444800, "extra": {"region": "cn", "source": "web"},
            })
            self.assertIn("7022830", xiaohuanxiong.account_ids_for_subject(sub))
            store.save_accounts(conn, "xiaohuanxiong", [
                {"id": "7022830", "name": "Jumerry", "plan": "免费版", "tags": []},
                {"id": "8845800", "name": "Zyc", "plan": "免费版", "tags": []},
            ], {"7022830": {"status": "available", "remaining": 300, "total": 300},
                "8845800": {"status": "available", "remaining": 120, "total": 300}})
        finally:
            conn.close()

        report.clear_current_accounts_cache()
        with mock.patch.object(wb_session_sync, "current_account_uid", return_value=""), \
                mock.patch.object(trae, "current_local_uids", return_value=set()), \
                mock.patch.object(mm, "current_local_account", return_value=None), \
                mock.patch.object(xiaohuanxiong, "current_local_account", return_value=dict(local)):
            cur = report.current_account_uids(force=True)
            self.assertIn("7022830", cur["xiaohuanxiong"])
            self.assertTrue(report.account_is_current("xiaohuanxiong", "7022830", "", cur))
            conn = store.connect()
            try:
                ov = report.build_overview(conn)
            finally:
                conn.close()
        by_plat = {g["platform"]: g["accounts"] for g in ov["accounts"]}
        self.assertEqual([a["id"] for a in by_plat["xiaohuanxiong"] if a.get("current")],
                         ["7022830"])


if __name__ == "__main__":
    unittest.main()
