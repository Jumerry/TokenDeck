# TRAE 系列功能清单与实现说明

> 文档更新时间：2027-01-01
> 适用范围：TokenDeck 中的 TRAE 系列四端，即 `trae_cn`、`trae_solo_cn`、`trae`、`trae_solo`。
> 文档定位：说明“有哪些功能、每个模块怎么做、数据存在哪里、失败如何处理、与 Cockpit 的边界是什么”，用于开发、联调、验收和后续维护。本文不记录任何真实账号、token 或设备密钥。

## 1. 范围与总览

TRAE 系列在 TokenDeck 中归入 `trae_cn` 平台家族（TRAE 系列），内部再分为四个可独立操作的平台端：

| 平台 ID | 展示名 | 客户端类型 | client_id | 本地账号来源 | 每日签到 | 账号切换 | 自动签到 | 多实例 | 会话迁移 |
|---|---|---|---|---|---|---|---|---|---|
| `trae_cn` | TRAE 国内版 | 桌面端 | `ono9krqynydwx5` | 本机 `storage.json` + 本工具账号库 | 支持 | 支持 | 支持 | 支持 | 不迁移 |
| `trae_solo_cn` | TRAE SOLO 国内版 | 桌面端 SOLO | `en1oxy7wnw8j9n` | 本机 `storage.json` + 本工具账号库 | 支持 | 支持 | 支持 | 支持 | 不迁移 |
| `trae` | TRAE（国际版） | 桌面端 | `ono9krqynydwx5` | 本机 `storage.json` + 本工具账号库 | 不支持 | 支持 | 不支持 | 支持 | 不迁移 |
| `trae_solo` | TRAE SOLO（国际版） | 桌面端 SOLO | `en1oxy7wnw8j9n` | 本机 `storage.json` + 本工具账号库 | 不支持 | 支持 | 不支持 | 支持 | 不迁移 |

会话迁移与 Cockpit 保持一致：TRAE 的会话正文在客户端侧加密，Cockpit 显式关闭了 TRAE 会话共享，TokenDeck 同样不迁移 TRAE 会话。切号只处理登录态与账号元数据。

核心功能可以归纳为 11 个模块：

1. 账号身份、本地登录读取与当前账号判定
2. OAuth 登录、手动回调恢复与粘贴 Token 新增
3. token 续期、启动前刷新窗口、客户端登录态采纳与空闲实例修复
4. 额度、积分模型与套餐识别
5. 每日签到、自动签到、去重与签到日志
6. 账号切换与客户端登录态注入
7. 多实例管理
8. 导入与导出
9. 总览、当前账号、最近使用与元数据
10. 前端（额度展示、筛选、排序、标签分组、卡片/列表视图、自动签到弹窗）
11. 本地存储加密与服务安全

### 1.1 统一账号身份

- 托管账号保存在 `my_accounts`，以 `(platform, uid)` 唯一（`accounts.get_by_uid`），卡片 ID 为 `accounts.make_id(platform, uid)`，即 `<platform>_<sha1(uid)[:16]>`。
- 四端彼此独立：同一 UID 在 `trae_cn` 与 `trae_solo_cn` 是两个账号卡片，可分别刷新、切号和停用。
- 签到按 UID 去重：`trae_cn` 与 `trae_solo_cn` 中同一 UID 只由一个代表账号执行（`scheduler._trae_cn_representatives`，取账号 ID 字典序最小者），成功后通过 `_refresh_trae_cn_siblings` 同步刷新兄弟账号额度。
- 平台归属由 `trae.platform_of()` / `platform_info()` 决定；OAuth、导入和本机读取都会通过 `authClientId`、`auth_from`、原始快照里的 `platformId` 归一化到四端之一，避免国际版登录态混入国内端。
- 原始会话与业务快照统一存放在账号 `extra` 中，透明加密后落库：`trae_auth_raw`、`trae_profile_raw`、`trae_entitlement_raw`、`trae_usage_raw`、`trae_server_raw`、`trae_usertag_raw`。
- 账号状态（`status`）只有 `ok` / `invalid` 两种持久化值；额度查询失败等临时错误写入 `quota_query_last_error` / `quota_query_last_error_at`，不直接判失效。只有明确的认证错误（`TraeAuthError`、CheckLogin 判定失效）才写 `status=invalid`。

### 1.2 Cockpit 对齐口径

TokenDeck 是独立实现，**运行时不需要 Cockpit 安装或在线可用**。本项目在以下核心行为上按 Cockpit 的语义对齐：

- 四端平台定义、client_id、`auth_from`（`trae` / `solo`）、国际版区域路由与 origin 白名单。
- OAuth 登录：GetLoginGuidance → PKCE（P-256）授权 URL → 本地回调 / 手动提交回调 → ExchangeToken（DeviceProof 签名，失败回退旧接口）→ GetUserInfo；pending 按平台隔离并兼容旧版国际版 pending。
- 设备标识：CN `device_id` 15 位、`machine_id` 64 位 hex；国际版 19 位 / 32 位 hex；设备信息优先从客户端日志探测并在账号上持久化。
- Token 续期窗口：24 小时内到期，或已过 token 生命周期后 1/3 时在启动前轮换；运行中绑定实例只刷额度不轮换。
- 额度接口：`ide_user_ent_usage` / `ide_user_pay_status`（v1 优先，404/405 回退 v2）、请求头与区域路由、`x-user-region`、Cookie。
- 额度模型：`credits`（积分计费）/ `fast_request`（国内速通）/ `usd` / `unknown` 四态判定，`-1` 表示不限量，CN 无有效权益包或没有 USD 配额时输出 `unknown` 不伪造 0%。
- 权益包 product_type 套餐识别与展示排序（CN：`100 → 6 → 5 → 4 → 1 → 9 → 8 → 0`；国际：`6 → 4 → 1 → 9 → 8 → 0`）。
- 每日签到：`checkin_credits/status` 与 `checkin_credits/claim`，`code=9095` 视为今日已签到，领取报错后复查状态兜底；账号级 16 位纯数字 `checkin_device_id` 持久化在 `extra`。
- 自动签到默认关闭、默认窗口 06:00–12:00、默认 0 次重试；立即执行（force）不改变实际签到日志的 `action="auto"` 归口。
- 切号流程：校验目标凭据 → 停止客户端 → 重新读取 storage.json → 备份 → 写入 → 回读校验 → 启动；失败回滚并重启原客户端；目标 `trae_auth_raw` 作为模板保留 scope/sessionState 等字段。
- 多实例：四端均支持创建、启动、停止、绑定、删除、默认实例；实例绑定账号写入对应实例目录的 `User/globalStorage/storage.json`。
- 原始快照持久化与账号敏感字段加密存储语义（AES-256-GCM）。

TokenDeck 与 Cockpit 仍有实现层面的结构差异，不能称为“字节级完全相同”：

- TokenDeck 使用 Python + 本地 HTTP 服务 + SQLite；Cockpit 使用 Rust/Tauri + 自己的账号文件和 vault 格式。
- TokenDeck 的 token 与 TRAE 原始快照存储在 SQLite 中，以 AES-256-GCM 加密为 `enc:v1:...`；Cockpit 使用独立加密账号文件。
- TokenDeck 额外提供自动签到与日志面板、定时额度刷新、Token Keeper、启动后异步元数据刷新、幂等修复空闲实例登录态、账号筛选/排序/标签分组/卡片与列表视图切换。
- Cockpit 的 TRAE 表格视图带复选框多选与分页控件；TokenDeck 全站没有多选/分页机制，列表视图为全量渲染。
- TokenDeck 的 TRAE 页面没有追求与 Cockpit 逐像素一致的 UI，样式按 TokenDeck 自身设计语言实现。

详细对齐结论见第 8 节。

## 2. 平台、目录与接口矩阵

### 2.1 登录、业务域名与接口

| 类别 | 国内端（`trae_cn` / `trae_solo_cn`） | 国际端（`trae` / `trae_solo`） |
|---|---|---|
| 授权页主域 | `https://www.trae.cn` | `https://www.trae.ai` |
| 业务 API origin | `https://api.trae.cn`、`https://api.trae.com.cn`、`https://www.trae.cn` | `https://grow-normal.trae.ai`、`https://growsg-normal.trae.ai`、`https://grow-normal.traeapi.us` |
| 认证 origin（国际） | — | `https://api.trae.ai`、`https://www.trae.ai`、`https://api.marscode.com`、`https://www.marscode.com` |
| 登录引导 | `https://api.trae.cn/cloudide/api/v3/trae/GetLoginGuidance` | 依次尝试国际 origin 的同路径接口，失败回退 `https://www.trae.ai` |
| 授权码换 token | `POST {origin}/trae/api/v3/oauth/ExchangeToken`（DeviceProof 签名） | 同左（按账号路由 origin） |
| 刷新回调换 token | `POST {origin}/cloudide/api/v3/trae/oauth/ExchangeToken` | 同左 |
| 登录态校验 | `{origin}/cloudide/api/v3/trae/CheckLogin` | 同左 |
| 用户信息 | `{origin}/cloudide/api/v3/trae/GetUserInfo` | 同左 |
| 签到状态 / 领取 | `https://api.trae.cn/trae/api/v2/ug/checkin_credits/status`、`.../claim` | 不支持签到 |
| 额度 usage | `{origin}/trae/api/v1/pay/ide_user_ent_usage`（v1 优先，404/405 回退 v2） | 同左，`origin` 按账号区域路由 |
| 额度 pay status | `{origin}/trae/api/v1/pay/ide_user_pay_status`（v1 优先，404/405 回退 v2） | 同左 |

要点：

- 国际版账号按 `storeRegion / AIRegion / loginRegion` 选择业务 origin：`SG`、`US` → `growsg-normal.trae.ai`；`USTTP` → `grow-normal.traeapi.us`；其余 → `grow-normal.trae.ai`。国内端固定走国内 origin。
- 账号路由（`trae._account_routing`）会从 `trae_auth_raw / trae_profile_raw / trae_server_raw / trae_entitlement_raw / trae_usage_raw` 及其 `Result` / `data` 子节点逐路径取值，取不到再用 `extra.login_region`、`extra.store_region` 兜底。
- `loginHost` 必须命中 `OFFICIAL_ACCOUNT_API_ORIGINS`（`api.trae.cn`、`api.trae.com.cn`、`grow-normal.trae.ai`、`growsg-normal.trae.ai`、`grow-normal.traeapi.us`）且为 HTTPS、无 userinfo，否则丢弃并回退按区域推导的地址。
- 业务请求统一带 `x-user-region`、Cookie（从 `headers.Cookie` 或 `extra.cookie` 读取）与可选代理（`_account_proxy`）。
- v2 支付接口请求体：usage 为 `{"require_usage": true, "req_source": 1}`，pay status 为 `{"req_source": 1}`；v1 请求体为 `{"require_usage": true}` / `{}`。
- 401/403 或认证类业务码时，先用 refresh token 续期一次再重试；仍失败则返回认证错误（`TraeAuthError`），由上层把账号标记为失效。

### 2.2 本地客户端文件

| 平台 | 客户端应用 / 数据目录名 | storage.json | 环境变量覆盖 |
|---|---|---|---|
| `trae_cn` | `Trae CN`（`Trae CN.app` / `Trae CN.exe`） | `<app_support>/Trae CN/User/globalStorage/storage.json` | `TRAE_CN_STATE_JSON`（回退 `TRAE_STATE_JSON`） |
| `trae_solo_cn` | `TRAE SOLO CN`（`TRAE SOLO CN.app` / `Trae Solo CN.app`） | `<app_support>/TRAE SOLO CN/User/globalStorage/storage.json` | `TRAE_SOLO_CN_STATE_JSON`（回退 `TRAE_STATE_JSON`） |
| `trae` | `Trae`（`Trae.app` / `Trae.exe`） | `<app_support>/Trae/User/globalStorage/storage.json` | `TRAE_STATE_JSON` |
| `trae_solo` | `TRAE SOLO`（`TRAE SOLO.app` / `TRAE SOLO.exe`） | `<app_support>/TRAE SOLO/User/globalStorage/storage.json` | `TRAE_SOLO_STATE_JSON`（回退 `TRAE_STATE_JSON`） |

`<app_support>` 由 `wooldash/ospaths.app_support_base()` 给出：macOS 为 `~/Library/Application Support`，Windows 为 `%APPDATA%`，Linux 为 `~/.config`。

`storage.json` 中与登录相关的键：

| 键 | 内容 | 说明 |
|---|---|---|
| `iCubeAuthInfo://icube.cloudide` | 加密的 `iCubeAuthInfo`（也兼容等价 auth 键的自适应发现） | 含 `token` / `accessToken` / `refreshToken` / `userId` / `expiredAt` / `refreshExpiredAt` / `tokenReleaseAt` / `host` / `loginHost` / `authClientId` / `userRegion` / `loginRegion` / `platformId` / `account` 等 |
| `iCubeAuthInfo://icube-dc:<device_id>` | 设备密钥对（`privateKeyPEM` / `publicKeyPEM`） | 用于 DeviceProof 签名与设备标识 |
| `iCubeAuthInfo://usertag` | UID → 区域标签（`cn` / `row` 等）映射 | 当前账号判定与切号合并 |
| `iCubeServerData://icube.cloudide` | 服务端原始数据（server_raw） | 保留并随切号写入目标账号 |
| `iCubeEntitlementInfo://icube.cloudide` | 权益原始数据（entitlement_raw） | 保留并随切号写入目标账号 |

iCube 信封格式：值为 base64，密文头为 `tc 05 10 00 00`（AES v1）或 `12 39 20 20 02 03`（AES Private）；`seed = raw[6:38]`，`SHA512(seed)` 与固定向量异或块拼成 128 字节后再 `SHA512` 取前 32 字节派生 AES-128-CBC 的 key/iv，解密后校验 payload 的 `SHA512` 前 64 字节。实现位于 `trae._icube_decrypt_text` / `_icube_encrypt_text`，加解密原语复用 `wooldash/local_crypto.py`。

本机读取行为：

- 只读 `storage.json`，不写回；同进程按文件签名缓存结果。
- 读取当前客户端登录账号时，`trae.current_local_uids(platform)` 最多返回一个 UID：先看 `iCubeAuthInfo://icube.cloudide` 对应的账号，再回退 `iCubeAuthInfo://usertag` 中区域匹配的 UID（CN 匹配 `cn/china`，国际匹配非 `cn`；只有一个 UID 时直接采用）。
- 旧版/异常客户端日志可用于探测设备信息（`_device_from_logs`），失败时生成符合规则的随机设备号。

### 2.3 模块与源码位置

| 模块 | 主要文件 | 职责 |
|---|---|---|
| 平台常量、路由、OAuth、刷新、额度、签到、本机读取 | `wooldash/trae.py` | TRAE 四端的核心实现 |
| 登录态注入与切号 | `wooldash/trae_switch.py` | 写入 `storage.json`、备份、回读校验、回滚、重启客户端、实例注入 |
| 统一切号入口 | `wooldash/account_switch.py` | 按平台分发切号请求（TRAE 走 `trae_switch.switch_account`） |
| 签到调度与日志 | `wooldash/scheduler.py` | 托管账号自动签到、立即签到、日志聚合/清空、同 UID 去重、兄弟刷新 |
| 多实例 | `wooldash/instances.py` | 实例配置/启动/停止/绑定/删除、TRAE 运行上下文、启动前后刷新钩子 |
| 导入与导出 | `wooldash/transfer.py` | 本机导入、Cockpit 导入、JSON 导入导出、原始快照 round-trip |
| 账号存储、加密与迁移 | `wooldash/store.py`、`wooldash/token_vault.py` | `my_accounts` / `checkin_logs` 迁移、敏感字段与 `extra` 透明加密 |
| 托管账号与签到配置 | `wooldash/accounts.py` | `upsert_account`、`get_checkin_config/set_checkin_config`、`record_checkin`、`last_used` |
| 总览与当前账号 | `wooldash/report.py` | TRAE 平台家族汇总、当前账号、额度同步 |
| 定时刷新 | `wooldash/platform_refresh.py` | 配额/凭据刷新频率、后台 tick（TRAE 运行中实例只刷额度） |
| Token Keeper | `wooldash/token_keeper.py` | 四端（含 TRAE）后台保活，运行中跳过、失败退避 |
| 本地 HTTP 服务 | `wooldash/server.py` | API 路由、同源/Host/session token 校验、TRAE 自动签到端点 |
| 前端 | `web/app.js`、`web/index.html`、`web/app.css` | TRAE 额度展示、筛选/排序/分组、卡片/列表视图、自动签到弹窗、切号按钮 |
| 加解密与兼容工具 | `wooldash/local_crypto.py`、`wooldash/winapi.py`、`wooldash/sslctx.py` | AES-128-CBC、P-256 签名、DPAPI、SSL 信任库回退 |

## 3. 功能清单总表

| 编号 | 功能 | 适用端 | 用户入口 / API | 主要实现 |
|---|---|---|---|---|
| F01 | 读取本机登录账号（`storage.json` 解密） | 四端 | 自动扫描 / 本机导入 | `trae.read_local_accounts`、`_account_from_icube` |
| F02 | 当前客户端登录账号判定 | 四端 | 自动 | `trae.current_local_uids`、`report.current_account_uids` |
| F03 | OAuth 新增账号（PKCE + DeviceProof） | 四端 | 添加账号 → 官方授权 | `trae.start_login` / `poll_login` / `_finish_login` |
| F04 | OAuth pending 恢复与手动提交回调地址 | 四端 | 添加账号 → 手动粘贴回调地址 | `trae._persist_pending` / `submit_callback_url` |
| F05 | 粘贴 Access Token 新增账号 | 四端 | 添加账号 → Token | `trae.add_with_token` |
| F06 | 从本机导入账号 | 四端 | 添加账号 → 本机导入 | `transfer` 本机导入流程 |
| F07 | 从 Cockpit 导入账号 | 四端 | 添加账号 → Cockpit 导入 | `transfer.import_from_cockpit` |
| F08 | JSON 导入与导出（含原始快照） | 四端 | 添加账号 / 平台设置 | `transfer.import_payload`、`transfer.export_accounts` |
| F09 | token 续期（DeviceProof 与旧接口回退） | 四端 | 后台 / 业务调用 | `trae._refresh_token`、`_official_exchange_body` |
| F10 | 启动前刷新窗口判定 | 四端 | 切号 / 实例启动前 | `trae.should_refresh_for_launch`、`prepare_credentials_for_launch` |
| F11 | 运行中实例只刷额度不轮换 token | 四端 | 自动 | `trae.refresh_account_token`、`instances.trae_running_bound_accounts` |
| F12 | 采纳客户端更新的登录态 | 四端 | 切号 / 刷新前 | `trae._apply_runtime_record`、`trae_switch._adopt_client_credentials` |
| F13 | 幂等修复空闲实例 `storage.json` | 四端 | 启动后异步刷新 | `trae._repair_idle_storage`（SHA-256 防覆盖） |
| F14 | 手动刷新凭据（单账号 / 全平台） | 四端 | `/api/accounts/refresh-token` | `trae.refresh_account_token` / `refresh_all_tokens` |
| F15 | 额度查询与套餐识别 | 四端 | 刷新额度 / 卡片刷新 | `trae.fetch_credits`、`refresh_account_credits` |
| F16 | 额度模型（credits / fast_request / usd / unknown） | 四端 | 明细展示 | `trae._trae_usage_model` |
| F17 | 每日签到（状态 + 领取 + 复查兜底） | CN 两端 | 卡片签到 / 立即签到 | `trae.get_status`、`trae.claim` |
| F18 | 自动签到调度（独立家族配置） | CN 两端 | 平台工具栏 / 自动任务 | `scheduler._tick`、`accounts.DEFAULT_TRAE_CHECKIN_CONFIG` |
| F19 | 同 UID 双端去重与兄弟额度刷新 | CN 两端 | 自动 / 立即签到 | `scheduler._trae_cn_representatives`、`_refresh_trae_cn_siblings` |
| F20 | 自动签到日志聚合、立即执行与清空 | CN 两端 | `/api/trae/auto-checkin/*` | `scheduler.run_trae_cn_all`、`trae_cn_checkin_logs`、`clear_trae_cn_checkin_logs` |
| F21 | 签到元数据持久化 | 四端 | 自动 | `scheduler._persist_trae_checkin_info`、`trae._checkin_meta` |
| F22 | 卡片「打开」即切换并启动客户端 | 四端 | 卡片 / 列表行「打开」 | 前端 `openAccount`、`account_switch.switch_account` |
| F23 | TRAE 切号写入 `storage.json` | 四端 | `/api/accounts/switch` | `trae_switch._switch_locked`、`_compose_storage` |
| F24 | 切号备份、回读校验、失败回滚与重启 | 四端 | 自动 | `trae_switch._backup` / `inject_account` / `switch_account` |
| F25 | 切号后记录最近使用 / 最近切号 | 四端 | 自动 | `store.touch_account_recency`、`accounts.update_account` |
| F26 | 启动后异步刷新资料 / 套餐 / 额度 | 四端 | 自动 | `trae.schedule_metadata_refresh`、`refresh_account_metadata` |
| F27 | 多实例创建、启动、停止、绑定与删除 | 四端 | 平台设置 → 实例 | `instances.py`（`trae_cn_instances.json` 等） |
| F28 | 实例绑定注入与运行上下文追踪 | 四端 | 启动实例 / 绑定 | `instances._bind_instance_account`、`trae_bound_account_contexts` |
| F29 | 平台家族总览、当前账号与最近使用排序 | 四端 | 首页 / TRAE 系列 | `report.py`、`server.py` `/api/accounts` |
| F30 | 前端 TRAE 额度展示（主信息 + 指标） | 四端 | 卡片 / 明细 / 列表 | `web/app.js` `traeUsageSummary`、`traeQuotaMetaHtml` |
| F31 | TRAE 套餐 / 有效性筛选、排序、标签分组 | 四端 | 账号页工具栏 | `PF_TRAE_PLAN`、`PF_TRAE_VALID`、`PF_SORT`、`PF_GROUP` |
| F32 | TRAE 卡片 / 列表视图切换 | 四端 | 账号页工具栏 | `PF_VIEW`、`data-pf-view`、`traeTableRow` |
| F33 | TRAE 自动签到配置与日志弹窗 | CN 两端 | 平台工具栏时钟按钮 | `openTraeCheckinModal` 等前端函数、`#modal-trae-checkin` |
| F34 | 账号备注、标签、隐藏与批量移除 | 四端 | 账号卡片 / 列表行 | `store.account_meta`、`/api/account-meta` |
| F35 | 敏感凭据与原始快照加密存储、旧库迁移 | 四端 | 自动 | `store.encrypt_managed_fields` / `decrypt_managed_row`、`token_vault` |
| F36 | 本地服务同源、Host 与 session token 校验 | 所有平台 | 自动 | `server.py` `_guard_request` / `_guard_api_token` |

## 4. 详细功能模块

### 4.1 账号读取、合并与缓存

#### 4.1.1 本机读取（`trae.read_local_accounts`）

1. 解析 `local_storage_paths(platform)`：环境变量覆盖优先，其次平台默认目录下的 `User/globalStorage/storage.json`。
2. 读取并解析 JSON，找出 `iCubeAuthInfo://icube.*` 加密的 auth 数据（兼容 `iCubeAuthInfo://icube.cloudide` 以及等价 auth key 的自适应发现）。
3. 解密 `tc` 信封得到 `iCubeAuthInfo`：提取 UID（`userId` / `uid` / `account.uid`）、access/refresh token、`expiredAt` / `refreshExpiredAt`、`tokenReleaseAt`、host、`authClientId`、`loginRegion`、`userRegion`、`platformId`、账号 profile（昵称、邮箱）与设备信息。
4. 设备密钥：遍历 `iCubeAuthInfo://icube-dc:<device_id>`，取 `privateKeyPEM` 作为 `device_key`，对应 `device_id` 写到账号。
5. 原始快照：`trae_auth_raw`（解密后的 auth 对象）、`trae_profile_raw`（账号 profile）、`trae_server_raw`（`iCubeServerData://icube.cloudide`）、`trae_entitlement_raw`（`iCubeEntitlementInfo://icube.cloudide`）、`trae_usertag_raw`（`iCubeAuthInfo://usertag`）原样保留（字符串或对象）。
6. 解析结果按文件签名缓存，同一 UID 只保留一条；返回附带 `platform`、`source_file`。

#### 4.1.2 当前账号判定（`trae.current_local_uids`）

- 先确认本机 `storage.json` 所在路径与平台匹配，只在目标路径存在且可解析时继续。
- 优先从 `read_local_accounts` 的缓存中取该文件的账号 UID（即 `iCubeAuthInfo://icube.cloudide` 对应账号）。
- 回退读取 `iCubeAuthInfo://usertag`：解密得到 `UID → tag` 映射，CN 端取 `cn/china/空` 的 UID，国际端取非 `cn/china` 的 UID；只有一个 UID 时直接采用。
- 只返回一个 UID（`{uid}` 或空集合），避免“当前使用”出现多选。

#### 4.1.3 账号模型与状态

`my_accounts` 字段（TRAE 相关）：

| 字段 | 用途 |
|---|---|
| `id` / `platform` / `uid` / `name` / `email` | 账号身份（`id = <platform>_<sha1(uid)[:16]>`） |
| `access_token` / `refresh_token` / `device_key` | 凭据（`enc:v1:...` 密文落库） |
| `token_type` / `expires_at` / `refresh_expires_at` | token 元数据 |
| `device_id` / `machine_id` | 设备标识（用于 DeviceProof 与请求头） |
| `extra` | 加密后的补充数据：原始快照、路由信息、签到元数据、`checkin_device_id` 等 |
| `plan_type` / `plan_reset_at` | 套餐标识与重置时间 |
| `status` / `status_reason` / `last_error` | `ok` / `invalid` 与原因 |
| `quota_query_last_error` / `quota_query_last_error_at` / `usage_updated_at` | 额度查询错误与最近更新时间 |
| `last_used` / `last_switched_at` | 最近使用 / 最近切号时间（只前移不倒退） |
| `enabled` / `schedule_minute` / `schedule_date` | 是否参与自动签到与当日随机分钟 |
| `last_checkin_date` / `last_checkin_status` / `last_checkin_message` | 最近签到结果 |
| `credits_json` / `credits_updated_at` / `credits` | 最近一次额度明细缓存 |

`accounts.upsert_account()` 在 `data` 中读取 `token_type / expires_at / refresh_expires_at / plan_type / plan_reset_at / status_reason / usage_updated_at / last_used / status`，并写入 `extra`（经 `store.encrypt_managed_fields` 透明加密）；更新时 `last_used = MAX(COALESCE(last_used,0), ?)` 保持单调。

### 4.2 OAuth 登录、回调恢复与粘贴 Token

#### 4.2.1 OAuth 流程（`trae.start_login` / `poll_login` / `_finish_login`）

1. **选择平台与客户端信息**：`platform_of(platform)` 归一化；`client_info(platform)` 从已安装的 TRAE 客户端 `product.json` / `package.json` 只读探测 client_id 与版本（缓存 60 秒），失败用 `PLATFORM_INFO` 的默认 client_id（`ono9krqynydwx5` / SOLO `en1oxy7wnw8j9n`）与 `APP_VERSION`。
2. **登录引导**：生成 `trace`（登录 session id），调用 `GetLoginGuidance`（国内依次尝试 `api.trae.cn`、`api.trae.com.cn`、`www.trae.cn`；国际尝试四个 auth origin），取回 `LoginHost`；失败回退 `https://www.trae.cn` / `https://www.trae.ai`。
3. **PKCE 与设备标识**：生成 P-256 密钥对与 `code_challenge`（`_pkce`），设备号按平台生成（CN 15 位 / 国际 19 位；`machine_id` 64 / 32 位 hex；`device_type` 取 `mac` / `windows` / `linux`），携带 `auth_from`（`trae` / `solo`）与客户端版本拼装授权 URL，并注入 `loginSessionId`。
4. **本地回调**：默认启动本机回环 HTTP 服务（端口 0 由系统分配）接收回调；也支持用户手动把回调 URL 粘贴提交（`submit_callback_url`）。
5. **回调解析**：从 query 与 fragment 中提取 `code` / `authCode`、`error`、`isRedirect`、`authCodeInfo` 等参数；校验 `authCodeInfo` 是否过期、回调 origin 是否属于该 session 的官方 origin；识别错误与取消。
6. **换取 token**：`_exchange_by_auth_code` 调 `/trae/api/v3/oauth/ExchangeToken`，请求带 `DeviceProof`（对 `ClientID + Timestamp + Nonce` 等字段用设备私钥 P-256 签名，`_official_exchange_body` / `_p256_sign_der`）；失败回退旧接口 `/cloudide/api/v3/trae/oauth/ExchangeToken`（refresh token 回调路径 `_exchange_refresh_callback` 同理）。
7. **获取用户信息**：`GetUserInfo` 取昵称、邮箱、UID、套餐等，`_extract_account_fields` 合并 exchange 与 user_info 字段（令牌、有效期、设备、区域、账号 profile）。
8. **落库**：`accounts.upsert_account()` 写 `my_accounts`，同时把 `trae_auth_raw` / `trae_profile_raw` / `trae_entitlement_raw` / `trae_server_raw` / `trae_usage_raw` 等原始快照写入 `extra`；完成后清缓存并刷新总览。
9. **重新授权**：失效账号可走同一 OAuth 流程重新登录，按 `(platform, uid)` 覆盖同一账号，保留备注 / 标签 / 签到状态等账号元数据。

#### 4.2.2 pending 会话持久化与手动回调

- OAuth 进行中的 session（trace、verifier、state、平台、回调端口等）持久化到数据目录的 pending 文件，按平台隔离：`trae_cn`、`trae_solo_cn`、`trae`、`trae_solo` 各自独立，避免一端的新会话被另一端读取或覆盖；国际版旧格式（未分平台）的 pending 仍可被 `trae` 读取兼容。
- 进程重启后 `poll_login(login_id)` / `submit_callback_url(login_id, url)` 可通过 pending 恢复并完成登录；`_pending_files_for_platform` 负责收集有效文件与清理过期文件（`LOGIN_TTL = 600` 秒）。
- 手动提交回调地址时先做 URL 解析与平台校验，再走与本地回调相同的 `_finish_login` 路径。

#### 4.2.3 粘贴 Access Token 新增（`trae.add_with_token`）

- 去掉 `Bearer ` 前缀，校验 token 形态（支持 JWT 与不透明 token）。
- 用 token 调 `GetUserInfo` / 额度接口补全 UID、昵称、邮箱、套餐、过期时间、原始快照。
- 写入 `my_accounts`（`(platform, uid)` 去重），随后触发一次额度刷新写入 `credit_detail`。
- 对缺失设备号的账号生成并持久化设备标识。

### 4.3 token 生命周期

#### 4.3.1 续期（`trae._refresh_token`）

1. 读取账号当前 refresh token（必要时从 `trae_auth_raw` 的 `refreshToken` / `refreshExpiredAt` 取）。
2. 优先走官方 `ExchangeToken`（DeviceProof 签名，`_official_exchange_body`）：以 refresh token 换取新的 access/refresh token 与有效期。
3. 失败回退旧接口 `POST /cloudide/api/v3/trae/oauth/ExchangeToken`。
4. 成功后写回 `access_token` / `refresh_token` / `expires_at` / `refresh_expires_at` / `token_type`，并同步 `auth_raw` 中的 `token/accessToken/refreshToken/expiredAt/refreshExpiredAt/tokenReleaseAt`（`_merge_auth_raw`）。
5. 失败时：认证类错误（401/403、1001/1014 等）写 `status=invalid` 与 `status_reason`；其它错误保留账号为 `ok` 并记录 `last_error`，不覆盖现有有效 token。
6. 同一账号的刷新用 `_account_token_lock`（进程内 RLock）串行化，幂等重入安全。

#### 4.3.2 启动前刷新窗口（`should_refresh_for_launch`）

- 对齐 Cockpit：access token 距过期 ≤ 24 小时，或剩余有效期小于生命周期后 1/3（`tokenReleaseAt` 起算）时，启动前才轮换。
- 无法确定过期时间时视为需要刷新。
- 若账号属于运行中的绑定实例（`instances.trae_running_bound_accounts()`），`prepare_credentials_for_launch` 直接跳过轮换，避免与客户端自身刷新冲突。
- 切号与实例绑定启动都先调用 `prepare_credentials_for_launch`，只有实际轮换成功才继续；不满足窗口时直接使用账号库凭据。

#### 4.3.3 采纳客户端更新的登录态

- 切号/刷新前读取客户端 `storage.json` 当前登录态（`_decode_auth`），若与目标账号同 UID 且客户端 token 更新鲜（access/refresh 不同，或 `refreshExpiredAt` 更晚），先采纳客户端凭据回写账号库（`_adopt_client_credentials` / `_apply_runtime_record`），再把最新凭据写回客户端。
- `_apply_runtime_record` 同时把 `trae_auth_raw / profile_raw / entitlement_raw / usage_raw / server_raw` 等快照同步回账号 `extra`。
- 只采纳同 UID 的登录态，不跨账号覆盖。

#### 4.3.4 手动刷新与后台刷新

- `POST /api/accounts/refresh-token`（body：`platform`、`account_id`）→ `trae.refresh_account_token`：
  - 运行中实例保护：只调用 `refresh_account_credits(..., allow_refresh=False)` 刷额度，返回 `protected: true`、`message: "实例运行中，仅刷新额度"`。
  - 否则按启动窗口判断是否轮换 token；采纳客户端新凭据时跳过轮换。
- 额度刷新收到 401/403 时按需续期一次（`_v2_pay` / `_auth_get_json` 内 `retry` 重试）。
- `platform_refresh.py` 定时刷新 TRAE 账号额度；对运行中绑定实例只刷额度不轮换 token。
- `token_keeper.py` 同样覆盖 TRAE；运行中实例账号跳过保活，失败按退避策略冷却。

#### 4.3.5 启动后元数据刷新与幂等修复

- `schedule_metadata_refresh(acc_id, storage_path)` 在后台线程调用 `refresh_account_metadata`：
  1. `_post_refresh_profile`（`GetUserInfo` / CheckLogin / profile 接口）刷新昵称、邮箱、套餐、状态；仅明确的 CheckLogin 失效才尝试修复。
  2. `refresh_account_credits` 刷新额度并写回 `credit_detail`、`plan_type`、`plan_reset_at`、`usage_updated_at`。
  3. 资料或状态无变化时不写库；`_login_valid is False` 且无法修复时写 `status=invalid`。
- 幂等修复（`_repair_idle_storage`）：当 CheckLogin 判定失效且账号绑定在一个**空闲**实例（`_idle_bound_storage`）时，先记录 `storage.json` 的 SHA-256，强制轮换 token，再次确认 storage 文件未被客户端并发修改且实例仍空闲，才用新凭据重写该实例登录态；网络期间文件变化则放弃覆盖。
- 额度刷新期间的并发保护：`refresh_account_credits` 在锁内记录刷新前的 `(access_token, refresh_token)`，落库前若账号凭据已被其它线程更新，则放弃旧额度结果（抛 `RuntimeError`），避免旧额度覆盖新凭据。
- 非认证类额度查询失败写入 `quota_query_last_error` / `quota_query_last_error_at`，成功后清除。

### 4.4 额度、积分模型与套餐识别

#### 4.4.1 数据获取（`trae.fetch_credits` / `refresh_account_credits`）

1. **usage**：`_pay_call(acc, "usage", ...)` → `ide_user_ent_usage`（v1 优先，404/405 回退 v2），返回 `user_entitlement_pack_list`、`usage_summary`、`total_balance`、`total_quota`、`total_amount`、`expiring_soon_credits`、`is_credits_billing` 等字段。
2. **pay status**：`_pay_call(acc, "pay", ...)` → `ide_user_pay_status`，取 `user_pay_identity_str`、`entitlementInfo.identityStr`、`identityStr`。pay 返回非零 `code` 时丢弃该响应（不污染套餐字段）。
3. **签到状态**：仅 CN 两端，调用 `checkin_credits/status` 取 `checked_in` 用于标记今日是否签到；状态为认证错误时抛 `TraeAuthError`。
4. 错误处理：usage 返回对象带 `__error__ == "auth"` 抛 `TraeAuthError`；其它 `__error__` 抛 `RuntimeError`；usage 顶层或根节点 `code` 非零视为无效（认证类 code 抛 `TraeAuthError`，其它抛 `RuntimeError`）。
5. 明细组装：遍历 `user_entitlement_pack_list`，只处理包含 `credits_limit` 或 `credits_amount` 任一字段的包（不按 status / is_hide 过滤）；`limit == -1` 记为不限量；`limit > 0` 计算剩余 `max(limit - used, 0)`；按名称/分组是否含“每月”归入 `monthly`（基础体验包）、按 product_type 是否主套餐归入 `base`（会员积分）或 `activity`（奖励积分）；生成 `groups`、`monthly` 汇总、`total`、`total_amount`、`consumed`、`expiring_soon`。
6. 落库（`refresh_account_credits`）：
   - 写 `credit_detail`（`accounts.set_credit_detail`）——含 `usage_model / used_percent / spent_usd / total_usd / identity_str / basic_* / bonus_* / credits_* / fast_request_* / reset_at / plan_reset_at / monthly / groups` 等。
   - 写账号字段：`status=ok`、`last_error=None`、`status_reason=None`、清除 `quota_query_last_error*`、`plan_type`、`plan_reset_at`、`usage_updated_at`、`last_used`。
   - 原始快照写 `extra.trae_usage_raw` 与 `extra.trae_entitlement_raw`，删除已不存在的 `quota_query_last_error*`。
   - `checked_in == True` 时 `accounts.mark_checked_in`。
   - 认证错误：写 `status=invalid`、`status_reason`、`quota_query_last_error*`，再抛出。
   - 普通错误：只写 `quota_query_last_error*`，不改账号状态。
   - 缺失 `checkin_device_id`（CN）时生成账号级 16 位纯数字设备号并持久化。

#### 4.4.2 额度模型（`trae._trae_usage_model`，对齐 Cockpit `getTraeUsage`）

输入：`usage`（usage 接口响应）、`pay`（pay status 响应）、`prefer_cn`（国内端为真）、`extra`（账号额外快照）、`plan_reset_at`（账号已存的重置时间）。

1. **有效性**：`usage_roots = _usage_root_records(usage)`（顶层及 `data/Result/result/payload/user_current_entitlement_list/ide_user_ent_usage` 等）；任一根节点 `code` 非空且非零 → usage 视为无效，不产生任何“0 额度”假象。
2. **权益包集合**：`all_packs = _usage_packs(usage)`；`packs = all_packs` 去掉 `product_type=3`（PROMO_CODE）。
3. **主套餐选择**：按 `TRAE_PLAN_ORDER_CN` / `TRAE_PLAN_ORDER` 在 packs 中选第一个匹配 product_type 的包（国内优先 CN_EXPRESS 100 → ULTRA 6 → PRO_PLUS_PACK 5 → PRO_PLUS 4 → PRO 1 → TRIAL 9 → LITE 8 → FREE 0；国际 6 → 4 → 1 → 9 → 8 → 0）；没有包时 `selected=None`。
4. **credits 模型**：存在 `is_credits_billing` 为真时优先；遍历 `all_packs`（不过滤 promo/隐藏）聚合 `credits_limit` / `credits_amount`：`limit == -1` 记不限量；`limit > 0` 累加限额与剩余；`cap` 非 0 的包累加已用；`known=False` 或不限量时 `credits_limit/remaining` 为 `None`；`used_percent = clamp(used / limit × 100, 0, 100)`（不取整）；`usage_exhausted = 非不限量且 remaining == 0`；`spent_usd/total_usd/pay_as_you_go_*` 置空；`fast_request_per_month / can_get_express_status / solo_parallel_limit / has_solo_package` 置空/False（与 Cockpit credits 分支不注入 CN 明细一致）。
5. **fast_request 模型**：仅 `prefer_cn`；从 `all_packs` 取可见活跃包（`_visible_active_pack`：`is_hide` 为真则不可见；`status`/`entitlement_status` 为空或等于 1 才可见，含 promo 包）统计 `premium_model_fast_request_limit`（`-1` 表示不限量）与 `premium_model_fast_amount`；存在 `user_current_entitlement_list` 来源的 dashboard payload 或快限量字段证据时生效。计算 `fast_request_limit / available / used`，`used_percent`：不限量 → 0，限额 > 0 → `clamp(round(used / limit × 100), 0, 100)`，否则 `None`；`usage_exhausted = 非不限量且 available == 0`。
6. **USD 模型**：主套餐包 `basic_usage_limit`（负数视为无）与 `basic_usage_amount`、`bonus_usage_limit` / `bonus_usage_amount`；国内端若没有有效权益包或 `basic_quota` 为空/≤0 → `usage_model = "unknown"`、`used_percent = None`；国内端有正配额或国际端有包 → `usd`，有正配额时 `used_percent = clamp(round(basic_usage / basic_quota × 100), 0, 100)`，无正配额时国内为 `unknown`、国际为 0%；无任何包时国内 `unknown`、国际 `usd` 且为空。
7. **耗尽判定（非 fast_request/credits）**：对 product_type ∈ {0,1,2,4,6,8,9} 的包逐个判断 `basic_usage >= basic_limit`（对 {0,1,4,6,8,9} 还需 `bonus_usage >= bonus_limit`，bonus_limit 为空/负不算耗尽）；全部耗尽才算 `usage_exhausted`。
8. **时间与套餐信息**：`reset_at` 取主套餐 `entitlement_base_info.end_time + 1`（统一为秒），缺失时用账号 `plan_reset_at`；`next_reset_days`、`next_billing_at`、`is_active = (status == 1)`、`is_canceled = (status == 3)`、`is_billed_yearly = (period_type == 2)`、`consuming_product_type`（`is_flash_consuming` 的包类型，默认 FREE）、`has_package`（存在 PACKAGE 2 或 PRO_PLUS_PACK 5）等。
9. **CN 权益明细附加字段**（非 credits 模型）：`fast_request_per_month`、`can_get_express_status`、`solo_parallel_limit`、`has_solo_package` 从 `trae_entitlement_raw / trae_server_raw / pay` 中取；国际端恒为空 / False；`has_solo_package` 还包含 `has_package`；无包时 `has_package` 回退 CN Solo 权益。
10. **套餐标识 `identity_str`**：优先国内主套餐 `display_desc`；其次按 product_type 映射（100→CNExpress、6→Ultra、5/4→Pro+、1→Pro、9→Pro、8→Lite、0→Free 等）；都没有时回退 `trae_entitlement_raw / trae_server_raw / pay` 的 `user_pay_identity_str` / `identityStr`、账号 `extra.plan_type`，最终 "Free"。

`detail` 附加：`plan` 取 `PLAN_LABEL` 映射（`free/免费/免费版 → 免费版`、`pro → Pro`、`pro+ → Pro+`、`lite → Lite`、`ultra → Ultra`、`trial → Pro`、`cnexpress → CNExpress`、`enterprise → 企业版`、`team → 团队版`），否则原样返回。

#### 4.4.3 手动刷新入口

- `POST /api/accounts/<id>/credits`（`_account_action` action=credits）：`trae.refresh_account_credits`，返回 `credit_detail`；`checked_in` 时 `mark_checked_in`；`report.sync_platform`。
- `POST /api/accounts/credits/refresh`：按平台/全部刷新（见 `server.py`）。
- `POST /api/accounts/refresh-token`：刷新凭据（TRAE 运行中实例只刷额度）。
- 前端卡片刷新按钮（`data-act="credits"`）与工具栏刷新（`data-act="pf-refresh"`）。

### 4.5 每日签到与自动签到

#### 4.5.1 手动签到（`trae.get_status` / `trae.claim`）

- 仅 `trae_cn`、`trae_solo_cn` 支持（`CHECKIN_PLATFORMS`），其它端 `is_checkin_platform` 为 False 返回 unsupported。
- 请求头：`x-user-region`（由 `_account_routing` 得到）、Cookie、账号 `checkin_device_id` 等（`_checkin_headers`）。
- `get_status`：`POST checkin_credits/status`；`code != 0` 或 HTTP ≥ 300 视为失败并给出消息；成功返回 `checked_in`、`credits`、`extra_credits`、`enable` 及 `_checkin_meta` 字段（`last_checkin_time`、`checkin_streak`、`checkin_rewards`、`checkin_dates`、`streak_bonus_days`、`streak_bonus_credit`）。
- `claim`：
  - HTTP ≥ 300：401/403 或 1001/4014 等认证码 → `status=invalid, auth=True`；否则 `status=failed`。
  - `code == 9095`（今日已签到）：复查 `get_status` 取 `credits` 与元数据，返回 `status=already_checked`。
  - 其它非零 `code`：非认证错误时先复查状态，若 `checked_in=True` 则返回 `already_checked`（对齐 Cockpit 的“报错但已入账”兜底）；否则 `failed`。
  - `code == 0`：复查状态取 `credits`，合并 `_checkin_meta` 后返回 `status=success`。
- 账号级 16 位纯数字 `checkin_device_id` 生成并持久化（`ensure_checkin_device_id` / `_checkin_device_id` / `_valid_checkin_did`）。
- 签到设备号缺失或非法时，额度刷新会自动补写（`refresh_account_credits`）。

#### 4.5.2 签到元数据持久化

`run_checkin` 完成后对 TRAE 平台调用 `scheduler._persist_trae_checkin_info`：

- 仅在 `status` 为 `success` 或 `already_checked` 时写入。
- 写入 `extra`：`last_checkin_time`、`checkin_streak`、`checkin_rewards`、`checkin_dates`、`streak_bonus_days`、`streak_bonus_credit`；接口未返回连续天数时本地递增（成功 +1，已签至少 1）；未返回时间时写当前时间；未返回奖励但 `credits` 非空时写 `{"credit": credits}`。
- 同时调用 `accounts.record_checkin(..., duration_ms=...)` 写 `checkin_logs`（含平台、账号、动作、状态、消息、积分、耗时）。
- 签到成功后对 CN 兄弟端同 UID 账号尝试 `refresh_account_credits`（`_refresh_trae_cn_siblings`）。

#### 4.5.3 自动签到调度

- TRAE CN 家族使用独立配置（`meta.checkin_configs["trae_cn"]`）：默认 `enabled=False`、窗口 `360–720` 分钟（06:00–12:00）、`max_retries=0`、`retry_interval=5` 分钟、`xhx_claim_auto_open=True`（与 WorkBuddy 等共用结构但 TRAE 独立保存，不覆盖其它平台）。
- 配置接口：`GET/POST /api/trae/auto-checkin/config`；`POST` 校验窗口起止（0 ≤ start < end ≤ 1440）、重试次数（0–10）、重试间隔（1–60 分钟），保存后会为该平台账号的当天在窗口内重新随机一个 `schedule_minute`。
- `scheduler._tick`（约每 4 秒一轮）：遍历 `my_accounts`：
  - 跳过国际端（`not is_checkin_platform`）与未启用账号；
  - CN 双端同 UID 只保留代表账号（账号 ID 字典序最小）执行，另一账号若代表今天已成功则跳过并记入 `trae_cn_done`；
  - 到 `schedule_minute` 且今日未成功、未在重试退避期内才执行 `run_checkin(..., action="auto")`；
  - 成功清理重试状态并触发 `report.sync_platform`；`invalid / inactive / unsupported` 终止当天重试（`_retry_stop`）；其它失败按 `max_retries`（0 视为无限）指数退避。
- `run_trae_cn_all(conn, force=True)`：立即签到入口。`force=False` 时遵守 `enabled` 配置（“立即执行”传 `force=True` 忽略开关）；无论 `force` 与否，实际写入 `checkin_logs` 的 `action` 统一为 `"auto"`，不会污染手动签到记录。

#### 4.5.4 自动签到日志

- `scheduler.trae_cn_checkin_logs(conn, limit=30)`：
  - 先取最近 N 个**不同日期**（`action='auto'` 且平台为 CN 两端），再读取这些日期的全部自动日志，避免账号多或重试多时按固定行数截断漏明细；
  - 同一天按账号（`account_id`）保留最新一条明细（按 id 倒序，先者为新），累加每条日志的 `duration_ms`；
  - 输出结构：`{ok, logs: [{id, timestamp, date, duration_ms, total_accounts, success_count, already_checked_count, failed_count, inactive_count, status, details: [{accountId, email, status, time, message, credit}]}], total}`；`status` 取值 `no_accounts / success / partial / failed`；`inactive` 明细不计入 `total_accounts`。
- `scheduler.clear_trae_cn_checkin_logs(conn)`：只删除 TRAE CN 两端的 `action='auto'` 日志，不删除手动签到记录。
- API：`GET /api/trae/auto-checkin/logs?limit=N`（1–100）、`POST /api/trae/auto-checkin/logs/clear`、`POST /api/trae/auto-checkin/run-now`（body 可带 `force`，默认 True）。
- 前端弹窗（`#modal-trae-checkin`）：启用开关、起止时间、重试次数与间隔、刷新/清空/立即执行/保存按钮、按日折叠的运行日志（状态、计数、耗时、逐账号明细与错误消息）；`Escape` 可关闭。

### 4.6 账号切换

#### 4.6.1 入口

- 前端账号卡片与列表行「打开」按钮（`data-act="open-app"`）：
  - 非当前账号：`POST /api/accounts/switch`（兼容 `/api/wb/switch`，body `{platform, account_id}`），由 `account_switch.switch_account` 分发到 `trae_switch.switch_account`；成功后启动客户端并刷新「当前使用」缓存。
  - 已是当前账号（`already_current`）：直接打开客户端，并在后端 `server.py` 中对 TRAE 调用 `trae.schedule_metadata_refresh` 异步刷资料/额度。
- 只读账号与托管账号共用同一套按钮事件；TRAE 四端均在 `SWITCH_PLATFORMS` 内。

#### 4.6.2 切号流程（`trae_switch._switch_locked`）

1. 读取账号（`accounts.get_account`），校验平台的 `access_token` 存在；失效账号（`status=invalid` 或 reauth 标记）直接拒绝。
2. 定位客户端 `storage.json`：默认平台目录或实例目录（`config_dir`）；应用路径经 `apps` 解析（`Trae CN.app` / `TRAE SOLO CN.app` / `Trae.app` / `TRAE SOLO.app` 等）。
3. 若账号不在免刷新窗口（`trae.should_refresh_for_launch` 为真），先 `prepare_credentials_for_launch` 轮换凭据；运行中实例跳过轮换。
4. 停止客户端（`_running_pids` 按应用路径与平台匹配 PID，避免误停其它平台客户端）。
5. **重新读取** `storage.json`（客户端退出时可能刷盘），再解析当前 `iCubeAuthInfo`：
   - 若当前客户端已登录的正是目标账号（UID、access、refresh 相同）→ 直接返回 `already_current`，记录最近使用后启动客户端。
   - 否则若当前客户端同 UID 但凭据更新鲜 → `_adopt_client_credentials` 采纳客户端凭据回写账号库，再继续写回。
6. 备份 `storage.json` 到备份目录（保留最近 5 份，`_backup` / `_prune_backups`）。
7. 构造新的登录态（`_build_auth` + `_compose_storage`）：
   - **模板优先级**：以目标账号 `extra.trae_auth_raw` 为模板保留 `scope`、`sessionState`、`avatar_url`、`description`、`storeCountryCode`、`storeCountrySrc`、`storeRegion`、`loginScope`、`userTag` 等字段与自定义字段；当前 storage 仅补充目标模板中不存在的未知字段（排除 `uidFusionInfo` / `exchangeResponse` / `cookie` / `Cookie` 等旧账号痕迹）。
   - 覆盖令牌与时间：`token` / `accessToken` / `refreshToken`、`userId`、`expiredAt`、`refreshExpiredAt`、`tokenReleaseAt`（模板有则保留，否则当前时间）、`host` / `loginHost`（账号路由）、`authClientId`（模板 → extra.client_id → 平台默认）、`userRegion`（模板优先，否则按平台区域）、`loginRegion`、`platformId`、账号 profile（昵称 / 邮箱 / UID；`scope` 默认 `marscode`，`loginScope` 默认 `auth_from` 或 `trae`）。
   - `tokenType`：账号或模板有 `tokenType` 时才写，避免给不需要的账号强加字段。
   - 设备：`iCubeAuthInfo://icube-dc:<device_id>` 写入账号设备私钥（模板或账号既有）；`iCubeAuthInfo://usertag` 合并目标 UID → 区域标签（保留原有其它 UID 映射，保持原加密格式）。
   - 服务/权益原始数据：`_server_and_entitlement_values` 把账号 `trae_server_raw` / `trae_entitlement_raw`（缺省时回退模板或当前 storage）写回 `iCubeServerData://icube.cloudide` / `iCubeEntitlementInfo://icube.cloudide`。
   - 顶层其它键保留不动（只重写与登录相关的键）。
8. 写文件：`_write_private` 使用临时文件 + 原子替换（POSIX 0600），随后回读解析校验 UID 与令牌是否写入成功。
9. 成功后：
   - 把最终写入的 `iCubeAuthInfo` 回写账号 `extra.trae_auth_raw`，并写 `last_used = last_switched_at = 当前时间`；`store.touch_account_recency(conn, plat, acc_id, switched=True, ts=...)`。
   - 若需要启动客户端，`wb_switch._launch_client(app_path)`；启动成功后 `trae.schedule_metadata_refresh(acc_id, storage_path)` 异步刷资料与额度。
10. 失败处理：任一步骤异常 → 恢复备份（覆盖回原 `storage.json`），重启原客户端（若先前已停止），返回 `{ok: False, error}`，不会留下半写入的登录态或停掉的客户端。

#### 4.6.3 切号后的其它行为

- 切号不迁移会话（与 Cockpit 一致）。
- 卡片元数据（备注 / 标签）按 `(platform, uid)` 保存在账号元数据表中，切号不改变账号身份，元数据保留；`last_used` / `last_switched_at` 前移。
- `already_current` 分支也会记录 `touch_account_recency`（最近使用）。

### 4.7 多实例管理

实现：`wooldash/instances.py`（TRAE 支持创建、启动、停止、绑定、删除、默认实例）。

- 实例配置文件：`trae_cn_instances.json`、`trae_solo_cn_instances.json`、`trae_instances.json`、`trae_solo_instances.json`；默认数据目录可用 `TRAE_CN_DATA_DIR`、`TRAE_SOLO_CN_DATA_DIR`、`TRAE_DATA_DIR`、`TRAE_SOLO_DATA_DIR` 覆盖。
- 实例字段：实例 ID、名称、`userDataDir`、`bindAccountId`、`lastPid` / `lastPidStart`（运行检测）等。
- 绑定/启动（`_bind_instance_account`）：
  1. 取托管账号并校验平台一致；
  2. `trae.prepare_credentials_for_launch(account)` 按启动窗口决定是否轮换 token（运行中不轮换）；
  3. `trae_switch.inject_account(account, config_dir, platform)` 写实例目录的 `User/globalStorage/storage.json`（与切号同一套 `_build_auth` / `_compose_storage` / `_merge_usertag` / `_device_key_entry` 逻辑）；
  4. `store.touch_account_recency(conn, platform, bind_id, switched=True)`；
  5. 启动进程并记录 PID；`start_instance` 对 TRAE 一律 `trae.schedule_metadata_refresh(bind_id, storage_path)` 异步刷资料/额度。
- 运行上下文：`trae_bound_account_contexts()` 汇总默认实例与子实例当前绑定的账号及其 `storage.json` 路径、是否在运行（按 `lastPid` / `lastPidStart` 检测），按 `(platform, account_id, storage_path)` 去重，允许同一账号同时绑定并运行多个实例；`trae_running_bound_accounts()` 返回 `account_id → storage_path`。
- 保护效果：账号有任一运行中绑定实例时，手动刷新、Token Keeper 与启动前准备都只刷额度不轮换 token，避免与客户端并发刷新 refresh token。
- 实例目录注入与删除有路径安全校验（拒绝越界、系统目录）；删除是否移除文件由 `removeFiles` 参数决定。

### 4.8 导入与导出（`wooldash/transfer.py`）

#### 4.8.1 本机导入

- 读取本机 `storage.json` 的当前账号（`_parse_trae_storage_root`），保留 auth/profile/server/entitlement/usertag 原始数据与 `login_region`、`api_host`、`login_host`、`client_id`、`token_type`、`expires_at`、`refresh_expires_at`、`plan_reset_at`、`status_reason` 等字段，作为 `extra` 写入账号库。

#### 4.8.2 Cockpit 导入

- `_parse_cockpit_file` 解析 Cockpit 加密账号文件（设备密钥解密），保留 Cockpit 的 `trae_auth_raw / trae_profile_raw / trae_entitlement_raw / trae_usage_raw / trae_usertag_raw`、`token_type`、`plan_reset_at`、`last_used`、`device_id` / `machine_id` / `device_key` 等字段。

#### 4.8.3 JSON 导入导出

- 导入（`import_payload`）：支持本工具导出格式、Cockpit 账号数组与带 `trae_auth_raw` / `extra` 的嵌套格式；`raw_extra` 保留 `trae_auth_raw / trae_profile_raw / trae_server_raw / trae_entitlement_raw / trae_usage_raw / trae_usertag_raw / api_host / login_host / login_region / client_id`；按 `authClientId` / `platformId` 等归一化平台；`status` 支持 `invalid`（来自 `reauth_required` 或显式字段）。
- 导出（`export_accounts`）：每条含 `id`、`kind: "trae"`、`platform`、`uid`、`name`、`email`、`plan`、`access_token`、`refresh_token`、`token_type`、`expires_at`、`refresh_expires_at`、`plan_type`、`plan_reset_at`、设备字段、六类原始快照（auth/profile/entitlement/usage/server/usertag）、`status`、`status_reason`、`quota_query_last_error*`、`usage_updated_at`、`last_used`、`last_switched_at`、`credits`、签到摘要与 `user_id` 等。
- 支持按账号 ID 导出（导出前按 `id` 过滤，导出后删除再导入可完整恢复）；脱敏导出会递归清空嵌套 token 字段。
- JSON 导出→删除→再导入的 round-trip 在测试中覆盖六类快照、套餐与 `plan_reset_at`。

### 4.9 总览、当前账号、最近使用与元数据

- `report.py`：平台家族 `trae_cn` 包含 TRAE 四端；`/api/overview` 输出平台分组与额度摘要；`/api/accounts` 将托管账号与只读账号合并展示，`last_used = max(账号库 last_used, recency 记录 last_used)`，`last_switched_at` 同理，并按 `last_used` 倒序。
- 当前账号：`report.current_account_uids()` 对每个 TRAE 平台调用 `trae.current_local_uids(platform)`，带 5 秒内存缓存（`force=True` / `clear_current_accounts_cache()` 清除）；前端当前账号徽章「当前使用」据此显示，切号成功后清除缓存刷新。
- 元数据：备注 / 标签 / 多标签 / 隐藏 / 批量移除保存在 `store.account_meta`（按平台 + 账号），TRAE 前端卡片与列表行都提供重命名 / 标签编辑入口（`data-act="rename-account"`）。
- 排序：前端 `PF_SORT` 提供默认、最近使用优先（`last_used`）、按套餐、额度高/低、到期近/远、待签到优先、按名称；「当前使用」账号始终排最前。

### 4.10 前端展示与交互（`web/app.js` / `index.html` / `app.css`）

#### 4.10.1 额度展示

- `traeUsageSummary(a)` 从 `a.credit_detail` 生成主信息与指标行：
  - credits 模型：`剩余积分 / 已用积分 / 积分不限量` + `/ 总额`；
  - fast_request 模型：`速通可用 N 次 / 总额 · 已用 M` 或 `速通额度不限`；
  - usd 模型：`已用 $x / $y` 或 `额度上限 $y`；
  - 指标：小时 / 每周百分比、基础额度 `$used / $quota`、赠送额度、快请求/月、Solo 并发、含积分包 / 含 Solo 套餐、按量付费（含金额或“已开启”）、套餐已取消 / 未生效、年付、额度已用尽、重置时间（`fmtResetAbs`）；
  - 额度查询错误（`quota_query_last_error`）作为错误行展示。
- `traeQuotaMetaHtml(a, detailed)` 在卡片（`detailed=false`）与额度明细（`detailed=true`）中渲染 `.trae-quota-meta`（主信息 `.trae-quota-main`、指标芯片 `.trae-metric`、错误 `.trae-quota-error`）；托管卡片与列表行都调用。
- 通用卡片仍展示总积分 / 上限进度条、月度基础体验包（`monthlyStripHtml`）、重置行、到期/状态与操作按钮（额度明细、打开、刷新额度与签到、签到记录、删除）；只读账号使用 `readOnlyCardHtml`。

#### 4.10.2 筛选、排序、分组

- `PF_TRAE_PLAN[pid]`：按套餐筛选（选项来自当前账号 `credit_detail.plan || plan` 去重排序）。
- `PF_TRAE_VALID[pid]`：`valid` 仅正常账号 / `invalid` 仅失效账号（`abnormal` 判定 `status` ∈ invalid/error/failed 或 `quota_status` ∈ invalid/error）。
- `PF_GROUP[pid] = "tag"`：按标签分组（多标签账号在多个组重复出现，无标签归入「未分组」；分组按未分组最前、其余按简体中文排序）。
- `PF_SORT[pid]`：`default / last_used / plan / rem_desc / rem_asc / exp_asc / exp_desc / todo / name`。
- 搜索 `PF_SEARCH[pid]`：匹配备注、名称、邮箱、UID。

#### 4.10.3 卡片 / 列表视图切换

- `PF_VIEW[pid]` 取 `"card"`（默认）或 `"table"`；仅 TRAE 平台在工具栏显示 `.pf-viewswitch`（两个 `.pf-viewbtn`：`data-pf-view="card"` 卡片视图、`data-pf-view="table"` 列表视图，带 `aria-label` / `aria-pressed` / `title`）；点击后写入 `PF_VIEW` 并重渲染。
- 列表视图（`.q-grid-acc.is-trae-table` → `.trae-table-wrap > table.trae-table`）列：`账号 / 套餐 / 额度 / 最近使用 / 状态 / 操作`。

| 列 | 内容 |
|---|---|
| 账号 | 头像、名称（别名优先，title 显示原名）、当前使用徽章、标签、重命名 / 标签按钮；第二行平台标签与 UID |
| 套餐 | `tier-badge`（无套餐显示 `—`） |
| 额度 | 托管账号复用 `traeQuotaMetaHtml(a, true)`（无明细时回退剩余积分 / “积分尚未获取”）；只读账号显示剩余 / 总额或“无余额数据 / 查询失败 / 登录已失效” |
| 最近使用 | `fmtLastUsed(last_used)`：1 分钟内“刚刚”、N 分钟前、N 小时前、N 天前（<7 天）、否则 `YYYY-MM-DD HH:mm`；`title` 显示本地完整时间 |
| 状态 | 托管账号：待签到 / 今日已签 / 已暂停 / 登录失效；只读账号：签到状态 / 登录失效 / 查询失败 |
| 操作 | 额度明细、打开（切号）、刷新额度、签到记录、删除（托管）；额度明细、打开、刷新额度、签到、从列表移除（只读） |

- 列表行同样支持搜索、筛选、排序、按标签分组（分组以 `tr.trae-table-group` 行跨 6 列显示组名与数量）；行内按钮复用卡片事件委托（`data-act`），`credit-detail` / `credits` / `delete` 通过最近 `[data-id]`（`<tr>`）取账号 ID，`open-app` 通过 `data-pf` / `data-acc`。
- 列表视图是纯展示层切换：不改变筛选、排序、分组数据，切回卡片视图保持相同状态；`PF_VIEW` 与其它 TRAE 筛选项一样是前端内存状态。
- 与 Cockpit 的差异：Cockpit 表格另有复选框多选与分页，TokenDeck 全站没有多选/分页机制，列表为全量渲染。

#### 4.10.4 自动签到入口与弹窗

- 平台工具栏对 CN 两端显示自动签到按钮（`data-act="trae-auto-checkin"`，标题“TRAE 自动签到配置与运行记录”）。
- 弹窗 `#modal-trae-checkin`（`.modal-traec`）：启用开关、起止时间（`traecSetTime` / `traecGetTime`，时间下拉）、重试次数与重试间隔（分钟）、按钮“刷新 / 清空 / 立即执行 / 保存”、运行日志列表（按日 `<details>` 折叠、状态徽章、成功/已签/失败计数、耗时、逐账号明细与错误信息）。
- 对应函数：`openTraeCheckinModal(pid)` / `closeTraeCheckinModal()` / `loadTraeCheckinModal()` / `renderTraeCheckinModal()` / `saveTraeCheckinSettings()` / `runTraeCheckinNow()` / `clearTraeCheckinLogs()`；分别调用 `/api/trae/auto-checkin/config`（GET/POST）、`/api/trae/auto-checkin/logs?limit=30`、`/api/trae/auto-checkin/run-now`、`/api/trae/auto-checkin/logs/clear`。
- `Escape` 优先关闭该弹窗（与其它弹窗按优先级处理）。

#### 4.10.5 切换账号按钮

- 托管卡片 / 列表行与只读卡片 / 列表行的「打开」按钮条件输出 `data-acc`（仅当可切且非当前账号）；非当前账号点击时先 `POST /api/accounts/switch` 再打开客户端；已是当前账号直接启动客户端（`already_current` 回退）。
- 前端共 4 处 `data-act="open-app"`（卡片 2 处 + 列表行 2 处），`tests/test_desktop_shell.py` 用计数断言确保未引入独立切号按钮。

### 4.11 本地存储、加密与服务安全

- `store.py` 迁移：`my_accounts` 新增 `token_type`、`expires_at`、`refresh_expires_at`、`last_used`、`last_switched_at`、`plan_type`、`plan_reset_at`、`status_reason`、`quota_query_last_error`、`quota_query_last_error_at`、`usage_updated_at`；`checkin_logs` 新增 `duration_ms`；均通过 `MIGRATIONS` 在旧库首次连接时补列。
- 加密（`token_vault`，AES-256-GCM + zlib，`enc:v1:...`）：
  - `my_accounts` 的 `access_token`、`refresh_token`、`device_key` 与整个 `extra` JSON（含六类原始快照）透明加密落库、读取时透明解密（`encrypt_managed_fields` / `decrypt_managed_row`）；
  - `imported_accounts` 的 token 与 `auth_raw` / `profile_raw` / TRAE 原始快照字段同样加密；
  - 旧库明文在首次连接时自动迁移为密文（`_migrate_plaintext_secrets`，包含 `extra` 中新增的 TRAE 快照）；
  - 密钥保存在数据目录 `.token_vault_key`（POSIX 0600；Windows DPAPI；`WOOL_VAULT_KEY` 可覆盖）。
- 本地服务 `wooldash/server.py`：
  - 仅监听 `127.0.0.1`；所有请求校验 `Host`（本机回环且端口一致）、`Origin` / `Referer` 同源、`Sec-Fetch-Site`；POST 仅接受 `application/json`；
  - `/api/*`（`/api/ping` 豁免）要求进程级 session token（首屏响应通过 `HttpOnly; SameSite=Strict` Cookie 下发，或请求头 `X-Token`）；
  - 响应带 `X-Content-Type-Options: nosniff`；静态文件校验路径前缀防目录穿越；
  - 错误信息脱敏（token / JWT / Bearer 等）。
- 路径与跨平台：`ospaths.app_support_base()` 解决 macOS / Windows / Linux 目录差异；`winapi.dpapi_*` 用于 Windows 密钥保护；`sslctx.default_context()` 对 PyInstaller 打包环境回退系统 CA。

## 5. 关键数据与文件位置

| 数据 / 文件 | 位置 | 说明 |
|---|---|---|
| 账号表 `my_accounts` | 数据目录 `wool.db` | 托管账号与额度缓存 |
| 签到日志 `checkin_logs` | `wool.db` | 每次签到一行（含 `action`、`status`、`message`、`credit`、`duration_ms`），自动签到 `action='auto'` |
| meta：`checkin_configs` | `wool.db` `meta` 表 | 按家族保存配置，TRAE 家族键 `trae_cn` |
| meta：`account_recency` | `wool.db` `meta` 表 | `platform::account_id → {last_used, last_switched_at}` |
| meta：`account_meta` | `wool.db` `meta` 表 | 备注 / 标签 / 隐藏等账号元数据 |
| 账号 `extra` 快照键 | `my_accounts.extra`（加密） | `trae_auth_raw`、`trae_profile_raw`、`trae_entitlement_raw`、`trae_usage_raw`、`trae_server_raw`、`trae_usertag_raw`、`api_host`、`login_host`、`login_region`、`client_id`、`store_region`、`usertag`、`plan_type`、`plan_reset_at`、`checkin_device_id`、签到元数据、`reauth_required` 等 |
| 客户端登录态 | `<app_support>/<Support>/User/globalStorage/storage.json` | 见 2.2 |
| 切号备份 | 客户端数据目录下的备份目录（`storage.json` 副本） | 保留最近 5 份，`_backup` / `_prune_backups` |
| 实例配置 | 数据目录 `trae_cn_instances.json`、`trae_solo_cn_instances.json`、`trae_instances.json`、`trae_solo_instances.json` | 默认实例与子实例 |
| OAuth pending | 数据目录 pending 目录（按平台分文件） | `LOGIN_TTL = 600` 秒 |
| token vault 密钥 | 数据目录 `.token_vault_key` | 0600 / DPAPI / `WOOL_VAULT_KEY` |

## 6. 主要 API 索引

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/overview` | TRAE 平台家族总览、额度摘要 |
| GET | `/api/accounts` | 账号列表（含 `last_used`、`last_switched_at`、`current`、`credit_detail`、`reset_at`） |
| POST | `/api/accounts/trae/login/start` | 发起 TRAE OAuth（body 可带 `platform`，默认 `trae_cn`） |
| GET | `/api/accounts/trae/login/poll?id=<login_id>` | 轮询 OAuth 结果 |
| GET/POST | `/api/accounts/trae/login/callback` | 手动提交回调地址（`id` / `url` / `platform`） |
| POST | `/api/accounts/oauth/start` | 通用 OAuth 入口（含 TRAE / 自动识别） |
| GET | `/api/accounts/oauth/poll` | 通用轮询 |
| POST | `/api/accounts/token` | 粘贴 token 新增（TRAE 走 `trae.add_with_token`；body `{platform, access_token}`） |
| POST | `/api/accounts/<id>/credits` | 刷新单个 TRAE 账号额度（`_account_action` action=credits） |
| POST | `/api/accounts/credits/refresh` | 批量刷新额度（按平台/全部） |
| POST | `/api/accounts/<id>/checkin` | 手动签到（`scheduler.run_checkin(..., action="manual")`） |
| POST | `/api/accounts/<id>/schedule` | 设置签到窗口 / 启用 / 重试（兼容旧的 minute） |
| POST | `/api/accounts/refresh-token` | 刷新凭据（TRAE 运行中实例只刷额度） |
| POST | `/api/accounts/switch` | 切换账号（body `{platform, account_id, launch?}`；兼容 `/api/wb/switch`） |
| DELETE | `/api/accounts/<id>` | 删除 TRAE 账号并同步总览 |
| GET/POST | `/api/trae/auto-checkin/config` | TRAE CN 自动签到配置读取 / 保存 |
| GET | `/api/trae/auto-checkin/logs?limit=N` | 自动签到日志（按日聚合，1–100 天） |
| POST | `/api/trae/auto-checkin/run-now` | 立即执行 TRAE CN 签到（`force` 默认 True） |
| POST | `/api/trae/auto-checkin/logs/clear` | 清空 TRAE CN 自动签到日志（不删手动记录） |
| POST | `/api/account-meta` | 备注 / 标签 / 隐藏等元数据 |
| POST | `/api/export/accounts`、`/api/export/save` | 导出 TRAE 账号 JSON |
| POST | `/api/import/json`、`/api/import/cockpit` | JSON / Cockpit 导入 |
| GET/POST | `/api/workbuddy/instances`（`platform=trae_cn` 等） | 列出 / 刷新实例信息（接口名沿用 workbuddy，支持 TRAE 四端） |
| POST | `/api/workbuddy/instances/update`、`/start`、`/stop`、`/delete` | 实例创建/绑定、启动、停止、删除 |
| GET | `/api/checkin/history?platform=...&account_id=...` | 单账号签到历史 |
| GET | `/api/checkin/config`、POST | 通用签到配置（含家族配置读取） |

## 7. 异常处理与安全边界清单

### 7.1 账号与 token

- 缺 access token 或 refresh token 时刷新直接失败，不写空 token 覆盖现有凭据。
- 刷新期间凭据被其它线程更新 → 放弃旧额度结果，不覆盖新凭据。
- 到期时间统一为秒；毫秒 / ISO 字符串在解析时归一化（`_parse_iso_ts` / `_unix_seconds` / `_dig_ts`）。
- 额度接口返回非零 `code` 不写额度；认证类 code 才标 `invalid`，其它错误只记录 `quota_query_last_error*`，账号保持 `ok`。
- 运行中绑定实例：不轮换 token，只刷额度；幂等修复登录态前校验 storage.json 的 SHA-256 未被并发修改。
- 客户端更新鲜的登录态优先采纳，账号库旧值不会覆盖客户端新凭据。
- 设备号为 16 位纯数字（签到 did）、CN 15 位 / 国际 19 位（登录设备号）；平台间不混用。

### 7.2 登录与切号

- OAuth 回调只接受官方 origin 白名单内的地址（非 HTTPS、userinfo、未知域名拒绝）；`authCodeInfo` 过期拒绝。
- pending 按平台隔离，旧会话不会覆盖其它平台；过期清理。
- 切号前校验账号存在与凭据有效；失效账号拒绝切号。
- 切号写入使用临时文件 + 原子替换，写后回读校验 UID 与 token；失败恢复备份并重启被停止的客户端。
- 只停止本平台客户端（按应用路径与服务名匹配 PID），不会误停其它平台。
- 切号模板不会带入旧账号的 `uidFusionInfo` / `exchangeResponse` / `cookie` / `Cookie` 与账号 profile 敏感字段。
- 实例目录注入有路径越界校验；拒绝危险路径。

### 7.3 导入导出与调度

- 导入 token 去 `Bearer ` 前缀；脱敏导出时递归清空嵌套令牌。
- `POST /api/trae/auto-checkin/config` 校验参数：起止时间必须 `0 ≤ start < end ≤ 1440`、`max_retries` 0–10、`retry_interval` 1–60；非法返回 400 与错误信息，不落库。
- 自动签到清空日志只删 `platform IN (trae_cn, trae_solo_cn) AND action='auto'`，不动手动签到记录与其它平台。
- 自动签到对 `invalid / inactive / unsupported` 终止当日重试；其它失败按配置重试。

### 7.4 本地服务

- 仅监听 `127.0.0.1`；Host / Origin / Referer / Sec-Fetch-Site 校验；POST 只接受 JSON；`/api/*` 需要 session token（Cookie 或 `X-Token`）。
- 静态资源路径前缀校验，防止目录穿越；响应带 `X-Content-Type-Options: nosniff`。
- 日志与错误消息脱敏 token / JWT / Bearer。

## 8. 与 Cockpit 的对齐核对表

| 能力 | TokenDeck 状态 | 说明 |
|---|---|---|
| TRAE 四端（`trae_cn` / `trae_solo_cn` / `trae` / `trae_solo`）与 `platformId` 归一化 | 已对齐 | 平台定义、client_id、`auth_from`、区域映射一致 |
| 本机 `storage.json` 读取与 iCube `tc` 解密（AES v1 / AES Private） | 已对齐 | 只读读取，文件签名缓存，不写回 |
| OAuth：GetLoginGuidance → PKCE → 回调 → ExchangeToken（DeviceProof）→ GetUserInfo | 已对齐 | 失败回退旧 ExchangeToken；pending 按平台隔离并兼容旧国际版 |
| 手动提交回调地址与 pending 恢复 | 已对齐 | `submit_callback_url` |
| 设备指纹（CN 15/64、国际 19/32）与客户端日志探测 | 已对齐 | `_generate_device_id` / `_generate_machine_id` / `_device_from_logs` |
| 启动前刷新窗口（24h 或生命周期后 1/3） | 已对齐 | `should_refresh_for_launch` |
| 运行中实例只刷额度不轮换 token | 已对齐 | `trae_running_bound_accounts` 保护 |
| 额度接口域名、v1/v2 回退、请求头 x-user-region、Cookie、代理 | 已对齐 | `_pay_urls` / `_pay_call` / `_checkin_headers` |
| 额度模型 credits / fast_request / usd / unknown、`-1` 不限量、非零 code 判无效 | 已对齐 | `_trae_usage_model`；fast_request 统计含 promo 可见活动包；百分比 0–100 截断 |
| 权益包 product_type 套餐选择与展示排序 | 已对齐 | `TRAE_PLAN_ORDER(_CN)`、`TRAE_PRODUCT_TYPE`、`PLAN_LABEL` |
| 签到状态 / 领取、9095 已签到、报错复查兜底、16 位纯数字 did | 已对齐 | 仅 CN 两端支持 |
| 自动签到默认关闭、06:00–12:00、0 重试、独立家族配置 | 已对齐 | `DEFAULT_TRAE_CHECKIN_CONFIG`、`checkin_configs.trae_cn` |
| 同 UID 的 CN 双端签到去重 | 已对齐 | 代表账号 + 兄弟额度刷新 |
| 自动签到日志按日聚合与清空 | 已对齐 | 按最近 N 个日期读取全量明细，同日按账号保留最新、累加耗时 |
| 切号流程（校验 → 停客户端 → 重读 → 备份 → 写入 → 回读 → 重启） | 已对齐 | `trae_switch._switch_locked` |
| 目标 `trae_auth_raw` 模板保留 scope/sessionState 等字段 | 已对齐 | `_build_auth` 模板优先 + 当前 storage 补缺 |
| 切号备份、回读校验、失败回滚并重启原客户端 | 已对齐 | 备份保留 5 份 |
| 多实例（创建 / 启动 / 停止 / 绑定 / 删除） | 已对齐 | TRAE 四端均支持；绑定目录注入；运行上下文去重 |
| 原始快照持久化（auth / profile / entitlement / usage / server / usertag） | 已对齐 | 存 `extra` 并加密，额度刷新、切号、导入导出全程保留 |
| 账号敏感字段加密存储 | 语义对齐 | TokenDeck 为 SQLite + token vault（AES-256-GCM），非 Cockpit 加密文件格式 |
| 前端额度展示、套餐 / 有效性筛选、排序、标签分组 | 已对齐 | `traeUsageSummary` / `traeQuotaMetaHtml` / `PF_TRAE_*` / `PF_GROUP` / `PF_SORT` |
| 卡片 / 列表视图切换 | 已对齐（功能） | 六列列表 + 行内操作 + 分组行；Cockpit 的多选与分页 TokenDeck 未实现（全站无此机制） |
| 自动签到弹窗与日志界面 | TokenDeck 自有增强 | 配置、立即执行、清空、按日折叠日志 |
| 启动后异步资料 / 套餐 / 额度刷新与幂等修复 | TokenDeck 自有增强 | `schedule_metadata_refresh`、`_repair_idle_storage` |
| 会话迁移 | 与 Cockpit 一致（不迁移） | TRAE 会话正文客户端加密，Cockpit 显式关闭 TRAE 会话共享 |
| 运行时依赖 Cockpit | 不依赖 | Cockpit 只作为参考实现和手动导入来源 |

结论：**TRAE 四端的账号读取、OAuth、token 续期、额度模型、套餐识别、签到与自动签到、切号、多实例、原始快照与加密语义已按 Cockpit 对齐；TokenDeck 在存储容器（SQLite + token vault）、自动签到界面和异步元数据刷新上保留独立实现边界，列表视图未引入 Cockpit 的复选框多选与分页交互。**

## 8.1 2027-01-01 三方审计差异修复

- **领取前状态检查**：`trae.claim()` 先调用状态接口，`checkedin / checked_in` 为真直接返回 `already_checked`，`active / enable` 为假返回 `inactive`，认证失败返回 `invalid`；领取报错后的状态复查兜底保留。
- **自动签到重试语义**：`inactive` 纳入可重试平台，按 5 → 10 → 20 → 40 → 60 分钟退避，不再当日终止；`invalid` / `unsupported` 仍当日终止。
- **整轮互斥与结果聚合**：`run_trae_cn_all` 使用独立整轮锁，并发调用返回 `already_running`；仅 `inactive` 结果不计入有效账号，聚合为 `no_accounts`。
- **同 UID 兄弟账号**：确认签到成功后先为同 UID 的另一个国内版账号写入 `already_checked` 状态与签到元数据，再刷新兄弟账号额度。
- **强制立即执行**：`force=True` 透传到 `run_checkin` 绕过本地今日已签缓存；无账号时写入 `no_accounts` 自动签到日志。
- **其他对齐**：保存签到配置时保留仍在新时间窗内的当日计划分钟；签到设备号放宽为任意 16 位纯数字（允许前导 0）；自动签到日志在调度与立即执行后裁剪 30 天前记录（手动记录保留）。
- **参考快照缺口**：裁剪快照仅包含 Cockpit `trae_auto_checkin.rs`；TRAE OAuth、续期、额度、切号、多实例等模块没有可比对源码，只能按 TokenDeck 现有实现与公开协议验证，不能宣称逐行一致。

## 9. 测试覆盖与维护要求

当前自动化基线（2027-01-01）：

- 全量测试：**389 个用例**
  - macOS 27.2.1 (arm64, Python 3.9.6)：386 通过 + 3 项 Windows 专属跳过（DPAPI / PowerShell）
  - Windows 11（Parallels 虚拟机 ARM64，Python 3.11.9）：385 通过 + 4 项 macOS / POSIX 专属跳过（macOS 更新助手、`flock` 跨进程锁、POSIX shell key helper、符号链接权限）
- `scripts/compat_smoke.py`：**macOS 36/36、Windows 42/42**
- 实机 / 模拟验证：
  - macOS：`compileall`、`pyflakes`、`node --check web/app.js`、`git diff --check` 通过；真实 Chrome 无头浏览器 + 隔离数据目录的界面冒烟通过（卡片 ↔ 列表切换、6 列、标签分组、列表内额度明细 / 重命名弹窗、切回卡片、非 TRAE 不显示切换按钮、0 JS 异常）
  - Windows 11 虚拟机：PyInstaller 打包成功，冻结版 `TokenDeck.exe --selftest` 返回 `ok: true`（frozen、`/api/ping`、`/`、`/app.js`、`/app.css`、`/api/overview` 均 200，WebView2 / EdgeChromium 导入与运行时正常）
- 未覆盖边界：Windows 实机 GUI 人工点测（表格切换等界面冒烟只在 macOS Chrome 无头完成）；真实 TRAE 在线账号的 token 轮换 / 签到 / 额度接口测试（全程 mock 与隔离数据）；macOS Intel 与 Linux 实机。

TRAE 相关测试文件：

| 测试文件 | 覆盖内容 |
|---|---|
| `tests/test_trae_switch.py` | 切号写入与回滚、设备密钥 / usertag、模板保留、`already_current`、备份与重启、实例注入 |
| `tests/test_trae_alignment.py` | 额度模型（credits / fast_request / usd / unknown、promo 包、截断）、非零 code、区域路由与 origin 白名单、Cookie / x-user-region、认证快照合并、OAuth pending 隔离、并发保护、多实例运行上下文、签到日志聚合与清理、同 UID 去重、签到元数据持久化、导出导入 round-trip、前端接线断言 |
| `tests/test_platforms.py` | TRAE 平台定义、设备号、鉴权 URL、签到 did、GetStatus / Claim 解析等 |
| `tests/test_api_integration.py` | 本地服务接口集成（含 `/api/trae/auto-checkin/*` 四个端点、配置校验、仅清自动日志、导入导出） |
| `tests/test_current_account.py` | TRAE 当前账号判定、同 UID 多端判定 |
| `tests/test_instances.py` | 实例创建 / 启动 / 停止 / 删除、实例路径与 PID、TRAE 实例绑定 |
| `tests/test_desktop_shell.py` | 前端 `open-app` / 切号按钮接线与计数断言（卡片 2 处 + 列表行 2 处） |
| `tests/test_registry_store.py` | 存储加密、旧库迁移、meta 与去重 |
| `tests/test_regressions.py`、`tests/test_compat_paths.py`、`tests/test_sslctx.py`、`tests/test_token_keeper.py`、`tests/test_sessions_infra.py` | TRAE 相关的回归、路径兼容、SSL、Token Keeper 与基础设施 |

维护约定：

- 新增 TRAE 功能时，同步更新本文第 3 节功能总表、对应模块小节、主要 API 表与第 8 节对齐核对表。
- 改动额度模型、签到、切号、凭据加密或导入规则时，必须补充：非零 code / 空 payload 不出假额度、运行中实例保护、并发凭据变化、失败回滚、重复执行幂等、导出导入 round-trip 用例。
- 前端新增 TRAE 按钮时必须在 `tests/test_trae_alignment.py` 或 `tests/test_desktop_shell.py` 中补静态接线断言；修改 `data-act="open-app"` 或 `canSwitch ? data-acc` 结构时同步更新计数断言。
- 不在文档、日志、测试夹具中写入真实 token、Cookie、设备密钥或用户隐私数据。
- 文档中的默认窗口、重试次数、刷新间隔、接口路径如有代码变更，应同步更新对应小节。
