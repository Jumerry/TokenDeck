"""cockpit-tools 适配层。

只通过官方 CLI（cockpit-cli）和只读方式读它的签到数据库，
绝不写 ~/.cockpit_tools 里的任何文件。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import date, datetime, timedelta

BUNDLED = "/Applications/Cockpit Tools.app/Contents/MacOS/cockpit-cli-bundled"
DATA_DIR = os.path.expanduser("~/.cockpit_tools")

# 平台 -> 签到数据库里的 scope 名
PLATFORM_SCOPE = {
    "workbuddy": "workbuddy",
    "workbuddy_ai": "workbuddy",
    "codebuddy_cn": "workbuddy",
    "codebuddy": "workbuddy",
    "minimaxcode": "minimaxcode",
    "trae_cn": "trae-cn",
    "trae": "trae-cn",
    "trae_solo_cn": "trae-cn",
}


# WorkBuddy 系平台：用官方 get-user-resource 逐条记录计算到期，
# 不能依赖 cockpit-cli quota 的聚合结果（它会把多条不同到期时间的签到积分
# 合并成一个包，并用最早到期时间代表全部剩余，导致到期日/当日过期失真）。
WB_RESOURCE_PLATFORMS = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy")

QUOTA_INVALID_STATUSES = ("invalid", "reauth", "reauth_required")
QUOTA_FAILED_STATUSES = ("error", "failed")
_EVIDENCE_LOCK = threading.Lock()
_EVIDENCE_CACHE: dict[int, tuple] = {}


def quota_status_kind(sq) -> str:
    """额度摘要状态分类：ok / invalid / failed。"""
    if not isinstance(sq, dict) or not sq:
        return "failed"
    st = str(sq.get("status") or "").lower()
    if st in QUOTA_INVALID_STATUSES:
        return "invalid"
    if st in QUOTA_FAILED_STATUSES or sq.get("error"):
        return "failed"
    return "ok"


def merge_quota_result(oldq, sq, now_ts=None) -> dict:
    """合并额度结果：成功用新结果；失败保留历史余额/明细，只覆盖状态与错误。"""
    oldq = oldq if isinstance(oldq, dict) else {}
    sq = sq if isinstance(sq, dict) else {}
    kind = quota_status_kind(sq)
    if kind == "ok":
        return sq
    if not sq and not oldq:
        return {}
    merged = dict(oldq)
    if sq:
        merged["status"] = sq.get("status") or ("invalid" if kind == "invalid" else "error")
        merged["error"] = str(sq.get("error") or ("登录已失效" if kind == "invalid" else "额度查询失败"))[:300]
        merged["checked_at"] = sq.get("checked_at") or int(now_ts or time.time())
    elif not merged.get("status"):
        merged["status"] = "error"
    return merged


def _bundled_candidates() -> tuple[str, ...]:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        return tuple(
            os.path.join(base, name, exe)
            for base in (os.path.join(local, "Programs"), pf)
            for name in ("Cockpit Tools", "cockpit-tools", "Cockpit")
            for exe in ("cockpit-cli-bundled.exe", "cockpit-cli.exe")
        )
    return (BUNDLED,)


def resolve_cli() -> str | None:
    for cand in (
        os.environ.get("COCKPIT_CLI"),
        *_bundled_candidates(),
        shutil.which("cockpit-cli"),
        shutil.which("cockpit-cli-bundled"),
        shutil.which("cockpit-cli.exe"),
        shutil.which("cockpit-cli-bundled.exe"),
    ):
        if cand and os.path.exists(cand):
            return cand
    return None


def _run(args: list[str], timeout: int = 40):
    cli = resolve_cli()
    if not cli:
        return None, "未找到 cockpit-cli（设置 COCKPIT_CLI 或安装 Cockpit Tools）"
    try:
        p = subprocess.run([cli, *args, "--json"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"cockpit-cli 超时：{' '.join(args)}"
    if p.returncode != 0:
        return None, (p.stderr or p.stdout).strip()[:300]
    try:
        return json.loads(p.stdout or "null"), None
    except json.JSONDecodeError:
        return None, f"返回非 JSON：{p.stdout[:200]}"


def platforms() -> list[str]:
    data, err = _run(["account", "platforms"], timeout=20)
    return data if isinstance(data, list) else []


def accounts(platform: str) -> list[dict]:
    data, err = _run(["account", "list", platform])
    if not isinstance(data, list):
        return []
    out = []
    for a in data:
        q = a.get("quota") or {}
        out.append({
            "id": a.get("id"),
            "name": a.get("name") or a.get("email") or a.get("id"),
            "plan": a.get("plan"),
            "tags": a.get("tags") or [],
            "quota": q,
        })
    return out


def quota(platform: str, account_id: str, refresh: bool = False) -> dict:
    args = ["account", "quota", platform, account_id]
    if refresh:
        args.append("--refresh")
    data, err = _run(args, timeout=60 if refresh else 30)
    if not isinstance(data, dict):
        return {"error": err}
    return data


def _ms_to_date(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _num_or_none(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _parse_dt_str(val):
    """解析额度时间字符串：带时区偏移的按本地时区换算，无时区的按本地墙上时间。"""
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        iso = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        pass
    plain = raw.replace("T", " ")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(plain[:n], fmt)
        except ValueError:
            continue
    return None


def _pkg_expire_dt(p: dict):
    """额度包到期时间：优先毫秒时间戳/显式到期字符串，其次 Cockpit 的 resetDate。"""
    ms = p.get("expiresAtMs") or p.get("expireAtMs")
    if ms:
        try:
            f = float(ms)
            if f > 1e12:
                f /= 1000.0
            return datetime.fromtimestamp(f)
        except (TypeError, ValueError, OSError):
            pass
    for key in ("expireAt", "expire_at"):
        if p.get(key):
            dt = _parse_dt_str(p.get(key))
            if dt:
                return dt
    if p.get("resetDate"):
        return _parse_dt_str(p.get("resetDate"))
    return None


def _fmt_ms_val(v) -> str:
    try:
        f = float(v)
        if f > 1e12:
            f /= 1000.0
        return datetime.fromtimestamp(f).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


_PKG_NAME_MAP = {
    "planBase": "订阅基础额度", "benefit": "活动赠送额度", "gift": "赠送额度",
    "gifted": "赠送额度", "purchased": "购买额度", "bonus": "奖励额度", "base": "基础额度",
    "Free Plan Subscription": "订阅基础额度", "Bonus Pack": "活动赠送额度",
}


def package_details(raw) -> list[dict]:
    """把 cockpit 各平台原始额度包统一成前端可展示的明细列表。"""
    if not isinstance(raw, dict):
        return []
    out: list[dict] = []
    for p in raw.get("packages") or []:
        if not isinstance(p, dict):
            continue
        remaining = _num_or_none(p.get("remaining"))
        total = _num_or_none(p.get("total"))
        unlimited = bool(p.get("unlimited")) or total == -1
        if total is not None and total < 0:
            total = None
        expire = _fmt_ms_val(p.get("expiresAtMs") or p.get("expireAtMs"))
        if not expire and (p.get("expireAt") or p.get("expire_at")):
            dt = _parse_dt_str(p.get("expireAt") or p.get("expire_at"))
            expire = dt.strftime("%Y-%m-%d %H:%M") if dt else str(p.get("expireAt") or p.get("expire_at"))[:16]
        if not expire and p.get("resetDate"):
            dt = _parse_dt_str(p.get("resetDate"))
            expire = dt.strftime("%Y-%m-%d %H:%M") if dt else ""
        raw_name = str(p.get("name") or p.get("group") or "额度包")
        name = _PKG_NAME_MAP.get(raw_name, raw_name)
        group = str(p.get("group") or "")
        monthly = bool(p.get("monthly")) or "体验版" in raw_name or "Free Plan" in raw_name or "每月" in raw_name or "每月" in group or "基础体验包" in raw_name
        if monthly:
            name, group = "基础体验包", "基础体验包"
        out.append({
            "name": name, "group": "" if group == raw_name else _PKG_NAME_MAP.get(group, group),
            "monthly": monthly,
            "remaining": remaining, "total": total, "unlimited": unlimited,
            "expire_at": expire, "expiring_soon": bool(p.get("expiringSoon")),
            "expire_estimated": bool(p.get("expire_estimated") or p.get("expireEstimated")),
        })
    out.sort(key=lambda x: (not x.get("monthly"), x.get("expire_at") or "9999"))
    if out:  # keep monthly package pinned at top even if zero balance
        pass
    if not out:
        gifted = _num_or_none(raw.get("giftedRemaining"))
        purchased = _num_or_none(raw.get("purchasedRemaining"))
        if gifted is not None:
            out.append({"name": "赠送额度", "group": "", "remaining": gifted, "total": None,
                        "unlimited": False, "expire_at": "", "expiring_soon": False})
        if purchased is not None:
            out.append({"name": "购买额度", "group": "", "remaining": purchased, "total": None,
                        "unlimited": False, "expire_at": "", "expiring_soon": False})
        if not out and raw.get("remaining") is not None:
            out.append({"name": "可用额度", "group": "", "remaining": _num_or_none(raw.get("remaining")),
                        "total": None, "unlimited": False, "expire_at": "", "expiring_soon": False})
    return out


_AUTH_STATUS_RE = re.compile(r"(?<!\d)(?:401|403)(?!\d)")


def is_auth_error(msg) -> bool:
    """判断错误文本是否属于登录失效 / 令牌被吊销类错误。

    401/403 按独立状态码匹配，避免把账号 ID、时间戳等普通数字误判为鉴权失败。
    """
    s = str(msg or "").lower()
    if not s:
        return False
    if any(k in s for k in (
        "http=401", "http=403", "unauthorized", "forbidden", "not authorized",
        "not able to authenticate", "authentication failed",
        "reauth", "invalid_grant", "revoked", "token expired", "token invalid",
        "refresh token", "登录已过期", "登录失效", "登录已失效", "登录态失效", "未授权",
    )):
        return True
    return bool(_AUTH_STATUS_RE.search(s))


def wb_failure_summary(acc: dict, err: str) -> dict:
    """额度请求失败时返回状态摘要（保留给上层与旧快照合并，不丢历史余额）。"""
    st = str((acc or {}).get("cockpit_status") or "").lower()
    # 与 Cockpit 对齐：只有明确的重新授权/失效状态或接口鉴权错误才标登录失效，本地过期不直接判死。
    invalid = st in ("invalid", "reauth", "reauth_required") or is_auth_error(err)
    return {
        "status": "invalid" if invalid else "error",
        "error": str(err or ("登录已失效" if invalid else "额度查询失败"))[:300],
        "checked_at": int(time.time()),
        "raw": {},
    }


def _wb_time_dt(val):
    """解析 WorkBuddy 资源时间：兼容日期字符串与秒/毫秒时间戳。"""
    numeric = None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        numeric = float(val)
    elif isinstance(val, str) and val.strip():
        try:
            numeric = float(val.strip())
        except ValueError:
            numeric = None
    if numeric is not None and numeric > 0:
        secs = numeric / 1000.0 if numeric >= 10 ** 12 else numeric
        try:
            return datetime.fromtimestamp(secs)
        except (ValueError, OSError, OverflowError):
            return None
    return _parse_dt_str(val)


def _wb_current_slice(rec: dict):
    """WorkBuddy 5.9 按日请求时 CapacityType=4 使用 SlicePeriodUsageDetails[0]。"""
    if not isinstance(rec, dict):
        return None
    try:
        ctype = int(float(str(rec.get("CapacityType")).strip()))
    except (TypeError, ValueError):
        return None
    if ctype != 4:
        return None
    arr = rec.get("SlicePeriodUsageDetails")
    if isinstance(arr, list) and arr and isinstance(arr[0], dict):
        return arr[0]
    return None


def _wb_resource_path(obj, *parts):
    cur = obj
    for part in parts:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _wb_normalize_resource_row(row) -> dict | None:
    """兼容新版 resources 结构（commodity_code/total/remaining/expire_at）。"""
    if not isinstance(row, dict):
        return None
    if isinstance(row.get("PackageCode"), str) and row.get("PackageCode", "").strip():
        return row
    out = dict(row)
    code = (row.get("commodity_code") or row.get("commodityCode")
            or row.get("package_code") or row.get("packageCode"))
    if code not in (None, ""):
        out["PackageCode"] = str(code).strip()
    name = row.get("name") or row.get("package_name") or row.get("packageName")
    if name:
        out.setdefault("PackageName", str(name))
    total = row.get("total")
    if total in (None, ""):
        total = row.get("limit_num", row.get("limitNum"))
    remain = row.get("remaining")
    if remain in (None, ""):
        remain = row.get("remain")
    if total not in (None, ""):
        out.setdefault("CapacitySize", total)
    if remain not in (None, ""):
        out.setdefault("CapacityRemain", remain)
    exp = row.get("expire_at") if row.get("expire_at") not in (None, "") else row.get("expireAt")
    if exp not in (None, ""):
        out.setdefault("CycleEndTime", exp)
    if row.get("status") is None and row.get("Status") is None:
        out["Status"] = 0
    return out


def _wb_summary_package_row(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    out = dict(row)
    if out.get("CycleCapacitySize") in (None, "") and out.get("CycleCapacitySizePrecise") in (None, ""):
        if out.get("CycleTotalCapacity") not in (None, ""):
            out["CycleCapacitySize"] = out["CycleTotalCapacity"]
    if out.get("CycleCapacityRemain") in (None, "") and out.get("CycleCapacityRemainPrecise") in (None, ""):
        if out.get("CycleRemainCapacity") not in (None, ""):
            out["CycleCapacityRemain"] = out["CycleRemainCapacity"]
    if row.get("status") is None and row.get("Status") is None:
        out["Status"] = 0
    return out


def _wb_extract_resource_records(body) -> list | None:
    """从额度接口响应中取资源明细（兼容旧版 Accounts / 新版 resources / summary）。"""
    if not isinstance(body, dict):
        return None
    saw_empty = False
    for path in (
        ("data", "Response", "Data", "Accounts"),
        ("data", "data", "Response", "Data", "Accounts"),
        ("Response", "Data", "Accounts"),
        ("data", "resources"),
        ("data", "data", "resources"),
    ):
        val = _wb_resource_path(body, *path)
        if not isinstance(val, list):
            continue
        if path[-1] == "Accounts":
            if val:
                return val
            saw_empty = True
            continue
        rows = [_wb_normalize_resource_row(r) for r in val]
        rows = [r for r in rows if isinstance(r, dict)]
        if rows:
            return rows
    for path in (("data", "data", "resourceSummary", "Packages"),
                 ("data", "resourceSummary", "Packages")):
        val = _wb_resource_path(body, *path)
        if isinstance(val, list) and val:
            rows = [_wb_summary_package_row(r) for r in val]
            rows = [r for r in rows if isinstance(r, dict)]
            if rows:
                return rows
    return [] if saw_empty else None


def _wb_enterprise_usage_data(body) -> dict:
    """取企业用量接口的业务数据（兼容 data/data 与 data 两种包装）。"""
    if not isinstance(body, dict):
        return {}
    for path in (("data", "data"), ("data",)):
        cur = body
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if isinstance(cur, dict):
            return cur
    return body


def _wb_wrap_enterprise_usage(body) -> dict | None:
    """把企业用量响应转换成 get-user-resource 同构结构（对齐 Cockpit）。"""
    data = _wb_enterprise_usage_data(body)
    if not data:
        return None

    def _num(*keys):
        for key in keys:
            val = data.get(key)
            if val in (None, ""):
                continue
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
        return None

    limit_num = _num("limit_num", "limitNum")
    used_num = _num("used_num", "usedNum", "credit")
    if limit_num is None or used_num is None:
        return None
    unlimited = limit_num == -1
    remain = -1.0 if unlimited else max(0.0, limit_num - used_num)

    def _scalar(*keys) -> str:
        for key in keys:
            val = data.get(key)
            if val not in (None, ""):
                return str(val)
        return ""

    account = {
        "PackageCode": WB_PACKAGES["enterprise"],
        "PackageName": "企业版",
        "CycleCapacitySizePrecise": str(limit_num),
        "CycleCapacityRemainPrecise": str(remain),
        "CycleCapacityUsedPrecise": str(used_num),
        "CycleCapacitySize": limit_num,
        "CycleCapacityRemain": remain,
        "CycleCapacityUsed": used_num,
        "CapacitySize": limit_num,
        "CapacityRemain": remain,
        "CapacityUsed": used_num,
        "CapacityUnit": "credits",
        "CycleStartTime": _scalar("cycle_start_time", "cycleStartTime"),
        "CycleEndTime": _scalar("cycle_end_time", "cycleEndTime"),
        "CycleResetTime": _scalar("cycle_reset_time", "cycleResetTime"),
        "Unlimited": unlimited,
        "Status": 0,
    }
    return {
        "code": 0,
        "msg": "OK",
        "data": {
            "Response": {
                "Data": {
                    "Accounts": [account],
                    "TotalCount": 1,
                    "TotalDosage": used_num,
                }
            }
        },
    }


def _wb_resource_request_body(now_dt: datetime | None = None) -> dict:
    """对齐 Cockpit 的分页资源请求体。"""
    now = now_dt or datetime.now()
    end = now + timedelta(days=365 * 101)
    fmt = "%Y-%m-%d %H:%M:%S"
    return {
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": "p_tcaca",
        "Status": [0, 3],
        "PackageEndTimeRangeBegin": now.strftime(fmt),
        "PackageEndTimeRangeEnd": end.strftime(fmt),
    }


def _wb_resource_request(platform: str, acc: dict):
    """请求账号的资源主接口；企业租户走企业用量接口并包装为资源结构。"""
    from . import wb
    enterprise_id = str(acc.get("enterprise_id") or "").strip()
    if enterprise_id:
        code, body = wb._post(
            acc, platform, "/v2/billing/meter/get-enterprise-user-usage",
            timeout=25, body={})
        msg = (body.get("message") or body.get("error_msg") or "") if isinstance(body, dict) else ""
        if code != 200:
            return None, f"http={code} {msg}".strip()
        api_code = wb._api_code(body) if isinstance(body, dict) and "code" in body else 0
        if api_code not in (0, 200):
            return None, f"code={wb._api_code(body)} {msg}".strip()
        wrapped = _wb_wrap_enterprise_usage(body)
        if not isinstance(wrapped, dict):
            return None, "企业用量响应缺少 limit_num/used_num"
        return wrapped, None
    code, body = wb._post(
        acc, platform, "/v2/billing/meter/get-user-resource",
        timeout=25, body=_wb_resource_request_body())
    if not isinstance(body, dict):
        return None, f"http={code} 返回格式异常"
    api_code = wb._api_code(body) if "code" in body else 0
    if code != 200 or api_code not in (0, 200):
        msg = body.get("message") or body.get("error_msg") or ""
        return None, f"http={code} {msg}".strip()
    return body, None


def _wb_resource_fetch_raw(platform: str, acc: dict):
    """返回资源明细及原始包装响应，供套餐/临期积分规则读取 summary。"""
    body, err = _wb_resource_request(platform, acc)
    if err:
        return None, None, err
    recs = _wb_extract_resource_records(body)
    if not isinstance(recs, list):
        return None, None, "返回数据缺少资源明细"
    return recs, body, None


def _wb_resource_fetch(platform: str, acc: dict):
    """拉取单个 WorkBuddy 系账号的官方资源明细记录。"""
    recs, _body, err = _wb_resource_fetch_raw(platform, acc)
    return recs, err


def _monthly_summary(pkgs: list[dict]) -> dict | None:
    """汇总「每月赠送通用额度」额度包，供卡片和详情置顶展示。"""
    if not pkgs:
        return None
    rem = total = 0.0
    has_total = False
    dts = []
    for p in pkgs:
        try:
            rem += float(p.get("remaining") or 0)
        except (TypeError, ValueError):
            pass
        if p.get("total") is not None:
            has_total = True
            try:
                total += float(p.get("total") or 0)
            except (TypeError, ValueError):
                pass
        dt = _pkg_expire_dt(p)
        if dt:
            dts.append(dt)
    out = {"label": "基础体验包", "remaining": round(rem, 2),
           "total": round(total, 2) if has_total else None}
    if dts:
        out["expire_at"] = min(dts).strftime("%Y-%m-%d %H:%M")
        out["reset_at"] = out["expire_at"]
    return out


# 与 Cockpit（src/types/codebuddyPackages.json）一致的官方套餐代码定义。
# Cockpit 对 WorkBuddy / CodeBuddy 的会员判断优先看资源明细中的 PackageCode，
# 而不是套餐名称文本；未命中付费包时显示免费版，gift 包视为体验版。
WB_PRO_PACKAGES = {
    "proMon": "TCACA_code_002_AkiJS3ZHF5",
    "proYear": "TCACA_code_003_FAnt7lcmRT",
    "proMonPlus": "TCACA_code_005_maRGyrHhw1",
    "youth": "TCACA_code_023_4xbGhMrE6q",
    "advanced": "TCACA_code_026_BaESVICNoi",
    "flagship": "TCACA_code_027_0FCGVA6vSa",
}
WB_PACKAGES = {
    "free": "TCACA_code_001_PqouKr6QWV",
    "gift": "TCACA_code_006_DbXS0lrypC",
    "activity": "TCACA_code_007_nzdH5h4Nl0",
    "freeMon": "TCACA_code_008_cfWoLwvjU4",
    "extra": "TCACA_code_009_0XmEQc2xOf",
    "bonus28": "TCACA_code_028_NtpWi0jzXs",
    "bonus29": "TCACA_code_029_6wCGEWquYy",
    "bonus30": "TCACA_code_030_BjSt89qTvr",
    "freeMonIntl": "TCACA_code_035_ArVxJcGDsm",
    "extraIntl": "TCACA_code_036_lupO5WgNdG",
    "bonusIntl": "TCACA_code_037_WxOD3MpI2o",
    "extra38": "TCACA_code_038_OhvqZtiPKr",
    "proTrialMon": "TCACA_code_039_KRcQj7wUat",
    "proTrialYear": "TCACA_code_040_mi9rCYg46x",
    "enterprise": "TCACA_code_enterprise",
    "buddyOneVip": "TCACA_code_043_6oIkxT7Z0S",
}
WB_PRO_CODES = set(WB_PRO_PACKAGES.values())
WB_PRO_KEY_BY_CODE = {v: k for k, v in WB_PRO_PACKAGES.items()}
WB_PACKAGE_KEY_BY_CODE = {v: k for k, v in WB_PACKAGES.items()}
WB_CREDIT_GROUPS = {
    "planBase": [
        WB_PRO_PACKAGES["proMon"],
        WB_PRO_PACKAGES["proMonPlus"],
        WB_PRO_PACKAGES["proYear"],
        WB_PRO_PACKAGES["youth"],
        WB_PRO_PACKAGES["advanced"],
        WB_PRO_PACKAGES["flagship"],
        WB_PACKAGES["buddyOneVip"],
        WB_PACKAGES["freeMon"],
        WB_PACKAGES["freeMonIntl"],
        WB_PACKAGES["proTrialMon"],
        WB_PACKAGES["proTrialYear"],
    ],
    "planBonus": [WB_PACKAGES["bonus28"], WB_PACKAGES["bonusIntl"]],
    "benefit": [
        WB_PACKAGES["activity"],
        WB_PACKAGES["bonus29"],
        WB_PACKAGES["bonus30"],
    ],
    "addon": [
        WB_PACKAGES["extra"],
        WB_PACKAGES["extra38"],
        WB_PACKAGES["extraIntl"],
    ],
}
WB_CREDIT_GROUP_ORDER = ("planBase", "planBonus", "benefit", "addon")
WB_CREDIT_GROUP_LABELS = {
    "planBase": "套餐基础额度",
    "planBonus": "套餐奖励额度",
    "benefit": "活动赠送额度",
    "addon": "加量包",
}
WB_CREDIT_BASE_PRIORITY = {
    WB_PACKAGES["buddyOneVip"]: 5,
    WB_PRO_PACKAGES["flagship"]: 4,
    WB_PRO_PACKAGES["advanced"]: 3,
    WB_PRO_PACKAGES["proMon"]: 2,
    WB_PRO_PACKAGES["proMonPlus"]: 2,
    WB_PRO_PACKAGES["proYear"]: 2,
    WB_PRO_PACKAGES["youth"]: 1,
}
_WB_AI_INTERNATIONAL_PLANS = (
    ("buddyonevip", "Buddy One VIP", (WB_PACKAGES["buddyOneVip"],)),
    ("flagship", "Ultimate", (WB_PRO_PACKAGES["flagship"],)),
    ("advanced", "Advanced", (WB_PRO_PACKAGES["advanced"],)),
    ("youth", "Youth", (WB_PRO_PACKAGES["youth"],)),
    ("pro", "Pro", (
        WB_PRO_PACKAGES["proMon"],
        WB_PRO_PACKAGES["proMonPlus"],
        WB_PRO_PACKAGES["proYear"],
    )),
    ("pro_trial", "Pro-Trial", (
        WB_PACKAGES["proTrialMon"],
        WB_PACKAGES["proTrialYear"],
    )),
)
_WB_AI_TEAM_PLANS = (("ultimate", "Team"), ("exclusive", "Enterprise Plan"))
_WB_AI_FREE_CODES = {
    WB_PACKAGES["free"],
    WB_PACKAGES["freeMon"],
    WB_PACKAGES["freeMonIntl"],
    WB_PACKAGES["gift"],
}
WB_PLAN_LABELS = {
    "proMon": "专业版",
    "proYear": "专业版",
    "proMonPlus": "专业版",
    "youth": "青春版",
    "advanced": "高级版",
    "flagship": "旗舰版",
}
WB_ENTERPRISE_ACCOUNT_TYPES = {"ultimate", "exclusive", "premise", "enterprise", "team"}


def _wb_is_active_resource(rec: dict) -> bool:
    """Status 0/3 或 Unlimited 为有效资源（对齐 Cockpit isActiveResource，缺省 Status 视为无效）。"""
    if not isinstance(rec, dict):
        return False
    if rec.get("Unlimited") is True or rec.get("unlimited") is True:
        return True
    status = rec.get("Status")
    if status in (None, ""):
        status = rec.get("status")
    if status in (None, ""):
        return False
    try:
        return float(str(status).strip()) in (0.0, 3.0)
    except (TypeError, ValueError):
        return False


def _wb_package_code(rec: dict) -> str:
    """提取 PackageCode 及兼容字段，不校验 Status。"""
    if not isinstance(rec, dict):
        return ""
    raw_code = rec.get("PackageCode")
    code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else ""
    if not code:
        for k in ("commodity_code", "commodityCode", "package_code", "packageCode"):
            v = rec.get(k)
            if isinstance(v, str) and v.strip():
                code = v.strip()
                break
    return code


def _wb_active_package_code(rec: dict) -> str:
    """对齐 Cockpit isActiveResource/active_package：Status 0(有效)/3(用尽) 或 Unlimited 视为有效包。"""
    if not _wb_is_active_resource(rec):
        return ""
    return _wb_package_code(rec)


def _wb_resource_summary(body) -> dict:
    if not isinstance(body, dict):
        return {}
    for path in (
        ("data", "resourceSummary"),
        ("data", "data", "resourceSummary"),
        ("resourceSummary",),
    ):
        cur = body
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if isinstance(cur, dict):
            return cur
    return {}


def _wb_summary_credits(summary: dict, key: str) -> float | None:
    """汇总 resourceSummary.Packages；任一包缺少该字段时返回 None，避免用残缺摘要覆盖明细。"""
    packages = summary.get("Packages") if isinstance(summary, dict) else None
    if not isinstance(packages, list) or not packages:
        return None
    total = 0.0
    for item in packages:
        if not isinstance(item, dict):
            return None
        try:
            value = float(item.get(key))
        except (TypeError, ValueError):
            return None
        if value != value or value in (float("inf"), float("-inf")):
            return None
        total += max(0.0, value)
    return total


def _wb_first_num(obj: dict, *keys: str) -> float | None:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _wb_summary_plan_base_group(platform: str, summary: dict, now_ms: int) -> dict | None:
    """国际版只有摘要、缺少 planBase 明细时按 Cockpit 规则合成基础套餐组。"""
    if platform != "workbuddy_ai" or not isinstance(summary, dict):
        return None
    packages = summary.get("Packages")
    if not isinstance(packages, list):
        return None
    base_codes = _wb_credit_group_codes("planBase", True)
    subscription_code = str(summary.get("SubscriptionPackageCode") or "").strip()
    if not subscription_code or subscription_code not in base_codes:
        return None
    base = next((item for item in packages if isinstance(item, dict)
                 and str(item.get("PackageCode") or "").strip() == subscription_code), None)
    if not isinstance(base, dict):
        return None
    total = _wb_first_num(base, "CycleTotalCapacity", "CycleCapacitySize",
                          "CycleCapacitySizePrecise")
    left = _wb_first_num(base, "CycleRemainCapacity", "CycleCapacityRemain",
                         "CycleCapacityRemainPrecise")
    if total is None or total <= 0 or left is None:
        return None
    used = _wb_first_num(base, "CycleUsedCapacity")
    if used is None:
        used = max(0.0, total - left)
    reset_dt = _wb_time_dt(base.get("CycleResetTime"))
    if reset_dt is not None:
        refresh_at = int(reset_dt.timestamp() * 1000)
    else:
        end_dt = _wb_time_dt(base.get("CycleEndTime"))
        refresh_at = int(end_dt.timestamp() * 1000) + 1000 if end_dt is not None else None
    return {
        "key": "planBase",
        "kind": "planBase",
        "label": WB_CREDIT_GROUP_LABELS["planBase"],
        "total": round(total, 2),
        "remaining": round(max(0.0, left), 2),
        "left": round(max(0.0, left), 2),
        "used": round(max(0.0, used), 2),
        "used_percent": round(max(0.0, used) / total * 100, 2) if total > 0 else 0,
        "expiresAtMs": refresh_at,
        "usesExpiry": False,
        "expiring": False,
        "packages": [{
            "packageCode": subscription_code,
            "name": str(base.get("PackageName") or ""),
            "total": round(total, 2),
            "remaining": round(max(0.0, left), 2),
            "expiresAtMs": None,
        }],
    }


def _wb_plan_info(platform: str, recs: list, acc: dict | None = None,
                  summary: dict | None = None) -> tuple[str, str]:
    """返回 (套餐展示名, 样式)，WorkBuddy AI 对齐 getWorkbuddyAiPlan。"""
    account = acc if isinstance(acc, dict) else {}
    if platform == "workbuddy_ai":
        summary = summary if isinstance(summary, dict) else {}
        profile = account.get("profile_raw") if isinstance(account.get("profile_raw"), dict) else {}
        account_type = str(profile.get("type") or "").strip()
        package_name = str(summary.get("SubscriptionPackageName") or "").strip()
        package_code = str(summary.get("SubscriptionPackageCode") or "").strip()
        codes = {_wb_active_package_code(r) for r in recs or [] if isinstance(r, dict)}
        for item in summary.get("Packages") or []:
            if isinstance(item, dict) and item.get("PackageCode"):
                codes.add(str(item.get("PackageCode")))
        codes.discard("")
        known = next((
            plan for plan in _WB_AI_INTERNATIONAL_PLANS
            if package_code and package_code in plan[2]
        ), None)
        recognized_free = bool(package_code and package_code in _WB_AI_FREE_CODES)
        inferred = next((
            plan for plan in _WB_AI_INTERNATIONAL_PLANS
            if any(code in plan[2] for code in codes)
        ), None)
        raw_edition = str(profile.get("editionType") or account.get("plan_type") or "").strip()
        normalized = raw_edition.lower()
        reported = "free" if normalized == "free" else (
            "" if normalized == "unknown" else raw_edition)
        named_free = package_name.lower() == "free"
        edition = ""
        if account_type in ("ultimate", "exclusive"):
            edition = account_type
        elif known:
            edition = known[0]
        elif recognized_free:
            edition = "free"
        elif inferred:
            edition = inferred[0]
        elif named_free:
            edition = "free"
        elif reported:
            edition = reported
        elif summary and summary.get("IsPaidUser") is not True and not package_code:
            edition = "free"
        team = next((item for item in _WB_AI_TEAM_PLANS
                     if item[0] == edition or item[1] == edition), None)
        plan = next((item for item in _WB_AI_INTERNATIONAL_PLANS
                     if item[0] == edition or item[1] == edition), None)
        label = team[1] if team else (plan[1] if plan else edition)
        style = ("free" if edition == "free"
                 else "trial" if plan and plan[0] == "pro_trial"
                 else "enterprise" if team
                 else "pro" if plan else "unknown")
        return ("FREE" if style == "free" else (package_name or label or "UNKNOWN")), style

    profile_type = str(account.get("profile_type") or "").strip().lower()
    if profile_type in WB_ENTERPRISE_ACCOUNT_TYPES:
        return "企业版", "enterprise"
    label = ""
    style = ""
    for r in recs or []:
        if not isinstance(r, dict):
            continue
        label = label or "免费版"
        code = _wb_active_package_code(r)
        if not code:
            continue
        if code in WB_PRO_CODES:
            key = WB_PRO_KEY_BY_CODE.get(code, "")
            return WB_PLAN_LABELS.get(key, "专业版"), "pro"
        if code == WB_PACKAGES["gift"]:
            label = "体验版"
            style = "trial"
        elif code == WB_PACKAGES["buddyOneVip"]:
            return "VIP", "pro"
        elif code == WB_PACKAGES["enterprise"]:
            return "企业版", "enterprise"
    if label:
        return label, style or ("free" if label == "免费版" else "unknown")
    raw = str(account.get("payment_type") or account.get("plan_type") or "").strip().upper()
    if raw and raw != "UNKNOWN":
        for key, text in (("ENTERPRISE", "企业版"), ("TRIAL", "体验版"), ("PRO", "专业版"), ("FREE", "免费版")):
            if key in raw:
                return text, ("enterprise" if key == "ENTERPRISE" else
                              "trial" if key == "TRIAL" else
                              "pro" if key == "PRO" else "free")
        return raw, "unknown"
    return "", ""


def _wb_plan_from_resources(platform: str, recs: list, acc: dict | None = None,
                            summary: dict | None = None) -> str:
    return _wb_plan_info(platform, recs, acc=acc, summary=summary)[0]


def _wb_credit_group_codes(kind: str, international: bool) -> list[str]:
    codes = list(WB_CREDIT_GROUPS.get(kind) or [])
    if international and kind == "planBase":
        codes = [code for code in codes if code != WB_PACKAGES["freeMon"]]
    elif international and kind == "benefit":
        codes.extend([WB_PACKAGES["freeMon"], WB_PACKAGES["gift"]])
    return codes


def _wb_credit_groups_payload(platform: str, items: list[dict], now_ms: int) -> dict:
    """按 Cockpit WORKBUDDY_CREDIT_GROUPS 聚合积分，并计算临期积分。"""
    international = platform == "workbuddy_ai"
    groups: list[dict] = []
    for kind in WB_CREDIT_GROUP_ORDER:
        codes = _wb_credit_group_codes(kind, international)
        members = [item for item in items if item.get("code") in codes
                   and (kind == "planBase"
                        or item.get("expire_at_ms") is None
                        or int(item["expire_at_ms"]) > now_ms)]
        if not members:
            continue
        if kind == "planBase":
            def _base_key(item):
                code = str(item.get("code") or "")
                priority = WB_CREDIT_BASE_PRIORITY.get(code)
                if priority is None:
                    priority = int(international and code in (
                        WB_PACKAGES["proTrialMon"], WB_PACKAGES["proTrialYear"]))
                elif international:
                    priority += 1
                total = float(item.get("total") or 0)
                left = float(item.get("left") or 0)
                return (priority, int(total == 0 or left > 0), total)
            members = sorted(members, key=_base_key, reverse=True)[:1]
        total = round(sum(max(0.0, float(item.get("total") or 0)) for item in members), 2)
        left = round(sum(max(0.0, float(item.get("left") or 0)) for item in members), 2)
        used = round(sum(
            max(0.0, float(item.get("total") or 0) - float(item.get("left") or 0))
            for item in members
        ), 2)
        uses_expiry = kind in ("benefit", "addon")
        dates = [
            int(item.get("expire_at_ms") if uses_expiry else item.get("refresh_at_ms"))
            for item in members
            if (item.get("expire_at_ms") if uses_expiry else item.get("refresh_at_ms")) is not None
        ]
        first_date = min(dates) if dates else None
        expiring = bool(uses_expiry and any(
            float(item.get("left") or 0) > 0
            and item.get("expire_at_ms") is not None
            and int(item["expire_at_ms"]) - now_ms <= 3 * 86_400_000
            and int(item["expire_at_ms"]) > now_ms
            for item in members
        ))
        groups.append({
            "key": kind,
            "kind": kind,
            "label": WB_CREDIT_GROUP_LABELS[kind],
            "total": total,
            "remaining": left,
            "left": left,
            "used": used,
            "used_percent": round(used / total * 100, 2) if total > 0 else 0,
            "expiresAtMs": first_date,
            "usesExpiry": uses_expiry,
            "expiring": expiring,
            "packages": [
                {
                    "packageCode": item.get("code") or "",
                    "name": item.get("name") or "",
                    "total": round(max(0.0, float(item.get("total") or 0)), 2),
                    "remaining": round(max(0.0, float(item.get("left") or 0)), 2),
                    "expiresAtMs": item.get("expire_at_ms"),
                }
                for item in members
            ],
        })

    expiring_packages = []
    next_expiry = None
    for item in items:
        kind = item.get("kind")
        if kind not in ("benefit", "addon"):
            continue
        if float(item.get("left") or 0) <= 0 or item.get("expire_at_ms") is None:
            continue
        expire_ms = int(item["expire_at_ms"])
        remaining_ms = expire_ms - now_ms
        if remaining_ms <= 0:
            continue
        next_expiry = expire_ms if next_expiry is None else min(next_expiry, expire_ms)
        if remaining_ms <= 86_400_000:
            expiring_packages.append({
                "packageCode": item.get("code") or "",
                "group": kind,
                "name": item.get("name") or "",
                "left": round(float(item.get("left") or 0), 2),
                "expireAt": expire_ms,
            })
    expiring_packages.sort(key=lambda row: (row.get("expireAt") or 0, -row.get("left") or 0))
    return {
        "groups": groups,
        "expiring_soon": round(sum(float(row.get("left") or 0) for row in expiring_packages), 2),
        "expiring_packages": expiring_packages,
        "nextExpiryAtMs": next_expiry,
    }


def _wb_ai_daily_reset_ms(recs: list, now_ms: int, summary: dict | None = None) -> int | None:
    """WorkBuddy AI 每日重置时间：资源明细优先，缺日切片时回退 summary.Packages。"""

    def _take(reset_values: list[int], rec: dict) -> None:
        slice_obj = _wb_current_slice(rec)
        dt = _wb_time_dt(slice_obj.get("SlicePeriodEndTime")) if isinstance(slice_obj, dict) else None
        if dt is not None:
            reset_values.append(int(dt.timestamp() * 1000) + 1000)
            return
        if _wb_package_code(rec) != WB_PACKAGES["free"]:
            return
        dt = _wb_time_dt(rec.get("CycleResetTime"))
        if dt is None:
            end = _wb_time_dt(rec.get("CycleEndTime"))
            if end is not None:
                reset_values.append(int(end.timestamp() * 1000) + 1000)
        else:
            reset_values.append(int(dt.timestamp() * 1000))

    reset_values: list[int] = []
    for rec in recs or []:
        if isinstance(rec, dict) and _wb_is_active_resource(rec):
            _take(reset_values, rec)
    if not any(value > now_ms for value in reset_values) and isinstance(summary, dict):
        packages = summary.get("Packages")
        if isinstance(packages, list):
            for item in packages:
                if not isinstance(item, dict):
                    continue
                has_status = item.get("Status") not in (None, "") or item.get("status") not in (None, "")
                if not has_status or _wb_is_active_resource(item):
                    _take(reset_values, item)
    future = [value for value in reset_values if value > now_ms]
    return min(future) if future else None


def _wb_resource_wrap(platform: str, acc: dict, recs: list,
                      raw_body: dict | None = None) -> dict:
    """把逐条资源记录整理成统一的额度包结构。

    每条仍有余量的资源记录就是一个独立额度包，各自带自己的到期时间，
    这样「最近到期」「当日过期」「额度明细」都能精确到每笔签到奖励。
    """
    now_dt = datetime.now()
    now_ms = int(now_dt.timestamp() * 1000)
    pkgs = []
    monthly_pkgs = []
    credit_items: list[dict] = []
    total_all = 0.0
    rem_all = 0.0
    free_daily_codes = {WB_PACKAGES["free"], WB_PACKAGES["freeMon"], WB_PACKAGES["freeMonIntl"]}
    for r in recs:
        if not isinstance(r, dict) or not _wb_is_active_resource(r):
            continue
        # WorkBuddy 的月度体验包 Capacity* 是包生命周期总量，当前周期实际使用
        # 要看 CycleCapacity*（如 CapacityRemain=500 但 CycleCapacityRemain=48）。
        # 优先用 Precise 字段，避免整型截断导致「已使用/剩余」不准确。
        def _first_num(obj, *keys):
            if not isinstance(obj, dict):
                return None
            for key in keys:
                v = obj.get(key)
                if v in (None, ""):
                    continue
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
            return None

        # WorkBuddy 5.9 按日切片（CapacityType=4）：周期总量/余量读当前日切片，
        # 到期/重置时间也取切片结束时间，而不是整个长周期包的结束时间。
        slice_obj = _wb_current_slice(r)
        size = rem = None
        if slice_obj is not None:
            size = _first_num(slice_obj, "SlicePeriodCapacitySizePrecise", "SlicePeriodCapacitySize")
            rem = _first_num(slice_obj, "SlicePeriodCapacityRemainPrecise", "SlicePeriodCapacityRemain")
        if size is None:
            size = _first_num(r, "CycleCapacitySizePrecise", "CycleCapacitySize",
                              "CycleTotalCapacity", "CapacitySizePrecise", "CapacitySize")
        if size is None:
            size = 0.0
        if rem is None:
            rem = _first_num(r, "CycleCapacityRemainPrecise", "CycleCapacityRemain",
                             "CycleRemainCapacity", "CapacityRemainPrecise", "CapacityRemain")
        if rem is None:
            rem = 0.0
        end_dt = _wb_time_dt(r.get("CycleEndTime"))
        if end_dt is None:
            for key in ("DeductionEndTime", "CycleEndAtMs", "ExpiredTime"):
                v = r.get(key)
                if v in (None, ""):
                    continue
                end_dt = _wb_time_dt(v)
                if end_dt is not None:
                    break
        reset_dt = _wb_time_dt(r.get("CycleResetTime"))
        attrs = {}
        for a in r.get("AccountAttributes") or []:
            if isinstance(a, dict) and a.get("Key"):
                attrs[str(a.get("Key"))] = str(a.get("Value") or "")
        pkg_name = str(r.get("PackageName") or "")
        sub_name = str(r.get("SubProductName") or "")
        reason = attrs.get("grantReason") or ""
        source = attrs.get("grantSource") or ""
        pkg_code = _wb_active_package_code(r)
        monthly = False
        if source == "daily_checkin" or "签到" in reason:
            group, name = "", "每日签到奖励"
        elif "裂变包" in pkg_name or "赠送包" in sub_name or "Bonus Pack" in pkg_name:
            group, name = "", "活动赠送额度"
        elif "体验版" in pkg_name or "Free Plan Subscription" in pkg_name or "免费版" in pkg_name:
            group, name, monthly = "基础体验包", "基础体验包", True
        elif slice_obj is not None and pkg_code in free_daily_codes:
            group, name, monthly = "基础体验包", "基础体验包", True
        elif "订阅" in pkg_name:
            group, name = "", "订阅基础额度"
        else:
            group, name = "", (pkg_name or sub_name or "额度包")
        dt = None
        if slice_obj is not None:
            dt = _wb_time_dt(slice_obj.get("SlicePeriodEndTime"))
        if dt is None:
            # 套餐基础包/免费包展示计费重置时间（CycleResetTime），奖励与加量包仍看实际到期。
            if monthly and reset_dt is not None:
                dt = reset_dt
            else:
                dt = end_dt or (reset_dt if monthly else None)
        if dt is not None and dt < now_dt:
            continue
        p = {"group": group, "name": name, "monthly": monthly,
             "remaining": round(rem, 2),
             "total": round(size, 2) if size > 0 else None}
        if dt is not None:
            p["expiresAtMs"] = int(dt.timestamp() * 1000)
        if reason:
            p["grantReason"] = reason
        if pkg_code:
            p["packageCode"] = pkg_code
            group_key = next((
                kind for kind in WB_CREDIT_GROUP_ORDER
                if pkg_code in _wb_credit_group_codes(kind, platform == "workbuddy_ai")
            ), "")
            if group_key:
                p["groupKey"] = group_key
        # 对齐 Cockpit resourceExpiry：国内版 DeductionEndTime → ExpiredTime → CycleEndTime，
        # 国际版仅取 DeductionEndTime；refreshAt 国内版优先 CycleResetTime，国际版固定 CycleEndTime+1000。
        if platform == "workbuddy_ai":
            resource_end_dt = _wb_time_dt(r.get("DeductionEndTime"))
        else:
            resource_end_dt = None
            for key in ("DeductionEndTime", "ExpiredTime", "CycleEndTime"):
                resource_end_dt = _wb_time_dt(r.get(key))
                if resource_end_dt is not None:
                    break
        expire_ms = (int(resource_end_dt.timestamp() * 1000)
                     if resource_end_dt is not None else None)
        cycle_end_dt = _wb_time_dt(r.get("CycleEndTime"))
        if platform != "workbuddy_ai" and reset_dt is not None:
            refresh_at_ms = int(reset_dt.timestamp() * 1000)
        elif cycle_end_dt is not None:
            refresh_at_ms = int(cycle_end_dt.timestamp() * 1000) + 1000
        else:
            refresh_at_ms = None
        group_key = p.get("groupKey") or ""
        if group_key in ("benefit", "addon") and expire_ms is not None and rem > 0:
            if expire_ms > now_ms and expire_ms - now_ms <= 86_400_000:
                p["expiringSoon"] = True
                p["expiring_soon"] = True
            elif expire_ms > now_ms and expire_ms - now_ms <= 3 * 86_400_000:
                p["expiringSoon"] = True
        credit_items.append({
            "code": pkg_code,
            "name": name or reason or pkg_name or sub_name,
            "total": max(size, 0.0),
            "left": max(rem, 0.0),
            "expire_at_ms": expire_ms,
            "refresh_at_ms": refresh_at_ms,
            "kind": group_key,
        })
        if monthly:
            monthly_pkgs.append(p)
        if rem <= 0:
            continue
        pkgs.append(p)
        rem_all += rem
        # 总额度与明细包保持同一口径：已耗尽（剩余为 0）的包仍进入月度摘要，但不计入总额度/已使用。
        total_all += max(size, 0.0)
    pkgs.sort(key=lambda x: x.get("expiresAtMs") or 9_999_999_999_999)
    data = {
        "packages": pkgs,
        "remainingCredits": round(rem_all, 2),
        "totalCredits": round(total_all, 2) if total_all > 0 else None,
    }
    summary = _wb_resource_summary(raw_body)
    summary_remaining = _wb_summary_credits(summary, "CycleRemainCapacity")
    if summary_remaining is not None:
        data["remainingCredits"] = round(summary_remaining, 2)
    summary_total = _wb_summary_credits(summary, "CycleTotalCapacity")
    if data.get("totalCredits") is None and summary_total is not None:
        data["totalCredits"] = round(summary_total, 2)
    plan_label, plan_style = _wb_plan_info(platform, recs, acc=acc, summary=summary)
    data["plan"] = plan_label
    if plan_style:
        data["plan_style"] = plan_style
    credit_meta = _wb_credit_groups_payload(platform, credit_items, now_ms)
    if (platform == "workbuddy_ai"
            and not any(group.get("kind") == "planBase" for group in credit_meta["groups"])):
        base_group = _wb_summary_plan_base_group(platform, summary, now_ms)
        if base_group is not None:
            credit_meta["groups"].insert(0, base_group)
            # 明细缺少基础套餐时，总额度需与剩余额度同口径补上摘要里的基础包，
            # 否则会出现「剩余额度 > 总额度」。
            if summary_total is not None:
                data["totalCredits"] = round(summary_total, 2)
            else:
                base_total = float(base_group.get("total") or 0)
                if base_total > 0:
                    data["totalCredits"] = round(
                        float(data.get("totalCredits") or 0) + base_total, 2)
    data["credit_groups"] = credit_meta["groups"]
    data["expiring_soon"] = credit_meta["expiring_soon"]
    data["expiring_packages"] = credit_meta["expiring_packages"]
    if credit_meta.get("nextExpiryAtMs"):
        data["nextExpiryAtMs"] = credit_meta["nextExpiryAtMs"]
    live_expiries = [
        int(p["expiresAtMs"]) for p in pkgs
        if p.get("expiresAtMs") and int(p["expiresAtMs"]) > now_ms
        and float(p.get("remaining") or 0) > 0
    ]
    if live_expiries:
        data["earliestExpiryAtMs"] = min(live_expiries)
    if platform == "workbuddy_ai":
        daily_reset = _wb_ai_daily_reset_ms(recs, now_ms, summary=summary)
        if daily_reset:
            data["dailyResetAtMs"] = daily_reset
    msum = _monthly_summary(monthly_pkgs)
    if msum:
        data["monthly"] = msum
    return {
        "platform": platform, "accountId": acc.get("id"),
        "quota": {
            "data": data,
            "status": "available",
            "updatedAt": int(time.time()),
        },
    }


def wb_resource_quotas(platform: str) -> dict:
    """批量拉取 WorkBuddy 系平台各账号的精确额度摘要，返回 {account_id: summary}。"""
    from concurrent.futures import ThreadPoolExecutor
    from . import wb
    accs = wb.read_accounts(platform, force=True)
    out: dict[str, dict] = {}

    def work(acc):
        try:
            recs, body, err = _wb_resource_fetch_raw(platform, acc)
            if recs is None:
                return acc.get("id"), wb_failure_summary(acc, err), err
            try:
                wb.refresh_account_context(platform, acc, body)
            except Exception:
                pass
            return acc.get("id"), summarize_quota(
                platform, _wb_resource_wrap(platform, acc, recs, raw_body=body)), None
        except Exception as exc:  # 单个账号异常不影响其它账号返回
            try:
                sq = wb_failure_summary(acc, str(exc))
            except Exception:
                sq = {"status": "error", "error": str(exc)[:300]}
            return acc.get("id"), sq, str(exc)

    if not accs:
        return out
    with ThreadPoolExecutor(max_workers=min(8, len(accs))) as ex:
        for aid, sq, _err in ex.map(work, accs):
            if aid and sq:
                out[str(aid)] = sq
    return out


def wb_resource_quota(platform: str, account_id: str, acc: dict | None = None) -> dict:
    """刷新单个 WorkBuddy 系账号的精确额度摘要；调用方已有账号对象时可传入避免重复读文件。"""
    from . import wb
    if acc is None:
        acc = wb.find_account(platform, account_id, force=True)
    if not acc:
        return {"error": "未找到该账号的本地登录凭据，请确认已在客户端登录"}
    recs, body, err = _wb_resource_fetch_raw(platform, acc)
    if recs is None:
        summ = wb_failure_summary(acc, err)
        summ["error"] = f"额度查询失败：{err}"
        return summ
    try:
        wb.refresh_account_context(platform, acc, body)
    except Exception:
        pass
    return summarize_quota(platform, _wb_resource_wrap(platform, acc, recs, raw_body=body))


def summarize_quota(platform: str, raw: dict) -> dict:
    """把各平台五花八门的额度结构压成一份通用摘要。

    兼容两种入参：CLI `account quota` 返回的 {"quota": {...}}，
    以及 `account list` 缓存里的 quota 对象本身（含 data/status/updatedAt）。
    """
    raw = raw or {}
    q = raw.get("quota")
    if not isinstance(q, dict):
        q = raw if any(k in raw for k in ("data", "status", "updatedAt")) else {}
    d = q.get("data") or {}
    err = q.get("error") or raw.get("error") or ""
    status = q.get("status") or ("error" if err else "unknown")
    if err and status not in ("invalid", "error", "failed"):
        status = "error"
    if err and status != "invalid" and is_auth_error(str(err)):
        status = "invalid"
    out = {"status": status, "updated_at": q.get("updatedAt"), "raw": d}
    if err:
        out["error"] = str(err)[:300]
    if isinstance(d, dict):
        rem = d.get("remainingCredits")
        pkgs = d.get("packages") or []
        if rem is None and pkgs:
            try:
                rem = round(sum(float(p.get("remaining") or 0) for p in pkgs), 2)
            except (TypeError, ValueError):
                rem = None
        if rem is None and d.get("remaining") is not None:
            rem = _num_or_none(d.get("remaining"))
        out["remaining"] = rem
        total = d.get("totalCredits")
        has_total = total is not None
        if total is not None:
            try:
                total = float(total)
            except (TypeError, ValueError):
                total = 0.0
                has_total = False
        else:
            total = 0.0
            for p in pkgs:
                if isinstance(p, dict) and p.get("total") is not None:
                    has_total = True
                try:
                    total += float(p.get("total") or 0)
                except (TypeError, ValueError):
                    pass
        # 明确返回 0 的套餐（如 0 Credits/月的体验版）保留 0，不要当成缺失
        out["total"] = round(total, 2) if has_total else None
        out["packages"] = len(pkgs)
        monthly = d.get("monthly") if isinstance(d.get("monthly"), dict) else None
        if not monthly:
            mp = [p for p in pkgs if isinstance(p, dict) and (p.get("monthly") or "每月" in str(p.get("name") or "") or "每月" in str(p.get("group") or ""))]
            monthly = _monthly_summary(mp) if mp else None
        if monthly:
            out["monthly"] = monthly
        for key in ("expiring_soon", "expiring_packages", "credit_groups",
                    "plan_style", "dailyResetAtMs"):
            if key in d:
                out[key] = d.get(key)
        exp = d.get("earliestExpiryAtMs")
        if exp:
            out["next_expiry"] = _ms_to_date(exp)
        else:
            now_dt = datetime.now()
            live_dts, all_dts = [], []
            for p in pkgs:
                dt = _pkg_expire_dt(p)
                if not dt:
                    continue
                all_dts.append(dt)
                try:
                    if dt > now_dt and float(p.get("remaining") or 0) > 0:
                        live_dts.append(dt)
                except (TypeError, ValueError):
                    continue
            chosen = min(live_dts) if live_dts else None
            if chosen is None and all_dts:
                # 没有余额的周期包/体验包没有正余额时，仍展示其到期/重置日期，避免显示成“无固定到期时间”
                future_all = [dt for dt in all_dts if dt > now_dt]
                chosen = min(future_all) if future_all else None
            out["next_expiry"] = chosen.strftime("%Y-%m-%d %H:%M") if chosen else ""
        if d.get("nextExpiryAtMs"):
            out["next_expiry_at"] = _ms_to_date(d.get("nextExpiryAtMs"))
        if d.get("dailyResetAtMs"):
            out["reset_at"] = _ms_to_date(d.get("dailyResetAtMs"))
        rst = d.get("planResetAt") or d.get("nextResetAtMs")
        if isinstance(rst, (int, float)) and rst > 1e12:
            out["reset_at"] = _ms_to_date(rst)
        elif isinstance(rst, (int, float)) and rst > 1e9:
            out["reset_at"] = datetime.fromtimestamp(rst).strftime("%Y-%m-%d %H:%M")
        elif d.get("resetDate"):
            out["reset_at"] = str(d["resetDate"])[:16].replace("T", " ")
        # 月度基础包的重置时间往往比 resetDate（仅日期）更精确，优先使用带时间的值。
        monthly_reset = ""
        if monthly:
            monthly_reset = str(monthly.get("reset_at") or monthly.get("expire_at") or "").strip()
        if monthly_reset and (
                not out.get("reset_at") or len(monthly_reset) > len(str(out.get("reset_at") or ""))):
            out["reset_at"] = monthly_reset[:16].replace("T", " ")
    return out


# ---------- 签到证据（只读） ----------

def _readonly(path: str) -> sqlite3.Connection | None:
    if not os.path.exists(path):
        return None
    try:
        from . import ospaths
        conn = ospaths.sqlite_connect_ro(path, timeout=3, rows=True)
        return conn
    except sqlite3.Error:
        return None


def _evidence_stat_sig(path: str):
    sig = []
    for p in (path, path + "-wal", path + "-shm"):
        try:
            st = os.stat(p)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def checkin_evidence(days: int = 2) -> dict:
    """返回 {scope: {account_id: {...}}}，取最近一次签到结果。

    status: success / already_checked / failed
    按数据库文件（含 WAL）的 mtime/size 缓存解析结果，避免每次概览都重复打开解析。
    """
    path = os.path.join(DATA_DIR, "checkin_history.sqlite")
    sig = _evidence_stat_sig(path)
    if sig[0] is None:
        with _EVIDENCE_LOCK:
            _EVIDENCE_CACHE.pop(days, None)
        return {}
    with _EVIDENCE_LOCK:
        hit = _EVIDENCE_CACHE.get(days)
        if hit and hit[0] == sig:
            return hit[1]
    conn = _readonly(path)
    if not conn:
        return {}
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    try:
        rows = conn.execute(
            "SELECT scope, timestamp, payload FROM history ORDER BY timestamp DESC LIMIT 200"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    with _EVIDENCE_LOCK:
        if len(_EVIDENCE_CACHE) > 8:
            _EVIDENCE_CACHE.clear()

    out: dict[str, dict] = {}
    for r in rows:
        try:
            payload = json.loads(r["payload"])
        except Exception:
            continue
        day = str(payload.get("date") or "")[:10]
        if day < cutoff:
            continue
        scope = r["scope"]
        bucket = out.get(scope)
        if bucket is None:
            bucket = out[scope] = {"date": day, "accounts": {}, "log": {
                k: payload.get(k) for k in ("timestamp", "totalAccounts", "successCount",
                                            "alreadyCheckedCount", "failedCount", "status")
            }}
        elif day != bucket["date"]:
            continue  # 只取最近那一天的记录
        for det in payload.get("details") or []:
            if not isinstance(det, dict):
                continue
            aid = det.get("accountId")
            if not aid:
                continue
            prev = bucket["accounts"].get(aid)
            if prev and prev.get("status") == "success":
                continue
            bucket["accounts"][aid] = {
                "status": det.get("status"),
                "credit": det.get("credit"),
                "message": det.get("message"),
                "at": det.get("time"),
                "day": day,
                "name": str(det.get("email") or det.get("name") or ""),
            }
    with _EVIDENCE_LOCK:
        _EVIDENCE_CACHE[days] = (sig, out)
    return out


def account_checkin_history(platform: str, account_id: str, limit: int = 40,
                            match_names: list[str] | None = None,
                            extra_ids: list[str] | None = None) -> list[dict]:
    """某个账号在 Cockpit 签到历史库里的历史记录（跨天），按日期倒序去重。

    除 account_id 外，也允许按账号显示名（Cockpit detail 的 email 字段）或
    关联的 cockpit_id 匹配，兼容本地账号 ID 与 Cockpit 账号 ID 不一致的情况。
    """
    scope = PLATFORM_SCOPE.get(platform)
    if not scope or not account_id:
        return []
    wanted_ids = {str(account_id or "")} | {str(x) for x in (extra_ids or []) if x}
    wanted_names = {str(x) for x in (match_names or []) if x}
    conn = _readonly(os.path.join(DATA_DIR, "checkin_history.sqlite"))
    if not conn:
        return []
    try:
        rows = conn.execute(
            "SELECT timestamp, payload FROM history WHERE scope=? ORDER BY timestamp DESC LIMIT 400",
            (scope,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    by_day: dict[str, dict] = {}
    for r in rows:
        try:
            payload = json.loads(r["payload"])
        except Exception:
            continue
        day = str(payload.get("date") or "")[:10]
        if not day:
            continue
        for det in payload.get("details") or []:
            if not isinstance(det, dict):
                continue
            aid = str(det.get("accountId") or "")
            nm = str(det.get("email") or det.get("name") or "")
            if aid not in wanted_ids and not (nm and nm in wanted_names):
                continue
            rec = {
                "date": day,
                "status": det.get("status") or "pending",
                "credit": det.get("credit"),
                "message": det.get("message") or "",
                "at": det.get("time") or "",
                "source": "cockpit",
            }
            prev = by_day.get(day)
            if prev is None or (prev.get("status") not in ("success", "already_checked") and rec["status"] in ("success", "already_checked")):
                by_day[day] = rec
    out = sorted(by_day.values(), key=lambda x: (x["date"], x.get("at") or ""), reverse=True)
    return out[:limit]


def scope_for(platform: str) -> str | None:
    return PLATFORM_SCOPE.get(platform)


_HEALTH_CACHE: tuple[float, dict] | None = None


def health() -> dict:
    global _HEALTH_CACHE
    now = time.time()
    if _HEALTH_CACHE and now - _HEALTH_CACHE[0] < 60:
        return dict(_HEALTH_CACHE[1])
    cli = resolve_cli()
    info = {"cli": cli, "platforms": 0, "checkin_db": os.path.exists(os.path.join(DATA_DIR, "checkin_history.sqlite"))}
    if cli:
        info["platforms"] = len(platforms())
    _HEALTH_CACHE = (now, info)
    return dict(info)
