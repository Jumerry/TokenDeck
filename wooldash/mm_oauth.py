"""MiniMax Code 官方 OAuth 2.0 Device Code 重新授权与 token 刷新。

运行时凭据仍只写入本工具自己的账号库（imported_accounts），不修改 Cockpit 或
MiniMax 客户端文件。设备码流程与 MiniMax Code 客户端保持一致：
  - client_id=mcode-public
  - scope=agent.default / audience=agent-backend
  - CN: https://account.minimax.cn + https://code.minimax.cn（用户信息）
  - INTL: https://account.minimax.io + https://code.minimax.io
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from . import sslctx

PLATFORM = "minimaxcode"
CLIENT_ID = "mcode-public"
SCOPE = "agent.default"
AUDIENCE = "agent-backend"
ACCOUNT_ORIGINS = {
    "cn": "https://account.minimax.cn",
    "intl": "https://account.minimax.io",
}
AGENT_ORIGINS = {
    "cn": "https://agent.minimax.cn",
    "intl": "https://agent.minimax.io",
}
_UA = "MiniMaxCode"
_LOCK = threading.Lock()
_CLIENT_REFRESH_WAIT_SECONDS = 3.0
_SESSIONS: dict[str, dict] = {}
_SESSION_KEEP = 180.0  # 完成后保留结果，供前端重复轮询
_ssl_ctx = sslctx.default_context


class MMPollError(Exception):
    """设备码流程中的明确错误。"""


def _region(value: str | None) -> str:
    raw = str(value or "cn").strip().lower()
    return "cn" if raw in ("", "cn", "china", "mainland") else "intl"


def _norm_identity(value) -> str:
    return str(value or "").strip().lower()


def _norm_email(value) -> str:
    raw = _norm_identity(value)
    return raw if "@" in raw else ""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _parse_json(raw: bytes) -> dict:
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _post_form(url: str, values: dict, timeout: int = 20) -> tuple[int, dict]:
    data = urllib.parse.urlencode(values).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": _UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
            return resp.status, _parse_json(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read() if hasattr(exc, "read") else b""
        except Exception:
            raw = b""
        return exc.code, _parse_json(raw)
    except Exception as exc:
        return 0, {"error": "network_error", "error_description": str(exc)}


def _jwt_exp(token: str) -> int:
    """可读的 JWT 过期时间（仅作为接口未返回 expires_in 时的兜底）。"""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return 0
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
        exp = int(payload.get("exp") or 0)
        if exp > 10_000_000_000:
            exp //= 1000
        return exp if exp > 1_000_000_000 else 0
    except Exception:
        return 0


def _identity_once(access_token: str, origin: str, timeout: int = 15) -> dict:
    """查询账号身份；请求形状与 Cockpit ``fetch_user_info`` 保持一致。"""
    request_time = int(time.time())
    offset = datetime.now().astimezone().utcoffset()
    timezone_offset = -int(offset.total_seconds() / 60) if offset is not None else -480
    query = urllib.parse.urlencode({
        "device_platform": "mcode",
        "biz_id": "3",
        "app_id": "3001",
        "version_code": "22201",
        "unix": str(request_time),
        "timezone_offset": str(timezone_offset),
    })
    url = f"{origin}/v1/api/user/info?{query}"
    req = urllib.request.Request(
        url, method="GET",
        headers={
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": _UA,
            "Authorization": f"Bearer {access_token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
            body = _parse_json(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise MMPollError("授权成功但凭据未通过 MiniMax 校验，请重新授权") from exc
        raise MMPollError(f"获取 MiniMax 账号信息失败（HTTP {exc.code}）") from exc
    except Exception as exc:
        raise MMPollError(f"获取 MiniMax 账号信息失败：{exc}") from exc

    status_info = body.get("statusInfo") if isinstance(body.get("statusInfo"), dict) else {}
    status_code = status_info.get("code")
    if status_code == 1000048:
        raise MMPollError("授权成功但凭据未通过 MiniMax 校验，请重新授权")
    if status_code not in (None, 0, "0"):
        detail = (status_info.get("message") or status_info.get("status_msg")
                  or body.get("message") or "")
        raise MMPollError(f"获取 MiniMax 账号信息被拒绝（{status_code}）：{detail}")
    base_resp = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
    base_code = base_resp.get("status_code")
    if base_code not in (None, 0, "0"):
        detail = base_resp.get("status_msg") or body.get("message") or ""
        raise MMPollError(f"获取 MiniMax 账号信息被拒绝（{base_code}）：{detail}")
    error = body.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    if isinstance(error, str) and error.strip():
        raise MMPollError(f"获取 MiniMax 账号信息失败：{error.strip()}")

    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    user = data.get("userInfo") or data.get("user_info") or body.get("userInfo") or body.get("user_info") or {}
    if not isinstance(user, dict):
        user = {}

    def pick(*keys):
        for key in keys:
            val = user.get(key)
            if isinstance(val, (str, int)) and str(val).strip():
                return str(val).strip()
        return ""

    uid = pick("realUserID", "real_user_id", "userID", "user_id")
    nickname = pick("subUserName", "sub_user_name", "userName", "user_name", "name")
    email = pick("email", "userMail", "user_email", "userEmail")
    if not (uid or nickname or email):
        raise MMPollError("MiniMax 用户信息缺少账号标识（UID/邮箱/昵称），无法保存授权")
    return {
        "uid": uid,
        "user_id": pick("userID", "user_id"),
        "name": nickname,
        "email": email,
        "raw": user,
    }


def _identity(access_token: str, region: str, timeout: int = 15) -> dict:
    """调用 MiniMax Code 官方用户信息接口，返回 uid/name/email。"""
    reg = _region(region)
    origin = AGENT_ORIGINS.get(reg, AGENT_ORIGINS["cn"])
    return _identity_once(access_token, origin, timeout=timeout)


def _resolve_target(reauth_account_id: str | None) -> dict | None:
    """按账号 ID 在本地库中定位待重新授权的 MiniMax 账号。"""
    if not reauth_account_id:
        return None
    from . import store
    conn = store.connect()
    try:
        rows = store.imported_accounts(conn, PLATFORM)
    finally:
        conn.close()
    aid = str(reauth_account_id)
    for row in rows:
        vals = {str(row.get("account_id") or ""), str(row.get("dedupe_key") or ""), str(row.get("uid") or "")}
        if aid in vals and aid:
            return row
    return None


def _session_response(session: dict, *, now: float | None = None,
                      expires_in: int | None = None) -> dict:
    """构造与 ``start_login`` 一致的授权会话响应，供发起与恢复共用。"""
    cur = time.time() if now is None else float(now)
    remaining = int(expires_in) if expires_in is not None else max(
        1, int(float(session.get("expires_at") or 0) - cur))
    url = str(session.get("verification_uri_complete") or session.get("verification_uri") or "")
    return {
        "ok": True,
        "login_id": str(session.get("id") or ""),
        "platform": PLATFORM,
        "provider": "minimax",
        "user_code": str(session.get("user_code") or ""),
        "verification_uri": str(session.get("verification_uri") or ""),
        "verification_uri_complete": str(session.get("verification_uri_complete") or ""),
        "url": url,
        "expires_in": remaining,
        "interval_seconds": int(session.get("interval") or 5),
        "reauth": bool(session.get("reauth")),
    }


def peek_pending_login(reauth_account_id: str | None = None,
                       mode: str | None = None) -> dict | None:
    """返回仍在有效期内的挂起授权会话（对齐 Cockpit ``peek_pending_login``）。

    可选过滤：``mode="add"`` 只看新增授权；``mode="reauth"`` 只看重新授权，
    并可用 ``reauth_account_id`` 限定目标账号，避免不同流程误接续。
    """
    now = time.time()
    want = str(reauth_account_id or "").strip()
    mode_l = str(mode or "").strip().lower()
    with _LOCK:
        _cleanup_locked(now)
        best = None
        for sess in _SESSIONS.values():
            if sess.get("result"):
                continue
            if now >= float(sess.get("expires_at") or 0):
                continue
            reauth = sess.get("reauth") or None
            if mode_l == "add" and reauth:
                continue
            if mode_l == "reauth":
                if not reauth:
                    continue
                keys = {str(reauth.get(k) or "") for k in
                        ("requested_id", "account_id", "dedupe_key", "uid") if reauth.get(k)}
                if want and want not in keys:
                    continue
            elif want and (not reauth or want not in {
                str(reauth.get(k) or "") for k in
                ("requested_id", "account_id", "dedupe_key", "uid") if reauth.get(k)
            }):
                continue
            if best is None or float(sess.get("created_at") or 0) > float(best.get("created_at") or 0):
                best = sess
        if not best:
            return None
        return _session_response(best, now=now)


def start_login(reauth_account_id: str | None = None, region: str | None = None) -> dict:
    """发起 MiniMax 设备码授权；返回 user_code / verification_uri 等供前端展示。"""
    target = _resolve_target(reauth_account_id)
    if reauth_account_id and not target:
        raise MMPollError("未找到要重新授权的 MiniMax 账号，请刷新后重试")
    if target:
        extra = target.get("extra") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        region = _region(extra.get("region") or region)
    else:
        region = _region(region)

    verifier = secrets.token_urlsafe(32)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    origin = ACCOUNT_ORIGINS[region]
    status, body = _post_form(f"{origin}/oauth2/device/code", {
        "client_id": CLIENT_ID,
        "scope": SCOPE,
        "audience": AUDIENCE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    if status != 200:
        desc = body.get("error_description") or body.get("error") or body.get("message") or f"HTTP {status}"
        raise MMPollError(f"发起 MiniMax 授权失败：{desc}")
    def _positive_float(value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        return number if number > 0 else 0.0

    def _ceil_seconds(value: float) -> int:
        return int(value) + (1 if value > int(value) else 0)

    device_code = str(body.get("device_code") or "").strip()
    user_code = str(body.get("user_code") or "").strip()
    verification_uri = str(body.get("verification_uri") or body.get("verification_url") or "").strip()
    expired_in = _positive_float(body.get("expired_in"))
    polling_kind = "device" if device_code else ("user" if expired_in else "")
    if polling_kind == "user":
        verification_complete = str(body.get("verification_uri_complete") or verification_uri).strip()
    else:
        verification_complete = str(body.get("verification_uri_complete") or "").strip()
    if not polling_kind or not user_code or not (verification_uri or verification_complete):
        raise MMPollError("MiniMax 授权服务返回的数据不完整，请稍后重试")

    now = time.time()
    now_ms = int(now * 1000)
    expires_seconds = _positive_float(body.get("expires_in"))
    if not expires_seconds and expired_in:
        expires_seconds = ((expired_in - now_ms) / 1000.0
                           if expired_in >= 1_000_000_000_000 else expired_in)
    if expires_seconds <= 0:
        raise MMPollError("MiniMax 授权有效期无效或已过期")
    expires_in = max(1, _ceil_seconds(expires_seconds))
    interval_raw = _positive_float(body.get("interval")) or 5.0
    interval_seconds = interval_raw / 1000.0 if polling_kind == "user" else interval_raw
    interval = max(1, _ceil_seconds(interval_seconds))

    login_id = secrets.token_urlsafe(16)
    session = {
        "id": login_id,
        "provider": "minimax",
        "region": region,
        "account_origin": origin,
        "verifier": verifier,
        "polling_kind": polling_kind,
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": verification_uri,
        "verification_uri_complete": verification_complete,
        "interval": interval,
        "created_at": now,
        "expires_at": now + expires_in,
        "reauth": {
            "requested_id": str(reauth_account_id or ""),
            "account_id": str(target.get("account_id") or "") if target else "",
            "dedupe_key": str(target.get("dedupe_key") or "") if target else "",
            "uid": str(target.get("uid") or "") if target else "",
            "name": str(target.get("name") or "") if target else "",
        } if target else None,
        "result": None,
        "finished_at": 0.0,
        "sync_claimed": False,
        "poll_lock": threading.Lock(),
    }
    with _LOCK:
        _cleanup_locked(now)
        _SESSIONS[login_id] = session
    return _session_response(session, now=now, expires_in=expires_in)


def _cleanup_locked(now: float) -> None:
    for lid, sess in list(_SESSIONS.items()):
        if sess.get("result") and now - float(sess.get("finished_at") or now) > _SESSION_KEEP:
            _SESSIONS.pop(lid, None)
        elif now > float(sess.get("expires_at") or 0) + 120 and not sess.get("result"):
            _SESSIONS.pop(lid, None)


def cancel_login(login_id: str) -> dict:
    with _LOCK:
        sess = _SESSIONS.pop(str(login_id or ""), None)
    return {"ok": bool(sess), "cancelled": bool(sess)}


def _token_http_error(status: int, body: dict) -> tuple[str, str]:
    err = str(body.get("error") or "").strip().lower()
    desc = str(body.get("error_description") or body.get("message") or "").strip()
    if err in ("authorization_pending", "pending"):
        return "pending", ""
    if err in ("slow_down", "slowdown"):
        return "slow_down", ""
    if err in ("access_denied", "denied"):
        return "denied", desc or "你已拒绝 MiniMax 授权"
    if err in ("expired_token", "expired"):
        return "expired", desc or "授权码已过期，请重新发起授权"
    if err == "invalid_grant":
        return "invalid_grant", desc or "授权已失效，请重新发起授权"
    if err == "network_error":
        return "network", desc or "网络请求失败"
    if status in (400, 401):
        return "error", desc or f"授权校验失败（{err or status}）"
    return "error", desc or f"MiniMax 授权服务返回错误（HTTP {status}）"


def _poll_token_once(session: dict) -> tuple[str, dict]:
    origin = session["account_origin"]
    polling_kind = str(session.get("polling_kind") or "device")
    polling_field = "user_code" if polling_kind == "user" else "device_code"
    values = {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        polling_field: str(session.get("user_code") if polling_kind == "user"
                           else session.get("device_code") or ""),
        "client_id": CLIENT_ID,
        "code_verifier": session["verifier"],
    }
    status, body = _post_form(f"{origin}/oauth2/token", values)
    data = body
    if status == 200 and not data.get("access_token") and isinstance(data.get("data"), dict) and data["data"].get("access_token"):
        data = data["data"]
    if status == 200 and data.get("access_token"):
        return "token", data
    # 兼容 MiniMax 账号服务可能返回的 HTTP 200 + status 字段协议。
    st = str(body.get("status") or "").strip().lower()
    desc = str(body.get("error_description") or body.get("message") or body.get("msg") or "").strip()
    if st in ("pending", "authorization_pending"):
        return "pending", {}
    if st in ("slow_down", "slowdown"):
        return "slow_down", {}
    if st in ("denied", "access_denied"):
        return "denied", {"error": desc or "你已拒绝 MiniMax 授权", "status": status}
    if st in ("expired", "expired_token"):
        return "expired", {"error": desc or "授权已过期，请重新发起授权", "status": status}
    kind, msg = _token_http_error(status, body)
    if kind in ("pending", "slow_down", "denied", "expired", "invalid_grant", "network", "error"):
        return kind, {"error": msg, "status": status}
    return "error", {"error": msg, "status": status}


def _save_account(session: dict, token_body: dict) -> dict:
    """校验账号身份并写入本工具账号库；重新授权必须 UID 一致。"""
    from . import mm, store

    access_token = str(token_body.get("access_token") or "")
    if not access_token:
        raise MMPollError("MiniMax 未返回 access_token，请重新授权")
    region = _region(session.get("region"))
    identity = _identity(access_token, region)
    uid = _norm_identity(identity.get("uid"))
    nickname = str(identity.get("name") or "").strip()
    email = str(identity.get("email") or "").strip()
    email_n = _norm_email(email)
    name_n = _norm_identity(nickname)
    seed = uid or email_n or name_n
    if not seed:
        raise MMPollError("MiniMax 授权未返回可用的账号标识，无法保存")

    now_ts = int(time.time())
    try:
        expires_in = int(float(token_body.get("expires_in") or 0))
    except (TypeError, ValueError):
        expires_in = 0
    expires_at = now_ts + expires_in if expires_in > 0 else (_jwt_exp(access_token) or (now_ts + 3600))
    refresh_token = str(token_body.get("refresh_token") or "")
    refresh_expires_at = _jwt_exp(refresh_token)
    if not refresh_expires_at:
        try:
            re_in = int(float(token_body.get("refresh_expires_in") or 0))
            if re_in > 0:
                refresh_expires_at = now_ts + re_in
        except (TypeError, ValueError):
            pass
    token_type = str(token_body.get("token_type") or "Bearer")

    reauth = session.get("reauth") or None
    conn = store.connect()
    try:
        rows = store.imported_accounts(conn, PLATFORM)

        def _row_identity(r: dict) -> tuple[str, str, str]:
            return (_norm_identity(r.get("uid")),
                    _norm_email(r.get("email")),
                    _norm_identity(r.get("name")))

        def _matches_new_identity(r: dict) -> bool:
            r_uid, r_email, r_name = _row_identity(r)
            if uid and r_uid:
                return r_uid == uid
            if email_n and r_email:
                return r_email == email_n
            if not uid and not email_n and name_n and r_name:
                return r_name == name_n
            return False

        def _verify_reauth_target(r: dict) -> bool:
            r_uid, r_email, r_name = _row_identity(r)
            if r_uid and uid:
                return r_uid == uid
            if r_uid or uid:
                # 一侧缺少 UID 时只能靠双方都有的邮箱确认；UID 冲突时不能按其他字段兜底。
                return bool(r_email and email_n and r_email == email_n)
            if r_email or email_n:
                return bool(r_email and email_n and r_email == email_n)
            return bool(r_name and name_n and r_name == name_n)

        target = None
        if reauth:
            keys = {str(reauth.get("account_id") or ""),
                    str(reauth.get("dedupe_key") or ""),
                    str(reauth.get("uid") or "")} - {""}
            target = next((r for r in rows
                           if keys and {str(r.get("account_id") or ""),
                                        str(r.get("dedupe_key") or ""),
                                        str(r.get("uid") or "")} & keys), None)
            if not target:
                raise MMPollError("要重新授权的账号已不存在，请关闭后重试")
            if not _verify_reauth_target(target):
                raise MMPollError("无法确认授权账号与目标账号一致，请使用原 MiniMax 账号完成重新授权")
        else:
            target = next((r for r in rows if _matches_new_identity(r)), None)

        if target:
            extra = target.get("extra") or {}
            if isinstance(extra, str):
                try:
                    extra = json.loads(extra or "{}")
                except ValueError:
                    extra = {}
            if not isinstance(extra, dict):
                extra = {}
            # 本次身份缺 UID 时沿用目标账号已有 UID，不能清空既有身份。
            uid = uid or _norm_identity(target.get("uid"))
            email = email or str(target.get("email") or "").strip()
            dedupe_key = str(target.get("dedupe_key") or seed)
            account_id = str(target.get("account_id") or f"minimax_code_{hashlib.md5(seed.encode()).hexdigest()}")
            name = nickname or str(target.get("name") or "") or email or uid or seed
            email = email or str(target.get("email") or "")
            added = False
        else:
            extra = {}
            dedupe_key = seed
            account_id = f"minimax_code_{hashlib.md5(seed.encode()).hexdigest()}"
            name = nickname or email or uid or seed
            added = True

        if target:
            if not refresh_token:
                refresh_token = str(target.get("refresh_token") or "")
                if not refresh_expires_at:
                    refresh_expires_at = int(target.get("refresh_expires_at") or 0)
            elif not refresh_expires_at:
                # 新 refresh_token 是不透明字符串且响应无 refresh_expires_in 时沿用旧账号的过期时间
                refresh_expires_at = int(target.get("refresh_expires_at") or 0)
        extra = dict(extra)
        extra.update({
            "region": region,
            "source": "oauth",
            "oauth_authorized_at": now_ts,
        })
        item = {
            "dedupe_key": dedupe_key,
            "account_id": account_id,
            "uid": uid,
            "name": name,
            "email": email,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": token_type,
            "extra": extra,
            "expires_at": expires_at,
            "refresh_expires_at": refresh_expires_at,
        }
        store.save_imported_account(conn, PLATFORM, item)
    finally:
        conn.close()
    mm.clear_cache()
    try:
        mm.touch_last_used({"account_id": account_id, "dedupe_key": dedupe_key,
                            "uid": uid})
    except Exception:
        pass
    snapshot_warning = ""
    try:
        # 对齐 Cockpit complete_login：保存后立即执行一次账号刷新（资料、额度、
        # 临期/被拒时轮换凭据），而不是只拉取额度快照。
        refresh = mm.refresh_account(account_id)
        if isinstance(refresh, dict):
            snapshot_warning = str(refresh.get("warning") or refresh.get("error") or "")
    except Exception as exc:
        snapshot_warning = str(exc)
    return {
        "account_id": account_id,
        "uid": uid,
        "name": name,
        "email": email,
        "added": added,
        "expires_at": expires_at,
        "has_refresh_token": bool(refresh_token),
        "warning": snapshot_warning,
    }


def _finish_session(login_id: str, session: dict, result: dict) -> dict:
    with _LOCK:
        cur = _SESSIONS.get(login_id)
        if cur is not session:
            # 已被取消；不要写结果
            return {"ok": False, "status": "expired", "error": "授权已取消，请重新发起授权"}
        if session.get("result"):
            # 已完成的结果不能被后到的失败覆盖
            return dict(session["result"])
        session["result"] = result
        session["finished_at"] = time.time()
        session["sync_claimed"] = False
    return result


def claim_sync(login_id: str) -> bool:
    """首次 done 结果只允许触发一次全量同步，重复轮询直接返回缓存结果。"""
    with _LOCK:
        sess = _SESSIONS.get(str(login_id or ""))
        if not sess:
            return False
        res = sess.get("result") or {}
        if res.get("status") != "done" or sess.get("sync_claimed"):
            return False
        sess["sync_claimed"] = True
        return True


def release_sync(login_id: str) -> None:
    """首次全量同步失败时释放占位，允许后续 done 轮询重新同步。"""
    with _LOCK:
        sess = _SESSIONS.get(str(login_id or ""))
        if sess and (sess.get("result") or {}).get("status") == "done":
            sess["sync_claimed"] = False


def poll_login(login_id: str) -> dict:
    """前端轮询：每次最多向 MiniMax 换取一次 token。"""
    lid = str(login_id or "")
    with _LOCK:
        _cleanup_locked(time.time())
        sess = _SESSIONS.get(lid)
        if not sess:
            return {"ok": False, "status": "expired", "error": "授权会话不存在或已过期，请重新发起授权"}
        lock = sess.get("poll_lock")
        if lock is None:
            lock = threading.Lock()
            sess["poll_lock"] = lock
    # 同一授权会话的轮询串行化：避免并发 poll 时后到的 invalid_grant 覆盖已成功结果。
    with lock:
        with _LOCK:
            if _SESSIONS.get(lid) is not sess:
                return {"ok": False, "status": "expired", "error": "授权已取消，请重新发起授权"}
            if sess.get("result"):
                return dict(sess["result"])
            if time.time() > float(sess.get("expires_at") or 0):
                res = {"ok": False, "status": "expired", "error": "授权码已过期，请重新发起授权"}
                sess["result"] = res
                sess["finished_at"] = time.time()
                return dict(res)

        kind, data = _poll_token_once(sess)
        if kind == "pending":
            return {"ok": True, "status": "pending"}
        if kind == "slow_down":
            with _LOCK:
                if _SESSIONS.get(lid) is sess:
                    sess["interval"] = int(sess.get("interval") or 3) + 5
            return {"ok": True, "status": "pending", "interval_seconds": sess.get("interval", 5)}
        if kind == "denied":
            res = {"ok": False, "status": "error", "error": data.get("error") or "你已拒绝 MiniMax 授权"}
            return _finish_session(lid, sess, res)
        if kind in ("expired", "invalid_grant"):
            res = {"ok": False, "status": "expired", "error": data.get("error") or "授权已过期，请重新发起授权"}
            return _finish_session(lid, sess, res)
        if kind == "network":
            # 网络瞬时错误不清掉会话，让前端下一轮继续尝试。
            return {"ok": True, "status": "pending", "warning": data.get("error") or "网络请求失败"}
        if kind == "error":
            res = {"ok": False, "status": "error", "error": data.get("error") or "MiniMax 授权失败，请重试"}
            return _finish_session(lid, sess, res)

        try:
            saved = _save_account(sess, data)
        except MMPollError as exc:
            res = {"ok": False, "status": "error", "error": str(exc)}
            return _finish_session(lid, sess, res)
        except Exception as exc:
            res = {"ok": False, "status": "error", "error": f"保存 MiniMax 授权失败：{exc}"}
            return _finish_session(lid, sess, res)

        res = {"ok": True, "status": "done", "platform": PLATFORM, **saved}
        return _finish_session(lid, sess, res)


def _pre_wait_for_client_refresh(acc: dict,
                                 seconds: float | None = None) -> None:
    """在获取全局续期锁之前，若官方客户端正持有 auth.lock 续期，短暂等待其落盘新凭据。

    只读等待不持有 ``mm._TOKEN_LOCK``，避免阻塞其它 MiniMax 账号的续期；真正的采纳与
    判定仍在锁内完成（锁内会重新读取客户端候选记录）。
    """
    try:
        from . import mm_switch
        if not mm_switch.shared_client_records(acc):
            return
        if not mm_switch.client_refresh_in_progress(acc):
            return
    except Exception:
        return
    from . import mm
    if seconds is None:
        seconds = _CLIENT_REFRESH_WAIT_SECONDS
    deadline = time.time() + max(0.0, seconds)
    original_access = str(acc.get("access_token") or "")
    original_refresh = str(acc.get("refresh_token") or "")
    while True:
        try:
            try:
                candidates = mm_switch.candidate_local_accounts(acc)
            except TypeError:
                # 兼容只接受 force 参数的 read_local_accounts 替身。
                candidates = mm.read_local_accounts(force=True)
            for cand in candidates:
                if not _local_record_matches_account(acc, cand):
                    continue
                la = str(cand.get("access_token") or "")
                lr = str(cand.get("refresh_token") or "")
                if (la and la != original_access) or (lr and lr != original_refresh):
                    return
        except Exception:
            pass
        if time.time() >= deadline:
            return
        time.sleep(0.25)


def refresh_account(acc: dict) -> dict:
    """用保存的 refresh_token 刷新账号凭据，并回写本工具账号库。"""
    from . import mm, store

    rt = str(acc.get("refresh_token") or "")
    _pre_wait_for_client_refresh(acc)
    region = _region(acc.get("region"))
    origin = ACCOUNT_ORIGINS[region]
    lock = getattr(mm, "_TOKEN_LOCK", None)
    ctx = lock if lock is not None else _LOCK
    with ctx:
        # 在锁内重新读取最新行：避免多个线程同时用同一个可轮换 refresh_token 刷新。
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, PLATFORM)
        finally:
            conn.close()
        keys = {k for k in (str(acc.get("account_id") or ""), str(acc.get("dedupe_key") or ""),
                            str(acc.get("uid") or "")) if k}
        row = next((r for r in rows
                    if keys and {str(r.get("account_id") or ""), str(r.get("dedupe_key") or ""),
                                 str(r.get("uid") or "")} & keys), None)
        if row:
            row_access = str(row.get("access_token") or "")
            row_refresh = str(row.get("refresh_token") or "")
            latest_exp = int(row.get("expires_at") or 0)
            latest_rexp = int(row.get("refresh_expires_at") or 0)
            token_changed = (
                row_access != str(acc.get("access_token") or "")
                or row_refresh != str(acc.get("refresh_token") or "")
            )
            expiry_newer = (
                latest_exp > int(acc.get("expires_at") or 0)
                or latest_rexp > int(acc.get("refresh_expires_at") or 0)
            )
            changed = token_changed or expiry_newer
            if row_access and changed and (latest_exp == 0 or latest_exp > time.time() + 30):
                acc.update({
                    "access_token": row_access,
                    "refresh_token": row_refresh,
                    "token_type": str(row.get("token_type") or "Bearer"),
                    "expires_at": latest_exp,
                    "refresh_expires_at": latest_rexp,
                })
                mm.clear_cache()
                return {"ok": True, "refreshed": True, "auth": False, "from_peer": True}
        if row:
            rt = str(row.get("refresh_token") or rt)
            acc["refresh_token"] = rt
            acc["dedupe_key"] = str(row.get("dedupe_key") or acc.get("dedupe_key") or "")
            acc["account_id"] = str(row.get("account_id") or acc.get("account_id") or "")
        # 本机 MiniMax Code 客户端与账号库可能共享同一份授权：客户端续期会轮换 refresh token，
        # 客户端先续期时先采纳它的新凭据（不论账号来源是本地导入、OAuth 还是切号写入），避免拿
        # 已作废的 refresh token 去刷新导致 invalid_grant。
        persist_error = ""

        def _adopt_local(local_acc: dict | None) -> bool:
            nonlocal persist_error
            if not local_acc:
                return False
            la = str(local_acc.get("access_token") or "")
            lrt = str(local_acc.get("refresh_token") or "")
            le = int(local_acc.get("expires_at") or 0)
            cur_exp = int(acc.get("expires_at") or 0)
            cur_access = str(acc.get("access_token") or "")
            cur_refresh = str(acc.get("refresh_token") or "")
            now = int(time.time())
            changed_access = bool(la and la != cur_access)
            changed_refresh = bool(lrt and lrt != cur_refresh)
            if not (changed_access or changed_refresh):
                return False
            if le and le <= now + 30:
                return False
            newer_expiry = le > max(cur_exp, now + 30)
            rotated_same_expiry = (lrt and lrt != cur_refresh and le >= cur_exp and le > now + 30)
            if changed_access:
                if not (newer_expiry or rotated_same_expiry or not cur_access):
                    return False
            elif not (not cur_refresh or newer_expiry):
                return False
            token_type = str(local_acc.get("token_type") or "Bearer")
            conn = store.connect()
            try:
                saved = store.update_imported_token(
                    conn, PLATFORM,
                    {"access_token": la or cur_access,
                     "refresh_token": lrt or cur_refresh,
                     "token_type": token_type,
                     "expires_at": le or cur_exp,
                     "refresh_expires_at": int(local_acc.get("refresh_expires_at")
                                               or acc.get("refresh_expires_at") or 0),
                     "refreshed_at": now},
                    dedupe_key=acc.get("dedupe_key") or None,
                    account_id=acc.get("account_id") or None,
                )
            finally:
                conn.close()
            if not saved:
                persist_error = "采纳 MiniMax 客户端新凭据后写入账号库失败，请检查磁盘权限后重试"
                return False
            acc.update({
                "access_token": la or cur_access,
                "refresh_token": lrt or cur_refresh,
                "token_type": token_type,
                "expires_at": le or cur_exp,
            })
            mm.clear_cache()
            return True

        def _local_candidates() -> list[dict]:
            try:
                from . import mm_switch
                return mm_switch.candidate_local_accounts(acc)
            except TypeError:
                # 兼容只接受 force 参数的 read_local_accounts 替身。
                try:
                    return mm.read_local_accounts(force=True)
                except Exception:
                    return []
            except Exception:
                return []

        def _matches_acc(cand: dict) -> bool:
            if _local_record_matches_account(acc, cand):
                return True
            rec = cand.get("auth_raw")
            if not isinstance(rec, dict):
                return False
            try:
                cand_exp = int(cand.get("expires_at") or 0)
                cur_exp = int(acc.get("expires_at") or 0)
            except (TypeError, ValueError):
                return False
            if cand_exp <= max(cur_exp, int(time.time()) + 30):
                return False
            try:
                from . import mm_switch
                return bool(mm_switch._record_belongs_to_account(
                    acc, rec, str(cand.get("region") or "cn")))
            except Exception:
                return False

        def _find_local() -> dict | None:
            for cand in _local_candidates():
                if _matches_acc(cand):
                    return cand
            return None

        def _wait_for_client_refresh(seconds: float = _CLIENT_REFRESH_WAIT_SECONDS) -> dict | None:
            deadline = time.time() + max(0.0, seconds)
            original_access = str(acc.get("access_token") or "")
            original_refresh = str(acc.get("refresh_token") or "")
            while True:
                for cand in _local_candidates():
                    if not _matches_acc(cand):
                        continue
                    la = str(cand.get("access_token") or "")
                    lr = str(cand.get("refresh_token") or "")
                    if (la and la != original_access) or (lr and lr != original_refresh):
                        return cand
                if time.time() >= deadline:
                    return None
                time.sleep(0.25)

        if _adopt_local(_find_local()):
            return {"ok": True, "refreshed": True, "auth": False, "from_local": True}
        if persist_error:
            return {"ok": False, "refreshed": False, "auth": False, "error": persist_error}
        # 客户端正在运行且与本账号共享同一份凭据：续期交给客户端，避免并发轮换 refresh token。
        try:
            from . import mm_switch
            shared_with_client = bool(mm_switch.shared_client_records(acc))
            client_busy = bool(mm_switch.client_refresh_in_progress(acc))
        except Exception:
            shared_with_client, client_busy = False, False
        if shared_with_client and client_busy:
            # 官方客户端正在续期：短暂等待它落盘的新凭据并采纳，避免双方同时消费同一个 refresh token。
            if _adopt_local(_wait_for_client_refresh()):
                return {"ok": True, "refreshed": True, "auth": False, "from_local": True}
            if persist_error:
                return {"ok": False, "refreshed": False, "auth": False, "error": persist_error}
        if shared_with_client and mm.local_client_running():
            exp = int(acc.get("expires_at") or 0)
            if str(acc.get("access_token") or "") and (not exp or exp > time.time() + 30):
                return {"ok": True, "refreshed": False, "auth": False,
                        "warning": "MiniMax Code 客户端正在运行，已复用客户端登录态"}
            return {"ok": False, "refreshed": False, "auth": False,
                    "error": "检测到 MiniMax Code 客户端正在运行，请先退出客户端，避免并发轮换 refresh token"}
        if shared_with_client and client_busy:
            exp = int(acc.get("expires_at") or 0)
            if str(acc.get("access_token") or "") and (not exp or exp > time.time() + 30):
                return {"ok": True, "refreshed": False, "auth": False,
                        "warning": "MiniMax Code 客户端正在续期，已复用当前登录态"}
            return {"ok": False, "refreshed": False, "auth": False,
                    "error": "MiniMax Code 客户端正在续期登录态，请稍后重试"}
        if not rt:
            return {"ok": False, "refreshed": False, "auth": True, "error": "登录已过期，请点击重新授权"}

        # 官方客户端在续期期间持有 auth.lock 直到写入新凭据结束：轮换前先锁住仍持有同一份
        # 旧令牌的客户端命名空间，整个 HTTP 续期 + 回写期间不释放，避免双方并发消费同一个
        # refresh token；客户端此刻正续期（拿不到锁）时等待其落盘并采纳，或复用/提示。
        old_access = str(acc.get("access_token") or "")
        locked_paths: list[str] = []
        client_lock_dirs: list[str] = []
        lock_busy = False
        try:
            from . import mm_switch
            locked_paths = mm_switch.shared_client_paths(acc, old_access, rt)
            if locked_paths:
                acquired = mm_switch.acquire_client_locks(locked_paths, timeout=0.5)
                if acquired is None:
                    lock_busy = True
                else:
                    client_lock_dirs = acquired
        except Exception:
            locked_paths, client_lock_dirs = [], []
        if lock_busy:
            if _adopt_local(_wait_for_client_refresh()):
                return {"ok": True, "refreshed": True, "auth": False, "from_local": True}
            if persist_error:
                return {"ok": False, "refreshed": False, "auth": False, "error": persist_error}
            exp = int(acc.get("expires_at") or 0)
            if str(acc.get("access_token") or "") and (not exp or exp > time.time() + 30):
                return {"ok": True, "refreshed": False, "auth": False,
                        "warning": "MiniMax Code 客户端正在续期，已复用当前登录态"}
            return {"ok": False, "refreshed": False, "auth": False,
                    "error": "MiniMax Code 客户端正在续期登录态，请稍后重试"}

        try:
            # 拿到锁后复核客户端是否刚写入新凭据（例如上一轮官方续期刚提交）。
            if client_lock_dirs and _adopt_local(_find_local()):
                return {"ok": True, "refreshed": True, "auth": False, "from_local": True}
            if persist_error:
                return {"ok": False, "refreshed": False, "auth": False, "error": persist_error}
            status, body = _post_form(f"{origin}/oauth2/token", {
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": CLIENT_ID,
                "scope": SCOPE,
                "audience": AUDIENCE,
            })
            if status != 200 or not body.get("access_token"):
                err = str(body.get("error") or "").lower()
                desc = str(body.get("error_description") or body.get("message") or "")
                if status in (400, 401) or err in ("invalid_grant", "unauthorized", "access_denied", "expired", "invalid_token"):
                    return {"ok": False, "refreshed": False, "auth": True,
                            "error": "登录已过期，请点击重新授权", "detail": desc or err or f"HTTP {status}"}
                return {"ok": False, "refreshed": False, "auth": False,
                        "error": f"刷新 MiniMax 登录态失败：{desc or f'HTTP {status}'}"}

            now_ts = int(time.time())
            try:
                expires_in = int(float(body.get("expires_in") or 0))
            except (TypeError, ValueError):
                expires_in = 0
            access_token = str(body.get("access_token") or "")
            expires_at = now_ts + expires_in if expires_in > 0 else (_jwt_exp(access_token) or (now_ts + 3600))
            new_rt = str(body.get("refresh_token") or rt)
            refresh_expires_at = _jwt_exp(new_rt)
            if not refresh_expires_at:
                try:
                    re_in = int(float(body.get("refresh_expires_in") or 0))
                except (TypeError, ValueError):
                    re_in = 0
                if re_in > 0:
                    refresh_expires_at = now_ts + re_in
                else:
                    refresh_expires_at = int(acc.get("refresh_expires_at") or 0)
            token_type = str(body.get("token_type") or acc.get("token_type") or "Bearer")

            saved = False
            if acc.get("account_id") or acc.get("dedupe_key"):
                conn = store.connect()
                try:
                    saved = store.update_imported_token(
                        conn, PLATFORM,
                        {
                            "access_token": access_token,
                            "refresh_token": new_rt,
                            "token_type": token_type,
                            "expires_at": expires_at,
                            "refresh_expires_at": refresh_expires_at,
                            "refreshed_at": now_ts,
                        },
                        dedupe_key=acc.get("dedupe_key") or None,
                        account_id=acc.get("account_id") or None,
                    )
                finally:
                    conn.close()
            acc.update({
                "access_token": access_token,
                "refresh_token": new_rt,
                "token_type": token_type,
                "expires_at": expires_at,
                "refresh_expires_at": refresh_expires_at,
            })
            acc.pop("_refresh_failed", None)
            client_sync = {"ok": True, "updated": [], "errors": []}
            try:
                from . import mm_switch
                align_records: list[tuple[str, str]] = []
                try:
                    align_records = mm_switch.alignable_client_records(
                        acc, new_expires_ms=int(expires_at or 0) * 1000,
                        exclude_paths=set(locked_paths))
                except Exception:
                    align_records = []
                client_sync = mm_switch.push_refreshed_credentials(
                    acc, old_access=old_access, old_refresh=rt,
                    new_access=access_token, new_refresh=new_rt,
                    expires_at=expires_at, token_type=token_type,
                    held_locks=set(locked_paths), align_records=align_records)
            except Exception as exc:
                client_sync = {"ok": False, "updated": [], "errors": [str(exc)]}
            if (acc.get("account_id") or acc.get("dedupe_key")) and not saved:
                # 新令牌已经生效，即使账号库落盘失败也要尽量回写客户端，避免客户端继续
                # 持有刚被轮换掉的 refresh_token，但仍必须向调用方报告失败。
                mm.clear_cache()
                return {
                    "ok": False, "refreshed": True, "auth": False, "saved": False,
                    "expires_at": expires_at, "client_sync": client_sync,
                    "error": "MiniMax 登录凭据已续期，但写入账号库失败，请检查磁盘权限后重试",
                }
            mm.clear_cache()
            result = {"ok": True, "refreshed": True, "auth": False, "saved": saved,
                      "expires_at": expires_at, "client_sync": client_sync}
            sync_errors = [str(x) for x in (client_sync.get("errors") or []) if x]
            if sync_errors:
                result["warning"] = "已续期，但回写 MiniMax Code 客户端登录态失败：" + "；".join(sync_errors[:2])
            return result
        finally:
            if client_lock_dirs:
                try:
                    from . import mm_switch
                    mm_switch.release_client_locks(client_lock_dirs)
                except Exception:
                    pass


def _local_record_matches_account(account: dict, local: dict) -> bool:
    """本机客户端记录是否属于该账号：UID 相同，或持有相同 access/refresh 令牌（同一份授权）。"""
    a_uid = _norm_identity((account or {}).get("uid"))
    l_uid = _norm_identity((local or {}).get("uid"))
    if a_uid and l_uid and a_uid == l_uid:
        return True
    a_access = str((account or {}).get("access_token") or "")
    a_refresh = str((account or {}).get("refresh_token") or "")
    l_access = str((local or {}).get("access_token") or "")
    l_refresh = str((local or {}).get("refresh_token") or "")
    return bool((a_access and a_access == l_access) or (a_refresh and a_refresh == l_refresh))
