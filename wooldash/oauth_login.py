"""WorkBuddy 系列官方 OAuth 授权登录 / 重新授权。

不依赖 Cockpit：直接调用官方 auth/state -> 浏览器授权 -> auth/token 轮询，
拿到账号资料后把凭据写入本工具自己的 imported_accounts 覆盖层，
后续额度查询、签到和自动续期都由本工具独立完成。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

from . import cockpit, report, store, wb

OAUTH_PLATFORMS = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy")
_LOGIN_TTL = 600
_POLL_INTERVAL = 2

_FLOWS = {
    "workbuddy": {
        "flow": "workbuddy",
        "auth_base": "https://www.workbuddy.cn",
        "state_platform": "workbuddy",
        "login_origin": "https://www.workbuddy.cn",
        "login_host": "www.workbuddy.cn",
        "profile_host": "www.workbuddy.cn",
        "default_domain": "www.workbuddy.cn",
    },
    "workbuddy_ai": {
        "flow": "workbuddy_ai",
        "auth_base": "https://www.workbuddy.ai",
        "state_platform": "workbuddy-ai",
        "login_origin": "https://www.workbuddy.ai",
        "login_host": "www.workbuddy.ai",
        "profile_host": "www.workbuddy.ai",
        "default_domain": "www.workbuddy.ai",
    },
    "codebuddy_cn": {
        "flow": "codebuddy",
        "auth_base": "https://copilot.tencent.com",
        "state_platform": "ide",
        "login_origin": "https://www.codebuddy.cn",
        "login_host": "copilot.tencent.com",
        "profile_host": "copilot.tencent.com",
        "default_domain": "www.codebuddy.cn",
    },
    "codebuddy": {
        "flow": "codebuddy",
        "auth_base": "https://www.codebuddy.ai",
        "state_platform": "ide",
        "login_origin": "https://www.codebuddy.ai",
        "login_host": "www.codebuddy.ai",
        "profile_host": "www.codebuddy.ai",
        "default_domain": "www.codebuddy.ai",
    },
}

_PENDING: dict[str, dict] = {}
_LOCK = threading.RLock()


class OAuthError(Exception):
    pass


def supported(platform: str) -> bool:
    return platform in _FLOWS


def _no_auth_headers(flow: str, cfg: dict) -> dict:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": wb._UA,
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
        "Origin": cfg["login_origin"],
        "Referer": cfg["login_origin"] + "/",
    }
    if flow == "workbuddy":
        headers["X-Domain"] = "www.workbuddy.cn"
        headers["X-No-Tenant-Id"] = "true"
    elif flow == "workbuddy_ai":
        headers["X-Domain"] = cfg.get("default_domain") or cfg["profile_host"]
    return headers


def _request_json(method: str, url: str, headers: dict | None = None,
                  body: dict | None = None, timeout: int = 25):
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": wb._UA,
    }
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    status = 0
    raw = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=wb._ssl_ctx()) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", "replace") or "{}"
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read().decode("utf-8", "replace") or "{}"
        except Exception:
            raw = "{}"
    except Exception as exc:
        raise OAuthError(f"网络请求失败：{exc}")
    try:
        data_obj = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data_obj = {"_raw": raw[:200]}
    return status, data_obj


def _code(body: dict):
    if not isinstance(body, dict):
        return None
    for path in ((("code",)), ("response", "code"), ("response", "data", "code")):
        cur = body
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur is not None:
            try:
                return int(cur)
            except (TypeError, ValueError):
                return None
    return None


def _message(body: dict) -> str:
    if not isinstance(body, dict):
        return ""
    for key in ("message", "msg", "error_description", "error_msg", "error"):
        v = body.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _decorate_url(raw_url: str, flow: str, cfg: dict) -> str:
    try:
        parts = urllib.parse.urlsplit(raw_url)
        scheme = parts.scheme
        host = parts.netloc
        path = parts.path
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "loginSessionId"]
        if flow == "workbuddy" and scheme == "https" and host == "copilot.tencent.com" and path in ("/login", "/login/"):
            host = "www.workbuddy.cn"
        query.append(("loginSessionId", uuid.uuid4().hex))
        return urllib.parse.urlunsplit((scheme, host, path, urllib.parse.urlencode(query), parts.fragment))
    except Exception:
        return raw_url


def _norm_ts(value) -> int:
    return wb._norm_ts(value)


def _parse_token(data: dict, cfg: dict) -> dict:
    access = str(data.get("accessToken") or data.get("access_token") or "")
    if not access:
        raise OAuthError("授权响应缺少 accessToken")
    refresh = str(data.get("refreshToken") or data.get("refresh_token") or "")
    expires = _norm_ts(data.get("expiresAt") or data.get("expires_at"))
    if not expires:
        try:
            inc = int(data.get("expiresIn") or data.get("expires_in") or 0)
        except (TypeError, ValueError):
            inc = 0
        if inc > 0:
            expires = int(time.time()) + inc
    if not expires:
        expires = wb.transfer._jwt_exp(access) or 0
    refresh_expires = _norm_ts(data.get("refreshExpiresAt") or data.get("refresh_expires_at"))
    if not refresh_expires and refresh:
        refresh_expires = wb.transfer._jwt_exp(refresh) or 0
    if not refresh_expires:
        try:
            inc = int(data.get("refreshExpiresIn") or data.get("refresh_expires_in") or 0)
        except (TypeError, ValueError):
            inc = 0
        if inc > 0:
            refresh_expires = int(time.time()) + inc
    domain = str(data.get("domain") or "").strip()
    domain = wb._clean_host(domain)
    return {
        "access_token": access,
        "refresh_token": refresh or None,
        "token_type": str(data.get("tokenType") or data.get("token_type") or "Bearer"),
        "expires_at": expires,
        "refresh_expires_at": refresh_expires,
        "domain": domain or cfg["default_domain"],
        "raw_domain": domain,
        "raw": data,
    }


def _profile_request(cfg: dict, state: str, token: dict):
    flow = cfg["flow"]
    domain = token.get("raw_domain") or cfg["profile_host"]
    headers = {
        "Authorization": f"Bearer {token['access_token']}",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": wb._UA,
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
        "X-Domain": domain,
        "Origin": cfg["login_origin"],
        "Referer": cfg["login_origin"] + "/",
    }
    if flow == "workbuddy":
        url = f"https://{cfg['profile_host']}/v2/plugin/account"
        headers["X-No-Tenant-Id"] = "true"
    else:
        url = f"https://{cfg['profile_host']}/v2/plugin/login/account?state={urllib.parse.quote(state)}"
    status, body = _request_json("GET", url, headers, timeout=20)
    code = _code(body)
    if code == 12151:
        return None, "pending"
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, dict) and isinstance(data.get("account"), dict):
        data = data["account"]
    if status != 200 or code not in (0, 200) or not isinstance(data, dict) or not data:
        return None, f"获取账号资料失败（http={status} code={code}）：{_message(body) or '未知错误'}"
    return data, None


def _identity(profile: dict, target: dict | None) -> tuple[str, str, str]:
    uid = str(profile.get("uid") or profile.get("oneidAccountId") or profile.get("id") or "").strip()
    if not uid and target:
        uid = str(target.get("uid") or "").strip()
    nickname = str(profile.get("nickname") or profile.get("name") or profile.get("label") or "").strip()
    email = str(profile.get("email") or profile.get("phoneNumber") or profile.get("phone") or "").strip()
    name = nickname or email or uid or "账号"
    if target and target.get("name"):
        name = str(target.get("name"))
        email = str(target.get("email") or email)
    return uid, name, email


def _new_account_id(platform: str, uid: str, name: str) -> str:
    seed = (uid or name or uuid.uuid4().hex).strip().lower()
    return f"{platform}_{hashlib.md5(seed.encode('utf-8')).hexdigest()}"


def _profile_enterprise(profile: dict) -> tuple[str, str]:
    """从登录资料中读取企业/租户标识（兼容嵌套 account 字段）。"""
    if not isinstance(profile, dict):
        return "", ""
    candidates = [profile]
    if isinstance(profile.get("account"), dict):
        candidates.append(profile["account"])
    for obj in candidates:
        eid = str(obj.get("enterpriseId") or obj.get("enterprise_id") or "").strip()
        ename = str(obj.get("enterpriseName") or obj.get("enterprise_name") or "").strip()
        if eid or ename:
            return eid, ename
    return "", ""


def _save_overlay(conn, platform: str, *, uid: str, account_id: str, name: str, email: str,
                  token: dict, target: dict | None = None, mirror_of: str = "",
                  enterprise_id: str = "", enterprise_name: str = "") -> dict:
    extra = {
        "domain": token.get("domain") or "",
        "source": "oauth",
        "oauth_flow": _FLOWS.get(platform, {}).get("flow") or "",
        "oauth_at": datetime.now().isoformat(timespec="seconds"),
    }
    if enterprise_id:
        extra["enterprise_id"] = str(enterprise_id)
    if enterprise_name:
        extra["enterprise_name"] = str(enterprise_name)
    if target:
        extra["reauth_for"] = str(target.get("id") or "")
    if mirror_of:
        extra["mirror_of"] = mirror_of
    item = {
        "dedupe_key": uid,
        "account_id": account_id,
        "uid": uid,
        "name": name,
        "email": email,
        "access_token": token["access_token"],
        "refresh_token": token.get("refresh_token") or "",
        "token_type": token.get("token_type") or "Bearer",
        "expires_at": int(token.get("expires_at") or 0),
        "refresh_expires_at": int(token.get("refresh_expires_at") or 0),
        "extra": extra,
    }
    store.save_imported_account(conn, platform, item)
    wb.clear_cache()
    return item


def _update_checkin(conn, platform: str, account_id: str, acc: dict | None = None):
    try:
        if acc is None:
            acc = wb.find_account(platform, account_id, force=False)
        if not acc:
            return
        st = wb.status_for(platform, acc)
        wb.persist_status(conn, platform, {account_id: st}, datetime.now().date().isoformat())
    except Exception:
        pass


def _refresh_quota(conn, platform: str, account_id: str, acc: dict | None = None) -> dict:
    try:
        sq = cockpit.wb_resource_quota(platform, account_id, acc=acc)
    except Exception as exc:
        sq = {"status": "error", "error": f"额度查询失败：{exc}"}
    kind = cockpit.quota_status_kind(sq)
    if kind != "ok":
        msg = (sq or {}).get("error") or "额度查询失败"
        auth_bad = cockpit.is_auth_error(msg) or kind == "invalid"
        try:
            old_rows = {a["account_id"]: a for a in (store.load_accounts(conn).get(platform) or [])}
            oldq = dict((old_rows.get(account_id) or {}).get("quota") or {})
            oldq["status"] = "invalid" if auth_bad else "error"
            oldq["error"] = msg
            oldq["checked_at"] = int(time.time())
            store.update_account_quota(conn, platform, account_id, oldq)
        except Exception:
            pass
        return {"ok": False, "error": msg}
    store.update_account_quota(conn, platform, account_id, sq)
    _update_checkin(conn, platform, account_id, acc=acc)
    return {"ok": True, "remaining": sq.get("remaining"), "total": sq.get("total"),
            "next_expiry": sq.get("next_expiry"), "status": sq.get("status")}


def _account_is_invalid(conn, platform: str, acc: dict) -> bool:
    aid = str(acc.get("id") or "")
    try:
        rows = {a["account_id"]: a for a in (store.load_accounts(conn).get(platform) or [])}
        q = ((rows.get(aid) or {}).get("quota") or {})
        if cockpit.quota_status_kind(q) == "invalid":
            return True
    except Exception:
        pass
    st = str(acc.get("cockpit_status") or "").lower()
    err = str(acc.get("quota_error") or "")
    if st in ("expired", "logged_out") or st in cockpit.QUOTA_INVALID_STATUSES or cockpit.is_auth_error(err):
        return True
    exp = int(acc.get("expires_at") or 0)
    return bool(exp and exp <= time.time() + 60)


def _mirror_accounts(conn, base_platform: str, uid: str, token: dict,
                     enterprise_id: str = "", enterprise_name: str = "") -> list[dict]:
    """同一个 UID 在 WorkBuddy 与 WorkBuddy Code 各有一份账号时，授权后尝试一并恢复。"""
    if not uid:
        return []
    out = []
    for plat in wb.SUPPORTED:
        if plat == base_platform:
            continue
        try:
            accs = wb.read_accounts(plat, force=False)
        except Exception:
            continue
        def _same_account(a: dict) -> bool:
            if str(a.get("uid") or "") != uid:
                return False
            a_ent = str(a.get("enterprise_id") or "").strip()
            return not (enterprise_id and a_ent and a_ent != enterprise_id)
        acc = next((a for a in accs if _same_account(a)), None)
        if not acc or not acc.get("id"):
            continue
        if not _account_is_invalid(conn, plat, acc):
            continue
        mirror_ent = str(acc.get("enterprise_id") or enterprise_id or "").strip()
        mirror_ent_name = str(acc.get("enterprise_name") or enterprise_name or "").strip()
        temp = dict(acc)
        temp.update({
            "access_token": token["access_token"],
            "refresh_token": token.get("refresh_token"),
            "expires_at": token.get("expires_at") or 0,
            "refresh_expires_at": token.get("refresh_expires_at") or 0,
            "token_type": token.get("token_type") or "Bearer",
            "domain": token.get("domain") or acc.get("domain") or "",
            "enterprise_id": mirror_ent,
            "source": "oauth",
        })
        try:
            # 只用原始请求验证，不触发自动刷新，避免误轮换刚拿到的 refresh_token
            code, body = wb._raw_post(temp, plat, "/v2/billing/meter/get-user-resource", timeout=25)
            try:
                acode = int((body or {}).get("code", -1)) if isinstance(body, dict) else -1
            except (TypeError, ValueError):
                acode = -1
            recs = cockpit._wb_extract_resource_records(body) if code == 200 and acode == 0 else None
            if not isinstance(recs, list):
                continue
        except Exception:
            continue
        _save_overlay(conn, plat, uid=uid, account_id=str(acc["id"]),
                      name=str(acc.get("name") or acc["id"]),
                      email=str(acc.get("email") or ""),
                      token=token, mirror_of=base_platform,
                      enterprise_id=mirror_ent, enterprise_name=mirror_ent_name)
        try:
            report.sync_platform(conn, plat, with_quota=False)
        except Exception:
            pass
        try:
            sq = cockpit.summarize_quota(plat, cockpit._wb_resource_wrap(plat, temp, recs))
            store.update_account_quota(conn, plat, str(acc["id"]), sq)
            _update_checkin(conn, plat, str(acc["id"]), acc=temp)
            out.append({"platform": plat, "account_id": str(acc["id"]),
                        "remaining": sq.get("remaining"), "total": sq.get("total")})
        except Exception:
            out.append({"platform": plat, "account_id": str(acc["id"])})
    if out:
        wb.clear_cache()
    return out


def _finish_login(p: dict, profile: dict, token: dict) -> dict:
    platform = p["platform"]
    target = p.get("target") or None
    uid, name, email = _identity(profile, target)
    enterprise_id, enterprise_name = _profile_enterprise(profile)
    if target:
        t_uid = str(target.get("uid") or "").strip()
        if t_uid and uid and t_uid != uid:
            auth_label = f"{name}（{uid[-6:]}）" if uid else name
            target_label = f"{target.get('name') or '目标账号'}（{t_uid[-6:]}）"
            return {"status": "error",
                    "error": f"授权账号与目标账号不一致（授权的是 {auth_label}，目标是 {target_label}）。请使用原账号重新授权。"}
        t_ent = str(target.get("enterprise_id") or "").strip()
        if t_ent and enterprise_id and t_ent != enterprise_id:
            return {"status": "error",
                    "error": "授权账号与目标账号所属企业不一致，请确认选择了同一企业/租户后重新授权。"}
        if not uid:
            uid = t_uid
        account_id = str(target["id"])
    else:
        existing = None
        try:
            for a in wb.read_accounts(platform, force=True):
                same_uid = uid and str(a.get("uid") or "") == uid
                same_name = not uid and a.get("name") == name
                if not (same_uid or same_name):
                    continue
                a_ent = str(a.get("enterprise_id") or "").strip()
                if enterprise_id and a_ent and a_ent != enterprise_id:
                    continue
                existing = a
                break
        except Exception:
            pass
        account_id = str((existing or {}).get("id") or _new_account_id(platform, uid, name))
        if existing and existing.get("name"):
            name = str(existing["name"])
            email = str(existing.get("email") or email)
        if not enterprise_id and existing:
            enterprise_id = str(existing.get("enterprise_id") or "").strip()
            enterprise_name = str(existing.get("enterprise_name") or "").strip()
    if not uid:
        uid = account_id

    conn = store.connect()
    try:
        _save_overlay(conn, platform, uid=uid, account_id=account_id, name=name, email=email,
                      token=token, target=target,
                      enterprise_id=enterprise_id, enterprise_name=enterprise_name)
        try:
            report.sync_platform(conn, platform, with_quota=False)
        except Exception:
            pass
        try:
            acc_now = wb.find_account(platform, account_id, force=False)
        except Exception:
            acc_now = None
        quota = _refresh_quota(conn, platform, account_id, acc=acc_now)
        mirrors = _mirror_accounts(conn, platform, uid, token,
                                   enterprise_id=enterprise_id, enterprise_name=enterprise_name)
    finally:
        conn.close()

    result = {
        "status": "done",
        "platform": platform,
        "account_id": account_id,
        "uid": uid,
        "name": name,
        "remaining": quota.get("remaining"),
        "total": quota.get("total"),
        "quota_ok": bool(quota.get("ok")),
        "warning": "" if quota.get("ok") else f"授权成功，但额度刷新失败：{quota.get('error') or '未知错误'}，可稍后点刷新重试",
        "mirrors": mirrors,
    }
    return result


def start_login(platform: str, reauth_account_id: str | None = None) -> dict:
    cfg = _FLOWS.get(platform)
    if not cfg:
        raise OAuthError("该平台暂不支持官方 OAuth 授权")
    target = None
    if reauth_account_id:
        target = wb.find_account(platform, str(reauth_account_id), force=True)
        if not target:
            raise OAuthError("未找到需要重新授权的账号，请先刷新账号列表")
        if not target.get("id"):
            raise OAuthError("目标账号缺少账号 ID")
    flow = cfg["flow"]
    url = f"{cfg['auth_base']}/v2/plugin/auth/state?platform={cfg['state_platform']}"
    status, body = _request_json("POST", url, _no_auth_headers(flow, cfg), {})
    code = _code(body)
    data = body.get("data") if isinstance(body, dict) else None
    if status != 200 or code not in (0, 200) or not isinstance(data, dict):
        raise OAuthError(f"发起授权失败（http={status} code={code}）：{_message(body) or '未知错误'}")
    state = str(data.get("state") or "").strip()
    if not state:
        raise OAuthError("授权响应缺少 state")
    auth_url = str(data.get("authUrl") or data.get("auth_url") or data.get("url") or "").strip()
    if not auth_url:
        auth_url = f"{cfg['login_origin']}/login?state={urllib.parse.quote(state)}"
    auth_url = _decorate_url(auth_url, flow, cfg)

    login_id = f"{'wb' if flow == 'workbuddy' else 'cb'}_{uuid.uuid4().hex}"
    pending = {
        "login_id": login_id,
        "platform": platform,
        "state": state,
        "auth_url": auth_url,
        "created_at": time.time(),
        "expires_at": time.time() + _LOGIN_TTL,
        "target": dict(target) if target else None,
        "lock": threading.Lock(),
        "token": None,
        "profile_errors": 0,
        "result": None,
        "error": None,
    }
    with _LOCK:
        now = time.time()
        for k in [k for k, v in _PENDING.items() if v.get("expires_at", 0) <= now]:
            _PENDING.pop(k, None)
        _PENDING[login_id] = pending
    return {
        "ok": True,
        "login_id": login_id,
        "url": auth_url,
        "verification_uri": auth_url,
        "expires_in": _LOGIN_TTL,
        "interval_seconds": _POLL_INTERVAL,
        "platform": platform,
        "reauth_account_id": str(target.get("id")) if target else "",
    }


def _token_headers(cfg: dict) -> dict:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": wb._UA,
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
    }
    if cfg["flow"] == "workbuddy":
        headers["X-No-Tenant-Id"] = "true"
    return headers


def poll_login(login_id: str) -> dict:
    login_id = str(login_id or "")
    with _LOCK:
        p = _PENDING.get(login_id)
    if not p:
        return {"status": "expired", "error": "授权会话不存在或已取消，请重新发起"}
    if time.time() > p["expires_at"]:
        with _LOCK:
            _PENDING.pop(login_id, None)
        return {"status": "expired", "error": "等待授权超时，请重新发起"}
    with p["lock"]:
        if p.get("result"):
            return dict(p["result"])
        if p.get("error"):
            return {"status": "error", "error": p["error"]}
        cfg = _FLOWS[p["platform"]]
        token = p.get("token")
        if not token:
            url = f"{cfg['auth_base']}/v2/plugin/auth/token?state={urllib.parse.quote(p['state'])}"
            try:
                status, body = _request_json("GET", url, _token_headers(cfg), timeout=20)
            except OAuthError:
                return {"status": "waiting"}
            code = _code(body)
            data = body.get("data") if isinstance(body, dict) else None
            access = ""
            if isinstance(data, dict):
                access = str(data.get("accessToken") or data.get("access_token") or "")
            if status != 200 or code not in (0, 200) or not access:
                # 11217 login ing... / 其它等待码
                return {"status": "waiting"}
            try:
                token = _parse_token(data, cfg)
            except OAuthError as exc:
                p["error"] = str(exc)
                return {"status": "error", "error": str(exc)}
            p["token"] = token

        try:
            profile, err = _profile_request(cfg, p["state"], token)
        except OAuthError as exc:
            profile, err = None, str(exc)
        if err == "pending":
            return {"status": "waiting"}
        if profile is None:
            p["profile_errors"] = int(p.get("profile_errors") or 0) + 1
            if p["profile_errors"] < 3:
                return {"status": "waiting"}
            msg = err or "获取账号资料失败"
            p["error"] = msg
            return {"status": "error", "error": msg}

        try:
            result = _finish_login(p, profile, token)
        except Exception as exc:
            result = {"status": "error", "error": f"保存授权结果失败：{exc}"}
        if result.get("status") == "done":
            p["result"] = result
        else:
            p["error"] = result.get("error") or "授权失败，请重试"
        return dict(result)


def cancel_login(login_id: str) -> dict:
    with _LOCK:
        p = _PENDING.pop(str(login_id or ""), None)
    return {"ok": True, "cancelled": bool(p)}
