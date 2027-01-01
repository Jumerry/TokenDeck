# WorkBuddy 系列功能清单与实现说明

> 文档更新时间：2026-12-31
> 适用范围：TokenDeck 中的 WorkBuddy 系列四端，即 `workbuddy`、`workbuddy_ai`、`codebuddy_cn`、`codebuddy`。
> 文档定位：说明“有哪些功能、每个模块怎么做、数据存在哪里、失败如何回滚、与 Cockpit 的边界是什么”，用于开发、联调、验收和后续维护。本文不记录任何真实账号、token 或设备密钥。

## 1. 范围与总览

WorkBuddy 系列在 TokenDeck 中统一归入 `workbuddy` 平台家族，内部再分为四个可独立操作的平台端：

| 平台 ID | 展示名 | 客户端类型 | 本地账号来源 | 账号切换 | 会话迁移 |
|---|---|---|---|---|---|
| `workbuddy` | WorkBuddy 国内版 | 桌面端 | 本机登录文件 + 本工具账号库 | 支持 | 支持 |
| `workbuddy_ai` | WorkBuddy 国际版 | 桌面端 | 本机登录文件 + 本工具账号库 | 支持 | 支持 |
| `codebuddy_cn` | WorkBuddy Code 国内版 | IDE | `state.vscdb` / 共享登录文件 + 本工具账号库 | 支持 | 支持 |
| `codebuddy` | WorkBuddy Code 国际版 | IDE | `state.vscdb` / 共享登录文件 + 本工具账号库 | 支持 | 支持 |

核心功能可以归纳为 10 个模块：

1. 账号读取与身份合并
2. 账号新增、导入、导出与平台互转
3. token 续期、失效标记、客户端回写与 Token Keeper
4. 额度、套餐与业务用量
5. 每日签到、自动签到与签到历史
6. 账号切换与客户端登录态写入
7. 本地会话同步、备份、回滚与会话管理
8. 多实例管理
9. 云端模型列表、免费额度与模型探活
10. 总览展示、账号元数据、本地服务安全与加密存储

### 1.1 统一账号身份

WorkBuddy 系列统一使用 `(uid, enterprise_id)` 作为账号身份：

- 个人租户：`dedupe_key = uid`，本地卡片 ID 为 `<platform>_local_<uid>`。
- 企业租户：`dedupe_key = uid@<enterprise_id>`，本地卡片 ID 为 `<platform>_local_<uid>@<enterprise_id>`。
- 同一 UID 下的不同企业租户可以同时存在，不会互相覆盖。
- 账号读取、合并、去重、OAuth、重新授权、导入、平台互转、切号、当前账号判定、备注/标签、签到状态和统计都优先按 UID + 企业租户精确匹配。
- 只有接口本身没有提供租户信息时，才使用 UID 兼容逻辑；不会把已知的不同租户当成同一账号。

这样的身份模型解决三个典型问题：

- 同一 UID 切换个人租户和企业租户时，不会把两个登录态混写。
- 本机只读账号、导入账号、OAuth 账号和互转账号可以按同一身份合并，同时保留各自来源。
- 切号后的卡片 ID 变化不会导致备注、标签、额度摘要和签到状态丢失。

### 1.2 Cockpit 对齐口径

TokenDeck 是独立实现，**运行时不需要 Cockpit 安装或在线可用**。本项目在以下核心行为上按 Cockpit 的语义对齐：

- WorkBuddy 桌面端 `$wbEncrypted` 登录态与 WorkBuddy Code `state.vscdb` / safeStorage 登录态格式。
- 刷新失效判定、失效后拒绝切号、成功刷新后回写客户端。
- 额度与签到接口域名、PackageCode 套餐识别、签到状态码和终止失败判断。
- 显式切号的校验 → 停止客户端 → 备份 → 写入 → 回读 → 会话同步 → 重启流程。
- 会话迁移范围、工作区索引去重、本地空间同键复用、数据库归属重映射、CodeBuddy Catalog 迁移。
- 切号与会话同步的 journal、失败回滚和崩溃后遗留任务恢复机制。
- 账号敏感字段的加密存储语义（AES-256-GCM）。
- 模型列表、免费额度、临时会话探测和临时会话清理。

TokenDeck 与 Cockpit 仍有实现层面的结构差异，不能称为“字节级完全相同”：

- TokenDeck 使用 Python + 本地 HTTP 服务 + SQLite；Cockpit 使用 Rust/Tauri + 自己的账号文件和 vault 格式。
- TokenDeck 的 token 存储在 SQLite 中，以 AES-256-GCM 加密为 `enc:v1:...`；Cockpit 使用独立加密账号文件。
- TokenDeck 额外提供自动签到、定时额度刷新、Token Keeper、后台会话同步 watcher、平台互转、本机导入和浏览器管理界面。
- 多实例当前只覆盖 `workbuddy`、`codebuddy_cn`、`codebuddy`，不包含 `workbuddy_ai`。
- WorkBuddy ↔ WorkBuddy Code 账号互转当前仅支持 `workbuddy` ↔ `codebuddy_cn`，不是四端任意互转。

详细对齐结论见第 8 节。

## 2. 平台、目录与接口矩阵

### 2.1 登录与业务域名

| 平台 ID | 登录 / 授权主域 | 业务 API 主域 | 签到主域 | token 刷新接口 |
|---|---|---|---|---|
| `workbuddy` | `www.workbuddy.cn` | `copilot.tencent.com` | `www.codebuddy.cn` | `https://www.workbuddy.cn/v2/plugin/auth/token/refresh`，`source=plugin` |
| `workbuddy_ai` | `www.workbuddy.ai` | `www.workbuddy.ai` | `www.workbuddy.ai` | `https://www.workbuddy.ai/v2/plugin/auth/token/refresh`，`source=plugin` |
| `codebuddy_cn` | `www.codebuddy.cn` | `copilot.tencent.com` | `www.codebuddy.cn` | `https://copilot.tencent.com/v2/plugin/auth/token/refresh`，`source=ide-main` |
| `codebuddy` | `www.codebuddy.ai` | `www.codebuddy.ai` | `www.codebuddy.ai` | `https://www.codebuddy.ai/v2/plugin/auth/token/refresh`，`source=ide-main` |

业务接口还包括：

- 资源额度：`/v2/billing/meter/get-user-resource`
- 签到状态：`/v2/billing/meter/checkin-activity-status`，失败时回退 `/v2/billing/meter/checkin-status`
- 每日签到：`/v2/billing/meter/daily-checkin`
- 资源汇总：`/billing/meter/get-user-resource-summary`
- 最近积分消耗、企业用量、支付方式和用量提醒接口由 `wb.py` 中的业务调用封装。

### 2.2 本地客户端文件

| 平台 | 主要本地登录态 | 兼容来源 |
|---|---|---|
| `workbuddy` | `~/.workbuddy/auth/workbuddy-desktop.info` | 旧共享登录文件、`.info.bak`、桌面实例文件 |
| `workbuddy_ai` | `~/.workbuddy-ai/auth/workbuddy-desktop-ai.info` | 旧 `workbuddy-desktop.info`、旧共享登录文件、桌面实例文件 |
| `codebuddy_cn` | `CodeBuddy CN/User/globalStorage/state.vscdb` 与共享 `Public/auth` 登录文件 | `WorkBuddy Code CN` 用户目录、旧版会话文件 |
| `codebuddy` | `CodeBuddy/User/globalStorage/state.vscdb` 与共享 `Public/auth` 登录文件 | 旧版 `CodeBuddyExtension` 数据、旧登录文件 |

桌面端的共享登录目录位于 `CodeBuddyExtension/Data/Public/auth`，实现兼容以下文件：

- 国内 Code：`Tencent-Cloud.genie-ide-cn@codebuddycn.info`、`Tencent-Cloud.coding-copilot.info`
- 国际 Code：`Tencent-Cloud.genie-ide.info`

桌面端如果检测到实例文件、`.migrated` 或 `.logged-out` 标记，只读实例登录文件，不回退共享目录旧副本，避免登出或迁移后把旧身份“复活”。

### 2.3 模块与源码位置

| 模块 | 主要文件 | 职责 |
|---|---|---|
| 平台常量、本地读取、续期、额度、签到 | `wooldash/wb.py` | 四端平台配置、账号真相源合并、业务 API 封装、签到和失效标记 |
| 桌面端登录加解密 | `wooldash/wb_desktop_crypto.py` | `$wbEncrypted` / `WBEV1` / `sym-v1` 解密与重加密 |
| 桌面端切号 | `wooldash/wb_switch.py` | WorkBuddy 国内/国际版切号、备份、回滚、会话触发 |
| Code 登录与切号 | `wooldash/codebuddy_switch.py` | `state.vscdb`、safeStorage、共享登录文件、Code 会话同步 |
| 统一切号入口 | `wooldash/account_switch.py` | 按平台分发切号请求，处理不支持平台的明确提示 |
| 会话迁移 | `wooldash/wb_session_sync.py` | WorkBuddy 文件/数据库/Catalog 迁移、去重、journal、回滚 |
| 会话面板 | `wooldash/sessions.py` | 会话列表、重绑、删除、空白清理、多实例来源汇总 |
| OAuth 与 token 添加 | `wooldash/oauth_login.py` | 四端 OAuth 登录、轮询、重新授权、token 添加、失效账号镜像 |
| 导入与导出 | `wooldash/transfer.py` | 本机导入、Cockpit 导入、JSON 导入导出、凭据转换 |
| 平台互转 | `wooldash/convert.py` | 国内桌面端与国内 Code 的凭据覆盖层 |
| 账号存储与加解密 | `wooldash/store.py`、`wooldash/token_vault.py` | SQLite 表、旧库迁移、加密字段的透明读写 |
| 托管账号与签到配置 | `wooldash/accounts.py`、`wooldash/scheduler.py` | 托管账号、随机签到窗口、重试、日志、旧配置迁移 |
| 定时刷新 | `wooldash/platform_refresh.py` | 配额刷新频率、账号刷新频率、后台 tick |
| Token Keeper | `wooldash/token_keeper.py` | 后台 OAuth token 保活、退避、并发控制 |
| 多实例 | `wooldash/instances.py` | 实例配置、启动/停止、绑定、删除、路径安全 |
| 模型探测 | `wooldash/model_probe.py` | 云端模型、免费额度、临时会话 JSON-RPC 探测 |
| 总览与当前账号 | `wooldash/report.py` | 平台家族汇总、当前账号判定、最近使用排序、统计 |
| 前端交互 | `web/app.js`、`web/index.html`、`web/app.css` | 打开/切号、导入、设置、会话、实例、模型探测等入口 |
| 本地服务 | `wooldash/server.py` | `127.0.0.1` HTTP 服务、API 路由、同源与 session token 校验 |

## 3. 功能清单总表

| 编号 | 功能 | 适用端 | 用户入口 / API | 主要实现 |
|---|---|---|---|---|
| F01 | 读取本机当前登录账号 | 四端 | 自动扫描 | `wb.read_accounts`、`wb._local_client_accounts` |
| F02 | 本工具账号库与本机账号合并去重 | 四端 | 自动合并 | `wb._merge_accounts` |
| F03 | OAuth 新增账号与重新授权 | 四端 | 添加账号 / 重新授权 | `oauth_login.start_login/poll_login` |
| F04 | 粘贴 Access Token 添加账号 | 四端 | 添加账号 → token | `oauth_login.add_with_token` |
| F05 | 从本机导入账号 | 四端 | 添加账号 → 本机导入 | `transfer` 本机导入流程 |
| F06 | 从 Cockpit 导入账号 | 四端 | 添加账号 → Cockpit 导入 | `transfer.import_from_cockpit` |
| F07 | JSON 导入与导出 | 四端 | 添加账号 / 平台设置 | `transfer.import_payload`、导出接口 |
| F08 | 国内桌面端 ↔ 国内 Code 账号互转 | 两端 | 平台设置 | `convert.py` |
| F09 | 自动续期与并发保护 | 四端 | 后台/业务调用 | `wb._ensure_token` |
| F10 | 失效标记与重新授权提示 | 四端 | 自动/任务 | `wb`、`scheduler`、`report` |
| F11 | 刷新后回写客户端 | 四端 | 自动 | `wb_switch`、`codebuddy_switch.sync_refreshed_login` |
| F12 | 手动刷新凭据 | 四端 | `/api/accounts/refresh-token` | `wb.refresh_account_token` |
| F13 | Token Keeper 后台保活 | 四端 | 平台设置 | `token_keeper.py` |
| F14 | 资源额度与套餐识别 | 四端 | 账号卡片 / 手动刷新 | `cockpit.wb_resource_quotas`、`wb.summarize_quota` |
| F15 | 最近积分消耗、企业用量等业务查询 | 四端 | 账号详情 | `wb.fetch_*` |
| F16 | 额度预警 | 四端 | `/api/quota-alert/*` | `wb.quota_alert_config`、`wb.run_quota_alert_if_needed` |
| F17 | 配额与账号状态定时刷新 | 四端 | 平台设置 | `platform_refresh.py` |
| F18 | 签到状态查询 | 四端 | 刷新签到状态 | `wb.status_for` |
| F19 | 手动与自动每日签到 | 四端 | 单账号/整平台/自动任务 | `wb.checkin_account`、`scheduler.py` |
| F20 | 四端签到 UID 去重 | 四端 | 自动任务 | `scheduler.run_ro_all` |
| F21 | 签到日志、历史与旧版迁移 | 四端 | 平台设置 / 历史 | `store.checkin_logs`、`checkin_migration.py` |
| F22 | 卡片「打开」即切换并启动客户端 | 四端 | 卡片「打开」 | 前端 `openAccount`、`account_switch.switch_account` |
| F23 | WorkBuddy 桌面端切号 | 两端 | `/api/accounts/switch` | `wb_switch.switch_account` |
| F24 | WorkBuddy Code 切号 | 两端 | `/api/accounts/switch` | `codebuddy_switch.switch_account` |
| F25 | 切号登录态备份、回读校验与失败回滚 | 四端 | 自动 | 两个 switch 模块、journal |
| F26 | 切号后卡片元数据迁移与最近使用 | 四端 | 自动 | `store.migrate_account_identity`、`touch_account_recency` |
| F27 | 上一下来源 → 目标账号会话同步 | 四端 | 自动 / 手动同步 | `wb_session_sync.sync_after_switch` |
| F28 | WorkBuddy 文件与数据库会话迁移 | WorkBuddy 两端 | 自动 | `wb_session_sync.py` |
| F29 | WorkBuddy Code Catalog 会话迁移 | Code 两端 | 自动 | `wb_session_sync.py` |
| F30 | 置顶会话、旧版 vscdb 与侧栏快照同步 | 四端 | 自动 | `wb_session_sync.py` |
| F31 | 会话同步事务、备份、回滚与崩溃恢复 | 四端 | 自动 | `_TransferBackup`、journal |
| F32 | 会话面板：浏览、打开、重绑、删除、空白清理 | 四端 | 平台设置 → 会话 | `sessions.py`、`web/app.js` |
| F33 | 多实例创建、启动、停止、绑定与删除 | `workbuddy`、`codebuddy_cn`、`codebuddy` | 平台设置 → 实例 | `instances.py` |
| F34 | 云端模型列表与免费额度 | 四端 | 账号详情 → 模型探测 | `model_probe.py` |
| F35 | 临时会话模型探活 | 四端 | 账号详情 → 模型探测 | `model_probe.probe_model` |
| F36 | 平台家族总览与当前账号标记 | 四端 | 首页 / WorkBuddy 系列 | `report.build_overview` |
| F37 | 账号备注、标签、隐藏、批量移除 | 四端 | 账号卡片菜单 | `store.account_meta`、`hidden_ro_accounts` |
| F38 | 最近使用排序 | 四端 | 自动 | `store.account_recency` |
| F39 | 敏感凭据加密存储与旧库迁移 | 四端 | 自动 | `token_vault.py`、`store.py` |
| F40 | 本地服务同源、Host 与 session token 校验 | 所有平台 | 自动 | `server.py` |

## 4. 详细功能模块

### 4.1 账号读取、合并与缓存

#### 4.1.1 账号真相源

`wb.read_accounts(platform)` 按以下顺序收集账号：

1. **官方客户端本机登录**
   - 桌面端读取历史 `.info` 文件或桌面实例文件。
   - Code 端优先通过 `codebuddy_switch._read_session()` 读取 `state.vscdb` 加密会话，再合并共享登录文件。
   - 同时兼容旧版扁平 token、嵌套 `auth/session/data`、裸 token 和列表结构。
   - 解析 UID、企业 ID、企业名、昵称、邮箱、套餐、domain、access/refresh token、过期时间、刷新时间、`auth_raw` 和 `profile_raw`。
2. **本工具账号库**
   - `imported_accounts` 保存导入、OAuth、JSON、互转和本地快照账号。
   - 来源为 `convert` 的覆盖层账号按原平台同步凭据。
   - 数据库中的敏感字段通过 `token_vault` 透明解密。
3. **Cockpit 导入**
   - 只在用户明确打开「从 Cockpit 导入」或预览时读取。
   - 不在后台持续读取 Cockpit，也不改写 Cockpit 的账号文件。

#### 4.1.2 合并与冲突处理

`wb._merge_accounts()` 以 `(uid, enterprise_id)` 为合并键：

- 同一个账号有多个来源时，选择登录态更新鲜的一条作为主凭据。
- 保留本地只读账号的卡片 ID、套餐、企业信息、原始会话快照和来源类型。
- 旧的数据库副本不会覆盖客户端刚刷新过的 token。
- 已知不同企业租户不会合并；只有身份信息缺失时才走兼容匹配。
- 合并结果只用于展示和业务读取，不回写客户端文件；只有用户触发刷新、切换或导入时才可能写库或写客户端。

#### 4.1.3 缓存与失效

- 账号读取默认缓存 20 秒，`force=True` 强制重新读取。
- `wb.clear_cache()` 清理账号、本地登录文件、`state.vscdb` 和派生解析缓存。
- 导入、OAuth 完成、手动刷新、切号和会话同步后会主动清缓存。
- `state.vscdb` 读取根据 DB、WAL、SHM 的修改时间和大小做签名缓存，避免频繁解密同一文件。
- 只读本机账号不会被工具自行“续期后写回”；它们只跟随客户端的真实登录态。

#### 4.1.4 登录文件加密与读取边界

- WorkBuddy 桌面端新版登录字段使用 `$wbEncrypted`，通过 `wb_desktop_crypto.py` 解密。
- 密钥从已安装的官方客户端只读派生，只缓存于内存，不落盘。
- 支持 `WBEV1`、`sym-v1` 等信封。
- 遇到未知加密字段时拒绝猜测覆盖，避免破坏客户端登录态。
- 符号链接路径会被拒绝；写入使用临时文件 + 原子替换。

### 4.2 新增、导入、导出与平台互转

#### 4.2.1 OAuth 登录与重新授权

实现：`wooldash/oauth_login.py`。

流程：

1. 前端调用 `/api/accounts/oauth/start`，后端按平台选择 auth/state/profile/登录域名。
2. 生成登录会话并修饰登录 URL（校验域名、注入 `loginSessionId`）。
3. 浏览器完成官方授权后，后端每 2 秒轮询 token，登录会话 TTL 为 600 秒。
4. 解析 access token、refresh token、UID、企业、套餐、profile、过期时间和刷新有效期。
5. 写入 `imported_accounts` 覆盖层，保存 `auth_raw` / `profile_raw`，同步刷新额度和平台列表。
6. 成功后清除旧的 `reauth_required` 标记；失败或取消时清理 pending 状态。

重新授权额外规则：

- 目标账号已有卡片时，返回的 UID + 企业租户必须与原卡片一致，否则拒绝覆盖。
- 成功后沿用原卡片 ID；无法确认身份时不允许把另一租户授权写入旧卡片。
- 成功后尝试恢复同 UID + 同租户、当前处于失效状态的其他 WorkBuddy 端账号。恢复前会用新 token 调用额度接口验证，验证通过才写覆盖层。
- 健康的其他端账号不会被镜像覆盖，也不会仅因 OAuth 自动新建其他平台账号。

#### 4.2.2 粘贴 Access Token

实现：`wb.build_login_from_token()`、`oauth_login.add_with_token()`。

做法：

- 读取用户粘贴的 token，不进行会改变原值的拆分或拼接。
- 用 token 请求用户信息，确认账号身份并构建标准登录对象。
- 通过统一保存逻辑写入账号库和原始会话快照，随后刷新额度。
- token 缺失、用户信息请求失败或身份无法确认时明确报错，不写入半成品账号。

#### 4.2.3 从本机导入

入口：添加账号 → 本机导入。

- 列出当前官方客户端可识别的账号，并按 UID + 企业租户分组。
- 支持勾选导入；导入后写入本工具账号库，来源标记为 `local_import`。
- 导入保存完整登录态、`auth_raw` / `profile_raw`、套餐、企业信息和可识别的刷新时间。
- 如果本工具已有同身份且更新鲜的有效账号，保留库内较新的副本，不用旧本机副本回退。
- 本机只读登录仍继续用于展示客户端当前状态；导入不会改写官方客户端。

#### 4.2.4 从 Cockpit 导入

入口：添加账号 → Cockpit 导入（只有用户主动操作时执行）。

流程：

1. 读取 Cockpit 账号索引与加密账号文件，展示可导入账号及状态。
2. 用户勾选后按精确账号 ID 导入；没有精确 ID 时才使用 UID 兼容回退。
3. 同 UID 不同租户按企业租户分别处理，不相互覆盖。
4. Cockpit ID 与本工具已有 ID 冲突时添加 `@enterprise_id` 后缀。
5. 对本工具已有的有效 OAuth 登录进行保护，不用较旧的 Cockpit 快照覆盖。
6. 导入完成后落库、清理缓存、刷新额度和列表。

#### 4.2.5 JSON 导入与导出

入口：添加账号 → JSON 导入；平台设置中的导出。

- 导入支持平铺字段、嵌套 `auth_raw` / `profile_raw`、多租户账号和只有元数据没有凭据的快照。
- 导入按 UID + 企业租户合并和去重，元数据与凭据分开处理。
- 导出可选择脱敏或明文；脱敏会递归清空嵌套的 access token、refresh token、密码和敏感字段。
- 导入只写本工具账号库，不会直接改官方客户端或 Cockpit 文件。

#### 4.2.6 国内桌面端与国内 Code 互转

实现：`wooldash/convert.py`。

- 当前配对只有 `workbuddy ↔ codebuddy_cn`。
- 以来源平台账号为源，按 `(uid, enterprise_id)` 在目标平台生成 `convert` 覆盖账号。
- 同步 token、过期时间、企业、套餐、原始会话和账号类型字段。
- 覆盖层跟随来源账号 token 更新，不会写入另一个客户端文件。
- 不改变来源账号；不是全四端任意互转。

#### 4.2.7 账号元数据迁移

切号、导入或 OAuth 导致卡片 ID 变化时：

- 备注、标签、额度摘要、签到状态、最近使用时间会迁移到新卡片 ID。
- 迁移按平台和账号精确匹配，避免同 UID 多租户之间串数据。
- 同身份已有数据时保留较新的额度/签到结果，不把旧状态覆盖回来。

### 4.3 token 生命周期

#### 4.3.1 自动续期

实现：`wb._ensure_token()`。

- 距离过期不足 120 秒视为临期。
- 依次处理：
  1. `convert` 互转账号先从来源平台同步最新凭据；
  2. 本机只读账号重新读取客户端登录文件，不自行刷新 refresh token；
  3. 账号库账号在刷新前先采纳客户端同 UID + 同租户更新鲜的登录态；
  4. 仍需要时调用对应平台 refresh 接口；
  5. 成功后写回 SQLite，并同步更新 `auth_raw` / `profile_raw` 中的 token、过期时间和刷新时间。

并发控制：

- 进程内刷新锁保证同一时刻不会并发轮换 token。
- 同账号短时间有强制刷新冷却，重复请求尽量复用刚获得的结果。
- 目标账号刷新前先检查客户端是否已有更新鲜登录态，避免用旧 refresh token 顶掉客户端刚轮换的新 token。

#### 4.3.2 失效判定与恢复

以下情况视为授权失效并写入 `reauth_required`：

- 平台返回 `12153`
- `invalid grant`
- refresh revoked / expired / invalid
- 明确的 401/403 鉴权失败和登录失效文案

网络超时、5xx、临时服务异常不会把账号标成失效。

- 失效账号切号前会被拒绝，并提示重新授权。
- 成功刷新、采纳客户端有效登录、业务接口明确成功或手动检查恢复后，会清除失效标记。
- 签到和额度查询遇到鉴权失败时，只标记对应账号，不影响同平台其他账号。

#### 4.3.3 刷新后回写客户端

账号库刷新 token 后，如果本机客户端仍在使用同一 UID + 同租户的旧 access/refresh token：

- 桌面端调用 `wb_switch` 的登录态构造逻辑重写登录文件。
- Code 端调用 `codebuddy_switch.sync_refreshed_login()` 写入 `state.vscdb` 与共享登录文件。
- Code 国内端同时同步已安装的 VS Code / JetBrains 扩展 secret；扩展回写不依赖桌面 `state.vscdb`，桌面数据库缺失时仍会独立执行。
- 扩展刷新回写严格要求旧 access token / refresh token 与账号库记录一致；缺少旧 token 依据时 fail-closed，不会盲写其他账号会话。
- 多实例绑定切号只更新实例目录，不触碰 VS Code / JetBrains 的全局扩展登录态。
- 写入前备份，写入后回读校验；失败尝试恢复原文件。
- 如果客户端已经自行轮换到更新 token，则跳过回写，避免覆盖。
- 回写失败不会丢弃账号库中已经成功刷新并加密保存的新 token，但会记录失败原因。

#### 4.3.4 手动刷新凭据

接口：`POST /api/accounts/refresh-token`。

对齐 Cockpit 的刷新语义：

1. 先用现有 access token 查询额度，不无谓轮换 refresh token。
2. 只有额度查询被 401/403 拒绝时，才调用续期接口并重新查询一次。
3. 已标记 `reauth_required` 的账号只先用现有 access token 查询；查询成功则解除失效标记，不重复消耗可能已经吊销的 refresh token。
4. 刷新成功后把额度明细写回 `accounts.quota` 与套餐信息。
5. 网络失败或临时异常保留旧额度缓存，只更新错误状态和检查时间。
6. 批量刷新每平台并发上限为 5，按账号收集成功、失效、失败结果。

#### 4.3.5 Token Keeper

实现：`wooldash/token_keeper.py`，接口 `/api/token-keeper/config|status|run`。

- 默认后台 tick 60 秒，应用启动后延迟 5 分钟开始。
- 每平台每轮最多刷新 3 个账号。
- 活跃扫描间隔 60 秒；空闲时 WorkBuddy 5 分钟扫描一次，其他平台 10 分钟扫描一次。
- 没有 `lastRefreshTime` 时只在到期前 15 分钟刷新，避免无谓轮换。
- 有刷新记录时根据平台周期和抖动安排常规刷新。
- 失败退避 15 分钟，同账号冷却 30 秒。
- `reauth_required` 账号跳过，等待用户重新授权。
- `source=local` 的只读账号不调用 refresh token 轮换，不会因客户端文件未变化被误记为刷新失败。
- 桌面客户端正持有当前会话时跳过并发轮换，避免与客户端同时使用同一个 refresh token。
- 状态接口返回运行状态、下一次计划、最近结果和历史记录。
- 配置布尔值严格解析，避免字符串 `"false"` 被误当成启用。

### 4.4 额度、套餐与业务用量

#### 4.4.1 资源额度

实现：`cockpit.wb_resource_quotas()`、`cockpit._wb_resource_fetch()`、`wb.summarize_quota()`。

- 普通账号调用 `/v2/billing/meter/get-user-resource`，请求体携带 `PageNumber`、`PageSize=100`、`ProductCode=p_tcaca`、`Status=[0,3]` 与到期时间范围。
- 企业租户走 `/v2/billing/meter/get-enterprise-user-usage`，把 `limit_num / used_num / cycle_*` 响应包装成同一套资源结构；额度查询、定时刷新和新增账号链路都使用该结果。
- 有效资源过滤对齐 Cockpit：`Status=0/3` 或 `Unlimited=true` 视为有效；过期、未知状态且非不限量的资源不参与余额、套餐与积分分组计算。
- 逐条解析资源记录，计算剩余量、总量、到期时间和重置时间，避免只用聚合字段造成偏差。
- 根据 `PackageCode` 识别免费包、体验包、月度/年度套餐、专业版、企业版等。
- 按月包汇总展示，保留每个资源项的明细。
- 请求失败时保留上一次余额明细，只更新 `status`、`error`、`checked_at`。
- 鉴权失败标记 `invalid`；网络/临时错误标记 `error`；成功结果清除旧失效原因。

#### 4.4.2 手动刷新额度

接口：`POST /api/ro/refresh`、`POST /api/accounts/credits/refresh`。

- 单账号刷新额度，并同步刷新签到状态。
- 刷新前按需要续期；刷新后写回平台缓存和账号摘要。
- 失败不改写已有余额明细，只更新错误状态。

#### 4.4.3 其他业务用量查询

账号详情支持：

- 最近积分消耗
- 企业用量
- 支付方式
- 用量提醒 / dosage notify

这些查询都通过 `wb.py` 的平台业务请求封装，使用统一的 host、header、超时和错误脱敏逻辑。

`profile_raw`、`quota_raw`、`usage_raw`、`dosage_notify` 和 `payment_type` 随账号上下文持久化。OAuth、本机导入、自动额度刷新和手动刷新统一调用 `refresh_account_context()`，不会只在“粘贴 token 新增”时补齐资料。

#### 4.4.4 额度预警

实现：`wb.quota_alert_config()`、`wb.run_quota_alert_if_needed()`。

- 配置包含 `enabled` 和 `threshold`（0–100），布尔值严格解析。
- 剩余额度低于阈值，或平台用量通知不是 `USAGE_NORMAL` 时记录提醒。
- 同一平台 + 账号 600 秒内不会重复提醒。
- 提醒历史最多保留最近 50 条。
- 接口：`/api/quota-alert/config`、`/api/quota-alert/list`、`/api/quota-alert/clear`、`/api/quota-alert/run`。

#### 4.4.5 定时刷新

实现：`wooldash/platform_refresh.py`。

- 每平台两项独立频率：
  - `quota_minutes`：配额刷新
  - `account_minutes`：账号状态刷新
- 0 表示关闭；其他值允许 1–10080 分钟；默认 10 分钟 / 1 分钟。
- 后台每 5 秒 tick，修改频率后重新计算下一次执行时间。
- 同平台同类型使用 `_INFLIGHT` 防重复并发。
- 配额刷新完成后运行额度预警。
- 提供立即刷新、状态查看和下次执行时间展示。

#### 4.4.6 积分分组、套餐与临期积分

实现：`cockpit._wb_plan_info()`、`cockpit._wb_credit_groups_payload()`。

- 按 `planBase`、`planBonus`、`benefit`、`addon` 四组聚合有效资源，输出总额、剩余、已用、占比、到期/重置时间与积分包明细。
- `planBase` 按 Cockpit 的套餐优先级选主包，再按“有余额优先、总额优先”排序，避免多张基础包重复计数。
- WorkBuddy AI 套餐识别覆盖 `SubscriptionPackageName/Code`、`IsPaidUser`、`editionType`、Ultimate / Enterprise / Team、Buddy One VIP、Pro-Trial 与每日重置语义。
- 临期统计只覆盖会真实过期的 `benefit` / `addon`；`expiring_soon` 使用 24 小时窗口，`expiring_packages` 输出包级明细与最近未来到期时间。
- 只读账号详情按分组展示积分与 24 小时临期积分；套餐徽章消费后端 `plan_style`。

#### 4.4.7 分页积分包与最近消耗

- `wb.fetch_credit_packages()` 按付费包 / 免费与活动包分别调用分页接口，支持当前包与过期包、页码、`TotalCount` / `hasMore` 和本地化展示。
- `wb.fetch_recent_credit_usage()` 查询最近 30 天消耗，并携带 Cockpit 要求的 `X-Client-Platform: workbuddy` 请求头。
- 接口通过 `/api/accounts/usage/packages` 与 `/api/accounts/usage/recent` 暴露，前端额度详情支持继续加载分页结果。

### 4.5 每日签到

#### 4.5.1 签到状态查询

实现：`wb.status_for(platform, account)`。

1. 先请求 `/v2/billing/meter/checkin-activity-status`。
2. 失败时回退 `/v2/billing/meter/checkin-status`。
3. 兼容布尔值、0/1、字符串以及 camelCase 字段。
4. 统一返回 `active`、`today_checked_in`、今日积分、连续天数、奖励、`is_streak_day`、`next_checkin_in` 等字段。

WorkBuddy AI 特殊处理：

- `code=1001` 视为今日已签到。
- `code=1002/1003` 视为终止失败，不再继续重试。
- 签到接口返回 401 时，再探测 `/billing/meter/get-user-resource-summary`，区分“仅缺少官方客户端标识”和“token 确实失效”。

#### 4.5.2 执行签到

实现：`wb.checkin_account()`。

- 状态已经是今日已签 → 返回 `already_checked`。
- 活动未开放 → 返回 `inactive`。
- 否则调用 `/v2/billing/meter/daily-checkin`。
- 成功返回积分、连续天数、奖励、下次签到时间。
- 普通业务失败与鉴权失效分开；401/403 或登录失效文案标记 `invalid`。
- 所有对外错误信息对 token、JWT、Bearer 和敏感键值做脱敏。

#### 4.5.3 状态持久化

实现：`wb.persist_status()`。

- 明确鉴权失败才写 `invalid`。
- 成功的业务查询可以清除旧失效标记。
- 当天本工具已签到成功时，后续刷新状态不会把 `success` 覆盖成 `already_checked`。
- 只有接口明确返回“今日未签到”时才清理陈旧签到状态。
- 状态按平台 + 账号 + 日期保存，跨平台同账号 ID 不混淆。

#### 4.5.4 自动签到调度

实现：`wooldash/scheduler.py`、`wooldash/accounts.py`。

- 全局配置默认启用，签到窗口为 08:30–10:30（510–630 分钟）。
- 每个账号按日期分配随机执行分钟，避免同一时刻集中请求。
- 默认不设次数上限（`max_retries=0`），按 5 → 10 → 20 → 40 → 60 分钟指数退避，持续到成功、终态或跨日；用户可设 1–10 次作为显式上限。
- `invalid` 和终止失败当天停止重试。
- WorkBuddy 四端的 `inactive` 可在窗口内继续等待。
- `inactive` 到达窗口结束时间后停止等待；普通瞬时失败按 Cockpit 的按日退避语义继续。
- 手动整平台签到走 `wb.checkin_platform()` 线程池，最多 8 个并发。
- 自动批量任务走 `scheduler.run_ro_all()`，串行编排并同步最终列表，避免互相覆盖状态。

跨 WorkBuddy 四端去重：

- 自动签到任务按 UID 判断：任一端今日已经成功签到，其余端本轮跳过。
- 某一端失败不会阻断其它端继续尝试。
- 账号展示与账号身份仍按 UID + 企业租户区分；签到任务的 UID 去重是为了避免同一官方账号在多个 WorkBuddy 客户端重复领取。

#### 4.5.5 签到日志与历史

- `checkin_logs` 记录平台、账号、日期、状态、积分、消息和时间。
- 成功日志按平台 + 账号 + 日期去重，重复执行不产生多条成功记录。
- 历史接口按平台过滤，合并：
  - 本工具签到日志
  - 本机只读签到状态
  - Cockpit 历史（最近 14 天）
- 提供清空本工具签到日志的接口。
- `checkin_migration.py` 将旧签到配置和旧日志迁移到新结构，按内容指纹去重，重复执行不会重复写入。

### 4.6 账号切换

#### 4.6.1 统一入口与前端行为

- 不提供独立的“切换到账号”按钮。
- 账号卡片只有「打开」按钮：
  - 目标不是当前账号 → 调用 `POST /api/accounts/switch`，切换登录态并启动客户端。
  - 目标已经是当前账号 → 直接打开客户端。
- 统一入口在 `wooldash/account_switch.py`：
  - `workbuddy` / `workbuddy_ai` → `wb_switch.switch_account`
  - `codebuddy_cn` / `codebuddy` → `codebuddy_switch.switch_account`
  - 其他平台按各自实现分发
- 不支持切号或只有浏览器 Cookie 的平台会返回明确提示，不会伪造成功。

#### 4.6.2 切换前置校验

四端统一校验：

1. 目标账号必须存在。
2. UID、企业标识等身份字段必须可安全写入。
3. 账号带有 `reauth_required` 时直接拒绝，要求先重新授权。
4. 需要时调用 `_ensure_token()`，确认有可用 refresh token / access token。
5. 读取当前客户端登录态，判断是否已经当前。

“已经是当前账号”的判定：

- WorkBuddy 桌面端：UID + 企业租户 + access token 一致。
- Code 端：按当前会话 UID + 企业租户和 token 综合判断。
- 仅 UID 相同但 token 或企业租户不同，不视为 already current；同账号续期后会重新写入。

#### 4.6.3 WorkBuddy 国内版 / 国际版切号

实现：`wooldash/wb_switch.py`。

一般流程：

1. 解析客户端应用路径和登录文件。
2. 停止目标客户端，避免文件并发写入。
3. 备份现有登录文件、`.logged-out` 标记、旧身份和 `.info.bak`。
4. 如果只在客户端本地存在、尚未入库的来源账号，先保存来源快照。
5. 构建目标会话：
   - 兼容根级 token、`account/auth/accounts/allAccounts` 布局。
   - 优先使用目标账号同 UID + 同租户的 `auth_raw` / `profile_raw`，保留 `scope`、`sessionState`、`pluginEnabled` 和自定义字段。
   - 没有原始快照时，以当前客户端文件为模板构造。
   - 国际版优先采用目标账号自身快照的布局，不混用来源账号布局。
   - 通过 `wb_desktop_crypto.py` 解密模板并按目标账号重新加密。
6. 校验目标登录态，使用期望值比较后原子替换登录文件。
7. 回读验证 UID，清理 `.logged-out`。
8. 启动共享切号 journal，执行会话同步。
9. 迁移卡片元数据、更新最近使用、绑定默认实例、刷新缓存。
10. 重新启动客户端。

来源目标识别补充：

- 正常来源取当前登录文件的 UID。
- `.logged-out` 且主文件缺失时，回退 `.info.bak` 或上次成功切号记录的身份。
- 旧备份不会覆盖更新的当前身份，避免旧快照被误当成会话迁移源。

#### 4.6.4 WorkBuddy Code 国内版 / 国际版切号

实现：`wooldash/codebuddy_switch.py`。

登录态位置：

- `state.vscdb` 中的密钥库条目
- 共享 `Public/auth` 登录文件

加密方式：

- macOS：读取系统 Keychain 中的 CodeBuddy safeStorage 密码并解出会话。
- Windows：通过 DPAPI 处理 safeStorage 本地状态。
- 写入时会按 safeStorage 规则重新加密，并保持数据库和共享登录文件一致。

流程：

1. 读取当前 `state.vscdb` 会话，必要时解密共享登录文件。
2. 如果客户端同 UID + 同租户的凭据比账号库更新，先采纳并写回账号库，避免旧 refresh token 覆盖客户端。
3. 判断是否 already current。
4. 停止客户端。
5. 备份 DB、WAL、SHM 和共享登录文件。
6. 构建目标会话：
   - `codebuddy_cn`：兼容 5.x 原生 `{account, auth, accounts}` 和旧 converted 信封，保留 `scope`、`sessionState`、`pluginEnabled` 等字段。
   - `codebuddy`：使用 `converted: true` 扁平信封和根级 token 字段。
   - 目标 `auth_raw` / `profile_raw` 必须同 UID + 同企业才采用，否则使用当前会话模板。
   - 校正 `genie.auth.deviceReportFingerprint` 到目标 UID。
7. 开启切号 journal，写 `state.vscdb` 与共享登录文件。
8. 回读校验目标 UID。
9. 执行会话同步。
10. 同步已安装的 VS Code / JetBrains 扩展登录态（仅默认实例）：
    - VS Code 使用扩展独立 secret key `Tencent-Cloud.coding-copilot.new.accessToken`。
    - 以既有扩展载荷为底 merge，保留 `craftSettings`、auth 私有字段与原有设置；`accounts[]` 只保留目标账号。
    - JetBrains 只替换目标 Entry，保留 `secret-storage.xml` 内其他插件条目；解析不完整时 fail-closed。
    - 显式多实例绑定不写全局编辑器扩展，避免不同实例互相覆盖。
11. 保存备份（保留最近 5 份切号备份）、迁移元数据、刷新缓存、绑定实例并重启客户端。

#### 4.6.5 失败回滚与资源清理

- 任一步骤失败都会尝试恢复原登录文件、恢复原标记、删除本次新建文件，并重新拉起此前已停止的客户端。
- `state.vscdb` 写入失败会恢复 DB/WAL/SHM 原文件。
- 会话同步失败使用共享 journal 回滚已改动的会话文件、数据库和 Catalog。
- 账号库刷新成功但客户端回写失败时，不回滚账号库中的新 token，只记录提示。
- 失败信息会脱敏，不输出 access/refresh token、JWT 或 session token。

### 4.7 会话同步、备份与回滚

#### 4.7.1 迁移范围

覆盖平台：`workbuddy`、`workbuddy_ai`、`codebuddy_cn`、`codebuddy`。

对齐 Cockpit 的核心语义：

- 显式切号只迁移“切号来源账号 → 目标账号”，不扫描合并所有历史账号。
- `source_uid == target_uid` 时跳过会话迁移；即使企业租户不同也按该语义跳过。
- 自动 watcher 第一次只记录 `last_uid`，不迁移历史；后续检测到 `prev != cur` 才迁移 `prev → cur`。
- 手动“立即同步”只迁移 `last_uid → 当前账号`。
- MiniMax、TRAE 等非 WorkBuddy 系列不迁移会话。
- watcher 只做必要的账号变化检测，不把多个历史账号的会话一次性并入当前账号。

#### 4.7.2 WorkBuddy 桌面端会话文件

目录来源包括：

- `WorkBuddyExtension/Data/<uid>/...` 下的工作区数据
- 旧版 `CodeBuddyExtension/Data` 兼容目录
- 工作区 `index.json`
- `recent.json`
- 会话正文目录
- `check-point`、`file-tree`、`plan-task`、`genie-cache`、`connectors` 等辅助目录

做法：

- 工作区索引按会话 ID 合并，重复条目收敛为一条。
- 同一会话以 `lastMessageAt` 或更新时间较新者为准，旧来源不会覆盖较新的目标会话。
- 会话正文按会话 ID 命名；只在来源较新时备份并原子替换。
- 会话目录使用临时目录 + rename 原子提交。
- 空索引或损坏索引保护：不会拿 0 字节 `index.json` 覆盖有数据的目标；空目标才可初始化，且初始化前先备份。
- 拒绝符号链接路径；Windows 上若来源和目标通过 junction / realpath 指向同一目录，跳过文件层复制，只做数据库归属重映射，防止原地重复。

#### 4.7.3 WorkBuddy 数据库

涉及 `~/.workbuddy/workbuddy.db` 等本地数据库：

- 只迁移活跃的本地会话：`transport='local'`，并排除已删除记录。
- 本地 `spaces` 做同键匹配和复用：
  - 目标已有同键本地空间时，直接复用目标空间。
  - 其余同键来源空间重映射到目标空间。
  - 会话的 `space_id` 同步重映射；孤儿引用置空。
  - 云空间、已删除空间保持原归属。
- 旧版 `codebuddy-sessions.vscdb` 的 `session:*` 记录按 `userId` 重映射。
- 数据库修改前记录 row image，失败时按表/字段恢复仍然等于本次写入值的行，保留并发产生的其它修改。

#### 4.7.4 置顶、侧栏与旧快照

- `storage/user-<uid>-<enterprise_id>/conversations.json`（兼容旧 `user-<uid>`）按精确租户处理。
- 置顶任务按会话 ID 合并去重。
- 合并 `sidebar-list-snapshot.json` 和 `startup-route.json`。
- 记录当前会话，避免切号后客户端恢复错误的当前会话。

#### 4.7.5 WorkBuddy Code Catalog

涉及 `~/.codebuddy/codebuddy.db`：

- 迁移 `conversations.user_id`，并递增 `revision`。
- 迁移 `conversation_runtime_sources` 和 `catalog_applied_events` 的归属。
- 部分迁移只迁移确认可用的会话，不整体搬运辅助记录。
- 更新 `catalog_metadata.head_revision` 为能触发客户端刷新的值。
- 国内/国际版共用 Catalog 时，按各端账号 UID 集合判断归属。
- 运行中的 owner 受保护，另一端不会抢走正在使用的会话。
- 旧版 `codebuddy-sessions.vscdb` 同样做归属迁移。

#### 4.7.6 事务、备份与崩溃恢复

实现：`wb_session_sync.py` 中的 `_TransferBackup` 与 journal。

- 写入每个文件、目录或数据库前先记录原状态和备份。
- 事务日志 `journal.json` 记录步骤、原始状态、备份路径和目标状态。
- 任意步骤失败时逆序恢复数据库、文件、目录并返回 `rolled_back` 与备份路径。
- 正常成功后提交并清理活动 journal，保留业务备份。
- 进程异常退出留下 pending journal 时，切号、手动同步和 watcher 启动会先检查 journal：
  - 通过 PID 和进程启动标记判断是否仍活跃。
  - 非活跃 journal 自动恢复。
  - 活跃 journal 跳过并发同步，避免互相破坏。
- 数据库能构建 post-image 时按行恢复；表结构变化或缺少主键时跳过该表并保留冲突，只有无法构建行信息时才整库快照恢复。
- 备份按保留策略清理，避免无限增长。

#### 4.7.7 会话配置与接口

- 自动同步默认开启，后台 watcher 按平台轮询。
- 支持查询和修改同步开关、立即同步。
- 主要接口：
  - `GET /api/sessions`
  - `GET/POST /api/sessions/sync-config`
  - `POST /api/sessions/sync-now`
  - `POST /api/sessions/open`
  - `POST /api/sessions/rebind`
  - `POST /api/sessions/delete`
  - `POST /api/sessions/delete-workspace`
  - `POST /api/sessions/delete-blank`

#### 4.7.8 会话面板

实现：`wooldash/sessions.py` + 前端会话弹窗。

- 列表覆盖默认目录和所有实例目录，按真实路径去重。
- 支持打开会话、重绑工作区、删除单条、删除整个工作区和清理空白会话。
- 删除前备份数据库和旧版 vscdb。
- 跨 SQLite / vscdb 做事务式删除，并把会话正文目录归档。
- 多实例里同名工作区或同名文件使用唯一目录，避免互相覆盖。
- 云会话不允许本地删除；符号链接路径拒绝。
- 删除失败可依据备份恢复。

### 4.8 多实例管理

实现：`wooldash/instances.py`。

支持平台：

- `workbuddy`
- `codebuddy_cn`
- `codebuddy`

不包含 `workbuddy_ai`。

配置：

- `data/<platform>_instances.json`
- 包含 `instances` 和 `defaultSettings`
- 关键字段：
  - `bindAccountId`
  - `extraArgs`
  - `followLocalAccount`
  - `lastPid`
  - `lastPidStart`

创建方式：

- `copy`：从默认实例复制（默认）
- `empty`：空目录
- `existing`：使用已有目录

创建校验：

- 禁止重名。
- 禁止重复目录。
- 禁止与默认实例目录相同。
- 复制前确认目标目录为空。
- 路径按平台配置根或应用数据目录解析，拒绝越界路径。

并发与进程安全：

- 进程内 RLock + 跨进程文件锁。
- POSIX 使用 `flock`，Windows 使用 `msvcrt`，5 秒超时。
- 同线程嵌套获取锁可重入。
- PID 存活检查结合 `pid_start_token`，防止 PID 复用导致误杀进程。
- 启动时按平台设置环境变量或 `--user-data-dir`。
- 停止按 PID 执行，失败保留记录。

默认实例跟随本机账号：

- `followLocalAccount` 默认开启。
- 默认实例绑定具体账号后自动关闭跟随。
- 切号成功调用 `bind_default_account()` 更新默认实例绑定。

删除安全：

- 默认实例不可删除。
- `existing` 模式默认只删记录，不删文件；只有显式 `forceRemoveFiles` 才删除。
- 删除时使用 `realpath` 校验目标必须在主目录内，不能等于或包含默认实例目录。
- 拒绝目标本身是符号链接，也拒绝通过祖先符号链接越界。

接口与前端：

- `/api/workbuddy/instances`
- `/api/workbuddy/instances/update`
- `/api/workbuddy/instances/start`
- `/api/workbuddy/instances/stop`
- `/api/workbuddy/instances/delete`
- 平台设置页提供创建、启动、停止、绑定、编辑和删除操作。

### 4.9 模型探测与免费额度

实现：`wooldash/model_probe.py`，接口：

- `POST /api/models/cloud`
- `POST /api/models/free-quota`
- `POST /api/models/probe`

#### 4.9.1 云端模型列表

- 请求 `GET {WEB_ENDPOINT}/console/enterprises/{enterpriseId|personal}/models`。
- 解析并去重模型，默认模型排在最前。
- 无效 JSON、非对象响应和缺少模型字段时返回明确错误。

#### 4.9.2 免费额度

- 请求 `POST {API_ENDPOINT}/v2/chat/rate-limit/progress`。
- 兼容秒/毫秒时间戳并统一到毫秒。
- 返回剩余百分比、重置时间等字段。

#### 4.9.3 临时会话探活

流程：

1. 创建临时会话：`POST /console/as/conversations/`。
2. 获取会话 endpoint / session token。
3. 执行 ACP JSON-RPC：
   - `initialize`
   - `session/load`
   - `session/set_model`
   - `session/prompt`
4. 读取 SSE 或 JSON 返回，提取文本、`stopReason`、`usage.model`。
5. 返回模型不一致时给出 `WORKBUDDY_PROBE_MODEL_MISMATCH`。
6. 默认清理临时会话；用户可选择保留。
7. 清理失败返回 `cleanupError`，不伪装成成功。

安全与并发：

- 并发互斥键为 `(platform, account_id, model)`，同账号不同模型可以并行，不同平台同 ID 不互相阻塞。
- 对 token、JWT、Bearer、session token 做脱敏。
- 429、额度不足、限流、非对象 JSON、无效配额结构都有单独错误分类。
- 前端账号详情展示最近积分消耗、企业用量和模型探测结果。

### 4.10 总览、当前账号与账号元数据

#### 4.10.1 平台家族总览

实现：`wooldash/report.py::build_overview()`。

- WorkBuddy 四端归入同一个平台家族展示，首页和平台导航展示「WorkBuddy 系列」。
- 家族内按 tab 区分四端。
- `linked_platforms` 汇总账号数、额度、签到统计、最近到期和联动状态。
- `digest()` 生成终端/通知用的文字摘要。
- 隐藏的本机只读账号不进入总览、统计或自动签到任务。

#### 4.10.2 当前账号判定

- `current_account_uids()` 和 `current_account_identities()` 读取客户端当前登录态，5 秒缓存。
- 有身份信息时按 UID + 企业租户判断，避免同 UID 多租户误标。
- 切号、导入、刷新后会清理缓存。
- 账号列表按 `last_used` 降序排列；未使用过的账号保持原有顺序。

#### 4.10.3 账号元数据

- 备注和标签：`store.account_meta(conn)`，key 为 `platform::account_id`。
- 最近使用：`store.account_recency(conn)`，记录 `last_used` / `last_switched_at`。
- 隐藏本机只读账号：`store.hidden_ro_accounts()`，key 为 `platform::account_id`。
- 改名/加标签会刷新最近使用时间。
- 批量移除按平台和账号 ID/去重键精确匹配；不会仅按 UID 删除同 UID 的其他租户。

#### 4.10.4 前端入口

WorkBuddy 系列页面提供：

- 平台家族四端 tab
- 账号卡片：额度、套餐、标签、当前徽标、签到状态
- 卡片「打开」按钮：切换到账号并启动客户端
- 刷新额度、刷新签到状态、单账号签到、整平台签到
- 自动签到设置
- 账号详情：四类积分分组、24 小时临期积分、分页积分包、最近积分消耗、企业用量、模型探测、手动刷新额度
- 本机导入、Cockpit 导入、JSON 导入/导出
- 改名、标签、批量移除、隐藏本机只读账号
- 平台设置：凭据刷新、配额/账号定时刷新、自动签到、签到任务与历史、额度预警、Token Keeper、多实例、会话同步与会话面板

### 4.11 本地存储、加密与服务安全

#### 4.11.1 主要数据表

| 表 | 用途 |
|---|---|
| `imported_accounts` | WorkBuddy / Code 等导入与 OAuth 账号、凭据加密字段、`extra` 元数据 |
| `my_accounts` | 其他托管账号（如 TRAE）及敏感字段 |
| `accounts` | 平台额度与账号摘要缓存 |
| `checkin_logs` | 签到成功/失败记录、积分和时间 |
| `meta` | 全局配置、隐藏账号、签到状态、最近使用、备注/标签、额度提醒、同步元信息等 |

#### 4.11.2 凭据加密

实现：`wooldash/token_vault.py`。

- 加密对象：
  - `imported_accounts.access_token` / `refresh_token`
  - `imported_accounts.extra.auth_raw` / `profile_raw`
  - `my_accounts.access_token` / `refresh_token` / `device_key`
- 算法：AES-256-GCM + zlib 压缩，随机 nonce，AAD 绑定 `TokenDeck-TokenVault-v1`。
- 存储格式：`enc:v1:<base64>`。
- 主密钥：
  - 默认保存到数据目录 `.token_vault_key`
  - POSIX 权限 0600
  - Windows 尽量用 DPAPI 保护
  - 可用 `WOOL_VAULT_KEY`（base64 32 字节）覆盖
- 首次连接旧库自动把明文凭据迁移成密文。
- 通过 store 读写接口透明加解密，业务代码和导出接口看到的是规范化的明文对象。
- 解密失败会显式报错，不把密文当普通 token 继续请求。

#### 4.11.3 本地 HTTP 服务安全

实现：`wooldash/server.py`。

- 只监听 `127.0.0.1`。
- 所有请求校验 `Host`、`Origin` / `Referer` 和 `Sec-Fetch-Site`。
- POST 只接受 `Content-Type: application/json`。
- 响应带 `X-Content-Type-Options: nosniff`。
- 静态文件路径校验前缀，防止目录穿越。
- 每次启动生成进程级 session token，不落盘；首页和敏感页面通过 `HttpOnly; SameSite=Strict` Cookie 下发，前端同源请求自动携带。
- 错误信息统一对 token、JWT、Bearer 和敏感键值脱敏。

## 5. 关键数据与文件位置

| 路径 | 说明 |
|---|---|
| 数据目录 `wool.db` | 主 SQLite 数据库 |
| 数据目录 `.token_vault_key` | token vault 主密钥 |
| 数据目录 `<platform>_instances.json` | 多实例配置 |
| `~/.workbuddy` | WorkBuddy 国内版客户端配置根 |
| `~/.workbuddy-ai` | WorkBuddy 国际版客户端配置根 |
| `CodeBuddy CN` / `CodeBuddy` | WorkBuddy Code 国内/国际客户端应用数据目录 |
| `CodeBuddy CN/User/globalStorage/state.vscdb` | Code 国内登录态 |
| `CodeBuddy/User/globalStorage/state.vscdb` | Code 国际登录态 |
| `WorkBuddyExtension/Data` / `CodeBuddyExtension/Data` | WorkBuddy 会话扩展数据 |
| `~/.codebuddy/codebuddy.db` | WorkBuddy Code 共享 Catalog |
| `~/.workbuddy/workbuddy.db` | WorkBuddy 本地会话/空间数据库 |
| `codebuddy-sessions.vscdb` | 旧版 Code 会话数据库 |
| `state_backups` / session 备份目录 | 切号和会话同步备份 |
| `journal.json` | 切号/会话迁移事务日志 |

## 6. 主要 API 索引

| API | 方法 | 用途 | 对应模块 |
|---|---|---|---|
| `/api/overview` | GET | 平台家族、账号、额度、签到统计与总览 | `report.py` |
| `/api/accounts` | GET | 账号列表、当前账号、标签、最近使用 | `server.py`、`report.py` |
| `/api/accounts/oauth/start` | POST | 开始四端 OAuth 登录 | `oauth_login.py` |
| `/api/accounts/oauth/poll` | GET | 轮询 OAuth 状态 | `oauth_login.py` |
| `/api/accounts/oauth/cancel` | POST | 取消 OAuth | `oauth_login.py` |
| `/api/accounts/token` | POST | 使用 Access Token 添加账号 | `oauth_login.py` |
| `/api/accounts/switch`（兼容 `/api/wb/switch`） | POST | 切换并启动客户端 | `account_switch.py` |
| `/api/accounts/refresh-token` | POST | 手动刷新凭据 | `wb.py` |
| `/api/ro/refresh` | POST | 单账号刷新额度并刷新签到状态 | `cockpit.py`、`wb.py` |
| `/api/wb/checkin-all` | POST | 整个 WorkBuddy 平台端签到 | `scheduler.py` |
| `/api/wb/refresh-status` | POST | 刷新 WorkBuddy 平台端签到状态 | `wb.py` |
| `/api/ro/checkin` | POST | 单账号签到 | `scheduler.py` |
| `/api/quota-alert/config` | GET/POST | 额度预警配置 | `wb.py` |
| `/api/quota-alert/list` | GET | 预警历史 | `wb.py` |
| `/api/quota-alert/clear` | POST | 清空预警历史 | `wb.py` |
| `/api/quota-alert/run` | POST | 立即运行预警 | `wb.py` |
| `/api/platform-refresh/config` | GET/POST | 定时刷新频率 | `platform_refresh.py` |
| `/api/platform-refresh/run` | POST | 立即刷新配额/账号 | `platform_refresh.py` |
| `/api/token-keeper/config` | GET/POST | Token Keeper 配置 | `token_keeper.py` |
| `/api/token-keeper/status` | GET | 保活状态与历史 | `token_keeper.py` |
| `/api/token-keeper/run` | POST | 立即运行保活 | `token_keeper.py` |
| `/api/models/cloud` | POST | 云端模型列表 | `model_probe.py` |
| `/api/models/free-quota` | POST | 模型免费额度 | `model_probe.py` |
| `/api/models/probe` | POST | 临时会话模型探测 | `model_probe.py` |
| `/api/sessions` | GET | 会话列表 | `sessions.py` |
| `/api/sessions/sync-config` | GET/POST | 自动同步开关 | `wb_session_sync.py` |
| `/api/sessions/sync-now` | POST | 立即同步会话 | `wb_session_sync.py` |
| `/api/sessions/open` | POST | 打开会话 | `sessions.py` |
| `/api/sessions/rebind` | POST | 重绑工作区 | `sessions.py` |
| `/api/sessions/delete` | POST | 删除单条会话 | `sessions.py` |
| `/api/sessions/delete-workspace` | POST | 删除工作区会话 | `sessions.py` |
| `/api/sessions/delete-blank` | POST | 清理空白会话 | `sessions.py` |
| `/api/workbuddy/instances` | GET/POST | 多实例列表与创建 | `instances.py` |
| `/api/workbuddy/instances/update` | POST | 更新实例配置 | `instances.py` |
| `/api/workbuddy/instances/start` | POST | 启动实例 | `instances.py` |
| `/api/workbuddy/instances/stop` | POST | 停止实例 | `instances.py` |
| `/api/workbuddy/instances/delete` | POST | 删除实例 | `instances.py` |

## 7. 异常处理与安全边界清单

### 7.1 账号与 token

- 任何 token、refresh token、JWT、Bearer、session token 都不会以明文写入日志和错误响应。
- 账号锁短暂占用时返回明确错误，不并行写同一个 token 文件。
- 刷新失败区分“授权失效”和“网络/服务异常”，不会把临时网络问题误标成需要重新登录。
- 本机客户端凭据比账号库新时优先采纳，避免旧 refresh token 覆盖已轮换 token。
- 账号库写入后才回写客户端；客户端回写失败不会回滚账号库的新 token。
- 旧数据库明文 token 在首次连接时迁移为密文，迁移失败不会静默丢弃旧数据。

### 7.2 切号与会话

- 客户端运行时先停止再改登录态，避免退出时刷盘覆盖写入。
- 写入前备份，写入后回读；失败恢复原登录文件和原标记，并重新拉起客户端。
- 会话同步只迁移上一下来源账号，不把历史账号全部合并进当前账号。
- 同一工作区、同一会话 ID、同一置顶 ID 只保留一份，较新者胜出。
- 0 字节/损坏索引不会覆盖已有有效索引。
- 符号链接和越界目录拒绝；Windows junction 共享目录不原地复制。
- 会话迁移失败按 journal 逆序恢复；崩溃遗留的非活跃 journal 自动恢复。
- 数据库行级回滚保留并发修改；表结构变化时跳过危险回滚并保留冲突，不冒险整库覆盖。

### 7.3 导入、实例与模型探测

- 导入采用精确租户匹配，Cockpit ID 冲突时加租户后缀，不覆盖有效 OAuth 登录。
- 实例目录删除经过 realpath 校验，默认实例不可删，默认不删 `existing` 模式文件。
- 模型探测默认删除临时会话；清理失败会明确回报，不把“探测成功”当成“已清理”。
- 探测、额度、签到等外部接口均设置超时并分类返回鉴权失败、限流和网络错误。

### 7.4 本地服务

- 仅监听回环地址。
- 同源校验、Host 校验、JSON Content-Type 校验、静态路径前缀校验和 session token 共同限制浏览器跨站访问。
- 所有敏感接口都拒绝未经同源认证的请求。

## 8. 与 Cockpit 的对齐核对表

| 能力 | TokenDeck 状态 | 说明 |
|---|---|---|
| WorkBuddy 桌面端登录文件格式与 `$wbEncrypted` | 已对齐 | 支持 WBEV1 / sym-v1，未知字段拒绝覆盖 |
| WorkBuddy Code `state.vscdb` / safeStorage / 共享登录文件 | 已对齐 | macOS Keychain、Windows DPAPI、回读校验 |
| 刷新失效判定与重新授权 | 已对齐 | `12153` / invalid grant / revoked/expired |
| 刷新后客户端回写 | 已对齐 | 同 UID + 同租户才覆盖，客户端已轮换则跳过 |
| 资源明细、企业额度与 PackageCode 套餐 | 已对齐 | 分页请求体、有效状态过滤、企业接口与 AI 套餐组均对齐 |
| 分页积分包 / 最近消耗 / 临期积分 | 已对齐 | 含付费/免费包分页、请求头、24h 临期与套餐基础包优先级 |
| CodeBuddy 扩展登录态 | 已对齐 | VS Code secret merge、JetBrains Entry 保留、刷新回写与实例隔离 |
| 签到活动状态、特殊码与终止失败 | 已对齐 | 含 WorkBuddy AI 1001/1002/1003 |
| 手动刷新先查额度，401/403 才续期 | 已对齐 | 不无谓轮换 refresh token |
| 显式切号流程与回滚 | 已对齐 | 校验、停客户端、备份、写入、回读、重启 |
| 只迁移上一下来源会话 | 已对齐 | same UID 直接跳过 |
| 会话 DB / Catalog / 置顶 / vscdb 迁移 | 已对齐 | 含 Code Catalog owner 保护 |
| 本地空间同键复用与 space_id 重映射 | 已对齐 | 避免 A→B→A 重复工作区 |
| 会话事务 journal、崩溃恢复、行级回滚 | 已对齐 | 对齐 Cockpit 的恢复粒度 |
| 原始 `auth_raw` / `profile_raw` 保留 | 已对齐 | 作为账号 `extra` 加密保存，构造会话优先使用 |
| 账号敏感字段加密存储 | 语义对齐 | TokenDeck 为 SQLite + token vault，不是 Cockpit 文件格式 |
| 多实例管理 | 已对齐，范围内 | 支持 `workbuddy`、`codebuddy_cn`、`codebuddy`，不含 `workbuddy_ai` |
| 自动签到 / 定时配额刷新 / Token Keeper | 语义对齐并保留增强 | 默认无限指数退避，可选 1–10 次上限；另有独立定时刷新与保活 |
| 本机导入 / JSON 导入导出 / 两端互转 | TokenDeck 自有能力 | 互转只支持国内 `workbuddy ↔ codebuddy_cn` |
| 模型探测 / 免费额度 | 已具有独立实现 | 接口和 ACP 流程按 Cockpit 语义实现 |
| 运行时依赖 Cockpit | 不依赖 | Cockpit 只作为参考实现和手动导入来源 |

结论：**WorkBuddy 系列的核心账号、token、额度、签到、切号、会话迁移、回滚和加密语义已按 Cockpit 对齐；TokenDeck 在存储容器、运维能力和多实例范围上保留独立的实现边界，不能把“语义一致”误述为“代码或文件格式完全相同”。**

## 8.1 2027-01-01 三方审计差异修复

- **OAuth 会话快照按端区分**：`workbuddy` 写桌面端嵌套快照；`codebuddy`（国际版）`auth_raw` 写扁平 token data；`codebuddy_cn` 只保留 `pluginEnabled=true` 的 `accounts`、不写 `allAccounts`，且仅在 UID / 租户 / 版次唯一匹配时补全资料；`workbuddy_ai` 的 `accounts` 过滤启用账号、`allAccounts` 保留完整快照。`profile_raw` 使用补全后的 `account`。
- **OAuth 身份匹配**：支持 UID 或标准化邮箱匹配；邮箱相同但 UID 冲突时拒绝；无目标账号时按邮箱回退查找并在重授权时严格校验 UID / 邮箱与所属企业租户。
- **配额预警四端独立**：`quota_alert_configs` 按四平台保存独立开关与阈值，并兼容旧全局 `quota_alert_config`；WorkBuddy AI 仅当前账号触发并附带额度充足账号的 `recommended_account_id / recommended_email`，错误额度快照不参与预警。
- **AI summary-only 兜底**：`_wb_resource_wrap` 在缺少明细时用 `resourceSummary.Packages` 补算剩余 / 总积分，并为国际版合成缺失的 `planBase` 组。
- **二次数值口径 / 复核补修**：WorkBuddy AI 明细缺少基础套餐、由摘要合成 `planBase` 组时，`totalCredits` 与 `remainingCredits` 同口径取完整摘要（摘要不全时补加基础包总量），避免出现剩余额度大于总额度；WorkBuddy 桌面端与 WorkBuddy Code 提交前复核除凭据指纹外还检查 `reauth_required` / 刷新失败标记，切号期间账号被标为失效则回滚中止；跨进程锁每次重试及 Windows 解锁前重置文件偏移。
- **业务请求头**：`wb._raw_post` 默认发送 `Accept-Language`，WorkBuddy AI 为 `en`，其余 WorkBuddy 端为 `zh`；调用方仍可显式覆盖。
- **置顶迁移失败不再吞错**：`_transfer_local_pins` 异常向上传播，整次会话同步失败并触发回滚，不再返回 `ok=true` 同时只填 `pin_error`。
- **切号并发与提交前复核**：四端切号增加按平台的跨进程文件锁；WorkBuddy 桌面端与 WorkBuddy Code 在提交登录态前重新读取目标账号，凭据变化时用最新令牌重建会话，目标被删除或身份变化则回滚中止；WorkBuddy AI OAuth 增加 8s start 超时、300s deadline、1s 轮询参数与瞬断重试。
- **客户端运行检测**：移除 WorkBuddy / WorkBuddy Code 之间的泛化进程标记，改为各产品精确应用名，避免 WorkBuddy 国内版被误判为 AI 客户端运行中。
- **参考快照缺口**：`vscode_inject`、`buddy_resource_api.rs`、`provider_identity.rs`、`process.rs`、`account_export`、`provider_json_import`、`dispatch_quota_alert` 与 `workbuddy_instance` 启动部分不在裁剪快照内，相关结论为功能语义对照，不是逐行 diff。

## 9. 测试覆盖与维护要求

当前自动化基线：

- 全量测试：**367 个用例**（macOS：364 通过 + 3 项 Windows 专属跳过；Windows 11 实机：361 通过 + 6 项平台专属跳过，含真实 DPAPI 与 PowerShell 更新助手）
- `scripts/compat_smoke.py`：**macOS 36/36、Windows 42/42**
- 实机验证：macOS arm64 应用（当前源码重建）启动 + 看门狗自动拉起后端 + 27 项无头 Chromium 界面交互全部通过；Windows 11（ARM64 虚拟机）打包 `TokenDeck.exe --selftest` 全绿，并在 WebView2 窗口实机点击验证平台总览、账号管理、设置、日志与 WorkBuddy 会话页
- `compileall`、`pyflakes`、`node --check web/app.js`、`git diff --check` 通过

WorkBuddy 相关测试文件：

| 测试文件 | 覆盖内容 |
|---|---|
| `tests/test_wb_switch.py` | WorkBuddy 桌面端切号、备份、回滚、already current、来源与多租户 |
| `tests/test_codebuddy_switch.py` | Code 切号、safeStorage、共享登录文件、raw 会话保护、设备指纹回写 |
| `tests/test_session_sync.py` | 上一下来源迁移、空间复用、索引/数据库/Catalog、回滚、Windows 共享目录 |
| `tests/test_instance_sessions.py` | 多实例与会话目录边界 |
| `tests/test_sessions_infra.py` | 会话面板、删除、重绑与基础设施 |
| `tests/test_workbuddy_extra_api.py` | 业务 API、额度、签到、额度预警、导入导出、Token Keeper 等接口 |
| `tests/test_instances.py` | 实例创建、锁、PID、目录安全、启动/停止 |
| `tests/test_model_probe.py` | 云端模型、免费额度、临时会话探测、限流与脱敏 |
| `tests/test_token_keeper.py` | Token Keeper 调度、退避、冷却和配置 |
| `tests/test_registry_store.py` | store/token vault 加密、旧库迁移、meta 与去重 |
| `tests/test_checkin_migration.py` | 旧签到配置与日志迁移 |
| `tests/test_current_account.py` | 当前账号与同 UID 多租户判定 |
| `tests/test_cockpit_alignment.py` | Cockpit 对齐项的回归验证 |
| `tests/test_api_integration.py` | 本地服务与 WorkBuddy 相关接口集成 |

维护约定：

- 新增 WorkBuddy 功能时，同步更新本文第 3 节功能总表、对应模块小节和主要 API 表。
- 改动切号、会话迁移、凭据加密或导入规则时，必须补充同 UID 多租户、失败回滚、重复执行幂等和符号链接/越界路径用例。
- 不在文档、日志、测试夹具中写入真实 token、Cookie、设备密钥或用户隐私数据。
- 文档中的默认频率、窗口、并发上限如有代码变更，应同步更新对应小节。
