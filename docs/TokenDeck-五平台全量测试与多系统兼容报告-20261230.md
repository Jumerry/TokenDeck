# TokenDeck 五平台全量测试与多系统兼容报告（2026-12-30）

> 测试版本：**TokenDeck 0.4.4**；范围：5 个平台家族 / 8 个平台端（TRAE 国内版、WorkBuddy 四端、MiniMax Code、华为云码道、商汤小浣熊）、本地服务安全、存储 / 会话 / 调度 / 更新与多系统路径兼容。

## 〇、0.4.5 – 0.4.7 增补（2026-12-30 下午）

> 下文「一～五」是 **0.4.4** 的完整多系统实测记录，保持原样不追改；本节记录 0.4.5 起的增量改动与当前版本的实际复测结果。

| 改动 | 说明 |
| --- | --- |
| 桌面端自动更新（0.4.6） | 启动后自动检查 GitHub Release 并每小时复查；按平台 / 安装方式 / 芯片选择安装包，校验 HTTPS 来源、大小与 SHA-256 后交给独立安装助手；macOS 原位替换、Windows 静默安装或替换便携版文件，完成后自动重开，失败回滚。 |
| macOS 按芯片拆分发布包（0.4.5） | 发布物为 `TokenDeck-<version>-macOS-{arm64,x86_64}.{zip,dmg}`，单架构包只内置对应架构后端；`sslctx` 补充 `System.keychain` 信任根。 |
| 小浣熊领取页（0.4.7） | 自动签到检测到需手动完成官方验证时自动打开本机领取页（每账号每天一次，可在设置关闭）；领取页改由本机后端转发官方领取接口，修复 Windows 上 `200003 authorization_verify_error`。 |
| Windows 兼容（0.4.7） | 打开网址改为 ShellExecute → `rundll32 url.dll,FileProtocolHandler` → `explorer` → `webbrowser` 多级回退；新增 `wooldash/local_http.py` 跳过 Windows 上可能阻塞的反向 DNS 解析；更新安装沿用原安装范围并对文件占用重试。 |
| 更新下载重试（0.4.7） | 网络类失败最多重试 3 次（退避 2s / 4s），大小或 SHA-256 不符等确定性失败不重试。 |

### 本轮实际复测（macOS arm64，CPython 3.9.6）

| 检查项 | 结果 |
| --- | --- |
| 自动化测试套件 | **143 个用例：141 通过 + 2 跳过**（Windows 专属 DPAPI / Windows 壳用例） |
| 跨平台兼容性冒烟（`scripts/compat_smoke.py`） | **36 / 36 通过** |
| 前端语法（`node --check web/app.js`、领取页脚本） | 通过 |
| 静态编译（`compileall`） | 通过 |

> 仍需 CI 复核：Windows `windows-latest` 与 macOS Intel 矩阵、发布构建工作流（含 `SHA256SUMS.txt` 生成与两个架构包断言）。

## 〇.1 0.4.8 – 0.4.9 增补（2026-12-31）

| 改动 | 说明 |
| --- | --- |
| 全平台账号切换（0.4.8 / 0.4.9） | 新增 `wooldash/account_switch.py` 统一入口 `POST /api/accounts/switch`（兼容 `POST /api/wb/switch`），覆盖 `workbuddy` / `workbuddy_ai`（`wb_switch.py`）、`minimaxcode`（`mm_switch.py`）、`codebuddy_cn` / `codebuddy`（`codebuddy_switch.py`）、`trae_cn`（`trae_switch.py`）；华为云码道与商汤小浣熊上游无切号实现，接口返回明确提示、前端不显示按钮。 |
| 桌面壳确认框修复（0.4.9） | `app/main.swift` 为 WKWebView 补 `WKUIDelegate` 的 alert / confirm / prompt 原生对话框：此前未实现时 `confirm()` 恒返回 `false`，切号与删除等确认操作会被静默取消（WorkBuddy 切号点击无反应的直接原因）。 |
| WorkBuddy 切号复核 | 目标凭据校验 / 自动续期、停止并重启客户端、`$wbEncrypted` 重加密、按设置迁移会话（含 `.logged-out` 前身份与企业路径）、备份后原子替换并回读复核、失败回滚；「当前账号」判定同时比较 UID 与企业租户。本机真实客户端已端到端验证切换成功。 |
| WorkBuddy Code 切号 | `state.vscdb`（Electron safeStorage / DPAPI）密文重加密 + 共享登录文件 + 设备指纹；国内版保持 5.x 嵌套 `{account, auth, accounts}` 布局，国际版保持 `converted` 扁平信封。 |
| MiniMax Code 切号 | `auth.json` 记录 key 重算、`generation` +1、`auth-state.json` 同步；区域目录 `cn` / `en` 映射与按令牌校正本机身份。 |
| TRAE 国内版切号 | `storage.json` 重写 `iCubeAuthInfo://icube.cloudide`（`tc` 信封）、`iCubeAuthInfo://icube-dc:<device_id>` 设备密钥与 `usertag`（合并 uid→cn），清理旧账号身份字段；补齐 `trae._icube_encrypt_text` 与 `p256_public_pem_from_private_pem`。 |
| 应用名跨区域修正 | `apps.py` 中 `workbuddy_ai` / `trae_cn` / `codebuddy_cn` 不再误匹配另一端客户端；Windows 应用索引增加去空格归一匹配。 |
| 观察项（0.4.8 已交付） | 前端额度卡片展示配额重置倒计时；设置页异步自动刷新 / 保存增加会话代次校验（stale-response 防护）。 |
| 切号会话同步补全（0.4.10） | 对照 Cockpit：WorkBuddy 四端切号同步本地会话（`wb_session_sync.sync_after_switch`）；WorkBuddy Code 切号补齐 `CodeBuddyExtension` 正文、`codebuddy.db` Catalog 与旧版 vscdb 迁移，失败回滚登录态；TRAE 会话共享（Cockpit 已显式关闭）与 MiniMax（无会话共享）不适用。 |
| 打开按钮默认切号（0.4.11） | 移除账号卡片独立「切换账号」按钮，可切号平台的卡片「打开」按钮在目标账号非当前账号时默认先写入登录态（WorkBuddy 四端按设置同步会话）并启动客户端；当前账号 / `already_current` 直接打开客户端；不再弹切换确认框。 |
| 会话同步去重对齐（0.4.12） | 对齐 Cockpit `matching_local_spaces`：WorkBuddy `spaces` 只搬移本地空间、复用目标账号同键空间（设备/名称/来源/目录/目录列表），切号往返不再产生重复工作区；会话 `space_id` 重映射到复用/目标空间；新增共享目录（Windows 联接）同路径保护；补 5 项去重/幂等回归用例（全量 220 个）。 |

### 0.4.9 – 0.4.10 实际复测（macOS arm64，CPython 3.9.6）

| 检查项 | 结果 |
| --- | --- |
| 自动化测试套件 | **215 个用例：212 通过 + 3 跳过**（Windows 专属 DPAPI / PowerShell 桌面更新用例） |
| 跨平台兼容性冒烟（`scripts/compat_smoke.py`） | **36 / 36 通过** |
| 前端语法 / Swift 解析 / 静态编译 | `node --check web/app.js`、`swiftc -parse app/main.swift`、`compileall`、`pyflakes` 全部通过 |
| 本机真实客户端切号验证 | WorkBuddy（Jumerry ↔ 137****0201）与 WorkBuddy Code 国内版切号成功，写入后回读复核通过 |

## 一、结果摘要

| 检查项 | 结果 |
| --- | --- |
| 自动化测试套件（`tests/`，`unittest`，零依赖） | **107 个用例**：macOS / Linux 上 **106 通过 + 1 跳过**（仅 Windows 执行的真实 DPAPI 往返用例）；Windows CI 上执行全部 107 个 |
| 跨平台兼容性冒烟（`scripts/compat_smoke.py`） | **36 / 36 通过**（macOS / Linux 实跑；Windows CI 执行） |
| 前端脚本语法（`node --check web/app.js`） | 通过 |
| 静态检查（`py_compile` / `compileall` / `pyflakes`） | 全部通过，零告警 |
| 打包后内置后端（0.4.4 universal2，arm64 + x86_64） | **18 / 18 通过**（每架构 9 项：首页 + HttpOnly Cookie、无令牌 403、无令牌 DELETE 403、伪造 Host / 跨站 / text/plain 拦截、Cookie 放行 `/api/overview` 与同源 JSON） |
| 打包版 SSL 回退端到端（`SSL_CERT_FILE=/nonexistent`、`SSL_CERT_DIR=/nonexistent`） | arm64 / x86_64 均通过：`/api/update/check` 0.4–0.7s 返回 200（未出现 `CERTIFICATE_VERIFY_FAILED`） |
| 打包版 WorkBuddy 新版加密登录字段解密端到端 | arm64 / x86_64 均通过：`sync` 在临时数据目录正确解出本机 WorkBuddy 加密登录账号，且不再把 CodeBuddy CN 共享账号混入 WorkBuddy |

### 已实际运行的系统 / 解释器

| 环境 | 架构 | 解释器版本 | 测试结果 | compat_smoke |
| --- | --- | --- | --- | --- |
| macOS（本机） | arm64 | CPython 3.9.6 | 107 用例：106 通过 + 1 跳过 | 36 / 36 |
| macOS（uv） | arm64 | CPython 3.11.15 | 107 用例：106 通过 + 1 跳过 | — |
| macOS（uv） | arm64 | CPython 3.12.13 | 107 用例：106 通过 + 1 跳过 | — |
| macOS（Rosetta） | x86_64 | CPython 3.9.1 | 107 用例：106 通过 + 1 跳过 | 36 / 36 |
| Linux 容器（`python:3.9-slim`） | x86_64 | CPython 3.9.25 | 107 用例：106 通过 + 1 跳过 | 36 / 36 |
| Windows（GitHub Actions `windows-latest`） | x86_64 | 3.9 / 3.12 | 由 `.github/workflows/test.yml` 执行（含真实 DPAPI 往返） | 同左 |

> Linux 容器首次运行时发现 `huaweiyundao.DEFAULT_STATE_DB` 在非 mac / Windows 系统仍写死 `~/Library/Application Support`，已统一改走 `ospaths.app_support_base()` 并通过复测。

## 二、测试用例分布（共 107 项）

| 测试文件 | 用例数 | 覆盖内容 |
| --- | ---: | --- |
| `tests/test_platforms.py` | 34 | **TRAE 国内版**：iCube `tc` 解密夹具、本机账号读取与当前 UID 单选、权益包套餐优先级、`earliest_expiry`、签到请求头 / 15 位设备号、`fetch_credits` / `get_status` / `claim` mock、跨系统设备信息与授权 URL。<br>**WorkBuddy 四端**：账号解析、官方 `PackageCode` 套餐映射、签到 mock、当前账号（快照 / fingerprint / logged-out）、冻结态并行解密不拉起子进程；嵌套/旧版扁平会话、`uid+token` 保留 `+`、实例/共享路径优先级、企业租户请求头与 CodeBuddy CN 刷新、`lastRefreshTime` 采纳与企业隔离、日切片 / `CycleResetTime` / 多形态额度解析、OAuth 企业校验、导入导出保留企业 ID、`$wbEncrypted` 加解密往返、密钥辅助进程按行读取与 Windows 版本化可执行文件选择。<br>**MiniMax Code**：多记录本地 `auth.json` 读取与 `current_local_account` 单选、套餐 tier 规范化、签到状态与领取、额度明细。<br/>**华为云码道**：AK/SK `SDK-HMAC-SHA256` 签名头、套餐与积分解析、`state.vscdb` 快照读取、每日福利筛选与签到、DPAPI safeStorage 包装。<br>**商汤小浣熊**：JWT 账号解析、套餐判定、每日领取状态、Cookie 工具（`v20` 拒绝解密）、请求头、双 `auth.json` 当前账号选择、积分与会员。<br>**WorkBuddy 跨端 UID 去重**在 `test_sessions_infra.py` 覆盖。 |
| `tests/test_compat_paths.py` | 9 | `ospaths` 的 macOS / Windows / Linux 分支、Windows SQLite `file:///C:/` URI、只读连接（空格 / 中文路径）、TRAE / MiniMax 默认路径、浏览器 Cookie 路径、会话 `vscdb` `%APPDATA%`、华为云码道默认 `state.vscdb`（Windows `%APPDATA%` / macOS `Library` / Linux 不写死 `Library`）。 |
| `tests/test_compat_winapi.py` | 5 | PowerShell 选择框 UTF-8 临时文件传递 / 清理 / 取消、错误退出；DPAPI 非 Windows 返回 `None`；Windows runner 上真实 `CryptProtectData` → `CryptUnprotectData` 往返。 |
| `tests/test_server_security.py` | 7 | `Host`（含省略端口 / 伪造域名 / 跨站 `Sec-Fetch-Site`）、`Origin` / `Referer` 同源、`Content-Type`、会话令牌（Cookie / `X-Token` / 错误令牌 / 轮换失效）、`/api/ping` 豁免、删除不存在账号 404、静态资源与目录穿越（含同前缀兄弟目录）。 |
| `tests/test_api_integration.py` | 3 | 8 个平台端 JSON 导入 / 导出（`tokenwool-accounts-v1`）、导出脱敏保存；HTTP 接口 `/api/overview`、`/api/accounts`、`/api/platform-refresh/config`、`/api/checkin/history`、`/api/import/json`、`/api/export/accounts` 与无令牌 403。 |
| `tests/test_registry_store.py` | 8 | 5 家族 / 8 平台注册表与自动刷新平台清单、SQLite 首次初始化 / WAL / `0600` / 迁移、账号 CRUD 与元数据、隐藏账号、签到状态保留与日志、导入凭据更新、8 平台总览与摘要。 |
| `tests/test_current_account.py` | 3 | 各平台当前账号来源汇总、每个平台单账号约束、5 秒内存缓存与 `force=True`、`account_is_current` 匹配规则、总览 `current` 标记。 |
| `tests/test_sessions_infra.py` | 10 | `_update_json_file` 混合分隔符 / 嵌套 / Windows 大小写、`_replace_cwd_in_jsonl` 仅改 `cwd`、`_same_dir` / `_cwd_slug`、SQLite 在线 Backup（WAL 一致性）、Windows 应用索引缓存、自动更新资源选择与 Atom 解析、自动刷新配置、WorkBuddy 四端 UID 去重。 |
| `tests/test_windows_shell.py` | 4 | `app/windows_app.py` 数据目录（默认 / `WOOL_DATA_DIR` 覆写）、端口探测跳过已占用端口、WebView2 探针与 `server_alive`。 |
| `tests/test_sslctx.py` | 8 | 跨平台 SSL 信任库：空默认上下文回退系统 CA / 临时 CA、`SSL_CERT_FILE`、macOS `System.keychain` 系统根证书补充、所有平台 `_ssl_ctx()` 与所有 `urlopen` 均显式携带校验上下文、绝不回退不校验证书。 |
| `tests/test_regressions.py` | 16 | 本轮复查回归：WorkBuddy 合并本地有效 token + 导入 refresh_token 可正常续期、额度失败保留历史余额（`merge_quota_result` / report 同步）、`update_account_quota` 占位 upsert、签到日志原子去重、华为授权失败页 HTML 转义、`_LocalHTTPServer.server_port` 端口记录、签到证据缓存随数据库更新、WorkBuddy 单账号签到遵守家族同 UID 已签去重；会话删除失败回滚双 WAL 库；CodeBuddy 首次记录与仅切号同步；华为部分领取/暂未开放重试；TRAE 仅 refresh_token 先交换；禁用排队刷新复检；更新包截断重下。 |

## 三、本轮修复的遗留问题

1. **「当前使用」可能多选**：`trae.current_local_uids()` 只取当前客户端 / 区域匹配的单个 UID；`mm.current_local_account()` 按 mtime → `generation` → 到期时间选最新一条；`xiaohuanxiong.current_local_account()` 在多份 `auth.json` 中按 mtime 选最新（相同优先主路径）；WorkBuddy 四端与华为云码道保持单值。
2. **`current_account_uids()` 无缓存**：`report.current_account_uids()` 增加 5 秒 TTL 内存缓存（返回副本，避免外部修改污染），提供 `force=True` 与 `clear_current_accounts_cache()`。
3. **进程级认证**：本地服务新增随机会话令牌（不落盘）；首页与 `/xhx-claim` 通过 `HttpOnly; SameSite=Strict` Cookie 下发，前端同源请求自动携带；本地脚本可用 `X-Token`；`/api/ping` 探活豁免，其余 `/api/*` 无令牌或错误令牌返回 403。
4. **代码风格清理**：移除 `sessions.py`（`glob` / `tempfile`）、`aesgcm.py`（`hashlib`）、`transfer.py`（局部未使用 `report` 与变量）的无用导入 / 赋值；`sessions.__all__` 显式声明对 `wb_session_sync` 的兼容重导出；`pyflakes` 全仓库（`wooldash/`、`app/`、`scripts/`、`tests/`）零告警。
5. **Windows 64 位 `LocalFree` 安全**：`winapi.dpapi_unprotect()` 为 `LocalFree` 显式设置 `argtypes=[c_void_p]` / `restype=c_void_p`，避免 64 位下指针截断风险。
6. **Linux 兼容**：华为云码道、TRAE、MiniMax 的默认本机路径统一使用 `ospaths.app_support_base()`（Linux 使用 `$XDG_CONFIG_HOME` / `~/.config`，不再误用 macOS `Library`）。
7. **测试体系**：新增 `tests/`（107 用例）与 `.github/workflows/test.yml` 多系统测试矩阵（Ubuntu / Windows / macOS 15 / macOS 15 Intel × Python 3.9 / 3.12）；`compat_smoke.py` 扩充至 36 项；`release.yml` 各构建任务打包前执行全量测试。
8. **打包版 HTTPS 信任库修复（对应外部反馈）**：PyInstaller 内置 Python 的 OpenSSL 编译期默认 CA 路径可能指向未安装的 python.org Python 框架目录，导致默认信任库为空、WorkBuddy / 小浣熊等全部 HTTPS 请求报 `CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain`。新增 `wooldash/sslctx.py` 在信任库为空时自动回退 `SSL_CERT_FILE` → 内置 `cacert.pem`（若存在）→ 系统 CA 包（macOS `/etc/ssl/cert.pem`、Linux ca-certificates 等）→ Windows 证书库；7 个网络模块（`wb` / `mm` / `mm_oauth` / `huaweiyundao` / `xiaohuanxiong` / `trae` / `updater`，`oauth_login` 复用 `wb`）全部显式使用该上下文并移除免校验兜底；新增 `tests/test_sslctx.py` 与冒烟检查。
9. **对齐 Cockpit Tools 最新主线（WorkBuddy 系列）**：修复 WorkBuddy 共享登录文件映射与 WorkBuddy 国际版实例文件名 `workbuddy-desktop-ai.info`；实例文件 / `.migrated` / `.logged-out` 存在时不再回退共享目录旧副本；新增 `wb_desktop_crypto.py` 只读解密新版客户端 `$wbEncrypted`（AES-256-GCM）登录字段（官方 Electron 客户端内存派生密钥、不落盘、5 秒超时与按行读取、Windows 版本化可执行文件定位）；嵌套 `auth` 与旧版扁平会话隔离并兼容 `uid+token` 保留 `+`（CodeBuddy CN 嵌套 opaque token 不切分）、`enterpriseId` / `lastRefreshTime`；企业租户请求头贯穿计费 / 签到 / CodeBuddy CN 刷新 / OAuth 镜像与重授权校验 / 导入导出；额度支持 `CapacityType=4` 日切片、`CycleResetTime` 与新版 `resources` / `resourceSummary.Packages`；新增 10 个用例（当轮共 89 个，现总计 107 个）。华为云码道与商汤小浣熊在上游无对应模块，无变更。
10. **二轮代码复查、去重与内存 / 安全优化（2026-12-30）**：
    - **统一只读平台分发与落库**：新增 `wooldash/ro_common.py`，统一 WorkBuddy 四端 / MiniMax Code / 华为云码道 / 商汤小浣熊的账号读取、查找、签到、状态刷新、缓存清理与额外汇总；三份重复的 `persist_status` 合并为 `ro_common.write_status()`（保留各平台提示文案与鉴权判定差异），`scheduler.py` / `transfer.py` 的重复 if/elif 收敛为分发调用。
    - **公共工具与去重**：抽取 `wb._clean_host()`、`transfer._cred_text()`、`sessions._bump_catalog_head_revision()`、`backup_retention.backup_base_dir()`；7 个网络模块的 `_ssl_ctx` 改为复用 `sslctx.default_context`；WorkBuddy `uid_map()` 供 `report` 与 `scheduler` 共用。
    - **业务修复**：修复 WorkBuddy `_merge_accounts` 在本地只读 token 有效、导入副本提供 `refresh_token` 时合并结果仍被标记为 `source=local` 导致永远无法续期/回写的问题；只读平台额度刷新失败统一用 `cockpit.merge_quota_result()` 保留历史余额明细（MiniMax / 华为 / 小浣熊 / WorkBuddy 四端与概览一致）；`oauth_login` 完成流程透传已读取账号、去掉多次 `force=True` 全量重读；`/api/tasks` 改用缓存账号列表避免每次请求强制解密小浣熊浏览器 Cookie；`/api/accounts/<id>/refresh` 复用已读账号对象；单账号 `run_ro_checkin` 补齐 WorkBuddy 同 UID 家族已签去重。
    - **缓存 / 内存收敛**：`cockpit.checkin_evidence()` 按 DB+WAL mtime/size 缓存；`wb._LAST_FORCE_REFRESH` 按冷却期与上限裁剪，`_FILE_CACHE` / `transfer._CACHE` 清理已删除文件；`mm._PLAN_CACHE`、`huaweiyundao._LAST_REFRESH` 清理过期条目；`trae._sessions` 回收过期/已结束会话并清除 PKCE / 设备私钥，`start_login` 主动清理；华为云码道登录回调 server 补 `server_close()` 且移出持锁路径；`wb_session_sync` watcher 无变化兜底周期 12s → 60s、进程检测缓存 2s → 10s、元数据一次加载；小浣熊 JSON 导入由逐条查库 O(N²) 改为预建索引 O(N)。
    - **安全与接口契约**：华为云码道授权失败页对回调 `error_description` 做 HTML 转义并截断（修复反射型 XSS）；`_LocalHTTPServer` 记录系统实际分配端口，修复端口为 0 时小浣熊领取链接生成 `:8765` 的问题；`DELETE /api/accounts/<id>` 删除失败返回 404 + 错误信息，前端 `await` 并捕获异常提示；前端登录轮询 / 自动关闭增加会话代次校验，避免旧定时器关闭新弹窗或已完成会话再次发送 cancel；`store.update_account_quota()` 改为 upsert 避免账号行未同步时静默丢额度，`store.log_checkin()` 成功记录改单语句原子去重；`app/main.swift` 后端日志改为追加写入不覆盖历史。
    - **测试**：新增 `tests/test_regressions.py` 9 个用例（后扩充至 107 个），`test_windows_shell` 监听 backlog 调大消除 macOS 上因探测连接占满队列导致的偶发假阴性；legacy 42 项隔离测试、`compat_smoke` 36 项、`node --check web/app.js` 与小浣熊 UI 冒烟（6/6）全部通过。
11. **版本与发布物**：版本保持 **0.4.4**，重建 `dist/TokenDeck.app`（universal2 + 双架构内置后端）与 `release/TokenDeck-0.4.4-macOS.zip/.dmg`。

## 四、如何复现

```bash
# 全量自动化测试（任意系统，零依赖）
python -m unittest discover -s tests -v
# 跨平台兼容性冒烟
python scripts/compat_smoke.py
# 前端语法检查（需要 Node.js）
node --check web/app.js
```

## 五、仍需注意的边界

- **Windows 实机人工验证**：本机为 macOS，Windows 上的真实 DPAPI 往返由 `windows-latest` CI 执行，但「从本机导入 / 会话重绑 / 平台设置选应用 / 小浣熊验证领取」等 GUI 流程仍需在 Windows 10/11 实机点测一次；模拟分支测试已覆盖路径、索引缓存、PowerShell 选择框脚本与 DPAPI 调用。
- **本地 x86_64 后端 Python 来源**：本机缓存由 uv CPython 3.9.1 构建，PyInstaller 提示 `libpython3.9.dylib` SDK version `(0,0,0)`，ad-hoc 签名下已实测可运行；CI 正式发布由 `macos-15-intel` + python.org 3.9.13 构建。
- **GitHub Actions 首次运行**：`.github/workflows/test.yml` 与 `release.yml` 新增步骤需推送后由 GitHub 运行确认；本地已验证 macOS arm64 / x86_64 与 Linux 容器环境。
