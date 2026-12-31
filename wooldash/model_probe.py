"""WorkBuddy / WorkBuddy Code 模型探测与云端模型目录（对齐 Cockpit）。

实现：
- 云端模型列表：GET /console/enterprises/{enterpriseId|personal}/models
- 模型免费额度：POST /v2/chat/rate-limit/progress
- 临时会话探测：创建会话 -> 获取沙箱 -> ACP JSON-RPC 握手 -> 清理
- 限流/额度错误识别与令牌脱敏
"""
from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

from . import wb

WEB_ENDPOINT = {
    "workbuddy": "https://www.workbuddy.cn",
    "workbuddy_ai": "https://www.workbuddy.ai",
    "codebuddy_cn": "https://www.codebuddy.cn",
    "codebuddy": "https://www.codebuddy.ai",
}
API_ENDPOINT = {
    "workbuddy": "https://copilot.tencent.com",
    "workbuddy_ai": "https://www.workbuddy.ai",
    "codebuddy_cn": "https://copilot.tencent.com",
    "codebuddy": "https://www.codebuddy.ai",
}
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) WorkBuddy/5.9.3 Chrome/138.0.7204.251 "
       "Electron/37.10.3 Safari/537.36")
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROBES: set[tuple[str, str, str]] = set()


def _ssl_ctx():
    try:
        return wb._ssl_ctx()
    except Exception:
        return None


def _headers(account: dict, language: str = "en") -> dict:
    token = str(account.get("access_token") or "").strip()
    uid = str(account.get("uid") or "").strip()
    eid = str(account.get("enterprise_id") or "").strip()
    domain = str(account.get("domain") or "").strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Accept-Language": language,
        "User-Agent": _UA,
    }
    if uid:
        headers["X-User-Id"] = uid
    if eid:
        headers["X-Enterprise-Id"] = eid
        headers["X-Tenant-Id"] = eid
    if domain:
        headers["X-Domain"] = domain
    return headers


def _redact(text, token: str = "") -> str:
    value = str(text or "")
    if token:
        value = value.replace(token, "<redacted>")
    value = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", value)
    return value


def _parse_json_dict(body: str) -> dict | None:
    try:
        parsed = json.loads(body)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _reset_at_ms(value):
    """秒/毫秒时间戳统一转为毫秒；非数值或非正数返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = int(value)
    if val <= 0:
        return None
    return val * 1000 if val < 100_000_000_000 else val


def _request(url: str, *, method: str = "GET", headers: dict | None = None,
             body=None, timeout: int = 20) -> tuple[int, str, dict]:
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(getattr(resp, "status", 200) or 200), raw, dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return int(exc.code or 0), raw, dict(exc.headers.items()) if exc.headers else {}
    except Exception as exc:
        return 0, json.dumps({"message": str(exc)}), {}


def looks_rate_limited(text: str) -> bool:
    low = str(text or "").lower()
    return (
        "上限" in low or "限流" in low or "额度" in low or "频率限制" in low
        or "使用量已超出" in low or "429" in low or "quota" in low
        or "rate limit" in low or "exceed" in low or "too many" in low
        or low == "workbuddy_probe_rate_limited"
    )


def _nested_error_payload(value, payload_text: str = "") -> str | None:
    if isinstance(value, dict):
        meta = value.get("_meta") if isinstance(value.get("_meta"), dict) else None
        if meta and meta.get("codebuddy.ai/errorMessage"):
            raw = meta.get("codebuddy.ai/errorMessage")
            if isinstance(raw, str):
                try:
                    inner = json.loads(raw)
                    if isinstance(inner, dict) and inner.get("message"):
                        return str(inner["message"])
                except Exception:
                    pass
                return raw
        result = value.get("result")
        if isinstance(result, dict):
            nested = _nested_error_payload(result)
            if nested:
                return nested
        err = value.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or payload_text or "WORKBUDDY_PROBE_REJECTED")
        if err:
            return str(err)
        if "code" in value:
            try:
                code = int(value.get("code"))
            except (TypeError, ValueError):
                code = 0
            if code not in (0, 200):
                msg = value.get("message") or value.get("msg") or ""
                return f"code={code} {msg}".strip()
    return None


def parse_post_error(body: str, token: str = "") -> str | None:
    for line in str(body or "").splitlines():
        payload = line.strip()
        if payload.startswith("data:"):
            payload = payload[5:].strip()
        if not payload or payload.startswith(":") or payload == "[DONE]":
            continue
        try:
            value = json.loads(payload)
        except Exception:
            continue
        err = _nested_error_payload(value, payload)
        if err:
            return _redact(err, token)
    return None


def _normalize_model(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _models_equivalent(ran: str, expected: str) -> bool:
    a, b = _normalize_model(ran), _normalize_model(expected)
    return not a or not b or a == b or (a == "hy41flashfree" and b == "hy41flash")


class _AcpOutcome:
    def __init__(self, model: str):
        self.text = ""
        self.error: str | None = None
        self.expected_model = model
        self.prompt_result = "pending"

    def has_prompt_result(self) -> bool:
        return self.prompt_result != "pending"


def _update_acp(value: dict, session: str, outcome: _AcpOutcome) -> None:
    if "id" in value and ("result" in value or "error" in value):
        if value.get("error") is not None:
            err = _nested_error_payload(value)
            outcome.error = err or "WORKBUDDY_PROBE_REJECTED"
            return
        try:
            rid = int(value.get("id"))
        except (TypeError, ValueError):
            rid = None
        if rid == 4:
            result = value.get("result") if isinstance(value.get("result"), dict) else {}
            outcome.prompt_result = "finished" if result.get("stopReason") else "acknowledged"
            err = _nested_error_payload(value)
            if err:
                outcome.error = err
                return
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            ran = str(usage.get("model") or "")
            if ran and outcome.expected_model and not _models_equivalent(ran, outcome.expected_model):
                outcome.error = f"WORKBUDDY_PROBE_MODEL_MISMATCH (server ran {ran})"
            return
        return
    err = _nested_error_payload(value)
    if err:
        outcome.error = err
        return
    params = value.get("params") if isinstance(value.get("params"), dict) else {}
    sid = params.get("sessionId")
    if sid and sid != session:
        return
    update = params.get("update") if isinstance(params.get("update"), dict) else value.get("update")
    if not isinstance(update, dict):
        return
    kind = update.get("sessionUpdate")
    if kind in ("agent_message_chunk", "agentMessageChunk", "agent_message"):
        content = update.get("content") if isinstance(update.get("content"), dict) else {}
        if content.get("type") == "text" and content.get("text"):
            outcome.text += str(content.get("text") or "")
    elif kind == "error":
        outcome.error = str(update.get("message") or "WORKBUDDY_PROBE_REJECTED")


def _consume_rpc_body(body: str, session: str, outcome: _AcpOutcome) -> None:
    text = str(body or "").strip()
    if not text:
        return
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            _update_acp(value, session, outcome)
            return
    except Exception:
        pass
    data_lines: list[str] = []
    for line in text.splitlines():
        raw = line.strip()
        if raw.startswith("data:"):
            data_lines.append(raw[5:].strip())
            continue
        if raw.startswith("{"):
            try:
                value = json.loads(raw)
                if isinstance(value, dict):
                    _update_acp(value, session, outcome)
            except Exception:
                continue
    if data_lines:
        for payload in data_lines:
            if not payload or payload == "[DONE]":
                continue
            try:
                value = json.loads(payload)
                if isinstance(value, dict):
                    _update_acp(value, session, outcome)
            except Exception:
                continue


def _acp_connect(url: str, headers: dict, timeout: int):
    hdrs = dict(headers)
    hdrs["Accept"] = "text/event-stream"
    req = urllib.request.Request(url, headers=hdrs)
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx())


def _acp_post(url: str, headers: dict, method: str, rid: int, params: dict,
              connection_id: str, timeout: int = 15) -> tuple[int, str]:
    hdrs = dict(headers)
    hdrs["Content-Type"] = "application/json"
    hdrs["Accept"] = "application/json, text/event-stream"
    if connection_id:
        hdrs["Acp-Connection-Id"] = connection_id
    payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    status, body, _ = _request(url, method="POST", headers=hdrs, body=payload, timeout=timeout)
    return status, body


def _read_acp_reply_impl(api_url: str, session_token: str, session_id: str, model: str,
                         prompt: str = "Reply with OK.", enterprise_id: str = "",
                         timeout: int = 45) -> _AcpOutcome:
    outcome = _AcpOutcome(model)
    headers = {
        "Authorization": f"Bearer {session_token}",
        "Accept": "text/event-stream",
        "User-Agent": _UA,
    }
    if enterprise_id:
        headers["X-Enterprise-Id"] = enterprise_id
    base = str(api_url or "").rstrip("/")
    candidates: list[tuple[str, bool]] = []
    if base.endswith("/acp"):
        candidates.append((base, False))
    candidates.append((f"{base}/acp", False))
    candidates.append((f"{base}/acp/bootstrap", True))
    resp = None
    acp_url = ""
    last_err = ""
    for url, is_post in candidates:
        try:
            if is_post:
                hdrs = dict(headers)
                hdrs["Content-Type"] = "application/json"
                req = urllib.request.Request(url, data=b"{}", method="POST", headers=hdrs)
                resp = urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx())
            else:
                resp = _acp_connect(url, headers, timeout)
            acp_url = url
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 405):
                last_err = f"{url} -> HTTP {exc.code}"
                continue
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            outcome.error = f"ACP HTTP {exc.code}: {body[:300]}"
            return outcome
        except Exception as exc:
            last_err = f"ACP: {exc}"
    if resp is None:
        outcome.error = last_err or "ACP connect failed"
        return outcome
    connection_id = str(resp.headers.get("Acp-Connection-Id") or "")
    calls = [
        ("initialize", 1, {"protocolVersion": 1, "clientCapabilities": {}}),
        ("session/load", 2, {"sessionId": session_id, "cwd": "/", "mcpServers": []}),
        ("session/set_model", 3, {"sessionId": session_id, "modelId": model}),
        ("session/prompt", 4, {"sessionId": session_id,
                               "prompt": [{"type": "text", "text": prompt}]}),
    ]
    for method, rid, params in calls:
        status, body = _acp_post(acp_url, headers, method, rid, params, connection_id)
        if not (200 <= status < 300):
            outcome.error = f"{method} HTTP {status}: {body[:200]}"
            return outcome
        _consume_rpc_body(body, session_id, outcome)
        if outcome.error:
            return outcome
    try:
        while outcome.error is None and outcome.prompt_result != "finished":
            try:
                raw = resp.readline()
            except Exception as exc:
                if not outcome.has_prompt_result() and not outcome.text.strip():
                    outcome.error = f"WORKBUDDY_PROBE_TIMEOUT: {exc}"
                break
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            _consume_rpc_body(line, session_id, outcome)
            if outcome.text.strip() and outcome.has_prompt_result():
                break
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return outcome


def read_acp_reply(api_url: str, session_token: str, session_id: str, model: str,
                   prompt: str = "Reply with OK.", enterprise_id: str = "",
                   timeout: int = 45) -> _AcpOutcome:
    outcome = _read_acp_reply_impl(api_url, session_token, session_id, model,
                                   prompt=prompt, enterprise_id=enterprise_id,
                                   timeout=timeout)
    if outcome.error:
        outcome.error = _redact(outcome.error, session_token)
    return outcome


def _find_account(platform: str, account_id: str) -> dict | None:
    if platform not in WEB_ENDPOINT:
        raise ValueError("该平台不支持模型探测")
    acc = wb.find_account(platform, account_id, force=True)
    if not acc:
        raise ValueError("未找到该账号")
    return acc


def fetch_cloud_models(platform: str, account_id: str) -> dict:
    acc = _find_account(platform, account_id)
    base = WEB_ENDPOINT[platform]
    scope = str(acc.get("enterprise_id") or "").strip() or "personal"
    url = f"{base}/console/enterprises/{urllib.parse.quote(scope, safe='')}/models"
    status, body, _ = _request(url, headers=_headers(acc, "zh"), timeout=15)
    if status == 429:
        return {"ok": False, "rateLimited": True, "error": "请求过于频繁，请稍后重试"}
    if not (200 <= status < 300):
        err = parse_post_error(body, str(acc.get("access_token") or "")) or f"HTTP {status}"
        return {"ok": False, "error": err, "rateLimited": looks_rate_limited(err)}
    parsed = _parse_json_dict(body)
    if parsed is None:
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    err = _nested_error_payload(parsed)
    if err:
        return {"ok": False, "error": err, "rateLimited": looks_rate_limited(err)}
    payload = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    out, seen = [], set()
    default_index = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        is_default = default_index is None and row.get("isDefault") is True
        if is_default:
            default_index = len(out)
        out.append({
            "id": mid,
            "name": row.get("name") or mid,
            "credits": row.get("credits") or "",
            "description": row.get("descriptionZh") or row.get("description") or "",
            "supportsImages": bool(row.get("supportsImages")),
            "isDefault": bool(is_default),
        })
    if not out:
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    if default_index is not None and default_index > 0:
        out.insert(0, out.pop(default_index))
    return {"ok": True, "platform": platform, "models": out}


def fetch_model_free_quota(platform: str, account_id: str, model: str) -> dict:
    model = str(model or "").strip()
    if not model:
        return {"ok": False, "error": "WORKBUDDY_PROBE_MODEL_REQUIRED"}
    acc = _find_account(platform, account_id)
    url = f"{API_ENDPOINT[platform]}/v2/chat/rate-limit/progress"
    status, body, _ = _request(url, method="POST", headers=_headers(acc, "en"),
                               body={"models": [model]}, timeout=8)
    if status == 429:
        return {"ok": False, "rateLimited": True, "error": "WORKBUDDY_PROBE_RATE_LIMITED"}
    if not (200 <= status < 300):
        return {"ok": False, "error": f"HTTP {status}"}
    parsed = _parse_json_dict(body)
    if parsed is None:
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    try:
        code = int(parsed.get("code"))
    except (TypeError, ValueError):
        code = -1
    if code not in (0, 200):
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    rows = data.get("models")
    if rows is None:
        return {"ok": True, "quota": None}
    if not isinstance(rows, list):
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    row = next((x for x in rows if isinstance(x, dict) and x.get("model") == model), None)
    if row is None:
        row = next((x for x in rows if isinstance(x, dict)
                    and isinstance(x.get("shared_models"), list) and model in x.get("shared_models")), None)
    if row is None:
        return {"ok": True, "quota": None}
    try:
        used = float(row.get("percent"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    if not (0 <= used <= 100):
        return {"ok": False, "error": "WORKBUDDY_PROBE_INVALID_RESPONSE"}
    reset = row.get("reset_at", row.get("resetAt"))
    reset_at = _reset_at_ms(reset)
    return {"ok": True, "quota": {"remainPercent": 100.0 - used, "resetAt": reset_at}}


def probe_model(platform: str, account_id: str, model: str,
                keep_conversation: bool = False) -> dict:
    model = str(model or "").strip()
    if not model:
        return {"status": "error", "message": "WORKBUDDY_PROBE_MODEL_REQUIRED"}
    try:
        acc = _find_account(platform, account_id)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
    key = (platform, str(acc.get("id") or account_id), model)
    with _ACTIVE_LOCK:
        if key in _ACTIVE_PROBES:
            return {"status": "error", "message": "WORKBUDDY_PROBE_BUSY"}
        _ACTIVE_PROBES.add(key)
    token = str(acc.get("access_token") or "")
    base = WEB_ENDPOINT[platform]
    headers = _headers(acc, "en")
    result = {
        "status": "unknown", "httpStatus": None, "conversationId": None,
        "message": "", "reply": "", "keepConversation": bool(keep_conversation),
        "conversationDeleted": False, "cleanupError": None,
    }
    created_id = None
    try:
        status, body, _ = _request(
            f"{base}/console/as/conversations/", method="POST", headers=headers,
            body={"prompt": "Reply with OK.", "model": model, "plugins": []}, timeout=20)
        result["httpStatus"] = status
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {}
        if isinstance(parsed, dict):
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
            created_id = data.get("id") or parsed.get("id")
        if created_id:
            result["conversationId"] = str(created_id)
        if status == 429:
            raise RuntimeError("WORKBUDDY_PROBE_RATE_LIMITED")
        if not (200 <= status < 300):
            raise RuntimeError(parse_post_error(body, token) or f"HTTP {status}")
        err = parse_post_error(body, token)
        if err:
            raise RuntimeError(err)
        if not created_id:
            raise RuntimeError("WORKBUDDY_PROBE_INVALID_RESPONSE")
        session_url = f"{base}/console/as/conversations/{urllib.parse.quote(str(created_id))}/session"
        s_status, s_body, _ = _request(session_url, headers=_headers(acc, "zh"), timeout=15)
        if not (200 <= s_status < 300):
            raise RuntimeError(parse_post_error(s_body, token) or f"HTTP {s_status}")
        s_parsed = _parse_json_dict(s_body)
        if s_parsed is None:
            raise RuntimeError("WORKBUDDY_PROBE_INVALID_SESSION")
        sdata = s_parsed.get("data") if isinstance(s_parsed.get("data"), dict) else s_parsed
        api_url = str(sdata.get("link") or sdata.get("endpoint") or "")
        session_token = str(sdata.get("token") or "")
        session_id = str(sdata.get("sessionId") or created_id)
        if not api_url or not session_token:
            raise RuntimeError("WORKBUDDY_PROBE_INVALID_SESSION")
        if api_url.startswith("http://") and base.startswith("https://"):
            api_url = "https://" + api_url[len("http://"):]
        outcome = read_acp_reply(api_url, session_token, session_id, model,
                                 enterprise_id=str(acc.get("enterprise_id") or ""))
        if outcome.error:
            raise RuntimeError(outcome.error)
        if outcome.has_prompt_result() or outcome.text.strip():
            result["status"] = "available"
            result["reply"] = outcome.text.strip()
        else:
            raise RuntimeError("WORKBUDDY_PROBE_NO_REPLY")
    except Exception as exc:
        msg = _redact(str(exc), token)
        result["message"] = msg
        if looks_rate_limited(msg):
            result["status"] = "rate_limited"
        elif msg.startswith("WORKBUDDY_PROBE_"):
            result["status"] = "unknown"
        else:
            result["status"] = "error"
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_PROBES.discard(key)
    if created_id and not keep_conversation:
        status, body, _ = _request(
            f"{base}/console/as/conversations/{urllib.parse.quote(str(created_id))}/delete",
            method="POST", headers=headers, body={"id": str(created_id)}, timeout=12)
        if 200 <= status < 300:
            if not body.strip():
                result["conversationDeleted"] = True
            else:
                err = parse_post_error(body, token)
                if err:
                    result["cleanupError"] = err
                else:
                    try:
                        parsed = json.loads(body)
                        ok = parsed.get("success") is True or str(parsed.get("code")) in ("0", "200")
                        result["conversationDeleted"] = bool(ok)
                        if not ok:
                            result["cleanupError"] = "WORKBUDDY_PROBE_INVALID_RESPONSE"
                    except Exception:
                        result["cleanupError"] = "WORKBUDDY_PROBE_INVALID_RESPONSE"
        else:
            result["cleanupError"] = parse_post_error(body, token) or f"HTTP {status}"
    return result
