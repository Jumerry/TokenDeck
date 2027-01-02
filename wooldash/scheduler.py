"""签到执行器 + 后台定时调度（TRAE 国内版 / WorkBuddy 四端 / MiniMax Code / 商汤小浣熊 / 豆包 统一）。"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta

from . import accounts, doubao, mm, ro_common, store, trae, wb, xiaohuanxiong

ADAPTERS = {plat: trae for plat in trae.PLATFORMS}
RO_PLATFORMS = tuple(wb.SUPPORTED) + (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM)
_RETRY_INACTIVE_PLATFORMS = {*wb.SUPPORTED, mm.PLATFORM, *trae.CN_PLATFORMS}

_state_lock = threading.Lock()
_retry_state: dict[str, dict] = {}  # key -> {"date": iso, "attempts": n, "next": ts}
_CHECKIN_RUN_LOCK = threading.RLock()
_TRAE_CHECKIN_ROUND_LOCK = threading.Lock()
_RO_ACC_CACHE: dict[str, tuple[float, list[dict]]] = {}
_RO_ACC_TTL = 55.0
_started = False
INITIAL_RETRY_DELAY = 5 * 60
MAX_RETRY_DELAY = 60 * 60


def _trae_cn_representatives(rows: list[dict]) -> dict[str, str]:
    """TRAE 国内版（CN + SOLO CN）同一 UID 只签到代表账号（ID 字典序最小）。"""
    best: dict[str, str] = {}
    for acc in rows or []:
        if str(acc.get("platform") or "") not in trae.CN_PLATFORMS:
            continue
        uid = str(acc.get("uid") or "").strip()
        aid = str(acc.get("id") or "")
        if not uid or not aid:
            continue
        cur = best.get(uid)
        if cur is None or aid < cur:
            best[uid] = aid
    return best


def _is_trae_cn_duplicate(acc: dict, reps: dict[str, str]) -> bool:
    if str(acc.get("platform") or "") not in trae.CN_PLATFORMS:
        return False
    uid = str(acc.get("uid") or "").strip()
    if not uid:
        return False
    return bool(reps.get(uid)) and reps.get(uid) != str(acc.get("id") or "")


def _adapter(platform: str):
    return ADAPTERS.get(platform)


def reset_state() -> None:
    with _state_lock:
        _retry_state.clear()


def _checked_today(acc: dict) -> bool:
    """本地已确认今天签到成功（success / already_checked）就视为已完成，不再重复请求。"""
    return (acc.get("last_checkin_date") == date.today().isoformat()
            and acc.get("last_checkin_status") in ("success", "already_checked"))


def _ro_key(platform: str, account_id: str) -> str:
    return f"{platform}::{account_id}"


def _ro_uid_map() -> dict[tuple[str, str], str]:
    try:
        return wb.uid_map()
    except Exception:
        return {}


def invalidate_ro_cache(platform: str | None = None) -> None:
    """账号导入 / 重新授权 / 缓存清理后失效只读账号列表缓存。"""
    if platform:
        _RO_ACC_CACHE.pop(platform, None)
    else:
        _RO_ACC_CACHE.clear()


def _ro_family_done_uids(conn, uid_map: dict[tuple[str, str], str] | None = None) -> set[str]:
    """今日已在任一 WorkBuddy 系列平台签到成功的 UID 集合。"""
    today = date.today().isoformat()
    um = uid_map if uid_map is not None else _ro_uid_map()
    done: set[str] = set()
    try:
        state = store.ro_checkin_state(conn)
    except Exception:
        return done
    for key, val in state.items():
        if not isinstance(val, dict) or val.get("date") != today:
            continue
        if val.get("status") not in ("success", "already_checked"):
            continue
        plat, _, aid = str(key).partition("::")
        uid = um.get((plat, aid), "")
        if uid:
            done.add(uid)
    return done


def _ro_today_state(conn, platform: str, account_id: str) -> dict:
    st = store.ro_checkin_state(conn).get(_ro_key(platform, account_id)) or {}
    return st if st.get("date") == date.today().isoformat() else {}


def _ro_done_status(conn, platform: str, account_id: str) -> str:
    """今日已完成时返回对应状态，否则返回空串。

    WorkBuddy 的活动可能稍后才开放。
    """
    state = _ro_today_state(conn, platform, account_id)
    status = state.get("status")
    if status in ("success", "already_checked"):
        return status
    if status == "inactive":
        if state.get("manual_required") or state.get("terminal") is True:
            return "inactive"
        if state.get("terminal") is False:
            return ""
        if platform not in _RETRY_INACTIVE_PLATFORMS:
            return "inactive"
    return ""


def _ro_checked_today(conn, platform: str, account_id: str) -> bool:
    return bool(_ro_done_status(conn, platform, account_id))


def _ro_accounts(platform: str, force: bool = False) -> list[dict]:
    now = time.time()
    hit = _RO_ACC_CACHE.get(platform)
    if hit and not force and now - hit[0] < _RO_ACC_TTL:
        cached = hit[1]
    else:
        try:
            cached = ro_common.read_accounts(platform, force=True)
        except Exception:
            cached = []
        _RO_ACC_CACHE[platform] = (now, cached)
    # 隐藏账号仅从列表移除，同时不再参与签到任务/自动签到
    try:
        conn = store.connect()
        try:
            hidden = store.hidden_ro_accounts(conn)
        finally:
            conn.close()
    except Exception:
        hidden = set()
    if hidden:
        return [a for a in cached if _ro_key(platform, str(a.get("id") or "")) not in hidden]
    return cached


def _ro_checkin_account(platform: str, acc: dict) -> dict:
    try:
        # 手动签到与后台调度共用同一把运行锁，避免同账号并发领取。
        with _CHECKIN_RUN_LOCK:
            return ro_common.checkin_account(platform, acc)
    except Exception as exc:
        return {"ok": False, "status": "failed", "message": f"执行异常：{exc}"}


def _maybe_auto_open_xhx_claim(conn, platform: str, account_id: str, res: dict,
                               retry_interval: float = 0) -> dict | None:
    """小浣熊检测到需手动完成官方验证时自动打开本机领取页（受签到设置控制，每账号每天一次）。"""
    if platform != xiaohuanxiong.PLATFORM or not isinstance(res, dict):
        return None
    if not res.get("manual_required"):
        return None
    try:
        # 平台设置保存的是 xiaohuanxiong 覆盖配置，须按平台读取，避免忽略平台级开关。
        cfg = accounts.get_checkin_config(conn, xiaohuanxiong.PLATFORM)
    except Exception:
        cfg = {}
    if not cfg.get("xhx_claim_auto_open", True):
        return None
    opened = xiaohuanxiong.auto_open_claim_page(account_id, retry_interval=retry_interval)
    if opened.get("opened") and opened.get("key"):
        res["claim_auto_opened"] = True
        res["claim_key"] = str(opened.get("key") or "")
        base_msg = str(res.get("message") or xiaohuanxiong.MANUAL_CLAIM_MSG)
        if "自动打开本机领取页" not in base_msg:
            res["message"] = base_msg + "；已自动打开本机领取页，完成验证后自动到账"
    elif not opened.get("ok") and not opened.get("skipped"):
        res["claim_auto_open_error"] = str(opened.get("error") or "打开领取页失败")
    return opened


def _maybe_auto_open_xhx_manual_state(conn, platform: str, account_id: str,
                                      retry_interval: float = 0) -> dict:
    """小浣熊当天已落库为「需手动领取」时补触发一次自动打开领取页。

    账号状态刷新会把 manual_required 写为 inactive；调度与手动签到不能因此直接跳过，
    否则默认一分钟账号刷新下领取页永远不会自动打开。不重复请求官方接口，只读取本地状态。
    """
    if platform == doubao.PLATFORM:
        st = doubao.stored_checkin_view(_ro_today_state(conn, platform, account_id))
        if st.get("status") != "inactive" or not st.get("manual_required"):
            return {}
        return {
            "ok": True, "skipped": True, "status": "inactive", "active": False,
            "manual_required": True,
            "message": str(st.get("message") or doubao.SIGNIN_OFFICIAL_CLIENT_MESSAGE),
        }
    if platform != xiaohuanxiong.PLATFORM:
        return {}
    st = _ro_today_state(conn, platform, account_id)
    if st.get("status") != "inactive" or not st.get("manual_required"):
        return {}
    res = {"ok": True, "skipped": True, "status": "inactive", "active": False,
           "manual_required": True,
           "message": str(st.get("message") or xiaohuanxiong.MANUAL_CLAIM_MSG)}
    _maybe_auto_open_xhx_claim(conn, platform, account_id, res, retry_interval=retry_interval)
    return res


def _refresh_ro_quota(conn, platform: str, account_id: str) -> None:
    """只读平台签到成功后同步刷新该账号额度缓存，与 TRAE 行为保持一致。"""
    try:
        from . import cockpit
        sq = ro_common.quota_summary(platform, account_id)
        if isinstance(sq, dict) and cockpit.quota_status_kind(sq) == "ok":
            store.update_account_quota(conn, platform, account_id, sq)
    except Exception:
        pass


def _refresh_trae_cn_siblings(conn, acc: dict, result: dict | None = None,
                              action: str = "manual") -> None:
    """CN 双端同 UID 共用签到结果，确认后同步兄弟账号状态并刷新额度。"""
    uid = str(acc.get("uid") or "").strip()
    if not uid or str(acc.get("platform") or "") not in trae.CN_PLATFORMS:
        return
    for row in accounts.list_accounts(conn):
        if (row.get("platform") not in trae.CN_PLATFORMS
                or str(row.get("uid") or "").strip() != uid
                or str(row.get("id") or "") == str(acc.get("id") or "")):
            continue
        full = accounts.get_account(conn, row["id"])
        if not full:
            continue
        if isinstance(result, dict) and result.get("status") in ("success", "already_checked"):
            if not _checked_today(full):
                accounts.record_checkin(
                    conn, full, "already_checked",
                    "同一账号已在其他 TRAE 国内版平台完成今日签到",
                    credit=result.get("credits"), action=action, duration_ms=0,
                )
            _persist_trae_checkin_info(conn, full, result)
        try:
            trae.refresh_account_credits(conn, row["id"], full)
        except Exception:
            pass


def _prune_trae_cn_checkin_logs(conn, now: datetime | None = None) -> int:
    """自动签到日志只保留最近 30 天，手动签到记录不做删除。"""
    cutoff = ((now or datetime.now()).date() - timedelta(days=30)).isoformat()
    placeholders = ",".join("?" for _ in trae.CN_PLATFORMS)
    cur = conn.execute(
        f"DELETE FROM checkin_logs WHERE platform IN ({placeholders})"
        " AND action = 'auto' AND date IS NOT NULL AND date <> '' AND date < ?",
        (*trae.CN_PLATFORMS, cutoff),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def run_trae_cn_all(conn, force: bool = True) -> dict:
    """TRAE 国内双端立即签到；同 UID 仅执行代表账号并按日聚合日志。"""
    started = time.monotonic()
    if not _TRAE_CHECKIN_ROUND_LOCK.acquire(blocking=False):
        return {"ok": True, "status": "already_running", "duration_ms": 0, "results": []}
    try:
        return _run_trae_cn_all_locked(conn, force=force, started=started)
    finally:
        _TRAE_CHECKIN_ROUND_LOCK.release()


def _run_trae_cn_all_locked(conn, *, force: bool, started: float) -> dict:
    cfg = accounts.get_checkin_config(conn, "trae_cn")
    if not force and not cfg.get("enabled"):
        return {"ok": True, "status": "disabled", "duration_ms": 0, "results": []}
    rows = [a for a in accounts.list_accounts(conn)
            if a.get("platform") in trae.CN_PLATFORMS and (force or a.get("enabled"))]
    if not rows:
        if force:
            try:
                store.log_checkin(conn, "trae_cn", "", "", "no_accounts",
                                  "没有可签到的 TRAE 国内版账号", None, action="auto")
            except Exception:
                pass
            _prune_trae_cn_checkin_logs(conn)
        return {"ok": True, "status": "no_accounts",
                "duration_ms": int((time.monotonic() - started) * 1000),
                "results": []}
    reps = _trae_cn_representatives(rows)
    results: list[dict] = []
    seen: set[str] = set()
    for acc in rows:
        uid = str(acc.get("uid") or "").strip()
        if uid and (uid in seen or _is_trae_cn_duplicate(acc, reps)):
            continue
        if uid:
            seen.add(uid)
        if not force and not accounts.get_checkin_config(conn, acc.get("platform")).get("enabled"):
            continue
        result = run_checkin(conn, acc["id"], action="auto", force=force)
        results.append({
            "account_id": acc["id"],
            "email": acc.get("email") or "",
            "name": acc.get("name") or "",
            "platform": acc.get("platform"),
            **result,
        })
        time.sleep(0.15)
    _prune_trae_cn_checkin_logs(conn)
    effective = [item for item in results if item.get("status") != "inactive"]
    failed = sum(1 for item in effective
                 if item.get("status") not in ("success", "already_checked", "unsupported"))
    succeeded = any(item.get("status") in ("success", "already_checked") for item in effective)
    overall = ("no_accounts" if not effective else
               "success" if failed == 0 else
               "partial" if succeeded else "failed")
    return {"ok": True, "status": overall,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "results": results}


def trae_cn_checkin_logs(conn, limit: int = 30) -> dict:
    """按日期合并 TRAE 国内双端签到明细，返回 Cockpit 自动签到日志结构。"""
    placeholders = ",".join("?" for _ in trae.CN_PLATFORMS)
    days = [str(row["date"] or "") for row in conn.execute(
        f"SELECT DISTINCT date FROM checkin_logs WHERE platform IN ({placeholders})"
        " AND action = 'auto' AND date IS NOT NULL AND date <> ''"
        " ORDER BY date DESC LIMIT ?",
        (*trae.CN_PLATFORMS, max(1, int(limit))),
    ).fetchall()]
    rows = []
    if days:
        day_marks = ",".join("?" for _ in days)
        rows = conn.execute(
            f"SELECT * FROM checkin_logs WHERE platform IN ({placeholders})"
            f" AND action = 'auto' AND date IN ({day_marks}) ORDER BY id DESC",
            (*trae.CN_PLATFORMS, *days),
        ).fetchall()
    by_day: dict[str, dict[str, dict]] = {}
    by_day_duration: dict[str, int] = {}
    for row in rows:
        item = dict(row)
        day = str(item.get("date") or str(item.get("ts") or "")[:10])
        if not day:
            continue
        aid = str(item.get("account_id") or "")
        details = by_day.setdefault(day, {})
        try:
            by_day_duration[day] = by_day_duration.get(day, 0) + max(
                0, int(item.get("duration_ms") or 0))
        except (TypeError, ValueError):
            pass
        if not aid:
            continue
        if aid in details:
            continue
        status = str(item.get("status") or "failed")
        if status in ("error",):
            status = "failed"
        if status == "invalid":
            status = "failed"
        details[aid] = {
            "accountId": aid,
            "email": item.get("account_name") or aid,
            "status": status,
            "time": str(item.get("ts") or "")[11:19],
            "message": item.get("message") or "",
            "credit": item.get("credit"),
        }
    out: list[dict] = []
    for day in sorted(by_day, reverse=True)[:max(1, int(limit))]:
        details = list(by_day[day].values())
        success_count = sum(1 for d in details if d["status"] == "success")
        already_count = sum(1 for d in details if d["status"] == "already_checked")
        failed_count = sum(1 for d in details if d["status"] == "failed")
        inactive_count = sum(1 for d in details if d["status"] == "inactive")
        total = sum(1 for d in details if d["status"] != "inactive")
        overall = ("no_accounts" if total == 0
                   else "success" if failed_count == 0
                   else "partial" if success_count or already_count
                   else "failed")
        out.append({
            "id": day,
            "timestamp": f"{day} {max((d['time'] for d in details), default='00:00:00')}",
            "date": day,
            "duration_ms": by_day_duration.get(day, 0),
            "total_accounts": total,
            "success_count": success_count,
            "already_checked_count": already_count,
            "failed_count": failed_count,
            "inactive_count": inactive_count,
            "status": overall,
            "details": details,
        })
    return {"ok": True, "logs": out, "total": len(out)}


def clear_trae_cn_checkin_logs(conn) -> dict:
    placeholders = ",".join("?" for _ in trae.CN_PLATFORMS)
    cur = conn.execute(
        f"DELETE FROM checkin_logs WHERE platform IN ({placeholders}) AND action = 'auto'",
        trae.CN_PLATFORMS,
    )
    conn.commit()
    return {"ok": True, "cleared": int(cur.rowcount or 0)}


def minimax_checkin_logs(conn, limit: int = 30) -> dict:
    """按日期聚合并保留最近 N 天 MiniMax 手动/自动签到结果。"""
    limit = max(1, min(100, int(limit or 30)))
    days = [str(row["date"] or "") for row in conn.execute(
        "SELECT DISTINCT date FROM checkin_logs WHERE platform = ?"
        " AND date IS NOT NULL AND date <> '' ORDER BY date DESC LIMIT ?",
        (mm.PLATFORM, limit),
    ).fetchall()]
    rows = []
    if days:
        marks = ",".join("?" for _ in days)
        rows = conn.execute(
            f"SELECT * FROM checkin_logs WHERE platform = ? AND date IN ({marks})"
            " ORDER BY id DESC",
            (mm.PLATFORM, *days),
        ).fetchall()
    by_day: dict[str, dict[str, dict]] = {}
    by_day_duration: dict[str, int] = {}
    for row in rows:
        item = dict(row)
        day = str(item.get("date") or str(item.get("ts") or "")[:10])
        if not day:
            continue
        aid = str(item.get("account_id") or "")
        details = by_day.setdefault(day, {})
        try:
            by_day_duration[day] = by_day_duration.get(day, 0) + max(
                0, int(item.get("duration_ms") or 0))
        except (TypeError, ValueError):
            pass
        if not aid:
            # no_accounts 占位记录：只保留当天的日志条目，不计入账号明细。
            continue
        if aid in details:
            continue
        status = str(item.get("status") or "failed")
        if status in ("error", "invalid"):
            status = "failed"
        details[aid] = {
            "account_id": aid,
            "accountId": aid,
            "email": item.get("account_name") or aid,
            "status": status,
            "time": str(item.get("ts") or "")[11:19],
            "message": item.get("message") or "",
            "credit": item.get("credit"),
        }
    out = []
    for day in sorted(by_day, reverse=True)[:limit]:
        details = list(by_day[day].values())
        success_count = sum(1 for d in details if d["status"] == "success")
        already_count = sum(1 for d in details if d["status"] == "already_checked")
        failed_count = sum(1 for d in details if d["status"] == "failed")
        inactive_count = sum(1 for d in details if d["status"] == "inactive")
        total = len(details)
        overall = ("no_accounts" if total == 0
                   else "success" if failed_count == 0 and inactive_count == 0
                   else "partial" if success_count or already_count
                   else "failed")
        out.append({
            "id": day,
            "timestamp": f"{day} {max((d['time'] for d in details), default='00:00:00')}",
            "date": day,
            "duration_ms": by_day_duration.get(day, 0),
            "total_accounts": total,
            "success_count": success_count,
            "already_checked_count": already_count,
            "failed_count": failed_count,
            "inactive_count": inactive_count,
            "status": overall,
            "details": details,
        })
    return {"ok": True, "logs": out, "total": len(out)}


def clear_minimax_checkin_logs(conn) -> dict:
    cur = conn.execute(
        "DELETE FROM checkin_logs WHERE platform = ?", (mm.PLATFORM,))
    conn.commit()
    return {"ok": True, "cleared": int(cur.rowcount or 0)}


def _persist_trae_checkin_info(conn, acc: dict, result: dict) -> None:
    status = result.get("status")
    if status not in ("success", "already_checked"):
        return
    try:
        extra = json.loads(acc.get("extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    if not isinstance(extra, dict):
        extra = {}
    updated = False
    for key in ("last_checkin_time", "checkin_streak", "checkin_rewards",
                "checkin_dates", "streak_bonus_days", "streak_bonus_credit"):
        if result.get(key) is not None:
            extra[key] = result[key]
            updated = True
    if result.get("checkin_streak") is None:
        base = int(extra.get("checkin_streak") or 0)
        extra["checkin_streak"] = base + 1 if status == "success" else max(base, 1)
        updated = True
    if result.get("last_checkin_time") is None:
        extra["last_checkin_time"] = int(time.time())
        updated = True
    if extra.get("checkin_rewards") is None and result.get("credits") is not None:
        extra["checkin_rewards"] = {"credit": result.get("credits")}
        updated = True
    if updated:
        accounts.update_account(conn, acc["id"], extra=json.dumps(extra, ensure_ascii=False))
        acc["extra"] = json.dumps(extra, ensure_ascii=False)


def _ro_persist(conn, platform: str, account_id: str, name: str, res: dict, action: str,
                refresh_quota: bool = True, acc: dict | None = None,
                duration_ms: int = 0) -> None:
    today = date.today().isoformat()
    status = res.get("status") or ("success" if res.get("ok") else "failed")
    prev = store.ro_checkin_state(conn).get(f"{platform}::{account_id}") or {}
    prev_status = prev.get("status") if prev.get("date") == today else ""
    info: dict = {}
    streak = res.get("streak_days")
    if streak is None and status in ("success", "already_checked"):
        base = int(prev.get("checkin_streak") or 0)
        streak = base + (1 if status == "success" and prev_status != "success" else 0)
        if streak == 0 and status == "already_checked":
            streak = base or 1
    if streak is not None:
        info["checkin_streak"] = int(streak)
    for key in ("checkin_dates", "streak_bonus_days", "streak_bonus_credit"):
        if res.get(key) is not None:
            info[key] = res[key]
    if status in ("success", "already_checked"):
        info["last_checkin_time"] = int(time.time())
        reward = res.get("reward")
        if reward is None and res.get("credit") is not None:
            reward = {"credit": res.get("credit")}
        if reward is not None:
            info["checkin_rewards"] = reward
    if info:
        try:
            source = acc if isinstance(acc, dict) else {}
            if platform == mm.PLATFORM:
                mm.update_checkin_info(
                    {"account_id": account_id, "id": account_id,
                     "uid": str(source.get("uid") or ""), "extra": source.get("extra") or {}},
                    info,
                )
            else:
                wb.update_checkin_info(
                    platform, account_id, info,
                    uid=str(res.get("uid") or source.get("uid") or source.get("id") or ""),
                    enterprise_id=str(res.get("enterprise_id") or source.get("enterprise_id") or ""),
                )
        except Exception:
            pass
    state_extra = dict(info)
    if platform in (xiaohuanxiong.PLATFORM, doubao.PLATFORM):
        # 需手动处理的状态在调度与手动签到时仍要能识别。
        state_extra["manual_required"] = bool(res.get("manual_required"))
    for key in ("terminal", "retryable"):
        if res.get(key) is not None:
            state_extra[key] = bool(res.get(key))
    # 活动未开放的自动重试不重复写签到历史：同一天已记录过 inactive 就只刷新状态。
    should_log = not (status == "inactive" and prev_status == "inactive")
    if res.get("ok"):
        store.set_ro_checkin_state(conn, platform, account_id, today, status,
                                   res.get("credit"), res.get("message"), extra=state_extra)
        if should_log:
            store.log_checkin(conn, platform, account_id, name or account_id,
                              status, res.get("message") or "", res.get("credit"),
                              action=action, duration_ms=duration_ms)
    elif status == "inactive":
        store.set_ro_checkin_state(conn, platform, account_id, today, "inactive", None,
                                   res.get("message") or "当前不可签到", extra=state_extra)
        if should_log:
            store.log_checkin(conn, platform, account_id, name or account_id,
                              "inactive", res.get("message") or "", None,
                              action=action, duration_ms=duration_ms)
    else:
        bad = bool(res.get("auth")) or status == "invalid"
        final_status = "invalid" if bad else "failed"
        credit = res.get("credit") if res.get("partial") else None
        store.set_ro_checkin_state(conn, platform, account_id, today,
                                   final_status, credit, res.get("message") or "", extra=state_extra)
        store.log_checkin(conn, platform, account_id, name or account_id,
                          final_status, res.get("message") or "", credit,
                          action=action, duration_ms=duration_ms)
    ro_common.persist_status(conn, platform, {account_id: res}, today)
    obtained_credit = res.get("partial") and res.get("credit") is not None
    if refresh_quota and (obtained_credit or (res.get("ok") and status in ("success", "already_checked"))):
        _refresh_ro_quota(conn, platform, account_id)


def run_checkin(conn, account_id: str, action: str = "manual", force: bool = False) -> dict:
    acc = accounts.get_account(conn, account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    if str(acc.get("platform") or "") in trae.PLATFORMS and not trae.is_checkin_platform(acc.get("platform")):
        return {"ok": True, "skipped": True, "status": "unsupported",
                "message": "该 TRAE 平台暂不支持每日签到"}
    if not force and _checked_today(acc):
        return {"ok": True, "skipped": True, "status": "already_checked",
                "message": "今日已签到，跳过"}
    adapter = _adapter(acc["platform"])
    if not adapter:
        return {"ok": False, "error": f"{acc['platform']} 暂无签到适配器"}
    started = time.monotonic()
    with _CHECKIN_RUN_LOCK:
        try:
            result = adapter.claim(acc)
        except trae.TraeAuthError as exc:
            result = {"status": "invalid", "message": str(exc) or "登录已失效，请重新登录"}
        except Exception as exc:  # 网络异常等
            result = {"status": "error", "message": f"执行异常：{exc}"}
    if result.get("auth") and result.get("status") not in ("success", "already_checked"):
        result["status"] = "invalid"
    duration_ms = int((time.monotonic() - started) * 1000)
    accounts.record_checkin(conn, acc, result["status"], result.get("message", ""),
                            credit=result.get("credits"), action=action,
                            duration_ms=duration_ms)
    if str(acc.get("platform") or "") in trae.PLATFORMS:
        _persist_trae_checkin_info(conn, acc, result)
    ok = result["status"] in ("success", "already_checked")
    refresh = getattr(adapter, "refresh_account_credits", None)
    if refresh and ok and trae.is_checkin_platform(acc.get("platform")):
        try:
            refresh(conn, acc["id"], acc)
        except Exception:
            pass
        _refresh_trae_cn_siblings(conn, acc, result, action)
    return {"ok": ok, **result}


def run_ro_checkin(conn, platform: str, account_id: str, action: str = "manual") -> dict:
    """对 WorkBuddy 四端 / MiniMax Code 的单个账号执行签到，并写入统一状态与日志。"""
    acc = None
    try:
        acc = ro_common.find_account(platform, account_id, force=True)
    except Exception:
        acc = None
    if not acc:
        if platform == mm.PLATFORM:
            msg = "未找到该账号的登录凭据，请点击重新授权"
        elif platform == xiaohuanxiong.PLATFORM:
            msg = "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"
        elif platform == doubao.PLATFORM:
            msg = "未找到该账号的登录凭据，请打开豆包电脑版重新登录并导入"
        else:
            msg = "未找到该账号的登录凭据，请重新登录对应客户端"
        return {"ok": False, "status": "failed", "auth": True, "error": msg, "message": msg}
    name = acc.get("name") or account_id
    if platform in wb.SUPPORTED:
        uid = str(acc.get("uid") or "")
        if uid and uid in _ro_family_done_uids(conn):
            return {"ok": True, "skipped": True, "status": "already_checked",
                    "message": "今日已签到，跳过", "account_id": account_id, "name": name}
    done = _ro_done_status(conn, platform, account_id)
    if done:
        if done == "inactive":
            manual = _maybe_auto_open_xhx_manual_state(conn, platform, account_id)
            if manual:
                return {**manual, "account_id": account_id, "name": name}
        norm = "already_checked" if done == "success" else done
        return {"ok": True, "skipped": True, "status": norm,
                "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过",
                "account_id": account_id, "name": name}
    started = time.monotonic()
    res = _ro_checkin_account(platform, acc)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    _maybe_auto_open_xhx_claim(conn, platform, account_id, res)
    _ro_persist(conn, platform, account_id, name, res, action, acc=acc,
                duration_ms=elapsed_ms)
    return {**res, "account_id": account_id, "name": name}


def run_ro_all(conn, platform: str, action: str = "manual", force: bool = True) -> list[dict]:
    """对 WorkBuddy 四端 / MiniMax Code 的全部账号执行签到（今日已签到直接返回 skipped）。"""
    out = []
    uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, uid_map)
    accounts_list = _ro_accounts(platform, force=force)
    if platform == mm.PLATFORM and action == "auto" and force and not accounts_list:
        # 对齐 Cockpit：强制运行且没有账号时仍记录一条 no_accounts 历史。
        try:
            store.log_checkin(conn, platform, "", "", "no_accounts",
                              "没有可签到的 MiniMax Code 账号", None, action="auto")
        except Exception:
            pass
        return []
    for acc in accounts_list:
        aid = str(acc.get("id") or "")
        if not aid:
            continue
        name = acc.get("name") or aid
        uid = str(acc.get("uid") or "") or uid_map.get((platform, aid), "")
        if platform in wb.SUPPORTED and uid and uid in family_done:
            out.append({"account_id": aid, "name": name, "platform": platform,
                        "ok": True, "skipped": True, "status": "already_checked",
                        "message": "今日已签到，跳过"})
            continue
        done = _ro_done_status(conn, platform, aid)
        if done:
            if uid and done in ("success", "already_checked"):
                family_done.add(uid)
            if done == "inactive":
                manual = _maybe_auto_open_xhx_manual_state(conn, platform, aid)
                if manual:
                    out.append({"account_id": aid, "name": name, "platform": platform, **manual})
                    continue
            norm = "already_checked" if done == "success" else done
            out.append({"account_id": aid, "name": name, "platform": platform,
                        "ok": True, "skipped": True, "status": norm,
                        "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过"})
            continue
        started = time.monotonic()
        res = _ro_checkin_account(platform, acc)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        _maybe_auto_open_xhx_claim(conn, platform, aid, res)
        if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
            family_done.add(uid)
        _ro_persist(conn, platform, aid, name, res, action, refresh_quota=False, acc=acc,
                    duration_ms=elapsed_ms)
        out.append({"account_id": aid, "name": name, "platform": platform, **res})
        time.sleep(0.15)
    if any(r.get("ok") and not r.get("skipped") and r.get("status") in ("success", "already_checked") for r in out):
        try:
            from . import report
            report.sync_platform(conn, platform, with_quota=True)
        except Exception:
            pass
    return out


def run_all(conn, only_due: bool = False, platform: str | None = None) -> list[dict]:
    out = []
    now = datetime.now()
    uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, uid_map)
    all_managed = accounts.list_accounts(conn)
    managed_rows = [
        acc for acc in all_managed
        if acc.get("enabled") and acc.get("platform") not in trae.LEGACY_PLATFORMS
    ]
    if platform:
        managed_rows = [acc for acc in managed_rows if acc.get("platform") == platform]
    trae_reps = _trae_cn_representatives(managed_rows)
    for acc in managed_rows:
        if not acc.get("enabled"):
            continue
        if _is_trae_cn_duplicate(acc, trae_reps):
            out.append({"account_id": acc["id"], "name": acc.get("name"),
                        "platform": acc.get("platform"), "ok": True, "skipped": True,
                        "status": "already_checked",
                        "message": "同一账号已在其它 TRAE 国内版平台处理，跳过"})
            continue
        if str(acc.get("platform") or "") in trae.PLATFORMS and not trae.is_checkin_platform(acc.get("platform")):
            continue
        cfg = accounts.get_checkin_config(conn, acc.get("platform"))
        if only_due and not cfg.get("enabled"):
            continue
        if _checked_today(acc):
            out.append({"account_id": acc["id"], "name": acc.get("name"),
                        "platform": acc.get("platform"), "ok": True, "skipped": True,
                        "status": "already_checked", "message": "今日已签到，跳过"})
            continue
        if only_due:
            minute = acc.get("schedule_minute")
            if minute is None:
                continue
            if now.hour * 60 + now.minute < minute:
                continue
        r = run_checkin(conn, acc["id"], action="auto" if only_due else "manual")
        out.append({"account_id": acc["id"], "name": acc.get("name"),
                    "platform": acc.get("platform"), **r})
        time.sleep(1.2)  # 同一平台连续请求之间稍作停顿
    for plat in RO_PLATFORMS:
        if platform and platform != plat:
            continue
        plat_cfg = accounts.get_checkin_config(conn, plat)
        if only_due and not plat_cfg.get("enabled"):
            continue
        new_ok = False
        for acc in _ro_accounts(plat, force=not only_due):
            aid = str(acc.get("id") or "")
            if not aid:
                continue
            name = acc.get("name") or aid
            uid = str(acc.get("uid") or "") or uid_map.get((plat, aid), "")
            if plat in wb.SUPPORTED and uid and uid in family_done:
                out.append({"account_id": aid, "name": name, "platform": plat,
                            "ok": True, "skipped": True, "status": "already_checked",
                            "message": "今日已签到，跳过"})
                continue
            done = _ro_done_status(conn, plat, aid)
            if done:
                if uid and done in ("success", "already_checked"):
                    family_done.add(uid)
                if done == "inactive":
                    manual = _maybe_auto_open_xhx_manual_state(conn, plat, aid)
                    if manual:
                        out.append({"account_id": aid, "name": name, "platform": plat, **manual})
                        continue
                norm = "already_checked" if done == "success" else done
                out.append({"account_id": aid, "name": name, "platform": plat,
                            "ok": True, "skipped": True, "status": norm,
                            "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过"})
                continue
            if only_due:
                minute = accounts.ensure_ro_schedule(conn, plat, aid, plat_cfg)
                if minute is None or now.hour * 60 + now.minute < minute:
                    continue
            started = time.monotonic()
            res = _ro_checkin_account(plat, acc)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _maybe_auto_open_xhx_claim(conn, plat, aid, res)
            if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
                family_done.add(uid)
            _ro_persist(conn, plat, aid, name, res,
                        action="auto" if only_due else "manual", refresh_quota=False, acc=acc,
                        duration_ms=elapsed_ms)
            if res.get("ok") and res.get("status") in ("success", "already_checked"):
                new_ok = True
            out.append({"account_id": aid, "name": name, "platform": plat, **res})
            time.sleep(0.15)
        if new_ok:
            try:
                from . import report
                report.sync_platform(conn, plat, with_quota=True)
            except Exception:
                pass
    return out


def _loop():
    while True:
        try:
            conn = store.connect()
            try:
                _tick(conn)
            finally:
                conn.close()
        except Exception:
            pass
        time.sleep(20)


def _retry_pop(key: str) -> None:
    with _state_lock:
        _retry_state.pop(key, None)


def _retry_stop(key: str, today: str, max_retries: int) -> None:
    with _state_lock:
        _retry_state[key] = {
            "date": today, "attempts": max_retries + 1, "next": 0, "stopped": True,
        }


def _retry_defer(key: str, today: str, interval: int) -> None:
    """活动暂未开放：不消耗失败重试次数，按重试间隔继续等待，直到窗口结束或签到成功。"""
    with _state_lock:
        st = _retry_state.get(key)
        # ``_due_for_retry`` 已为本次执行计算好下一次间隔；这里沿用该值，
        # 避免刚执行完的 inactive 重试在等待间隔上再次翻倍。
        delay = (st.get("delay") if st and st.get("date") == today else None)
        if not delay:
            delay = _next_retry_delay(interval)
        _retry_state[key] = {"date": today, "attempts": 0,
                             "next": time.time() + delay, "delay": delay}


def _next_retry_delay(base: int, previous: int | None = None) -> int:
    if previous and previous > 0:
        return int(min(MAX_RETRY_DELAY, previous * 2))
    return int(min(MAX_RETRY_DELAY, max(60, int(base or INITIAL_RETRY_DELAY))))


def _due_for_retry(key: str, today: str, max_retries: int, interval: int) -> bool:
    with _state_lock:
        st = _retry_state.get(key)
        if st and st.get("date") == today:
            # max_retries=0 对齐 Cockpit：不设次数上限，按指数退避持续到成功、终态或跨日；
            # 正数仍保留为用户的显式重试上限。
            capped = max_retries > 0 and st.get("attempts", 0) > max_retries
            if st.get("stopped") or capped or time.time() < st.get("next", 0):
                return False
            attempts = st["attempts"] + 1
            delay = _next_retry_delay(interval, st.get("delay"))
        else:
            attempts = 1
            delay = _next_retry_delay(interval)
        _retry_state[key] = {"date": today, "attempts": attempts,
                             "next": time.time() + delay, "delay": delay}
        return True


def _tick_trae_managed(conn, today: str, cur_min: int) -> bool:
    """执行一轮到点的 TRAE 托管签到；返回本轮是否实际调用了签到接口。"""
    trae_cn_done: set[str] = set()
    ran = False
    managed_rows = [a for a in accounts.list_accounts(conn) if a.get("enabled")]
    trae_reps = _trae_cn_representatives(managed_rows)
    for acc in managed_rows:
        plat_m = str(acc.get("platform") or "")
        if plat_m in trae.PLATFORMS and not trae.is_checkin_platform(plat_m):
            continue
        if not acc.get("enabled"):
            continue
        if _is_trae_cn_duplicate(acc, trae_reps):
            continue
        cfg = accounts.get_checkin_config(conn, plat_m)
        if not cfg.get("enabled"):
            continue
        uid_m = str(acc.get("uid") or "").strip()
        if plat_m in trae.CN_PLATFORMS and uid_m:
            if (acc.get("last_checkin_date") == today
                    and acc.get("last_checkin_status") in ("success", "already_checked")):
                trae_cn_done.add(uid_m)
                continue
            if uid_m in trae_cn_done:
                continue
        max_retries = int(cfg.get("max_retries", 0))
        interval = int(cfg.get("retry_interval", 5)) * 60
        minute = acc.get("schedule_minute")
        if minute is None or cur_min < minute:
            continue
        if _checked_today(acc):
            continue
        key = acc["id"]
        if not _due_for_retry(key, today, max_retries, interval):
            continue
        r = run_checkin(conn, acc["id"], action="auto")
        ran = True
        if r.get("ok"):
            _retry_pop(key)  # 已成功，清掉重试状态
            if plat_m in trae.CN_PLATFORMS and uid_m and r.get("status") in ("success", "already_checked"):
                trae_cn_done.add(uid_m)
            if not r.get("skipped"):
                try:
                    from . import report
                    report.sync_platform(conn, acc["platform"])
                except Exception:
                    pass
        elif r.get("status") in ("invalid", "unsupported"):
            _retry_stop(key, today, max_retries)
        elif r.get("status") == "inactive":
            if plat_m in _RETRY_INACTIVE_PLATFORMS:
                _retry_defer(key, today, interval)
            else:
                _retry_stop(key, today, max_retries)
    return ran


def _tick(conn):
    now = datetime.now()
    today = now.date().isoformat()
    cur_min = now.hour * 60 + now.minute
    # 1) 托管账号（TRAE 四端；仅国内版支持签到）
    trae_ran = False
    if _TRAE_CHECKIN_ROUND_LOCK.acquire(blocking=False):
        try:
            trae_ran = _tick_trae_managed(conn, today, cur_min)
        finally:
            _TRAE_CHECKIN_ROUND_LOCK.release()
    if trae_ran:
        try:
            _prune_trae_cn_checkin_logs(conn)
        except Exception:
            pass
    # 2) WorkBuddy 四端 + MiniMax Code（同一 UID 在多个 WorkBuddy 平台只签到一次）
    roi_uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, roi_uid_map)
    for plat in RO_PLATFORMS:
        cfg = accounts.get_checkin_config(conn, plat)
        if not cfg.get("enabled"):
            continue
        max_retries = int(cfg.get("max_retries", 0))
        interval = int(cfg.get("retry_interval", 5)) * 60
        for acc in _ro_accounts(plat):
            aid = str(acc.get("id") or "")
            if not aid:
                continue
            uid = str(acc.get("uid") or "") or roi_uid_map.get((plat, aid), "")
            if plat in wb.SUPPORTED and uid and uid in family_done:
                continue
            if _ro_checked_today(conn, plat, aid):
                state_today = _ro_today_state(conn, plat, aid)
                if uid and state_today.get("status") in ("success", "already_checked"):
                    family_done.add(uid)
                elif plat == xiaohuanxiong.PLATFORM:
                    minute = accounts.ensure_ro_schedule(conn, plat, aid, cfg)
                    if minute is not None and cur_min >= minute:
                        _maybe_auto_open_xhx_manual_state(
                            conn, plat, aid,
                            retry_interval=xiaohuanxiong.CLAIM_AUTO_RETRY_SECONDS)
                continue
            minute = accounts.ensure_ro_schedule(conn, plat, aid, cfg)
            if minute is None or cur_min < minute:
                continue
            key = _ro_key(plat, aid)
            if plat in _RETRY_INACTIVE_PLATFORMS and cur_min >= int(cfg.get("window_end") or 1440):
                prev = store.ro_checkin_state(conn).get(f"{plat}::{aid}") or {}
                if prev.get("date") == today and prev.get("status") == "inactive":
                    # 已确认今天不可签到且窗口已结束：不再发起多余请求。
                    _retry_stop(key, today, max_retries)
                    continue
            if not _due_for_retry(key, today, max_retries, interval):
                continue
            started = time.monotonic()
            res = _ro_checkin_account(plat, acc)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _maybe_auto_open_xhx_claim(conn, plat, aid, res)
            if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
                family_done.add(uid)
            _ro_persist(conn, plat, aid, acc.get("name") or aid, res, "auto", acc=acc,
                        duration_ms=elapsed_ms)
            if res.get("ok") and res.get("status") != "inactive":
                _retry_pop(key)
            elif res.get("terminal"):
                _retry_stop(key, today, max_retries)
            elif res.get("status") == "inactive":
                # 活动可能稍后才开放：窗口内继续按间隔重试，不写入今日终态。
                terminal = res.get("terminal")
                retryable = bool(res.get("retryable"))
                can_retry = ((terminal is False)
                             or (terminal is None and (retryable or plat in _RETRY_INACTIVE_PLATFORMS)))
                if not can_retry or cur_min >= int(cfg.get("window_end") or 1440):
                    _retry_stop(key, today, max_retries)
                else:
                    _retry_defer(key, today, interval)
            elif res.get("status") == "invalid":
                _retry_stop(key, today, max_retries)


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="wool-scheduler").start()
