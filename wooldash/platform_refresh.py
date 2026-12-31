"""按平台配置的「配额刷新时间 / 账号刷新时间」与后台定时刷新。

配置存于 meta 表（platform_refresh_config），运行状态存于 platform_refresh_status：
    platform_refresh_config  = {"workbuddy": {"quota_minutes": 10, "account_minutes": 1}, ...}
    platform_refresh_status  = {"workbuddy": {"quota_last_ms": ..., "quota_next_ms": ...}, ...}

时间为分钟：0 表示关闭，其余允许 1–10080（7 天）；前端提供常用预设和自定义输入。
后台线程每 5 秒检查一次到期任务，按到期顺序逐个执行，尽量贴近配置的刷新间隔。
"""
from __future__ import annotations

import json
import threading
import time
import traceback
from datetime import date

from . import accounts as accounts_mod
from . import huaweiyundao, mm, report, store, wb, xiaohuanxiong

CONFIG_KEY = "platform_refresh_config"
STATUS_KEY = "platform_refresh_status"

SUPPORTED = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy", "trae_cn", "minimaxcode", "huaweiyundao", "xiaohuanxiong")
DEFAULT_CONFIG = {"quota_minutes": 10, "account_minutes": 1}
MIN_MINUTES = 1
MAX_MINUTES = 7 * 24 * 60
KINDS = ("quota", "account")
TICK_SECONDS = 5
KIND_FIELDS = {
    "quota": {"minutes": "quota_minutes", "label": "配额刷新"},
    "account": {"minutes": "account_minutes", "label": "账号刷新"},
}

_LOCK = threading.RLock()
_INFLIGHT: set[tuple[str, str]] = set()
_started = False


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ms_to_iso(ms) -> str:
    try:
        v = int(ms or 0)
        if v <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v / 1000))
    except Exception:
        return ""


def _load_json(conn, key: str) -> dict:
    raw = store.meta_get(conn, key)
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _save_json(conn, key: str, data: dict) -> None:
    store.meta_set(conn, key, json.dumps(data, ensure_ascii=False))


def _sanitize_minutes(value, default: int) -> int:
    try:
        v = int(value)
    except Exception:
        return default
    if v <= 0:
        return 0
    return max(MIN_MINUTES, min(MAX_MINUTES, v))


def _sanitize_platform_cfg(pid: str, raw) -> dict:
    d = DEFAULT_CONFIG
    raw = raw if isinstance(raw, dict) else {}
    return {
        "quota_minutes": _sanitize_minutes(raw.get("quota_minutes", d["quota_minutes"]), d["quota_minutes"]),
        "account_minutes": _sanitize_minutes(raw.get("account_minutes", d["account_minutes"]), d["account_minutes"]),
    }


def _all_configs(conn) -> dict:
    raw = _load_json(conn, CONFIG_KEY)
    return {pid: _sanitize_platform_cfg(pid, raw.get(pid)) for pid in SUPPORTED}


def _all_status(conn) -> dict:
    raw = _load_json(conn, STATUS_KEY)
    out = {}
    for pid in SUPPORTED:
        s = raw.get(pid) if isinstance(raw.get(pid), dict) else {}
        out[pid] = {
            "quota_last_ms": int(s.get("quota_last_ms") or 0),
            "quota_next_ms": int(s.get("quota_next_ms") or 0),
            "quota_last_ok": s.get("quota_last_ok"),
            "quota_last_result": str(s.get("quota_last_result") or ""),
            "quota_last_error": str(s.get("quota_last_error") or ""),
            "account_last_ms": int(s.get("account_last_ms") or 0),
            "account_next_ms": int(s.get("account_next_ms") or 0),
            "account_last_ok": s.get("account_last_ok"),
            "account_last_result": str(s.get("account_last_result") or ""),
            "account_last_error": str(s.get("account_last_error") or ""),
        }
    return out


def _decorate(pid: str, cfg: dict, st: dict) -> dict:
    """给前端补充便于展示的 ISO 时间和只读说明。"""
    out = {"platform": pid, **cfg}
    for kind in KINDS:
        out[f"{kind}_last_iso"] = _ms_to_iso(st.get(f"{kind}_last_ms"))
        out[f"{kind}_next_iso"] = _ms_to_iso(st.get(f"{kind}_next_ms"))
        out[f"{kind}_last_ok"] = st.get(f"{kind}_last_ok")
        out[f"{kind}_last_result"] = st.get(f"{kind}_last_result") or ""
        out[f"{kind}_last_error"] = st.get(f"{kind}_last_error") or ""
    return out


def get_public(conn) -> dict:
    cfgs = _all_configs(conn)
    sts = _all_status(conn)
    return {
        "ok": True,
        "defaults": dict(DEFAULT_CONFIG),
        "min_minutes": MIN_MINUTES,
        "max_minutes": MAX_MINUTES,
        "platforms": {pid: _decorate(pid, cfgs[pid], sts[pid]) for pid in SUPPORTED},
    }


def set_config(conn, plat: str, quota_minutes=None, account_minutes=None) -> dict:
    pid = str(plat or "").strip()
    if pid not in SUPPORTED:
        return {"ok": False, "error": "该平台不支持自动刷新配置"}
    if quota_minutes is None and account_minutes is None:
        return {"ok": False, "error": "缺少刷新时间参数"}
    now = _now_ms()
    with _LOCK:
        cfgs = _all_configs(conn)
        old = cfgs.get(pid) or dict(DEFAULT_CONFIG)
        new = dict(old)
        if quota_minutes is not None:
            new["quota_minutes"] = _sanitize_minutes(quota_minutes, old["quota_minutes"])
        if account_minutes is not None:
            new["account_minutes"] = _sanitize_minutes(account_minutes, old["account_minutes"])
        cfgs[pid] = new
        raw_cfgs = _load_json(conn, CONFIG_KEY)
        raw_cfgs[pid] = new
        _save_json(conn, CONFIG_KEY, raw_cfgs)

        raw_sts = _load_json(conn, STATUS_KEY)
        st = dict(raw_sts.get(pid) or {}) if isinstance(raw_sts.get(pid), dict) else {}
        for kind in KINDS:
            mins_key = KIND_FIELDS[kind]["minutes"]
            old_m = int(old.get(mins_key) or 0)
            new_m = int(new.get(mins_key) or 0)
            if new_m <= 0:
                st[f"{kind}_next_ms"] = 0
            elif new_m != old_m or not st.get(f"{kind}_next_ms"):
                # 修改频率后按新间隔重新计时；不立即触发一次重请求
                st[f"{kind}_next_ms"] = now + new_m * 60_000
        raw_sts[pid] = st
        _save_json(conn, STATUS_KEY, raw_sts)
        cfgs = _all_configs(conn)
        sts = _all_status(conn)
        return {"ok": True, "platform": pid, "config": _decorate(pid, cfgs[pid], sts[pid])}


def _update_status(conn, pid: str, kind: str, ok: bool, result: str, error: str, minutes: int, last_ms: int) -> None:
    with _LOCK:
        raw_sts = _load_json(conn, STATUS_KEY)
        st = dict(raw_sts.get(pid) or {}) if isinstance(raw_sts.get(pid), dict) else {}
        st[f"{kind}_last_ms"] = last_ms
        st[f"{kind}_last_ok"] = bool(ok)
        st[f"{kind}_last_result"] = (result or "")[:300]
        st[f"{kind}_last_error"] = (error or "")[:300]
        st[f"{kind}_next_ms"] = (last_ms + minutes * 60_000) if minutes > 0 else 0
        raw_sts[pid] = st
        _save_json(conn, STATUS_KEY, raw_sts)


def _do_quota(conn, pid: str) -> str:
    info = report.sync_platform(conn, pid, with_quota=True, refresh_quota=True)
    if info.get("ok") is False:
        err = (info.get("error")
               or next((str(w) for w in (info.get("warnings") or []) if w), "")
               or "刷新失败")
        raise RuntimeError(err)
    try:
        wb.run_quota_alert_if_needed(conn)
    except Exception:
        pass
    accounts_n = int(info.get("accounts") or 0)
    if "refreshed" in info:
        refreshed_n = int(info.get("refreshed") or 0)
        invalid_n = int(info.get("invalid") or 0)
        failed_n = int(info.get("failed") or 0)
        result = f"已刷新 {refreshed_n} 个账号配额"
        if invalid_n:
            result += f"；{invalid_n} 个账号需重新登录"
        if failed_n:
            result += f"；{failed_n} 个账号刷新失败"
        return result
    return f"已刷新 {accounts_n} 个账号配额"


def _status_items_summary(items: dict | None, accounts_n: int = 0) -> str:
    vals = [v for v in (items or {}).values() if isinstance(v, dict)]
    if not vals:
        return f"已同步 {int(accounts_n or 0)} 个账号状态"
    invalid_n = sum(1 for v in vals if not v.get("ok") and bool(v.get("auth")))
    failed_n = sum(1 for v in vals if not v.get("ok") and not bool(v.get("auth")))
    ok_n = len(vals) - invalid_n - failed_n
    msg = f"已同步 {ok_n} 个账号状态"
    if invalid_n:
        msg += f"；{invalid_n} 个账号需重新登录"
    if failed_n:
        msg += f"；{failed_n} 个账号同步失败"
    return msg


def _do_account(conn, pid: str) -> str:
    today = date.today().isoformat()
    if pid in wb.SUPPORTED or pid in (mm.PLATFORM, huaweiyundao.PLATFORM, xiaohuanxiong.PLATFORM):
        info = report.sync_platform(conn, pid, with_quota=False, refresh_quota=False, refresh_status=False)
        if info.get("ok") is False:
            raise RuntimeError(info.get("error")
                               or next((str(w) for w in (info.get("warnings") or []) if w), "")
                               or "同步账号失败")
        accounts_n = int(info.get("accounts") or 0)
        if pid in wb.SUPPORTED:
            res = wb.refresh_status(pid)
            if isinstance(res, dict) and res.get("ok") is False:
                raise RuntimeError(res.get("error") or "刷新账号状态失败")
            items = res.get("items") if isinstance(res, dict) else None
            wb.persist_status(conn, pid, items or {}, today)
            return _status_items_summary(items, accounts_n)
        if pid == huaweiyundao.PLATFORM:
            sts = huaweiyundao.refresh_status(pid)
            if isinstance(sts, dict) and sts.get("ok") is False:
                raise RuntimeError(sts.get("error") or "刷新账号状态失败")
            items = sts.get("items") if isinstance(sts, dict) else None
            huaweiyundao.persist_status(conn, items or {}, today)
            return _status_items_summary(items, accounts_n)
        if pid == xiaohuanxiong.PLATFORM:
            sts = xiaohuanxiong.refresh_status(pid)
            if isinstance(sts, dict) and sts.get("ok") is False:
                raise RuntimeError(sts.get("error") or "刷新账号状态失败")
            items = sts.get("items") if isinstance(sts, dict) else None
            xiaohuanxiong.persist_status(conn, items or {}, today)
            return _status_items_summary(items, accounts_n)
        sts = mm.refresh_status(pid)
        if isinstance(sts, dict) and sts.get("ok") is False:
            raise RuntimeError(sts.get("error") or "刷新账号状态失败")
        items = sts.get("items") if isinstance(sts, dict) else None
        mm.persist_status(conn, items or {}, today)
        return _status_items_summary(items, accounts_n)
    if pid == "trae_cn":
        info = report.sync_platform(conn, pid, with_quota=False, refresh_quota=False)
        if info.get("ok") is False:
            raise RuntimeError(info.get("error") or "同步账号失败")
        accounts_n = int(info.get("accounts") or 0)
        from . import trae
        refreshed = invalid_n = failed_n = 0
        for acc in accounts_mod.list_accounts(conn):
            if acc.get("platform") != pid:
                continue
            full = accounts_mod.get_account(conn, acc["id"])
            if not full or not (full.get("access_token") or full.get("refresh_token")):
                continue
            try:
                st = trae.get_status(full)
                if not st.get("ok"):
                    if trae.is_auth_error_status(st):
                        invalid_n += 1
                        accounts_mod.update_account(conn, acc["id"], status="invalid",
                                                    last_error=str(st.get("message") or "登录已失效")[:300])
                    else:
                        failed_n += 1
                    continue
                checked = bool(st.get("checked_in"))
                fields = {"status": "ok", "last_error": None}
                if checked:
                    accounts_mod.update_account(conn, acc["id"], **fields)
                    accounts_mod.mark_checked_in(conn, acc["id"], today)
                elif acc.get("last_checkin_date") != today:
                    fields.update({"last_checkin_date": today,
                                   "last_checkin_status": "pending",
                                   "last_checkin_message": "尚未签到"})
                    accounts_mod.update_account(conn, acc["id"], **fields)
                else:
                    accounts_mod.update_account(conn, acc["id"], **fields)
                refreshed += 1
            except Exception:
                failed_n += 1
        processed = refreshed + invalid_n + failed_n
        result = f"已同步 {processed} 个账号状态"
        if invalid_n:
            result += f"；{invalid_n} 个账号需重新登录"
        if failed_n:
            result += f"；{failed_n} 个账号同步失败"
        report.sync_platform(conn, pid)
        return result
    return f"已同步 {accounts_n} 个账号状态"


def run_refresh(conn, plat: str, kind: str, reason: str = "manual", *,
                scheduled_at: int | None = None) -> dict:
    """立即执行一次配额刷新或账号刷新，并记录状态、重算下次时间。

    执行网络请求时不持有全局锁，避免阻塞设置保存；同一平台同一类型的任务不会重复并发。
    """
    pid = str(plat or "").strip()
    kind = str(kind or "").strip()
    if pid not in SUPPORTED:
        return {"ok": False, "error": "该平台不支持自动刷新"}
    if kind not in KINDS:
        return {"ok": False, "error": "未知的刷新类型"}
    key = (pid, kind)
    with _LOCK:
        if scheduled_at is not None:
            cfg = _all_configs(conn)[pid]
            next_ms = _all_status(conn)[pid][f"{kind}_next_ms"]
            if not cfg[KIND_FIELDS[kind]["minutes"]] or next_ms != scheduled_at:
                return {"ok": True, "platform": pid, "kind": kind, "skipped": True, "next_ms": next_ms}
        if key in _INFLIGHT:
            return {"ok": False, "error": "该刷新任务正在执行中"}
        _INFLIGHT.add(key)
    last_ms = _now_ms()
    try:
        result = _do_quota(conn, pid) if kind == "quota" else _do_account(conn, pid)
        with _LOCK:
            cfg = _all_configs(conn).get(pid) or dict(DEFAULT_CONFIG)
            mins = int(cfg.get(KIND_FIELDS[kind]["minutes"]) or 0)
            _update_status(conn, pid, kind, True, result, "", mins, last_ms)
            next_ms = last_ms + mins * 60_000 if mins > 0 else 0
        return {"ok": True, "platform": pid, "kind": kind, "message": result,
                "last_ms": last_ms, "next_ms": next_ms}
    except Exception as exc:
        err = str(exc) or "刷新失败"
        with _LOCK:
            cfg = _all_configs(conn).get(pid) or dict(DEFAULT_CONFIG)
            mins = int(cfg.get(KIND_FIELDS[kind]["minutes"]) or 0)
            _update_status(conn, pid, kind, False, "", err, mins, last_ms)
            next_ms = last_ms + mins * 60_000 if mins > 0 else 0
        return {"ok": False, "platform": pid, "kind": kind, "error": err,
                "last_ms": last_ms, "next_ms": next_ms}
    finally:
        with _LOCK:
            _INFLIGHT.discard(key)

def _tick(conn, now_ms: int | None = None) -> list[dict]:
    """检查并顺序执行所有到期任务。"""
    now = int(now_ms or _now_ms())
    cfgs = _all_configs(conn)
    sts = _all_status(conn)
    due: list[tuple[int, str, str]] = []
    dirty_status = False
    for pid in SUPPORTED:
        cfg = cfgs.get(pid) or dict(DEFAULT_CONFIG)
        st = sts.get(pid) or {}
        for kind in KINDS:
            mins = int(cfg.get(KIND_FIELDS[kind]["minutes"]) or 0)
            if mins <= 0:
                continue
            next_key = f"{kind}_next_ms"
            nxt = int(st.get(next_key) or 0)
            if nxt <= 0:
                # 首次启用/升级后不立即打接口，先按间隔排下一次
                raw_sts = _load_json(conn, STATUS_KEY)
                st_raw = dict(raw_sts.get(pid) or {}) if isinstance(raw_sts.get(pid), dict) else {}
                st_raw[next_key] = now + mins * 60_000
                raw_sts[pid] = st_raw
                _save_json(conn, STATUS_KEY, raw_sts)
                dirty_status = True
                continue
            if nxt <= now:
                due.append((nxt, pid, kind))
    due.sort()
    results = []
    for nxt, pid, kind in due:
        results.append(run_refresh(conn, pid, kind, reason="auto", scheduled_at=nxt))
    if dirty_status and not results:
        return results
    return results


def _loop():
    while True:
        try:
            conn = store.connect()
            try:
                _tick(conn)
            finally:
                conn.close()
        except Exception as exc:
            print(f"[platform_refresh] 定时检查失败：{exc}", flush=True)
            traceback.print_exc()
        time.sleep(TICK_SECONDS)


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="wool-platform-refresh").start()
