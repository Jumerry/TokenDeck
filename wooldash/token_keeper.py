"""WorkBuddy 系列后台 OAuth token 保活（对齐 Cockpit provider_token_keeper.rs）。

核心节奏：
- 60 秒 tick，启动延迟 5 分钟，每平台每轮最多刷新 3 个账号；
- 活跃扫描 60 秒，空闲扫描 WorkBuddy 5 分钟 / 其他平台 10 分钟；
- 失败退避 15 分钟，账号内 30 秒冷却；
- 临期 5 分钟内每 5–6 分钟续期一次，平时每天一次 ±10 分钟抖动；
- 没有 lastRefreshTime 时只在到期前 15 分钟刷新，避免无谓轮换。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

from . import store, wb

PLATFORMS = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy")
TICK_SECONDS = 60
STARTUP_DELAY_SECONDS = 5 * 60
MAX_REFRESHES_PER_PLATFORM = 3
ACTIVE_SCAN_SECONDS = 60
IDLE_SCAN_SECONDS = 10 * 60
WORKBUDDY_IDLE_SCAN_SECONDS = 5 * 60
LEAD_MS = 15 * 60 * 1000
FAILURE_BACKOFF_SECONDS = 15 * 60
COOLDOWN_MS = 30_000
DAY_MS = 86_400_000

CONFIG_KEY = "token_keeper_config"
STATUS_KEY = "token_keeper_status"
HISTORY_KEY = "token_keeper_history"

_LOCK = threading.RLock()
_STARTED = False
_IN_FLIGHT: set[str] = set()
_NEXT_ATTEMPT: dict[str, float] = {}
_NEXT_SCAN: dict[str, float] = {}
_WAKE = threading.Event()


def get_config(conn=None) -> dict:
    own = conn is None
    if own:
        conn = store.connect()
    try:
        raw = store.meta_get(conn, CONFIG_KEY)
    finally:
        if own:
            conn.close()
    cfg = {"enabled": True, "tick_seconds": TICK_SECONDS,
           "startup_delay_seconds": STARTUP_DELAY_SECONDS}
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                cfg.update({k: saved[k] for k in cfg if k in saved})
        except (TypeError, ValueError):
            pass
    cfg["enabled"] = wb._as_bool(cfg.get("enabled"), True)
    try:
        cfg["tick_seconds"] = max(10, min(3600, int(cfg.get("tick_seconds") or TICK_SECONDS)))
        cfg["startup_delay_seconds"] = max(
            0, min(24 * 3600, int(cfg.get("startup_delay_seconds") or 0)))
    except (TypeError, ValueError):
        cfg["tick_seconds"] = TICK_SECONDS
        cfg["startup_delay_seconds"] = STARTUP_DELAY_SECONDS
    return cfg


def set_config(conn, patch: dict) -> dict:
    cfg = get_config(conn)
    patch = patch if isinstance(patch, dict) else {}
    if "enabled" in patch and patch["enabled"] is not None:
        try:
            cfg["enabled"] = wb._as_bool(patch["enabled"], cfg["enabled"])
        except Exception:
            pass
    for key in ("tick_seconds", "startup_delay_seconds"):
        if key in patch and patch[key] is not None:
            try:
                value = int(patch[key])
            except (TypeError, ValueError):
                continue
            if key == "tick_seconds":
                cfg[key] = max(10, min(3600, value))
            else:
                cfg[key] = max(0, min(24 * 3600, value))
    store.meta_set(conn, CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    reset_schedule()
    _WAKE.set()
    return cfg


def _status(conn=None) -> dict:
    own = conn is None
    if own:
        conn = store.connect()
    try:
        raw = store.meta_get(conn, STATUS_KEY)
    finally:
        if own:
            conn.close()
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def history(conn=None, limit: int = 40) -> list[dict]:
    own = conn is None
    if own:
        conn = store.connect()
    try:
        raw = store.meta_get(conn, HISTORY_KEY)
    finally:
        if own:
            conn.close()
    try:
        rows = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        rows = []
    return [r for r in rows if isinstance(r, dict)][-max(1, limit):]


def reset_schedule() -> None:
    with _LOCK:
        _NEXT_ATTEMPT.clear()
        _NEXT_SCAN.clear()


def _ms(value) -> int:
    try:
        val = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if 0 < val < 100_000_000_000:
        return val * 1000
    return val


def _jitter(account_id: str, span: int) -> int:
    digest = hashlib.sha256(str(account_id or "").encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "little") % span


def _last_refresh(account: dict) -> int | None:
    for source in (account, account.get("auth_raw") if isinstance(account.get("auth_raw"), dict) else {}):
        if not isinstance(source, dict):
            continue
        auth = source.get("auth") if isinstance(source.get("auth"), dict) else source
        for key in ("lastRefreshTime", "last_refresh_time"):
            val = auth.get(key) if isinstance(auth, dict) else None
            if val not in (None, ""):
                ms = _ms(val)
                if ms > 0:
                    return ms
    return None


def due(account: dict, now_ms: int) -> bool:
    if not str(account.get("refresh_token") or "").strip():
        return False
    expiry = _ms(account.get("expires_at"))
    last = _last_refresh(account)
    if last is None:
        # 没有 lastRefreshTime 时只在已知到期前 15 分钟内刷新；
        # 到期时间未知（<=0）不主动轮换，避免每轮扫描都白白更换 refresh_token。
        return 0 < expiry <= now_ms + LEAD_MS
    age = now_ms - last
    if 0 <= age < COOLDOWN_MS:
        return False
    if expiry > 0 and expiry <= now_ms:
        return True
    account_id = str(account.get("id") or account.get("account_id") or "")
    if expiry > 0 and expiry < now_ms + DAY_MS:
        interval = 300_000 + _jitter(account_id, 60_000)
    else:
        interval = DAY_MS - 300_000 + _jitter(account_id, 600_000)
    return age >= interval


def _allow_scan(platform: str, now: float) -> bool:
    with _LOCK:
        return _NEXT_SCAN.get(platform, 0.0) <= now


def _mark_scan(platform: str, refreshed_any: bool, now: float) -> None:
    delay = ACTIVE_SCAN_SECONDS if refreshed_any else (
        WORKBUDDY_IDLE_SCAN_SECONDS if platform == "workbuddy" else IDLE_SCAN_SECONDS)
    with _LOCK:
        _NEXT_SCAN[platform] = now + delay


def _record_history(conn, item: dict) -> None:
    rows = history(conn, 200)
    rows.append(item)
    store.meta_set(conn, HISTORY_KEY, json.dumps(rows[-80:], ensure_ascii=False))


def _save_cycle_status(conn, started: float, refreshed: int, failed: int, skipped: int) -> None:
    store.meta_set(conn, STATUS_KEY, json.dumps({
        "last_cycle": int(time.time()),
        "last_cycle_ms": int(started * 1000),
        "refreshed": refreshed,
        "failed": failed,
        "skipped": skipped,
        "in_flight": sorted(_IN_FLIGHT),
    }, ensure_ascii=False))


def run_cycle(conn=None, *, force: bool = False, platform: str | None = None,
              now: float | None = None) -> dict:
    """执行一轮保活；force=True 时忽略开关和扫描间隔，供手动触发/测试。"""
    owns_conn = conn is None
    if owns_conn:
        conn = store.connect()
    started = float(now if now is not None else time.time())
    refreshed = failed = skipped = 0
    details: list[dict] = []
    try:
        cfg = get_config(conn)
        if not cfg.get("enabled") and not force:
            return {"ok": True, "enabled": False, "refreshed": 0, "failed": 0, "details": []}
        if platform is not None and platform not in PLATFORMS:
            return {"ok": False, "enabled": bool(cfg.get("enabled")),
                    "error": "该平台不支持后台保活", "refreshed": 0, "failed": 0,
                    "details": []}
        plats = [platform] if platform else list(PLATFORMS)
        for plat in plats:
            if not force and not _allow_scan(plat, started):
                skipped += 1
                continue
            with _LOCK:
                if plat in _IN_FLIGHT:
                    skipped += 1
                    continue
                _IN_FLIGHT.add(plat)
            platform_any = False
            attempted = 0
            try:
                try:
                    rows = wb.read_accounts(plat, force=True)
                except Exception as exc:
                    failed += 1
                    details.append({"platform": plat, "ok": False, "error": str(exc)})
                    _record_history(conn, {"ts": int(started), "platform": plat,
                                           "ok": False, "error": str(exc)[:300]})
                    continue
                for account in rows:
                    if attempted >= MAX_REFRESHES_PER_PLATFORM:
                        break
                    acc_id = str(account.get("id") or account.get("account_id") or "")
                    if not acc_id or not due(account, int(started * 1000)):
                        continue
                    if str(account.get("source") or "") == "local":
                        # 本地官方客户端账号只读同步客户端登录态，不进入后台续期预算。
                        skipped += 1
                        continue
                    try:
                        if wb.desktop_session_owned(plat, account):
                            skipped += 1
                            continue
                    except Exception:
                        pass
                    status_text = str(account.get("cockpit_status") or "").lower()
                    if status_text in ("reauth", "reauth_required"):
                        skipped += 1
                        continue
                    key = f"{plat}:{acc_id}"
                    with _LOCK:
                        if _NEXT_ATTEMPT.get(key, 0.0) > started:
                            skipped += 1
                            continue
                    attempted += 1
                    old_access = str(account.get("access_token") or "")
                    before = wb.find_account(plat, acc_id, force=False) or account
                    try:
                        changed = wb._ensure_token(plat, before, force_refresh=True)
                        after = wb.find_account(plat, acc_id, force=False) or before
                        ok = bool(changed or (
                            after.get("access_token") and after.get("access_token") != old_access))
                        if not ok:
                            raise RuntimeError("凭据未续期")
                        with _LOCK:
                            _NEXT_ATTEMPT.pop(key, None)
                        refreshed += 1
                        platform_any = True
                        entry = {
                            "ts": int(started), "platform": plat, "account_id": acc_id,
                            "name": account.get("name") or acc_id, "ok": True,
                        }
                        details.append(entry)
                        _record_history(conn, entry)
                    except Exception as exc:
                        failed += 1
                        with _LOCK:
                            _NEXT_ATTEMPT[key] = started + FAILURE_BACKOFF_SECONDS
                        entry = {
                            "ts": int(started), "platform": plat, "account_id": acc_id,
                            "name": account.get("name") or acc_id, "ok": False,
                            "error": str(exc)[:300],
                        }
                        details.append(entry)
                        _record_history(conn, entry)
            finally:
                with _LOCK:
                    _IN_FLIGHT.discard(plat)
            _mark_scan(plat, platform_any, started)
        _save_cycle_status(conn, started, refreshed, failed, skipped)
        return {"ok": True, "enabled": bool(cfg.get("enabled")), "refreshed": refreshed,
                "failed": failed, "skipped": skipped, "details": details}
    finally:
        if owns_conn:
            conn.close()


def start() -> None:
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True

    def _loop():
        try:
            cfg = get_config()
            delay = float(cfg.get("startup_delay_seconds", STARTUP_DELAY_SECONDS))
            if delay > 0:
                _WAKE.wait(timeout=delay)
        except Exception:
            pass
        while True:
            try:
                run_cycle()
            except Exception:
                pass
            try:
                cfg = get_config()
                tick = max(10, int(cfg.get("tick_seconds") or TICK_SECONDS))
            except Exception:
                tick = TICK_SECONDS
            _WAKE.wait(timeout=tick)
            _WAKE.clear()

    threading.Thread(target=_loop, daemon=True, name="wool-token-keeper").start()


def status(conn=None) -> dict:
    cfg = get_config(conn)
    return {
        "ok": True,
        "enabled": cfg["enabled"],
        "tick_seconds": cfg["tick_seconds"],
        "startup_delay_seconds": cfg["startup_delay_seconds"],
        "running": _STARTED,
        "status": _status(conn),
        "history": history(conn, 40),
    }
