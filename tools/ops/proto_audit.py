#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议覆盖 / 抓包离线分析报告生成器（纯 PC）。

- cmdmap 完整性：基于 server/data/cmdmap.json 统计命令数、CS/SC 配对率
- fresh.pcap 下行帧覆盖：用 pcap_reader.iter_downlink_frames 统计命令分布
用法：
  python tools/ops/proto_audit.py [--pcap server/captures/fresh.pcap] [--out reports/proto_audit.md]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import collections
import json
import os
import sys

HERE = nc_bootstrap.SERVER
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(nc_bootstrap.TOOLS, "ops"))
from pcap_reader import iter_downlink_frames  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pcap", default=os.path.join(HERE, "captures", "fresh.pcap"))
    ap.add_argument("--out", default=os.path.join(nc_bootstrap.GENERATED, "proto_audit.md"))
    args = ap.parse_args()

    cm = json.load(open(os.path.join(HERE, "data", "cmdmap.json"), encoding="utf-8"))
    mains = cm.get("commands_main", [])
    fights = cm.get("commands_fight", [])
    allc = mains + fights
    n = len(allc)
    paired = sum(1 for e in allc if e.get("paired_sc"))
    dirs = collections.Counter(e.get("direction", "?") for e in allc)
    cmd_set = set(e["cmd_id"] for e in allc)

    cmds = collections.Counter()
    nframes = 0
    try:
        for _ts, cmd, _seq, _body in iter_downlink_frames(args.pcap):
            cmds[cmd] += 1
            nframes += 1
    except FileNotFoundError:
        nframes = -1

    known = sum(1 for c in cmds if c in cmd_set)

    lines = []
    lines.append("# 协议覆盖 / 抓包离线分析报告")
    lines.append("")
    lines.append("## cmdmap 完整性")
    lines.append("- 命令总数: %d（main=%d fight=%d）" % (n, len(mains), len(fights)))
    lines.append("- 已配对 SC: %d（%.1f%%）" % (paired, paired * 100.0 / n if n else 0))
    lines.append("- 方向分布: %s" % dict(dirs))
    lines.append("")
    lines.append("## fresh.pcap 下行帧（src_port=7001）")
    if nframes < 0:
        lines.append("- pcap 不存在：%s" % args.pcap)
    else:
        lines.append("- 下行帧数: %d" % nframes)
        lines.append("- 不同命令数: %d" % len(cmds))
        lines.append("- 命中 cmdmap: %d / %d" % (known, len(cmds)))
        lines.append("")
        lines.append("### Top 10 下行命令")
        for cmd, cnt in cmds.most_common(10):
            lines.append("- cmd=%d: %d 帧" % (cmd, cnt))
    lines.append("")
    lines.append("## 后续用途")
    lines.append("- 未配对/未知 cmd 走 proto 空消息兜底（ret=0）；本报告量化「覆盖到哪了」，")
    lines.append("  定位需补 handler 的优先级：下行高频 cmd 若未配对 SC，客户端会等待超时。")

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("[OK] 报告 -> %s  (cmdmap=%d 配对=%d pcap帧=%s cmds=%d)" % (args.out, n, paired, nframes, len(cmds)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
