"""MiniMax Code 账号签到与额度（直接调用官方接口）。

运行时凭据来自用户显式导入后保存在本工具库中的账号副本（官方授权 / 本机客户端登录态 /
Cockpit 一次性导入 / JSON 导入）；Cockpit 加密文件仅在导入预览/确认导入时只读访问。
签到记录与额度缓存保存在本工具自己的库里。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from . import aesgcm, mm_oauth, sslctx, transfer

PLATFORM = "minimaxcode"
ACCOUNT_DIR = "minimax_code_accounts"
CN_HOST = "https://agent.minimax.cn"
INTL_HOST = "https://agent.minimax.io"
TZ = "Asia/Shanghai"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_LOCK = threading.Lock()
_TOKEN_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TTL = 20.0
# 统一走跨平台信任库回退，共享 sslctx 懒加载上下文（修复 PyInstaller 打包版 CA 路径失效）
_ssl_ctx = sslctx.default_context


def _parse_account(path: str, key: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            env = json.load(fh)
        data = json.loads(aesgcm.decrypt_cockpit_envelope(env, key))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("access_token") or "")
    if not token:
        return None

    def _sec(value) -> int:
        try:
            v = int(value or 0)
        except (TypeError, ValueError):
            return 0
        if v > 10_000_000_000:  # 毫秒 → 秒
            v //= 1000
        return v

    expires = _sec(data.get("expires_at"))
    refresh = str(data.get("refresh_token") or "")
    refresh_expires = _sec(data.get("refresh_expires_at") or data.get("refresh_token_expires_at"))
    if not refresh_expires and refresh:
        refresh_expires = transfer._jwt_exp(refresh)
    region = str(data.get("region") or "cn").lower()
    host = CN_HOST if region in ("", "cn", "china", "mainland") else INTL_HOST
    email = str(data.get("email") or "")
    nickname = str(data.get("nickname") or data.get("name") or "")
    name = nickname or (email if email and email.lower() not in ("unknown", "none", "null") else "") or os.path.splitext(os.path.basename(path))[0]
    return {
        "id": str(data.get("id") or os.path.splitext(os.path.basename(path))[0]),
        "name": name,
        "email": email,
        "access_token": token,
        "refresh_token": refresh,
        "token_type": str(data.get("token_type") or "Bearer"),
        "uid": str(data.get("uid") or ""),
        "region": region,
        "host": host,
        "expires_at": expires,
        "refresh_expires_at": refresh_expires,
    }


def read_cockpit_accounts(force: bool = False) -> list[dict]:
    """只读取 Cockpit 保存的 MiniMax 账号文件；导入预览使用，避免把本工具副本再当成 Cockpit 来源。"""
    key = transfer._read_key()
    out = []
    if key:
        d = os.path.join(transfer.COCKPIT_DIR, ACCOUNT_DIR)
        for path in sorted(glob.glob(os.path.join(d, "*.json"))):
            if path.endswith(".bak"):
                continue
            acc = _parse_account(path, key)
            if acc:
                acc["source"] = "cockpit"
                out.append(acc)
    return out


def clear_cache() -> None:
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
    try:
        _LOCAL_CACHE.clear()
    except Exception:
        pass
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(PLATFORM)
    except Exception:
        pass


def read_accounts(force: bool = False, strict: bool = False) -> list[dict]:
    """运行时只使用本工具导入/保存的账号副本。

    Cockpit 目录仅在用户显式打开 Cockpit 导入预览或确认导入时读取，
    不做后台默认关联；导入后的凭据保存在本工具自己的 imported_accounts 中。
    strict=True 时数据库读取异常会向上抛出，供同步流程避免误清缓存。
    """
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit and not force and now - hit[0] < _TTL:
            return hit[1]
    out = _imported(strict=strict)
    with _LOCK:
        _CACHE[PLATFORM] = (now, out)
    return out


# ---------- 本机 MiniMax Code 客户端登录态（用于「从本机导入」） ----------

_LOCAL_CACHE: dict[str, tuple] = {}


def local_auth_dir() -> str:
    env = os.environ.get("MINIMAX_AUTH_JSON")
    if env:
        return os.path.dirname(os.path.expanduser(env))
    return os.path.expanduser("~/.minimax/auth")


def _region_from_auth_path(path: str) -> str:
    """由客户端命名空间路径推断工具内 region（目录用 cn / en，工具内用 cn / intl）。"""
    parts = [p.lower() for p in os.path.normpath(path).split(os.sep)]
    if len(parts) >= 3:
        raw = parts[-3]
        if raw in ("en", "intl", "international", "global"):
            return "intl"
        if raw == "cn":
            return "cn"
    if any(p in ("intl", "international", "global") for p in parts):
        return "intl"
    return "cn"


def _local_auth_files() -> list[tuple[str, str]]:
    """返回 [(auth.json 路径, region)]；region 取自 auth/prod/<region>/mcode-public 路径。"""
    env = os.environ.get("MINIMAX_AUTH_JSON")
    if env:
        p = os.path.expanduser(env)
        return [(p, _region_from_auth_path(p))] if os.path.isfile(p) else []
    home = os.path.expanduser("~")
    out: list[tuple[str, str]] = []
    for path in sorted(glob.glob(os.path.join(home, ".minimax", "auth", "*", "*", "mcode-public", "auth.json"))):
        out.append((path, _region_from_auth_path(path)))
    return out


def _local_identity(region: str) -> dict:
    from . import ospaths
    home = os.path.expanduser("~")
    base = os.path.join(ospaths.app_support_base(home), "MiniMax")
    candidates = []
    if region == "intl":
        candidates.append(os.path.join(base, "minimax-agent-intl-config.json"))
    else:
        candidates.append(os.path.join(base, "minimax-agent-cn-config.json"))
    candidates.append(os.path.join(base, "minimax-agent-config.json"))
    if os.environ.get("MINIMAX_IDENTITY_JSON"):
        candidates.insert(0, os.path.expanduser(os.environ["MINIMAX_IDENTITY_JSON"]))
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        su = data.get("sharedUser") if isinstance(data.get("sharedUser"), dict) else {}
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        merged = {**user, **su}
        if merged.get("realUserID") or merged.get("userID"):
            return merged
    return {}


def _imported_identity_by_token() -> dict[str, dict]:
    """access_token / refresh_token → 已导入账号，用于补齐 auth.json 未保存的身份信息。"""
    out: dict[str, dict] = {}
    try:
        rows = _imported()
    except Exception:
        return out
    for row in rows:
        if not (row.get("uid") or row.get("dedupe_key")):
            continue
        for token in (row.get("access_token"), row.get("refresh_token")):
            tok = str(token or "").strip()
            if len(tok) >= 12:
                out.setdefault(tok, row)
    return out


def read_local_accounts(force: bool = False) -> list[dict]:
    """只读读取本机 MiniMax Code 客户端登录态（~/.minimax/auth/.../auth.json）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for path, region in _local_auth_files():
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size, region)
        hit = _LOCAL_CACHE.get(path)
        if not force and hit and hit[0] == stamp:
            items = hit[1]
        else:
            items = []
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {}
            records = data.get("records") if isinstance(data, dict) else None
            if isinstance(records, dict):
                identity = _local_identity(region)
                by_token = _imported_identity_by_token()
                for key, rec in records.items():
                    if not isinstance(rec, dict):
                        continue
                    client_id = str(rec.get("clientId") or "mcode-public")
                    if client_id != mm_oauth.CLIENT_ID:
                        continue
                    access = str(rec.get("accessToken") or rec.get("access_token") or "")
                    refresh = str(rec.get("refreshToken") or rec.get("refresh_token") or "")
                    if not access and not refresh:
                        continue
                    uid = str(identity.get("realUserID") or identity.get("real_user_id") or rec.get("userId") or "")
                    if not uid:
                        uid = "mm_" + hashlib.sha1((access or refresh).encode("utf-8")).hexdigest()[:16]
                    exp_raw = rec.get("expiresAtMs") or rec.get("expires_at") or 0
                    try:
                        exp = int(float(exp_raw))
                        if exp > 10_000_000_000:
                            exp //= 1000
                    except (TypeError, ValueError):
                        exp = 0
                    name = str(identity.get("subUserName") or identity.get("sub_user_name")
                               or identity.get("userName") or identity.get("user_name")
                               or identity.get("name") or "")
                    email = str(identity.get("userMail") or identity.get("email") or "")
                    if not name:
                        name = email or uid
                    # auth.json 只保存令牌，客户端身份配置可能还是切号前的旧用户；
                    # 若与已导入账号的令牌一致，以账号库中的 UID / 名称 / 邮箱为准。
                    matched = by_token.get(access) or by_token.get(refresh) or {}
                    if matched:
                        uid = str(matched.get("uid") or matched.get("dedupe_key") or uid)
                        name = str(matched.get("name") or name)
                        email = str(matched.get("email") or email)
                    aid = f"minimax_code_{hashlib.md5(uid.encode('utf-8')).hexdigest()}"
                    try:
                        generation = int(rec.get("generation") or 0)
                    except (TypeError, ValueError):
                        generation = 0
                    login_epoch = str(rec.get("loginEpoch") or rec.get("login_epoch") or "")
                    acc = {
                        "id": aid,
                        "account_id": aid,
                        "dedupe_key": uid,
                        "name": name,
                        "email": email,
                        "access_token": access,
                        "refresh_token": refresh,
                        "token_type": str(rec.get("tokenType") or rec.get("token_type") or "Bearer"),
                        "uid": uid,
                        "user_id": str(identity.get("userID") or identity.get("user_id") or ""),
                        "region": region,
                        "host": CN_HOST if region == "cn" else INTL_HOST,
                        "expires_at": exp,
                        "refresh_expires_at": 0,
                        "source": "local",
                        "source_file": path,
                        "storage_key": str(key),
                        "generation": generation,
                        "login_epoch": login_epoch,
                        "source_mtime": float(st.st_mtime),
                    }
                    if acc["uid"] not in [x["uid"] for x in items]:
                        items.append(acc)
            _LOCAL_CACHE[path] = (stamp, items)
        for a in items:
            if a["uid"] not in seen:
                seen.add(a["uid"])
                out.append(a)
    return out


def current_local_account(force: bool = False) -> dict | None:
    """本机 MiniMax Code 客户端当前使用的账号（最多返回一个）。

    `auth.json` 的 records 可能保留历史登录记录；按文件修改时间、`generation`、
    token 到期时间取最新的一条，避免界面出现多个「当前使用」徽章。
    """
    rows = [a for a in read_local_accounts(force=force) if str(a.get("source") or "") == "local"]
    if not rows:
        return None

    def _rank(a: dict) -> tuple:
        try:
            gen = int(a.get("generation") or 0)
        except (TypeError, ValueError):
            gen = 0
        try:
            exp = int(a.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0
        mt = float(a.get("source_mtime") or 0)
        try:
            mt = max(mt, os.path.getmtime(a.get("source_file") or ""))
        except OSError:
            pass
        return (mt, gen, exp)

    best = max(rows, key=_rank)
    return dict(best)


def _imported(strict: bool = False) -> list[dict]:
    """通过 JSON 导入保存的账号（来自本工具自己的库）。"""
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
    out = []
    for r in rows:
        token = str(r.get("access_token") or "")
        refresh = str(r.get("refresh_token") or "")
        if not token and not refresh:
            continue
        extra = r.get("extra") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        region = str(extra.get("region") or "cn").lower()
        host = CN_HOST if region in ("", "cn", "china", "mainland") else INTL_HOST
        out.append({
            "id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "account_id": str(r.get("account_id") or ""),
            "dedupe_key": str(r.get("dedupe_key") or ""),
            "name": str(r.get("name") or r.get("email") or r.get("uid") or r.get("account_id") or "账号"),
            "email": str(r.get("email") or ""),
            "access_token": token,
            "refresh_token": refresh,
            "token_type": str(r.get("token_type") or "Bearer"),
            "uid": str(r.get("uid") or ""),
            "region": region,
            "host": host,
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": int(r.get("refresh_expires_at") or 0),
            "source": str(extra.get("source") or "imported"),
        })
    return out


def _acct_score(a: dict, now: float):
    exp = int(a.get("expires_at") or 0)
    return (1 if (not exp or exp > now) else 0, 1 if a.get("access_token") else 0, exp)


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    """按 UID 去重；同一账号保留登录态更有效的一条，并沿用本地已有账号 ID。"""
    merged: dict[str, dict] = {}
    for a in local + imported:
        key = str(a.get("uid") or a.get("id") or "")
        if not key or not (a.get("access_token") or a.get("refresh_token")):
            continue
        cur = merged.get(key)
        if cur is None:
            merged[key] = a
            continue
        if _acct_score(a, now) > _acct_score(cur, now):
            b = dict(a)
            if a.get("source") == "json":
                b["id"] = cur.get("id") or a.get("id")
            merged[key] = b
    return list(merged.values())


def find_account(account_id: str, force: bool = True) -> dict | None:
    for acc in read_accounts(force=force):
        if acc["id"] == account_id:
            return acc
    return None


def _ensure_token(acc: dict, force: bool = False) -> dict:
    """在 token 过期前用保存的 refresh_token 自动续期；无法续期时给出明确的授权提示。"""
    now = time.time()
    exp = int(acc.get("expires_at") or 0)
    has_token = bool(acc.get("access_token"))
    fresh = has_token and (not exp or exp > now + 45)
    if fresh and not force:
        return {"ok": True, "refreshed": False}
    rt = str(acc.get("refresh_token") or "")
    if rt:
        res = mm_oauth.refresh_account(acc)
        if res.get("ok"):
            return res
        still_valid = bool(acc.get("access_token")) and (not exp or exp > now)
        if still_valid and not force:
            # 离过期还有一点时间但网络/服务刷新失败时，先把旧 token 用完。
            return {"ok": True, "refreshed": False, "warning": res.get("error")}
        is_auth = bool(res.get("auth"))
        return {"ok": False, "auth": is_auth, "refreshed": False,
                "error": res.get("error") or ("登录已过期，请点击重新授权" if is_auth else "刷新 MiniMax 登录态失败，请稍后重试")}
    if exp and exp <= now:
        return {"ok": False, "auth": True, "refreshed": False, "error": "登录已过期，请点击重新授权"}
    return {"ok": True, "refreshed": False}


def _send_req(acc: dict, method: str, path: str, body: dict | None = None, timeout: int = 20):
    host = acc.get("host") or CN_HOST
    url = f"{host}{path}"
    headers = {
        "Authorization": f"Bearer {acc['access_token']}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": host,
        "Referer": f"{host}/",
        "User-Agent": _UA,
    }
    data = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace") or "{}"
            try:
                data = json.loads(raw)
            except ValueError:
                data = {"message": raw[:200]}
            return r.status, data if isinstance(data, dict) else {"data": data}
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="replace") or "{}"
            payload = json.loads(raw)
        except Exception:
            payload = {}
        return e.code, payload if isinstance(payload, dict) else {}
    except Exception as exc:
        return 0, {"message": f"网络请求失败：{exc}"}


def _req(acc: dict, method: str, path: str, body: dict | None = None, timeout: int = 20):
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        msg = ens.get("error") or ("登录已过期，请点击重新授权" if ens.get("auth") else "刷新 MiniMax 登录态失败，请稍后重试")
        code = 401 if ens.get("auth") else 0
        return code, {"message": msg, "base_resp": {"status_code": code, "status_msg": msg}}
    code, payload = _send_req(acc, method, path, body=body, timeout=timeout)
    if code == 401 and acc.get("refresh_token") and not ens.get("refreshed"):
        ens2 = _ensure_token(acc, force=True)
        if ens2.get("ok") and ens2.get("refreshed"):
            code, payload = _send_req(acc, method, path, body=body, timeout=timeout)
    return code, payload


def _base_msg(body: dict) -> str:
    br = (body or {}).get("base_resp") or {}
    return str(br.get("status_msg") or body.get("message") or body.get("msg") or "")


def _base_ok(body: dict) -> bool:
    br = (body or {}).get("base_resp") or {}
    code = br.get("status_code", 0)
    return code in (0, "0", None)


def _is_auth_message(message: str, code: int | None = None) -> bool:
    if code in (401, 403):
        return True
    s = str(message or "").lower()
    if any(k in s for k in (
        "unauthorized", "forbidden", "login expired", "token expired",
        "invalid token", "access token", "登录已过期", "登录已失效", "未登录", "鉴权失败", "未授权",
    )):
        return True
    # 独立状态码 401/403 才算鉴权失败，避免把普通数字误判。
    return bool(re.search(r"(?<!\d)(?:401|403)(?!\d)", s))


def status_for(acc: dict) -> dict:
    """查询今日签到状态：status=2 今日可领取，status=3 今日已领取。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        return {"ok": False, "auth": auth, "code": 401 if auth else 0,
                "message": ens.get("error") or ("登录已过期，请点击重新授权" if auth else "刷新 MiniMax 登录态失败，请稍后重试")}
    tz = urllib.parse.quote(TZ, safe="")
    code, body = _req(acc, "GET", f"/minimax-cloud/api/v1/signin/status?timezone_id={tz}")
    if code != 200 or not _base_ok(body) or not isinstance(body.get("data"), dict):
        auth = _is_auth_message(_base_msg(body), code)
        if auth:
            msg = "登录已过期，请点击重新授权"
        else:
            msg = f"查询签到状态失败（{code} {_base_msg(body) or '无响应'}）"
        return {"ok": False, "auth": auth, "code": code, "message": msg}
    days = body["data"].get("days") or []
    today = next((d for d in days if isinstance(d, dict) and d.get("is_today")), None)
    if not today:
        return {"ok": True, "active": False, "today_checked_in": False, "today_credit": None}
    raw_status = today.get("status")
    try:
        st = int(raw_status)
    except (TypeError, ValueError):
        st = raw_status
    # MiniMax 7 天签到面板状态：1=未来未开放，2=今日可领取，3=今日已领取。
    # 旧实现把 1 当作可签到、漏掉了 2，导致今天可签到的账号被误显示为「不可签到」。
    checked = st == 3
    claimable = st == 2
    active = claimable or checked
    credit = today.get("points")
    try:
        credit = int(credit) if credit is not None else None
    except (TypeError, ValueError):
        credit = None
    return {
        "ok": True,
        "active": active,
        "today_checked_in": checked,
        "today_credit": credit,
        "today_status": st,
        "today_claimable": claimable,
        "day_no": today.get("day_no"),
        "streak_days": sum(1 for d in days if isinstance(d, dict) and d.get("status") in (3, "3")),
    }


def checkin_account(platform: str, acc: dict) -> dict:
    """对单个账号执行每日签到；已领取时返回 already_checked，不重复领取。"""
    st = status_for(acc)
    if not st.get("ok"):
        auth = bool(st.get("auth")) or _is_auth_message(st.get("message"), st.get("code"))
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": st.get("code"), "message": st.get("message") or "查询签到状态失败"}
    if st.get("today_checked_in"):
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "credit": st.get("today_credit"), "message": "今日已签到"}
    if st.get("active") is False:
        return {"ok": True, "status": "inactive", "active": False, "message": "该账号当前不可签到"}
    tz = urllib.parse.quote(TZ, safe="")
    code, body = _req(acc, "POST", f"/minimax-cloud/api/v1/signin/claim?timezone_id={tz}",
                      body={"timezone_id": TZ})
    if code == 200 and _base_ok(body) and isinstance(body.get("data"), dict):
        d = body["data"]
        credit = d.get("points")
        try:
            credit = int(credit) if credit is not None else None
        except (TypeError, ValueError):
            credit = None
        if credit is None:
            credit = st.get("today_credit")
        msg = str(d.get("message") or (f"签到成功 +{credit} 积分" if credit is not None else "签到成功"))
        return {"ok": True, "status": "success", "active": True, "today_checked_in": True,
                "credit": credit, "message": msg}
    msg = _base_msg(body) or "签到失败"
    if "已签" in msg or "已完成" in msg:
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "credit": st.get("today_credit"), "message": msg}
    auth = _is_auth_message(msg, code)
    full_msg = "登录已过期，请点击重新授权" if auth else f"签到失败（{code}）：{msg}"
    return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
            "code": code, "message": full_msg}


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "status": "invalid", "auth": True, "message": "未找到该账号的登录凭据，请点击重新授权"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc["name"]
    return res


def checkin_platform(platform: str) -> dict:
    """该平台全部账号一键签到（并发执行，返回汇总）。"""
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "total": 0, "success": 0, "already": 0, "failed": 0, "items": []}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        results = list(ex.map(lambda a: {**checkin_account(platform, a), "account_id": a["id"], "name": a["name"]}, accounts))
    return {
        "ok": True,
        "total": len(results),
        "success": sum(1 for r in results if r.get("ok") and r.get("status") == "success"),
        "already": sum(1 for r in results if r.get("ok") and r.get("status") == "already_checked"),
        "inactive": sum(1 for r in results if r.get("status") == "inactive"),
        "failed": sum(1 for r in results if not r.get("ok") and r.get("status") != "inactive"),
        "items": results,
    }


def refresh_status(platform: str) -> dict:
    """刷新每个账号的实时签到状态（只读，不领取）。"""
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
                           already_msg="今日已签到",
                           auth_default_msg="登录已过期，请点击重新授权",
                           auth_check=lambda st: _is_auth_message(st.get("message"), st.get("code")))

def _ms_to_date(ms) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ms) / 1000))
    except Exception:
        return ""


_PLAN_CACHE: dict[str, tuple[float, str]] = {}
_PLAN_TTL = 1800.0


def _plan_cache_set(key: str, now: float, plan: str) -> None:
    """写入套餐缓存并清理过期/超量条目，避免 token 轮换后缓存无限增长。"""
    for k in [k for k, v in _PLAN_CACHE.items() if now - v[0] >= _PLAN_TTL]:
        _PLAN_CACHE.pop(k, None)
    if len(_PLAN_CACHE) >= 256:
        oldest = min(_PLAN_CACHE, key=lambda k: _PLAN_CACHE[k][0])
        _PLAN_CACHE.pop(oldest, None)
    _PLAN_CACHE[key] = (now, plan)


def _normalize_minimax_tier(tier: str) -> str:
    raw = str(tier or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    for known in ("Go", "Explore", "Build", "Scale", "Plus", "Max", "Ultra"):
        if low == known.lower():
            return known
    return raw


def _membership_plan(acc: dict, timeout: int = 15) -> str:
    """参考 Cockpit fetch_usage_snapshot 读取 MiniMax 套餐：
    POST /matrix/api/v1/user/get_user_extra_info -> 个人 workspace_id
    POST /matrix/api/v1/commerce/get_membership_info -> token_plan_tier / plan_name / subscription_type
    未订阅返回「免费版」；接口失败时回退 user/info 的 vipInfo。
    """
    token = str(acc.get("access_token") or "")
    if not token:
        return ""
    key = hashlib.sha1(token.encode("utf-8")).hexdigest()[:16] + ":" + str(acc.get("region") or "cn")
    now = time.time()
    hit = _PLAN_CACHE.get(key)
    if hit and now - hit[0] < _PLAN_TTL:
        return hit[1]
    try:
        code, extra = _req(acc, "POST", "/matrix/api/v1/user/get_user_extra_info", body={}, timeout=timeout)
        if code == 200 and isinstance(extra, dict) and _base_ok(extra):
            root = extra.get("data") if isinstance(extra.get("data"), dict) and "workspaces" not in extra else extra
            workspaces = root.get("workspaces") if isinstance(root.get("workspaces"), list) else []
            workspace_id = None
            for ws in workspaces:
                if isinstance(ws, dict) and ws.get("workspace_type") == 0:
                    workspace_id = ws.get("workspace_id")
                    break
            body = {"workspace_id": workspace_id} if workspace_id is not None else {}
            code2, mem = _req(acc, "POST", "/matrix/api/v1/commerce/get_membership_info", body=body, timeout=timeout)
            if code2 == 200 and isinstance(mem, dict) and _base_ok(mem):
                mroot = mem.get("data") if isinstance(mem.get("data"), dict) and "subscription_type" not in mem else mem
                tier = _normalize_minimax_tier(str(mroot.get("token_plan_tier") or ""))
                plan_name = str(mroot.get("plan_name") or "").strip()
                sub_type = str(mroot.get("subscription_type") or "").strip().lower()
                has_tp = bool(mroot.get("has_token_plan")) or bool(mroot.get("hasTokenPlan"))
                if tier or plan_name:
                    plan = tier or plan_name
                elif (sub_type and sub_type != "none") or has_tp:
                    plan = "会员"
                else:
                    plan = "免费版"
                _plan_cache_set(key, now, plan)
                return plan
    except Exception:
        pass
    # 回退：旧版本 user/info 的 vipInfo 字段
    try:
        from . import mm_oauth
        ident = mm_oauth._identity(token, str(acc.get("region") or "cn"), timeout=timeout)
        raw = ident.get("raw") if isinstance(ident.get("raw"), dict) else {}
        vip = raw.get("vipInfo") if isinstance(raw.get("vipInfo"), dict) else {}
        try:
            vtype = int(vip.get("type") or 0)
        except (TypeError, ValueError):
            vtype = 0
        try:
            vexp = int(vip.get("expireTime") or 0)
        except (TypeError, ValueError):
            vexp = 0
        if vexp > 10_000_000_000:
            vexp //= 1000
        active = vtype > 0 and (not vexp or vexp > now)
        plan = "会员" if active else "免费版"
        _plan_cache_set(key, now, plan)
        return plan
    except Exception:
        return hit[1] if hit else ""




def quota(acc: dict, timeout: int = 20) -> dict:
    """直接查询额度明细，返回与通用额度结构一致的数据。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        msg = ens.get("error") or ("登录已过期，请点击重新授权" if auth else "刷新 MiniMax 登录态失败，请稍后重试")
        return {"accountId": acc["id"], "platform": PLATFORM, "error": msg,
                "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": msg,
                          "updatedAt": int(time.time())}}
    code, body = _req(acc, "GET", "/minimax-cloud/api/v1/credit/details?page=1&page_size=100", timeout=timeout)
    if code != 200 or not _base_ok(body) or not isinstance(body.get("details"), list):
        auth = _is_auth_message(_base_msg(body), code)
        msg = "登录已过期，请点击重新授权" if auth else f"额度查询失败（{code} {_base_msg(body) or '无响应'}）"
        return {"accountId": acc["id"], "platform": PLATFORM, "error": msg, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": msg,
                          "updatedAt": int(time.time())}}
    now_ms = time.time() * 1000
    pkgs = []
    remaining_total = 0.0
    total_live = 0.0
    for it in body.get("details") or []:
        if not isinstance(it, dict):
            continue
        try:
            remain = float(it.get("remaining_amount") or 0)
            granted = float(it.get("granted_amount") or 0)
        except (TypeError, ValueError):
            continue
        exp = it.get("expire_at_ms")
        try:
            exp_ms = int(exp) if exp else 0
        except (TypeError, ValueError):
            exp_ms = 0
        expired = bool(exp_ms and exp_ms <= now_ms)
        if expired:
            continue
        remaining_total += max(0.0, remain)
        total_live += max(0.0, granted)
        ctype = it.get("credit_type")
        pkgs.append({
            "name": "购买额度" if ctype in (1, "1") else "赠送额度",
            "remaining": round(max(0.0, remain), 2),
            "total": round(max(0.0, granted), 2),
            "expiresAtMs": exp_ms or None,
            "expiringSoon": bool(exp_ms and exp_ms - now_ms <= 2 * 86400 * 1000 and remain > 0),
            "expired": False,
        })
    # 先展示最近到期的额度包
    pkgs.sort(key=lambda p: p["expiresAtMs"] or 9_999_999_999_999)
    live_with_rem = [p for p in pkgs if (p.get("remaining") or 0) > 0]
    exp_candidates = [p["expiresAtMs"] for p in (live_with_rem or pkgs) if p.get("expiresAtMs")]
    next_exp = min(exp_candidates, default=None)
    return {
        "accountId": acc["id"],
        "platform": PLATFORM,
        "quota": {
            "data": {
                "remainingCredits": round(remaining_total, 2),
                "totalCredits": round(total_live, 2) if total_live > 0 else None,
                "packages": pkgs,
                "nextExpiryAtMs": next_exp,
                "plan": _membership_plan(acc, timeout=min(timeout, 15)),
            },
            "status": "available",
            "updatedAt": int(time.time()),
        },
    }


def accounts_with_quota(force: bool = True) -> list[dict]:
    """返回 [{id,name,plan,tags,quota}]，供汇总同步使用。"""
    out = []
    for acc in read_accounts(force=force):
        out.append({
            "id": acc["id"],
            "name": acc["name"],
            "plan": None,
            "tags": [],
            "quota": quota(acc),
        })
    return out
