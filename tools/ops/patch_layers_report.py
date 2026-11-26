#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出口补丁层报告（L3，``tools/ops/``）—— 缺口 3「补丁套补丁」的量化抓手。

背景
----
下行字节在 ``NCGateway._apply_patches`` 里被 **7 层串行改写**：

    refresh_time → unlock_inject → clear_diff → live_state
    → ath_backfill → account_progress → dorm_backfill

每层都是 ``if q is not None: out = q`` + ``except: 打印继续``，互相不知道对方改过什么。
后果是「改一个回包能牵出三个失败用例」—— 但你没法先问一句「到底是哪几层在动它」。

本脚本不改任何行为，只是把 ``_trace_layer`` 收集到的计数打出来：

* **空转层**（n 涨、changed 一直是 0）→ 可以直接摘；
* **热点 cmd**（同一 cmd 被 ≥3 层改）→ 该 cmd 应该归位成「构造期一次成型」；
* 字节膨胀比（out/in）异常大的层 → 大概率在重复序列化。

跑法::

    python tools/ops/patch_layers_report.py
    python tools/ops/patch_layers_report.py --cmds 33701,30701,30817

输出按「层」和「cmd」两个视角各一份，最后给出建议清单。
"""
from __future__ import annotations

import argparse
import os
import sys

# 字段级追踪必须在 import nc_time_patch 之前打开（模块导入时读一次环境变量）。
os.environ["NC_TRACE_FIELDS"] = "1"

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools", "selftest"))

import nc_bootstrap                                    # noqa: E402
sys.path.insert(0, nc_bootstrap.SERVER)

import nc_server                                       # noqa: E402
from nc_state import PlayerState                       # noqa: E402
from nc_handlers import Dispatcher                     # noqa: E402
from selftest_util import isolated_kwargs, temp_write_base  # noqa: E402

# 覆盖「七层各自负责的 cmd」+ 几个高频页面，够看出空转与热点。
DEFAULT_CMDS = [
    33701,   # 活动详情（refresh_time / live_state 主战场）
    30501,   # 成就详情（account_progress）
    30817,   # 宿舍（dorm_backfill）
    30701,   # 装备 / ATH（ath_backfill）
    30253,   # 商店
    30301,   # 主线
    33601,   # 战令
    10002,   # 玩家基础信息（time_guard 的另一条路径）
]

ORDER = ["refresh_time", "unlock_inject", "clear_diff", "live_state",
         "ath_backfill", "account_progress", "dorm_backfill"]

# 条件层：这层只对下列 cmd 动手。判「空转」必须先看目标 cmd 有没有被喂到，
# 否则「新账号写库为空 → 回灌无内容」会被误读成「这层死了」，进而被误删。
LAYER_CMDS = {
    "ath_backfill": {30702},
    "account_progress": {10005, 30502},
    "dorm_backfill": {30818},
}


def main(argv=None):
    ap = argparse.ArgumentParser(description="出口补丁层报告")
    ap.add_argument("--cmds", default="", help="逗号分隔的 CS 号，默认用内置清单")
    ap.add_argument("--from-sections", action="store_true",
                    help="改用 sections.json 的 48 个分片基线逐条过出口链（推荐）")
    args = ap.parse_args(argv)

    cmds = DEFAULT_CMDS
    if args.cmds.strip():
        cmds = [int(x) for x in args.cmds.replace("，", ",").split(",") if x.strip()]

    cfg = nc_server.load_cfg()
    cfg["mode"] = "stub"
    tmp = temp_write_base("nc_layers_")
    d = Dispatcher(PlayerState(cfg), verbose=False, **isolated_kwargs(tmp))

    sr = getattr(d, "state_replier", None)
    fed = set()     # 本批真正喂进出口链的 SC 号（reply 可能一 cmd 出多包）
    if args.from_sections and sr is not None:
        # 直接对 48 个分片基线逐个过出口链：这才是「每层真实动了多少」的口径。
        # 必须临时摘掉 sr.live —— reply() 内部本身会叠一次 live，留着会算成
        # live_state 层改了两次（重复统计）。
        saved = sr.live
        sr.live = None
        n_ok = 0
        print("=== 喂 %d 个 SC 分片基线 ===" % len(sr.sections))
        try:
            for key in sorted(sr.sections.keys()):
                try:
                    sc = int(key)
                except (TypeError, ValueError):
                    continue
                try:
                    pairs = sr.reply(sc)
                except Exception as e:
                    print("  SC %-6d -> reply 异常 %s" % (sc, repr(e)[:60]))
                    continue
                # ⚠️ reply() 返回 [(sc_cmd, bytes), ...]，不是单个 bytes。
                # 而且它内部**已经调过一次** refresh_time_patch / live.patch ——
                # 这正是「补丁套补丁」的实证：同一份字节被同两层各改两次。
                for pair in (pairs or []):
                    if not isinstance(pair, tuple) or len(pair) < 2:
                        continue
                    sc_out, raw = pair[0], pair[1]
                    if not raw:
                        continue
                    n_ok += 1
                    fed.add(sc_out)
                    try:
                        d._apply_patches(sc_out, raw)
                    except Exception as e:
                        print("  SC %-6s -> _apply_patches 异常 %s" % (sc_out, repr(e)[:60]))
        finally:
            sr.live = saved
        print("  成功喂入 %d / %d 个分片" % (n_ok, len(sr.sections)))
    else:
        print("=== 喂 %d 个 CS ===" % len(cmds))
        for cs in cmds:
            try:
                resps, _txt = d.handle(cs, b"")
                n = len(resps)
                total = sum(len(x[1] or b"") for x in resps
                            if isinstance(x[1], (bytes, bytearray)))
                print("  CS %-6d -> %d 个回包 / %d B" % (cs, n, total))
            except Exception as e:
                print("  CS %-6d -> 异常 %s" % (cs, repr(e)[:80]))

    box = (d.stats or {}).get("patch_layers") or {}
    if not box:
        print("\n[!] 没有任何层被调用 —— _apply_patches 没走到？")
        return 1

    print("\n=== 按层 ===")
    print("  %-18s %6s %8s %12s  %s" % ("层", "调用", "真改动", "字节 in→out", "涉及 cmd"))
    idle = []
    for name in ORDER:
        it = box.get(name)
        if not it:
            print("  %-18s %6s %8s %12s  %s" % (name, "-", "-", "-", "(未注册)"))
            continue
        n, ch = it["n"], it["changed"]
        if n > 0 and ch == 0:
            idle.append(name)
        cmds_txt = ", ".join("%s×%d" % (k, v) for k, v in sorted(it["cmds"].items()))
        print("  %-18s %6d %8d %5d→%-6d  %s"
              % (name, n, ch, it["bytes_in"], it["bytes_out"], cmds_txt or "-"))

    # cmd 视角：被几层动过
    per_cmd = {}
    for name, it in box.items():
        for cmd, cnt in (it.get("cmds") or {}).items():
            per_cmd.setdefault(cmd, []).append((name, cnt))
    print("\n=== 按 cmd（被哪几层改过）===")
    for cmd in sorted(per_cmd, key=lambda k: -len(per_cmd[k])):
        layers = per_cmd[cmd]
        flag = "  <<< 热点，建议构造期一次成型" if len(layers) >= 3 else ""
        print("  SC %-6s %d 层: %s%s"
              % (cmd, len(layers),
                 ", ".join("%s×%d" % (n, c) for n, c in sorted(layers)), flag))

    # 字段视角：同一 SC 的同一个字段被 ≥2 层改 = 「补丁套补丁」的硬证据。
    # 层间改不同字段是分工，改同一字段才是覆盖（后写的赢，前一层白干）。
    overlap = {}
    for name, it in box.items():
        for key, slot in (it.get("fields") or {}).items():
            if len(slot.get("layers") or []) >= 1:
                overlap.setdefault(key, {"field": slot["field"], "layers": []})
                overlap[key]["layers"].append(name)
    dup = {k: v for k, v in overlap.items() if len(v["layers"]) >= 2}
    print("\n=== 按字段（同一 SC 的同一字段被多层改写）===")
    if not dup:
        print("  没有字段被两层同时改写。")
    for key in sorted(dup, key=lambda k: (-len(dup[k]["layers"]), k)):
        v = dup[key]
        cmd, fno = key.split(":")
        print("  SC %-6s 字段 %-24s (no.%-3s) ← %s"
              % (cmd, v["field"], fno, ", ".join(v["layers"])))

    print("\n=== 建议 ===")
    dead, cond = [], []
    for name in idle:
        tgt = LAYER_CMDS.get(name)
        if tgt is None:
            dead.append(name)
        elif not (tgt & fed):
            cond.append("%s（目标 cmd %s 本轮未喂到）"
                        % (name, "/".join(str(x) for x in sorted(tgt))))
        else:
            cond.append("%s（目标 cmd 已喂，但写库为空时本就无内容可回灌）" % name)
    if dead:
        print("  真空转层（无条件层、跑了却从不改字节，考虑摘除）: " + ", ".join(dead))
    else:
        print("  没有真空转层。")
    if cond:
        print("  条件层（不是空转，别摘）: " + "；".join(cond))
    if dup:
        print("  需归位的字段覆盖: " + ", ".join(
            "%s.%s(%d 层)" % (k.split(":")[0], v["field"], len(v["layers"]))
            for k, v in sorted(dup.items())[:8]))
    else:
        print("  没有字段级覆盖。")
    print("\n  归位原则：一层只拥有自己那组字段；同一字段的多个改写")
    print("  应收敛到「构造期」一次成型（见 docs/ARCHITECTURE.md §16）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
