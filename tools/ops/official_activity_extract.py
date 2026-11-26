#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官服 7001 pcap -> 活动协议「形状 + 数值」参考。

纪律（沿用 analysis/official_shape_20261108.json 的 NOTICE）：
  * 只导出按真实 proto 解码后的字段结构与数值；**不导出任何原始字节**。
  * 跳过账号相关帧（SC_Login / SyncUserData / 背包 / 角色等），不落盘账号数据。
  * 产物是形状参考，**禁止**写入 server/responses/、real_down_*、state/sections.json，
    禁止被任何 handler 当作应答字节回放。

帧格式: [u32 BE 总长(含自身4B)][u32 BE cmd][u32 BE seq][protobuf]
TCP 必须按 seq 重组：大帧跨段，逐段解析会静默漏帧（official_shape 11-08 实锤）。

用法: python official_activity_extract.py <pcap> [--out <json>]
"""
import json
import os
import struct
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
import nc_bootstrap  # noqa: E402
sys.path.insert(0, os.path.join(HERE, "..", "server"))
from nc_registry import Registry                       # noqa: E402
from pcap_reader import read_packets, reassemble, parse_frames  # noqa: E402
from google.protobuf import json_format               # noqa: E402

REG = Registry()

# 只导出这些帧的内容；其余一律只记 cmd/fq/字节数（避免账号数据落盘）
EXPORT_CMDS = {33701, 33702, 33706, 33741, 33742, 34002, 34051, 33321,
               29401, 30059, 30030, 30305, 30818}
# 帧名命中 activity 的也导出（cmdmap 里的活动详情类）
ACTIVITY_FQ_HINT = ("activity", "act_")


# pcap 解包 / TCP 重组 / 帧解析统一由 tools/ops/pcap_reader.py 提供；
# 本模块只保留「官服形状导出」视图。


def slim(obj, depth=0, max_items=12):
    """把大 map/repeated 压成「计数 + 前若干样本」，保留形状不炸体积。"""
    if depth > 6:
        return "<depth>"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and len(v) > max_items:
                out[k] = {"_count": len(v), "_sample": slim(dict(list(v.items())[:max_items])
                          if isinstance(v, dict) else v[:max_items], depth + 1, max_items)}
            else:
                out[k] = slim(v, depth + 1, max_items)
        return out
    if isinstance(obj, list):
        if len(obj) > max_items:
            return {"_count": len(obj), "_sample": [slim(x, depth + 1, max_items)
                                                    for x in obj[:max_items]]}
        return [slim(x, depth + 1, max_items) for x in obj]
    return obj


def main():
    path = sys.argv[1]
    out_path = None
    if "--out" in sys.argv:
        out_path = sys.argv[sys.argv.index("--out") + 1]

    streams = defaultdict(list)
    for src, sport, dst, dport, seqn, payload in read_packets(path):
        up = dport == 7001                            # 设备 -> 官服 = CS
        streams[(up, src, sport, dst, dport)].append((seqn, payload))

    result = {
        "_NOTICE": "PROTOCOL SHAPE REFERENCE ONLY — 官服抓包仅用于重建字段结构与官方数值；"
                   "不含原始字节、不含账号数据；禁止作为语料回放，禁止写入 "
                   "server/responses/、real_down_*、state/sections.json。",
        "source_pcap": os.path.basename(path),
        "method": "tcpdump 7001 -> TCP seq 重组 -> >III 解帧 -> nc_registry.REG.decode 真实 proto",
        "frames": [], "cmd_counts": {}, "activity_detail": {},
    }
    up_cnt, dn_cnt = Counter(), Counter()
    for (up, *_), segs in streams.items():
        buf = reassemble(segs)
        frames, rest = parse_frames(buf)
        for cmd, seq, body in frames:
            (up_cnt if up else dn_cnt)[cmd] += 1
            item = {"dir": "CS" if up else "SC", "cmd": cmd, "seq": seq,
                    "bytes": len(body)}
            if not up:
                fq = REG.fq_of(cmd)
                item["fq"] = fq
                want = (cmd in EXPORT_CMDS or
                        (fq and any(h in fq.lower() for h in ACTIVITY_FQ_HINT)))
                if want and body:
                    fq2, msg = REG.decode(cmd, body)
                    if msg is not None:
                        d = json_format.MessageToDict(
                            msg, preserving_proto_field_name=True)
                        item["shape"] = slim(d)
                        if cmd == 33702:             # 活动总表：全量 id/cat/tm 统计
                            data = d.get("data", {})
                            cats = Counter()
                            lifecats = Counter()
                            for k, v in data.items():
                                cats[str(v.get("actCat"))] += 1
                                lifecats[str(v.get("lifeCat"))] += 1
                            result["activity_detail"] = {
                                "count": len(data), "actCat": dict(cats),
                                "lifeCat": dict(lifecats),
                                "sample": slim(data, max_items=6),
                            }
            result["frames"].append(item)
    result["cmd_counts"] = {
        "CS": {str(k): v for k, v in sorted(up_cnt.items())},
        "SC": {str(k): v for k, v in sorted(dn_cnt.items())},
    }
    result["frames"].sort(key=lambda x: (x["dir"], x["cmd"]))

    # 控制台摘要
    print("pcap:", path)
    print("CS 帧 %d / %d cmd; SC 帧 %d / %d cmd" %
          (sum(up_cnt.values()), len(up_cnt), sum(dn_cnt.values()), len(dn_cnt)))
    print("SC cmd:", sorted(dn_cnt.items()))
    print("33702 活动:", result["activity_detail"].get("count"),
          "actCat=", result["activity_detail"].get("actCat"))
    for it in result["frames"]:
        if it["dir"] == "SC" and (it["cmd"] in (33742, 33741, 34002, 34051) or
                                  "activity" in (it.get("fq") or "").lower()):
            print("  SC %-6d %5dB %s shape_keys=%s" %
                  (it["cmd"], it["bytes"], it.get("fq"),
                   list((it.get("shape") or {}).keys())[:14]))
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print("written:", out_path)


if __name__ == "__main__":
    main()
