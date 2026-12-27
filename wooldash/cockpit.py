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


def resolve_cli() -> str | None:
    for cand in (os.environ.get("COCKPIT_CLI"), BUNDLED, shutil.which("cockpit-cli"), shutil.which("cockpit-cli-bundled")):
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


def _wb_resource_fetch(platform: str, acc: dict):
    """拉取单个 WorkBuddy 系账号的官方资源明细记录。"""
    from . import wb
    code, body = wb._post(acc, platform, "/v2/billing/meter/get-user-resource", timeout=25)
    if not isinstance(body, dict):
        return None, f"http={code} 返回格式异常"
    if code != 200 or wb._api_code(body) != 0:
        msg = body.get("message") or body.get("error_msg") or ""
        return None, f"http={code} {msg}".strip()
    data = body.get("data") or {}
    if not isinstance(data, dict):
        return None, "返回数据格式异常"
    resp = data.get("Response")
    d = resp.get("Data") if isinstance(resp, dict) else None
    recs = d.get("Accounts") if isinstance(d, dict) else None
    if not isinstance(recs, list):
        return None, "返回数据缺少资源明细"
    return recs, None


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
WB_PLAN_LABELS = {
    "proMon": "专业版",
    "proYear": "专业版",
    "proMonPlus": "专业版",
    "youth": "青春版",
    "advanced": "高级版",
    "flagship": "旗舰版",
}
WB_ENTERPRISE_ACCOUNT_TYPES = {"ultimate", "exclusive", "premise", "enterprise", "team"}


def _wb_active_package_code(rec: dict) -> str:
    """对齐 Cockpit isActiveResource/active_package： Status 0(有效)/3(用尽) 或 Unlimited 视为有效包。"""
    raw_code = rec.get("PackageCode")
    has_pkg_code = isinstance(raw_code, str) and bool(raw_code.strip())
    code = str(raw_code or "").strip()
    if not code:
        for k in ("commodity_code", "commodityCode", "package_code", "packageCode"):
            v = rec.get(k)
            if isinstance(v, str) and v.strip():
                code = v.strip()
                break
    if not code:
        return ""
    if not has_pkg_code:
        # 紧凑 credit 记录没有 Status，前端/Cockpit 均按有效资源处理。
        return code
    unlimited = rec.get("Unlimited") is True or rec.get("unlimited") is True
    status = rec.get("Status", rec.get("status"))
    try:
        status_n = float(str(status).strip()) if status not in (None, "") else None
    except (TypeError, ValueError):
        status_n = None
    if unlimited or status_n in (0.0, 3.0):
        return code
    return ""


def _wb_plan_from_resources(platform: str, recs: list, acc: dict | None = None) -> str:
    """从官方套餐代码判断 WorkBuddy / CodeBuddy 会员标识（未订阅显示「免费版」）。"""
    account = acc if isinstance(acc, dict) else {}
    profile_type = str(account.get("profile_type") or "").strip().lower()
    if profile_type in WB_ENTERPRISE_ACCOUNT_TYPES:
        return "企业版"
    label = ""
    for r in recs or []:
        if not isinstance(r, dict):
            continue
        label = label or "免费版"
        code = _wb_active_package_code(r)
        if not code:
            continue
        if code in WB_PRO_CODES:
            key = WB_PRO_KEY_BY_CODE.get(code, "")
            return WB_PLAN_LABELS.get(key, "专业版")
        if code == WB_PACKAGES["gift"]:
            label = "体验版"
        elif code == WB_PACKAGES["buddyOneVip"]:
            return "VIP"
        elif code == WB_PACKAGES["enterprise"]:
            return "企业版"
    if label:
        return label
    raw = str(account.get("payment_type") or account.get("plan_type") or "").strip().upper()
    if raw and raw != "UNKNOWN":
        for key, text in (("ENTERPRISE", "企业版"), ("TRIAL", "体验版"), ("PRO", "专业版"), ("FREE", "免费版")):
            if key in raw:
                return text
        return raw
    return ""


def _wb_resource_wrap(platform: str, acc: dict, recs: list) -> dict:
    """把逐条资源记录整理成统一的额度包结构。

    每条仍有余量的资源记录就是一个独立额度包，各自带自己的到期时间，
    这样「最近到期」「当日过期」「额度明细」都能精确到每笔签到奖励。
    """
    now_dt = datetime.now()
    pkgs = []
    monthly_pkgs = []
    total_all = 0.0
    rem_all = 0.0
    for r in recs:
        if not isinstance(r, dict):
            continue
        # WorkBuddy 的月度体验包 Capacity* 是包生命周期总量，当前周期实际使用
        # 要看 CycleCapacity*（如 CapacityRemain=500 但 CycleCapacityRemain=48）。
        # 优先用 Precise 字段，避免整型截断导致「已使用/剩余」不准确。
        def _first_num(*keys):
            for key in keys:
                v = r.get(key)
                if v in (None, ""):
                    continue
                try:
                    return float(v)
                except (TypeError, ValueError):
                    continue
            return None

        size = _first_num("CycleCapacitySizePrecise", "CycleCapacitySize",
                          "CapacitySizePrecise", "CapacitySize")
        if size is None:
            size = 0.0
        rem = _first_num("CycleCapacityRemainPrecise", "CycleCapacityRemain",
                         "CapacityRemainPrecise", "CapacityRemain")
        if rem is None:
            rem = 0.0
        dt = _parse_dt_str(r.get("CycleEndTime"))
        if dt is None:
            for key in ("DeductionEndTime", "CycleEndAtMs", "ExpiredTime"):
                v = r.get(key)
                if v in (None, ""):
                    continue
                try:
                    f = float(v)
                    if f > 1e12:
                        f /= 1000.0
                    dt = datetime.fromtimestamp(f)
                    break
                except (TypeError, ValueError, OSError):
                    dt = _parse_dt_str(v)
                    if dt:
                        break
        if dt is not None and dt < now_dt:
            continue
        attrs = {}
        for a in r.get("AccountAttributes") or []:
            if isinstance(a, dict) and a.get("Key"):
                attrs[str(a.get("Key"))] = str(a.get("Value") or "")
        pkg_name = str(r.get("PackageName") or "")
        sub_name = str(r.get("SubProductName") or "")
        reason = attrs.get("grantReason") or ""
        source = attrs.get("grantSource") or ""
        monthly = False
        if source == "daily_checkin" or "签到" in reason:
            group, name = "", "每日签到奖励"
        elif "裂变包" in pkg_name or "赠送包" in sub_name or "Bonus Pack" in pkg_name:
            group, name = "", "活动赠送额度"
        elif "体验版" in pkg_name or "Free Plan Subscription" in pkg_name or "免费版" in pkg_name:
            group, name, monthly = "基础体验包", "基础体验包", True
        elif "订阅" in pkg_name:
            group, name = "", "订阅基础额度"
        else:
            group, name = "", (pkg_name or sub_name or "额度包")
        p = {"group": group, "name": name, "monthly": monthly,
             "remaining": round(rem, 2),
             "total": round(size, 2) if size > 0 else None}
        if dt is not None:
            p["expiresAtMs"] = int(dt.timestamp() * 1000)
        if reason:
            p["grantReason"] = reason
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
        "plan": _wb_plan_from_resources(platform, recs, acc),
    }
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
        recs, err = _wb_resource_fetch(platform, acc)
        if recs is None:
            return acc.get("id"), wb_failure_summary(acc, err), err
        return acc.get("id"), summarize_quota(platform, _wb_resource_wrap(platform, acc, recs)), None

    if not accs:
        return out
    with ThreadPoolExecutor(max_workers=min(8, len(accs))) as ex:
        for aid, sq, _err in ex.map(work, accs):
            if aid and sq:
                out[str(aid)] = sq
    return out


def wb_resource_quota(platform: str, account_id: str) -> dict:
    """刷新单个 WorkBuddy 系账号的精确额度摘要。"""
    from . import wb
    acc = wb.find_account(platform, account_id, force=True)
    if not acc:
        return {"error": "未找到该账号的本地登录凭据，请确认已在客户端登录"}
    recs, err = _wb_resource_fetch(platform, acc)
    if recs is None:
        summ = wb_failure_summary(acc, err)
        summ["error"] = f"额度查询失败：{err}"
        return summ
    return summarize_quota(platform, _wb_resource_wrap(platform, acc, recs))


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
        # 明确返回 0 的套餐（如华为云码道体验版 0 Credits/月）保留 0，不要当成缺失
        out["total"] = round(total, 2) if has_total else None
        out["packages"] = len(pkgs)
        monthly = d.get("monthly") if isinstance(d.get("monthly"), dict) else None
        if not monthly:
            mp = [p for p in pkgs if isinstance(p, dict) and (p.get("monthly") or "每月" in str(p.get("name") or "") or "每月" in str(p.get("group") or ""))]
            monthly = _monthly_summary(mp) if mp else None
        if monthly:
            out["monthly"] = monthly
        exp = d.get("nextExpiryAtMs")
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
        rst = d.get("planResetAt") or d.get("nextResetAtMs")
        if isinstance(rst, (int, float)) and rst > 1e12:
            out["reset_at"] = _ms_to_date(rst)
        elif isinstance(rst, (int, float)) and rst > 1e9:
            out["reset_at"] = datetime.fromtimestamp(rst).strftime("%Y-%m-%d %H:%M")
        elif d.get("resetDate"):
            out["reset_at"] = str(d["resetDate"])[:16].replace("T", " ")
    return out


# ---------- 签到证据（只读） ----------

def _readonly(path: str) -> sqlite3.Connection | None:
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def checkin_evidence(days: int = 2) -> dict:
    """返回 {scope: {account_id: {...}}}，取最近一次签到结果。

    status: success / already_checked / failed
    """
    conn = _readonly(os.path.join(DATA_DIR, "checkin_history.sqlite"))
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
