"""WorkBuddy / WorkBuddy Code（原 CodeBuddy）账号签到与登录凭据维护。

账号凭据默认只读取官方客户端写出的本地共享登录文件（只读，不改写），
不默认依赖或关联 Cockpit；Cockpit 账号仅在用户主动“从 Cockpit 导入”时读取一次并复制到本工具账号库。
签到记录、导入凭据都保存在本工具自己的库里。

登录凭据长期保留策略：
- 本地官方客户端账号（source=local）：每次按共享登录文件内容重新读取，只读采用客户端最新登录态，绝不自行刷新。
- 从 Cockpit 一次性导入的账号（source=cockpit_import）：导入后成为本工具账号库的独立副本，不再读取 Cockpit 文件。
- 官方 OAuth / JSON 导入 / 互转账号：同时保存 access_token 与 refresh_token（及到期时间），
  过期前或 401 时自动调用官方刷新接口并回写新凭据到本工具账号库。
"""
from __future__ import annotations

import copy
import glob
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from . import aesgcm, ospaths, sslctx, transfer, wb_desktop_crypto

# 平台 → Cockpit Tools 账号目录
PLATFORM_DIRS = {
    "workbuddy": "workbuddy_accounts",
    "workbuddy_ai": "workbuddy_ai_accounts",
    "codebuddy_cn": "codebuddy_cn_accounts",
    "codebuddy": "codebuddy_accounts",
}
SUPPORTED = tuple(PLATFORM_DIRS)
DEFAULT_HOST = {
    "workbuddy": "www.workbuddy.cn",
    "workbuddy_ai": "www.workbuddy.ai",
    "codebuddy_cn": "www.codebuddy.cn",
    "codebuddy": "www.codebuddy.ai",
}
# 官方业务接口（额度 / 签到）域名：与 Cockpit 对齐。
# 注意 WorkBuddy 国内版登录/续期在 www.workbuddy.cn，业务接口在 copilot.tencent.com；
# WorkBuddy Code 国内版续期在 copilot.tencent.com，业务接口在 www.codebuddy.cn。
API_BASE = {
    "workbuddy": "https://copilot.tencent.com",
    "workbuddy_ai": "https://www.workbuddy.ai",
    "codebuddy_cn": "https://www.codebuddy.cn",
    "codebuddy": "https://www.codebuddy.ai",
}
# 签到接口域名：Cockpit 的 WorkBuddy 国内版与 WorkBuddy Code 国内版共用
# www.codebuddy.cn 的签到接口，国际版走 WorkBuddy AI 官方域名（或企业私有云域）。
CHECKIN_API_BASE = {
    "workbuddy": "https://www.codebuddy.cn",
    "workbuddy_ai": "https://www.workbuddy.ai",
    "codebuddy_cn": "https://www.codebuddy.cn",
    "codebuddy": "https://www.codebuddy.ai",
}
REAUTH_REQUIRED = "WORKBUDDY_REAUTH_REQUIRED"
# 测试隔离时由 tests/_support.py 置为 {}，避免读取真实客户端 state.vscdb。
STATE_DB_OVERRIDE: dict[str, tuple[str, ...]] | None = None
# 官方 token 刷新接口（对齐 Cockpit Tools 当前的刷新实现）
REFRESH_CFG = {
    "workbuddy": ("https://www.workbuddy.cn/v2/plugin/auth/token/refresh", "plugin"),
    "workbuddy_ai": ("https://www.workbuddy.ai/v2/plugin/auth/token/refresh", "plugin"),
    "codebuddy_cn": ("https://copilot.tencent.com/v2/plugin/auth/token/refresh", "ide-main"),
    "codebuddy": ("https://www.codebuddy.ai/v2/plugin/auth/token/refresh", "ide-main"),
}
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def account_enterprise(acc: dict | None) -> str:
    """账号所属企业租户（空字符串表示个人租户）。"""
    if not isinstance(acc, dict):
        return ""
    extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
    return str(acc.get("enterprise_id") or extra.get("enterprise_id") or "").strip()


def account_identity(acc: dict | None) -> tuple[str, str]:
    """账号身份 = (uid, enterprise_id)，对齐 Cockpit 的 subject + tenant 语义。"""
    if not isinstance(acc, dict):
        return "", ""
    return str(acc.get("uid") or "").strip(), account_enterprise(acc)


def identity_dedupe_key(uid: str, enterprise_id: str = "") -> str:
    """账号库 dedupe_key：个人租户沿用 uid，企业租户为 ``uid@enterprise_id``。"""
    uid = str(uid or "").strip()
    eid = str(enterprise_id or "").strip()
    if not uid:
        return ""
    return f"{uid}@{eid}" if eid else uid


def local_account_id(platform: str, uid: str, enterprise_id: str = "") -> str:
    """本机只读账号卡片 ID：个人租户沿用旧格式，企业租户追加 ``@enterprise_id``。"""
    uid = str(uid or "").strip()
    eid = str(enterprise_id or "").strip()
    if not uid:
        return ""
    base = f"{platform}_local_{uid}"
    return f"{base}@{eid}" if eid else base


def find_matching_account(accounts, uid: str, enterprise_id: str = "", *,
                          ids=(), dedupe_key: str = "") -> dict | None:
    """按 uid + 企业租户精确匹配账号，避免同 UID 多租户互相串写。"""
    uid = str(uid or "").strip()
    eid = str(enterprise_id or "").strip()
    wanted_ids = {str(i) for i in ids if str(i or "").strip()}
    dk = str(dedupe_key or "").strip()
    rows = [a for a in (accounts or []) if isinstance(a, dict)]
    if uid:
        for a in rows:
            auid, aeid = account_identity(a)
            if auid == uid and aeid == eid:
                return a
        # 明确提供了 uid 时只认 (uid, enterprise_id)：绝不按 ID / dedupe_key 猜测租户。
        return None
    if dk:
        for a in rows:
            if str(a.get("dedupe_key") or "") == dk:
                return a
    if wanted_ids:
        for a in rows:
            if str(a.get("id") or a.get("account_id") or "") in wanted_ids:
                return a
    return None


def _clean_host(host: str) -> str:
    """把 domain 统一成纯主机名（去掉 http(s):// 前缀与首尾斜杠）。"""
    h = str(host or "").strip()
    if h.startswith("http"):
        h = h.split("//", 1)[-1]
    return h.strip("/")


_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
# 同一账号短期内的强制刷新记录：避免一次查询 / 并发请求把同一失效 token 连续续期多次
_LAST_FORCE_REFRESH: dict[tuple, tuple[tuple[str, ...], dict | None, float]] = {}
_FORCE_COOLDOWN = 30.0
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TTL = 20.0
# 统一走跨平台信任库回退，共享 sslctx 懒加载上下文（修复 PyInstaller 打包版 CA 路径失效）
_ssl_ctx = sslctx.default_context
_TOKEN_MARGIN = 120  # 距离过期不足 2 分钟即提前处理


_FILE_CACHE: dict[str, tuple] = {}
_LOCAL_AUTH_CACHE: dict[tuple[str, str], tuple] = {}
_STATE_DB_CACHE: dict[tuple[str, str], tuple[tuple, dict]] = {}
_DECRYPT_HELPER = r"""
import sys, json, multiprocessing as mp
payload = json.load(sys.stdin)
paths, root, key = payload["paths"], payload["root"], payload["key"]
sys.path.insert(0, root)
from wooldash import aesgcm
def dec(p):
    try:
        with open(p, "r", encoding="utf-8") as fh:
            env = json.load(fh)
        txt = aesgcm.decrypt_cockpit_envelope(env, key).decode("utf-8")
        return p, json.loads(txt)
    except Exception:
        return p, None
if __name__ == "__main__":
    ctx = mp.get_context("fork")
    with ctx.Pool(min(8, max(1, len(paths)))) as pool:
        res = pool.map(dec, paths)
    json.dump(res, sys.stdout)
"""


def _decrypt_many_serial(paths: list[str], key: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        from . import aesgcm
        for path in paths:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    env = json.load(fh)
                txt = aesgcm.decrypt_cockpit_envelope(env, key).decode("utf-8")
                out[str(path)] = json.loads(txt)
            except Exception:
                continue
    except Exception:
        pass
    return out


def _decrypt_many_parallel(paths: list[str], key: str) -> dict:
    """多进程并行解密账号文件（纯 Python AES 较慢，串行解密 8 个文件需要 6s+）。

    PyInstaller 冻结态下 sys.executable 是应用自身（Windows 上是 TokenDeck.exe），
    用 `-c` 拉起会把整个应用当 Python 再启动一次；Windows 也没有 fork，
    因此冻结态 / Windows 直接走串行解密。
    """
    import subprocess
    import sys
    if getattr(sys, "frozen", False) or os.name == "nt" or not hasattr(os, "fork"):
        return _decrypt_many_serial(paths, key)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        p = subprocess.run([sys.executable, "-c", _DECRYPT_HELPER],
                           input=json.dumps({"paths": paths, "root": root, "key": key}),
                           capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            data = json.loads(p.stdout or "[]")
            return {str(k): v for k, v in data if isinstance(v, dict)}
    except Exception:
        pass
    return _decrypt_many_serial(paths, key)


def _norm_ts(value) -> int:
    """统一成秒级时间戳（Cockpit 顶层 expires_at 是毫秒）。"""
    try:
        v = int(float(value or 0))
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    if v > 10 ** 11:
        v //= 1000
    return v


def _time_text_ts(value) -> int:
    """把库内保存的 `YYYY-MM-DD HH:MM:SS` 刷新时间转成时间戳。"""
    if isinstance(value, (int, float)):
        return _norm_ts(value)
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return _norm_ts(text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(text[:19] if fmt.startswith("%Y-%m-%dT") else text, fmt).timestamp())
        except ValueError:
            continue
    return 0


def _cred_rank(a: dict) -> tuple:
    """凭据新旧排序：访问过期时间 > 刷新过期时间 > 最近落库/文件时间。"""
    if not isinstance(a, dict):
        return (0, 0, 0, 0, 0)
    updated = int(a.get("refreshed_at") or a.get("last_refresh_time")
                  or a.get("local_mtime") or a.get("_mtime") or 0)
    return (
        int(a.get("expires_at") or 0),
        int(a.get("refresh_expires_at") or 0),
        updated,
        1 if a.get("access_token") else 0,
        1 if a.get("refresh_token") else 0,
    )


def _account_enterprise(data: dict, auth: dict, auth_inner: dict, profile_raw: dict,
                        *keys: str) -> str:
    """从 Cockpit 账号文件快照里提取 enterprise_id / enterprise_name。"""
    candidates = [
        data, profile_raw,
        auth.get("account") if isinstance(auth.get("account"), dict) else None,
        auth_inner.get("account") if isinstance(auth_inner.get("account"), dict) else None,
        auth, auth_inner,
    ]
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        for key in keys:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _account_last_refresh(data: dict, auth: dict, auth_inner: dict) -> int:
    for obj in (auth_inner, auth, data):
        if isinstance(obj, dict):
            ts = _norm_ts(obj.get("lastRefreshTime"))
            if ts:
                return ts
    return 0


def _account_from_data(data: dict, path: str) -> dict | None:
    if not isinstance(data, dict):
        return None
    auth = data.get("auth_raw") if isinstance(data.get("auth_raw"), dict) else {}
    auth_inner = auth.get("auth") if isinstance(auth.get("auth"), dict) else {}
    profile_raw = data.get("profile_raw") if isinstance(data.get("profile_raw"), dict) else {}
    token = str(data.get("access_token") or data.get("accessToken") or
                auth.get("accessToken") or auth_inner.get("accessToken") or "")
    refresh = str(data.get("refresh_token") or data.get("refreshToken") or
                  auth.get("refreshToken") or auth.get("refresh_token") or
                  auth_inner.get("refreshToken") or "")
    if not token:
        return None
    uid = str(data.get("uid")
              or (data.get("profile_raw") or {}).get("uid")
              or (auth.get("account") or {}).get("uid") or "")
    # 到期时间优先取顶层（Cockpit 刷新后写回的是最新值），其次 auth_raw，最后 JWT exp
    expires = _norm_ts(data.get("expires_at") or data.get("expiresAt"))
    if not expires:
        expires = _norm_ts(auth.get("expiresAt") or auth.get("expires_at"))
    if not expires:
        expires = transfer._jwt_exp(token)
    if not expires:
        try:
            inc = int(auth.get("expiresIn") or 0)
            if inc > 0:
                expires = int(time.time()) + inc
        except (TypeError, ValueError):
            expires = 0
    refresh_expires = _norm_ts(data.get("refresh_expires_at") or data.get("refreshExpiresAt"))
    if not refresh_expires and refresh:
        refresh_expires = transfer._jwt_exp(refresh)
    if not refresh_expires:
        refresh_expires = _norm_ts(auth.get("refreshExpiresAt") or auth.get("refresh_expires_at"))
    if not refresh_expires:
        try:
            inc = int(auth.get("refreshExpiresIn") or 0)
            if inc > 0:
                refresh_expires = int(time.time()) + inc
        except (TypeError, ValueError):
            refresh_expires = 0
    name = str(data.get("nickname") or data.get("email") or data.get("name") or
               os.path.splitext(os.path.basename(path))[0])
    return {
        "id": str(data.get("id") or os.path.splitext(os.path.basename(path))[0]),
        "name": name,
        "email": str(data.get("email") or ""),
        "access_token": token,
        "refresh_token": refresh or None,
        "uid": uid,
        "domain": str(data.get("domain") or auth.get("domain") or ""),
        "expires_at": expires,
        "refresh_expires_at": refresh_expires,
        "token_type": str(data.get("token_type") or data.get("tokenType") or
                          auth.get("tokenType") or "Bearer"),
        "cockpit_status": str(data.get("status") or ""),
        "quota_error": str(data.get("quota_query_last_error") or "")[:400],
        "profile_type": str(
            (profile_raw.get("type") if isinstance(profile_raw, dict) else "")
            or (auth.get("account") or {}).get("type") or data.get("profile_type") or ""
        ).strip(),
        "plan_type": str(data.get("plan_type") or "").strip(),
        "payment_type": str(data.get("payment_type") or "").strip(),
        "enterprise_id": _account_enterprise(data, auth, auth_inner, profile_raw, "enterprise_id", "enterpriseId"),
        "enterprise_name": _account_enterprise(data, auth, auth_inner, profile_raw, "enterprise_name", "enterpriseName"),
        "last_refresh_time": _account_last_refresh(data, auth, auth_inner),
        "source": "cockpit",
        "auth_raw": copy.deepcopy(auth) if auth else None,
        "profile_raw": copy.deepcopy(profile_raw) if profile_raw else None,
    }


def _parse_account(path: str, key: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            env = json.load(fh)
        data = json.loads(aesgcm.decrypt_cockpit_envelope(env, key))
    except Exception:
        return None
    return _account_from_data(data, path)


def _cockpit_accounts(platform: str, force: bool = False) -> list[dict]:
    """只读取 Cockpit 本地账号文件（仅用于用户主动“从 Cockpit 导入”时预览/导入，不作为默认账号来源）。"""
    dirname = PLATFORM_DIRS.get(platform)
    if not dirname:
        return []
    key = transfer._read_key()
    out = []
    if key:
        d = os.path.join(transfer.COCKPIT_DIR, dirname)
        paths = [p for p in sorted(glob.glob(os.path.join(d, "*.json"))) if not p.endswith(".bak")]
        decrypted: dict[str, dict] = {}
        todo: list[tuple[str, tuple]] = []
        for path in paths:
            try:
                st = os.stat(path)
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                _FILE_CACHE.pop(path, None)
                continue
            hit = _FILE_CACHE.get(path)
            if hit and hit[0] == sig:
                if hit[1]:
                    decrypted[path] = hit[1]
            else:
                todo.append((path, sig))
        if _FILE_CACHE:
            live_paths = set(paths)
            for stale in [p for p in _FILE_CACHE if os.path.dirname(p) == d and p not in live_paths]:
                _FILE_CACHE.pop(stale, None)
        if todo:
            got: dict[str, dict] = {}
            if len(todo) > 1:
                got = _decrypt_many_parallel([p for p, _ in todo], key)
            for path, sig in todo:
                data = got.get(path)
                if data is None:
                    try:
                        with open(path, "r", encoding="utf-8") as fh:
                            env = json.load(fh)
                        data = json.loads(aesgcm.decrypt_cockpit_envelope(env, key))
                    except Exception:
                        data = None
                if isinstance(data, dict):
                    _FILE_CACHE[path] = (sig, data)
                    decrypted[path] = data
        for path in paths:
            data = decrypted.get(path)
            if data:
                acc = _account_from_data(data, path)
                if acc:
                    out.append(acc)
    return out


def read_cockpit_accounts(platform: str, force: bool = False) -> list[dict]:
    """供“从 Cockpit 导入”显式调用：读取 Cockpit 账号文件，不进入默认账号列表。"""
    return _cockpit_accounts(platform, force=force)


def read_local_accounts(platform: str, force: bool = False) -> list[dict]:
    """供“本机账号”预览调用：只读官方客户端本地共享登录文件。"""
    return _local_client_accounts(platform, force=force)


def read_accounts(platform: str, force: bool = False, strict: bool = False) -> list[dict]:
    dirname = PLATFORM_DIRS.get(platform)
    if not dirname:
        return []
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(platform)
        if hit and not force and now - hit[0] < _TTL:
            return hit[1]
    local = _local_client_accounts(platform)
    imported = _imported(platform, strict=strict)
    _resolve_convert_rows(platform, imported)
    out = _merge_accounts(local, imported, now)
    _apply_account_context(platform, out)
    for a in out:
        a.pop("_mtime", None)
    with _LOCK:
        _CACHE[platform] = (now, out)
    return out


def clear_cache(platform: str | None = None):
    """清空账号内存缓存（互转/导入后使用）。"""
    with _LOCK:
        if platform:
            _CACHE.pop(platform, None)
        else:
            _CACHE.clear()
    _LOCAL_AUTH_CACHE.clear()
    _FILE_CACHE.clear()
    _STATE_DB_CACHE.clear()
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(platform)
    except Exception:
        pass


def _imported(platform: str, strict: bool = False) -> list[dict]:
    """通过 JSON 导入 / 账号互转保存在本工具库里的账号凭据。"""
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, platform)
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
        raw_reauth = bool(extra.get("reauth_required")) or str(extra.get("quota_error") or "") == REAUTH_REQUIRED
        out.append({
            "id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "dedupe_key": str(r.get("dedupe_key") or ""),
            "name": str(extra.get("name") or r.get("name") or r.get("uid") or r.get("account_id") or "账号"),
            "email": str(extra.get("email") or r.get("email") or ""),
            "access_token": token,
            "refresh_token": refresh or None,
            "token_type": str(r.get("token_type") or "Bearer"),
            "uid": str(r.get("uid") or ""),
            "domain": str(extra.get("domain") or ""),
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": int(r.get("refresh_expires_at") or extra.get("refresh_expires_at") or 0),
            "refreshed_at": _time_text_ts(extra.get("token_refreshed_at") or extra.get("refreshed_at")),
            "source": str(extra.get("source") or "json"),
            "from_platform": str(extra.get("from_platform") or ""),
            "from_uid": str(extra.get("from_uid") or ""),
            "converted_at": str(extra.get("converted_at") or ""),
            "profile_type": str(extra.get("profile_type") or ""),
            "plan_type": str(extra.get("plan_type") or ""),
            "payment_type": str(extra.get("payment_type") or ""),
            "enterprise_id": str(extra.get("enterprise_id") or ""),
            "enterprise_name": str(extra.get("enterprise_name") or ""),
            "last_refresh_time": int(extra.get("last_refresh_time") or 0),
            "quota_error": (REAUTH_REQUIRED if raw_reauth else str(extra.get("quota_error") or ""))[:400],
            "cockpit_status": "reauth_required" if raw_reauth else str(extra.get("cockpit_status") or ""),
            "auth_raw": copy.deepcopy(extra.get("auth_raw")) if isinstance(extra.get("auth_raw"), dict) else None,
            "profile_raw": copy.deepcopy(extra.get("profile_raw")) if isinstance(extra.get("profile_raw"), dict) else None,
            "quota_raw": copy.deepcopy(extra.get("quota_raw")) if isinstance(extra.get("quota_raw"), dict) else None,
            "usage_raw": copy.deepcopy(extra.get("usage_raw")) if isinstance(extra.get("usage_raw"), dict) else None,
            "dosage_notify": copy.deepcopy(extra.get("dosage_notify")) if isinstance(extra.get("dosage_notify"), dict) else None,
            "last_checkin_time": extra.get("last_checkin_time"),
            "checkin_streak": int(extra.get("checkin_streak") or 0),
            "checkin_rewards": copy.deepcopy(extra.get("checkin_rewards")),
            "checkin_dates": copy.deepcopy(extra.get("checkin_dates")),
            "streak_bonus_days": _as_int(extra.get("streak_bonus_days")),
            "streak_bonus_credit": _as_int(extra.get("streak_bonus_credit")),
        })
    return out


def _sync_raw_tokens(raw, acc: dict):
    """按账号最新令牌同步原始会话快照（auth_raw）内的令牌与有效期字段。"""
    if not isinstance(raw, dict):
        return raw
    if not (acc.get("access_token") or acc.get("refresh_token")):
        return raw
    try:
        from . import store
        return store._refresh_raw_tokens(
            raw, str(acc.get("access_token") or ""), str(acc.get("refresh_token") or ""),
            int(acc.get("expires_at") or 0), int(acc.get("refresh_expires_at") or 0),
            str(acc.get("token_type") or "Bearer"), str(acc.get("domain") or ""))
    except Exception:
        return raw


def _copy_creds(dst: dict, src: dict):
    """只同步登录凭据，不覆盖显示名 / 标签 / 账号 ID。"""
    for k in ("access_token", "refresh_token", "expires_at", "refresh_expires_at", "token_type"):
        if k in src:
            dst[k] = src.get(k)
    if src.get("domain"):
        dst["domain"] = src["domain"]
    if src.get("source"):
        dst["source"] = src.get("source")
    if src.get("last_refresh_time"):
        dst["last_refresh_time"] = src["last_refresh_time"]
    if src.get("enterprise_id"):
        dst["enterprise_id"] = src["enterprise_id"]
    if src.get("enterprise_name"):
        dst["enterprise_name"] = src["enterprise_name"]
    for k in ("profile_type", "plan_type", "payment_type"):
        if src.get(k) and not dst.get(k):
            dst[k] = src.get(k)
    if isinstance(dst.get("auth_raw"), dict) and (src.get("access_token") or src.get("refresh_token")):
        dst["auth_raw"] = _sync_raw_tokens(dst["auth_raw"], dst)


def save_account_raw_snapshot(platform: str, account: dict | None,
                              auth_raw: dict | None,
                              profile_raw: dict | None = None) -> bool:
    """把完整客户端会话快照保存到账号库，供后续切号保留目标账号原始字段。"""
    if not isinstance(auth_raw, dict) or not auth_raw:
        return False
    acc = account if isinstance(account, dict) else {}
    patch = {"auth_raw": copy.deepcopy(auth_raw)}
    if isinstance(profile_raw, dict) and profile_raw:
        patch["profile_raw"] = copy.deepcopy(profile_raw)
    elif isinstance(auth_raw.get("account"), dict):
        patch["profile_raw"] = copy.deepcopy(auth_raw["account"])
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, platform)
            aids = {str(acc.get("id") or ""), str(acc.get("account_id") or "")} - {""}
            dk = str(acc.get("dedupe_key") or "")
            uid, eid = account_identity(acc)
            row = next((r for r in rows if dk and str(r.get("dedupe_key") or "") == dk), None)
            if row is None and aids:
                cands = [r for r in rows if str(r.get("account_id") or "") in aids]
                if len(cands) == 1:
                    row = cands[0]
                elif cands:
                    row = next((r for r in cands if account_identity(r) == (uid, eid)), None)
            if row is None and uid:
                row = find_matching_account(rows, uid, eid)
            if row is None:
                return False
            return bool(store.update_imported_extra(
                conn, platform, patch,
                dedupe_key=str(row.get("dedupe_key") or "") or None,
                account_id=str(row.get("account_id") or "") or None,
            ))
        finally:
            conn.close()
    except Exception:
        return False


def _persist_imported(platform: str, acc: dict):
    """把已导入 / 互转覆盖层账号的新凭据回写本工具自己的库（不动 Cockpit 文件）。"""
    if not acc.get("dedupe_key"):
        return
    try:
        from . import store
        conn = store.connect()
        try:
            payload = {
                "access_token": acc.get("access_token") or "",
                "refresh_token": acc.get("refresh_token") or "",
                "token_type": acc.get("token_type") or "Bearer",
                "expires_at": int(acc.get("expires_at") or 0),
                "refresh_expires_at": int(acc.get("refresh_expires_at") or 0),
                "domain": acc.get("domain") or "",
                "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            extra_patch = {
                # 成功更新凭据后清除“需重新授权”标记。
                "reauth_required": False,
                "quota_error": "",
                "quota_error_message": "",
            }
            if acc.get("enterprise_id"):
                extra_patch["enterprise_id"] = str(acc.get("enterprise_id") or "")
            if acc.get("enterprise_name"):
                extra_patch["enterprise_name"] = str(acc.get("enterprise_name") or "")
            if acc.get("last_refresh_time"):
                extra_patch["last_refresh_time"] = int(acc.get("last_refresh_time") or 0)
            for rk in ("auth_raw", "profile_raw"):
                if isinstance(acc.get(rk), dict):
                    extra_patch[rk] = copy.deepcopy(acc[rk])
            payload["extra"] = extra_patch
            store.update_imported_token(conn, platform, payload,
                                        dedupe_key=acc.get("dedupe_key"), account_id=acc.get("id"))
        finally:
            conn.close()
    except Exception:
        pass


def _mark_reauth_required(platform: str, acc: dict, message: str = "") -> None:
    """记录凭据刷新被拒（Cockpit 口径：只有刷新被吊销才阻止切号）。"""
    msg = str(message or "登录已失效")[:300]
    acc["quota_error"] = REAUTH_REQUIRED
    acc["cockpit_status"] = "reauth_required"
    if not acc.get("dedupe_key"):
        return
    try:
        from . import store
        conn = store.connect()
        try:
            store.update_imported_extra(
                conn, platform,
                {"reauth_required": True, "quota_error": REAUTH_REQUIRED,
                 "quota_error_message": msg},
                dedupe_key=acc.get("dedupe_key"), account_id=acc.get("id"))
        finally:
            conn.close()
    except Exception:
        pass


def _clear_reauth_required(platform: str, acc: dict) -> None:
    """业务接口调用成功说明当前凭据仍可用：清除“需重新授权”标记。

    对齐 Cockpit ``apply_refresh_result``：手动额度 / 状态查询成功后会把
    ``quota_query_last_error`` 置空，账号即可重新参与切号与后台保活。
    """
    if not isinstance(acc, dict):
        return
    flagged = (str(acc.get("cockpit_status") or "").lower() in ("reauth", "reauth_required")
               or str(acc.get("quota_error") or "") == REAUTH_REQUIRED)
    if not flagged:
        return
    acc["quota_error"] = ""
    acc["cockpit_status"] = ""
    if not acc.get("dedupe_key"):
        return
    try:
        from . import store
        conn = store.connect()
        try:
            store.update_imported_extra(
                conn, platform,
                {"reauth_required": False, "quota_error": "", "quota_error_message": ""},
                dedupe_key=acc.get("dedupe_key"), account_id=acc.get("id"))
        finally:
            conn.close()
    except Exception:
        pass


def _sync_convert_credentials(dst: dict, src: dict | None, src_platform: str = "",
                              dst_platform: str = "") -> str:
    """按凭据新旧同步互转账号，避免旧 refresh_token 覆盖新登录态。

    - 来源更新：正向复制到互转覆盖层；
    - 目标侧刚刷新且来源是本工具账号库副本：反向回写来源，避免来源继续使用已轮换的旧 token；
    - 来源是官方客户端只读文件时不反向写文件。
    """
    if not isinstance(src, dict) or not src:
        return ""
    dst_rank, src_rank = _cred_rank(dst), _cred_rank(src)
    if src_rank > dst_rank and src.get("access_token"):
        _copy_creds(dst, src)
        dst["source"] = "convert"
        if dst_platform and dst.get("dedupe_key"):
            _persist_imported(dst_platform, dst)
        return "forward"
    if (dst_rank > src_rank and src_platform and src.get("dedupe_key")
            and src.get("source") not in ("local", "cockpit")):
        original_source = src.get("source")
        _copy_creds(src, dst)
        if original_source:
            src["source"] = original_source
        _persist_imported(src_platform, src)
        return "reverse"
    return ""


def _convert_source(src_plat: str, uid: str, enterprise_id: str = "") -> dict | None:
    """为一个互转账号挑选来源凭据：本地只读文件与工具内副本取更新鲜的一份。"""
    if not src_plat or not uid:
        return None
    eid = str(enterprise_id or "").strip()
    local = next((a for a in _local_client_accounts(src_plat)
                  if account_identity(a) == (uid, eid) and a.get("access_token")), None)
    imported = [a for a in _imported(src_plat)
                if a.get("source") != "convert" and account_identity(a) == (uid, eid)
                and (a.get("access_token") or a.get("refresh_token"))]
    best_imported = max(imported, key=_cred_rank) if imported else None
    if isinstance(local, dict) and isinstance(best_imported, dict):
        return local if _cred_rank(local) >= _cred_rank(best_imported) else best_imported
    return local or best_imported


def _resolve_convert_rows(platform: str, rows: list[dict]):
    """互转覆盖层跟随来源平台的最新凭据，修复 Cockpit 刷新 token 后覆盖层仍是旧 token 的问题。"""
    for r in rows:
        if r.get("source") != "convert":
            continue
        src_plat = str(r.get("from_platform") or "")
        uid = str(r.get("uid") or r.get("from_uid") or "")
        if not src_plat or not uid:
            continue
        src = _convert_source(src_plat, uid, account_enterprise(r))
        if src is None:
            continue
        _sync_convert_credentials(r, src, src_plat, dst_platform=platform)


def _acct_score(a: dict, now: float):
    exp = int(a.get("expires_at") or 0)
    live = 1 if (a.get("access_token") and (not exp or exp > now)) else 0
    refreshable = 1 if a.get("refresh_token") else 0
    # 同一 UID 同时存在多种来源时优先登录态更新鲜的一条（access/refresh 到期时间），
    # 到期时间相同再按来源优先级：本工具官方 OAuth > 用户主动从 Cockpit 导入的副本 > 互转副本 > 本地只读登录 > 普通导入
    src = str(a.get("source") or "")
    if src in ("oauth", "own"):
        own = 4
    elif src in ("cockpit_import", "json", "imported"):
        own = 3
    elif src == "convert":
        own = 2
    elif src == "local":
        own = 1
    else:
        own = 0
    return (live, refreshable, exp, int(a.get("refresh_expires_at") or 0),
            own, 1 if a.get("access_token") else 0)


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    """按 (UID, 企业租户) 去重；同一账号取登录态更新鲜的一条，并沿用本地已有的账号 ID。"""
    def _key(a: dict):
        uid, eid = account_identity(a)
        if uid:
            return ("uid", uid, eid)
        return ("id", str(a.get("id") or ""), "")

    merged: dict[tuple, dict] = {}
    for a in local:
        key = _key(a)
        if not key[1] or not a.get("access_token"):
            continue
        merged[key] = dict(a)
    for a in imported:
        key = _key(a)
        if not key[1] or not (a.get("access_token") or a.get("refresh_token")):
            continue
        cur = merged.get(key)
        if cur is None:
            merged[key] = dict(a)
            continue
        # 不再无条件用互转覆盖层覆盖目标本地登录态：谁更新鲜用谁，同时保留目标本地账号 ID
        if _acct_score(a, now) > _acct_score(cur, now):
            b = dict(a)
            b["id"] = cur.get("id") or a.get("id")
            for mk in ("profile_type", "plan_type", "payment_type", "enterprise_id", "enterprise_name"):
                if not b.get(mk) and cur.get(mk):
                    b[mk] = cur.get(mk)
            for mk in ("name", "email"):
                if not b.get(mk) and cur.get(mk):
                    b[mk] = cur.get(mk)
            for rk in ("auth_raw", "profile_raw"):
                if not b.get(rk) and isinstance(cur.get(rk), dict) and b.get("source") != "convert":
                    b[rk] = copy.deepcopy(cur[rk])
            _merge_supplemental_fields(b, cur)
            merged[key] = b
        else:
            for mk in ("profile_type", "plan_type", "payment_type", "enterprise_id", "enterprise_name"):
                if not cur.get(mk) and a.get(mk):
                    cur[mk] = a.get(mk)
            for rk in ("auth_raw", "profile_raw"):
                if not cur.get(rk) and isinstance(a.get(rk), dict):
                    cur[rk] = copy.deepcopy(a[rk])
            _merge_supplemental_fields(cur, a)
            if not cur.get("refresh_token") and a.get("refresh_token"):
                cur["refresh_token"] = a.get("refresh_token")
                cur["refresh_expires_at"] = a.get("refresh_expires_at") or 0
                # 借用了导入副本的续期凭据后，账号应继续按可续期来源处理，
                # 不能停留在只读的 local 分支里导致后续无法刷新/回写。
                for ck in ("dedupe_key", "from_platform", "from_uid", "converted_at"):
                    if a.get(ck):
                        cur[ck] = a.get(ck)
                if a.get("source"):
                    cur["source"] = a.get("source")
    return list(merged.values())


_SUPPLEMENTAL_FIELDS = (
    "quota_raw", "usage_raw", "dosage_notify", "payment_type", "plan_type",
    "profile_type", "enterprise_name", "last_checkin_time", "checkin_streak",
    "checkin_rewards", "checkin_dates", "streak_bonus_days", "streak_bonus_credit",
)


def _merge_supplemental_fields(dst: dict, src: dict) -> None:
    """同账号合并资料/额度快照，凭据仍由调用方按新旧单独决定。"""
    if not isinstance(dst, dict) or not isinstance(src, dict):
        return
    for key in _SUPPLEMENTAL_FIELDS:
        value = src.get(key)
        if value not in (None, "", {}, []) and dst.get(key) in (None, "", {}, []):
            dst[key] = copy.deepcopy(value)
    if isinstance(src.get("profile_raw"), dict) and not isinstance(dst.get("profile_raw"), dict):
        dst["profile_raw"] = copy.deepcopy(src["profile_raw"])


def _apply_account_context(platform: str, accounts: list[dict]) -> None:
    """把最近一次额度刷新得到的资料/用量补回本地只读与导入账号。"""
    if not accounts:
        return
    try:
        from . import store
        conn = store.connect()
        try:
            by_platform = store.wb_account_context(conn).get(platform) or {}
        finally:
            conn.close()
    except Exception:
        return
    if not isinstance(by_platform, dict):
        return
    for acc in accounts:
        uid, eid = account_identity(acc)
        if not uid:
            continue
        patch = by_platform.get(store._wb_context_key(uid, eid))
        if not isinstance(patch, dict):
            patch = by_platform.get(store._wb_context_key(uid, "")) or {}
        if not isinstance(patch, dict):
            continue
        _merge_supplemental_fields(acc, patch)
        for key in ("name", "email"):
            if patch.get(key):
                acc[key] = str(patch[key])


def find_account(platform: str, account_id: str, force: bool = True) -> dict | None:
    for a in read_accounts(platform, force=force):
        if a["id"] == account_id:
            return a
    return None


def uid_map(force: bool = False) -> dict[tuple[str, str], str]:
    """WorkBuddy 四端 (platform, account_id) -> uid 映射（供去重/当前账号/概览共用）。"""
    out: dict[tuple[str, str], str] = {}
    for plat in SUPPORTED:
        try:
            rows = read_accounts(plat, force=force)
        except Exception:
            continue
        for a in rows:
            aid = str(a.get("id") or a.get("account_id") or "")
            uid = str(a.get("uid") or "")
            if aid and uid:
                out[(plat, aid)] = uid
    return out


def identity_map(force: bool = False) -> dict[tuple[str, str], tuple[str, str]]:
    """WorkBuddy 四端 (platform, account_id) -> (uid, enterprise_id) 映射。"""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for plat in SUPPORTED:
        try:
            rows = read_accounts(plat, force=force)
        except Exception:
            continue
        for a in rows:
            aid = str(a.get("id") or a.get("account_id") or "")
            uid, eid = account_identity(a)
            if aid and uid:
                out[(plat, aid)] = (uid, eid)
    return out


def _refresh_convert_from_source(platform: str, acc: dict) -> bool:
    src_plat = str(acc.get("from_platform") or "")
    uid = str(acc.get("uid") or acc.get("from_uid") or "")
    src = _convert_source(src_plat, uid, account_enterprise(acc))
    if src is None:
        return False
    return _sync_convert_credentials(acc, src, src_plat, dst_platform=platform) == "forward"


def _reload_local_account(platform: str, acc: dict) -> bool:
    """本地官方客户端账号：只读重新读取共享登录文件，绝不调用刷新接口。"""
    uid, eid = account_identity(acc)
    match = None
    for a in _local_client_accounts(platform, force=True):
        if a.get("id") == acc.get("id") or (uid and account_identity(a) == (uid, eid)):
            match = a
            break
    if not match:
        return False
    before = (acc.get("access_token"), acc.get("refresh_token"), int(acc.get("expires_at") or 0))
    _copy_creds(acc, match)
    for rk in ("auth_raw", "profile_raw"):
        if isinstance(match.get(rk), dict):
            acc[rk] = copy.deepcopy(match[rk])
    acc["source"] = "local"
    acc["quota_error"] = ""
    acc["cockpit_status"] = ""
    return (acc.get("access_token"), acc.get("refresh_token"), int(acc.get("expires_at") or 0)) != before


SHARED_AUTH_DIR = os.path.join(ospaths.shared_data_base(), "CodeBuddyExtension", "Data", "Public", "auth")
SHARED_AUTH_FILES = {
    # 新版桌面端把本机登录态迁到 ~/.workbuddy/auth/workbuddy-desktop.info，旧版仍可能写在共享目录。
    # Tencent-Cloud.genie-ide-cn@codebuddycn.info 属于 CodeBuddy CN 扩展账号，不能归到 WorkBuddy。
    "workbuddy": ("workbuddy-desktop.info",),
    "workbuddy_ai": ("workbuddy-desktop-ai.info",),
    "codebuddy_cn": ("Tencent-Cloud.genie-ide-cn@codebuddycn.info", "Tencent-Cloud.coding-copilot.info"),
    # coding-copilot.info 实际写入的是国内 workbuddy.cn 账号，不能作为国际版 CodeBuddy 的本地登录来源
    "codebuddy": ("Tencent-Cloud.genie-ide.info",),
}
# 官方桌面客户端自己的认证文件（用户本机直接登录的工作台，不经过 Cockpit）
LOCAL_AUTH_PATHS = {
    "workbuddy": (os.path.expanduser("~/.workbuddy/auth/workbuddy-desktop.info"),),
    "workbuddy_ai": (
        os.path.expanduser("~/.workbuddy-ai/auth/workbuddy-desktop-ai.info"),
        # 兼容旧版国际版客户端曾使用的文件名
        os.path.expanduser("~/.workbuddy-ai/auth/workbuddy-desktop.info"),
    ),
}


def _auth_instance_in_use(path: str) -> bool:
    """新版客户端实例登录文件已启用（含迁移/登出标记）时，不再回退读取共享目录里的旧副本。"""
    try:
        return (os.path.exists(path) or os.path.exists(path + ".migrated")
                or os.path.exists(path + ".logged-out"))
    except OSError:
        return False


def _local_auth_paths(platform: str) -> list[str]:
    """该平台官方客户端本地登录文件（桌面实例文件与共享扩展文件）。

    WorkBuddy 桌面端 5.13 起把登录态迁到实例目录；实例登录文件/迁移标记/登出标记
    任一存在时只读实例文件，避免登出或迁移后重新复活共享目录里的旧副本。
    """
    instance = [p for p in LOCAL_AUTH_PATHS.get(platform, ()) if p]
    shared = [os.path.join(SHARED_AUTH_DIR, n) for n in SHARED_AUTH_FILES.get(platform, ())]
    if platform in ("workbuddy", "workbuddy_ai"):
        active = [p for p in instance if _auth_instance_in_use(p)]
        paths = active[:1] if active else shared
    else:
        paths = instance + shared
    seen, out = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _auth_logged_out(path: str) -> bool:
    try:
        return os.path.exists(path + ".logged-out")
    except OSError:
        return False


def _jwt_sub(token: str) -> str:
    try:
        return str(transfer._jwt_claims(token).get("sub") or "").strip()
    except Exception:
        return ""


def _first_text(obj, keys) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _desktop_nested_access(data: dict) -> str:
    auth = data.get("auth")
    if isinstance(auth, dict):
        return _first_text(auth, ("accessToken", "access_token"))
    return ""


def _parse_local_access_token_value(value) -> str:
    """兼容扁平 / 嵌套 auth / session / data 包装的本地 access token。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        for item in value:
            tok = _parse_local_access_token_value(item)
            if tok:
                return tok
        return ""
    if isinstance(value, dict):
        nested = _desktop_nested_access(value)
        if nested:
            return nested
        direct = _first_text(value, ("token", "access_token", "accessToken"))
        if direct:
            return direct
        for key in ("session", "data"):
            sub = value.get(key)
            if isinstance(sub, (dict, list)):
                tok = _parse_local_access_token_value(sub)
                if tok:
                    return tok
    return ""


def _desktop_auth_fields(data: dict, platform: str = "", token_uid: str = "") -> dict:
    """解析官方桌面端登录文件字段。

    新版会话是嵌套的 ``auth`` 对象：access/refresh/expiry/domain 只从该对象读取，
    不与顶层旧登录的字段拼接（否则会把新 access 与旧 refresh/过期时间混用）。
    旧版扁平会话继续从顶层读取并兼容 account 字段。
    """
    if not isinstance(data, dict):
        return {}
    auth_obj = data.get("auth") if isinstance(data.get("auth"), dict) else None
    nested = bool(_desktop_nested_access(data)) or (
        auth_obj is not None and not _first_text(data, ("token", "access_token", "accessToken"))
    )
    auth = auth_obj if (nested and auth_obj is not None) else data
    account = data.get("account") if isinstance(data.get("account"), dict) else data

    def identity(*keys: str) -> str:
        if nested:
            return _first_text(account, keys)
        return _first_text(data, keys) or _first_text(account, keys)

    raw_token = _parse_local_access_token_value(data) if nested else (
        _first_text(data, ("token", "access_token", "accessToken"))
        or _parse_local_access_token_value(data)
    )
    uid = (identity("uid")
           or _first_text(data.get("account") if isinstance(data.get("account"), dict) else {}, ("id",))
           or token_uid)
    access_token = raw_token
    uid_from_token = ""
    # CodeBuddy CN 的嵌套 grant 是 opaque token，不能按 '+' 切分；旧版扁平会话的
    # access_token 形如 ``uid+token``，只切第一个 '+' 并保留 token 自身剩余的 '+'.
    can_split = not (nested and platform in ("codebuddy_cn", "codebuddy"))
    if access_token and can_split and "+" in access_token:
        prefix, suffix = access_token.split("+", 1)
        prefix, suffix = prefix.strip(), suffix.strip()
        if suffix:
            uid_from_token = prefix
            access_token = suffix
    if not uid:
        uid = uid_from_token or _jwt_sub(access_token)
    refresh = _first_text(auth, ("refreshToken", "refresh_token"))
    exp_raw = auth.get("expiresAt") if isinstance(auth, dict) else None
    if exp_raw in (None, ""):
        exp_raw = auth.get("expires_at") if isinstance(auth, dict) else None
    exp = _norm_ts(exp_raw)
    if not exp and access_token:
        exp = transfer._jwt_exp(access_token) or 0
    if not exp:
        try:
            inc = int(auth.get("expiresIn") or 0) if isinstance(auth, dict) else 0
            if inc > 0:
                exp = int(time.time()) + inc
        except (TypeError, ValueError):
            exp = 0
    rexp_raw = auth.get("refreshExpiresAt") if isinstance(auth, dict) else None
    if rexp_raw in (None, ""):
        rexp_raw = auth.get("refresh_expires_at") if isinstance(auth, dict) else None
    rexp = _norm_ts(rexp_raw)
    if not rexp and refresh:
        rexp = transfer._jwt_exp(refresh) or 0
    if not rexp:
        try:
            inc = int(auth.get("refreshExpiresIn") or 0) if isinstance(auth, dict) else 0
            if inc > 0:
                rexp = int(time.time()) + inc
        except (TypeError, ValueError):
            rexp = 0
    nickname = identity("nickname", "name", "label")
    email = identity("email") or _first_text(auth, ("email",))
    phone = (_first_text(account, ("phoneNumber", "phone"))
             or _first_text(data, ("phoneNumber", "phone")))
    name = nickname or phone or email or ""
    enterprise_id = identity("enterpriseId", "enterprise_id")
    enterprise_name = identity("enterpriseName", "enterprise_name")
    profile_raw = data.get("profile_raw") if isinstance(data.get("profile_raw"), dict) else {}
    profile_type = (identity("type") or _first_text(account, ("accountType", "account_type"))
                    or _first_text(profile_raw, ("type",)))
    last_section = auth_obj if auth_obj is not None else data
    last_refresh = _norm_ts(last_section.get("lastRefreshTime")) if isinstance(last_section, dict) else 0
    domain = _first_text(auth, ("domain",))
    if not domain and nested:
        domain = _first_text(account, ("domain",))
    return {
        "uid": uid,
        "name": name,
        "email": email,
        "access_token": access_token,
        "refresh_token": refresh or None,
        "refresh_expires_at": rexp,
        "expires_at": exp,
        "token_type": _first_text(auth, ("tokenType", "token_type")) or "Bearer",
        "domain": domain,
        "profile_type": profile_type,
        "plan_type": _first_text(data, ("plan_type",)) or _first_text(account, ("planType",)),
        "payment_type": _first_text(data, ("payment_type",)),
        "enterprise_id": enterprise_id,
        "enterprise_name": enterprise_name,
        "last_refresh_time": last_refresh,
    }


def _read_shared_auth_uid(path: str, platform: str = "") -> str:
    """只取本地登录文件中的当前账号 UID；兼容嵌套 auth / 旧版 uid+token / JWT sub。"""
    if not path or _auth_logged_out(path) or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except Exception:
        # 某些旧版客户端直接把裸 ``uid+JWT`` 或 JWT 写进登录文件
        tok = raw
        if "+" in tok:
            prefix, suffix = tok.split("+", 1)
            if prefix.strip() and suffix.strip():
                return prefix.strip()
            tok = suffix.strip()
        return _jwt_sub(tok)
    if not isinstance(data, dict):
        return ""
    creds = _desktop_auth_fields(data, platform=platform)
    uid = str(creds.get("uid") or "").strip()
    if uid:
        return uid
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    return str(acct.get("uid") or data.get("uid") or "").strip()


def _parse_shared_auth_file(path: str, platform: str = "") -> tuple[str, dict] | None:
    """只读解析官方客户端写出的本地登录文件（不刷新、不改写）。"""
    if _auth_logged_out(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except Exception:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        # 官方旧版/极简登录文件可能直接写入裸 token（含 ``uid+token``）；JSON 文件缺 token 时
        # 仍由下方 _desktop_auth_fields 判定，不能把整段 JSON 当作凭据。
        tok = raw.strip()
        if not tok:
            return None
        data = {"access_token": tok}
    if not isinstance(data, dict):
        return None
    if wb_desktop_crypto.contains_encrypted_wrapper(data):
        decoded = wb_desktop_crypto.decode_session(data, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded, dict):
            return None
        data = decoded
    creds = _desktop_auth_fields(data, platform=platform)
    token = str(creds.get("access_token") or "")
    if not token:
        # 桌面客户端会把凭据写成 {"$wbEncrypted": ...} 对象，不能当明文 Bearer 使用
        return None
    uid = str(creds.get("uid") or "").strip()
    if not uid:
        creds = dict(creds, uid="")
    name = str(creds.get("name") or "").strip()
    if not name or name == uid:
        # 桌面客户端把昵称加密保存在 auth 文件里，账号快照里仍有明文昵称
        snap_path = os.path.join(os.path.dirname(os.path.dirname(path)), "storage", "skeleton", "account-snapshot.json")
        try:
            with open(snap_path, "r", encoding="utf-8") as fh:
                snap = json.load(fh)
            primary = snap.get("primary") if isinstance(snap, dict) else None
            if isinstance(primary, dict) and str(primary.get("uid") or "") == uid:
                snap_name = str(primary.get("nickname") or primary.get("email") or "").strip()
                if snap_name:
                    name = snap_name
        except Exception:
            pass
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    if not name:
        name = _first_text(acct, ("uin",)) or _first_text(data, ("uin",)) or uid
    if not name:
        # 没有 uid/昵称时仍返回一个可展示名称
        name = uid or "账号"
    creds["name"] = name
    creds["auth_raw"] = copy.deepcopy(data)
    creds["profile_raw"] = copy.deepcopy(acct) if isinstance(acct, dict) and acct else None
    return uid, creds


def _read_shared_auth_file(path: str, platform: str = "", *, force: bool = False) -> tuple[str, dict] | None:
    """带 mtime 缓存的本地登录文件解析（含 WorkBuddy 桌面端加密字段解密）。"""
    # .logged-out 标记不在登录文件本身内，必须先于缓存判断，避免退出后仍命中旧缓存。
    if _auth_logged_out(path):
        _LOCAL_AUTH_CACHE.pop((path, platform), None)
        return None
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    key = (path, platform)
    now = time.time()
    hit = _LOCAL_AUTH_CACHE.get(key)
    if not force and hit and hit[0] == sig and (hit[1] is not None or now - float(hit[2] or 0) < 30.0):
        return hit[1]
    result = _parse_shared_auth_file(path, platform)
    if result is not None or now - float((hit[2] if hit else 0) or 0) >= 5.0:
        _LOCAL_AUTH_CACHE[key] = (sig, result, now)
    return result


def _codebuddy_state_db_candidates(platform: str) -> list[str]:
    if STATE_DB_OVERRIDE is not None:
        return list(STATE_DB_OVERRIDE.get(platform) or ())
    try:
        from . import codebuddy_switch
        return list(codebuddy_switch._db_candidates(platform))
    except Exception:
        return []


def _state_db_local_account(platform: str, now: float) -> dict | None:
    """读取 WorkBuddy Code state.vscdb 里当前登录会话（对齐 Cockpit 本地登录来源）。"""
    if platform not in ("codebuddy_cn", "codebuddy"):
        return None
    for db_path in _codebuddy_state_db_candidates(platform):
        if not db_path or not os.path.isfile(db_path):
            continue
        try:
            st = os.stat(db_path)
            sig_parts = [st.st_mtime_ns, st.st_size]
            for suffix in ("-wal", "-shm"):
                try:
                    st2 = os.stat(db_path + suffix)
                    sig_parts.extend([st2.st_mtime_ns, st2.st_size])
                except OSError:
                    sig_parts.extend([0, 0])
            sig = tuple(sig_parts)
        except OSError:
            continue
        cache_key = (platform, db_path)
        hit = _STATE_DB_CACHE.get(cache_key)
        if hit and hit[0] == sig:
            cached = copy.deepcopy(hit[1])
            cached["_mtime"] = st.st_mtime
            return cached
        try:
            from . import codebuddy_switch
            session = codebuddy_switch._read_session(db_path, platform)
        except Exception:
            continue
        if not isinstance(session, dict):
            continue
        try:
            creds = _desktop_auth_fields(session, platform=platform)
        except Exception:
            continue
        token = str(creds.get("access_token") or "").strip()
        uid = str(creds.get("uid") or "").strip()
        if not token or not uid:
            continue
        try:
            mtime = os.path.getmtime(db_path)
        except OSError:
            mtime = 0
        acct = session.get("account") if isinstance(session.get("account"), dict) else {}
        name = (str(creds.get("name") or "").strip()
                or str(acct.get("nickname") or acct.get("label") or acct.get("email") or "").strip()
                or uid)
        exp = int(creds.get("expires_at") or 0)
        profile_type = str(creds.get("profile_type") or "").strip()
        if not profile_type:
            profile_type = "enterprise" if str(creds.get("enterprise_id") or "").strip() else "personal"
        item = {
            "id": local_account_id(platform, uid, str(creds.get("enterprise_id") or "")),
            "name": name,
            "email": str(creds.get("email") or ""),
            "access_token": token,
            "refresh_token": creds.get("refresh_token"),
            "token_type": creds.get("token_type") or "Bearer",
            "uid": uid,
            "domain": creds.get("domain") or "",
            "expires_at": exp,
            "refresh_expires_at": int(creds.get("refresh_expires_at") or 0),
            "cockpit_status": "expired" if (exp and exp <= now) else "",
            "quota_error": "",
            "profile_type": profile_type,
            "plan_type": creds.get("plan_type") or "",
            "payment_type": creds.get("payment_type") or "",
            "enterprise_id": creds.get("enterprise_id") or "",
            "enterprise_name": creds.get("enterprise_name") or "",
            "last_refresh_time": int(creds.get("last_refresh_time") or 0),
            "source": "local",
            "_mtime": mtime,
            "auth_raw": copy.deepcopy(session),
            "profile_raw": copy.deepcopy(acct) if acct else None,
        }
        _STATE_DB_CACHE[cache_key] = (sig, copy.deepcopy(item))
        return item
    return None


def _local_client_accounts(platform: str, force: bool = False) -> list[dict]:
    """默认账号来源：只读取官方客户端写出的本地共享登录文件（不读 Cockpit 文件）。

    同一平台多个共享文件时按 (UID, 企业租户) 归并，保留过期时间更新的一条；只读，不改写文件。
    """
    now = time.time()
    picked: dict[tuple[str, str], dict] = {}
    for path in _local_auth_paths(platform):
        parsed = _read_shared_auth_file(path, platform=platform, force=force)
        if not parsed:
            continue
        uid, creds = parsed
        exp = int(creds.get("expires_at") or 0)
        if not uid or not creds.get("access_token"):
            continue
        eid = str(creds.get("enterprise_id") or "").strip()
        key = (uid, eid)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        cur = picked.get(key)
        if cur and (int(cur.get("expires_at") or 0), cur.get("_mtime") or 0) >= (exp, mtime):
            continue
        picked[key] = {
            "id": local_account_id(platform, uid, eid),
            "name": creds.get("name") or uid,
            "email": creds.get("email") or "",
            "access_token": creds.get("access_token"),
            "refresh_token": creds.get("refresh_token"),
            "token_type": creds.get("token_type") or "Bearer",
            "uid": uid,
            "domain": creds.get("domain") or "",
            "expires_at": exp,
            "refresh_expires_at": int(creds.get("refresh_expires_at") or 0),
            "cockpit_status": "expired" if (exp and exp <= now) else "",
            "quota_error": "",
            "profile_type": creds.get("profile_type") or "",
            "plan_type": creds.get("plan_type") or "",
            "payment_type": creds.get("payment_type") or "",
            "enterprise_id": creds.get("enterprise_id") or "",
            "enterprise_name": creds.get("enterprise_name") or "",
            "last_refresh_time": int(creds.get("last_refresh_time") or 0),
            "source": "local",
            "_mtime": mtime,
        }
        for rk in ("auth_raw", "profile_raw"):
            if isinstance(creds.get(rk), dict):
                picked[key][rk] = copy.deepcopy(creds[rk])
    if platform in ("codebuddy_cn", "codebuddy"):
        try:
            state_acc = _state_db_local_account(platform, now)
        except Exception:
            state_acc = None
        if state_acc:
            uid = str(state_acc.get("uid") or "")
            eid = str(state_acc.get("enterprise_id") or "").strip()
            key = (uid, eid)
            cur = picked.get(key)
            if cur is None or (int(state_acc.get("expires_at") or 0),
                               state_acc.get("_mtime") or 0) > (
                                   int(cur.get("expires_at") or 0), cur.get("_mtime") or 0):
                picked[key] = state_acc
    out = []
    for a in picked.values():
        out.append(a)
    return out


def local_client_uid(platform: str) -> str:
    """返回官方客户端本地共享登录文件里最近更新的账号 UID（跳过已退出登录的文件）。"""
    best_uid, best_mtime = "", -1.0
    for path in _local_auth_paths(platform):
        uid = _read_shared_auth_uid(path, platform=platform)
        if not uid:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        if uid and mtime > best_mtime:
            best_uid, best_mtime = uid, mtime
    return best_uid


def current_local_identity(platform: str) -> tuple[str, str]:
    """返回本机客户端当前登录的 (uid, enterprise_id)（只读，跳过已登出文件）。"""
    best_uid, best_eid, best_mtime = "", "", -1.0
    for path in _local_auth_paths(platform):
        parsed = _read_shared_auth_file(path, platform=platform)
        if not parsed:
            continue
        uid, creds = parsed
        if not uid:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        if mtime > best_mtime:
            best_uid, best_eid = uid, str(creds.get("enterprise_id") or "").strip()
            best_mtime = mtime
    if best_uid:
        return best_uid, best_eid
    if platform in ("codebuddy_cn", "codebuddy"):
        try:
            acc = _state_db_local_account(platform, time.time())
        except Exception:
            acc = None
        if isinstance(acc, dict) and acc.get("uid"):
            return str(acc["uid"]), str(acc.get("enterprise_id") or "").strip()
    return "", ""


def desktop_session_owned(platform: str, acc: dict, running=None) -> bool:
    """桌面客户端是否持有该账号的共享会话（供 Token Keeper 跳过并发轮换）。

    对齐 Cockpit ``desktop_owns_session``：客户端运行中、共享登录文件属于同一
    账号且含 refresh_token 时，只有账号库存在独立且更晚的刷新时间才允许后台续期。
    判断不了（未运行 / 无本机登录 / 读取异常）时返回 False，不阻塞正常保活。
    """
    if platform not in SUPPORTED or not isinstance(acc, dict):
        return False
    uid, eid = account_identity(acc)
    if not uid:
        return False
    local = None
    try:
        for row in _local_client_accounts(platform, force=True):
            if account_identity(row) == (uid, eid):
                local = row
                break
    except Exception:
        return False
    if not local or not str(local.get("refresh_token") or "").strip():
        return False
    if running is None:
        try:
            from . import sessions
            running = sessions._client_running(platform)
        except Exception:
            running = False
    if not running:
        return False
    stored_last = _time_text_ts(acc.get("last_refresh_time"))
    local_last = _time_text_ts(local.get("last_refresh_time"))
    stored_is_newer = bool(stored_last and local_last and stored_last > local_last)
    separate = (
        str(acc.get("access_token") or "") != str(local.get("access_token") or "")
        and bool(str(acc.get("refresh_token") or "").strip())
        and str(acc.get("refresh_token") or "") != str(local.get("refresh_token") or "")
    )
    return not (stored_is_newer and separate)


def _reload_imported_latest(platform: str, acc: dict) -> bool:
    if not acc.get("dedupe_key"):
        return False
    cur = next((a for a in _imported(platform) if a.get("dedupe_key") == acc.get("dedupe_key")), None)
    if not cur:
        return False
    if int(cur.get("expires_at") or 0) < int(acc.get("expires_at") or 0):
        return False
    before = (acc.get("access_token"), acc.get("refresh_token"), acc.get("expires_at"))
    _copy_creds(acc, cur)
    for rk in ("auth_raw", "profile_raw"):
        if isinstance(cur.get(rk), dict):
            acc[rk] = copy.deepcopy(cur[rk])
    acc["source"] = cur.get("source") or "json"
    if cur.get("quota_error"):
        acc["quota_error"] = cur.get("quota_error")
    return (acc.get("access_token"), acc.get("refresh_token"), acc.get("expires_at")) != before


def _refresh_token(platform: str, acc: dict) -> dict | None:
    """用 refresh_token 换新 access_token（字段兼容 Cockpit 的刷新响应结构）。"""
    cfg = REFRESH_CFG.get(platform)
    refresh = str(acc.get("refresh_token") or "")
    if not cfg or not refresh:
        return None
    url, source = cfg
    host = acc.get("domain") or ("copilot.tencent.com" if platform == "codebuddy_cn" else "") or DEFAULT_HOST.get(platform) or ""
    host = _clean_host(host)
    headers = {
        "Authorization": f"Bearer {acc.get('access_token') or ''}",
        "X-Refresh-Token": refresh,
        "X-Auth-Refresh-Source": source,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": _UA,
    }
    if platform == "codebuddy_cn":
        eid = str(acc.get("enterprise_id") or "").strip()
        if eid:
            # IDE 会把登录后选定企业的续期请求限定到该租户；个人登录无这两个请求头。
            headers["X-Enterprise-Id"] = eid
            headers["X-Tenant-Id"] = eid
    if host:
        headers["X-Domain"] = host
        headers["Origin"] = f"https://{host}"
        headers["Referer"] = f"https://{host}/"
    req = urllib.request.Request(url, data=b"{}", method="POST", headers=headers)
    http_status = 0
    try:
        with urllib.request.urlopen(req, timeout=20, context=_ssl_ctx()) as r:
            http_status = int(getattr(r, "status", 200) or 200)
            body = json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        http_status = int(e.code or 0)
        try:
            body = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            body = {}
    except Exception as exc:
        acc["_wb_refresh_failure"] = {"kind": "network", "message": f"网络请求失败：{exc}"}
        return None
    if not isinstance(body, dict):
        acc["_wb_refresh_failure"] = {"kind": "transient", "message": "刷新响应格式异常"}
        return None
    try:
        code = int(body.get("code", -1))
    except (TypeError, ValueError):
        code = -1
    data = body.get("data")
    if code not in (0, 200) or not isinstance(data, dict):
        msg = str(body.get("message") or body.get("msg") or body.get("error_msg") or body.get("error") or "").strip()
        lower = msg.lower().replace("_", " ")
        rejected = (code == 12153 or "invalid grant" in lower
                    or ("refresh" in lower and any(w in lower for w in ("revoked", "expired", "invalid"))))
        auth = http_status in (401, 403) or is_auth_message(msg) or rejected
        acc["_wb_refresh_failure"] = {"kind": "auth" if auth else "transient",
                                      "message": msg or f"刷新接口返回异常（http={http_status} code={code}）"}
        return None
    access = str(data.get("accessToken") or data.get("access_token") or "")
    if not access:
        acc["_wb_refresh_failure"] = {"kind": "transient", "message": "刷新响应缺少 access_token"}
        return None
    acc.pop("_wb_refresh_failure", None)
    new_refresh = str(data.get("refreshToken") or data.get("refresh_token") or refresh)
    rotated = bool(new_refresh and refresh and new_refresh != refresh)
    exp = _norm_ts(data.get("expiresAt") or data.get("expires_at"))
    if not exp:
        try:
            inc = int(data.get("expiresIn") or data.get("expires_in") or 0)
            if inc > 0:
                exp = int(time.time()) + inc
        except (TypeError, ValueError):
            exp = 0
    if not exp:
        exp = transfer._jwt_exp(access) or int(acc.get("expires_at") or 0)
    rexp = _norm_ts(data.get("refreshExpiresAt") or data.get("refresh_expires_at"))
    if not rexp:
        rexp = transfer._jwt_exp(new_refresh)
    if not rexp:
        try:
            inc = int(data.get("refreshExpiresIn") or data.get("refresh_expires_in") or 0)
            if inc > 0:
                rexp = int(time.time()) + inc
        except (TypeError, ValueError):
            rexp = 0
    if not rexp and not rotated:
        rexp = int(acc.get("refresh_expires_at") or 0)
    return {
        "access_token": access,
        "refresh_token": new_refresh,
        "expires_at": exp,
        "refresh_expires_at": rexp,
        "token_type": str(data.get("tokenType") or data.get("token_type") or "Bearer"),
        "domain": str(data.get("domain") or acc.get("domain") or ""),
        "last_refresh_time": int(time.time()),
    }


def _adopt_newer_local_login(platform: str, acc: dict) -> bool:
    """续期前先看本机同平台是否已有同 UID 且更新的登录态。

    官方客户端可能已经切换或续期过该账号；优先采用更新的 access/refresh token，
    避免拿着旧 refresh_token 再续期一次导致新登录态被轮换失效。
    """
    uid = str(acc.get("uid") or "").strip()
    if not uid or acc.get("source") == "local":
        return False
    cur_exp = int(acc.get("expires_at") or 0)
    cur_rexp = int(acc.get("refresh_expires_at") or 0)
    cur_refresh = str(acc.get("refresh_token") or "")
    cur_access = str(acc.get("access_token") or "")
    cur_ent = str(acc.get("enterprise_id") or "").strip()
    cur_last = int(acc.get("last_refresh_time") or 0)
    now = time.time()
    best = None
    best_rank = None
    for c in _local_client_accounts(platform, force=True):
        if str(c.get("uid") or "").strip() != uid:
            continue
        if not c.get("refresh_token"):
            continue
        c_ent = str(c.get("enterprise_id") or "").strip()
        # 同一 UID 在不同企业下是不同登录身份，不能互用凭据（含空租户与非空租户不匹配）。
        if cur_ent != c_ent:
            continue
        cexp = int(c.get("expires_at") or 0)
        crexp = int(c.get("refresh_expires_at") or 0)
        file_mtime = float(c.get("_mtime") or 0)
        refreshed_ts = int(acc.get("refreshed_at") or 0)
        c_last = int(c.get("last_refresh_time") or 0)
        access_better = bool(c.get("access_token")) and cexp > cur_exp and cexp > now
        # access 可能刚过期，但客户端已轮换 refresh_token；刷新有效期相同时用文件修改时间辅助判断。
        refresh_renewed = crexp > cur_rexp or (
            crexp and crexp == cur_rexp and file_mtime > refreshed_ts
        )
        refresh_better = (
            str(c.get("refresh_token") or "") != cur_refresh
            and refresh_renewed and (not crexp or crexp > now)
        )
        # 桌面客户端记录的 lastRefreshTime 更新，说明本机已经完成一次更新的登录/续期。
        login_newer = (
            c_last > cur_last > 0
            and (str(c.get("refresh_token") or "") != cur_refresh
                 or str(c.get("access_token") or "") != cur_access)
            and (cexp >= cur_exp or cexp > now)
        )
        if not access_better and not refresh_better and not login_newer:
            continue
        rank = (cexp, crexp, c_last, file_mtime)
        if best_rank is None or rank > best_rank:
            best, best_rank = c, rank
    if best is None:
        return False
    before = (acc.get("access_token"), acc.get("refresh_token"),
              int(acc.get("expires_at") or 0), int(acc.get("refresh_expires_at") or 0))
    original_source = acc.get("source")
    _copy_creds(acc, best)
    for rk in ("auth_raw", "profile_raw"):
        if isinstance(best.get(rk), dict):
            acc[rk] = copy.deepcopy(best[rk])
    # 内存里保留原账号来源；本地文件只读，不把它改成本地账号 ID。
    if original_source:
        acc["source"] = original_source
    acc["quota_error"] = ""
    acc["cockpit_status"] = ""
    if acc.get("dedupe_key"):
        _persist_imported(platform, acc)
    after = (acc.get("access_token"), acc.get("refresh_token"),
             int(acc.get("expires_at") or 0), int(acc.get("refresh_expires_at") or 0))
    return after != before


def _propagate_convert_refresh(platform: str, acc: dict, token: dict):
    """互转账号在目标侧刷新成功后，把新凭据回写来源平台的本工具副本。"""
    src_plat = str(acc.get("from_platform") or "")
    uid = str(acc.get("from_uid") or acc.get("uid") or "")
    if not src_plat or not uid or not isinstance(token, dict):
        return
    try:
        src = next((a for a in _imported(src_plat)
                    if account_identity(a) == (uid, account_enterprise(acc))
                    and a.get("dedupe_key")
                    and a.get("source") not in ("local", "convert")), None)
    except Exception:
        return
    if not src or _cred_rank(token) <= _cred_rank(src):
        return
    original_source = src.get("source")
    _copy_creds(src, token)
    if original_source:
        src["source"] = original_source
    _persist_imported(src_plat, src)
    clear_cache(src_plat)


def _force_key(platform: str, acc: dict) -> tuple:
    uid, eid = account_identity(acc)
    return (platform, str(uid or acc.get("id") or acc.get("dedupe_key") or ""), eid)


def _remember_force_refresh(key: tuple, tokens: tuple[str, ...], payload: dict | None, now: float):
    """记录短期强制刷新结果，并清理已过冷却期/超量的旧条目（避免长期驻留内存）。"""
    cutoff = now - _FORCE_COOLDOWN
    for k in [k for k, v in _LAST_FORCE_REFRESH.items() if v[2] < cutoff]:
        _LAST_FORCE_REFRESH.pop(k, None)
    if len(_LAST_FORCE_REFRESH) >= 128:
        oldest = min(_LAST_FORCE_REFRESH, key=lambda k: _LAST_FORCE_REFRESH[k][2])
        _LAST_FORCE_REFRESH.pop(oldest, None)
    _LAST_FORCE_REFRESH[key] = (tokens, payload, now)


def _sync_refreshed_client_login(platform: str, before: dict, after: dict) -> bool:
    """本工具刷新出新的令牌后，若客户端当前仍在使用旧凭据则回写新登录态。

    对齐 Cockpit ``store_tokens(..., sync=true)``：避免客户端继续持有已被轮换失效的
    refresh_token，下一次自动续期失败后被动登出。
    """
    if platform in ("codebuddy_cn", "codebuddy"):
        try:
            from . import codebuddy_switch
            return codebuddy_switch.sync_refreshed_login(platform, before, after)
        except Exception:
            return False
    if platform not in ("workbuddy", "workbuddy_ai"):
        return False
    try:
        from . import wb_switch
        auth_path = wb_switch._auth_path(platform)
        if _auth_logged_out(auth_path):
            return False
        existing = wb_switch._read_bytes(auth_path)
        if not existing:
            return False
        try:
            data = json.loads(existing.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        decoded = data
        if wb_desktop_crypto.has_encrypted_marker(data):
            decoded = wb_desktop_crypto.decode_session(
                data, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded, dict):
            return False
        cur_uid, cur_eid, cur_access, cur_refresh = wb_switch._extract_identity_tokens(
            decoded, platform)
        b_uid = str(before.get("uid") or "").strip()
        b_eid = str(before.get("enterprise_id") or "").strip()
        b_access = str(before.get("access_token") or "")
        b_refresh = str(before.get("refresh_token") or "")
        if not cur_uid or cur_uid != b_uid or (cur_eid or "").strip() != b_eid:
            return False
        if not b_access or cur_access != b_access:
            return False
        # 客户端已自行轮换过登录态时不再覆盖。
        if (cur_refresh or "") != (b_refresh or ""):
            return False
        account = dict(after)
        account.pop("_wb_refresh_failure", None)
        session_obj = wb_switch.build_client_auth_session(account, decoded, platform=platform)
        if wb_desktop_crypto.has_encrypted_marker(data):
            if platform == "workbuddy_ai":
                out_obj = wb_desktop_crypto.encode_for_edition(session_obj, True)
            else:
                out_obj = wb_desktop_crypto.encode_session(session_obj, template=data)
        else:
            out_obj = session_obj
        wb_switch._verify_session_object(out_obj, account, platform)
        content = json.dumps(out_obj, ensure_ascii=False, indent=2).encode("utf-8")
        wb_switch._compare_replace(auth_path, existing, content)
        return True
    except Exception:
        return False


def _ensure_token(platform: str, acc: dict, force_refresh: bool = False,
                  failed_token: str | None = None) -> bool:
    """确保 acc 携带可用 access_token；返回是否发生了凭据更新。"""
    acc.pop("_wb_refresh_failure", None)
    now = time.time()
    exp = int(acc.get("expires_at") or 0)
    has_access = bool(acc.get("access_token"))
    near_expiry = bool(exp and exp <= now + _TOKEN_MARGIN)
    if has_access and not force_refresh and not near_expiry:
        return False
    changed = False
    # 1) 互转覆盖层：仅在来源凭据更新时跟随，避免旧副本把刚刷新的 token 覆盖回去。
    if acc.get("source") == "convert" and acc.get("from_platform"):
        if _refresh_convert_from_source(platform, acc):
            changed = True
    # 2) 本地官方客户端账号：只读重新读取客户端共享登录文件，绝不自行刷新。
    if acc.get("source") == "local":
        return _reload_local_account(platform, acc) or changed
    # 3) 工具内凭据续期前，先采用官方客户端已经写出的更新登录态，避免并发轮换 refresh_token。
    if _adopt_newer_local_login(platform, acc):
        changed = True
    exp = int(acc.get("expires_at") or 0)
    fresh = bool(acc.get("access_token")) and (not exp or exp > now + _TOKEN_MARGIN)
    if fresh and not force_refresh:
        return changed
    # 4) 本工具账号库（官方 OAuth / JSON 导入 / Cockpit 一次性导入 / 互转）使用自己的 refresh_token 续期。
    if not acc.get("refresh_token"):
        return changed
    with _REFRESH_LOCK:
        # 并发场景下先看本地库是否已被另一线程刷新过。
        if _reload_imported_latest(platform, acc):
            changed = True
        if _adopt_newer_local_login(platform, acc):
            changed = True
        exp2 = int(acc.get("expires_at") or 0)
        fresh = bool(acc.get("access_token")) and (not exp2 or exp2 > now + _TOKEN_MARGIN)
        key = _force_key(platform, acc)
        if force_refresh:
            # 已经被其它请求 / 本地来源换上新的有效 token：直接复用，不再续期。
            if changed and fresh:
                return True
            if failed_token and acc.get("access_token") and acc.get("access_token") != failed_token and fresh:
                return True
            # 同一失效 token 刚刚续期过（或续期失败）：冷却期内不重复轮换 refresh_token。
            if failed_token and acc.get("access_token") == failed_token:
                hit = _LAST_FORCE_REFRESH.get(key)
                if hit and failed_token in hit[0] and time.time() - hit[2] < _FORCE_COOLDOWN:
                    if hit[1]:
                        before_tok = acc.get("access_token")
                        _copy_creds(acc, hit[1])
                        return True if acc.get("access_token") != before_tok else changed
                    return changed
            if not fresh and not acc.get("refresh_token"):
                return changed
        elif fresh:
            return changed
        # 来源是官方客户端只读登录时，不独立轮换共享 refresh_token，避免顶掉客户端登录态
        if acc.get("source") == "convert":
            src = _convert_source(str(acc.get("from_platform") or ""),
                                  str(acc.get("uid") or acc.get("from_uid") or ""),
                                  account_enterprise(acc))
            if isinstance(src, dict) and src.get("source") == "local":
                return changed
        before_creds = {
            "uid": acc.get("uid") or "",
            "enterprise_id": acc.get("enterprise_id") or "",
            "access_token": acc.get("access_token") or "",
            "refresh_token": acc.get("refresh_token") or "",
        }
        res = _refresh_token(platform, acc)
        if res:
            old_access = acc.get("access_token")
            _copy_creds(acc, res)
            _persist_imported(platform, acc)
            _sync_refreshed_client_login(platform, before_creds, acc)
            if acc.get("source") == "convert":
                _propagate_convert_refresh(platform, acc, res)
            _remember_force_refresh(
                key,
                (str(failed_token or old_access or ""), str(acc.get("access_token") or old_access or "")),
                dict(res), time.time())
            return True
        failure = acc.get("_wb_refresh_failure") or {}
        if failure.get("kind") == "auth":
            _mark_reauth_required(platform, acc, failure.get("message") or "登录已失效")
        if force_refresh:
            tok = str(failed_token or acc.get("access_token") or "")
            _remember_force_refresh(key, (tok,), None, time.time())
    return changed


def _api_code(body) -> int:
    if not isinstance(body, dict):
        return -1
    try:
        return int(body.get("code", -1))
    except (TypeError, ValueError):
        return -1


def _save_manual_quota_cache(platform: str, acc: dict, body) -> dict:
    """手动刷新凭据成功时把最新额度写入 accounts 缓存（对齐 Cockpit save_quota_result）。"""
    try:
        from . import cockpit, store
        recs = cockpit._wb_extract_resource_records(body)
        if not isinstance(recs, list):
            return {}
        refresh_account_context(platform, acc, body)
        wrapped = cockpit._wb_resource_wrap(platform, acc, recs, raw_body=body)
        sq = cockpit.summarize_quota(platform, wrapped)
        if cockpit.quota_status_kind(sq) != "ok":
            return {}
        aid = str(acc.get("id") or "").strip()
        if aid:
            raw = sq.get("raw") if isinstance(sq.get("raw"), dict) else {}
            plan = str(raw.get("plan") or "")
            conn = store.connect()
            try:
                old = next((r for r in (store.load_accounts(conn).get(platform) or [])
                            if str(r.get("account_id") or "") == aid), None)
                oldq = (old or {}).get("quota") or {}
                merged = cockpit.merge_quota_result(oldq, sq, int(time.time()))
                store.update_account_quota(conn, platform, aid, merged, plan or None)
                store.touch_account_recency(conn, platform, aid)
            finally:
                conn.close()
        return sq
    except Exception:
        return {}


def _refresh_account_result(platform: str, acc: dict) -> dict:
    """手动检查并刷新单个账号凭据（对齐 Cockpit ``refresh_account_token``）。

    Cockpit 的手动刷新不是无条件轮换 refresh_token：

    - 已标记失效的账号只用现有 access_token 查询一次额度，不重复使用可能已被吊销的
      refresh_token，查询成功即恢复可用；
    - 其余账号先查询额度，只有被 401 拒绝时才续期并重查一次（``_post`` 内置该重试），
      凭据仍然有效时不会白轮换客户端正在使用的 refresh_token。
    """
    account_id = str(acc.get("id") or "")
    flagged = (str(acc.get("cockpit_status") or "").lower() in ("reauth", "reauth_required")
               or str(acc.get("quota_error") or "") == REAUTH_REQUIRED)
    if flagged:
        from . import cockpit
        body, err = cockpit._wb_resource_request(platform, acc)
        if isinstance(body, dict) and not err:
            _clear_reauth_required(platform, acc)
            sq = _save_manual_quota_cache(platform, acc, body)
            return {"ok": True, "platform": platform, "account_id": account_id,
                    "recovered": True, "refreshed": False,
                    "expires_at": int(acc.get("expires_at") or 0),
                    "remaining": sq.get("remaining"), "total": sq.get("total"),
                    "message": "登录凭据仍有效，已解除失效标记"}
        if str(err or "").startswith("http=0"):
            return {"ok": False, "platform": platform, "account_id": account_id,
                    "error": str(err) or "网络请求失败，请稍后重试"}
        return {"ok": False, "platform": platform, "account_id": account_id,
                "error": "登录已失效，请重新授权"}
    before = (str(acc.get("access_token") or ""), str(acc.get("refresh_token") or ""))
    from . import cockpit
    body, err = cockpit._wb_resource_request(platform, acc)
    after = (str(acc.get("access_token") or ""), str(acc.get("refresh_token") or ""))
    rotated = after != before and bool(after[0])
    if isinstance(body, dict) and not err:
        sq = _save_manual_quota_cache(platform, acc, body)
        return {"ok": True, "platform": platform, "account_id": account_id,
                "refreshed": rotated,
                "expires_at": int(acc.get("expires_at") or 0),
                "remaining": sq.get("remaining"), "total": sq.get("total"),
                "message": "登录凭据已刷新" if rotated else "登录凭据有效"}
    failure = acc.get("_wb_refresh_failure") or {}
    if failure.get("kind") == "auth" or acc.get("quota_error") == REAUTH_REQUIRED:
        return {"ok": False, "platform": platform, "account_id": account_id,
                "error": "登录已失效，请重新授权"}
    if any(marker in str(err or "") for marker in ("http=401", "http=403", "code=401", "code=403")):
        return {"ok": False, "platform": platform, "account_id": account_id,
                "error": "登录已失效，请重新授权"}
    message = str(err or "")
    return {"ok": False, "platform": platform, "account_id": account_id,
            "error": str(failure.get("message") or message or "刷新登录凭据失败")}


def refresh_account_token(platform: str, account_id: str) -> dict:
    """手动刷新单个账号凭据（对齐 Cockpit ``refresh_workbuddy_token``）。"""
    if platform not in SUPPORTED:
        return {"ok": False, "error": "该平台不支持刷新登录凭据"}
    acc = find_account(platform, account_id, force=True)
    if not acc:
        return {"ok": False, "platform": platform, "account_id": account_id,
                "error": "账号不存在或未找到本地登录数据"}
    return _refresh_account_result(platform, acc)


def refresh_all_tokens(platform: str) -> dict:
    """手动刷新某平台全部账号凭据（对齐 Cockpit ``refresh_all_workbuddy_tokens``）。"""
    if platform not in SUPPORTED:
        return {"ok": False, "error": "该平台不支持刷新登录凭据"}
    accounts = read_accounts(platform, force=True)
    if not accounts:
        return {"ok": True, "platform": platform, "total": 0,
                "refreshed": 0, "failed": 0, "items": []}
    with ThreadPoolExecutor(max_workers=min(5, len(accounts))) as ex:
        items = list(ex.map(lambda a: _refresh_account_result(platform, a), accounts))
    refreshed = sum(1 for r in items if r.get("ok"))
    return {"ok": True, "platform": platform, "total": len(items),
            "refreshed": refreshed, "failed": len(items) - refreshed, "items": items}


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no", ""):
            return False
        if text:
            return default
    return default


def _first_value(obj, *keys):
    if not isinstance(obj, dict):
        return None
    for key in keys:
        if key in obj and obj.get(key) not in (None, ""):
            return obj.get(key)
    return None


def _as_int(value):
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


_CHECKIN_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_+/=-]*")
_CHECKIN_BEARER_RE = re.compile(
    r"(?i)\bbearer\b[\s:=,]*(\"[^\"]*\"|'[^']*'|[^\s\"',;&)}\]]+)")
_CHECKIN_KV_RE = re.compile(
    r"(?i)\b(access[_-]?token|refresh[_-]?token|id[_-]?token|bearer[_-]?token|"
    r"bearer[_-]?ticket|token|api[_-]?key|apikey|secret|password)\b(\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s\"',;&)}\]]+)")
_AI_CHECKIN_RETRY_DELAYS = (2, 4)


def _sanitize_checkin_message(raw, token: str = "") -> str:
    """脱敏签到接口错误信息（对齐 Cockpit AI 签到：不泄露 token / JWT）。"""
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", str(raw or ""))
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    message = " ".join(text.split())
    if token and len(token) >= 8:
        message = message.replace(token, "…")
    message = _CHECKIN_JWT_RE.sub("…", message)
    message = _CHECKIN_BEARER_RE.sub("Bearer …", message)
    message = _CHECKIN_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}…", message)
    if len(message) > 200:
        message = message[:200].rstrip() + "…"
    return message


def _ai_session_domain(acc: dict) -> str:
    for cand in (acc.get("domain"),):
        host = _clean_host(cand).lower() if isinstance(cand, str) else ""
        if host:
            return host
    raw = acc.get("auth_raw") if isinstance(acc.get("auth_raw"), dict) else {}
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    for obj in (auth, raw, account):
        if not isinstance(obj, dict):
            continue
        host = _clean_host(obj.get("domain")).lower() if isinstance(obj.get("domain"), str) else ""
        if host:
            return host
    return ""


def _ai_checkin_origin(acc: dict) -> str:
    """WorkBuddy 国际版签到域名：仅企业私有云域走独立 origin，其余回退官方域名。"""
    host = _ai_session_domain(acc)
    fallback = API_BASE["workbuddy_ai"]
    if not host or host == "www.workbuddy.ai":
        return fallback
    if host in ("tencent.sso.copilot.tencent.com", "tencent.sso.codebuddy.cn"):
        return fallback
    for suffix in (".sso.copilot.tencent.com", ".copilot.qq.com", ".sso.codebuddy.cn"):
        if host.endswith(suffix):
            prefix = host[:-len(suffix)]
            if prefix and all(ch.isalnum() or ch == "-" for ch in prefix):
                return f"https://{host}"
            return fallback
    return fallback


def _raw_post(acc: dict, platform: str, path: str, timeout: int = 20, body=None,
              extra_headers: dict | None = None):
    host = _clean_host(acc.get("domain") or DEFAULT_HOST.get(platform) or "www.workbuddy.cn")
    base = API_BASE.get(platform) or f"https://{host}"
    is_checkin_path = "checkin" in str(path or "")
    is_ai_checkin = platform == "workbuddy_ai" and (
        is_checkin_path or "get-user-resource-summary" in str(path or ""))
    if is_ai_checkin:
        base = _ai_checkin_origin(acc)
    elif is_checkin_path and platform in CHECKIN_API_BASE:
        base = CHECKIN_API_BASE[platform]
    url = f"{base}{path}"
    headers = {
        "Authorization": f"Bearer {acc.get('access_token') or ''}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en" if platform == "workbuddy_ai" else "zh",
        "Content-Type": "application/json",
        "X-Domain": host,
        "Origin": f"https://{host}",
        "Referer": f"https://{host}/",
        "User-Agent": _UA,
    }
    if acc.get("uid"):
        headers["X-User-Id"] = acc["uid"]
    eid = str(acc.get("enterprise_id") or "").strip()
    if eid:
        headers["X-Enterprise-Id"] = eid
        headers["X-Tenant-Id"] = eid
    if platform == "workbuddy_ai":
        headers["X-Product"] = "SaaS"
        headers["X-IDE-Type"] = "WorkBuddy"
        if is_ai_checkin:
            headers["User-Agent"] = "WorkBuddy/5.12.4"
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            if value not in (None, ""):
                headers[str(key)] = str(value)
    if body is None:
        payload = b"{}"
    elif isinstance(body, (bytes, bytearray)):
        payload = bytes(body)
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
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
            body = json.loads(raw)
        except Exception:
            body = {}
        return e.code, body if isinstance(body, dict) else {}
    except Exception as exc:
        return 0, {"message": f"网络请求失败：{exc}"}


def _post(acc: dict, platform: str, path: str, timeout: int = 20, body=None,
          extra_headers: dict | None = None):
    _ensure_token(platform, acc)
    exp = int(acc.get("expires_at") or 0)
    failure = acc.get("_wb_refresh_failure") or {}
    if (not acc.get("access_token") or (exp and exp < time.time() - 60)) \
            and failure.get("kind") in ("network", "transient"):
        # 续期只是网络/服务暂时异常，且本地 access 已过期：不要拿过期 token 打业务接口后误判登录失效。
        return 0, {"message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
    code, resp_body = _raw_post(acc, platform, path, timeout=timeout, body=body,
                                extra_headers=extra_headers)
    api_code = _api_code(resp_body)
    token_problem = code in (401, 403) or api_code in (401, 403)
    if token_problem:
        old_access = str(acc.get("access_token") or "")
        _ensure_token(platform, acc, force_refresh=True, failed_token=old_access or None)
        if acc.get("access_token") and acc.get("access_token") != old_access:
            code, resp_body = _raw_post(acc, platform, path, timeout=timeout, body=body,
                                        extra_headers=extra_headers)
        else:
            failure = acc.get("_wb_refresh_failure") or {}
            if failure.get("kind") in ("network", "transient"):
                return 0, {"message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
    if code == 200 and _api_code(resp_body) == 0:
        _clear_reauth_required(platform, acc)
    return code, resp_body


def _msg(body: dict) -> str:
    return str(body.get("message") or body.get("msg") or "unknown error")


def is_auth_message(message) -> bool:
    from . import cockpit
    return bool(message) and (
        cockpit.is_auth_error(str(message))
        or "登录已过期" in str(message)
        or "登录已失效" in str(message)
        or "refresh token" in str(message).lower()
    )


def _parse_checkin_status_data(data: dict) -> dict:
    active_raw = _first_value(data, "active", "Active")
    active = _as_bool(active_raw, True) if active_raw is not None else True
    today = _as_bool(_first_value(data, "today_checked_in", "todayCheckedIn"), False)
    out = {
        "ok": True,
        "active": active,
        "today_checked_in": today,
        "daily_credit": _first_value(data, "daily_credit", "dailyCredit"),
        "today_credit": _first_value(data, "today_credit", "todayCredit"),
        "streak_days": _as_int(_first_value(data, "streak_days", "streakDays")) or 0,
        "total_credits": _first_value(data, "total_credits", "totalCredits"),
    }
    next_streak = _as_int(_first_value(data, "next_streak_day", "nextStreakDay"))
    if next_streak is not None:
        out["next_streak_day"] = next_streak
    is_streak = _first_value(data, "is_streak_day", "isStreakDay")
    if is_streak is not None:
        out["is_streak_day"] = _as_bool(is_streak, False)
    next_in = _as_int(_first_value(data, "next_checkin_in", "nextCheckinIn"))
    if next_in is not None:
        out["next_checkin_in"] = next_in
    dates_raw = _first_value(data, "checkin_dates", "checkinDates")
    if isinstance(dates_raw, list):
        out["checkin_dates"] = [str(item) for item in dates_raw if isinstance(item, str)]
    bonus_days = _as_int(_first_value(data, "streak_bonus_days", "streakBonusDays"))
    if bonus_days is not None:
        out["streak_bonus_days"] = bonus_days
    bonus_credit = _as_int(_first_value(data, "streak_bonus_credit", "streakBonusCredit"))
    if bonus_credit is not None:
        out["streak_bonus_credit"] = bonus_credit
    return out


def _checkin_success_extras(data: dict) -> dict:
    extras = {}
    streak = _as_int(_first_value(data, "streak_days", "streakDays"))
    if streak is not None:
        extras["streak_days"] = streak
    is_streak = _first_value(data, "is_streak_day", "isStreakDay")
    if is_streak is not None:
        extras["is_streak_day"] = _as_bool(is_streak, False)
    next_in = _as_int(_first_value(data, "next_checkin_in", "nextCheckinIn"))
    if next_in is not None:
        extras["next_checkin_in"] = next_in
    reward = data.get("reward")
    if isinstance(reward, (dict, list, str, int, float)):
        extras["reward"] = reward
    dates_raw = _first_value(data, "checkin_dates", "checkinDates")
    if isinstance(dates_raw, list):
        extras["checkin_dates"] = [str(item) for item in dates_raw if isinstance(item, str)]
    bonus_days = _as_int(_first_value(data, "streak_bonus_days", "streakBonusDays"))
    if bonus_days is not None:
        extras["streak_bonus_days"] = bonus_days
    bonus_credit = _as_int(_first_value(data, "streak_bonus_credit", "streakBonusCredit"))
    if bonus_credit is not None:
        extras["streak_bonus_credit"] = bonus_credit
    return extras


def status_for(platform: str, acc: dict) -> dict:
    """查询签到状态：优先官方 checkin-activity-status，失败回退 checkin-status。"""
    _ensure_token(platform, acc)
    exp = int(acc.get("expires_at") or 0)
    token = str(acc.get("access_token") or "")
    if not token or (exp and exp < time.time() - 60):
        failure = acc.get("_wb_refresh_failure") or {}
        if failure.get("kind") in ("network", "transient"):
            # 仅本地续期网络/服务异常，无法据此判定账号登录失效（Cockpit 也只有 REAUTH_REQUIRED 才标失效）。
            return {"ok": False, "auth": False, "code": "refresh_failed",
                    "message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
        return {"ok": False, "auth": True, "code": "local_expired",
                "message": "登录已过期，请重新登录对应客户端"}
    is_ai = platform == "workbuddy_ai"
    last_err = ""
    for path in ("/v2/billing/meter/checkin-activity-status", "/v2/billing/meter/checkin-status"):
        code, body = _post(acc, platform, path)
        api_code = _api_code(body)
        if is_ai and isinstance(body, dict) and body.get("code") is None:
            # Cockpit json_code 对缺省 code 按 0 处理
            api_code = 0
        if is_ai and api_code == 1001:
            # Cockpit 口径：AI 签到活动已领取状态返回 1001（今日已签到）。
            return {"ok": True, "active": True, "today_checked_in": True,
                    "daily_credit": 0, "today_credit": None, "streak_days": 0}
        if code == 200 and api_code == 0 and isinstance(body, dict) and isinstance(body.get("data"), dict):
            return _parse_checkin_status_data(body["data"])
        if is_ai and api_code in (1002, 1003):
            msg = _sanitize_checkin_message(_msg(body), token) if isinstance(body, dict) else ""
            return {"ok": False, "auth": False, "terminal": True, "code": "terminal",
                    "message": msg or f"签到接口返回终止状态（code={api_code}）"}
        msg_raw = _msg(body) if isinstance(body, dict) else "unknown error"
        if is_ai:
            msg_raw = _sanitize_checkin_message(msg_raw, token)
        last_err = f"http={code} {msg_raw}"
    return {"ok": False, "auth": is_auth_message(last_err),
            "message": f"查询签到状态失败（{last_err}）"}


def checkin_account(platform: str, acc: dict) -> dict:
    """对单个账号执行每日签到；已签到/不可用时给出明确状态。"""
    st = status_for(platform, acc)
    if not st.get("ok"):
        return {"ok": False, "status": "invalid" if st.get("auth") else "failed",
                "auth": bool(st.get("auth")), "terminal": bool(st.get("terminal")),
                "message": st.get("message") or "查询签到状态失败"}
    if st.get("today_checked_in"):
        credit = st.get("today_credit")
        if credit is None:
            credit = st.get("daily_credit")
        extras = _checkin_success_extras(st)
        extras.setdefault("streak_days", st.get("streak_days", 0))
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "credit": credit, "message": "今日已签到", **extras}
    if st.get("active") is False:
        return {"ok": True, "status": "inactive", "active": False,
                "message": "该账号当前不可签到（活动未开放或未激活）",
                **_checkin_success_extras(st)}
    is_ai = platform == "workbuddy_ai"
    token = str(acc.get("access_token") or "")
    attempt = 0
    delays = _AI_CHECKIN_RETRY_DELAYS if is_ai else ()
    while True:
        code, body = _post(acc, platform, "/v2/billing/meter/daily-checkin")
        api_code = _api_code(body)
        if is_ai and isinstance(body, dict) and body.get("code") is None:
            api_code = 0
        if is_ai and (code >= 500 or api_code == 10000) and attempt < len(delays):
            time.sleep(delays[attempt])
            attempt += 1
            continue
        break
    if code == 200 and api_code == 0 and isinstance(body, dict) and isinstance(body.get("data"), dict):
        d = body["data"]
        ok = _as_bool(d.get("success"), True)
        msg = str(d.get("message") or ("签到成功" if ok else "签到失败"))
        if is_ai:
            msg = _sanitize_checkin_message(msg, token) or msg
        credit = _first_value(d, "credit", "today_credit", "todayCredit")
        extras = _checkin_success_extras(d)
        if ok:
            return {"ok": True, "status": "success", "active": True, "today_checked_in": True,
                    "credit": credit, "message": msg, **extras}
        if "已签到" in msg or "已经签到" in msg:
            return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                    "credit": credit, "message": msg, **extras}
        return {"ok": False, "status": "failed", "message": msg}
    msg = _msg(body) if isinstance(body, dict) else "签到失败"
    if is_ai:
        msg = _sanitize_checkin_message(msg, token) or msg
    if api_code == 1001 or "已签到" in msg or "已经签到" in msg:
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "message": msg or "今日已签到"}
    if is_ai and api_code in (1002, 1003):
        return {"ok": False, "status": "failed", "terminal": True,
                "message": msg or f"签到失败（code={api_code}）"}
    if is_ai and code == 401:
        # Cockpit 口径：资源汇总接口仍可用说明令牌本身有效，只是签到要求官方客户端标识。
        s_code, s_body = _raw_post(acc, platform, "/billing/meter/get-user-resource-summary", timeout=20)
        if s_code == 200 and _api_code(s_body) == 0:
            return {"ok": False, "status": "failed", "terminal": True,
                    "message": "WorkBuddy AI 的签到需要使用 WorkBuddy AI 官方客户端"}
    auth = code in (401, 403) or api_code in (401, 403) or is_auth_message(msg)
    return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
            "message": f"签到失败（http={code}）：{msg}"}


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(platform, account_id, force=True)
    if not acc:
        return {"ok": False, "status": "failed", "message": "未找到该账号的本地登录数据，请确认已登录对应客户端"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc["name"]
    return res


def checkin_platform(platform: str) -> dict:
    """该平台全部账号一键签到（并发执行，返回汇总）。"""
    accounts = read_accounts(platform, force=True)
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
    """刷新该平台每个账号的实时签到状态（只读，不领取）。"""
    accounts = read_accounts(platform, force=True)
    if not accounts:
        return {"ok": True, "items": {}}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        states = dict(zip([a["id"] for a in accounts], ex.map(lambda a: status_for(platform, a), accounts)))
    return {"ok": True, "items": states, "today": date.today().isoformat()}


def update_checkin_info(platform: str, account_id: str, info: dict, *,
                        uid: str = "", enterprise_id: str = "") -> bool:
    """把签到 streak / 奖励 / 最近签到时间持久化到导入账号 extra。"""
    if not isinstance(info, dict):
        return False
    patch = {k: copy.deepcopy(v) for k, v in info.items()
             if k in ("last_checkin_time", "checkin_streak", "checkin_rewards",
                      "checkin_dates", "streak_bonus_days", "streak_bonus_credit")
             and v is not None}
    if not patch:
        return False
    from . import store
    try:
        conn = store.connect()
    except Exception:
        return False
    try:
        rows = store.imported_accounts(conn, platform)
        target = None
        for row in rows:
            if str(row.get("account_id") or "") == str(account_id or ""):
                target = row
                break
        if target is None and uid:
            for row in rows:
                if str(row.get("uid") or "") != str(uid):
                    continue
                if str(row.get("enterprise_id") or "") != str(enterprise_id or ""):
                    continue
                target = row
                break
        updated = False
        if target is not None:
            updated = bool(store.update_imported_extra(
                conn, platform, patch, dedupe_key=str(target.get("dedupe_key") or "")))
        if uid:
            # 纯本地只读账号没有 imported_accounts 行，签到元数据写入按
            # (uid, enterprise_id) 建立的补充上下文，再由账号合并流程读回。
            store.set_wb_account_context(conn, platform, str(uid), str(enterprise_id or ""), patch)
            updated = True
        return updated
    except Exception:
        return False
    finally:
        conn.close()


def persist_status(conn, platform: str, items: dict, day: str | None = None) -> None:
    """把签到状态和明确鉴权失败同步到本工具账号缓存；普通网络错误不误标失效。"""
    from . import store

    if platform not in SUPPORTED or not isinstance(items, dict):
        return
    day = day or date.today().isoformat()
    rows = {r["account_id"]: r for r in (store.load_accounts(conn).get(platform) or [])}
    now_ts = int(time.time())
    for account_id, st in items.items():
        account_id = str(account_id or "")
        if not account_id or not isinstance(st, dict):
            continue
        oldq = dict(((rows.get(account_id) or {}).get("quota") or {}))
        row = rows.get(account_id) or {}
        if st.get("ok"):
            own = store.ro_checkin_state(conn).get(f"{platform}::{account_id}") or {}
            same_day_success = own.get("date") == day and own.get("status") == "success"
            status = str(st.get("status") or "").strip().lower()
            checked = bool(st.get("today_checked_in")) or status in ("success", "already_checked")
            info = _checkin_meta_from_result(st, checked=False)
            if info:
                update_checkin_info(
                    platform, account_id, info,
                    uid=str(row.get("uid") or ""),
                    enterprise_id=str(row.get("enterprise_id") or ""),
                )
            if checked:
                # 本工具当天已签到成功时保留 success，不被状态刷新覆盖成 already_checked。
                if not same_day_success:
                    store.set_ro_checkin_state(
                        conn, platform, account_id, day, "already_checked",
                        st.get("today_credit"), "今日已签到", extra=info)
            elif st.get("active") is False or status == "inactive":
                if not same_day_success:
                    store.set_ro_checkin_state(
                        conn, platform, account_id, day, "inactive", None, "当前不可签到", extra=info)
            elif st.get("today_checked_in") is False:
                # 仅在状态接口明确给出“今日未签到”时清理陈旧状态，避免缺少字段的 checkin 结果误清。
                if own.get("date") == day and own.get("status") != "success":
                    store.clear_ro_checkin_state(conn, platform, account_id)
            if str(oldq.get("status") or "") == "invalid":
                oldq["status"] = "available" if oldq.get("remaining") is not None else "ok"
                oldq.pop("error", None)
                oldq["checked_at"] = now_ts
                store.update_account_quota(conn, platform, account_id, oldq)
            continue

        message = str(st.get("message") or st.get("error") or "")
        auth_bad = bool(st.get("auth")) or is_auth_message(message)
        if auth_bad:
            oldq["status"] = "invalid"
            oldq["error"] = (message or "登录已失效，请重新授权")[:300]
            oldq["checked_at"] = now_ts
            store.update_account_quota(conn, platform, account_id, oldq)


def _checkin_meta_from_result(res: dict, *, checked: bool) -> dict:
    """从签到 / 状态结果提取需长期保留的账号级签到字段。"""
    if not isinstance(res, dict):
        return {}
    info: dict = {}
    streak = _as_int(res.get("streak_days"))
    if streak is not None:
        info["checkin_streak"] = streak
    for key in ("checkin_dates", "streak_bonus_days", "streak_bonus_credit"):
        if res.get(key) is not None:
            info[key] = copy.deepcopy(res[key])
    if checked:
        if res.get("last_checkin_time") is not None:
            info["last_checkin_time"] = _as_int(res.get("last_checkin_time"))
        reward = res.get("reward")
        if reward is None and res.get("credit") is not None:
            reward = {"credit": res.get("credit")}
        if reward is not None:
            info["checkin_rewards"] = copy.deepcopy(reward)
    return info


# ---------------- 粘贴 access token 新增（对齐 Cockpit build_payload_from_token） ----------------

# Cockpit：GET {auth_endpoint}/v2/plugin/accounts，按 lastLogin 选账号，再补拉
# dosage notify / payment type / user resource 组成完整凭据。
TOKEN_ACCOUNTS_ENDPOINT = {
    "workbuddy": "https://copilot.tencent.com/v2/plugin/accounts",
    "workbuddy_ai": "https://www.workbuddy.ai/v2/plugin/accounts",
    "codebuddy_cn": "https://copilot.tencent.com/v2/plugin/accounts",
    "codebuddy": "https://www.codebuddy.ai/v2/plugin/accounts",
}


def _http_json(url: str, *, method: str = "GET", headers: dict | None = None,
               timeout: int = 20, body=None):
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace") or "{}"
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"message": raw[:200]}
            return int(getattr(r, "status", 200) or 200), parsed
    except urllib.error.HTTPError as e:
        try:
            parsed = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
        except Exception:
            parsed = {}
        return int(e.code or 0), parsed if isinstance(parsed, dict) else {}
    except Exception as exc:
        return 0, {"message": f"网络请求失败：{exc}"}


def fetch_account_profiles(platform: str, access_token: str, *,
                           domain: str = "", enterprise_id: str = "") -> list[dict]:
    """读取 /v2/plugin/accounts 的完整账号列表。"""
    endpoint = TOKEN_ACCOUNTS_ENDPOINT.get(platform)
    token = str(access_token or "").strip()
    if not endpoint or not token:
        return []
    host = _clean_host(domain or DEFAULT_HOST.get(platform) or "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": _UA,
    }
    if host:
        headers["X-Domain"] = host
    eid = str(enterprise_id or "").strip()
    if eid:
        headers["X-Enterprise-Id"] = eid
        headers["X-Tenant-Id"] = eid
    status, body = _http_json(endpoint, headers=headers, timeout=25)
    if status != 200:
        return []
    code = _api_code(body) if isinstance(body, dict) and "code" in body else 0
    if code not in (0, 200):
        return []
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    rows = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    return [r for r in rows if isinstance(r, dict)]


def build_login_from_token(platform: str, access_token: str) -> dict:
    """用 access token 拉取 /v2/plugin/accounts 解析账号身份（对齐 Cockpit build_login_from_token）。"""
    endpoint = TOKEN_ACCOUNTS_ENDPOINT.get(platform)
    if not endpoint:
        raise ValueError("该平台不支持使用 access token 添加账号")
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("缺少 access token")
    status, body = _http_json(endpoint, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": _UA,
    }, timeout=25)
    if status == 0:
        raise RuntimeError(str(body.get("message") or "请求 accounts 失败"))
    if status in (401, 403):
        raise RuntimeError("access token 已失效或无权访问 accounts 接口")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    rows = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    rows = [r for r in rows if isinstance(r, dict)]
    account_data = next((r for r in rows if r.get("lastLogin") is True), None) or (rows[0] if rows else {})
    uid = str(account_data.get("uid") or "").strip()
    nickname = str(account_data.get("nickname") or "").strip()
    email = str(account_data.get("email") or "").strip()
    enterprise_id = str(account_data.get("enterpriseId") or "").strip()
    enterprise_name = str(account_data.get("enterpriseName") or "").strip()
    if not uid and not nickname and not email:
        msg = str(body.get("message") or body.get("msg") or "accounts 响应缺少账号信息")
        raise RuntimeError(msg)
    return {
        "uid": uid,
        "name": nickname or email or uid or "unknown",
        "email": email or nickname or uid or "unknown",
        "enterprise_id": enterprise_id,
        "enterprise_name": enterprise_name,
        "profile_raw": account_data or None,
        "access_token": token,
    }


def refresh_account_context(platform: str, acc: dict,
                            user_resource: dict | None = None) -> dict:
    """刷新账号资料、dosage 预警与 payment_type，并持久化到账号补充缓存。

    任何子请求失败都不影响本次额度结果；只更新与当前 UID + 企业身份匹配的资料，
    不会用同一 token 下的其他账号覆盖当前账号。
    """
    if not isinstance(acc, dict) or platform not in SUPPORTED:
        return {}
    patch: dict = {}
    uid, eid = account_identity(acc)

    profiles = fetch_account_profiles(
        platform, str(acc.get("access_token") or ""),
        domain=str(acc.get("domain") or ""), enterprise_id=eid)
    if uid:
        profile = next((
            row for row in profiles
            if str(row.get("uid") or "").strip() == uid
            and str(row.get("enterpriseId") or row.get("enterprise_id") or "").strip() == eid
        ), None)
        if isinstance(profile, dict):
            patch["profile_raw"] = copy.deepcopy(profile)
            nickname = str(profile.get("nickname") or profile.get("name") or "").strip()
            email = str(profile.get("email") or "").strip()
            ename = str(profile.get("enterpriseName") or profile.get("enterprise_name") or "").strip()
            ptype = str(profile.get("type") or "").strip()
            if nickname:
                acc["name"] = nickname
                patch["name"] = nickname
            if email:
                acc["email"] = email
                patch["email"] = email
            if ename:
                acc["enterprise_name"] = ename
                patch["enterprise_name"] = ename
            if ptype:
                acc["profile_type"] = ptype
                patch["profile_type"] = ptype
            for key in ("editionType", "planType"):
                if profile.get(key):
                    plan_type = str(profile.get(key) or "").strip()
                    acc["plan_type"] = plan_type
                    patch["plan_type"] = plan_type
                    break
            acc["profile_raw"] = copy.deepcopy(profile)

    dosage = fetch_dosage_notify(acc, platform)
    if isinstance(dosage, dict) and dosage:
        normalized = _parse_dosage_notify(dosage)
        acc["dosage_notify"] = normalized
        patch["dosage_notify"] = normalized
    payment = fetch_payment_type(acc, platform)
    if isinstance(payment, dict) and payment:
        payment_type = _parse_payment_type(payment)
        if payment_type:
            acc["payment_type"] = payment_type
            patch["payment_type"] = payment_type

    if isinstance(user_resource, dict) and user_resource:
        combined = acc.get("quota_raw") if isinstance(acc.get("quota_raw"), dict) else {}
        combined = copy.deepcopy(combined)
        combined["userResource"] = copy.deepcopy(user_resource)
        if isinstance(acc.get("dosage_notify"), dict) and acc.get("dosage_notify"):
            combined["dosage"] = {"data": {
                "dosageNotifyCode": acc["dosage_notify"].get("code"),
                "dosageNotifyZh": acc["dosage_notify"].get("zh"),
                "dosageNotifyEn": acc["dosage_notify"].get("en"),
            }}
        if isinstance(payment, dict) and payment:
            combined["payment"] = copy.deepcopy(payment)
        acc["quota_raw"] = combined
        acc["usage_raw"] = copy.deepcopy(user_resource)
        patch["quota_raw"] = combined
        patch["usage_raw"] = user_resource

    if not patch:
        return {}
    try:
        from . import store
        conn = store.connect()
        try:
            if uid:
                store.set_wb_account_context(conn, platform, uid, eid, patch)
            if acc.get("dedupe_key"):
                store.update_imported_extra(
                    conn, platform, patch,
                    dedupe_key=str(acc.get("dedupe_key") or ""),
                    account_id=str(acc.get("id") or ""))
            if isinstance(patch.get("dosage_notify"), dict) and acc.get("id"):
                d = patch["dosage_notify"]
                record_dosage_notify(conn, platform, str(acc.get("id") or ""), {"data": {
                    "dosageNotifyCode": d.get("code"),
                    "dosageNotifyZh": d.get("zh"),
                    "dosageNotifyEn": d.get("en"),
                }})
        finally:
            conn.close()
    except Exception:
        pass
    return patch


def build_payload_from_token(platform: str, access_token: str) -> dict:
    """从 access token 构建完整账号字段（对齐 Cockpit build_payload_from_token）。"""
    login = build_login_from_token(platform, access_token)
    temp = {"access_token": login["access_token"], "uid": login["uid"],
            "enterprise_id": login["enterprise_id"], "domain": ""}
    dosage = fetch_dosage_notify(temp, platform)
    payment = fetch_payment_type(temp, platform)
    from . import cockpit
    user_resource, _resource_error = cockpit._wb_resource_request(platform, temp)
    combined: dict = {}
    if isinstance(dosage, dict) and dosage:
        combined["dosage"] = dosage
    if isinstance(payment, dict) and payment:
        combined["payment"] = payment
    if isinstance(user_resource, dict) and user_resource:
        combined["userResource"] = user_resource
    notify = _parse_dosage_notify(dosage)
    return {
        **login,
        "dosage_notify": notify,
        "payment_type": _parse_payment_type(payment),
        "quota_raw": combined or None,
        "usage_raw": user_resource,
        "expires_at": transfer._jwt_exp(login["access_token"]) or 0,
    }


def _parse_dosage_notify(body) -> dict:
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    if not isinstance(data, dict):
        data = {}
    code = data.get("dosageNotifyCode")
    code_text = str(code) if code not in (None, "") else ""
    return {
        "code": code_text,
        "zh": str(data.get("dosageNotifyZh") or ""),
        "en": str(data.get("dosageNotifyEn") or ""),
    }


def _parse_payment_type(body) -> str:
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        val = data.get("paymentType")
        if isinstance(val, str):
            return val.strip()
    return ""


def fetch_dosage_notify(acc: dict, platform: str):
    code, body = _post(acc, platform, "/v2/billing/meter/get-dosage-notify", timeout=15)
    if code != 200 or _api_code(body) not in (0, 200):
        return None
    return body


def fetch_payment_type(acc: dict, platform: str):
    code, body = _post(acc, platform, "/v2/billing/meter/get-payment-type", timeout=15)
    if code != 200 or _api_code(body) not in (0, 200):
        return None
    return body


def fetch_enterprise_usage(acc: dict, platform: str):
    """企业版用户用量（对齐 Cockpit fetch_enterprise_user_usage）。"""
    if not str(acc.get("enterprise_id") or "").strip():
        return None
    code, body = _post(acc, platform, "/v2/billing/meter/get-enterprise-user-usage", timeout=20)
    if code != 200 or _api_code(body) not in (0, 200):
        return None
    return body


# 与 Cockpit buddy_resource_api.rs 一致的积分包代码分组（付费包 / 免费及活动包）。
WB_CREDIT_PAID_CODES = (
    "TCACA_code_002_AkiJS3ZHF5",
    "TCACA_code_005_maRGyrHhw1",
    "TCACA_code_003_FAnt7lcmRT",
    "TCACA_code_023_4xbGhMrE6q",
    "TCACA_code_026_BaESVICNoi",
    "TCACA_code_027_0FCGVA6vSa",
    "TCACA_code_043_6oIkxT7Z0S",
    "TCACA_code_009_0XmEQc2xOf",
    "TCACA_code_038_OhvqZtiPKr",
    "TCACA_code_036_lupO5WgNdG",
)
WB_CREDIT_FREE_CODES = (
    "TCACA_code_001_PqouKr6QWV",
    "TCACA_code_008_cfWoLwvjU4",
    "TCACA_code_035_ArVxJcGDsm",
    "TCACA_code_006_DbXS0lrypC",
    "TCACA_code_039_KRcQj7wUat",
    "TCACA_code_040_mi9rCYg46x",
    "TCACA_code_007_nzdH5h4Nl0",
    "TCACA_code_028_NtpWi0jzXs",
    "TCACA_code_037_WxOD3MpI2o",
    "TCACA_code_029_6wCGEWquYy",
    "TCACA_code_030_BjSt89qTvr",
)
WB_CREDIT_PAGE_SIZE = 200


def _credit_package_body(page: int, expired: bool, now_dt: datetime | None = None) -> dict:
    """积分包分页请求体（对齐 Cockpit buddy_resource_api::detail_body）。"""
    now = now_dt or datetime.now()
    body = {
        "PageNumber": max(1, int(page or 1)),
        "PageSize": WB_CREDIT_PAGE_SIZE,
        "IsDisplayTotalInfo": True,
        "Status": [2, 3] if expired else [0, 3],
    }
    if expired:
        begin = now - timedelta(days=365 * 101)
        body["PackageEndTimeRangeBegin"] = begin.strftime("%Y-%m-%d %H:%M:%S")
        body["PackageEndTimeRangeEnd"] = now.strftime("%Y-%m-%d %H:%M:%S")
        body["OrderBy"] = "endTime"
        body["SortBy"] = "desc"
    else:
        body["OnlyValidPeriod"] = True
    return body


def _credit_package_rows(data: dict) -> tuple[list[dict], int | None]:
    """解析分页响应中的 Accounts 与 TotalCount。"""
    rows = data.get("Accounts")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        return [], None
    total = data.get("TotalCount")
    try:
        total_n = int(total) if total not in (None, "") else None
    except (TypeError, ValueError):
        total_n = None
    if total_n is not None and total_n <= 0:
        total_n = None
    out = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("CapacityType") if row.get("CapacityType") is not None else "") != "4"
    ]
    return out, total_n


def fetch_credit_packages(acc: dict, platform: str, package_codes=None,
                          expired: bool = False, page: int = 1,
                          locale: str = "zh") -> dict | None:
    """分页查询当前 / 已过期积分包（对齐 Cockpit fetch_credit_packages）。"""
    requested = [str(code) for code in (package_codes or []) if str(code or "").strip()]
    paid = [code for code in WB_CREDIT_PAID_CODES if not requested or code in requested]
    free = [code for code in WB_CREDIT_FREE_CODES if not requested or code in requested]
    language = "zh" if str(locale or "zh").lower().startswith("zh") else "en"
    page_no = max(1, int(page or 1))
    items: list[dict] = []
    has_more = False
    for route, codes, extra in (
        ("get-user-resource-paid-packages", paid, {}),
        ("get-user-resource-free-packages", free, {}),
    ):
        if not codes:
            continue
        body = _credit_package_body(page_no, expired)
        body["PackageCodes"] = codes
        body.update(extra)
        code, resp = _post(
            acc, platform, f"/billing/meter/{route}", timeout=25, body=body,
            extra_headers={"Accept-Language": language})
        if code != 200 or _api_code(resp) not in (0, 200):
            return None
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict):
            return None
        rows, total = _credit_package_rows(data)
        items.extend(rows)
        if total is not None:
            more = page_no * WB_CREDIT_PAGE_SIZE < total
        else:
            more = len(rows) >= WB_CREDIT_PAGE_SIZE
        has_more = has_more or more
    return {"items": items, "hasMore": has_more}


def fetch_recent_credit_usage(acc: dict, platform: str) -> list[dict] | None:
    """最近 30 天积分消耗记录（对齐 Cockpit fetch_recent_credit_usage）。"""
    today = date.today()
    start = today - timedelta(days=30)
    body = {
        "startTime": f"{start.isoformat()} 00:00:00",
        "endTime": f"{today.isoformat()} 23:59:59",
        "pageNum": 1,
        "pageSize": 5,
    }
    code, resp = _post(acc, platform, "/v2/billing/meter/get-user-request-usage",
                       timeout=20, body=body,
                       extra_headers={"X-Client-Platform": "workbuddy"})
    if code != 200 or _api_code(resp) not in (0, 200):
        return None
    data = resp.get("data") if isinstance(resp, dict) else None
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        out.append({
            "requestId": row.get("requestId"),
            "requestTime": row.get("requestTime"),
            "inputTrunc": row.get("inputTrunc"),
            "input": row.get("input"),
            "credit": row.get("credit"),
            "model": row.get("model"),
        })
    return out


# ---------------- 配额预警（对齐 Cockpit run_quota_alert_if_needed） ----------------

QUOTA_ALERT_CONFIG_KEY = "quota_alert_config"
QUOTA_ALERT_CONFIGS_KEY = "quota_alert_configs"
QUOTA_ALERT_STATE_KEY = "quota_alerts"
QUOTA_ALERT_COOLDOWN = 600
MINIMAX_QUOTA_ALERT_CONFIG_KEY = "minimax_quota_alert_config"


def _parse_quota_alert_config(saved) -> dict:
    cfg = {"enabled": False, "threshold": 20}
    if isinstance(saved, str):
        try:
            saved = json.loads(saved)
        except (TypeError, ValueError):
            saved = {}
    if isinstance(saved, dict):
        if "enabled" in saved:
            cfg["enabled"] = _as_bool(saved.get("enabled"), False)
        if "threshold" in saved:
            try:
                cfg["threshold"] = int(saved.get("threshold") or 0)
            except (TypeError, ValueError):
                pass
    cfg["threshold"] = max(0, min(100, int(cfg.get("threshold") or 0)))
    return cfg


def _quota_alert_config_map(conn) -> dict:
    from . import store
    raw = store.meta_get(conn, QUOTA_ALERT_CONFIGS_KEY)
    try:
        saved = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        saved = {}
    return saved if isinstance(saved, dict) else {}


def quota_alert_config(conn, platform: str | None = None) -> dict:
    from . import store
    if platform in SUPPORTED:
        saved = _quota_alert_config_map(conn).get(platform)
        if saved is not None:
            return _parse_quota_alert_config(saved)
    return _parse_quota_alert_config(store.meta_get(conn, QUOTA_ALERT_CONFIG_KEY))


def _apply_quota_alert_patch(cfg: dict, patch: dict) -> tuple[dict, str | None]:
    patch = patch if isinstance(patch, dict) else {}
    if "enabled" in patch and patch["enabled"] is not None:
        cfg["enabled"] = _as_bool(patch["enabled"], cfg["enabled"])
    if "threshold" in patch and patch["threshold"] is not None:
        try:
            cfg["threshold"] = max(0, min(100, int(patch["threshold"])))
        except (TypeError, ValueError):
            return None, "threshold 需为 0–100 的整数"
    return cfg, None


def set_quota_alert_config(conn, patch: dict, platform: str | None = None) -> tuple[dict | None, str | None]:
    from . import store
    cfg = quota_alert_config(conn, platform) if platform in SUPPORTED else quota_alert_config(conn)
    cfg, err = _apply_quota_alert_patch(cfg, patch)
    if err:
        return None, err
    if platform in SUPPORTED:
        configs = _quota_alert_config_map(conn)
        configs[platform] = cfg
        store.meta_set(conn, QUOTA_ALERT_CONFIGS_KEY, json.dumps(configs, ensure_ascii=False))
    else:
        store.meta_set(conn, QUOTA_ALERT_CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg, None


def minimax_quota_alert_config(conn) -> dict:
    """MiniMax Code 独立配额预警配置（对齐 Cockpit ``minimax_code_quota_alert_*``）。"""
    from . import store
    raw = store.meta_get(conn, MINIMAX_QUOTA_ALERT_CONFIG_KEY)
    cfg = {"enabled": False, "threshold": 20}
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                if "enabled" in saved:
                    cfg["enabled"] = _as_bool(saved.get("enabled"), False)
                if "threshold" in saved:
                    cfg["threshold"] = int(saved.get("threshold") or 0)
        except (TypeError, ValueError):
            pass
    cfg["threshold"] = max(0, min(100, int(cfg.get("threshold") or 0)))
    return cfg


def set_minimax_quota_alert_config(conn, patch: dict) -> tuple[dict | None, str | None]:
    from . import store
    cfg = minimax_quota_alert_config(conn)
    patch = patch if isinstance(patch, dict) else {}
    if "enabled" in patch and patch["enabled"] is not None:
        cfg["enabled"] = _as_bool(patch["enabled"], cfg["enabled"])
    if "threshold" in patch and patch["threshold"] is not None:
        try:
            cfg["threshold"] = max(0, min(100, int(patch["threshold"])))
        except (TypeError, ValueError):
            return None, "threshold 需为 0–100 的整数"
    store.meta_set(conn, MINIMAX_QUOTA_ALERT_CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg, None


def quota_alerts(conn) -> list[dict]:
    from . import store
    raw = store.meta_get(conn, QUOTA_ALERT_STATE_KEY)
    try:
        arr = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        arr = []
    return arr if isinstance(arr, list) else []


def clear_quota_alerts(conn):
    from . import store
    store.meta_set(conn, QUOTA_ALERT_STATE_KEY, "[]")


def record_dosage_notify(conn, platform: str, account_id: str, dosage) -> None:
    from . import store
    if not isinstance(dosage, dict) or not dosage:
        return
    parsed = _parse_dosage_notify(dosage)
    if not parsed.get("code") and not parsed.get("zh") and not parsed.get("en"):
        return
    raw = store.meta_get(conn, "wb_dosage_notify")
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    d[f"{platform}::{account_id}"] = {**parsed, "ts": int(time.time())}
    if len(d) > 512:
        for k in list(d)[: len(d) - 512]:
            d.pop(k, None)
    store.meta_set(conn, "wb_dosage_notify", json.dumps(d, ensure_ascii=False))


def _minimax_quota_percent(quota: dict) -> float | None:
    """MiniMax 额度明细里所有积分包的最低剩余百分比，无可用明细时退回总量口径。"""
    if not isinstance(quota, dict):
        return None
    raw = quota.get("raw") if isinstance(quota.get("raw"), dict) else {}
    packages = raw.get("packages") if isinstance(raw.get("packages"), list) else []
    lowest: float | None = None
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        try:
            total = float(pkg.get("total"))
            remaining = float(pkg.get("remaining"))
        except (TypeError, ValueError):
            continue
        if total <= 0 or remaining < 0:
            continue
        pct = remaining / total * 100.0
        lowest = pct if lowest is None else min(lowest, pct)
    if lowest is None:
        # 兼容 Cockpit 原样保存的 quota_raw.data.details（granted_amount / remaining_amount）。
        details = raw.get("details")
        if not isinstance(details, list):
            nested = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            details = nested.get("details") if isinstance(nested.get("details"), list) else []
        for detail in details:
            if not isinstance(detail, dict):
                continue
            try:
                total = float(detail.get("granted_amount", detail.get("grantedAmount")))
                remaining = float(detail.get("remaining_amount", detail.get("remainingAmount")))
            except (TypeError, ValueError):
                continue
            if total <= 0 or remaining < 0:
                continue
            pct = remaining / total * 100.0
            lowest = pct if lowest is None else min(lowest, pct)
    if lowest is not None:
        return lowest
    try:
        total = float(quota.get("total"))
        remaining = float(quota.get("remaining"))
    except (TypeError, ValueError):
        return None
    if total <= 0 or remaining < 0:
        return None
    return remaining / total * 100.0


def _wb_quota_percent(quota: dict) -> float | None:
    if not isinstance(quota, dict):
        return None
    if quota.get("error") or str(quota.get("status") or "").lower() in ("error", "invalid"):
        return None
    try:
        remaining = float(quota.get("remaining"))
        total = float(quota.get("total"))
    except (TypeError, ValueError):
        return None
    if total <= 0 or remaining < 0:
        return None
    return remaining * 100 / total


def run_quota_alert_if_needed(conn) -> list[dict]:
    """按平台独立配置检查额度预警，同一账号 10 分钟内不重复。

    WorkBuddy AI 对齐 Cockpit：只对当前账号触发，并附带额度充足的推荐账号。
    其余 WorkBuddy 平台保留 TokenDeck 的剩余比例提醒增强，同时兼容 dosage_notify。
    MiniMax Code 使用独立的最低积分包比例口径。
    """
    from . import store
    configs = {platform: quota_alert_config(conn, platform) for platform in SUPPORTED}
    mm_cfg = minimax_quota_alert_config(conn)
    mm_on = bool(mm_cfg.get("enabled")) and int(mm_cfg.get("threshold") or 0) > 0
    if not any(bool(cfg.get("enabled")) and int(cfg.get("threshold") or 0) > 0
               for cfg in configs.values()) and not mm_on:
        return []
    now = int(time.time())
    try:
        sent_raw = store.meta_get(conn, "quota_alert_sent")
        sent = json.loads(sent_raw) if sent_raw else {}
    except (TypeError, ValueError):
        sent = {}
    sent = sent if isinstance(sent, dict) else {}
    sent = {k: v for k, v in sent.items() if isinstance(v, (int, float)) and now - v < QUOTA_ALERT_COOLDOWN}
    try:
        dosage_raw = store.meta_get(conn, "wb_dosage_notify")
        dosage_map = json.loads(dosage_raw) if dosage_raw else {}
    except (TypeError, ValueError):
        dosage_map = {}
    dosage_map = dosage_map if isinstance(dosage_map, dict) else {}
    alerts = []
    rows = store.load_accounts(conn)
    ai_cfg = configs.get("workbuddy_ai") or {}
    ai_on = bool(ai_cfg.get("enabled")) and int(ai_cfg.get("threshold") or 0) > 0
    ai_current_ids: set[str] = set()
    ai_meta: dict[str, dict] = {}
    if ai_on:
        try:
            from . import report
            identities = identity_map(force=True)
            current = report.current_account_identities(force=True).get("workbuddy_ai") or set()
            for (plat, account_id), identity in identities.items():
                if plat == "workbuddy_ai" and identity in current:
                    ai_current_ids.add(account_id)
        except Exception:
            ai_current_ids = set()
        try:
            ai_meta = {str(item.get("id") or ""): item
                       for item in read_accounts("workbuddy_ai", force=False)
                       if item.get("id")}
        except Exception:
            ai_meta = {}
    for platform, items in rows.items():
        if platform == "minimaxcode":
            if not mm_on:
                continue
            threshold = int(mm_cfg["threshold"])
        elif platform in SUPPORTED:
            cfg = configs.get(platform) or {}
            if not cfg.get("enabled") or int(cfg.get("threshold") or 0) <= 0:
                continue
            threshold = int(cfg.get("threshold") or 0)
        else:
            continue
        for row in items:
            account_id = str(row.get("account_id") or row.get("id") or "")
            if platform == "workbuddy_ai" and account_id not in ai_current_ids:
                continue
            key = f"{platform}::{account_id}"
            if key in sent:
                continue
            quota = row.get("quota") if isinstance(row.get("quota"), dict) else {}
            exact = None
            if platform == "minimaxcode":
                exact = _minimax_quota_percent(quota)
                percent = int(round(exact)) if exact is not None else None
            else:
                exact = _wb_quota_percent(quota)
                percent = int(exact) if exact is not None else None
            dosage = dosage_map.get(key) if isinstance(dosage_map.get(key), dict) else {}
            code = str(dosage.get("code") or "")
            if platform == "minimaxcode":
                low = exact is not None and exact <= threshold
                notified = False
            elif platform == "workbuddy_ai":
                low = exact is not None and exact < threshold
                notified = False
            else:
                low = percent is not None and percent < threshold
                notified = bool(code) and code.upper() != "USAGE_NORMAL"
            if not low and not notified:
                continue
            message = ("" if platform == "workbuddy_ai"
                       else str(dosage.get("zh") or dosage.get("en") or "").strip())
            if not message:
                if platform == "minimaxcode" and exact is not None:
                    message = f"MiniMax Code 配额即将耗尽（剩余 {exact:.1f}%）"
                elif percent is not None:
                    message = f"剩余额度 {percent}% 低于阈值 {threshold}%"
                else:
                    message = "配额即将耗尽"
            alert = {
                "platform": platform,
                "account_id": account_id,
                "name": row.get("name") or account_id,
                "percent": percent,
                "threshold": threshold,
                "code": code,
                "message": message,
                "ts": now,
            }
            if platform == "workbuddy_ai":
                best = None
                for other in items:
                    other_id = str(other.get("account_id") or other.get("id") or "")
                    if not other_id or other_id == account_id:
                        continue
                    other_pct = _wb_quota_percent(other.get("quota"))
                    if other_pct is None or other_pct < threshold:
                        continue
                    if best is None or other_pct > best[0]:
                        best = (other_pct, other_id)
                meta = ai_meta.get(account_id) or {}
                alert["email"] = str(meta.get("email") or "")
                if best is not None:
                    recommended_meta = ai_meta.get(best[1]) or {}
                    alert["recommended_account_id"] = best[1]
                    alert["recommended_email"] = str(recommended_meta.get("email") or "")
            alerts.append(alert)
            sent[key] = now
    if alerts:
        store.meta_set(conn, "quota_alert_sent", json.dumps(sent, ensure_ascii=False))
        history = quota_alerts(conn)
        history.extend(alerts)
        store.meta_set(conn, QUOTA_ALERT_STATE_KEY, json.dumps(history[-50:], ensure_ascii=False))
    return alerts
