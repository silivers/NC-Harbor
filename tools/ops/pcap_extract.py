#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从 pcap 提取 7001 协议的完整帧序列（不去重，保留分页）。

与 pcap_decode.py 的区别：pcap_decode 按 cmd 去重，会把 SC_ATH_DetailBatch
这类**分页传输**的后续页丢掉 —— 客户端收不齐分页就一直等待，12 秒超时断连
（2026-10-07 真机定位，waitId=4 = WaitAthDetailBatch）。本脚本保留全部帧。

用法:
  python pcap_extract.py captures/fresh.pcap --out real_down_multi.json
  python pcap_extract.py captures/fresh.pcap --list        # 只列出不保存
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import sys
import json
import struct
import argparse

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
sys.path.insert(0, HERE)

from nc_registry import REG                             # noqa: E402
from pcap_reader import iter_downlink_frames             # noqa: E402


# 帧提取统一由 tools/ops/pcap_reader.py 提供（纯标准库，替代 dpkt）。


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pcap")
    ap.add_argument("--out", default=None, help="输出语料 json（list 格式）")
    ap.add_argument("--list", action="store_true", help="只列出不保存")
    a = ap.parse_args()

    raw = list(iter_downlink_frames(a.pcap))
    if not raw:
        sys.exit(f"[!] {a.pcap} 里没有 7001 下行帧")
    t0 = raw[0][0]
    rows = []
    for i, (ts, cmd, seq, body) in enumerate(raw):
        e = REG.entry(cmd) or {}
        rows.append({
            "i": i, "t": round(ts - t0, 2), "cmd": cmd, "seq": seq,
            "name": e.get("enum_name", f"?{cmd}"), "bytes": body.hex(),
        })
    print(f"[*] {a.pcap}: {len(rows)} 个下行帧")
    print(f"{'t':>8} {'cmd':>7} {'名称':44s} {'seq':>4} {'大小':>7}")
    for r in rows:
        print(f"{r['t']:8.2f} {r['cmd']:7d} {r['name']:44s} "
              f"{r['seq']:4d} {len(r['bytes'])//2:7d}B")

    if a.out:
        out = [{"cmd": r["cmd"], "name": r["name"], "bytes": r["bytes"],
                "extra": r["i"]} for r in rows]
        json.dump(out, open(a.out, "w"), indent=1)
        print(f"\n[+] 已存 {a.out} ({len(out)} 帧)")


if __name__ == "__main__":
    main()
