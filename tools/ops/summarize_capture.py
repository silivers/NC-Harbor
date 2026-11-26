#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 7001 抓包整理成「上行 CS → 下行 SC」配对时间线，并标注覆盖等级。

与 pcap_extract.py 的差异：本工具做 TCP 流重组，跨包切分的帧也能解出来
（pcap_extract 逐包解析，帧跨包就漏）。

用法:
    python tools/ops/summarize_capture.py <pcap> [<pcap> ...]
        [--json <out.json>]   # 导出结构化时间线
        [--decode]            # 顺带把报文体解成 JSON（截断显示）
        [--max <n>]           # 每组最多显示 n 条明细，默认 200

输出分三段:
    1. 命令覆盖表：CS 名称 / 配对 SC / 帧数 / 平均字节 / 当前覆盖等级
    2. 配对时间线：t 时刻哪条 CS 换回了哪些 SC、各多少字节
    3. 缺口清单：抓到真实报文但本地仍是 L1 空包兜底的 CS
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import json
import sys
from collections import Counter, OrderedDict

_sys.path.insert(0, _os.path.join(nc_bootstrap.ROOT, "tools", "ops"))
_sys.path.insert(0, nc_bootstrap.SERVER)

from pcap_reader import read_packets, parse_frames  # noqa: E402
from nc_registry import REG  # noqa: E402


def collect(path):
    """重组 TCP 流，按时间产出去重后的帧 ``(ts, up, cmd, seq, body)``。"""
    streams = {}
    for ts, src, sport, dst, dport, seqn, payload in read_packets(path, with_ts=True):
        up = dport == 7001
        key = (up, src, sport, dst, dport)
        st = streams.setdefault(key, {"buf": b"", "last": None, "frames": []})
        if st["last"] is not None and seqn <= st["last"]:
            continue                       # 重传 / 乱序，跳过
        st["last"] = seqn
        st["buf"] += payload
        frames, st["buf"] = parse_frames(st["buf"])
        for cmd, seq, body in frames:
            st["frames"].append((ts, up, cmd, seq, body))

    out = []
    for st in streams.values():
        out.extend(st["frames"])
    out.sort(key=lambda x: x[0])

    # tcpdump -i any 会在多个网卡上抓到同一包，产生重复帧；
    # 同方向、同 cmd、同 seq、同长度且时间亲近的视为同一帧，只留一条。
    dedup = []
    for item in out:
        ts, up, cmd, seq, body = item
        dup = False
        for prev in reversed(dedup[-8:]):
            if (prev[1] == up and prev[2] == cmd and prev[3] == seq
                    and len(prev[4]) == len(body) and abs(prev[0] - ts) < 0.5):
                dup = True
                break
        if not dup:
            dedup.append(item)
    return dedup


def pair_timeline(frames):
    """把时间线切成 [(cs帧, [SC帧...]), ...]——遇到新 CS 即开新组。"""
    groups = []
    cur = None
    for item in frames:
        ts, up, cmd, seq, body = item
        if up:
            if cmd == 10101:               # 心跳自成一組，不参与配对展示
                cur = None
                continue
            cur = (item, [])
            groups.append(cur)
        elif cur is not None:
            cur[1].append(item)
    return groups


def name_of(cmd):
    e = REG.entry(cmd) or {}
    return e.get("enum_name") or ("?%d" % cmd)


def audit_levels():
    """复用 feature_audit 的判定，返回 {cs: (level, 模块, 枚举名)}。"""
    try:
        sys.path.insert(0, _os.path.join(nc_bootstrap.ROOT, "tools", "ops"))
        import feature_audit
        rep = feature_audit.build()
    except Exception as exc:                # 审计不可用时降级，不影响整理
        print("[!] feature_audit 不可用: %s" % exc)
        return {}
    return {r["cs"]: (r["level"], r["module"], r["enum"])
            for r in rep["rows"]}


def decode(cmd, body, limit=400):
    cls = REG.msg_class_by_cmd(cmd)
    if cls is None:
        return "<无 proto>"
    from google.protobuf import json_format
    m = cls()
    try:
        m.ParseFromString(body)
        d = json_format.MessageToDict(
            m, preserving_proto_field_name=True, use_integers_for_enums=True)
    except Exception as exc:
        return "<解码失败: %s>" % exc
    s = json.dumps(d, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + "…"


def summarize(path, show_decode=False, max_rows=200):
    frames = collect(path)
    up_cmds = Counter(c for _, up, c, _, _ in frames if up)
    dn_cmds = Counter(c for _, up, c, _, _ in frames if not up)
    up_bytes = {}
    dn_bytes = {}
    for _, up, cmd, _, body in frames:
        (up_bytes if up else dn_bytes).setdefault(cmd, []).append(len(body))

    levels = audit_levels()

    print("=" * 100)
    print("抓包: %s   帧数: 上行 %d / 下行 %d   命令种类: CS %d / SC %d"
          % (path, sum(up_cmds.values()), sum(dn_cmds.values()),
             len(up_cmds), len(dn_cmds)))

    # ---- 1. 命令覆盖表 ----
    print("\n[1] 命令覆盖表")
    hdr = "%-6s %-34s %-6s %-5s %-9s %-18s %s" % (
        "CS", "枚举名", "配对SC", "帧数", "平均字节", "模块", "等级")
    print(hdr)
    print("-" * len(hdr))
    gaps = []
    for cs in sorted(up_cmds):
        paired = cs + 1
        n = up_cmds[cs]
        avg = sum(up_bytes.get(cs, [0])) // max(1, len(up_bytes.get(cs, [1])))
        lv, mod, enum = levels.get(cs, ("-", "-", None))
        enum = enum or name_of(cs)
        dn_avg = "-"
        if dn_bytes.get(paired):
            dn_avg = "%dB" % (sum(dn_bytes[paired]) // len(dn_bytes[paired]))
        print("%-6d %-34s %-6d %-5d %-9s %-18s %s  (下行 %d 帧 %s)"
              % (cs, enum, paired, n, "%dB" % avg, mod, lv,
                 dn_cmds.get(paired, 0), dn_avg))
        if lv == "L1":
            gaps.append((cs, enum, mod, n, dn_avg))
        elif cs in (10101,):
            continue

    # ---- 2. 配对时间线 ----
    print("\n[2] 配对时间线")
    t0 = frames[0][0] if frames else 0.0
    groups = pair_timeline(frames)
    for idx, ((ts, _u, cmd, _s, body), scs) in enumerate(groups):
        if idx >= max_rows:
            print("  …（已截断，共 %d 组，用 --max 调整）" % len(groups))
            break
        dn = " + ".join("SC %d %dB" % (c[2], len(c[4])) for c in scs) or "（无应答）"
        print("  t+%-7.2f CS %-6d %-30s %4dB  →  %s"
              % (ts - t0, cmd, name_of(cmd), len(body), dn))
        if show_decode:
            print("        ↳ CS %s" % decode(cmd, body))
            for c in scs:
                print("        ↳ SC %s" % decode(c[2], c[4]))

    # ---- 3. 缺口清单 ----
    print("\n[3] 缺口清单（抓到真实报文，但本地仍 L1 空包兜底）")
    if not gaps:
        print("  无：本次抓到的 CS 均已有 L2/L3 处理")
    for cs, enum, mod, n, dn_avg in gaps:
        if dn_avg == "-":
            print("  CS %-6d %-32s %-12s 官方**无下行** → 属 fire-and-forget，"
                  "补空包反而可能触发客户端重试" % (cs, enum, mod))
        else:
            print("  CS %-6d %-32s %-12s 官方下行 %s —— 可照此补"
                  % (cs, enum, mod, dn_avg))

    return frames, gaps


def main():
    argv = sys.argv[1:]
    # 带值的开关：值不能当 pcap 路径
    skip_next = False
    args = []
    for i, a in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if a in ("--max", "--json"):
            skip_next = True
            continue
        if a.startswith("--"):
            continue
        args.append(a)
    if not args:
        print(__doc__)
        return 2
    show_decode = "--decode" in argv
    max_rows = 200
    if "--max" in argv:
        max_rows = int(argv[argv.index("--max") + 1])
    out_json = None
    if "--json" in argv:
        out_json = argv[argv.index("--json") + 1]

    payload = OrderedDict()
    for p in args:
        frames, gaps = summarize(p, show_decode, max_rows)
        print()
        if out_json:
            payload[p] = [{"t": round(ts, 3),
                           "dir": "CS" if up else "SC",
                           "cmd": cmd, "name": name_of(cmd),
                           "seq": seq, "size": len(body),
                           "hex": body.hex()}
                          for ts, up, cmd, seq, body in frames]

    if out_json:
        json.dump(payload, open(out_json, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("[+] 时间线已存 %s" % out_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
