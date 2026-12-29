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
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

from . import aesgcm, transfer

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
_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
# 同一账号短期内的强制刷新记录：避免一次查询 / 并发请求把同一失效 token 连续续期多次
_LAST_FORCE_REFRESH: dict[tuple, tuple[tuple[str, ...], dict | None, float]] = {}
_FORCE_COOLDOWN = 30.0
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TTL = 20.0
_SSL = None
_TOKEN_MARGIN = 120  # 距离过期不足 2 分钟即提前处理


def _ssl_ctx():
    global _SSL
    if _SSL is None:
        try:
            _SSL = ssl.create_default_context()
        except Exception:
            _SSL = ssl._create_unverified_context()
    return _SSL


_FILE_CACHE: dict[str, tuple] = {}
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


def _decrypt_many_parallel(paths: list[str], key: str) -> dict:
    """多进程并行解密账号文件（纯 Python AES 较慢，串行解密 8 个文件需要 6s+）。"""
    import subprocess
    import sys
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
    # Windows 无 fork 或子进程不可用时串行解密兜底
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
    updated = int(a.get("refreshed_at") or a.get("local_mtime") or a.get("_mtime") or 0)
    return (
        int(a.get("expires_at") or 0),
        int(a.get("refresh_expires_at") or 0),
        updated,
        1 if a.get("access_token") else 0,
        1 if a.get("refresh_token") else 0,
    )


def _account_from_data(data: dict, path: str) -> dict | None:
    if not isinstance(data, dict):
        return None
    auth = data.get("auth_raw") if isinstance(data.get("auth_raw"), dict) else {}
    auth_inner = auth.get("auth") if isinstance(auth.get("auth"), dict) else {}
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
            ((data.get("profile_raw") or {}).get("type") if isinstance(data.get("profile_raw"), dict) else "")
            or (auth.get("account") or {}).get("type") or data.get("profile_type") or ""
        ).strip(),
        "plan_type": str(data.get("plan_type") or "").strip(),
        "payment_type": str(data.get("payment_type") or "").strip(),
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
                continue
            hit = _FILE_CACHE.get(path)
            if hit and hit[0] == sig:
                if hit[1]:
                    decrypted[path] = hit[1]
            else:
                todo.append((path, sig))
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
            store.update_imported_token(conn, platform, {
                "access_token": acc.get("access_token") or "",
                "refresh_token": acc.get("refresh_token") or "",
                "token_type": acc.get("token_type") or "Bearer",
                "expires_at": int(acc.get("expires_at") or 0),
                "refresh_expires_at": int(acc.get("refresh_expires_at") or 0),
                "domain": acc.get("domain") or "",
                "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }, dedupe_key=acc.get("dedupe_key"), account_id=acc.get("id"))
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
    local_by_uid: dict[str, dict] = {}
    for a in local:
        key = str(a.get("uid") or a.get("id") or "")
        if not key or not a.get("access_token"):
            continue
        merged[key] = dict(a)
        local_by_uid[key] = merged[key]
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
            for mk in ("profile_type", "plan_type", "payment_type"):
                if not b.get(mk) and cur.get(mk):
                    b[mk] = cur.get(mk)
            merged[key] = b
        else:
            for mk in ("profile_type", "plan_type", "payment_type"):
                if not cur.get(mk) and a.get(mk):
                    cur[mk] = a.get(mk)
            if not cur.get("refresh_token") and a.get("refresh_token"):
                cur["refresh_token"] = a.get("refresh_token")
                cur["refresh_expires_at"] = a.get("refresh_expires_at") or 0
    return list(merged.values())


def find_account(platform: str, account_id: str, force: bool = True) -> dict | None:
    for a in read_accounts(platform, force=force):
        if a["id"] == account_id:
            return a
    return None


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
    for a in _local_client_accounts(platform):
        if a.get("id") == acc.get("id") or (uid and str(a.get("uid") or "") == uid):
            match = a
            break
    if not match:
        return False
    before = (acc.get("access_token"), acc.get("refresh_token"), int(acc.get("expires_at") or 0))
    _copy_creds(acc, match)
    acc["source"] = "local"
    return (acc.get("access_token"), acc.get("refresh_token"), int(acc.get("expires_at") or 0)) != before


SHARED_AUTH_DIR = os.path.expanduser(
    "~/Library/Application Support/CodeBuddyExtension/Data/Public/auth"
)
SHARED_AUTH_FILES = {
    "workbuddy": ("Tencent-Cloud.genie-ide-cn@codebuddycn.info",),
    "workbuddy_ai": ("workbuddy-desktop-ai.info",),
    "codebuddy_cn": ("Tencent-Cloud.genie-ide-cn@codebuddycn.info", "Tencent-Cloud.coding-copilot.info"),
    # coding-copilot.info 实际写入的是国内 workbuddy.cn 账号，不能作为国际版 CodeBuddy 的本地登录来源
    "codebuddy": ("Tencent-Cloud.genie-ide.info",),
}
# 官方桌面客户端自己的认证文件（用户本机直接登录的工作台，不经过 Cockpit）
LOCAL_AUTH_PATHS = {
    "workbuddy": (os.path.expanduser("~/.workbuddy/auth/workbuddy-desktop.info"),),
    "workbuddy_ai": (os.path.expanduser("~/.workbuddy-ai/auth/workbuddy-desktop.info"),),
}


def _local_auth_paths(platform: str) -> list[str]:
    """该平台所有官方客户端本地登录文件（共享扩展文件 + 桌面客户端认证文件）。"""
    paths = [os.path.join(SHARED_AUTH_DIR, n) for n in SHARED_AUTH_FILES.get(platform, ())]
    paths.extend(LOCAL_AUTH_PATHS.get(platform, ()))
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


def _read_shared_auth_uid(path: str) -> str:
    """只取本地登录文件中的当前账号 UID；兼容 account.uid 与 JWT sub，不依赖明文 token。"""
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
        # 某些客户端直接把裸 JWT 写进登录文件
        return _jwt_sub(raw)
    if not isinstance(data, dict):
        return ""
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    uid = str(acct.get("uid") or data.get("uid") or "").strip()
    if uid:
        return uid
    for val in (auth.get("accessToken"), auth.get("access_token"),
                data.get("accessToken"), data.get("access_token")):
        if isinstance(val, str) and val.strip():
            sub = _jwt_sub(val.strip())
            if sub:
                return sub
    return ""


def _read_shared_auth_file(path: str) -> tuple[str, dict] | None:
    """只读解析官方客户端写出的共享登录文件（不刷新、不改写）。"""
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
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    def _pick_text(*vals) -> str:
        for v in vals:
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    # 桌面客户端会把凭据写成 {"$wbEncrypted": ...} 对象，不能当明文 Bearer 使用
    token = _pick_text(auth.get("accessToken"), auth.get("access_token"),
                       data.get("accessToken"), data.get("access_token"))
    if not token:
        return None
    uid = str(acct.get("uid") or data.get("uid") or "").strip()
    if not uid:
        # UID 缺失时回退解析 JWT 的 sub 声明
        uid = _jwt_sub(token)
    refresh = _pick_text(auth.get("refreshToken"), auth.get("refresh_token"),
                         data.get("refreshToken"), data.get("refresh_token"))
    exp = _norm_ts(auth.get("expiresAt") or auth.get("expires_at")
                   or data.get("expiresAt") or data.get("expires_at"))
    if not exp:
        exp = transfer._jwt_exp(token) or 0
    rexp = _norm_ts(auth.get("refreshExpiresAt") or auth.get("refresh_expires_at")
                    or data.get("refreshExpiresAt") or data.get("refresh_expires_at"))
    if not rexp and refresh:
        rexp = transfer._jwt_exp(refresh) or 0
    def _txt(v) -> str:
        return v.strip() if isinstance(v, str) else ""
    name = (_txt(acct.get("nickname")) or _txt(acct.get("phoneNumber")) or _txt(acct.get("email"))
            or _txt(data.get("nickname")) or _txt(data.get("email")) or "")
    if not name:
        # 桌面客户端把昵称加密保存在 auth 文件里，账号快照里仍有明文昵称
        snap_path = os.path.join(os.path.dirname(os.path.dirname(path)), "storage", "skeleton", "account-snapshot.json")
        try:
            snap = json.load(open(snap_path, "r", encoding="utf-8"))
            primary = snap.get("primary") if isinstance(snap, dict) else None
            if isinstance(primary, dict) and str(primary.get("uid") or "") == uid:
                name = _txt(primary.get("nickname")) or _txt(primary.get("email")) or name
        except Exception:
            pass
    name = name or _txt(acct.get("uin")) or uid
    profile_raw = data.get("profile_raw") if isinstance(data.get("profile_raw"), dict) else {}
    creds = {
        "uid": uid,
        "name": name,
        "email": _txt(acct.get("email")) or _txt(data.get("email")),
        "access_token": token,
        "expires_at": exp,
        "token_type": str(auth.get("tokenType") or data.get("tokenType") or "Bearer"),
        "domain": str(auth.get("domain") or data.get("domain") or ""),
        "profile_type": _txt(acct.get("type")) or _txt(acct.get("accountType")) or _txt(profile_raw.get("type")),
        "plan_type": _txt(data.get("plan_type")) or _txt(acct.get("planType")),
        "payment_type": _txt(data.get("payment_type")),
    }
    if refresh:
        creds["refresh_token"] = refresh
        creds["refresh_expires_at"] = rexp
    return uid, creds


def _local_client_accounts(platform: str, force: bool = False) -> list[dict]:
    """默认账号来源：只读取官方客户端写出的本地共享登录文件（不读 Cockpit 文件）。

    同一平台多个共享文件时按 UID 归并，保留过期时间更新的一条；只读，不改写文件。
    """
    now = time.time()
    picked: dict[str, dict] = {}
    for path in _local_auth_paths(platform):
        parsed = _read_shared_auth_file(path)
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
        uid = _read_shared_auth_uid(path)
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
    host = acc.get("domain") or DEFAULT_HOST.get(platform) or ""
    if host.startswith("http"):
        host = host.split("//", 1)[1].strip("/")
    headers = {
        "Authorization": f"Bearer {acc.get('access_token') or ''}",
        "X-Refresh-Token": refresh,
        "X-Auth-Refresh-Source": source,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": _UA,
    }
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
    now = time.time()
    best = None
    best_rank = None
    for c in _local_client_accounts(platform):
        if str(c.get("uid") or "").strip() != uid:
            continue
        if not c.get("refresh_token"):
            continue
        cexp = int(c.get("expires_at") or 0)
        crexp = int(c.get("refresh_expires_at") or 0)
        file_mtime = float(c.get("_mtime") or 0)
        refreshed_ts = int(acc.get("refreshed_at") or 0)
        access_better = bool(c.get("access_token")) and cexp > cur_exp and cexp > now
        # access 可能刚过期，但客户端已轮换 refresh_token；刷新有效期相同时用文件修改时间辅助判断。
        refresh_renewed = crexp > cur_rexp or (
            crexp and crexp == cur_rexp and file_mtime > refreshed_ts
        )
        refresh_better = (
            str(c.get("refresh_token") or "") != cur_refresh
            and refresh_renewed and (not crexp or crexp > now)
        )
        if not access_better and not refresh_better:
            continue
        rank = (cexp, crexp, float(c.get("_mtime") or 0))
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
            _LAST_FORCE_REFRESH[key] = ((str(failed_token or old_access or ""),
                                         str(acc.get("access_token") or old_access or "")),
                                        dict(res), time.time())
            return True
        if force_refresh:
            tok = str(failed_token or acc.get("access_token") or "")
            _LAST_FORCE_REFRESH[key] = ((tok,), None, time.time())
    return changed


def _api_code(body) -> int:
    if not isinstance(body, dict):
        return -1
    try:
        return int(body.get("code", -1))
    except (TypeError, ValueError):
        return -1


def _raw_post(acc: dict, platform: str, path: str, timeout: int = 20):
    host = acc.get("domain") or DEFAULT_HOST.get(platform) or "www.workbuddy.cn"
    if host.startswith("http"):
        host = host.split("//", 1)[1].strip("/")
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