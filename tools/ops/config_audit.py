#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置表资产审计报告生成器（纯 PC）。

基于 server/data/config_tables_manifest.json + server/config_tables.py，
产出 reports/config_audit.md：A/B/C 分级、记录总数、可填应答清单、按域分布。
用法：
  python tools/ops/config_audit.py [--out reports/config_audit.md]
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import os
import sys

HERE = nc_bootstrap.SERVER
sys.path.insert(0, HERE)
import config_tables as ct  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(nc_bootstrap.GENERATED, "config_audit.md"))
    args = ap.parse_args()

    m = ct.manifest()
    counts = m["counts"]
    A = ct.tables(tier="A")
    B = ct.tables(tier="B")
    C = ct.tables(tier="C")

    dom = {}
    for name, v in m["tables"].items():
        d = v.get("domain", "?")
        t = v["tier"]
        dom.setdefault(d, [0, 0, 0])
        dom[d][{"A": 0, "B": 1, "C": 2}[t]] += 1

    lines = []
    lines.append("# 配置表资产审计报告")
    lines.append("")
    lines.append("- 源表总数: %d（解析 %d，错误 %d）" % (counts["source_files"], counts["parsed"], counts["parse_errors"]))
    lines.append("- 记录总数: %d" % counts["total_records"])
    lines.append("- 分级: A(服务端直接可用)=%d  B(待折算)=%d  C(客户端专属)=%d" % (counts["A"], counts["B"], counts["C"]))
    lines.append("")
    lines.append("## A 级 —— 可直接填应答（%d 张）" % len(A))
    for n in A:
        lines.append("- %s" % n)
    lines.append("")
    lines.append("## 按业务域分布（A/B/C）")
    for d, (a, b, c) in sorted(dom.items()):
        lines.append("- %s: A=%d B=%d C=%d" % (d, a, b, c))
    lines.append("")
    lines.append("## 校验")
    try:
        ct.validate()
        lines.append("- `config_tables.validate()`: PASS（快照与 manifest 一致）")
    except Exception as e:
        lines.append("- `config_tables.validate()`: FAIL %s" % e)
    lines.append("")
    lines.append("## 后续用途")
    lines.append("- A 级表是 D 业务 handler（server 子模块4）与配置层（子模块6）直接可用的应答源；")
    lines.append("  B 级 %d 张需按 proto 字段映射折算后接入；C 级 %d 张为客户端表现/文案，服务端协议无对应字段。" % (counts["B"], counts["C"]))

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("[OK] 报告 -> %s  (A=%d B=%d C=%d 记录=%d)" % (args.out, len(A), len(B), len(C), counts["total_records"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
