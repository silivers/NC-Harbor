#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统级真伪审计（动态）：逐条 CS 打真实 Dispatcher，判定「真实现 / 半空壳 / 空壳」。

为什么不用 ``feature_audit.py`` 的静态口径
----------------------------------------
静态口径只看「handler 源码里有没有出现这个命令号」，PITFALLS 已记录多种假绿
（docstring 命中、raw docstring 不剥、if 分支永假）。本脚本改成**真的发一次**：

  1. 用临时 write 目录（可选择性复制真机账号资源作为起点），不污染真实存档；
  2. ``Dispatcher.handle(cs, b"")`` 走完整分派链（含 feature / P3 / post_push）；
  3. 记录：回包条数、字节数、SC 顶层字段、字段是否全默认（proto3 无法区分
     "显式 0"与"未设置"，因此对 message 字段用 ``ListFields`` 判 presence）；
  4. 记录：本次请求是否让 write/*.json 的 mtime 变化（写盘副作用）。

等级定义（**只看动态证据**）
--------------------------
  MISSING   没有任何 SC 回包（客户端会卡在等包 / 直接空界面）
  ACK_ONLY  只有 ``ret``（或 0 字节），无任何业务字段 —— 空壳
  READ_ONLY 有业务字段但无写盘 —— 只读应答（可能是真读，也可能是常量回放）
  WRITE     有业务字段且有写盘 —— 真实现（写类）
  ERROR     抛异常（真机表现为断线 / 空包 + 服务端 traceback）

用法：
    py -3.13 tools/ops/system_audit.py                 # 汇总 + 写 json
    py -3.13 tools/ops/system_audit.py --module STORE  # 只看某模块
    py -3.13 tools/ops/system_audit.py --no-seed       # 不复制真机资源
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402,F401

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import traceback

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, nc_bootstrap.SERVER)

from nc_state import PlayerState          # noqa: E402
from nc_handlers import Dispatcher        # noqa: E402
import nc_registry as REG                 # noqa: E402
import feature_handlers                   # noqa: E402,F401  (注册 242 个 feature)
import feature_restore as FR              # noqa: E402

ROOT = nc_bootstrap.ROOT
CMDMAP = os.path.join(nc_bootstrap.SERVER, "data", "cmdmap.json")
SEED_DIR = os.path.join(nc_bootstrap.SERVER, "state", "saves", "ACCOUNT_ID_LOCAL", "write")

# 不能被"空 payload"安全调用的命令：登录/心跳会改连接态，战斗上行需要会话。
SKIP = {
    10001, 10003, 10015,          # 登录三连（会重建连接态）
    5001, 5002, 5003,             # FIGHT 4 位命令（需要房间）
}


def _load_cmds():
    data = json.load(open(CMDMAP, encoding="utf-8"))
    rows = []
    for r in data.get("commands_main") or []:
        if r.get("direction") != "CS":
            continue
        if not r.get("defined"):
            continue
        rows.append((int(r["cmd_id"]), r.get("proto_type") or ""))
    return rows


def _module_of(proto_type):
    t = proto_type or ""
    if t.startswith("CS_"):
        t = t[3:]
    return t.split("_")[0] or "OTHER"


def _presence(msg):
    """返回 (字段名列表, 非默认字段名列表)。message 字段用 ListFields 看 presence。"""
    try:
        allf = [f.name for f in msg.DESCRIPTOR.fields]
        setf = [f.name for f, _ in msg.ListFields()]
        return allf, setf
    except Exception:
        return [], []


def _scan_mtimes(dirpath):
    out = {}
    try:
        for fn in os.listdir(dirpath):
            if fn.endswith(".json"):
                p = os.path.join(dirpath, fn)
                try:
                    out[fn] = os.stat(p).st_mtime_ns
                except OSError:
                    pass
    except OSError:
        pass
    return out


def build_dispatcher(write_dir, seed=True):
    cfg = json.load(open(os.path.join(nc_bootstrap.SERVER, "config.json"), encoding="utf-8"))
    if seed and os.path.isdir(SEED_DIR):
        for fn in os.listdir(SEED_DIR):
            if fn.endswith(".json") and fn != "ledger.jsonl":
                try:
                    shutil.copy2(os.path.join(SEED_DIR, fn), os.path.join(write_dir, fn))
                except OSError:
                    pass
    return Dispatcher(PlayerState(cfg), verbose=False,
                      skin_state_path=os.path.join(write_dir, "skins.json"),
                      write_base=write_dir)


def probe(d, cmd_id):
    """打一条 CS，返回结果 dict。"""
    before = _scan_mtimes(d.writers.dir)
    res = {"cmd": cmd_id, "sc": [], "grade": "MISSING", "ms": 0.0,
           "err": "", "wrote": []}
    t0 = time.time()
    try:
        out, _txt = d.handle(cmd_id, b"")
    except Exception as exc:
        res["grade"] = "ERROR"
        res["err"] = "%s: %s" % (type(exc).__name__, exc)
        res["ms"] = (time.time() - t0) * 1000
        return res
    res["ms"] = (time.time() - t0) * 1000
    after = _scan_mtimes(d.writers.dir)
    res["wrote"] = sorted(k for k, v in after.items() if before.get(k) != v)

    frames = []
    for item in (out or []):
        try:
            sc, raw = item[0], item[1]
        except Exception:
            continue
        msg = None
        try:
            msg = REG.REG.decode(sc, raw)[1]
        except Exception:
            msg = None
        allf, setf = _presence(msg) if msg is not None else ([], [])
        frames.append({"sc": sc, "bytes": len(raw), "fields": allf, "set": setf})
    res["sc"] = frames

    if not frames:
        res["grade"] = "MISSING"
        return res
    # 业务字段 = 除 ret 之外的任何字段
    biz = [f for fr in frames for f in fr["set"] if f not in ("ret",)]
    biz_all = [f for fr in frames for f in fr["fields"] if f not in ("ret",)]
    if res["wrote"]:
        res["grade"] = "WRITE"
    elif biz:
        res["grade"] = "READ_ONLY"
    elif biz_all:
        # 有业务字段但全默认（proto3 无法区分）—— 至少形状对，按"疑似空壳"单列
        res["grade"] = "ACK_ONLY"
        res["shape_only"] = True
    else:
        res["grade"] = "ACK_ONLY"
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--module", default="")
    ap.add_argument("--no-seed", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--slow", type=float, default=0.0, help="只打印耗时 > N ms 的")
    args = ap.parse_args()

    cmds = _load_cmds()
    if args.module:
        want = args.module.upper()
        cmds = [c for c in cmds if _module_of(c[1]).upper() == want]
    cmds = [c for c in cmds if c[0] not in SKIP]

    td = tempfile.mkdtemp(prefix="nc_audit_")
    d = build_dispatcher(td, seed=not args.no_seed)
    print("[*] 探针目录 %s · 待测 %d 条 CS" % (td, len(cmds)), flush=True)

    results = []
    for i, (cs, proto) in enumerate(cmds, 1):
        r = probe(d, cs)
        r["proto"] = proto
        r["module"] = _module_of(proto)
        results.append(r)
        if args.slow and r["ms"] >= args.slow:
            print("  %5d %-42s %7.1fms %s" % (cs, proto, r["ms"], r["err"]), flush=True)
        if i % 50 == 0:
            print("  ... %d/%d" % (i, len(cmds)), flush=True)

    # ---- 汇总 ----
    from collections import Counter, defaultdict
    by_mod = defaultdict(Counter)
    for r in results:
        by_mod[r["module"]][r["grade"]] += 1

    total = Counter(r["grade"] for r in results)
    print("\n=== 全量（%d 条 CS）===" % len(results))
    for g in ("WRITE", "READ_ONLY", "ACK_ONLY", "MISSING", "ERROR"):
        print("  %-10s %4d  %5.1f%%" % (g, total[g], 100.0 * total[g] / max(1, len(results))))

    print("\n=== 分模块（按空壳率降序）===")
    print("%-30s %5s %5s %5s %5s %5s %6s" % ("模块", "总数", "WRITE", "READ", "ACK", "MISS", "空壳率"))
    rows = []
    for mod, c in by_mod.items():
        n = sum(c.values())
        shell = c["ACK_ONLY"] + c["MISSING"] + c["ERROR"]
        rows.append((shell / n, mod, n, c))
    for rate, mod, n, c in sorted(rows, reverse=True):
        print("%-30s %5d %5d %5d %5d %5d %5.0f%%" % (
            mod, n, c["WRITE"], c["READ_ONLY"], c["ACK_ONLY"], c["MISSING"] + c["ERROR"], rate * 100))

    out_path = args.out or os.path.join(ROOT, "analysis", "system_audit.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    json.dump({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "seed": None if args.no_seed else SEED_DIR,
               "total": dict(total),
               "by_module": {m: dict(c) for m, c in by_mod.items()},
               "results": results},
              open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n[✓] 明细写入 %s" % out_path)
    shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    main()
