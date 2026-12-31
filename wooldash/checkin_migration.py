"""旧版签到配置 / 日志迁移（对齐 Cockpit 的 legacy checkin config / logs）。"""
from __future__ import annotations

import json
import os
import sqlite3
import hashlib
from datetime import datetime

from . import store

LEGACY_ROOT = os.path.expanduser(os.environ.get("COCKPIT_SHARED_DIR") or "~/.cockpit_tools")
MIGRATED_KEY = "checkin_legacy_migrated"

CONFIG_FILES = {
    "workbuddy_auto_checkin_config.json": "workbuddy",
    "workbuddy_ai_auto_checkin_config.json": "workbuddy_ai",
    "minimax_code_auto_checkin_config.json": "minimaxcode",
    "trae_auto_checkin_config.json": "trae_cn",
}
LOG_FILES = {
    "workbuddy_auto_checkin_logs.json": "workbuddy",
    "workbuddy_ai_auto_checkin_logs.json": "workbuddy_ai",
    "minimax_code_auto_checkin_logs.json": "minimaxcode",
    "trae_auto_checkin_logs.json": "trae_cn",
}


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _hhmm_to_minute(value, fallback: int) -> int:
    text = str(value or "").strip()
    if not text:
        return fallback
    parts = text.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (TypeError, ValueError, IndexError):
        return fallback
    if not (0 <= hour <= 24 and 0 <= minute < 60):
        return fallback
    total = hour * 60 + minute
    return max(0, min(1440, total))


def _convert_config(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    from . import wb
    start = _hhmm_to_minute(raw.get("startTime", raw.get("start_time")), 360)
    end = _hhmm_to_minute(raw.get("endTime", raw.get("end_time")), 720)
    if start >= end:
        start, end = 510, 630
    return {
        "enabled": wb._as_bool(raw.get("enabled"), True),
        "window_start": start,
        "window_end": end,
        "max_retries": 0,
        "retry_interval": 5,
        "xhx_claim_auto_open": True,
    }


def _record_fingerprint(record: dict, index: int) -> str:
    rid = str(record.get("id") or "").strip()
    if rid:
        return f"id:{rid}"
    ts = str(record.get("timestamp") or record.get("date") or "").strip()
    details = record.get("details") if isinstance(record.get("details"), list) else []
    parts = [
        "|".join(str(detail.get(key) or "") for key in
                 ("accountId", "account_id", "status", "message", "credit"))
        for detail in details if isinstance(detail, dict)
    ]
    digest = hashlib.sha1(
        f"{ts}#{len(details)}#{';'.join(parts)}".encode("utf-8")
    ).hexdigest()[:16]
    # 有时间的旧日志按内容指纹去重：日志头部追加新记录不会导致下标漂移重复迁移。
    return f"t:{digest}" if ts else f"#{index}#{digest}"


def _clean_credit(value):
    if isinstance(value, dict):
        for key in ("total", "credit", "amount", "value"):
            if isinstance(value.get(key), (int, float)):
                return value[key]
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def migrate_legacy(conn: sqlite3.Connection, root: str | None = None) -> dict:
    """一次性导入旧版签到规则与日志；重复调用不会重复写入。"""
    base = os.path.expanduser(root or LEGACY_ROOT)
    try:
        meta = json.loads(store.meta_get(conn, MIGRATED_KEY) or "{}")
    except (TypeError, ValueError):
        meta = {}
    meta = meta if isinstance(meta, dict) else {}
    seen_map = meta.get("seen") if isinstance(meta.get("seen"), dict) else {}
    result = {"ok": True, "config": False, "logs": 0, "root": base}

    from . import accounts
    legacy_configs: dict[str, dict] = {}
    for name, family in CONFIG_FILES.items():
        cfg = _convert_config(_read_json(os.path.join(base, name)))
        if cfg:
            legacy_configs[family] = cfg
    did_config = False
    if legacy_configs:
        try:
            current = json.loads(store.meta_get(conn, accounts.CHECKIN_CONFIGS_KEY) or "{}")
        except (TypeError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        for family, cfg in legacy_configs.items():
            if family not in current:
                current[family] = cfg
                did_config = True
        if did_config:
            store.meta_set(conn, accounts.CHECKIN_CONFIGS_KEY,
                           json.dumps(current, ensure_ascii=False))
    if not store.meta_get(conn, "checkin_config") and legacy_configs:
        # 兼容只读全局配置的旧接口：默认取 WorkBuddy 旧配置，再回退首个迁移到的配置。
        source_family = "workbuddy" if "workbuddy" in legacy_configs else next(iter(legacy_configs))
        source_name = next(name for name, fam in CONFIG_FILES.items() if fam == source_family)
        store.meta_set(conn, "checkin_config",
                       json.dumps(legacy_configs[source_family], ensure_ascii=False))
        result["config_source"] = source_name
        did_config = True
    if did_config:
        conn.commit()
        result["config"] = True
        result["configs"] = sorted(legacy_configs)

    for name, platform in LOG_FILES.items():
        path = os.path.join(base, name)
        records = _read_json(path)
        if not isinstance(records, list):
            continue
        seen = set(seen_map.get(name) or [])
        added = 0
        for idx, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            fp = _record_fingerprint(record, idx)
            if fp in seen:
                continue
            seen.add(fp)
            date_text = str(record.get("date") or "")[:10]
            if not date_text:
                date_text = str(record.get("timestamp") or "")[:10]
            if not date_text:
                date_text = datetime.now().date().isoformat()
            details = record.get("details") if isinstance(record.get("details"), list) else []
            if not details:
                details = [{
                    "accountId": "",
                    "email": "旧版签到",
                    "status": record.get("status") or "",
                    "message": record.get("message") or "",
                }]
            ts = str(record.get("timestamp") or f"{date_text}T00:00:00")
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                status = str(detail.get("status") or "success").lower()
                if status in ("ok", "done"):
                    status = "success"
                if status not in ("success", "already_checked", "failed", "error", "inactive"):
                    status = "failed"
                aid = str(detail.get("accountId") or detail.get("account_id") or "")
                email = str(detail.get("email") or detail.get("name") or aid or "账号")
                message = str(detail.get("message") or "")
                if status in ("success", "already_checked"):
                    exists = conn.execute(
                        "SELECT 1 FROM checkin_logs WHERE platform=? AND account_id=? AND date=? "
                        "AND status IN ('success','already_checked') LIMIT 1",
                        (platform, aid, date_text),
                    ).fetchone()
                    if exists:
                        continue
                conn.execute(
                    "INSERT INTO checkin_logs (ts,date,platform,account_id,account_name,action,status,message,credit)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (ts, date_text, platform, aid, email, "auto", status,
                     message[:300], _clean_credit(detail.get("credit"))),
                )
                added += 1
        # 保留全部指纹，避免旧日志规模较大时窗口外记录被重复迁移。
        seen_map[name] = sorted(seen)
        result["logs"] += added

    meta["seen"] = seen_map
    meta["migrated_at"] = datetime.now().isoformat(timespec="seconds")
    store.meta_set(conn, MIGRATED_KEY, json.dumps(meta, ensure_ascii=False))
    conn.commit()
    return result
