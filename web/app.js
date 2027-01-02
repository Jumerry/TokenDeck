let VIEW = "dash";
let SESS = null;              // /api/sessions 返回
let SESS_PLAT = "workbuddy";
let SESS_STATUS = "all";
let SESS_SEARCH = "";
let SESS_SORT = "recent";
let SESS_COLLAPSED = new Set();
let WB_PAGE_TAB = "accounts";
let SESS_SEARCH_TIMER = null;
let SESS_DETAIL = null;       // 当前查看的会话
let SESS_REBIND = null;       // { platform, cwd }
let SESS_DELETE = null;       // 待确认删除：{ mode, platform, id?, cwd?, title?, count? }
let ACCOUNT_SYNC = null;      // { source, preview, loading, syncing }
let FOCUS = "all";
let OV = null, ACC = null, TASKS = null, APPS = null;
let IMPORT_STATE = null; // { platform, items, selected:Set }
let JSON_IMPORT_STATE = null; // { platform }
let EXPORT_STATE = null; // { platform, res, doc }
let LOGIN = { id: null, url: null, timer: null, closeTimer: null, gen: 0, mode: "add", oauth: false, reauth: null };
const OAUTH_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"];
const TRAE_PLATFORMS = ["trae_cn"];
const TOKEN_PLATFORMS = [...OAUTH_PLATFORMS, ...TRAE_PLATFORMS, "minimaxcode"];
const TRAE_CN_PLATFORMS = ["trae_cn"];
const isTraePlatform = (pid) => TRAE_PLATFORMS.includes(pid);
const isTraeCnPlatform = (pid) => TRAE_CN_PLATFORMS.includes(pid);
// 支持从本工具直接写入本机客户端登录态并切换的桌面端平台
const SWITCH_PLATFORMS = ["workbuddy", "workbuddy_ai", "minimaxcode", "codebuddy_cn", "codebuddy", "trae_cn"];
// WorkBuddy 系列（含 WorkBuddy Code 国内 / 国际版）切号时迁移本地会话
const SESSION_SYNC_SWITCH_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"];
const WB_PROBE_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"];
const INSTANCE_PLATFORMS = ["workbuddy", "codebuddy_cn", "codebuddy", ...TRAE_PLATFORMS, "minimaxcode"];
// 可直接读取官方客户端本地登录文件的平台；其它平台的“本机账号导入”走 Cockpit 备份数据。
const LOCAL_IMPORT_PLATFORMS = [...OAUTH_PLATFORMS, ...TRAE_PLATFORMS, "minimaxcode", "xiaohuanxiong", "doubao"];
const COCKPIT_IMPORT_PLATFORMS = [...TRAE_PLATFORMS, "minimaxcode", ...OAUTH_PLATFORMS];
function defaultImportSource(pid) {
  return LOCAL_IMPORT_PLATFORMS.includes(pid) ? "local" : "cockpit";
}
let ADD_MODAL = { pid: "trae_cn" };
let TASKS_FILTER = "all";
let ACC_SEARCH = "";
let SCH_EDIT = { id: null };

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const STATE_LABEL = { todo: "待领", claimed: "已领", no_account: "无号", gap: "缺口", owned: "已有号" };

function toast(msg, ms = 2400) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove("show"), ms);
}

let sessionRefresh = null;
let sessionRevision = 0;

function refreshLocalSession() {
  if (!sessionRefresh) {
    sessionRefresh = fetch("/", { cache: "no-store" }).then((response) => {
      if (!response.ok) throw new Error("本地服务暂未就绪，请稍后重试");
      sessionRevision += 1;
    }).finally(() => { sessionRefresh = null; });
  }
  return sessionRefresh;
}

async function api(path, body, method) {
  const revision = sessionRevision;
  const opt = { method: method || (body ? "POST" : "GET") };
  if (body) { opt.headers = { "Content-Type": "application/json" }; opt.body = JSON.stringify(body); }
  let r;
  try {
    r = await fetch(path, opt);
  } catch (_) {
    // 本地后端守护进程可能正在重启，稍等后重试一次
    await new Promise((res) => setTimeout(res, 1500));
    try { r = await fetch(path, opt); }
    catch (_) { throw new Error("本地服务暂未就绪，请稍后重试"); }
  }
  let j = await r.json().catch(() => ({}));
  if (r.status === 403 && j.code === "session_required") {
    // 后端在执行操作前拒绝了旧会话，取得新 Cookie 后可安全重试一次。
    if (revision === sessionRevision) await refreshLocalSession();
    r = await fetch(path, opt);
    j = await r.json().catch(() => ({}));
  }
  if (!r.ok) throw new Error(j.error || `请求失败 (${r.status})`);
  return j;
}

function traeStatusSummary(results) {
  const vals = Object.values(results || {});
  if (!vals.length) return "还没有可查询的账号";
  const checked = vals.filter((x) => x.ok && x.checked_in).length;
  const unsigned = vals.filter((x) => x.ok && !x.checked_in).length;
  const auth = vals.filter((x) => !x.ok && x.auth).length;
  const failed = vals.length - checked - unsigned - auth;
  const parts = [`${checked} 个已签到`];
  if (unsigned) parts.push(`${unsigned} 个未签到`);
  if (auth) parts.push(`${auth} 个需重新登录`);
  if (failed > 0) parts.push(`${failed} 个刷新失败`);
  return `状态已刷新：${parts.join("，")}`;
}

function fmtMinute(m) {
  if (m == null) return "—";
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

/* ---------------- 看板 ---------------- */
const LINK_FAMILY_META = {
  trae_cn: { icon: "trae_cn", mono: "T", color: "#2f6bf0" },
  workbuddy: { icon: "cbwb", mono: "WB", color: "#0d9488" },
  minimaxcode: { icon: "minimaxcode", mono: "MM", color: "#db2777" },
  xiaohuanxiong: { icon: "xiaohuanxiong", mono: "浣", color: "#f26b1d" },
  doubao: { icon: "doubao", mono: "豆", color: "#3a7afe" },
};
const LINK_FAMILIES = [
  { id: "trae_cn", label: "TRAE 国内版", platforms: ["trae_cn"] },
  { id: "workbuddy", label: "WorkBuddy 系列", platforms: ["workbuddy", "codebuddy_cn", "codebuddy", "workbuddy_ai"] },
  { id: "minimaxcode", label: "MiniMax Code", platforms: ["minimaxcode"] },
  { id: "xiaohuanxiong", label: "商汤小浣熊", platforms: ["xiaohuanxiong"] },
  { id: "doubao", label: "豆包", platforms: ["doubao"] },
];
function inferCardLink(it) {
  if (it.link) return it.link;
  const plats = it.platforms || [];
  if (!plats.length) return null;
  for (const fam of LINK_FAMILIES) {
    const matched = plats.filter((p) => fam.platforms.includes(p.id)).map((p) => p.id);
    if (!matched.length) continue;
    const total = plats.filter((p) => matched.includes(p.id)).reduce((s, p) => s + Number(p.accounts || 0), 0);
    const primary = plats.find((p) => matched.includes(p.id) && Number(p.accounts || 0) > 0)?.id || matched[0];
    const names = Array.from(new Set((it.accounts || []).map((a) => a.name).filter(Boolean)));
    return {
      family: fam.id, family_label: fam.label, short: fam.label, platforms: matched, platform: primary,
      accounts: total, has_account: total > 0, account_names: names,
      checkin: { done: 0, failed: 0, total }, claimed: it.state === "claimed", claimed_by: it.claimed_by || "",
    };
  }
  return null;
}
const cardTpl = (it) => {
  const val = it.cny ? `¥${Math.round(it.cny * 10) / 10}` : "—";
  const tags = [`<span class="tag ${it.state}">${STATE_LABEL[it.state] || it.state}</span>`];
  if (it.subcategory === "newcomer") tags.push(`<span class="tag no_account">新人</span>`);
  if (it.subcategory === "limited") tags.push(`<span class="tag todo">限时</span>`);
  const accts = it.accounts.map((a) => `${esc(a.name)}${a.remaining != null ? `（余 ${Math.round(a.remaining)}）` : ""}`).join("、");
  const detail = it.cockpit_detail?.length
    ? `<div class="tiny">签到记录：${it.cockpit_detail.map((d) => `${esc(d.account)} ${d.status === "success" ? `成功${d.credit != null ? ` +${d.credit}` : ""}` : d.status === "already_checked" ? "今日已签" : d.status === "inactive" ? "不可签到" : d.status === "failed" || d.status === "error" ? "失败" : d.status}`).join("；")}</div>` : "";
  const claimBtn = ["daily", "weekly", "monthly"].includes(it.category)
    ? `<label class="check"><input type="checkbox" data-id="${it.id}" data-period="${it.period}" ${it.claimed_by === "manual" ? "checked" : ""}> 标记已领</label>` : "";
  const cardLink = inferCardLink(it);
  const linkHtml = cardLink ? (() => {
    const link = cardLink;
    const fam = LINK_FAMILY_META[link.family] || { icon: link.family, mono: link.short || "P", color: "#64748b" };
    const names = (link.account_names || []).map((n) => esc(n)).join("、");
    const daily = it.category === "daily";
    const ck = link.checkin || {};
    const done = Number(ck.done || 0), total = Number(ck.total || 0);
    const frac = total && done > 0 ? ` ${done}/${total}` : "";
    let statusCls = "", statusTxt = "";
    if (it.state === "claimed") {
      statusCls = "ok";
      const by = it.claimed_by === "manual" ? "已标记领取" : (daily ? "今日已签到" : "已领取");
      statusTxt = `✓ ${by}${daily ? frac : ""}`;
    } else if (daily) {
      statusCls = "todo";
      statusTxt = link.has_account ? `今日待签到${total ? ` ${done}/${total}` : ""}` : "暂无账号";
    } else if (it.category === "weekly" || it.category === "monthly") {
      statusCls = "todo";
      statusTxt = "尚未标记领取";
    } else if (it.state === "owned") {
      statusCls = "ok";
      statusTxt = "✓ 已有账号";
    } else {
      statusCls = "muted";
      statusTxt = "暂无账号";
    }
    let action = `<button class="card-link-btn" type="button" data-dash-act="accounts" data-pid="${esc(link.platform)}">查看账号</button>`;
    if (daily) {
      action = link.has_account
        ? `<button class="card-link-btn ${it.state === "claimed" ? "done" : "primary"}" type="button" data-dash-act="checkin" data-pid="${esc(link.platform)}">${it.state === "claimed" ? "查看签到" : "去签到"}</button>` + action
        : `<button class="card-link-btn primary" type="button" data-dash-act="add" data-pid="${esc(link.platform)}">添加账号</button>`;
    }
    return `<div class="card-link">
      <div class="card-link-head">
        <span class="card-link-pf">${logoHtml(fam.icon, fam.mono, fam.color, "card-link-ico")}<b>${esc(link.family_label)}</b></span>
        <span class="card-link-status ${statusCls}">${esc(statusTxt)}</span>
      </div>
      ${names ? `<div class="tiny card-link-names">账号：${esc(names)}</div>` : ""}
      <div class="card-link-actions">${action}</div>
    </div>`;
  })() : "";
  const unlinkedHtml = !cardLink && it.platforms.length
    ? `<div class="card-unlinked">对应平台：${(() => {
        const has = it.platforms.filter((p) => p.accounts > 0);
        return has.length ? has.map((p) => `${esc(p.label)}×${p.accounts}`).join(" ") : it.platforms.map((p) => esc(p.label)).join(" / ");
      })()} · <span>未接入本工具</span></div>`
    : "";
  return `<div class="card ${it.state}">
    <div class="row"><h3>${esc(it.title)}</h3></div>
    <div class="row"><span>${tags.join("")}</span><span class="val">${val}</span></div>
    <div class="meta">${esc((it.value_text || "").slice(0, 64))}</div>
    <div class="tiny">门槛：${esc(it.threshold || "—")}${it.validity ? ` · ${esc(it.validity)}` : ""}</div>
    ${unlinkedHtml}
    ${!cardLink && accts ? `<div class="tiny">账号：${esc(accts)}</div>` : ""}
    ${linkHtml}
    ${detail}
    <div class="links"><a class="go" href="${esc(it.link)}" target="_blank" rel="noopener">去领取 ↗</a>${claimBtn}</div>
  </div>`;
};

function dashLinkedFallback(ov) {
  const groups = Object.fromEntries((ov.accounts || []).map((g) => [g.platform, g]));
  const fams = [
    { id: "trae_cn", label: "TRAE 国内版", platforms: ["trae_cn"] },
    { id: "workbuddy", label: "WorkBuddy 系列", platforms: ["workbuddy", "codebuddy_cn", "codebuddy", "workbuddy_ai"] },
    { id: "minimaxcode", label: "MiniMax Code", platforms: ["minimaxcode"] },
    { id: "xiaohuanxiong", label: "商汤小浣熊", platforms: ["xiaohuanxiong"] },
    { id: "doubao", label: "豆包", platforms: ["doubao"] },
  ];
  return fams.map((f) => {
    const members = [];
    let rows = [];
    for (const p of f.platforms) {
      const g = groups[p];
      members.push({ id: p, label: g?.label || FAMILY_TAB_LABEL[p] || p, count: g?.count || 0 });
      rows = rows.concat((g?.accounts || []).map((a) => ({ ...a, _pid: p })));
    }
    let ok = 0, failed = 0, inactive = 0, invalid = 0, expiring = 0;
    let rem = 0, total = 0, hasRem = false, hasTot = false, next = "";
    for (const a of rows) {
      const ck = a.checkin || {};
      if (["success", "already_checked"].includes(ck.status)) ok += 1;
      else if (["failed", "error"].includes(ck.status)) failed += 1;
      else if (ck.status === "inactive") inactive += 1;
      if (a.status === "invalid" || a.quota_status === "invalid" || ck.status === "invalid") invalid += 1;
      if (a.remaining != null) { rem += Number(a.remaining) || 0; hasRem = true; }
      if (a.total != null) { total += Number(a.total) || 0; hasTot = true; }
      if (a.next_expiry) {
        if (!next || String(a.next_expiry) < String(next)) next = a.next_expiry;
        const d = daysUntil(a.next_expiry);
        if (d != null && d <= 3) expiring += 1;
      }
    }
    const primary = (members.find((m) => m.count > 0) || members[0] || {}).id || f.platforms[0];
    return {
      id: f.id, label: f.label, short: f.label, platforms: members, primary_platform: primary,
      accounts: rows.length, has_accounts: rows.length > 0,
      checkin: { total: rows.length, ok, failed, inactive, pending: Math.max(0, rows.length - ok - failed - inactive) },
      quota: { remaining: hasRem ? rem : null, total: hasTot ? total : null },
      invalid, expiring, next_expiry: next,
    };
  });
}

function dashQuotaShort(v) {
  const n = Number(v);
  if (!isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs >= 10000) return `${(n / 10000).toFixed(1)}万`;
  if (abs >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(Math.round(n));
}

function renderDashLinkedPlatforms(ov) {
  const el = $("#dash-platforms");
  if (!el) return;
  const linked = Array.isArray(ov.linked_platforms) && ov.linked_platforms.length ? ov.linked_platforms : dashLinkedFallback(ov);
  el.innerHTML = linked.map((p) => {
    const meta = LINK_FAMILY_META[p.id] || { icon: p.id, mono: (p.short || p.label || "P").slice(0, 2), color: "#64748b" };
    const ck = p.checkin || {};
    const total = Number(ck.total || 0), ok = Number(ck.ok || 0), pending = Number(ck.pending || 0);
    const pct = total ? Math.max(0, Math.min(100, Math.round(ok / total * 100))) : 0;
    const invalid = Number(p.invalid || 0), expiring = Number(p.expiring || 0);
    const q = p.quota || {};
    const primary = p.primary_platform || (p.platforms || [])[0]?.id || "";
    const has = !!p.has_accounts;
    const subParts = [has ? `${p.accounts} 个账号` : "暂无账号"];
    if (invalid) subParts.push(`${invalid} 个失效`);
    if (ck.failed) subParts.push(`${ck.failed} 个签到失败`);
    if (pending) subParts.push(`待签 ${pending}`);
    return `<div class="pf-link-card">
      <div class="pf-link-head">
        ${logoHtml(meta.icon, meta.mono, meta.color, "pf-link-ico")}
        <div class="pf-link-title"><b>${esc(p.label)}</b><span>${esc(subParts.join(" · "))}</span></div>
      </div>
      <div class="pf-link-metrics">
        <div><span>今日签到</span><b>${ok}/${total}</b></div>
        <div><span>剩余额度</span><b>${q.remaining != null ? dashQuotaShort(q.remaining) : "—"}</b></div>
        <div class="${expiring ? "warn" : ""}"><span>近期到期</span><b>${expiring ? `${expiring} 个` : (p.next_expiry ? esc(String(p.next_expiry).slice(5, 10)) : "—")}</b></div>
      </div>
      <div class="pf-link-bar"><div class="fill" style="width:${pct}%"></div></div>
      <div class="pf-link-foot">
        ${has
          ? `<button class="btn primary small" type="button" data-dash-act="checkin" data-pid="${esc(primary)}">${IC.gift} ${pending ? `每日签到` : "查看签到"}</button>`
          : `<button class="btn primary small" type="button" data-dash-act="add" data-pid="${esc(primary)}">添加账号</button>`}
        <button class="btn small" type="button" data-dash-act="accounts" data-pid="${esc(primary)}">账号管理</button>
      </div>
      <div class="tiny pf-link-expiry">${p.next_expiry ? `最近到期 ${esc(String(p.next_expiry).slice(0, 16))}` : "暂无到期信息"}</div>
    </div>`;
  }).join("");
}

function renderDashPlatformDetails(ov) {
  const el = $("#dash-platform-details");
  if (!el) return;
  const groups = Object.fromEntries((ov.accounts || []).map((g) => [g.platform, g]));
  const rows = CONNECTED_ENDPOINTS.map((p) => {
    const g = groups[p.id] || {};
    const list = g.accounts || [];
    let ok = 0, failed = 0, inactive = 0, invalid = 0, expiring = 0;
    let rem = 0, tot = 0, hasRem = false, hasTot = false, next = "";
    for (const a of list) {
      const ck = a.checkin || {};
      if (["success", "already_checked"].includes(ck.status)) ok += 1;
      else if (["failed", "error"].includes(ck.status)) failed += 1;
      else if (ck.status === "inactive") inactive += 1;
      if (a.status === "invalid" || a.quota_status === "invalid" || ck.status === "invalid") invalid += 1;
      if (a.remaining != null) { rem += Number(a.remaining) || 0; hasRem = true; }
      if (a.total != null) { tot += Number(a.total) || 0; hasTot = true; }
      if (a.next_expiry) {
        if (!next || String(a.next_expiry) < String(next)) next = a.next_expiry;
        const d = daysUntil(a.next_expiry);
        if (d != null && d <= 3) expiring += 1;
      }
    }
    return { ...p, label: g.label || p.full || p.label, list, ok, failed, inactive, invalid, expiring, rem, tot, hasRem, hasTot, next };
  });
  const cnt = $("#c-platform-detail");
  if (cnt) cnt.textContent = `${rows.length} 个平台`;
  el.innerHTML = rows.map((p) => {
    const total = p.list.length;
    const pct = total ? Math.max(0, Math.min(100, Math.round(p.ok / total * 100))) : 0;
    return `<div class="pf-detail-row">
      <div class="pf-detail-main">
        ${logoHtml(p.id, p.mono, p.color, "pf-detail-ico")}
        <div class="pf-detail-name">
          <b>${esc(p.label)}</b>
          <span>${total} 个账号${p.invalid ? ` · ${p.invalid} 个失效` : ""}${p.failed ? ` · ${p.failed} 个签到失败` : ""}${p.expiring ? ` · ${p.expiring} 个临期` : ""}</span>
        </div>
      </div>
      <div class="pf-detail-metrics">
        <div><span>今日签到</span><b>${p.ok}/${total}</b></div>
        <div><span>剩余 / 总额</span><b>${p.hasRem ? dashQuotaShort(p.rem) : "—"}${p.hasTot ? ` / ${dashQuotaShort(p.tot)}` : ""}</b></div>
        <div class="${p.expiring ? "warn" : ""}"><span>最近到期</span><b>${p.next ? esc(String(p.next).slice(0, 10)) : "—"}</b></div>
      </div>
      <div class="pf-detail-bar"><div class="fill" style="width:${pct}%"></div></div>
      <div class="pf-detail-actions">
        ${total
          ? `<button class="btn primary small" type="button" data-dash-act="checkin" data-pid="${esc(p.id)}">${IC.gift} ${p.ok >= total ? "查看签到" : "每日签到"}</button>`
          : `<button class="btn primary small" type="button" data-dash-act="add" data-pid="${esc(p.id)}">添加账号</button>`}
        <button class="btn small" type="button" data-dash-act="accounts" data-pid="${esc(p.id)}">账号管理</button>
      </div>
    </div>`;
  }).join("");
}

function renderDashPendingPlatforms() {
  // 未接入平台暂不在界面展示（保留 PLATFORMS_IN_SCOPE 定义供后续接入）。
  const el = $("#dash-pending-platforms");
  if (el) el.innerHTML = "";
}

function renderDash() {
  const ov = OV;
  if (!ov) return;
  const linked = Array.isArray(ov.linked_platforms) && ov.linked_platforms.length ? ov.linked_platforms : dashLinkedFallback(ov);
  const sum = (fn) => linked.reduce((s, p) => s + Number(fn(p) || 0), 0);
  const totalAcc = sum((p) => p.accounts);
  const totalCheckin = sum((p) => p.checkin?.total);
  const totalOk = sum((p) => p.checkin?.ok);
  const pending = sum((p) => p.checkin?.pending);
  const failed = sum((p) => p.checkin?.failed);
  const invalid = sum((p) => p.invalid);
  const expiring = sum((p) => p.expiring);
  const hasRem = linked.some((p) => p.quota?.remaining != null);
  const remaining = sum((p) => p.quota?.remaining);
  const hasTot = linked.some((p) => p.quota?.total != null);
  const totalQuota = sum((p) => p.quota?.total);
  const next = linked.map((p) => p.next_expiry).filter(Boolean).sort()[0] || "";
  $("#dash-meta").textContent = `已接入 ${linked.length} 个平台 · ${totalAcc} 个账号 · 刷新于 ${(ov.meta.synced_at || "—").replace("T", " ")}`;
  $("#stats").innerHTML = `
    <div class="stat"><div class="ico accent"><img src="icons/app.png" alt=""></div><div><div class="k">接入账号</div><div class="v">${totalAcc}</div><div class="h">${linked.length} 已接入</div></div></div>
    <div class="stat"><div class="ico ok">✅</div><div><div class="k">今日已签</div><div class="v">${totalOk}/${Math.max(0, totalCheckin - sum((p) => p.checkin?.inactive))}</div><div class="h">${pending ? `待签 ${pending}` : "今日签到全部完成"}${failed ? ` · 失败 ${failed}` : ""}</div></div></div>
    <div class="stat"><div class="ico warn">💰</div><div><div class="k">剩余额度</div><div class="v">${hasRem ? fmtC(remaining) : "—"}</div><div class="h">${hasTot ? `总额度 ${fmtC(totalQuota)}` : "暂无额度数据"}</div></div></div>
    <div class="stat"><div class="ico gap">⏰</div><div><div class="k">临期提醒</div><div class="v">${expiring}</div><div class="h">${invalid ? `失效 ${invalid} 个 · ` : ""}${next ? `最近到期 ${next.slice(0, 10)}` : "暂无到期提醒"}</div></div></div>`;
  renderDashLinkedPlatforms(ov);
  renderDashPlatformDetails(ov);
  renderDashPendingPlatforms();
}

/* ---------------- 账号 ---------------- */
const PLATFORMS_IN_SCOPE = [
  { id: "trae_cn", label: "TRAE 国内版", short: "TRAE", mono: "T", color: "#2f6bf0", ready: true, desc: "字节 TRAE 编程助手，每日签到领积分。" },
  { id: "cbwb", label: "WorkBuddy", short: "WorkBuddy", mono: "WB", color: "#0d9488", ready: true, desc: "WorkBuddy / WorkBuddy Code 合并展示，可在分组内切换 WorkBuddy 国内版 / WorkBuddy 国际版 / WorkBuddy Code 国内版 / WorkBuddy Code 国际版。" },
  { id: "minimaxcode", label: "MiniMax Code", short: "MiniMax", mono: "MM", color: "#db2777", ready: true, desc: "MiniMax Code 编程助手，每日签到领积分，支持额度明细查询。" },
  { id: "xiaohuanxiong", label: "商汤小浣熊", short: "小浣熊", mono: "浣", color: "#f26b1d", ready: true, desc: "商汤小浣熊 AI 办公助手，读取本机客户端登录态，支持积分余额、每日积分状态与登录心跳。" },
  { id: "doubao", label: "豆包", short: "豆包", mono: "豆", color: "#3a7afe", ready: true, desc: "豆包桌面端 AI 助手，读取本机客户端登录态，支持体验额度查询与每日签到。" },
  { id: "unisound", label: "云知声", short: "云知声", mono: "云", color: "#7a5af8", ready: false, desc: "云知声山海大模型编程助手。" },
  { id: "phanthywork", label: "PhanthyWork", short: "Phanthy", mono: "P", color: "#0f9d8f", ready: false, desc: "PhanthyWork AI 办公/编程助手。" },
  { id: "haimian", label: "海绵音乐", short: "海绵", mono: "海", color: "#e07b24", ready: false, desc: "海绵音乐 AI 生成额度。" },
  { id: "meoo", label: "秒悟", short: "秒悟", mono: "秒", color: "#d94f8a", ready: false, desc: "秒悟 AI 编程助手。" },
  { id: "modelscope", label: "魔搭社区", short: "魔搭", mono: "魔", color: "#1a9c5c", ready: false, desc: "魔搭 ModelScope 免费推理额度。" },
];
let ACTIVE_PLATFORM = "all";
let PLATFORM_SHOW = null; // null = 全部显示
// 首页平台明细使用的已接入平台端
const CONNECTED_ENDPOINTS = [
  { id: "trae_cn", label: "TRAE 国内版", mono: "T", color: "#1a73ff" },
  { id: "workbuddy", label: "WorkBuddy 国内版", mono: "WB", color: "#0d9488" },
  { id: "codebuddy_cn", label: "WorkBuddy Code 国内版", mono: "WC", color: "#2563eb" },
  { id: "codebuddy", label: "WorkBuddy Code 国际版", mono: "WC", color: "#7c3aed" },
  { id: "workbuddy_ai", label: "WorkBuddy 国际版", mono: "WB", color: "#0f766e" },
  { id: "minimaxcode", label: "MiniMax Code", mono: "MM", color: "#db2777" },
  { id: "xiaohuanxiong", label: "商汤小浣熊", mono: "浣", color: "#f26b1d" },
  { id: "doubao", label: "豆包", mono: "豆", color: "#3a7afe" },
];
// 合并展示的平台家族：侧栏一个入口，分组内用 tab 切换
const PLATFORM_FAMILY = { cbwb: ["workbuddy", "codebuddy_cn", "codebuddy", "workbuddy_ai"] };
const FAMILY_TAB_LABEL = { codebuddy_cn: "WorkBuddy Code 国内版", workbuddy: "WorkBuddy 国内版", codebuddy: "WorkBuddy Code 国际版", workbuddy_ai: "WorkBuddy 国际版", trae_cn: "TRAE 国内版" };
const WB_CHECKIN_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"];
let CBWB_TAB = "";
try { CBWB_TAB = localStorage.getItem("wool-cbwb-tab") || ""; } catch (e) {}
function familyTabsOf(id) { return PLATFORM_FAMILY[id] || null; }

// 真实平台图标（取自 Cockpit Tools 安装包 Resources/native-menu-icons，压缩后放在 web/icons）
const PLATFORM_ICON = {
  all: "icons/all.svg",
  trae_cn: "icons/trae_cn.png",
  cbwb: "icons/workbuddy.png",
  codebuddy_cn: "icons/codebuddy.png", codebuddy: "icons/codebuddy.png",
  workbuddy: "icons/workbuddy.png", workbuddy_ai: "icons/workbuddy.png",
  minimaxcode: "icons/minimaxcode.png", qoder: "icons/qoder.png", qoder_cn: "icons/qoder_cn.png",
  xiaohuanxiong: "icons/xiaohuanxiong.png",
  doubao: "icons/doubao.png",
  unisound: "icons/unisound.png", phanthywork: "icons/phanthywork.png",
  haimian: "icons/haimian.png", meoo: "icons/meoo.png", modelscope: "icons/modelscope.png",
};
const PENCIL_SVG = `<svg viewBox="0 0 24 24"><path d="M4 20h4L19 9l-4-4L4 16v4z"/><path d="M13.5 6.5l4 4"/></svg>`;
const accDispName = (a, fallback = "—") => (a && (a.alias || a.name)) || fallback;
const accTagsHtml = (a) => {
  const tags = Array.isArray(a?.tags) && a.tags.length ? a.tags : (a?.tag ? [a.tag] : []);
  return tags.map((t) => `<span class="acc-tag">${esc(t)}</span>`).join("");
};
function logoHtml(pid, mono, color, cls = "pn-mono") {
  const src = PLATFORM_ICON[pid];
  if (src) return `<span class="${cls} has-img" style="--pf:${color}"><img src="${src}" alt="" draggable="false"></span>`;
  return `<span class="${cls}" style="--pf:${color}">${esc(mono)}</span>`;
}
const USER_SVG = `<svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="3.6"/><path d="M5 20c.7-3.4 3.3-5 7-5s6.3 1.6 7 5"/></svg>`;
function avatarInner(name) {
  const ch = String(name || "?").trim().charAt(0) || "?";
  return /\d/.test(ch) || ch === "*" ? USER_SVG : esc(ch.toUpperCase());
}
// 卡片头像：优先使用真实平台图标，缺失时回退为首字母
function cardAvatarHtml(pid, meta, name, cls = "q-avatar") {
  const src = PLATFORM_ICON[pid];
  if (src) return `<div class="${cls} has-img" style="--pf:${meta.color}"><img src="${src}" alt="" draggable="false"></div>`;
  const ch = String(name || "?").trim().charAt(0).toUpperCase() || "?";
  return `<div class="${cls}" style="--pf:${meta.color}">${esc(ch)}</div>`;
}
function setAvatarLogo(el, pid, meta, name) {
  if (!el) return;
  el.style.setProperty("--pf", meta.color);
  const src = PLATFORM_ICON[pid];
  if (src) {
    el.classList.add("has-img");
    el.innerHTML = `<img src="${src}" alt="" draggable="false">`;
  } else {
    el.classList.remove("has-img");
    el.textContent = String(name || "?").trim().slice(0, 1).toUpperCase() || "?";
  }
}

function loadUiPrefs() {
  try {
    const show = JSON.parse(localStorage.getItem("wool-platforms") || "null");
    if (Array.isArray(show)) PLATFORM_SHOW = new Set(show);
  } catch (e) {}
  if (localStorage.getItem("wool-rail") === "collapsed") document.body.classList.add("rail-collapsed");
}
function visiblePlatforms() {
  return PLATFORMS_IN_SCOPE.filter((p) => p.ready);
}
function shownPlatforms() {
  return visiblePlatforms().filter((p) => !PLATFORM_SHOW || PLATFORM_SHOW.has(p.id));
}
function platformById(id) { return PLATFORMS_IN_SCOPE.find((p) => p.id === id) || null; }

function renderPlatformNav() {
  const item = (id, label, mono, color, right, cls = "", tip = "") => `<button class="pn-item ${cls} ${ACTIVE_PLATFORM === id ? "on" : ""}" data-platform="${id}" data-tip="${esc(tip || label)}" title="${esc(tip || label)}">
      ${logoHtml(id, mono, color, "pn-mono")}
      <span class="rail-label pn-label">${esc(label)}</span>
      ${right}
    </button>`;
  const rows = [item("all", "全部平台", "∞", "#5b6b86", "", "", "全部平台")];
  shownPlatforms().forEach((p) => {
    const right = p.ready ? "" : `<span class="pn-soon" title="待适配">待</span>`;
    rows.push(item(p.id, p.label, p.mono, p.color, right, p.ready ? "" : "pending", p.ready ? p.label : `${p.label}（待适配）`));
  });
  if (PLATFORM_SHOW && !shownPlatforms().length) rows.push(`<div class="pn-empty">已隐藏全部平台，点上方齿轮恢复</div>`);
  $("#platform-nav").innerHTML = rows.join("");
  const badge = $("#nav-acc-count");
  if (badge) { badge.hidden = true; badge.textContent = ""; }
}

function openPlatformConfig() {
  const list = visiblePlatforms();
  const show = shownPlatforms().map((p) => p.id);
  $("#pf-list").innerHTML = list.map((p) => `<label class="pf-row">
      ${logoHtml(p.id, p.mono, p.color, "pn-mono")}
      <span class="pf-txt"><b>${esc(p.label)}</b><span>${esc(p.desc)}</span></span>
      <span class="pf-state ${p.ready ? "ok" : ""}">${p.ready ? "已适配" : "待适配"}</span>
      <input type="checkbox" data-pf="${p.id}" ${show.includes(p.id) ? "checked" : ""}>
    </label>`).join("");
  $("#modal-platforms").hidden = false;
}
function closePlatformConfig() { $("#modal-platforms").hidden = true; }
function savePlatformConfig() {
  const picked = [...document.querySelectorAll("#pf-list input[data-pf]:checked")].map((i) => i.dataset.pf);
  PLATFORM_SHOW = picked.length === visiblePlatforms().length ? null : new Set(picked);
  if (PLATFORM_SHOW) localStorage.setItem("wool-platforms", JSON.stringify(picked));
  else localStorage.removeItem("wool-platforms");
  if (ACTIVE_PLATFORM !== "all" && PLATFORM_SHOW && !PLATFORM_SHOW.has(ACTIVE_PLATFORM)) ACTIVE_PLATFORM = "all";
  closePlatformConfig();
  renderPlatformNav();
  if (VIEW === "accounts") renderAccounts();
  if (VIEW === "settings") renderSettings();
}
function syncRailToggle() {
  const collapsed = document.body.classList.contains("rail-collapsed");
  const t = $("#rail-toggle");
  if (!t) return;
  const tip = collapsed ? "展开侧栏" : "收起侧栏";
  t.dataset.tip = tip; t.title = tip;
  const lbl = t.querySelector(".rail-label"); if (lbl) lbl.textContent = tip;
  const svg = t.querySelector("svg");
  if (svg) svg.innerHTML = collapsed
    ? '<rect x="3.5" y="4" width="17" height="16" rx="3.5"/><path d="M9 4v16"/><path d="M12.5 9.5L15 12l-2.5 2.5"/>'
    : '<rect x="3.5" y="4" width="17" height="16" rx="3.5"/><path d="M9 4v16"/><path d="M15.5 9.5L13 12l2.5 2.5"/>';
}
function toggleRail(force) {
  const collapsed = force != null ? force : !document.body.classList.contains("rail-collapsed");
  document.body.classList.toggle("rail-collapsed", collapsed);
  localStorage.setItem("wool-rail", collapsed ? "collapsed" : "open");
  syncRailToggle();
}

const OPEN_CREDIT_GROUPS = new Set();
let EXPAND_ALL_CREDITS = false;
const fmtC = (n) => (n == null || isNaN(n)) ? "—" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 2 });
const cleanPlanText = (v) => { const s = String(v == null ? "" : v).trim(); return /^(none|null|undefined|unknown|n\/a|-)$/i.test(s) ? "" : s; };
const isPaidPlanText = (v) => { const s = cleanPlanText(v); return !!s && !/免费|free|体验版|trial/i.test(s); };
function quotaClassByRemain(remainPercent) {
  if (remainPercent == null || !isFinite(remainPercent)) return "high";
  if (remainPercent <= 10) return "critical";
  if (remainPercent <= 30) return "low";
  if (remainPercent <= 60) return "medium";
  return "high";
}
const CREDIT_GROUP_ICON = {
  monthly: `<svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`,
  base: `<svg viewBox="0 0 24 24"><path d="M21 8l-9-5-9 5 9 5 9-5zM3 8v8l9 5 9-5V8M12 13v8"/></svg>`,
  activity: `<svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`,
  planBase: `<svg viewBox="0 0 24 24"><path d="M21 8l-9-5-9 5 9 5 9-5zM3 8v8l9 5 9-5V8M12 13v8"/></svg>`,
  planBonus: `<svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`,
  benefit: `<svg viewBox="0 0 24 24"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3zM19 16l.9 2.1L22 19l-2.1.9L19 22l-.9-2.1L16 19l2.1-.9L19 16z"/></svg>`,
  addon: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v10M7 12h10"/></svg>`,
};
const CREDIT_GROUP_COLOR = {
  monthly: "#10b981", base: "#3b82f6", activity: "#f59e0b",
  planBase: "#3b82f6", planBonus: "#8b5cf6", benefit: "#f59e0b", addon: "#10b981",
};
const CREDIT_GROUP_LABELS = {
  planBase: "套餐基础额度",
  planBonus: "套餐奖励额度",
  benefit: "活动赠送额度",
  addon: "加量包",
};

function planBadgeClass(plan, style) {
  const s = String(style || "").toLowerCase();
  if (s === "free") return "free";
  if (["pro", "trial", "enterprise"].includes(s)) return "pro";
  return isPaidPlanText(plan) ? "pro" : "free";
}

function workbuddyCreditGroups(account) {
  const raw = Array.isArray(account?.credit_groups) ? account.credit_groups : [];
  return raw.map((group) => {
    const key = String(group?.kind || group?.key || "");
    const packages = Array.isArray(group?.packages) ? group.packages : [];
    const total = Number(group?.total) || 0;
    const remaining = Number(group?.remaining ?? group?.left) || 0;
    return {
      key,
      label: group?.label || CREDIT_GROUP_LABELS[key] || "积分",
      total,
      remaining,
      used: Number(group?.used) || 0,
      used_percent: Number(group?.used_percent) || 0,
      expiring: !!group?.expiring,
      items: packages.map((item) => {
        const itemTotal = Number(item?.total) || 0;
        const itemRemaining = Number(item?.remaining ?? item?.left) || 0;
        const expireMs = Number(item?.expiresAtMs || 0);
        return {
          name: item?.name || item?.packageCode || "积分包",
          total: itemTotal,
          remaining: itemRemaining,
          used: Math.max(0, itemTotal - itemRemaining),
          expire_at: expireMs ? fmtPkgTime(expireMs) : "",
          expiring_soon: expireMs > Date.now() && expireMs - Date.now() <= 86400000,
        };
      }),
    };
  });
}

function cmCreditGroupHtml(group) {
  const items = group.items || [];
  const remainPct = group.unlimited ? null : (group.total > 0
    ? Math.max(0, Math.min(100, Math.round((group.remaining / group.total) * 100))) : null);
  const groupClass = remainPct == null ? "" : remainPct >= 50 ? "ok" : remainPct >= 20 ? "warn" : "bad";
  return `<div class="cm-group">
    <div class="cm-group-head">
      <span class="cm-group-name"><i class="cm-dot" style="background:${CREDIT_GROUP_COLOR[group.key] || "#6b7280"}"></i>${esc(group.label || "积分")}<em>${items.length} 个积分包</em></span>
      <span class="cm-group-val">${group.unlimited ? "不限额" : `已用 ${fmtC(group.used)} / 共 ${fmtC(group.total)} · 剩余 <b>${fmtC(group.remaining)}</b>`}</span>
    </div>
    ${group.unlimited ? "" : `<div class="bar cm-group-bar"><div class="fill ${groupClass}" style="width:${Math.min(100, group.used_percent || 0)}%"></div></div>`}
    <div class="cm-pkg-list">${items.length ? items.map(cmPkgItemHtml).join("") : `<div class="cm-empty-mini">该分组暂无积分包明细</div>`}</div>
  </div>`;
}

function creditGroupsHtml(accId, cd, forceOpen = false) {
  const groups = (cd?.groups || []).filter((g) => g.unlimited || (g.total || 0) > 0);
  if (!groups.length) return `<div class="quota-category-empty">暂无积分明细，点刷新按钮重新获取</div>`;
  return `<div class="quota-category-list">` + groups.map((g) => {
    const key = `${accId}:${g.key}`;
    const isOpen = forceOpen || EXPAND_ALL_CREDITS || OPEN_CREDIT_GROUPS.has(key);
    const items = g.items || [];
    const remainPct = g.unlimited ? null : (g.total > 0 ? Math.max(0, Math.min(100, (g.remaining / g.total) * 100)) : null);
    const cls = quotaClassByRemain(remainPct);
    const hasDetails = items.length > 0;
    const val = g.unlimited ? "不限" : `${fmtC(g.used)} / ${fmtC(g.total)}`;
    const detailHtml = hasDetails && isOpen ? `<div class="quota-category-details">` + items.map((it) => {
      const ipct = it.unlimited ? null : (it.total > 0 ? Math.max(0, Math.min(100, (it.remaining / it.total) * 100)) : null);
      const icls = quotaClassByRemain(ipct);
      const meta = [];
      if (it.claimed_at) meta.push(`领取 ${it.claimed_at}`);
      if (it.expire_at) meta.push(`${it.expire_estimated ? "预计到期" : "到期"} ${it.expire_at}`);
      return `<div class="quota-category-detail-item ${icls}">
        <div class="quota-detail-header">
          <span class="quota-detail-name" title="${esc((it.group ? it.group + " · " : "") + (it.name || ""))}">${esc(it.name || "积分包")}${it.group && it.group !== it.name ? `<em>${esc(it.group)}</em>` : ""}</span>
          <span class="quota-detail-value">${it.unlimited ? "不限" : `${fmtC(it.used)} / ${fmtC(it.total)}`}</span>
        </div>
        ${meta.length ? `<div class="quota-detail-meta">${esc(meta.join(" · "))}</div>` : ""}
      </div>`;
    }).join("") + `</div>` : "";
    const hdrInner = `<span class="quota-category-info">
          <span class="quota-category-icon" style="color:${CREDIT_GROUP_COLOR[g.key] || "#6b7280"}">${CREDIT_GROUP_ICON[g.key] || CREDIT_GROUP_ICON.activity}</span>
          <span class="quota-category-label">${esc(g.label || "积分")}</span>
          ${hasDetails ? `<span class="quota-category-count">(${items.length})</span>` : ""}
        </span>
        <span class="quota-category-stats">
          <span class="quota-category-value">${val}</span>
          ${hasDetails && !forceOpen ? `<span class="quota-category-expand-icon ${isOpen ? "open" : ""}"><svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg></span>` : ""}
        </span>`;
    const hdrTag = forceOpen
      ? `<div class="quota-category-header static">${hdrInner}</div>`
      : `<button class="quota-category-header" type="button" data-act="toggle-credit" data-group="${esc(g.key)}" aria-expanded="${isOpen ? "true" : "false"}">${hdrInner}</button>`;
    return `<div class="quota-category-item ${cls}">
      ${hdrTag}
      ${g.unlimited ? "" : `<div class="quota-category-progress"><div class="quota-category-progress-bar ${cls}" style="width:${Math.min(100, g.used_percent || 0)}%"></div></div>`}
      ${detailHtml}
    </div>`;
  }).join("") + `</div>`;
}

function platformMetaOf(pid) {
  const p = platformById(pid);
  if (p) return { label: p.label, mono: p.mono, color: p.color, ready: p.ready, desc: p.desc };
  const cg = (OV?.accounts || []).find((g) => g.platform === pid);
  const q = (typeof QUOTA_PF !== "undefined" && QUOTA_PF[pid]) || {};
  const label = FAMILY_TAB_LABEL[pid] || cg?.label || q.label || pid;
  return { label, mono: q.mono || label.slice(0, 2), color: q.color || "#64748b", ready: true, desc: "" };
}
function todayDateKey() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
// 统一解析到期时间：支持 "YYYY-MM-DD"（按当天 23:59:59 计）与 "YYYY-MM-DD HH:MM[:SS]"（本地时区）
function expiryInfo(s) {
  if (s == null) return null;
  const str = String(s).trim();
  if (!str) return null;
  const m = str.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?/);
  let d;
  let hasTime = false;
  if (m) {
    const y = +m[1], mo = +m[2], da = +m[3];
    hasTime = m[4] != null;
    d = hasTime
      ? new Date(y, mo - 1, da, +m[4], +m[5], m[6] ? +m[6] : 0, 0)
      : new Date(y, mo - 1, da, 23, 59, 59, 999);
  } else {
    d = new Date(str.replace(" ", "T"));
  }
  if (isNaN(d.getTime())) return null;
  const dateKey = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  return { d, ts: d.getTime(), dateKey, hasTime };
}
function creditEarliestExpiry(cd) {
  const now = Date.now();
  let best = null, bestS = null;
  (cd?.groups || []).forEach((g) => (g.items || []).forEach((it) => {
    if (it.unlimited) return;
    const rem = Number(it.remaining);
    if (!Number.isFinite(rem) || rem <= 0) return;
    const info = expiryInfo(it.expire_at);
    if (!info || info.ts < now) return;
    if (!best || info.ts < best) { best = info.ts; bestS = String(it.expire_at); }
  }));
  return bestS;
}
function sumExpireToday(items) {
  const today = todayDateKey();
  const now = Date.now();
  let sum = 0;
  (items || []).forEach((it) => {
    if (!it || it.unlimited) return;
    const info = expiryInfo(it.expire_at);
    if (!info || info.dateKey !== today || info.ts < now) return;
    const rem = Number(it.remaining);
    if (isFinite(rem) && rem > 0) sum += rem;
  });
  return sum;
}
function creditExpireToday(cd) {
  const items = [];
  (cd?.groups || []).forEach((g) => (g.items || []).forEach((it) => items.push(it)));
  return sumExpireToday(items);
}
function roExpireToday(a) {
  return sumExpireToday(a?.packages || []);
}

const PF_SEARCH = {};
const PF_FILTER = {};
const PF_SORT = {};
const PF_GROUP = {};
const PF_TRAE_PLAN = {};
const PF_TRAE_VALID = {};
const PF_VIEW = {};
const PF_SORT_OPTS = [
  ["default", "默认排序"],
  ["last_used", "最近使用优先"],
  ["plan", "按套餐排序"],
  ["rem_desc", "额度从高到低"],
  ["rem_asc", "额度从低到高"],
  ["exp_asc", "到期最近优先"],
  ["exp_desc", "到期最远优先"],
  ["todo", "待签到优先"],
  ["name", "按名称排序"],
];
let TRAE_CK_MODAL = null;
const PLATFORM_SITE = {
  codebuddy_cn: "https://www.codebuddy.cn/", codebuddy: "https://www.codebuddy.ai/",
  workbuddy: "https://www.workbuddy.cn/", workbuddy_ai: "https://www.workbuddy.ai/",
  trae_cn: "https://www.trae.cn/",
  qoder: "https://qoder.com/", qoder_cn: "https://qoder.cn/",
  claude_manager: "https://claude.ai/", codex: "https://chatgpt.com/codex",
  minimaxcode: "https://agent.minimax.cn/",
  xiaohuanxiong: "https://xiaohuanxiong.com/work",
  doubao: "https://www.doubao.com/",
};
const RO_DETAIL_SVG = `<svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h10"/></svg>`;
const KEY_SVG = `<svg viewBox="0 0 24 24"><circle cx="8" cy="15" r="3.5"/><path d="M10.5 12.5L19 4M15.5 7.5l2.5 2.5M12.5 10.5l2 2"/></svg>`;
const COPY_SVG = `<svg viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8"/></svg>`;
const PLAY_SVG = `<svg viewBox="0 0 24 24"><path d="M7 5l12 7-12 7z"/></svg>`;
const REFRESH_SVG = `<svg viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14.9-3M4 4v4h4M4 13a8 8 0 0 0 14.9 3M20 20v-4h-4"/></svg>`;
const TASK_SVG = `<svg viewBox="0 0 24 24"><path d="M4 6h16M7 12h10M10 18h4"/></svg>`;
const PLUS_SVG = `<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>`;
const CAL_SVG = `<svg viewBox="0 0 24 24"><rect x="3.5" y="4.5" width="17" height="16" rx="3"/><path d="M8 3v3M16 3v3M3.5 9.5h17M8.5 14l2.2 2.2 4.3-4.3"/></svg>`;
const TRASH_SVG = `<svg viewBox="0 0 24 24"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/></svg>`;
const EXPORT_SVG = `<svg viewBox="0 0 24 24"><path d="M12 15V4M7.5 8.5L12 4l4.5 4.5M5 19h14"/></svg>`;
const SYNC_SVG = `<svg viewBox="0 0 24 24"><path d="M4 8h14M14 4l4 4-4 4M20 16H6M10 12l-4 4 4 4"/></svg>`;
const FOLDER_SVG = `<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>`;
const FILE_SVG = `<svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v5h5M9 12h6M9 16h4"/></svg>`;
const CHEV_SVG = `<svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg>`;
const SESS_SVG = `<svg viewBox="0 0 24 24"><path d="M20 15a3 3 0 0 1-3 3H9l-5 3V6a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3z"/><path d="M8 8h8M8 12h5"/></svg>`;
const GEAR_SVG = `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 0 0-.1-1.2l1.8-1.4-1.8-3.1-2.1.8a7 7 0 0 0-2-1.2L14.2 3h-4.4l-.6 2.9a7 7 0 0 0-2 1.2l-2.1-.8-1.8 3.1 1.8 1.4a7 7 0 0 0 0 2.4L3.3 14.6l1.8 3.1 2.1-.8a7 7 0 0 0 2 1.2l.6 2.9h4.4l.6-2.9a7 7 0 0 0 2-1.2l2.1.8 1.8-3.1-1.8-1.4c.06-.4.1-.8.1-1.2z"/></svg>`;

function readOnlyCheckinState(a, pid) {
  if (!a.checkin_supported) return { cls: "gray", txt: "暂无签到" };
  const ck = a.checkin || {};
  if (ck.status === "success" || ck.status === "already_checked") return { cls: "ok", txt: "今日已签" };
  if (ck.status === "failed" || ck.status === "error" || ck.status === "invalid") return { cls: "bad", txt: "签到失败" };
  if (ck.status === "inactive") return { cls: "gray", txt: ck.manual_required ? RO_MANUAL_LABEL(pid) : "不可签到" };
  return { cls: "todo", txt: "待签到" };
}

function roCheckinAction(pid, a) {
  const ck = a.checkin || {};
  if (ck.status === "success" || ck.status === "already_checked") return { act: "checkin-history", cls: "done", disabled: false, title: "今日已签到 · 查看签到记录" };
  if (!a.checkin_supported) return { act: "checkin-history", cls: "muted", disabled: false, title: "查看签到记录（该平台暂无签到）" };
  if (ck.status === "inactive") return { act: "checkin-history", cls: "muted", disabled: false, title: `${ck.message || "今日不可签到"} · 查看签到记录` };
  return { act: "checkin-history", cls: "", disabled: false, title: "查看签到记录 / 立即签到" };
}

function copyPlainText(text, okMsg) {
  if (!text) return;
  const done = () => toast(okMsg || ("已复制账号：" + text));
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallback());
  } else fallback();
  function fallback() {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("复制失败"); }
    ta.remove();
  }
}

async function openExternalUrl(url, okMsg) {
  const target = String(url || "").trim();
  if (!target) return false;
  try {
    const res = await api("/api/open-url", { url: target });
    if (res && res.ok === false) throw new Error(res.error || "打开浏览器失败");
    if (okMsg) toast(okMsg);
    return true;
  } catch (e) {
    toast("打开浏览器失败：" + (e.message || "请复制链接后手动打开"), 3600);
    return false;
  }
}

function appDisplayName(pid) {
  const i = APPS && APPS[pid];
  return i && i.app_name ? i.app_name : "";
}

// 参考 cockpit：优先 `open -a <本机 .app>` 打开对应平台的桌面客户端，未安装则退回官网
async function openPlatform(pid, btn) {
  if (!pid) return;
  if (btn) btn.disabled = true;
  try {
    const info = APPS && APPS[pid];
    const r = await api("/api/open-app", { platform: pid });
    if (r.via === "app") toast(`已打开 ${r.name}`);
    else toast(info && info.fallback_names && info.fallback_names.length
      ? `未检测到本机 ${info.fallback_names[0].replace(/\.app$/, "")}，已打开官网`
      : "已打开官网");
  } catch (err) {
    toast("打开失败：" + err.message);
  }
  if (btn && document.body.contains(btn)) btn.disabled = false;
}

// 卡片「打开」按钮：可切号且非当前账号时，默认先切换客户端登录态再启动；当前账号直接打开
async function openAccount(btn) {
  const pf = btn.dataset.pf || "";
  const acc = btn.dataset.acc || "";
  if (!pf) return;
  if (!acc || !SWITCH_PLATFORMS.includes(pf)) { await openPlatform(pf, btn); return; }
  btn.disabled = true; btn.classList.add("is-loading");
  try {
    const r = await api("/api/accounts/switch", { platform: pf, account_id: acc });
    if (r.already_current) {
      btn.classList.remove("is-loading");
      await openPlatform(pf, btn);
      return;
    }
    const name = btn.dataset.name || "该账号";
    const parts = [r.message || `已切换到「${name}」`];
    if (r.session_sync && r.session_sync.moved_total) parts.push(`已同步 ${r.session_sync.moved_total} 个会话`);
    if (r.warning) parts.push(r.warning);
    toast(parts.join("；"), 4600);
    [OV, ACC] = await Promise.all([
      api("/api/overview").catch(() => OV),
      api("/api/accounts").catch(() => ACC),
    ]);
    renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
  } catch (err) {
    toast("切换失败：" + (err && err.message ? err.message : "未知错误"), 5600);
    if (document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
  }
}

async function runWbCheckin(btn, pid) {
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); }
  const label = platformMetaOf(pid).label;
  try {
    const r = await api("/api/wb/checkin-all", { platform: pid });
    if (!r.total) toast(`${label} 暂无可签到的账号`);
    else {
      const errs = (r.items || []).filter((x) => !x.ok).map((x) => `${x.name}：${x.message}`).slice(0, 2);
      toast(`已签到 ${r.success} 个${r.already ? `，今日已签 ${r.already} 个` : ""}${r.failed ? `，失败 ${r.failed} 个${errs.length ? `（${errs.join("；")}）` : ""}` : ""}`, r.failed ? 5200 : 3600);
    }
    OV = await api("/api/overview"); ACC = await api("/api/accounts");
    renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
  } catch (err) {
    toast("签到失败：" + err.message, 4000);
    if (btn && document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
  }
}

async function refreshPlatform(pid, btn, act) {
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); }
  const label = platformMetaOf(pid).label;
  try {
    let n = 0, authN = 0, failN = 0;
    if (act !== "ro-refresh" && isTraePlatform(pid)) {
      const r = await api("/api/accounts/credits/refresh", { platform: pid });
      const vals = Object.values(r.results || {});
      n = vals.filter((x) => x.ok).length;
      authN = vals.filter((x) => !x.ok && x.auth).length;
      failN = vals.filter((x) => !x.ok && !x.auth).length;
    } else if (WB_CHECKIN_PLATFORMS.includes(pid)) {
      const r1 = await api("/api/wb/refresh-status", { platform: pid });
      if (r1 && r1.ok === false) throw new Error(r1.error || "刷新签到状态失败");
      const r2 = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r2 && r2.ok === false) throw new Error(r2.error || "刷新额度失败");
    } else if (pid === "minimaxcode" || pid === "xiaohuanxiong" || pid === "doubao") {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r && r.ok === false) throw new Error(r.error || "刷新失败");
    } else {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r && r.ok === false) throw new Error(r.error || "刷新失败");
    }
    OV = await api("/api/overview");
    ACC = await api("/api/accounts");
    renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
    const extra = `${authN ? `，${authN} 个需重新登录` : ""}${failN ? `，${failN} 个刷新失败` : ""}`;
    toast(isTraePlatform(pid) ? `已刷新 ${label} 的 ${n} 个账号积分与额度${extra}`
      : (WB_CHECKIN_PLATFORMS.includes(pid) || pid === "minimaxcode" || pid === "xiaohuanxiong" || pid === "doubao") ? `已刷新 ${label} 的额度与签到状态` : `已刷新 ${label} 额度`);
  } catch (err) {
    toast("刷新失败：" + err.message);
    try {
      OV = await api("/api/overview"); ACC = await api("/api/accounts");
      renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
    } catch (_) {}
    if (btn && document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
  }
}

async function refreshRoAccount(btn) {
  const pid = btn.dataset.pf, accId = btn.dataset.acc;
  if (!pid || !accId) return;
  btn.disabled = true; btn.classList.add("is-loading");
  try {
    const r = await api("/api/ro/refresh", { platform: pid, account_id: accId });
    OV = await api("/api/overview");
    renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
    toast(`已刷新 ${platformMetaOf(pid).label} 额度${r.remaining != null ? "：剩余 " + fmtNum(r.remaining) : ""}`);
  } catch (err) {
    toast("刷新失败：" + err.message, 3200);
    try {
      OV = await api("/api/overview");
      renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
    } catch (_) {}
    if (document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
  }
}

let XHX_CLAIM_POLL = null;

function stopXhxClaimPoll() {
  if (XHX_CLAIM_POLL && XHX_CLAIM_POLL.timer) clearInterval(XHX_CLAIM_POLL.timer);
  XHX_CLAIM_POLL = null;
}

function xhxClaimKeysFromResults(results) {
  return (Array.isArray(results) ? results : [])
    .filter((x) => x && x.claim_key)
    .map((x) => String(x.claim_key));
}

function startXhxClaimPoll(keys) {
  stopXhxClaimPoll();
  const list = (Array.isArray(keys) ? keys : [keys]).filter(Boolean).map(String);
  if (!list.length) return;
  const startedAt = Date.now();
  const state = { keys: new Set(list), timer: null };
  state.timer = setInterval(async () => {
    if (XHX_CLAIM_POLL !== state) return;
    if (Date.now() - startedAt > 15 * 60 * 1000) { stopXhxClaimPoll(); return; }
    for (const key of Array.from(state.keys)) {
      try {
        const r = await api(`/api/xhx/claim/status?key=${encodeURIComponent(key)}`);
        if (XHX_CLAIM_POLL !== state) return;
        if (r && r.completed) {
          state.keys.delete(key);
          if (r.already) {
            toast("小浣熊今日每日积分已领取", 4200);
          } else {
            const pts = r.granted_points != null ? r.granted_points : 300;
            toast(`小浣熊每日积分领取成功 +${pts} 积分`, 4600);
          }
        }
      } catch (_) { /* 领取页尚未完成或网络抖动，下一轮再查 */ }
    }
    if (!state.keys.size) {
      stopXhxClaimPoll();
      await reloadAllData();
    }
  }, 2000);
  XHX_CLAIM_POLL = state;
}

async function startXhxClaim(accId, btn) {
  if (!accId) { toast("缺少账号信息"); return; }
  if (btn) { btn.disabled = true; }
  try {
    const r = await api("/api/accounts/xiaohuanxiong/claim/start", { account_id: accId });
    if (!r.ok || !r.url) throw new Error(r.error || "无法创建领取页");
    const open = await api("/api/open-url", { url: r.url });
    if (open && open.ok === false) throw new Error(open.error || "打开领取页失败");
    startXhxClaimPoll(r.key);
    toast("已打开官方验证领取页，完成验证后会自动关闭并刷新 TokenDeck", 5200);
  } catch (err) {
    toast("打开领取页失败：" + (err && err.message ? err.message : err), 4200);
  }
  if (btn && document.body.contains(btn)) btn.disabled = false;
}

async function checkinRoAccount(btn) {
  const pid = btn.dataset.pf, accId = btn.dataset.acc;
  if (!pid || !accId) return;
  btn.disabled = true; btn.classList.add("is-loading");
  try {
    const r = await api("/api/ro/checkin", { platform: pid, account_id: accId });
    if (pid === "xiaohuanxiong" && r.manual_required) {
      if (r.claim_key) {
        startXhxClaimPoll(r.claim_key);
        toast(r.claim_auto_open_error ? `打开领取页失败：${r.claim_auto_open_error}`
          : "小浣熊每日积分需完成官方验证，已打开本机领取页，完成后自动刷新", 5200);
      } else {
        await startXhxClaim(accId, btn);
      }
    } else {
    const okMsg = r.status === "inactive" ? (r.manual_required ? (r.message || RO_MANUAL_LABEL(pid)) : roInactiveMsg(pid, r))
      : (r.status === "already_checked" || r.skipped ? "今日已签到，无需重复签到"
        : (r.credit != null ? `签到成功 +${r.credit} ${RO_CREDIT_UNIT(pid)}` : (r.message || "签到成功")));
      toast(r.ok ? okMsg : `签到失败：${r.message || r.error || "未知错误"}`, /手动/.test(okMsg) ? 5200 : 3600);
    }
  } catch (err) {
    toast("签到失败：" + err.message, 3600);
  }
  TASKS = await api("/api/tasks").catch(() => TASKS);
  OV = await api("/api/overview").catch(() => OV);
  ACC = await api("/api/accounts").catch(() => ACC);
  renderDash(); renderAccounts(); renderTasks(); renderPlatformNav();
}

async function hideRoAccount(btn) {
  const pid = btn.dataset.pf, accId = btn.dataset.acc, name = btn.dataset.name || "该账号";
  if (!pid || !accId) return;
  if (!confirm(`确定从列表中移除「${name}」？\n\n仅从本工具列表移除，不影响账号本身和已保存的登录数据；可在平台设置中恢复显示。`)) return;
  btn.disabled = true;
  try {
    await api("/api/ro/hide", { platform: pid, account_id: accId });
    toast(`已从列表移除「${name}」，可在平台设置恢复`, 3200);
    OV = await api("/api/overview");
    renderDash(); renderAccounts(); renderPlatformNav();
  } catch (err) {
    toast("隐藏失败：" + err.message);
    if (document.body.contains(btn)) btn.disabled = false;
  }
}

/* 账号管理（统一页：托管账号 + cockpit 只读账号，按平台分组、额度卡样式） */
function wbActiveMember() {
  const fam = PLATFORM_FAMILY.cbwb || [];
  return fam.includes(CBWB_TAB) ? CBWB_TAB : fam[0];
}
function renderWbViewTabs(show, sessionsOn) {
  const el = $("#wb-view-tabs");
  if (!el) return;
  el.hidden = !show;
  if (!show) return;
  el.querySelectorAll("[data-wb-tab]").forEach((b) => {
    const on = (b.dataset.wbTab === "sessions") === !!sessionsOn;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
}
function accFamilyOptions() {
  return (PLATFORM_FAMILY.cbwb || []).map((pid) => ({
    pid, label: FAMILY_TAB_LABEL[pid] || platformMetaOf(pid).label, meta: platformMetaOf(pid),
  }));
}
function closeAccTitleMenu() {
  const btn = $("#acc-title-dd"), menu = $("#acc-title-menu");
  if (menu) menu.hidden = true;
  if (btn) { btn.classList.remove("open"); btn.setAttribute("aria-expanded", "false"); }
}
function setAccTitleIcon(pid) {
  const ico = $("#acc-title-ico");
  if (!ico) return;
  const meta = pid === "all" || !pid ? { mono: "∞", color: "#5b6b86" } : platformMetaOf(pid);
  ico.style.setProperty("--pf", meta.color || "#5b6b86");
  const src = pid && pid !== "all" ? PLATFORM_ICON[pid] : "";
  if (src) {
    ico.classList.add("has-img");
    ico.innerHTML = `<img src="${src}" alt="" draggable="false">`;
  } else {
    ico.classList.remove("has-img");
    ico.textContent = meta.mono || "?";
  }
}
function renderAccTitleBox(dropdown, activePid, plainTitle, plainPid) {
  const btn = $("#acc-title-dd"), menu = $("#acc-title-menu"), title = $("#acc-title");
  if (!btn || !menu || !title) return;
  closeAccTitleMenu();
  btn.classList.toggle("no-dd", !dropdown);
  btn.disabled = !dropdown;
  btn.setAttribute("aria-haspopup", dropdown ? "listbox" : "false");
  if (!dropdown) {
    setAccTitleIcon(plainPid || "");
    title.textContent = plainTitle || "";
    btn.title = "";
    menu.innerHTML = "";
    return;
  }
  const opts = accFamilyOptions();
  const cur = opts.find((o) => o.pid === activePid) || opts[0];
  setAccTitleIcon(cur ? cur.pid : activePid);
  title.textContent = cur ? cur.label : (plainTitle || "");
  btn.title = "切换平台：" + opts.map((o) => o.label).join(" / ");
  menu.innerHTML = `<div class="acc-dd-head">选择平台</div>` + opts.map((o) => {
    const on = cur && o.pid === cur.pid;
    return `<button class="acc-dd-item ${on ? "on" : ""}" type="button" role="option" aria-selected="${on}" data-act="cbwb-select" data-tab="${esc(o.pid)}">
      ${logoHtml(o.pid, o.meta.mono, o.meta.color, "acc-dd-ico")}
      <span class="acc-dd-label">${esc(o.label)}</span>
      ${on ? `<svg class="acc-dd-check" viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>` : ""}
    </button>`;
  }).join("");
}

function renderAccounts() {
  const managed = ACC?.managed || [];
  const pf = platformById(ACTIVE_PLATFORM);
  const cockpitGroups = OV?.accounts || [];
  const onWbFamily = ACTIVE_PLATFORM === "cbwb";
  const showWbSessions = onWbFamily && WB_PAGE_TAB === "sessions";
  renderWbViewTabs(onWbFamily, showWbSessions);
  if (showWbSessions) {
    const activePid = wbActiveMember();
    renderAccTitleBox(true, activePid);
    $("#acc-stats").hidden = true;
    $("#account-grid").hidden = true;
    $("#wb-sessions-panel").hidden = false;
    SESS_PLAT = activePid;
    if (SESS) renderSessions(); else loadSessions(true);
    return;
  }
  $("#acc-stats").hidden = false;
  $("#account-grid").hidden = false;
  const sessPanel = $("#wb-sessions-panel");
  if (sessPanel) sessPanel.hidden = true;

  if (ACTIVE_PLATFORM !== "all" && pf && !pf.ready) {
    renderAccTitleBox(false, "", pf.label, pf.id);
    $("#acc-stats").innerHTML = "";
    $("#account-grid").innerHTML = `<div class="acc-pending">
      <div class="acc-pending-ico" style="--pf:${pf.color}">${esc(pf.mono)}</div>
      <h3>${esc(pf.label)} 尚未适配</h3>
      <p>${esc(pf.desc)}<br>该平台暂未接入账号同步与签到能力，可先在「平台设置」中配置本机应用路径。</p>
      <div class="acc-pending-acts">
        <button class="btn primary" type="button" id="btn-pending-settings" data-pf="${esc(pf.id)}">平台设置</button>
        <button class="btn" type="button" id="btn-back-all">查看全部平台</button>
      </div>
    </div>`;
    return;
  }

  // 按平台归集：托管账号 + cockpit 只读账号（同名托管账号优先，不重复展示）
  const managedByPf = {}, cockpitByPf = {};
  managed.forEach((a) => { (managedByPf[a.platform] ||= []).push(a); });
  cockpitGroups.forEach((g) => { cockpitByPf[g.platform] = g; });

  const ownerOf = (plat) => Object.keys(PLATFORM_FAMILY).find((f) => PLATFORM_FAMILY[f].includes(plat)) || null;
  const order = [];
  const addOrder = (id) => {
    if (order.includes(id)) return;
    const fam = familyTabsOf(id);
    const has = fam
      ? fam.some((m) => (managedByPf[m] || []).length || cockpitByPf[m])
      : Boolean((managedByPf[id] || []).length || cockpitByPf[id]);
    if (has) order.push(id);
  };
  PLATFORMS_IN_SCOPE.forEach((p) => addOrder(p.id));
  cockpitGroups.forEach((g) => addOrder(ownerOf(g.platform) || g.platform));
  if (ACTIVE_PLATFORM !== "all" && !order.includes(ACTIVE_PLATFORM)) order.push(ACTIVE_PLATFORM);
  const scopedOrder = ACTIVE_PLATFORM === "all" ? order : [ACTIVE_PLATFORM];

  const buildSec = (pid) => {
    const meta = platformMetaOf(pid);
    const cg = cockpitByPf[pid];
    const mAll = managedByPf[pid] || [];
    const managedNames = new Set(mAll.map((a) => a.name));
    const cAll = (cg?.accounts || []).filter((a) => !managedNames.has(a.name));
    const kw = (PF_SEARCH[pid] || "").trim().toLowerCase();
    const flt = PF_FILTER[pid] || "all";
    const match = (...vals) => !kw || vals.some((v) => String(v || "").toLowerCase().includes(kw));
    const doneM = (a) => !!a.passed;
    const doneC = (a) => ["success", "already_checked", "inactive"].includes(a.checkin?.status);
    const passF = (done) => flt === "all" || (flt === "done" ? done : !done);
    const planFilter = PF_TRAE_PLAN[pid] || "";
    const validFilter = PF_TRAE_VALID[pid] || "";
    const abnormal = (a) => ["invalid", "error", "failed"].includes(a.status)
      || ["invalid", "error"].includes(a.quota_status);
    const passTrae = (a, plan) => {
      if (!isTraePlatform(pid) && pid !== "minimaxcode") return true;
      if (planFilter && cleanPlanText(plan || "") !== planFilter) return false;
      if (validFilter) {
        const invalid = abnormal(a);
        if (validFilter === "valid" ? invalid : !invalid) return false;
      }
      return true;
    };
    const mList = mAll.filter((a) => {
      if (!match(a.alias, a.name, a.email, a.uid) || !passF(doneM(a))) return false;
      return passTrae(a, a.credit_detail?.plan || a.plan || "");
    });
    const cList = cAll.filter((a) =>
      match(a.alias, a.name, a.plan) && passF(doneC(a)) && passTrae(a, a.plan || ""));
    return { pid, meta, cg, mAll, cAll, mList, cList, kw, flt, totalCount: mAll.length + cAll.length };
  };

  // 平台家族（如 WorkBuddy Code / WorkBuddy）：合并为分组，分组内用 tab 切换成员平台；
  // 「全部平台」视图下展开每个家族成员，避免隐藏 WorkBuddy Code 等其它成员账号。
  let sections = [];
  if (ACTIVE_PLATFORM === "all") {
    scopedOrder.forEach((pid) => {
      const fam = familyTabsOf(pid);
      if (!fam) {
        const sec = buildSec(pid);
        if (sec.totalCount > 0) sections.push(sec);
        return;
      }
      const tabs = fam.map((m) => {
        const sec = buildSec(m);
        return { pid: m, label: FAMILY_TAB_LABEL[m] || sec.cg?.label || sec.meta.label, count: sec.totalCount, sec };
      });
      tabs.forEach((t) => {
        if (t.count > 0) sections.push({ ...t.sec, family: { id: pid, tabs, active: t.pid } });
      });
    });
  } else {
    sections = scopedOrder.map((pid) => {
      const fam = familyTabsOf(pid);
      if (!fam) return buildSec(pid);
      const tabs = fam.map((m) => {
        const sec = buildSec(m);
        return { pid: m, label: FAMILY_TAB_LABEL[m] || sec.cg?.label || sec.meta.label, count: sec.totalCount, sec };
      });
      const active = tabs.some((t) => t.pid === CBWB_TAB) ? CBWB_TAB : tabs[0].pid;
      const cur = tabs.find((t) => t.pid === active).sec;
      return { ...cur, family: { id: pid, tabs, active } };
    });
  }

  // 统计只计入每个分组当前展示的平台，避免合并平台重复计数
  const allCards = [];
  sections.forEach(({ mAll, cAll, meta }) => {
    mAll.forEach((a) => {
      const cd = a.credit_detail || {};
      allCards.push({ failed: a.status === "invalid", remaining: cd.total != null ? cd.total : (typeof a.credits === "number" ? a.credits : null),
        total: cd.total_amount != null ? cd.total_amount : (cd.total != null ? cd.total : null), next_expiry: creditEarliestExpiry(cd), name: a.name, plabel: meta.label });
    });
    cAll.forEach((a) => {
      allCards.push({ failed: ["failed", "error", "invalid"].includes(a.status) || ["error", "invalid"].includes(a.quota_status), remaining: a.remaining, total: a.total, next_expiry: a.next_expiry, name: a.name, plabel: meta.label });
    });
  });

  // 头部标题：WorkBuddy 系列合并为下拉筛选，其它平台保持普通标题
  const activeMeta = ACTIVE_PLATFORM === "all" ? null : platformMetaOf(ACTIVE_PLATFORM);
  const activeFam = sections.find((s) => s.family && s.family.id === ACTIVE_PLATFORM)?.family || null;
  if (activeFam) {
    renderAccTitleBox(true, activeFam.active);
  } else {
    renderAccTitleBox(false, "", activeMeta ? activeMeta.label : "账号管理", ACTIVE_PLATFORM);
  }

  // 顶部统计（沿用额度监控的 4 张卡，按所选平台范围统计，不受平台内搜索影响）
  const avail = allCards.filter((a) => !a.failed);
  const withNum = avail.filter((a) => a.remaining != null);
  const totalRemain = withNum.reduce((s, a) => s + (a.remaining || 0), 0);
  const totalCap = withNum.reduce((s, a) => s + (a.total || a.remaining || 0), 0);
  let next = null;
  allCards.forEach((a) => { const d = parseDate(a.next_expiry); if (d && (!next || d < next.d)) next = { d, a }; });
  const nextDays = next ? daysUntil(next.a.next_expiry) : null;
  const nextDayTxt = next ? (nextDays == null ? "" : nextDays < 0 ? "已到期" : nextDays === 0 ? "今天到期" : `还有 ${nextDays} 天`) : "—";
  const pfCovered = sections.filter((s) => s.totalCount > 0).length;
  $("#acc-stats").innerHTML = `
    <div class="stat q-stat"><div class="ico accent">💎</div><div><div class="k">剩余总额度</div><div class="v">${withNum.length ? fmtNum(totalRemain) : "—"}</div><div class="h">${totalCap ? `约占总额度 ${Math.round(totalRemain / totalCap * 100)}%` : "仅统计有余额的账号"}</div></div></div>
    <div class="stat q-stat"><div class="ico ok">✅</div><div><div class="k">可用账号</div><div class="v">${avail.length}<span class="v-sub"> / ${allCards.length}</span></div><div class="h">${avail.length} 个正常${allCards.length - avail.length ? ` · ${allCards.length - avail.length} 个异常` : " · 全部正常"}</div></div></div>
    <div class="stat q-stat"><div class="ico gap">🧩</div><div><div class="k">覆盖平台</div><div class="v">${pfCovered}</div><div class="h">按平台分组展示</div></div></div>
    <div class="stat q-stat"><div class="ico warn">⏰</div><div><div class="k">最近到期</div><div class="v">${next ? String(next.a.next_expiry).slice(5, 16) : "—"}</div><div class="h">${next ? `${esc(next.a.plabel)} · ${esc(next.a.name)} · ${nextDayTxt}` : "暂无到期信息"}</div></div></div>`;

  const managedCardHtml = (a) => {
    const meta = platformMetaOf(a.platform);
    const passed = a.passed;
    const invalid = a.status === "invalid";
    const paused = !a.enabled;
    const statusCls = invalid ? "bad" : paused ? "gray" : passed ? "ok" : "todo";
    const statusTxt = invalid ? "登录失效" : paused ? "已暂停" : passed ? "今日已签" : "待签到";
    const cd = a.credit_detail;
    const planRaw = cleanPlanText(cd?.plan || "");
    const planBadge = planRaw ? `<span class="tier-badge ${planBadgeClass(planRaw, cd?.plan_style)}">${esc(planRaw)}</span>` : "";
    const total = cd?.total != null ? cd.total : (typeof a.credits === "number" ? a.credits : null);
    const totalCap = cd?.total_amount != null ? cd.total_amount : total;
    const pct = total != null && totalCap ? Math.min(100, Math.max(0, Math.round(total / totalCap * 100))) : null;
    const pctCls = pct == null ? "" : pct >= 50 ? "ok" : pct >= 20 ? "warn" : "bad";
    const exp = creditEarliestExpiry(cd);
    const mReset = monthlySpan(cd?.monthly).reset;
    const expIsReset = !!(exp && mReset && String(exp).slice(0, 16) === String(mReset).slice(0, 16));
    const dleft = daysUntil(exp);
    const expCls = dleft != null && dleft >= 0 && dleft <= 2 ? "soon" : "";
    const expTxt = exp
      ? `${expIsReset ? "重置" : "到期"} ${esc(exp.slice(5, 10))}${dleft != null ? ` · ${dleft < 0 ? "已过期" : dleft === 0 ? "今天" : dleft + " 天后"}` : ""}`
      : (total != null ? "无固定到期时间" : "");
    const dispName = a.alias || a.name || "TRAE 账号";
    const isCurrent = !!a.current;
    const canSwitch = SWITCH_PLATFORMS.includes(a.platform) && !isCurrent && !!a.id;
    const syncHint = SESSION_SYNC_SWITCH_PLATFORMS.includes(a.platform) ? "并同步本地会话" : "";
    const openTitle = canSwitch
      ? `打开并切换到「${dispName}」（写入客户端登录态${syncHint}）`
      : `打开 ${appDisplayName(a.platform) || meta.label}`;
    const curBadge = isCurrent ? `<span class="cur-badge" title="本机客户端当前正在使用的账号">当前使用</span>` : "";
    return `<div class="q-card q-card-managed ${invalid ? "bad" : ""}${isCurrent ? " q-card-current" : ""}" data-id="${a.id}">
      <div class="q-top">
        ${cardAvatarHtml(a.platform, meta, dispName)}
        <div class="q-id">
          <div class="q-name-line"><span class="q-name" title="${esc(a.alias && a.name ? dispName + "（原 " + a.name + "）" : dispName)}">${esc(dispName)}</span>${curBadge}${accTagsHtml(a)}${planBadge}<button class="q-name-edit" type="button" data-act="rename-account" data-kind="managed" data-pf="${esc(a.platform)}" data-acc="${esc(a.id)}" data-name="${esc(a.name || "")}" data-alias="${esc(a.alias || "")}" data-tag="${esc(a.tag || "")}" data-tags="${esc((a.tags || (a.tag ? [a.tag] : [])).join(","))}" title="重命名 / 设置标签">${PENCIL_SVG}</button></div>
          <div class="q-sub" title="${esc(meta.label)} · ID ${esc(a.uid || "—")}">${esc(meta.label)} · ${esc(a.uid || "—")}</div>
        </div>
        ${pct != null ? `<span class="q-pct ${pctCls}">${pct}%</span>` : `<span class="status-pill ${statusCls}"><i></i>${statusTxt}</span>`}
      </div>
      ${invalid
        ? `<div class="q-nodata">登录已失效，请重新登录后刷新额度</div>`
        : total != null ? `<div class="q-amount"><b>${fmtC(total)}</b><span>/ ${fmtC(totalCap)}</span></div>
      <div class="bar"><div class="fill ${pctCls}" style="width:${pct ?? 0}%"></div></div>` : `<div class="q-nodata">积分尚未获取，点底部刷新按钮重试</div>`}
      ${!invalid && isTraePlatform(a.platform) ? traeQuotaMetaHtml(a) : ""}
      ${invalid ? `<div class="q-reauth-row"><button class="btn primary q-reauth-btn" type="button" data-act="relogin" data-pf="${esc(a.platform)}">${KEY_SVG}<span>重新登录</span></button><span class="q-reauth-tip">${esc(meta.label)} 登录已失效</span></div>` : `${monthlyStripHtml(cd?.monthly)}${!cd?.monthly && a.reset_at ? resetRowHtml(a.reset_at) : ""}
      <div class="q-foot">
        <span class="q-exp ${expCls}">${expTxt || " "}</span>
        <span class="status-pill ${statusCls}"><i></i>${statusTxt}</span>
      </div>`}
      <div class="m-actions">
        <button class="m-detail-btn" type="button" data-act="credit-detail" title="查看额度明细">${RO_DETAIL_SVG}<span>额度明细</span></button>
        <div class="card-actions">
          <button class="card-action-btn success" type="button" data-act="open-app" data-pf="${esc(a.platform)}"${canSwitch ? ` data-acc="${esc(a.id)}" data-name="${esc(dispName)}"` : ""} title="${esc(openTitle)}">${PLAY_SVG}</button>
          <button class="card-action-btn" type="button" data-act="credits" title="刷新额度与签到状态">${REFRESH_SVG}</button>
          ${invalid
            ? ""
            : `<button class="card-action-btn ${passed ? "done" : ""}" type="button" data-act="checkin-history" data-kind="managed" data-pf="${esc(a.platform)}" data-acc="${esc(a.id)}" data-name="${esc(a.name || "")}" title="${passed ? "今日已签到 · 查看签到记录" : "查看签到记录 / 立即签到"}">${CAL_SVG}</button>`}
          <button class="card-action-btn danger" type="button" data-act="delete" title="删除账号">${TRASH_SVG}</button>
        </div>
      </div>
    </div>`;
  };

  const readOnlyCardHtml = (a, cg, meta, pid) => {
    const invalid = a.status === "invalid" || a.quota_status === "invalid" || a.checkin?.status === "invalid";
    const failed = !invalid && (a.status === "failed" || a.status === "error" || a.quota_status === "error");
    const hasNum = !invalid && a.remaining != null;
    const total = a.total != null ? a.total : null;
    const pct = hasNum && total ? Math.min(100, Math.max(0, Math.round(a.remaining / total * 100))) : null;
    const pctCls = pct == null ? "" : pct >= 50 ? "ok" : pct >= 20 ? "warn" : "bad";
    const dleft = daysUntil(a.next_expiry);
    const expCls = dleft != null && dleft >= 0 && dleft <= 2 ? "soon" : "";
    const expEst = !!(a.next_expiry && (a.packages || []).some((p) =>
      p.expire_estimated && p.expire_at && String(p.expire_at).slice(0, 10) === String(a.next_expiry).slice(0, 10)));
    const expRule = (a.packages || []).find((p) => !p.expire_at && p.group && /有效期|永久|周期|企业/.test(p.group))?.group || "";
    const mReset = monthlySpan(a.monthly, a.packages).reset;
    const expIsReset = !!(a.next_expiry && mReset && String(a.next_expiry).slice(0, 16) === String(mReset).slice(0, 16));
    const expTxt = invalid ? "" : a.next_expiry
      ? `${expIsReset ? "重置" : (expEst ? "预计到期" : "到期")} ${esc(String(a.next_expiry).slice(5, 16))}${dleft != null ? ` · ${dleft < 0 ? "已过期" : dleft === 0 ? "今天" : dleft + " 天后"}` : ""}`
      : (hasNum ? (expRule || "无固定到期时间") : "");
    const ck = readOnlyCheckinState(a, pid);
    const ckAct = roCheckinAction(pid, a);
    const canReauth = invalid && isReauthPlatform(pid);
    const site = PLATFORM_SITE[pid] || "";
    const dispName = a.alias || a.name || "—";
    const ckDone = ["success", "already_checked"].includes(a.checkin?.status);
    const isCurrent = !!a.current;
    const canSwitch = SWITCH_PLATFORMS.includes(pid) && !isCurrent && !!a.id;
    const syncHint = SESSION_SYNC_SWITCH_PLATFORMS.includes(pid) ? "并同步本地会话" : "";
    const openTitle = canSwitch
      ? `打开并切换到「${dispName}」（写入客户端登录态${syncHint}）`
      : `打开 ${appDisplayName(pid) || cg?.label || meta.label}`;
    const curBadge = isCurrent ? `<span class="cur-badge" title="本机客户端当前正在使用的账号">当前使用</span>` : "";
    return `<div class="q-card q-card-managed q-card-ro ${invalid || failed ? "bad" : ""}${isCurrent ? " q-card-current" : ""}">
      <div class="q-top">
        ${cardAvatarHtml(pid, meta, dispName)}
        <div class="q-id">
          <div class="q-name-line"><span class="q-name" title="${esc(a.alias && a.name ? dispName + "（原 " + a.name + "）" : dispName)}">${esc(dispName)}</span>${curBadge}${accTagsHtml(a)}${cleanPlanText(a.plan) ? `<span class="tier-badge ${planBadgeClass(a.plan, a.plan_style)}">${esc(cleanPlanText(a.plan))}</span>` : ""}<button class="q-name-edit" type="button" data-act="rename-account" data-kind="ro" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" data-alias="${esc(a.alias || "")}" data-tag="${esc(a.tag || "")}" data-tags="${esc((a.tags || (a.tag ? [a.tag] : [])).join(","))}" title="重命名 / 设置标签">${PENCIL_SVG}</button></div>
          <div class="q-sub">${esc(cg?.label || meta.label)}</div>
        </div>
        ${invalid ? `<span class="status-pill bad"><i></i>登录失效</span>` : failed ? `<span class="status-pill bad"><i></i>查询失败</span>` : pct != null ? `<span class="q-pct ${pctCls}">${pct}%</span>` : (!hasNum ? `<span class="status-pill gray"><i></i>无余额数据</span>` : "")}
      </div>
      ${invalid || failed ? `<div class="q-nodata q-ro-err">${invalid ? "该账号登录已失效，请重新授权后恢复额度查询" : "额度查询失败，请稍后重试"}</div>` : ""}
      ${canReauth ? `<div class="q-reauth-row"><button class="btn primary q-reauth-btn" type="button" data-act="reauth" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(dispName)}">${KEY_SVG}<span>重新授权</span></button><span class="q-reauth-tip">使用原账号完成官方授权</span></div>` : ""}
      ${hasNum ? `<div class="q-amount"><b>${fmtNum(a.remaining)}</b>${total != null ? `<span>/ ${fmtNum(total)}</span>` : `<span class="q-amount-sub">可用额度</span>`}</div>
      ${pct != null ? `<div class="bar"><div class="fill ${pctCls}" style="width:${pct}%"></div></div>` : ""}` : (canReauth ? "" : `<div class="q-nodata">${invalid || failed ? "暂时拿不到额度信息" : "该平台暂不返回积分余额"}</div>`)}
      ${!invalid ? monthlyStripHtml(a.monthly, a.packages) : ""}
      ${!invalid && !a.monthly && a.reset_at ? resetRowHtml(a.reset_at) : ""}
      ${!invalid && a.plan_note ? `<div class="q-plan-note">${esc(a.plan_note)}</div>` : ""}
      <div class="q-foot">
        <span class="q-exp ${expCls}">${expTxt || " "}</span>
        ${invalid ? "" : `<span class="status-pill ${ck.cls}" title="${a.checkin_supported ? "今日签到状态" : "该平台暂无签到"}"><i></i>${ck.txt}</span>`}
      </div>
      <div class="m-actions">
        <button class="m-detail-btn" type="button" data-act="ro-detail" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" title="查看额度明细">${RO_DETAIL_SVG}<span>额度明细</span></button>
        <div class="card-actions">
          <button class="card-action-btn success" type="button" data-act="open-app" data-pf="${esc(pid)}"${canSwitch ? ` data-acc="${esc(a.id)}" data-name="${esc(dispName)}"` : ""} title="${esc(openTitle)}">${PLAY_SVG}</button>
          <button class="card-action-btn" type="button" data-act="ro-refresh" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" title="刷新额度与签到状态">${REFRESH_SVG}</button>
          ${invalid
            ? `<button class="card-action-btn warn" type="button" disabled title="登录已失效，请重新登录对应客户端">${CAL_SVG}</button>`
            : `<button class="card-action-btn ${ckAct.cls}" type="button" data-act="${ckAct.act}" data-kind="ro" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" title="${esc(ckAct.title)}">${CAL_SVG}</button>`}
          <button class="card-action-btn danger" type="button" data-act="ro-hide" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" title="从列表移除">${TRASH_SVG}</button>
        </div>
      </div>
    </div>`;
  };

  const sectionHtml = (sec) => {
    const { pid, meta, cg, mAll, cAll, mList, cList, kw, flt, totalCount, family } = sec;
    const secId = family ? (ACTIVE_PLATFORM === "all" ? `${family.id}-${family.active}` : family.id) : pid;
    const titleMeta = family ? platformMetaOf(family.active) : meta;
    const titleText = family
      ? (family.tabs.find((t) => t.pid === family.active)?.label || titleMeta.label)
      : (cg?.label || meta.label);
    const shown = mList.length + cList.length;
    const sortKey = PF_SORT[pid] || "default";
    const sortItems = [
      ...mList.map((a) => ({
        kind: "m", a,
        current: !!a.current,
        rem: a.credit_detail?.total != null ? a.credit_detail.total : null,
        exp: creditEarliestExpiry(a.credit_detail),
        done: !!a.passed,
        name: a.alias || a.name || "",
        plan: cleanPlanText(a.credit_detail?.plan || a.plan || ""),
        last: Number(a.last_used || 0),
      })),
      ...cList.map((a) => {
        const bad = ["invalid", "error", "failed"].includes(a.status) || ["error", "invalid"].includes(a.quota_status);
        return {
          kind: "c", a,
          current: !!a.current,
          rem: bad ? null : (a.remaining != null ? a.remaining : null),
          exp: bad ? null : (a.next_expiry || null),
          done: ["success", "already_checked", "inactive"].includes(a.checkin?.status),
          name: a.alias || a.name || "",
          plan: cleanPlanText(a.plan || ""),
          last: Number(a.last_used || 0),
        };
      }),
    ];
    const ts = (v) => { const d = parseDate(v); return d ? d.getTime() : null; };
    const numCmp = (av, bv, desc) => {
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return desc ? bv - av : av - bv;
    };
    sortItems.sort((x, y) => {
      // 当前客户端正在使用的账号始终排在最前，其余再按所选规则排序
      if (x.current !== y.current) return x.current ? -1 : 1;
      let r = 0;
      if (sortKey === "rem_desc") r = numCmp(x.rem, y.rem, true);
      else if (sortKey === "rem_asc") r = numCmp(x.rem, y.rem, false);
      else if (sortKey === "exp_asc") r = numCmp(ts(x.exp), ts(y.exp), false);
      else if (sortKey === "exp_desc") r = numCmp(ts(x.exp), ts(y.exp), true);
      else if (sortKey === "todo") r = x.done === y.done ? numCmp(x.rem, y.rem, true) : (x.done ? 1 : -1);
      else if (sortKey === "last_used") r = numCmp(x.last, y.last, true);
      else if (sortKey === "plan") r = String(x.plan).localeCompare(String(y.plan), "zh-Hans-CN", { numeric: true, sensitivity: "base" });
      else if (sortKey === "name") r = String(x.name).localeCompare(String(y.name), "zh-Hans-CN", { numeric: true, sensitivity: "base" });
      if (r !== 0) return r;
      return x.kind === y.kind ? 0 : (x.kind === "m" ? -1 : 1);
    });
    const renderSortedItem = (it) => it.kind === "m"
      ? managedCardHtml(it.a) : readOnlyCardHtml(it.a, cg, meta, pid);
    const isTrae = isTraePlatform(pid);
    const tblView = isTrae || pid === "minimaxcode";
    const viewMode = tblView && PF_VIEW[pid] === "table" ? "table" : "card";
    const grouped = (() => {
      if (PF_GROUP[pid] !== "tag") return null;
      const groups = new Map();
      sortItems.forEach((it) => {
        const rawTags = it.a?.tags || (it.a?.tag ? [it.a.tag] : []);
        const tags = [...new Set(rawTags.map((tag) => String(tag || "").trim()).filter(Boolean))];
        (tags.length ? tags : ["未分组"]).forEach((tag) => {
          if (!groups.has(tag)) groups.set(tag, []);
          groups.get(tag).push(it);
        });
      });
      const ordered = [...groups.keys()].sort((left, right) => {
        if (left === "未分组") return -1;
        if (right === "未分组") return 1;
        return left.localeCompare(right, "zh-Hans-CN", { numeric: true, sensitivity: "base" });
      });
      return ordered.map((tag) => ({ tag, items: groups.get(tag) }));
    })();
    const cards = grouped
      ? grouped.map(({ tag, items }) => `<div class="pf-tag-group">
        <div class="pf-tag-head"><span>${esc(tag)}</span><b>${items.length}</b></div>
        <div class="pf-tag-grid">${items.map(renderSortedItem).join("")}</div>
      </div>`).join("")
      : sortItems.map(renderSortedItem).join("");
    const traeTableRow = (it) => {
      const a = it.a;
      const isM = it.kind === "m";
      const invalid = isM
        ? a.status === "invalid"
        : (a.status === "invalid" || a.quota_status === "invalid" || a.checkin?.status === "invalid");
      const failed = !isM && !invalid
        && (a.status === "failed" || a.status === "error" || a.quota_status === "error");
      const isCurrent = !!a.current;
      const dispName = a.alias || a.name || (isM ? "TRAE 账号" : "—");
      const planRaw = cleanPlanText(isM ? (a.credit_detail?.plan || a.plan || "") : (a.plan || ""));
      const planBadge = planRaw
        ? `<span class="tier-badge ${planBadgeClass(planRaw, isM ? a.credit_detail?.plan_style : a.plan_style)}">${esc(planRaw)}</span>`
        : `<span class="tt-muted">—</span>`;
      const curBadge = isCurrent ? `<span class="cur-badge" title="本机客户端当前正在使用的账号">当前使用</span>` : "";
      const renameBtn = `<button class="q-name-edit" type="button" data-act="rename-account" data-kind="${isM ? "managed" : "ro"}" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" data-alias="${esc(a.alias || "")}" data-tag="${esc(a.tag || "")}" data-tags="${esc((a.tags || (a.tag ? [a.tag] : [])).join(","))}" title="重命名 / 设置标签">${PENCIL_SVG}</button>`;
      const canSwitch = SWITCH_PLATFORMS.includes(pid) && !isCurrent && !!a.id;
      const syncHint = SESSION_SYNC_SWITCH_PLATFORMS.includes(pid) ? "并同步本地会话" : "";
      const openTitle = canSwitch
        ? `打开并切换到「${dispName}」（写入客户端登录态${syncHint}）`
        : `打开 ${appDisplayName(pid) || cg?.label || meta.label}`;
      let quotaHtml, statusHtml, actsHtml;
      if (isM) {
        const passed = a.passed;
        const paused = !a.enabled;
        const ckCls = invalid ? "bad" : paused ? "gray" : passed ? "ok" : "todo";
        const ckTxt = invalid ? "登录失效" : paused ? "已暂停" : passed ? "今日已签" : "待签到";
        quotaHtml = invalid
          ? `<span class="tt-muted">登录已失效，请重新登录后刷新额度</span>`
          : (traeQuotaMetaHtml(a, true)
            || (it.rem != null ? `<div class="trae-quota-main">剩余 ${fmtC(it.rem)}</div>`
              : `<span class="tt-muted">积分尚未获取</span>`));
        statusHtml = `<span class="status-pill ${ckCls}"><i></i>${ckTxt}</span>`;
        actsHtml = `<button class="m-detail-btn" type="button" data-act="credit-detail" title="查看额度明细">${RO_DETAIL_SVG}<span>额度明细</span></button>
          <div class="card-actions">
            <button class="card-action-btn success" type="button" data-act="open-app" data-pf="${esc(pid)}"${canSwitch ? ` data-acc="${esc(a.id)}" data-name="${esc(dispName)}"` : ""} title="${esc(openTitle)}">${PLAY_SVG}</button>
            <button class="card-action-btn" type="button" data-act="credits" title="刷新额度与签到状态">${REFRESH_SVG}</button>
            ${invalid ? "" : `<button class="card-action-btn ${passed ? "done" : ""}" type="button" data-act="checkin-history" data-kind="managed" data-pf="${esc(pid)}" data-acc="${esc(a.id)}" data-name="${esc(a.name || "")}" title="${passed ? "今日已签到 · 查看签到记录" : "查看签到记录 / 立即签到"}">${CAL_SVG}</button>`}
            <button class="card-action-btn danger" type="button" data-act="delete" title="删除账号">${TRASH_SVG}</button>
          </div>`;
      } else {
        const ck = readOnlyCheckinState(a, pid);
        const ckAct = roCheckinAction(pid, a);
        const hasNum = !invalid && a.remaining != null;
        quotaHtml = invalid ? `<span class="tt-muted">登录已失效</span>`
          : failed ? `<span class="tt-muted">额度查询失败</span>`
            : hasNum
              ? `<div class="trae-quota-main">剩余 ${fmtNum(a.remaining)}${a.total != null ? ` / ${fmtNum(a.total)}` : ""}</div>`
              : `<span class="tt-muted">无余额数据</span>`;
        statusHtml = invalid ? `<span class="status-pill bad"><i></i>登录失效</span>`
          : failed ? `<span class="status-pill bad"><i></i>查询失败</span>`
            : `<span class="status-pill ${ck.cls}" title="${a.checkin_supported ? "今日签到状态" : "该平台暂无签到"}"><i></i>${ck.txt}</span>`;
        actsHtml = `<button class="m-detail-btn" type="button" data-act="ro-detail" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" title="查看额度明细">${RO_DETAIL_SVG}<span>额度明细</span></button>
          <div class="card-actions">
            <button class="card-action-btn success" type="button" data-act="open-app" data-pf="${esc(pid)}"${canSwitch ? ` data-acc="${esc(a.id)}" data-name="${esc(dispName)}"` : ""} title="${esc(openTitle)}">${PLAY_SVG}</button>
            <button class="card-action-btn" type="button" data-act="ro-refresh" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" title="刷新额度与签到状态">${REFRESH_SVG}</button>
            ${invalid
              ? `<button class="card-action-btn warn" type="button" disabled title="登录已失效，请重新登录对应客户端">${CAL_SVG}</button>`
              : `<button class="card-action-btn ${ckAct.cls}" type="button" data-act="${ckAct.act}" data-kind="ro" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" title="${esc(ckAct.title)}">${CAL_SVG}</button>`}
            <button class="card-action-btn danger" type="button" data-act="ro-hide" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.name || "")}" title="从列表移除">${TRASH_SVG}</button>
          </div>`;
      }
      const rowCls = [isCurrent ? "is-current" : "", invalid || failed ? "is-bad" : ""].filter(Boolean).join(" ");
      return `<tr class="${rowCls}" data-id="${esc(a.id || "")}">
        <td class="tt-acc"><div class="tt-acc-in">
          ${cardAvatarHtml(pid, meta, dispName)}
          <div class="tt-acc-txt">
            <div class="tt-acc-name"><span class="q-name" title="${esc(a.alias && a.name ? dispName + "（原 " + a.name + "）" : dispName)}">${esc(dispName)}</span>${curBadge}${accTagsHtml(a)}${renameBtn}</div>
            <div class="tt-acc-sub" title="${esc(meta.label)} · ID ${esc(a.uid || "—")}">${esc(meta.label)} · ${esc(a.uid || "—")}</div>
          </div>
        </div></td>
        <td class="tt-plan">${planBadge}</td>
        <td class="tt-quota">${quotaHtml}</td>
        <td class="tt-used" title="${a.last_used ? esc(new Date(Number(a.last_used) * 1000).toLocaleString()) : ""}">${esc(fmtLastUsed(it.last || a.last_used))}</td>
        <td class="tt-status">${statusHtml}</td>
        <td class="tt-acts"><div class="tt-acts-in">${actsHtml}</div></td>
      </tr>`;
    };
    const cOk = cAll.filter((a) => !["invalid", "error", "failed"].includes(a.status) && !["error", "invalid"].includes(a.quota_status));
    const cap = mAll.reduce((s, a) => s + (a.credit_detail?.total != null ? a.credit_detail.total : 0), 0)
      + cOk.reduce((s, a) => s + (a.remaining != null ? a.remaining : 0), 0);
    const expireToday = mAll.reduce((s, a) => s + creditExpireToday(a.credit_detail), 0)
      + cOk.reduce((s, a) => s + roExpireToday(a), 0);
    const wbPlat = WB_CHECKIN_PLATFORMS.includes(pid);
    const platformLabel = cg?.label || meta.label;
    let gridInner;
    if (viewMode === "table" && sortItems.length) {
      const tbody = grouped
        ? grouped.map(({ tag, items }) => `<tr class="trae-table-group"><td colspan="6"><div class="pf-tag-head"><span>${esc(tag)}</span><b>${items.length}</b></div></td></tr>${items.map(traeTableRow).join("")}`).join("")
        : sortItems.map(traeTableRow).join("");
      gridInner = `<div class="trae-table-wrap"><table class="trae-table">
        <thead><tr><th class="tt-acc">账号</th><th class="tt-plan">套餐</th><th class="tt-quota">额度</th><th class="tt-used">最近使用</th><th class="tt-status">状态</th><th class="tt-acts">操作</th></tr></thead>
        <tbody>${tbody}</tbody>
      </table></div>`;
    } else if (cards) gridInner = cards;
    else if ((kw || (flt && flt !== "all") || (tblView && (PF_TRAE_PLAN[pid] || PF_TRAE_VALID[pid]))) && totalCount > 0) gridInner = `<div class="acc-empty small">${kw ? `没有匹配「${esc(PF_SEARCH[pid] || "")}」的账号` : "当前筛选下没有账号"}</div>`;
    else if (isTrae && ACTIVE_PLATFORM !== "all") gridInner = `<div class="add-card" id="add-card-inline"><span class="add-plus">+</span><span class="add-t">添加新账号</span><span class="add-s">打开登录弹窗，支持官方授权 / 本机导入 / JSON 导入</span></div>`;
    else if (!isTrae && totalCount === 0) gridInner = `<div class="acc-empty small">还没有「${esc(platformLabel)}」账号，点下方工具栏「+」打开客户端登录后，再点刷新即可同步过来。</div>`;
    else gridInner = "";
    const canAdd = true;
    const allDone = mAll.length > 0 && mAll.every((a) => a.passed);
    const mmPlat = pid === "minimaxcode";
    const roAllDone = (platPid) => {
      const grp = (OV?.accounts || []).find((g) => g.platform === platPid);
      const list = (grp?.accounts || []).filter((a) => !mAll.some((m) => m.name === a.name));
      return list.length > 0 && list.every((a) => { const st = a.checkin?.status; return st === "success" || st === "already_checked" || st === "inactive"; });
    };
    const wbDone = wbPlat && roAllDone(pid);
    const mmDone = mmPlat && roAllDone(pid);
    const ckEnabled = isTrae ? mAll.length > 0 : totalCount > 0;
    const ckTitle = !ckEnabled ? "该平台暂无账号"
      : isTrae ? (allDone ? "今日已完成签到" : "一键签到该平台账号")
      : wbPlat ? (wbDone ? "今日已全部签到" : "一键签到该平台账号（直接调用官方签到接口）")
      : mmPlat ? (mmDone ? "今日已全部签到" : "一键签到该平台账号（直接调用官方签到接口）")
      : "查看该平台签到情况";
    const pfActs = `<div class="pf-acts">
      <button class="pf-act primary" type="button" data-act="pf-add" data-pf="${esc(pid)}" title="添加账号：登录、本机 / Cockpit 导入或 JSON 导入">${PLUS_SVG}</button>
      <button class="pf-act ${(allDone || wbDone || mmDone) ? "done" : ""}" type="button" data-act="pf-checkin" data-pf="${esc(pid)}" title="${esc(ckTitle)}">${CAL_SVG}</button>
      <button class="pf-act" type="button" data-act="pf-refresh" data-pf="${esc(pid)}" title="${isTrae ? "刷新积分与额度" : "刷新额度与签到状态"}">${REFRESH_SVG}</button>
      ${(isTraeCnPlatform(pid) || pid === "minimaxcode") ? `<button class="pf-act" type="button" data-act="trae-auto-checkin" data-pf="${esc(pid)}" title="${pid === "minimaxcode" ? "MiniMax 自动签到配置与运行记录" : "TRAE 自动签到配置与运行记录"}">${RESET_CLOCK_SVG}</button>` : ""}
      <button class="pf-act" type="button" data-act="pf-settings" data-pf="${esc(pid)}" title="平台设置（应用路径检测等）">${GEAR_SVG}</button>
      ${(family && ["workbuddy", "codebuddy_cn"].includes(family.active)) ? `<span class="pf-sep"></span><button class="pf-act" type="button" data-act="pf-account-sync" data-pf="${esc(family.active)}" title="账号互转：同步到 ${family.active === "workbuddy" ? "WorkBuddy Code 国内版" : "WorkBuddy 国内版"}">${SYNC_SVG}</button>` : `<span class="pf-sep"></span>`}
      <button class="pf-act" type="button" data-act="pf-export" data-pf="${esc(pid)}" ${totalCount ? "" : "disabled"} title="导出该平台账号 JSON">${EXPORT_SVG}</button>
      <button class="pf-act" type="button" data-act="pf-batch-remove" data-pf="${esc(pid)}" ${totalCount ? "" : "disabled"} title="批量移除账号">${TRASH_SVG}</button>
    </div>`;
    const doneCount = mAll.filter((a) => a.passed).length + cAll.filter((a) => ["success", "already_checked", "inactive"].includes(a.checkin?.status)).length;
    const todoCount = totalCount - doneCount;
    const curFlt = flt || "all";
    const isFiltering = !!kw || curFlt !== "all";
    const chipRow = totalCount > 0 ? `<div class="pf-chips" role="group" aria-label="按今日签到状态筛选">
        <button class="pf-chip ${curFlt === "all" ? "on" : ""}" type="button" data-pf-filter="all" data-pf="${esc(pid)}">全部 <b>${totalCount}</b></button>
        <button class="pf-chip ${curFlt === "done" ? "on" : ""}" type="button" data-pf-filter="done" data-pf="${esc(pid)}">已签到 <b>${doneCount}</b></button>
        <button class="pf-chip ${curFlt === "todo" ? "on" : ""}" type="button" data-pf-filter="todo" data-pf="${esc(pid)}">未签到 <b>${todoCount}</b></button>
      </div>` : "";
    const statsRow = totalCount > 0 ? `<span class="q-sum">剩余合计 <b>${fmtNum(cap)}</b></span><span class="q-sum q-sum-exp ${expireToday > 0 ? "hot" : ""}" title="当日过期：今天到期且当前仍可用的积分合计"><span class="q-sum-lb">当日过期</span><b>${fmtC(expireToday)}</b></span>` : "";
    const traePlans = [...new Set(mAll.concat(cAll).map((a) => cleanPlanText(
      a.credit_detail?.plan || a.plan || ""
    )).filter(Boolean))].sort((left, right) =>
      left.localeCompare(right, "zh-Hans-CN", { numeric: true, sensitivity: "base" }));
    const curPlan = PF_TRAE_PLAN[pid] || "";
    const curValid = PF_TRAE_VALID[pid] || "";
    const traeFilters = tblView ? `
      ${traePlans.length ? `<label class="pf-select" title="按套餐筛选"><select data-pf-plan="${esc(pid)}" aria-label="按套餐筛选">
        <option value="">全部套餐</option>
        ${traePlans.map((plan) => `<option value="${esc(plan)}" ${curPlan === plan ? "selected" : ""}>${esc(plan)}</option>`).join("")}
      </select></label>` : ""}
      <label class="pf-select" title="按账号有效性筛选"><select data-pf-valid="${esc(pid)}" aria-label="按账号有效性筛选">
        <option value="" ${!curValid ? "selected" : ""}>全部状态</option>
        <option value="valid" ${curValid === "valid" ? "selected" : ""}>仅正常账号</option>
        <option value="invalid" ${curValid === "invalid" ? "selected" : ""}>仅失效账号</option>
      </select></label>` : "";
    const hasTags = mAll.concat(cAll).some((a) =>
      (a.tags || (a.tag ? [a.tag] : [])).some((tag) => String(tag || "").trim()));
    const groupCtl = hasTags ? `<label class="pf-select" title="账号分组"><select data-pf-group="${esc(pid)}" aria-label="账号分组">
      <option value="" ${PF_GROUP[pid] !== "tag" ? "selected" : ""}>不分组</option>
      <option value="tag" ${PF_GROUP[pid] === "tag" ? "selected" : ""}>按标签分组</option>
    </select></label>` : "";
    const sortCtl = totalCount > 0 ? `<label class="pf-sort" title="排序方式">
          <svg viewBox="0 0 24 24"><path d="M7 4v16M7 20l-3-3M7 20l3-3M13 6h7M13 12h5M13 18h3"/></svg>
          <select data-pf-sort="${esc(pid)}" aria-label="排序方式">${PF_SORT_OPTS.map(([v, lb]) => `<option value="${v}" ${sortKey === v ? "selected" : ""}>${lb}</option>`).join("")}</select>
        </label>` : "";
    const viewSwitch = tblView ? `<div class="pf-viewswitch" role="group" aria-label="视图切换">
        <button class="pf-viewbtn ${viewMode === "card" ? "on" : ""}" type="button" data-pf-view="card" data-pf="${esc(pid)}" title="卡片视图" aria-label="卡片视图" aria-pressed="${viewMode === "card"}"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg></button>
        <button class="pf-viewbtn ${viewMode === "table" ? "on" : ""}" type="button" data-pf-view="table" data-pf="${esc(pid)}" title="列表视图" aria-label="列表视图" aria-pressed="${viewMode === "table"}"><svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></svg></button>
      </div>` : "";
    const toolRow = `<div class="pf-toolrow">
      <div class="pf-bar">
        <label class="pf-search pf-search-wide"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg><input type="search" data-pf-search="${esc(pid)}" placeholder="${totalCount > 0 ? "搜索账号名称、备注或 ID…" : "暂无账号可搜索"}" title="搜索 ${esc(meta.label)} 账号" value="${esc(PF_SEARCH[pid] || "")}" ${totalCount > 0 ? "" : "disabled"}></label>
        ${kw ? `<button class="pf-clear" type="button" data-pf-clear="${esc(pid)}">清除搜索</button>` : ""}
        ${sortCtl}
        ${traeFilters}
        ${groupCtl}
        ${viewSwitch}
        <div class="pf-bar-right">
          ${statsRow}
          ${pfActs}
        </div>
      </div>
    </div>`;
    return `<div class="q-section" id="pf-sec-${esc(secId)}">
      <div class="q-head">
        <h2 class="q-head-title">${logoHtml(family ? family.active : pid, (family ? platformMetaOf(family.active).mono : titleMeta.mono), titleMeta.color, "pn-mono q-pf")}${esc(titleText)}</h2>
        ${chipRow ? `<div class="q-head-right">${chipRow}</div>` : ""}
      </div>
      ${toolRow}
      <div class="q-grid q-grid-acc${viewMode === "table" ? " is-trae-table" : ""}">${gridInner}</div>
    </div>`;
  };

  let html = sections.filter((s) => ACTIVE_PLATFORM !== "all" || s.totalCount > 0).map(sectionHtml).join("");
  if (!html) {
    html = `<div class="acc-empty">还没有账号数据，点平台下方工具栏的刷新按钮同步账号与额度，或「+」添加 TRAE 账号。</div>`;
  }
  $("#account-grid").innerHTML = html;
}

/* ---------------- 导入 / 导出账号 ---------------- */
const IO_SECRET_KEYS = ["access_token", "refresh_token", "device_key", "access_key", "secret_key", "security_token", "login_context",
  "accessToken", "refreshToken", "token", "AccessToken", "RefreshToken", "Token", "idToken", "id_token",
  "cookie", "Cookie", "cookies", "Authorization", "authorization", "x-cloudide-token",
  "privateKeyPEM", "private_key_pem", "deviceKeyPair"];

function fmtSecDate(sec) {
  if (!sec) return "—";
  const d = new Date(sec * 1000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function fmtSecLeft(sec) {
  if (!sec) return "未知";
  const days = Math.ceil((sec * 1000 - Date.now()) / 86400000);
  if (days <= 0) return "已过期";
  return days >= 1 ? `剩 ${days} 天` : "不足 1 天";
}
function closeImport() {
  const m = $("#modal-import"); if (m) m.hidden = true;
  IMPORT_STATE = null;
}
function openJsonImportModal(pid) {
  const meta = platformMetaOf(pid || "trae_cn");
  const m = $("#modal-json-import"); if (!m) return;
  JSON_IMPORT_STATE = { platform: pid || "trae_cn" };
  $("#jsonimport-title").textContent = `JSON 导入 · ${meta.label}`;
  $("#jsonimport-sub").textContent = pid === "doubao"
    ? "输入或上传豆包 Cookie JSON（包含 sessionid 等），也支持直接粘贴 Cookie 字符串"
    : "输入或上传之前从 TokenDeck 导出的账号 JSON";
  const ta = $("#jsonimport-text"), errEl = $("#jsonimport-err"), btn = $("#jsonimport-btn");
  if (ta) ta.value = "";
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  if (btn) { btn.disabled = false; btn.textContent = "导入 JSON"; }
  const fi = $("#jsonimport-file");
  if (fi) fi.value = "";
  const fn = $("#jsonimport-file-name");
  if (fn) { fn.textContent = "选择或拖入 .json 文件，自动读取并导入"; fn.classList.remove("has-file"); }
  const drop = m.querySelector(".json-drop");
  if (drop) drop.classList.remove("dragover");
  m.hidden = false;
  setTimeout(() => { try { ta && ta.focus(); } catch (_) {} }, 50);
}

function handleJsonImportFile(file) {
  if (!file) return;
  const ta = $("#jsonimport-text"), errEl = $("#jsonimport-err"), fn = $("#jsonimport-file-name");
  if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
  if (file.size > 5 * 1024 * 1024) {
    if (errEl) { errEl.textContent = "JSON 文件过大（最大 5 MB）"; errEl.hidden = false; }
    return;
  }
  if (fn) { fn.textContent = `正在读取 ${file.name}…`; fn.classList.add("has-file"); }
  const read = () => {
    if (typeof file.text === "function") return file.text();
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = () => reject(new Error("读取文件失败"));
      fr.readAsText(file);
    });
  };
  read().then((text) => {
    if (!ta) return;
    const content = String(text || "");
    if (!content.trim()) {
      if (fn) fn.textContent = file.name;
      if (errEl) { errEl.textContent = `文件 ${file.name} 内容为空`; errEl.hidden = false; }
      return;
    }
    ta.value = content;
    if (fn) { fn.textContent = `已读取 ${file.name}，正在导入…`; fn.classList.add("has-file"); }
    return importJsonText().then(() => {
      if (fn && (JSON_IMPORT_STATE || null)) fn.textContent = `已读取 ${file.name}`;
    }).catch((err) => {
      if (errEl) { errEl.textContent = `导入 ${file.name} 失败：${err.message || err}`; errEl.hidden = false; }
      if (fn) fn.textContent = `已读取 ${file.name}`;
    });
  }).catch((err) => {
    if (fn) fn.textContent = file.name;
    if (errEl) { errEl.textContent = `读取 ${file.name} 失败：${err.message || err}`; errEl.hidden = false; }
  });
}
function closeJsonImportModal() {
  const m = $("#modal-json-import"); if (m) m.hidden = true;
  JSON_IMPORT_STATE = null;
}
function closeExport() {
  const m = $("#modal-export"); if (m) m.hidden = true;
  EXPORT_STATE = null;
}

async function openImportModal(pid, source = "local") {
  const meta = platformMetaOf(pid);
  const m = $("#modal-import"); if (!m) return;
  const fromCockpit = source === "cockpit";
  IMPORT_STATE = { platform: pid, source, items: [], selected: new Set() };
  $("#import-title").textContent = `${fromCockpit ? "从 Cockpit 导入" : "从本机导入"} · ${meta.label}`;
  $("#import-sub").textContent = fromCockpit
    ? "读取 Cockpit 中保存的账号，选择后导入到本工具账号库"
    : "读取本机官方客户端当前登录的账号，选择后导入到本工具账号库";
  $("#import-note").innerHTML = ""; $("#import-note").hidden = true;
  $("#import-actions").hidden = true;
  $("#import-all").checked = false;
  m.hidden = false;
  $("#import-list").innerHTML = `<div class="io-empty">${fromCockpit ? "正在读取 Cockpit 账号…" : "正在读取本机官方客户端账号…"}</div>`;
  try {
    const r = await api(`/api/import/cockpit?platform=${encodeURIComponent(pid)}&source=${encodeURIComponent(source)}`);
    if (!IMPORT_STATE || IMPORT_STATE.platform !== pid || IMPORT_STATE.source !== source) return;
    IMPORT_STATE.items = r.items || [];
    IMPORT_STATE.selected = new Set((r.items || []).map((x) => x.cockpit_id));
    renderImportList(r);
  } catch (err) {
    $("#import-list").innerHTML = `<div class="io-empty err">读取失败：${esc(err.message)}</div>`;
  }
}

function importRowState(it) {
  if (it.exists_invalid) return { cls: "bad", txt: "本地已失效 · 将更新登录态" };
  if (it.access_expired && it.has_refresh) return { cls: "todo", txt: "访问令牌已过期 · 可自动刷新" };
  if (it.access_expired) return { cls: "bad", txt: "令牌已过期" };
  if (it.exists) return { cls: "ok", txt: "已存在" };
  return { cls: "ok", txt: "可导入" };
}

function renderImportList(r) {
  const note = $("#import-note");
  const meta = platformMetaOf(IMPORT_STATE.platform);
  const label = meta.label;
  const fromCockpit = (IMPORT_STATE.source || r.source) === "cockpit";
  if (r.supported === false && !fromCockpit) {
    note.hidden = false;
    note.textContent = "该平台暂不支持读取官方客户端本地登录。";
  } else if (!r.key_found) {
    note.hidden = false;
    note.innerHTML = fromCockpit
      ? `未找到 Cockpit 账号数据密钥（<code>~/.cockpit_tools/secure-account-storage.key</code>），请确认已安装并登录过 Cockpit 后刷新。`
      : `未找到官方客户端本地登录数据（读取目录：<code>${esc(r.dir || "")}</code>）。请先登录官方客户端后刷新。`;
  } else if (!(r.items || []).length) {
    note.hidden = false;
    note.innerHTML = fromCockpit
      ? `Cockpit 里还没有 ${esc(label)}账号（读取目录：<code>${esc(r.dir || "")}</code>）。可以先在 Cockpit 登录对应账号后刷新。`
      : `官方客户端还没有本地登录的 ${esc(label)}账号（读取目录：<code>${esc(r.dir || "")}</code>）。登录后会自动显示。`;
  } else {
    note.hidden = false;
    note.innerHTML = fromCockpit
      ? `已在 Cockpit 发现 <b>${r.total}</b> 条 ${esc(label)}账号${r.deduped ? `（其中 ${r.deduped} 条重复已合并）` : ""}。选择后导入到本工具账号库，同一账号按 UID 去重。`
      : `已在官方客户端发现 <b>${r.total}</b> 条 ${esc(label)}账号${r.deduped ? `（其中 ${r.deduped} 条重复已合并）` : ""}。选择后导入到本工具账号库，同一账号按 UID 去重。`;
  }
  const rows = (r.items || []).map((it) => {
    const st = importRowState(it);
    const checked = IMPORT_STATE.selected.has(it.cockpit_id);
    const expTxt = it.expires_at ? `访问令牌${fmtSecLeft(it.expires_at)}（${fmtSecDate(it.expires_at)}）` : "登录凭据有效";
    const refTxt = it.has_refresh ? (it.refresh_expires_at ? ` · 刷新令牌${fmtSecLeft(it.refresh_expires_at)}` : " · 有刷新令牌") : "";
    const uidTxt = it.uid ? `UID ${esc(it.uid)}` : `ID ${esc(it.cockpit_id)}`;
    return `<label class="io-row">
      <input type="checkbox" data-io-pick="${esc(it.cockpit_id)}" ${checked ? "checked" : ""}>
      ${cardAvatarHtml(IMPORT_STATE.platform, meta, it.name, "q-avatar")}
      <div class="io-row-main">
        <div class="io-row-name"><span class="io-row-nm" title="${esc(it.name)}">${esc(it.name || "—")}</span>${cleanPlanText(it.plan) ? `<span class="tier-badge ${isPaidPlanText(it.plan) ? "pro" : "free"}">${esc(cleanPlanText(it.plan))}</span>` : ""}${it.exists ? "" : `<span class="io-tag new">新账号</span>`}</div>
        <div class="io-row-sub">${uidTxt} · ${expTxt}${refTxt}</div>
      </div>
      <span class="status-pill ${st.cls}"><i></i>${st.txt}</span>
    </label>`;
  }).join("");
  $("#import-list").innerHTML = rows || `<div class="io-empty">没有可导入的账号</div>`;
  $("#import-actions").hidden = !(r.items || []).length;
  updateImportFooter();
}

function updateImportFooter() {
  if (!IMPORT_STATE) return;
  const total = IMPORT_STATE.items.length, n = IMPORT_STATE.selected.size;
  const all = $("#import-all");
  if (all) { all.checked = total > 0 && n === total; all.indeterminate = n > 0 && n < total; }
  const btn = $("#import-confirm");
  if (btn) { btn.disabled = n === 0; btn.textContent = n ? `导入选中 (${n})` : "导入选中"; }
}

function toggleImportAll(on) {
  if (!IMPORT_STATE) return;
  IMPORT_STATE.selected = new Set(on ? IMPORT_STATE.items.map((x) => x.cockpit_id) : []);
  document.querySelectorAll("#import-list input[data-io-pick]").forEach((el) => { el.checked = on; });
  updateImportFooter();
}

function finishImport(r) {
  const parts = [];
  if (r.imported) parts.push(`新增 ${r.imported} 个`);
  if (r.updated) parts.push(`更新登录态 ${r.updated} 个`);
  if (r.kept) parts.push(`保留原有更有效的 ${r.kept} 个`);
  if (r.deduped) parts.push(`合并重复 ${r.deduped} 条`);
  let msg = parts.join("，") || "没有变化";
  if (!r.imported && !r.updated && r.kept) msg = `账号已存在（${r.kept} 个），已刷新状态`;
  const q = r.quota_summary;
  if (q && q.accounts) {
    if (q.error) {
      msg += "；额度刷新失败，可稍后手动刷新";
    } else {
      msg += `；额度状态已刷新（可用 ${q.available || 0}`;
      if (q.invalid) msg += `，失效 ${q.invalid}`;
      if (q.failed && q.failed !== q.invalid) msg += `，失败 ${q.failed}`;
      msg += "）";
    }
  }
  toast("导入完成：" + msg, 4200);
  closeImport();
  closeJsonImportModal();
  loadAll().then(() => { if (VIEW === "accounts") renderAccounts(); }).catch(() => {});
}

async function confirmImport() {
  if (!IMPORT_STATE) return;
  const ids = Array.from(IMPORT_STATE.selected);
  if (!ids.length) { toast("请先勾选要导入的账号"); return; }
  const btn = $("#import-confirm"); btn.disabled = true; const old = btn.textContent; btn.textContent = "导入并刷新额度…";
  try {
    const r = await api("/api/import/cockpit", { platform: IMPORT_STATE.platform, ids, source: IMPORT_STATE.source || "local" });
    finishImport(r);
  } catch (err) {
    toast("导入失败：" + err.message);
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

async function importJsonText() {
  const ta = $("#jsonimport-text"), errEl = $("#jsonimport-err");
  if (!ta || !errEl) return;
  const text = (ta.value || "").trim();
  errEl.hidden = true;
  if (!text) { errEl.textContent = "请先输入账号 JSON 或选择 JSON 文件"; errEl.hidden = false; return; }
  const pid = (JSON_IMPORT_STATE && JSON_IMPORT_STATE.platform) || "trae_cn";
  const btn = $("#jsonimport-btn"); btn.disabled = true; const old = btn.textContent; btn.textContent = "导入并刷新额度…";
  try {
    const r = await api("/api/import/json", { platform: pid, text });
    ta.value = "";
    finishImport(r);
  } catch (err) {
    errEl.textContent = err.message; errEl.hidden = false;
    btn.disabled = false; btn.textContent = old;
  }
}

async function openExportModal(pid) {
  const meta = platformMetaOf(pid);
  const m = $("#modal-export"); if (!m) return;
  EXPORT_STATE = { platform: pid, res: null, doc: null, accounts: [], selected: new Set() };
  $("#export-title").textContent = `导出账号 · ${meta.label}`;
  $("#export-sub").textContent = "生成可重新导入的 JSON";
  $("#export-pre").textContent = "正在生成…";
  $("#export-count").textContent = "";
  $("#export-report").hidden = true;
  $("#export-mask-wrap").hidden = true;
  $("#export-copy").disabled = true; $("#export-save").disabled = true;
  EXPORT_STATE.accounts = exportAccountOptions(pid);
  EXPORT_STATE.accounts.forEach((a) => EXPORT_STATE.selected.add(String(a.id)));
  renderExportPicker();
  m.hidden = false;
  await loadExportPreview();
}

function exportAccountOptions(pid) {
  if (isTraePlatform(pid)) {
    return (ACC?.managed || []).map((a) => ({
      id: String(a.id || ""), name: a.alias || a.name || a.id || "账号",
    })).filter((a) => a.id);
  }
  const g = (OV?.accounts || []).find((x) => x.platform === pid);
  return (g?.accounts || []).map((a) => ({
    id: String(a.id || a.uid || ""), name: a.alias || a.name || a.uid || "账号",
  })).filter((a) => a.id);
}

function renderExportPicker() {
  const el = $("#export-picker"); if (!el || !EXPORT_STATE) return;
  const accs = EXPORT_STATE.accounts || [];
  if (!accs.length) { el.innerHTML = `<div class="cm-empty-mini">没有可选择的账号</div>`; return; }
  const allChecked = accs.length > 0 && accs.every((a) => EXPORT_STATE.selected.has(String(a.id)));
  el.innerHTML = `<label class="io-check"><input type="checkbox" id="export-all" ${allChecked ? "checked" : ""}><span>全选（${accs.length}）</span></label>`
    + accs.map((a) => `<label><input type="checkbox" data-exp-pick="${esc(a.id)}" ${EXPORT_STATE.selected.has(String(a.id)) ? "checked" : ""}><span>${esc(a.name)} <em style="color:var(--muted)">${esc(String(a.id).slice(0, 8))}</em></span></label>`).join("");
}

async function loadExportPreview() {
  const st = EXPORT_STATE; if (!st) return;
  const pid = st.platform;
  const meta = platformMetaOf(pid);
  const all = (st.accounts || []).map((a) => String(a.id));
  const picked = Array.from(st.selected);
  st.res = null; st.doc = null;
  if (!all.length) {
    $("#export-pre").textContent = "该平台暂无可导出的账号";
    $("#export-count").textContent = "共 0 个账号";
    $("#export-report").hidden = true;
    $("#export-copy").disabled = true; $("#export-save").disabled = true;
    return;
  }
  if (!picked.length) {
    $("#export-pre").textContent = "请至少选择一个要导出的账号";
    $("#export-count").textContent = `已选择 0 / ${all.length} 个`;
    $("#export-report").hidden = true;
    $("#export-copy").disabled = true; $("#export-save").disabled = true;
    return;
  }
  const partial = picked.length > 0 && picked.length < all.length;
  const q = partial ? `&ids=${encodeURIComponent(picked.join(","))}` : "";
  try {
    const r = await api(`/api/export/accounts?platform=${encodeURIComponent(pid)}${q}`);
    let doc = null; try { doc = JSON.parse(r.json); } catch (_) {}
    st.res = r; st.doc = doc;
    $("#export-mask-wrap").hidden = !r.sensitive;
    $("#export-mask").checked = true;
    $("#export-sub").textContent = r.sensitive
      ? `${meta.label} · ${r.count} 个本地账号 · 含登录凭据，仅用于备份 / 迁移，请妥善保管`
      : `${meta.label} · ${r.count} 个账号额度快照 · 不含登录凭据`;
    $("#export-count").textContent = `共 ${r.count} 个账号`;
    const rep = $("#export-report");
    if (rep) {
      const failed = r.failedIds || [];
      const excluded = r.excludedIds || [];
      rep.hidden = false;
      rep.textContent = partial
        ? `已选择 ${r.requestedIds?.length ?? picked.length} 个 · 成功导出 ${r.exported ?? r.count} 个`
          + (excluded.length ? ` · 未选中 ${excluded.length} 个` : "")
          + (failed.length ? ` · 未找到 ${failed.length} 个（${failed.join("、")}）` : "")
        : `共导出 ${r.exported ?? r.count} 个账号`;
    }
    $("#export-copy").disabled = false; $("#export-save").disabled = false;
    renderExportPre();
  } catch (err) {
    $("#export-pre").textContent = "生成失败：" + err.message;
    $("#export-copy").disabled = true; $("#export-save").disabled = true;
  }
}

function redactExportDoc(o) {
  if (Array.isArray(o)) return o.map(redactExportDoc);
  if (o && typeof o === "object") {
    const out = {};
    for (const [k, v] of Object.entries(o)) {
      if (IO_SECRET_KEYS.includes(k)) out[k] = "";
      else out[k] = redactExportDoc(v);
    }
    return out;
  }
  return o;
}

function renderExportPre() {
  if (!EXPORT_STATE || !EXPORT_STATE.res) return;
  const { res, doc } = EXPORT_STATE;
  const masked = res.sensitive && $("#export-mask").checked;
  $("#export-pre").textContent = masked && doc ? JSON.stringify(redactExportDoc(doc), null, 2) : res.json;
}

async function copyExport() {
  if (!EXPORT_STATE) return;
  const txt = $("#export-pre").textContent || "";
  const masked = EXPORT_STATE.res.sensitive && $("#export-mask").checked;
  const msg = masked ? "已复制 JSON（登录凭据已隐藏）" : "已复制 JSON（含明文登录凭据，请注意保管）";
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try { await navigator.clipboard.writeText(txt); toast(msg); return; } catch (_) {}
  }
  copyPlainText(txt, msg);
}

async function saveExport() {
  if (!EXPORT_STATE) return;
  const picked = Array.from(EXPORT_STATE.selected);
  if (!picked.length) { toast("请先勾选要导出的账号", 2400); return; }
  if (!EXPORT_STATE.res) { toast("请等待导出内容生成完成", 2400); return; }
  const btn = $("#export-save"); btn.disabled = true; const old = btn.textContent; btn.textContent = "保存中…";
  const masked = EXPORT_STATE.res.sensitive && $("#export-mask").checked;
  const all = (EXPORT_STATE.accounts || []).map((a) => String(a.id));
  const ids = picked.length && picked.length < all.length ? picked : undefined;
  try {
    const r = await api("/api/export/save", { platform: EXPORT_STATE.platform, masked, ids });
    toast(`已保存到 ${r.path}${masked ? "（登录凭据已隐藏）" : "（含明文登录凭据，请注意保管）"}`, 3600);
  } catch (err) { toast("保存失败：" + err.message); }
  btn.disabled = false; btn.textContent = old;
}

let BATCH_MODAL = null;
function batchRowsFor(pid) {
  if (isTraePlatform(pid)) {
    return (ACC?.managed || []).map((a) => ({ id: String(a.id || ""), name: a.alias || a.name || a.id || "账号" }));
  }
  const g = (OV?.accounts || []).find((x) => x.platform === pid);
  return (g?.accounts || []).map((a) => ({ id: String(a.id || a.uid || ""), name: a.alias || a.name || a.uid || "账号" }));
}
function openBatchRemoveModal(pid) {
  const rows = batchRowsFor(pid).filter((r) => r.id);
  const meta = platformMetaOf(pid);
  BATCH_MODAL = { platform: pid, rows, selected: new Set() };
  $("#batch-title").textContent = `批量移除账号 · ${FAMILY_TAB_LABEL[pid] || meta.label}`;
  $("#batch-sub").textContent = "移除会删除本工具保存的导入凭据；本机客户端登录的账号仅从列表隐藏。";
  renderBatchList();
  $("#modal-batch").hidden = false;
}
function closeBatchModal() { BATCH_MODAL = null; const m = $("#modal-batch"); if (m) m.hidden = true; }
function renderBatchList() {
  const st = BATCH_MODAL; if (!st) return;
  const list = $("#batch-list");
  list.innerHTML = st.rows.length
    ? st.rows.map((r) => `<label class="io-check"><input type="checkbox" data-batch-pick="${esc(r.id)}" ${st.selected.has(r.id) ? "checked" : ""}><span>${esc(r.name)} <em style="color:var(--muted)">${esc(r.id.slice(0, 12))}</em></span></label>`).join("")
    : `<div class="cm-empty-mini">该平台暂无可移除账号</div>`;
  const all = $("#batch-all"); if (all) all.checked = st.rows.length > 0 && st.rows.every((r) => st.selected.has(r.id));
  const cnt = $("#batch-count"); if (cnt) cnt.textContent = `已选 ${st.selected.size} / ${st.rows.length} 个账号`;
}
async function confirmBatchRemove() {
  const st = BATCH_MODAL; if (!st) return;
  const ids = Array.from(st.selected);
  if (!ids.length) { toast("请先选择要移除的账号", 2400); return; }
  const btn = $("#batch-confirm"); btn.disabled = true; btn.textContent = "移除中…";
  try {
    const r = await api("/api/accounts/delete", { platform: st.platform, ids });
    const missing = Array.isArray(r.missing) ? r.missing : [];
    let hiddenN = 0;
    if (!isTraePlatform(st.platform)) {
      for (const aid of missing) {
        try { await api("/api/ro/hide", { platform: st.platform, account_id: aid, hidden: true }); hiddenN += 1; } catch (_) {}
      }
    }
    toast(`已移除 ${((r.deleted || []).length + hiddenN)} 个账号${(r.deleted || []).length ? `，其中删除凭据 ${r.deleted.length} 个` : ""}`);
    closeBatchModal();
    await loadAll().catch(() => {});
    if (VIEW === "accounts") renderAccounts();
  } catch (e) {
    toast("移除失败：" + (e.message || "未知错误"), 3200);
  }
  if (btn) { btn.disabled = false; btn.textContent = "移除选中"; }
}

/* ---------------- 积分明细 / 额度明细弹窗 ---------------- */
let CREDIT_MODAL = null; // {type:'managed', id} | {type:'ro', platform, accId}
function openCreditModal(id) {
  CREDIT_MODAL = { type: "managed", id };
  renderCreditModal();
  const m = $("#modal-credits"); if (m) m.hidden = false;
}
function openRoModal(platform, accId) {
  CREDIT_MODAL = { type: "ro", platform, accId };
  renderCreditModal();
  const m = $("#modal-credits"); if (m) m.hidden = false;
}
function closeCreditModal() {
  CREDIT_MODAL = null;
  CM_USAGE = null;
  const extra = $("#cm-extra"); if (extra) extra.innerHTML = "";
  const m = $("#modal-credits"); if (m) m.hidden = true;
}
function cmPkgItemHtml(it) {
  const unlimited = !!it.unlimited;
  const total = it.total != null ? it.total : null;
  const remain = it.remaining != null ? it.remaining : (total != null && it.used != null ? Math.max(total - it.used, 0) : null);
  const used = it.used != null ? it.used : (total != null && remain != null ? Math.max(total - remain, 0) : null);
  const pct = (!unlimited && total && remain != null) ? Math.max(0, Math.min(100, Math.round(remain / total * 100))) : null;
  const cls = pct == null ? "" : pct >= 50 ? "ok" : pct >= 20 ? "warn" : "bad";
  const meta = [];
  if (it.claimed_at) meta.push(`领取 ${it.claimed_at}`);
  if (it.expire_at) meta.push(`${it.expire_estimated ? "预计到期" : "到期"} ${it.expire_at}`);
  if (it.expiring_soon) meta.push("即将到期");
  if (used != null && !unlimited) meta.push(`已用 ${fmtC(used)}`);
  return `<div class="cm-pkg ${cls}">
    <div class="cm-pkg-top">
      <span class="cm-pkg-name" title="${esc((it.group ? it.group + " · " : "") + (it.name || "额度包"))}">${esc(it.name || "额度包")}${it.group ? `<em>${esc(it.group)}</em>` : ""}${it.expiring_soon ? `<i class="cm-pkg-flag">即将到期</i>` : ""}</span>
      <span class="cm-pkg-remain">${unlimited ? "不限" : (remain != null ? `剩余 <b>${fmtC(remain)}</b>${total != null ? `<span> / ${fmtC(total)}</span>` : ""}` : "—")}</span>
    </div>
    ${pct != null ? `<div class="bar cm-pkg-bar"><div class="fill ${cls}" style="width:${pct}%"></div></div>` : ""}
    <div class="cm-pkg-foot">
      <span>${meta.length ? esc(meta.join(" · ")) : "&nbsp;"}</span>
      ${pct != null ? `<b class="${cls}">${pct}%</b>` : ""}
    </div>
  </div>`;
}
function cmStatsHtml(items) {
  return `<div class="cm-stats">${items.map(([k, v, cls]) => `<div class="cm-stat"><span>${esc(k)}</span><b class="${cls || ""}">${v}</b></div>`).join("")}</div>`;
}
function cmKvHtml(rows) {
  return `<div class="cm-kv">${rows.map(([k, v]) => `<div class="cm-kv-row"><span class="cm-kv-k">${esc(k)}</span><span class="cm-kv-v">${esc(v)}</span></div>`).join("")}</div>`;
}
function fmtUnixSec(sec) {
  if (!sec) return "—";
  const d = new Date(Number(sec) * 1000);
  if (isNaN(d.getTime())) return "—";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
const GIFT_SVG = `<svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`;
const RESET_CLOCK_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.2V12l3 1.8"/></svg>`;
function fmtResetCountdown(resetAt, now = Date.now()) {
  const info = expiryInfo(resetAt);
  if (!info) return null;
  const diff = info.ts - now;
  if (diff <= 0) return { text: "已重置", expired: true };
  const mins = Math.floor(diff / 60000);
  const days = Math.floor(mins / 1440);
  const hours = Math.floor((mins % 1440) / 60);
  const minutes = mins % 60;
  let text = "<1分";
  if (days > 0) text = `${days}天${hours ? `${hours}小时` : ""}`;
  else if (hours > 0) text = `${hours}小时${minutes ? `${minutes}分` : ""}`;
  else if (minutes > 0) text = `${minutes}分`;
  return { text, expired: false };
}
function fmtResetAbs(resetAt) {
  const info = expiryInfo(resetAt);
  if (!info) return "";
  if (!info.hasTime) return info.dateKey.slice(5);
  const hh = String(info.d.getHours()).padStart(2, "0");
  const mm = String(info.d.getMinutes()).padStart(2, "0");
  return `${info.dateKey.slice(5)} ${hh}:${mm}`;
}
function resetRelativeText(cd) {
  if (!cd) return "";
  return cd.expired ? "已重置" : `距重置 ${cd.text}`;
}
function resetChipHtml(resetAt, cls = "") {
  const cd = fmtResetCountdown(resetAt);
  if (!cd) return "";
  const klass = [cls, cd.expired ? "done" : ""].filter(Boolean).join(" ");
  return `<span${klass ? ` class="${klass}"` : ""} title="重置时间 ${esc(fmtResetAbs(resetAt))}" data-reset-at="${esc(resetAt)}">${RESET_CLOCK_SVG}<span data-reset-text>${esc(resetRelativeText(cd))}</span></span>`;
}
function resetRowHtml(resetAt) {
  const cd = fmtResetCountdown(resetAt);
  if (!cd) return "";
  return `<div class="q-reset-row" title="重置时间 ${esc(fmtResetAbs(resetAt))}" data-reset-at="${esc(resetAt)}">${RESET_CLOCK_SVG}<span data-reset-text>${esc(resetRelativeText(cd))}</span><em>${esc(fmtResetAbs(resetAt))}</em></div>`;
}
function updateResetCountdowns() {
  document.querySelectorAll("[data-reset-at]").forEach((el) => {
    const cd = fmtResetCountdown(el.dataset.resetAt);
    if (!cd) return;
    const txt = el.querySelector("[data-reset-text]");
    if (txt) txt.textContent = resetRelativeText(cd);
    el.classList.toggle("done", !!cd.expired);
    el.title = `重置时间 ${fmtResetAbs(el.dataset.resetAt)}`;
  });
}
function monthlySpan(m, pkgs) {
  if (!m) m = {};
  const mp = (pkgs || []).filter((p) => p.monthly);
  let rem = m.remaining, total = m.total;
  if (rem == null && mp.length) rem = mp.reduce((s, p) => s + (Number(p.remaining) || 0), 0);
  if (total == null && mp.length) total = mp.reduce((s, p) => s + (Number(p.total) || 0), 0);
  let exp = m.expire_at || "";
  if (!exp) {
    const es = mp.map((p) => p.expire_at).filter(Boolean).sort();
    exp = es[0] || "";
  }
  let reset = m.reset_at || "";
  if (exp && (!reset || String(exp).length > String(reset).length)) reset = exp;
  return { rem, total, exp, reset };
}
function monthlyStripHtml(m, pkgs) {
  if (!m) return "";
  const { rem, total, reset } = monthlySpan(m, pkgs);
  if (rem == null && total == null) return "";
  const used = total != null && rem != null ? Math.max(total - rem, 0) : null;
  const pct = total ? Math.max(0, Math.min(100, Math.round((rem || 0) / total * 1000) / 10)) : null;
  return `<div class="q-monthly" title="基础体验包额度">
    <span class="q-monthly-ico">${GIFT_SVG}</span>
    <span class="q-monthly-k">基础体验包</span>
    <span class="q-monthly-v">已使用 <b>${used != null ? fmtC(used) : "—"}</b>${total != null ? `<span>/${fmtC(total)}</span>` : ""}</span>
    ${pct != null ? `<span class="q-monthly-pct">剩余${fmtC(pct)}%</span>` : ""}
    ${reset ? resetChipHtml(reset, "q-monthly-exp") : ""}
  </div>`;
}

function traeUsageSummary(a) {
  const cd = a?.credit_detail || {};
  const model = cd.usage_model || "";
  const num = (v) => (v == null || !Number.isFinite(Number(v)) ? null : Number(v));
  const creditsRemaining = num(cd.credits_remaining);
  const creditsUsed = num(cd.credits_used);
  const creditsLimit = num(cd.credits_limit);
  const fastAvailable = num(cd.fast_request_available);
  const fastLimit = num(cd.fast_request_limit);
  const fastUsed = num(cd.fast_request_used);
  const fastPerMonth = num(cd.fast_request_per_month);
  const spent = num(cd.spent_usd);
  const total = num(cd.total_usd);
  const basicQuota = num(cd.basic_quota);
  const basicUsage = num(cd.basic_usage);
  const bonusQuota = num(cd.bonus_quota);
  const bonusUsage = num(cd.bonus_usage);
  const hourly = num(cd.hourly_percentage);
  const weekly = num(cd.weekly_percentage);
  const soloLimit = num(cd.solo_parallel_limit);
  let main = "";
  if (model === "credits" || !!cd.credits_unlimited || creditsRemaining != null || creditsUsed != null) {
    if (cd.credits_unlimited) main = "积分不限量";
    else if (creditsRemaining != null) main = `剩余积分 ${fmtC(creditsRemaining)}`;
    else if (creditsUsed != null) main = `已用积分 ${fmtC(creditsUsed)}`;
    if (creditsLimit != null && creditsRemaining != null) main += ` / ${fmtC(creditsLimit)}`;
  } else if (model === "fast_request" || fastAvailable != null || fastLimit != null) {
    if (fastAvailable === -1 || fastLimit === -1) main = "速通额度不限";
    else if (fastAvailable != null) main = `速通可用 ${fmtNum(fastAvailable)} 次`;
    if (fastLimit != null && fastLimit >= 0) main += ` / ${fmtNum(fastLimit)}`;
    if (fastUsed != null) main += ` · 已用 ${fmtNum(fastUsed)}`;
  } else if (spent != null && total != null && total > 0) {
    main = `已用 $${fmtNum(spent)} / $${fmtNum(total)}`;
  } else if (total > 0) {
    main = `额度上限 $${fmtNum(total)}`;
  }
  const rows = [];
  if (hourly || weekly) rows.push(`小时 ${fmtNum(hourly || 0)}% · 每周 ${fmtNum(weekly || 0)}%`);
  if (model === "usd" || basicQuota != null) {
    if (basicQuota != null) rows.push(`基础 $${fmtNum(basicUsage || 0)} / $${fmtNum(basicQuota)}`);
    if (bonusQuota != null) rows.push(`赠送 $${fmtNum(bonusUsage || 0)} / $${fmtNum(bonusQuota)}`);
  }
  if (fastPerMonth != null) rows.push(`快请求/月 ${fmtNum(fastPerMonth)}`);
  if (cd.has_solo_package || soloLimit != null) rows.push(soloLimit != null ? `Solo 并发 ${fmtNum(soloLimit)}` : "含 Solo 套餐");
  if (cd.has_package) rows.push("含积分包");
  if (cd.pay_as_you_go_open) rows.push(`按量付费${cd.pay_as_you_go_usd ? ` $${fmtNum(cd.pay_as_you_go_usd)}` : "已开启"}`);
  if (cd.is_active === false && cd.is_canceled) rows.push("套餐已取消");
  else if (cd.is_active === false) rows.push("套餐未生效");
  if (cd.is_billed_yearly) rows.push("年付");
  if (cd.usage_exhausted) rows.push("额度已用尽");
  const reset = cd.reset_at || a?.plan_reset_at || a?.reset_at;
  if (reset) rows.push(`重置 ${fmtResetAbs(reset) || String(reset).slice(5, 16)}`);
  const err = a?.quota_query_last_error;
  return { main, rows, error: err || "", model };
}

function traeQuotaMetaHtml(a, detailed = false) {
  const info = traeUsageSummary(a);
  if (!info.main && !info.rows.length && !info.error) return "";
  const metrics = info.rows.map((item) => `<span class="trae-metric">${esc(item)}</span>`).join("");
  return `<div class="trae-quota-meta${detailed ? " is-detail" : ""}">
    ${info.main ? `<div class="trae-quota-main">${esc(info.main)}</div>` : ""}
    ${metrics ? `<div class="trae-metrics">${metrics}</div>` : ""}
    ${info.error ? `<div class="trae-quota-error">${esc(info.error)}</div>` : ""}
  </div>`;
}
function cmMonthlyHtml(m, pkgs) {
  if (!m) return "";
  const { rem, total, exp, reset } = monthlySpan(m, pkgs);
  if (rem == null && total == null) return "";
  const used = total != null && rem != null ? Math.max(total - rem, 0) : null;
  const pct = total ? Math.max(0, Math.min(100, Math.round((rem || 0) / total * 1000) / 10)) : null;
  const cls = pct == null ? "" : pct >= 50 ? "ok" : pct >= 20 ? "warn" : "bad";
  const usedTxt = total != null && used != null ? `已使用 <b>${fmtC(used)}</b>/${fmtC(total)}` : `剩余 <b>${fmtC(rem)}</b>`;
  return `<div class="cm-monthly">
    <div class="cm-monthly-head">
      <span class="cm-monthly-badge">${GIFT_SVG}基础体验包</span>
      <span class="cm-monthly-val">${usedTxt}${pct != null ? ` · 剩余<b>${fmtC(pct)}%</b>` : ""}</span>
    </div>
    ${pct != null ? `<div class="bar cm-monthly-bar"><div class="fill ${cls}" style="width:${pct}%"></div></div>` : ""}
    <div class="cm-monthly-foot"><span>剩余 ${rem != null ? fmtC(rem) : "—"}</span>${reset ? `<span class="cm-monthly-reset">${resetChipHtml(reset)} · ${esc(fmtResetAbs(reset) || String(exp).slice(0, 16))}</span>` : ""}</div>
  </div>`;
}

function renderCreditModal() {
  if (!CREDIT_MODAL) return;
  const m = $("#modal-credits"); if (!m) return;
  if (CREDIT_MODAL.type === "managed") {
    const a = (ACC?.managed || []).find((x) => x.id === CREDIT_MODAL.id);
    if (!a) return;
    const meta = platformMetaOf(a.platform);
    const cd = a.credit_detail || {};
    const total = cd.total != null ? cd.total : (typeof a.credits === "number" ? a.credits : null);
    const cap = cd.total_amount != null ? cd.total_amount : total;
    const consumed = cd.consumed != null ? cd.consumed : (cap != null && total != null ? Math.max(cap - total, 0) : null);
    const pct = total != null && cap ? Math.min(100, Math.max(0, Math.round(total / cap * 100))) : null;
    setAvatarLogo($("#cm-avatar"), a.platform, meta, a.name);
    $("#cm-name").textContent = a.alias || a.name || "TRAE 账号";
    $("#cm-plan").innerHTML = `${accTagsHtml(a)}${cd.plan ? `<span class="tier-badge ${planBadgeClass(cd.plan, cd.plan_style)}">${esc(cd.plan)}</span>` : ""}`;
    $("#cm-sub").textContent = `${meta.label} · ID ${a.uid || "—"}${a.alias && a.name ? ` · 原名称 ${a.name}` : ""}`;
    $("#cm-total").textContent = total != null ? fmtC(total) : "—";
    $("#cm-cap").textContent = cap != null ? `/ ${fmtC(cap)}${pct != null ? ` · ${pct}%` : ""}` : "";
    const allGroups = (cd.groups || []).filter((g) => g.unlimited || (g.total || 0) > 0);
    const monthlyGroup = allGroups.find((g) => g.key === "monthly") || null;
    const monthly = cd.monthly || (monthlyGroup ? { remaining: monthlyGroup.remaining, total: monthlyGroup.total } : null);
    const groups = allGroups.filter((g) => g.key !== "monthly");
    const pkgCount = allGroups.reduce((s2, g) => s2 + ((g.items || []).length), 0);
    const parts = [];
    if (cleanPlanText(cd.plan)) parts.push(`套餐 ${cleanPlanText(cd.plan)}`);
    parts.push(`${pkgCount} 个额度包`);
    if (cd.updated_at) parts.push(`${String(cd.updated_at).slice(0, 10)} ${String(cd.updated_at).slice(11, 16)} 更新`);
    $("#cm-meta").textContent = parts.join(" · ");
    const stats = cmStatsHtml([
      ["剩余额度", total != null ? fmtC(total) : "—", "ok"],
      ["总额度", cap != null ? fmtC(cap) : "—", ""],
      ["已使用", consumed != null ? fmtC(consumed) : "—", ""],
      ["临期积分", fmtC(cd.expiring_soon ?? 0), (cd.expiring_soon || 0) > 0 ? "warn" : ""],
    ]);
    const groupHtml = groups.length
      ? groups.map(cmCreditGroupHtml).join("")
      : `<div class="cm-empty-mini">暂无额度明细，点右上角「刷新」重新获取</div>`;
    $("#cm-body").innerHTML = stats
      + (isTraePlatform(a.platform) ? traeQuotaMetaHtml(a, true) : "")
      + cmMonthlyHtml(monthly, monthlyGroup?.items || [])
      + (groups.length || !monthly ? `<div class="cm-sec-title">额度明细<span>${pkgCount} 个额度包 · ${allGroups.length} 个分组</span></div>${groupHtml}` : "");
    renderCreditExtra(a.platform, a.id);
    return;
  }
  // 平台账号：展示额度摘要与额度包明细
  const cg = (OV?.accounts || []).find((g) => g.platform === CREDIT_MODAL.platform);
  const a = (cg?.accounts || []).find((x) => String(x.id) === String(CREDIT_MODAL.accId));
  if (!a) return;
  const meta = platformMetaOf(CREDIT_MODAL.platform);
  const invalid = a.status === "invalid" || a.quota_status === "invalid";
  const failed = !invalid && (a.status === "failed" || a.status === "error" || a.quota_status === "error");
  const hasNum = !invalid && a.remaining != null;
  const total = !invalid && a.total != null ? a.total : null;
  const used = hasNum && total != null ? Math.max(total - a.remaining, 0) : null;
  const pct = hasNum && total ? Math.min(100, Math.max(0, Math.round(a.remaining / total * 100))) : null;
  const ck = readOnlyCheckinState(a, CREDIT_MODAL.platform);
  const pkgsAll = invalid ? [] : (a.packages || []);
  const monthlyPkgs = pkgsAll.filter((p) => p.monthly || p.name === "基础体验包" || p.name === "每月赠送通用额度");
  const pkgs = pkgsAll.filter((p) => !(p.monthly || p.name === "基础体验包" || p.name === "每月赠送通用额度"));
  const monthly = invalid ? null : (a.monthly || (monthlyPkgs.length ? {} : null));
  setAvatarLogo($("#cm-avatar"), CREDIT_MODAL.platform, meta, a.name);
  $("#cm-name").textContent = a.alias || a.name || "—";
  $("#cm-plan").innerHTML = `${accTagsHtml(a)}${cleanPlanText(a.plan) ? `<span class="tier-badge ${planBadgeClass(a.plan, a.plan_style)}">${esc(cleanPlanText(a.plan))}</span>` : ""}`;
  $("#cm-sub").textContent = `${cg?.label || meta.label}${a.alias && a.name ? ` · 原名称 ${a.name}` : ""}`;
  $("#cm-total").textContent = hasNum ? fmtNum(a.remaining) : "—";
  $("#cm-cap").textContent = hasNum ? (total != null ? `/ ${fmtNum(total)}${pct != null ? ` · ${pct}%` : ""}` : "可用额度") : "";
  const statusTxt = { available: "正常", stale: "已过期（来自缓存）", error: "查询失败", invalid: "登录已失效", unknown: "未知" }[a.quota_status] || a.quota_status || "—";
  const metaParts = [];
  if (invalid) metaParts.push("登录已失效，请重新登录对应客户端后再刷新额度");
  else if (failed) metaParts.push("额度查询失败，请检查该账号登录状态后重试");
  else {
    metaParts.push(`额度状态 ${statusTxt}`);
    metaParts.push(`${pkgs.length} 个额度包`);
    if (a.quota_updated_at) metaParts.push(`${fmtUnixSec(a.quota_updated_at)} 更新`);
  }
  $("#cm-meta").textContent = metaParts.join(" · ");
  const wbGroups = workbuddyCreditGroups(a);
  const stats = cmStatsHtml([
    ["剩余额度", hasNum ? fmtNum(a.remaining) : "—", "ok"],
    ["总额度", total != null ? fmtNum(total) : "—", ""],
    ["已使用", used != null ? fmtNum(used) : "—", ""],
    CREDIT_MODAL.platform === "minimaxcode"
      ? ["临期积分", fmtC(a.expiring_soon ?? 0), (a.expiring_soon || 0) > 0 ? "warn" : ""]
      : WB_PROBE_PLATFORMS.includes(CREDIT_MODAL.platform)
        ? ["24h 临期积分", fmtC(a.expiring_soon ?? 0), (a.expiring_soon || 0) > 0 ? "warn" : ""]
        : ["最近到期", !invalid && a.next_expiry ? esc(String(a.next_expiry).slice(5, 16)) : "—", ""],
  ]);
  const pkgHtml = pkgs.length
    ? `<div class="cm-pkg-list">${pkgs.map(cmPkgItemHtml).join("")}</div>`
    : `<div class="cm-empty-mini">${invalid ? "该账号登录已失效，暂时拿不到额度包明细。请重新登录对应客户端后，再点右上角「刷新」。" : failed ? "额度查询失败，暂时拿不到额度包明细。请确认账号登录状态后，再点右上角「刷新」。" : "该平台暂未返回额度包明细，点右上角「刷新」可重新获取。"}</div>`;
  const totalPkgs = pkgsAll.length;
  const groupedHtml = wbGroups.length ? wbGroups.map(cmCreditGroupHtml).join("") : "";
  const planNoteHtml = !invalid && a.plan_note ? `<div class="cm-plan-note">${esc(a.plan_note)}</div>` : "";
  const mmBits = [];
  if (CREDIT_MODAL.platform === "minimaxcode" && !invalid) {
    if (a.unsubscribed) mmBits.push("未订阅套餐");
    if (a.purchased_credits != null) mmBits.push(`加量包 ${fmtC(a.purchased_credits)}`);
    if (a.gifted_credits != null) mmBits.push(`赠送 ${fmtC(a.gifted_credits)}`);
  }
  const mmExtraHtml = mmBits.length ? `<div class="cm-plan-note">${esc(mmBits.join(" · "))}</div>` : "";
  $("#cm-body").innerHTML = planNoteHtml + mmExtraHtml + stats
    + (wbGroups.length ? `<div class="cm-sec-title">积分明细<span>${totalPkgs} 个积分包 · ${wbGroups.length} 个分组</span></div>${groupedHtml}`
      : cmMonthlyHtml(monthly, monthlyPkgs)
        + (pkgs.length || !monthly ? `<div class="cm-sec-title">额度明细<span>${totalPkgs} 个额度包</span></div>${pkgHtml}` : ""));
  renderCreditExtra(CREDIT_MODAL.platform, CREDIT_MODAL.accId);
}

let CM_USAGE = null; // { key, kind, loading, data, error }
function wbCreditPkgRow(raw, expired) {
  const num = (v) => {
    if (v == null || v === "") return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  };
  const capacity = num(raw.CapacitySizePrecise) ?? 0;
  const total = capacity > 0 ? capacity : Math.max(0, num(raw.CycleCapacitySizePrecise) ?? 0);
  const usedValue = capacity > 0 ? raw.CapacityUsedPrecise : raw.CycleCapacityUsedPrecise;
  const remainValue = capacity > 0 ? raw.CapacityRemainPrecise : raw.CycleCapacityRemainPrecise;
  const expiredUsed = expired ? num(raw.ActualCycleCapacityUsed) : null;
  const used = Math.max(0, expiredUsed ?? num(usedValue) ?? total - (num(remainValue) ?? 0));
  const attrs = Array.isArray(raw.AccountAttributes) ? raw.AccountAttributes : [];
  const reason = attrs.find((a) => a && a.Key === "grantReason");
  const packageName = typeof raw.PackageName === "string" ? raw.PackageName.trim() : "";
  const name = (reason && typeof reason.Value === "string" ? reason.Value.trim() : "") || packageName || "额度包";
  const expireRaw = raw.DeductionEndTime || raw.ExpiredTime || raw.CycleEndTime || "";
  let expireAt = null;
  if (expireRaw) {
    const d = new Date(String(expireRaw).replace(" ", "T"));
    if (!isNaN(d.getTime())) expireAt = d.getTime();
  }
  return {
    id: raw.ResourceId != null ? String(raw.ResourceId) : "",
    name, total, used, left: Math.max(0, total - used), expireAt,
  };
}
function fmtPkgTime(ms) {
  if (!ms) return "";
  const d = new Date(Number(ms));
  if (isNaN(d.getTime())) return "";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function renderCreditExtra(platform, accId) {
  const el = $("#cm-extra"); if (!el) return;
  const isMm = platform === "minimaxcode";
  if (!WB_PROBE_PLATFORMS.includes(platform) && !isMm) { el.innerHTML = ""; return; }
  const key = `${platform}::${accId}`;
  const st = CM_USAGE && CM_USAGE.key === key ? CM_USAGE : null;
  let body = "";
  if (st?.loading) body = `<div class="cm-extra-box">正在查询…</div>`;
  else if (st?.error) body = `<div class="cm-extra-box">${esc(st.error)}</div>`;
  else if (st?.kind === "recent") {
    const items = Array.isArray(st.data) ? st.data : [];
    body = `<div class="cm-extra-box"><h4>最近 30 天积分消耗</h4>` + (items.length
      ? items.map((it) => `<div class="cm-extra-row"><span>${esc(it.model || "—")} · ${esc(String(it.requestTime || "").slice(0, 16))}</span><span>${esc(it.credit ?? "—")}</span></div>`).join("")
      : `<div class="cm-empty-mini">暂无消耗记录</div>`) + `</div>`;
  } else if (st?.kind === "enterprise") {
    body = `<div class="cm-extra-box"><h4>企业用量</h4><pre style="white-space:pre-wrap;margin:0;font-size:11.5px">${esc(JSON.stringify(st.data ?? {}, null, 2))}</pre></div>`;
  } else if (st?.kind === "packages") {
    const rows = Array.isArray(st.data) ? st.data : [];
    const title = st.expired ? "已过期积分包" : "当前积分包";
    const list = rows.length
      ? rows.map((row) => `<div class="cm-extra-row"><span>${esc(row.name || "额度包")}${row.expireAt ? ` · 到期 ${esc(fmtPkgTime(row.expireAt))}` : ""}</span><span>剩余 ${fmtC(row.left)} / ${fmtC(row.total)}</span></div>`).join("")
      : `<div class="cm-empty-mini">${st.expired ? "暂无已过期积分包" : "暂无当前积分包"}</div>`;
    body = `<div class="cm-extra-box"><h4>${title}</h4>${list}${st.hasMore
      ? `<div style="margin-top:8px"><button class="btn small" type="button" data-act="cm-pkgs-more" data-pf="${esc(platform)}" data-acc="${esc(accId)}">加载更多</button></div>` : ""}</div>`;
  }
  const mmButtons = `<button class="btn small" type="button" data-act="cm-pkgs-valid" data-pf="${esc(platform)}" data-acc="${esc(accId)}">当前积分包</button>
      <button class="btn small" type="button" data-act="cm-pkgs-expired" data-pf="${esc(platform)}" data-acc="${esc(accId)}">过期积分包</button>`;
  const wbButtons = `<button class="btn small" type="button" data-act="cm-recent" data-pf="${esc(platform)}" data-acc="${esc(accId)}">最近积分消耗</button>
      <button class="btn small" type="button" data-act="cm-pkgs-valid" data-pf="${esc(platform)}" data-acc="${esc(accId)}">当前积分包</button>
      <button class="btn small" type="button" data-act="cm-pkgs-expired" data-pf="${esc(platform)}" data-acc="${esc(accId)}">过期积分包</button>
      <button class="btn small" type="button" data-act="cm-enterprise" data-pf="${esc(platform)}" data-acc="${esc(accId)}">企业用量</button>
      <button class="btn small" type="button" data-act="cm-probe" data-pf="${esc(platform)}" data-acc="${esc(accId)}">模型探测</button>`;
  el.innerHTML = `<div class="cm-extra-bar">${isMm ? mmButtons : wbButtons}</div>${body}`;
}

async function cmLoadUsage(platform, accId, kind) {
  if (!WB_PROBE_PLATFORMS.includes(platform)) return;
  const key = `${platform}::${accId}`;
  CM_USAGE = { key, kind, loading: true, data: null, error: "" };
  renderCreditExtra(platform, accId);
  try {
    const r = await api(`/api/accounts/usage/${kind}`, { platform, account_id: accId });
    if (!r.ok) throw new Error(r.error || "查询失败");
    CM_USAGE = { key, kind, loading: false, data: kind === "recent" ? (r.items || []) : r.data, error: "" };
  } catch (e) {
    CM_USAGE = { key, kind, loading: false, data: null, error: e.message || "查询失败" };
  }
  renderCreditExtra(platform, accId);
}

async function cmLoadPackages(platform, accId, expired, page = 1) {
  if (!WB_PROBE_PLATFORMS.includes(platform) && platform !== "minimaxcode") return;
  const key = `${platform}::${accId}`;
  const prev = CM_USAGE && CM_USAGE.key === key ? CM_USAGE : null;
  const rows = page === 1 ? [] : (prev && prev.kind === "packages" ? prev.data || [] : []);
  CM_USAGE = { key, kind: "packages", loading: true, data: rows, error: "", expired, page, hasMore: false };
  renderCreditExtra(platform, accId);
  try {
    const r = await api("/api/accounts/usage/credit-packages", {
      platform, account_id: accId, expired: !!expired, page,
      locale: navigator.language || "zh",
    });
    if (!r.ok) throw new Error(r.error || "积分包查询失败");
    const seen = new Set(rows.map((row) => row.id).filter(Boolean));
    const next = (r.items || []).map((raw) => wbCreditPkgRow(raw, expired)).filter((row) => {
      if (!row.id) return true;
      if (seen.has(row.id)) return false;
      seen.add(row.id);
      return true;
    });
    CM_USAGE = {
      key, kind: "packages", loading: false, data: [...rows, ...next], error: "",
      expired, page, hasMore: !!r.hasMore,
    };
  } catch (e) {
    CM_USAGE = { key, kind: "packages", loading: false, data: rows,
                 error: e.message || "积分包查询失败", expired, page, hasMore: false };
  }
  renderCreditExtra(platform, accId);
}

let PROBE_STATE = null; // { platform, accountId, models, loading, error, selected, result }
function closeProbeModal() {
  PROBE_STATE = null;
  const m = $("#modal-probe"); if (m) m.hidden = true;
}
async function openProbeModal(platform, accountId) {
  if (!WB_PROBE_PLATFORMS.includes(platform)) { toast("该平台暂不支持模型探测", 2800); return; }
  PROBE_STATE = { platform, accountId, models: [], loading: true, error: "", selected: "", result: "", quota: "", keepConversation: false };
  const keepEl = $("#probe-keep"); if (keepEl) keepEl.checked = false;
  $("#modal-probe").hidden = false;
  renderProbeModal();
  await probeLoadModels();
}
async function probeLoadModels() {
  const st = PROBE_STATE; if (!st) return;
  st.loading = true; st.error = ""; renderProbeModal();
  try {
    const r = await api("/api/models/cloud", { platform: st.platform, account_id: st.accountId });
    if (!r.ok) throw new Error(r.error || "读取模型列表失败");
    st.models = Array.isArray(r.models) ? r.models : [];
    if (!st.selected && st.models.length) st.selected = st.models[0].id;
  } catch (e) {
    st.error = e.message || "读取模型列表失败";
  }
  st.loading = false; renderProbeModal();
}
async function probeRunModel(model) {
  const st = PROBE_STATE; if (!st || !model) return;
  st.selected = model; st.result = "正在探测…"; renderProbeModal();
  try {
    const r = await api("/api/models/probe", {
      platform: st.platform, account_id: st.accountId, model,
      keepConversation: !!st.keepConversation,
    });
    const lines = [`状态：${r.status || "unknown"}`];
    if (r.message) lines.push(`信息：${r.message}`);
    if (r.reply) lines.push(`回复：${r.reply}`);
    if (r.httpStatus != null) lines.push(`HTTP：${r.httpStatus}`);
    if (r.conversationId) lines.push(`临时会话：${r.conversationId}${r.conversationDeleted ? "（已清理）" : (st.keepConversation ? "（已保留）" : "")}`);
    if (r.cleanupError) lines.push(`清理失败：${r.cleanupError}`);
    st.result = lines.join("\n");
    try {
      const q = await api("/api/models/free-quota", { platform: st.platform, account_id: st.accountId, model });
      st.quota = q.ok ? (q.quota ? `免费额度剩余 ${Math.round(q.quota.remainPercent)}%` : "暂无免费额度信息") : (q.error || "免费额度查询失败");
    } catch (_) { st.quota = ""; }
  } catch (e) {
    st.result = "探测失败：" + (e.message || "未知错误");
    st.quota = "";
  }
  renderProbeModal();
}
function renderProbeModal() {
  const st = PROBE_STATE; if (!st) return;
  const meta = platformMetaOf(st.platform);
  $("#probe-title").textContent = `模型探测 · ${meta.label}`;
  $("#probe-sub").textContent = `账号 ${String(st.accountId).slice(0, 8)} · 使用临时会话验证模型可用性`;
  const keepEl = $("#probe-keep"); if (keepEl) keepEl.checked = !!st.keepConversation;
  const body = $("#probe-body");
  if (st.loading) body.innerHTML = `<div class="cm-extra-box">正在读取云端模型列表…</div>`;
  else if (st.error) body.innerHTML = `<div class="cm-extra-box">${esc(st.error)}</div>`;
  else if (!st.models.length) body.innerHTML = `<div class="cm-extra-box">云端未返回模型列表</div>`;
  else body.innerHTML = st.models.map((m) => `<button class="probe-model ${st.selected === m.id ? "on" : ""}" type="button" data-probe-model="${esc(m.id)}">${esc(m.name || m.id)}${m.isDefault ? " · 默认" : ""}</button>`).join("");
  const res = $("#probe-result");
  res.textContent = [st.quota ? `免费额度：${st.quota}` : "", st.result || ""].filter(Boolean).join("\n\n") || "选择一个模型开始探测。";
}

/* ---------------- 签到任务（统一签到 + 设置） ---------------- */
const IC = {
  check: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12.2l2.6 2.6 5.4-5.6"/></svg>`,
  x: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/></svg>`,
  ban: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M6 6l12 12"/></svg>`,
  clock: `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7.5V12l3 1.8"/></svg>`,
  gift: `<svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>`,
};
function renderTasks() {
  if (!$("#checkin-list")) return; // 签到任务页已改为平台签到弹窗
  const { accounts, logs, config } = TASKS;
  const cfg = config || { enabled: true, window_start: 510, window_end: 630, max_retries: 0, retry_interval: 5 };
  const now = new Date();
  const todayStr = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  const isOk = (a) => a.last_checkin_date === todayStr && ["success", "already_checked"].includes(a.last_checkin_status);
  const isInvalid = (a) => a.status === "invalid";
  const isFail = (a) => a.last_checkin_date === todayStr && ["failed", "error"].includes(a.last_checkin_status);
  const okN = accounts.filter(isOk).length;
  const invalidN = accounts.filter((a) => !isOk(a) && isInvalid(a)).length;
  const pendingN = accounts.length - okN - invalidN;

  $("#ck-summary").innerHTML = `
    <span class="ck-stat ok">${IC.check} ${okN} 已签到</span>
    <span class="ck-stat todo">${IC.x} ${pendingN} 未签到</span>
    ${invalidN ? `<span class="ck-stat bad">${IC.ban} ${invalidN} 不可用</span>` : ""}
    <button class="ck-auto ${cfg.enabled ? "on" : "off"}" id="btn-auto-chip" title="点击修改自动签到设置">${IC.clock} ${cfg.enabled ? `自动签到 (${fmtMinute(cfg.window_start)}-${fmtMinute(cfg.window_end)})` : "自动签到未开启"}</button>`;

  const runBtn = $("#btn-run-all");
  if (runBtn) {
    const allDone = accounts.length > 0 && accounts.every(isOk);
    const want = allDone ? "done" : "todo";
    if (runBtn.dataset.state !== want) {
      runBtn.dataset.state = want;
      runBtn.innerHTML = allDone ? `${IC.check} 今日已完成` : `${IC.gift} 一键签到`;
    }
    runBtn.disabled = allDone;
    runBtn.title = allDone ? "所有账号今天都已完成签到" : "对所有未签到账号执行签到";
  }

  $("#checkin-list").innerHTML = accounts.length ? accounts.map((a) => {
    const ok = isOk(a);
    const invalid = !ok && isInvalid(a);
    const failed = !ok && !invalid && isFail(a);
    const total = a.credit_detail?.total != null ? a.credit_detail.total : a.credits;
    let statusHtml;
    if (ok) statusHtml = `<span class="ck-status ok">${IC.check} 已签到</span>`;
    else if (invalid) statusHtml = `<span class="ck-status bad">${IC.ban} 登录失效</span>`;
    else if (failed) statusHtml = `<span class="ck-status todo">${IC.x} 签到失败</span>`;
    else statusHtml = `<span class="ck-status todo">${IC.x} 未签到</span>`;
    const err = (failed || invalid) && a.last_checkin_message ? `<div class="ck-row-err">${esc(a.last_checkin_message)}</div>` : "";
    const meta = [];
    if (ok) meta.push(`<span class="ck-reward"><svg viewBox="0 0 24 24"><path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7zM12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"/></svg>+${a.credits ?? 50} 积分</span>`);
    if (total != null) meta.push(`<span class="ck-total">总积分 ${fmtC(total)}</span>`);
    const schedule = cfg.enabled
      ? `计划 ${fmtMinute(a.schedule_minute)} · 窗口 ${fmtMinute(cfg.window_start)}–${fmtMinute(cfg.window_end)}`
      : `手动签到 · 自动签到已关闭`;
    let action;
    if (ok) action = `<button class="btn small ck-claimed" disabled>${IC.check} 已领取</button>`;
    else if (invalid) action = `<button class="btn small warn" data-act="relogin">重新登录</button>`;
    else action = `<button class="btn primary small" data-act="checkin">${IC.x.replace('<path d="M9 9l6 6M15 9l-6 6"/>','<path d="M12 8v8M8 12h8"/>').replace('<circle cx="12" cy="12" r="9"/>','<path d="M20 12v8H4v-8M2 7h20v5H2zM12 22V7"/>')} 签到</button>`;
    return `<div class="ck-row ${ok ? "is-ok" : invalid ? "is-bad" : "is-todo"}" data-id="${a.id}">
      <div class="ck-row-main">
        <div class="ck-avatar">${esc((a.name || "T").trim().slice(0, 1).toUpperCase())}</div>
        <div class="ck-row-id">
          <div class="ck-row-name">${esc(a.name || a.uid || "TRAE 账号")}</div>
          <div class="ck-row-sub">TRAE 国内版 · ${esc(schedule)}</div>
          ${err}
        </div>
      </div>
      <div class="ck-row-mid">${statusHtml}${meta.join("")}</div>
      <div class="ck-row-act">${action}</div>
    </div>`;
  }).join("") : `<div class="ck-empty">还没有账号，先到「账号管理」添加 TRAE 国内版账号。</div>`;

  $("#task-logs").innerHTML = logs.length ? logs.map((l) => {
    const ok = l.status === "success" || l.status === "already_checked";
    const bad = l.status === "failed" || l.status === "error" || l.status === "invalid";
    return `<div class="log-item"><span class="log-dot ${ok ? "ok" : bad ? "bad" : ""}"></span>
      <span class="log-time">${esc((l.ts || "").slice(11, 19))}</span>
      <span class="log-who">${esc(l.account_name || "")}</span>
      <span>${esc(l.message || l.status)}</span></div>`;
  }).join("") : `<div class="empty">今天还没有运行记录</div>`;

  // 把设置值填进同页的设置卡
  if (config) fillCheckinSettings(cfg);
}

/* ---------------- 签到设置（同页内联） ---------------- */
const toMin = (hhmm) => {
  const [h, m] = String(hhmm || "0:0").split(":").map(Number);
  return (h || 0) * 60 + (m || 0);
};
/* 时间段用「小时 / 分钟」下拉框，避免原生 time 输入在 WKWebView 里分段输入串位（如输入 16 变成 06） */
function ensureTimeOptions() {
  const fill = (el, max, label) => {
    if (!el || el.dataset.ready) return;
    let h = "";
    for (let i = 0; i <= max; i++) { const v = String(i).padStart(2, "0"); h += `<option value="${v}">${v}</option>`; }
    el.innerHTML = h; el.dataset.ready = "1"; el.setAttribute("aria-label", label);
  };
  fill($("#sch-start-h"), 23, "开始小时"); fill($("#sch-end-h"), 24, "结束小时");
  fill($("#sch-start-m"), 59, "开始分钟"); fill($("#sch-end-m"), 59, "结束分钟");
}
function setTimeSelects(prefix, hhmm) {
  ensureTimeOptions();
  const [h, m] = fmtMinute(hhmm).split(":");
  const he = $(`#${prefix}-h`), me = $(`#${prefix}-m`);
  if (he) he.value = h; if (me) me.value = m;
}
function getTimeSelects(prefix) {
  ensureTimeOptions();
  const he = $(`#${prefix}-h`), me = $(`#${prefix}-m`);
  const hh = he ? he.value : "00";
  let mm = me ? me.value : "00";
  if (prefix === "sch-end" && hh === "24") mm = "00";
  return `${hh}:${mm}`;
}
function fillCheckinSettings(cfg) {
  if (!$("#sch-enabled")) return;
  ensureTimeOptions();
  $("#sch-enabled").checked = !!cfg.enabled;
  $("#sch-enabled-txt").textContent = cfg.enabled ? "已开启" : "已关闭";
  setTimeSelects("sch-start", cfg.window_start ?? 510);
  setTimeSelects("sch-end", cfg.window_end ?? 630);
  $("#sch-retries").value = cfg.max_retries ?? 0;
  $("#sch-interval").value = cfg.retry_interval ?? 5;
  const xhxOpen = $("#sch-xhx-open");
  if (xhxOpen) xhxOpen.checked = cfg.xhx_claim_auto_open !== false;
  $("#sch-err").hidden = true;
}
async function openCheckinSettings() {
  openCheckinModal("trae_cn", { focusSettings: true });
}

async function saveCheckinSettings() {
  const btn = $("#sch-save");
  const ws = toMin(getTimeSelects("sch-start")), we = toMin(getTimeSelects("sch-end"));
  const err = $("#sch-err");
  err.hidden = true;
  if (ws >= we) {
    err.textContent = "结束时间必须晚于开始时间"; err.hidden = false; return;
  }
  btn.disabled = true;
  try {
    const xhxOpen = $("#sch-xhx-open");
    const payload = {
      enabled: $("#sch-enabled").checked,
      window_start: ws, window_end: we,
      max_retries: Number($("#sch-retries").value || 0),
      retry_interval: Number($("#sch-interval").value || 5),
      platform: (CK_MODAL && CK_MODAL.pid) || "",
    };
    if (xhxOpen) payload.xhx_claim_auto_open = !!xhxOpen.checked;
    const r = await api("/api/checkin/config", payload);
    toast("签到设置已保存");
    [TASKS, ACC, OV] = await Promise.all([api("/api/tasks"), api("/api/accounts"), api("/api/overview")]);
    CK_SETTINGS_OPEN = false;
    renderDash(); renderAccounts(); renderTasks();
    if (r.config) fillCheckinSettings(r.config);
    renderCheckinModal();
  } catch (e) {
    err.textContent = e.message; err.hidden = false;
  }
  btn.disabled = false;
}

function traecEnsureTimeOptions() {
  const fill = (el, max) => {
    if (!el || el.dataset.ready) return;
    let html = "";
    for (let i = 0; i <= max; i++) {
      const value = String(i).padStart(2, "0");
      html += `<option value="${value}">${value}</option>`;
    }
    el.innerHTML = html;
    el.dataset.ready = "1";
  };
  fill($("#traec-start-h"), 23);
  fill($("#traec-end-h"), 24);
  fill($("#traec-start-m"), 59);
  fill($("#traec-end-m"), 59);
}

function traecSetTime(prefix, minutes) {
  traecEnsureTimeOptions();
  const [hour, minute] = fmtMinute(minutes).split(":");
  if ($(`#${prefix}-h`)) $(`#${prefix}-h`).value = hour;
  if ($(`#${prefix}-m`)) $(`#${prefix}-m`).value = minute;
}

function traecGetTime(prefix) {
  traecEnsureTimeOptions();
  const hour = $(`#${prefix}-h`)?.value || "00";
  const minute = $(`#${prefix}-m`)?.value || "00";
  return toMin(`${hour}:${prefix === "traec-end" && hour === "24" ? "00" : minute}`);
}

function traecFillConfig(cfg) {
  if (!cfg || !$("#traec-enabled")) return;
  $("#traec-enabled").checked = !!cfg.enabled;
  $("#traec-enabled-state").textContent = cfg.enabled ? "已开启" : "已关闭";
  traecSetTime("traec-start", cfg.window_start ?? 360);
  traecSetTime("traec-end", cfg.window_end ?? 720);
  $("#traec-retries").value = cfg.max_retries ?? 0;
  $("#traec-interval").value = cfg.retry_interval ?? 5;
}

function traecLogStatus(status) {
  const meta = {
    success: ["成功", "ok"], already_checked: ["已签到", "ok"],
    failed: ["失败", "bad"], partial: ["部分成功", "warn"],
    inactive: ["不可用", "muted"], no_accounts: ["无账号", "muted"],
  };
  return meta[status] || [status || "未知", "muted"];
}

function traecDuration(ms) {
  const value = Math.max(0, Number(ms || 0));
  if (!value) return "";
  return value >= 1000 ? `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)} 秒` : `${Math.round(value)} ms`;
}

function renderTraeCheckinModal() {
  const state = TRAE_CK_MODAL;
  if (!state || !$("#modal-trae-checkin") || $("#modal-trae-checkin").hidden) return;
  const mm = state.pid === "minimaxcode";
  const label = platformMetaOf(state.pid).label;
  if ($("#traec-badge")) $("#traec-badge").textContent = mm ? "MINIMAX" : "TRAE";
  if ($("#traec-desc")) {
    $("#traec-desc").textContent = mm
      ? "MiniMax Code 每个账号每天只签到一次；每次任务会记录到下方日志。"
      : "国内版与 SOLO 国内版共用同一套配置，同 UID 只签到一次；每次任务会记录到下方日志。";
  }
  if ($("#traec-enabled-title")) $("#traec-enabled-title").textContent = `启用 ${mm ? "MiniMax" : "TRAE"} 自动签到`;
  const err = $("#traec-err");
  if (err) {
    err.hidden = !state.error;
    err.textContent = state.error || "";
  }
  const busy = !!state.busy;
  ["#traec-refresh", "#traec-clear", "#traec-run", "#traec-save"].forEach((id) => {
    const button = $(id);
    if (button) button.disabled = busy || state.loading;
  });
  if (state.config) traecFillConfig(state.config);
  const logs = Array.isArray(state.logs) ? state.logs : [];
  $("#traec-log-summary").textContent = state.loading
    ? "加载中…"
    : `${logs.length} 天记录 · 最近 ${logs[0]?.timestamp || "暂无"}`;
  $("#traec-logs").innerHTML = state.loading
    ? `<div class="traec-empty">正在读取运行记录…</div>`
    : !logs.length
      ? `<div class="traec-empty">还没有自动签到运行记录</div>`
      : logs.map((log, index) => {
          const details = Array.isArray(log.details) ? log.details : [];
          const status = log.status || "failed";
          const [statusText, tone] = traecLogStatus(status);
          const duration = traecDuration(log.duration_ms ?? log.durationMs);
          const counts = [
            `成功 ${Number(log.success_count ?? log.successCount ?? 0)}`,
            `已签到 ${Number(log.already_checked_count ?? log.alreadyCheckedCount ?? 0)}`,
            `失败 ${Number(log.failed_count ?? log.failedCount ?? 0)}`,
          ];
          const inactive = Number(log.inactive_count ?? log.inactiveCount ?? 0);
          if (inactive) counts.push(`不可用 ${inactive}`);
          const detailHtml = details.map((item) => {
            const [itemText, itemTone] = traecLogStatus(item.status);
            const name = item.email || item.name || item.accountId || item.account_id || "账号";
            const time = item.time ? ` · ${item.time}` : "";
            const message = item.message ? `<span>${esc(item.message)}</span>` : "";
            return `<div class="traec-row">
              <span class="traec-dot ${esc(itemTone)}"></span>
              <div><b>${esc(name)}</b><small>${esc(itemText + time)}${message}</small></div>
            </div>`;
          }).join("");
          return `<details class="traec-log" ${index === 0 ? "open" : ""}>
            <summary>
              <span class="traec-log-date">${esc(log.date || String(log.timestamp || "").slice(0, 10) || "—")}</span>
              <span class="traec-status ${esc(tone)}">${esc(statusText)}</span>
              <span class="traec-log-counts">${esc(counts.join(" · "))}</span>
              <span class="traec-log-duration">${esc(duration)}</span>
            </summary>
            <div class="traec-details">${detailHtml || `<div class="traec-empty small">本轮没有账号明细</div>`}</div>
          </details>`;
        }).join("");
}

async function loadTraeCheckinModal(quiet = false) {
  const state = TRAE_CK_MODAL;
  if (!state) return;
  const base = state.pid === "minimaxcode" ? "/api/minimax/auto-checkin" : "/api/trae/auto-checkin";
  if (!quiet) state.loading = true;
  state.error = "";
  renderTraeCheckinModal();
  try {
    const [configRes, logsRes] = await Promise.all([
      api(`${base}/config`),
      api(`${base}/logs?limit=30`),
    ]);
    if (TRAE_CK_MODAL !== state) return;
    state.config = configRes.config || null;
    state.logs = Array.isArray(logsRes.logs) ? logsRes.logs : [];
  } catch (e) {
    if (TRAE_CK_MODAL !== state) return;
    state.error = e.message || `读取 ${platformMetaOf(state.pid).label} 自动签到信息失败`;
  }
  state.loading = false;
  renderTraeCheckinModal();
}

function openTraeCheckinModal(pid = "trae_cn") {
  const target = pid === "minimaxcode" ? pid : (isTraeCnPlatform(pid) ? pid : "trae_cn");
  TRAE_CK_MODAL = {
    pid: target,
    config: null, logs: [], loading: true, busy: false, error: "",
  };
  const modal = $("#modal-trae-checkin");
  if (!modal) return;
  modal.hidden = false;
  traecEnsureTimeOptions();
  renderTraeCheckinModal();
  loadTraeCheckinModal();
}

function closeTraeCheckinModal() {
  TRAE_CK_MODAL = null;
  const modal = $("#modal-trae-checkin");
  if (modal) modal.hidden = true;
}

async function saveTraeCheckinSettings() {
  const state = TRAE_CK_MODAL;
  if (!state) return;
  const base = state.pid === "minimaxcode" ? "/api/minimax/auto-checkin" : "/api/trae/auto-checkin";
  const label = platformMetaOf(state.pid).label;
  const start = traecGetTime("traec-start");
  const end = traecGetTime("traec-end");
  if (start >= end) {
    state.error = "结束时间必须晚于开始时间";
    renderTraeCheckinModal();
    return;
  }
  state.busy = true;
  state.error = "";
  renderTraeCheckinModal();
  try {
    const result = await api(`${base}/config`, {
      enabled: $("#traec-enabled").checked,
      window_start: start,
      window_end: end,
      max_retries: Number($("#traec-retries").value || 0),
      retry_interval: Number($("#traec-interval").value || 5),
    });
    if (TRAE_CK_MODAL !== state) return;
    state.config = result.config || state.config;
    toast(`${label} 自动签到设置已保存`);
    loadTraeCheckinModal(true);
  } catch (e) {
    state.error = e.message || "保存失败";
  }
  state.busy = false;
  renderTraeCheckinModal();
}

async function runTraeCheckinNow() {
  const state = TRAE_CK_MODAL;
  if (!state || state.busy) return;
  const base = state.pid === "minimaxcode" ? "/api/minimax/auto-checkin" : "/api/trae/auto-checkin";
  const label = platformMetaOf(state.pid).label;
  state.busy = true;
  state.error = "";
  renderTraeCheckinModal();
  try {
    const result = await api(`${base}/run-now`, { force: true });
    const done = Array.isArray(result.results) ? result.results.length : 0;
    if (result && result.status === "already_running") {
      toast(`${label} 签到正在执行中，请稍候`);
    } else {
      toast(done ? `${label} 签到已执行，共处理 ${done} 个账号` : `当前没有可执行的 ${label} 账号`);
    }
    [ACC, OV, TASKS] = await Promise.all([
      api("/api/accounts").catch(() => ACC),
      api("/api/overview").catch(() => OV),
      api("/api/tasks").catch(() => TASKS),
    ]);
    renderAccounts();
    renderDash();
    await loadTraeCheckinModal(true);
  } catch (e) {
    state.error = e.message || "执行失败";
  }
  state.busy = false;
  renderTraeCheckinModal();
}

async function clearTraeCheckinLogs() {
  const state = TRAE_CK_MODAL;
  if (!state || state.busy) return;
  const base = state.pid === "minimaxcode" ? "/api/minimax/auto-checkin" : "/api/trae/auto-checkin";
  const label = platformMetaOf(state.pid).label;
  state.busy = true;
  state.error = "";
  renderTraeCheckinModal();
  try {
    await api(`${base}/logs/clear`, {});
    if (TRAE_CK_MODAL !== state) return;
    state.logs = [];
    toast(`${label} 运行记录已清空`);
  } catch (e) {
    state.error = e.message || "清空失败";
  }
  state.busy = false;
  renderTraeCheckinModal();
}

async function refreshCheckinStatus(btn) {
  btn.disabled = true;
  const old = btn.innerHTML;
  btn.textContent = "刷新中…";
  try {
    const r = await api("/api/checkin/refresh-status", {});
    toast(traeStatusSummary(r.results));
    TASKS = await api("/api/tasks"); renderTasks();
    ACC = await api("/api/accounts"); if (VIEW === "accounts") renderAccounts();
    loadAll().catch(() => {});
  } catch (err) { toast("刷新失败：" + err.message); }
  btn.disabled = false;
  btn.innerHTML = old;
}

async function runAllCheckin(btn, pid) {
  const isIcon = !!(btn && btn.classList.contains("pf-act"));
  if (btn) { btn.disabled = true; if (isIcon) btn.classList.add("is-loading"); }
  const old = isIcon ? "" : (btn ? btn.textContent : "");
  try {
    if (btn && !isIcon) btn.textContent = "签到中…";
    const r = await api("/api/checkin/run-all", pid ? { platform: pid } : {});
    const done = r.results.filter((x) => x.ok && !x.skipped && x.status !== "inactive").length;
    const inactive = r.results.filter((x) => x.status === "inactive").length;
    const skipped = r.results.filter((x) => x.skipped && x.status !== "inactive").length;
    const failed = r.results.filter((x) => !x.ok && x.status !== "inactive").length;
    const claimKeys = xhxClaimKeysFromResults(r.results);
    if (claimKeys.length) startXhxClaimPoll(claimKeys);
    if (!r.results.length) toast("暂无可执行的账号");
    else toast(`本次签到 ${done} 个${skipped ? `，跳过已签到 ${skipped} 个` : ""}${inactive ? `，不可签到 ${inactive} 个` : ""}${failed ? `，失败 ${failed} 个` : ""}${claimKeys.length ? "，小浣熊已打开领取页，完成验证后自动刷新" : ""}`);
    TASKS = await api("/api/tasks"); renderTasks();
    ACC = await api("/api/accounts"); if (VIEW === "accounts") renderAccounts();
    loadAll().catch(() => {});
  } catch (err) { toast("运行失败：" + err.message); }
  if (btn) { btn.disabled = false; btn.removeAttribute("data-state"); btn.classList.remove("is-loading"); if (!isIcon) btn.textContent = old; }
  renderTasks();
}

/* ---------------- 平台签到弹窗（参考 Cockpit 每日签到） ---------------- */
let CK_MODAL = null; // { pid }
let CKH_MODAL = null; // { pid, accId, kind, name, history, loading, error }
let CK_SETTINGS_OPEN = false;

const ckTodayStr = () => {
  const n = new Date();
  return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, "0")}-${String(n.getDate()).padStart(2, "0")}`;
};
const ckDaysAgoStr = (days) => {
  const n = new Date();
  n.setDate(n.getDate() - days);
  return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, "0")}-${String(n.getDate()).padStart(2, "0")}`;
};
const CK_HISTORY_DAYS = 14;
const CK_DEFAULT_CFG = { enabled: true, window_start: 510, window_end: 630, max_retries: 0, retry_interval: 5, xhx_claim_auto_open: true };

function ckModeOf(pid) {
  if (isTraePlatform(pid)) return isTraeCnPlatform(pid) ? "managed" : "none";
  if (WB_CHECKIN_PLATFORMS.includes(pid)) return "wb";
  if (pid === "minimaxcode") return "mm";
  if (pid === "xiaohuanxiong") return "xhx";
  if (pid === "doubao") return "db";
  return "none";
}
const RO_CREDIT_UNIT = (pid) => (pid === "doubao" ? "额度" : "积分");
const RO_MANUAL_LABEL = (pid) => (pid === "doubao" ? "需手动签到" : "需手动领取");
function roInactiveMsg(pid, r) {
  if (pid === "doubao" && r && r.message) return r.message;
  return "今日不可签到";
}

function ckAccountsFor(pid) {
  const today = ckTodayStr();
  const meta = platformMetaOf(pid);
  const label = FAMILY_TAB_LABEL[pid] || meta.label;
  const managed = (ACC?.managed || []).filter((a) => a.platform === pid);
  const names = new Set(managed.map((a) => a.name));
  const cg = (OV?.accounts || []).find((g) => g.platform === pid);
  const ros = (cg?.accounts || []).filter((a) => !names.has(a.name));
  const rows = [];

  managed.forEach((a) => {
    const ckOk = a.last_checkin_date === today && ["success", "already_checked"].includes(a.last_checkin_status);
    const invalid = a.status === "invalid";
    const failed = a.last_checkin_date === today && ["failed", "error"].includes(a.last_checkin_status);
    const total = a.credit_detail?.total != null ? a.credit_detail.total : (typeof a.credits === "number" ? a.credits : null);
    let cls, statusTxt, statusIco;
    if (invalid) { cls = "bad"; statusTxt = "登录失效"; statusIco = IC.ban; }
    else if (ckOk) { cls = "ok"; statusTxt = "已签到"; statusIco = IC.check; }
    else if (failed) { cls = "bad"; statusTxt = "签到失败"; statusIco = IC.x; }
    else { cls = "todo"; statusTxt = "未签到"; statusIco = IC.x; }
    let actionHtml;
    if (invalid) actionHtml = `<button class="btn small warn" type="button" data-act="relogin" data-pf="${esc(pid)}">重新登录</button>`;
    else if (ckOk) actionHtml = `<button class="btn small ck-claimed" type="button" disabled>${IC.check} 已领取</button>`;
    else actionHtml = `<button class="btn primary small" type="button" data-mck-act="row-checkin" data-kind="managed" data-acc="${esc(a.id)}">${IC.gift} 签到</button>`;
    rows.push({
      id: a.id, name: a.alias || a.name || a.uid || "TRAE 账号", kind: "managed", ok: ckOk && !invalid, invalid, canCheckin: !invalid,
      cls, statusTxt, statusIco, total, message: a.last_checkin_message || "",
      sub: `${label}${a.schedule_minute != null ? ` · 计划 ${fmtMinute(a.schedule_minute)}` : ""}`,
      actionHtml,
    });
  });

  ros.forEach((a) => {
    const ck = a.checkin || {};
    const ckOk = ["success", "already_checked"].includes(ck.status);
    const invalid = a.status === "invalid" || a.quota_status === "invalid" || ck.status === "invalid";
    const failed = !invalid && ["failed", "error"].includes(ck.status);
    const supported = !!a.checkin_supported;
    const canDirect = WB_CHECKIN_PLATFORMS.includes(pid) || isTraeCnPlatform(pid) || pid === "minimaxcode" || pid === "xiaohuanxiong" || pid === "doubao";
    const total = a.credit_detail?.total != null ? a.credit_detail.total : (a.remaining != null ? a.remaining : null);
    const inactive = ck.status === "inactive";
    const manual = !!ck.manual_required;
    let cls, statusTxt, statusIco;
    if (invalid) { cls = "bad"; statusTxt = "登录失效"; statusIco = IC.ban; }
    else if (ckOk) { cls = "ok"; statusTxt = "已签到"; statusIco = IC.check; }
    else if (failed) { cls = "bad"; statusTxt = "签到失败"; statusIco = IC.x; }
    else if (!supported || inactive) { cls = "gray"; statusTxt = (inactive && manual) ? RO_MANUAL_LABEL(pid) : "不可签到"; statusIco = IC.ban; }
    else { cls = "todo"; statusTxt = "未签到"; statusIco = IC.x; }
    let actionHtml;
    if (invalid && isReauthPlatform(pid)) actionHtml = `<button class="btn primary small" type="button" data-act="reauth" data-pf="${esc(pid)}" data-acc="${esc(a.id || "")}" data-name="${esc(a.alias || a.name || "")}">重新授权</button>`;
    else if (invalid) actionHtml = `<button class="btn small warn" type="button" disabled>请重新登录</button>`;
    else if (ckOk) actionHtml = `<button class="btn small ck-claimed" type="button" disabled>${IC.check} 已领取</button>`;
    else if (inactive) actionHtml = (pid === "xiaohuanxiong" && manual)
      ? `<button class="btn primary small" type="button" data-act="xhx-claim" data-pf="xiaohuanxiong" data-acc="${esc(a.id || "")}" data-name="${esc(a.alias || a.name || "")}">${IC.gift} 领取每日积分</button>`
      : (pid === "doubao" && manual)
        ? `<button class="btn primary small" type="button" data-act="open-doubao" title="在豆包电脑版完成签到后点刷新状态">${IC.gift} 打开豆包电脑版</button>`
        : `<button class="btn small" type="button" disabled>${IC.ban} ${manual ? RO_MANUAL_LABEL(pid) : "今日不可签到"}</button>`;
    else if (canDirect && supported) actionHtml = `<button class="btn primary small" type="button" data-mck-act="row-checkin" data-kind="ro" data-acc="${esc(a.id || "")}">${IC.gift} 签到</button>`;
    else actionHtml = `<button class="btn small" type="button" disabled>暂不支持签到</button>`;
    const subParts = [label];
    const sch = TASKS?.schedules?.[`${pid}::${a.id}`];
    if (sch && sch.minute != null) subParts.push(`计划 ${fmtMinute(sch.minute)}`);
    if (ck.at && ckOk) subParts.push(`签到于 ${String(ck.at).slice(0, 5)}`);
    rows.push({
      id: a.id, name: a.alias || a.name || "—", kind: "ro", ok: ckOk && !invalid, invalid, canCheckin: canDirect && supported && !invalid && !inactive,
      cls, statusTxt, statusIco, total, message: invalid ? (isReauthPlatform(pid) ? "账号登录已失效，请点击重新授权" : "账号登录已失效，请重新登录对应客户端") : (ck.message || ""), sub: subParts.join(" · "), actionHtml,
    });
  });
  return rows;
}

function openCheckinModal(pid, opt = {}) {
  if (!pid || pid === "all") pid = "trae_cn";
  CK_MODAL = { pid };
  CK_SETTINGS_OPEN = !!opt.focusSettings && ckModeOf(pid) !== "none";
  $("#modal-checkin").hidden = false;
  renderCheckinModal();
  if (opt.focusSettings) {
    const box = $("#ck-settings");
    if (box && !box.hidden) {
      box.classList.remove("flash"); void box.offsetWidth; box.classList.add("flash");
    }
  }
  Promise.all([
    api("/api/tasks").catch(() => TASKS),
    api("/api/overview").catch(() => OV),
    api("/api/accounts").catch(() => ACC),
  ]).then(([t, o, a]) => {
    if (CK_MODAL && CK_MODAL.pid === pid) {
      TASKS = t; OV = o; ACC = a;
      renderCheckinModal(); renderAccounts(); renderPlatformNav();
    }
  });
}
function closeCheckinModal() { CK_MODAL = null; $("#modal-checkin").hidden = true; }

function renderCheckinModal() {
  if (!CK_MODAL || $("#modal-checkin").hidden) return;
  const pid = CK_MODAL.pid;
  const meta = platformMetaOf(pid);
  const label = FAMILY_TAB_LABEL[pid] || meta.label;
  const rows = ckAccountsFor(pid);
  const mode = ckModeOf(pid);
  const today = ckTodayStr();
  const okN = rows.filter((r) => r.ok).length;
  const badN = rows.filter((r) => r.cls === "bad").length;
  const grayN = rows.filter((r) => r.cls === "gray").length;
  const todoN = Math.max(0, rows.length - okN - badN - grayN);

  const canAuto = mode !== "none";
  const cfg = (TASKS?.configs && TASKS.configs[pid]) || TASKS?.config || CK_DEFAULT_CFG;
  $("#ck-head-logo").innerHTML = logoHtml(pid, meta.mono, meta.color, "ck-head-ico");
  $("#ck-title").textContent = `每日签到 · ${label}`;
  $("#ck-sub").textContent = `${today} · 共 ${rows.length} 个账号`;
  $("#mck-summary").innerHTML = `
    <span class="ck-stat ok">${IC.check} ${okN} 已签到</span>
    <span class="ck-stat todo">${IC.x} ${todoN} 未签到</span>
    ${badN ? `<span class="ck-stat bad">${IC.ban} ${badN} 不可用</span>` : ""}
    ${grayN ? `<span class="ck-stat bad">${IC.ban} ${grayN} 不可签到</span>` : ""}
    ${canAuto ? `<button class="ck-auto-chip ${cfg.enabled ? "on" : "off"} ${CK_SETTINGS_OPEN ? "is-open" : ""}" id="ck-auto-chip" type="button" title="点击${CK_SETTINGS_OPEN ? "收起" : "展开"}自动签到设置">${IC.clock}<span>${cfg.enabled ? `自动签到 (${fmtMinute(cfg.window_start)}-${fmtMinute(cfg.window_end)})` : "自动签到未开启"}</span></button>` : ""}`;

  const runBtn = $("#ck-run-all");
  if (runBtn) {
    const pending = rows.filter((r) => r.canCheckin && !r.ok && !r.invalid);
    const hasCheckinable = rows.some((r) => r.canCheckin);
    if (mode === "none") {
      runBtn.innerHTML = "暂不支持签到";
      runBtn.disabled = true;
      runBtn.title = "该平台暂未接入签到";
    } else if (pending.length) {
      runBtn.innerHTML = `${IC.gift} 一键签到`;
      runBtn.disabled = false;
      runBtn.title = "对所有未签到账号执行签到";
    } else if (hasCheckinable) {
      runBtn.innerHTML = `${IC.check} 今日已完成`;
      runBtn.disabled = true;
      runBtn.title = "所有可签到账号今日都已完成";
    } else {
      runBtn.innerHTML = "暂无可签到账号";
      runBtn.disabled = true;
      runBtn.title = rows.length ? "所有账号均不可用或暂不可签到" : "暂无账号";
    }
  }

  const sheet = $("#ck-settings"), gear = $("#ck-gear"), footNote = $("#ck-foot-note");
  if (sheet) sheet.hidden = !(canAuto && CK_SETTINGS_OPEN);
  if (gear) { gear.hidden = !canAuto; gear.classList.toggle("on", CK_SETTINGS_OPEN); gear.setAttribute("aria-expanded", CK_SETTINGS_OPEN ? "true" : "false"); }
  if (footNote) footNote.textContent = canAuto ? (cfg.enabled ? `自动签到已开启 · 每天 ${fmtMinute(cfg.window_start)}–${fmtMinute(cfg.window_end)} 随机时间` : "自动签到已关闭，仅手动签到") : "";
  const note = $("#ck-note");
  note.hidden = true;
  note.textContent = "";
  if (canAuto) fillCheckinSettings(cfg);

  $("#mck-list").innerHTML = rows.length ? rows.map((r) => `<div class="ck-row ${r.cls === "ok" ? "is-ok" : r.cls === "bad" ? "is-bad" : ""}">
      <div class="ck-row-main">
        ${cardAvatarHtml(pid, meta, r.name, "ck-avatar")}
        <div class="ck-row-id">
          <div class="ck-row-name">${esc(r.name)}</div>
          <div class="ck-row-sub">${esc(r.sub)}</div>
          ${r.message && (r.cls === "bad" || r.cls === "gray") ? `<div class="ck-row-err">${esc(r.message)}</div>` : ""}
        </div>
      </div>
      <div class="ck-row-mid">
        <span class="ck-status ${r.cls}">${r.statusIco} ${r.statusTxt}</span>
        ${r.total != null ? `<span class="ck-total">总${RO_CREDIT_UNIT(pid)} ${fmtC(r.total)}</span>` : ""}
      </div>
      <div class="ck-row-act">${r.actionHtml}</div>
    </div>`).join("")
    : `<div class="ck-empty">还没有「${esc(label)}」账号，先到「账号管理」点右上角「+」添加。</div>`;
}

async function reloadAllData() {
  const [ov, acc, tasks] = await Promise.all([
    api("/api/overview").catch(() => OV),
    api("/api/accounts").catch(() => ACC),
    api("/api/tasks").catch(() => TASKS),
  ]);
  OV = ov; ACC = acc; TASKS = tasks;
  renderDash(); renderAccounts(); renderPlatformNav(); renderCheckinModal(); renderAccountCheckinModal();
}

async function ckRefresh(btn) {
  if (!CK_MODAL) return;
  const pid = CK_MODAL.pid;
  const label = FAMILY_TAB_LABEL[pid] || platformMetaOf(pid).label;
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); }
  try {
    if (isTraeCnPlatform(pid)) {
      const r = await api("/api/checkin/refresh-status", {});
      toast(traeStatusSummary(r.results));
    } else if (WB_CHECKIN_PLATFORMS.includes(pid)) {
      const r1 = await api("/api/wb/refresh-status", { platform: pid });
      if (r1 && r1.ok === false) throw new Error(r1.error || "刷新签到状态失败");
      const r2 = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r2 && r2.ok === false) throw new Error(r2.error || "刷新额度失败");
      toast(`已刷新 ${label} 的签到状态与额度`);
    } else if (pid === "minimaxcode" || pid === "xiaohuanxiong" || pid === "doubao") {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r && r.ok === false) throw new Error(r.error || "刷新失败");
      toast(`已刷新 ${label} 的签到状态与额度`);
    } else {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind: "quota" });
      if (r && r.ok === false) throw new Error(r.error || "刷新失败");
      toast(`已刷新 ${label} 的信息`);
    }
    await reloadAllData();
  } catch (err) { toast("刷新失败：" + err.message); }
  if (btn) { btn.disabled = false; btn.classList.remove("is-loading"); }
}

async function ckRunAll(btn) {
  if (!CK_MODAL) return;
  const pid = CK_MODAL.pid;
  const label = FAMILY_TAB_LABEL[pid] || platformMetaOf(pid).label;
  if (ckModeOf(pid) === "none") { toast("该平台暂不支持签到", 2600); return; }
  const old = btn ? btn.innerHTML : "";
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); btn.textContent = "签到中…"; }
  try {
    const r = await api("/api/checkin/run-all", { platform: pid });
    const results = r.results || [];
    const done = results.filter((x) => x.ok && !x.skipped && x.status !== "inactive").length;
    const inactive = results.filter((x) => x.status === "inactive").length;
    const skipped = results.filter((x) => x.skipped && x.status !== "inactive").length;
    const failed = results.filter((x) => !x.ok && x.status !== "inactive").length;
    const claimKeys = xhxClaimKeysFromResults(results);
    if (claimKeys.length) startXhxClaimPoll(claimKeys);
    if (!results.length) toast("暂无可执行的账号");
    else if (!done && !failed && !inactive && skipped) toast("今日已全部签到，无需重复签到");
    else {
      const errs = results.filter((x) => !x.ok && x.status !== "inactive").map((x) => `${x.name}：${x.message || x.error || ""}`).slice(0, 2);
      toast(`本次签到 ${done} 个${skipped ? `，跳过 ${skipped} 个` : ""}${inactive ? `，不可签到 ${inactive} 个` : ""}${failed ? `，失败 ${failed} 个${errs.length ? `（${errs.join("；")}）` : ""}` : ""}${claimKeys.length ? "，小浣熊已打开领取页，完成验证后自动刷新" : ""}`, (failed || claimKeys.length) ? 5200 : 3600);
    }
    await reloadAllData();
  } catch (err) { toast("签到失败：" + err.message, 4000); }
  if (btn) { btn.disabled = false; btn.classList.remove("is-loading"); if (document.body.contains(btn)) btn.innerHTML = old; }
  renderCheckinModal();
}

async function ckRowCheckin(btn) {
  const pid = CK_MODAL?.pid;
  const kind = btn.dataset.kind, accId = btn.dataset.acc;
  if (!pid || !accId) return;
  btn.disabled = true; btn.classList.add("is-loading");
  try {
    if (kind === "managed") {
      const r = await api(`/api/accounts/${accId}/checkin`, {});
      toast(r.ok ? (r.skipped ? "今日已签到，无需重复签到" : (r.message || "签到完成")) : `失败：${r.message || r.error || "未知错误"}`, 3200);
    } else {
      const r = await api("/api/ro/checkin", { platform: pid, account_id: accId });
      if (pid === "xiaohuanxiong" && r.manual_required) {
        if (r.claim_key) {
          startXhxClaimPoll(r.claim_key);
          toast(r.claim_auto_open_error ? `打开领取页失败：${r.claim_auto_open_error}`
            : "小浣熊每日积分需完成官方验证，已打开本机领取页，完成后自动刷新", 5200);
        } else {
          await startXhxClaim(accId, btn);
        }
      } else {
        const okMsg = r.status === "inactive" ? (r.manual_required ? (r.message || RO_MANUAL_LABEL(pid)) : roInactiveMsg(pid, r))
          : (r.status === "already_checked" || r.skipped ? "今日已签到，无需重复签到"
            : (r.credit != null ? `签到成功 +${r.credit} ${RO_CREDIT_UNIT(pid)}` : (r.message || "签到成功")));
        toast(r.ok ? okMsg : `签到失败：${r.message || r.error || "未知错误"}`, /手动/.test(okMsg) ? 5200 : 3600);
      }
    }
  } catch (err) {
    toast("签到失败：" + err.message, 3600);
  } finally {
    try { await reloadAllData(); } catch (_) {}
  }
  if (btn && document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
  renderCheckinModal();
}

/* ---------------- 账号签到历史弹窗 ---------------- */
async function openAccountCheckinModal(ds) {
  const { pf, acc, kind, name } = ds || {};
  if (!pf || !acc) return;
  CKH_MODAL = { pid: pf, accId: acc, kind: kind || "ro", name: name || "", history: [], loading: true, error: "" };
  $("#modal-chistory").hidden = false;
  renderAccountCheckinModal();
  await refreshAccountCheckinHistory();
}
function closeAccountCheckinModal() { CKH_MODAL = null; $("#modal-chistory").hidden = true; }

async function refreshAccountCheckinHistory() {
  if (!CKH_MODAL) return;
  const { pid, accId } = CKH_MODAL;
  try {
    const r = await api(`/api/checkin/history?platform=${encodeURIComponent(pid)}&account_id=${encodeURIComponent(accId)}`);
    if (CKH_MODAL && CKH_MODAL.pid === pid && CKH_MODAL.accId === accId) {
      const cutoff = ckDaysAgoStr(CK_HISTORY_DAYS - 1);
      CKH_MODAL.history = (r.history || []).filter((h) => h && h.date && h.date >= cutoff).slice(0, CK_HISTORY_DAYS);
      CKH_MODAL.loading = false;
      CKH_MODAL.error = "";
      renderAccountCheckinModal();
    }
  } catch (err) {
    if (CKH_MODAL) { CKH_MODAL.loading = false; CKH_MODAL.error = err.message; renderAccountCheckinModal(); }
  }
}

function ckhAccountInfo() {
  const { pid, accId, kind } = CKH_MODAL;
  const today = ckTodayStr();
  const meta = platformMetaOf(pid);
  const label = FAMILY_TAB_LABEL[pid] || meta.label;
  if (kind === "managed") {
    const a = (ACC?.managed || []).find((x) => x.id === accId) || {};
    const ckOk = a.last_checkin_date === today && ["success", "already_checked"].includes(a.last_checkin_status);
    const invalid = a.status === "invalid";
    const failed = a.last_checkin_date === today && ["failed", "error"].includes(a.last_checkin_status);
    return {
      name: a.alias || a.name || CKH_MODAL.name || "TRAE 账号", sub: `${label}${a.uid ? ` · ${a.uid}` : ""}${a.alias && a.name ? ` · 原名称 ${a.name}` : ""}`,
      meta, ckOk, invalid, failed, supported: true, canDirect: true,
      total: a.credit_detail?.total != null ? a.credit_detail.total : (typeof a.credits === "number" ? a.credits : null),
      message: a.last_checkin_message || "",
    };
  }
  const g = (OV?.accounts || []).find((x) => x.platform === pid);
  const a = (g?.accounts || []).find((x) => x.id === accId) || {};
  const ck = a.checkin || {};
  const ckOk = ["success", "already_checked"].includes(ck.status);
  const invalid = a.status === "invalid" || a.quota_status === "invalid" || ck.status === "invalid";
  const failed = !invalid && ["failed", "error"].includes(ck.status);
  const inactive = !invalid && ck.status === "inactive";
  const manual = !!ck.manual_required;
  const supported = !!a.checkin_supported;
  const canDirect = (WB_CHECKIN_PLATFORMS.includes(pid) || isTraeCnPlatform(pid) || pid === "minimaxcode" || pid === "xiaohuanxiong" || pid === "doubao") && supported && !invalid && !inactive;
  return {
    name: a.alias || a.name || CKH_MODAL.name || "—", sub: `${label}${cleanPlanText(a.plan) ? ` · ${cleanPlanText(a.plan)}` : ""}${a.alias && a.name ? ` · 原名称 ${a.name}` : ""}`,
    meta, ckOk: ckOk && !invalid, invalid, failed, inactive, supported, canDirect,
    manual_required: manual,
    total: invalid ? null : (a.credit_detail?.total != null ? a.credit_detail.total : (a.remaining != null ? a.remaining : null)),
    message: invalid ? (isReauthPlatform(pid) ? "账号登录已失效，请点击重新授权" : "账号登录已失效，请重新登录对应客户端") : (ck.message || ""),
  };
}

function renderAccountCheckinModal() {
  if (!CKH_MODAL || $("#modal-chistory").hidden) return;
  const { pid, accId, kind, history, loading, error } = CKH_MODAL;
  const today = ckTodayStr();
  const info = ckhAccountInfo();
  const meta = info.meta;
  const unit = RO_CREDIT_UNIT(pid);
  const todayRec = (history || []).find((h) => h.date === today);
  const okToday = info.ckOk || (todayRec && ["success", "already_checked"].includes(todayRec.status));
  const failedToday = !okToday && (info.failed || (todayRec && (todayRec.status === "failed" || todayRec.status === "error")));

  let cls, statusTxt, statusIco;
  if (info.invalid) { cls = "bad"; statusTxt = "登录失效"; statusIco = IC.ban; }
  else if (okToday) { cls = "ok"; statusTxt = "今日已签到"; statusIco = IC.check; }
  else if (failedToday) { cls = "bad"; statusTxt = "签到失败"; statusIco = IC.x; }
  else if (info.inactive) { cls = "gray"; statusTxt = info.manual_required ? RO_MANUAL_LABEL(pid) : "不可签到"; statusIco = IC.ban; }
  else if (!info.supported) { cls = "gray"; statusTxt = "暂无签到"; statusIco = IC.ban; }
  else { cls = "todo"; statusTxt = "待签到"; statusIco = IC.x; }

  $("#ckh-head").innerHTML = `
    ${cardAvatarHtml(pid, meta, info.name, "ck-avatar")}
    <div class="ckh-head-txt">
      <div class="ckh-name">${esc(info.name)}</div>
      <div class="ckh-sub">${esc(info.sub)}</div>
    </div>
    <span class="ck-status ${cls}" style="margin-left:auto">${statusIco} ${statusTxt}</span>`;

  const todayLine = [];
  if (okToday) todayLine.push(`<span class="ck-reward">${IC.gift}${todayRec?.credit != null ? `+${todayRec.credit} ${unit}` : "已完成"}</span>`);
  if (todayRec?.at) todayLine.push(`<span class="muted-txt">${esc(todayRec.at)}</span>`);
  if (info.total != null) todayLine.push(`<span class="ck-total">总${unit} ${fmtC(info.total)}</span>`);
  if (!okToday && (failedToday || info.inactive) && (todayRec?.message || info.message)) todayLine.push(`<span class="ck-row-err" style="margin:0">${esc(todayRec?.message || info.message)}</span>`);

  let btnHtml;
  if (info.invalid) btnHtml = `<button class="btn primary small" type="button" data-ckh-act="relogin">${isReauthPlatform(pid) ? "重新授权" : "重新登录"}</button>`;
  else if (info.inactive) btnHtml = (pid === "xiaohuanxiong" && info.manual_required)
    ? `<button class="btn primary small" type="button" data-ckh-act="xhx-claim">${IC.gift} 领取每日积分</button>`
    : (pid === "doubao" && info.manual_required)
      ? `<button class="btn primary small" type="button" data-act="open-doubao">${IC.gift} 打开豆包电脑版</button><button class="btn small" type="button" data-ckh-act="refresh">刷新状态</button>`
      : `<button class="btn small" type="button" disabled>${IC.ban} ${info.manual_required ? RO_MANUAL_LABEL(pid) : "今日不可签到"}</button>`;
  else if (!info.canDirect) btnHtml = `<button class="btn small" type="button" disabled>暂不支持签到</button>`;
  else if (okToday) btnHtml = `<button class="btn small ck-claimed" type="button" disabled>${IC.check} 今日已签到</button>`;
  else btnHtml = `<button class="btn primary small" type="button" data-ckh-act="checkin">${IC.gift} ${info.inactive ? "重试签到" : "立即签到"}</button>`;

  $("#ckh-today").innerHTML = `
    <div class="ckh-today-l">
      <span class="ckh-today-t">今日签到 · ${today}</span>
      <div class="ckh-today-v"><span class="ck-status ${cls}">${statusIco} ${statusTxt}</span>${todayLine.join("")}</div>
    </div>
    <div class="ckh-today-act">${btnHtml}</div>`;

  const hist = history || [];
  $("#ckh-hist-count").textContent = loading ? "加载中…" : error ? "加载失败" : `近 ${CK_HISTORY_DAYS} 天 · ${hist.length} 条记录`;
  if (loading) {
    $("#ckh-list").innerHTML = `<div class="ck-empty">正在读取签到记录…</div>`;
  } else if (error) {
    $("#ckh-list").innerHTML = `<div class="ck-empty">读取失败：${esc(error)}</div>`;
  } else if (!hist.length) {
    $("#ckh-list").innerHTML = `<div class="ck-empty">近 ${CK_HISTORY_DAYS} 天暂无签到记录${info.canDirect ? "，点上方「立即签到」试试" : ""}</div>`;
  } else {
    $("#ckh-list").innerHTML = hist.map((h) => {
      const ok = ["success", "already_checked"].includes(h.status);
      const inactive = h.status === "inactive";
      const bad = h.status === "failed" || h.status === "error";
      const stCls = ok ? "ok" : inactive ? "gray" : bad ? "bad" : "todo";
      const stTxt = h.status === "success" ? "签到成功" : h.status === "already_checked" ? "今日已签" : inactive ? (h.manual_required ? RO_MANUAL_LABEL(pid) : "不可签到") : bad ? "签到失败" : "未签到";
      return `<div class="ckh-row">
        <span class="ckh-date">${esc(h.date || "—")}</span>
        <div class="ckh-mid">
          <div class="ckh-msg">${esc(h.message || stTxt)}</div>
          <div class="ckh-meta">${esc(h.at || "")}${h.at ? " · " : ""}${h.source === "cockpit" ? "同步记录" : "本工具记录"}</div>
        </div>
        <div class="ckh-right">
          ${h.credit != null ? `<span class="ckh-credit">+${esc(h.credit)}</span>` : ""}
          <span class="ck-status ${stCls}">${ok ? IC.check : inactive ? IC.ban : bad ? IC.x : IC.clock} ${stTxt}</span>
        </div>
      </div>`;
    }).join("");
  }
}

async function ckhCheckin(btn) {
  if (!CKH_MODAL) return;
  const { pid, accId, kind } = CKH_MODAL;
  btn.disabled = true; btn.classList.add("is-loading");
  try {
    let msg;
    if (kind === "managed") {
      const r = await api(`/api/accounts/${accId}/checkin`, {});
      msg = r.ok ? (r.skipped ? "今日已签到，无需重复签到" : (r.message || "签到完成")) : `失败：${r.message || r.error || "未知错误"}`;
    } else {
      const r = await api("/api/ro/checkin", { platform: pid, account_id: accId });
      if (pid === "xiaohuanxiong" && r.manual_required) {
        if (r.claim_key) {
          startXhxClaimPoll(r.claim_key);
          msg = r.claim_auto_open_error ? `打开领取页失败：${r.claim_auto_open_error}`
            : "小浣熊每日积分需完成官方验证，已打开本机领取页，完成后自动刷新";
        } else {
          await startXhxClaim(accId, btn);
          msg = "已打开小浣熊官方验证领取页，完成验证后自动刷新";
        }
      } else {
        const okMsg = r.status === "inactive" ? (r.manual_required ? (r.message || RO_MANUAL_LABEL(pid)) : roInactiveMsg(pid, r))
          : (r.status === "already_checked" || r.skipped ? "今日已签到，无需重复签到"
            : (r.credit != null ? `签到成功 +${r.credit} ${RO_CREDIT_UNIT(pid)}` : (r.message || "签到成功")));
        msg = r.ok ? okMsg : `签到失败：${r.message || r.error || "未知错误"}`;
      }
    }
    toast(msg, /手动|领取页/.test(msg) ? 5200 : 3400);
  } catch (err) {
    toast("签到失败：" + err.message, 3600);
  } finally {
    try { await reloadAllData(); await refreshAccountCheckinHistory(); } catch (_) {}
  }
  if (btn && document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
}

async function ckhRefreshStatus(btn) {
  if (!CKH_MODAL) return;
  const pid = CKH_MODAL.pid;
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); }
  try {
    let r;
    if (isTraeCnPlatform(pid)) {
      r = await api("/api/checkin/refresh-status", {});
    } else if (WB_CHECKIN_PLATFORMS.includes(pid)) {
      r = await api("/api/wb/refresh-status", { platform: pid });
    } else {
      r = await api("/api/platform-refresh/run", { platform: pid, kind: "account" });
    }
    if (r && r.ok === false) throw new Error(r.error || "刷新签到状态失败");
    await reloadAllData();
    await refreshAccountCheckinHistory();
    toast("已刷新签到状态");
  } catch (err) {
    toast("刷新失败：" + (err.message || "请稍后重试"), 3600);
  }
  if (btn && document.body.contains(btn)) { btn.disabled = false; btn.classList.remove("is-loading"); }
}

/* ---------------- 平台设置（功能设置：签到 / 自动刷新 / 会话同步 / 账号 / 应用路径） ---------------- */
let PS_MODAL = null; // { pid, info, loading, error, busy }
let PS_SYNC = null;  // WorkBuddy 会话同步配置 { loading, busy, data, error }
let PS_REFRESH = null; // { loading, data, error } 平台配额/账号自动刷新配置
let PS_CK = null; // 全局自动签到配置 { loading, saving, data, error }
let PS_INSTANCES = null; // 多实例列表 { loading, data, error, busy }
let PS_HIDDEN = []; // 当前平台已隐藏账号 [{account_id, name}]
let PS_TAB = "checkin"; // 当前选中的设置页签
let PS_RF_SAVING = false;
let PS_RF_PENDING = null;
let PS_MODAL_GEN = 0;
let PS_CK_SEQ = 0, PS_SYNC_SEQ = 0, PS_REFRESH_SEQ = 0, PS_HIDDEN_SEQ = 0, PS_INFO_SEQ = 0, PS_APPS_SEQ = 0;
const PS_REFRESH_PLATFORMS = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy", ...TRAE_PLATFORMS, "minimaxcode", "xiaohuanxiong", "doubao"];
const PS_REFRESH_PRESETS = {
  quota: [0, 1, 2, 5, 10, 15, 30, 60, 120, 360],
  account: [0, 1, 2, 5, 10, 15, 30, 60, 120, 360, 1440],
};
function psRefreshData(pid) {
  return (PS_REFRESH && PS_REFRESH.data && PS_REFRESH.data.platforms && PS_REFRESH.data.platforms[pid]) || null;
}
function psFmtMinutesLabel(m) {
  m = Number(m || 0);
  if (m <= 0) return "关闭";
  if (m % 1440 === 0) return `每 ${m / 1440} 天`;
  if (m % 60 === 0) return `每 ${m / 60} 小时`;
  return `每 ${m} 分钟`;
}
function psTabsFor(pid) {
  const tabs = [];
  if (ckModeOf(pid) !== "none") tabs.push({ id: "checkin", label: "签到" });
  if (PS_REFRESH_PLATFORMS.includes(pid)) tabs.push({ id: "refresh", label: "自动刷新" });
  if (PLATFORM_FAMILY.cbwb.includes(pid)) tabs.push({ id: "sync", label: "会话同步" });
  if (INSTANCE_PLATFORMS.includes(pid)) tabs.push({ id: "instances", label: "多实例" });
  tabs.push({ id: "account", label: "账号" });
  tabs.push({ id: "app", label: "应用与路径" });
  return tabs;
}
function psTimeSelect(id, max, val, label) {
  let h = "";
  for (let i = 0; i <= max; i++) {
    const v = String(i).padStart(2, "0");
    h += `<option value="${v}" ${v === val ? "selected" : ""}>${v}</option>`;
  }
  return `<select id="${id}" aria-label="${label}">${h}</select>`;
}

async function openPlatformSettings(pid, opt = {}) {
  if (!pid) return;
  const tabs = psTabsFor(pid);
  const gen = ++PS_MODAL_GEN;
  PS_MODAL = { pid, gen, info: null, loading: true, error: "", busy: "" };
  PS_SYNC = PLATFORM_FAMILY.cbwb.includes(pid) ? { loading: true, busy: false, data: null, error: "" } : null;
  PS_REFRESH = PS_REFRESH_PLATFORMS.includes(pid) ? { loading: true, data: null, error: "" } : null;
  PS_CK = ckModeOf(pid) !== "none" ? { loading: true, saving: false, data: null, error: "" } : null;
  PS_INSTANCES = INSTANCE_PLATFORMS.includes(pid) ? { loading: true, data: null, error: "", busy: "" } : null;
  PS_HIDDEN = [];
  PS_TAB = (opt.tab && tabs.some((t) => t.id === opt.tab)) ? opt.tab : tabs[0].id;
  PS_RF_PENDING = null;
  const m = $("#modal-pfsettings"); if (!m) return;
  m.hidden = false;
  renderPlatformSettings();
  if (PLATFORM_FAMILY.cbwb.includes(pid)) psLoadSync(pid);
  if (PS_REFRESH_PLATFORMS.includes(pid)) psLoadRefresh(pid);
  if (PS_CK) psLoadCheckin(pid);
  if (PS_INSTANCES) psLoadInstances(pid);
  psLoadHidden(pid);
  await psLoadInfo(pid, !!opt.refresh);
}
async function psLoadCheckin(pid) {
  const gen = PS_MODAL?.gen;
  const seq = ++PS_CK_SEQ;
  try {
    const cfg = await api(`/api/checkin/config?platform=${encodeURIComponent(pid)}`);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_CK_SEQ === seq) {
      PS_CK = { loading: false, saving: false, data: cfg, error: "" };
      if (PS_TAB === "checkin") renderPlatformSettings();
    }
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_CK_SEQ === seq) {
      PS_CK = { loading: false, saving: false, data: null, error: e.message || "读取失败" };
      if (PS_TAB === "checkin") renderPlatformSettings();
    }
  }
}
async function psSaveCheckin() {
  if (!PS_MODAL || !PS_CK || PS_CK.saving) return;
  const pid = PS_MODAL.pid;
  const gen = PS_MODAL.gen;
  const showErr = (msg) => { const el = $("#ps-ck-err"); if (el) { el.textContent = msg; el.hidden = !msg; } };
  showErr("");
  if (!$("#ps-ck-enabled")) return;
  const enabled = !!$("#ps-ck-enabled").checked;
  const ws = toMin(`${$("#ps-ck-start-h")?.value || "00"}:${$("#ps-ck-start-m")?.value || "00"}`);
  const we = toMin(`${$("#ps-ck-end-h")?.value || "00"}:${$("#ps-ck-end-m")?.value || "00"}`);
  const retries = Number($("#ps-ck-retries")?.value ?? 0);
  const interval = Number($("#ps-ck-interval")?.value ?? 5);
  const xhxOpen = $("#ps-ck-xhx-open");
  if (!(ws < we)) { showErr("结束时间必须晚于开始时间"); return; }
  if (!Number.isInteger(retries) || retries < 0 || retries > 10) { showErr("失败重试次数需为 0–10 的整数"); return; }
  if (!Number.isInteger(interval) || interval < 1 || interval > 60) { showErr("起始重试间隔需为 1–60 分钟的整数"); return; }
  PS_CK = { ...PS_CK, saving: true };
  PS_CK_SEQ += 1;
  const btn = $("#ps-ck-save");
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    const payload = {
      enabled, window_start: ws, window_end: we, max_retries: retries, retry_interval: interval,
      platform: pid,
    };
    if (xhxOpen) payload.xhx_claim_auto_open = !!xhxOpen.checked;
    const r = await api("/api/checkin/config", payload);
    PS_CK_SEQ += 1;
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid) {
      PS_CK = { loading: false, saving: false, data: r.config || null, error: "" };
    }
    [TASKS, ACC, OV] = await Promise.all([
      api("/api/tasks").catch(() => TASKS),
      api("/api/accounts").catch(() => ACC),
      api("/api/overview").catch(() => OV),
    ]);
    if (r.config) fillCheckinSettings(r.config);
    toast("签到设置已保存");
    renderDash(); if (VIEW === "accounts") renderAccounts(); renderTasks(); renderCheckinModal();
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_CK) {
      PS_CK = { ...PS_CK, saving: false };
      const b = $("#ps-ck-save");
      if (b) { b.disabled = false; b.textContent = "保存签到设置"; }
    }
    if (PS_MODAL && PS_MODAL.gen === gen) showErr(e.message || "保存失败");
    return;
  }
  if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_TAB === "checkin") renderPlatformSettings();
}
async function psRunCheckin(btn) {
  if (!PS_MODAL) return;
  const pid = PS_MODAL.pid;
  const gen = PS_MODAL.gen;
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); btn.textContent = "签到中…"; }
  try {
    const r = await api("/api/checkin/run-all", { platform: pid });
    const results = Array.isArray(r.results) ? r.results : [];
    const done = results.filter((x) => x.ok && !x.skipped && x.status !== "inactive").length;
    const inactive = results.filter((x) => x.status === "inactive").length;
    const skipped = results.filter((x) => x.skipped && x.status !== "inactive").length;
    const failed = results.filter((x) => !x.ok && x.status !== "inactive").length;
    const claimKeys = xhxClaimKeysFromResults(results);
    if (claimKeys.length) startXhxClaimPoll(claimKeys);
    if (!results.length) toast("暂无可执行的账号");
    else if (!done && !failed && !inactive && skipped) toast("今日已全部签到，无需重复签到");
    else {
      const errs = results.filter((x) => !x.ok && x.status !== "inactive").map((x) => `${x.name}：${x.message || x.error || ""}`).slice(0, 2);
      toast(`本次签到 ${done} 个${skipped ? `，跳过已签到 ${skipped} 个` : ""}${inactive ? `，不可签到 ${inactive} 个` : ""}${failed ? `，失败 ${failed} 个${errs.length ? `（${errs.join("；")}）` : ""}` : ""}${claimKeys.length ? "，小浣熊已打开领取页，完成验证后自动刷新" : ""}`, (failed || claimKeys.length) ? 5200 : 3600);
    }
    await reloadAllData();
  } catch (err) {
    toast("签到失败：" + (err.message || "请稍后重试"), 3600);
  }
  if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_TAB === "checkin") renderPlatformSettings();
}
async function psRefreshCkStatus(btn) {
  const gen = PS_MODAL?.gen;
  const pid = PS_MODAL?.pid;
  if (!pid) return;
  const label = FAMILY_TAB_LABEL[pid] || platformMetaOf(pid).label;
  if (btn) { btn.disabled = true; btn.classList.add("is-loading"); }
  try {
    if (isTraeCnPlatform(pid)) {
      const r = await api("/api/checkin/refresh-status", {});
      toast(traeStatusSummary(r.results));
    } else if (WB_CHECKIN_PLATFORMS.includes(pid)) {
      const r = await api("/api/wb/refresh-status", { platform: pid });
      if (r && r.ok === false) throw new Error(r.error || "刷新签到状态失败");
      toast(`已刷新 ${label} 的签到状态`);
    } else {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind: "account" });
      if (r && r.ok === false) throw new Error(r.error || "刷新签到状态失败");
      toast(r.message || `已刷新 ${label} 的签到状态`);
    }
    await reloadAllData();
  } catch (err) {
    toast("刷新失败：" + (err.message || "请稍后重试"), 3600);
  }
  if (PS_MODAL && PS_MODAL.gen === gen && PS_TAB === "checkin") renderPlatformSettings();
}
async function psSyncNow(btn) {
  if (!PS_MODAL) return;
  const pid = PS_MODAL.pid;
  const gen = PS_MODAL.gen;
  if (btn) { btn.disabled = true; btn.textContent = "同步中…"; }
  try {
    const r = await api("/api/sessions/sync-now", { platform: pid });
    const moved = Number(r.moved_total || 0);
    if (r.ok === false) toast(r.error || "会话同步失败", 4000);
    else if (r.skipped) toast(r.message || "当前无需同步", 3200);
    else if (r.changed || moved) toast(`会话同步完成，处理 ${moved} 个会话`);
    else toast("会话已是最新，无需同步");
    SESS = null;
    await psLoadSync(pid);
  } catch (e) {
    toast("会话同步失败：" + (e.message || "请稍后重试"), 3600);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_TAB === "sync") renderPlatformSettings();
  }
}
async function psLoadHidden(pid) {
  const gen = PS_MODAL?.gen;
  const seq = ++PS_HIDDEN_SEQ;
  try {
    const r = await api(`/api/ro/hidden?platform=${encodeURIComponent(pid)}`);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_HIDDEN_SEQ === seq) {
      PS_HIDDEN = Array.isArray(r.items) ? r.items : [];
      if (PS_TAB === "account") renderPlatformSettings();
    }
  } catch (_) {}
}
async function psLoadInstances(pid) {
  const gen = PS_MODAL?.gen;
  try {
    const r = await api(`/api/workbuddy/instances?platform=${encodeURIComponent(pid)}`);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid) {
      PS_INSTANCES = { loading: false, data: r, error: "", busy: "" };
      if (PS_TAB === "instances") renderPlatformSettings();
    }
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid) {
      PS_INSTANCES = { loading: false, data: null, error: e.message || "读取失败", busy: "" };
      if (PS_TAB === "instances") renderPlatformSettings();
    }
  }
}
async function psLoadSync(pid) {
  const gen = PS_MODAL?.gen;
  const seq = ++PS_SYNC_SEQ;
  try {
    const r = await api("/api/sessions/sync-config");
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_SYNC_SEQ === seq && PS_SYNC) {
      PS_SYNC = { loading: false, busy: false, data: r, error: "" };
      if (PS_TAB === "sync") renderPlatformSettings();
    }
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_SYNC_SEQ === seq && PS_SYNC) {
      PS_SYNC = { loading: false, busy: false, data: null, error: e.message || "读取失败" };
      if (PS_TAB === "sync") renderPlatformSettings();
    }
  }
}
async function psSetSync(enabled) {
  if (!PS_SYNC || !PS_MODAL) return;
  const gen = PS_MODAL.gen;
  PS_SYNC = { ...PS_SYNC, busy: true };
  PS_SYNC_SEQ += 1;
  renderPlatformSettings();
  try {
    const r = await api("/api/sessions/sync-config", { enabled: !!enabled });
    PS_SYNC_SEQ += 1;
    if (!PS_MODAL || PS_MODAL.gen !== gen) return;
    PS_SYNC = { loading: false, busy: false, data: r, error: "" };
    SESS = null;
    toast(r.enabled ? "已开启会话同步" : "已关闭会话同步");
  } catch (e) {
    if (!PS_MODAL || PS_MODAL.gen !== gen) return;
    PS_SYNC = { ...PS_SYNC, busy: false };
    toast("设置失败：" + (e.message || "请稍后重试"), 3200);
  }
  renderPlatformSettings();
}
async function psLoadRefresh(pid) {
  const gen = PS_MODAL?.gen;
  const seq = ++PS_REFRESH_SEQ;
  try {
    const r = await api("/api/platform-refresh/config");
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_REFRESH_SEQ === seq && PS_REFRESH) {
      PS_REFRESH = { loading: false, data: r, error: "" };
      if (PS_TAB === "refresh") renderPlatformSettings();
    }
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_REFRESH_SEQ === seq && PS_REFRESH) {
      PS_REFRESH = { loading: false, data: null, error: e.message || "读取失败" };
      if (PS_TAB === "refresh") renderPlatformSettings();
    }
  }
}
function psReadRefreshForm() {
  const readOne = (kind) => {
    const sel = $(`#ps-rf-${kind}-sel`);
    if (!sel) return null;
    if (sel.value === "custom") {
      const inp = $(`#ps-rf-${kind}-num`);
      const raw = (inp?.value || "").trim();
      if (!raw) return { error: "请填写自定义的刷新分钟数" };
      const n = Number(raw);
      if (!Number.isFinite(n) || !Number.isInteger(n) || n < 0) return { error: "刷新时间需为 0 或正整数分钟" };
      if (n > 10080) return { error: "刷新时间最长支持 10080 分钟（7 天）" };
      return { value: n };
    }
    return { value: Number(sel.value) };
  };
  const q = readOne("quota"), a = readOne("account");
  if (q?.error) return { error: q.error };
  if (a?.error) return { error: a.error };
  return { quota_minutes: q.value, account_minutes: a.value };
}
async function psAutoSaveRefresh(explicit) {
  if (!PS_MODAL || !PS_REFRESH) return;
  const pid = PS_MODAL.pid;
  const gen = PS_MODAL.gen;
  const form = explicit ? { quota_minutes: explicit.quota_minutes, account_minutes: explicit.account_minutes } : psReadRefreshForm();
  if (form.error) {
    toast(form.error, 3200);
    if (!PS_RF_SAVING) await psLoadRefresh(pid).catch(() => null);
    return;
  }
  // 上一次保存还没回来时，记下最新表单值，串行补发，避免快速连续修改被丢弃
  if (PS_RF_SAVING) { PS_RF_PENDING = { pid, gen, ...form }; return; }
  PS_RF_SAVING = true;
  PS_REFRESH_SEQ += 1;
  let payload = { pid, gen, ...form };
  let saved = false;
  try {
    while (payload) {
      if (!PS_MODAL || PS_MODAL.gen !== payload.gen || PS_MODAL.pid !== payload.pid || !PS_REFRESH) break;
      await api("/api/platform-refresh/config", {
        platform: payload.pid, quota_minutes: payload.quota_minutes, account_minutes: payload.account_minutes,
      });
      PS_REFRESH_SEQ += 1;
      saved = true;
      payload = PS_RF_PENDING;
      PS_RF_PENDING = null;
      if (payload && (!PS_MODAL || PS_MODAL.gen !== payload.gen || PS_MODAL.pid !== payload.pid)) payload = null;
    }
    if (saved && PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid) {
      toast("已自动保存");
      await psLoadRefresh(pid);
    }
  } catch (e) {
    PS_RF_PENDING = null;
    if (PS_MODAL && PS_MODAL.gen === gen) toast("保存失败：" + (e.message || "请稍后重试"), 3600);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid) await psLoadRefresh(pid).catch(() => null);
  } finally {
    PS_RF_SAVING = false;
    if (PS_RF_PENDING) {
      const pending = PS_RF_PENDING; PS_RF_PENDING = null;
      if (PS_MODAL && PS_MODAL.gen === pending.gen && PS_MODAL.pid === pending.pid) psAutoSaveRefresh(pending);
    }
  }
}
function closePlatformSettings() { PS_MODAL = null; PS_SYNC = null; PS_REFRESH = null; PS_CK = null; PS_INSTANCES = null; PS_RF_PENDING = null; const m = $("#modal-pfsettings"); if (m) m.hidden = true; if (VIEW === "settings") loadSettings(true); }
async function psLoadInfo(pid, refresh) {
  const gen = PS_MODAL?.gen;
  const seq = ++PS_INFO_SEQ;
  try {
    const r = await api(`/api/app-info?platform=${encodeURIComponent(pid)}${refresh ? "&refresh=1" : ""}`);
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_INFO_SEQ === seq) {
      PS_MODAL.info = r.info; PS_MODAL.loading = false; PS_MODAL.error = "";
      if (PS_TAB === "app" || PS_TAB === "account") renderPlatformSettings();
    }
  } catch (e) {
    if (PS_MODAL && PS_MODAL.gen === gen && PS_MODAL.pid === pid && PS_INFO_SEQ === seq) {
      PS_MODAL.loading = false; PS_MODAL.error = e.message || "读取失败";
      if (PS_TAB === "app" || PS_TAB === "account") renderPlatformSettings();
    }
  }
}
async function psRefreshAppsCache() {
  const seq = ++PS_APPS_SEQ;
  try {
    const r = await api("/api/apps");
    if (r && r.apps && PS_APPS_SEQ === seq) APPS = r.apps;
  } catch (_) {}
  if (VIEW === "accounts") renderAccounts();
}
function psAccountCount(pid) {
  const managed = (ACC?.managed || []).filter((a) => a.platform === pid);
  const names = new Set(managed.map((a) => a.name));
  const cg = (OV?.accounts || []).find((g) => g.platform === pid);
  const ros = (cg?.accounts || []).filter((a) => !names.has(a.name));
  return managed.length + ros.length;
}
function platformModeInfo(pid) {
  const meta = platformMetaOf(pid);
  const pf = PLATFORMS_IN_SCOPE.find((p) => p.id === pid);
  if (isTraePlatform(pid)) {
    if (isTraeCnPlatform(pid)) return { mode: "账号直连 · 签到 / 额度", checkin: "支持每日签到，可设置自动签到时间段", badge: "已适配", ok: true };
    return { mode: "账号直连 · 额度", checkin: "仅国内版支持每日签到", badge: "已适配", ok: true };
  }
  if (WB_CHECKIN_PLATFORMS.includes(pid)) return { mode: "本地账号 · 直连（签到 / 额度）", checkin: "支持每日签到与自动签到时间段设置", badge: "已适配", ok: true };
  if (pid === "minimaxcode") return { mode: "账号直连 · 签到 / 额度", checkin: "支持每日签到、自动签到时间段设置与额度明细查询", badge: "已适配", ok: true };
  if (pid === "xiaohuanxiong") return { mode: "本机登录态 · 积分 / 签到状态", checkin: "读取小浣熊客户端登录态，支持积分余额、每日积分状态查询与登录心跳；每日积分需在官方客户端/网页完成验证领取", badge: "已适配", ok: true };
  if (pid === "doubao") return { mode: "本机桌面端 · 额度 / 签到", checkin: "读取豆包电脑版 Cookie 登录态，支持体验额度查询与每日签到；默认关闭自动签到，可在签到设置中开启", badge: "已适配", ok: true };
  if (pf && pf.ready) return { mode: "本地账号 · 仅额度", checkin: "暂未接入签到", badge: "已适配", ok: true };
  return { mode: "待适配（仅展示）", checkin: "暂未接入签到", badge: "待适配", ok: false };
}
function renderPlatformSettings() {
  if (!PS_MODAL || $("#modal-pfsettings").hidden) return;
  const { pid, info, loading, error, busy } = PS_MODAL;
  const meta = platformMetaOf(pid);
  const label = FAMILY_TAB_LABEL[pid] || meta.label;
  const mode = platformModeInfo(pid);
  const count = psAccountCount(pid);
  const tabs = psTabsFor(pid);
  if (!tabs.some((t) => t.id === PS_TAB)) PS_TAB = tabs[0].id;
  $("#ps-logo").innerHTML = logoHtml(pid, meta.mono, meta.color, "ps-head-ico");
  $("#ps-title").textContent = `平台设置 · ${label}`;
  $("#ps-sub").textContent = `${mode.mode} · 当前 ${count} 个账号 · ${mode.badge}`;

  const pathCard = (() => {
    if (loading) return `<div class="ps-card"><div class="ps-card-title">应用与路径</div><div class="ps-loading">正在检测本机应用…</div></div>`;
    if (error) return `<div class="ps-card"><div class="ps-card-title">应用与路径</div><div class="ps-err">检测失败：${esc(error)}</div><div class="ps-btns"><button class="btn" type="button" data-ps-act="rescan">重新检测</button></div></div>`;
    const app = info?.app;
    const auto = info?.auto_app;
    const custom = !!info?.custom;
    const isWin = info?.os === "windows";
    const appName = info?.app_name || "未检测到本机应用";
    const stateBadge = custom
      ? `<span class="ps-badge custom">使用自定义路径</span>`
      : app ? `<span class="ps-badge ok">已自动检测到</span>`
      : `<span class="ps-badge warn">未检测到本机应用</span>`;
    const hint = custom
      ? `已使用你选择的应用路径（自动检测结果：${auto ? esc(auto) : "未检测到"}）。打开该平台时会启动这个应用。`
      : app
        ? `已在本机找到「${esc(appName)}」，打开该平台时会直接启动它。`
        : `未在本机${isWin ? "" : " Applications 目录"}找到 ${esc((info?.fallback_names || []).map((n) => n.replace(/\.app$/, "")).join(" / ") || "对应应用")}。可点「选择应用…」手动指定 ${isWin ? ".exe / 快捷方式" : ".app"}，或点「打开」用默认浏览器访问官网。`;
    return `<div class="ps-card">
      <div class="ps-card-head"><div class="ps-card-title">应用与路径</div>${stateBadge}</div>
      <div class="ps-appline ${app ? "" : "miss"}">
        <div class="ps-appicon">${app ? `<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="14" rx="2.5"/><path d="M8 21h8M12 18v3"/></svg>` : `<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 8v5M12 16.5v.01"/></svg>`}</div>
        <div class="ps-apptxt"><b>${esc(appName)}</b><code id="ps-cur-path">${esc(app || "—")}</code></div>
      </div>
      <p class="ps-hint">${hint}</p>
      <div class="ps-input-row">
        <input id="ps-path-input" type="text" spellcheck="false" autocomplete="off" placeholder="${isWin ? "C:\\Users\\...\\App.exe" : "/Applications/xxx.app"}" value="${esc(info?.custom_raw || app || "")}">
        <button class="btn" type="button" data-ps-act="save-path" ${busy ? "disabled" : ""}>保存路径</button>
      </div>
      <div class="ps-btns">
        <button class="btn" type="button" data-ps-act="rescan" ${busy === "rescan" ? "disabled" : ""}>${busy === "rescan" ? "检测中…" : "重新检测"}</button>
        <button class="btn" type="button" data-ps-act="pick" ${busy ? "disabled" : ""}>${busy === "pick" ? "请在弹出的窗口中选择…" : "选择应用…"}</button>
        ${custom ? `<button class="btn" type="button" data-ps-act="clear-path" ${busy ? "disabled" : ""}>恢复自动检测</button>` : ""}
        <span class="ps-btns-gap"></span>
        <button class="btn primary" type="button" data-ps-act="open" ${busy ? "disabled" : ""}><svg viewBox="0 0 24 24"><path d="M7 5l12 7-12 7z"/></svg>${app ? "打开应用" : "打开官网"}</button>
        ${info?.url && app ? `<button class="btn" type="button" data-ps-act="site" ${busy ? "disabled" : ""}>官网</button>` : ""}
      </div>
    </div>`;
  })();

  const infoCard = `<div class="ps-card">
    <div class="ps-card-head"><div class="ps-card-title">平台信息</div><span class="pf-state ${mode.ok ? "ok" : ""}">${esc(mode.badge)}</span></div>
    <div class="ps-info-grid">
      <div class="ps-info"><span>平台名称</span><b>${esc(label)}</b></div>
      <div class="ps-info"><span>平台标识</span><b class="mono">${esc(pid)}</b></div>
      <div class="ps-info"><span>当前账号</span><b>${count} 个</b></div>
      <div class="ps-info"><span>接入方式</span><b>${esc(mode.mode)}</b></div>
      <div class="ps-info wide"><span>签到方式</span><b>${esc(mode.checkin)}</b></div>
      <div class="ps-info wide"><span>官网</span><b>${info?.url ? `<a href="#" data-ps-act="site" class="ps-link">${esc(info.url)}</a>` : "—"}</b></div>
      <div class="ps-info wide"><span>自动检测名称</span><b class="mono">${(info?.fallback_names || []).length ? esc(info.fallback_names.join("  ·  ")) : "—"}</b></div>
    </div>
  </div>`;

  const checkinPanel = (() => {
    if (ckModeOf(pid) === "none") return "";
    if (!PS_CK || PS_CK.loading) {
      return `<div class="ps-panel"><div class="ps-card"><div class="ps-card-title">自动签到</div><div class="ps-loading">正在读取签到配置…</div></div></div>`;
    }
    if (PS_CK.error) {
      return `<div class="ps-panel"><div class="ps-card"><div class="ps-card-title">自动签到</div><div class="ps-err">读取签到配置失败：${esc(PS_CK.error)}</div><div class="ps-btns"><button class="btn" type="button" data-ps-act="ck-reload">重试</button></div></div></div>`;
    }
    const cfg = PS_CK.data || CK_DEFAULT_CFG;
    const rows = ckAccountsFor(pid);
    const okN = rows.filter((r) => r.ok).length;
    const invalidN = rows.filter((r) => r.invalid).length;
    const pendingN = rows.filter((r) => r.canCheckin && !r.ok && !r.invalid).length;
    const saving = !!PS_CK.saving;
    const [sh, sm] = fmtMinute(cfg.window_start ?? 510).split(":");
    const [eh, em] = fmtMinute(cfg.window_end ?? 630).split(":");
    const todayBadge = !rows.length
      ? `<span class="ps-badge">暂无账号</span>`
      : `<span class="ps-badge ${pendingN ? "warn" : "ok"}">${okN} 已签到 · ${pendingN} 未签到${invalidN ? ` · ${invalidN} 不可用` : ""}</span>`;
    return `<div class="ps-panel">
      <div class="ps-card">
        <div class="ps-card-head"><div class="ps-card-title">今日签到</div>${todayBadge}</div>
        <div class="ps-run-row">
          <div class="ps-run-txt"><b>立即签到</b><p>为「${esc(label)}」下所有可签到账号执行一次签到；也可打开签到明细查看每个账号的签到状态与历史。</p></div>
          <div class="ps-run-btns">
            <button class="btn small" type="button" data-ps-act="ck-refresh-status">刷新状态</button>
            <button class="btn primary small" type="button" data-ps-act="ck-run" ${pendingN ? "" : "disabled"} title="${pendingN ? "对所有未签到账号执行签到" : "所有可签到账号今日都已完成"}">立即签到</button>
          </div>
        </div>
        <div class="ps-btns"><button class="btn" type="button" data-ps-act="open-checkin">查看签到明细</button></div>
      </div>
      <div class="ps-card">
        <div class="ps-card-head"><div class="ps-card-title">自动签到</div><span class="ps-badge ${cfg.enabled ? "ok" : ""}">${cfg.enabled ? "已开启" : "已关闭"}</span></div>
        <div class="ps-sync-row">
          <div class="ps-sync-txt"><b>每日自动签到</b><p>在下方时间段内为每个账号随机分散一个时刻执行，失败后按起始间隔指数退避重试（最长 60 分钟）。此配置仅作用于该平台系列。</p></div>
          <label class="switch" title="每日自动签到"><input type="checkbox" id="ps-ck-enabled" ${cfg.enabled ? "checked" : ""} ${saving ? "disabled" : ""}><span></span></label>
        </div>
        ${pid === "xiaohuanxiong" ? `<div class="ps-sync-row">
          <div class="ps-sync-txt"><b>小浣熊可领取时自动打开领取页</b><p>每日积分需完成官方验证码；自动签到检测到可领取时会自动在浏览器打开本机领取页，并保留手动领取入口。</p></div>
          <label class="switch" title="小浣熊可领取时自动打开领取页"><input type="checkbox" id="ps-ck-xhx-open" ${cfg.xhx_claim_auto_open !== false ? "checked" : ""} ${saving ? "disabled" : ""}><span></span></label>
        </div>` : ""}
        <div class="ps-ck-grid">
          <div class="ck-field">
            <div class="form-label">签到时间段</div>
            <div class="time-range time-select">
              ${psTimeSelect("ps-ck-start-h", 23, sh, "开始小时")}<span class="tsep">:</span>${psTimeSelect("ps-ck-start-m", 59, sm, "开始分钟")}
              <span class="time-dash">至</span>
              ${psTimeSelect("ps-ck-end-h", 24, eh, "结束小时")}<span class="tsep">:</span>${psTimeSelect("ps-ck-end-m", 59, em, "结束分钟")}
            </div>
          </div>
          <div class="ck-field"><div class="form-label">失败重试（0 不限）</div><div class="ck-unit"><input type="number" id="ps-ck-retries" min="0" max="10" step="1" value="${esc(cfg.max_retries ?? 0)}"><span>次</span></div></div>
          <div class="ck-field"><div class="form-label">起始重试间隔</div><div class="ck-unit"><input type="number" id="ps-ck-interval" min="1" max="60" step="1" value="${esc(cfg.retry_interval ?? 5)}"><span>分钟</span></div></div>
        </div>
        <div class="ps-ck-foot">
          <span class="login-err" id="ps-ck-err" hidden></span>
          <button class="btn primary" type="button" id="ps-ck-save" data-ps-act="ck-save" ${saving ? "disabled" : ""}>${saving ? "保存中…" : "保存签到设置"}</button>
        </div>
      </div>
    </div>`;
  })();

  const refreshPanel = (() => {
    if (!PS_REFRESH_PLATFORMS.includes(pid)) return "";
    if (!PS_REFRESH || PS_REFRESH.loading) {
      return `<div class="ps-panel"><div class="ps-card ps-refresh-card"><div class="ps-card-head"><div class="ps-card-title">自动刷新</div></div><div class="ps-loading">正在读取刷新配置…</div></div></div>`;
    }
    if (PS_REFRESH.error) {
      return `<div class="ps-panel"><div class="ps-card ps-refresh-card"><div class="ps-card-head"><div class="ps-card-title">自动刷新</div></div><div class="ps-err">读取刷新配置失败：${esc(PS_REFRESH.error)}</div><div class="ps-btns"><button class="btn" type="button" data-ps-act="rf-reload">重试</button></div></div></div>`;
    }
    const cfg = psRefreshData(pid) || {};
    const qm = Number(cfg.quota_minutes ?? PS_REFRESH.data?.defaults?.quota_minutes ?? 10);
    const am = Number(cfg.account_minutes ?? PS_REFRESH.data?.defaults?.account_minutes ?? 1);
    const rowHtml = (kind, title) => {
      const cur = kind === "quota" ? qm : am;
      const presets = PS_REFRESH_PRESETS[kind] || [];
      const isCustom = !presets.includes(cur);
      const opts = presets.map((m) => `<option value="${m}" ${!isCustom && cur === m ? "selected" : ""}>${psFmtMinutesLabel(m)}</option>`).join("")
        + `<option value="custom" ${isCustom ? "selected" : ""}>自定义…</option>`;
      return `<div class="ps-refresh-row">
        <div class="ps-refresh-txt"><b>${title}</b></div>
        <div class="ps-refresh-ctl">
          <select class="ps-refresh-sel" id="ps-rf-${kind}-sel" data-cur="${cur}" aria-label="${title}">${opts}</select>
          <span class="ps-rf-custom" id="ps-rf-${kind}-custom" ${isCustom ? "" : "hidden"}>
            <input type="number" id="ps-rf-${kind}-num" min="1" max="10080" step="1" value="${isCustom ? cur : ""}" placeholder="分钟" aria-label="自定义${title}">
            <em>分钟</em>
          </span>
          <button class="btn small" type="button" data-ps-act="rf-run" data-kind="${kind}" title="立即执行一次${title.replace("时间", "")}">立即刷新</button>
        </div>
      </div>`;
    };
    const anyOn = qm > 0 || am > 0;
    return `<div class="ps-panel"><div class="ps-card ps-refresh-card">
      <div class="ps-card-head"><div class="ps-card-title">自动刷新</div><span class="ps-badge ${anyOn ? "ok" : ""}">${anyOn ? "已开启" : "已关闭"}</span></div>
      <p class="ps-hint ps-hint-top">定时刷新额度与账号登录状态，修改后自动保存；选择「关闭」可停用对应项。</p>
      ${rowHtml("quota", "配额刷新时间")}
      ${rowHtml("account", "账号刷新时间")}
    </div></div>`;
  })();

  const syncPanel = (() => {
    if (!PLATFORM_FAMILY.cbwb.includes(pid)) return "";
    const sy = PS_SYNC && PS_SYNC.data;
    const loadingSync = !PS_SYNC || PS_SYNC.loading;
    const busySync = !!(PS_SYNC && PS_SYNC.busy);
    const enabled = sy ? !!sy.enabled : true;
    const errSync = PS_SYNC && PS_SYNC.error;
    const pl = sy && sy.platforms && sy.platforms[pid] ? sy.platforms[pid] : null;
    const lsRaw = pl?.last_sync;
    const lastSync = !lsRaw ? ""
      : typeof lsRaw === "object"
        ? String(lsRaw.at_iso || "").replace("T", " ").slice(0, 19)
        : String(lsRaw).replace("T", " ").slice(0, 19);
    const metaTxt = loadingSync
      ? "正在读取同步状态…"
      : (pl
        ? `当前账号 ${esc(pl.current_uid ? String(pl.current_uid).slice(0, 8) : "未检测")} · ${pl.pending_sessions ? `待同步 ${pl.pending_sessions} 个会话` : "已同步"}${lastSync ? ` · 上次同步 ${esc(lastSync)}` : ""}`
        : "");
    return `<div class="ps-panel"><div class="ps-card ps-sync-card">
      <div class="ps-card-head"><div class="ps-card-title">会话同步</div>${loadingSync ? "" : `<span class="ps-badge ${enabled ? "ok" : ""}">${enabled ? "已开启" : "已关闭"}</span>`}</div>
      ${errSync ? `<div class="ps-err">读取会话同步配置失败：${esc(errSync)}</div>` : ""}
      <div class="ps-sync-row">
        <div class="ps-sync-txt">
          <b>切换账号时自动同步会话</b>
          <p>${pl && pl.active === false ? "共享会话目录由另一客户端使用，切号同步由活跃端执行" : "切换账号时自动同步本机会话与工作区，避免会话串号或丢失"}</p>
        </div>
        <label class="switch" title="支持会话同步"><input type="checkbox" id="ps-sync-toggle" ${enabled ? "checked" : ""} ${(loadingSync || busySync) ? "disabled" : ""}><span></span></label>
      </div>
      <div class="ps-ck-foot ps-sync-foot">
        <span class="ps-sync-meta">${metaTxt}</span>
        <button class="btn small" type="button" data-ps-act="sync-now" ${(loadingSync || busySync || (pl && pl.active === false)) ? "disabled" : ""}>立即同步</button>
      </div>
    </div></div>`;
  })();

  const instancesPanel = (() => {
    if (!INSTANCE_PLATFORMS.includes(pid)) return "";
    const st = PS_INSTANCES;
    if (!st || st.loading) {
      return `<div class="ps-panel"><div class="ps-card"><div class="ps-card-title">多实例</div><div class="ps-loading">正在读取多实例…</div></div></div>`;
    }
    if (st.error) {
      return `<div class="ps-panel"><div class="ps-card"><div class="ps-card-title">多实例</div><div class="ps-err">读取失败：${esc(st.error)}</div><div class="ps-btns"><button class="btn" type="button" data-ps-act="inst-reload">重试</button></div></div></div>`;
    }
    const data = st.data || {};
    const rows = data.instances || [];
    const accs = ((OV?.accounts || []).find((g) => g.platform === pid)?.accounts || []);
    const accOpts = (selected) => `<option value="">不绑定</option>` + accs.map((a) => {
      const aid = String(a.id || a.uid || "");
      return `<option value="${esc(aid)}" ${aid === String(selected || "") ? "selected" : ""}>${esc(a.alias || a.name || aid)}</option>`;
    }).join("");
    const rowHtml = (it) => `<div class="inst-row">
      <span class="inst-name">${esc(it.name || (it.isDefault ? "默认实例" : "实例"))}</span>
      <span class="ps-badge ${it.running ? "ok" : ""}">${it.running ? "运行中" : "已停止"}</span>
      <span class="inst-dir" title="${esc(it.userDataDir)}">${esc(it.userDataDir)}</span>
      <select data-inst-bind data-id="${esc(it.id)}" title="绑定账号">${accOpts(it.bindAccountId)}</select>
      <button class="btn small" type="button" data-ps-act="inst-start" data-id="${esc(it.id)}">启动</button>
      ${it.running ? `<button class="btn small" type="button" data-ps-act="inst-open-window" data-id="${esc(it.id)}">显示窗口</button>` : ""}
      ${it.running ? `<button class="btn small" type="button" data-ps-act="inst-stop" data-id="${esc(it.id)}">停止</button>` : ""}
      ${it.isDefault ? "" : `<button class="btn small" type="button" data-ps-act="inst-delete" data-id="${esc(it.id)}">删除</button>`}
    </div>`;
    const anyRunning = rows.some((it) => it.running);
    return `<div class="ps-panel">
      <div class="ps-card">
        <div class="ps-card-head"><div class="ps-card-title">多实例</div><span class="ps-badge">${rows.length} 个</span>${anyRunning ? `<button class="btn small" type="button" data-ps-act="inst-close-all">关闭全部</button>` : ""}</div>
        <p class="ps-hint">每个实例使用独立 userData 目录并绑定不同账号，可并行运行。默认实例目录：<code>${esc(data.defaultUserDataDir || "")}</code></p>
        <div class="inst-form">
          <input id="inst-name" type="text" placeholder="实例名称">
          <input id="inst-dir" type="text" placeholder="目录（留空自动生成）">
          <select id="inst-mode">
            <option value="copy">复制默认实例</option>
            <option value="empty">空白实例</option>
            <option value="existing">已有目录</option>
          </select>
          <button class="btn primary small" type="button" data-ps-act="inst-create">新建实例</button>
        </div>
        <div class="inst-list">${rows.map(rowHtml).join("") || `<div class="ps-hidden-empty">暂无实例</div>`}</div>
      </div>
    </div>`;
  })();

  const hiddenCard = `<div class="ps-card ps-hidden-card">
    <div class="ps-card-head"><div class="ps-card-title">已隐藏账号</div><span class="ps-badge ${PS_HIDDEN.length ? "" : "ok"}">${PS_HIDDEN.length} 个</span></div>
    <p class="ps-hint">隐藏账号暂不参与列表展示、签到任务和自动签到，可随时恢复显示。</p>
    ${(PS_HIDDEN && PS_HIDDEN.length)
      ? `<div class="ps-hidden-list">${PS_HIDDEN.map((it) => `<div class="ps-hidden-row"><span title="${esc(it.account_id)}">${esc(it.name || it.account_id)}</span><button class="btn small" type="button" data-ps-act="unhide" data-acc="${esc(it.account_id)}" ${busy ? "disabled" : ""}>恢复显示</button></div>`).join("")}</div>`
      : `<div class="ps-hidden-empty">当前没有隐藏的账号</div>`}
  </div>`;

  const accountPanel = `<div class="ps-panel">
    <div class="ps-card">
      <div class="ps-card-head"><div class="ps-card-title">账号</div><span class="ps-badge ${count ? "ok" : ""}">${count} 个账号</span></div>
      <div class="ps-info-grid">
        <div class="ps-info"><span>当前账号</span><b>${count} 个</b></div>
        <div class="ps-info"><span>接入方式</span><b>${esc(mode.mode)}</b></div>
        <div class="ps-info wide"><span>签到方式</span><b>${esc(mode.checkin)}</b></div>
      </div>
      <div class="ps-btns">
        <button class="btn" type="button" data-ps-act="open" ${busy ? "disabled" : ""}><svg viewBox="0 0 24 24"><path d="M7 5l12 7-12 7z"/></svg>${info?.app ? "打开应用" : "打开官网"}</button>
        ${info?.url ? `<button class="btn" type="button" data-ps-act="site" ${busy ? "disabled" : ""}>官网</button>` : ""}
        ${ckModeOf(pid) !== "none" ? `<button class="btn" type="button" data-ps-act="open-checkin">每日签到</button>` : ""}
        ${(WB_CHECKIN_PLATFORMS.includes(pid) || isTraePlatform(pid) || pid === "minimaxcode") ? `<button class="btn" type="button" data-ps-act="refresh-tokens" ${busy ? "disabled" : ""} title="手动刷新该平台全部账号的登录凭据">刷新全部凭据</button>` : ""}
      </div>
    </div>
    ${hiddenCard}
  </div>`;

  const appPanel = `<div class="ps-panel">${pathCard}${infoCard}</div>`;

  const panel = PS_TAB === "checkin" ? checkinPanel
    : PS_TAB === "refresh" ? refreshPanel
      : PS_TAB === "sync" ? syncPanel
        : PS_TAB === "instances" ? instancesPanel
          : PS_TAB === "account" ? accountPanel
            : appPanel;
  const tabBar = `<div class="ps-tabs" role="tablist" aria-label="平台设置">${tabs.map((t) => `<button class="ps-tab ${PS_TAB === t.id ? "on" : ""}" type="button" role="tab" aria-selected="${PS_TAB === t.id}" data-ps-act="tab" data-tab="${t.id}">${esc(t.label)}</button>`).join("")}</div>`;
  $("#ps-body").innerHTML = tabBar + panel;
}

async function psAction(act, btn) {
  if (!PS_MODAL) return;
  const pid = PS_MODAL.pid;
  const gen = PS_MODAL.gen;
  if (act === "tab") {
    const t = btn?.dataset?.tab || "checkin";
    if (psTabsFor(pid).some((x) => x.id === t)) {
      PS_TAB = t;
      renderPlatformSettings();
    }
    return;
  }
  if (act === "ck-reload") {
    if (PS_CK) PS_CK = { loading: true, saving: false, data: null, error: "" };
    renderPlatformSettings();
    await psLoadCheckin(pid);
    return;
  }
  if (act === "ck-save") { await psSaveCheckin(); return; }
  if (act === "ck-run") { await psRunCheckin(btn); return; }
  if (act === "ck-refresh-status") { await psRefreshCkStatus(btn); return; }
  if (act === "refresh-tokens") {
    const old = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "刷新中…"; }
    try {
      const r = await api("/api/accounts/refresh-token", { platform: pid });
      if (!r.ok) throw new Error(r.error || "刷新失败");
      const total = Number(r.total || 0), okN = Number(r.refreshed || 0);
      toast(total ? `已刷新 ${okN}/${total} 个账号凭据` : "该平台暂无可刷新的账号", 3200);
      OV = await api("/api/overview"); ACC = await api("/api/accounts");
      if (PS_MODAL && PS_MODAL.gen === gen) renderPlatformSettings();
      renderAccounts(); renderDash();
    } catch (e) {
      toast("刷新凭据失败：" + (e.message || "未知错误"), 3600);
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = old; }
    }
    return;
  }
  if (act === "open-checkin") { closePlatformSettings(); openCheckinModal(pid); return; }
  if (act === "sync-now") { await psSyncNow(btn); return; }
  if (act === "inst-reload") { if (PS_INSTANCES) PS_INSTANCES = { loading: true, data: null, error: "", busy: "" }; renderPlatformSettings(); await psLoadInstances(pid); return; }
  if (act === "inst-create") {
    const name = ($("#inst-name")?.value || "").trim();
    if (!name || name === "." || name === "..") { toast("请填写有效的实例名称", 2400); return; }
    const mode = $("#inst-mode")?.value || "copy";
    const dirInput = ($("#inst-dir")?.value || "").trim();
    const rootDir = PS_INSTANCES?.data?.rootDir || "";
    const safeName = name.replace(/[\\/:*?"<>|]/g, "_").replace(/[. ]+$/g, "");
    const dir = dirInput || `${rootDir}/${safeName || "instance"}`;
    try {
      const r = await api("/api/workbuddy/instances", { platform: pid, name, userDataDir: dir, initMode: mode });
      if (!r.ok) throw new Error(r.error || "创建失败");
      toast("实例已创建");
      await psLoadInstances(pid);
    } catch (e) { toast("创建失败：" + (e.message || "未知错误"), 3200); }
    return;
  }
  if (act === "inst-close-all") {
    if (!confirm("确定关闭全部运行中的实例？")) return;
    btn.disabled = true;
    try {
      const r = await api("/api/workbuddy/instances/close-all", { platform: pid });
      if (!r.ok) throw new Error(r.error || "操作失败");
      toast(r.stopped ? `已关闭 ${r.stopped} 个实例` : "没有运行中的实例");
      await psLoadInstances(pid);
    } catch (e) {
      toast("操作失败：" + (e.message || "未知错误"), 3200);
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
    return;
  }
  if (act === "inst-start" || act === "inst-stop" || act === "inst-delete" || act === "inst-open-window") {
    const iid = btn?.dataset?.id || "";
    if (!iid) return;
    const inst = (PS_INSTANCES?.data?.instances || []).find((x) => String(x.id) === String(iid));
    const keepFiles = inst && (inst.initMode === "existing" || inst.isDefault);
    if (act === "inst-delete" && !confirm(keepFiles
      ? "确定删除这个实例记录？已有目录中的数据不会被删除。"
      : "确定删除这个实例？实例目录中的客户端数据将被移除。")) return;
    const url = act === "inst-open-window"
      ? "/api/workbuddy/instances/open-window"
      : `/api/workbuddy/instances/${act.slice(5)}`;
    btn.disabled = true;
    try {
      const r = await api(url, { platform: pid, id: iid, removeFiles: !keepFiles });
      if (!r.ok) throw new Error(r.error || "操作失败");
      if (r.warning) toast(r.warning, 3600);
      else toast(act === "inst-start" ? "实例已启动" : act === "inst-open-window" ? "已切换到实例窗口" : act === "inst-stop" ? "实例已停止" : "实例已删除");
      await psLoadInstances(pid);
    } catch (e) {
      toast("操作失败：" + (e.message || "未知错误"), 3200);
      btn.disabled = false;
    }
    return;
  }
  if (act === "rf-reload") { if (PS_REFRESH) PS_REFRESH = { loading: true, data: null, error: "" }; renderPlatformSettings(); await psLoadRefresh(pid); return; }
  if (act === "rf-run") {
    const kind = btn.dataset.kind || "quota";
    btn.disabled = true; btn.textContent = "刷新中…";
    try {
      const r = await api("/api/platform-refresh/run", { platform: pid, kind });
      if (PS_MODAL && PS_MODAL.gen === gen) toast(r.message || (kind === "quota" ? "配额已刷新" : "账号已刷新"), 3200);
      await psLoadRefresh(pid);
      if (VIEW === "accounts") { OV = await api("/api/overview"); ACC = await api("/api/accounts"); renderAccounts(); renderDash(); }
    } catch (e) {
      if (PS_MODAL && PS_MODAL.gen === gen) toast((kind === "quota" ? "刷新配额失败：" : "刷新账号失败：") + (e.message || "请稍后重试"), 4200);
      await psLoadRefresh(pid).catch(() => null);
    }
    return;
  }
  if (act === "rescan") {
    PS_MODAL.busy = "rescan"; renderPlatformSettings();
    await psLoadInfo(pid, true);
    await psRefreshAppsCache();
    if (PS_MODAL && PS_MODAL.gen === gen) {
      PS_MODAL.busy = ""; renderPlatformSettings();
      toast("已重新检测本机应用");
    }
    return;
  }
  if (act === "save-path") {
    const val = ($("#ps-path-input")?.value || "").trim();
    PS_MODAL.busy = "save"; renderPlatformSettings();
    try {
      const r = await api("/api/app-path", { platform: pid, path: val });
      if (PS_MODAL && PS_MODAL.gen === gen) PS_MODAL.info = r.info;
      await psRefreshAppsCache();
      if (PS_MODAL && PS_MODAL.gen === gen) toast(val ? "应用路径已保存" : "已恢复自动检测");
    } catch (e) { if (PS_MODAL && PS_MODAL.gen === gen) toast(e.message || "保存失败", 3600); }
    if (PS_MODAL && PS_MODAL.gen === gen) { PS_MODAL.busy = ""; renderPlatformSettings(); }
    return;
  }
  if (act === "clear-path") {
    PS_MODAL.busy = "clear"; renderPlatformSettings();
    try {
      const r = await api("/api/app-path", { platform: pid, path: "" });
      if (PS_MODAL && PS_MODAL.gen === gen) PS_MODAL.info = r.info;
      await psRefreshAppsCache();
      if (PS_MODAL && PS_MODAL.gen === gen) toast("已恢复自动检测");
    } catch (e) { if (PS_MODAL && PS_MODAL.gen === gen) toast(e.message || "操作失败", 3600); }
    if (PS_MODAL && PS_MODAL.gen === gen) { PS_MODAL.busy = ""; renderPlatformSettings(); }
    return;
  }
  if (act === "unhide") {
    const accId = btn?.dataset?.acc || "";
    if (!accId) return;
    PS_MODAL.busy = "unhide"; renderPlatformSettings();
    try {
      await api("/api/ro/hide", { platform: pid, account_id: accId, hidden: false });
      if (PS_MODAL && PS_MODAL.gen === gen) PS_HIDDEN = (PS_HIDDEN || []).filter((it) => it.account_id !== accId);
      OV = await api("/api/overview");
      ACC = await api("/api/accounts");
      if (PS_MODAL && PS_MODAL.gen === gen) toast("已恢复显示");
    } catch (e) { if (PS_MODAL && PS_MODAL.gen === gen) toast(e.message || "恢复失败", 3600); }
    if (PS_MODAL && PS_MODAL.gen === gen) { PS_MODAL.busy = ""; renderPlatformSettings(); }
    if (VIEW === "accounts") renderAccounts();
    return;
  }
  if (act === "pick") {
    PS_MODAL.busy = "pick"; renderPlatformSettings();
    try {
      const r = await api("/api/app-path/pick", { platform: pid });
      if (r && r.ok && r.info) {
        if (PS_MODAL && PS_MODAL.gen === gen) PS_MODAL.info = r.info;
        await psRefreshAppsCache();
        if (PS_MODAL && PS_MODAL.gen === gen) toast("已关联应用：" + (r.info.app_name || r.info.app || ""));
      }
    } catch (e) {
      if (PS_MODAL && PS_MODAL.gen === gen && !/取消|cancel/i.test(e.message || "")) toast(e.message || "选择应用失败", 3600);
    }
    if (PS_MODAL && PS_MODAL.gen === gen) { PS_MODAL.busy = ""; renderPlatformSettings(); }
    return;
  }
  if (act === "open") {
    if (btn) btn.disabled = true;
    try {
      const r = await api("/api/open-app", { platform: pid });
      if (PS_MODAL && PS_MODAL.gen === gen) toast(r.via === "app" ? `已打开 ${r.name || "本机应用"}` : "已用浏览器打开官网");
      await psRefreshAppsCache();
      if (PS_MODAL && PS_MODAL.gen === gen) closePlatformSettings();
    } catch (e) { if (PS_MODAL && PS_MODAL.gen === gen) toast(e.message || "打开失败", 3600); if (btn) btn.disabled = false; }
    return;
  }
  if (act === "site") {
    const url = PS_MODAL.info?.url;
    if (!url) return;
    try { await api("/api/open-url", { url }); toast("已用浏览器打开官网"); }
    catch (e) { toast(e.message || "打开失败", 3600); }
    return;
  }
}

/* ---------------- 重命名 / 标签 ---------------- */
let RENAME_MODAL = null; // { platform, accountId, kind, name }
function openRenameModal(ds) {
  if (!ds || !ds.pf || !ds.acc) return;
  RENAME_MODAL = { platform: ds.pf, accountId: ds.acc, kind: ds.kind || "ro", name: ds.name || "" };
  const meta = platformMetaOf(ds.pf);
  const label = FAMILY_TAB_LABEL[ds.pf] || meta.label;
  let orig = ds.name || "";
  if (ds.kind === "managed") {
    const a = (ACC?.managed || []).find((x) => x.id === ds.acc);
    if (a) orig = a.name || orig;
  } else {
    const g = (OV?.accounts || []).find((x) => x.platform === ds.pf);
    const a = (g?.accounts || []).find((x) => x.id === ds.acc);
    if (a) orig = a.name || orig;
  }
  RENAME_MODAL.name = orig;
  $("#rs-avatar").textContent = (ds.alias || orig || "?").trim().slice(0, 1).toUpperCase();
  $("#rs-avatar").style.setProperty("--pf", meta.color);
  $("#rs-sub").textContent = `${label} · 原账号 ${orig || "—"}`;
  $("#rs-alias").value = ds.alias || "";
  const tags = Array.isArray(ds.tags) && ds.tags.length ? ds.tags
    : (ds.tagsText ? String(ds.tagsText).split(/[,，]/).map((t) => t.trim()).filter(Boolean)
      : (ds.tag ? [ds.tag] : []));
  $("#rs-tag").value = tags.join(", ");
  $("#rs-err").hidden = true;
  $("#modal-rename").hidden = false;
  setTimeout(() => $("#rs-alias").focus(), 40);
}
function closeRenameModal() { RENAME_MODAL = null; $("#modal-rename").hidden = true; }
async function saveRename() {
  if (!RENAME_MODAL) return;
  const alias = $("#rs-alias").value.trim();
  const tags = Array.from(new Set($("#rs-tag").value.split(/[,，]/).map((t) => t.trim()).filter(Boolean)));
  const tag = tags[0] || "";
  const btn = $("#rename-save"), err = $("#rs-err");
  err.hidden = true;
  btn.disabled = true;
  try {
    await api("/api/account-meta", { platform: RENAME_MODAL.platform, account_id: RENAME_MODAL.accountId, alias, tag, tags });
    toast(alias || tag ? "已保存显示名称与标签" : "已恢复原账号名称");
    closeRenameModal();
    await reloadAllData();
  } catch (e) {
    err.textContent = e.message || "保存失败"; err.hidden = false;
  }
  btn.disabled = false;
}

/* ---------------- 额度 ---------------- */
const QUOTA_PF = {
  codebuddy_cn: { mono: "WC", color: "#2563eb" },
  workbuddy: { mono: "WB", color: "#0d9488" },
  workbuddy_ai: { mono: "WB", color: "#0f766e" },
  trae_cn: { mono: "T", color: "#1a73ff" },
  claude_manager: { mono: "C", color: "#d97706" },
  codebuddy: { mono: "WC", color: "#7c3aed" },
  codex: { mono: "CX", color: "#0f9d8f" },
  minimaxcode: { mono: "MM", color: "#db2777" },
  xiaohuanxiong: { mono: "浣", color: "#f26b1d" },
  doubao: { mono: "豆", color: "#3a7afe" },
};
const fmtNum = (n) => n == null ? "—" : Math.round(n).toLocaleString("en-US");
function parseDate(s) {
  if (!s) return null;
  const d = new Date(String(s).replace(" ", "T"));
  return isNaN(d.getTime()) ? null : d;
}
function daysUntil(s) {
  const info = expiryInfo(s);
  if (!info) return null;
  const now = new Date();
  const a = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const b = new Date(info.d.getFullYear(), info.d.getMonth(), info.d.getDate()).getTime();
  return Math.round((b - a) / 86400000);
}
function fmtLastUsed(ts) {
  const n = Number(ts || 0);
  if (!n || !isFinite(n)) return "—";
  const d = new Date(n * 1000);
  if (isNaN(d.getTime())) return "—";
  const diff = Math.max(0, Date.now() - d.getTime());
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return "刚刚";
  if (mins < 60) return `${mins} 分钟前`;
  if (mins < 24 * 60) return `${Math.floor(mins / 60)} 小时前`;
  if (mins < 7 * 24 * 60) return `${Math.floor(mins / (24 * 60))} 天前`;
  const pad = (v) => String(v).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
/* ---------------- 日志（签到记录 / 运行日志） ---------------- */
let LOGS_MODAL = null; // { tab, items, total, hasMore, loading, loadingMore, error, stats, today, updatedAt, filter, rt, rtFilter, seq }
let LOGS_SEARCH_TIMER = null;

function logsPlatformLabel(pid) {
  const meta = platformMetaOf(pid);
  return FAMILY_TAB_LABEL[pid] || (meta && meta.label) || pid || "未知平台";
}
function logsStatusMeta(status) {
  const map = {
    success: ["成功", "ok"],
    already_checked: ["已签到", "ok"],
    failed: ["失败", "bad"],
    error: ["错误", "bad"],
    invalid: ["登录失效", "bad"],
    inactive: ["不可签到", "muted"],
  };
  return map[status] || [status || "记录", "muted"];
}
function logsQuery(offset) {
  const f = LOGS_MODAL.filter;
  const p = new URLSearchParams();
  p.set("limit", "150");
  p.set("offset", String(offset || 0));
  if (f.platform) p.set("platform", f.platform);
  if (f.status) p.set("status", f.status);
  if (f.action) p.set("action", f.action);
  if (f.q) p.set("q", f.q);
  return p.toString();
}
function openLogsModal(tab = "checkin") {
  LOGS_MODAL = {
    tab: tab === "runtime" ? "runtime" : "checkin",
    items: [], total: 0, hasMore: false, loading: true, loadingMore: false, error: "",
    stats: null, today: 0, updatedAt: 0, seq: 0,
    filter: { platform: "", status: "", action: "", q: "" },
    rt: { loading: true, error: "", lines: [], exists: true, path: "data/app-backend.log", updatedAt: 0, truncated: false },
    rtFilter: "",
  };
  const m = $("#modal-logs"); if (!m) return;
  m.hidden = false;
  $("#logs-btn")?.classList.add("on");
  renderLogsModal();
  loadLogsCheckin(true);
  loadLogsRuntime();
}
function closeLogsModal() {
  LOGS_MODAL = null;
  clearTimeout(LOGS_SEARCH_TIMER);
  const m = $("#modal-logs"); if (m) m.hidden = true;
  $("#logs-btn")?.classList.remove("on");
}
async function loadLogsCheckin(reset) {
  const st = LOGS_MODAL;
  if (!st) return;
  if (!reset && (st.loading || st.loadingMore)) return;
  const seq = (st.seq || 0) + 1;
  st.seq = seq;
  const offset = reset ? 0 : st.items.length;
  if (reset) { st.loading = true; st.loadingMore = false; st.error = ""; }
  else { st.loadingMore = true; }
  renderLogsModal();
  try {
    const r = await api("/api/logs?" + logsQuery(offset));
    if (LOGS_MODAL !== st || st.seq !== seq) return;
    st.items = reset ? (r.items || []) : st.items.concat(r.items || []);
    st.total = Number(r.total || 0);
    st.hasMore = !!r.has_more;
    st.stats = r.stats || null;
    st.today = Number(r.today_total || 0);
    st.updatedAt = Date.now();
    st.error = "";
  } catch (e) {
    if (LOGS_MODAL !== st || st.seq !== seq) return;
    if (!reset && st.items.length) {
      // 加载更多失败时保留已加载记录，仅提示错误
      st.error = "";
      toast("加载更多失败：" + (e.message || "请稍后重试"), 3200);
    } else {
      st.error = e.message || "读取日志失败";
    }
  }
  st.loading = false;
  st.loadingMore = false;
  if (LOGS_MODAL !== st || st.seq !== seq) return;
  const keep = $("#logs-list")?.scrollTop || 0;
  renderLogsModal();
  const listEl = $("#logs-list");
  if (listEl && !reset) listEl.scrollTop = keep;
}
async function loadLogsRuntime() {
  const st = LOGS_MODAL;
  if (!st) return;
  st.rt = { ...(st.rt || {}), loading: true, error: "" };
  if (st.tab === "runtime") renderLogsRuntimeContent();
  try {
    const r = await api("/api/logs/runtime?lines=800");
    if (LOGS_MODAL !== st) return;
    st.rt = {
      loading: false,
      error: r.ok === false ? (r.error || "读取运行日志失败") : "",
      lines: Array.isArray(r.lines) ? r.lines : [],
      exists: r.exists !== false,
      path: r.path || "data/app-backend.log",
      updatedAt: Date.now(),
      truncated: !!r.truncated,
    };
  } catch (e) {
    if (LOGS_MODAL !== st) return;
    st.rt = { ...(st.rt || {}), loading: false, error: e.message || "读取运行日志失败" };
  }
  if (LOGS_MODAL === st) {
    if (st.tab === "runtime") renderLogsRuntimeContent();
    else renderLogsModal();
  }
}
function logsRuntimeBodyHtml() {
  const st = LOGS_MODAL;
  const rt = (st && st.rt) || {};
  const q = String(st?.rtFilter || "").trim().toLowerCase();
  const all = Array.isArray(rt.lines) ? rt.lines : [];
  if (rt.loading && !all.length) return "正在读取运行日志…";
  if (rt.error) return rt.error;
  const lines = q ? all.filter((l) => String(l).toLowerCase().includes(q)) : all;
  if (lines.length) return lines.join("\n");
  if (rt.exists === false) return "暂无运行日志。启动后台任务、自动刷新或手动签到后，这里会记录运行信息。";
  return q ? "没有匹配的运行日志行" : "暂无运行日志";
}
function renderLogsRuntimeContent() {
  const st = LOGS_MODAL;
  if (!st || !$("#modal-logs") || $("#modal-logs").hidden) return;
  const rt = st.rt || {};
  const metaEl = $("#logs-rt-meta");
  if (metaEl) {
    if (rt.loading && !(rt.lines || []).length) metaEl.textContent = "正在读取运行日志…";
    else if (rt.error) metaEl.textContent = rt.error;
    else if (rt.exists === false) metaEl.textContent = `${rt.path || "data/app-backend.log"} · 暂无记录`;
    else {
      const tm = rt.updatedAt ? new Date(rt.updatedAt).toLocaleTimeString("zh-CN", { hour12: false }) : "";
      metaEl.textContent = `${rt.path || "data/app-backend.log"} · 最近 ${(rt.lines || []).length} 行${rt.truncated ? "（文件较大，仅显示末尾）" : ""}${tm ? ` · 更新于 ${tm}` : ""}`;
    }
  }
  const pre = $("#logs-rt");
  if (pre) pre.textContent = logsRuntimeBodyHtml();
  const inp = $("#logs-rt-search");
  if (inp && document.activeElement !== inp) inp.value = st.rtFilter || "";
  const sub = $("#logs-sub");
  if (sub && st.tab === "runtime" && rt.updatedAt) {
    sub.textContent = `${(rt.lines || []).length} 行运行日志 · 更新于 ${new Date(rt.updatedAt).toLocaleTimeString("zh-CN", { hour12: false })}`;
  }
}
function logsRowHtml(it) {
  const [stLabel, stCls] = logsStatusMeta(it.status);
  const meta = platformMetaOf(it.platform);
  const label = logsPlatformLabel(it.platform);
  const ts = String(it.ts || "");
  const date = String(it.date || ts.slice(0, 10));
  const time = ts.includes("T") ? ts.split("T")[1].slice(0, 8) : ts.slice(11, 19);
  const act = it.action === "auto" ? "自动" : it.action === "manual" ? "手动" : (it.action || "");
  const credit = it.credit != null && it.credit !== "" ? `<span class="log-credit">+${esc(String(it.credit))}</span>` : "";
  const name = it.account_name || it.account_id || "—";
  return `<div class="log-row">
    <div class="log-time"><b>${esc(time || "—")}</b><span>${esc(date)}</span></div>
    <span class="log-status ${stCls}"><i></i>${esc(stLabel)}</span>
    <div class="log-body">
      <div class="log-line1"><b class="log-acc">${esc(name)}</b><span class="log-pf" style="--pf:${esc(meta.color || "#64748b")}"><i></i>${esc(label)}</span>${act ? `<span class="log-act">${esc(act)}</span>` : ""}${credit}</div>
      <div class="log-msg">${esc(it.message || "—")}</div>
    </div>
  </div>`;
}
function renderLogsModal() {
  const st = LOGS_MODAL;
  const m = $("#modal-logs");
  if (!st || !m || m.hidden) return;
  document.querySelectorAll("[data-logs-tab]").forEach((b) => {
    const on = b.dataset.logsTab === st.tab;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  const ckPanel = $("#logs-ck-panel"), rtPanel = $("#logs-rt-panel");
  if (ckPanel) ckPanel.hidden = st.tab !== "checkin";
  if (rtPanel) rtPanel.hidden = st.tab !== "runtime";

  const sub = $("#logs-sub");
  if (sub) {
    const updated = st.updatedAt ? new Date(st.updatedAt).toLocaleTimeString("zh-CN", { hour12: false }) : "";
    if (st.tab === "runtime") {
      const rt = st.rt || {};
      sub.textContent = rt.updatedAt ? `${(rt.lines || []).length} 行运行日志 · 更新于 ${new Date(rt.updatedAt).toLocaleTimeString("zh-CN", { hour12: false })}` : (rt.loading ? "正在读取运行日志…" : "后台服务输出");
    } else {
      sub.textContent = st.loading && !st.stats
        ? "正在读取签到记录…"
        : `共 ${st.total} 条记录 · 今日 ${st.today} 条${updated ? ` · 更新于 ${updated}` : ""}`;
    }
  }
  const countEl = $("#logs-ck-count");
  if (countEl) countEl.textContent = String(Number(st.stats?.total ?? st.total ?? 0));

  const sel = $("#logs-platform");
  if (sel) {
    if (!sel.dataset.ready) {
      sel.innerHTML = `<option value="">全部平台</option>` + PS_REFRESH_PLATFORMS.map((pid) => `<option value="${esc(pid)}">${esc(logsPlatformLabel(pid))}</option>`).join("");
      sel.dataset.ready = "1";
    }
    sel.value = st.filter.platform;
  }
  const stSel = $("#logs-status"); if (stSel) stSel.value = st.filter.status;
  const acSel = $("#logs-action"); if (acSel) acSel.value = st.filter.action;
  const search = $("#logs-search"); if (search && document.activeElement !== search) search.value = st.filter.q;

  const statsEl = $("#logs-stats");
  if (statsEl) {
    const s = st.stats || {};
    const chips = [
      { key: "", label: "全部", n: Number(s.total ?? (st.stats ? 0 : st.total)), cls: "" },
      { key: "success", label: "成功", n: Number(s.success ?? 0), cls: "ok" },
      { key: "already_checked", label: "已签到", n: Number(s.already_checked ?? 0), cls: "ok" },
      { key: "failed", label: "失败", n: Number(s.failed ?? 0), cls: "bad" },
      { key: "invalid", label: "登录失效", n: Number(s.invalid ?? 0), cls: "bad" },
      { key: "inactive", label: "不可签到", n: Number(s.inactive ?? 0), cls: "muted" },
    ];
    statsEl.innerHTML = chips.map((c) => `<button type="button" class="logs-chip ${c.cls} ${st.filter.status === c.key ? "on" : ""}" data-logs-status="${c.key}">${esc(c.label)} <b>${c.n}</b></button>`).join("");
  }

  const listEl = $("#logs-list");
  if (listEl) {
    if (st.loading && !st.items.length) listEl.innerHTML = `<div class="logs-empty">正在读取签到记录…</div>`;
    else if (st.error) listEl.innerHTML = `<div class="logs-empty bad">${esc(st.error)}<div class="logs-empty-act"><button class="btn small" type="button" data-logs-act="retry">重试</button></div></div>`;
    else if (!st.items.length) {
      const filtered = st.filter.platform || st.filter.status || st.filter.action || st.filter.q;
      listEl.innerHTML = `<div class="logs-empty">${filtered ? "没有匹配当前筛选条件的日志记录" : "暂无签到日志记录"}</div>`;
    } else listEl.innerHTML = st.items.map(logsRowHtml).join("");
  }
  const moreBtn = $("#logs-more");
  if (moreBtn) {
    moreBtn.hidden = !st.hasMore;
    moreBtn.disabled = st.loadingMore;
    moreBtn.textContent = st.loadingMore ? "加载中…" : `加载更多（已显示 ${st.items.length} / ${st.total}）`;
  }
  if (st.tab === "runtime") renderLogsRuntimeContent();
  else {
    const pre = $("#logs-rt");
    if (pre && (st.rt?.updatedAt || st.rt?.loading)) pre.textContent = logsRuntimeBodyHtml();
  }
}
function switchLogsTab(tab) {
  const st = LOGS_MODAL;
  if (!st) return;
  st.tab = tab === "runtime" ? "runtime" : "checkin";
  renderLogsModal();
  if (st.tab === "runtime") {
    const rt = st.rt || {};
    if (!rt.updatedAt || rt.error || (rt.updatedAt && Date.now() - rt.updatedAt > 15000)) loadLogsRuntime();
  }
}
function refreshLogsCurrent() {
  const st = LOGS_MODAL;
  if (!st) return;
  if (st.tab === "runtime") loadLogsRuntime();
  else { loadLogsCheckin(true); loadLogsRuntime(); }
}
async function copyLogsCurrent() {
  const st = LOGS_MODAL;
  if (!st) return;
  if (st.tab === "runtime") {
    const q = String(st.rtFilter || "").trim().toLowerCase();
    const lines = (st.rt?.lines || []).filter((l) => !q || String(l).toLowerCase().includes(q));
    if (!lines.length) { toast("暂无可复制的运行日志"); return; }
    copyPlainText(lines.join("\n"), "运行日志已复制");
    return;
  }
  if (!st.items.length) { toast("暂无可复制的日志记录"); return; }
  const text = st.items.map((it) => {
    const [stLabel] = logsStatusMeta(it.status);
    const ts = String(it.ts || "").replace("T", " ");
    const act = it.action === "auto" ? "自动" : it.action === "manual" ? "手动" : (it.action || "");
    const credit = it.credit != null && it.credit !== "" ? ` +${it.credit}` : "";
    return `${ts} [${stLabel}] [${logsPlatformLabel(it.platform)}] ${it.account_name || it.account_id || ""} · ${it.message || ""}${credit}${act ? ` (${act})` : ""}`;
  }).join("\n");
  copyPlainText(text, "签到记录已复制");
}

/* ---------------- 应用更新 ---------------- */
let UPDATE_STATE = {
  loading: false, loaded: false, info: null, error: "", status: null,
  requested: false, seq: 0, statusSeq: 0,
};
let UPDATE_POLL_TIMER = null;
const UPDATE_FALLBACK_URL = "https://github.com/Jumerry/TokenDeck/releases/latest";

function updateNavBadge() {
  const b = $("#nav-update-badge");
  if (!b) return;
  const show = !!(UPDATE_STATE.loaded && UPDATE_STATE.info && UPDATE_STATE.info.ok && UPDATE_STATE.info.has_update);
  b.hidden = !show;
}
function updateCardHtml() {
  const v = UPDATE_STATE;
  const info = v.info;
  const current = info && info.current_version ? String(info.current_version) : "";
  const loading = v.loading;
  const hasUpdate = !!(info && info.ok && info.has_update);
  const err = v.error || (info && info.ok === false ? (info.error || "") : "");
  const dlState = v.status;
  const downloading = dlState?.status === "downloading";
  const installing = dlState?.status === "installing";
  const busy = v.requested || downloading || installing || dlState?.status === "checking";
  let badge = `<span class="ps-badge">尚未检查</span>`;
  if (installing) badge = '<span class="ps-badge warn">安装中</span>';
  else if (downloading) badge = '<span class="ps-badge warn">下载中</span>';
  else if (loading) badge = `<span class="ps-badge">检查中…</span>`;
  else if (hasUpdate) badge = `<span class="ps-badge warn">可更新 v${esc(info.latest_version)}</span>`;
  else if (err && !info) badge = `<span class="ps-badge warn">检查失败</span>`;
  else if (info && info.ok) badge = `<span class="ps-badge ok">已是最新</span>`;
  let body = "";
  if (loading && !info) {
    body = `<p class="set-desc">正在检查 GitHub 最新版本…</p>`;
  } else if (hasUpdate) {
    const published = info.published_at ? ` · 发布于 ${esc(String(info.published_at).replace("T", " ").slice(0, 16))}` : "";
    body = `<p class="set-desc">发现新版本 <b>v${esc(info.latest_version)}</b>（当前 v${esc(current)}）${published}</p>`;
    if (info.notes) body += `<pre class="set-update-notes">${esc(info.notes)}</pre>`;
    const rec = info.recommended_asset;
    if (rec) body += `<div class="set-update-meta">安装包：${esc(rec.name)}${rec.size ? `（${fmtBytes(rec.size)}）` : ""}</div>`;
    if (downloading) {
      const pct = Math.max(0, Math.min(100, Number(dlState.progress || 0)));
      const got = Number(dlState.received || 0), tot = Number(dlState.total || 0);
      body += `<div class="set-update-progress"><div class="bar"><div class="fill" style="width:${pct}%"></div></div><span>${tot ? `${fmtBytes(got)} / ${fmtBytes(tot)}` : fmtBytes(got)}</span></div>`;
    } else if (installing) {
      body += '<p class="set-desc" role="status">正在安装更新，TokenDeck 将自动重新打开。</p>';
    } else if (dlState?.status === "checking") {
      body += '<p class="set-desc" role="status">正在校验更新包…</p>';
    } else if (dlState && dlState.status === "error") {
      body += `<div class="ps-err" style="margin-top:8px">${esc(dlState.error || "下载失败")}</div>`;
    } else if (err) {
      body += `<div class="ps-err" style="margin-top:8px">${esc(err)}</div>`;
    }
  } else if (info && info.ok) {
    body = `<p class="set-desc">当前版本 <b>v${esc(current)}</b> 已是最新版本。</p>`;
    if (dlState?.status === "installed") body += '<p class="set-desc" role="status">更新已完成。</p>';
    if (err) body += `<div class="ps-err">${esc(err)}</div>`;
  } else {
    body = `<p class="set-desc">当前版本 <b>v${esc(current || "未知")}</b>。</p>${err ? `<div class="ps-err">${esc(err)}</div>` : ""}`;
  }
  const btns = [];
  btns.push(`<button class="btn" type="button" data-set-act="update-check" ${(loading || busy) ? "disabled" : ""}>${loading ? "检查中…" : "检查更新"}</button>`);
  if (hasUpdate && info.desktop_update && info.recommended_asset && !busy) {
    btns.push(`<button class="btn primary" type="button" data-set-act="update-install">${dlState?.status === "error" ? "重试更新" : "立即更新"}</button>`);
  }
  btns.push(`<button class="btn" type="button" data-set-act="update-release">查看发布页</button>`);
  return `<div class="set-card set-span-2" id="set-update-card">
    <div class="set-card-head">
      <div class="set-card-title"><span class="set-card-ico tone-blue">${SET_ICONS.update}</span><div><b>更新与关于</b><p>${current ? `当前版本 v${esc(current)}。` : ""}桌面版可在后台下载并安装更新，完成后自动重新打开。</p></div></div>
      ${badge}
    </div>
    ${body}
    ${info?.desktop_update ? `<label class="set-desc"><input type="checkbox" data-update-auto ${info.auto_enabled ? "checked" : ""} ${installing ? "disabled" : ""}> 自动下载并安装更新</label>` : ""}
    <div class="set-update-btns">${btns.join("")}</div>
  </div>`;
}
function renderUpdateCardDom() {
  const el = $("#set-update-card");
  if (!el) return;
  el.outerHTML = updateCardHtml();
}
function invalidateUpdateLoads() {
  UPDATE_STATE.seq += 1;
  UPDATE_STATE.loading = false;
}
async function loadUpdateInfo(force = false) {
  if (UPDATE_STATE.loading && !force) return UPDATE_STATE.info;
  const seq = ++UPDATE_STATE.seq;
  UPDATE_STATE.loading = true;
  if (VIEW === "settings") renderUpdateCardDom();
  try {
    const info = await api(`/api/update/check${force ? "?force=1" : ""}`);
    if (seq !== UPDATE_STATE.seq) return UPDATE_STATE.info;
    UPDATE_STATE.info = info;
    UPDATE_STATE.error = info && info.ok === false ? (info.error || "检查更新失败") : "";
    if (info?.desktop_update) { await loadUpdateStatus(); startUpdatePoll(); }
    UPDATE_STATE.loaded = true;
  } catch (e) {
    if (seq !== UPDATE_STATE.seq) return UPDATE_STATE.info;
    UPDATE_STATE.error = e.message || "检查更新失败";
    UPDATE_STATE.loaded = true;
  }
  if (seq !== UPDATE_STATE.seq) return UPDATE_STATE.info;
  UPDATE_STATE.loading = false;
  updateNavBadge();
  if (VIEW === "settings") renderUpdateCardDom();
  return UPDATE_STATE.info;
}
async function initUpdateCheck() {
  const info = await loadUpdateInfo(false);
  startUpdatePoll();
  if (info && info.ok && info.has_update && !info.auto_enabled) {
    toast(`发现新版本 v${info.latest_version}，可在「设置 → 更新与关于」中查看`, 5200);
  }
}
async function updateCheckAction() {
  if (UPDATE_STATE.loading) return;
  const info = await loadUpdateInfo(true);
  if (!info || info.ok === false) toast(UPDATE_STATE.error || "检查更新失败", 3600);
  else if (info.has_update) toast(`发现新版本 v${info.latest_version}`, 3200);
  else toast(`当前已是最新版本 v${info.current_version || ""}`, 2800);
}
async function loadUpdateStatus() {
  const seq = ++UPDATE_STATE.statusSeq;
  const previous = UPDATE_STATE.status?.status;
  const r = await api("/api/update/status");
  if (seq !== UPDATE_STATE.statusSeq) return;
  UPDATE_STATE.status = r.state || {};
  if (UPDATE_STATE.status.status === "installing" && previous !== "installing") {
    toast("正在安装更新，TokenDeck 将自动重新打开。", 5000);
  }
}
function startUpdatePoll() {
  clearTimeout(UPDATE_POLL_TIMER);
  if (!UPDATE_STATE.info?.desktop_update) return;
  const active = ["checking", "downloading", "installing"].includes(UPDATE_STATE.status?.status);
  UPDATE_POLL_TIMER = setTimeout(async () => {
    try {
      await loadUpdateStatus();
      if (VIEW === "settings") renderUpdateCardDom();
    } catch (_) {
      // 安装期间后端会退出，桌面壳会重新打开更新后的应用。
    }
    startUpdatePoll();
  }, active ? 800 : VIEW === "settings" ? 4000 : 10000);
}
async function updateInstallAction() {
  if (UPDATE_STATE.requested) return;
  UPDATE_STATE.requested = true;
  UPDATE_STATE.error = "";
  renderUpdateCardDom();
  try {
    const r = await api("/api/update/install", {});
    if (r.started) {
      await loadUpdateStatus();
      toast("正在准备更新，安装后将自动重新打开。", 4000);
    }
  } catch (e) {
    UPDATE_STATE.error = e.message || "开始更新失败";
    toast(UPDATE_STATE.error, 3600);
  } finally {
    UPDATE_STATE.requested = false;
    startUpdatePoll();
    renderUpdateCardDom();
  }
}
document.addEventListener("change", (event) => {
  if (event.target.matches?.("[data-update-auto]")) setAutoUpdate(event.target);
});
async function setAutoUpdate(input) {
  input.disabled = true;
  try {
    const r = await api("/api/update/config", { enabled: input.checked });
    invalidateUpdateLoads();
    if (UPDATE_STATE.info) UPDATE_STATE.info = { ...UPDATE_STATE.info, auto_enabled: r.enabled };
    startUpdatePoll();
  } catch (e) {
    toast(e.message || "保存自动更新设置失败", 3600);
  } finally {
    renderUpdateCardDom();
  }
}
async function updateOpenRelease() {
  const url = (UPDATE_STATE.info && UPDATE_STATE.info.release_url) || UPDATE_FALLBACK_URL;
  try { await api("/api/open-url", { url }); toast("已打开最新版本发布页"); }
  catch (e) { toast(e.message || "打开失败", 3600); }
}

/* ---------------- 设置 ---------------- */
let SETTINGS = {
  loaded: false, loading: false, busy: "", seq: 0,
  ck: null, rf: null, sync: null, tk: null, qa: null,
  errCk: "", errRf: "", errSync: "", errTk: "", errQa: "",
};
const SET_RF_PRESETS = {
  quota: [0, 1, 2, 5, 10, 15, 30, 60, 120, 360],
  account: [0, 1, 2, 5, 10, 15, 30, 60, 120, 360, 1440],
};
const SET_ICONS = {
  checkin: IC.clock,
  refresh: `<svg viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14.9-3M4 4v4h4M4 13a8 8 0 0 0 14.9 3M20 20v-4h-4"/></svg>`,
  sync: `<svg viewBox="0 0 24 24"><path d="M4 8h13M14 5l3 3-3 3M20 16H7M10 13l-3 3 3 3"/></svg>`,
  ui: `<svg viewBox="0 0 24 24"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg>`,
  update: `<svg viewBox="0 0 24 24"><path d="M12 4v11M7.5 11l4.5 4.5 4.5-4.5M5 20h14"/></svg>`,
};
function setTheme(theme) {
  const cur = theme || (document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  document.documentElement.dataset.theme = cur;
  try { localStorage.setItem("wool-theme", cur); } catch (_) {}
  if (VIEW === "settings") renderSettings();
}
function invalidateSettingsLoads() {
  SETTINGS.seq = (SETTINGS.seq || 0) + 1;
  SETTINGS.loading = false;
}
async function loadSettings(force = false) {
  if (!force && (SETTINGS.loading || SETTINGS.loaded)) { if (VIEW === "settings") renderSettings(); return; }
  const seq = ++SETTINGS.seq;
  SETTINGS.loading = true;
  if (VIEW === "settings") renderSettings();
  const wrap = (p) => p.then((d) => ({ ok: true, d })).catch((e) => ({ ok: false, e: e.message || "读取失败" }));
  try {
    const [ck, rf, sy, tk, qa] = await Promise.all([
      wrap(api("/api/checkin/config")),
      wrap(api("/api/platform-refresh/config")),
      wrap(api("/api/sessions/sync-config")),
      wrap(api("/api/token-keeper/status")),
      wrap(api("/api/quota-alert/list")),
    ]);
    if (seq !== SETTINGS.seq) return;
    if (ck.ok) { SETTINGS.ck = ck.d; SETTINGS.errCk = ""; } else SETTINGS.errCk = ck.e;
    if (rf.ok) { SETTINGS.rf = rf.d; SETTINGS.errRf = ""; } else SETTINGS.errRf = rf.e;
    if (sy.ok) { SETTINGS.sync = sy.d; SETTINGS.errSync = ""; } else SETTINGS.errSync = sy.e;
    if (tk.ok) { SETTINGS.tk = tk.d; SETTINGS.errTk = ""; } else SETTINGS.errTk = tk.e;
    if (qa.ok) { SETTINGS.qa = qa.d; SETTINGS.errQa = ""; } else SETTINGS.errQa = qa.e;
    SETTINGS.loaded = true;
  } finally {
    if (seq === SETTINGS.seq) {
      SETTINGS.loading = false;
      if (VIEW === "settings") renderSettings();
    }
  }
}
function setShowCkErr(msg) {
  const el = $("#set-ck-err");
  if (el) { el.textContent = msg || ""; el.hidden = !msg; }
}
async function setSaveCheckin() {
  if (!SETTINGS.ck || SETTINGS.busy === "ck") return;
  if (!$("#set-ck-enabled")) return;
  setShowCkErr("");
  const enabled = !!$("#set-ck-enabled").checked;
  const ws = toMin(`${$("#set-ck-start-h")?.value || "00"}:${$("#set-ck-start-m")?.value || "00"}`);
  const we = toMin(`${$("#set-ck-end-h")?.value || "00"}:${$("#set-ck-end-m")?.value || "00"}`);
  const retries = Number($("#set-ck-retries")?.value ?? 0);
  const interval = Number($("#set-ck-interval")?.value ?? 5);
  if (!(ws < we)) { setShowCkErr("结束时间必须晚于开始时间"); return; }
  if (!Number.isInteger(retries) || retries < 0 || retries > 10) { setShowCkErr("失败重试次数需为 0–10 的整数"); return; }
  if (!Number.isInteger(interval) || interval < 1 || interval > 60) { setShowCkErr("起始重试间隔需为 1–60 分钟的整数"); return; }
  SETTINGS.busy = "ck";
  invalidateSettingsLoads();
  const btn = document.querySelector('[data-set-act="ck-save"]');
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    const xhxOpen = $("set-ck-xhx-open");
    const payload = { enabled, window_start: ws, window_end: we, max_retries: retries, retry_interval: interval };
    if (xhxOpen) payload.xhx_claim_auto_open = !!xhxOpen.checked;
    const r = await api("/api/checkin/config", payload);
    invalidateSettingsLoads();
    if (r.config) { SETTINGS.ck = r.config; fillCheckinSettings(r.config); }
    [TASKS, ACC, OV] = await Promise.all([
      api("/api/tasks").catch(() => TASKS),
      api("/api/accounts").catch(() => ACC),
      api("/api/overview").catch(() => OV),
    ]);
    toast("签到设置已保存");
    renderDash(); if (VIEW === "accounts") renderAccounts(); renderTasks(); renderCheckinModal();
    SETTINGS.busy = "";
    renderSettings();
  } catch (e) {
    SETTINGS.busy = "";
    if (btn) { btn.disabled = false; btn.textContent = "保存签到设置"; }
    setShowCkErr(e.message || "保存失败");
  }
}
function setReadRfField(kind) {
  const sel = $(`#set-rf-${kind}-sel`);
  if (!sel) return null;
  if (sel.value === "custom") {
    const raw = ($(`#set-rf-${kind}-num`)?.value || "").trim();
    if (!raw) return { error: `请填写自定义的${kind === "quota" ? "配额" : "账号"}刷新分钟数` };
    const n = Number(raw);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < 0) return { error: "刷新时间需为 0 或正整数分钟" };
    if (n > 10080) return { error: "刷新时间最长支持 10080 分钟（7 天）" };
    return { value: n };
  }
  return { value: Number(sel.value) };
}
async function setApplyRefreshAll() {
  if (!SETTINGS.rf || SETTINGS.busy) return;
  const q = setReadRfField("quota"), a = setReadRfField("account");
  const err = q?.error || a?.error;
  if (err) { toast(err, 3200); return; }
  const plats = SETTINGS.rf.platforms || {};
  const pids = PS_REFRESH_PLATFORMS.filter((pid) => plats[pid]);
  if (!pids.length) { toast("暂无可配置的平台"); return; }
  SETTINGS.busy = "rf";
  invalidateSettingsLoads();
  renderSettings();
  try {
    const results = await Promise.all(pids.map((pid) => api("/api/platform-refresh/config", {
      platform: pid, quota_minutes: q.value, account_minutes: a.value,
    }).then(() => ({ ok: true })).catch((e) => ({ ok: false, error: e.message || "失败" }))));
    invalidateSettingsLoads();
    const failed = results.filter((x) => !x.ok);
    if (failed.length) toast(`已应用 ${results.length - failed.length} 个平台，失败 ${failed.length} 个：${failed[0].error}`, 4200);
    else toast("已应用到全部平台");
    SETTINGS.busy = "";
    await loadSettings(true);
  } catch (e) {
    SETTINGS.busy = "";
    toast("应用失败：" + (e.message || "请稍后重试"), 3600);
    renderSettings();
  }
}
async function setSaveSync(enabled) {
  if (!SETTINGS.sync || SETTINGS.busy) return;
  SETTINGS.busy = "sync-toggle";
  invalidateSettingsLoads();
  renderSettings();
  try {
    const r = await api("/api/sessions/sync-config", { enabled: !!enabled });
    invalidateSettingsLoads();
    SETTINGS.sync = r;
    SESS = null;
    toast(r && r.enabled ? "已开启会话同步" : "已关闭会话同步");
  } catch (e) {
    toast("设置失败：" + (e.message || "请稍后重试"), 3200);
  }
  SETTINGS.busy = "";
  renderSettings();
}
async function setSyncNowAll() {
  if (!SETTINGS.sync || SETTINGS.busy) return;
  SETTINGS.busy = "sync-now";
  invalidateSettingsLoads();
  renderSettings();
  try {
    const r = await api("/api/sessions/sync-now", { platform: "all" });
    invalidateSettingsLoads();
    const moved = Number(r.moved_total || 0);
    if (r.ok === false) toast(r.error || "会话同步失败", 4000);
    else if (r.changed || moved) toast(`会话同步完成，共处理 ${moved} 个会话`);
    else toast("会话已是最新，无需同步");
    SESS = null;
    SETTINGS.busy = "";
    await loadSettings(true);
  } catch (e) {
    SETTINGS.busy = "";
    toast("会话同步失败：" + (e.message || "请稍后重试"), 3600);
    renderSettings();
  }
}
async function setSaveKeeper() {
  const el = $("#set-tk-enabled"); if (!el) return;
  try {
    await api("/api/token-keeper/config", { enabled: !!el.checked });
    toast(el.checked ? "已开启 Token 后台保活" : "已关闭 Token 后台保活");
    SETTINGS.loaded = false;
    await loadSettings(true);
  } catch (e) { toast("保存失败：" + (e.message || "未知错误"), 3200); }
}
async function setSaveQuotaAlert(platform = "workbuddy") {
  const prefix = platform === "workbuddy" ? "set-qa" : `set-qa-${platform}`;
  const enabledEl = $(`#${prefix}-enabled`);
  const thresholdEl = $(`#${prefix}-threshold`);
  if (!enabledEl) return;
  const threshold = Number(thresholdEl?.value ?? 20);
  if (!Number.isFinite(threshold) || threshold < 0 || threshold > 100) { toast("阈值需为 0–100 的整数", 2800); return; }
  try {
    const r = await api("/api/quota-alert/config", { platform, enabled: !!enabledEl.checked, threshold: Math.round(threshold) });
    if (r.config) toast(`配额预警已保存（阈值 ${r.config.threshold}%）`);
    SETTINGS.loaded = false;
    await loadSettings(true);
  } catch (e) { toast("保存失败：" + (e.message || "未知错误"), 3200); }
}
async function setRunQuotaAlert() {
  try {
    const r = await api("/api/quota-alert/run", {});
    toast((r.alerts || []).length ? `触发 ${r.alerts.length} 条配额提醒` : "当前没有触发配额提醒");
    SETTINGS.loaded = false;
    await loadSettings(true);
  } catch (e) { toast("检查失败：" + (e.message || "未知错误"), 3200); }
}
async function setSaveMinimaxQuotaAlert() {
  const enabledEl = $("#set-qa-mm-enabled");
  const thresholdEl = $("#set-qa-mm-threshold");
  if (!enabledEl) return;
  const threshold = Number(thresholdEl?.value ?? 20);
  if (!Number.isFinite(threshold) || threshold < 0 || threshold > 100) { toast("阈值需为 0–100 的整数", 2800); return; }
  try {
    const r = await api("/api/quota-alert/config", { platform: "minimaxcode", enabled: !!enabledEl.checked, threshold: Math.round(threshold) });
    if (r.config) toast(`MiniMax 配额预警已保存（阈值 ${r.config.threshold}%）`);
    SETTINGS.loaded = false;
    await loadSettings(true);
  } catch (e) { toast("保存失败：" + (e.message || "未知错误"), 3200); }
}
async function settingsAction(act, btn) {
  if (act === "theme") { setTheme(btn?.dataset?.theme); return; }
  if (act === "platforms") { openPlatformConfig(); return; }
  if (act === "ck-save") { await setSaveCheckin(); return; }
  if (act === "ck-migrate") {
    try {
      const r = await api("/api/checkin/migrate-legacy", {});
      toast(`迁移完成：${r.config ? "已导入配置" : "无新配置"}，导入日志 ${r.logs ?? 0} 条`);
      SETTINGS.loaded = false;
      await loadSettings(true);
    } catch (e) { toast("迁移失败：" + (e.message || "未知错误"), 3200); }
    return;
  }
  if (act === "rf-apply") { await setApplyRefreshAll(); return; }
  if (act === "sync-now") { await setSyncNowAll(); return; }
  if (act === "tk-run") {
    if (SETTINGS.busy) return;
    SETTINGS.busy = "tk-run"; invalidateSettingsLoads(); renderSettings();
    try {
      const r = await api("/api/token-keeper/run", { force: true });
      toast(`保活完成：续期 ${r.refreshed ?? 0} · 失败 ${r.failed ?? 0} · 跳过 ${r.skipped ?? 0}`);
      SETTINGS.busy = ""; SETTINGS.loaded = false;
      await loadSettings(true);
    } catch (e) {
      SETTINGS.busy = "";
      toast("执行失败：" + (e.message || "未知错误"), 3200);
      renderSettings();
    }
    return;
  }
  if (act === "qa-save") { await setSaveQuotaAlert(btn?.dataset?.platform || "workbuddy"); return; }
  if (act === "qa-mm-save") { await setSaveMinimaxQuotaAlert(); return; }
  if (act === "qa-run") { await setRunQuotaAlert(); return; }
  if (act === "qa-clear") {
    try {
      await api("/api/quota-alert/clear", {});
      toast("已清空配额提醒");
      SETTINGS.loaded = false;
      await loadSettings(true);
    } catch (e) { toast("清空失败：" + (e.message || "未知错误"), 3200); }
    return;
  }
  if (act === "update-check") { await updateCheckAction(); return; }
  if (act === "update-install") { await updateInstallAction(); return; }
  if (act === "update-release") { await updateOpenRelease(); return; }
  if (act === "retry") { await loadSettings(true); return; }
  if (act === "open-platform") {
    const pid = btn?.dataset?.pid;
    if (pid) openPlatformSettings(pid, { tab: btn.dataset.tab || "app" });
    return;
  }
}
function renderSettings() {
  const el = $("#settings-body");
  if (!el) return;
  const loadingCard = (title, icon = "") => `<div class="set-card"><div class="set-card-head"><div class="set-card-title">${icon ? `<span class="set-card-ico">${icon}</span>` : ""}<div><b>${esc(title)}</b></div></div></div><div class="ps-loading">正在读取设置…</div></div>`;
  const errorCard = (title, msg) => `<div class="set-card"><div class="set-card-head"><div class="set-card-title"><div><b>${esc(title)}</b></div></div></div><div class="ps-err">读取失败：${esc(msg)}</div><div class="ps-btns"><button class="btn" type="button" data-set-act="retry">重试</button></div></div>`;

  if (!SETTINGS.ck && !SETTINGS.loaded) {
    el.innerHTML = `<div class="set-grid"><div class="set-span-2">${loadingCard("自动签到", SET_ICONS.checkin)}</div></div>`;
    return;
  }

  const theme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
  const totalPf = visiblePlatforms().length;
  const shownPf = shownPlatforms().length;

  const checkinCard = (() => {
    if (SETTINGS.errCk && !SETTINGS.ck) return `<div class="set-span-2">${errorCard("自动签到", SETTINGS.errCk)}</div>`;
    if (!SETTINGS.ck) return `<div class="set-span-2">${loadingCard("自动签到", SET_ICONS.checkin)}</div>`;
    const ck = SETTINGS.ck;
    const [sh, sm] = fmtMinute(ck.window_start ?? 510).split(":");
    const [eh, em] = fmtMinute(ck.window_end ?? 630).split(":");
    const busyCk = SETTINGS.busy === "ck";
    return `<div class="set-card set-span-2">
      <div class="set-card-head">
        <div class="set-card-title"><span class="set-card-ico tone-blue">${SET_ICONS.checkin}</span><div><b>自动签到</b><p>全局默认配置：未单独配置的平台共用这一套；平台设置中可独立覆盖。失败后按起始间隔指数退避重试，最长 60 分钟。</p></div></div>
        <span class="ps-badge ${ck.enabled ? "ok" : ""}">${ck.enabled ? "已开启" : "已关闭"}</span>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>每日自动签到</b><p>关闭后仅手动签到；切换开关会立即保存生效。这里是全局默认值，平台设置中可单独覆盖。</p></div>
        <label class="switch" title="每日自动签到"><input type="checkbox" id="set-ck-enabled" ${ck.enabled ? "checked" : ""} ${busyCk ? "disabled" : ""}><span></span></label>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>小浣熊可领取时自动打开领取页</b><p>每日积分需完成官方验证码；自动签到检测到可领取时会打开本机领取页，点击并按提示验证即可到账。</p></div>
        <label class="switch" title="小浣熊可领取时自动打开领取页"><input type="checkbox" id="set-ck-xhx-open" ${ck.xhx_claim_auto_open !== false ? "checked" : ""} ${busyCk ? "disabled" : ""}><span></span></label>
      </div>
      <div class="set-ck-grid">
        <div class="ck-field">
          <div class="form-label">签到时间段</div>
          <div class="time-range time-select">
            ${psTimeSelect("set-ck-start-h", 23, sh, "开始小时")}<span class="tsep">:</span>${psTimeSelect("set-ck-start-m", 59, sm, "开始分钟")}
            <span class="time-dash">至</span>
            ${psTimeSelect("set-ck-end-h", 24, eh, "结束小时")}<span class="tsep">:</span>${psTimeSelect("set-ck-end-m", 59, em, "结束分钟")}
          </div>
        </div>
        <div class="ck-field"><div class="form-label">失败重试（0 不限）</div><div class="ck-unit"><input type="number" id="set-ck-retries" min="0" max="10" step="1" value="${esc(ck.max_retries ?? 0)}"><span>次</span></div></div>
        <div class="ck-field"><div class="form-label">起始重试间隔</div><div class="ck-unit"><input type="number" id="set-ck-interval" min="1" max="60" step="1" value="${esc(ck.retry_interval ?? 5)}"><span>分钟</span></div></div>
        <button class="btn primary set-ck-save" type="button" data-set-act="ck-save" ${busyCk ? "disabled" : ""}>${busyCk ? "保存中…" : "保存设置"}</button>
        <span class="login-err set-ck-err-row" id="set-ck-err" hidden></span>
      </div>
      <div class="set-sync-foot">
        <span class="set-sync-meta">旧版 Cockpit 的签到配置与日志会在启动时自动迁移，也可手动执行。</span>
        <button class="btn small" type="button" data-set-act="ck-migrate">迁移旧签到</button>
      </div>
    </div>`;
  })();

  const refreshCard = (() => {
    if (SETTINGS.errRf && !SETTINGS.rf) return `<div class="set-span-2">${errorCard("自动刷新", SETTINGS.errRf)}</div>`;
    if (!SETTINGS.rf) return `<div class="set-span-2">${loadingCard("自动刷新", SET_ICONS.refresh)}</div>`;
    const rf = SETTINGS.rf;
    const plats = rf.platforms || {};
    const supported = PS_REFRESH_PLATFORMS.filter((pid) => plats[pid]);
    const qVals = [...new Set(supported.map((pid) => Number(plats[pid].quota_minutes)))];
    const aVals = [...new Set(supported.map((pid) => Number(plats[pid].account_minutes)))];
    const mixed = qVals.length > 1 || aVals.length > 1;
    const curQ = qVals.length === 1 ? qVals[0] : Number(rf.defaults?.quota_minutes ?? 10);
    const curA = aVals.length === 1 ? aVals[0] : Number(rf.defaults?.account_minutes ?? 1);
    const anyOn = supported.some((pid) => Number(plats[pid].quota_minutes) > 0 || Number(plats[pid].account_minutes) > 0);
    const busyRf = SETTINGS.busy === "rf";
    const selHtml = (kind, title, cur) => {
      const presets = SET_RF_PRESETS[kind] || [];
      const isCustom = !presets.includes(cur);
      const opts = presets.map((m) => `<option value="${m}" ${!isCustom && cur === m ? "selected" : ""}>${psFmtMinutesLabel(m)}</option>`).join("")
        + `<option value="custom" ${isCustom ? "selected" : ""}>自定义…</option>`;
      return `<div class="set-field">
        <div class="form-label">${title}</div>
        <div class="set-field-ctl">
          <select class="ps-refresh-sel" id="set-rf-${kind}-sel" data-cur="${cur}" aria-label="${title}" ${busyRf ? "disabled" : ""}>${opts}</select>
          <span class="ps-rf-custom" id="set-rf-${kind}-custom" ${isCustom ? "" : "hidden"}>
            <input type="number" id="set-rf-${kind}-num" min="1" max="10080" step="1" value="${isCustom ? cur : ""}" placeholder="分钟" aria-label="自定义${title}" ${busyRf ? "disabled" : ""}>
            <em>分钟</em>
          </span>
        </div>
      </div>`;
    };
    const rows = supported.map((pid) => {
      const meta = platformMetaOf(pid);
      const label = FAMILY_TAB_LABEL[pid] || meta.label;
      const c = plats[pid];
      return `<div class="set-plat-row">
        ${logoHtml(pid, meta.mono, meta.color, "set-plat-ico")}
        <span class="set-plat-name">${esc(label)}</span>
        <span class="set-plat-vals">配额 ${esc(psFmtMinutesLabel(c.quota_minutes))} · 账号 ${esc(psFmtMinutesLabel(c.account_minutes))}</span>
        <button class="btn small" type="button" data-set-act="open-platform" data-pid="${esc(pid)}" data-tab="refresh">调整</button>
      </div>`;
    }).join("");
    return `<div class="set-card set-span-2">
      <div class="set-card-head">
        <div class="set-card-title"><span class="set-card-ico tone-green">${SET_ICONS.refresh}</span><div><b>自动刷新</b><p>定时刷新各平台的额度与账号登录状态；可统一应用到全部平台，也可在下方单独调整。</p></div></div>
        <span class="ps-badge ${anyOn ? "ok" : ""}">${anyOn ? "已开启" : "已关闭"}</span>
      </div>
      <div class="set-rf-grid">
        ${selHtml("quota", "配额刷新时间", curQ)}
        ${selHtml("account", "账号刷新时间", curA)}
        <button class="btn primary set-rf-apply" type="button" data-set-act="rf-apply" ${busyRf ? "disabled" : ""}>${busyRf ? "应用中…" : "应用到全部平台"}</button>
      </div>
      ${mixed ? `<p class="set-note">当前各平台的刷新时间不一致，上面显示的是全局默认值；点击「应用到全部平台」会覆盖各平台的单独设置。</p>` : ""}
      <div class="set-plat-list">${rows}</div>
    </div>`;
  })();

  const syncCard = (() => {
    if (SETTINGS.errSync && !SETTINGS.sync) return errorCard("会话同步", SETTINGS.errSync);
    if (!SETTINGS.sync) return loadingCard("会话同步", SET_ICONS.sync);
    const sy = SETTINGS.sync;
    const plats = sy.platforms || {};
    const pending = Object.values(plats).reduce((n, p) => n + (Number(p.pending_sessions) || 0), 0);
    const enabled = !!sy.enabled;
    const busyToggle = SETTINGS.busy === "sync-toggle";
    const busyNow = SETTINGS.busy === "sync-now";
    const lastItems = Object.values(plats).map((p) => {
      const ls = p.last_sync;
      if (!ls) return "";
      return typeof ls === "object" ? String(ls.at_iso || "") : String(ls);
    }).filter(Boolean).sort();
    const lastAt = lastItems.length ? String(lastItems[lastItems.length - 1]).replace("T", " ").slice(0, 19) : "";
    return `<div class="set-card">
      <div class="set-card-head">
        <div class="set-card-title"><span class="set-card-ico tone-violet">${SET_ICONS.sync}</span><div><b>会话同步</b><p>适用于 WorkBuddy 国内/国际版与 WorkBuddy Code 国内/国际版。</p></div></div>
        <span class="ps-badge ${enabled ? "ok" : ""}">${enabled ? "已开启" : "已关闭"}</span>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>切换账号时自动同步会话</b><p>避免切号后会话串号或丢失。</p></div>
        <label class="switch" title="切换账号时自动同步会话"><input type="checkbox" id="set-sync-toggle" ${enabled ? "checked" : ""} ${(busyToggle || busyNow) ? "disabled" : ""}><span></span></label>
      </div>
      <div class="set-sync-foot">
        <span class="set-sync-meta">${!enabled ? "自动同步已关闭" : (pending ? `待同步 ${pending} 个会话` : "已同步")}${lastAt ? ` · 上次同步 ${esc(lastAt)}` : ""}</span>
        <button class="btn small" type="button" data-set-act="sync-now" ${(busyToggle || busyNow) ? "disabled" : ""}>${busyNow ? "同步中…" : "立即同步全部"}</button>
      </div>
    </div>`;
  })();

  const uiCard = `<div class="set-card">
    <div class="set-card-head">
      <div class="set-card-title"><span class="set-card-ico tone-amber">${SET_ICONS.ui}</span><div><b>界面与侧栏</b><p>外观主题与左侧栏显示的平台。</p></div></div>
    </div>
    <div class="set-row set-row-plain">
      <div class="set-row-txt"><b>外观主题</b><p>切换浅色或深色界面，立即生效并记住选择。</p></div>
      <div class="set-seg" role="group" aria-label="外观主题">
        <button type="button" class="set-seg-btn ${theme === "light" ? "on" : ""}" data-set-act="theme" data-theme="light" aria-pressed="${theme === "light"}">浅色</button>
        <button type="button" class="set-seg-btn ${theme === "dark" ? "on" : ""}" data-set-act="theme" data-theme="dark" aria-pressed="${theme === "dark"}">深色</button>
      </div>
    </div>
    <div class="set-row">
      <div class="set-row-txt"><b>侧栏显示的平台</b><p>当前显示 ${shownPf} / ${totalPf} 个平台，可勾选要在左侧栏展示的平台。</p></div>
      <button class="btn small" type="button" data-set-act="platforms">配置平台…</button>
    </div>
  </div>`;

  const keeperCard = (() => {
    if (SETTINGS.errTk && !SETTINGS.tk) return errorCard("Token 后台保活", SETTINGS.errTk);
    if (!SETTINGS.tk) return loadingCard("Token 后台保活", SET_ICONS.refresh);
    const tk = SETTINGS.tk;
    const st = tk.status || {};
    const busyTk = SETTINGS.busy === "tk-run";
    const last = st.last_cycle ? new Date(st.last_cycle * 1000).toLocaleString() : "";
    return `<div class="set-card">
      <div class="set-card-head">
        <div class="set-card-title"><span class="set-card-ico tone-green">${SET_ICONS.refresh}</span><div><b>Token 后台保活</b><p>对齐 Cockpit 的 OAuth token keeper，定时为 WorkBuddy 系列账号提前续期，避免令牌失效。</p></div></div>
        <span class="ps-badge ${tk.enabled ? "ok" : ""}">${tk.enabled ? "已开启" : "已关闭"}</span>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>启用后台保活</b><p>每 ${Math.max(1, Math.round((tk.tick_seconds || 60) / 60))} 分钟检查一轮；启动延迟 ${Math.round((tk.startup_delay_seconds || 300) / 60)} 分钟。</p></div>
        <label class="switch" title="启用 Token 后台保活"><input type="checkbox" id="set-tk-enabled" ${tk.enabled ? "checked" : ""}><span></span></label>
      </div>
      <div class="set-sync-foot">
        <span class="set-sync-meta">${st.last_cycle ? `上次检查 ${esc(last)} · 续期 ${st.refreshed ?? 0} · 失败 ${st.failed ?? 0}` : "尚未执行"}</span>
        <button class="btn small" type="button" data-set-act="tk-run" ${busyTk ? "disabled" : ""}>${busyTk ? "执行中…" : "立即检查"}</button>
      </div>
    </div>`;
  })();

  const quotaAlertCard = (() => {
    if (SETTINGS.errQa && !SETTINGS.qa) return errorCard("配额预警", SETTINGS.errQa);
    if (!SETTINGS.qa) return loadingCard("配额预警", SET_ICONS.checkin);
    const cfg = SETTINGS.qa.config || { enabled: false, threshold: 20 };
    const platforms = SETTINGS.qa.platforms || { workbuddy: cfg };
    const mm = (SETTINGS.qa.minimax && SETTINGS.qa.minimax.config) || { enabled: false, threshold: 20 };
    const alerts = SETTINGS.qa.alerts || [];
    const list = alerts.slice(-8).reverse();
    const platformNames = {
      workbuddy: "WorkBuddy 国内版", workbuddy_ai: "WorkBuddy AI",
      codebuddy_cn: "WorkBuddy Code 国内版", codebuddy: "WorkBuddy Code 国际版",
    };
    const rows = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"].map((pid) => {
      const item = platforms[pid] || { enabled: false, threshold: 20 };
      const prefix = pid === "workbuddy" ? "set-qa" : `set-qa-${pid}`;
      return `<div class="set-row set-row-plain">
        <div class="set-row-txt"><b>${platformNames[pid]}</b><p>${pid === "workbuddy_ai" ? "仅当前账号触发，并推荐额度充足的账号" : "独立开关与阈值；保留剩余比例提醒增强"}</p></div>
        <div class="row-gap">
          <label class="switch" title="启用 ${platformNames[pid]} 配额预警"><input type="checkbox" id="${prefix}-enabled" data-qa-platform="${pid}" ${item.enabled ? "checked" : ""}><span></span></label>
          <div class="ck-unit"><input type="number" id="${prefix}-threshold" min="0" max="100" step="1" value="${esc(item.threshold ?? 20)}"><span>%</span></div>
          <button class="btn primary small" type="button" data-set-act="qa-save" data-platform="${pid}">保存</button>
        </div>
      </div>`;
    }).join("");
    const enabledCount = Object.keys(platformNames).filter((pid) => (platforms[pid] || {}).enabled).length;
    return `<div class="set-card">
      <div class="set-card-head">
        <div class="set-card-title"><span class="set-card-ico tone-amber">${SET_ICONS.checkin}</span><div><b>配额预警</b><p>四个 WorkBuddy 端独立配置（同一账号 10 分钟内不重复）。</p></div></div>
        <span class="ps-badge ${enabledCount ? "ok" : ""}">${enabledCount ? `已开启 ${enabledCount} 端` : "已关闭"}</span>
      </div>
      ${rows}
      <div class="set-sync-foot">
        <span class="set-sync-meta">${alerts.length ? `最近 ${alerts.length} 条提醒` : "暂无触发记录"}</span>
        <div class="row-gap">
          <button class="btn small" type="button" data-set-act="qa-run">立即检查</button>
          <button class="btn small" type="button" data-set-act="qa-clear">清空提醒</button>
        </div>
      </div>
      ${list.length ? `<div class="qa-list">${list.map((a) => `<div class="qa-row"><span>${esc(a.name || a.account_id || "")} · ${esc(a.message || "")}</span><span>${a.percent != null ? a.percent + "%" : ""}</span></div>`).join("")}</div>` : ""}
      <div class="set-card-head" style="margin-top:14px;padding-top:12px;border-top:1px solid var(--line)">
        <div class="set-card-title"><div><b>MiniMax Code 配额预警</b><p>独立开关与阈值：取所有积分包剩余比例的最低值，≤ 阈值即提醒。</p></div></div>
        <span class="ps-badge ${mm.enabled ? "ok" : ""}">${mm.enabled ? "已开启" : "已关闭"}</span>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>启用 MiniMax 配额预警</b><p>与 WorkBuddy 预警互不影响。</p></div>
        <label class="switch" title="启用 MiniMax Code 配额预警"><input type="checkbox" id="set-qa-mm-enabled" ${mm.enabled ? "checked" : ""}><span></span></label>
      </div>
      <div class="set-row set-row-plain">
        <div class="set-row-txt"><b>MiniMax 剩余比例阈值</b><p>0–100，低于或等于该百分比时提醒。</p></div>
        <div class="ck-unit"><input type="number" id="set-qa-mm-threshold" min="0" max="100" step="1" value="${esc(mm.threshold ?? 20)}"><span>%</span></div>
      </div>
      <div class="set-sync-foot">
        <span class="set-sync-meta">MiniMax Code 独立配置</span>
        <button class="btn primary small" type="button" data-set-act="qa-mm-save">保存 MiniMax 设置</button>
      </div>
    </div>`;
  })();

  el.innerHTML = `<div class="set-grid">${checkinCard}${refreshCard}${syncCard}${keeperCard}${quotaAlertCard}${uiCard}${updateCardHtml()}</div>`;
}

/* ---------------- 会话管理 ---------------- */
function fmtBytes(n) {
  if (n == null || isNaN(n)) return "—";
  n = Number(n);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
}
function sessRelTime(ms) {
  const t = Number(ms || 0);
  if (!t) return "—";
  const d = new Date(t > 1e12 ? t : t * 1000);
  const diff = Date.now() - d.getTime();
  if (diff < 0) return d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
  if (diff < 60 * 1000) return "刚刚";
  if (diff < 60 * 60 * 1000) return `${Math.floor(diff / 60000)} 分钟前`;
  if (diff < 24 * 60 * 60 * 1000) return `${Math.floor(diff / 3600000)} 小时前`;
  if (diff < 7 * 24 * 60 * 60 * 1000) return `${Math.floor(diff / 86400000)} 天前`;
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, "0")}`;
}
function sessShortTime(iso) {
  if (!iso) return "";
  return String(iso).slice(5, 16);
}
function sessPlatBadge(plat) {
  const meta = platformMetaOf(plat);
  const src = PLATFORM_ICON[plat];
  return `<span class="sess-plat-badge">${src ? `<img src="${src}" alt="" draggable="false">` : ""}${esc(meta.label)}</span>`;
}
function sessFiltered() {
  if (!SESS) return [];
  const q = SESS_SEARCH.trim().toLowerCase();
  return (SESS.items || []).filter((it) => {
    if (SESS_PLAT !== "all" && it.platform !== SESS_PLAT) return false;
    if (SESS_STATUS !== "all" && it.status !== SESS_STATUS) return false;
    if (q) {
      const hay = [it.title, it.cwd, it.user, it.user_name, it.user_id, it.id, it.platform_label, it.blank ? "空白会话 空白" : ""].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}
function sessGroupSorted(rows) {
  const arr = rows.slice();
  if (SESS_SORT === "oldest") arr.sort((a, b) => (a.updated_at || 0) - (b.updated_at || 0));
  else if (SESS_SORT === "title") arr.sort((a, b) => String(a.title || "").localeCompare(String(b.title || ""), "zh-Hans-CN", { numeric: true, sensitivity: "base" }) || (b.updated_at || 0) - (a.updated_at || 0));
  else if (SESS_SORT === "size") arr.sort((a, b) => (b.file_size || 0) - (a.file_size || 0) || (b.updated_at || 0) - (a.updated_at || 0));
  else arr.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
  return arr;
}
function renderSessionStats() {
  const st = (SESS && SESS.stats) || {};
  const el = $("#sess-stats");
  if (!el) return;
  el.innerHTML = `
    <div class="stat"><div class="ico accent">💬</div><div><div class="k">会话总数</div><div class="v">${st.total ?? 0}</div><div class="h">${st.with_file ?? 0} 条有本地消息文件</div></div></div>
    <div class="stat"><div class="ico warn">⚡</div><div><div class="k">进行中</div><div class="v">${st.active ?? 0}</div><div class="h">活跃 / 待继续</div></div></div>
    <div class="stat"><div class="ico ok">✅</div><div><div class="k">已完成</div><div class="v">${st.completed ?? 0}</div><div class="h">正常结束的会话</div></div></div>
    <div class="stat"><div class="ico gap">📁</div><div><div class="k">工作区</div><div class="v">${st.workspaces ?? 0}</div><div class="h">本地会话所在目录</div></div></div>`;
}
function renderSessionTabs() {
  const el = $("#sess-tabs");
  if (!el) return;
  const plats = (SESS && SESS.platforms) || [];
  const total = (SESS && SESS.stats && SESS.stats.total) || 0;
  el.innerHTML = `<button class="sess-tab ${SESS_PLAT === "all" ? "on" : ""}" type="button" role="tab" aria-selected="${SESS_PLAT === "all"}" data-sess-plat="all">全部 <b>${total}</b></button>` +
    plats.map((p) => `<button class="sess-tab ${SESS_PLAT === p.id ? "on" : ""}" type="button" role="tab" aria-selected="${SESS_PLAT === p.id}" data-sess-plat="${esc(p.id)}">${esc(p.label)} <b>${p.count}</b></button>`).join("");
}
function sessionRowHtml(it) {
  const meta = platformMetaOf(it.platform);
  const isCloud = String(it.transport || "").toLowerCase() === "cloud";
  const subBits = [it.id.slice(0, 8) + (it.id.length > 8 ? "…" : "")];
  if (it.model) subBits.push(esc(it.model));
  if (isCloud) subBits.push("云端会话");
  if (it.is_playground) subBits.push("体验会话");
  if (!it.has_file && !it.blank) subBits.push("旧版记录");
  const locs = (it.locations || []).filter((l) => l && l.instanceName);
  if (locs.length > 1) subBits.push(`来源 ${locs.map((l) => esc(l.instanceName)).join(" / ")}`);
  if ((it.warnings || []).length) subBits.push(`<span class="sess-warn-tag">${esc(it.warnings[0])}</span>`);
  return `<div class="sess-row ${it.blank ? "blank" : ""}" data-plat="${esc(it.platform)}" data-sid="${esc(it.id)}">
    <button class="sess-title-btn" type="button" data-act="sess-detail" data-plat="${esc(it.platform)}" data-id="${esc(it.id)}" title="${esc(it.title)}">
      <span class="sess-title-line"><span class="sess-title ${it.untitled ? "untitled" : ""}">${esc(it.title)}</span>${it.blank ? `<span class="sess-blank-tag">空白会话</span>` : ""}</span>
      <span class="sess-subline">${subBits.join('<span class="dot">·</span>')}</span>
    </button>
    <span class="sess-user" title="${esc(it.user_name && it.user_id ? it.user_name + " · " + it.user_id : (it.user_id || it.user_name || ""))}">${esc(it.user)}</span>
    <span class="sess-status ${esc(it.status)}" title="${esc(it.status_raw || it.status_label)}"><i></i>${esc(it.status_label)}</span>
    <span class="sess-time" title="${esc(it.updated_iso || "—")}">${esc(sessRelTime(it.updated_at))}<em>${esc(sessShortTime(it.updated_iso))}</em></span>
    <span class="sess-actions">
      <button class="sess-act" type="button" data-act="sess-open-dir" data-plat="${esc(it.platform)}" data-id="${esc(it.id)}" title="打开工作目录">${FOLDER_SVG}</button>
      <button class="sess-act" type="button" data-act="sess-open-file" data-plat="${esc(it.platform)}" data-id="${esc(it.id)}" ${it.has_file ? "" : "disabled"} title="${it.has_file ? "在 Finder 中显示会话文件" : "该会话没有本地消息文件（旧版记录）"}">${FILE_SVG}</button>
      <button class="sess-act" type="button" data-act="sess-copy-id" data-id="${esc(it.id)}" title="复制会话 ID">${COPY_SVG}</button>
      ${isCloud ? `<button class="sess-act del" type="button" disabled title="云端会话不支持本地删除，请在客户端内操作">${TRASH_SVG}</button>` : `<button class="sess-act del" type="button" data-act="sess-del" data-plat="${esc(it.platform)}" data-id="${esc(it.id)}" title="删除此会话">${TRASH_SVG}</button>`}
    </span>
  </div>`;
}
function renderSessionGroups() {
  const el = $("#sess-groups");
  if (!el) return;
  if (!SESS) return;
  const items = sessFiltered();
  const q = SESS_SEARCH.trim();
  const isFiltering = !!q || SESS_STATUS !== "all";
  const curPlat = SESS_PLAT && SESS_PLAT !== "all" ? SESS_PLAT : "";
  const bucket = (SESS.items || []).filter((it) => !curPlat || it.platform === curPlat);
  const bucketTotal = bucket.length;
  const bucketWs = new Set(bucket.map((it) => it.cwd || "")).size;
  const groups = new Map();
  for (const it of items) {
    const key = `${it.platform}|${it.cwd || ""}`;
    if (!groups.has(key)) groups.set(key, { key, platform: it.platform, cwd: it.cwd || "", rows: [] });
    groups.get(key).rows.push(it);
  }
  const glist = Array.from(groups.values());
  glist.sort((a, b) => {
    const ma = Math.max(...a.rows.map((r) => r.updated_at || 0));
    const mb = Math.max(...b.rows.map((r) => r.updated_at || 0));
    return mb - ma || a.cwd.localeCompare(b.cwd);
  });
  // 更新工具栏全部展开/收起状态
  const toggleBtn = $("#sess-toggle-all");
  if (toggleBtn) {
    toggleBtn.hidden = isFiltering;
    const allCollapsed = glist.length > 0 && glist.every((g) => SESS_COLLAPSED.has(g.key));
    toggleBtn.textContent = allCollapsed ? "展开全部" : "收起全部";
  }
  const sub = $("#sess-sub");
  if (sub) {
    sub.textContent = isFiltering
      ? `筛选出 ${items.length} 条 / 共 ${bucketTotal} 条`
      : `${bucketTotal} 条会话 · ${bucketWs} 个工作区`;
  }
  if (!items.length) {
    const hasAny = bucketTotal > 0;
    const platLabel = curPlat ? (FAMILY_TAB_LABEL[curPlat] || platformMetaOf(curPlat).label) : "该平台";
    el.innerHTML = `<div class="sess-empty">${hasAny ? "没有匹配当前筛选条件的会话" : `还没有读取到「${esc(platLabel)}」的本机会话记录`}</div>`;
    return;
  }
  el.innerHTML = glist.map((g) => {
    const meta = platformMetaOf(g.platform);
    const collapsed = !isFiltering && SESS_COLLAPSED.has(g.key);
    const rows = sessGroupSorted(g.rows);
    const cwdName = g.cwd ? (g.cwd.split(/[\\/]/).filter(Boolean).pop() || g.cwd) : "未知目录";
    const canRebind = ["workbuddy", "workbuddy_ai", "codebuddy_cn"].includes(g.platform) && g.cwd;
    const isCloud = (r) => String(r.transport || "").toLowerCase() === "cloud";
    const canDelWorkspace = !!g.cwd && g.rows.some((r) => !r.legacy && !isCloud(r));
    return `<div class="sess-ws ${collapsed ? "collapsed" : ""}" data-ws-key="${esc(g.key)}">
      <div class="sess-ws-head" data-act="sess-ws-toggle" data-ws-key="${esc(g.key)}">
        <span class="sess-ws-chev">${CHEV_SVG}</span>
        <span class="sess-ws-ico">${FOLDER_SVG}</span>
        <span class="sess-ws-main">
          <span class="sess-ws-name">${esc(cwdName)}</span>
          <span class="sess-ws-path" title="${esc(g.cwd)}">${esc(g.cwd || "—")}</span>
        </span>
        <span class="sess-ws-meta">
          ${sessPlatBadge(g.platform)}
          <span class="sess-ws-count">${g.rows.length} 个会话</span>
          ${canRebind ? `<button class="sess-rebind-btn" type="button" data-act="sess-rebind" data-plat="${esc(g.platform)}" data-cwd="${esc(g.cwd)}" title="更换工作区目录（${esc(meta.label)}）">${FOLDER_SVG}<span>更换目录</span></button>` : ""}
          ${canDelWorkspace ? `<button class="sess-rebind-btn sess-del-btn" type="button" data-act="sess-del-dir" data-plat="${esc(g.platform)}" data-cwd="${esc(g.cwd)}" title="删除此工作目录下的全部本地会话（${esc(meta.label)}）">${TRASH_SVG}<span>删除会话</span></button>` : ""}
        </span>
      </div>
      <div class="sess-rows">${rows.map(sessionRowHtml).join("")}</div>
    </div>`;
  }).join("");
}
function renderSessionSyncNote() {
  const el = $("#sess-sync-note");
  if (!el) return;
  const plat = SESS_PLAT && SESS_PLAT !== "all" ? SESS_PLAT : "";
  const by = (SESS && SESS.sync_by_platform) || {};
  let sy = plat ? by[plat] : null;
  if (!sy && SESS && plat === "workbuddy") sy = SESS.workbuddy_sync || null;
  if (!sy) { el.hidden = true; return; }
  el.hidden = false;
  const label = FAMILY_TAB_LABEL[plat] || platformMetaOf(plat).label;
  if (sy.error) {
    el.className = "sess-sync-note err";
    el.textContent = "会话同步失败";
    el.title = sy.error;
    return;
  }
  if (sy.enabled === false) {
    el.className = "sess-sync-note off";
    el.textContent = "会话同步已关闭";
    el.title = `可在「${label}」平台设置的「支持会话同步」中开启`;
    return;
  }
  if (sy.active === false) {
    el.className = "sess-sync-note on";
    el.textContent = `共享会话目录当前归属${sy.catalog_owner === "codebuddy_cn" ? "国内版" : "国际版"}`;
    el.title = "WorkBuddy Code 国内版与国际版共用会话目录，切号同步由当前活跃客户端执行";
    return;
  }
  const last = sy.last_sync || {};
  const moved = Number(last.moved_total || 0);
  el.className = "sess-sync-note on";
  el.textContent = moved > 0 ? `会话同步已开启 · 上次同步 ${moved} 项` : "会话同步已开启";
  el.title = `切换「${label}」账号时自动把本地会话同步到当前账号`;
}
function renderBlankCleanupButton() {
  const btn = $("#sess-del-blank");
  if (!btn) return;
  const n = ((SESS && SESS.items) || []).filter((it) => it.blank).length;
  const cnt = $("#sess-blank-count");
  if (cnt) cnt.textContent = String(n);
  btn.disabled = !n;
  btn.title = n ? `一键删除 ${n} 个空白会话及客户端自动创建的空目录` : "暂无空白会话";
}
function renderSessions() {
  if (!SESS) return;
  renderSessionSyncNote();
  renderBlankCleanupButton();
  renderSessionGroups();
}
async function loadSessions(force = false) {
  const el = $("#sess-groups");
  if (!force && SESS) { renderSessions(); return; }
  if (el) el.innerHTML = `<div class="sess-empty">正在读取本机会话…</div>`;
  const btn = $("#sess-refresh");
  if (btn) btn.disabled = true;
  try {
    SESS = await api("/api/sessions");
    SESS_PLAT = wbActiveMember();
    renderSessions();
  } catch (err) {
    if (el) el.innerHTML = `<div class="sess-empty">读取会话失败：${esc(err.message)}</div>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}
function openSessionsPage() {
  WB_PAGE_TAB = "sessions";
  ACTIVE_PLATFORM = "cbwb";
  if (VIEW !== "accounts") switchView("accounts");
  renderPlatformNav();
  renderAccounts();
  if (SESS) loadSessions(true);
}
function goWbAccountsTab() {
  WB_PAGE_TAB = "accounts";
  renderAccounts();
}
function findSession(plat, id) {
  return (SESS?.items || []).find((it) => it.platform === plat && it.id === id) || null;
}
function openSessionDetail(plat, id) {
  const it = findSession(plat, id);
  if (!it) { toast("未找到该会话", 2400); return; }
  SESS_DETAIL = it;
  const meta = platformMetaOf(plat);
  const logo = $("#sdet-logo");
  if (logo) {
    logo.className = "pn-mono";
    logo.style.setProperty("--pf", meta.color || "#64748b");
    const src = PLATFORM_ICON[plat];
    if (src) { logo.classList.add("has-img"); logo.innerHTML = `<img src="${src}" alt="" draggable="false">`; }
    else logo.textContent = meta.mono || "?";
  }
  $("#sdet-title").textContent = it.title;
  $("#sdet-sub").textContent = `${it.platform_label} · ${it.updated_iso || "—"}`;
  const kv = (k, v, cls = "") => `<div class="sdet-kv"><span class="k">${esc(k)}</span><span class="v ${cls}">${v}</span></div>`;
  const rows = [
    kv("会话 ID", esc(it.id), "mono"),
    kv("所属平台", esc(it.platform_label)),
    kv("账号用户", esc(it.user_name || it.user) + (it.user_name && it.user_id ? `<br><span style="color:var(--muted);font-size:11px">${esc(it.user_id)}</span>` : "")),
    kv("工作目录", esc(it.cwd || "—"), "mono"),
    kv("状态", esc(it.status_label)),
    it.model ? kv("模型", esc(it.model), "mono") : "",
    kv("创建时间", esc(it.created_iso || "—")),
    kv("更新时间", esc(it.updated_iso || "—")),
    kv("会话文件", it.has_file ? esc(it.file_path || "") + `<br><span style="color:var(--muted);font-size:11px">${fmtBytes(it.file_size)}</span>` : "无本地消息文件（旧版记录）", "mono"),
    it.context_used != null ? kv("上下文用量", `${fmtNum(it.context_used)} / ${fmtNum(it.context_size)}`) : "",
    it.credit_used != null ? kv("已用积分", fmtC(it.credit_used)) : "",
    kv("会话类型", it.blank ? "空白会话（无聊天内容，可一键清理）" : (it.is_playground ? "体验会话" : "普通会话")),
    ((it.locations || []).length > 1 || (it.locations || []).some((l) => l.instanceName))
      ? kv("来源实例", (it.locations || []).map((l) => esc(l.instanceName || l.instanceId || "—")).join(" · "))
      : "",
    (it.warnings || []).length ? kv("警告", (it.warnings || []).map((w) => esc(w)).join("<br>")) : "",
  ].filter(Boolean).join("");
  $("#sdet-body").innerHTML = rows;
  const fileBtn = $("#sdet-file");
  if (fileBtn) { fileBtn.disabled = !it.has_file; fileBtn.title = it.has_file ? "" : "该会话没有本地消息文件（旧版记录）"; }
  $("#modal-session-detail").hidden = false;
}
function closeSessionDetail() {
  $("#modal-session-detail").hidden = true;
  SESS_DETAIL = null;
}
async function sessionOpenTarget(plat, id, what, btn) {
  if (btn) btn.disabled = true;
  try {
    await api("/api/sessions/open", { platform: plat, id, what });
  } catch (err) {
    toast(err.message || "打开失败", 3200);
  } finally {
    if (btn && what === "dir") btn.disabled = false;
    if (btn && what === "file") {
      const it = findSession(plat, id);
      btn.disabled = !(it && it.has_file);
    }
  }
}
function openBlankDelete() {
  const rows = ((SESS && SESS.items) || []).filter((it) => it.blank);
  if (!rows.length) { toast("当前没有空白会话", 2400); return; }
  const by = {};
  rows.forEach((it) => { const k = it.platform_label || it.platform; by[k] = (by[k] || 0) + 1; });
  const dirs = rows.filter((it) => it.blank_dir).map((it) => it.cwd).filter(Boolean);
  SESS_DELETE = { mode: "blank", count: rows.length };
  $("#sdel-title").textContent = "一键清理空白会话";
  $("#sdel-desc").textContent = "删除所有没有聊天内容的空白会话，并清理客户端自动创建的空目录";
  $("#sdel-info").innerHTML = `
    <div class="ri-row"><span class="k">待清理会话</span><span class="v danger-txt">${rows.length} 个空白会话</span></div>
    <div class="ri-row"><span class="k">平台分布</span><span class="v">${esc(Object.entries(by).map(([k, v]) => `${k} ${v}`).join("、"))}</span></div>
    <div class="ri-row"><span class="k">自动空目录</span><span class="v">${dirs.length ? `${dirs.length} 个<div class="sdel-dirs">${dirs.slice(0, 4).map((p) => `<div class="mono">${esc(p)}</div>`).join("")}${dirs.length > 4 ? `<div>…等 ${dirs.length} 个</div>` : ""}</div>` : "无（仅删除会话记录）"}</span></div>`;
  $("#sdel-confirm").textContent = `确认清理 ${rows.length} 个空白会话`;
  $("#sdel-note").textContent = "将删除这些空白会话的本地记录与空消息文件，并移除客户端自动创建的空目录；含项目源码的真实工作目录不会删除。删除前会自动备份数据库，请先退出对应客户端再确认。";
  const err = $("#sdel-err");
  if (err) { err.hidden = true; err.textContent = ""; }
  const btn = $("#sdel-confirm");
  if (btn) btn.disabled = false;
  $("#modal-session-delete").hidden = false;
}
function openSessionDelete(opts) {
  const o = opts || {};
  const plat = o.platform || "";
  const meta = platformMetaOf(plat);
  if (o.mode === "workspace") {
    const rows = (SESS?.items || []).filter((it) => it.platform === plat && (it.cwd || "") === (o.cwd || ""));
    if (!rows.length) { toast("此目录下已没有可删除的会话", 2800); return; }
    const cwdName = o.cwd ? (o.cwd.split(/[\\/]/).filter(Boolean).pop() || o.cwd) : "未知目录";
    SESS_DELETE = { mode: "workspace", platform: plat, cwd: o.cwd || "", count: rows.length, title: cwdName };
    $("#sdel-title").textContent = "删除整个目录的会话";
    $("#sdel-desc").textContent = "即将删除该工作目录下的全部本地会话记录与消息文件";
    $("#sdel-info").innerHTML = `
      <div class="ri-row"><span class="k">所属平台</span><span class="v">${sessPlatBadge(plat)}</span></div>
      <div class="ri-row"><span class="k">工作目录</span><span class="v mono">${esc(o.cwd || "未知目录（未关联本地路径）")}</span></div>
      <div class="ri-row"><span class="k">待删除会话</span><span class="v danger-txt">${rows.length} 个本地会话</span></div>`;
    $("#sdel-confirm").textContent = `确认删除 ${rows.length} 个会话`;
    $("#sdel-note").textContent = "只会删除这组会话的本地记录与消息文件，不会删除工作目录里的项目源码。删除前会自动备份数据库，并把消息文件移入备份区；请先退出对应客户端再确认。";
  } else {
    const it = findSession(plat, o.id || "");
    if (!it) { toast("未找到该会话", 2400); return; }
    SESS_DELETE = { mode: "single", platform: plat, id: it.id, cwd: it.cwd || "", count: 1, title: it.title };
    $("#sdel-title").textContent = "删除会话";
    $("#sdel-desc").textContent = "此操作会从本地客户端数据中移除该会话";
    $("#sdel-info").innerHTML = `
      <div class="ri-row"><span class="k">所属平台</span><span class="v">${sessPlatBadge(plat)}</span></div>
      <div class="ri-row"><span class="k">会话标题</span><span class="v">${esc(it.title)}</span></div>
      <div class="ri-row"><span class="k">会话 ID</span><span class="v mono">${esc(it.id)}</span></div>
      <div class="ri-row"><span class="k">工作目录</span><span class="v mono">${esc(it.cwd || "—")}</span></div>`;
    $("#sdel-confirm").textContent = "确认删除";
    $("#sdel-note").textContent = "删除前会自动备份会话数据库，并把该会话的消息文件移入备份区（可恢复）；不会删除你的工作目录源码。请先退出对应的客户端再确认删除。";
  }
  const err = $("#sdel-err");
  if (err) { err.hidden = true; err.textContent = ""; }
  const btn = $("#sdel-confirm");
  if (btn) btn.disabled = false;
  $("#modal-session-delete").hidden = false;
}
function closeSessionDelete() {
  $("#modal-session-delete").hidden = true;
  SESS_DELETE = null;
}
async function confirmSessionDelete() {
  if (!SESS_DELETE) return;
  const target = SESS_DELETE;
  const btn = $("#sdel-confirm");
  const err = $("#sdel-err");
  const showErr = (m) => { if (err) { err.textContent = m; err.hidden = false; } };
  if (btn) { btn.disabled = true; btn.textContent = "删除中…"; }
  if (err) err.hidden = true;
  try {
    const r = target.mode === "blank"
      ? await api("/api/sessions/delete-blank", {})
      : target.mode === "workspace"
        ? await api("/api/sessions/delete-workspace", { platform: target.platform, cwd: target.cwd })
        : await api("/api/sessions/delete", { platform: target.platform, id: target.id });
    const n = Number(r.deleted ?? target.count ?? 0);
    const folders = target.mode === "blank" ? (r.folders_removed || []).length : 0;
    const moved = Number(r.files_moved || 0) + Number(r.dirs_moved || 0);
    const warn = (r.warnings || []).length + ((r.folders_skipped || []).length ? 1 : 0);
    closeSessionDelete();
    if (SESS_DETAIL && (target.mode === "blank" ? SESS_DETAIL.blank : (SESS_DETAIL.platform === target.platform && (target.mode === "workspace" ? (SESS_DETAIL.cwd || "") === target.cwd : SESS_DETAIL.id === target.id)))) {
      closeSessionDetail();
    }
    toast(target.mode === "blank"
      ? `已清理 ${n} 个空白会话${folders ? `，移除 ${folders} 个空目录` : ""}${warn ? "（部分非空目录已保留）" : ""}`
      : `已删除 ${n} 个会话${moved ? `，归档 ${moved} 个消息文件` : ""}${warn ? "（部分消息文件归档失败）" : ""}`, warn ? 4600 : 3200);
    SESS = null;
    await loadSessions(true);
  } catch (e) {
    showErr(e.message || "删除失败");
    if (btn) { btn.disabled = false; btn.textContent = target.mode === "blank" ? `确认清理 ${target.count} 个空白会话` : (target.mode === "workspace" ? `确认删除 ${target.count || "全部"} 个会话` : "确认删除"); }
  }
}
function openSessionRebind(plat, cwd) {
  const it = (SESS?.items || []).find((x) => x.platform === plat && x.cwd === cwd);
  SESS_REBIND = { platform: plat, cwd };
  const meta = platformMetaOf(plat);
  const cnt = (SESS?.items || []).filter((x) => x.platform === plat && x.cwd === cwd).length;
  $("#rebind-info").innerHTML = `
    <div class="ri-row"><span class="k">所属平台</span><span class="v">${sessPlatBadge(plat)}</span></div>
    <div class="ri-row"><span class="k">原工作目录</span><span class="v mono">${esc(cwd)}</span></div>
    <div class="ri-row"><span class="k">待重绑会话</span><span class="v">${cnt} 个本地会话</span></div>`;
  const inp = $("#rebind-new");
  if (inp) inp.value = "";
  $("#rebind-err").hidden = true;
  $("#rebind-err").textContent = "";
  const btn = $("#rebind-confirm");
  if (btn) { btn.disabled = false; btn.textContent = "确认更换"; }
  $("#modal-session-rebind").hidden = false;
  setTimeout(() => { if (inp) inp.focus(); }, 60);
}
function closeSessionRebind() {
  $("#modal-session-rebind").hidden = true;
  SESS_REBIND = null;
}
async function confirmSessionRebind() {
  if (!SESS_REBIND) return;
  const inp = $("#rebind-new");
  const newDir = (inp?.value || "").trim();
  const err = $("#rebind-err");
  const showErr = (m) => { err.textContent = m; err.hidden = false; };
  if (!newDir) { showErr("请填写或选择新的工作目录"); if (inp) inp.focus(); return; }
  const btn = $("#rebind-confirm");
  btn.disabled = true; btn.textContent = "更换中…";
  err.hidden = true;
  try {
    const r = await api("/api/sessions/rebind", { platform: SESS_REBIND.platform, old_dir: SESS_REBIND.cwd, new_dir: newDir });
    closeSessionRebind();
    toast(`已重绑 ${r.rebound ?? 0} 个本地会话`, 2800);
    await loadSessions(true);
  } catch (e) {
    showErr(e.message || "更换失败");
    if (btn) { btn.disabled = false; btn.textContent = "确认更换"; }
  }
}
async function pickRebindFolder() {
  if (!SESS_REBIND) return;
  const btn = $("#rebind-pick");
  if (btn) btn.disabled = true;
  try {
    const q = new URLSearchParams({ prompt: "选择新的工作区目录", default: SESS_REBIND.cwd || "" });
    const r = await api(`/api/sessions/pick-folder?${q.toString()}`);
    if (r.ok && r.path) {
      const inp = $("#rebind-new");
      if (inp) inp.value = r.path;
      $("#rebind-err").hidden = true;
    }
  } catch (e) {
    const err = $("#rebind-err");
    if (err) { err.textContent = e.message || "选择目录失败"; err.hidden = false; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ---------------- 账号互转 ---------------- */
function openAccountSync(source) {
  const src = ["workbuddy", "codebuddy_cn"].includes(source) ? source : "workbuddy";
  ACCOUNT_SYNC = { source: src, preview: null, loading: true, syncing: false };
  $("#sync-err").hidden = true;
  $("#sync-err").textContent = "";
  const btn = $("#sync-confirm");
  btn.disabled = true; btn.textContent = "确认同步";
  $("#modal-account-sync").hidden = false;
  renderAccountSync();
  loadAccountSyncPreview(src);
}
function closeAccountSync() {
  if (ACCOUNT_SYNC?.syncing) return;
  $("#modal-account-sync").hidden = true;
  ACCOUNT_SYNC = null;
}
async function loadAccountSyncPreview(source) {
  if (!ACCOUNT_SYNC) return;
  ACCOUNT_SYNC.source = source;
  ACCOUNT_SYNC.loading = true;
  ACCOUNT_SYNC.preview = null;
  renderAccountSync();
  try {
    const p = await api(`/api/account-sync/preview?source=${encodeURIComponent(source)}`);
    if (!ACCOUNT_SYNC || ACCOUNT_SYNC.source !== source) return;
    ACCOUNT_SYNC.preview = p;
    ACCOUNT_SYNC.loading = false;
    renderAccountSync();
  } catch (e) {
    if (!ACCOUNT_SYNC) return;
    ACCOUNT_SYNC.loading = false;
    $("#sync-err").textContent = e.message || "读取账号信息失败";
    $("#sync-err").hidden = false;
    renderAccountSync();
  }
}
function renderAccountSync() {
  if (!ACCOUNT_SYNC) return;
  const st = ACCOUNT_SYNC;
  const p = st.preview;
  const dirs = [
    { src: "workbuddy", label: "WorkBuddy → WorkBuddy Code", title: "WorkBuddy 国内版 → WorkBuddy Code 国内版" },
    { src: "codebuddy_cn", label: "WorkBuddy Code → WorkBuddy", title: "WorkBuddy Code 国内版 → WorkBuddy 国内版" },
  ];
  const dirEl = $("#sync-dirs");
  if (dirEl) dirEl.innerHTML = dirs.map((d) => `<button class="sync-dir-tab ${st.source === d.src ? "on" : ""}" type="button" role="tab" aria-selected="${st.source === d.src}" data-sync-src="${d.src}" title="${esc(d.title)}">${esc(d.label)}</button>`).join("");
  const srcPlat = st.source;
  const dstPlat = srcPlat === "workbuddy" ? "codebuddy_cn" : "workbuddy";
  const sm = platformMetaOf(srcPlat), dm = platformMetaOf(dstPlat);
  const dirBox = $("#sync-dir");
  if (dirBox) {
    const sCnt = p ? p.source_count : "…";
    const tCnt = p ? p.target_count : "…";
    dirBox.innerHTML = `
      <div class="sync-side">${logoHtml(srcPlat, sm.mono, sm.color, "pn-mono")}<div class="sync-side-txt"><b>${esc(sm.label)}</b><span>来源 · <b>${sCnt}</b> 个账号</span></div></div>
      <span class="sync-arrow"><svg viewBox="0 0 24 24"><path d="M5 12h14M14 7l5 5-5 5"/></svg></span>
      <div class="sync-side">${logoHtml(dstPlat, dm.mono, dm.color, "pn-mono")}<div class="sync-side-txt"><b>${esc(dm.label)}</b><span>目标 · <b>${tCnt}</b> 个账号</span></div></div>`;
  }
  const prev = $("#sync-preview");
  const noop = !!p && p.ok && p.source_count > 0 && !p.add && !p.update;
  if (prev) {
    if (st.loading) {
      prev.innerHTML = `<div class="sync-preview-empty">正在统计可同步的账号…</div>`;
    } else if (!p || !p.ok) {
      prev.innerHTML = `<div class="sync-preview-empty">${esc(p?.error || "暂无账号信息")}</div>`;
    } else if (!p.source_count) {
      prev.innerHTML = `<div class="sync-preview-empty">${esc(p.source_label)} 暂无可同步的账号</div>`;
    } else {
      const items = (p.items || []).map((it) => `<span class="sync-item ${it.skipped ? "update" : (it.exists ? "update" : "add")}" title="${esc(it.uid)}"><span>${esc(it.name)}</span><i>${it.skipped ? "保留" : (it.exists ? "更新" : "新增")}</i></span>`).join("");
      prev.innerHTML = `<div class="sync-stat-row">
          <span class="sync-stat-chip add">新增 <b>${p.add}</b></span>
          <span class="sync-stat-chip update">更新 <b>${p.update}</b></span>
          ${p.skipped ? `<span class="sync-stat-chip">跳过 <b>${p.skipped}</b></span>` : ""}
          <span class="sync-stat-chip">共 <b>${p.source_count}</b> 个来源账号</span>
        </div>${noop ? `<div class="sync-preview-empty sync-noop-note">当前来源账号均为 ${esc(p.target_label || "目标平台")} 的互转副本，无需重复同步</div>` : ""}<div class="sync-items">${items}</div>`;
    }
  }
  const btn = $("#sync-confirm");
  if (btn) {
    btn.disabled = st.loading || st.syncing || !p || !p.ok || !p.source_count || noop;
    btn.textContent = st.syncing ? "同步中…" : (noop ? "无需同步" : "确认同步");
  }
}
async function confirmAccountSync() {
  if (!ACCOUNT_SYNC || ACCOUNT_SYNC.loading || ACCOUNT_SYNC.syncing) return;
  const p = ACCOUNT_SYNC.preview;
  if (p && p.ok && p.source_count > 0 && !p.add && !p.update) return;
  const st = ACCOUNT_SYNC;
  const err = $("#sync-err");
  err.hidden = true;
  st.syncing = true;
  renderAccountSync();
  try {
    const r = await api("/api/account-sync", { source: st.source, with_quota: document.querySelector("#sync-with-quota")?.checked !== false });
    ACCOUNT_SYNC.syncing = false;
    closeAccountSync();
    let msg = r.message || "同步完成";
    if (r.failed) msg += `（失败 ${r.failed} 个）`;
    toast(msg, 3200);
    await loadAll();
  } catch (e) {
    st.syncing = false;
    renderAccountSync();
    err.textContent = e.message || "同步失败";
    err.hidden = false;
  }
}

/* ---------------- 数据加载 ---------------- */
async function loadAll() {
  OV = await api("/api/overview");
  renderDash();
  const [acc, tasks, appList] = await Promise.all([api("/api/accounts"), api("/api/tasks"), api("/api/apps").catch(() => null)]);
  ACC = acc; TASKS = tasks; if (appList) APPS = appList.apps;
  renderAccounts(); renderTasks(); loadSettings(); renderPlatformNav();
}

// 从浏览器领取页/官方页面切回 TokenDeck 时自动刷新（节流，弹窗打开时不打断）
let FOCUS_REFRESH_AT = Date.now();
async function refreshOnFocus() {
  if (document.visibilityState === "hidden") return;
  if (document.querySelector(".modal-mask:not([hidden])")) return;
  const now = Date.now();
  if (now - FOCUS_REFRESH_AT < 4000) return;
  FOCUS_REFRESH_AT = now;
  try { await reloadAllData(); } catch (_) {}
}
window.addEventListener("focus", () => { refreshOnFocus(); });
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") refreshOnFocus(); });

function switchView(v) {
  if (v === "quota" || v === "tasks") v = "accounts";
  VIEW = v;
  if (location.hash !== `#${v}`) history.replaceState(null, "", `#${v}`);
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.view === v));
  document.querySelectorAll(".view").forEach((s) => { s.hidden = s.id !== `view-${v}`; });
  if (v === "accounts") { if (ACC) renderAccounts(); api("/api/accounts").then((r) => { ACC = r; renderAccounts(); renderPlatformNav(); }); }
  if (v === "settings") { loadSettings(true); if (!UPDATE_STATE.loaded) loadUpdateInfo(false); }
}

/* ---------------- 添加账号弹窗 ---------------- */
function setAddIcon(pid, meta) {
  const el = $("#add-ico");
  if (!el) return;
  el.style.setProperty("--pf", meta.color);
  const src = PLATFORM_ICON[pid];
  if (src) { el.classList.add("has-img"); el.innerHTML = `<img src="${src}" alt="" draggable="false">`; }
  else { el.classList.remove("has-img"); el.textContent = meta.mono || "＋"; }
}

function clearLoginTimer() {
  if (LOGIN.timer) { clearInterval(LOGIN.timer); LOGIN.timer = null; }
  if (LOGIN.closeTimer) { clearTimeout(LOGIN.closeTimer); LOGIN.closeTimer = null; }
}

function resetLoginState() {
  LOGIN.id = null; LOGIN.url = null; LOGIN.pid = null; LOGIN.baseline = null;
  LOGIN.startedAt = 0; LOGIN.checking = false; LOGIN.appPath = ""; LOGIN.appUrl = "";
  LOGIN.oauth = false; LOGIN.mode = "add"; LOGIN.reauth = null;
  LOGIN.provider = null; LOGIN.userCode = ""; LOGIN.timerMs = 0; LOGIN.pollBusy = false;
  LOGIN.closeTimer = null;
  // 每次打开/关闭登录弹窗递增会话代次，防止旧的自动关闭/轮询回调作用到新弹窗
  LOGIN.gen = (LOGIN.gen || 0) + 1;
}

function scheduleCloseLogin(delay) {
  const gen = LOGIN.gen;
  if (LOGIN.closeTimer) { clearTimeout(LOGIN.closeTimer); LOGIN.closeTimer = null; }
  LOGIN.closeTimer = setTimeout(() => {
    LOGIN.closeTimer = null;
    if (LOGIN.gen !== gen) return;
    if (!$("#modal-login").hidden) closeLogin();
  }, delay);
}

function setLoginCodeVisible(show, code) {
  const box = $("#mm-code-box");
  if (box) box.hidden = !show;
  const el = $("#mm-user-code");
  if (el) el.textContent = code || "—";
}

function isOAuthPlatform(pid) {
  return OAUTH_PLATFORMS.includes(pid);
}

function failLogin(msg) {
  clearLoginTimer();
  const wasReauth = LOGIN.mode === "reauth";
  const loginPid = LOGIN.pid || (LOGIN.reauth && LOGIN.reauth.pid) || (ADD_MODAL ? ADD_MODAL.pid : "");
  const isMm = loginPid === "minimaxcode";
  LOGIN.id = null; LOGIN.url = null; LOGIN.pid = null; LOGIN.baseline = null;
  LOGIN.checking = false; LOGIN.oauth = false; LOGIN.provider = null; LOGIN.userCode = "";
  setLoginCodeVisible(false, "");
  $("#login-err").textContent = msg || "登录失败，请重试";
  $("#login-err").hidden = false;
  $("#login-steps").hidden = true;
  $("#login-done").hidden = true;
  $("#login-desc").hidden = false;
  const mr = $("#mm-region-row");
  if (mr) mr.hidden = wasReauth || !isMm;
  if (wasReauth) {
    $("#add-callout").hidden = true;
    $("#add-methods").hidden = true;
    $("#reauth-panel").hidden = false;
    const rb = $("#btn-reauth-start");
    if (rb) { rb.hidden = false; rb.disabled = false; rb.textContent = isMm ? "获取授权码并授权" : (loginPid === "xiaohuanxiong" ? "打开授权页面" : "重新授权"); }
  } else {
    $("#add-callout").hidden = false;
    $("#reauth-panel").hidden = true;
    $("#add-methods").hidden = false;
    const btn = $("#btn-start-login");
    if (btn) { btn.hidden = false; btn.disabled = false; }
    $("#add-local-import").disabled = false;
    $("#add-json-import").disabled = false;
  }
}

function openLogin(pid) {
  const rawPid = pid || (ACTIVE_PLATFORM && ACTIVE_PLATFORM !== "all" ? ACTIVE_PLATFORM : "trae_cn");
  const pfMeta = platformMetaOf(rawPid);
  const addPid = pfMeta.ready ? rawPid : "trae_cn";
  clearLoginTimer();
  resetLoginState();
  ADD_MODAL = { pid: addPid };
  LOGIN.mode = "add";
  const meta = platformMetaOf(addPid);
  const label = meta.label;
  const isTrae = isTraePlatform(addPid);
  const isOAuth = isOAuthPlatform(addPid);
  const appName = appDisplayName(addPid) || label;
  $("#modal-login").hidden = false;
  setAddIcon(addPid, meta);
  $("#add-title").textContent = `添加「${label}」账号`;
  $("#login-err").hidden = true;
  $("#login-url").textContent = "";
  $("#add-callout").hidden = false;
  $("#reauth-panel").hidden = true;
  $("#add-methods").hidden = false;
  $("#login-steps").hidden = true;
  $("#login-done").hidden = true;
  $("#login-done").textContent = "✓ 已添加，正在刷新列表…";
  const _cbRow = $("#trae-callback-row"); if (_cbRow) { _cbRow.hidden = true; const _cbInp = $("#trae-callback-url"); if (_cbInp) _cbInp.value = ""; }
  $("#login-desc").hidden = false;
  $("#btn-start-login").hidden = false;
  $("#btn-start-login").disabled = false;
  $("#add-local-import").disabled = false;
  $("#add-json-import").disabled = false;
  $("#btn-copy-url").hidden = false;
  $("#btn-reopen").hidden = false;
  $("#btn-wait-sync").hidden = true;
  setLoginCodeVisible(false, "");
  const isMm = addPid === "minimaxcode";
  const mmRegionRow = $("#mm-region-row");
  if (mmRegionRow) mmRegionRow.hidden = !isMm;
  if (isMm && $("#mm-region")) $("#mm-region").value = "cn";
  const supportsLocal = LOCAL_IMPORT_PLATFORMS.includes(addPid);
  const supportsCockpit = COCKPIT_IMPORT_PLATFORMS.includes(addPid);
  const supportsLogin = isTrae || isOAuth || isMm || addPid === "xiaohuanxiong";
  if ($("#add-m-login")) $("#add-m-login").hidden = !supportsLogin;
  if ($("#add-m-local")) $("#add-m-local").hidden = !supportsLocal;
  if ($("#add-m-cockpit")) $("#add-m-cockpit").hidden = !supportsCockpit;
  const supportsToken = TOKEN_PLATFORMS.includes(addPid);
  if ($("#add-m-token")) $("#add-m-token").hidden = !supportsToken;
  if ($("#add-token-panel")) $("#add-token-panel").hidden = true;
  if ($("#add-token-input")) $("#add-token-input").value = "";
  if ($("#add-token-err")) $("#add-token-err").hidden = true;
  if ($("#add-cockpit-import")) $("#add-cockpit-import").disabled = false;
  if (addPid === "doubao") {
    $("#login-desc").textContent = "读取本机豆包电脑版当前登录的账号，选择后导入；也可通过 JSON / Cookie 导入。";
    $("#add-callout-title").textContent = `${label}账号接入`;
    $("#add-callout-text").textContent = "支持读取本机豆包电脑版登录态导入，或通过 JSON 导入 Cookie（sessionid 等）；同一账号按 UID / Cookie 指纹去重。";
    $("#add-m-local-desc").textContent = "读取本机豆包电脑版（Doubao.app）已登录账号的 Cookie（只读），选择后导入到本工具账号库";
    $("#add-m-json-desc").textContent = "输入或上传豆包 Cookie JSON，也支持直接粘贴 Cookie 字符串";
  } else if (!supportsLogin) {
    $("#login-desc").textContent = "使用 Cockpit 导入或 JSON 导入添加账号。";
    $("#add-callout-title").textContent = `${label}账号接入`;
    $("#add-callout-text").textContent = "支持从 Cockpit 导入或 JSON 导入；同一账号按 UID 去重，不会重复建卡。";
    if ($("#add-m-cockpit-desc")) $("#add-m-cockpit-desc").textContent = `读取 Cockpit 中保存的 ${label} 账号，选择后导入到本工具账号库`;
    $("#add-m-json-desc").textContent = "输入或上传之前从 TokenDeck 导出的账号 JSON";
  } else if (isTrae) {
    $("#login-desc").textContent = "登录成功后会自动回调，账号即添加完成。";
    $("#add-callout-title").textContent = "TRAE 国内版账号接入";
    $("#add-callout-text").textContent = "支持账号登录、从本机导入、从 Cockpit 导入或 JSON 导入；同一账号按 UID 去重，不会重复建卡。";
    $("#add-m-login-desc").textContent = "打开 TRAE 登录页，用扫码或手机号完成授权，成功后自动添加";
    $("#add-m-local-desc").textContent = "读取本机 TRAE CN 客户端当前登录的 TRAE 账号，按 UID 去重后选择导入";
    if ($("#add-m-cockpit-desc")) $("#add-m-cockpit-desc").textContent = "读取 Cockpit 中已登录的 TRAE 账号，选择后导入到本工具账号库";
    $("#add-m-json-desc").textContent = "输入或上传之前从 TokenDeck 导出的账号 JSON";
  } else if (isMm) {
    $("#login-desc").textContent = "在浏览器中打开 MiniMax 官方授权页，输入授权码完成登录，成功后自动添加账号并刷新额度。";
    $("#add-callout-title").textContent = "MiniMax Code账号接入";
    $("#add-callout-text").textContent = "支持官方授权登录、从本机导入、从 Cockpit 导入或 JSON 导入；同一账号按 UID 去重，不会重复建卡。";
    $("#add-m-login-desc").textContent = "打开 MiniMax 官方授权页，输入授权码完成登录后自动添加";
    $("#add-m-local-desc").textContent = "读取本机 MiniMax Code 客户端当前登录的账号，按 UID 去重后选择导入";
    if ($("#add-m-cockpit-desc")) $("#add-m-cockpit-desc").textContent = "读取 Cockpit 中保存的 MiniMax Code 账号，选择后导入到本工具账号库";
    $("#add-m-json-desc").textContent = "输入或上传之前从 TokenDeck 导出的账号 JSON";
  } else if (isOAuth) {
    $("#login-desc").textContent = "在浏览器中完成官方账号授权，成功后自动添加账号并刷新额度。";
    $("#add-callout-title").textContent = `${label}账号接入`;
    $("#add-callout-text").textContent = "支持读取本机客户端登录、官方授权登录、从 Cockpit 导入或 JSON 导入；同一账号按 UID 去重。";
    $("#add-m-login-desc").textContent = "打开官方授权页面，用账号登录后自动添加";
    $("#add-m-local-desc").textContent = `读取官方客户端当前登录的 ${label}账号，按 UID 去重后选择导入`;
    if ($("#add-m-cockpit-desc")) $("#add-m-cockpit-desc").textContent = "读取 Cockpit 中保存的账号，选择后导入到本工具账号库";
    $("#add-m-json-desc").textContent = "输入或上传之前从 TokenDeck 导出的账号 JSON";
  } else if (addPid === "xiaohuanxiong") {
    $("#login-desc").textContent = "读取本机商汤小浣熊桌面端当前登录的账号，选择后导入。";
    $("#add-callout-title").textContent = `${label}账号接入`;
    $("#add-callout-text").textContent = "支持读取本机商汤小浣熊客户端登录态导入，或通过 JSON 导入 access_token / xhx_token。";
    $("#add-m-login-desc").textContent = "打开商汤小浣熊官方授权页，登录后自动回调并添加账号";
    $("#add-m-local-desc").textContent = "读取本机商汤小浣熊客户端当前登录的账号，选择后导入到本工具账号库";
    $("#add-m-json-desc").textContent = "输入或上传账号 JSON（含 access_token / xhx_token）";
  } else {
    $("#login-desc").textContent = `在「${appName}」中完成登录后会自动检测并添加账号。`;
    $("#add-callout-title").textContent = `${label}账号接入`;
    $("#add-callout-text").textContent = "支持客户端登录检测、从 Cockpit 导入或 JSON 导入；同一账号按 UID 去重。";
    $("#add-m-login-desc").textContent = `打开「${appName}」客户端，用账号登录后会自动检测并添加`;
    if ($("#add-m-cockpit-desc")) $("#add-m-cockpit-desc").textContent = `读取 Cockpit 中保存的 ${label}账号，选择后导入到本工具账号库`;
    $("#add-m-json-desc").textContent = "输入或上传之前从 TokenDeck 导出的账号 JSON";
  }
}

function isReauthPlatform(pid) {
  return OAUTH_PLATFORMS.includes(pid) || pid === "minimaxcode" || pid === "xiaohuanxiong";
}

function openReauth(pid, accId, name) {
  if (!isReauthPlatform(pid)) { toast("该平台暂不支持官方重新授权", 3000); return; }
  if (!$("#modal-checkin").hidden) closeCheckinModal();
  if (!$("#modal-chistory").hidden) closeAccountCheckinModal();
  clearLoginTimer();
  resetLoginState();
  LOGIN.mode = "reauth";
  const mmRegionRowR = $("#mm-region-row");
  if (mmRegionRowR) mmRegionRowR.hidden = true;
  LOGIN.reauth = { pid, acc: accId || "", name: name || "" };
  const meta = platformMetaOf(pid);
  const label = meta.label;
  const isMm = pid === "minimaxcode";
  const isXhx = pid === "xiaohuanxiong";
  $("#modal-login").hidden = false;
  setAddIcon(pid, meta);
  $("#add-title").textContent = `重新授权「${name || label}」`;
  $("#login-desc").textContent = isMm
    ? "通过 MiniMax 官方授权码重新登录，成功后会自动更新该账号并刷新额度。"
    : isXhx
      ? "通过商汤小浣熊官方授权页重新登录，成功后会自动更新该账号并刷新额度。"
        : "完成官方授权后会自动恢复该账号并刷新额度。";
  $("#login-desc").hidden = false;
  $("#login-err").hidden = true;
  $("#login-url").textContent = "";
  setLoginCodeVisible(false, "");
  $("#add-callout").hidden = true;
  $("#add-methods").hidden = true;
  $("#login-steps").hidden = true;
  $("#login-done").hidden = true;
  $("#login-done").textContent = "✓ 授权成功，账号已恢复";
  $("#reauth-panel").hidden = false;
  $("#reauth-acc-name").textContent = name || label;
  $("#reauth-acc-meta").textContent = isMm ? `${label} · 登录已过期` : `${label} · 登录失效`;
  const tip = $("#reauth-tip"), note = $("#reauth-note");
  if (tip) tip.textContent = isMm
    ? "点击下方按钮获取授权码，并在 MiniMax 官方授权页使用原账号完成授权；成功后会自动更新该账号的登录凭据。"
    : isXhx
      ? "点击下方按钮打开商汤小浣熊官方授权页，使用原账号完成授权；成功后会自动更新该账号的登录凭据。"
        : "使用原账号完成官方授权后，本工具会自动更新该账号的登录凭据并刷新额度；不会改动其它账号。";
  if (note) note.textContent = isMm
    ? "授权在浏览器中完成，凭据只保存在本机；授权成功后会自动保存刷新凭据，后续到期可自动续期。"
    : isXhx
      ? "授权在浏览器中完成，凭据只保存在本机；仅更新要重新授权的原账号，不会改动其它账号。"
        : "授权在浏览器中完成，凭据只保存在本机；同一账号在 WorkBuddy / WorkBuddy Code 的副本也会尝试一并恢复。";
  const rb = $("#btn-reauth-start");
  rb.hidden = false; rb.disabled = false; rb.textContent = isMm ? "获取授权码并授权" : "打开授权页面";
  $("#btn-copy-url").hidden = false;
  $("#btn-reopen").hidden = false;
  $("#btn-wait-sync").hidden = true;
}

function closeLogin() {
  const lid = LOGIN.id;
  const wasOAuth = LOGIN.oauth;
  const provider = LOGIN.provider;
  clearLoginTimer();
  $("#modal-login").hidden = true;
  setLoginCodeVisible(false, "");
  if (wasOAuth && lid) {
    const cancelUrl = provider === "minimax" ? "/api/accounts/minimax/login/cancel"
      : provider === "xhx" ? "/api/accounts/xiaohuanxiong/login/cancel"
      : "/api/accounts/oauth/cancel";
    api(cancelUrl, { login_id: lid }).catch(() => {});
  }
  resetLoginState();
}

async function startMiniMaxOAuth(reauth) {
  const btn = reauth ? $("#btn-reauth-start") : $("#btn-start-login");
  if (btn && btn.disabled) return;
  if (reauth && (!LOGIN.reauth || !LOGIN.reauth.acc || LOGIN.reauth.pid !== "minimaxcode")) {
    $("#login-err").textContent = "缺少要重新授权的账号信息，请关闭后重试";
    $("#login-err").hidden = false;
    return;
  }
  if (btn) btn.disabled = true;
  $("#login-err").hidden = true;
  try {
    const payload = {};
    if (reauth) payload.reauth_account_id = LOGIN.reauth.acc;
    else payload.region = (($("#mm-region")?.value || "cn") === "intl") ? "intl" : "cn";
    const mr = $("#mm-region-row");
    if (mr) mr.hidden = true;
    let r = null;
    let resumed = false;
    try {
      const pq = new URLSearchParams({ mode: reauth ? "reauth" : "add" });
      if (reauth && LOGIN.reauth?.acc) pq.set("reauth_account_id", LOGIN.reauth.acc);
      const peek = await api(`/api/accounts/minimax/login/peek?${pq.toString()}`);
      if (peek && peek.pending && peek.login_id) { r = peek; resumed = true; }
    } catch (_) {}
    if (!r) r = await api("/api/accounts/minimax/login/start", payload);
    LOGIN.id = r.login_id;
    LOGIN.url = r.verification_uri_complete || r.url || r.verification_uri || "";
    LOGIN.pid = "minimaxcode";
    LOGIN.provider = "minimax";
    LOGIN.userCode = r.user_code || "";
    LOGIN.oauth = true;
    LOGIN.mode = reauth ? "reauth" : "add";
    if (reauth) LOGIN.reauth = { ...LOGIN.reauth };
    $("#login-desc").hidden = true;
    $("#add-callout").hidden = true;
    $("#add-methods").hidden = true;
    $("#reauth-panel").hidden = true;
    $("#login-done").hidden = true;
    $("#login-steps").hidden = false;
    $("#add-wait-text").textContent = reauth ? "等待你在浏览器中完成 MiniMax 重新授权…" : "等待你在浏览器中完成 MiniMax 授权…";
    $("#add-wait-tip").textContent = "请在打开的 MiniMax 官方授权页使用原账号登录并确认授权；若页面未自动打开，可点「重新打开」，或复制授权码后手动进入授权页输入。";
    setLoginCodeVisible(true, r.user_code || "");
    $("#login-url").textContent = r.verification_uri || r.url || "";
    $("#btn-copy-url").hidden = false; $("#btn-copy-url").textContent = "复制链接";
    $("#btn-reopen").hidden = false; $("#btn-reopen").textContent = "打开授权页";
    $("#btn-wait-sync").hidden = true;
    clearLoginTimer();
    const intervalMs = Math.max(2, Number(r.interval_seconds) || 3) * 1000;
    LOGIN.timerMs = intervalMs;
    LOGIN.timer = setInterval(pollOAuth, intervalMs);
    if (LOGIN.url && !resumed) openExternalUrl(LOGIN.url);
  } catch (e) {
    if (btn) btn.disabled = false;
    $("#login-err").textContent = e.message || "发起 MiniMax 授权失败，请重试";
    $("#login-err").hidden = false;
  }
}

async function startXhxLogin(reauth) {
  const btn = reauth ? $("#btn-reauth-start") : $("#btn-start-login");
  if (btn && btn.disabled) return;
  if (reauth && (!LOGIN.reauth || !LOGIN.reauth.acc || LOGIN.reauth.pid !== "xiaohuanxiong")) {
    $("#login-err").textContent = "缺少要重新授权的账号信息，请关闭后重试";
    $("#login-err").hidden = false;
    return;
  }
  if (btn) btn.disabled = true;
  $("#login-err").hidden = true;
  try {
    const payload = {};
    if (reauth) payload.reauth_account_id = LOGIN.reauth.acc;
    const r = await api("/api/accounts/xiaohuanxiong/login/start", payload);
    LOGIN.id = r.login_id;
    LOGIN.url = r.url || "";
    LOGIN.pid = "xiaohuanxiong";
    LOGIN.provider = "xhx";
    LOGIN.oauth = true;
    LOGIN.userCode = "";
    LOGIN.mode = reauth ? "reauth" : "add";
    if (reauth) LOGIN.reauth = { ...LOGIN.reauth };
    $("#login-desc").hidden = true;
    $("#add-callout").hidden = true;
    $("#add-methods").hidden = true;
    $("#reauth-panel").hidden = true;
    $("#login-done").hidden = true;
    $("#login-steps").hidden = false;
    setLoginCodeVisible(false, "");
    $("#add-wait-text").textContent = reauth ? "等待你在浏览器中完成商汤小浣熊重新登录…" : "等待你在浏览器中完成商汤小浣熊登录…";
    $("#add-wait-tip").textContent = reauth
      ? "在官方页面用原账号登录并完成授权确认后会自动跳回本机并恢复该账号；若页面未自动打开，可点「重新打开」。"
      : "在官方页面登录并完成授权确认后会自动跳回本机并添加账号；若页面未自动打开，可点「重新打开」。";
    $("#login-url").textContent = r.url || "";
    $("#btn-copy-url").hidden = false; $("#btn-copy-url").textContent = "复制链接";
    $("#btn-reopen").hidden = false; $("#btn-reopen").textContent = "重新打开";
    $("#btn-wait-sync").hidden = true;
    clearLoginTimer();
    const intervalMs = Math.max(1, Number(r.interval_seconds) || 1.5) * 1000;
    LOGIN.timerMs = intervalMs;
    LOGIN.timer = setInterval(pollOAuth, intervalMs);
    if (r.url) openExternalUrl(r.url);
  } catch (e) {
    if (btn) btn.disabled = false;
    $("#login-err").textContent = e.message || "发起商汤小浣熊授权失败，请重试";
    $("#login-err").hidden = false;
  }
}

async function startOAuth(reauth) {
  const pid = reauth ? (LOGIN.reauth?.pid || "") : (ADD_MODAL.pid || "");
  if (pid === "minimaxcode") return startMiniMaxOAuth(reauth);
  if (pid === "xiaohuanxiong") return startXhxLogin(reauth);
  const btn = reauth ? $("#btn-reauth-start") : $("#btn-start-login");
  if (btn && btn.disabled) return;
  if (!pid || !isOAuthPlatform(pid)) {
    $("#login-err").textContent = "该平台暂不支持官方授权";
    $("#login-err").hidden = false;
    return;
  }
  if (reauth && (!LOGIN.reauth || !LOGIN.reauth.acc)) {
    $("#login-err").textContent = "缺少要重新授权的账号信息，请关闭后重试";
    $("#login-err").hidden = false;
    return;
  }
  if (btn) btn.disabled = true;
  $("#login-err").hidden = true;
  const payload = { platform: pid };
  if (reauth) payload.reauth_account_id = LOGIN.reauth.acc;
  try {
    const r = await api("/api/accounts/oauth/start", payload);
    LOGIN.id = r.login_id;
    LOGIN.url = r.url || "";
    LOGIN.pid = pid;
    LOGIN.oauth = true;
    LOGIN.mode = reauth ? "reauth" : "add";
    if (reauth) LOGIN.reauth = { ...LOGIN.reauth };
    $("#login-desc").hidden = true;
    $("#add-callout").hidden = true;
    $("#add-methods").hidden = true;
    $("#reauth-panel").hidden = true;
    $("#login-done").hidden = true;
    $("#login-steps").hidden = false;
    setLoginCodeVisible(false, "");
    $("#add-wait-text").textContent = reauth ? "等待你在浏览器中完成重新授权…" : "等待你在浏览器中完成授权…";
    $("#add-wait-tip").textContent = "授权页已在默认浏览器中打开；如果没有自动弹出，可点下方「重新打开」。完成后会自动恢复。";
    $("#login-url").textContent = r.url || "";
    $("#btn-copy-url").hidden = false; $("#btn-copy-url").textContent = "复制链接";
    $("#btn-reopen").textContent = "重新打开";
    $("#btn-wait-sync").hidden = true;
    clearLoginTimer();
    LOGIN.timer = setInterval(pollOAuth, Math.max(1, Number(r.interval_seconds) || 2) * 1000);
    if (r.url) openExternalUrl(r.url);
  } catch (e) {
    if (btn) btn.disabled = false;
    $("#login-err").textContent = e.message || "发起授权失败，请重试";
    $("#login-err").hidden = false;
  }
}

async function submitAddToken() {
  const pid = ADD_MODAL?.pid || "";
  const input = $("#add-token-input");
  const err = $("#add-token-err");
  const token = (input?.value || "").trim();
  if (!TOKEN_PLATFORMS.includes(pid)) { toast("该平台暂不支持粘贴 access token", 2800); return; }
  if (!token) {
    if (err) { err.textContent = "请输入 access token"; err.hidden = false; }
    return;
  }
  const btn = $("#add-token-submit");
  if (btn) btn.disabled = true;
  if (err) err.hidden = true;
  try {
    const payload = { platform: pid, access_token: token };
    if (pid === "minimaxcode") payload.region = (($("#mm-region")?.value || "cn") === "intl") ? "intl" : "cn";
    const r = await api("/api/accounts/token", payload);
    if (!r.ok) throw new Error(r.error || "添加失败");
    toast(`已添加账号${r.name ? "：" + r.name : ""}`);
    $("#add-methods").hidden = true;
    $("#login-done").hidden = false;
    await loadAll().catch(() => {});
    if (VIEW === "accounts") renderAccounts();
    scheduleCloseLogin(900);
  } catch (e) {
    if (err) { err.textContent = e.message || "添加失败"; err.hidden = false; }
  }
  if (btn) btn.disabled = false;
}

async function startLogin() {
  const btn = $("#btn-start-login");
  if (btn && btn.disabled) return;
  const pid = ADD_MODAL.pid || "trae_cn";
  if (isOAuthPlatform(pid) || pid === "minimaxcode" || pid === "xiaohuanxiong") { return startOAuth(false); }
  if (btn) btn.disabled = true;
  $("#login-err").hidden = true;
  if (isTraePlatform(pid)) {
    try {
      const r = await api("/api/accounts/trae/login/start", { platform: pid });
      LOGIN.id = r.login_id; LOGIN.url = r.url; LOGIN.pid = pid;
      LOGIN.oauth = false;
      $("#login-desc").hidden = true;
      $("#add-callout").hidden = true;
      $("#add-methods").hidden = true;
      $("#login-done").hidden = true;
      $("#login-steps").hidden = false;
      $("#add-wait-text").textContent = "等待你在浏览器里完成 TRAE 登录…";
      $("#add-wait-tip").textContent = "登录页已在默认浏览器中打开；如果没有自动弹出，可点下方「重新打开」。";
      $("#login-url").textContent = r.url;
      $("#btn-copy-url").hidden = false; $("#btn-copy-url").textContent = "复制链接";
      $("#btn-reopen").textContent = "重新打开";
      $("#btn-wait-sync").hidden = true;
      const cbRow = $("#trae-callback-row");
      if (cbRow) cbRow.hidden = false;
      LOGIN.timer = setInterval(pollLogin, 1000);
      openExternalUrl(r.url);
    } catch (e) {
      if (btn) btn.disabled = false;
      $("#login-err").textContent = e.message;
      $("#login-err").hidden = false;
    }
    return;
  }
  const appName = appDisplayName(pid) || platformMetaOf(pid).label;
  try {
    const base = await api("/api/platform-sync", { platform: pid });
    let open;
    try { open = await api("/api/open-app", { platform: pid }); }
    catch (e2) { throw new Error(`打开「${appName}」失败：${e2.message}`); }
    LOGIN.id = null; LOGIN.pid = pid;
    LOGIN.url = open.url || "";
    LOGIN.appUrl = open.url || "";
    LOGIN.appPath = open.app || "";
    LOGIN.baseline = Array.isArray(base.ids) ? base.ids : [];
    LOGIN.startedAt = Date.now();
    LOGIN.checking = false;
    LOGIN.oauth = false;
    $("#login-desc").hidden = true;
    $("#add-callout").hidden = true;
    $("#add-methods").hidden = true;
    $("#login-done").hidden = true;
    $("#login-steps").hidden = false;
    const isXhx = pid === "xiaohuanxiong";
    $("#add-wait-text").textContent = isXhx ? "等待你在商汤小浣熊网页或客户端完成登录…"
      : `等待你在「${appName}」客户端完成登录…`;
    $("#add-wait-tip").textContent = isXhx
      ? "在打开的网页（或客户端）登录后会自动读取浏览器/客户端登录态并添加；若未自动识别，可点下方「立即检测」。"
      : "账号登录后会自动检测并添加到列表；若未自动弹出客户端，可点下方「重新打开」，或完成登录后点「立即检测」。";
    const shown = LOGIN.appPath || LOGIN.appUrl || "";
    $("#login-url").textContent = shown || "—";
    $("#btn-copy-url").hidden = !shown;
    $("#btn-copy-url").textContent = LOGIN.appPath ? "复制路径" : "复制链接";
    $("#btn-reopen").textContent = "重新打开";
    $("#btn-wait-sync").hidden = false;
    $("#btn-wait-sync").disabled = false;
    LOGIN.timer = setInterval(() => pollPlatformLogin(false), 2500);
  } catch (e) {
    if (btn) btn.disabled = false;
    $("#login-err").textContent = e.message;
    $("#login-err").hidden = false;
  }
}

async function pollOAuth() {
  if (!LOGIN.id || !LOGIN.oauth) return;
  if (LOGIN.pollBusy) return;
  const lid = LOGIN.id;
  const gen = LOGIN.gen;
  LOGIN.pollBusy = true;
  try {
    const pollPath = LOGIN.provider === "minimax"
      ? `/api/accounts/minimax/login/poll?id=${encodeURIComponent(lid)}`
      : LOGIN.provider === "xhx"
        ? `/api/accounts/xiaohuanxiong/login/poll?id=${encodeURIComponent(lid)}`
          : `/api/accounts/oauth/poll?id=${encodeURIComponent(lid)}`;
    const r = await api(pollPath);
    if (LOGIN.id !== lid || LOGIN.gen !== gen) return;
    if (r.status === "pending") {
      if (LOGIN.provider === "minimax" && Number(r.interval_seconds) > 0) {
        const ms = Math.max(2, Number(r.interval_seconds)) * 1000;
        if (LOGIN.timerMs !== ms) {
          clearLoginTimer();
          LOGIN.timerMs = ms;
          LOGIN.timer = setInterval(pollOAuth, ms);
        }
      }
      return;
    }
    if (r.status === "done") {
      clearLoginTimer();
      LOGIN.oauth = false; // 已完成：关闭弹窗时不再发送取消请求，旧轮询也不会再发
      const isReauth = LOGIN.mode === "reauth";
      $("#login-steps").hidden = true;
      $("#login-done").hidden = false;
      $("#login-done").textContent = isReauth ? "✓ 授权成功，账号已恢复" : "✓ 授权成功，账号已添加";
      let msg = isReauth ? "重新授权成功，账号已恢复" : "账号已添加";
      if (isReauth && Array.isArray(r.mirrors) && r.mirrors.length) msg = "重新授权成功，同一账号的关联平台也已恢复";
      toast(msg, 3200);
      if (r.warning) toast(r.warning, 4200);
      try {
        const [ov, acc, tasks] = await Promise.all([
          api("/api/overview"), api("/api/accounts"), api("/api/tasks").catch(() => null),
        ]);
        if (LOGIN.gen !== gen) return;
        OV = ov; ACC = acc; if (tasks) TASKS = tasks;
        renderDash(); renderAccounts(); if (tasks) renderTasks(); renderPlatformNav();
        if (!$("#modal-credits").hidden) renderCreditModal();
      } catch (_) {}
      if (LOGIN.gen === gen) scheduleCloseLogin(r.warning ? 2200 : 1000);
    } else if (r.status === "error" || r.status === "expired") {
      failLogin(r.error || "授权失败，请重试");
    }
  } catch (e) { /* 忽略瞬时错误，下一轮再试 */ }
  finally { LOGIN.pollBusy = false; }
}

async function pollLogin() {
  if (LOGIN.oauth) { return pollOAuth(); }
  if (!LOGIN.id) return;
  const lid = LOGIN.id, gen = LOGIN.gen;
  try {
    const r = await api(`/api/accounts/trae/login/poll?id=${encodeURIComponent(lid)}`);
    if (LOGIN.id !== lid || LOGIN.gen !== gen) return;
    if (r.status === "done") {
      clearLoginTimer();
      $("#login-steps").hidden = true;
      $("#login-done").hidden = false;
      toast("账号已添加");
      const acc = await api("/api/accounts");
      if (LOGIN.gen !== gen) return;
      ACC = acc;
      renderAccounts();
      scheduleCloseLogin(900);
      loadAll().catch(() => {});
    } else if (r.status === "error" || r.status === "expired") {
      failLogin(r.error || "登录失败，请重试");
    }
  } catch (e) { /* 忽略瞬时错误，下一轮再试 */ }
}

async function pollPlatformLogin(manual) {
  const pid = LOGIN.pid;
  const gen = LOGIN.gen;
  if (!pid || LOGIN.checking) return;
  if (ADD_MODAL?.pid !== pid || $("#modal-login").hidden) return;
  const syncBtn = $("#btn-wait-sync");
  LOGIN.checking = true;
  if (manual && syncBtn) syncBtn.disabled = true;
  try {
    const r = await api("/api/platform-sync", { platform: pid });
    if (LOGIN.pid !== pid || LOGIN.gen !== gen || ADD_MODAL?.pid !== pid || $("#modal-login").hidden) return;
    const ids = Array.isArray(r.ids) ? r.ids : [];
    const base = new Set(LOGIN.baseline || []);
    const fresh = ids.filter((x) => !base.has(x));
    if (fresh.length) {
      await Promise.all(fresh.map((aid) => api("/api/ro/refresh", { platform: pid, account_id: aid }).catch(() => null)));
      if (LOGIN.gen !== gen) return;
      clearLoginTimer();
      $("#login-steps").hidden = true;
      $("#login-done").hidden = false;
      toast(`账号已添加（${fresh.length} 个）`);
      await loadAll().catch(() => {});
      if (LOGIN.gen !== gen) return;
      if (VIEW === "accounts") renderAccounts();
      scheduleCloseLogin(900);
      return;
    }
    if (manual) toast("暂未检测到新登录的账号，请在客户端完成登录后再试");
    if (Date.now() - (LOGIN.startedAt || Date.now()) > 150000) {
      failLogin("等待登录超时，请在客户端完成登录后重试");
    }
  } catch (e) {
    if (manual) toast("检测失败：" + e.message);
  } finally {
    LOGIN.checking = false;
    if (syncBtn) syncBtn.disabled = false;
  }
}

/* ---------------- 事件 ---------------- */
document.addEventListener("click", async (e) => {
  if (e.target.closest("#logs-btn")) { openLogsModal(); return; }
  if (e.target.id === "logs-close" || e.target.id === "logs-done" || e.target.id === "modal-logs") { closeLogsModal(); return; }
  const logsTabBtn = e.target.closest("[data-logs-tab]");
  if (logsTabBtn) { switchLogsTab(logsTabBtn.dataset.logsTab); return; }
  if (e.target.id === "logs-refresh") { refreshLogsCurrent(); return; }
  if (e.target.id === "logs-clear") {
    if (!confirm("确定清空所有签到日志？此操作不可恢复。")) return;
    api("/api/checkin/logs/clear", {})
      .then((r) => { toast(`已清空 ${r.deleted ?? 0} 条签到日志`); loadLogsCheckin(true); })
      .catch((err) => toast("清空失败：" + (err.message || "未知错误"), 3200));
    return;
  }
  if (e.target.id === "logs-copy") { copyLogsCurrent(); return; }
  if (e.target.id === "logs-more") { loadLogsCheckin(false); return; }
  const logsChip = e.target.closest("[data-logs-status]");
  if (logsChip) {
    if (LOGS_MODAL) { LOGS_MODAL.filter.status = logsChip.dataset.logsStatus || ""; loadLogsCheckin(true); }
    return;
  }
  const logsRetry = e.target.closest("[data-logs-act]");
  if (logsRetry) {
    if (LOGS_MODAL) { if (LOGS_MODAL.tab === "runtime") loadLogsRuntime(); else loadLogsCheckin(true); }
    return;
  }
  const setBtn = e.target.closest("[data-set-act]");
  if (setBtn) { e.preventDefault(); settingsAction(setBtn.dataset.setAct, setBtn); return; }
  const dashAct = e.target.closest("[data-dash-act]");
  if (dashAct) {
    e.preventDefault();
    e.stopPropagation();
    const act = dashAct.dataset.dashAct;
    const pid = dashAct.dataset.pid || "";
    if (act === "accounts") {
      if (!pid) return;
      const wbFam = PLATFORM_FAMILY.cbwb || [];
      if (wbFam.includes(pid)) {
        ACTIVE_PLATFORM = "cbwb";
        CBWB_TAB = pid;
        try { localStorage.setItem("wool-cbwb-tab", CBWB_TAB); } catch (_) {}
        WB_PAGE_TAB = "accounts";
      } else {
        ACTIVE_PLATFORM = pid;
      }
      renderPlatformNav();
      switchView("accounts");
      if (ACC) renderAccounts();
      return;
    }
    if (act === "checkin") {
      if (!pid) return;
      if (WB_CHECKIN_PLATFORMS.includes(pid)) {
        CBWB_TAB = pid;
        try { localStorage.setItem("wool-cbwb-tab", CBWB_TAB); } catch (_) {}
      }
      openCheckinModal(pid);
      return;
    }
    if (act === "add") {
      openLogin(pid || "trae_cn");
      return;
    }
    if (act === "settings") {
      if (pid) openPlatformSettings(pid);
      return;
    }
    if (act === "open") {
      if (pid) openPlatform(pid, dashAct);
      return;
    }
    return;
  }
  const pfChip = e.target.closest("[data-pf-filter]");
  if (pfChip) { PF_FILTER[pfChip.dataset.pf] = pfChip.dataset.pfFilter; renderAccounts(); return; }
  const pfView = e.target.closest("[data-pf-view]");
  if (pfView) { PF_VIEW[pfView.dataset.pf] = pfView.dataset.pfView; renderAccounts(); return; }
  const pfClear = e.target.closest("[data-pf-clear]");
  if (pfClear) {
    const clrPid = pfClear.dataset.pfClear;
    PF_SEARCH[clrPid] = "";
    renderAccounts();
    const el = document.querySelector(`input[data-pf-search="${clrPid}"]`);
    if (el) el.focus();
    return;
  }
  if (e.target.closest("#rail-toggle")) { toggleRail(); return; }
  if (e.target.closest("#btn-platform-config")) { openPlatformConfig(); return; }
  if (e.target.id === "ps-close" || e.target.id === "ps-done" || e.target.id === "modal-pfsettings") { closePlatformSettings(); return; }
  const psBtn = e.target.closest("[data-ps-act]");
  if (psBtn) { e.preventDefault(); psAction(psBtn.dataset.psAct, psBtn); return; }
  if (e.target.id === "rename-close" || e.target.id === "rename-cancel" || e.target.id === "modal-rename") { closeRenameModal(); return; }
  if (e.target.id === "rename-save") { saveRename(); return; }
  if (e.target.id === "credits-close" || e.target.id === "modal-credits") { closeCreditModal(); return; }
  if (e.target.id === "probe-close" || e.target.id === "probe-done" || e.target.id === "modal-probe") { closeProbeModal(); return; }
  if (e.target.id === "probe-refresh") { probeLoadModels(); return; }
  if (e.target.id === "probe-keep") { if (PROBE_STATE) PROBE_STATE.keepConversation = e.target.checked; return; }
  const probeBtn = e.target.closest("[data-probe-model]");
  if (probeBtn) { probeRunModel(probeBtn.dataset.probeModel); return; }
  if (e.target.id === "cm-refresh") {
    const rb = e.target;
    rb.disabled = true; rb.classList.add("is-loading");
    try {
      if (CREDIT_MODAL?.type === "managed") {
        const r = await api(`/api/accounts/${CREDIT_MODAL.id}/credits`, {});
        toast(`额度已刷新${r.credit_detail?.total != null ? "：剩余 " + fmtC(r.credit_detail.total) : ""}`);
      } else if (CREDIT_MODAL?.type === "ro") {
        const r = await api("/api/ro/refresh", { platform: CREDIT_MODAL.platform, account_id: CREDIT_MODAL.accId });
        toast(`额度已刷新${r.remaining != null ? "：剩余 " + fmtNum(r.remaining) : ""}`);
      }
      [OV, ACC] = await Promise.all([api("/api/overview"), api("/api/accounts")]);
      renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
    } catch (err) { toast("刷新失败：" + err.message, 3200); }
    if (document.body.contains(rb)) { rb.disabled = false; rb.classList.remove("is-loading"); }
    return;
  }
  if (e.target.id === "import-close" || e.target.id === "import-cancel" || e.target.id === "modal-import") { closeImport(); return; }
  if (e.target.id === "import-confirm") { confirmImport(); return; }
  if (e.target.id === "jsonimport-close" || e.target.id === "jsonimport-cancel" || e.target.id === "modal-json-import") { closeJsonImportModal(); return; }
  if (e.target.id === "jsonimport-btn") { importJsonText(); return; }
  if (e.target.id === "import-all") { toggleImportAll(e.target.checked); return; }
  if (e.target.id === "export-close" || e.target.id === "modal-export") { closeExport(); return; }
  if (e.target.id === "export-copy") { copyExport(); return; }
  if (e.target.id === "export-save") { saveExport(); return; }
  if (e.target.id === "batch-close" || e.target.id === "batch-cancel" || e.target.id === "modal-batch") { closeBatchModal(); return; }
  if (e.target.id === "batch-confirm") { confirmBatchRemove(); return; }
  if (e.target.id === "platforms-close" || e.target.id === "pf-save") { if (e.target.id === "pf-save") savePlatformConfig(); else closePlatformConfig(); return; }
  if (e.target.id === "modal-platforms") { closePlatformConfig(); return; }
  if (e.target.id === "pf-reset") {
    document.querySelectorAll("#pf-list input[data-pf]").forEach((i) => { i.checked = true; });
    return;
  }
  if (e.target.id === "btn-back-all") { ACTIVE_PLATFORM = "all"; renderPlatformNav(); renderAccounts(); return; }
  if (e.target.id === "btn-pending-settings") { openPlatformSettings(e.target.dataset.pf); return; }
  const pfBtn = e.target.closest("#platform-nav .pn-item");
  if (pfBtn) {
    ACTIVE_PLATFORM = pfBtn.dataset.platform;
    renderPlatformNav();
    switchView("accounts");
    // 切换平台时只刷新内容，不自动滚动右侧页面
    if (ACC) { renderAccounts(); }
    else api("/api/accounts").then((r) => { ACC = r; renderAccounts(); renderPlatformNav(); });
    return;
  }

  const nav = e.target.closest("#nav a");
  if (nav) { switchView(nav.dataset.view); return; }

  const chip = e.target.closest("#filters .dock-item");
  if (chip) {
    document.querySelectorAll("#filters .dock-item").forEach((c) => c.classList.remove("on"));
    chip.classList.add("on"); FOCUS = chip.dataset.focus; renderDash();
    return;
  }

  const tchip = e.target.closest("#task-filters .dock-item");
  if (tchip) {
    document.querySelectorAll("#task-filters .dock-item").forEach((c) => c.classList.remove("on"));
    tchip.classList.add("on"); TASKS_FILTER = tchip.dataset.tfilter; renderTasks();
    return;
  }

  if (e.target.closest("#btn-add-account") || e.target.closest("#add-card-inline")) { openLogin("trae_cn"); return; }
  if (e.target.id === "btn-start-login") { startLogin(); return; }
  if (e.target.id === "btn-reauth-start") { startOAuth(true); return; }
  if (e.target.id === "login-close") { closeLogin(); return; }
  if (e.target.id === "add-local-import") {
    const p = ADD_MODAL?.pid || "trae_cn";
    closeLogin();
    openImportModal(p, LOCAL_IMPORT_PLATFORMS.includes(p) ? "local" : "cockpit");
    return;
  }
  if (e.target.id === "add-cockpit-import") {
    const p = ADD_MODAL?.pid || "trae_cn";
    closeLogin();
    openImportModal(p, "cockpit");
    return;
  }
  if (e.target.id === "add-json-import") {
    const p = ADD_MODAL?.pid || "trae_cn";
    closeLogin();
    openJsonImportModal(p);
    return;
  }
  if (e.target.id === "add-token-open") {
    const panel = $("#add-token-panel");
    if (panel) panel.hidden = false;
    if ($("#add-token-input")) $("#add-token-input").focus();
    return;
  }
  if (e.target.id === "add-token-cancel") {
    const panel = $("#add-token-panel"); if (panel) panel.hidden = true;
    return;
  }
  if (e.target.id === "add-token-submit") { submitAddToken(); return; }
  if (e.target.id === "btn-copy-code") {
    const code = LOGIN.userCode || "";
    if (!code) return;
    navigator.clipboard?.writeText(code).then(() => toast("授权码已复制")).catch(() => toast("复制失败，请手动选择授权码"));
    return;
  }
  if (e.target.id === "btn-copy-url") {
    if (LOGIN.oauth || LOGIN.mode === "reauth") {
      const txt = LOGIN.url || $("#login-url")?.textContent || "";
      navigator.clipboard?.writeText(txt).then(() => toast("链接已复制")).catch(() => {});
      return;
    }
    const pid = ADD_MODAL?.pid || "trae_cn";
    const txt = isTraePlatform(pid) ? (LOGIN.url || "") : ($("#login-url")?.textContent || "");
    navigator.clipboard?.writeText(txt).then(() => toast(isTraePlatform(pid) ? "链接已复制" : "路径已复制")).catch(() => {});
    return;
  }
  if (e.target.id === "btn-reopen") {
    if (LOGIN.oauth || LOGIN.mode === "reauth") {
      if (LOGIN.url) openExternalUrl(LOGIN.url);
      return;
    }
    const pid = ADD_MODAL?.pid || "trae_cn";
    if (isTraePlatform(pid)) { if (LOGIN.url) openExternalUrl(LOGIN.url); }
    else openPlatform(pid, e.target);
    return;
  }
  if (e.target.id === "btn-wait-sync") { pollPlatformLogin(true); return; }
  if (e.target.id === "btn-trea-callback") {
    const inp = $("#trae-callback-url");
    const url = (inp?.value || "").trim();
    if (!LOGIN.id) { toast("请先开始登录", 2000); return; }
    if (!url) { toast("请粘贴完整回调地址", 2000); return; }
    const pid = LOGIN.pid || ADD_MODAL?.pid || "trae_cn";
    e.target.disabled = true;
    try {
      const r = await api("/api/accounts/trae/login/callback", { login_id: LOGIN.id, callback_url: url, platform: pid });
      if (r.status === "pending") { toast("回调暂未包含授权码，请确认地址完整", 2600); }
      else { await pollLogin(); }
    } catch (err) { toast("提交回调失败：" + (err.message || "未知错误"), 3200); }
    finally { e.target.disabled = false; }
    return;
  }
  if (e.target.id === "modal-login") { closeLogin(); return; }

  if (e.target.id === "traec-close" || e.target.id === "modal-trae-checkin") { closeTraeCheckinModal(); return; }
  if (e.target.id === "traec-refresh") { loadTraeCheckinModal(); return; }
  if (e.target.id === "traec-save") { saveTraeCheckinSettings(); return; }
  if (e.target.id === "traec-run") { runTraeCheckinNow(); return; }
  if (e.target.id === "traec-clear") { clearTraeCheckinLogs(); return; }

  if (e.target.id === "ck-close" || e.target.id === "modal-checkin") { closeCheckinModal(); return; }
  if (e.target.id === "ck-refresh") { ckRefresh(e.target); return; }
  if (e.target.id === "ck-run-all") { ckRunAll(e.target); return; }
  const mckBtn = e.target.closest("[data-mck-act]");
  if (mckBtn) {
    const mact = mckBtn.dataset.mckAct;
    if (mact === "row-checkin") { ckRowCheckin(mckBtn); return; }
    if (mact === "row-reimport") {
      const pid = mckBtn.dataset.pf || CK_MODAL?.pid || "minimaxcode";
      closeCheckinModal();
      openImportModal(pid, "cockpit");
      return;
    }
    return;
  }
  if (e.target.id === "ckh-close" || e.target.id === "modal-chistory") { closeAccountCheckinModal(); return; }
  const ckhBtn = e.target.closest("[data-ckh-act]");
  if (ckhBtn) {
    const hact = ckhBtn.dataset.ckhAct;
    if (hact === "checkin") { ckhCheckin(ckhBtn); return; }
    if (hact === "xhx-claim") { startXhxClaim(CKH_MODAL?.accId, ckhBtn); return; }
    if (hact === "refresh") { ckhRefreshStatus(ckhBtn); return; }
    if (hact === "relogin") {
      const m = CKH_MODAL; const info = ckhAccountInfo();
      closeAccountCheckinModal();
      if (m && m.kind === "ro" && isReauthPlatform(m.pid)) openReauth(m.pid, m.accId, info.name);
      else openLogin(m?.pid || undefined);
      return;
    }
    return;
  }
  if (e.target.id === "sch-save") { saveCheckinSettings(); return; }
  if (e.target.closest("#ck-gear") || e.target.closest("#ck-auto-chip")) {
    if (CK_MODAL) { CK_SETTINGS_OPEN = !CK_SETTINGS_OPEN; renderCheckinModal(); }
    return;
  }
  if (e.target.closest("#ck-foot-close")) { closeCheckinModal(); return; }
  if (e.target.closest("#btn-checkin-settings") || e.target.closest("#btn-checkin-settings-2") || e.target.closest("#btn-auto-chip")) { openCheckinSettings(); return; }
  if (e.target.closest("#btn-run-all-acc")) { runAllCheckin(e.target.closest("#btn-run-all-acc")); return; }
  if (e.target.closest("#btn-refresh-status")) { refreshCheckinStatus(e.target.closest("#btn-refresh-status")); return; }

  if (e.target.closest("#btn-credits")) {
    const b = e.target.closest("#btn-credits");
    b.disabled = true;
    try {
      const r = await api("/api/accounts/credits/refresh", {});
      OV = await api("/api/overview");
      ACC = await api("/api/accounts");
      renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
      const n = Object.keys(r.results || {}).length;
      toast(n ? `已刷新 ${n} 个本地账号的积分与额度` : "已刷新账号额度");
    } catch (err) { toast("刷新失败：" + err.message); }
    b.disabled = false;
    return;
  }

  const refreshAll = e.target.closest("#btn-refresh-all");
  if (refreshAll) {
    const b = refreshAll;
    b.disabled = true; const old = b.textContent; b.textContent = "刷新中…";
    try {
      const bad = [];
      for (const p of CONNECTED_ENDPOINTS) {
        try {
          const r = await api("/api/platform-refresh/run", { platform: p.id, kind: "quota" });
          if (r && r.ok === false) bad.push({ label: p.label, error: r.error || "刷新失败" });
        } catch (err) {
          bad.push({ label: p.label, error: err.message || "刷新失败" });
        }
      }
      if (bad.length) toast(`部分平台刷新失败（${bad.length} 个）：${bad[0].label} ${bad[0].error}`, 4600);
      else toast("已刷新全部平台额度");
      await loadAll();
    } catch (err) { toast("刷新失败：" + err.message); }
    b.disabled = false; b.textContent = old;
    return;
  }

  const actBtn = e.target.closest("[data-act]");
  if (actBtn) {
    const act = actBtn.dataset.act;
    const card = actBtn.closest("[data-id]");
    const id = card?.dataset.id;
    if (act === "toggle-group" || act === "toggle-account" || act === "toggle-credit") {
      e.preventDefault();
      const key = `${id}:${actBtn.dataset.group || ""}`;
      if (act === "toggle-credit" && actBtn.dataset.group) {
        if (OPEN_CREDIT_GROUPS.has(key)) OPEN_CREDIT_GROUPS.delete(key); else OPEN_CREDIT_GROUPS.add(key);
        renderAccounts(); renderCreditModal();
      }
      return;
    }
    if (act === "run" || act === "checkin") {
      const isIcon = actBtn.classList.contains("card-action-btn");
      actBtn.disabled = true; const old = actBtn.textContent;
      if (isIcon) actBtn.classList.add("is-loading"); else actBtn.textContent = act === "run" ? "运行中…" : "签到中…";
      try {
        const r = await api(`/api/accounts/${id}/checkin`, {});
        toast(r.ok ? (r.skipped ? "今日已签到，无需重复签到" : (r.message || "完成"))
          : `失败：${r.message || r.error || "未知错误"}`, 3200);
      } catch (err) { toast("签到失败：" + err.message, 3200); }
      try {
        TASKS = await api("/api/tasks"); renderTasks();
        await loadAll();
        if (VIEW === "accounts") renderAccounts();
      } catch (_) {}
      if (document.body.contains(actBtn)) {
        actBtn.disabled = false; actBtn.classList.remove("is-loading");
        if (!isIcon) actBtn.textContent = old;
      }
      return;
    }
    if (act === "delete") {
      if (!confirm("确定删除这个账号？本机保存的登录态会一并删除。")) return;
      try {
        const r = await api(`/api/accounts/${id}`, null, "DELETE");
        if (!r || r.ok === false) throw new Error((r && r.error) || "删除失败");
        toast("已删除");
        ACC = await api("/api/accounts"); renderAccounts(); loadAll().catch(() => {});
      } catch (err) {
        toast("删除失败：" + (err && err.message ? err.message : "未知错误"), 3200);
      }
      return;
    }
    if (act === "open-app") { openAccount(actBtn); return; }
    if (act === "open-doubao") { openPlatform("doubao", actBtn); return; }
    if (act === "pf-refresh") { refreshPlatform(actBtn.dataset.pf, actBtn, act); return; }
    if (act === "ro-refresh") { refreshRoAccount(actBtn); return; }
    if (act === "ro-checkin") { checkinRoAccount(actBtn); return; }
    if (act === "ro-checkin-unsupported") { toast(actBtn.title || "该平台暂不支持直接签到", 3200); return; }
    if (act === "ro-hide") { hideRoAccount(actBtn); return; }
    if (act === "pf-add") { openLogin(actBtn.dataset.pf); return; }
    if (act === "pf-checkin") { openCheckinModal(actBtn.dataset.pf); return; }
    if (act === "trae-auto-checkin") { openTraeCheckinModal(actBtn.dataset.pf); return; }
    if (act === "pf-sessions") { openSessionsPage(); return; }
    if (act === "pf-settings") { openPlatformSettings(actBtn.dataset.pf); return; }
    if (act === "xhx-claim") { startXhxClaim(actBtn.dataset.acc, actBtn); return; }
    if (act === "checkin-history") {
      openAccountCheckinModal({ pf: actBtn.dataset.pf, acc: actBtn.dataset.acc, kind: actBtn.dataset.kind, name: actBtn.dataset.name });
      return;
    }
    if (act === "rename-account") {
      openRenameModal({ pf: actBtn.dataset.pf, acc: actBtn.dataset.acc, kind: actBtn.dataset.kind, name: actBtn.dataset.name, alias: actBtn.dataset.alias || "", tag: actBtn.dataset.tag || "", tagsText: actBtn.dataset.tags || "" });
      return;
    }
    if (act === "pf-export") { openExportModal(actBtn.dataset.pf); return; }
    if (act === "pf-batch-remove") { openBatchRemoveModal(actBtn.dataset.pf); return; }
    if (act === "reauth") { openReauth(actBtn.dataset.pf, actBtn.dataset.acc, actBtn.dataset.name || ""); return; }
    if (act === "relogin") { openLogin(actBtn.dataset.pf || undefined); return; }
    if (act === "run-task") { switchView("tasks"); return; }
    if (act === "credit-detail") { openCreditModal(id); return; }
    if (act === "cm-recent" || act === "cm-enterprise") {
      cmLoadUsage(actBtn.dataset.pf, actBtn.dataset.acc, act === "cm-recent" ? "recent" : "enterprise");
      return;
    }
    if (act === "cm-pkgs-valid" || act === "cm-pkgs-expired") {
      cmLoadPackages(actBtn.dataset.pf, actBtn.dataset.acc, act === "cm-pkgs-expired", 1);
      return;
    }
    if (act === "cm-pkgs-more") {
      const st = CM_USAGE && CM_USAGE.kind === "packages" ? CM_USAGE : null;
      if (st && st.hasMore) cmLoadPackages(actBtn.dataset.pf, actBtn.dataset.acc, !!st.expired, (st.page || 1) + 1);
      return;
    }
    if (act === "cm-probe") { openProbeModal(actBtn.dataset.pf, actBtn.dataset.acc); return; }
    if (act === "ro-detail") { openRoModal(actBtn.dataset.pf, actBtn.dataset.acc); return; }
    if (act === "copy-name") { copyPlainText(actBtn.dataset.copy); return; }
    if (act === "credits") {
      if (!id) return;
      actBtn.disabled = true; actBtn.classList.add("is-loading");
      try {
        const r = await api(`/api/accounts/${id}/credits`, {});
        const d = r.credit_detail || {};
        toast(`积分已刷新${d.total != null ? "：总积分 " + fmtC(d.total) : ""}`);
        [OV, ACC] = await Promise.all([api("/api/overview"), api("/api/accounts")]);
        renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
      } catch (err) {
        toast("刷新失败：" + err.message, 3200);
        try {
          [OV, ACC] = await Promise.all([api("/api/overview"), api("/api/accounts")]);
          renderDash(); renderAccounts(); renderPlatformNav(); renderCreditModal();
        } catch (_) {}
        if (document.body.contains(actBtn)) { actBtn.disabled = false; actBtn.classList.remove("is-loading"); }
      }
      return;
    }
  }

  if (e.target.closest("#btn-run-all")) { runAllCheckin(e.target.closest("#btn-run-all")); return; }
});

document.addEventListener("dragover", (e) => {
  if ($("#modal-json-import")?.hidden) return;
  if (!e.target || !e.target.closest || !e.target.closest("#modal-json-import")) return;
  e.preventDefault();
  const drop = document.querySelector("#modal-json-import .json-drop");
  if (drop) drop.classList.add("dragover");
});
document.addEventListener("dragleave", (e) => {
  if (!$("#modal-json-import") || $("#modal-json-import").hidden) return;
  if (!e.target || !e.target.closest || !e.target.closest("#modal-json-import")) return;
  if (e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest("#modal-json-import")) return;
  const drop = document.querySelector("#modal-json-import .json-drop");
  if (drop) drop.classList.remove("dragover");
});
document.addEventListener("drop", (e) => {
  if (!$("#modal-json-import") || $("#modal-json-import").hidden) return;
  if (!e.target || !e.target.closest || !e.target.closest("#modal-json-import")) return;
  e.preventDefault();
  const drop = document.querySelector("#modal-json-import .json-drop");
  if (drop) drop.classList.remove("dragover");
  const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  if (file) handleJsonImportFile(file);
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target && e.target.closest && e.target.closest("#modal-rename") && e.target.tagName === "INPUT") {
    e.preventDefault(); saveRename();
  }
  if (e.key === "Enter" && e.target && e.target.id === "ps-path-input") {
    e.preventDefault(); psAction("save-path");
  }
  if (e.key === "Escape") {
    if (TRAE_CK_MODAL) { closeTraeCheckinModal(); return; }
    if (LOGS_MODAL) { closeLogsModal(); return; }
    if (PROBE_STATE) { closeProbeModal(); return; }
    if (BATCH_MODAL) { closeBatchModal(); return; }
    if (!$("#acc-title-menu")?.hidden) { closeAccTitleMenu(); return; }
    if (PS_MODAL) { closePlatformSettings(); return; }
    if (RENAME_MODAL) { closeRenameModal(); return; }
    if (!$("#modal-platforms").hidden) { closePlatformConfig(); return; }
    if (!$("#modal-credits").hidden) { closeCreditModal(); return; }
    if (!$("#modal-chistory").hidden) { closeAccountCheckinModal(); return; }
    if (!$("#modal-checkin").hidden) {
      if (CK_SETTINGS_OPEN) { CK_SETTINGS_OPEN = false; renderCheckinModal(); }
      else closeCheckinModal();
      return;
    }
    if (!$("#modal-json-import").hidden) { closeJsonImportModal(); return; }
    if (!$("#modal-import").hidden) { closeImport(); return; }
    if (!$("#modal-export").hidden) { closeExport(); return; }
    if (!$("#modal-login").hidden) { closeLogin(); return; }
  }
});

document.addEventListener("input", (e) => {
  if (e.target && e.target.id === "logs-search") {
    const val = e.target.value || "";
    clearTimeout(LOGS_SEARCH_TIMER);
    LOGS_SEARCH_TIMER = setTimeout(() => {
      if (!LOGS_MODAL) return;
      LOGS_MODAL.filter.q = val.trim();
      loadLogsCheckin(true);
    }, 280);
    return;
  }
  if (e.target && e.target.id === "logs-rt-search") {
    if (LOGS_MODAL) { LOGS_MODAL.rtFilter = e.target.value || ""; renderLogsRuntimeContent(); }
    return;
  }
  if (e.target.matches && e.target.matches("input[data-pf-search]")) {
    const pid = e.target.dataset.pfSearch;
    PF_SEARCH[pid] = e.target.value;
    const pos = e.target.selectionStart;
    renderAccounts();
    const el = document.querySelector(`input[data-pf-search="${pid}"]`);
    if (el) { el.focus(); try { el.setSelectionRange(pos, pos); } catch (_) {} }
  }
});

document.addEventListener("change", async (e) => {
  if (e.target && /^logs-(platform|status|action)$/.test(e.target.id)) {
    if (!LOGS_MODAL) return;
    const key = e.target.id.replace("logs-", "");
    LOGS_MODAL.filter[key] = e.target.value || "";
    loadLogsCheckin(true);
    return;
  }
  if (e.target.id === "jsonimport-file") {
    const file = e.target.files && e.target.files[0];
    if (file) handleJsonImportFile(file);
    e.target.value = "";
    return;
  }
  if (e.target.matches && e.target.matches("select[data-pf-sort]")) {
    PF_SORT[e.target.dataset.pfSort] = e.target.value;
    renderAccounts();
    return;
  }
  if (e.target.matches && e.target.matches("select[data-pf-plan]")) {
    PF_TRAE_PLAN[e.target.dataset.pfPlan] = e.target.value;
    renderAccounts();
    return;
  }
  if (e.target.matches && e.target.matches("select[data-pf-valid]")) {
    PF_TRAE_VALID[e.target.dataset.pfValid] = e.target.value;
    renderAccounts();
    return;
  }
  if (e.target.matches && e.target.matches("select[data-pf-group]")) {
    PF_GROUP[e.target.dataset.pfGroup] = e.target.value;
    renderAccounts();
    return;
  }
  if (e.target.id === "sch-enabled") { const t = $("#sch-enabled-txt"); if (t) t.textContent = e.target.checked ? "已开启" : "已关闭"; return; }
  if (e.target.id === "traec-enabled") { const t = $("#traec-enabled-state"); if (t) t.textContent = e.target.checked ? "已开启" : "已关闭"; return; }
  if (e.target.id === "export-mask") { renderExportPre(); return; }
  if (e.target.id === "export-all") {
    if (!EXPORT_STATE) return;
    const on = e.target.checked;
    EXPORT_STATE.selected = new Set(on ? EXPORT_STATE.accounts.map((a) => String(a.id)) : []);
    renderExportPicker();
    loadExportPreview();
    return;
  }
  if (e.target.matches && e.target.matches("input[data-exp-pick]")) {
    if (!EXPORT_STATE) return;
    const id = e.target.dataset.expPick;
    if (e.target.checked) EXPORT_STATE.selected.add(id); else EXPORT_STATE.selected.delete(id);
    const allEl = $("#export-all");
    if (allEl) allEl.checked = EXPORT_STATE.accounts.every((a) => EXPORT_STATE.selected.has(String(a.id)));
    loadExportPreview();
    return;
  }
  if (e.target.id === "batch-all") {
    if (!BATCH_MODAL) return;
    const on = e.target.checked;
    BATCH_MODAL.selected = new Set(on ? BATCH_MODAL.rows.map((r) => r.id) : []);
    renderBatchList();
    return;
  }
  if (e.target.matches && e.target.matches("input[data-batch-pick]")) {
    if (!BATCH_MODAL) return;
    const id = e.target.dataset.batchPick;
    if (e.target.checked) BATCH_MODAL.selected.add(id); else BATCH_MODAL.selected.delete(id);
    renderBatchList();
    return;
  }
  if (e.target.matches && e.target.matches("input[data-io-pick]")) {
    if (!IMPORT_STATE) return;
    const cid = e.target.dataset.ioPick;
    if (e.target.checked) IMPORT_STATE.selected.add(cid); else IMPORT_STATE.selected.delete(cid);
    updateImportFooter();
    return;
  }
});


/* ---------------- 会话管理 / 账号互转 交互 ---------------- */
document.addEventListener("click", async (e) => {
  const t = e.target;
  if (!(t instanceof Element)) return;
  const wbTab = t.closest("[data-wb-tab]");
  if (wbTab) {
    if (wbTab.dataset.wbTab === "sessions") openSessionsPage();
    else goWbAccountsTab();
    return;
  }
  const ddPick = t.closest('[data-act="cbwb-select"]');
  if (ddPick) {
    const tab = ddPick.dataset.tab || "";
    if ((PLATFORM_FAMILY.cbwb || []).includes(tab)) {
      CBWB_TAB = tab;
      try { localStorage.setItem("wool-cbwb-tab", CBWB_TAB); } catch (_) {}
      SESS_PLAT = wbActiveMember();
      closeAccTitleMenu();
      renderPlatformNav();
      renderAccounts();
    }
    return;
  }
  if (t.closest("#acc-title-dd")) {
    const btn = t.closest("#acc-title-dd"), menu = $("#acc-title-menu");
    if (!btn.disabled && menu) {
      const willOpen = menu.hidden;
      closeAccTitleMenu();
      if (willOpen) { menu.hidden = false; btn.classList.add("open"); btn.setAttribute("aria-expanded", "true"); }
    }
    return;
  }
  if (!$("#acc-title-menu")?.hidden && !t.closest("#acc-title-dd-wrap")) closeAccTitleMenu();
  const syncDir = t.closest("[data-sync-src]");
  if (syncDir) { if (ACCOUNT_SYNC && !ACCOUNT_SYNC.syncing) loadAccountSyncPreview(syncDir.dataset.syncSrc); return; }
  const sTab = t.closest("[data-sess-plat]");
  if (sTab) { SESS_PLAT = sTab.dataset.sessPlat; renderSessionTabs(); renderSessionGroups(); return; }
  if (t.closest("#sess-search-clear")) {
    const si = $("#sess-search"); if (si) si.value = "";
    SESS_SEARCH = ""; clearTimeout(SESS_SEARCH_TIMER);
    const cb = $("#sess-search-clear"); if (cb) cb.hidden = true;
    renderSessionGroups();
    if (si) si.focus();
    return;
  }
  if (t.closest("#sess-sync-now")) {
    const btn = t.closest("#sess-sync-now");
    if (btn.disabled) return;
    btn.disabled = true;
    const plat = SESS_PLAT && SESS_PLAT !== "all" ? SESS_PLAT : wbActiveMember();
    try {
      const r = await api("/api/sessions/sync-now", { platform: plat });
      SESS = await api("/api/sessions");
      renderSessions();
      if (r && r.ok === false) toast(r.error || "会话同步失败", 3200);
      else if (r && r.skipped) toast(r.message || "已跳过同步", 3200);
      else toast(r && r.changed ? `同步完成，更新 ${Number(r.moved_total ?? 0)} 项` : "当前账号会话已是最新");
    } catch (err) {
      toast("会话同步失败：" + (err.message || err), 3200);
    } finally {
      btn.disabled = false;
    }
    return;
  }
  if (t.closest("#sess-refresh")) { loadSessions(true).then(() => toast("会话已刷新")); return; }
  if (t.closest("#sess-toggle-all")) {
    if (!SESS) return;
    const items = sessFiltered();
    const keys = Array.from(new Set(items.map((it) => `${it.platform}|${it.cwd || ""}`)));
    const allCollapsed = keys.length > 0 && keys.every((k) => SESS_COLLAPSED.has(k));
    if (allCollapsed) keys.forEach((k) => SESS_COLLAPSED.delete(k));
    else keys.forEach((k) => SESS_COLLAPSED.add(k));
    renderSessionGroups();
    return;
  }
  const act = t.closest("[data-act]");
  if (act) {
    const a = act.dataset.act;
    if (a === "pf-account-sync") { openAccountSync(act.dataset.pf); return; }
    if (a === "sess-detail") { openSessionDetail(act.dataset.plat, act.dataset.id); return; }
    if (a === "sess-open-dir") { sessionOpenTarget(act.dataset.plat, act.dataset.id, "dir", act); return; }
    if (a === "sess-open-file") { sessionOpenTarget(act.dataset.plat, act.dataset.id, "file", act); return; }
    if (a === "sess-copy-id") { copyPlainText(act.dataset.id || "", "会话 ID 已复制"); return; }
    if (a === "sess-rebind") { e.stopPropagation(); openSessionRebind(act.dataset.plat, act.dataset.cwd); return; }
    if (a === "sess-del") { e.stopPropagation(); openSessionDelete({ mode: "single", platform: act.dataset.plat, id: act.dataset.id }); return; }
    if (a === "sess-del-dir") { e.stopPropagation(); openSessionDelete({ mode: "workspace", platform: act.dataset.plat, cwd: act.dataset.cwd || "" }); return; }
    if (a === "sess-ws-toggle") {
      const key = act.dataset.wsKey || "";
      if (!key) return;
      if (SESS_COLLAPSED.has(key)) SESS_COLLAPSED.delete(key); else SESS_COLLAPSED.add(key);
      renderSessionGroups();
      return;
    }
  }
  if (t.id === "sync-close" || t.id === "sync-cancel" || t.id === "modal-account-sync") { closeAccountSync(); return; }
  if (t.id === "sync-confirm") { confirmAccountSync(); return; }
  if (t.id === "sdet-close" || t.id === "modal-session-detail") { closeSessionDetail(); return; }
  if (t.id === "sdet-copy") { if (SESS_DETAIL) copyPlainText(SESS_DETAIL.id, "会话 ID 已复制"); return; }
  if (t.id === "sdet-dir") { if (SESS_DETAIL) sessionOpenTarget(SESS_DETAIL.platform, SESS_DETAIL.id, "dir", t); return; }
  if (t.id === "sdet-file") { if (SESS_DETAIL) sessionOpenTarget(SESS_DETAIL.platform, SESS_DETAIL.id, "file", t); return; }
  if (t.id === "rebind-close" || t.id === "rebind-cancel" || t.id === "modal-session-rebind") { closeSessionRebind(); return; }
  if (t.id === "rebind-pick") { pickRebindFolder(); return; }
  if (t.id === "rebind-confirm") { confirmSessionRebind(); return; }
  if (t.id === "sdel-close" || t.id === "sdel-cancel" || t.id === "modal-session-delete") { closeSessionDelete(); return; }
  if (t.id === "sdel-confirm") { confirmSessionDelete(); return; }
  if (t.id === "sess-del-blank" || t.closest("#sess-del-blank")) {
    const btn = t.closest("#sess-del-blank");
    if (btn && !btn.disabled) openBlankDelete();
    return;
  }
});
document.addEventListener("input", (e) => {
  if (e.target && e.target.id === "sess-search") {
    const val = e.target.value || "";
    const cb = $("#sess-search-clear"); if (cb) cb.hidden = !val;
    clearTimeout(SESS_SEARCH_TIMER);
    SESS_SEARCH_TIMER = setTimeout(() => { SESS_SEARCH = val; renderSessionGroups(); }, 300);
  }
});
document.addEventListener("change", (e) => {
  if (e.target && e.target.id === "set-ck-enabled") { setSaveCheckin(); return; }
  if (e.target && e.target.id === "set-tk-enabled") { setSaveKeeper(); return; }
  if (e.target && e.target.dataset && e.target.dataset.qaPlatform) { setSaveQuotaAlert(e.target.dataset.qaPlatform); return; }
  if (e.target && e.target.id === "set-sync-toggle") { setSaveSync(!!e.target.checked); return; }
  if (e.target.matches && e.target.matches("select[data-inst-bind]")) {
    if (!PS_MODAL) return;
    const id = e.target.dataset.id || "";
    const val = e.target.value || "";
    api("/api/workbuddy/instances/update", { platform: PS_MODAL.pid, id, bindAccountId: val })
      .then(() => toast(val ? "已绑定账号" : "已取消绑定"))
      .catch((err) => toast("绑定失败：" + (err.message || "未知错误"), 3200));
    return;
  }
  if (e.target && /^set-rf-(quota|account)-sel$/.test(e.target.id)) {
    const kind = e.target.id.includes("quota") ? "quota" : "account";
    const wrap = $(`#set-rf-${kind}-custom`);
    const inp = $(`#set-rf-${kind}-num`);
    const prev = e.target.dataset.cur || "";
    if (e.target.value === "custom") {
      if (wrap) wrap.hidden = false;
      if (inp) {
        if (!inp.value) inp.value = prev && prev !== "0" ? prev : (kind === "quota" ? "10" : "1");
        inp.focus(); inp.select && inp.select();
      }
      return;
    }
    if (wrap) wrap.hidden = true;
    e.target.dataset.cur = e.target.value;
    return;
  }
  if (e.target && e.target.id === "ps-ck-enabled") { psSaveCheckin(); return; }
  if (e.target && e.target.id === "ps-sync-toggle") { psSetSync(!!e.target.checked); return; }
  if (e.target && /^ps-rf-(quota|account)-sel$/.test(e.target.id)) {
    const kind = e.target.id.includes("quota") ? "quota" : "account";
    const wrap = $(`#ps-rf-${kind}-custom`);
    const inp = $(`#ps-rf-${kind}-num`);
    const prev = e.target.dataset.cur || "";
    if (e.target.value === "custom") {
      if (wrap) wrap.hidden = false;
      if (inp) {
        if (!inp.value) inp.value = prev && prev !== "0" ? prev : (kind === "quota" ? "10" : "1");
        inp.focus(); inp.select && inp.select();
      }
      return;
    }
    if (wrap) wrap.hidden = true;
    e.target.dataset.cur = e.target.value;
    psAutoSaveRefresh();
    return;
  }
  if (e.target && /^ps-rf-(quota|account)-num$/.test(e.target.id)) { psAutoSaveRefresh(); return; }
  if (e.target && e.target.id === "sess-status") { SESS_STATUS = e.target.value || "all"; renderSessionGroups(); }
  if (e.target && e.target.id === "sess-sort") { SESS_SORT = e.target.value || "recent"; renderSessionGroups(); }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target && e.target.id === "rebind-new") { e.preventDefault(); confirmSessionRebind(); return; }
  if (e.key === "Enter" && e.target && /^ps-rf-(quota|account)-num$/.test(e.target.id)) { e.preventDefault(); e.target.blur(); return; }
  if (e.key === "Escape") {
    if (!document.querySelector("#modal-session-detail")?.hidden) { closeSessionDetail(); return; }
    if (!document.querySelector("#modal-session-rebind")?.hidden) { closeSessionRebind(); return; }
    if (!document.querySelector("#modal-session-delete")?.hidden) { closeSessionDelete(); return; }
    if (!document.querySelector("#modal-account-sync")?.hidden) { closeAccountSync(); return; }
  }
});

loadUiPrefs();
document.documentElement.dataset.theme = localStorage.getItem("wool-theme")
  || (window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");

{
  const qs = new URLSearchParams(location.search);
  if (qs.get("theme")) document.documentElement.dataset.theme = qs.get("theme");
  if (qs.get("noanim")) document.documentElement.classList.add("no-anim");
  const h = location.hash.slice(1);
  if (["dash", "accounts", "tasks", "quota", "settings"].includes(h)) switchView(h);
  if (h === "sessions" || qs.get("sessions")) setTimeout(() => { openSessionsPage(); }, 300);
  if (qs.get("sessdetail")) {
    const [pf, sid] = String(qs.get("sessdetail")).split("::");
    setTimeout(async () => { if (!SESS) await loadSessions(); openSessionDetail(pf, sid); }, 1000);
  }
  if (qs.get("rebind")) {
    const [pf, cwd] = String(qs.get("rebind")).split("::");
    setTimeout(async () => { if (!SESS) await loadSessions(); if (pf && cwd) openSessionRebind(pf, cwd); }, 1000);
  }
  if (qs.get("schedule")) setTimeout(() => openCheckinModal("trae_cn", { focusSettings: true }), 600);
  if (qs.get("ck")) setTimeout(() => openCheckinModal(qs.get("ck")), 700);
  if (qs.get("ckh")) {
    const [pf, acc, kind] = String(qs.get("ckh")).split(":");
    setTimeout(() => {
      const nm = (isTraePlatform(pf) ? (ACC?.managed || []).find((x) => x.id === acc)?.name : (OV?.accounts || []).find((g) => g.platform === pf)?.accounts?.find((x) => x.id === acc)?.name) || "";
      openAccountCheckinModal({ pf, acc, kind: kind || "ro", name: nm });
    }, 900);
  }
  if (qs.get("platforms")) setTimeout(() => openPlatformConfig(), 500);
  if (qs.get("ps")) setTimeout(() => openPlatformSettings(qs.get("ps")), 600);
  if (qs.get("logs")) setTimeout(() => openLogsModal(qs.get("logs") === "runtime" ? "runtime" : "checkin"), 600);
  if (qs.get("pf")) ACTIVE_PLATFORM = qs.get("pf");
  if (qs.get("cbtab")) CBWB_TAB = qs.get("cbtab");
  if (qs.get("collapsed")) toggleRail(true);
  if (qs.get("opencredits")) EXPAND_ALL_CREDITS = true;
  if (qs.get("cm")) {
    const parts = String(qs.get("cm")).split(":");
    setTimeout(() => {
      if (parts[0] === "managed") openCreditModal(parts[1]);
      else if (parts[0] === "ro" && parts[1] && parts[2]) openRoModal(parts[1], parts[2]);
    }, 900);
  }
  if (qs.get("accsync")) setTimeout(() => { ACTIVE_PLATFORM = qs.get("pf") || "cbwb"; switchView("accounts"); openAccountSync(qs.get("accsync")); }, 900);
  if (qs.get("import")) { const p = qs.get("import"); setTimeout(() => openImportModal(p, defaultImportSource(p)), 900); }
  if (qs.get("export")) setTimeout(() => openExportModal(qs.get("export")), 900);
  syncRailToggle();
  renderPlatformNav();
}

loadAll().catch((e) => { $("#dash-meta").textContent = "加载失败：" + e.message; });
setTimeout(() => { initUpdateCheck().catch(() => {}); }, 2500);
// 后台自动刷新会把最新配额/签到状态写入本地库，前端定时同步一次，避免页面一直显示旧数据
let UI_POLLING = false;
let UI_POLL_SIG = "";
setInterval(async () => {
  if (UI_POLLING || document.hidden || !OV) return;
  if (VIEW !== "dash" && VIEW !== "accounts") return;
  if (VIEW === "accounts" && WB_PAGE_TAB === "sessions") return;
  if (document.querySelector(".modal-mask:not([hidden])")) return;
  const ae = document.activeElement;
  if (ae && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName)) return;
  UI_POLLING = true;
  try {
    const [ov, acc] = await Promise.all([api("/api/overview"), api("/api/accounts")]);
    OV = ov; ACC = acc;
    const sig = JSON.stringify([ov?.accounts || [], acc?.managed || []]);
    if (VIEW === "dash") {
      if (sig !== UI_POLL_SIG) { UI_POLL_SIG = sig; renderDash(); }
    } else {
      if (sig !== UI_POLL_SIG) { UI_POLL_SIG = sig; renderAccounts(); renderPlatformNav(); }
    }
  } catch (_) {} finally {
    UI_POLLING = false;
  }
}, 30000);
setInterval(() => {
  if (!document.hidden) updateResetCountdowns();
}, 30000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) updateResetCountdowns();
});
/* ===================== 弹窗滚动隔离：打开弹窗时锁定外层页面，并阻止滚轮/触摸滚动穿透 ===================== */
(function initModalScrollGuard() {
  const root = document.documentElement;
  let locked = false;
  function hasOpenModal() {
    return !!document.querySelector(".modal-mask:not([hidden])");
  }
  function syncModalScrollLock() {
    const open = hasOpenModal();
    if (open === locked) return;
    locked = open;
    if (open) {
      const sbw = Math.max(0, window.innerWidth - root.clientWidth);
      root.style.setProperty("--modal-sbw", sbw + "px");
      root.classList.add("modal-open");
    } else {
      root.classList.remove("modal-open");
      root.style.removeProperty("--modal-sbw");
    }
  }
  function openMaskOf(target) {
    if (!target || !target.closest) return null;
    const mask = target.closest(".modal-mask");
    return mask && !mask.hidden ? mask : null;
  }
  function scrollableInModal(target, mask) {
    const arr = [];
    let el = target && target.nodeType === 1 ? target : target && target.parentElement;
    while (el && el !== mask) {
      const cs = getComputedStyle(el);
      const oy = cs.overflowY;
      if ((oy === "auto" || oy === "scroll" || oy === "overlay") && el.scrollHeight > el.clientHeight + 1) {
        arr.push(el);
      }
      el = el.parentElement;
    }
    return arr;
  }
  function modalCanScroll(target, mask, dy) {
    const scrollers = scrollableInModal(target, mask);
    if (!scrollers.length) return false;
    return scrollers.some((sc) => {
      const max = sc.scrollHeight - sc.clientHeight;
      if (max <= 1) return false;
      return dy > 0 ? sc.scrollTop < max - 0.5 : sc.scrollTop > 0.5;
    });
  }
  // 任意 modal-mask 的 hidden 属性变化时同步锁定状态（覆盖全部现有及后续弹窗）
  new MutationObserver(syncModalScrollLock).observe(document.body, {
    attributes: true, attributeFilter: ["hidden"], childList: true, subtree: true,
  });
  syncModalScrollLock();
  // 滚轮：在弹窗内滚到边界、或鼠标位于弹窗外遮罩上时，阻止继续传递到外层页面
  document.addEventListener("wheel", (e) => {
    const mask = openMaskOf(e.target);
    if (!mask || !e.deltaY) return;
    if (!modalCanScroll(e.target, mask, e.deltaY)) e.preventDefault();
  }, { passive: false, capture: true });
  // 触摸：移动端同样阻止滚动穿透
  let touchY = 0;
  document.addEventListener("touchstart", (e) => {
    if (e.touches && e.touches.length === 1 && openMaskOf(e.target)) touchY = e.touches[0].clientY;
  }, { passive: true, capture: true });
  document.addEventListener("touchmove", (e) => {
    const mask = openMaskOf(e.target);
    if (!mask || !e.touches || e.touches.length !== 1) return;
    const dy = touchY - e.touches[0].clientY;
    if (!dy) return;
    if (!modalCanScroll(e.target, mask, dy)) e.preventDefault();
  }, { passive: false, capture: true });
})();
