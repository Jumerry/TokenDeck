"""签到执行器 + 后台定时调度（TRAE 国内版 / WorkBuddy 四端 / MiniMax Code 统一）。"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime

from . import accounts, huaweiyundao, mm, store, trae, wb, xiaohuanxiong

ADAPTERS = {trae.PLATFORM: trae}
RO_PLATFORMS = tuple(wb.SUPPORTED) + (mm.PLATFORM, huaweiyundao.PLATFORM, xiaohuanxiong.PLATFORM)

_state_lock = threading.Lock()
_retry_state: dict[str, dict] = {}  # key -> {"date": iso, "attempts": n, "next": ts}
_RO_ACC_CACHE: dict[str, tuple[float, list[dict]]] = {}
_RO_ACC_TTL = 55.0
_started = False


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
    out: dict[tuple[str, str], str] = {}
    try:
        for plat in wb.SUPPORTED:
            try:
                rows = wb.read_accounts(plat)
            except Exception:
                continue
            for a in rows:
                aid = str(a.get("id") or "")
                uid = str(a.get("uid") or "")
                if aid and uid:
                    out[(plat, aid)] = uid
    except Exception:
        pass
    return out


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

    WorkBuddy 的 inactive 只表示当前活动窗口未开放，不能作为今日终态；
    MiniMax 的 inactive 保持原终态语义，避免无意义重复请求。
    """
    status = _ro_today_state(conn, platform, account_id).get("status")
    if status in ("success", "already_checked"):
        return status
    if status == "inactive" and platform not in wb.SUPPORTED:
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
            if platform == mm.PLATFORM:
                cached = mm.read_accounts(force=True)
            elif platform == huaweiyundao.PLATFORM:
                cached = huaweiyundao.read_accounts(force=True)
            elif platform == xiaohuanxiong.PLATFORM:
                cached = xiaohuanxiong.read_accounts(force=True)
            elif platform in wb.SUPPORTED:
                cached = wb.read_accounts(platform, force=True)
            else:
                cached = []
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
        if platform == mm.PLATFORM:
            return mm.checkin_account(platform, acc)
        if platform == huaweiyundao.PLATFORM:
            return huaweiyundao.checkin_account(platform, acc)
        if platform == xiaohuanxiong.PLATFORM:
            return xiaohuanxiong.checkin_account(platform, acc)
        return wb.checkin_account(platform, acc)
    except Exception as exc:
        return {"ok": False, "status": "failed", "message": f"执行异常：{exc}"}


def _refresh_ro_quota(conn, platform: str, account_id: str) -> None:
    """WorkBuddy / MiniMax 签到成功后同步刷新该账号额度缓存，与 TRAE 行为保持一致。"""
    try:
        from . import cockpit
        if platform == mm.PLATFORM:
            acc = mm.find_account(account_id, force=True)
            if not acc:
                return
            sq = cockpit.summarize_quota(platform, mm.quota(acc))
        elif platform == huaweiyundao.PLATFORM:
            acc = huaweiyundao.find_account(account_id, force=True)
            if not acc:
                return
            sq = cockpit.summarize_quota(platform, huaweiyundao.quota(acc))
        elif platform == xiaohuanxiong.PLATFORM:
            acc = xiaohuanxiong.find_account(account_id, force=True)
            if not acc:
                return
            sq = cockpit.summarize_quota(platform, xiaohuanxiong.quota(acc))
        else:
            sq = cockpit.wb_resource_quota(platform, account_id)
        if isinstance(sq, dict) and not sq.get("error") and sq.get("status") not in ("error", "failed", "invalid"):
            store.update_account_quota(conn, platform, account_id, sq)
    except Exception:
        pass


def _ro_persist(conn, platform: str, account_id: str, name: str, res: dict, action: str,
                refresh_quota: bool = True) -> None:
    today = date.today().isoformat()
    status = res.get("status") or ("success" if res.get("ok") else "failed")
    prev = store.ro_checkin_state(conn).get(f"{platform}::{account_id}") or {}
    prev_status = prev.get("status") if prev.get("date") == today else ""
    # 活动未开放的自动重试不重复写签到历史：同一天已记录过 inactive 就只刷新状态。
    should_log = not (status == "inactive" and prev_status == "inactive")
    if res.get("ok"):
        store.set_ro_checkin_state(conn, platform, account_id, today, status,
                                   res.get("credit"), res.get("message"))
        if should_log:
            store.log_checkin(conn, platform, account_id, name or account_id,
                              status, res.get("message") or "", res.get("credit"), action=action)
    elif status == "inactive":
        store.set_ro_checkin_state(conn, platform, account_id, today, "inactive", None,
                                   res.get("message") or "当前不可签到")
        if should_log:
            store.log_checkin(conn, platform, account_id, name or account_id,
                              "inactive", res.get("message") or "", None, action=action)
    else:
        bad = bool(res.get("auth")) or status == "invalid"
        final_status = "invalid" if bad else "failed"
        store.set_ro_checkin_state(conn, platform, account_id, today,
                                   final_status, None, res.get("message") or "")
        store.log_checkin(conn, platform, account_id, name or account_id,
                          final_status, res.get("message") or "", None, action=action)
    if platform == mm.PLATFORM:
        mm.persist_status(conn, {account_id: res}, today)
    elif platform == huaweiyundao.PLATFORM:
        huaweiyundao.persist_status(conn, {account_id: res}, today)
    elif platform == xiaohuanxiong.PLATFORM:
        xiaohuanxiong.persist_status(conn, {account_id: res}, today)
    elif platform in wb.SUPPORTED:
        wb.persist_status(conn, platform, {account_id: res}, today)
    if refresh_quota and res.get("ok") and status in ("success", "already_checked"):
        _refresh_ro_quota(conn, platform, account_id)


def run_checkin(conn, account_id: str, action: str = "manual") -> dict:
    acc = accounts.get_account(conn, account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    if _checked_today(acc):
        return {"ok": True, "skipped": True, "status": "already_checked",
                "message": "今日已签到，跳过"}
    adapter = _adapter(acc["platform"])
    if not adapter:
        return {"ok": False, "error": f"{acc['platform']} 暂无签到适配器"}
    try:
        result = adapter.claim(acc)
    except trae.TraeAuthError as exc:
        result = {"status": "invalid", "message": str(exc) or "登录已失效，请重新登录"}
    except Exception as exc:  # 网络异常等
        result = {"status": "error", "message": f"执行异常：{exc}"}
    if result.get("auth") and result.get("status") not in ("success", "already_checked"):
        result["status"] = "invalid"
    accounts.record_checkin(conn, acc, result["status"], result.get("message", ""),
                            credit=result.get("credits"), action=action)
    ok = result["status"] in ("success", "already_checked")
    refresh = getattr(adapter, "refresh_account_credits", None)
    if refresh and ok:
        try:
            refresh(conn, acc["id"], acc)
        except Exception:
            pass
    return {"ok": ok, **result}


def run_ro_checkin(conn, platform: str, account_id: str, action: str = "manual") -> dict:
    """对 WorkBuddy 四端 / MiniMax Code 的单个账号执行签到，并写入统一状态与日志。"""
    acc = None
    try:
        if platform == mm.PLATFORM:
            acc = mm.find_account(account_id, force=True)
        elif platform == huaweiyundao.PLATFORM:
            acc = huaweiyundao.find_account(account_id, force=True)
        elif platform == xiaohuanxiong.PLATFORM:
            acc = xiaohuanxiong.find_account(account_id, force=True)
        elif platform in wb.SUPPORTED:
            acc = wb.find_account(platform, account_id, force=True)
    except Exception:
        acc = None
    if not acc:
        if platform == mm.PLATFORM:
            msg = "未找到该账号的登录凭据，请点击重新授权"
        elif platform == huaweiyundao.PLATFORM:
            msg = "未找到该账号的登录凭据，请打开 CodeArts Agent 重新登录"
        elif platform == xiaohuanxiong.PLATFORM:
            msg = "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"
        else:
            msg = "未找到该账号的登录凭据，请重新登录对应客户端"
        return {"ok": False, "status": "failed", "auth": True, "error": msg, "message": msg}
    name = acc.get("name") or account_id
    done = _ro_done_status(conn, platform, account_id)
    if done:
        norm = "already_checked" if done == "success" else done
        return {"ok": True, "skipped": True, "status": norm,
                "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过",
                "account_id": account_id, "name": name}
    res = _ro_checkin_account(platform, acc)
    _ro_persist(conn, platform, account_id, name, res, action)
    return {**res, "account_id": account_id, "name": name}


def run_ro_all(conn, platform: str, action: str = "manual", force: bool = True) -> list[dict]:
    """对 WorkBuddy 四端 / MiniMax Code 的全部账号执行签到（今日已签到直接返回 skipped）。"""
    out = []
    uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, uid_map)
    for acc in _ro_accounts(platform, force=force):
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
            norm = "already_checked" if done == "success" else done
            out.append({"account_id": aid, "name": name, "platform": platform,
                        "ok": True, "skipped": True, "status": norm,
                        "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过"})
            continue
        res = _ro_checkin_account(platform, acc)
        if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
            family_done.add(uid)
        _ro_persist(conn, platform, aid, name, res, action, refresh_quota=False)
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
    cfg = accounts.get_checkin_config(conn)
    if only_due and not cfg.get("enabled"):
        return out
    uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, uid_map)
    for acc in accounts.list_accounts(conn):
        if platform and acc.get("platform") != platform:
            continue
        if not acc.get("enabled"):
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
                norm = "already_checked" if done == "success" else done
                out.append({"account_id": aid, "name": name, "platform": plat,
                            "ok": True, "skipped": True, "status": norm,
                            "message": "今日不可签到，跳过" if done == "inactive" else "今日已签到，跳过"})
                continue
            if only_due:
                minute = accounts.ensure_ro_schedule(conn, plat, aid, cfg)
                if minute is None or now.hour * 60 + now.minute < minute:
                    continue
            res = _ro_checkin_account(plat, acc)
            if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
                family_done.add(uid)
            _ro_persist(conn, plat, aid, name, res, action="auto" if only_due else "manual", refresh_quota=False)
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
        _retry_state[key] = {"date": today, "attempts": max_retries + 1, "next": 0}


def _retry_defer(key: str, today: str, interval: int) -> None:
    """活动暂未开放：不消耗失败重试次数，按重试间隔继续等待，直到窗口结束或签到成功。"""
    with _state_lock:
        _retry_state[key] = {"date": today, "attempts": 0, "next": time.time() + interval}


def _due_for_retry(key: str, today: str, max_retries: int, interval: int) -> bool:
    with _state_lock:
        st = _retry_state.get(key)
        if st and st.get("date") == today:
            # 失败次数用完就不再来（attempts 记录的是已执行次数）
            if st.get("attempts", 0) > max_retries or time.time() < st.get("next", 0):
                return False
            attempts = st["attempts"] + 1
        else:
            attempts = 1
        _retry_state[key] = {"date": today, "attempts": attempts, "next": time.time() + interval}
        return True


def _tick(conn):
    now = datetime.now()
    today = now.date().isoformat()
    cur_min = now.hour * 60 + now.minute
    cfg = accounts.get_checkin_config(conn)
    if not cfg.get("enabled"):
        return
    max_retries = int(cfg.get("max_retries", 3))
    interval = int(cfg.get("retry_interval", 15)) * 60
    # 1) 托管账号（TRAE 国内版）
    for acc in accounts.list_accounts(conn):
        if not acc.get("enabled"):
            continue
        minute = acc.get("schedule_minute")
        if minute is None or cur_min < minute:
            continue
        if _checked_today(acc):
            continue
        key = acc["id"]
        if not _due_for_retry(key, today, max_retries, interval):
            continue
        r = run_checkin(conn, acc["id"], action="auto")
        if r.get("ok"):
            _retry_pop(key)  # 已成功，清掉重试状态
            if not r.get("skipped"):
                try:
                    from . import report
                    report.sync_platform(conn, acc["platform"])
                except Exception:
                    pass
        elif r.get("status") == "invalid":
            _retry_stop(key, today, max_retries)  # 登录失效无需当日继续重试
    # 2) WorkBuddy 四端 + MiniMax Code（同一 UID 在多个 WorkBuddy 平台只签到一次）
    roi_uid_map = _ro_uid_map()
    family_done = _ro_family_done_uids(conn, roi_uid_map)
    for plat in RO_PLATFORMS:
        for acc in _ro_accounts(plat):
            aid = str(acc.get("id") or "")
            if not aid:
                continue
            uid = str(acc.get("uid") or "") or roi_uid_map.get((plat, aid), "")
            if plat in wb.SUPPORTED and uid and uid in family_done:
                continue
            if _ro_checked_today(conn, plat, aid):
                if uid and _ro_today_state(conn, plat, aid).get("status") in ("success", "already_checked"):
                    family_done.add(uid)
                continue
            minute = accounts.ensure_ro_schedule(conn, plat, aid, cfg)
            if minute is None or cur_min < minute:
                continue
            key = _ro_key(plat, aid)
            if plat in wb.SUPPORTED and cur_min > int(cfg.get("window_end") or 1440):
                prev = store.ro_checkin_state(conn).get(f"{plat}::{aid}") or {}
                if prev.get("date") == today and prev.get("status") == "inactive":
                    # 已确认今天不可签到且窗口已结束：不再发起多余请求。
                    _retry_stop(key, today, max_retries)
                    continue
            if not _due_for_retry(key, today, max_retries, interval):
                continue
            res = _ro_checkin_account(plat, acc)
            if uid and res.get("ok") and res.get("status") in ("success", "already_checked"):
                family_done.add(uid)
            _ro_persist(conn, plat, aid, acc.get("name") or aid, res, "auto")
            if res.get("ok") and res.get("status") != "inactive":
                _retry_pop(key)
            elif res.get("status") == "inactive" and plat in wb.SUPPORTED:
                # 活动可能稍后才开放：窗口内继续按间隔重试，不写入今日终态。
                if cur_min > int(cfg.get("window_end") or 1440):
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
