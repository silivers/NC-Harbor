#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""轻量 pcap 流分析（纯标准库，本机没装 scapy）。

用途：抓包后先看"客户端到底连了谁 / 谁被拒了"，定位登录失败、断连等问题。
支持 tcpdump `-i any`（Linux cooked, linktype 113）和以太网（linktype 1）。

用法：
    python pcap_flows.py captures/xx.pcap            # 列所有 TCP 流
    python pcap_flows.py captures/xx.pcap --events   # 只列 SYN/SYNACK/RST + DNS 查询
    python pcap_flows.py captures/xx.pcap --port 7001
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import collections
import socket
import struct

FLAG_NAMES = {0x02: "SYN", 0x12: "SYNACK", 0x04: "RST", 0x14: "RSTACK",
              0x11: "FINACK", 0x18: "PSH", 0x10: "ACK", 0x01: "FIN"}


def iter_packets(data):
    """yield (timestamp, linktype, ip_bytes)"""
    magic = data[:4]
    endian = "<" if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    linktype = struct.unpack(endian + "I", data[20:24])[0]
    off = 24
    while off + 16 <= len(data):
        ts, tus, incl, _orig = struct.unpack(endian + "IIII", data[off:off + 16])
        off += 16
        pkt = data[off:off + incl]
        off += incl
        if not pkt:
            continue
        yield ts + tus / 1e6, linktype, pkt


def parse_ip(pkt, linktype):
    if linktype == 1:                       # Ethernet
        if len(pkt) < 34:
            return None
        if struct.unpack(">H", pkt[12:14])[0] != 0x0800:
            return None
        return pkt[14:]
    if linktype == 113:                     # Linux cooked (tcpdump -i any)
        if len(pkt) < 16:
            return None
        if struct.unpack(">H", pkt[14:16])[0] != 0x0800:
            return None
        return pkt[16:]
    return pkt                              # raw IP


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pcap")
    ap.add_argument("--events", action="store_true", help="只列 SYN/RST 事件 + DNS 查询")
    ap.add_argument("--port", type=int, default=None, help="只看这个端口（源或目的）")
    args = ap.parse_args()

    data = open(args.pcap, "rb").read()
    flows = collections.Counter()
    events = []
    dns = []

    for t, linktype, pkt in iter_packets(data):
        ip = parse_ip(pkt, linktype)
        if not ip or len(ip) < 20 or (ip[0] >> 4) != 4:
            continue
        ihl = (ip[0] & 0xF) * 4
        src = socket.inet_ntoa(ip[12:16])
        dst = socket.inet_ntoa(ip[16:20])
        proto = ip[9]

        if proto == 17:                                     # UDP → 猜 DNS 查询名
            payload = ip[ihl:][8:]
            if len(payload) > 12:
                try:
                    q = payload[12:]
                    i, parts = 0, []
                    while i < len(q) and q[i] != 0:
                        n = q[i]
                        parts.append(q[i + 1:i + 1 + n].decode("ascii", "replace"))
                        i += 1 + n
                    if parts:
                        dns.append(".".join(parts))
                except Exception:
                    pass
            continue
        if proto != 6:
            continue

        tcp = ip[ihl:]
        if len(tcp) < 20:
            continue
        sp, dp = struct.unpack(">HH", tcp[0:4])
        if args.port and sp != args.port and dp != args.port:
            continue
        flags = tcp[13]
        flows[(src, sp, dst, dp)] += 1
        if flags in (0x02, 0x12, 0x04, 0x14):               # SYN / SYNACK / RST / RSTACK
            events.append((t, f"{src}:{sp} -> {dst}:{dp} {FLAG_NAMES.get(flags, hex(flags))}"))

    if args.events:
        for t, e in events:
            print(f"{t % 1000:8.3f}  {e}")
    else:
        for (s, sp, d, dp), n in flows.most_common():
            print(f"{n:5d} pkts   {s}:{sp} -> {d}:{dp}")
    seen = []
    for n in dns:
        if n not in seen:
            seen.append(n)
    if seen:
        print("\nDNS 查询:", ", ".join(seen))


if __name__ == "__main__":
    main()
