"""只读签到平台的共用调度与状态落库逻辑。

覆盖 WorkBuddy 四端（wb）、MiniMax Code（mm）、商汤小浣熊（xiaohuanxiong）、豆包（doubao）。各平台模块 API 签名略有差异（wb 多一个 platform 参数），
这里统一成一份分发层，避免 scheduler / report / transfer / oauth 各自重复 if/elif。
"""
from __future__ import annotations

import time
from datetime import date

# 原生只读平台（read_accounts / find_account / checkin_account 不需要 platform 参数）
NATIVE_PLATFORMS = ("minimaxcode", "xiaohuanxiong", "doubao")


def _wb():
    from . import wb
    return wb


def _native_mod(platform: str):
    if platform == "minimaxcode":
        from . import mm
        return mm
    if platform == "xiaohuanxiong":
        from . import xiaohuanxiong
        return xiaohuanxiong
    if platform == "doubao":
        from . import doubao
        return doubao
    return None


def invalidate_ro_cache(platform: str | None = None) -> None:
    """账号列表变更（导入 / 授权 / 清缓存）后通知调度器的只读账号缓存失效。"""
    import sys
    sched = sys.modules.get(f"{__package__}.scheduler")
    if sched is None:
        return
    fn = getattr(sched, "invalidate_ro_cache", None)
    if fn is not None:
        try:
            fn(platform)
        except Exception:
            pass


def is_wb(platform: str) -> bool:
    return platform in _wb().SUPPORTED


def is_ro(platform: str) -> bool:
    return is_wb(platform) or platform in NATIVE_PLATFORMS


def read_accounts(platform: str, force: bool = False, strict: bool = False) -> list[dict]:
    if is_wb(platform):
        return _wb().read_accounts(platform, force=force, strict=strict)
    mod = _native_mod(platform)
    return mod.read_accounts(force=force, strict=strict) if mod else []


def read_local_accounts(platform: str, force: bool = False) -> list[dict]:
    if is_wb(platform):
        return _wb().read_local_accounts(platform, force=force)
    mod = _native_mod(platform)
    if mod is None or not hasattr(mod, "read_local_accounts"):
        return []
    return mod.read_local_accounts(force=force)


def find_account(platform: str, account_id: str, force: bool = True) -> dict | None:
    if is_wb(platform):
        return _wb().find_account(platform, account_id, force=force)
    mod = _native_mod(platform)
    return mod.find_account(account_id, force=force) if mod else None


def checkin_account(platform: str, acc: dict) -> dict:
    if is_wb(platform):
        return _wb().checkin_account(platform, acc)
    mod = _native_mod(platform)
    if mod is None:
        return {"ok": False, "status": "failed", "message": f"暂不支持该平台：{platform}"}
    return mod.checkin_account(platform, acc)


def refresh_status(platform: str) -> dict:
    if is_wb(platform):
        return _wb().refresh_status(platform)
    mod = _native_mod(platform)
    return mod.refresh_status(platform) if mod else {"ok": True, "items": {}}


def persist_status(conn, platform: str, items: dict, today: str | None = None) -> None:
    if is_wb(platform):
        return _wb().persist_status(conn, platform, items, today)
    mod = _native_mod(platform)
    if mod is not None:
        mod.persist_status(conn, items, today)


def clear_cache(platform: str) -> None:
    if is_wb(platform):
        _wb().clear_cache(platform)
        return
    mod = _native_mod(platform)
    if mod is not None:
        mod.clear_cache()


def quota_summary(platform: str, account_id: str, acc: dict | None = None) -> dict | None:
    """刷新单个账号的额度摘要；账号不存在时返回 None。"""
    from . import cockpit
    if is_wb(platform):
        res = cockpit.wb_resource_quota(platform, account_id, acc=acc)
        return res if isinstance(res, dict) else {}
    mod = _native_mod(platform)
    if mod is None:
        return None
    if acc is None:
        acc = mod.find_account(account_id, force=True)
    if not acc:
        return None
    return cockpit.summarize_quota(platform, mod.quota(acc))


def write_status(conn, platform: str, items: dict, today: str | None = None, *,
                 already_msg: str, auth_default_msg: str,
                 inactive_msg: str = "当前不可签到",
                 auth_check=None, checked_by_status: bool = True,
                 inactive_uses_st_message: bool = False,
                 manual_required_inactive: bool = False,
                 manual_required_msg: str = "",
                 clear_mode: str = "standard") -> None:
    """把签到状态和明确的登录失效状态写入本工具库；网络错误不误标失效。"""
    from . import store
    day = today or date.today().isoformat()
    existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(platform) or [])}
    now_ts = int(time.time())
    for aid, st in (items or {}).items():
        aid = str(aid or "")
        if not aid or not isinstance(st, dict):
            continue
        own = store.ro_checkin_state(conn).get(f"{platform}::{aid}") or {}
        same_day_success = own.get("date") == day and own.get("status") == "success"
        status = str(st.get("status") or "").strip().lower()
        if checked_by_status:
            checked = bool(st.get("today_checked_in")) or status in ("success", "already_checked")
        else:
            checked = bool(st.get("today_checked_in"))
        manual_required = bool(st.get("manual_required")) if manual_required_inactive else False
        manual_extra = None
        if manual_required_inactive:
            manual_extra = {"manual_required": manual_required}
            for key in ("terminal", "retryable"):
                if key in st:
                    manual_extra[key] = bool(st.get(key))
        if st.get("ok") and checked:
            # 当天已签到成功时保留 success，不被后续状态刷新覆盖成 already_checked。
            if not same_day_success:
                extra = dict(manual_extra) if manual_extra is not None else None
                if extra is not None:
                    extra.update({"terminal": False, "retryable": False})
                store.set_ro_checkin_state(conn, platform, aid, day, "already_checked",
                                           st.get("today_credit") or st.get("credit"), already_msg,
                                           extra=extra)
        elif st.get("ok") and (st.get("active") is False or manual_required or status == "inactive"):
            if not same_day_success:
                msg = str(st.get("message") or "") if inactive_uses_st_message else ""
                if not msg:
                    msg = manual_required_msg if (manual_required and manual_required_msg) else inactive_msg
                store.set_ro_checkin_state(conn, platform, aid, day, "inactive", None, msg,
                                           extra=manual_extra)
        elif clear_mode in ("xhx", "keep_inactive"):
            # 需手动领取/签到与不可签到的 inactive 状态保留，避免自动调度反复请求。
            if st.get("ok") and own.get("date") == day and own.get("status") in ("invalid", "failed"):
                store.clear_ro_checkin_state(conn, platform, aid)
        else:
            # 仅在状态接口明确给出“今日未签到”时清理陈旧状态，避免缺少字段的 checkin 结果误清。
            if (st.get("ok") and st.get("today_checked_in") is False
                    and own.get("date") == day and own.get("status") != "success"):
                store.clear_ro_checkin_state(conn, platform, aid)
        oldq = dict((existing.get(aid) or {}).get("quota") or {})
        if st.get("ok"):
            if oldq.get("status") == "invalid":
                oldq["status"] = "available" if oldq.get("remaining") is not None else "ok"
                oldq.pop("error", None)
                oldq["checked_at"] = now_ts
                store.update_account_quota(conn, platform, aid, oldq)
        else:
            bad = bool(st.get("auth")) or bool(auth_check and auth_check(st))
            if bad:
                oldq["status"] = "invalid"
                oldq["error"] = str(st.get("message") or auth_default_msg)[:300]
                oldq["checked_at"] = now_ts
                store.update_account_quota(conn, platform, aid, oldq)
