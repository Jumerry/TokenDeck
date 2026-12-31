"""CodeBuddy VS Code / JetBrains 扩展登录态注入测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import codebuddy_ext, codebuddy_switch


class CodeBuddyExtTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.password = "tokendeck-ext-password"
        self._patches = [
            mock.patch.object(codebuddy_switch, "_mac_password", return_value=self.password),
            mock.patch.object(codebuddy_switch, "_crypto_platform", return_value="darwin"),
        ]
        for patch in self._patches:
            patch.start()
        self.vscode_root = os.path.join(self.root, "Code")
        os.makedirs(self.vscode_root, exist_ok=True)
        codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE = (self.vscode_root,)
        self.jb_root = os.path.join(self.root, "JetBrains")
        codebuddy_ext.JETBRAINS_CONFIG_ROOT_OVERRIDE = self.jb_root
        codebuddy_ext.JETBRAINS_PLUGIN_ROOT_OVERRIDE = os.path.join(
            self.root, "JetBrainsPlugins")

    def tearDown(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        super().tearDown()

    def _account(self, uid: str = "u1", token: str = "tok-1",
                 refresh: str = "ref-1", **overrides) -> dict:
        item = {
            "uid": uid,
            "name": "Nick",
            "nickname": "Nick",
            "email": "",
            "access_token": token,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_at": 1_900_000_000,
            "domain": "www.codebuddy.cn",
            "profile_raw": {"uid": uid, "type": "personal", "pluginEnabled": True},
        }
        item.update(overrides)
        return item

    def test_build_session_merges_private_fields_and_replaces_accounts(self) -> None:
        existing = json.dumps({
            "id": "Tencent-Cloud.coding-copilot",
            "craftSettings": {"x": 1},
            "converted": True,
            "accounts": [{"uid": "old", "lastLogin": True}],
            "auth": {
                "accessToken": "old", "refreshToken": "old-r",
                "scope": "all", "sessionState": "logged_in",
                "notBeforePolicy": 0, "refreshExpiresAt": 111,
            },
        })
        now_ms = 1_800_000_000_000
        account = self._account(expires_at=1_800_003_600)
        payload = json.loads(codebuddy_ext.build_ext_session_json(
            account, existing, now_ms=now_ms))
        self.assertEqual(payload["id"], "Tencent-Cloud.coding-copilot")
        self.assertEqual(payload["accessToken"], "u1+tok-1")
        self.assertEqual(payload["craftSettings"], {"x": 1})
        self.assertEqual(payload["auth"]["scope"], "all")
        self.assertEqual(payload["auth"]["sessionState"], "logged_in")
        self.assertEqual(payload["auth"]["notBeforePolicy"], 0)
        self.assertEqual(payload["auth"]["refreshExpiresAt"], 111)
        self.assertEqual(payload["auth"]["refreshExpiresIn"], 0)
        self.assertEqual(payload["auth"]["expiresAt"], 1_800_003_600_000)
        self.assertEqual(payload["auth"]["expiresIn"], 3600)
        self.assertEqual(payload["auth"]["lastRefreshTime"], now_ms)
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertEqual(payload["accounts"][0]["uid"], "u1")
        self.assertEqual(payload["accounts"][0]["lastLogin"], True)
        self.assertEqual(payload["account"]["uid"], "u1")
        self.assertEqual(payload["account"]["email"], "Nick")

    def test_vscode_injection_roundtrip_and_prefers_current_bundle(self) -> None:
        db_path = codebuddy_ext._vscode_state_db(self.vscode_root)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO ItemTable (key, value) VALUES ('other.key', 'keep')")
        con.commit()
        con.close()

        res = codebuddy_ext.inject_account(self._account())
        self.assertTrue(res["ok"], res)
        self.assertIn(db_path, res["written"])
        stored = json.loads(codebuddy_ext.read_vscode_secret(db_path))
        self.assertEqual(stored["id"], "Tencent-Cloud.coding-copilot")
        self.assertEqual(stored["account"]["uid"], "u1")
        self.assertEqual(stored["auth"]["accessToken"], "tok-1")

        con = sqlite3.connect(db_path)
        row = con.execute(
            "SELECT value FROM ItemTable WHERE key = 'other.key'").fetchone()
        con.close()
        self.assertEqual(row[0], "keep")

        second = codebuddy_ext.inject_vscode(self._account(uid="u2", token="tok-2"))
        self.assertTrue(second["ok"], second)
        stored = json.loads(codebuddy_ext.read_vscode_secret(db_path))
        self.assertEqual(stored["account"]["uid"], "u2")
        self.assertEqual([a["uid"] for a in stored["accounts"]], ["u2"])

    def _jetbrains_target(self) -> tuple[str, str]:
        config = os.path.join(self.jb_root, "IntelliJIdea2026.2")
        plugin = os.path.join(config, "plugins", "coding-copilot-1.0")
        os.makedirs(plugin, exist_ok=True)
        os.makedirs(os.path.join(config, "options"), exist_ok=True)
        return config, os.path.join(config, "options", "secret-storage.xml")

    def test_jetbrains_injection_preserves_other_entries(self) -> None:
        config, path = self._jetbrains_target()
        original = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<application>\n'
            '  <component name="SecretStorage">\n    <Scores>\n'
            '      <Entry key="Other.Icon" value="keep-me" />\n'
            '      <Entry key="Tencent-Cloud.coding-copilot.new.accessToken" value="old" />\n'
            '      <Entry key="Another.Key" value="also-keep" />\n'
            '    </Scores>\n  </component>\n</application>\n'
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(original)

        res = codebuddy_ext.inject_jetbrains(self._account())
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["written"], [os.path.realpath(path)])
        with open(path, "r", encoding="utf-8") as fh:
            entries = codebuddy_ext.parse_secret_entries(fh.read())
        self.assertEqual([k for k, _ in entries], [
            "Other.Icon", "Tencent-Cloud.coding-copilot.new.accessToken", "Another.Key"])
        self.assertEqual(entries[0][1], "keep-me")
        self.assertEqual(entries[2][1], "also-keep")
        payload = json.loads(entries[1][1])
        self.assertEqual(payload["account"]["uid"], "u1")
        self.assertEqual(codebuddy_ext.read_jetbrains_secret(config), entries[1][1])

    def test_jetbrains_fail_closed_on_unparsable_entries(self) -> None:
        config, path = self._jetbrains_target()
        malformed = (
            '<application><component name="SecretStorage"><Scores>'
            '<Entry key="X.Y" value="secret"></Entry>'
            '</Scores></component></application>'
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(malformed)
        res = codebuddy_ext.inject_jetbrains(self._account())
        self.assertFalse(res["ok"])
        self.assertTrue(res["errors"])
        with open(path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), malformed)

    def test_sync_refreshed_only_replaces_same_account_old_tokens(self) -> None:
        db_path = codebuddy_ext._vscode_state_db(self.vscode_root)
        before = self._account(uid="u1", token="old-tok", refresh="old-ref")
        codebuddy_ext.inject_account(before)
        after = self._account(uid="u1", token="new-tok", refresh="new-ref")
        res = codebuddy_ext.sync_refreshed(after, before)
        self.assertTrue(res["ok"], res)
        stored = json.loads(codebuddy_ext.read_vscode_secret(db_path))
        self.assertEqual(stored["auth"]["accessToken"], "new-tok")
        self.assertEqual(stored["auth"]["refreshToken"], "new-ref")

        other = self._account(uid="u9", token="other-tok", refresh="other-ref")
        codebuddy_ext.inject_account(other)
        res2 = codebuddy_ext.sync_refreshed(after, before)
        self.assertTrue(res2["ok"], res2)
        stored = json.loads(codebuddy_ext.read_vscode_secret(db_path))
        self.assertEqual(stored["account"]["uid"], "u9")
        self.assertEqual(stored["auth"]["accessToken"], "other-tok")


if __name__ == "__main__":
    unittest.main()
