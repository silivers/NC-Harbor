#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纯标准库 pcap -> 7001 帧统计（Linux SLL / Ethernet 均可）。

帧格式: [u32 BE 总长(含自身4B)][u32 BE cmd][u32 BE seq][protobuf]
用法: python cap_frames.py <pcap> [--detail]
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import sys
from collections import Counter
from pcap_reader import read_packets, parse_frames, varint  # noqa: E402


def main():
    path = sys.argv[1]
    detail = "--detail" in sys.argv
    streams = {}
    for src, sport, dst, dport, seqn, payload in read_packets(path):
        # 设备 -> PC 为上行(CS)，PC -> 设备为下行(SC)
        up = dport == 7001
        key = (up, src, sport, dst, dport)
        st = streams.setdefault(key, {"buf": b"", "last": None})
        if st["last"] is not None and seqn <= st["last"]:
            continue                      # 重传/乱序，简化跳过
        st["last"] = seqn
        st["buf"] += payload
        frames, st["buf"] = parse_frames(st["buf"])
        for cmd, seq, body in frames:
            st.setdefault("frames", []).append((cmd, seq, body))
    up_cnt, dn_cnt = Counter(), Counter()
    pongs, keyframes = [], []
    for (up, *_), st in streams.items():
        for cmd, seq, body in st.get("frames", []):
            (up_cnt if up else dn_cnt)[cmd] += 1
            if cmd == 10102:
                pongs.append(varint(body[1:]) if len(body) > 1 else None)
            if cmd in (33702, 33742, 33741, 33701, 10001, 29400, 29401, 10102):
                keyframes.append(("CS" if up else "SC", cmd, seq, len(body)))
    print("pcap:", path)
    print("上行 CS 帧数:", sum(up_cnt.values()), " 命令种类:", len(up_cnt))
    print("下行 SC 帧数:", sum(dn_cnt.values()), " 命令种类:", len(dn_cnt))
    print("SC_PONG tk 取值(前8):", pongs[:8])
    print("关键帧(方向 cmd seq payload字节):")
    for d, c, s, n in keyframes[:40]:
        print("  %s %-6d seq=%-4d %dB" % (d, c, s, n))
    if detail:
        print("上行 cmd Top:", up_cnt.most_common(20))
        print("下行 cmd Top:", dn_cnt.most_common(20))


if __name__ == "__main__":
    main()
