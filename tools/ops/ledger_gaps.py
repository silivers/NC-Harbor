#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本缺口审计 —— 回答「哪些请求改了状态却没留下可追溯记录」。

为什么要单独一份：
  `ledger.jsonl` 是**结果账**（这东西从 0 变成 600），回答「这 88898 石英哪来的」。
  但「哪次操作改了状态却完全没记账」是**审计问题**，混进结果账会污染查询。
  所以缺口走旁路文件 `write/ledger_gaps.jsonl`，由 `ledger.record_gap()` 在
  请求级事务正常提交时落一条（口径见 ledger.unledgered_scope 的 docstring）。

判据为什么可靠：
  `note_file()` 只在真正写状态文件前被调用，`note_ledger()` 只在账本追加前被调用。
  「有 files、无 ledger_pos」= 状态确实变了，但账本零写入。

用法：
  python nc.py ledger gaps                 # 当前账号汇总（按 CS/label 计数）
  python nc.py ledger gaps --account all
  python nc.py ledger gaps --n 40 --verbose
  python nc.py ledger gaps --json
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import collections
import json
import os

STATE = os.path.join(nc_bootstrap.SERVER, "state")
SAVES = os.path.join(STATE, "saves")
GAP_NAME = "ledger_gaps.jsonl"

# 豁免清单的**单一真源**在 server/ledger.py（record_gap 落盘时也用它）。
# 这里只做展示：历史行里已存在的豁免项照实标出来，新流量不会再产生。
_sys.path.insert(0, nc_bootstrap.SERVER)
try:
    from ledger import BENIGN_WRITE_CMDS as BENIGN, gap_cmd as _gap_cmd
except Exception:                                   # 账本模块不可用：不豁免，全算缺口
    BENIGN = {}
    def _gap_cmd(label):
        return None


def _active_account():
    # 与 state_journal.active_account_id() 同一真源；这里以前读的是
    # state/active_account —— 那个文件没有任何代码写（PITFALLS BZ）。
    try:
        _sys.path.insert(0, nc_bootstrap.SERVER)
        from state_journal import active_account_id
        aid = (active_account_id() or "").strip()
        if aid and aid != "default":
            return aid
    except Exception:
        pass
    try:
        cands = [d for d in os.listdir(SAVES)
                 if os.path.isdir(os.path.join(SAVES, d, "write"))]
    except OSError:
        return None
    cands.sort(key=lambda d: os.path.getmtime(os.path.join(SAVES, d, "write")),
               reverse=True)
    return cands[0] if cands else None


def _split_benign(groups):
    """把「本就不该记账」的组拆出来；返回 (真实缺口组, 豁免组)。"""
    real, benign = [], []
    for g in groups:
        (benign if _gap_cmd(g.get("label")) in BENIGN else real).append(g)
    return real, benign


def _accounts(arg):
    if arg and arg != "all":
        return [arg]
    try:
        return sorted(d for d in os.listdir(SAVES)
                      if os.path.isdir(os.path.join(SAVES, d, "write")))
    except OSError:
        return []


def collect(account):
    p = os.path.join(SAVES, account, "write", GAP_NAME)
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return rows
    return rows


def summarize(rows):
    """按 label（cmd_xxx）+ 文件集合聚合，便于定位「哪个 CS 漏记账」。"""
    agg = collections.OrderedDict()
    for r in rows:
        label = str(r.get("label") or "?")
        files = tuple(r.get("files") or [])
        key = (label, files)
        it = agg.setdefault(key, {"label": label, "files": list(files),
                                  "count": 0, "first": r.get("ts"),
                                  "last": r.get("ts")})
        it["count"] += 1
        ts = r.get("ts")
        if ts:
            it["first"] = min(filter(None, [it["first"], ts]))
            it["last"] = max(filter(None, [it["last"], ts]))
    return sorted(agg.values(), key=lambda x: -x["count"])


def main():
    ap = argparse.ArgumentParser(description="账本缺口审计（写盘未记账）")
    ap.add_argument("--account", default=None, help="账号 id 或 all（默认当前账号）")
    ap.add_argument("--n", type=int, default=20, help="最多列多少组（默认 20）")
    ap.add_argument("--verbose", action="store_true", help="额外列出涉及的状态文件")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args()

    accs = _accounts(a.account or _active_account())
    out = {}
    for acc in accs:
        rows = collect(acc)
        if rows:
            out[acc] = summarize(rows)

    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    if not out:
        print("[ledger gaps] 无缺口记录 —— 所有写盘请求都有账本留痕（或尚未跑过新代码）")
        return 0

    total = 0
    total_benign = 0
    for acc, groups in out.items():
        real, benign = _split_benign(groups)
        n = sum(g["count"] for g in real)
        nb = sum(g["count"] for g in benign)
        total += n
        total_benign += nb
        print("[%s] 真实缺口 %d 条 / %d 组（另有 %d 条已豁免）"
              % (acc, n, len(real), nb))
        if real:
            print("  %-22s %5s  %s" % ("请求(label)", "次数", "写过的状态文件"))
            for g in real[:a.n]:
                files = ",".join(g["files"]) if a.verbose else \
                    ",".join(g["files"][:3]) + ("…" if len(g["files"]) > 3 else "")
                print("  %-22s %5d  %s" % (g["label"], g["count"], files))
        for g in benign:
            print("  [豁免] %-15s %5d  %s" % (g["label"], g["count"], "、".join(g["files"])))
        print()
    if total == 0:
        print("真实缺口为 0：所有改状态/资源的请求都有账本留痕。")
    print("口径：这些请求确实改了 write/*.json，但没有写出任何账本记录。")
    print("      UI 布局一类写盘本就不该记账，已在 BENIGN 里点名豁免（新增豁免需写明文件与理由）；")
    print("      资源/进度类必须补 —— 按 label 里的 cmd 号回到 handler，")
    print("      补 ledger.write(..., domain=...)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
