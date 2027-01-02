"""账号额度、签到状态与首页/平台汇总视图。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import threading
import time

from . import cockpit, doubao, mm, store, trae, wb, xiaohuanxiong

# 不纳入本工具的旧平台
EXCLUDED_PLATFORMS = {"claude_manager", "codex", "huaweiyundao", *trae.LEGACY_PLATFORMS}

# 本工具运行时只同步这些自接入平台；其它平台不再通过 Cockpit CLI 读取。
RUNTIME_PLATFORMS = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy",
                     "trae_cn", "minimaxcode", "xiaohuanxiong", "doubao")

# 首页平台联动：已接入的平台家族（WorkBuddy 四端合并统计）
CONNECTED_FAMILIES = (
    {"id": "trae_cn", "label": "TRAE 国内版", "short": "TRAE",
     "platforms": ("trae_cn",)},
    {"id": "workbuddy", "label": "WorkBuddy 系列", "short": "WorkBuddy",
     "platforms": ("workbuddy", "codebuddy_cn", "codebuddy", "workbuddy_ai")},
    {"id": "minimaxcode", "label": "MiniMax Code", "short": "MiniMax",
     "platforms": ("minimaxcode",)},
    {"id": "xiaohuanxiong", "label": "商汤小浣熊", "short": "小浣熊",
     "platforms": ("xiaohuanxiong",)},
    {"id": "doubao", "label": "豆包", "short": "豆包",
     "platforms": ("doubao",)},
)

PLATFORM_LABEL = {
    "trae_cn": "TRAE 国内版",
    "workbuddy": "WorkBuddy 国内版", "workbuddy_ai": "WorkBuddy 国际版",
    "codebuddy_cn": "WorkBuddy Code 国内版", "codebuddy": "WorkBuddy Code 国际版",
    "qoder": "Qoder", "qoder_cn": "Qoder 国内版", "zcode": "ZCode", "zed": "Zed",
    "minimaxcode": "MiniMax Code", "xiaohuanxiong": "商汤小浣熊", "doubao": "豆包",
    "codex": "Codex", "claude_manager": "Claude",
    "github-copilot": "GitHub Copilot", "cursor": "Cursor",
}


def label(platform: str) -> str:
    return PLATFORM_LABEL.get(platform, platform)


def _sync_ro_quota_platform(conn, plat: str, mod, label_text: str, info: dict,
                            with_quota: bool, refresh_status: bool) -> dict:
    """MiniMax / 小浣熊 共用同步逻辑（失败时保留旧额度明细）。"""
    try:
        ditems = mod.read_accounts(force=True, strict=True)
    except Exception as exc:
        info["ok"] = False
        info["error"] = f"读取{label_text}账号失败：{exc}"
        return info
    if not ditems:
        store.save_accounts(conn, plat, [], {})
        return info
    existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(plat) or [])}
    items, quota_map = [], {}
    refreshed_n = invalid_n = failed_n = 0
    now_ts = int(time.time())
    for dacc in ditems:
        aid = dacc["id"]
        old_row = existing.get(aid) or {}
        oldq = old_row.get("quota") or {}
        old_plan = (((oldq.get("raw") or {}).get("plan")
                     if isinstance(oldq.get("raw"), dict) else "") or old_row.get("plan") or "")
        plan = old_plan
        if with_quota:
            sq = cockpit.summarize_quota(plat, mod.quota(dacc))
            kind = cockpit.quota_status_kind(sq)
            if kind == "invalid":
                invalid_n += 1
            elif kind == "failed":
                failed_n += 1
            else:
                refreshed_n += 1
            quota_map[aid] = cockpit.merge_quota_result(oldq, sq, now_ts)
            nxt_plan = (sq.get("raw") or {}).get("plan") if isinstance(sq.get("raw"), dict) else ""
            plan = nxt_plan or plan
        else:
            quota_map[aid] = oldq
        items.append({"id": aid, "name": dacc.get("name") or aid,
                      "plan": plan or "免费版", "tags": []})
    store.save_accounts(conn, plat, items, quota_map)
    if refresh_status:
        try:
            sts = mod.refresh_status(plat)
            mod.persist_status(conn, sts.get("items") or {}, date.today().isoformat())
        except Exception:
            pass
    info["accounts"] = len(items)
    info["ids"] = [i["id"] for i in items]
    if with_quota:
        info.update({"refreshed": refreshed_n, "invalid": invalid_n, "failed": failed_n})
    return info


def sync_platform(conn, plat: str, with_quota: bool = False, refresh_quota: bool = False,
                  refresh_status: bool = True) -> dict:
    """刷新单个平台的账号列表与额度缓存，供导入 / 添加账号等待登录使用。"""
    info = {"ok": True, "platform": plat, "accounts": 0, "ids": []}
    if plat in trae.PLATFORMS:
        # TRAE 使用本工具托管账号表；Cockpit 仅在用户显式导入时读取，不做后台同步关联。
        from . import accounts as accounts_mod
        from . import trae as trae_mod
        refreshed = invalid_n = failed_n = 0
        if with_quota:
            today = date.today().isoformat()
            for m in accounts_mod.list_accounts(conn):
                if m.get("platform") != plat:
                    continue
                full = accounts_mod.get_account(conn, m["id"])
                if not full or not (full.get("access_token") or full.get("refresh_token")):
                    continue
                try:
                    detail = trae_mod.refresh_account_credits(conn, m["id"], full)
                    refreshed += 1
                    if detail.get("checked_in"):
                        accounts_mod.mark_checked_in(conn, m["id"], today)
                except trae_mod.TraeAuthError:
                    invalid_n += 1
                except Exception:
                    failed_n += 1
        items, quota_map = [], {}
        for m in accounts_mod.list_accounts(conn):
            if m.get("platform") != plat:
                continue
            aid = m["id"]
            detail = m.get("credit_detail") if isinstance(m.get("credit_detail"), dict) else {}
            balance = detail.get("total", m.get("credits"))
            cap = detail.get("total_amount")
            if cap is None:
                cap = balance
            remaining = balance
            monthly = detail.get("monthly") if isinstance(detail.get("monthly"), dict) else None
            invalid = m.get("status") == "invalid"
            items.append({"id": aid, "name": m.get("name") or aid, "plan": detail.get("plan"), "tags": []})
            quota_map[aid] = {
                "status": "invalid" if invalid else ("available" if remaining is not None else "ok"),
                "remaining": remaining,
                "total": cap,
                "monthly": monthly,
                "reset_at": (monthly or {}).get("reset_at") or (monthly or {}).get("expire_at"),
                "next_expiry": trae.earliest_expiry(detail),
                "error": m.get("last_error") if invalid else None,
                "checked_at": int(time.time()),
                "raw": detail,
            }
        store.save_accounts(conn, plat, items, quota_map)
        info.update({"accounts": len(items), "ids": [i["id"] for i in items], "managed": True})
        if with_quota:
            info.update({"refreshed": refreshed, "invalid": invalid_n, "failed": failed_n})
        return info
    if plat == mm.PLATFORM:
        return _sync_ro_quota_platform(conn, plat, mm, " MiniMax ", info, with_quota, refresh_status)
    if plat == xiaohuanxiong.PLATFORM:
        return _sync_ro_quota_platform(conn, plat, xiaohuanxiong, "商汤小浣熊", info, with_quota, refresh_status)
    if plat == doubao.PLATFORM:
        return _sync_ro_quota_platform(conn, plat, doubao, "豆包", info, with_quota, refresh_status)

    if plat in cockpit.WB_RESOURCE_PLATFORMS:
        # WorkBuddy 系列完全脱离 Cockpit：账号只来自官方客户端本地共享登录（只读）
        # + 本工具账号库（官方 OAuth / 从 Cockpit 一次性导入副本 / JSON 导入 / 互转）。
        try:
            wb_accs = wb.read_accounts(plat, force=True, strict=True)
        except Exception as exc:
            # 读取失败时保持已有缓存，避免把临时读取异常当成「账号全部消失」清空。
            info["ok"] = False
            info["error"] = f"读取账号失败：{exc}"
            return info
        # 旧版本企业租户本地卡片 ID 为 <platform>_local_<uid>；升级后带 @enterprise_id，
        # 这里把旧 ID 下的备注/标签/额度/签到状态/最近使用迁移到新 ID，避免升级后丢卡片信息。
        try:
            for a in wb_accs:
                if str(a.get("source") or "") != "local":
                    continue
                aid_uid, aid_eid = wb.account_identity(a)
                new_id = str(a.get("id") or "")
                legacy_id = f"{plat}_local_{aid_uid}" if aid_uid else ""
                if aid_eid and legacy_id and new_id and new_id != legacy_id:
                    store.migrate_account_identity(conn, plat, legacy_id, new_id)
        except Exception:
            pass
        existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(plat) or [])}
        items = [{"id": a["id"], "name": a.get("name") or a["id"], "plan": None, "tags": []}
                 for a in wb_accs if a.get("id")]
        item_by_id = {it["id"]: it for it in items}
        direct = {}
        if with_quota and items:
            try:
                direct = cockpit.wb_resource_quotas(plat)
            except Exception as exc:
                info["ok"] = False
                info.setdefault("warnings", []).append(f"{plat} 额度刷新失败：{exc}")
        quota_map = {}
        now_ts = int(time.time())
        refreshed_n = invalid_n = failed_n = 0
        for a in wb_accs:
            aid = a.get("id")
            if not aid:
                continue
            old_row = existing.get(aid) or {}
            oldq = old_row.get("quota") or {}
            nq = direct.get(aid)
            new_plan = (nq.get("raw") or {}).get("plan") if isinstance(nq, dict) and isinstance(nq.get("raw"), dict) else ""
            old_plan = ((oldq.get("raw") or {}).get("plan") if isinstance(oldq.get("raw"), dict) else "") or old_row.get("plan") or ""
            plan_label = new_plan or old_plan or "免费版"
            if aid in item_by_id:
                item_by_id[aid]["plan"] = plan_label
            if nq and cockpit.quota_status_kind(nq) == "ok":
                quota_map[aid] = nq
                if with_quota:
                    refreshed_n += 1
                continue
            if nq:
                # 本次额度刷新失败：保留上次余额明细，但必须把失效状态显示出来
                merged = cockpit.merge_quota_result(oldq, nq, now_ts)
                if with_quota:
                    if cockpit.quota_status_kind(nq) == "invalid":
                        invalid_n += 1
                    else:
                        failed_n += 1
            else:
                merged = dict(oldq)
                if with_quota:
                    failed_n += 1
                # 仅同步账号列表（未拉额度）时：只有明确的重新授权/失效状态或鉴权错误才标失效；
                # 本地 access 到期时间不直接判死，等待实际请求或客户端刷新后再确认。
                st = str(a.get("cockpit_status") or "").lower()
                err = str(a.get("quota_error") or "")
                if st in cockpit.QUOTA_INVALID_STATUSES or cockpit.is_auth_error(err):
                    merged["status"] = "invalid"
                    merged["error"] = err or "登录已失效，请重新登录"
                    merged["checked_at"] = now_ts
            quota_map[aid] = merged
        store.save_accounts(conn, plat, items, quota_map)
        info["accounts"] = len(items)
        info["ids"] = [i["id"] for i in items]
        if with_quota:
            info.update({"refreshed": refreshed_n, "invalid": invalid_n, "failed": failed_n})
        return info

    items = cockpit.accounts(plat)
    existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(plat) or [])}
    quota_map = {}

    if not items:
        return info

    for acc in items:
        aid = acc["id"]
        if with_quota:
            quota_map[aid] = cockpit.summarize_quota(plat, cockpit.quota(plat, aid, refresh=refresh_quota))
        else:
            rawq = acc.get("quota") or {}
            sq = cockpit.summarize_quota(plat, rawq) if rawq else {}
            oldq = (existing.get(aid) or {}).get("quota") or {}
            if oldq and (not sq or (not (sq.get("raw") or {}).get("packages") and (oldq.get("raw") or {}).get("packages"))):
                # account list 的缓存额度可能只有摘要、不含明细包；保留旧快照明细并用新摘要覆盖数值字段
                merged = dict(oldq)
                for k in ("status", "remaining", "total", "next_expiry", "reset_at", "updated_at"):
                    if sq.get(k) not in (None, ""):
                        merged[k] = sq.get(k)
                sq = merged
            quota_map[aid] = sq
    store.save_accounts(conn, plat, items, quota_map)
    info["accounts"] = len(items)
    info["ids"] = [i["id"] for i in items]
    return info


def sync(conn, with_quota: bool = False, refresh_quota: bool = False) -> dict:
    """刷新全部已接入平台的账号列表与额度缓存。"""
    info: dict = {"ok": True, "warnings": []}
    total_accounts = 0
    failed_platforms = []
    for plat in RUNTIME_PLATFORMS:
        try:
            res = sync_platform(conn, plat, with_quota=(with_quota or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM)),
                                refresh_quota=refresh_quota)
        except Exception as exc:
            # 单个平台异常不影响其余平台继续同步，也不清空该平台已有缓存。
            info["ok"] = False
            info["warnings"].append(f"{plat} 同步失败：{exc}")
            failed_platforms.append({"platform": plat, "error": str(exc)})
            try:
                store.log_run(conn, f"sync:{plat}", False, str(exc)[:300])
            except Exception:
                pass
            continue
        total_accounts += int(res.get("accounts") or 0)
        if res.get("ok") is False:
            info["ok"] = False
            res_warns = [str(w) for w in (res.get("warnings") or [])]
            info["warnings"].extend(res_warns)
            if res.get("error"):
                info["warnings"].append(f"{plat}：{res['error']}")
            reason = res.get("error") or (res_warns[0] if res_warns else "同步失败")
            failed_platforms.append({"platform": plat, "error": reason,
                                     "partial": bool(int(res.get("accounts") or 0) > 0)})
    if failed_platforms:
        info["failed_platforms"] = failed_platforms
    info["accounts"] = total_accounts
    return info

def _evidence_index() -> dict:
    ev = cockpit.checkin_evidence(days=2)
    return ev


def _account_quota(acc: dict) -> dict:
    return acc.get("quota") or {}


def _wb_account_uid_map() -> dict[tuple[str, str], str]:
    """构建 (platform, account_id) -> uid，用于跨 WorkBuddy 系列平台按 UID 去重。"""
    return wb.uid_map()


def _wb_account_identity_map() -> dict[tuple[str, str], tuple[str, str]]:
    """构建 (platform, account_id) -> (uid, enterprise_id)，同 UID 不同租户分别统计。"""
    return wb.identity_map()


def _compute_checkin_stats(managed: list[dict], accounts: dict[str, list[dict]], ro_state: dict) -> dict:
    """跨 TRAE 托管账号 / WorkBuddy 四端 / MiniMax Code 统计今日签到。

    WorkBuddy 四端中同一 UID 的副本合并为 1 个账号统计，状态按 success > failed > inactive 优先级合并。
    """
    today = date.today().isoformat()
    total = ok = failed = inactive = 0
    for m in managed:
        if not m.get("enabled"):
            continue
        total += 1
        st = m.get("last_checkin_status") if m.get("last_checkin_date") == today else ""
        if st in ("success", "already_checked"):
            ok += 1
        elif st in ("failed", "error", "invalid"):
            failed += 1
    uid_map = _wb_account_identity_map()
    groups: dict[tuple[str, str], list[str]] = {}
    for plat, rows in (accounts or {}).items():
        if plat in trae.PLATFORMS or not (plat in wb.SUPPORTED or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM)):
            continue
        for r in rows:
            aid = str(r.get("account_id") or r.get("id") or "")
            uid = str(r.get("uid") or "")
            eid = ""
            if plat in wb.SUPPORTED:
                ident = uid_map.get((plat, aid))
                if ident:
                    uid, eid = ident
                elif not uid:
                    uid = ""
            key = ("uid", uid, eid) if (plat in wb.SUPPORTED and uid) else (plat, aid)
            own = ro_state.get(f"{plat}::{aid}") or {}
            st = own.get("status") if own.get("date") == today else ""
            groups.setdefault(key, [])
            if st:
                groups[key].append(st)
    for statuses in groups.values():
        total += 1
        if any(s in ("success", "already_checked") for s in statuses):
            ok += 1
        elif any(s in ("failed", "error", "invalid") for s in statuses):
            failed += 1
        elif any(s == "inactive" for s in statuses):
            inactive += 1
    return {"total": total, "ok": ok, "failed": failed, "inactive": inactive}


def _linked_family_summaries(accounts: dict[str, list[dict]], managed: list[dict],
                             ro_state: dict, today: date) -> list[dict]:
    """首页平台联动数据：按 UID 去重后的账号数、今日签到进度、额度与异常提醒。"""
    today_s = today.isoformat()
    soon_s = (today + timedelta(days=3)).isoformat()
    uid_map = _wb_account_identity_map()
    managed_by_platform: dict[str, list[dict]] = {}
    managed_by_id: dict[str, dict] = {}
    for m in managed:
        managed_by_platform.setdefault(m.get("platform") or "", []).append(m)
        if m.get("id"):
            managed_by_id[str(m["id"])] = m

    def _num(v):
        try:
            return float(v) if v is not None and v != "" else None
        except (TypeError, ValueError):
            return None

    out = []
    for fam in CONNECTED_FAMILIES:
        is_wb = fam["id"] == "workbuddy"
        groups: dict[tuple, dict] = {}
        members = []
        for p in fam["platforms"]:
            rows = accounts.get(p, []) or []
            members.append({"id": p, "label": label(p), "count": len(rows)})
            for r in rows:
                aid = str(r.get("account_id") or r.get("id") or "")
                uid = str(r.get("uid") or "")
                eid = ""
                if is_wb:
                    ident = uid_map.get((p, aid))
                    if ident:
                        uid, eid = ident
                key = ("uid", uid, eid) if (is_wb and uid) else ("acct", p, aid)
                q = r.get("quota") or {}
                if not isinstance(q, dict):
                    q = {}
                g = groups.get(key)
                if g is None:
                    g = {"name": r.get("name") or aid, "platform": p, "remaining": None,
                         "total": None, "statuses": set(), "checkin": [], "expiries": []}
                    groups[key] = g
                rem = _num(q.get("remaining"))
                tot = _num(q.get("total"))
                if g["remaining"] is None and rem is not None:
                    g["remaining"] = rem
                if g["total"] is None and tot is not None:
                    g["total"] = tot
                if q.get("next_expiry"):
                    g["expiries"].append(str(q.get("next_expiry")))
                if q.get("status"):
                    g["statuses"].add(str(q.get("status")).lower())
                own = ro_state.get(f"{p}::{aid}") or {}
                if own.get("date") == today_s and own.get("status"):
                    g["checkin"].append(str(own.get("status")))
                if p in trae.PLATFORMS:
                    m = managed_by_id.get(aid)
                    if m and m.get("last_checkin_date") == today_s and m.get("last_checkin_status"):
                        g["checkin"].append(str(m.get("last_checkin_status")))
            if p in trae.PLATFORMS:
                for m in managed_by_platform.get(p, []):
                    mid = str(m.get("id") or "")
                    if not mid or ("acct", p, mid) in groups:
                        continue
                    checkin = []
                    if m.get("last_checkin_date") == today_s and m.get("last_checkin_status"):
                        checkin.append(str(m.get("last_checkin_status")))
                    cd = m.get("credit_detail") if isinstance(m.get("credit_detail"), dict) else {}
                    rem = _num(m.get("credits"))
                    if rem is None:
                        rem = _num(cd.get("total"))
                    groups[("acct", p, mid)] = {
                        "name": m.get("name") or mid, "platform": p,
                        "remaining": rem, "total": _num(cd.get("total_amount")),
                        "statuses": {str(m.get("status") or "").lower()},
                        "checkin": checkin,
                        "expiries": [m.get("next_expiry")] if m.get("next_expiry") else [],
                    }
        if members:
            primary = next((p for p in fam["platforms"] if any(x["id"] == p and x["count"] > 0 for x in members)), fam["platforms"][0])
        else:
            primary = fam["platforms"][0]
        ok = failed = inactive = invalid = expiring = 0
        remaining_vals, total_vals, expiries = [], [], []
        for g in groups.values():
            sts = g["checkin"]
            if any(s in ("success", "already_checked") for s in sts):
                ok += 1
            elif any(s in ("failed", "error", "invalid") for s in sts):
                failed += 1
            elif any(s == "inactive" for s in sts):
                inactive += 1
            if any(s in cockpit.QUOTA_INVALID_STATUSES for s in g["statuses"]):
                invalid += 1
            if g["remaining"] is not None:
                remaining_vals.append(g["remaining"])
            if g["total"] is not None:
                total_vals.append(g["total"])
            if g["expiries"]:
                newest = min(g["expiries"])
                expiries.append(newest)
                if newest[:10] <= soon_s:
                    expiring += 1
        total = len(groups)
        out.append({
            "id": fam["id"], "label": fam["label"], "short": fam["short"],
            "platforms": members,
            "primary_platform": primary,
            "accounts": total,
            "has_accounts": total > 0,
            "checkin": {"total": total, "ok": ok, "failed": failed,
                        "inactive": inactive, "pending": max(0, total - ok - failed - inactive)},
            "quota": {"remaining": round(sum(remaining_vals), 2) if remaining_vals else None,
                      "total": round(sum(total_vals), 2) if total_vals else None},
            "invalid": invalid,
            "expiring": expiring,
            "next_expiry": min(expiries) if expiries else "",
        })
    return out


def checkin_stats(conn) -> dict:
    from . import accounts as accounts_mod
    managed = accounts_mod.list_accounts(conn)
    accounts = store.load_accounts(conn)
    accounts = {plat: rows for plat, rows in accounts.items() if plat not in EXCLUDED_PLATFORMS}
    hidden = store.hidden_ro_accounts(conn)
    if hidden:
        accounts = {plat: [r for r in rows if f"{plat}::{r['account_id']}" not in hidden]
                    for plat, rows in accounts.items()}
    return _compute_checkin_stats(managed, accounts, store.ro_checkin_state(conn))


_CURRENT_TTL = 5.0
_CURRENT_LOCK = threading.RLock()
_CURRENT_CACHE: dict = {"ts": 0.0, "value": None}


def clear_current_accounts_cache() -> None:
    """清空「当前使用账号」检测缓存（测试或本机客户端切换后可主动调用）。"""
    with _CURRENT_LOCK:
        _CURRENT_CACHE["ts"] = 0.0
        _CURRENT_CACHE["value"] = None


def current_account_uids(force: bool = False) -> dict[str, set[str]]:
    """各平台当前正在使用的账号标识（只读本机官方客户端登录态，失败时降级为空）。

    结果带 5 秒内存缓存，避免 `/api/overview` 等高频接口反复读取客户端的
    `state.vscdb` / `auth.json` / DPAPI；每个平台最多标记一个当前账号。
    """
    now = time.monotonic()
    with _CURRENT_LOCK:
        cached = _CURRENT_CACHE.get("value")
        if not force and cached is not None and (now - float(_CURRENT_CACHE.get("ts") or 0.0)) < _CURRENT_TTL:
            return {k: set(v) for k, v in cached.items()}

    out: dict[str, set[str]] = {}

    def _add(plat: str, val) -> None:
        v = str(val or "").strip()
        if v:
            out.setdefault(plat, set()).add(v)

    try:
        from . import wb_session_sync
        for plat in wb.SUPPORTED:
            _add(plat, wb_session_sync.current_account_uid(plat))
    except Exception:
        pass
    try:
        for _tplat in trae.PLATFORMS:
            try:
                for uid in trae.current_local_uids(_tplat):
                    _add(_tplat, uid)
            except Exception:
                pass
    except Exception:
        pass
    try:
        a = mm.current_local_account()
        if isinstance(a, dict):
            _add(mm.PLATFORM, a.get("uid"))
            _add(mm.PLATFORM, a.get("id"))
    except Exception:
        pass
    try:
        a = xiaohuanxiong.current_local_account()
        if isinstance(a, dict):
            _add(xiaohuanxiong.PLATFORM, a.get("uid"))
            _add(xiaohuanxiong.PLATFORM, a.get("id"))
            sub = xiaohuanxiong.subject_of(a)
            if sub:
                # 本机登录态的 uid 是 JWT sub（pu-...），账号卡片经合并后常为官方数值 ID，
                # 需要把当前 sub 映射到合并后的规范 ID（只读账号库）才能命中「当前使用」。
                for aid in xiaohuanxiong.account_ids_for_subject(sub):
                    _add(xiaohuanxiong.PLATFORM, aid)
    except Exception:
        pass
    try:
        a = doubao.current_local_account()
        if isinstance(a, dict):
            for aid in doubao.account_ids_for_local(a):
                _add(doubao.PLATFORM, aid)
            _add(doubao.PLATFORM, a.get("uid"))
            _add(doubao.PLATFORM, a.get("id"))
    except Exception:
        pass
    with _CURRENT_LOCK:
        _CURRENT_CACHE["value"] = {k: set(v) for k, v in out.items()}
        _CURRENT_CACHE["ts"] = time.monotonic()
    return out


def current_account_identities(force: bool = False) -> dict[str, set[tuple[str, str]]]:
    """各平台当前登录的 (uid, enterprise_id) 身份，用于区分同 UID 的不同企业租户。"""
    uid_sets = current_account_uids(force=force)
    out: dict[str, set[tuple[str, str]]] = {}
    for plat, uids in uid_sets.items():
        local_uid, local_eid = "", ""
        if plat in wb.SUPPORTED:
            try:
                local_uid, local_eid = wb.current_local_identity(plat)
            except Exception:
                local_uid, local_eid = "", ""
        idents: set[tuple[str, str]] = set()
        for uid in uids:
            eid = local_eid if (local_uid and uid == local_uid) else ""
            idents.add((uid, eid))
        if idents:
            out[plat] = idents
    return out


def _account_uid_lookup(managed: list[dict]) -> dict[tuple[str, str], str]:
    """构建 (platform, account_id) -> uid，用于把本机当前登录 UID 匹配到账号记录。"""
    out: dict[tuple[str, str], str] = {}
    for m in managed or []:
        aid = str(m.get("id") or "")
        uid = str(m.get("uid") or "")
        if aid and uid:
            out[(str(m.get("platform") or ""), aid)] = uid
    for key, uid in wb.uid_map().items():
        out.setdefault(key, uid)
    return out


def _account_identity_lookup(managed: list[dict]) -> dict[tuple[str, str], tuple[str, str]]:
    """构建 (platform, account_id) -> (uid, enterprise_id)，用于按租户精确匹配当前账号。"""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for m in managed or []:
        aid = str(m.get("id") or "")
        uid = str(m.get("uid") or "")
        if aid and uid:
            out[(str(m.get("platform") or ""), aid)] = (
                uid, str(m.get("enterprise_id") or "").strip())
    for key, ident in wb.identity_map().items():
        out.setdefault(key, ident)
    return out


def account_is_current(platform: str, account_id, uid, current_uids: dict[str, set[str]],
                       enterprise_id=None, current_identities: dict | None = None) -> bool:
    """判断账号是否为本机客户端当前正在使用的账号。"""
    aid = str(account_id or "").strip()
    auid = str(uid or "").strip()
    if current_identities is not None:
        idents = current_identities.get(platform) or set()
        if idents and auid:
            eid = str(enterprise_id or "").strip()
            if (auid, eid) in idents:
                return True
            if any(u == auid for u, _e in idents):
                # 同 UID 不同企业租户：当前登录的是另一个租户，不能按 UID 宽松命中。
                return False
    ids = current_uids.get(platform) or set()
    if not ids:
        return False
    if aid and aid in ids:
        return True
    if auid and auid in ids:
        return True
    return bool(aid and any(aid.endswith("_" + v) or aid == f"{platform}_local_{v}" for v in ids))


def _ro_account_view(r: dict, scope, direct: bool, _ck, plat: str = "", acct_meta: dict | None = None,
                     is_current: bool = False, recency: dict | None = None) -> dict:
    q = _account_quota(r)
    raw = q.get("raw")
    if not isinstance(raw, dict):
        raw = {}
    pkgs = cockpit.package_details(raw)
    rem = q.get("remaining")
    if rem is None and pkgs:
        known = [p["remaining"] for p in pkgs if p.get("remaining") is not None]
        if known:
            rem = round(sum(known), 2)
    m = (acct_meta or {}).get(f"{plat}::{r['account_id']}") or {}
    ck = _ck(r)
    status = q.get("status")
    if status != "invalid" and isinstance(ck, dict) and ck.get("status") == "invalid":
        status = "invalid"
    monthly = q.get("monthly") if isinstance(q.get("monthly"), dict) else None
    reset_at = q.get("reset_at") or ""
    monthly_reset = (monthly or {}).get("reset_at") or (monthly or {}).get("expire_at") or ""
    if monthly_reset and (not reset_at or len(str(monthly_reset)) > len(str(reset_at))):
        reset_at = monthly_reset
    return {"id": r["account_id"], "name": r["name"], "plan": r["plan"],
            "plan_style": q.get("plan_style") or "",
            "current": bool(is_current),
            "last_used": int((recency or {}).get("last_used") or 0),
            "last_switched_at": int((recency or {}).get("last_switched_at") or 0),
            "alias": m.get("alias") or "",
            "tag": m.get("tag") or "",
            "tags": list(m.get("tags") or ([m["tag"]] if m.get("tag") else [])),
            "remaining": rem,
            "total": q.get("total"),
            "monthly": monthly,
            "next_expiry": q.get("next_expiry"),
            "expiring_soon": q.get("expiring_soon") or 0,
            "expiring_packages": q.get("expiring_packages") or [],
            "credit_groups": q.get("credit_groups") or [],
            "unsubscribed": bool(raw.get("unsubscribed")),
            "purchased_credits": raw.get("purchasedCredits"),
            "gifted_credits": raw.get("giftedCredits"),
            "status": status,
            "plan_note": str(raw.get("planNote") or "") if status not in ("invalid", "error", "failed") else "",
            "packages": pkgs,
            "quota_status": status,
            "quota_updated_at": q.get("updated_at"),
            "reset_at": reset_at,
            "checkin_supported": bool(scope) or direct,
            "checkin": ck}


def build_overview(conn) -> dict:
    accounts = store.load_accounts(conn)
    accounts = {plat: rows for plat, rows in accounts.items() if plat not in EXCLUDED_PLATFORMS}
    hidden_ro = store.hidden_ro_accounts(conn)
    if hidden_ro:
        accounts = {plat: [r for r in rows if f"{plat}::{r['account_id']}" not in hidden_ro]
                    for plat, rows in accounts.items()}
    from . import accounts as accounts_mod
    managed = accounts_mod.list_accounts(conn)
    evidence = _evidence_index()
    ro_state = store.ro_checkin_state(conn)
    today = date.today()

    managed_by_plat: dict[str, list[dict]] = {}
    managed_by_id: dict[str, dict] = {}
    for m in managed:
        managed_by_plat.setdefault(m["platform"], []).append(m)
        managed_by_id[m["id"]] = m

    today_logs: dict[tuple, dict] = {}
    for r in conn.execute("SELECT * FROM checkin_logs WHERE date = ? ORDER BY id ASC", (today.isoformat(),)):
        d = dict(r)
        today_logs[(d.get("platform"), d.get("account_id"))] = d
    linked_platforms = _linked_family_summaries(accounts, managed, ro_state, today)
    current_uids = current_account_uids()
    current_idents = current_account_identities()
    ident_lookup = _account_identity_lookup(managed)
    recency = store.account_recency(conn)

    acct_view = []
    acct_meta = store.account_meta(conn)
    for plat, rows in accounts.items():
        if not rows:
            continue
        rows = sorted(rows, key=lambda r: -int(
            (recency.get(f"{plat}::{r.get('account_id')}") or {}).get("last_used") or 0))
        scope = cockpit.scope_for(plat)
        scope_ev = evidence.get(scope) if scope else None
        today_ev = scope_ev if scope_ev and scope_ev.get("date") == today.isoformat() else None

        def _ck(r):
            if plat in trae.PLATFORMS:
                m = managed_by_id.get(r["account_id"]) or {}
                if m.get("last_checkin_date") == today.isoformat() and \
                        m.get("last_checkin_status") in ("success", "already_checked"):
                    log = today_logs.get((plat, r["account_id"])) or {}
                    return {"status": m.get("last_checkin_status"),
                            "message": m.get("last_checkin_message") or "今日已签到",
                            "at": (log.get("ts") or "")[11:16]}
                if m.get("status") == "invalid":
                    return {"status": "invalid", "message": m.get("last_error") or "登录已失效"}
                if m.get("last_checkin_date") == today.isoformat() and \
                        m.get("last_checkin_status") in ("failed", "error"):
                    return {"status": m.get("last_checkin_status"),
                            "message": m.get("last_checkin_message") or "签到失败"}
                return {"status": "pending"}

            own = ro_state.get(f"{plat}::{r['account_id']}")
            if own and own.get("date") == today.isoformat():
                if plat == doubao.PLATFORM:
                    own = doubao.stored_checkin_view(own)
                st = own.get("status")
                if st in ("success", "already_checked", "inactive", "failed", "error", "invalid"):
                    return {"status": st, "credit": own.get("credit"),
                            "message": own.get("message"), "manual_required": bool(own.get("manual_required")),
                            "at": (own.get("at") or "")[11:16]}
            if not scope:
                return {"status": "pending"} if (plat in wb.SUPPORTED or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM)) else None
            if not today_ev:
                return {"status": "pending"}
            det = today_ev["accounts"].get(r["account_id"])
            if not det:
                nm = str(r.get("name") or "")
                det = next((v for v in today_ev["accounts"].values()
                            if nm and str(v.get("name") or "") == nm), None)
            if not det:
                return {"status": "pending"}
            return {"status": det.get("status"), "credit": det.get("credit"),
                    "message": det.get("message"), "manual_required": bool(det.get("manual_required")),
                    "at": det.get("at")}

        direct = plat in wb.SUPPORTED or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM) or plat in trae.PLATFORMS
        acct_view.append({
            "platform": plat, "label": label(plat), "count": len(rows),
            "checkin_supported": bool(scope) or direct,
            "direct_checkin": direct,
            "accounts": [
                _ro_account_view(
                    r, scope, direct, _ck, plat, acct_meta,
                    is_current=account_is_current(
                        plat, r.get("account_id"),
                        (ident_lookup.get((plat, str(r.get("account_id") or ""))) or ("", ""))[0],
                        current_uids,
                        enterprise_id=(ident_lookup.get(
                            (plat, str(r.get("account_id") or ""))) or ("", ""))[1],
                        current_identities=current_idents,
                    ),
                    recency=recency.get(f"{plat}::{r.get('account_id')}"),
                )
                for r in rows
            ],
        })
    acct_view.sort(key=lambda x: -x["count"])

    stats = _compute_checkin_stats(managed, accounts, ro_state)
    synced_at = max((str(r.get("updated_at") or "") for rows in accounts.values() for r in rows), default="")
    if not synced_at:
        synced_at = datetime.now().isoformat(timespec="seconds")
    return {
        "meta": {
            "synced_at": synced_at,
            "today": today.isoformat(),
            "cockpit": cockpit.health(),
            "managed_accounts": len(managed),
            "checkin_accounts": stats["total"],
            "checkin_stats": stats,
        },
        "accounts": acct_view,
        "linked_platforms": linked_platforms,
        "evidence": {k: {"date": v["date"], "accounts": len(v["accounts"]), "log": v["log"]}
                     for k, v in evidence.items()},
    }


def digest(conn) -> str:
    """给通知 / 终端用的账号与签到文字摘要。"""
    ov = build_overview(conn)
    linked = ov.get("linked_platforms") or []
    lines = [f"TokenDeck · {ov['meta']['today']}",
             f"已接入 {len(linked)} 个平台 · {ov['meta']['checkin_accounts']} 个账号 · "
             f"今日签到 {ov['meta']['checkin_stats']['ok']}/{ov['meta']['checkin_stats']['total']}"]
    lines.append("")
    for p in linked:
        ck = p.get("checkin") or {}
        q = p.get("quota") or {}
        exp = p.get("next_expiry") or "—"
        lines.append(f"【{p.get('label') or p.get('id')}】{p.get('accounts', 0)} 个账号 · "
                     f"签到 {ck.get('ok', 0)}/{ck.get('total', 0)}（失败 {ck.get('failed', 0)}） · "
                     f"剩余 {q.get('remaining') if q.get('remaining') is not None else '—'} · 最近到期 {exp}")
    return "\n".join(lines)
