#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号状态覆盖矩阵 —— 把「变动有没有记账」和「重登能不能看见」并排列出来。

为什么要有（2026-11-15 覆盖面审计）：
  P0/P1 的 state_journal 让所有写盘留痕，但**记账 ≠ 登录回放**。此前两者
  混在一起，导致「落盘了」被误当成「进度保住了」。本工具直接读磁盘事实：
    · 账本列：该域在 write/ledger.jsonl 里有多少条记录（真实发生过几次变动）
    · 重登列：查 server/replay_registry.py 的静态登记（有回灌函数 / 无形状）
  未登记的域标 ⚠️，逼迫新增落盘域显式表态。

用法：
  python nc.py state coverage                 # 当前激活账号
  python nc.py state coverage --account all  # 逐个账号分别输出
  python nc.py state coverage --json         # 结构化输出，便于脚本消费
  python nc.py state coverage --write-dir X  # 指定目录（自检/排障用）
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import glob
import json
import os

SERVER = nc_bootstrap.SERVER
_sys.path.insert(0, SERVER)
import replay_registry as reg  # noqa: E402

SAVES = os.path.join(SERVER, "state", "saves")


def _load_json(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def active_account():
    d = _load_json(os.path.join(SAVES, "profiles.json"), {}) or {}
    return d.get("active") or "default"


def journal_counts(write_dir):
    """统计每个 domain 在账本里的记录条数（含资源三类与 state_change）。"""
    p = os.path.join(write_dir, "ledger.jsonl")
    out = {}
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                d = rec.get("domain")
                if d:
                    out[str(d)] = out.get(str(d), 0) + 1
    except OSError:
        pass
    return out


def build_rows(write_dir):
    """纯函数：给定 write/ 目录，返回逐域覆盖行（自检直接调它）。"""
    counts = journal_counts(write_dir)
    rows = []
    for p in sorted(glob.glob(os.path.join(write_dir, "*.json"))):
        domain = os.path.splitext(os.path.basename(p))[0]
        c = reg.coverage(domain)
        rows.append({
            "domain": domain,
            "journal": int(counts.get(domain, 0)),
            "registered": c is not None,
            "replay": bool(c and c["replay"]),
            "sc": list(c["sc"]) if c else [],
            "via": (c.get("via") or "") if c else "",
            "note": (c.get("note") or "") if c else "未登记：请补进 replay_registry",
            # 2026-11-23 三列：该不该进底座 / 唯一写入口 / 有没有 domain 账本
            "kind": (c.get("kind") or "?") if c else "?",
            "writer": (c.get("writer") or "") if c else "",
            "bytes": os.path.getsize(p),
        })
    return rows


def summarize(rows):
    n = len(rows)
    return {
        "domains": n,
        "journaled": sum(1 for r in rows if r["journal"] > 0),
        "replayable": sum(1 for r in rows if r["replay"]),
        "no_replay": sum(1 for r in rows if r["registered"] and not r["replay"]),
        "unregistered": sum(1 for r in rows if not r["registered"]),
    }


def _print_table(acc, rows):
    s = summarize(rows)
    print("[state] 账号 %s · 磁盘 %d 域 · 记账有记录 %d · 重登可回灌 %d / 不回灌 %d · 未登记 %d"
          % (acc, s["domains"], s["journaled"], s["replayable"],
             s["no_replay"], s["unregistered"]))
    if not rows:
        print("  （该账号 write/ 下还没有状态文件）")
        return 0
    n_state = sum(1 for r in rows if r["kind"] == "state")
    n_pend = sum(1 for r in rows if r["kind"] == "state_pending")
    print("  底座：已接入 %d 个域 · 待迁 %d 个域" % (n_state, n_pend))
    print("  %-24s %-13s %6s  %-5s  %-16s %s"
          % ("域", "类型", "账本", "重登", "SC", "说明"))
    for r in rows:
        mark = "✅" if r["replay"] else ("❌" if r["registered"] else "⚠️")
        sc = ",".join(str(x) for x in r["sc"]) or "-"
        print("  %-24s %-13s %6d  %-5s  %-16s %s"
              % (r["domain"], r["kind"], r["journal"], mark, sc, r["note"][:60]))
    miss = [r["domain"] for r in rows if not r["registered"]]
    if miss:
        print("  ⚠️ 未登记域：%s —— 请补进 server/replay_registry.py"
              % ", ".join(miss))
    print("  说明：「账本」只表示变动留了痕，**不代表重登保持**；"
          "❌ 域多数没有可依据的 SC 形状，硬塞 diff 会 can't apply diff。")
    print("  口径：账本列按 domain 统计；P0/P1 之前的历史记录无 domain 字段，不回溯。")
    return 0


def main():
    ap = argparse.ArgumentParser(prog="state coverage", add_help=True)
    ap.add_argument("--account", default=None,
                    help="账号 id；all = 全部账号；缺省 = 当前激活账号")
    ap.add_argument("--write-dir", default=None,
                    help="直接指定 write/ 目录（自检/排障用，跳过账号解析）")
    ap.add_argument("--json", action="store_true", help="结构化 JSON 输出")
    a = ap.parse_args()

    if a.write_dir:
        targets = [(a.write_dir, a.write_dir)]
    elif a.account == "all":
        targets = [(d, os.path.join(SAVES, d, "write")) for d in sorted(os.listdir(SAVES))
                   if os.path.isdir(os.path.join(SAVES, d))
                   and not d.startswith((".", "_")) and "__snap_" not in d]
    else:
        acc = a.account or active_account()
        targets = [(acc, os.path.join(SAVES, acc, "write"))]

    if a.json:
        out = [{"account": acc, "summary": summarize(build_rows(wd)),
                "rows": build_rows(wd)} for acc, wd in targets]
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    rc = 0
    for acc, wd in targets:
        rc |= _print_table(acc, build_rows(wd))
    return rc


if __name__ == "__main__":
    _sys.exit(main())
