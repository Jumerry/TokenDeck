"""wool 命令行入口。

用法：
  wool sync [--quota] [--refresh]   刷新账号列表 / 额度
  wool digest                       账号与签到文字摘要
  wool quota                        账号额度水位
  wool serve [--port 8765]          起本地看板
  wool doctor                       自检环境
"""
from __future__ import annotations

import argparse
import sys

from . import cockpit, report, server, store


def cmd_sync(args):
    conn = store.connect()
    info = report.sync(conn, with_quota=(args.quota or args.refresh), refresh_quota=args.refresh)
    conn.close()
    if "accounts" in info:
        print(f"账号已同步：{info.get('accounts', 0)} 个")
    for wmsg in info.get("warnings", []):
        print("  ! " + wmsg, file=sys.stderr)
    return 0 if info.get("ok") else 1


def cmd_digest(args):
    conn = store.connect()
    print(report.digest(conn))
    conn.close()
    return 0


def cmd_quota(args):
    conn = store.connect()
    ov = report.build_overview(conn)
    conn.close()
    for p in ov["accounts"]:
        print(f"\n{p['label']}（{p['count']} 个）")
        for a in p["accounts"]:
            rem = a["remaining"]
            print(f"  · {a['name']:<14} 剩余 {rem if rem is not None else '—'}  到期 {a['next_expiry'] or '—'}")
    return 0


def cmd_serve(args):
    server.serve(args.port)
    return 0


def cmd_doctor(args):
    h = cockpit.health()
    print(f"cockpit-cli：{h['cli'] or '未找到'}")
    print(f"可见平台：{h['platforms']} 个")
    print(f"签到数据库：{'可读' if h['checkin_db'] else '不可读'}")
    conn = store.connect()
    accounts = store.load_accounts(conn)
    managed = conn.execute("SELECT count(*) FROM my_accounts").fetchone()[0]
    conn.close()
    total = sum(len(v) for v in accounts.values()) + int(managed or 0)
    print(f"账号缓存：{total} 个（{len(accounts)} 个平台 + 托管账号 {managed} 个）")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wool", description="TokenDeck 本地工具")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("sync", help="刷新账号列表与额度")
    p.add_argument("--quota", action="store_true", help="顺带读取配额")
    p.add_argument("--refresh", action="store_true", help="强制实时刷新配额（较慢）")
    p.set_defaults(fn=cmd_sync)

    sub.add_parser("digest", help="账号与签到文字摘要").set_defaults(fn=cmd_digest)
    sub.add_parser("quota", help="账号额度水位").set_defaults(fn=cmd_quota)

    p = sub.add_parser("serve", help="本地看板")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(fn=cmd_serve)

    sub.add_parser("doctor", help="自检").set_defaults(fn=cmd_doctor)

    args = ap.parse_args(argv)
    if not getattr(args, "fn", None):
        ap.print_help()
        return 2
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
