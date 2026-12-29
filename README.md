# TokenDeck

本地多平台（macOS / Windows）AI 工具账号管理、每日签到与额度监控工具。

当前已接入五个平台家族：**TRAE 国内版**、**WorkBuddy 系列四端**（WorkBuddy 国内版 / WorkBuddy 国际版 / WorkBuddy Code 国内版 / WorkBuddy Code 国际版）、**MiniMax Code**、**华为云码道**、**商汤小浣熊**。各平台对接、签到与额度方法统一汇总在 [docs/平台对接与签到方法汇总.md](docs/平台对接与签到方法汇总.md)。

账号凭据只保存在本地 `data/wool.db`；Cockpit Tools 仅作为设计参考与可选的一次性导入 / 只读签到历史来源，本工具不修改 Cockpit 的任何文件。

> 本工具在平台账号管理、套餐 / 会员识别、签到与额度查询、会话同步等实现上大量参考并借鉴了开源项目 **Cockpit Tools** 的设计与公开源码，详见文末「[参考与致谢](#参考与致谢)」。

## 功能概览

- **多平台账号**：本机客户端登录态只读读取、官方授权登录 / 重新授权、JSON 导入导出，支持搜索、筛选、排序、重命名、标签、隐藏与恢复。
- **签到与自动签到**：已接入平台支持每日签到 / 每日福利领取；TRAE、WorkBuddy 四端、MiniMax Code、华为云码道支持统一的自动签到调度；商汤小浣熊每日积分需完成官方验证码，提供本机「领取每日积分」验证页。
- **额度与到期**：实时查询各平台余额、额度包、到期时间与最近到期提醒；支持按平台配置自动刷新频率。
- **设置与日志**：侧栏「设置」页集中管理自动签到、全部平台自动刷新、会话同步、外观主题与侧栏平台；侧栏左下角「日志」弹窗查看签到记录（状态 / 平台 / 方式筛选、搜索、分页、复制）与后台运行日志。
- **自动更新**：启动时自动检查 GitHub 最新 Release（API 限流时自动回退 Releases Atom 源），发现新版本后在「设置 → 更新与关于」显示版本说明与安装包大小，可一键下载（带进度）、打开安装包或跳转发布页；当前版本统一由 `wooldash/version.py` 管理。
- **会员标识**：账号卡片显示对应会员 / 免费版徽章（如免费版、体验版、专业版、高级版、旗舰版、VIP、企业版、个人升级版、教育版等）。
- **会话管理**：WorkBuddy / WorkBuddy Code 会话列表、详情、工作目录重绑、删除，以及切号后的本地会话同步与自动备份。
- **桌面端**：macOS 使用 Swift + WKWebView 原生壳（无第三方依赖），Windows 使用 pywebview（WebView2）+ PyInstaller 打包；均内置本地 Python 后端（仅监听 `127.0.0.1`）。

## 数据来源

| 来源 | 方式 | 说明 |
|---|---|---|
| TRAE 国内版 | 官方 OAuth / PKCE 登录、本机 TRAE CN 客户端登录态（只读）导入 + 官方签到与积分接口 | 本工具独立托管账号、自动续期 token、每日签到、积分余额与分组明细 |
| WorkBuddy 系列 | 官方客户端本地共享登录文件（只读）+ 本工具凭据库（官方 OAuth / JSON 导入 / 互转） | 四端均支持直连签到、状态刷新、额度明细、自动刷新与失效账号「重新授权」 |
| MiniMax Code | 直连官方 API（国内 / 国际） | 签到、签到状态、额度包明细、官方设备码授权与登录过期「重新授权」；凭据来自本工具凭据库（官方授权 / 本机 MiniMax Code 客户端登录态只读导入 / Cockpit 一次性导入 / JSON 导入），支持 refresh_token 自动续期 |
| 华为云码道 | 官方网页授权登录（IAM OAuth2 + PKCE + DPoP，本地回环回调）/ 只读读取 CodeArts Agent 本机登录态 + 官方接口 | 支持网页登录添加账号与重新授权、本机导入/JSON 导入；活动福利「每日领取」、积分额度查询、自动签到 / 自动刷新；临时凭据过期用 refresh_token + DPoP 续期（副本存本工具库），不修改 CodeArts 文件 |
| 商汤小浣熊 | 官方网页授权（本地 loopback 回调）/ 只读读取桌面端 `auth.json` / 浏览器 Cookie / JSON 导入 | 积分余额与积分时效（到期日）查询、每日 300 积分状态查询、登录心跳续期、自动刷新；每日积分需完成官方阿里云验证码，TokenDeck 提供本机「领取每日积分」验证页，验证完成后自动关闭并刷新 |
| Cockpit Tools（可选） | 只读账号文件一次性导入 / 只读 `~/.cockpit_tools/checkin_history.sqlite` | 仅用于导入账号与补全签到历史；运行时不依赖 Cockpit CLI，也不改写 Cockpit 文件 |

## 用法

```bash
./wool sync              # 刷新已接入平台的账号列表
./wool sync --quota      # 顺带刷新配额（TRAE / WorkBuddy / MiniMax / 华为云码道 / 商汤小浣熊）
./wool sync --refresh    # 强制实时刷新配额（较慢，自动包含 --quota）
./wool quota             # 各平台账号额度水位
./wool digest            # 账号与签到文字摘要，适合发通知
./wool serve --port 8765 # 本地看板 http://127.0.0.1:8765
./wool doctor            # 自检
```

环境变量：`COCKPIT_CLI` 指定 cockpit-cli 路径；`WOOL_DATA_DIR` 改数据目录（默认 `./data`）；`WOOL_SESSION_BACKUP_DIR` 改会话备份目录（默认 `data/session_backups`）。

## 桌面应用与发布

### macOS

```bash
./app/build.sh                        # 编译原生壳 + 内置后端 -> dist/TokenDeck.app（需要 PyInstaller）
open dist/TokenDeck.app               # 双击启动：自动拉起本地后端(127.0.0.1:8765)并打开窗口
./app/build_macos_release.sh 0.4.3    # 构建发布产物：release/TokenDeck-0.4.3-macOS.zip / .dmg
```

- **原生壳**：Swift + WKWebView，**universal2（arm64 + x86_64）**，最低系统要求 macOS 14.0；关闭窗口即退出并结束后端进程，后端异常退出时壳自动重新拉起。
- **内置后端**：构建时用 PyInstaller 打包 `TokenDeckBackend`（不依赖系统 `python3` / Xcode Command Line Tools；需要 `pip install -r requirements-backend.txt`），应用单独拷走也能运行；Apple Silicon 使用内置 arm64 后端，Intel 机在无内置 x86_64 后端时回退系统 `python3`。
- 数据存到 `~/Library/Application Support/TokenDeck/data`；源码目录直接运行时仍使用 `./data` 与系统 `python3`。
- 当前安装包为 ad-hoc 签名，首次打开如被 Gatekeeper 拦截请右键「打开」；内置后端最低支持 macOS 14.0。安装包已精简 Python 运行时（使用 Python 3.9 构建、裁剪未使用的 `lib-dynload` 扩展、复用内置后端 web 资源，DMG 使用 LZFSE 压缩），体积约 5–8 MB（旧版未内置后端的包约 2.6 MB）。

### Windows

```powershell
powershell -ExecutionPolicy Bypass -File app\build_windows.ps1
# 产物：dist_windows\TokenDeck\TokenDeck.exe（PyInstaller onedir）
```

- Windows 桌面壳为 `app/windows_app.py`（pywebview / WebView2，窗口 1360×880），后端进程内启动，数据目录为 `%LOCALAPPDATA%\TokenDeck\data`（可用 `WOOL_DATA_DIR` 覆盖），运行日志追加到 `app-backend.log`。
- **浏览器兜底**：pywebview 或 WebView2 不可用（或启动失败）时自动回退到系统默认浏览器，并保留一个小控制窗口维持后端进程；也可用 `TokenDeck.exe --browser` 或环境变量 `TOKENDECK_BROWSER=1` 强制使用浏览器模式。
- **打包自检**：`TokenDeck.exe --selftest report.json` 会验证内置后端、静态资源与 pywebview/Edge 组件，CI 在打包后自动执行。
- 安装包由 Inno Setup 脚本 `app/windows_installer.iss` 生成；Windows 用户需系统已安装 WebView2 Runtime（Windows 10/11 通常自带）。
- **GitHub Actions**：`.github/workflows/release.yml` 在推送 `v*` 标签或手动触发时，先校验标签与 `wooldash/version.py` 一致，再自动在 macOS 与 Windows runner 上构建并发布 `TokenDeck-<version>-macOS.zip / .dmg`、`TokenDeck-<version>-Windows.zip` 与 `TokenDeck-<version>-Windows-Setup.exe`。
- **发布新版本流程**：修改 `wooldash/version.py` 的 `__version__` → 提交并推送代码 → 创建并推送 `vX.Y.Z` 标签（或手动触发 workflow 填写版本号）→ Actions 构建并创建 Release → 旧版本客户端启动即可自动检测到更新。
- Windows 版为基础桌面壳：HTTP 服务、官方授权登录、JSON 导入导出、设置、日志与绝大多数看板功能可用；依赖本机 macOS 客户端路径的功能（本机应用检测、WorkBuddy 会话同步、macOS 钥匙串解密等）仍以 macOS 为主，后续可继续适配。
- **已接入平台**：TRAE 国内版、WorkBuddy 国内版、WorkBuddy 国际版、WorkBuddy Code 国内版、WorkBuddy Code 国际版、MiniMax Code、华为云码道、商汤小浣熊；云知声 / PhanthyWork / 海绵音乐 / 秒悟 / 魔搭社区等待接入平台暂不在界面展示。
- **账号页**：顶部平台下拉可在 WorkBuddy 系列四端之间切换；「账号管理 / 会话管理」为顶部居中的内联页签；支持额度明细、签到历史、重命名 / 标签、隐藏 / 恢复、JSON 导入导出、WorkBuddy 与 WorkBuddy Code 国内版互转。
- **自动签到**：TRAE 国内版、WorkBuddy 四端、MiniMax Code、华为云码道共用同一套设置（每天在时间段内为每个账号随机分散时刻，失败按间隔重试）；后台调度覆盖五个平台家族并写入签到历史；可在「设置 → 自动签到」、任一平台的「平台设置 → 签到」或「每日签到」弹窗左下角「自动签到设置」中调整时间窗口、重试次数与间隔，也可一键签到全部或单账号签到。商汤小浣熊每日积分受官方验证码保护，自动任务会如实提示手动领取并提供领取入口。
- **自动刷新**：平台设置可为每个平台配置「配额刷新时间」（默认 10 分钟）与「账号刷新时间」（默认 1 分钟），0 为关闭；修改后自动保存，后台调度每 5 秒检查到期任务并执行；账号刷新同步实时签到状态，配额刷新更新余额与到期信息。也可在「设置 → 自动刷新」统一应用到全部平台或点击各平台「调整」。
- **额度与会员展示**：TRAE 显示余额 / 总额度、套餐与分组明细；WorkBuddy 四端按逐条资源记录计算余额、最近到期与基础体验包；MiniMax Code 按额度包明细汇总（已过期包不计入余额与到期时间）；华为云码道按统计插件积分池汇总余额、总额度、基础 / 按需 / 赠送额度包与重置日期；商汤小浣熊按每日 / 每月 / 奖励 / 充值 / 企业积分包展示余额与到期时间（上游账单缺失时按注册日估算并标注「预计到期」）。各平台账号卡片显示对应会员 / 免费版徽章。
- **失效账号重新授权**：WorkBuddy 四端、MiniMax Code、商汤小浣熊的账号卡片 / 签到弹窗 / 签到历史提供「重新授权」：
  - WorkBuddy 四端：浏览器使用原账号完成官方 OAuth 授权，成功后会验证并更新原账号凭据及同一 UID 的关联平台副本；
  - MiniMax Code：通过官方 OAuth 2.0 设备码流程（`mcode-public`）在原账号下完成授权，按 UID 校验并更新凭据；
  - 商汤小浣熊：通过官方网页授权重新登录，后端校验授权账号必须与原账号一致，并回填原账号 ID / 显示名，避免产生重复账号；
  - 华为云码道失效时请打开 CodeArts Agent 重新登录后刷新。
- **商汤小浣熊每日积分领取**：当签到状态显示「需手动领取」时，点击「领取每日积分」会在默认浏览器打开本机验证领取页，完成官方无感 / 滑块验证后自动到账、自动关闭页面并刷新 TokenDeck 状态与额度。
- **签到历史**：展示近 14 天记录，合并本工具签到日志、今日状态与 Cockpit 只读历史（按账号 ID / 显示名 / 原 cockpit_id 匹配，兼容导入前后账号 ID 变化）。
- **会话管理与同步**：支持平台切换、搜索、状态 / 时间 / 标题筛选、查看详情、打开目录 / 文件、复制会话 ID、重绑工作目录、删除单条会话或整个工作目录会话（均需二次确认，删除前自动备份）；「会话同步」默认开启，覆盖 WorkBuddy 四端，切换账号后自动同步本地会话正文、数据库归属、置顶项；可在平台设置中关闭或点击「立即同步」；支持清理空白占位会话且不删除真实项目目录；备份目录 `data/session_backups` 按平台 / 来源只保留最新一份（失败操作不清理备份，Code 国内版 / 国际版恢复点分开保留），删除归档 `deleted/` 完整保留；SQLite 备份使用在线 Backup API 生成 WAL 一致快照并校验完整性。
- **安全保障**：账号凭据（access / refresh token、设备私钥等）只存本机 `data/wool.db`（0600）；除用户主动导出账号外，前端接口不外传 token；导出时「隐藏登录凭据」同时作用于复制与保存文件。

## 目录

```
wool                 入口脚本
app/                 桌面壳：macOS（main.swift + build.sh）、Windows（windows_app.py + TokenDeck.spec + windows_installer.iss）
assets/icons/        应用图标（含 Windows 用 AppIcon.ico）
release/             本地发布产物（gitignore，由构建脚本 / Actions 生成）
dist/                本地构建产物（gitignore）
wooldash/
  store.py           SQLite：账号缓存/导入凭据/签到记录/配置/账号元数据
  report.py          账号额度视图、跨平台签到统计、平台汇总与文字摘要
  server.py          本地 HTTP 服务（仅 127.0.0.1）
  cli.py             命令行
  accounts.py        托管账号库、全局签到配置、非托管账号当日计划、签到日志
  scheduler.py       后台定时签到与重试（五个已接入平台家族）
  platform_refresh.py 按平台定时刷新配额与账号状态
  trae.py            TRAE 国内版 OAuth 登录 + 签到 + 积分明细 + 会员标识
  wb.py              WorkBuddy 四端账号合并、token 续期、签到与状态
  mm.py              MiniMax Code 签到、状态、额度明细、会员订阅与 token 自动续期
  mm_oauth.py        MiniMax Code 官方设备码授权/重新授权与 refresh_token 刷新（不依赖 Cockpit）
  huaweiyundao.py    华为云码道：本机登录态读取、签到（活动福利每日领取）、积分额度、会员标识、AK/SK 签名与 DPoP 续期
  codearts_crypto.py 纯 Python Electron safeStorage 解密与 ES256 DPoP 签名（供华为云码道使用）
  xiaohuanxiong.py  商汤小浣熊：登录态读取、积分余额与时效、会员标识、每日积分状态与登录心跳、验证领取页会话
  oauth_login.py     WorkBuddy 系列官方 OAuth 授权/重新授权（不依赖 Cockpit）
  transfer.py        账号导入/导出（本机 / Cockpit / JSON）
  convert.py         WorkBuddy 国内版 ↔ WorkBuddy Code 国内版账号互转
  logs.py            日志查询（签到记录分页筛选、后台运行日志尾部读取）
  version.py         应用版本号（发版唯一版本来源）
  updater.py         GitHub Release 更新检查、安装包下载与打开安装包
  cockpit.py         Cockpit 只读导入辅助、签到历史、通用额度解析与套餐识别
  aesgcm.py          纯 Python AES-256-GCM（只读解密 Cockpit 账号信封）
  apps.py            本机应用检测与打开
  sessions.py        本机会话列表 / 详情 / 工作目录重绑 / 删除
  wb_session_sync.py WorkBuddy / WorkBuddy Code 切换账号时的会话同步
  backup_retention.py 会话备份保留策略
web/                 看板前端（原生 JS，无依赖）
  xhx_claim.html     商汤小浣熊本机每日积分验证领取页
data/wool.db         本地数据（含凭据，权限 0600）
docs/                平台对接与签到方法汇总等文档
```

## 已知边界

- **自动签到覆盖五个已接入平台家族**（TRAE 国内版、WorkBuddy 四端、MiniMax Code、华为云码道、商汤小浣熊）；周 / 月类目只做提醒、手动标记或跳转领取页。商汤小浣熊每日积分需官方验证码，自动任务只检查状态并提示手动领取。
- 每日类目已领判定：本工具签到成功记录（TRAE / WorkBuddy / MiniMax / 华为云码道 / 商汤小浣熊）或 Cockpit 签到历史（success / already_checked）；周 / 月类目只能手动勾选。
- MiniMax Code 支持读取本机 MiniMax Code 客户端登录态（`~/.minimax/auth/.../auth.json`，只读）导入，也可通过官方授权登录、从 Cockpit 一次性导入或 JSON 导入；凭据过期后在账号卡片 / 签到里点击「重新授权」完成官方设备码授权即可恢复。
- 华为云码道支持官方网页授权登录（打开 `codearts.huaweicloud.com` 授权页，本地 127.0.0.1 回环回调完成登录），也支持读取 CodeArts Agent 本机登录态（`state.vscdb`，只读）导入；登录失效时可在账号卡片点击「重新授权」或打开 CodeArts Agent 重新登录后刷新。邀请链接 / 对话任务 / 活动已读等客户端其他活动福利能力暂未接入。
- 商汤小浣熊读取本机桌面客户端 `auth.json`（只读）、浏览器 Cookie 或通过 JSON / 官方网页授权导入 token；2026-12-09 起每日 300 积分需完成官方阿里云无感 / 滑块验证，本工具不会伪造验证码或代答；积分明细上游只保留近 3 个月，早期奖励积分会按注册日估算到期时间并标注「预计到期」。
- TRAE 国内版支持读取本机 TRAE CN 客户端登录态（`storage.json` 的 `iCubeAuthInfo://icube.cloudide`，只读）导入；客户端未登录时「从本机导入」列表为空，登录后刷新即可。
- WorkBuddy Code 国际版会话支持浏览与删除，暂不支持更换工作区目录；重绑前会检测并拒绝在对应客户端运行时执行（请先退出客户端），删除会话前也建议退出对应客户端。
- WorkBuddy 四端会自动展示官方客户端当前本地登录的账号（只读，不需要手动导入）；「从本机导入」用于手动刷新 / 确认这些账号，Cockpit 导入与 JSON 导入会把凭据复制到本工具账号库。
- WorkBuddy 与 WorkBuddy Code 国内版账号互转以本工具凭据覆盖层实现，不改写客户端或 Cockpit 文件；互转账号会跟随来源平台的最新凭据。
- 删除 `data/wool.db` 会同时丢失本工具保存的账号凭据与签到历史；仅清空卡片 / 缓存可重新运行 `./wool sync` 重建。
- macOS 安装包未做 Apple Developer ID 签名 / 公证，下载后可能需要右键「打开」；Windows 安装包未做代码签名，首次运行可能触发 SmartScreen 提示。
- 日志弹窗的「运行日志」读取 `data/app-backend.log` 末尾内容（macOS 原生壳在每次重启时会重新创建该文件；Windows 壳为追加写入）；「签到记录」来自本地 `checkin_logs` 表。
- 自动更新采用「检查 + 下载安装包 + 打开安装包」流程：安装完成后仍需按 macOS DMG / Windows 安装向导完成覆盖安装（不做静默自替换，避免破坏正在运行的应用或丢失权限）；下载文件保存在数据目录 `updates/` 下。

## 参考与致谢

本项目在以下方面参考并借鉴了开源项目 **[Cockpit Tools](https://github.com/jlcodes99/cockpit-tools)** 的设计思路与公开源码（参考版本 v1.6.5，开发时使用的是 v1.6.5 参考副本，未随仓库分发）：

- **平台模型与账号管理**：WorkBuddy / WorkBuddy Code / TRAE 等平台账号结构、额度明细展示与多平台切换交互。
- **会员 / 套餐识别规则**：
  - WorkBuddy / CodeBuddy：参考 `codebuddyPackages.json` 与 `codebuddy_plan.rs`，按官方 `PackageCode`（proMon/proYear/proMonPlus/youth/advanced/flagship、gift、buddyOneVip、enterprise 等）及资源 `Status` 判断付费 / 体验 / 免费套餐；
  - TRAE：参考 `getTraePlanBadge / getUsageStatusFromPackList`，按权益包 `product_type` 优先级（CNExpress > Ultra > Pro+ > Pro > Trial > Lite > Free）选择套餐并回退 `user_pay_identity_str`；
  - MiniMax Code：参考 `fetch_usage_snapshot / getMinimaxCodePlanBadge`，通过 `get_user_extra_info` + `get_membership_info` 读取 `token_plan_tier / plan_name / subscription_type`。
- **会话同步与备份**：WorkBuddy / WorkBuddy Code 切号后的本地会话迁移、数据库归属同步、备份保留策略与安全删除流程。
- **签到与额度接口**：WorkBuddy 每日签到、MiniMax Code 签到状态与额度明细等接口调用方式的调研参考。

Cockpit Tools 是独立的第三方工具，本工具与其无隶属或官方关联；默认运行时不依赖 Cockpit Tools CLI，也不会修改 Cockpit Tools 的账号、配置或数据库文件。感谢 Cockpit Tools 作者及开源社区的工作。
