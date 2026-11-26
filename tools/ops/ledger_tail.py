#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本查看器 —— 直接回答「这个号的钱和东西是怎么变的」。

读两份账本并合并按时间排序：
  state/saves/<account>/write/ledger.jsonl   资源变更（item/货币/密钥）
                                              + 状态变动 state_change（P0 统一状态总线）
  state/saves/ledger.jsonl                   账号操作（create/activate/export/import/snapshot/delete）

用法：
  python nc.py ledger tail                # 当前账号最近 30 条
  python nc.py ledger tail --n 100
  python nc.py ledger tail --kind resource_item --cmd 30254
  python nc.py ledger tail --account all  # 所有账号
  python nc.py ledger tail --json         # 原样 JSONL，便于喂给脚本
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import json
import os
import time

STATE = os.path.join(nc_bootstrap.SERVER, "state")
SAVES = os.path.join(STATE, "saves")
KIND_LABEL = {
    "resource_item": "道具",
    "resource_currency": "货币",
    "stm": "密钥",
    "state_change": "状态",
}


def _load_json(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _active_account():
    reg = _load_json(os.path.join(SAVES, "profiles.json"), {}) or {}
    return reg.get("active") or "default"


def _accounts():
    try:
        return [d for d in os.listdir(SAVES)
                if os.path.isdir(os.path.join(SAVES, d)) and not d.startswith(".")
                and not d.startswith("_") and "__snap_" not in d]
    except OSError:
        return []


def _read_rows(path, limit):
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in lines[-max(limit * 4, 200):]:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        rec["_src"] = path
        out.append(rec)
    return out


def _fmt_ts(ts):
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(int(ts)))
    except Exception:
        return str(ts)


def _brief(v):
    """状态值在终端里只显示一小截；完整值留在 JSONL 里（--json 可取全量）。"""
    if v is None:
        return "-"
    s = json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= 48 else s[:45] + "..."


def _fmt(rec):
    ts = _fmt_ts(rec.get("ts"))
    kind = rec.get("kind", "?")
    who = ""
    if rec.get("cmd"):
        who = "[%s %s] " % (rec["cmd"], rec.get("name") or "")
    if kind == "account":
        return "%s  %s存档 %s  %s  %s" % (
            ts, who, rec.get("action", "?"), rec.get("account", "?"),
            rec.get("name") or rec.get("target") or "")
    if kind == "resource_item":
        delta = rec.get("delta", 0)
        sign = "+" if delta >= 0 else ""
        req = rec.get("req")
        note = ""
        if req is not None and req != delta:
            note = "  ⚠请求%+d被夹到%+d" % (int(req), int(delta))
        return "%s  %s道具 %-6s  %s → %s (%s%s)  reason=%s%s" % (
            ts, who, rec.get("item"), rec.get("before"), rec.get("after"),
            sign, delta, rec.get("reason", "-"), note)
    if kind == "resource_currency":
        delta = rec.get("delta", 0)
        sign = "+" if delta >= 0 else ""
        return "%s  %s货币 %-6s  %s → %s (%s%s)  reason=%s" % (
            ts, who, rec.get("currency"), rec.get("before"), rec.get("after"),
            sign, delta, rec.get("reason", "-"))
    if kind == "stm":
        return "%s  %s密钥        %s → %s (%+d)  reason=%s" % (
            ts, who, rec.get("before"), rec.get("after"),
            int(rec.get("delta", 0)), rec.get("reason", "-"))
    if kind == "state_change":
        ch = rec.get("changes") or []
        parts = []
        for c in ch[:3]:
            parts.append("%s %s %s→%s" % (
                c.get("key") or "(整体)", c.get("op", "?"),
                _brief(c.get("before")), _brief(c.get("after"))))
        more = "  +%d 项" % (len(ch) - 3) if len(ch) > 3 else ""
        if rec.get("truncated"):
            more += "  [截断 %d]" % int(rec.get("n_total") or 0)
        dom = str(rec.get("domain", "?"))
        if rec.get("scope"):
            dom += "/" + str(rec["scope"])
        return "%s  %s状态 %-24s %s%s  reason=%s" % (
            ts, who, dom, "; ".join(parts), more, rec.get("reason", "-"))
    return "%s  %s%s" % (ts, who, json.dumps(rec, ensure_ascii=False))


def health_main(argv):
    """P3：账本健康视图 —— 接线状态 / 失败告警 / 各账号账本可读性 / 补推语义。

    ``failure_stats()`` 是**进程内**计数，CLI 是新进程所以恒为 0；这里如实标注，
    服务进程内的真实失败要配合日志 ``[LEDGER-ALERT]`` 前缀查。
    """
    import ast
    _sys.path.insert(0, nc_bootstrap.SERVER)
    import ledger  # noqa: E402
    ap = argparse.ArgumentParser(prog="ledger health", add_help=True)
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args(argv)

    active = _active_account()
    accounts = [active] + [x for x in _accounts() if x != active]
    books = []
    for acc in accounts:
        p = os.path.join(SAVES, acc, "write", "ledger.jsonl")
        try:
            size = os.path.getsize(p)
            with open(p, encoding="utf-8") as f:
                rows = sum(1 for line in f if line.strip())
            mtime = int(os.path.getmtime(p))
        except OSError:
            size = rows = mtime = None
        books.append({"account": acc, "exists": size is not None,
                      "bytes": size, "rows": rows, "mtime": mtime,
                      "dir_writable": os.access(os.path.dirname(p), os.W_OK)})

    # 用 AST 判 _post_push 是否真的改成「真实余额」，避免注释里的字符串骗过判定
    p3_real = False
    try:
        with open(os.path.join(nc_bootstrap.SERVER, "nc_dispatch.py"),
                  encoding="utf-8") as f:
            tree = ast.parse(f.read())
        node = next((n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef) and n.name == "_post_push"), None)
        if node is not None:
            calls = [c for c in ast.walk(node) if isinstance(c, ast.Call)]
            p3_real = any(isinstance(c.func, ast.Attribute)
                          and c.func.attr == "res_diff_payload" for c in calls)
    except Exception:
        p3_real = False
    cfg = _load_json(os.path.join(nc_bootstrap.SERVER, "config.json"), {}) or {}
    st = ledger.failure_stats()
    data = {
        "summary": {
            "transaction_wired": ledger.TRANSACTION_WIRED,
            "strict_mode": st["strict"],
            "post_push_targets": len(cfg.get("post_push") or {}),
            "post_push_real_balance": p3_real,
            "accounts": len(accounts),
            "ledger_failures_this_process": st["count"],
        },
        "failure_stats_note": "进程内计数，CLI 新进程恒为 0；服务进程失败见日志 [LEDGER-ALERT]",
        "ledgers": books,
    }
    if a.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    s = data["summary"]
    print("[ledger health] 事务接线=%s | 严格模式=%s | post_push %d 键（真实余额=%s）"
          % (s["transaction_wired"], s["strict_mode"],
             s["post_push_targets"], s["post_push_real_balance"]))
    print("  进程内账本失败 %d 次（CLI 新进程恒 0，真实失败查日志 [LEDGER-ALERT]）"
          % s["ledger_failures_this_process"])
    for b in books:
        print("  %-14s exists=%-5s rows=%-6s bytes=%-9s dir_writable=%s"
              % (b["account"], b["exists"], b["rows"], b["bytes"],
                 b["dir_writable"]))
    return 0


def main():
    # nc.py 分发把 action 名作为首参透传（见 progress_cli 的同款处理）
    if len(_sys.argv) > 1 and _sys.argv[1] == "health":
        return health_main(_sys.argv[2:])
    ap = argparse.ArgumentParser(prog="ledger tail", add_help=True)
    ap.add_argument("--account", default=None,
                    help="账号 id；all = 所有账号；缺省 = 当前激活账号")
    ap.add_argument("--kind", default=None,
                    help="只显示某类：resource_item/resource_currency/stm/state_change/account")
    ap.add_argument("--cmd", type=int, default=None, help="只显示某个 CS 命令号触发的记录")
    ap.add_argument("--n", type=int, default=30, help="显示最后 N 条（默认 30）")
    ap.add_argument("--json", action="store_true", help="原样输出 JSONL")
    a = ap.parse_args()

    active = _active_account()
    if a.account in (None, ""):
        accounts = [active]
    elif a.account == "all":
        accounts = _accounts()
    else:
        accounts = [a.account]

    paths = []
    for acc in accounts:
        p = os.path.join(SAVES, acc, "write", "ledger.jsonl")
        paths.append((acc, p))
    paths.append((None, os.path.join(SAVES, "ledger.jsonl")))   # 账号级账本

    rows = []
    for acc, p in paths:
        for rec in _read_rows(p, a.n):
            rec.setdefault("_account", acc)
            rows.append(rec)

    if a.kind:
        rows = [r for r in rows if r.get("kind") == a.kind]
    if a.cmd is not None:
        rows = [r for r in rows if r.get("cmd") == a.cmd]
    rows.sort(key=lambda r: int(r.get("ts") or 0))
    rows = rows[-a.n:]

    if a.json:
        for r in rows:
            r.pop("_src", None)
            print(json.dumps(r, ensure_ascii=False))
        return 0

    if not rows:
        print("[ledger] 没有记录（账号 %s）。账本从本次升级后开始记，历史变更无法回溯。"
              % (",".join(str(x) for x in accounts) or "-"))
        return 0

    print("[ledger] 账号 %s · 共 %d 条（最新在下）"
          % (",".join(str(x) for x in accounts) or "-", len(rows)))
    for r in rows:
        line = _fmt(r)
        if r.get("_account") and len(accounts) > 1:
            line = "[%s] %s" % (r["_account"], line)
        print(line)
    return 0


if __name__ == "__main__":
    _sys.exit(main())
