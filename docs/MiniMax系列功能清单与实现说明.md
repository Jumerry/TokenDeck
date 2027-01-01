# MiniMax 系列功能清单与实现说明

> 文档更新时间：2027-01-01
> 适用范围：TokenDeck 中的 MiniMax Code，即平台 ID `minimaxcode`，包含国内版（`cn`）与国际版（`intl`）。
> 文档定位：说明 MiniMax Code 有哪些功能、每个模块如何实现、数据保存在哪里、失败如何恢复、与 Cockpit 的对齐边界是什么，供开发、联调、验收和后续维护使用。本文不记录任何真实账号、token、refresh token 或设备密钥。

## 1. 范围与总览

MiniMax Code 在 TokenDeck 中是一个独立平台，同一个账号按 UID 归并，国内版与国际版通过账号的 `region` 字段区分，不拆成两个平台 ID。

| 项目 | 国内版 | 国际版 |
|---|---|---|
| 平台 ID | `minimaxcode` | `minimaxcode` |
| `region` | `cn` | `intl` |
| 客户端 | MiniMax Code 桌面端 | MiniMax Code 桌面端 |
| 账号服务 | `https://account.minimax.cn` | `https://account.minimax.io` |
| Agent API | `https://agent.minimax.cn` | `https://agent.minimax.io` |
| 本机登录态 | `auth/<buildEnv>/cn/mcode-public/auth.json` | `auth/<buildEnv>/en/mcode-public/auth.json` |
| 新增方式 | OAuth 设备码、粘贴 token、本机导入、Cockpit 导入、JSON 导入 | 同左 |
| 每日签到 | 支持 | 支持 |
| 账号切换 | 支持 | 支持 |
| 自动签到 | 支持 | 支持 |
| 多实例 | 支持 | 支持 |
| 会话迁移 | 不迁移 | 不迁移 |

MiniMax Code 的会话不在 TokenDeck 与 Cockpit 的切号迁移范围内：切号只处理登录态、账号元数据与最近使用记录，不搬移本地对话。

核心功能可以归纳为 11 个模块：

1. 账号身份、本机登录态读取、合并缓存与当前账号判定
2. OAuth 设备码登录、重新授权、粘贴 token 新增与导入导出
3. token 生命周期、刷新轮换、客户端凭据采纳、并发锁与续期回写
4. 资料补全、会员套餐、积分额度、积分包分页与配额预警
5. 每日签到、签到元数据、自动签到、重试调度与签到日志
6. 桌面端账号切换、备份、回读校验、失败回滚与最近使用
7. 多实例创建、启动、停止、绑定账号与隔离凭据
8. 总览、当前账号、最近使用、元数据与账号分组
9. 前端登录、额度、签到、筛选、排序、卡片 / 列表视图
10. 后台续期、额度刷新与 Token Keeper 保护
11. SQLite 透明加密、本地服务安全与旧数据迁移

### 1.1 统一账号身份

- 账号保存在 `imported_accounts`，平台固定为 `minimaxcode`，按 UID 去重；`dedupe_key` 与 `uid` 保持一致。
- 账号卡片 ID 为 `minimax_code_<md5(uid)>`。本机账号无法获得真实 UID 时，用 `mm_<sha1(token)[:16]>` 作为临时 UID，后续通过官方身份接口补全并迁移到同一账号。
- 本机 `auth.json` 的每条有效记录都可能成为账号来源；只有 `clientId=mcode-public` 且至少包含 access token 或 refresh token 的记录会被读取。历史记录不会共用“当前账号”的昵称与 UID，默认身份配置只用于当前记录或单记录文件。
- 账号 UID、昵称、邮箱以令牌匹配到的已导入账号为优先；其次读取本机身份配置，最后才用令牌哈希兜底，避免把默认实例的 UID 套到实例目录或历史记录上。
- 同一 UID 重新 OAuth 时更新原账号，不新建重复卡片；重新授权还会校验 UID，缺少 UID 时使用邮箱 / 昵称二次核对，无法可靠确认时拒绝覆盖。
- `extra` 中保存区域、来源、套餐、额度快照、身份快照、签到元数据、最近使用与实例绑定文件等字段，敏感内容统一经 `token_vault` 加密后落库。

### 1.2 Cockpit 对齐口径

MiniMax Code 的核心协议与账号操作按 Cockpit 的 `minimax_code_oauth.rs`、`minimax_code_account.rs`、`minimax_code_instance.rs` 语义对齐：

- 官方 OAuth 2.0 设备码、PKCE S256、token / refresh token、国内与国际两套 origin。
- 用户信息接口只使用官方要求的查询参数和 Bearer 令牌，支持 UID 字段回退与错误信封解析。
- `auth.json` 的 record key 计算、`auth-state.json` 的 `generation` 与状态同步、切号只保留单条目标记录。
- 本机记录读取、当前记录选择、按 UID 合并、切号前采纳客户端更新凭据。
- `get_user_extra_info`、`get_membership_info`、积分明细与分页积分包的请求与解析。
- 签到状态、领取结果、积分与面板校验、额度刷新时机。
- 多实例独立 data root、`--data-dir` 启动方式、绑定账号写入实例命名空间。
- 切号流程：校验 → 停客户端 → 重新读取 → 备份 → 写入 → 回读 → 启动；失败时恢复并重新拉起原客户端。

TokenDeck 是独立实现，不是 Cockpit 的字节级复制：

- TokenDeck 使用 Python + SQLite + 本地 HTTP 服务；Cockpit 使用 Rust / Tauri 与自己的账号文件容器。
- TokenDeck 的 token、原始资料与签到扩展字段保存在 SQLite 中，使用 AES-256-GCM 加密为 `enc:v1:...`；Cockpit 使用独立加密账号文件。
- TokenDeck 额外提供独立自动签到配置与日志、独立配额预警、后台调度、卡片 / 列表视图、标签分组、最近使用排序与手动刷新全部凭据。
- 为解决 MiniMax 每次续期都会轮换 refresh token 导致的每日掉线问题，TokenDeck 在续期前后主动采纳客户端新凭据，并跨“续期 HTTP 请求 + 数据库保存 + 客户端回写”持有官方 `auth.lock`，将客户端同账号的旧记录重新对齐到新凭据。这是建立在 Cockpit 对齐基础上的可靠性增强。

详细核对见第 8 节。

## 2. 平台、目录与接口矩阵

### 2.1 登录、业务域名与接口

| 类别 | 国内版 | 国际版 | 说明 |
|---|---|---|---|
| 账号 origin | `https://account.minimax.cn` | `https://account.minimax.io` | 设备码、换取 token、刷新 token |
| 身份接口 | `https://code.minimax.cn` | `https://code.minimax.io` | `GET /v1/api/user/info` |
| Agent origin | `https://agent.minimax.cn` | `https://agent.minimax.io` | 签到、额度、额度明细 |
| 设备码 | `POST /oauth2/device/code` | 同左 | form 提交 client、scope、audience、PKCE challenge |
| 轮询 token | `POST /oauth2/token` | 同左 | `device_code` 或新版 `user_code` 流程 |
| 刷新 token | `POST /oauth2/token` | 同左 | `grant_type=refresh_token` |
| 签到状态 | `GET /minimax-cloud/api/v1/signin/status` | 同左 | 签名请求，时区固定 `Asia/Shanghai` |
| 签到领取 | `POST /minimax-cloud/api/v1/signin/claim` | 同左 | 签名请求 |
| 个人 workspace | `POST /matrix/api/v1/user/get_user_extra_info` | 同左 | 取 `workspace_type=0` 的个人空间 |
| 会员信息 | `POST /matrix/api/v1/commerce/get_membership_info` | 同左 | 请求体只带个人 `workspace_id` |
| 积分明细 | `GET /minimax-cloud/api/v1/credit/details` | 同左 | 支持页码、页大小、是否包含已过期 |

请求规则：

- OAuth client 固定为 `mcode-public`，默认 scope 为 `agent.default`，audience 为 `agent-backend`。
- 设备码发起时生成随机 verifier 与 S256 challenge，轮询和刷新时携带 verifier；token 请求使用官方表单编码。
- 业务接口按桌面客户端协议附加设备标识、语言、版本、时区、时间戳等参数，并生成时间戳签名请求头。签名材料只用于请求构造，不在日志、接口响应或文档中输出。
- GET 在 404、网络错误或 5xx 时可以按 origin 顺序换源重试两轮；POST 只在 404 时换源，避免重复领取或重复写入。
- 签名请求在 token 临近过期时自动刷新；收到 401 且账号有 refresh token 时强制刷新一次后重试，每个请求最多强制刷新一次。
- 业务错误统一识别 `base_resp.status_code`、`statusInfo.code`、字符串与对象形式的 `error`；不能把非零业务码当成功。

### 2.2 本地客户端文件

| 项目 | 默认位置 / 规则 | 说明 |
|---|---|---|
| 客户端 data root | `MINIMAX_DATA_DIR` → `MAVIS_DATA_DIR` → `DATA_DIR` → `~/.minimax` | 用于定位默认实例与工具创建实例 |
| 登录文件 | `<data root>/auth/<buildEnv>/<region>/mcode-public/auth.json` | 包含 `records` 映射；只读导入，切号与续期回写按需写入 |
| 登录状态 | 与登录文件同目录的 `auth-state.json` | 官方客户端按状态与 generation 判断授权 |
| 客户端刷新锁 | 同目录 `auth.lock` / `auth.lock.lock` | 与官方 proper-lockfile 互斥，TokenDeck 续期与回写会持锁 |
| 身份配置 | macOS `~/Library/Application Support/MiniMax/minimax-agent-{cn,intl}-config.json`；Windows `%APPDATA%\\MiniMax\\...` | 只在默认实例、当前记录或单记录时作为昵称 / UID 辅助来源 |
| 测试覆盖 | `MINIMAX_AUTH_JSON`、`MINIMAX_IDENTITY_JSON`、`MINIMAX_DATA_DIR`、`MINIMAX_CLIENT_RUNNING` | 仅用于隔离本机读取、身份配置、实例路径和客户端运行探测 |
| 多实例配置 | `minimax_code_instances.json` | 保存实例目录、PID、绑定账号等 |
| 备份目录 | `session_backups/mm-auth-*` | 切号与回写前备份，成功后按保留策略清理 |

客户端登录记录的关键字段：

- `accessToken`、`refreshToken`、`tokenType`
- `clientId`（`mcode-public`）、`scopes`、`audience`
- `expiresAtMs`、`generation`、`loginEpoch`

`auth-state.json` 会记录 `status`、`storeKind`、`clientId`、`scopes`、`audience`、`generation`、`expiresAtMs`、`buildEnv`、`region`。TokenDeck 写入或回写时会清除刷新事务与冲突残留字段，保证客户端读取到完整的 `authenticated` 状态。

### 2.3 模块与源码位置

| 模块 | 主要文件 | 职责 |
|---|---|---|
| 平台协议、本机读取、签到、额度、新增 token、刷新 | `wooldash/mm.py` | MiniMax Code 核心实现 |
| OAuth 设备码、身份、取 token、刷新、客户端凭据采纳 | `wooldash/mm_oauth.py` | 设备码登录与 token 生命周期 |
| 切号、作用域解析、客户端锁、续期回写与状态对齐 | `wooldash/mm_switch.py` | 账号切换与官方客户端凭据同步 |
| 统一切号入口 | `wooldash/account_switch.py` | `POST /api/accounts/switch` 分发到 MiniMax 实现 |
| 多实例 | `wooldash/instances.py` | `minimaxcode` 实例配置文件、启动参数、绑定与重启保护 |
| 自动签到与日志 | `wooldash/scheduler.py` | MiniMax 自动签到、立即执行、按日聚合与清理 |
| 本地服务与 API | `wooldash/server.py` | OAuth、额度、签到、刷新、自动签到、预警接口 |
| 导入导出 | `wooldash/transfer.py` | 本机导入补全、Cockpit 导入、JSON 导入导出、脱敏 |
| 账号与配置 | `wooldash/accounts.py`、`wooldash/store.py` | 签到配置、账号元数据、加密读写、旧库迁移 |
| 加密 | `wooldash/token_vault.py` | AES-256-GCM 与压缩封装 |
| 总览与后台刷新 | `wooldash/report.py`、`wooldash/platform_refresh.py` | 平台家族汇总、当前账号、额度 / 凭据刷新 |
| 后台凭据保护 | `wooldash/mm_oauth.py`、`wooldash/mm_switch.py` | MiniMax 不在 `token_keeper.run_cycle` 平台清单内；共享会话保护由续期采纳、`auth.lock` 与客户端回写实现 |
| 前端 | `web/app.js`、`web/index.html`、`web/app.css` | 登录、额度明细、积分包分页、自动签到、筛选排序、视图切换 |

## 3. 功能清单总表

| 编号 | 功能 | 用户入口 / API | 主要实现 |
|---|---|---|---|
| F01 | 读取本机 `auth.json` 多记录登录态 | 自动扫描 / 本机导入 | `mm.read_local_accounts` |
| F02 | 判断客户端当前使用账号 | 自动 / 当前使用徽章 | `mm.current_local_account` |
| F03 | 官方 OAuth 设备码新增账号 | 添加账号 → MiniMax 授权 | `mm_oauth.start_login` / `poll_login` |
| F04 | 重新授权、取消授权 | 失效卡片 / 登录弹窗 | `mm_oauth.start_login`、`cancel_login` |
| F05 | 粘贴 access token 新增 | 添加账号 → Token | `mm.add_with_token` |
| F06 | 从本机账号导入并补全资料 | 添加账号 → 本机导入 | `transfer`、`mm.enrich_local_account` |
| F07 | 从 Cockpit 导入 | 添加账号 → Cockpit 导入 | `transfer.import_from_cockpit` |
| F08 | JSON 导入 / 导出 / 脱敏导出 | 添加账号 / 平台设置 | `transfer.import_payload` / `export_accounts` |
| F09 | 60 秒续期窗口与 401 强制刷新 | 自动 / 业务调用 | `mm._ensure_token`、`_signed_req` |
| F10 | 采纳客户端更新后的凭据 | 刷新 / 切号前 | `mm_oauth._pre_wait_for_client_refresh`、`mm_switch` |
| F11 | 续期后回写客户端并同步 `auth-state` | 自动 | `mm_switch.push_refreshed_credentials` |
| F12 | 与官方客户端互斥的跨请求凭据锁 | 自动 | `mm_switch.acquire_client_locks` |
| F13 | 手动刷新单账号 / 全部凭据 | 平台设置 / `/api/accounts/refresh-token` | `mm.refresh_account` / `refresh_all_accounts` |
| F14 | 读取身份并回写昵称 / 邮箱 | 新增、导入、刷新 | `mm_oauth._identity`、`store.update_imported_profile` |
| F15 | 完整额度快照 | 卡片刷新 / 额度明细 | `mm._fetch_usage_snapshot_raw` |
| F16 | 套餐识别与免费版判断 | 账号卡片 / 明细 | `mm._plan_snapshot_components` |
| F17 | 临期积分、加量包与赠送额度 | 额度明细 | `mm._plan_snapshot_components` |
| F18 | 当前 / 过期积分包分页 | `/api/accounts/usage/credit-packages` | `mm.credit_packages` |
| F19 | 每日签到状态与领取 | 卡片签到 / `/api/ro/checkin` | `mm.status_for` / `checkin_account` |
| F20 | 签到元数据持久化 | 自动 | `mm.update_checkin_info`、`store.update_imported_extra` |
| F21 | 自动签到独立配置 | `/api/minimax/auto-checkin/config` | `accounts.DEFAULT_MINIMAX_CHECKIN_CONFIG` |
| F22 | 自动签到重试与终止规则 | 后台调度 | `scheduler._tick` |
| F23 | 立即签到、日志聚合与清空 | `/api/minimax/auto-checkin/*` | `scheduler.py` |
| F24 | 独立配额预警 | 设置页 / `/api/quota-alert/*` | `wb.minimax_quota_alert_config` |
| F25 | 卡片「打开」即切换并启动客户端 | 卡片 / 列表行「打开」 | `mm_switch.switch_account` |
| F26 | 切号作用域解析与单记录写入 | 自动 | `mm_switch.resolve_auth_scope` |
| F27 | 切号备份、回读、失败回滚与重启 | 自动 | `mm_switch._switch_with_lock` |
| F28 | 切号记录最近使用 / 最近切号 | 自动 | `mm.touch_last_used` |
| F29 | 多实例创建、启动、停止、绑定、删除 | 平台设置 → 实例 | `instances.py` |
| F30 | 实例绑定切号与会话外凭据隔离 | 启动实例 / 绑定 | `mm_switch.prepare_client_switch` / `recheck_client_switch` |
| F31 | 平台总览、当前账号与最近使用排序 | 首页 / MiniMax Code | `report.py`、`server.py` `/api/accounts` |
| F32 | 卡片 / 列表视图切换 | 账号页工具栏 | 前端 `PF_VIEW`、`data-pf-view` |
| F33 | 套餐 / 有效性筛选、标签分组、排序 | 账号页工具栏 | 前端 `PF_MM_*`、`PF_GROUP`、`PF_SORT` |
| F34 | 登录弹窗按区域展示授权码与链接 | 添加账号 → MiniMax | `startMiniMaxOAuth`、`#modal-login` |
| F35 | 额度明细与积分包分页弹窗 | 额度明细 / 查看积分包 | `openCreditModal`、`loadCreditPackages` |
| F36 | 自动签到配置与日志弹窗 | 工具栏时钟按钮 | `openTraeCheckinModal` 的 MiniMax 分支 |
| F37 | 设置页独立配额预警、刷新全部凭据 | 设置 / 平台设置 | 前端设置卡片、`/api/quota-alert/*`、`/api/accounts/refresh-token` |
| F38 | 账号备注、标签、隐藏与删除 | 卡片 / 列表操作 | `store.account_meta`、`/api/account-meta` |
| F39 | token 与原始凭据 / 资料快照加密 | 自动 | `token_vault`、`store` |
| F40 | 本地服务同源、Host 与 session token 校验 | 自动 | `server.py` |
| F41 | 恢复挂起的 OAuth 授权会话 | 登录弹窗重开 / `/api/accounts/minimax/login/peek` | `mm_oauth.peek_pending_login`、`startMiniMaxOAuth` |
| F42 | 切号后同步默认实例绑定与 PID | 卡片「打开」/ `/api/accounts/switch` | `mm_switch._bind_default_instance`、`instances.bind_default_account` / `record_default_pid` |
| F43 | 实例窗口置前与关闭全部实例 | 平台设置 → 实例 | `instances.open_instance_window` / `close_all_instances` |

## 4. 详细功能模块

### 4.1 账号读取、合并与缓存

#### 4.1.1 本机登录态读取

- `mm._local_auth_files()` 扫描默认 data root 下 `auth/<buildEnv>/<region>/mcode-public/auth.json`，通过路径中的 region 区分 `cn` 与 `intl`；也支持测试覆盖 `MINIMAX_AUTH_JSON` 和显式传入额外路径。
- `mm.read_local_accounts` 解析 `records` 映射，过滤 clientId 不匹配或同时缺少 access / refresh token 的记录。
- 同一份 `auth.json` 中，只有 `auth-state.json` 指向的当前记录或唯一记录可以使用默认实例的身份配置；其他历史记录先按 token 匹配账号库，匹配不到才用 `mm_` 哈希 UID，避免多账号文件中的历史记录被误标为当前用户。
- `client_current` 由 `auth-state` 与 record key、generation 共同判定；当前记录选择器依次比较 `client_current`、状态 generation、文件修改时间、记录 generation 与到期时间，最终只返回一个当前账号。
- 本地读取结果以 `(mtime_ns, size, region)` 为签名缓存；账号库变化、切号、续期、导入与实例路径变化时清理缓存。

#### 4.1.2 合并与来源优先级

- `mm._merge_accounts(local, imported)` 是按 UID 去重并比较凭据新鲜度的辅助函数（导入 / 合并场景复用）；运行时 `mm.read_accounts()` 只读取本工具 `imported_accounts`，不会自动把客户端登录记录并入账号列表。
- 合并辅助函数比较凭据可用性、access token 与 refresh token 是否存在、到期时间等，取更有效的一条；JSON 合并结果沿用已有账号 ID，避免卡片漂移。
- 账号库来源包括 `oauth`、`token`、`local`、`cockpit`、`json`、`local_import` 等，来源只作说明，不因此禁止续期或采纳客户端凭据。
- 只有 refresh token 的导入行也可保留在账号库；额度刷新可以继续，真正需要 OAuth 轮换时才要求 refresh token。

#### 4.1.3 本机导入补全

- 本机导入前调用 `mm.enrich_local_account`：用官方用户信息补真实 UID、昵称、邮箱与 `profile_raw`，并尝试读取初始额度快照与 `plan_type`。
- UID 补全后统一更新 `dedupe_key` 与卡片 ID；网络或额度接口失败不阻断本机导入，保留原始记录。
- 完整导入策略由 `transfer.py` 统一处理，导出时保留原始资料、额度、签到与最近使用字段。

### 4.2 OAuth 登录、粘贴 token 与导入导出

#### 4.2.1 设备码授权

- `mm_oauth.start_login(reauth_account_id=None, region=None)` 生成随机 verifier 与 S256 challenge，向账号服务申请设备码。
- 兼容两种服务端响应：
  - 旧格式返回 `device_code`，轮询使用 `device_code`。
  - 新格式没有 `device_code` 但返回 `user_code` 与 `expired_in`，轮询使用 `user_code`。
- 返回 `user_code`、`verification_uri_complete`（缺失时回退 `verification_uri`）、`expires_in`、`interval` 与登录会话 ID；登录会话在内存中保留，完成后缓存结果 180 秒，支持前端重复轮询。
- 轮询状态支持 `pending / authorization_pending`、`slow_down`、`denied / access_denied`、`expired / expired_token`、`invalid_grant` 与网络错误；`slow_down` 每次增加 5 秒，不设旧的 30 秒上限。
- 换取 token 后调用身份接口。身份接口是简单 GET，查询参数与服务端字段严格按官方格式发送，并兼容 `realUserID / real_user_id / userID / user_id`。
- 完成一次登录后只允许触发一次全量同步；全量同步失败会释放占位，后续重复 done 轮询可再次尝试。

#### 4.2.2 重新授权与取消

- 重新授权必须找到原账号；原账号带 UID 时，新授权 UID 必须完全一致，否则直接拒绝，不覆盖旧账号。
- 原账号缺少 UID 时使用邮箱 / 昵称做保守核对；仍无法确认时提示先删除旧账号再重新添加。
- 重新授权沿用原账号 ID、dedupe key、refresh token 有效期与其它 extra 字段，成功后刷新身份、凭据与额度。
- 取消登录会移除 pending 会话；已完成结果不会被后到的失败轮询覆盖。

#### 4.2.3 粘贴 access token

- `mm.add_with_token(access_token, region)` 先校验 region 与 token，再调用身份接口；拿不到 UID 或 token 无效时明确返回错误，不创建账号。
- 同一 UID 更新已有账号，不重复新增；已有 refresh token 会保留。
- 身份成功后保存账号，再刷新资料与完整额度快照；额度失败以 `warning` 返回，保留已创建账号。

#### 4.2.4 导入与导出

- 本机导入：读取客户端授权，补全真实身份与初始额度后进入账号库。
- Cockpit 导入：读取指定来源数据并只做一次性导入，不在运行时依赖 Cockpit 目录。
- JSON 导入：支持直接字段与 `auth_raw / profile_raw` 嵌套快照，按 UID 合并更新。
- JSON 导出：保留 `plan_type`、`quota_raw`、`auth_raw`、`profile_raw`、状态、错误时间、`usage_updated_at`、签到扩展字段、最近使用、最近切号、绑定 `auth_file` 与标签。
- 脱敏导出：递归清空嵌套 token、refresh token、Bearer 与敏感键值，不仅处理顶层列。

### 4.3 token 生命周期与续期回写

#### 4.3.1 刷新触发时机

- `mm._ensure_token` 仅在 access token 缺失、已过期或距离过期不超过 60 秒时刷新；token 仍然有效且刷新失败时，可以先使用旧 token 完成请求并附带警告。
- 手动 / 自动额度刷新遵循同一原则：token 新鲜时不强制轮换，只在临近到期或额度接口返回鉴权错误时刷新一次，避免每次刷额度都消费 refresh token。
- 刷新无 refresh token 且 token 已过期时返回“登录已过期，请点击重新授权”；OAuth 失败区分网络 / 服务错误与明确授权失效，只有确认失效才进入重新授权提示。

#### 4.3.2 每日掉线问题的根因与处理

MiniMax 每次续期都会轮换 refresh token。旧实现只更新 TokenDeck 自己的 SQLite 时，官方客户端仍拿着已经被消费的旧 refresh token，下次续期收到 `invalid_grant`，表现就是每天都要重新登录授权。当前实现按以下顺序处理：

1. **先采纳客户端新凭据**：续期前读取默认实例、账号绑定实例与账号 `auth_file` 中的记录，按 UID、token 重叠、JWT 或官方身份信息判断归属；客户端凭据更新时先写回账号库，不再用旧 refresh token 发起刷新。
2. **复用运行中客户端的有效会话**：检测到客户端正在运行且共享同一份授权时，若 token 仍有效直接复用并返回提示；已过期则等待或要求先退出客户端，避免与官方客户端并发轮换。
3. **等待客户端正在进行的刷新**：`auth-state.json` 为 `refreshing` 且有存活 owner，或 `auth.lock` 被占用时，在全局续期锁之外最多等待 3 秒，随后重新读盘并采纳新 token；确认不了才拒绝并发刷新。
4. **跨请求持有官方锁**：真正 POST 前按路径排序获取相关客户端目录的 `auth.lock.lock`，按序获取释放避免死锁；HTTP 刷新、数据库保存与客户端回写全程持锁，拿到锁后再复核一次客户端是否已有更新凭据。
5. **刷新后回写**：成功后通过 `mm_switch.push_refreshed_credentials` 写回仍持有旧 token 的客户端记录与绑定实例，更新 `generation` 与 `auth-state.json`；写入前备份、原子替换、回读校验，失败回滚。
6. **回写失败不回退服务端轮换**：服务端已经返回新 token 时仍保存到账号库，客户端同步错误以 `client_sync` 与 `warning` 返回；下一次续期可通过 `alignable_client_records` 再次对齐仍陈旧的当前记录。

#### 4.3.3 回写的边界保护

- 只更新仍持有旧 access / refresh token 的记录，或明确属于目标账号且当前活跃的陈旧记录；不会修改其他账号。
- 客户端记录到期时间比新 token 更晚时不覆盖；新凭据没有有效到期时间时保留记录原到期时间，不写入 0。
- 客户端刷新事务有存活 owner 时不覆盖；无 owner 的遗留 `refreshing` 状态视为崩溃残留，在已持有官方锁且凭据匹配时恢复为 `authenticated`。
- 缺失 `auth-state.json` 时，只在 `auth.json` 恰好一条记录的情况下补建；多记录文件不会猜测当前记录。
- 回写错误信息会带实例 data root / region 标签，区分默认实例与绑定实例。

### 4.4 额度、套餐、积分包与配额预警

#### 4.4.1 完整额度快照

`mm._fetch_usage_snapshot_raw` 分三段读取：

1. `get_user_extra_info`：寻找 `workspace_type=0` 的个人 workspace，后续会员查询必须使用该 workspace，不能误用团队 / 企业空间。
2. `get_membership_info`：读取 `subscription_type`、`token_plan_tier`、`plan_name`、`has_token_plan`。
3. `credit/details`：读取积分与积分包明细，支持 `page_number`、`page_size=100`、`include_expired=true` 与中国时区。

三段各自记录 `errors`。`mm._merge_snapshot` 在某一子查询失败且新结果为空时沿用上一次成功的子段，避免局部失败把全部余额清空；`usage_updated_at` 仅在资料或额度成功刷新时更新，失败只写错误字段并保留旧快照。

额度刷新更新身份资料时必须校验接口 UID 与账号 UID 一致；不一致立即中止，不覆盖旧昵称、邮箱、套餐或额度。额度接口鉴权失败且尚未轮换凭据时，允许刷新一次 token 后重试；轮换未产生新凭据则明确失败，不假装刷新成功。

#### 4.4.2 套餐与余额模型

- 套餐档位统一为 `Go / Explore / Build / Scale / Plus / Max / Ultra`；优先显示 `token_plan_tier`，其次 `plan_name`。
- `subscription_type=none` 且没有有效档位时显示“免费版”并设置 `unsubscribed`，不伪造付费套餐。
- 购买余额与赠送余额优先取 `op_credit_summary` 的 purchased / free 字段，缺失时从有效明细求和兜底。
- 有效积分包只计算字段齐全、`credit_type` 合法且未过期的明细；过期包不计入当前余额。
- `credit_type=1` 归为加量包，其他有效类型归为活动赠送包；明细返回剩余、总额、已消耗、到期时间、分组与临期标记。
- 临期积分口径为 24 小时内到期且仍有余量，返回 `expiring_soon`、`expiring_packages` 与 `nextExpiryAtMs`，前端“临期积分”直接使用后端结果。

#### 4.4.3 分页积分包

- `mm.credit_packages(account, expired=False, page=1, page_size=20)` 输出当前包或过期包。
- 返回结构与 WorkBuddy 分页积分包一致：`ResourceId / PackageName / CapacitySizePrecise / CapacityUsedPrecise / CapacityRemainPrecise / ExpiredTime`。
- `hasMore` 优先依据服务端 `total_count / totalCount`，服务端未提供总数时才按原始当前页长度判断。
- 前端额度明细弹窗为 MiniMax 提供“当前积分包 / 过期积分包”切换与增量加载。

#### 4.4.4 配额预警

- 预警配置独立于其他平台，默认关闭，默认阈值 20%。
- 百分比取所有有效积分包中最低的 `remaining / total`；没有积分包明细时退回总量口径。
- 触发条件为小于等于阈值；同一账号 10 分钟内不重复提醒。
- 设置页提供独立开关与阈值，`/api/quota-alert/list` 同时返回 `minimax.config`，不与其他平台配置串用。

### 4.5 每日签到与自动签到

#### 4.5.1 状态与领取

- 状态查询按严格结构解析 `panel.days` / `days` 中的今日条目：`status=1` 暂不可签、`2` 今日可领取、`3` 今日已领取、`4` 今日不可用。
- 今日判断只接受严格布尔 `true`；字符串、数字或缺失 `points` 都不能被当成 0 积分或已签到。
- 积分由基础 `points + bonus_points` 组成（状态查询与领取响应口径一致），连续天数按每日状态计算，返回 `active / today_checked_in / today_claimable / credit / bonus_points / streak_days / day_no / message`。
- 领取要求 `claim_result` 属于 `{1, 2}`、积分为非负数且返回有效面板；`2` 表示已领取，`1` 表示本次领取成功，缺字段直接失败，不误报成功。
- 领取成功后立即刷新额度；额度失败只在结果中附警告，不把已成功的签到改判失败。

#### 4.5.2 签到字段持久化

签到信息写入账号 `extra`：

- `last_checkin_time`、`checkin_streak`、`checkin_rewards`：每次状态确认 / 领取都会更新。
- `checkin_dates`、`streak_bonus_days`、`streak_bonus_credit`：上游响应携带时自动解析落库（兼容 snake_case / camelCase），导入导出原样保留；响应未提供时不会伪造或清空已有值。

签到日志记录 `duration_ms`，用于自动签到面板展示耗时与结果。

#### 4.5.3 自动签到配置与调度

- MiniMax 使用独立配置，保存于 `checkin_configs.minimaxcode`，默认关闭。
- 默认窗口 06:00–12:00（360–720 分钟），默认不限制重试次数（`max_retries=0`），默认重试间隔 5 分钟。
- 重试退避为 5 → 10 → 20 → 40 → 60 分钟；`inactive`（`active=false` 或状态 1 / 4）在允许窗口内按间隔重试，窗口结束停止且不写当天终态。
- 明确失效 `invalid` 与终止失败当天不再重试。
- **与 Cockpit 的有意差异**：Cockpit 对自动签到任意失败都持续指数退避重试；TokenDeck 将 `invalid` 与终止失败视为当天终止，避免对已失效凭据反复请求。`inactive` 与瞬时失败仍按指数退避继续，直到成功、终态或窗口结束。
- 手动立即签到与后台任务共用全局签到运行锁，同一账号再加账号级锁，防止双击、并发调度或后台线程重复领取。
- MiniMax 与 TRAE 的配置、日志、立即执行接口分开，不互相覆盖。

#### 4.5.4 日志与接口

- `GET /api/minimax/auto-checkin/config` 读取配置。
- `POST /api/minimax/auto-checkin/config` 校验并保存配置，窗口必须 `0 <= start < end <= 1440`。
- `GET /api/minimax/auto-checkin/logs` 按日期聚合；同一账号同一天保留最新记录，`no_accounts` 占位不计入账号明细。
- `POST /api/minimax/auto-checkin/run-now` 强制立即执行并写真实签到日志。
- `POST /api/minimax/auto-checkin/logs/clear` 只清 MiniMax 自动签到日志，不影响其他平台。
- 手动签到仍走通用 `/api/ro/checkin`，与自动签到共用签到实现但明确记录 action 来源。

### 4.6 账号切换

#### 4.6.1 前置校验

- 前端 MiniMax 卡片 / 列表行的“打开”按钮同时承担切号能力：目标不是当前账号时先调用统一切号接口，成功后再启动客户端；当前账号直接打开客户端。
- 目标账号必须具有非空 access token 和 refresh token；过期或临近到期时先续期，续期失败直接中止，不停止客户端。
- 切换前经过账号级锁与客户端凭据复核，采纳客户端更新后的同账号登录态；如果客户端仍处于刷新事务，按安全流程等待或拒绝，避免覆盖新凭据。

#### 4.6.2 作用域解析

`mm_switch.resolve_auth_scope(data_dir, preferred_region)` 的顺序为：

1. `auth-state.json` 中的 `buildEnv` / `region`
2. `auth.json` record key 前缀
3. `<data root>/auth/<buildEnv>/<region>/mcode-public` 已存在目录
4. 默认 `prod/cn`

`region=cn` 映射到客户端目录 `cn`，工具内 `intl` 映射到客户端目录 `en`。`data_dir` 优先于全局环境变量；实例目录与默认目录互不串写。

#### 4.6.3 写入、校验与回滚

- 按 `sha256(<auth_home>\\0mcode-public)` 重新计算 record key，兼容不同 data root 与实例路径。
- 只保留目标账号一条记录，required 字段包含 tokenType、clientId、scopes、audience、accessToken、refreshToken、expiresAtMs；`generation` 为旧 generation + 1。
- 同步写 `auth-state.json`，保证 `status=authenticated`、generation、到期时间、clientId、scopes、audience 与记录一致。
- 写入前停止对应客户端并备份原文件；停止后重新读取，若磁盘记录发生变化则重新校验并采纳同账号新凭据。
- 采用临时文件、权限限制与原子替换写入，完成后回读校验；任何校验失败都恢复备份并重新拉起原客户端。
- 成功后记录 `last_used`、`last_switched_at`、`auth_file`，清缓存并刷新“当前使用”标记。
- MiniMax 切号不迁移会话，与 Cockpit 当前范围一致。

### 4.7 多实例管理

- 平台范围包含 `minimaxcode`，配置保存于 `minimax_code_instances.json`。
- 默认 data root 为 `~/.minimax`，可被 `MINIMAX_DATA_DIR / MAVIS_DATA_DIR / DATA_DIR` 覆盖；Mac、Windows 与 Linux 使用同一套路径优先级。
- 每个实例拥有独立 data root，以环境变量 `MINIMAX_DATA_DIR=<dir>` 与命令行 `--data-dir <dir>`（Windows 为 `--data-dir=<dir>`）启动，不再传 `--user-data-dir`。
- 绑定账号启动实例时写入该实例自己的 `auth/<buildEnv>/<region>/mcode-public/auth.json`，不修改默认实例。
- 启动前调用 `prepare_client_switch` 持有账号级锁并采纳更新凭据；停止旧进程后调用 `recheck_client_switch` 复核磁盘变化；结束时调用 `finish_client_switch` 释放锁。
- 只有停旧进程、重新读取与复核都通过后才启动新实例；准备或复核失败立即中止并释放锁，不留下旧进程被停掉但新实例未启动的状态。
- 删除实例默认只删除由 TokenDeck 创建并记录的目录，避免误删用户自定义路径。
- 多实例只影响凭据与客户端进程，不复制或迁移会话文件。

### 4.8 总览、当前账号、最近使用与元数据

- `report.py` 把 MiniMax 作为独立平台家族汇总账号数、额度、签到状态与当前使用。
- `report.current_account_uids` 汇总 MiniMax 当前本机账号，会把 UID 与卡片 ID 别名折叠，同一账号不会出现多个“当前使用”徽章。
- `mm.touch_last_used` 在刷新、切号与打开等操作后更新 `last_used`，切号时额外写 `last_switched_at`。
- 账号列表支持按最近使用、套餐与名称排序；标签保存在账号元数据中，不影响凭据。
- 账号备注、标签、隐藏与删除走统一账号元数据接口；删除前由前端确认，服务端对不存在账号返回明确错误。

### 4.9 前端展示与交互

- 平台配置：MiniMax 纳入 `TOKEN_PLATFORMS`、`SWITCH_PLATFORMS`、`INSTANCE_PLATFORMS`、`LOCAL_IMPORT_PLATFORMS`、`COCKPIT_IMPORT_PLATFORMS` 与平台设置刷新范围。
- 登录弹窗：支持国内 / 国际区域选择，展示 user code、授权链接与轮询状态；完成后自动刷新账号列表与额度。
- 重新授权：失效卡片显示“重新授权”，沿用原账号与区域，不允许把其他 UID 覆盖进来。
- 账号卡片 / 列表：显示套餐徽章、额度与签到状态；卡片与列表共享“打开即切换”的入口，没有额外独立切号按钮。
- 视图与筛选：MiniMax 支持卡片 / 列表视图切换、套餐与有效性筛选、按标签分组、`last_used / plan / name` 排序。
- 额度明细：展示总余额、购买 / 赠送余额、套餐、临期积分与加量包；当前积分包与过期积分包可切换并分页加载。
- 自动签到弹窗：按照平台选择 `/api/trae/auto-checkin/*` 或 `/api/minimax/auto-checkin/*`，支持窗口、重试参数、立即执行与日志查看 / 清空。
- 设置页：MiniMax 独立配额预警卡片默认关闭、阈值 20；平台设置提供刷新全部凭据。
- 前端所有平台判断都基于 `minimaxcode`，不会用 WorkBuddy 或其他平台的 plan、签到、额度路径代替。

### 4.10 后台刷新与 Token Keeper

- `platform_refresh.py` 将 `minimaxcode` 纳入额度 / 凭据刷新平台范围；刷新走 `mm.refresh_account_snapshot` 与 `mm.refresh_account`，不绕开并发保护。
- `token_keeper.run_cycle` 当前平台清单仅包含 WorkBuddy 四端，**不包含 MiniMax Code**；Cockpit 参考快照也没有 `provider_token_keeper.rs`，因此这里不做逐行一致性声明。
- 检测到桌面客户端正在运行时，若账号由客户端持有共享会话则跳过后台轮换，避免与客户端争用 refresh token。
- 后台任务中的 OAuth 刷新会遵守客户端 `auth.lock`、采纳客户端新凭据，并在成功后回写客户端；客户端占用或网络失败的账号按退避策略稍后重试。
- 自动额度刷新不会在 token 新鲜时强制轮换，额度接口鉴权失败时才触发必要的 token 刷新。

### 4.11 本地存储、加密与服务安全

- `imported_accounts.access_token`、`refresh_token` 与 `extra` 中保存的 `auth_raw`、`profile_raw` 等凭据 / 身份快照经 `token_vault` 加密，接口读取时透明解密。
- `token_vault` 使用 AES-256-GCM 并带完整性校验，密文格式为 `enc:v1:...`；旧库中的明文敏感字段在首次连接时迁移为密文。
- 额度快照、套餐、签到元数据、最近使用与标签属于业务元数据，按普通 JSON 存储，不纳入 token / 原始身份快照的密文范围。
- 本地服务只监听回环地址，并校验 Host、Origin / Referer、`Sec-Fetch-Site` 与进程级 session token；POST 只接受 JSON，响应带安全头，静态资源防目录穿越。
- 前端接口不返回明文 token；导出时“隐藏登录凭据”会递归清理嵌套 token、Bearer、JWT 与敏感键值。
- 所有登录、刷新、切号错误都只记录必要上下文，不把 access token、refresh token、完整签名或身份隐私写入日志、错误信息与文档。

## 5. 关键数据与文件位置

| 数据 / 文件 | 位置 | 说明 |
|---|---|---|
| 账号表 | `imported_accounts`（`platform=minimaxcode`） | 主键 / dedupe key 为 UID；ID 为 `minimax_code_<md5(uid)>` |
| 账号扩展 | `imported_accounts.extra` | `region`、`plan_type`、`quota_raw`、`auth_raw`、`profile_raw`、来源、状态、签到、最近使用、`auth_file` |
| 签到配置 | `checkin_configs.minimaxcode` | `enabled`、`window_start/end`、`max_retries`、`retry_interval` |
| 签到日志 | `checkin_logs` | 平台 `minimaxcode`，记录 `duration_ms` |
| 预警配置 | 独立 meta key `wb.minimax_quota_alert_config` | 默认关闭、阈值 20% |
| 实例配置 | `minimax_code_instances.json` | 路径、PID、绑定账号、创建标记 |
| 本机登录文件 | `<data root>/auth/<buildEnv>/<region>/mcode-public/auth.json` | 客户端记录；非 default 地区按目录 `cn` / `en` 映射 |
| 本机状态文件 | 同目录 `auth-state.json` | 活跃记录、generation、`authenticated / refreshing` |
| 客户端锁 | 同目录 `auth.lock`、`auth.lock.lock` | 与官方 proper-lockfile 兼容 |
| 备份 | `session_backups/mm-auth-*` | 切号 / 回写前备份，默认保留 5 份 |
| 环境变量 | `MINIMAX_AUTH_JSON`、`MINIMAX_IDENTITY_JSON`、`MINIMAX_DATA_DIR`、`MAVIS_DATA_DIR`、`DATA_DIR`、`MINIMAX_CLIENT_RUNNING` | 隔离测试、路径覆盖与运行态探测 |

## 6. 主要 API 索引

| 方法与路径 | 作用 | 相关实现 |
|---|---|---|
| `POST /api/accounts/minimax/login/start` | 发起 MiniMax 设备码授权 | `mm_oauth.start_login` |
| `GET /api/accounts/minimax/login/poll` | 轮询授权结果，首次完成触发同步 | `mm_oauth.poll_login` |
| `POST /api/accounts/minimax/login/cancel` | 取消 pending 授权 | `mm_oauth.cancel_login` |
| `POST /api/accounts/token` | 粘贴 token 新增（可带 `region`） | `mm.add_with_token` |
| `POST /api/import/cockpit` | 从 Cockpit 导入 | `transfer.import_from_cockpit` |
| `POST /api/import/json` | JSON 导入 | `transfer.import_payload` |
| `POST /api/platform-sync` | 同步本机账号列表 | `report.sync_platform` / `mm.read_local_accounts` |
| `GET /api/accounts/usage/credit-packages` | 当前 / 过期积分包分页 | `mm.credit_packages` |
| `POST /api/accounts/refresh-token` | 刷新 MiniMax 单账号或全部凭据 | `mm.refresh_account` / `mm.refresh_all_accounts` |
| `POST /api/ro/refresh` | 刷新单个账号额度与签到状态 | `mm.refresh_account`、`status_for` |
| `POST /api/ro/checkin` | 单账号签到 | `mm.checkin_one` |
| `GET /api/minimax/auto-checkin/config` | 读取 MiniMax 自动签到配置 | `accounts.get_checkin_config` |
| `POST /api/minimax/auto-checkin/config` | 保存 MiniMax 自动签到配置 | `accounts.set_checkin_config` |
| `GET /api/minimax/auto-checkin/logs` | 查询按日聚合日志 | `scheduler.minimax_checkin_logs` |
| `POST /api/minimax/auto-checkin/run-now` | 立即执行 MiniMax 自动签到 | `scheduler.run_ro_all` |
| `POST /api/minimax/auto-checkin/logs/clear` | 清空 MiniMax 自动签到日志 | `scheduler.clear_minimax_checkin_logs` |
| `GET /api/quota-alert/config?platform=minimaxcode` | 读取 MiniMax 配额预警配置 | `wb.minimax_quota_alert_config` |
| `POST /api/quota-alert/config` | 保存 MiniMax 配额预警配置 | `wb.set_minimax_quota_alert_config` |
| `POST /api/accounts/switch` | 切号并启动 MiniMax 客户端 | `account_switch.switch_account` → `mm_switch.switch_account` |
| `/api/instances`（平台相关动作） | MiniMax 多实例创建 / 启动 / 停止 / 绑定 / 删除 | `instances.py` |

## 7. 异常处理与安全边界清单

### 7.1 账号与 token

- 本机文件缺失、损坏、没有有效 token 记录、clientId 不匹配时返回空列表或跳过该记录，不创建伪账号。
- 本机 UID 临时哈希只在无法确认身份时使用；补全 UID 后合并到同一账号，避免重复卡片。
- 本地记录比账号库更新时先采纳，绝不拿已消费的 refresh token 再去服务端刷新。
- token 仍在有效期内但刷新请求临时失败时保留旧 token 继续请求并提示；只有明确鉴权失效才要求重新授权。
- 续期成功但客户端回写失败时，账号库中的新凭据仍保留，错误通过 warning 透出；下次续期自动对齐陈旧记录。
- 同一账号的续期、切号、握手与签到使用账号级锁或全局锁，避免并发操作互相覆盖。

### 7.2 登录、导入与资料

- 设备码响应缺少必要字段、授权过期、被拒绝、服务端非 200、网络失败均返回可读错误，不写半成品账号。
- 重新授权 UID 不一致、缺少可靠身份校验信息时拒绝覆盖；导入 JSON 字段无效时返回错误，不静默写入空 token。
- 身份资料刷新接口 UID 与当前账号不一致时不更新昵称、邮箱与资料快照。
- 额度或资料补全失败不阻断 OAuth / 本机导入，但明确返回 warning；空账号或无效 token 则拒绝新增。
- 仅保存 refresh token 的异常导入行不会被误判为完整登录凭据；需要 access token 的业务调用会提示重新授权。

### 7.3 额度、签到与调度

- 额度接口空响应、非零业务码、缺少个人 workspace、单项子查询失败均不能清空已有成功缓存；失败只更新错误字段。
- 明细字段不完整、类型不在允许范围、已过期或未订阅，都不得计入有效余额或伪造套餐。
- 签到缺少 points、今日布尔值不严格、claim_result 不在 {1,2}、面板为空时明确失败，不记为已签到。
- 自动签到只对可重试的 inactive 在窗口内退避；invalid 与 terminal 当天终止；窗口结束停止，不把临时失败写成永久失效。
- 配额预警按有效积分包最低剩余比例计算，10 分钟冷却只抑制重复通知，不改变真实额度。

### 7.4 切号、多实例与本地服务

- 目标凭据无效、缺少 refresh token、续期失败时在停止客户端前中止。
- 备份失败、写入失败、回读校验失败时恢复原文件并重启原客户端；不会把半写状态留在客户端。
- 写入客户端时只覆盖目标账号记录，保留文件权限，原子替换并验证 `auth-state.json` 与记录 generation 一致。
- 实例目录的 auth 路径独立解析，不读写默认实例；实例绑定失败时释放锁并保留原进程状态。
- 本地服务拒绝跨源、错误 Host、无 session token 的 POST；静态文件路径限制在 web 目录内。

## 8. 与 Cockpit 的对齐核对表

| 能力 | TokenDeck 状态 | 说明 |
|---|---|---|
| OAuth client、scope、audience、设备码 / PKCE | 已对齐 | `mcode-public`、`agent.default`、`agent-backend`；支持 device_code 与 user_code 两种轮询 |
| 国内 / 国际账号、身份与 Agent origin | 已对齐 | `cn / intl` 路由、身份字段回退、错误信封 |
| 本机 `auth.json` 读取与当前记录选择 | 已对齐 | 记录 key、auth-state、generation、mtime、expiry、client_current |
| token 60 秒刷新窗口与 401 重试 | 已对齐 | `_ensure_token`、签名请求、最多一次强制刷新 |
| token 轮换前的客户端凭据采纳 | 已对齐并增强 | UID / token / JWT / 官方身份确认，覆盖默认实例与绑定实例 |
| 无并发 refresh token 冲突 | 已对齐并增强 | 跨 HTTP + 写回的官方 `auth.lock`、等待 refreshing、运行客户端复用 |
| 续期后客户端回写 | TokenDeck 增强 | 更新 record 与 auth-state、generation + 1、失败回滚与陈旧记录对齐 |
| 用户资料 / 套餐 / 额度快照 | 已对齐 | `get_user_extra_info`、`get_membership_info`、`credit/details` |
| 有效资源过滤、临期积分 | 已对齐 | 过期 / 无效资源过滤，24 小时口径，加量包 / 赠送包分组 |
| 分页积分包 | 已对齐 | 当前 / 过期包分页、total_count 判定 hasMore |
| 每日签到与状态解析 | 已对齐 | 状态 1–4、积分与 bonus、claim_result、panel、额度刷新 |
| 自动签到配置、重试、日志 | TokenDeck 增强（有意差异） | 独立 MiniMax 配置与接口；Cockpit 任意失败持续退避，TokenDeck 对 invalid / 终止失败当日停止，inactive 与瞬时失败继续退避 |
| 配额预警 | TokenDeck 增强 | 独立开关与阈值，最低包比例、冷却 |
| 切号 record key、generation、auth-state | 已对齐 | `mm_switch` |
| 切号备份、回读、回滚、重启 | 已对齐 | 失败恢复原客户端 |
| 多实例隔离与 `--data-dir` | 已对齐 | `minimax_code_instances.json`、实例凭据锁 |
| 切号前后客户端新凭据采纳 | 已对齐 | prepare / recheck，失败中止启动 |
| 切号后默认实例绑定与 PID | 已对齐 | 默认实例写入绑定并记录启动 PID，多实例 data root 不影响默认实例 |
| OAuth 完成后的账号刷新 | 已对齐 | `complete_login` 保存后调用 `mm.refresh_account` |
| OAuth 挂起会话恢复 peek | 已对齐 | `peek_pending_login`，按新增 / 重新授权与目标账号过滤 |
| 实例窗口置前 / 关闭全部 | 已对齐 | `open_instance_window`、`close_all_instances` 与前端按钮 |
| 会话迁移 | 与 Cockpit 一致（不迁移） | MiniMax Code 不属于会话共享范围 |
| 敏感凭据存储 | 语义对齐 | SQLite + AES-256-GCM，不是 Cockpit 的独立账号文件 |
| 运行时依赖 Cockpit | 不依赖 | Cockpit 仅作为参考协议与一次性导入来源 |
| 每日失效问题 | TokenDeck 专项优化 | 采纳客户端新 token + 官方锁 + 续期回写，避免官方客户端持有已消费 refresh token |

结论：**MiniMax Code 的账号读取、OAuth、续期、签到、额度、套餐、积分包、切号、多实例、原始字段与加密语义已按 Cockpit 对齐；TokenDeck 在官方客户端刷新锁、续期回写、陈旧记录修复、自动签到和配额预警方面提供了额外可靠性能力。**

### 8.1 2027-01-01 三方审计差异修复

- **重新授权防串号**：`mm_oauth._save_account` 修复目标 `account_id` 定位包含空字符串时可能命中错误行的问题；身份匹配支持 UID / 邮箱 / 昵称，但 UID 冲突、邮箱不一致或目标缺少任何身份信息时一律拒绝覆盖。
- **续期落库失败**：`store.update_imported_token` 返回 `False` 时不再报告成功，`refresh_account` 返回 `ok=false, refreshed=true, saved=false`；在返回失败前仍尽量把已轮换的新令牌回写官方客户端，避免客户端继续持有已作废的 refresh token。
- **当前账号与重复记录**：`_is_current` 校验 `expiresAtMs` 未过期且与账号 `expires_at` 一致；`_same_record` 增加 `tokenType`、`expiresAtMs`、`generation` 校验；账号合并统一 UID / 邮箱 trim + lowercase，并按 UID → 邮箱 → ID 去重。
- **最近使用记录**：OAuth 新增 / 重新授权、粘贴 token、刷新成功、本机导入、切号（含 `already_current`）与签到成功都会更新 `last_used`。
- **其他修复**：签到文本“已签 / 已完成”兜底分支补持久化与额度刷新；单条非当前本机记录不再套用默认身份配置；客户端运行检测改为匹配真实 `MiniMax Code.app/Contents/MacOS/...` 可执行文件，避免命令参数误判。
- **参考快照缺口**：Cockpit 裁剪快照不包含 `provider_token_keeper.rs` 等模块，涉及 Token Keeper 的覆盖范围仅按 TokenDeck 现有产品决策说明，不宣称与 Cockpit 逐行一致。
- **二次复查补修**：OAuth 重新授权 / 粘贴 token 收到仅邮箱或昵称的身份时保留已有账号 UID 与展示名（不再清空旧 UID）；重授权在目标有 UID 而新身份缺 UID 时允许用双方一致邮箱确认，UID 冲突仍拒绝；`local_client_running` 要求 `ps` 首字段就是官方客户端可执行文件，排除其他命令参数里出现的同名路径；已签早返回补齐签到元数据字段。
- **回归验证**：新增 10 个 MiniMax 审计回归用例，二次复查再补 4 个，当前全量 **525 个用例（522 通过 + 3 项 Windows 专属跳过）**，`compat_smoke.py` 36/36，`compileall`、`pyflakes`、`node --check web/app.js`、`git diff --check` 全部通过。

## 9. 测试覆盖与维护要求

当前自动化基线（2027-01-01）：

- 全量测试：**525 个用例（522 通过 + 3 个 Windows 专属 DPAPI / PowerShell 用例跳过）**。
- MiniMax 专属测试：`tests/test_mm_alignment.py` 58 项、`tests/test_mm_switch.py` 46 项，共 104 项。
- `scripts/compat_smoke.py`：36 / 36。
- `compileall`、`pyflakes`、`node --check web/app.js`、`git diff --check` 均通过。
- 当前 MiniMax 测试以隔离目录、mock 协议、mock 官方客户端文件与本地回环 HTTP 端到端为主；真实账号在线接口、真实 Windows / macOS 客户端 token 轮换与 GUI 点测仍需在验收环境单独执行，测试过程不得改写真实用户凭据。

测试文件：

| 测试文件 | 覆盖内容 |
|---|---|
| `tests/test_mm_alignment.py` | OAuth user_code、PKCE、slow_down、身份回退、协议签名、origin 重试、401 刷新、签到状态与领取校验、额度快照合并、临期 24 小时、分页、预警、多实例与前端入口 |
| `tests/test_mm_switch.py` | record key、单记录切号、generation、auth-state、备份回滚、客户端凭据采纳、expiresAtMs 保护、auth.lock 持锁、刷新事务、回写与陈旧记录对齐、实例隔离、本地 HTTP 端到端 |
| `tests/test_platforms.py` | 平台常量、本机多记录、当前账号、签到解析、额度与套餐 |
| `tests/test_api_integration.py` | MiniMax 自动签到四个接口、配置校验、日志聚合、立即执行与清空、登录 peek 与实例窗口接口 |
| `tests/test_instances.py` | MiniMax 实例创建、启动、停止、绑定、`--data-dir` 与路径隔离 |
| `tests/test_current_account.py` | MiniMax 当前账号、UID / ID 别名折叠 |
| `tests/test_registry_store.py` | 平台注册、加密存储、旧库迁移 |
| `tests/test_desktop_shell.py` | 前端平台常量、打开 / 切号按钮接线断言 |

维护要求：

- 新增 MiniMax 功能时同步更新本文第 3 节功能总表、对应模块小节、API 索引、数据位置与第 8 节对齐核对表。
- 修改 OAuth、refresh token、客户端回写或锁逻辑时，必须补充：客户端先刷新、客户端运行、refresh token 轮换、回写失败不回退、旧 generation、缺失 auth-state、实例路径隔离与端到端用例。
- 修改额度或签到解析时，必须覆盖空响应、非零业务码、部分额度子查询失败、UID 不一致、缺失字段、临时 inactive 与终止失败。
- 修改切号、多实例或签名请求时，必须验证目标凭据校验、原子写入、回滚重启、实例互不串写，以及 POST 仅 404 换源、不重复领取。
- 任何测试夹具、日志、文档和错误信息都不得写入真实账号、token、refresh token、设备密钥或完整签名材料。
- 默认窗口、重试间隔、阈值、API 路径或数据字段有代码改动时，应同步更新对应表格与模块说明。

