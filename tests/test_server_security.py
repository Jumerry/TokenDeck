"""本地 HTTP 服务安全测试：来源校验、会话令牌、静态目录穿越防护。"""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import server


class ServerSecurityTests(_support.IsolatedCase):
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

    def _req(self, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, data, hdrs
        finally:
            conn.close()

    def test_ping_exempt_from_token_but_guarded(self) -> None:
        code, data, hdrs = self._req("GET", "/api/ping", {"Host": self.host})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data), {"ok": True})
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(self._req("GET", "/api/ping", {"Host": "127.0.0.1"})[0], 403)
        self.assertEqual(self._req("GET", "/api/ping", {"Host": "evil.example"})[0], 403)
        self.assertEqual(self._req("GET", "/api/ping", {
            "Host": self.host, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self._req("GET", "/api/ping", {
            "Host": self.host, "Origin": "https://evil.example"})[0], 403)

    def test_home_sets_httponly_strict_cookie(self) -> None:
        code, body, hdrs = self._req("GET", "/", {"Host": self.host})
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        cookie = hdrs.get("set-cookie", "")
        self.assertIn("td_token=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn(self.token, body.decode("utf-8", errors="replace"))

    def test_api_requires_session_token(self) -> None:
        path = "/api/overview"
        self.assertEqual(self._req("GET", path, {"Host": self.host})[0], 403)
        self.assertEqual(self._req("GET", path, {
            "Host": self.host, "X-Token": "wrong-token"})[0], 403)
        code, body, _ = self._req("GET", path, {"Host": self.host, "X-Token": self.token})
        self.assertEqual(code, 200)
        self.assertIsInstance(json.loads(body), dict)

        # 首页下发 Cookie 后同一 Cookie 可访问 API
        _, _, hdrs = self._req("GET", "/", {"Host": self.host})
        cookie = hdrs["set-cookie"].split(";", 1)[0]
        code, _, _ = self._req("GET", path, {"Host": self.host, "Cookie": cookie})
        self.assertEqual(code, 200)

    def test_rotating_token_invalidates_old_cookie(self) -> None:
        _, _, hdrs = self._req("GET", "/", {"Host": self.host})
        old_cookie = hdrs["set-cookie"].split(";", 1)[0]
        server.rotate_session_token()
        self.assertNotEqual(server.session_token(), self.token)
        code, body, _ = self._req("GET", "/api/overview", {"Host": self.host, "Cookie": old_cookie})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(body)["code"], "session_required")
        _, _, headers = self._req("GET", "/", {"Host": self.host, "Cookie": old_cookie})
        new_cookie = headers["set-cookie"].split(";", 1)[0]
        self.assertNotEqual(new_cookie, old_cookie)
        new_code, _, _ = self._req("GET", "/api/overview", {
            "Host": self.host, "Cookie": new_cookie})
        self.assertEqual(new_code, 200)

    def test_post_origin_content_type_and_token(self) -> None:
        base = {"Host": self.host, "Content-Type": "application/json", "X-Token": self.token}
        path = "/api/xhx/claim/complete"
        body = b'{"key":"missing"}'
        self.assertEqual(self._req("POST", path, {"Host": self.host, "Content-Type": "application/json"}, body)[0], 403)
        self.assertEqual(self._req("POST", path, {**base, "Content-Type": "text/plain",
                                                   "Origin": f"http://{self.host}"}, body)[0], 403)
        self.assertEqual(self._req("POST", path, {**base, "Origin": "https://evil.example"}, body)[0], 403)
        self.assertEqual(self._req("POST", path, {**base, "Origin": "http://127.0.0.1"}, body)[0], 403)
        self.assertEqual(self._req("POST", path, {**base, "Referer": "http://127.0.0.1/x"}, body)[0], 403)
        code, _, _ = self._req("POST", path, {**base, "Origin": f"http://{self.host}",
                                               "Sec-Fetch-Site": "same-origin"}, body)
        self.assertNotEqual(code, 403)

    def test_delete_requires_token(self) -> None:
        self.assertEqual(self._req("DELETE", "/api/accounts/nope", {"Host": self.host})[0], 403)
        code, body, _ = self._req("DELETE", "/api/accounts/nope", {
            "Host": self.host, "X-Token": self.token})
        self.assertEqual(code, 404)
        payload = json.loads(body)
        self.assertFalse(payload.get("ok"))
        self.assertTrue(payload.get("error"))

    def test_static_assets_and_traversal(self) -> None:
        self.assertEqual(self._req("GET", "/app.js", {"Host": self.host})[0], 200)
        for bad in ("/../README.md", "/../wool", "/..%2fREADME.md", "/%2e%2e/README.md",
                    "/../web_evil/index.html"):
            code, _, _ = self._req("GET", bad, {"Host": self.host})
            self.assertIn(code, (403, 404), bad)
        # 兄弟目录前缀绕过：WEB_DIR 为 .../web，构造 .../web_evil/secret
        with tempfile.TemporaryDirectory() as tmp:
            web_dir = os.path.join(tmp, "web")
            evil = os.path.join(tmp, "web_evil")
            os.makedirs(web_dir)
            os.makedirs(evil)
            with open(os.path.join(web_dir, "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<html>ok</html>")
            with open(os.path.join(evil, "secret.txt"), "w", encoding="utf-8") as fh:
                fh.write("secret")
            with mock.patch.object(server, "WEB_DIR", web_dir):
                code, _, _ = self._req("GET", "/../web_evil/secret.txt", {"Host": self.host})
                self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
