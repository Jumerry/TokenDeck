"""WorkBuddy 国内版 ↔ WorkBuddy Code 国内版（原 CodeBuddy 国内版）账号互转（同步全部账号，同一账号按 UID 更新）。

参考 Cockpit Tools 的账号同步语义：把来源平台的全部账号同步到目标平台，并更新目标列表中
已有的同一账号。本工具不改写其它软件的文件，转换后的凭据保存在本工具自己的账号库中，
以凭据覆盖层的方式供目标平台的额度查询与签到使用；显示名称、标签与账号归属保持不变。
覆盖层会随来源平台的最新 token 动态同步，避免来源刷新后目标平台仍使用旧凭据。
"""
from __future__ import annotations

import hashlib
import time

from . import report, store, wb

PAIRS = {"workbuddy": "codebuddy_cn", "codebuddy_cn": "workbuddy"}
LABELS = {"workbuddy": "WorkBuddy 国内版", "codebuddy_cn": "WorkBuddy Code 国内版"}


def _md5_id(target: str, uid: str, name: str) -> str:
    seed = (uid or name or "").strip().lower()
    return f"{target}_{hashlib.md5(seed.encode('utf-8')).hexdigest()}"


def _source_accounts(plat: str) -> list[dict]:
    """来源平台账号（按 UID 去重，保留登录态最有效的一条）。"""
    now = time.time()
    accs = wb.read_accounts(plat, force=True)
    picked: dict[str, dict] = {}
    for a in accs:
        key = str(a.get("uid") or a.get("id") or "")
        if not key or not a.get("access_token"):
            continue
        cur = picked.get(key)
        if cur is None or wb._acct_score(a, now) > wb._acct_score(cur, now):
            picked[key] = a
    return list(picked.values())


def preview(source: str) -> dict:
    if source not in PAIRS:
        return {"ok": False, "error": "仅支持 WorkBuddy 国内版与 WorkBuddy Code 国内版之间互转"}
    target = PAIRS[source]
    src = _source_accounts(source)
    tgt = wb.read_accounts(target, force=True)
    tgt_uids = {str(a.get("uid") or "") for a in tgt if a.get("uid")}
    items = []
    add = update = skipped = 0
    for a in src:
        uid = str(a.get("uid") or a.get("id") or "")
        exists = bool(uid and uid in tgt_uids)
        is_reverse = str(a.get("source") or "") == "convert" and str(a.get("from_platform") or "") == target
        if is_reverse:
            skipped += 1
        elif exists:
            update += 1
        else:
            add += 1
        items.append({"uid": uid, "name": a.get("name") or uid, "exists": exists, "skipped": is_reverse})
    return {
        "ok": True,
        "source": source, "target": target,
        "source_label": LABELS[source], "target_label": LABELS[target],
        "source_count": len(src), "target_count": len(tgt),
        "add": add, "update": update, "skipped": skipped,
        "items": items,
    }


def sync_accounts(conn, source: str, with_quota: bool = True) -> dict:
    """把来源平台的全部账号同步到目标平台。返回同步数量与新增/更新明细。"""
    if source not in PAIRS:
        return {"ok": False, "error": "仅支持 WorkBuddy 国内版与 WorkBuddy Code 国内版之间互转"}
    target = PAIRS[source]
    src = _source_accounts(source)
    if not src:
        return {"ok": False, "error": f"{LABELS[source]} 暂无可同步的账号"}
    tgt = wb.read_accounts(target, force=True)
    tgt_by_uid = {str(a.get("uid") or ""): a for a in tgt if a.get("uid")}
    tgt_uids = set(tgt_by_uid)
    now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
    added = updated = failed = skipped = 0
    for a in src:
        uid = str(a.get("uid") or a.get("id") or "")
        name = str(a.get("name") or uid)
        token = str(a.get("access_token") or "")
        if not uid or not token:
            failed += 1
            continue
        if str(a.get("source") or "") == "convert" and str(a.get("from_platform") or "") == target:
            # 来源账号本身就是从目标平台互转过来的副本：跳过，避免双向同步形成循环覆盖
            skipped += 1
            continue
        existing = tgt_by_uid.get(uid)
        account_id = (existing or {}).get("id") or _md5_id(target, uid, name)
        # 目标平台已有同账号则沿用目标账号 ID 与显示名称/邮箱，保证重命名 / 标签 / 签到状态不丢失
        item = {
            "dedupe_key": uid,
            "account_id": account_id,
            "uid": uid,
            "name": str((existing or {}).get("name") or name),
            "email": str((existing or {}).get("email") or a.get("email") or ""),
            "access_token": token,
            "refresh_token": str(a.get("refresh_token") or ""),
            "token_type": str(a.get("token_type") or "Bearer"),
            "expires_at": int(a.get("expires_at") or 0),
            "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
            "extra": {
                "domain": str(a.get("domain") or ""),
                "source": "convert",
                "from_platform": source,
                "from_uid": uid,
                "converted_at": now_iso,
            },
        }
        try:
            store.save_imported_account(conn, target, item)
        except Exception:
            failed += 1
            continue
        if uid in tgt_uids:
            updated += 1
        else:
            added += 1
    # 清缓存并刷新目标平台列表与额度
    try:
        wb.clear_cache()
    except Exception:
        pass
    sync_info = {}
    try:
        sync_info = report.sync_platform(conn, target, with_quota=with_quota)
    except Exception as exc:
        sync_info = {"ok": False, "error": str(exc)}
    sync_ok = sync_info.get("ok") is not False
    msg = f"成功同步 {added + updated} 个账号到 {LABELS[target]}"
    if skipped:
        msg += f"（跳过 {skipped} 个来自目标平台的副本）"
    res = {
        "ok": sync_ok and failed == 0,
        "source": source, "target": target,
        "source_label": LABELS[source], "target_label": LABELS[target],
        "synced": added + updated,
        "added": added, "updated": updated, "failed": failed, "skipped": skipped,
        "accounts": sync_info.get("accounts", 0),
        "message": msg,
    }
    if not sync_ok:
        err = sync_info.get("error") or next((str(w) for w in (sync_info.get("warnings") or []) if w), "") or "目标平台刷新失败"
        res["error"] = f"账号已写入，但刷新目标平台列表失败：{err}"
    elif failed:
        res["error"] = f"{failed} 个账号同步失败"
    return res
