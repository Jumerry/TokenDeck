<div align="center">

# TokenDeck

**本地多平台 AI 工具控制台 · 账号 / 签到 / 额度 / 会话一体化**

把散落在各个 AI 编程与办公客户端里的账号、每日签到、积分额度和本地会话，收拢到一块只属于你的本地看板。

<p>
  <img alt="platform" src="https://img.shields.io/badge/platform-macOS%2014%2B%20%7C%20Windows%2010%2F11-0f172a?style=flat-square">
  <img alt="backend" src="https://img.shields.io/badge/backend-Python%203.9%2B%20%C2%B7%20stdlib-3776ab?style=flat-square&amp;logo=python&amp;logoColor=white">
  <img alt="frontend" src="https://img.shields.io/badge/frontend-Vanilla%20JS%20%C2%B7%20Zero%20Deps-f59e0b?style=flat-square&amp;logo=javascript&amp;logoColor=black">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-10b981?style=flat-square">
  <img alt="version" src="https://img.shields.io/badge/version-0.6.0-6366f1?style=flat-square">
</p>

[功能特性](#-功能特性) · [已接入平台](#-已接入平台) · [快速开始](#-快速开始) · [桌面端与发布](#-桌面端与发布) · [架构一览](#-架构一览) · [安全与隐私](#-安全与隐私) · [文档](#-文档)

</div>

---

> **本地优先 · 零侵入**：账号凭据只保存在本机 SQLite（`data/wool.db`）；只读读取各官方客户端的本地登录态；不修改客户端与 Cockpit 的任何文件；服务仅监听 `127.0.0.1`，业务请求只直达各平台官方接口与 GitHub Release。
>
> 平台账号模型、会员识别、签到与额度接口、会话同步等实现参考并借鉴开源项目 **[Cockpit Tools](https://github.com/jlcodes99/cockpit-tools)**，详见 [参考与致谢](#-参考与致谢)。

## ✨ 功能特性

| 模块 | 能力亮点 |
|---|---|
| **多平台账号** | 本机客户端登录态只读读取、官方授权 / 重新授权（含失效账号一键恢复）、JSON 导入导出与 Cockpit 一次性导入；支持搜索、筛选、排序、重命名、标签、隐藏与恢复；自动标记本机客户端「**当前使用**」中的账号 |
| **签到与自动签到** | 每日签到 / 每日福利统一调度：随机时间窗口、失败重试、跨端 UID 去重；商汤小浣熊提供本机「领取每日积分」验证页（真实浏览器完成官方验证码后自动刷新），自动签到检测到可领取时会自动打开领取页（可在设置中关闭） |
| **额度与会员** | 各平台余额、总额度、逐条额度包到期时间与最近到期提醒；基础体验包展示重置时间与倒计时；按平台独立配置配额 / 账号自动刷新频率；账号卡片展示会员 / 免费版徽章 |
| **会话管理** | WorkBuddy 四端本机会话浏览、详情、工作目录重绑、单条 / 整组删除；切号自动同步会话正文、数据库归属与置顶项；备份保留策略与完整删除归档 |
| **设置与日志** | 侧栏「设置」集中管理自动签到、自动刷新、会话同步、主题与侧栏平台显隐；「日志」弹窗支持签到记录筛选 / 搜索 / 分页 / 复制与后台运行日志查看 |
| **自动更新** | 桌面版后台检查 GitHub Release，自动下载、校验并安装，完成后重新打开应用。设置里可以关闭自动更新或立即更新 |
| **桌面体验** | macOS：Swift + WKWebView 原生壳（按芯片提供 arm64 / x86_64 单架构包，无需第三方依赖）；Windows：pywebview（WebView2）+ 自动回退系统浏览器；双端均内置本地 Python 后端 |

## 🔌 已接入平台

当前已接入 **5 个平台家族 / 8 个平台端**：

| 平台家族 | 端 / ID | 账号来源 | 每日签到 | 额度 / 积分 | 会员标识 | 失效重授权 |
|---|---|---|:---:|:---:|:---:|:---:|
| **TRAE 国内版** | `trae_cn` | 官方 OAuth / PKCE、本机 `storage.json` 只读导入、Cockpit / JSON 导入 | ✅ | ✅ 分组与月度包 | ✅ | ✅ |
| **WorkBuddy 系列** | `workbuddy` · `workbuddy_ai` · `codebuddy_cn` · `codebuddy` | 官方客户端共享登录文件（只读，兼容新版加密登录字段）+ OAuth / JSON / 国内版互转 | ✅ | ✅ 逐条资源到期 | ✅ | ✅ |
| **MiniMax Code** | `minimaxcode` | 官方设备码授权、粘贴 access token、本机 `auth.json` 只读导入、Cockpit / JSON 导入、多实例 | ✅ | ✅ 额度包明细 / 分页积分包 / 临期积分 | ✅ | ✅ |
| **商汤小浣熊** | `xiaohuanxiong` | 官方网页授权（loopback 回调）、桌面端 `auth.json` / 浏览器 Cookie 只读、JSON 导入 | ⚠️ 官方验证码手动领取页（可自动打开） | ✅ 积分余额与时效 | ✅ | ✅ |
| **豆包** | `doubao` | 本机豆包电脑版 Cookie 只读导入、JSON / Cookie 字符串导入 | ⚠️ 直连领取受官方安全校验限制；状态与额度可查，签到请到电脑版活动页 | ✅ 体验额度与到期明细 | ✅ | ❌（重新登录客户端后重新导入） |

- **TRAE 单端范围**：当前只支持 `trae_cn`（TRAE 国内版），不再提供 SOLO 国内版、TRAE 国际版、SOLO 国际版的入口、导入、刷新、签到或调度；历史库中的旧平台记录会隐藏而不会自动删除。
- **WorkBuddy 新版客户端兼容**：官方桌面端 5.6+ 会将本地登录字段加密为 `$wbEncrypted` 信封，本工具从已安装客户端只读派生内存密钥（不落盘、不改写官方文件）解密读取；同时兼容嵌套/旧版扁平会话、企业租户请求头、按日切片额度与 `CycleResetTime` 重置时间。
- **桌面端账号切换**：`workbuddy` / `workbuddy_ai`、`minimaxcode`、`codebuddy_cn` / `codebuddy`、`trae_cn` 的账号卡片没有独立切号按钮——直接点该账号卡片的「打开」按钮，默认先切换本机客户端到该账号再启动（`POST /api/accounts/switch`）；当前使用的账号则直接打开客户端。统一对齐 Cockpit 显式切号流程：先校验目标凭据（过期先续期），关闭并重启客户端、备份后按各客户端加密格式写入登录态（WorkBuddy `$wbEncrypted`、MiniMax `auth.json` 记录与 generation、CodeBuddy `state.vscdb` safeStorage 与共享登录文件、TRAE `iCubeAuthInfo` `tc` 信封加密），写入后回读复核、失败自动回滚；WorkBuddy 四端切换还按设置迁移本地会话。商汤小浣熊（浏览器 Cookie）与豆包（桌面端 Cookie）暂无上游切号实现，接口返回明确提示，「打开」按钮只打开客户端、不执行切号。

- **Cockpit Tools（可选）**：仅用于一次性导入账号、补全签到历史；默认运行时不依赖 Cockpit CLI，也不改写其任何文件。
- 待接入占位（仅保留官网 / 应用入口）：云知声、PhanthyWork、海绵音乐、秒悟、魔搭社区。
- 各平台鉴权、接口、签到与额度解析细节见 **[docs/平台对接与签到方法汇总.md](docs/平台对接与签到方法汇总.md)**。

## 🚀 快速开始

### 1. 源码运行

环境要求：**Python 3.9+**（后端仅使用 Python 标准库，无需安装任何运行时依赖）。

```bash
git clone https://github.com/Jumerry/TokenDeck.git
cd TokenDeck

./wool serve --port 8765     # 启动本地看板
open http://127.0.0.1:8765   # 浏览器打开（Windows 用 start）
```

### 2. CLI 命令

| 命令 | 说明 |
|---|---|
| `./wool sync` | 刷新已接入平台的账号列表 |
| `./wool sync --quota` | 顺带刷新配额（TRAE / WorkBuddy / MiniMax / 商汤小浣熊 / 豆包） |
| `./wool sync --refresh` | 强制实时刷新配额（较慢，自动包含 `--quota`） |
| `./wool quota` | 查看各平台账号额度水位 |
| `./wool digest` | 输出账号与签到文字摘要，适合接入通知机器人 |
| `./wool serve --port 8765` | 启动本地看板（仅监听 `127.0.0.1`） |
| `./wool doctor` | 环境与数据自检 |
| `python -m unittest discover -s tests -v` | 全量自动化测试（5 平台 / 8 端、兼容性、桌面自动更新与本机安全，572 个用例） |
| `python scripts/compat_smoke.py` | 跨平台兼容性冒烟测试（macOS / Windows / Linux 通用，零依赖，36 项检查） |

### 3. 环境变量

| 变量 | 作用 | 默认值 |
|---|---|---|
| `WOOL_DATA_DIR` | 数据目录（`wool.db`、日志、会话备份、更新包） | 源码 `./data`；打包后 macOS `~/Library/Application Support/TokenDeck/data`；Windows `%LOCALAPPDATA%\TokenDeck\data` |
| `WOOL_HOME` | macOS 外壳查找项目根目录的优先路径 | — |
| `WOOL_SESSION_BACKUP_DIR` | 会话备份目录 | `<数据目录>/session_backups` |
| `WOOL_ALLOW_REBIND_WHILE_RUNNING` | 设为 `1` 跳过「客户端运行中禁止重绑」检查 | — |
| `COCKPIT_CLI` | 指定 `cockpit-cli` 可执行文件路径 | 自动探测 |
| `TOKENDECK_BROWSER` | Windows：设为 `1` 强制使用系统浏览器模式 | — |
| `GITHUB_TOKEN` | 检查更新时可选附带，提升 GitHub API 配额 | — |

> 调试 / 测试覆盖：`TRAE_STATE_JSON`、`CODEBUDDY_CONFIG_DIR`、`MINIMAX_AUTH_JSON`、`MINIMAX_IDENTITY_JSON`、`MINIMAX_DATA_DIR` / `MAVIS_DATA_DIR` / `DATA_DIR`（MiniMax 客户端数据根目录，多实例同样以 `--data-dir` 传入）、`MINIMAX_CLIENT_RUNNING`（`0/1` 覆盖客户端运行探测）、`XIAOHUANXIONG_AUTH_JSON`、`DOUBAO_USER_DATA_DIR` / `DOUBAO_PROFILE` / `DOUBAO_CLIENT_VERSION` / `DOUBAO_PC_VERSION` 可分别覆写对应平台的本机登录态路径与豆包请求版本参数，便于隔离测试；`TOKENDECK_NO_BACKGROUND=1` 只启动本地 HTTP 服务、不启动后台调度。

## 🖥 桌面端与发布

### macOS

```bash
./app/build.sh                        # 编译原生壳 + 内置后端 -> dist/TokenDeck.app（需 PyInstaller）
open dist/TokenDeck.app               # 启动：拉起本地后端并打开原生窗口
./app/build_macos_release.sh 0.6.0   # 生成 release/TokenDeck-0.6.0-macOS-{arm64,x86_64}.{zip,dmg}
```

- **原生壳**：Swift + WKWebView，按芯片分别构建 **arm64 / x86_64 单架构包**，最低 macOS 14.0；关闭窗口即退出并结束后端；后端异常退出时壳自动拉起；默认端口 8765 被占用时自动在 **8765–8784** 选择空闲端口。
- **按芯片拆分的内置后端**：`TokenDeck-<version>-macOS-arm64` 只包含 arm64 原生壳与 `backend/macos-arm64` 后端，`TokenDeck-<version>-macOS-x86_64` 只包含 x86_64 原生壳与 `backend/macos-x86_64` 后端；不依赖系统 `python3` / Xcode Command Line Tools，应用单独拷到对应芯片的 Mac 即可运行。
  - 自动更新按当前设备芯片（`platform.machine()`）自动推荐对应架构的安装包；旧版本通用包（`macOS.dmg` / `macOS.zip`）仍可作为回退识别。
  - CI 由 `macos-15-intel` 构建 x86_64 后端，再由 `macos-15` 分别产出 arm64 / x86_64 单架构包，并断言壳与后端架构一致且不混入另一架构。
  - 本地构建可设置 `PYINSTALLER_PY_X86_64=<x86_64 Python>`，或把预构建后端放到 `build/prebuilt-backends/macos-x86_64/`；发布脚本在目标架构后端缺失时直接失败；开发单架构构建可执行 `TARGET_ARCH=arm64 ./app/build.sh`（不设置时仍构建 universal2 开发包）。
- **精简体积**：Python 3.9 构建、裁剪未使用 `lib-dynload`、复用内置后端 web 资源、DMG 使用 LZFSE（ULMO）压缩；拆分后单架构发布包：**arm64 约 DMG 5.5 MB / ZIP 6.4 MB；x86_64 约 DMG 9.6 MB / ZIP 11 MB**。
- 安装包为 ad-hoc 签名，首次打开如被 Gatekeeper 拦截请右键「打开」。

### Windows

```powershell
powershell -ExecutionPolicy Bypass -File app\build_windows.ps1
# 产物：dist_windows\TokenDeck\TokenDeck.exe（PyInstaller onedir）
```

- **桌面壳**：`app/windows_app.py`（pywebview / EdgeChromium，1360×880），后端进程内启动，数据目录 `%LOCALAPPDATA%\TokenDeck\data`。
- **WebView2 强校验**：启动时显式指定 EdgeChromium；缺少 WebView2 Runtime 直接回退系统默认浏览器（不会静默退到 IE / MSHTML 内核）。
- **浏览器兜底**：pywebview 不可用、启动失败或使用 `--browser` / `TOKENDECK_BROWSER=1` 时，打开默认浏览器并用小控制窗口（无 tkinter 时用系统消息框）维持后端进程。
- **Windows 本机能力适配**：TRAE / MiniMax / WorkBuddy 登录态走 `%APPDATA%`，WorkBuddy 扩展与会话同步走 `%LOCALAPPDATA%`；小浣熊 Chrome / Edge / Firefox Cookie（含 AES-GCM / DPAPI 解密）；会话管理使用 PowerShell 目录选择框与资源管理器；平台设置支持选择 `.exe` / `.lnk`。
- **自检与安装包**：`TokenDeck.exe --selftest report.json` 验证内置后端、静态资源与 pywebview / Edge 组件；安装包由 `app/windows_installer.iss`（Inno Setup）生成；未做代码签名，首次运行可能触发 SmartScreen。

### CI 与发布流程

```mermaid
flowchart LR
  TAG["Push tag v*<br/>或手动触发"] --> VER["版本校验<br/>tag == version.py"]
  VER --> X86["macos-15-intel<br/>构建 x86_64 后端"]
  VER --> ARM["macos-15<br/>compat_smoke + arm64 后端"]
  VER --> WIN["windows-latest<br/>compat_smoke + PyInstaller + selftest + Inno Setup"]
  X86 -->|artifact| ARM
  ARM --> RELEASE["macOS arm64 / x86_64<br/>zip / dmg"]
  WIN --> RELEASE2["Windows zip / Setup.exe"]
  RELEASE --> GH["GitHub Release<br/>(tag 或 publish=true)"]
  RELEASE2 --> GH
```

- 工作流文件：`.github/workflows/release.yml`；手动触发时默认只构建不发布，需勾选 `publish=true` 或推送 `v*` 标签。
- **测试矩阵**：`.github/workflows/test.yml` 在 `ubuntu-latest` / `windows-latest` / `macos-15` / `macos-15-intel` 上用 Python 3.9 与 3.12 运行 `tests/` 全量用例、`compat_smoke.py` 与前端语法检查；`release.yml` 各构建任务在打包前也会先执行全量测试。
- **发布新版本**：修改 `wooldash/version.py` 的 `__version__` → 提交并推送 → 创建并推送 `vX.Y.Z` 标签 → Actions 自动构建并发布 → 旧版本客户端启动自动检测更新。

## 🏗 架构一览

```mermaid
flowchart LR
  subgraph Shell["桌面壳（可选）"]
    MAC["macOS · Swift + WKWebView"]
    WIN["Windows · pywebview (WebView2)"]
  end

  WEB["看板前端 · web/<br/>原生 JS/CSS · 零依赖"]
  SRV["本地 HTTP 服务 · wooldash/server.py<br/>仅 127.0.0.1 · Host/Origin/CSRF 校验"]

  subgraph Core["核心层"]
    STORE["SQLite 存储 · store.py<br/>WAL · 首次初始化 · 0600"]
    SCHED["后台调度 · scheduler.py / platform_refresh.py"]
    PLAT["平台适配器<br/>trae · wb · mm · xiaohuanxiong · doubao"]
    SESS["会话管理 · sessions.py / wb_session_sync.py"]
  end

  LOCAL["本机官方客户端数据（只读）<br/>共享登录文件 · state.vscdb · auth.json · 会话库"]
  CLOUD["各平台官方接口"]

  MAC --> WEB
  WIN --> WEB
  WEB -->|JSON API| SRV
  SRV --> STORE
  SRV --> SCHED
  SRV --> PLAT
  SRV --> SESS
  PLAT --> CLOUD
  PLAT -->|只读读取| LOCAL
  SESS --> LOCAL
```

**设计要点**

- **纯标准库后端**：`wooldash/` 不依赖任何第三方运行时包，安装包轻量、在受限环境也能运行。
- **凭据分层**：TRAE 托管账号存 `my_accounts`；WorkBuddy / MiniMax / 小浣熊的导入与续期副本存 `imported_accounts`，按 `(platform, dedupe_key)` 去重。
- **跨平台工具层**：`ospaths.py` 统一数据目录与跨平台 SQLite 只读 URI；`winapi.py` 封装 Windows DPAPI 与 PowerShell 对话框（UTF-8 临时文件传递结果）。
- **双端外壳同一协议**：macOS / Windows 壳只负责窗口与拉起后端，所有业务逻辑与界面复用同一份 `web/` + `wooldash/`。

### 目录结构

```text
TokenDeck/
├── wool                     命令行入口
├── app/                     桌面壳与打包脚本
│   ├── main.swift           macOS 原生壳（Swift + WKWebView）
│   ├── windows_app.py       Windows 桌面壳（pywebview + 浏览器兜底）
│   ├── build.sh · build_macos_release.sh · build_windows.ps1
│   └── TokenDeck.spec · TokenDeckBackend.spec · windows_installer.iss · backend_entry.py
├── assets/icons/            应用图标（icns / ico / iconset / 各尺寸 PNG）
├── web/                     看板前端（原生 JS，无构建步骤）
│   ├── index.html · app.js · app.css
│   └── xhx_claim.html       商汤小浣熊本机每日积分验证领取页
├── wooldash/                本地后端
│   ├── server.py            本地 HTTP 服务（仅 127.0.0.1）
│   ├── store.py · report.py · accounts.py · logs.py · cli.py · version.py · updater.py
│   ├── scheduler.py · platform_refresh.py
│   ├── trae.py · wb.py · wb_desktop_crypto.py · oauth_login.py · mm.py · mm_oauth.py
│   ├── local_crypto.py · xiaohuanxiong.py · doubao.py
│   ├── transfer.py · convert.py · cockpit.py · apps.py
│   ├── sessions.py · wb_session_sync.py · backup_retention.py
│   └── ospaths.py · sslctx.py · winapi.py · aesgcm.py
├── scripts/compat_smoke.py  跨平台兼容性冒烟测试（36 项）
├── tests/                   全量自动化测试（unittest，零依赖，多系统 CI）
│   ├── test_platforms.py    5 平台家族 / 8 平台端功能解析与签到、额度
│   ├── test_doubao.py       豆包 Cookie 解密、签到、额度、导入导出与集成
│   ├── test_compat_paths.py · test_compat_winapi.py  跨系统路径 / URI / DPAPI / PowerShell
│   ├── test_server_security.py · test_api_integration.py  本地服务安全与 8 端导入导出
│   ├── test_registry_store.py · test_current_account.py  存储、总览与「当前使用」识别
│   ├── test_sessions_infra.py · test_windows_shell.py    会话重绑、备份、调度、自动更新与 Windows 壳
│   └── test_sslctx.py       跨平台 HTTPS 信任库回退（打包版 CA 路径失效修复）
├── docs/                    对接文档与测试报告
├── data/                    本地数据目录（gitignore；含凭据的 wool.db 权限 0600）
└── .github/workflows/       release.yml（构建发布）· test.yml（多系统测试矩阵）
```

## 🔐 安全与隐私

- **本地回环**：后端只监听 `127.0.0.1`，不暴露到局域网 / 公网。
- **请求来源防护**：所有 GET / POST / DELETE 统一校验 `Host`（必须为本机回环且端口匹配）、`Origin` / `Referer` 同源、`Sec-Fetch-Site`；POST 仅接受 `application/json`，并返回 `X-Content-Type-Options: nosniff`，防止恶意网页通过 CSRF 或 DNS rebinding 访问本机服务。
- **会话令牌**：每次启动后端都会生成随机进程级令牌；打开看板（`/`、`/xhx-claim`）时通过 `HttpOnly; SameSite=Strict` Cookie 下发，前端请求自动携带，其它本地脚本直接调用 `/api/*` 需携带 `X-Token`（`/api/ping` 探活豁免）。令牌不落盘，进程重启后旧 Cookie 自动失效。
- **HTTPS 信任库**：所有平台与自动更新请求统一通过 `wooldash/sslctx.py` 创建校验上下文；当打包后的默认 CA 路径失效（信任库为空）时，自动回退到 `SSL_CERT_FILE`、内置 `cacert.pem`（若存在）、macOS `/etc/ssl/cert.pem` 与系统钥匙串（`System.keychain`，兼容企业/代理根证书）、Linux 系统 CA 包或 Windows 系统证书库，始终校验证书与主机名，不回退到不安全的免校验模式。
- **凭据保护**：access / refresh token、设备私钥、DPoP 密钥仅保存在本机 `wool.db`（macOS 下权限 0600）；除用户主动导出账号外，前端接口不返回 token 明文；导出时「隐藏登录凭据」同时作用于复制与保存文件。
- **只读与可回滚**：客户端登录态与 Cockpit 数据均只读读取；续期后的凭据只写回本工具自己的数据库；会话重绑 / 删除 / 切号同步仅在用户主动操作时修改对应客户端会话数据，操作前自动备份，SQLite 使用在线 Backup API 生成 WAL 一致快照并校验完整性。
- **静态资源**：内置静态文件服务做路径前缀与目录穿越校验。

## 📚 文档

| 文档 | 内容 |
|---|---|
| [docs/平台对接与签到方法汇总.md](docs/平台对接与签到方法汇总.md) | 各平台账号来源、鉴权与续期、签到 / 领取逻辑、额度解析、会员判定、接口映射、跨平台约定与完整变更记录 |
| [docs/MiniMax系列功能清单与实现说明.md](docs/MiniMax系列功能清单与实现说明.md) | MiniMax Code 账号、token 续期与回写、签到、额度、切号、多实例、前端与 Cockpit 对齐说明 |
| [docs/商汤小浣熊功能清单与实现说明.md](docs/商汤小浣熊功能清单与实现说明.md) | 商汤小浣熊账号来源（网页授权 / 桌面端 / 浏览器 Cookie）、续期、积分额度与时效、每日积分验证领取页、自动签到与前端口径说明 |
| [docs/豆包功能清单与实现说明.md](docs/豆包功能清单与实现说明.md) | 豆包（Doubao 电脑版）Cookie 登录态只读与解密、身份与当前账号识别、每日签到、体验额度与到期明细、导入导出、自动签到与边界说明 |
| [docs/TokenDeck-三平台全量功能测试报告-20261225.md](docs/TokenDeck-三平台全量功能测试报告-20261225.md) | v0.3.0 时点 TRAE / WorkBuddy 四端 / MiniMax Code 全量功能复测快照（82 项检查点） |
| [assets/icons/README.md](assets/icons/README.md) | 应用图标源文件、icns / ico 与导出尺寸说明 |
| [docs/TokenDeck-五平台全量测试与多系统兼容报告-20261230.md](docs/TokenDeck-五平台全量测试与多系统兼容报告-20261230.md) | v0.4.4 历史测试快照（含当时的多系统兼容验证与 CI 说明） |

## 🧭 已知边界

- **自动签到**覆盖 5 个平台家族（TRAE 国内版、WorkBuddy 四端、MiniMax Code、商汤小浣熊、豆包）；商汤小浣熊每日积分受官方验证码保护，自动任务只如实提示手动领取，并在检测到可领取时自动打开本机验证领取页（每账号每天至多一次，可在签到设置中关闭）；周 / 月类目只做提醒、手动标记或跳转。
- **每日已领判定**：本工具签到成功记录或 Cockpit 只读历史（`success` / `already_checked`）；周 / 月类目仅支持手动勾选。
- **豆包**：登录态来自本机豆包电脑版 Cookie（只读，不改写官方客户端文件），暂不支持自动刷新 token，失效后需重新登录客户端再导入；每日签到依赖官方活动 `pc_incentive_task_mvp_v3`。领取接口返回 `710010702`（系统错误）表示豆包拒绝了缺少官方客户端安全校验的直连请求，TokenDeck 将当日状态记为「需手动签到」且不再自动重试，请到豆包电脑版活动页手动签到；企业/工作账号可能没有每日签到任务；自动签到默认关闭，可在平台签到设置中开启；不提供切号、多实例与会话同步；不会通过浏览器自动化伪造签到请求。
- **商汤小浣熊**：不伪造验证码、不代答；积分账单上游只保留近 3 个月，更早奖励积分按注册日估算并标注「预计到期」；仅接入积分查询与每日领取，不调用模型对话接口。
- **WorkBuddy Code 国际版**会话支持浏览与删除，暂不支持更换工作区目录；重绑前会检测并拒绝在客户端运行时执行（请先退出客户端）。
- **WorkBuddy 与 WorkBuddy Code 国内版互转**通过本工具凭据覆盖层实现，不改写客户端或 Cockpit 文件，互转账号跟随来源平台最新凭据。
- **数据保留**：删除 `data/wool.db` 会同时丢失本工具保存的凭据与签到历史；仅清空缓存可重新运行 `./wool sync` 重建。
- **运行日志**：日志弹窗「运行日志」读取 `app-backend.log` 末尾内容（macOS 与 Windows 壳均追加写入）。
- **自动更新**：桌面版从 0.4.6 起默认在启动后检查更新，运行期间每小时复查。0.4.5 及更早版本没有自动安装能力，必须手动安装 0.4.6 或更高版本一次，之后才能自动下载、静默安装并重新打开应用。macOS 会替换原应用，Windows 安装版会静默运行 Inno Setup，便携版会替换原目录下的运行文件。更新保留本地账号数据。安装目录不可写时需先移到可写目录，Windows 全用户安装仍可能出现系统权限提示。源码模式可在设置中查看发布页。更新及安装日志保存在数据目录 `updates/`。
- **签名**：macOS 安装包未做 Apple Developer ID 签名 / 公证；Windows 安装包未做代码签名。
- **Windows 验证状态**：已在 Windows 11（ARM64，Parallels 虚拟机，普通用户会话）实机验证（2027-01-01，豆包接入后）：全量单测 **567 项（561 通过 + 6 项平台专属跳过）**、`compat_smoke.py` **42/42**；实机验证 Windows DPAPI + AES-GCM 豆包 Cookie 解密、豆包本地 HTTP 端到端用例 **22/22**；PyInstaller 打包 `TokenDeck.exe --selftest` 全绿（frozen / WebView2 / edgechromium / `/api/ping`、`/`、`/app.js`、`/app.css`、`/api/overview` 均 200）；Inno Setup 6.7.4 生成 `TokenDeck-0.5.0-Windows-Setup.exe` 并静默安装成功，安装版 WebView2 窗口在桌面会话启动并拉起 WebView2 进程，后端 `/api/ping`、`/`、`/api/overview`（含 `doubao` 平台家族）、`/api/checkin/config?platform=doubao`、`/api/import/cockpit?platform=doubao&source=local` 响应正常；`--selftest` 默认使用一次性临时数据目录，不触碰用户真实数据。同时修复了 `windows_app.free_port` 在临时端口靠近 65535 时可能传入越界端口抛出 `OverflowError` 的边界问题（端口范围钳制，新增回归用例）。使用前仍可运行 `python scripts/compat_smoke.py` 与 `TokenDeck.exe --selftest`。

## 🙏 参考与致谢

本项目在以下方面参考并借鉴了开源项目 **[Cockpit Tools](https://github.com/jlcodes99/cockpit-tools)** 的设计思路与公开源码：

- **平台模型与账号管理**：WorkBuddy / WorkBuddy Code / TRAE 等平台账号结构、额度明细展示与多平台交互。
- **会员 / 套餐识别规则**
  - WorkBuddy / CodeBuddy：参考 `codebuddyPackages.json` 与 `codebuddy_plan.rs`，按官方 `PackageCode`（`proMon / proYear / proMonPlus / youth / advanced / flagship`、`gift`、`buddyOneVip`、`enterprise` 等）及资源状态判断套餐；
  - TRAE：参考 `getTraePlanBadge / getUsageStatusFromPackList`，按权益包 `product_type` 优先级（CNExpress > Ultra > Pro+ > Pro > Trial > Lite > Free）选择套餐，并回退 `user_pay_identity_str`；
  - MiniMax Code：参考 `fetch_usage_snapshot / getMinimaxCodePlanBadge`，通过 `get_user_extra_info` + `get_membership_info` 读取真实订阅档位。
- **会话同步与备份**：WorkBuddy / WorkBuddy Code 切号后的本地会话迁移、数据库归属同步、备份保留策略与安全删除流程。
- **签到与额度接口**：WorkBuddy 每日签到、MiniMax Code 签到状态与额度明细等接口调用方式的调研参考。

Cockpit Tools 是独立的第三方工具，本项目与其无隶属或官方关联。

## 📄 License

[MIT](LICENSE) © 2026 Jumerry
