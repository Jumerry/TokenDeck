"""各平台「切换账号到本机客户端」的统一入口。

- WorkBuddy 国内版 / 国际版：``wb_switch``（写入 ``~/.workbuddy/auth/workbuddy-desktop.info`` 等）；
- MiniMax Code：``mm_switch``（重写 ``~/.minimax/auth/<buildEnv>/<region>/mcode-public/auth.json``）；
- WorkBuddy Code 国内版 / 国际版：``codebuddy_switch``（重写 ``state.vscdb`` 中的密钥库条目）；
- TRAE 国内版：``trae_switch``（重写 ``Trae CN/User/globalStorage/storage.json``）。

参考 Cockpit Tools 的显式切号流程：先校验目标凭据，再关闭客户端、备份、写入、复核、
失败回滚并重新拉起客户端。
"""
from __future__ import annotations

from . import codebuddy_switch, mm_switch, trae_switch, wb_switch

SUPPORTED = (tuple(wb_switch.SWITCH_PLATFORMS) + (mm_switch.PLATFORM,)
             + tuple(codebuddy_switch.PLATFORMS) + tuple(trae_switch.PLATFORMS))

UNSUPPORTED_HINTS = {
    "xiaohuanxiong": "商汤小浣熊为浏览器 Cookie 登录态，暂不支持直接切换",
    "doubao": "豆包为桌面端 Cookie 登录态，暂不支持直接切换账号，请打开豆包电脑版手动切换",
}


def switch_account(platform: str, account_id: str, *, app_override: str | None = None,
                   launch: bool = True) -> dict:
    plat = str(platform or "").strip()
    if plat in wb_switch.SWITCH_PLATFORMS:
        return wb_switch.switch_account(plat, account_id, app_override=app_override, launch=launch)
    if plat == mm_switch.PLATFORM:
        return mm_switch.switch_account(account_id, app_override=app_override, launch=launch)
    if plat in codebuddy_switch.PLATFORMS:
        return codebuddy_switch.switch_account(plat, account_id, app_override=app_override, launch=launch)
    if plat in trae_switch.PLATFORMS:
        return trae_switch.switch_account(account_id, app_override=app_override,
                                          launch=launch, platform=plat)
    return {"ok": False, "error": UNSUPPORTED_HINTS.get(plat, "该平台暂不支持直接切换账号")}
