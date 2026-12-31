"""WorkBuddy Token 后台保活（provider token keeper）测试。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import store, token_keeper, wb


class TokenKeeperTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        token_keeper.reset_schedule()
        with token_keeper._LOCK:
            token_keeper._NEXT_ATTEMPT.clear()
            token_keeper._NEXT_SCAN.clear()
        self.addCleanup(token_keeper.reset_schedule)

    def test_due_rules(self) -> None:
        now = 1_700_000_000_000
        self.assertFalse(token_keeper.due({"expires_at": now + 3600_000}, now))
        self.assertFalse(token_keeper.due({"refresh_token": "", "expires_at": now}, now))
        self.assertTrue(token_keeper.due({"refresh_token": "r", "expires_at": now + 60_000}, now))
        self.assertTrue(token_keeper.due({"refresh_token": "r", "expires_at": now - 1}, now))
        # 无 lastRefreshTime 且到期时间未知时不主动轮换
        self.assertFalse(token_keeper.due({"refresh_token": "r", "expires_at": 0}, now))
        # 有 lastRefreshTime：到期 1 天内约 5-6 分钟一次，冷却 30 秒
        acc = {"refresh_token": "r", "expires_at": now + 3600_000,
               "lastRefreshTime": now - 10 * 60 * 1000}
        self.assertTrue(token_keeper.due(acc, now))
        acc["lastRefreshTime"] = now - 10_000
        self.assertFalse(token_keeper.due(acc, now))

    def test_config_roundtrip_and_bounds(self) -> None:
        conn = store.connect()
        try:
            cfg = token_keeper.get_config(conn)
            self.assertTrue(cfg["enabled"])
            cfg2 = token_keeper.set_config(conn, {"enabled": False, "tick_seconds": 1,
                                                 "startup_delay_seconds": 999999})
            self.assertFalse(cfg2["enabled"])
            self.assertEqual(cfg2["tick_seconds"], 10)
            self.assertEqual(cfg2["startup_delay_seconds"], 24 * 3600)
            self.assertEqual(token_keeper.get_config(conn)["enabled"], False)
            # 手工编辑/异常输入写入字符串 "false" 时不能反转为开启
            store.meta_set(conn, token_keeper.CONFIG_KEY,
                           json.dumps({"enabled": "false", "tick_seconds": 60}))
            self.assertFalse(token_keeper.get_config(conn)["enabled"])
        finally:
            conn.close()

    def test_run_cycle_limits_and_records(self) -> None:
        conn = store.connect()
        now = 1_700_000_000
        accounts = [
            {"id": f"a{i}", "refresh_token": "r", "expires_at": int((now + 60) * 1000),
             "access_token": "old", "lastRefreshTime": 0}
            for i in range(5)
        ]
        refreshed: list[str] = []

        def _ensure(platform, acc, force_refresh=False, **kw):
            refreshed.append(acc["id"])
            acc["access_token"] = f"new-{acc['id']}"
            return True

        try:
            with mock.patch.object(wb, "read_accounts", return_value=accounts), \
                    mock.patch.object(wb, "find_account",
                                      side_effect=lambda plat, aid, force=True: next(
                                          (a for a in accounts if a["id"] == aid), None)), \
                    mock.patch.object(wb, "_ensure_token", side_effect=_ensure):
                res = token_keeper.run_cycle(conn, force=True, platform="workbuddy", now=now)
            self.assertTrue(res["ok"])
            self.assertEqual(res["refreshed"], 3)
            self.assertEqual(len(refreshed), 3)
            self.assertEqual(token_keeper.status(conn)["status"]["refreshed"], 3)
            self.assertTrue(token_keeper.history(conn))
        finally:
            conn.close()

    def test_unsupported_platform_does_not_scan_all(self) -> None:
        conn = store.connect()
        try:
            with mock.patch.object(wb, "read_accounts") as read:
                res = token_keeper.run_cycle(conn, force=True, platform="trae")
            self.assertFalse(res["ok"])
            read.assert_not_called()
        finally:
            conn.close()

    def test_run_cycle_disabled_and_failures(self) -> None:
        conn = store.connect()
        now = 1_700_000_000
        accounts = [{"id": "a1", "refresh_token": "r", "expires_at": int((now + 60) * 1000),
                     "access_token": "old"}]
        try:
            token_keeper.set_config(conn, {"enabled": False})
            with mock.patch.object(wb, "read_accounts") as read:
                res = token_keeper.run_cycle(conn, force=False, platform="workbuddy", now=now)
            self.assertFalse(res["enabled"])
            read.assert_not_called()

            token_keeper.set_config(conn, {"enabled": True})
            with mock.patch.object(wb, "read_accounts", return_value=accounts), \
                    mock.patch.object(wb, "find_account", return_value=accounts[0]), \
                    mock.patch.object(wb, "_ensure_token", side_effect=RuntimeError("boom")):
                res2 = token_keeper.run_cycle(conn, force=True, platform="workbuddy", now=now)
            self.assertEqual(res2["failed"], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
