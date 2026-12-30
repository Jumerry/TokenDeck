# TokenDeck 三平台全量功能复查测试报告

> **快照说明**：本报告为 **2026-12-25 · TokenDeck 0.3.0** 时点的 TRAE 国内版 / WorkBuddy 四端 / MiniMax Code 三平台全量复测记录。此后 0.4.x 版本新增了华为云码道、商汤小浣熊、Windows 兼容与本地安全加固等改动，最新能力、接口与变更以 [平台对接与签到方法汇总.md](平台对接与签到方法汇总.md) 及根目录 [README.md](../README.md) 为准。

- **报告日期**：2026-12-25 11:25（CST）
- **测试版本**：TokenDeck 0.3.0（`dist/TokenDeck.app`，构建于 2026-12-25 11:15:49）
- **源码快照**：2026-12-25 11:15（包含 11:08 / 11:15 最新修复；`py_compile`、`node --check` 与 dist 一致性复核通过）
- **测试环境**：macOS 本地；Python 3.9；Google Chrome headless（CDP）；隔离测试使用临时目录与 `data/wool.db` 副本；真实本机客户端账号/会话数据仅作只读读取
- **测试范围**：TRAE 国内版、WorkBuddy 四端（WorkBuddy 国内版 / 国际版、WorkBuddy Code 国内版 / 国际版）、MiniMax Code，以及共用的看板、额度、签到、自动刷新、导入导出、账号互转、会话管理/同步与平台设置能力
- **总体结论**：**✅ 通过**。共执行 **82 项检查点（5 项静态/打包 + 77 项自动化用例）**，全部通过，无失败、无阻断问题；本轮回归的修复项均验证通过。

## 一、结果摘要

| 测试层级 | 用例范围 | 数量 | 通过 | 失败 | 说明 |
| --- | --- | --- | --- | --- | --- |
| 静态与打包检查 | ST-01～ST-05 | 5 | 5 | 0 | 语法、构建脚本、源码/dist 一致性、应用信息 |
| 隔离功能测试（单元） | T / W / M / S / P / G | 42 | 42 | 0 | 临时数据目录 + 合成客户端数据 + 模拟网络响应 |
| API 集成测试 | A-01～A-21 | 21 | 21 | 0 | 当前源码 Handler、临时 DB 副本、真实 HOME 只读读取（无后台线程） |
| 浏览器 UI 冒烟（CDP） | U-01～U-14 | 14 | 14 | 0 | Chrome headless，只读交互，零 JS 异常/console error |
| **合计** | — | **82** | **82** | **0** | — |

### 真实环境只读快照（测试时临时 DB 副本 / 本机只读数据）

| 项目 | 测试实测结果 |
| --- | --- |
| 账号总数 | 22 行（TRAE 国内版 2；WorkBuddy 国内版 8；WorkBuddy 国际版 1；WorkBuddy Code 国内版 8；WorkBuddy Code 国际版 2；MiniMax Code 1） |
| 托管 / 只读 | 托管账号 2（TRAE）；只读平台账号 20；6 个平台视图均含额度、状态、签到字段 |
| 今日签到统计 | total=12，ok=8，failed=0，inactive=0（WorkBuddy 四端按 UID 合并统计，托管 + RO 去重后 12 个账号） |
| 签到配置 | 全局启用，窗口 750–990（12:30–16:30），重试 3 次 / 间隔 15 分钟；RO 账号均已分配当日计划分钟 |
| 自动刷新配置 | 六平台默认配额 10 分钟 / 账号 1 分钟；支持 0 关闭与 1–10080 分钟夹紧 |
| 会话数据 | 69 条（workbuddy 37 条含 6 条云端、codebuddy_cn 30 条、codebuddy 2 条旧版 vscdb）；UI 15 个分组，6 条云端删除禁用，14 组可重绑 |
| 本机应用检测 | trae_cn、workbuddy、workbuddy_ai、codebuddy_cn、codebuddy、minimaxcode 六个平台均检测到可用应用路径 |
| 导入预览 | TRAE：local 不支持 / Cockpit 2；WB 国内版：local 1 / Cockpit 8；WB 国际版：local 1 / Cockpit 0；Code 国内版：local 1 / Cockpit 8；Code 国际版：local 2 / Cockpit 1；MiniMax：local 不支持 / Cockpit 1 |
| 导出接口 | 六平台导出账号数：2 / 8 / 1 / 8 / 2 / 1，合计 22；默认脱敏保存无明文凭据 |
| 签到历史 | TRAE / WorkBuddy / Code 国内版 / MiniMax 抽样账号均返回近 14 天记录（各 14 条，含 Cockpit 只读补全） |

## 二、各平台功能全景表

| 功能模块 | TRAE 国内版 | WorkBuddy 国内版 | WorkBuddy 国际版 | WorkBuddy Code 国内版 | WorkBuddy Code 国际版 | MiniMax Code |
| --- | --- | --- | --- | --- | --- | --- |
| 账号列表 / 平台切换 / 搜索 / 筛选 / 排序 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 额度总览与额度明细（分组 / 月度包 / 过期包） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 每日签到（单账号 / 一键全部 / 签到历史） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 签到状态刷新与落库（只读） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 自动签到（共享窗口 / 随机计划 / 重试） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 自动刷新（配额 / 账号；0 关闭；互斥 / 失败落库） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 官方登录 / 授权（新增账号） | ✅ OAuth PKCE | ✅ OAuth | ✅ OAuth | ✅ OAuth | ✅ OAuth | ✅ 设备码 |
| 重新授权 / Token 续期 | ✅ 重新登录 | ✅ OAuth | ✅ OAuth | ✅ OAuth | ✅ OAuth | ✅ 设备码 |
| 本机客户端导入 | — | ✅ | ✅ | ✅ | ✅ | — |
| Cockpit 一次性导入（只读预览 / 导入） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| JSON 导入 / 导出（默认脱敏） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 账号互转（WorkBuddy ↔ Code 国内版） | — | ✅ | — | ✅ | — | — |
| 重命名 / 标签 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 隐藏 / 恢复隐藏账号 | — | ✅ | ✅ | ✅ | ✅ | ✅ |
| 删除托管账号 | ✅ | — | — | — | — | — |
| 平台设置（应用检测 / 自定义路径 / 隐藏管理） | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 会话浏览 / 详情 / 打开目录或文件 / 搜索 / 筛选 | — | ✅ | ✅* | ✅ | ✅ 旧版 vscdb | — |
| 会话自动同步 / 立即同步 / 同步开关 | — | ✅ | ✅ | ✅ | ✅ 共享 Catalog | — |
| 工作区目录重绑 | — | ✅ | ✅* | ✅ | — 按设计 | — |
| 会话单条删除 | — | ✅ 云端拒绝 | ✅* | ✅ | ✅ 旧版 | — |
| 按工作目录批量删除 / 空白会话清理 | — | ✅ 排除云端/旧版 | ✅* | ✅ | — 旧版不参与 | — |
| 会话备份保留（按平台/文件最新，deleted 保留） | — | ✅ | ✅ | ✅ | ✅ | — |
| 看板 / AIHOT 情报 / 今日摘要 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 侧栏平台显示配置 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

> 图例：✅ = 已支持并通过对应测试；— = 按设计不适用/不支持。  
> \* WorkBuddy 国际版（`workbuddy_ai`）与 WorkBuddy 国内版共用同一套实现，本机当前 0 条会话，已通过同实现的重绑/删除/同步隔离用例与设置弹窗验证。  
> WorkBuddy Code 国际版（`codebuddy`）与国内版共用 `~/.codebuddy` Catalog 与消息目录：支持会话浏览/旧版记录删除/同步归属逻辑；工作区重绑按设计明确拒绝并在 UI 隐藏入口。  
> MiniMax Code 官方客户端无本地登录数据，因此不提供本机导入；TRAE / MiniMax 不接入 WorkBuddy 会话体系。


### 平台功能与用例索引

| 平台 | 覆盖功能 | 主要测试编号 | 结论 |
| --- | --- | --- | --- |
| TRAE 国内版 | 托管账号 OAuth 登录、额度明细、单号/一键签到、历史、自动签到、自动刷新、Cockpit/JSON 导入、脱敏导出、重命名/标签、删除、应用设置 | T-01～T-08、A-02/A-05/A-08/A-11/A-14/A-15/A-17/A-18/A-20/A-21、U-03/U-05～U-08/U-11/U-12 | ✅ 通过 |
| WorkBuddy 国内版 | 本机只读登录、官方 OAuth、账号合并与续期、额度包/月度包、四端签到与状态、UID 去重、自动签到/刷新、Cockpit/JSON 导入导出、互转、隐藏/重命名、会话同步/重绑/删除/空白清理/备份 | W-01～W-10、S-01～S-09、P-04、A-02/A-05～A-10/A-12/A-13/A-15～A-17/A-19～A-21、U-03/U-05～U-10/U-13/U-14 | ✅ 通过 |
| WorkBuddy 国际版 | 与 WorkBuddy 国内版共用实现（OAuth 登录、额度、签到、刷新、导入导出、设置、会话能力）；共享登录文件 / API 域名独立；本机当前 0 条会话 | W-01～W-09（含 `workbuddy_ai` 本地登录与 OAuth 遍历）、S-02/S-04/S-06（WB 共用实现）、A-05/A-07/A-10/A-15～A-17、U-03/U-05～U-07/U-10（会话平台与设置卡片） | ✅ 通过 |
| WorkBuddy Code 国内版 | 本机只读登录、OAuth、额度包/月度包、签到/状态、导入导出、与 WB 国内版互转、隐藏/重命名、会话同步/重绑/删除/空白清理/备份、Catalog 共享归属 | W-01～W-10（含 `codebuddy_cn`）、S-03/S-07/S-08（同步）、S-01/S-04/S-06、A-07～A-10/A-11/A-15～A-17、U-03/U-05～U-10/U-14 | ✅ 通过 |
| WorkBuddy Code 国际版 | 本机只读登录、OAuth、额度、签到/状态、导入导出、隐藏/重命名、旧版 vscdb 会话浏览/删除、共享 Catalog 归属与同步；重绑按设计拒绝 | W-01～W-09（含 `codebuddy`）、S-01/S-03（重绑拒绝与运行检测）/S-09（旧版 vscdb 删除）、A-07～A-10/A-15～A-17、U-03/U-05～U-10 | ✅ 通过 |
| MiniMax Code | 设备码授权（cn/intl）、重新授权、refresh_token 续期、Cockpit/JSON 导入、脱敏导出、额度包明细、签到语义 status=1/2/3、自动签到/刷新、隐藏/重命名、应用设置；本机导入按设计不支持 | M-01～M-08、P-01～P-03/P-05、A-02～A-08/A-10～A-12/A-14～A-17/A-19/A-21、U-03/U-05～U-08/U-11/U-14 | ✅ 通过 |

## 三、回归修复验证

针对上一轮发现并在 11:08–11:15 修复的问题逐项回归，全部通过：

| 编号 | 修复点 | 验证用例 | 回归结果 |
| --- | --- | --- | --- |
| R-01 | WorkBuddy 重绑活跃会话与 `spaces` 识别 `deleted_at=-1`；无活跃会话时不静默搬目录 | S-02 | ✅ 通过：NULL 与 -1 本地会话、`spaces(-1)` 同步更新；jsonl 仅改 cwd 字段，云端不变 |
| R-02 | 云端会话禁止单条/目录删除；未关联目录不显示整组删除；目录删除排除云端/旧版 | S-04、U-10 | ✅ 通过：云端单删/目录删被拒，UI 云端删除按钮禁用，未知目录无整组删除；目录删除仅删本地 |
| R-03 | 签到 UID 去重仅在成功后跳过，失败/不可签不误标“已签到” | W-10 | ✅ 通过：首端失败后另一端继续并成功；成功后同 UID 才返回已签到 |
| R-04 | 当前 WorkBuddy UID 读取忽略 `.logged-out` 并支持 JWT `sub` | S-05 | ✅ 通过：登录态返回 uid，`.logged-out` 返回空，裸 JWT 解析 sub |
| R-05 | 重绑运行检测覆盖 `WorkBuddy Code.app` / `WorkBuddy.app` 回退名及自定义 App 路径 | S-03、A-20 | ✅ 通过：运行标记覆盖副应用名；自定义 app-path 保存/生效/清空正常 |
| R-06 | MiniMax 重新授权不透明 refresh_token 无 `refresh_expires_in` 时沿用旧到期时间 | M-08、M-04 | ✅ 通过：新 token 保存且 `refresh_expires_at` 保持旧值；续期失败分类正确 |
| R-07 | 自动刷新首次启用只排期不立即打接口；同任务互斥；失败状态落库 | P-05 | ✅ 通过：首次 next=0 仅写排期；并发拒绝；失败写 `last_ok=false`/错误信息 |
| R-08 | 空白会话清理与自动目录清理白名单 | S-06 | ✅ 通过：仅删除空白会话并移除自动空目录/空 slug；标题会话与云端会话保留 |
| R-09 | WorkBuddy / Code 国内版切号自动会话同步与关闭开关 | S-07、S-08、U-10 | ✅ 通过：WB 迁移 sessions/spaces/快照并写 last_uid；Code 迁移活跃 Catalog、保留已删除、更新 head_revision；关闭同步 skipped=disabled |

## 四、静态与打包检查

| 编号 | 类别 | 检查项 | 方法 | 结果 | 证据 |
| --- | --- | --- | --- | --- | --- |
| ST-01 | 静态检查 | Python 语法 | `python3 -m py_compile wooldash/*.py` | ✅ 通过 | 全部模块编译通过 |
| ST-02 | 静态检查 | 前端 JS 语法 | `node --check web/app.js` | ✅ 通过 | 无语法错误 |
| ST-03 | 静态检查 | 构建脚本语法 | `bash -n app/build.sh` | ✅ 通过 | 无语法错误 |
| ST-04 | 打包产物 | 源码与 dist 一致性 | 逐文件比对 `wooldash/`、`web/` 与 `dist/TokenDeck.app/Contents/Resources/wool` | ✅ 通过 | diff=0，missing=0，extra=0 |
| ST-05 | 打包产物 | 应用信息与构建时点 | PlistBuddy 读取 Info.plist；比较 dist 与源码时间 | ✅ 通过 | TokenDeck 0.3.0；dist 构建于 11:15:49，晚于最新源码 11:15:42 |

## 五、隔离功能测试明细（42 项）

### TRAE 国内版

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| T-01 | TRAE 国内版 | 账号管理 | 托管账号新增/改名/删除、列表不返回凭据 | ✅ 通过 | CRUD 正常，列表隐藏 token/device_key |
| T-02 | TRAE 国内版 | 额度明细 | fetch_credits 解析分组/月度包/余额/签到状态，earliest_expiry 过滤零余量与过期 | ✅ 通过 | 分组/套餐/月度包/最近到期解析正确（3 次请求） |
| T-03 | TRAE 国内版 | 每日签到 | claim 成功/已签到/鉴权失效/401 刷新重试四分支 | ✅ 通过 | success/already/invalid/401-refresh 重试全部通过 |
| T-04 | TRAE 国内版 | 登录续期 | refresh_token 轮换并写回托管账号库 | ✅ 通过 | 刷新成功并持久化轮换后的 access/refresh token |
| T-05 | TRAE 国内版 | 每日签到/历史 | scheduler.run_checkin 记录成功日志、写积分明细、重复执行幂等 | ✅ 通过 | 签到成功落库、积分刷新、重复调用跳过且日志不重复 |
| T-06 | TRAE 国内版 | 每日签到 | mark_checked_in 保留当天 success 并恢复账号可用状态 | ✅ 通过 | success 保留且状态恢复；未签到账号标记 already_checked |
| T-07 | TRAE 国内版 | 官方登录 | start_login 本地回调监听、poll 状态与回调页 HTML 转义 | ✅ 通过 | 登录会话创建、pending 轮询、服务器关闭与页面转义正常 |
| T-08 | TRAE 国内版 | 导入导出 | TRAE JSON 导出、脱敏保存、回导去重 | ✅ 通过 | 完整导出可回导；脱敏文件无明文凭据且权限 0600；重复导入不重复建卡 |

### WorkBuddy 四端

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| W-01 | WorkBuddy 国内版 | 本地登录读取 | 四端本地登录解析、.logged-out 跳过、JWT sub 兜底、加密对象不当明文 | ✅ 通过 | 明文登录、退出标记、JWT sub 与加密字段处理均正确 |
| W-02 | WorkBuddy 国内版 | 账号合并 | 本地与导入副本按新鲜度合并并沿用本地账号 ID，空 refresh 不覆盖已有凭据 | ✅ 通过 | 新鲜度优先且沿用本地 ID；空 refresh 不覆盖旧凭据 |
| W-03 | WorkBuddy 国内版 | 额度解析 | WB 资源记录汇总：零余量包不计总额度、月度摘要与签到包分类正确 | ✅ 通过 | remaining=150 total=600 packages=2，月度包与签到奖励分类一致 |
| W-04 | WorkBuddy 国内版 | 每日签到 | 四端 status/checkin：已签到、不可签、领取成功、401 失效、网络错误不误判 | ✅ 通过 | workbuddy/workbuddy_ai/codebuddy_cn/codebuddy 四端签到状态与错误分类均通过 |
| W-05 | WorkBuddy 国内版 | 状态刷新落库 | persist_status：保留 success、清陈旧 invalid、鉴权失败标 invalid、网络错误不标 | ✅ 通过 | success 保留、陈旧 invalid 清除、鉴权失效落库、网络失败不标失效 |
| W-06 | WorkBuddy 国内版 | 自动续期 | 续期前采用本地更新登录态（不轮换共享 refresh_token） | ✅ 通过 | 采用本地客户端更新凭据并回写库，未调用共享 refresh_token 轮换 |
| W-07 | WorkBuddy 国内版 | 官方 OAuth 授权 | 四端 start_login 发起、pending 轮询、cancel 取消 | ✅ 通过 | 四端 OAuth 发起/取消/提示正常，非法平台被拒绝 |
| W-08 | WorkBuddy 国内版 | 导入导出 | WB 四端 JSON 导入、脱敏导出保存、可导入列表结构 | ✅ 通过 | 四端 JSON 导入、脱敏导出（无明文 token）、local/cockpit 可导入预览正常 |
| W-09 | WorkBuddy 国内版 | 账号互转 | WorkBuddy 国内版 ↔ Code 国内版 preview/sync，跳过反向副本并更新目标 | ✅ 通过 | preview/sync 正常：跳过反向副本、更新同 UID 账号、非法来源拒绝 |
| W-10 | WorkBuddy 国内版 | UID 去重与统计 | run_all 失败不误标已签到、成功后同 UID 才跳过；全局统计按 UID 合并 | ✅ 通过 | 失败后另一平台继续尝试并成功；成功后同 UID 跳过；统计按 UID 合并（2 账号/1 已签） |
| P-04 | TRAE 国内版 | 自动签到重试 | TRAE 失败重试上限、invalid 立即停止；WB inactive 延后重试不耗次数 | ✅ 通过 | 失败共 3 次尝试后停止；invalid 1 次即停止；inactive 延后不消耗重试次数 |

### 会话管理 / 同步 / 备份（WorkBuddy 系）

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| S-01 | WorkBuddy 国内版 | 会话列表 | list_sessions 汇总 WB 本地/云端与 Code 会话，云端标记 transport，空白判定排除云端 | ✅ 通过 | 会话列表含本地/云端/旧版；云端不参与空白清理；同步配置可读 |
| S-02 | WorkBuddy 国内版 | 工作区重绑 | WB 重绑更新 deleted_at NULL/-1 会话与 spaces(-1)、搬移文件/改写 jsonl、云端不变 | ✅ 通过 | deleted_at NULL/-1 本地会话与 spaces(-1) 同步更新，jsonl cwd 改写且正文不变 |
| S-03 | WorkBuddy Code 国内版 | 会话重绑/运行检测 | Code 国内版按选中 sid 重绑；国际版拒绝重绑；运行检测覆盖副应用名与自定义 App | ✅ 通过 | Code 国内版重绑更新目录/版本号；国际版拒绝；运行检测覆盖 WorkBuddy Code/WorkBuddy 回退名 |
| S-04 | WorkBuddy 国内版 | 会话删除 | 云端会话单删/目录删被拒；目录删除排除云端与 legacy；本地删除归档文件并备份 | ✅ 通过 | 云端单删/目录删被拒；目录删除仅删本地会话并归档消息文件 |
| S-05 | WorkBuddy 国内版 | 当前 UID/同步/备份 | 当前 UID 忽略 .logged-out 并支持 JWT sub；Code 归属与备份保留按平台分组 | ✅ 通过 | 当前 UID 忽略退出标记并解析 JWT sub；备份按平台+文件保留最新、deleted 不清理 |
| S-06 | WorkBuddy 国内版 | 空白会话清理 | delete_blank_sessions 删除空白会话、归档空文件、移除自动空目录，保留有内容/云端会话 | ✅ 通过 | 仅删除空白本地会话并清理自动空目录/空 slug 目录，有标题与云端会话保留 |
| S-07 | WorkBuddy 国内版 | 自动会话同步 | switch UID 时迁移 WB 会话/space 与快照，写 last_uid 与备份；关闭同步时跳过 | ✅ 通过 | 切号同步迁移 sessions=1 spaces=1、合并快照并写 last_uid/备份；关闭同步后 skipped=disabled |
| S-08 | WorkBuddy Code 国内版 | 自动会话同步 | Code 国内版切号迁移 Catalog 活跃会话，保留已删除记录并更新版本号 | ✅ 通过 | Code 国内版同步迁移活跃会话 1 条，删除记录保持原归属，head_revision 10→13 |
| S-09 | WorkBuddy Code 国际版 | 旧版会话索引 | Code 国际版旧版 vscdb 会话可列示并可删除（备份 vscdb） | ✅ 通过 | 旧版 vscdb 会话列示、删除与备份正常 |

### MiniMax Code

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| M-01 | MiniMax Code | 账号凭据 | 导入行解析：cn/intl 主机映射、refresh-only 行可用、按 UID 去重 | ✅ 通过 | cn/intl 主机映射正确，仅含 refresh_token 的导入账号可读 |
| M-02 | MiniMax Code | 每日签到 | status 1/2/3 语义、领取成功、鉴权失效、网络失败分类 | ✅ 通过 | status=1/2/3 语义与领取/失效/网络错误分类正确 |
| M-03 | MiniMax Code | 额度解析 | 额度包明细：过期包过滤、购买/赠送分类、剩余与总额度汇总 | ✅ 通过 | 过期包过滤、分类与汇总正确；鉴权失败返回 invalid |
| M-04 | MiniMax Code | 登录续期 | refresh_account 刷新成功写回库、invalid_grant 判失效、空 refresh 拒绝 | ✅ 通过 | 续期成功写回库；invalid_grant 返回需重新授权；无 refresh 直接判失效 |
| M-05 | MiniMax Code | 官方设备码授权 | start_login（cn/intl）、pending/done 轮询、claim_sync 仅一次、重新授权 UID 校验 | ✅ 通过 | 设备码授权 pending/done 状态稳定，claim_sync 幂等（error） |
| M-06 | MiniMax Code | 状态刷新落库 | persist_status：已签保留、陈旧状态清理、鉴权失败落 invalid、网络错误不误判 | ✅ 通过 | success 保留、陈旧 invalid 清理、鉴权失败落库、网络错误不覆盖 |
| M-07 | MiniMax Code | 导入导出 | MiniMax JSON 导入/导出脱敏、Cockpit 导入预览非空、本机导入不支持 | ✅ 通过 | JSON 导入、脱敏导出（保留区域）、本地导入按设计不支持 |
| M-08 | MiniMax Code | 重新授权保存 | 重新授权返回不透明 refresh_token 且无有效期时沿用旧账号 refresh_expires_at | ✅ 通过 | 不透明新 refresh_token 无 refresh_expires_in 时回退旧到期时间（1800761074） |

### 共用能力（配置 / 调度 / 统计）

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| P-01 | 共用/全平台 | 自动刷新配置 | 六平台默认 10/1、0 关闭、最小/最大夹紧、未知平台拒绝 | ✅ 通过 | 六平台默认值/关闭/夹紧/非法参数校验均通过 |
| P-02 | 共用/全平台 | 自动刷新调度 | run_refresh/_tick 按到期时间执行 quota/account 并写状态 | ✅ 通过 | 手动 run_refresh 与 _tick 到期执行正常并写回状态 |
| P-03 | 共用/全平台 | 签到配置/计划 | 全局签到配置校验、窗口夹紧、重置当日计划；RO 账号每日随机计划 | ✅ 通过 | 配置校验/范围夹紧/布尔解析与 RO 每日计划正常 |
| P-05 | 共用/全平台 | 自动刷新并发/失败 | run_refresh 任务互斥与失败状态落库；首次启用只排期不立即打接口 | ✅ 通过 | 首次启用仅排期、失败状态落库、同任务并发被拒绝 |
| G-01 | 共用/全平台 | 账号元数据/隐藏 | 重命名/标签与隐藏账号存储，隐藏账号不参与签到统计 | ✅ 通过 | 账号别名/标签与隐藏开关持久化正常 |
| G-02 | 共用/全平台 | 跨平台签到统计 | 托管账号 + RO 账号统计口径：成功/失败/不可签/禁用过滤 | ✅ 通过 | 托管/RO 统计与禁用/隐藏口径正确 |

## 六、API 集成测试明细（21 项）

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| A-01 | 共用/全平台 | 基础服务/静态资源 | ping、首页、app.js、app.css | ✅ 通过 | ping/index/app.js(219525B)/app.css 正常 |
| A-02 | 共用/全平台 | 看板总览 | overview 六平台视图、额度/签到字段与数据库一致 | ✅ 通过 | 六平台视图共 22 个账号；托管 2；签到统计 total=12 ok=8 failed=0 inactive=0 |
| A-03 | 共用/全平台 | 账号列表 | accounts 托管/Cockpit 账号计数与无凭据泄露 | ✅ 通过 | managed=2；cockpit 平台 6 个，均无凭据字段 |
| A-04 | 共用/全平台 | 文字摘要 | digest 输出 | ✅ 通过 | digest 文本正常（376 字符） |
| A-05 | 共用/全平台 | 本机应用 | apps/app-info 六平台检测与脚本路径存在性 | ✅ 通过 | 六平台应用检测正常；已检测到：trae_cn,workbuddy,workbuddy_ai,codebuddy_cn,codebuddy,minimaxcode |
| A-06 | 共用/全平台 | 签到与任务 | checkin config、platform-refresh config、tasks 结构 | ✅ 通过 | 签到配置/平台刷新配置/任务计划与日志接口结构正常 |
| A-07 | 共用/全平台 | 导入预览 | 六平台 local/cockpit 可导入列表与支持矩阵 | ✅ 通过 | trae_cn:local=False/0,cockpit=True/2; workbuddy:local=True/1,cockpit=True/8; workbuddy_ai:local=True/1,cockpit=True/0; codebuddy_cn:local=True/1,cockpit=True/8; codebuddy:local=True/2,cockpit=True/1; minimaxcode:local=False/0,cockpit=True/1 |
| A-08 | 共用/全平台 | 导出接口 | 六平台 export/accounts 结构 | ✅ 通过 | 导出结构正确：trae_cn=2 workbuddy=8 workbuddy_ai=1 codebuddy_cn=8 codebuddy=2 minimaxcode=1 |
| A-09 | WorkBuddy 国内版 | 账号互转 | account-sync preview 双向与非法来源 | ✅ 通过 | 双向预览正常（workbuddy→codebuddy_cn、codebuddy_cn→workbuddy），非法来源拒绝 |
| A-10 | 共用/全平台 | 会话管理 | sessions 列表、云端/旧版/空白字段与同步配置 | ✅ 通过 | 会话 69 条（3 个平台），云端/旧版/空白字段完整；同步配置可读 |
| A-11 | 共用/全平台 | 签到历史 | TRAE/WB/Code/MM 签到历史接口 | ✅ 通过 | 签到历史（含 Cockpit 只读补全）可读：trae_cn:trae_cn_138419d2..=14条; workbuddy:workbuddy_local_..=14条; codebuddy_cn:codebuddy_cn_c9c..=14条; minimaxcode:minimax_code_798..=14条 |
| A-12 | MiniMax Code | 隐藏账号 | ro/hide 隐藏与恢复后 overview 变化 | ✅ 通过 | 隐藏/恢复隐藏生效（Minimax 账号 minimax_code_798eb） |
| A-13 | WorkBuddy 国内版 | 账号元数据 | account-meta 别名/标签写入与 overview 展示 | ✅ 通过 | 别名/标签写入并在 overview 返回，可清空恢复 |
| A-14 | 共用/全平台 | 签到配置 | checkin/config 读取、修改、非法校验与恢复 | ✅ 通过 | 签到配置读取/修改/非法校验/恢复均正常 |
| A-15 | 共用/全平台 | 自动刷新配置 | platform-refresh/config 修改、夹紧、关闭、非法平台、恢复 | ✅ 通过 | 六平台刷新配置修改、0 关闭、上限夹紧、非法平台拒绝与恢复均正常 |
| A-16 | 共用/全平台 | 会话同步配置 | sessions/sync-config 切换、恢复与缺参校验 | ✅ 通过 | 会话同步开关切换/恢复与缺参校验正常 |
| A-17 | 共用/全平台 | 平台账号同步 | platform-sync 六平台列表同步 | ✅ 通过 | WB 四端+MiniMax 账号列表同步正常：workbuddy=8 workbuddy_ai=1 codebuddy_cn=8 codebuddy=2 minimaxcode=1；TRAE/未知平台按设计拒绝 |
| A-18 | TRAE 国内版 | 删除账号 | DELETE /api/accounts/<id> 成功与不存在 | ✅ 通过 | 托管账号 DELETE 接口删除成功，不存在账号返回 ok=false |
| A-19 | 共用/全平台 | API 校验 | 未知平台/缺参/非法 JSON/404/危险 URL | ✅ 通过 | checkin/run-all 未知平台 400; ro/refresh 未知平台 400; ro/checkin 未知平台 400; ro/refresh 缺参数 400; 非法 JSON 400; 未知路径 404; 非 http 外链拒绝 |
| A-20 | 共用/全平台 | 应用路径配置 | app-path 保存/生效/清空与非法路径校验 | ✅ 通过 | 自定义应用路径保存/生效/清空恢复，非法路径与未知平台被拒绝 |
| A-21 | 共用/全平台 | 登录轮询异常 | TRAE/WorkBuddy OAuth/MiniMax 不存在会话返回 expired | ✅ 通过 | 三类登录轮询接口对不存在会话均返回 expired：accounts,accounts,accounts |

## 七、浏览器 UI 冒烟测试明细（14 项）

| 编号 | 平台 | 功能模块 | 测试项 | 结果 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| U-01 | 共用/全平台 | 页面与导航 | 标题、三页签切换、设置摘要渲染 | ✅ 通过 | 标题/导航/设置页正常（摘要 376 字符） |
| U-02 | 共用/全平台 | 今日情报看板 | 统计卡、分类筛选、情报卡片与同步按钮 | ✅ 通过 | 统计 4 项、情报卡片 19 张、分类筛选 4 项、同步/刷新按钮存在 |
| U-03 | 共用/全平台 | 账号页平台切换 | TRAE / WorkBuddy 四端 / MiniMax 卡片数量与平台操作按钮 | ✅ 通过 | 平台卡片与操作按钮正常：trae=2 workbuddy=8 codebuddy_cn=8 codebuddy=2 workbuddy_ai=1 minimax=1 |
| U-04 | 共用/全平台 | 未适配平台 | 侧栏未适配平台展示待适配占位 | ✅ 通过 | 未适配平台显示“尚未适配”占位并可返回全部平台 |
| U-05 | 共用/全平台 | 添加账号弹窗 | 六平台登录/本机/Cockpit/JSON 入口与 MiniMax 区域选择 | ✅ 通过 | 六平台接入方式正确（本机导入仅 WB 四端，MM 区域 cn/intl 正常） |
| U-06 | 共用/全平台 | 每日签到弹窗 | 六平台签到弹窗行数/汇总/一键签到状态与自动签到设置时间选项（含 24:00） | ✅ 通过 | 六平台签到弹窗行数/状态/自动设置正常（trae_cn:2 workbuddy:8 workbuddy_ai:1 codebuddy_cn:8 codebuddy:2 minimaxcode:1） |
| U-07 | 共用/全平台 | 平台设置弹窗 | 六平台应用路径、自动刷新配置、平台信息与 WB 会话同步卡片 | ✅ 通过 | 六平台设置弹窗正常（trae_cn:cards=3 workbuddy:cards=4 workbuddy_ai:cards=4 codebuddy_cn:cards=4 codebuddy:cards=4 minimaxcode:cards=3） |
| U-08 | 共用/全平台 | 导入导出弹窗 | TRAE/WB/MM 导入列表与 JSON 区域、导出默认脱敏 | ✅ 通过 | 导入/导出弹窗正常（trae_cn:import=2；trae_cn:export=共 2 个账号；workbuddy:import=1；workbuddy:export=共 8 个账号；minimaxcode:import=1；minimaxcode:export=共 1 个账号） |
| U-09 | WorkBuddy 国内版 | 账号互转弹窗 | WorkBuddy ↔ Code 国内版双向预览与确认按钮 | ✅ 通过 | 双向预览标签与预览内容正常，可切换方向并取消 |
| U-10 | WorkBuddy 国内版 | 会话管理页 | WB/Code 会话分组、云端无删除/未知目录无整组删除、本地重绑/删除按钮、详情弹窗 | ✅ 通过 | 会话页正常：15 个分组、6 条云端会话（删除禁用/未知目录无整组删除）、14 组可重绑；Code 国内版 13 组可重绑，国际版 2 组无重绑 |
| U-11 | 共用/全平台 | 额度/签到历史弹窗 | TRAE/WB/MM 额度明细与签到历史弹窗渲染 | ✅ 通过 | 额度明细与签到历史弹窗正常：trae额度，wb额度，mm额度，trae历史=14 wb历史=14 mm历史=14 |
| U-12 | 共用/全平台 | 账号搜索与筛选 | TRAE 平台搜索框与已签/未签筛选按钮可用 | ✅ 通过 | 搜索过滤与恢复正常（全部 2 张卡片，筛选/空态提示正常） |
| U-13 | 共用/全平台 | 前端控制台 | 全流程无 JS 异常与控制台错误 | ✅ 通过 | 未捕获 JS 异常/console.error/日志错误均为 0 |
| U-14 | 共用/全平台 | 平台显示配置 | 侧栏平台显隐配置弹窗打开、平台列表与关闭 | ✅ 通过 | 平台显示配置弹窗正常（9 个平台勾选项，可关闭） |

## 八、测试方法与安全边界

- **隔离性**：功能测试在独立临时 `WOOL_DATA_DIR` / 临时 HOME 中执行，不接触真实 `data/wool.db` 与真实客户端会话数据库；API 集成测试使用当前源码 Handler 与 `data/wool.db` 临时副本，未启动后台定时线程，真实 HOME 仅只读读取本机账号/会话/应用信息。
- **写操作**：真实账号未执行签到、额度刷新、删除、隐藏、互转、重绑、删除会话或修改配置；这些能力使用隔离夹具 + 模拟网络响应（TRAE HTTP、WB `_post`、MiniMax `_req` / `_post_form`、OAuth state 响应）验证参数、分支、状态落库与异常分类。
- **UI 测试**：Chrome headless + CDP 仅进行页面加载、平台切换、弹窗打开/关闭、筛选/搜索、只读预览等交互；不点击签到、刷新、删除、隐藏、确认同步、保存路径等写操作按钮；全流程未捕获 JS 异常与 console.error。
- **数据安全**：报告中不包含任何 access_token / refresh_token / device_key 明文；脱敏导出验证通过，导出文件权限 0600。
- **清理**：临时目录、测试用 headless Chrome 与隔离 UI 服务器已在测试结束后清理。

## 九、测试环境提示

- 截至报告生成时（2026-12-25 11:24），本机运行中的 `wool serve --port 8765` 进程（PID 1836）启动于 **10:55:12**，`TokenDeck.app` 进程（PID 82143）启动于 **10:29:09**，均早于最新源码（11:15）与最新 `dist/TokenDeck.app`（构建 11:15:49）。如需让界面/后台立即使用最新修复，请重启后端与 TokenDeck 应用（本次测试使用最新源码独立启动临时服务，不受旧进程影响）。
- 当前自动签到窗口为 12:30–16:30（750–990）；本次测试未触发真实签到请求，也未修改真实配置。

## 十、结论

1. 三个平台家族（TRAE 国内版、WorkBuddy 四端、MiniMax Code）的账号接入、额度、签到、历史、自动任务、导入导出、账号管理、会话管理/同步与平台设置能力均已按功能矩阵逐项复查，**82/82 检查点通过**。
2. 上一轮列出的 6 项遗留问题及 11:15 的自动刷新/会话相关改动均已完成回归验证，未发现新的阻断问题或功能缺失。
3. 已知边界（MiniMax 无本机客户端导入；WorkBuddy Code 国际版不支持重绑；TRAE/MiniMax 不涉及会话管理；云端会话仅可浏览不可本地删除）属于既定设计，不是缺陷。
