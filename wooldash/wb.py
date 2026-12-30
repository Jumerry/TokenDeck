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

import glob
import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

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
# 官方 token 刷新接口（对齐 Cockpit Tools 当前的刷新实现）
REFRESH_CFG = {
    "workbuddy": ("https://www.workbuddy.cn/v2/plugin/auth/token/refresh", "plugin"),
    "workbuddy_ai": ("https://www.workbuddy.ai/v2/plugin/auth/token/refresh", "plugin"),
    "codebuddy_cn": ("https://copilot.tencent.com/v2/plugin/auth/token/refresh", "ide-main"),
    "codebuddy": ("https://www.codebuddy.ai/v2/plugin/auth/token/refresh", "ide-main"),
}
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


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
        out.append({
            "id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "dedupe_key": str(r.get("dedupe_key") or ""),
            "name": str(r.get("name") or r.get("uid") or r.get("account_id") or "账号"),
            "email": str(r.get("email") or ""),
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
        })
    return out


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
            extra_patch = {}
            if acc.get("enterprise_id"):
                extra_patch["enterprise_id"] = str(acc.get("enterprise_id") or "")
            if acc.get("enterprise_name"):
                extra_patch["enterprise_name"] = str(acc.get("enterprise_name") or "")
            if acc.get("last_refresh_time"):
                extra_patch["last_refresh_time"] = int(acc.get("last_refresh_time") or 0)
            if extra_patch:
                payload["extra"] = extra_patch
            store.update_imported_token(conn, platform, payload,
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


def _convert_source(src_plat: str, uid: str) -> dict | None:
    """为一个互转账号挑选来源凭据：本地只读文件与工具内副本取更新鲜的一份。"""
    if not src_plat or not uid:
        return None
    local = next((a for a in _local_client_accounts(src_plat)
                  if str(a.get("uid") or "") == uid and a.get("access_token")), None)
    imported = [a for a in _imported(src_plat)
                if a.get("source") != "convert" and str(a.get("uid") or "") == uid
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
        src = _convert_source(src_plat, uid)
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
    """按 UID 去重；同一账号取登录态更新鲜的一条，并沿用本地（Cockpit）已有的账号 ID。"""
    merged: dict[str, dict] = {}
    for a in local:
        key = str(a.get("uid") or a.get("id") or "")
        if not key or not a.get("access_token"):
            continue
        merged[key] = dict(a)
    for a in imported:
        key = str(a.get("uid") or a.get("id") or "")
        if not key or not (a.get("access_token") or a.get("refresh_token")):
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
            merged[key] = b
        else:
            for mk in ("profile_type", "plan_type", "payment_type", "enterprise_id", "enterprise_name"):
                if not cur.get(mk) and a.get(mk):
                    cur[mk] = a.get(mk)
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


def _refresh_convert_from_source(platform: str, acc: dict) -> bool:
    src_plat = str(acc.get("from_platform") or "")
    uid = str(acc.get("uid") or acc.get("from_uid") or "")
    src = _convert_source(src_plat, uid)
    if src is None:
        return False
    return _sync_convert_credentials(acc, src, src_plat, dst_platform=platform) == "forward"


def _reload_local_account(platform: str, acc: dict) -> bool:
    """本地官方客户端账号：只读重新读取共享登录文件，绝不调用刷新接口。"""
    uid = str(acc.get("uid") or "")
    match = None
    for a in _local_client_accounts(platform, force=True):
        if a.get("id") == acc.get("id") or (uid and str(a.get("uid") or "") == uid):
            match = a
            break
    if not match:
        return False
    before = (acc.get("access_token"), acc.get("refresh_token"), int(acc.get("expires_at") or 0))
    _copy_creds(acc, match)
    acc["source"] = "local"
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
        tok = raw.strip()
        data = {"access_token": tok} if tok.count(".") == 2 else None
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


def _local_client_accounts(platform: str, force: bool = False) -> list[dict]:
    """默认账号来源：只读取官方客户端写出的本地共享登录文件（不读 Cockpit 文件）。

    同一平台多个共享文件时按 UID 归并，保留过期时间更新的一条；只读，不改写文件。
    """
    now = time.time()
    picked: dict[str, dict] = {}
    for path in _local_auth_paths(platform):
        parsed = _read_shared_auth_file(path, platform=platform, force=force)
        if not parsed:
            continue
        uid, creds = parsed
        exp = int(creds.get("expires_at") or 0)
        if not uid or not creds.get("access_token"):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        cur = picked.get(uid)
        if cur and (int(cur.get("expires_at") or 0), cur.get("_mtime") or 0) >= (exp, mtime):
            continue
        picked[uid] = {
            "id": f"{platform}_local_{uid}",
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
    acc["source"] = cur.get("source") or "json"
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
        auth = http_status in (401, 403) or is_auth_message(msg)
        acc["_wb_refresh_failure"] = {"kind": "auth" if auth else "transient",
                                      "message": msg or f"刷新接口返回异常（http={http_status} code={code}）"}
        return None
    access = str(data.get("accessToken") or data.get("access_token") or "")
    if not access:
        acc["_wb_refresh_failure"] = {"kind": "transient", "message": "刷新响应缺少 access_token"}
        return None
    acc.pop("_wb_refresh_failure", None)
    new_refresh = str(data.get("refreshToken") or data.get("refresh_token") or refresh)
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
    if not rexp:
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
        # 同一 UID 在不同企业下是不同登录身份，不能互用凭据。
        if cur_ent and c_ent and cur_ent != c_ent:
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
    # 内存里保留原账号来源；本地文件只读，不把它改成本地账号 ID。
    if original_source:
        acc["source"] = original_source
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
                    if str(a.get("uid") or "") == uid and a.get("dedupe_key")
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
    return (platform, str(acc.get("uid") or acc.get("id") or acc.get("dedupe_key") or ""))


def _remember_force_refresh(key: tuple, tokens: tuple[str, ...], payload: dict | None, now: float):
    """记录短期强制刷新结果，并清理已过冷却期/超量的旧条目（避免长期驻留内存）。"""
    cutoff = now - _FORCE_COOLDOWN
    for k in [k for k, v in _LAST_FORCE_REFRESH.items() if v[2] < cutoff]:
        _LAST_FORCE_REFRESH.pop(k, None)
    if len(_LAST_FORCE_REFRESH) >= 128:
        oldest = min(_LAST_FORCE_REFRESH, key=lambda k: _LAST_FORCE_REFRESH[k][2])
        _LAST_FORCE_REFRESH.pop(oldest, None)
    _LAST_FORCE_REFRESH[key] = (tokens, payload, now)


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
                                  str(acc.get("uid") or acc.get("from_uid") or ""))
            if isinstance(src, dict) and src.get("source") == "local":
                return changed
        res = _refresh_token(platform, acc)
        if res:
            old_access = acc.get("access_token")
            _copy_creds(acc, res)
            _persist_imported(platform, acc)
            if acc.get("source") == "convert":
                _propagate_convert_refresh(platform, acc, res)
            _remember_force_refresh(
                key,
                (str(failed_token or old_access or ""), str(acc.get("access_token") or old_access or "")),
                dict(res), time.time())
            return True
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


def _raw_post(acc: dict, platform: str, path: str, timeout: int = 20):
    host = _clean_host(acc.get("domain") or DEFAULT_HOST.get(platform) or "www.workbuddy.cn")
    url = f"https://{host}{path}"
    headers = {
        "Authorization": f"Bearer {acc.get('access_token') or ''}",
        "Accept": "application/json, text/plain, */*",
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
        if "checkin" in str(path or ""):
            headers["User-Agent"] = "WorkBuddy/5.12.4"
    req = urllib.request.Request(url, data=b"{}", method="POST", headers=headers)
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


def _post(acc: dict, platform: str, path: str, timeout: int = 20):
    _ensure_token(platform, acc)
    exp = int(acc.get("expires_at") or 0)
    failure = acc.get("_wb_refresh_failure") or {}
    if (not acc.get("access_token") or (exp and exp < time.time() - 60)) \
            and failure.get("kind") in ("network", "transient"):
        # 续期只是网络/服务暂时异常，且本地 access 已过期：不要拿过期 token 打业务接口后误判登录失效。
        return 0, {"message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
    code, body = _raw_post(acc, platform, path, timeout=timeout)
    api_code = _api_code(body)
    token_problem = code in (401, 403) or api_code in (401, 403)
    if token_problem:
        old_access = str(acc.get("access_token") or "")
        _ensure_token(platform, acc, force_refresh=True, failed_token=old_access or None)
        if acc.get("access_token") and acc.get("access_token") != old_access:
            code, body = _raw_post(acc, platform, path, timeout=timeout)
        else:
            failure = acc.get("_wb_refresh_failure") or {}
            if failure.get("kind") in ("network", "transient"):
                return 0, {"message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
    return code, body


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


def status_for(platform: str, acc: dict) -> dict:
    """查询签到状态：优先官方 checkin-activity-status，失败回退 checkin-status。"""
    _ensure_token(platform, acc)
    exp = int(acc.get("expires_at") or 0)
    if not acc.get("access_token") or (exp and exp < time.time() - 60):
        failure = acc.get("_wb_refresh_failure") or {}
        if failure.get("kind") in ("network", "transient"):
            # 仅本地续期网络/服务异常，无法据此判定账号登录失效（Cockpit 也只有 REAUTH_REQUIRED 才标失效）。
            return {"ok": False, "auth": False, "code": "refresh_failed",
                    "message": f"刷新登录态失败：{failure.get('message') or '网络异常'}，请稍后重试"}
        return {"ok": False, "auth": True, "code": "local_expired",
                "message": "登录已过期，请重新登录对应客户端"}
    last_err = ""
    for path in ("/v2/billing/meter/checkin-activity-status", "/v2/billing/meter/checkin-status"):
        code, body = _post(acc, platform, path)
        if code == 200 and _api_code(body) == 0 and isinstance(body, dict) and isinstance(body.get("data"), dict):
            d = body["data"]
            return {
                "ok": True,
                "active": bool(d.get("active", True)),
                "today_checked_in": bool(d.get("today_checked_in", d.get("todayCheckedIn", False))),
                "daily_credit": d.get("daily_credit") or d.get("dailyCredit"),
                "today_credit": d.get("today_credit") or d.get("todayCredit"),
                "streak_days": d.get("streak_days") or d.get("streakDays") or 0,
                "total_credits": d.get("total_credits"),
            }
        last_err = f"http={code} {_msg(body)}"
    return {"ok": False, "auth": is_auth_message(last_err),
            "message": f"查询签到状态失败（{last_err}）"}


def checkin_account(platform: str, acc: dict) -> dict:
    """对单个账号执行每日签到；已签到/不可用时给出明确状态。"""
    st = status_for(platform, acc)
    if not st.get("ok"):
        return {"ok": False, "status": "invalid" if st.get("auth") else "failed",
                "auth": bool(st.get("auth")), "message": st.get("message") or "查询签到状态失败"}
    if st.get("today_checked_in"):
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "credit": st.get("today_credit"), "message": "今日已签到"}
    if st.get("active") is False:
        return {"ok": True, "status": "inactive", "active": False, "message": "该账号当前不可签到（活动未开放或未激活）"}
    code, body = _post(acc, platform, "/v2/billing/meter/daily-checkin")
    api_code = _api_code(body)
    if code == 200 and api_code == 0 and isinstance(body, dict) and isinstance(body.get("data"), dict):
        d = body["data"]
        ok = bool(d.get("success", True))
        msg = str(d.get("message") or ("签到成功" if ok else "签到失败"))
        credit = d.get("credit", d.get("today_credit"))
        if ok:
            return {"ok": True, "status": "success", "active": True, "today_checked_in": True,
                    "credit": credit, "message": msg}
        if "已签到" in msg or "已经签到" in msg:
            return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                    "credit": credit, "message": msg}
        return {"ok": False, "status": "failed", "message": msg}
    msg = _msg(body) if isinstance(body, dict) else "签到失败"
    if "已签到" in msg or "已经签到" in msg:
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "message": msg}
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
        if st.get("ok"):
            own = store.ro_checkin_state(conn).get(f"{platform}::{account_id}") or {}
            same_day_success = own.get("date") == day and own.get("status") == "success"
            status = str(st.get("status") or "").strip().lower()
            checked = bool(st.get("today_checked_in")) or status in ("success", "already_checked")
            if checked:
                # 本工具当天已签到成功时保留 success，不被状态刷新覆盖成 already_checked。
                if not same_day_success:
                    store.set_ro_checkin_state(
                        conn, platform, account_id, day, "already_checked",
                        st.get("today_credit"), "今日已签到")
            elif st.get("active") is False or status == "inactive":
                if not same_day_success:
                    store.set_ro_checkin_state(conn, platform, account_id, day, "inactive", None, "当前不可签到")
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