#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端实时日志命令行（与 Web 管理面板同源）。

真相源：`state/logs/traffic.jsonl`（traffic_logger）。nc_server 的 CLI 输出、
CS/SC 流量、Dispatcher 每一步请求分派与应答构造、Python 未捕获异常、
Web 面板事件都写在这里，所以命令行与面板看到的是同一条流。

常用（统一入口，别看散落命令）：
  python nc.py log tail                     # 最近 80 条（默认）
  python nc.py log follow                   # 实时跟随（默认先显示最近 80 条）
  python nc.py log follow --level error     # 只看报错
  python nc.py log tail --limit 300 --cmd 30047   # 只看换肤链路
  python nc.py log stats                    # 级别统计 + 最近异常
  python nc.py log path                     # 日志文件绝对路径
  python nc.py log follow --json            # 原始 JSON Lines（便于管道处理）

⚠️ 只读，不改动任何存档 / 协议状态；清空请用面板「清空日志」按钮。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import json
import os
import sys
import time

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
sys.path.insert(0, HERE)
import traffic_logger as tlog  # noqa: E402

LEVEL_ORDER = {"debug": 0, "info": 1, "traffic": 2, "warn": 3, "error": 4}


def fmt(rec, as_json=False):
    if as_json:
        return json.dumps(rec, ensure_ascii=False, default=str)
    t = datetime.datetime.fromtimestamp(
        float(rec.get("t", 0))).strftime("%H:%M:%S")
    lv = (rec.get("level") or "info").upper().ljust(7)
    src = (rec.get("source") or "-").ljust(7)
    msg = rec.get("msg", "")
    f = rec.get("fields") or {}
    if f:
        parts = []
        for k, v in f.items():
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False, default=str)
            v = str(v).replace("\n", " ")
            if len(v) > 140:
                v = v[:140] + "…"
            parts.append("%s=%s" % (k, v))
        msg += "  | " + "  ".join(parts)
    return "%s %s %s %s" % (t, lv, src, msg)


def wanted(rec, args):
    if args.level and rec.get("level") != args.level:
        return False
    if args.source and rec.get("source") != args.source:
        return False
    if args.q and args.q.lower() not in (
            fmt(rec).lower() + json.dumps(rec.get("fields") or {},
                                         ensure_ascii=False, default=str).lower()):
        return False
    f = rec.get("fields") or {}
    if args.cmd is not None:
        hit = any(str(f.get(k)) == str(args.cmd)
                  for k in ("cmd", "cs", "sc"))
        if not hit and str(rec.get("msg", "")).find(str(args.cmd)) < 0:
            return False
    return True


def show_stats(args):
    s = tlog.stats(limit=args.limit)
    print("日志文件: %s" % s["path"])
    print("近 %d 条: %s" % (s["total"], "  ".join(
        "%s=%d" % kv for kv in sorted(s["levels"].items()))))
    print("来源: %s" % "  ".join("%s=%d" % kv
                              for kv in sorted(s["sources"].items())))
    bad = s["recent_errors"]
    print("最近 %d 条异常/警告:" % len(bad))
    for r in bad[:10]:
        print("  " + fmt(r))
    return 0


def main():
    ap = argparse.ArgumentParser(description="服务端实时日志（CLI）")
    ap.add_argument("--follow", "-f", action="store_true", help="持续跟随新日志")
    ap.add_argument("--limit", type=int, default=80, help="首屏/统计条数")
    ap.add_argument("--level", choices=sorted(LEVEL_ORDER), help="按级别过滤")
    ap.add_argument("--source", choices=("tcp", "web", "system"),
                    help="按来源过滤")
    ap.add_argument("--q", default="", help="全文关键词")
    ap.add_argument("--cmd", help="按命令号过滤（fields.cmd/cs/sc）")
    ap.add_argument("--stats", action="store_true", help="只打印统计与最近异常")
    ap.add_argument("--path", action="store_true", help="只打印日志文件绝对路径")
    ap.add_argument("--json", action="store_true", help="输出原始 JSON Lines")
    ap.add_argument("--interval", type=float, default=0.4,
                    help="跟随轮询间隔秒（默认 0.4）")
    args = ap.parse_args()

    if args.path:
        print(tlog.log_path())
        return 0
    if args.stats:
        return show_stats(args)

    path = tlog.log_path()
    print("[log_tail] %s" % path, flush=True)
    recs = tlog.read_logs(limit=args.limit, tail=True)
    since = 0.0
    for r in recs:
        since = max(since, float(r.get("t", 0)))
        if wanted(r, args):
            print(fmt(r, args.json), flush=True)
    if not args.follow:
        return 0
    print("[log_tail] -- 实时跟随中（Ctrl+C 退出）--", flush=True)
    last_size = os.path.getsize(path) if os.path.exists(path) else 0
    try:
        while True:
            time.sleep(max(0.1, args.interval))
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if size < last_size:            # 日志被清空 / 滚动 → 重新从头消费
                since = 0.0
            last_size = size
            for r in tlog.read_new(since=since, level=args.level,
                                   source=args.source, keyword=args.q or None,
                                   limit=500):
                since = max(since, float(r.get("t", 0)))
                if wanted(r, args):
                    print(fmt(r, args.json), flush=True)
    except KeyboardInterrupt:
        print("\n[log_tail] 已停止", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
