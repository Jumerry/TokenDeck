"""WorkBuddy 模型探测与免费额度测试。"""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import model_probe


class ModelProbeParsingTests(unittest.TestCase):
    def test_redact_and_rate_limit(self) -> None:
        self.assertEqual(model_probe._redact("Bearer abc.def token=x", "x"), "Bearer <redacted> token=<redacted>")
        self.assertTrue(model_probe.looks_rate_limited("rate limit exceeded"))
        self.assertTrue(model_probe.looks_rate_limited("WORKBUDDY_PROBE_RATE_LIMITED"))
        self.assertFalse(model_probe.looks_rate_limited("unknown error"))

    def test_parse_post_error(self) -> None:
        body = 'data: {"error":{"message":"bad"}}\n'
        self.assertEqual(model_probe.parse_post_error(body), "bad")
        self.assertIsNone(model_probe.parse_post_error('{"ok":true}'))
        # 云端接口用 code=200 表示成功，不再被当作错误。
        self.assertIsNone(model_probe._nested_error_payload({"code": 200, "message": "ok"}))
        self.assertIsNone(model_probe._nested_error_payload({"code": 0, "message": "ok"}))
        self.assertIn("code=500", model_probe._nested_error_payload({"code": 500, "message": "bad"}) or "")
        self.assertTrue(model_probe._models_equivalent("HY-4.1-flash-free", "hy41flash"))
        self.assertTrue(model_probe._models_equivalent("My-Model-1", "my model 1"))

    def test_read_acp_reply_redacts_session_token_on_early_error(self) -> None:
        token = "st-secret-123"
        err = urllib.error.HTTPError(
            "https://acp.example/acp", 401, "Unauthorized", {},
            io.BytesIO(f"rejected {token}".encode("utf-8")))
        with mock.patch.object(model_probe.urllib.request, "urlopen", side_effect=err):
            outcome = model_probe.read_acp_reply("https://acp.example", token, "sess-1", "m1")
        self.assertIsNotNone(outcome.error)
        self.assertNotIn(token, outcome.error or "")
        self.assertIn("<redacted>", outcome.error or "")

    def test_consume_acp_sse(self) -> None:
        outcome = model_probe._AcpOutcome("model-a")
        body = "\n".join([
            'data: {"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1",'
            '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"OK"}}}}',
            'data: {"jsonrpc":"2.0","id":4,"result":{"stopReason":"end_turn",'
            '"usage":{"model":"model-a"}}}',
        ])
        model_probe._consume_rpc_body(body, "s1", outcome)
        self.assertEqual(outcome.text, "OK")
        self.assertTrue(outcome.has_prompt_result())
        self.assertIsNone(outcome.error)

        mismatch = model_probe._AcpOutcome("model-a")
        model_probe._consume_rpc_body(
            '{"id":4,"result":{"stopReason":"end_turn","usage":{"model":"model-b"}}}',
            "s1", mismatch)
        self.assertIn("MODEL_MISMATCH", mismatch.error or "")

        err = model_probe._AcpOutcome("m")
        model_probe._consume_rpc_body(
            '{"params":{"sessionId":"s1","update":{"sessionUpdate":"error","message":"boom"}}}',
            "s1", err)
        self.assertEqual(err.error, "boom")


class ModelProbeNetworkTests(_support.IsolatedCase):
    def test_cloud_models_and_free_quota(self) -> None:
        acc = {"id": "a1", "access_token": "tok", "enterprise_id": "ent1"}
        models_body = json.dumps({"data": {"models": [
            {"id": "m1", "name": "M1", "descriptionZh": "模型1"},
            {"id": "m2", "name": "M2", "isDefault": True},
            {"id": "m1", "name": "dup"},
        ]}})
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(200, models_body, {})) as req:
            res = model_probe.fetch_cloud_models("workbuddy", "a1")
        self.assertTrue(res["ok"])
        self.assertEqual([m["id"] for m in res["models"]], ["m2", "m1"])
        self.assertIn("/console/enterprises/ent1/models", req.call_args[0][0])
        self.assertTrue(res["models"][0]["isDefault"])

        quota_body = json.dumps({"code": 0, "data": {"models": [
            {"model": "m1", "percent": 30, "reset_at": 123}]}})
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(200, quota_body, {})):
            q = model_probe.fetch_model_free_quota("workbuddy", "a1", "m1")
        self.assertTrue(q["ok"])
        self.assertEqual(q["quota"]["remainPercent"], 70)
        self.assertEqual(q["quota"]["resetAt"], 123000)

    def test_probe_model_success_and_cleanup(self) -> None:
        acc = {"id": "a1", "access_token": "tok"}
        calls: list[tuple[str, str]] = []

        def _request(url, *, method="GET", headers=None, body=None, timeout=20):
            calls.append((method, url))
            if url.endswith("/console/as/conversations/"):
                return 200, json.dumps({"data": {"id": "conv-1"}}), {}
            if url.endswith("/session"):
                return 200, json.dumps({"data": {"link": "https://acp.example/ws",
                                                "token": "st", "sessionId": "sess-1"}}), {}
            if url.endswith("/delete"):
                return 200, json.dumps({"success": True}), {}
            return 404, "{}", {}

        outcome = model_probe._AcpOutcome("m1")
        outcome.text = "OK"
        outcome.prompt_result = "finished"
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", side_effect=_request), \
                mock.patch.object(model_probe, "read_acp_reply", return_value=outcome):
            res = model_probe.probe_model("workbuddy", "a1", "m1")
        self.assertEqual(res["status"], "available")
        self.assertEqual(res["reply"], "OK")
        self.assertTrue(res["conversationDeleted"])
        self.assertEqual(res["conversationId"], "conv-1")
        self.assertTrue(any(m == "POST" and u.endswith("/delete") for m, u in calls))

    def test_probe_rate_limited_and_keep_conversation(self) -> None:
        acc = {"id": "a1", "access_token": "tok"}
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(429, "{}", {})):
            res = model_probe.probe_model("workbuddy", "a1", "m1")
        self.assertEqual(res["status"], "rate_limited")
        self.assertEqual(res["conversationId"], None)
        calls: list[str] = []

        def _request(url, *, method="GET", headers=None, body=None, timeout=20):
            calls.append(url)
            if url.endswith("/console/as/conversations/"):
                return 200, json.dumps({"data": {"id": "conv-2"}}), {}
            if url.endswith("/session"):
                return 200, json.dumps({"data": {"link": "https://acp.example/ws",
                                                "token": "st", "sessionId": "sess-2"}}), {}
            return 200, "{}", {}

        outcome = model_probe._AcpOutcome("m1")
        outcome.text = "OK"
        outcome.prompt_result = "finished"
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", side_effect=_request), \
                mock.patch.object(model_probe, "read_acp_reply", return_value=outcome):
            res2 = model_probe.probe_model("workbuddy", "a1", "m1", keep_conversation=True)
        self.assertEqual(res2["status"], "available")
        self.assertFalse(any(u.endswith("/delete") for u in calls))

    def test_active_probe_key_includes_platform(self) -> None:
        acc = {"id": "a1", "access_token": "tok"}
        inner: dict = {}

        def _request(url, *, method="GET", headers=None, body=None, timeout=20):
            if "res" not in inner:
                inner["res"] = model_probe.probe_model(
                    "workbuddy_ai", "a1", "m1", keep_conversation=True)
            return 429, "{}", {}

        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", side_effect=_request):
            model_probe.probe_model("workbuddy", "a1", "m1", keep_conversation=True)
        self.assertNotEqual(inner["res"].get("message"), "WORKBUDDY_PROBE_BUSY")
        self.assertEqual(inner["res"].get("status"), "rate_limited")

    def test_invalid_top_level_json_and_millisecond_reset(self) -> None:
        acc = {"id": "a1", "access_token": "tok"}
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(200, json.dumps([1, 2]), {})):
            res = model_probe.fetch_cloud_models("workbuddy", "a1")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "WORKBUDDY_PROBE_INVALID_RESPONSE")
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(200, json.dumps([1, 2]), {})):
            res = model_probe.fetch_model_free_quota("workbuddy", "a1", "m1")
        self.assertFalse(res["ok"])
        quota_body = json.dumps({"code": 0, "data": {"models": [
            {"model": "m1", "percent": 10, "resetAt": 1700000000000}]}})
        with mock.patch.object(model_probe, "_find_account", return_value=acc), \
                mock.patch.object(model_probe, "_request", return_value=(200, quota_body, {})):
            q = model_probe.fetch_model_free_quota("workbuddy", "a1", "m1")
        self.assertTrue(q["ok"])
        self.assertEqual(q["quota"]["resetAt"], 1700000000000)


if __name__ == "__main__":
    unittest.main()
