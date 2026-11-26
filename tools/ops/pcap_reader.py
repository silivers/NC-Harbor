#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""7001 pcap 解包的**唯一实现**（纯标准库）。

2026-11-10 物理重构前，同一段 Linux SLL / Ethernet + TCP 解包逻辑散落在
``analysis/cap_frames.py``、``analysis/official_activity_extract.py``、
``server/pcap_extract.py``（依赖未登记的 dpkt）、``_archive/.../pcap_decode.py``
四处。本模块把它们收敛为一份，各 CLI 只保留自己的「视图」：

===============================  ==========================================
``read_packets(path, with_ts)``  逐 IP/TCP 包，yield 6/7 元组
``parse_frames(buf)``            帧格式 [u32 总长][u32 cmd][u32 seq][pb]
``reassemble(segments)``         按 TCP seq 重组跨段大帧
``varint(b)``                    protobuf varint（SC_PONG.tk 用）
``iter_downlink_frames(path)``   逐包下行帧，不去重、保留分页
===============================  ==========================================

帧格式: ``[u32 BE 总长(含自身4B)][u32 BE cmd][u32 BE seq][protobuf]``
注意：跨 TCP 段的大帧必须先 ``reassemble``，逐段解析会静默漏帧
（见 analysis/official_shape_20261108.json 的 NOTICE）。
"""
from __future__ import annotations

import struct

_MAGIC_LE = (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1")


def read_packets(path, with_ts=False):
    """逐包读取 pcap，产出 ``(src,sport,dst,dport,seqn,payload)``。

    ``with_ts=True`` 时在最前面多产出一个浮点时间戳。
    只保留 IPv4 + TCP 且有载荷的包；支持 Linux SLL(113) 与 Ethernet(1)。
    """
    with open(path, "rb") as f:
        gh = f.read(24)
        if len(gh) < 24:
            return
        endian = "<" if gh[:4] in _MAGIC_LE else ">"
        linktype = struct.unpack(endian + "I", gh[20:24])[0]
        while True:
            ph = f.read(16)
            if len(ph) < 16:
                break
            tsec, tusec, incl, _ = struct.unpack(endian + "IIII", ph)
            pkt = f.read(incl)
            if len(pkt) < incl:
                break
            if linktype == 113:                       # LINUX_SLL
                if len(pkt) < 16 or struct.unpack("!H", pkt[14:16])[0] != 0x0800:
                    continue
                ip = pkt[16:]
            elif linktype == 1:                       # EN10MB
                if len(pkt) < 14 or struct.unpack("!H", pkt[12:14])[0] != 0x0800:
                    continue
                ip = pkt[14:]
            else:
                continue
            if len(ip) < 20 or ip[9] != 6:
                continue
            ihl = (ip[0] & 0x0F) * 4
            tcp = ip[ihl:]
            if len(tcp) < 20:
                continue
            doff = (tcp[12] >> 4) * 4
            payload = tcp[doff:]
            if not payload:
                continue
            src = ".".join(str(b) for b in ip[12:16])
            dst = ".".join(str(b) for b in ip[16:20])
            sport, dport = struct.unpack("!HH", tcp[:4])
            seqn = struct.unpack("!I", tcp[4:8])[0]
            row = (src, sport, dst, dport, seqn, payload)
            yield (tsec + tusec / 1e6, *row) if with_ts else row


def parse_frames(buf):
    """从字节流头部解析连续帧，返回 ``(frames, 未消费的尾部)``。"""
    out = []
    while len(buf) >= 12:
        total = struct.unpack("!I", buf[:4])[0]
        if total < 12 or total > len(buf):
            break
        cmd, seq = struct.unpack("!II", buf[4:12])
        out.append((cmd, seq, buf[12:total]))
        buf = buf[total:]
    return out, buf


def reassemble(segments):
    """按 TCP seq 排序拼字节流，处理重叠 / 重传。"""
    buf = bytearray()
    cursor = None
    for seq, data in sorted(segments, key=lambda x: x[0]):
        if cursor is None:
            buf += data
            cursor = seq + len(data)
        elif seq >= cursor:
            buf += data
            cursor = seq + len(data)
        elif seq + len(data) > cursor:                # 部分重叠
            buf += data[cursor - seq:]
            cursor = seq + len(data)
    return bytes(buf)


def varint(b):
    """protobuf varint 解码（SC_PONG.tk 等标量字段）。"""
    v = shift = 0
    for c in b:
        v |= (c & 0x7F) << shift
        if not (c & 0x80):
            return v
        shift += 7
    return v


def iter_downlink_frames(path, sport=7001):
    """逐包下行帧 ``(ts, cmd, seq, body)``——不去重、保留分页。

    与旧 ``pcap_extract.py`` 语义一致：按源端口过滤、逐包解析，
    不做 TCP 流重组（分页帧本来就该逐条保留）。
    """
    for row in read_packets(path, with_ts=True):
        ts, _src, src_port, _dst, _dport, _seqn, payload = row
        if src_port != sport:
            continue
        frames, _ = parse_frames(payload)
        for cmd, seq, body in frames:
            yield ts, cmd, seq, body
