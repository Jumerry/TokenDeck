"""桌面壳与前端切号入口的回归保护（静态检查，不依赖 macOS 运行时）。"""
from __future__ import annotations

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as fh:
        return fh.read()


class DesktopShellTests(unittest.TestCase):
    def test_macos_webkit_delegate_implements_js_dialogs(self) -> None:
        src = _read("app/main.swift")
        self.assertIn("WKUIDelegate", src)
        self.assertIn("webView.uiDelegate = self", src)
        # WKWebView 不实现 confirm 回调时会直接返回 false，切号 / 删除确认会被静默取消。
        for method in (
            "runJavaScriptAlertPanelWithMessage",
            "runJavaScriptConfirmPanelWithMessage",
            "runJavaScriptTextInputPanelWithPrompt",
        ):
            self.assertIn(method, src)

    def test_frontend_switch_platforms_and_endpoint(self) -> None:
        js = _read("web/app.js")
        self.assertIn(
            'const SWITCH_PLATFORMS = ["workbuddy", "workbuddy_ai", "minimaxcode", '
            '"codebuddy_cn", "codebuddy", "trae_cn", "trae_solo_cn", "trae", "trae_solo"]',
            js,
        )
        self.assertIn(
            'const SESSION_SYNC_SWITCH_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"]',
            js)
        self.assertIn('api("/api/accounts/switch", { platform: pf, account_id: acc })', js)
        self.assertIn('if (act === "open-app") { openAccount(actBtn); return; }', js)
        self.assertNotIn("WB_SWITCH_PLATFORMS", js)
        # 不再渲染独立切号按钮：可切号平台的账号卡片「打开」按钮默认先切号再启动。
        self.assertNotIn('data-act="switch-account"', js)
        self.assertNotIn('act === "switch-account"', js)
        self.assertNotIn("SWITCH_SVG", js)
        # 两类卡片与 TRAE 列表视图两类行（托管 / 只读）的「打开」按钮都带 data-acc 条件输出（当前账号不输出）
        self.assertEqual(js.count('${canSwitch ? ` data-acc='), 4)
        self.assertEqual(js.count('data-act="open-app"'), 4)
        # 接口返回 already_current 时回退为直接打开客户端
        self.assertIn("if (r.already_current)", js)

    def test_platform_app_names_do_not_cross_regions(self) -> None:
        from wooldash import apps
        self.assertNotIn("WorkBuddy.app", apps.PLATFORM_APPS["workbuddy_ai"][0])
        self.assertNotIn("Trae.app", apps.PLATFORM_APPS["trae_cn"][0])
        self.assertNotIn("WorkBuddy Code.app", apps.PLATFORM_APPS["codebuddy_cn"][0])


if __name__ == "__main__":
    unittest.main()
