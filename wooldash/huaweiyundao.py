"""华为云码道（CodeArts Agent）账号签到与额度（读取本机登录态 + 官方接口）。

接入方式与 WorkBuddy 类似：只读读取 CodeArts Agent 本机登录态，不修改客户端文件。
- 登录态位置：`~/Library/Application Support/CodeArts Agent/User/globalStorage/state.vscdb`
  - `secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}`：
    Electron safeStorage v10 加密的 HuaweiCloudSession（AK/SK + STS securitytoken +
    refresh_token + DPoP/PKCE 登录上下文），用 macOS 钥匙串口令解密；
  - `huaweicloud.codearts-snap` 里的 `userInfoKey.originData` 为明文备用凭据。
- 临时凭据过期时使用 refresh_token + DPoP（ES256）调用 STS `/v1/oauth2/tokens` 续期，
  续期结果只写回本工具自己的 `imported_accounts` 副本，不改写 CodeArts 文件。
- 额度：`GET /snap-manager/v1/statistics/plugin`（AK/SK 签名）。
- 每日福利/签到：`GET /v1/ops/delivery?channel=IDE` 读取活动列表，
  对可领取项 `POST /v1/ops/claim`，需要到账确认时再 `POST /v1/ops/confirm`。
  请求使用华为云 AK/SK `SDK-HMAC-SHA256` 签名，并带 `X-Security-Token`。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as html_mod
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler

from . import codearts_crypto as crypto, ospaths, sslctx
from .local_http import LoopbackHTTPServer

PLATFORM = "huaweiyundao"
BASE_HOST = "snap-access.cn-north-4.myhuaweicloud.com"
BASE_URL = f"https://{BASE_HOST}"
STS_TOKEN_URL = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
TZ = "Asia/Shanghai"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# macOS: ~/Library/Application Support；Windows: %APPDATA%；Linux: ~/.config
DEFAULT_STATE_DB = os.path.join(
    ospaths.app_support_base(), "CodeArts Agent", "User", "globalStorage", "state.vscdb"
)
STATE_DB = os.environ.get("CODEARTS_STATE_DB") or DEFAULT_STATE_DB
KEYCHAIN_SERVICE = "CodeArts Agent Safe Storage"
KEYCHAIN_ACCOUNTS = ("CodeArts Agent", "CodeArts Agent Key")
SESSION_SECRET_KEY = 'secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}'
SNAP_STATE_KEY = "huaweicloud.codearts-snap"
PORTAL_ORIGIN = "https://codearts.huaweicloud.com"
PORTAL_HOST = f"{PORTAL_ORIGIN}/portal"
WEB_CLIENT_ID = "codearts-agent"
WEB_PLUGIN_NAME = "snap_AIIDE"
WEB_PLUGIN_VERSION = "5.2.0"
WEB_LOGIN_TTL = 300.0
_WEB_LOGIN_LOCK = threading.Lock()
_WEB_LOGINS: dict[str, dict] = {}

DONE_STATUSES = ("CLAIMED", "CONFIRMED", "CONSUMED")
ELIGIBLE_STATUSES = ("", "ELIGIBLE", "CLAIMABLE", "AVAILABLE", "PENDING")

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TTL = 15.0
_ssl_ctx = sslctx.default_context
_KEYCHAIN_PW: str | None = None
_KEYCHAIN_TRIED = 0.0
_SIG_LOCK = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()
_LAST_REFRESH: dict[str, float] = {}
_KEYCHAIN_RETRY_SECONDS = 30.0


def _state_db_path() -> str:
    return os.environ.get("CODEARTS_STATE_DB") or DEFAULT_STATE_DB


# ---------- 读取 CodeArts Agent 本机登录态 ----------

def _read_state_rows() -> dict[str, str]:
    path = _state_db_path()
    if not os.path.isfile(path):
        return {}
    keys = (SESSION_SECRET_KEY, SNAP_STATE_KEY)

    def _query(db_path: str) -> dict[str, str]:
        from . import ospaths
        con = ospaths.sqlite_connect_ro(db_path, timeout=3)
        try:
            marks = ",".join("?" for _ in keys)
            rows = con.execute(f"SELECT key, value FROM ItemTable WHERE key IN ({marks})", keys).fetchall()
        finally:
            con.close()
        out: dict[str, str] = {}
        for k, v in rows:
            if isinstance(v, bytes):
                try:
                    v = v.decode("utf-8")
                except Exception:
                    continue
            out[str(k)] = str(v or "")
        return out

    try:
        return _query(path)
    except sqlite3.Error:
        # 客户端正在写入（WAL 只读打开失败）时，复制一份到临时目录再读
        tmp = tempfile.mkdtemp(prefix="codearts-state-")
        try:
            for suffix in ("", "-wal", "-shm"):
                src = path + suffix
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(tmp, "state.vscdb" + suffix))
            return _query(os.path.join(tmp, "state.vscdb"))
        except Exception:
            return {}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    except Exception:
        return {}


def _keychain_password() -> str:
    global _KEYCHAIN_PW, _KEYCHAIN_TRIED
    if sys.platform != "darwin":
        return ""  # Windows/Linux 没有 macOS Keychain（Windows 走 DPAPI）
    with _SIG_LOCK:
        if _KEYCHAIN_PW:
            return _KEYCHAIN_PW
        now = time.time()
        if _KEYCHAIN_TRIED and now - _KEYCHAIN_TRIED < _KEYCHAIN_RETRY_SECONDS:
            return ""
        _KEYCHAIN_TRIED = now
        for account in KEYCHAIN_ACCOUNTS:
            try:
                r = subprocess.run(
                    ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
                    capture_output=True, text=True, timeout=5,
                )
                pw = (r.stdout or "").strip()
                if r.returncode == 0 and pw:
                    _KEYCHAIN_PW = pw
                    break
            except Exception:
                continue
        return _KEYCHAIN_PW or ""


def _parse_exp(value) -> int:
    if value is None or value == "":
        return 0
    try:
        v = float(value)
        if v > 1e12:
            v /= 1000.0
        return int(v)
    except (TypeError, ValueError):
        pass
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _account_from_session(sess: dict, source: str = "local") -> dict | None:
    if not isinstance(sess, dict):
        return None
    acct = sess.get("account") if isinstance(sess.get("account"), dict) else {}
    aid = str(acct.get("id") or sess.get("userId") or sess.get("user_id") or sess.get("id") or "").strip()
    if not aid:
        return None
    name = str(acct.get("label") or sess.get("name") or sess.get("userName") or sess.get("user_name") or aid)
    ak = str(sess.get("accessKey") or sess.get("access_key") or sess.get("accessKeyId") or "")
    sk = str(sess.get("secretKey") or sess.get("secret_key") or sess.get("secretAccessKey") or "")
    tok = str(sess.get("securitytoken") or sess.get("securityToken") or sess.get("access_token") or "")
    refresh = str(sess.get("refresh_token") or "")
    exp = _parse_exp(sess.get("expires_at") if sess.get("expires_at") is not None else sess.get("expiresAt"))
    rexp = _parse_exp(sess.get("refresh_expires_at"))
    payload = crypto.jwt_payload(refresh)
    if not rexp and payload.get("exp"):
        rexp = _parse_exp(payload.get("exp"))
    client_id = str(sess.get("client_id") or payload.get("client_id") or "codearts-snap")
    lc = sess.get("loginContext") if isinstance(sess.get("loginContext"), dict) else {}
    return {
        "id": aid,
        "account_id": aid,
        "dedupe_key": aid,
        "name": name,
        "uid": aid,
        "email": "",
        "access_token": tok,
        "security_token": tok,
        "refresh_token": refresh,
        "token_type": "HuaweiCloud",
        "access_key": ak,
        "secret_key": sk,
        "expires_at": exp,
        "refresh_expires_at": rexp,
        "login_context": lc,
        "client_id": client_id,
        "domain_id": str(sess.get("domainId") or sess.get("domain_id") or ""),
        "source": source,
    }


def _windows_safe_storage_decrypt(blob: bytes) -> bytes:
    """Windows Electron safeStorage：v10 前缀 + DPAPI（CryptUnprotectData）。"""
    from . import winapi
    if not blob:
        raise ValueError("空密文")
    payload = blob[3:] if blob[:3] in (b"v10", b"v11") else blob
    plain = winapi.dpapi_unprotect(payload)
    if plain is None and payload is not blob:
        plain = winapi.dpapi_unprotect(blob)
    if plain is None:
        raise ValueError("DPAPI 解密失败")
    return plain


def read_local_account() -> dict | None:
    rows = _read_state_rows()
    if not rows:
        return None
    raw = rows.get(SESSION_SECRET_KEY)
    if raw:
        try:
            obj = json.loads(raw)
            buf = bytes(obj.get("data") or []) if isinstance(obj, dict) else bytes(obj or [])
            plain = b""
            if buf:
                if os.name == "nt":
                    plain = _windows_safe_storage_decrypt(buf)
                else:
                    pw = _keychain_password()
                    if pw:
                        plain = crypto.electron_safe_storage_decrypt(buf, [pw])
            if plain:
                sess = json.loads(plain.decode("utf-8"))
                acc = _account_from_session(sess, source="local")
                if acc and (acc.get("access_key") or acc.get("security_token")):
                    return acc
        except Exception:
            pass
    snap = rows.get(SNAP_STATE_KEY)
    if snap:
        try:
            data = json.loads(snap)
            ui = data.get("userInfoKey") if isinstance(data, dict) else None
            od = ui.get("originData") if isinstance(ui, dict) else None
            if isinstance(od, dict):
                sess = {
                    "account": {"id": od.get("id") or ui.get("id"), "label": od.get("name") or ui.get("name")},
                    "accessKey": od.get("accessKey"),
                    "secretKey": od.get("secretKey"),
                    "securityToken": od.get("securityToken"),
                    "expiresAt": od.get("expiresAt"),
                    "domainId": od.get("domainId"),
                }
                return _account_from_session(sess, source="local-fallback")
        except Exception:
            pass
    return None


def _imported(strict: bool = False) -> list[dict]:
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, PLATFORM)
        finally:
            conn.close()
    except Exception:
        if strict:
            raise
        return []
    out: list[dict] = []
    for r in rows:
        extra = r.get("extra") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        refresh = str(r.get("refresh_token") or "")
        tok = str(extra.get("security_token") or r.get("access_token") or "")
        if not tok and not refresh:
            continue
        payload = crypto.jwt_payload(refresh)
        rexp = int(r.get("refresh_expires_at") or 0) or _parse_exp(payload.get("exp"))
        out.append({
            "id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "account_id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "dedupe_key": str(r.get("dedupe_key") or r.get("account_id") or ""),
            "name": str(r.get("name") or r.get("uid") or r.get("account_id") or "码道账号"),
            "uid": str(r.get("uid") or r.get("account_id") or ""),
            "email": str(r.get("email") or ""),
            "access_token": tok,
            "security_token": tok,
            "refresh_token": refresh,
            "token_type": "HuaweiCloud",
            "access_key": str(extra.get("access_key") or ""),
            "secret_key": str(extra.get("secret_key") or ""),
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": rexp,
            "login_context": extra.get("login_context") if isinstance(extra.get("login_context"), dict) else {},
            "client_id": str(extra.get("client_id") or payload.get("client_id") or "codearts-snap"),
            "domain_id": str(extra.get("domain_id") or ""),
            "source": str(extra.get("source") or "imported"),
        })
    return out


def login_context_ready(lc) -> bool:
    """refresh_token 续期所需的完整登录上下文（DPoP 私钥 + PKCE code_verifier）。"""
    if not isinstance(lc, dict):
        return False
    dpop = lc.get("dpopKeyPair") if isinstance(lc.get("dpopKeyPair"), dict) else {}
    pkce = lc.get("pkcePair") if isinstance(lc.get("pkcePair"), dict) else {}
    priv = dpop.get("privateKeyJwk") if isinstance(dpop.get("privateKeyJwk"), dict) else {}
    verifier = str(pkce.get("codeVerifier") or "")
    return bool(priv and verifier)


def _acct_score(a: dict, now: float):
    exp = int(a.get("expires_at") or 0)
    token = bool(a.get("security_token") or a.get("access_token"))
    valid = token and (not exp or exp > now)
    rt = str(a.get("refresh_token") or "")
    lc_ok = login_context_ready(a.get("login_context"))
    rexp = int(a.get("refresh_expires_at") or 0)
    refresh_ok = bool(rt) and lc_ok and (not rexp or rexp > now)
    keys_ok = bool(a.get("access_key") and a.get("secret_key"))
    return (1 if valid else 0, 1 if token else 0,
            1 if refresh_ok else 0, 1 if lc_ok else 0, 1 if keys_ok else 0,
            int(exp or 0), rexp)


def _merge_pair(primary: dict, secondary: dict) -> dict:
    """以较优记录为主，用另一条补齐缺失字段（避免空字段覆盖完整凭据）。"""
    out = dict(primary)
    if not (out.get("security_token") or out.get("access_token")):
        # 临时凭据按 AK/SK/securitytoken/expires_at 整组补齐，避免 key 与 token 来自不同批次。
        for k in ("security_token", "access_token", "expires_at", "access_key", "secret_key"):
            if secondary.get(k) not in (None, ""):
                out[k] = secondary.get(k)
    for k in ("access_key", "secret_key"):
        if not out.get(k) and secondary.get(k):
            out[k] = secondary.get(k)

    out_lc_ok = login_context_ready(out.get("login_context"))
    sec_lc_ok = login_context_ready(secondary.get("login_context"))
    out_rt = str(out.get("refresh_token") or "")
    sec_rt = str(secondary.get("refresh_token") or "")
    # refresh_token 与它对应的 DPoP/PKCE 登录上下文必须成组使用，不能只换其中一半。
    if sec_rt and (not out_rt or (sec_lc_ok and not out_lc_ok)):
        out["refresh_token"] = sec_rt
        if int(secondary.get("refresh_expires_at") or 0):
            out["refresh_expires_at"] = int(secondary.get("refresh_expires_at") or 0)
        if sec_lc_ok:
            out["login_context"] = dict(secondary.get("login_context") or {})
            if secondary.get("client_id"):
                out["client_id"] = secondary.get("client_id")
    elif not out_lc_ok and sec_lc_ok and not out_rt:
        out["login_context"] = dict(secondary.get("login_context") or {})
        if secondary.get("client_id"):
            out["client_id"] = secondary.get("client_id")

    out_rt = str(out.get("refresh_token") or "")
    sec_rt = str(secondary.get("refresh_token") or "")
    if (sec_rt and out_rt and sec_rt == out_rt
            and int(secondary.get("refresh_expires_at") or 0) > int(out.get("refresh_expires_at") or 0)):
        out["refresh_expires_at"] = int(secondary.get("refresh_expires_at") or 0)
    if not out.get("client_id") and secondary.get("client_id"):
        out["client_id"] = secondary.get("client_id")
    if not out.get("domain_id") and secondary.get("domain_id"):
        out["domain_id"] = secondary.get("domain_id")
    if not out.get("name") and secondary.get("name"):
        out["name"] = secondary.get("name")
    if not out.get("email") and secondary.get("email"):
        out["email"] = secondary.get("email")
    return out


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    merged: dict[str, tuple[dict, bool]] = {}
    entries = [(True, a) for a in local] + [(False, a) for a in imported]
    for is_local, a in entries:
        key = str(a.get("id") or a.get("uid") or "")
        if not key or not (a.get("security_token") or a.get("refresh_token")):
            continue
        cur_entry = merged.get(key)
        if cur_entry is None:
            merged[key] = (dict(a), is_local)
            continue
        cur, cur_local = cur_entry
        sc_new, sc_cur = _acct_score(a, now), _acct_score(cur, now)
        # 分数相同时明确优先本地登录态；合并时只补齐缺失字段，不整条覆盖。
        if sc_new > sc_cur or (sc_new == sc_cur and is_local and not cur_local):
            primary, secondary, pref_local = a, cur, is_local
        else:
            primary, secondary, pref_local = cur, a, cur_local
        merged[key] = (_merge_pair(primary, secondary), pref_local)
    return [v[0] for v in merged.values()]


def clear_cache() -> None:
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(PLATFORM)
    except Exception:
        pass


def read_accounts(force: bool = False, strict: bool = False) -> list[dict]:
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit and not force and now - hit[0] < _TTL:
            return [dict(a) for a in hit[1]]
    local: list[dict] = []
    try:
        acc = read_local_account()
        if acc:
            local.append(acc)
    except Exception:
        if strict:
            raise
    imported = _imported(strict=strict)
    out = _merge_accounts(local, imported, now)
    with _LOCK:
        _CACHE[PLATFORM] = (now, [dict(a) for a in out])
    return out


def _update_cache(acc: dict) -> None:
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if not hit:
            return
        lst = hit[1]
        for i, a in enumerate(lst):
            if str(a.get("id")) == str(acc.get("id")):
                lst[i] = dict(acc)
                return
        lst.append(dict(acc))


def find_account(account_id: str, force: bool = True) -> dict | None:
    for acc in read_accounts(force=force):
        if acc["id"] == account_id:
            return acc
    return None


def _persist_account(acc: dict) -> None:
    try:
        from . import store
        conn = store.connect()
        try:
            store.save_imported_account(conn, PLATFORM, {
                "dedupe_key": str(acc.get("dedupe_key") or acc.get("id") or ""),
                "account_id": str(acc.get("id") or ""),
                "uid": str(acc.get("uid") or acc.get("id") or ""),
                "name": str(acc.get("name") or ""),
                "email": str(acc.get("email") or ""),
                "access_token": str(acc.get("security_token") or acc.get("access_token") or ""),
                "refresh_token": str(acc.get("refresh_token") or ""),
                "token_type": "HuaweiCloud",
                "extra": {
                    "access_key": str(acc.get("access_key") or ""),
                    "secret_key": str(acc.get("secret_key") or ""),
                    "security_token": str(acc.get("security_token") or ""),
                    "login_context": acc.get("login_context") or {},
                    "client_id": str(acc.get("client_id") or ""),
                    "domain_id": str(acc.get("domain_id") or ""),
                    "source": str(acc.get("source") or "local"),
                },
                "expires_at": int(acc.get("expires_at") or 0),
                "refresh_expires_at": int(acc.get("refresh_expires_at") or 0),
            })
        finally:
            conn.close()
    except Exception:
        pass


# ---------- 临时凭据续期（STS OAuth2 + DPoP） ----------

def _refresh_lock(key: str) -> threading.Lock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[key] = lock
        return lock


def _adopt_latest_credentials(acc: dict, now: float) -> bool:
    """拿到刷新锁后重新读取缓存/库里的最新凭据，避免重复使用已轮换的 refresh_token。"""
    aid = str(acc.get("id") or acc.get("account_id") or "")
    if not aid:
        return False
    cand = None
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit:
            for a in hit[1]:
                if str(a.get("id") or a.get("account_id") or "") == aid:
                    cand = dict(a)
                    break
    if cand is None:
        try:
            for a in _imported():
                if str(a.get("id") or a.get("account_id") or "") == aid:
                    cand = a
                    break
        except Exception:
            cand = None
    if not cand:
        return False
    changed = False
    cand_tok = str(cand.get("security_token") or cand.get("access_token") or "")
    acc_tok = str(acc.get("security_token") or acc.get("access_token") or "")
    cand_exp = int(cand.get("expires_at") or 0)
    acc_exp = int(acc.get("expires_at") or 0)
    cand_fresh = bool(cand_tok) and (not cand_exp or cand_exp > now + 120)
    acc_fresh = bool(acc_tok) and (not acc_exp or acc_exp > now + 120)
    if cand_tok and cand_tok != acc_tok and (cand_exp >= acc_exp or (cand_fresh and not acc_fresh)):
        for k in ("security_token", "access_token", "expires_at", "access_key", "secret_key"):
            if cand.get(k) not in (None, ""):
                acc[k] = cand.get(k)
        changed = True
    cand_rt = str(cand.get("refresh_token") or "")
    acc_rt = str(acc.get("refresh_token") or "")
    cand_rexp = int(cand.get("refresh_expires_at") or 0)
    acc_rexp = int(acc.get("refresh_expires_at") or 0)
    if (cand_rt and cand_rt != acc_rt and cand_rexp >= acc_rexp) or (
            not login_context_ready(acc.get("login_context"))
            and login_context_ready(cand.get("login_context"))):
        if cand_rt:
            acc["refresh_token"] = cand_rt
        acc["refresh_expires_at"] = cand_rexp
        acc["login_context"] = dict(cand.get("login_context") or {})
        if cand.get("client_id"):
            acc["client_id"] = cand.get("client_id")
        if cand.get("domain_id"):
            acc["domain_id"] = cand.get("domain_id")
        changed = True
    return changed


def _refresh_token(acc: dict, force: bool = False) -> dict:
    aid = str(acc.get("id") or acc.get("account_id") or "") or "default"
    with _refresh_lock(aid):
        now = time.time()
        old_tok = str(acc.get("security_token") or acc.get("access_token") or "")
        changed = _adopt_latest_credentials(acc, now)
        tok = str(acc.get("security_token") or acc.get("access_token") or "")
        exp = int(acc.get("expires_at") or 0)
        fresh = bool(tok) and (not exp or exp > now + 120)
        just_refreshed = now - float(_LAST_REFRESH.get(aid) or 0) < 30
        if fresh and (not force or (changed and tok != old_tok) or just_refreshed):
            return {"ok": True, "refreshed": False, "coalesced": True}
        rt = str(acc.get("refresh_token") or "")
        lc = acc.get("login_context") if isinstance(acc.get("login_context"), dict) else {}
        if not rt or not lc:
            return {"ok": False, "auth": True, "error": "华为云码道登录已过期，请打开 CodeArts Agent 重新登录"}
        dpop = lc.get("dpopKeyPair") if isinstance(lc.get("dpopKeyPair"), dict) else {}
        pkce = lc.get("pkcePair") if isinstance(lc.get("pkcePair"), dict) else {}
        verifier = str(pkce.get("codeVerifier") or "")
        priv_jwk = dpop.get("privateKeyJwk") if isinstance(dpop.get("privateKeyJwk"), dict) else {}
        pub_jwk = dpop.get("publicKeyJwk") if isinstance(dpop.get("publicKeyJwk"), dict) else {}
        if not verifier or not priv_jwk:
            return {"ok": False, "auth": True, "error": "华为云码道登录上下文不完整，请打开 CodeArts Agent 重新登录"}
        try:
            proof = crypto.make_dpop_proof(priv_jwk, pub_jwk, "POST", STS_TOKEN_URL)
        except Exception as exc:
            return {"ok": False, "auth": True, "error": f"生成续期签名失败：{exc}"}
        client_id = str(acc.get("client_id") or crypto.jwt_payload(rt).get("client_id") or "codearts-snap")
        form = urllib.parse.urlencode({
            "client_id": client_id,
            "code_verifier": verifier,
            "grant_type": "refresh_token",
            "refresh_token": rt,
        }).encode("utf-8")
        req = urllib.request.Request(
            STS_TOKEN_URL, data=form, method="POST",
            headers={"DPoP": proof, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25, context=_ssl_ctx()) as r:
                body = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
            except Exception:
                body = {}
            msg = str(body.get("error_msg") or body.get("error_description") or body.get("error") or f"HTTP {e.code}")
            auth = e.code in (400, 401, 403)
            return {"ok": False, "auth": auth, "code": e.code, "error": f"华为云码道凭据续期失败：{msg}"}
        except Exception as exc:
            return {"ok": False, "auth": False, "error": f"华为云码道凭据续期失败（网络）：{exc}"}
        creds = body.get("credentials") if isinstance(body, dict) else None
        if not isinstance(creds, dict):
            return {"ok": False, "auth": True, "error": "华为云码道凭据续期响应缺少 credentials"}
        ak = str(creds.get("access_key_id") or creds.get("accessKeyId") or creds.get("access") or "")
        sk = str(creds.get("secret_access_key") or creds.get("secretAccessKey") or creds.get("secret") or "")
        tok = str(creds.get("security_token") or creds.get("securityToken") or creds.get("securitytoken") or "")
        exp = _parse_exp(creds.get("expiration") or creds.get("expires_at") or creds.get("expiresAt"))
        new_rt = str(body.get("refresh_token") or rt)
        if not (ak and sk and tok):
            return {"ok": False, "auth": True, "error": "华为云码道凭据续期响应不完整"}
        acc["access_key"] = ak
        acc["secret_key"] = sk
        acc["security_token"] = tok
        acc["access_token"] = tok
        acc["expires_at"] = exp or acc.get("expires_at") or 0
        if new_rt != rt:
            acc["refresh_token"] = new_rt
            payload = crypto.jwt_payload(new_rt)
            if payload.get("exp"):
                acc["refresh_expires_at"] = _parse_exp(payload.get("exp"))
        _persist_account(acc)
        _update_cache(acc)
        with _REFRESH_LOCKS_GUARD:
            now_ts = time.time()
            for k in [k for k, ts in _LAST_REFRESH.items() if now_ts - float(ts or 0) > 3600]:
                _LAST_REFRESH.pop(k, None)
            _LAST_REFRESH[aid] = now_ts
        return {"ok": True, "refreshed": True}


def _ensure_token(acc: dict, force: bool = False) -> dict:
    now = time.time()
    exp = int(acc.get("expires_at") or 0)
    tok = str(acc.get("security_token") or acc.get("access_token") or "")
    fresh = bool(tok) and (not exp or exp > now + 120)
    if fresh and not force:
        return {"ok": True, "refreshed": False}
    rt = str(acc.get("refresh_token") or "")
    if rt:
        res = _refresh_token(acc, force=force)
        if res.get("ok"):
            return res
        still_valid = bool(tok) and (not exp or exp > now)
        if still_valid and not force:
            return {"ok": True, "refreshed": False, "warning": res.get("error")}
        is_auth = bool(res.get("auth"))
        if is_auth:
            err_msg = "华为云码道登录已过期，请打开 CodeArts Agent 重新登录"
        else:
            err_msg = res.get("error") or "刷新华为云码道登录态失败，请稍后重试"
        return {"ok": False, "auth": is_auth, "refreshed": False, "error": err_msg}
    if not tok or (exp and exp <= now):
        return {"ok": False, "auth": True, "refreshed": False,
                "error": "华为云码道登录已过期，请打开 CodeArts Agent 重新登录"}
    return {"ok": True, "refreshed": False}


# ---------- 华为云 AK/SK 请求签名 ----------

def _rfc3986(value: str) -> str:
    return urllib.parse.quote(str(value), safe="-_.~")


def _canonical_uri(path: str) -> str:
    # 与华为云 SDK 签名器一致：逐段编码，且结尾补 `/`
    path = path or "/"
    out = "/".join(_rfc3986(seg) for seg in path.split("/"))
    if not out.endswith("/"):
        out += "/"
    return out


def sign_request(method: str, host: str, path: str, query: dict | None, body: str,
                 access_key: str, secret_key: str, security_token: str,
                 extra_headers: dict | None = None) -> dict:
    method = method.upper()
    now = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    headers = {
        "content-type": "application/json",
        "host": host,
        "x-auth-token": "",
        "x-security-token": security_token or "",
        "x-sdk-date": now,
        "x-snap-traceid": uuid.uuid4().hex,
        "agent-type": "PromptCenter",
        "x-language": "zh-cn",
    }
    if extra_headers:
        headers.update({str(k).lower(): str(v) for k, v in extra_headers.items()})
    items = sorted((query or {}).items(), key=lambda kv: str(kv[0]))
    canon_query = "&".join(f"{_rfc3986(k)}={_rfc3986(v)}" for k, v in items if v is not None)
    signed_names = sorted(headers.keys())
    canon_headers = "".join(f"{k}:{str(headers[k]).strip()}\n" for k in signed_names)
    body_hash = hashlib.sha256((body or "").encode("utf-8")).hexdigest()
    canonical = "\n".join([method, _canonical_uri(path), canon_query,
                           canon_headers, ";".join(signed_names), body_hash])
    string_to_sign = "\n".join([
        "SDK-HMAC-SHA256", now,
        hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    ])
    signature = hmac.new(secret_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"SDK-HMAC-SHA256 Access={access_key}, "
        f"SignedHeaders={';'.join(signed_names)}, Signature={signature}"
    )
    return headers


def _send_raw(acc: dict, method: str, path: str, query: dict | None = None,
              body: dict | None = None, timeout: int = 20):
    body_str = json.dumps(body, ensure_ascii=False, separators=(",", ":")) if body is not None else ""
    headers = sign_request(
        method, BASE_HOST, path, query, body_str,
        str(acc.get("access_key") or ""), str(acc.get("secret_key") or ""),
        str(acc.get("security_token") or acc.get("access_token") or ""),
    )
    url = BASE_URL + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = body_str.encode("utf-8") if method.upper() != "GET" else None
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace") or "{}"
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"message": raw[:300]}
            return r.status, payload if isinstance(payload, dict) else {"data": payload}
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="replace") or "{}"
            payload = json.loads(raw)
        except Exception:
            payload = {}
        return e.code, payload if isinstance(payload, dict) else {}
    except Exception as exc:
        return 0, {"message": f"网络请求失败：{exc}"}


def _is_auth_message(message, code: int | None = None) -> bool:
    if code in (401, 403):
        return True
    s = str(message or "").lower()
    if any(k in s for k in (
        "decrypt token fail", "incorrect iam authentication", "apig.0301", "unauthorized",
        "forbidden", "token expired", "invalid token", "refresh code has expired",
        "invalid refresh token", "登录已过期", "登录已失效", "未登录", "重新登录",
    )):
        return True
    return bool(re.search(r"(?<!\d)(?:401|403)(?!\d)", s))


def _body_message(body: dict, code: int = 0) -> str:
    body = body or {}
    for k in ("error_msg", "message", "msg", "error_description", "error", "error_code"):
        v = body.get(k)
        if v:
            return str(v)
    return f"HTTP {code}" if code else "无响应"


def _req(acc: dict, method: str, path: str, query: dict | None = None,
         body: dict | None = None, timeout: int = 20):
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        msg = ens.get("error") or ("华为云码道登录已过期，请打开 CodeArts Agent 重新登录"
                                   if ens.get("auth") else "刷新华为云码道登录态失败，请稍后重试")
        return 401 if ens.get("auth") else 0, {"message": msg, "_auth": bool(ens.get("auth"))}
    code, payload = _send_raw(acc, method, path, query, body, timeout)
    if code == 401 and acc.get("refresh_token") and not ens.get("refreshed"):
        ens2 = _ensure_token(acc, force=True)
        if ens2.get("ok") and ens2.get("refreshed"):
            code, payload = _send_raw(acc, method, path, query, body, timeout)
    return code, payload


def _ops_ok(body: dict) -> bool:
    if not isinstance(body, dict):
        return False
    return body.get("code") in (0, "0")


# ---------- 活动福利（每日领取） ----------

def _upper(v) -> str:
    return str(v or "").strip().upper()


def _action_eligible(action: dict) -> bool:
    st = _upper(action.get("status"))
    return st in ELIGIBLE_STATUSES


def _item_done(item: dict) -> bool:
    if _upper(item.get("status")) in DONE_STATUSES:
        return True
    raw_actions = item.get("claimActions")
    if isinstance(raw_actions, list):
        actions = [a for a in raw_actions if isinstance(a, dict)]
        if actions:
            return all(_upper(a.get("status")) in DONE_STATUSES for a in actions)
    return False


_DAILY_KW_RE = re.compile(r"每日|日签|签到|daily|check.?in|sign.?in", re.I)
_ONE_SHOT_KW_RE = re.compile(r"首次|首登|首单|新人|新手|注册|邀请|一次性", re.I)


def _daily_items(items: list[dict]) -> list[dict]:
    login = [it for it in items if isinstance(it, dict) and _upper(it.get("type")) == "USER_LOGIN"]
    if login:
        return login
    valid = [it for it in items if isinstance(it, dict)]

    def _text(it: dict) -> str:
        return str(it.get("title") or "") + " " + str(it.get("description") or "")

    matched = [it for it in valid if _DAILY_KW_RE.search(_text(it)) and not _ONE_SHOT_KW_RE.search(_text(it))]
    if matched:
        return matched
    # 无明确每日关键词时不盲目选中所有 claimable，排除一次性活动（如首次登录/新人礼包）。
    return [it for it in valid if it.get("claimable") and not _ONE_SHOT_KW_RE.search(_text(it))]


def _parse_credit(*objs) -> float | int | None:
    keys = ("benefitAmount", "rewardAmount", "creditAmount", "credits", "credit", "points",
            "amount", "pendingTotalAmount", "value")
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        for k in keys:
            v = obj.get(k)
            if v is None or v == "" or isinstance(v, bool):
                continue
            try:
                num = float(v)
                if num > 0:
                    return int(num) if num.is_integer() else num
            except (TypeError, ValueError):
                pass
        for k in ("benefitText", "rewardText", "valueText", "title"):
            text = str(obj.get(k) or "")
            m = re.search(r"(\d+(?:\.\d+)?)\s*(?:积分|点|credits?)", text, re.I)
            if m:
                num = float(m.group(1))
                return int(num) if num.is_integer() else num
    return None


def _claim_entries(daily: list[dict]) -> list[dict]:
    out = []
    for it in daily:
        if _item_done(it):
            continue
        cid = it.get("campaignId") or it.get("campaign_id") or it.get("id")
        if not cid:
            continue
        actions = [a for a in (it.get("claimActions") or []) if isinstance(a, dict)] \
            if isinstance(it.get("claimActions"), list) else []
        added = False
        for a in actions:
            if _action_eligible(a):
                bid = a.get("benefitId") or a.get("benefit_id")
                if bid:
                    out.append({"campaignId": cid, "benefitId": bid, "item": it, "action": a,
                                "credit": _parse_credit(a, it)})
                    added = True
        # claimActions 非空但全部不可领/缺 benefitId 时，回退 item.claimable 整项领取。
        if not added and it.get("claimable"):
            out.append({"campaignId": cid, "benefitId": None, "item": it, "action": None,
                        "credit": _parse_credit(it)})
    return out


def _delivery(acc: dict, timeout: int = 20) -> dict:
    code, body = _req(acc, "GET", "/v1/ops/delivery", {"channel": "IDE"}, timeout=timeout)
    if code != 200 or not _ops_ok(body):
        msg = _body_message(body, code)
        auth = bool(body.get("_auth")) or _is_auth_message(msg, code)
        return {"ok": False, "auth": auth, "code": code, "message": msg}
    data = body.get("data")
    items = data.get("items") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not isinstance(items, list):
        items = []
    items = [it for it in items if isinstance(it, dict)]
    return {"ok": True, "items": items, "data": data if isinstance(data, dict) else {}}


def _welfare_state(acc: dict, timeout: int = 20) -> dict:
    d = _delivery(acc, timeout=timeout)
    if not d.get("ok"):
        return d
    items = d.get("items") or []
    daily = _daily_items(items)
    entries = _claim_entries(daily)
    done = bool(daily) and not entries and all(_item_done(it) for it in daily)
    credit = _parse_credit(*(daily or []))
    return {
        "ok": True,
        "active": bool(entries or done),
        "today_checked_in": done,
        "today_claimable": bool(entries),
        "today_credit": credit,
        "entries": entries,
        "daily_items": daily,
        "all_items": items,
    }


def status_for(acc: dict) -> dict:
    st = _welfare_state(acc)
    if not st.get("ok"):
        auth = bool(st.get("auth"))
        msg = st.get("message") or "查询华为云码道签到状态失败"
        return {"ok": False, "auth": auth, "code": st.get("code") or (401 if auth else 0), "message": msg}
    return {
        "ok": True,
        "active": st.get("active"),
        "today_checked_in": bool(st.get("today_checked_in")),
        "today_credit": st.get("today_credit"),
        "today_claimable": bool(st.get("today_claimable")),
        "items": len(st.get("all_items") or []),
    }


def _claim_welfare(acc: dict, campaign_id: str, benefit_id: str | None = None,
                   credit=None, title: str = "", timeout: int = 20) -> dict:
    idem = f"claim_{campaign_id}_{benefit_id or 'all'}_{int(time.time() * 1000)}"
    payload = {"campaignId": campaign_id, "idempotentKey": idem, "channel": "IDE"}
    if benefit_id:
        payload["benefitId"] = benefit_id
    code, resp = _req(acc, "POST", "/v1/ops/claim", body=payload, timeout=timeout)
    if code != 200 or not _ops_ok(resp):
        msg = _body_message(resp, code)
        if "已领" in msg or "already" in msg.lower():
            return {"ok": True, "status": "already_checked", "credit": credit, "message": msg}
        auth = bool(resp.get("_auth")) or _is_auth_message(msg, code)
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": code, "message": ("华为云码道登录已过期，请打开 CodeArts Agent 重新登录" if auth
                                          else f"领取失败（{code}）：{msg}")}
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    label = title or "每日福利"
    if data.get("campaignId") or data.get("benefitId"):
        cid = str(data.get("campaignId") or campaign_id)
        bid = data.get("benefitId") or benefit_id
        confirm = {"campaignId": cid}
        if bid:
            confirm["benefitId"] = bid
        c2, r2 = _req(acc, "POST", "/v1/ops/confirm", body=confirm, timeout=timeout)
        if c2 != 200 or not _ops_ok(r2):
            msg = _body_message(r2, c2)
            if "已" in msg and ("确认" in msg or "领取" in msg or "到账" in msg):
                return {"ok": True, "status": "success", "credit": credit, "message": msg}
            auth = bool(r2.get("_auth")) or _is_auth_message(msg, c2)
            return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth, "code": c2,
                    "message": f"领取后确认到账失败（{c2}）：{msg}"}
        tail = f" +{credit} 积分" if credit is not None else ""
        return {"ok": True, "status": "success", "credit": credit, "message": f"已领取「{label}」{tail}".strip()}
    st = _upper(data.get("status"))
    if st in DONE_STATUSES:
        tail = f" +{credit} 积分" if credit is not None else ""
        return {"ok": True, "status": "success", "credit": credit, "message": f"已领取「{label}」{tail}".strip()}
    msg = str(resp.get("message") or _body_message(data, code) or "领取失败")
    auth = _is_auth_message(msg, code)
    return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
            "code": code, "message": f"领取失败：{msg}"}


def checkin_account(platform: str, acc: dict) -> dict:
    """领取华为云码道每日福利（活动福利 → 每日领取）；已领取返回 already_checked。"""
    st = _welfare_state(acc)
    if not st.get("ok"):
        auth = bool(st.get("auth")) or _is_auth_message(st.get("message"), st.get("code"))
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": st.get("code"), "message": st.get("message") or "查询华为云码道福利失败"}
    if st.get("today_checked_in"):
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "today_credit": st.get("today_credit"), "credit": st.get("today_credit"),
                "message": "今日已领取"}
    entries = st.get("entries") or []
    if not entries:
        return {"ok": True, "status": "inactive", "active": False, "message": "当前暂无可领取的每日福利"}
    results = []
    for entry in entries:
        res = _claim_welfare(acc, entry["campaignId"], entry.get("benefitId"),
                             credit=entry.get("credit"),
                             title=str((entry.get("item") or {}).get("title") or "每日福利"))
        results.append(res)
        if not res.get("ok") or res.get("auth"):
            if res.get("auth") or res.get("status") == "invalid":
                return res
        time.sleep(0.15)
    ok_new = [r for r in results if r.get("ok") and r.get("status") == "success"]
    ok_already = [r for r in results if r.get("ok") and r.get("status") == "already_checked"]
    failed = [r for r in results if not r.get("ok")]
    if ok_new:
        credits = [r.get("credit") for r in ok_new if r.get("credit") is not None]
        credit = sum(credits) if credits else st.get("today_credit")
        msg = ok_new[0].get("message") or "领取成功"
        if len(ok_new) > 1:
            msg = f"已领取 {len(ok_new)} 项福利"
        if failed:
            return {"ok": False, "status": "failed", "partial": True, "active": True,
                    "today_checked_in": False, "credit": credit,
                    "message": f"{msg}；另有 {len(failed)} 项领取失败：{failed[0].get('message') or '未知错误'}"}
        return {"ok": True, "status": "success", "active": True, "today_checked_in": True,
                "credit": credit, "today_credit": credit, "message": msg}
    if failed:
        # 不能把「部分已领 + 部分失败」折叠成 already_checked 而掩盖失败项。
        first = failed[0]
        auth = bool(first.get("auth")) or first.get("status") == "invalid"
        prefix = "部分福利" if ok_already else "福利"
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "partial": bool(ok_already),
                "credit": st.get("today_credit") if ok_already else None,
                "message": f"{prefix}领取失败：{first.get('message') or '未知错误'}"}
    if ok_already and len(ok_already) == len(results):
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "today_credit": st.get("today_credit"), "credit": st.get("today_credit"),
                "message": "今日已领取"}
    return {"ok": False, "status": "failed", "message": "领取失败"}


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "status": "invalid", "auth": True, "message": "未找到该账号的登录凭据，请打开 CodeArts Agent 重新登录"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc["name"]
    return res


def refresh_status(platform: str) -> dict:
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "items": {}}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        states = dict(zip([a["id"] for a in accounts], ex.map(lambda a: status_for(a), accounts)))
    return {"ok": True, "items": states, "today": date.today().isoformat()}


def persist_status(conn, items: dict, today: str | None = None) -> None:
    """把签到状态和明确的登录失效状态写入本工具库；网络错误不误标失效。"""
    from . import ro_common
    ro_common.write_status(conn, PLATFORM, items, today,
                           already_msg="今日已领取",
                           inactive_msg="当前暂无可领取福利",
                           auth_default_msg="华为云码道登录已过期，请打开 CodeArts Agent 重新登录",
                           auth_check=lambda st: _is_auth_message(st.get("message"), st.get("code")))


# ---------- 额度 / 积分 ----------

def _ms_to_date(ms) -> str:
    try:
        v = float(ms or 0)
        if v > 1e12:
            v /= 1000.0
        if v <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(v))
    except Exception:
        return ""


def _metric_num(m: dict, key: str):
    if not isinstance(m, dict) or m.get(key) is None:
        return None
    try:
        return float(m.get(key))
    except (TypeError, ValueError):
        return None


def _metric_package(name: str, m: dict, reset_date: str = "", monthly: bool = False) -> dict | None:
    amount = _metric_num(m, "package_credit_amount")
    used = _metric_num(m, "package_credit_used")
    remain = _metric_num(m, "package_credit_remain")
    if remain is None and amount is not None and used is not None:
        remain = max(0.0, amount - used)
    if amount is None and used is None and remain is None:
        return None
    pkg = {
        "name": name,
        "remaining": round(max(0.0, remain), 2) if remain is not None else None,
        "total": round(max(0.0, amount), 2) if amount is not None else None,
        "monthly": bool(monthly),
        "expiringSoon": bool(_metric_num(m, "package_credit_expiring_amount")),
    }
    if reset_date:
        pkg["resetDate"] = reset_date
        pkg["expire_at"] = reset_date
    return pkg


def _plan_label(package: dict) -> str:
    """套餐标识：对齐码道官方套餐（体验版免费、个人标准/高级/旗舰版、企业专业版）。"""
    if not isinstance(package, dict):
        return ""
    cn = str(package.get("package_name_cn") or "").strip()
    en = str(package.get("package_name_en") or "").strip()
    spec = str(package.get("spec_code") or "").strip()
    low = " ".join((cn, en, spec)).lower()
    if any(k in low for k in ("体验", "试用", "trial", "free", "免费")):
        return "免费版"
    if cn and re.search(r"[\u4e00-\u9fff]", cn):
        return cn
    spec_low = spec.lower() + " " + en.lower()
    if any(k in spec_low for k in ("flagship", "ultimate")):
        return "旗舰版"
    if "advanced" in spec_low:
        return "高级版"
    if "standard" in spec_low:
        return "标准版"
    if "basic" in spec_low:
        return "基础版"
    if any(k in spec_low for k in ("professional", "individual.pro", ".pro", "enterprise")):
        return "专业版"
    return cn or en or "免费版"


def _quota_from_stats(body: dict) -> dict:
    root = body
    if isinstance(body.get("data"), dict) and not body.get("metrics"):
        root = body["data"]
    metrics = root.get("metrics") if isinstance(root.get("metrics"), list) else []
    package = root.get("package") if isinstance(root.get("package"), dict) else {}
    reset = str(root.get("end_date") or root.get("endDate") or package.get("end_date") or "")
    if reset and re.match(r"^\d{10,13}$", reset):
        reset = _ms_to_date(reset)
    by_name = {str(m.get("name")): m for m in metrics if isinstance(m, dict)}
    total_m = by_name.get("usageTotalPackageCredit")
    if not total_m:
        total_m = next((m for m in metrics if isinstance(m, dict) and m.get("package_credit_amount") is not None
                        and m.get("package_credit_used") is not None), {})
    total = _metric_num(total_m, "package_credit_amount")
    used = _metric_num(total_m, "package_credit_used")
    remaining = _metric_num(total_m, "package_credit_remain")
    if remaining is None and total is not None and used is not None:
        remaining = max(0.0, total - used)
    available = _metric_num(total_m, "package_credit_available")
    pkgs = []
    for key, label, monthly in (
        ("usageBasicPackageCredit", "基础额度", True),
        ("usageOnDemandPackageCredit", "按需额度", False),
        ("usageBonusPackageCredit", "赠送额度", False),
    ):
        m = by_name.get(key)
        p = _metric_package(label, m, reset, monthly=monthly)
        if p:
            pkgs.append(p)
    if not pkgs and total_m:
        p = _metric_package("套餐额度", total_m, reset)
        if p:
            pkgs.append(p)
    exp_ms = None
    next_exp = root.get("next_expiry_at") or root.get("nextExpiryAtMs") or root.get("next_expiry")
    if next_exp:
        try:
            v = float(next_exp)
            exp_ms = int(v * 1000 if v < 1e12 else v)
        except (TypeError, ValueError):
            exp_ms = None
    data = {
        "remainingCredits": round(max(0.0, remaining), 2) if remaining is not None else None,
        "totalCredits": round(max(0.0, total), 2) if total is not None else None,
        "usedCredits": round(max(0.0, used), 2) if used is not None else None,
        "availableCredits": round(max(0.0, available), 2) if available is not None else None,
        "packages": pkgs,
        "plan": _plan_label(package),
        "specCode": str(package.get("spec_code") or ""),
        "isCreditPackage": bool(package.get("is_credit_package")),
        "isTokenPackage": bool(package.get("is_token_package")),
        "packageStatus": str(package.get("status") or ""),
    }
    if reset:
        data["resetDate"] = reset
    if exp_ms:
        data["nextExpiryAtMs"] = exp_ms
    if pkgs:
        exps = [p.get("expire_at") for p in pkgs if p.get("expire_at")]
        if exps:
            data["resetDate"] = data.get("resetDate") or min(exps)
    spec_low = str(data.get("specCode") or "").lower()
    if "trial" in spec_low and not total and not remaining:
        data["planNote"] = "当前为体验版，基础 Credits 为 0/月；每日签到可领取积分，在「每日签到」中领取。"
    return data


def quota(acc: dict, timeout: int = 20) -> dict:
    """查询华为云码道积分/额度（统计插件接口）。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        msg = ens.get("error") or ("华为云码道登录已过期，请打开 CodeArts Agent 重新登录"
                                   if auth else "刷新华为云码道登录态失败，请稍后重试")
        return {"accountId": acc["id"], "platform": PLATFORM, "error": msg, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": msg, "updatedAt": int(time.time())}}
    code, body = _req(acc, "GET", "/snap-manager/v1/statistics/plugin", timeout=timeout)
    if code != 200 or not isinstance(body, dict):
        msg = _body_message(body, code)
        auth = bool(body.get("_auth")) or _is_auth_message(msg, code)
        full = ("华为云码道登录已过期，请打开 CodeArts Agent 重新登录" if auth
                else f"额度查询失败（{code} {msg or '无响应'}）")
        return {"accountId": acc["id"], "platform": PLATFORM, "error": full, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": full, "updatedAt": int(time.time())}}
    if body.get("code") not in (None, 0, "0", 200, "200"):
        msg = _body_message(body, code)
        auth = _is_auth_message(msg, code)
        full = ("华为云码道登录已过期，请打开 CodeArts Agent 重新登录" if auth
                else f"额度查询失败（{code} {msg or '无响应'}）")
        return {"accountId": acc["id"], "platform": PLATFORM, "error": full, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": full, "updatedAt": int(time.time())}}
    data = _quota_from_stats(body)
    status = "available" if data.get("remainingCredits") is not None else "ok"
    return {
        "accountId": acc["id"],
        "platform": PLATFORM,
        "quota": {"data": data, "status": status, "updatedAt": int(time.time())},
    }


def accounts_with_quota(force: bool = True) -> list[dict]:
    out = []
    for acc in read_accounts(force=force):
        raw = quota(acc)
        d = ((raw.get("quota") or {}).get("data") or {}) if isinstance(raw, dict) else {}
        out.append({
            "id": acc["id"], "name": acc["name"], "plan": d.get("plan"), "tags": [],
            "quota": raw,
        })
    return out


# ---------- 官方网页授权登录（IAM OAuth2 + PKCE + DPoP + 本地回环回调） ----------

def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _close_login_server(sess: dict | None) -> None:
    """关闭并释放登录回调 HTTP server；不要在持有 _WEB_LOGIN_LOCK 时调用（shutdown 会阻塞）。"""
    srv = (sess or {}).pop("server", None)
    if srv is None:
        return
    try:
        srv.shutdown()
    except Exception:
        pass
    try:
        srv.server_close()
    except Exception:
        pass


def _web_close_later(sess: dict, delay: float = 0.3) -> None:
    def _shutdown():
        time.sleep(delay)
        _close_login_server(sess)
    threading.Thread(target=_shutdown, daemon=True, name="huawei-login-close").start()


def _web_safe_redirect(target: str) -> bool:
    """只允许 portal 下发的同源 HTTPS 地址作为 307 跳转目标，避免开放重定向。"""
    raw = str(target or "")
    if not raw or "\\" in raw or any(ord(ch) < 0x20 or ch.isspace() for ch in raw):
        return False
    try:
        u = urllib.parse.urlparse(raw)
        portal = urllib.parse.urlparse(PORTAL_HOST)
    except Exception:
        return False
    if u.scheme.lower() != "https" or u.username or u.password:
        return False
    if (u.hostname or "").lower() != (portal.hostname or "").lower():
        return False
    if u.port not in (None, 443):
        return False
    return True


def _web_login_cleanup() -> None:
    now = time.time()
    expired = []
    with _WEB_LOGIN_LOCK:
        for k, v in list(_WEB_LOGINS.items()):
            if now - float(v.get("created") or 0) > WEB_LOGIN_TTL and v.get("status") != "exchanging":
                expired.append(_WEB_LOGINS.pop(k, None))
    for sess in expired:
        _close_login_server(sess)


def _web_user_profile(refresh_token: str) -> dict:
    payload = crypto.jwt_payload(refresh_token)
    raw = payload.get("user_profile")
    if isinstance(raw, str) and raw:
        try:
            pad = "=" * (-len(raw) % 4)
            obj = json.loads(base64.b64decode(raw + pad).decode("utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _web_caller_identity(access_key: str, secret_key: str, security_token: str) -> dict:
    host = "sts.cn-north-4.myhuaweicloud.com"
    path = "/v5/caller-identity"
    try:
        headers = sign_request("GET", host, path, None, "", access_key, secret_key, security_token)
        req = urllib.request.Request(f"https://{host}{path}", method="GET", headers=headers)
        with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx()) as r:
            body = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _web_response_error(body: dict) -> str:
    """提取业务错误信息；忽略成功码 0/200，避免把成功响应误判为失败。"""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    code = body.get("error_code")
    if isinstance(code, (int, float)) and int(code) in (0, 200):
        code = ""
    elif str(code or "").strip() in ("", "0", "200"):
        code = ""
    if not err and not code:
        return ""
    return str(body.get("error_msg") or body.get("error_description") or code or err)


def _web_token_fields(body: dict) -> dict:
    """解析 oauth2/tokens 与 ticket 轮询响应（credentials 或旧版 credential 字段）。"""
    if not isinstance(body, dict):
        raise RuntimeError("华为云登录响应格式异常")
    creds = body.get("credentials") if isinstance(body.get("credentials"), dict) else {}
    if not (creds.get("security_token") or creds.get("securityToken") or creds.get("securitytoken")):
        legacy = body.get("credential") if isinstance(body.get("credential"), dict) else {}
        if legacy.get("security_token") or legacy.get("securitytoken"):
            creds = {
                "access_key_id": legacy.get("access") or legacy.get("access_key_id"),
                "secret_access_key": legacy.get("secret") or legacy.get("secret_access_key"),
                "security_token": legacy.get("security_token") or legacy.get("securitytoken"),
                "expiration": legacy.get("expires_at") or legacy.get("expiration"),
            }
    ak = str(creds.get("access_key_id") or creds.get("accessKeyId") or creds.get("access") or "").strip()
    sk = str(creds.get("secret_access_key") or creds.get("secretAccessKey") or creds.get("secret") or "").strip()
    tok = str(creds.get("security_token") or creds.get("securityToken") or creds.get("securitytoken") or "").strip()
    exp = _parse_exp(creds.get("expiration") or creds.get("expires_at") or creds.get("expiresAt"))
    rt = str(body.get("refresh_token") or body.get("refreshToken") or "").strip()
    if not (ak and sk and tok and rt):
        raise RuntimeError("华为云登录响应缺少凭据字段")
    return {"access_key": ak, "secret_key": sk, "security_token": tok, "expires_at": exp, "refresh_token": rt}


def _web_fail_login(sess: dict, message: str) -> None:
    with _WEB_LOGIN_LOCK:
        if sess.get("status") != "done":
            sess["status"] = "error"
            sess["error"] = message
    _web_close_later(sess)


def _web_begin_exchange(sess: dict) -> bool:
    with _WEB_LOGIN_LOCK:
        if sess.get("status") != "pending":
            return False
        sess["status"] = "exchanging"
        return True


def _web_apply_token(sess: dict, body: dict) -> None:
    fields = _web_token_fields(body)
    dpop = sess["dpop"]
    ak, sk, tok = fields["access_key"], fields["secret_key"], fields["security_token"]
    rt, exp = fields["refresh_token"], fields["expires_at"]
    aid = str(body.get("user_id") or "").strip()
    name = str(body.get("user_name") or "").strip()
    domain_id = str(body.get("domain_id") or "").strip()
    if not (aid and name):
        profile = _web_user_profile(rt)
        if not (profile.get("principal_id") or profile.get("user_id")):
            profile = _web_caller_identity(ak, sk, tok) or profile
        if not aid:
            aid = str(profile.get("principal_id") or profile.get("user_id") or profile.get("account_id") or "").strip()
        if not name:
            urn = str(profile.get("principal_urn") or "")
            name = str(profile.get("account_name") or (urn.rsplit(":", 1)[-1] if ":" in urn else "") or aid).strip()
        if not domain_id:
            domain_id = str(profile.get("account_id") or "").strip()
    if not aid:
        raise RuntimeError("无法从授权结果解析华为云账号 ID")
    target = str(sess.get("reauth_account_id") or "")
    if target and aid != target:
        raise RuntimeError("授权账号与要重新授权的原账号不一致，请使用原账号完成授权")
    payload = crypto.jwt_payload(rt)
    acc = {
        "id": aid, "account_id": aid, "dedupe_key": aid, "name": name, "uid": aid, "email": "",
        "access_token": tok, "security_token": tok, "refresh_token": rt, "token_type": "HuaweiCloud",
        "access_key": ak, "secret_key": sk, "expires_at": exp,
        "refresh_expires_at": _parse_exp(payload.get("exp")),
        "login_context": {"dpopKeyPair": dpop, "pkcePair": sess["pkce"]},
        "client_id": str(payload.get("client_id") or WEB_CLIENT_ID), "domain_id": domain_id,
        "source": "web",
    }
    _persist_account(acc)
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
    read_accounts(force=True)
    warning = ""
    try:
        from . import report as report_mod
        from . import store as store_mod
        conn = store_mod.connect()
        try:
            report_mod.sync_platform(conn, PLATFORM, with_quota=True, refresh_status=True)
        finally:
            conn.close()
    except Exception as exc:
        warning = f"授权成功，但额度刷新失败：{exc}"
    with _WEB_LOGIN_LOCK:
        sess["status"] = "done"
        sess["result"] = {"account_id": aid, "uid": aid, "name": name, "warning": warning}
    _web_close_later(sess)


def _web_exchange_code(sess: dict, code: str) -> None:
    try:
        dpop = sess["dpop"]
        proof = crypto.make_dpop_proof(dpop["privateKeyJwk"], dpop["publicKeyJwk"], "POST", STS_TOKEN_URL)
        form = urllib.parse.urlencode({
            "client_id": WEB_CLIENT_ID,
            "code": code,
            "code_verifier": sess["pkce"]["codeVerifier"],
            "grant_type": "authorization_code",
            "redirect_uri": sess["redirect_uri"],
        }).encode("utf-8")
        req = urllib.request.Request(
            STS_TOKEN_URL, data=form, method="POST",
            headers={"DPoP": proof, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30, context=_ssl_ctx()) as r:
                body = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as e:
            try:
                err_body = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
            except Exception:
                err_body = {}
            msg = str(err_body.get("error_msg") or err_body.get("error_description") or err_body.get("error") or f"HTTP {e.code}")
            raise RuntimeError(f"换取华为云登录凭据失败：{msg}")
        err = _web_response_error(body)
        if err:
            raise RuntimeError(f"换取华为云登录凭据失败：{err}")
        _web_apply_token(sess, body)
    except Exception as exc:
        _web_fail_login(sess, str(exc) or "华为云码道授权失败")


def _web_poll_ticket(sess: dict) -> None:
    """ticket 轮询兜底：本地回调未到达时，用 portal 下发的 secret 取回登录结果。"""
    while True:
        with _WEB_LOGIN_LOCK:
            if sess.get("status") != "pending":
                return
            if time.time() - float(sess.get("created") or 0) > WEB_LOGIN_TTL:
                return
            ticket_id = str(sess.get("ticket_id") or "")
            secret = str(sess.get("portal_secret") or sess.get("secret") or "")
        if ticket_id and secret:
            try:
                qs = urllib.parse.urlencode({"ticket_id": ticket_id, "secret": secret})
                req = urllib.request.Request(
                    f"{BASE_URL}/snap-manager/v1/login/ticket?{qs}", method="GET",
                    headers={"plugin-name": WEB_PLUGIN_NAME, "plugin-version": WEB_PLUGIN_VERSION, "Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=10, context=_ssl_ctx()) as r:
                    body = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(body, dict) and not _web_response_error(body):
                    creds = body.get("credentials") if isinstance(body.get("credentials"), dict) else {}
                    legacy = body.get("credential") if isinstance(body.get("credential"), dict) else {}
                    has_token = bool(
                        creds.get("security_token") or creds.get("securityToken") or creds.get("securitytoken")
                        or legacy.get("security_token") or legacy.get("securitytoken")
                    )
                    if has_token and _web_begin_exchange(sess):
                        try:
                            _web_apply_token(sess, body)
                        except Exception as exc:
                            _web_fail_login(sess, str(exc) or "华为云码道授权失败")
                        return
            except Exception:
                pass
        time.sleep(1.5)


def _web_success_html(ok: bool, message: str) -> bytes:
    color = "#12924a" if ok else "#dc2626"
    title = "华为云码道授权成功" if ok else "华为云码道授权失败"
    safe_msg = html_mod.escape(str(message or "")[:600])
    body = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>{title}</title>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',sans-serif;background:#f6f8fc;color:#1f2937;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="background:#fff;border-radius:16px;padding:32px 36px;box-shadow:0 18px 50px -24px rgba(15,23,42,.35);max-width:420px;text-align:center">
<div style="width:48px;height:48px;border-radius:50%;background:{color}1a;color:{color};display:flex;align-items:center;justify-content:center;font-size:26px;margin:0 auto 14px">{'✓' if ok else '!'}</div>
<h2 style="margin:0 0 8px;font-size:18px">{title}</h2>
<p style="margin:0;color:#6b7280;font-size:13px;line-height:1.6">{safe_msg}</p>
</div></body></html>""".encode("utf-8")
    return body


def start_login(reauth_account_id: str | None = None) -> dict:
    """发起华为云码道官方网页授权（本地回环回调），返回登录会话与授权页 URL。"""
    _web_login_cleanup()
    pkce_verifier = _b64u(secrets.token_bytes(48))
    pkce_challenge = _b64u(hashlib.sha256(pkce_verifier.encode("ascii")).digest())
    pkce = {"codeVerifier": pkce_verifier, "codeChallenge": pkce_challenge, "codeChallengeMethod": "S256"}
    dpop = crypto.generate_p256_jwk()
    login_id = "hw_" + secrets.token_hex(12)
    ticket_id = secrets.token_hex(16)
    local_secret = secrets.token_hex(16)
    sess: dict = {
        "id": login_id, "status": "pending", "created": time.time(),
        "result": None, "error": "", "server": None, "code": "", "code_lock": threading.Lock(),
        "pkce": pkce, "dpop": dpop, "ticket_id": ticket_id, "secret": local_secret,
        "portal_secret": "", "reauth_account_id": str(reauth_account_id or "").strip(),
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, html: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def _redirect(self, location: str) -> None:
            self.send_response(307)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _handle(self, qs: dict) -> None:
            def pick(key: str) -> str:
                vals = qs.get(key) or []
                return str(vals[0]).strip() if vals else ""

            code, secret, redirect = pick("code"), pick("secret"), pick("redirect")
            if secret:
                with _WEB_LOGIN_LOCK:
                    sess["portal_secret"] = secret
            # portal 首次回调只带 secret + redirect，必须 307 跳回登录页，否则带 code 的第二跳不会到达。
            if not code and redirect:
                if not _web_safe_redirect(redirect):
                    self._send(400, _web_success_html(False, "登录失败：非法的重定向地址。请关闭本页并回到 TokenDeck 重试。"))
                    return
                self._redirect(redirect)
                return
            if not code:
                err = (pick("error_description") or pick("error"))[:200]
                if err:
                    _web_fail_login(sess, err)
                    self._send(200, _web_success_html(False, f"未完成授权：{err}。请关闭本页并回到 TokenDeck 重试。"))
                    return
                self._send(400, _web_success_html(False, "登录失败：缺少授权码。请关闭本页并回到 TokenDeck 重试。"))
                return
            with _WEB_LOGIN_LOCK:
                status = sess.get("status")
                error = str(sess.get("error") or "")
            if status == "error":
                self._send(200, _web_success_html(False, f"未完成授权：{error or '请回到 TokenDeck 重试'}。"))
                return
            first = False
            with sess["code_lock"]:
                if not sess["code"]:
                    sess["code"] = code
                    first = True
            html = _web_success_html(True, "授权已完成，TokenDeck 将自动添加账号并刷新额度，可以关闭本页返回 TokenDeck。")
            self._send(200, html)
            if first and _web_begin_exchange(sess):
                threading.Thread(target=_web_exchange_code, args=(sess, code), daemon=True, name="huawei-web-login").start()

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oauth/callback":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._handle(urllib.parse.parse_qs(parsed.query or "", keep_blank_values=True))

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oauth/callback":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except (TypeError, ValueError):
                length = 0
            raw = ""
            if length > 0:
                raw = self.rfile.read(min(length, 64 * 1024)).decode("utf-8", errors="replace")
            qs = urllib.parse.parse_qs(parsed.query or "", keep_blank_values=True)
            for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items():
                qs.setdefault(k, v)
            self._handle(qs)

    srv = LoopbackHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    sess["server"] = srv
    sess["redirect_uri"] = f"http://127.0.0.1:{port}/oauth/callback"
    params = urllib.parse.urlencode({
        "theme": "2", "locale": "zh-cn", "uri_scheme": WEB_CLIENT_ID, "client_id": WEB_CLIENT_ID,
        "port": str(port), "code_challenge": pkce_challenge, "code_challenge_method": "SHA-256",
        "ticket_id": ticket_id, "plugin-name": WEB_PLUGIN_NAME, "plugin-version": WEB_PLUGIN_VERSION,
    })
    sess["url"] = f"{PORTAL_HOST}/authorize?{params}"
    with _WEB_LOGIN_LOCK:
        _WEB_LOGINS[login_id] = sess
    threading.Thread(target=srv.serve_forever, daemon=True, name="huawei-login-callback").start()
    threading.Thread(target=_web_poll_ticket, args=(sess,), daemon=True, name="huawei-ticket-poll").start()
    return {"ok": True, "login_id": login_id, "url": sess["url"], "interval_seconds": 1.5, "expires_in": WEB_LOGIN_TTL}


def poll_login(login_id: str) -> dict:
    _web_login_cleanup()
    with _WEB_LOGIN_LOCK:
        sess = _WEB_LOGINS.get(str(login_id or ""))
        if not sess:
            return {"status": "expired", "error": "登录会话已失效，请重新发起网页授权"}
        status = sess.get("status")
        if status == "done":
            res = dict(sess.get("result") or {})
            res["status"] = "done"
            return res
        if status == "error":
            return {"status": "error", "error": sess.get("error") or "华为云码道授权失败"}
        if time.time() - float(sess.get("created") or 0) > WEB_LOGIN_TTL:
            sess["status"] = "error"
            sess["error"] = "授权超时，请重新发起登录"
            expired_sess = sess
        else:
            expired_sess = None
    if expired_sess is not None:
        _close_login_server(expired_sess)
        return {"status": "expired", "error": "授权超时，请重新发起登录"}
    return {"status": "pending", "interval_seconds": 1.5}


def cancel_login(login_id: str) -> dict:
    with _WEB_LOGIN_LOCK:
        sess = _WEB_LOGINS.pop(str(login_id or ""), None)
        if sess is not None and sess.get("status") not in ("done", "error"):
            sess["status"] = "cancelled"
    if not sess:
        return {"ok": True}
    _close_login_server(sess)
    return {"ok": True}
