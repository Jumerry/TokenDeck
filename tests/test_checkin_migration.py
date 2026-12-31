"""旧版 Cockpit 签到配置 / 日志迁移测试。"""
from __future__ import annotations

import json
import os
import unittest

try:
    from . import _support
except ImportError:
    import _support

from wooldash import checkin_migration, store


class CheckinMigrationTests(_support.IsolatedCase):
    def _write(self, name: str, data) -> None:
        with open(os.path.join(self.legacy, name), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def test_migrate_config_and_logs_idempotent(self) -> None:
        self.legacy = os.path.join(self.root, "cockpit-legacy")
        os.makedirs(self.legacy, exist_ok=True)
        self._write("workbuddy_auto_checkin_config.json",
                    {"enabled": True, "startTime": "08:30", "endTime": "10:15"})
        self._write("workbuddy_auto_checkin_logs.json", [{
            "id": "log-1",
            "date": "2026-01-01",
            "timestamp": "2026-01-01T08:30:00",
            "details": [
                {"accountId": "a1", "email": "a@example.com", "status": "success", "credit": 5},
                {"accountId": "a2", "email": "b@example.com", "status": "failed", "message": "boom"},
            ],
        }])
        conn = store.connect()
        try:
            res = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertTrue(res["ok"])
            self.assertTrue(res["config"])
            self.assertEqual(res["logs"], 2)
            cfg = json.loads(store.meta_get(conn, "checkin_config") or "{}")
            self.assertEqual(cfg["window_start"], 8 * 60 + 30)
            self.assertEqual(cfg["window_end"], 10 * 60 + 15)
            rows = conn.execute("SELECT * FROM checkin_logs ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["platform"], "workbuddy")
            self.assertEqual(rows[0]["status"], "success")
            self.assertEqual(rows[0]["credit"], 5)

            res2 = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertFalse(res2["config"])
            self.assertEqual(res2["logs"], 0)
            rows2 = conn.execute("SELECT * FROM checkin_logs").fetchall()
            self.assertEqual(len(rows2), 2)
        finally:
            conn.close()

    def test_migrates_all_platform_logs(self) -> None:
        self.legacy = os.path.join(self.root, "cockpit-legacy")
        os.makedirs(self.legacy, exist_ok=True)
        self._write("workbuddy_ai_auto_checkin_logs.json", [{
            "id": "ai-1", "date": "2026-01-02",
            "details": [{"accountId": "x1", "status": "ok"}],
        }])
        self._write("minimax_code_auto_checkin_logs.json", [{
            "id": "mm-1", "date": "2026-01-02",
            "details": [{"accountId": "m1", "status": "already_checked"}],
        }])
        conn = store.connect()
        try:
            res = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertEqual(res["logs"], 2)
            plats = {r[0] for r in conn.execute("SELECT platform FROM checkin_logs").fetchall()}
            self.assertEqual(plats, {"workbuddy_ai", "minimaxcode"})
        finally:
            conn.close()

    def test_failed_log_fingerprints_are_not_truncated(self) -> None:
        self.legacy = os.path.join(self.root, "cockpit-legacy")
        os.makedirs(self.legacy, exist_ok=True)
        records = [{
            "id": f"log-{i}", "date": "2026-01-03",
            "details": [{"accountId": "a1", "status": "failed", "message": "boom"}],
        } for i in range(1005)]
        self._write("workbuddy_auto_checkin_logs.json", records)
        conn = store.connect()
        try:
            first = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertEqual(first["logs"], 1005)
            second = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertEqual(second["logs"], 0)
            total = conn.execute("SELECT count(*) FROM checkin_logs").fetchone()[0]
            self.assertEqual(total, 1005)
        finally:
            conn.close()

    def test_log_fingerprint_stable_when_records_prepended(self) -> None:
        self.legacy = os.path.join(self.root, "cockpit-legacy")
        os.makedirs(self.legacy, exist_ok=True)

        def _rec(day: int) -> dict:
            return {
                "timestamp": f"2026-01-{day:02d}T08:00:00",
                "date": f"2026-01-{day:02d}",
                "details": [{"accountId": "a1", "status": "failed", "message": "boom"}],
            }

        records = [_rec(day) for day in (1, 2, 3)]
        self._write("workbuddy_auto_checkin_logs.json", records)
        conn = store.connect()
        try:
            first = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertEqual(first["logs"], 3)
            # 旧版日志头部追加新记录后，旧记录的下标会整体后移；指纹不应因此重复迁移。
            self._write("workbuddy_auto_checkin_logs.json", [_rec(4)] + records)
            second = checkin_migration.migrate_legacy(conn, self.legacy)
            self.assertEqual(second["logs"], 1)
            total = conn.execute("SELECT count(*) FROM checkin_logs").fetchone()[0]
            self.assertEqual(total, 4)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
