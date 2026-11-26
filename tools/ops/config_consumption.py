#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置表「消费点」扫描与分级漂移修正（纯离线、只读源数据）。

背景（2026-11-15 复核结论）：
  ``docs/FEATURE_GAPS.md`` 写「B 类 376 张表待折算」，但那是 2026-10 的静态
  口径。实际链条里：
  1. ``config_adapter.py`` 已把 8 张 B 表折进 33745 活动子消息；
  2. 试点 ``9161097`` 起，一批 handler 直接走 ``config_tables.get("X")``
     读**官方真值**（hero_level / oasis_building_level / sector_achievement /
     training / achievement_level …），折算其实已经落地；
  3. 唯独 ``build_config_tables.referenced_tables()`` 只认 ``LuaConfigs.X``
     字面量，导致这些表在 manifest 里仍标 B、reason 还写「尚无消费点」。

  所以「376 张待折算」是**扫描器盲区造成的假待办**。本工具把真实消费点
  算出来，并可选择把 manifest 分级修正到与源码一致（只改 tier/reason，
  不碰 ``config_tables.json.gz`` 的 76,179 条数据）。

用法::

    python nc.py data consumption                # 摘要 + 漂移清单
    python nc.py data consumption --json         # 机器可读
    python nc.py data consumption --report       # 写 reports/config_consumption.md
    python nc.py data consumption --fix-tier     # 修 manifest 分级（有意行为变更）
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import json
import os
import sys

ROOT = nc_bootstrap.ROOT if hasattr(nc_bootstrap, "ROOT") else \
    os.path.dirname(nc_bootstrap.SERVER)
SERVER = nc_bootstrap.SERVER
sys.path.insert(0, SERVER)
sys.path.insert(0, os.path.join(nc_bootstrap.TOOLS, "build"))

import build_config_tables as B  # noqa: E402

MANIFEST = B.MANIFEST
REPORT = os.path.join(nc_bootstrap.GENERATED, "config_consumption.md")


def scan():
    """返回 (rows, summary)。rows 只含「manifest 标 B/C 但源码已消费」的漂移表。"""
    m = json.load(open(MANIFEST, encoding="utf-8"))
    refs = B.referenced_tables()
    rows = []
    for name, files in sorted(refs.items()):
        ent = m["tables"].get(name)
        if ent is None:
            continue                      # 引用了快照里不存在的表：单独告警
        if ent["tier"] == "A":
            continue
        rows.append({
            "table": name,
            "tier": ent["tier"],
            "records": ent.get("records", 0),
            "domain": ent.get("domain", ""),
            "shape": ent.get("shape", ""),
            "consumers": sorted(set(files)),
            "action": "AUTO_FIX_TIER",
        })
    rows.sort(key=lambda r: (-len(r["consumers"]), -r["records"], r["table"]))
    counts = m["counts"]
    summary = {
        "tables": len(m["tables"]),
        "total_records": counts["total_records"],
        "tier_A": counts["A"], "tier_B": counts["B"], "tier_C": counts["C"],
        "referenced_tables": len(refs),
        "drifted": len(rows),
        "already_folded_via_adapter": _adapter_tables(),
    }
    return rows, summary


def _adapter_types():
    """ACTIVITY_CONFIG 已登记的 activity type 列表（排序）。"""
    try:
        import config_adapter as CA
        return sorted((CA.ACTIVITY_CONFIG or {}).keys())
    except Exception:
        return []


def _adapter_tables():
    try:
        import config_adapter as CA
        out = set()
        for _typ, cfg in (CA.ACTIVITY_CONFIG or {}).items():
            for v in (cfg or {}).values():
                if isinstance(v, str):
                    out.add(v)
                elif isinstance(v, (list, tuple)):
                    out.update(x for x in v if isinstance(x, str))
        return sorted(out)
    except Exception:
        return []


def fix_tier(rows):
    """只更新 manifest 的 tier/reason/tier_lists/counts，不动快照数据。"""
    m = json.load(open(MANIFEST, encoding="utf-8"))
    refs = B.referenced_tables()
    changed = []
    for name, files in refs.items():
        ent = m["tables"].get(name)
        if ent is None or ent["tier"] == "A":
            continue
        old = ent["tier"]
        ent["tier"] = "A"
        ent["reason"] = "服务端源码已引用（%s）" % ",".join(sorted(set(files))[:3])
        changed.append({"table": name, "from": old, "to": "A",
                        "consumers": sorted(set(files))})
    tl = {"A": [], "B": [], "C": []}
    for name, ent in m["tables"].items():
        tl[ent["tier"]].append(name)
    m["tier_lists"] = {k: sorted(v) for k, v in tl.items()}
    m["counts"]["A"] = len(tl["A"])
    m["counts"]["B"] = len(tl["B"])
    m["counts"]["C"] = len(tl["C"])
    m["tier_fix_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, MANIFEST)
    return {"changed": changed, "counts": m["counts"]}


def render(rows, summary):
    m = json.load(open(MANIFEST, encoding="utf-8"))
    promoted = sorted(n for n, e in m["tables"].items()
                      if e["tier"] == "A"
                      and "服务端源码已引用" in (e.get("reason") or ""))
    out = [
        "# 配置表消费点与折算覆盖（自动生成）",
        "",
        "> 由 `tools/ops/config_consumption.py` 生成，纯离线扫描 `server/**/*.py`。",
        "> 生成时间：%s" % datetime.datetime.now().isoformat(timespec="seconds"),
        "",
        "## 结论先行",
        "",
        "「B 类 376 张表待折算」是 **扫描器盲区造成的假待办**：",
        "`build_config_tables.referenced_tables()` 原先只认 `LuaConfigs.X` 字面量，",
        "而 9161097 之后的折算链路走 `config_tables.get(\"X\")`。修正扫描形态后，",
        "**%d 张表已被源码真实消费但 manifest 仍标 B/C**（本轮 `%s` 已归位 A）。"
        % (summary["drifted"], "已修正" if not rows else "待 --fix-tier"),
        "其中 `config_adapter.ACTIVITY_CONFIG` 已把 %d 张折进 33745 活动子消息。"
        % len(summary["already_folded_via_adapter"]),
        "",
        "| 项 | 值 |",
        "|---|---|",
        "| 快照表数 / 记录数 | %d / %d |" % (summary["tables"], summary["total_records"]),
        "| 分级 A / B / C（当前 manifest） | %d / %d / %d |"
        % (summary["tier_A"], summary["tier_B"], summary["tier_C"]),
        "| 源码命中的表名数 | %d |" % summary["referenced_tables"],
        "| 分级漂移数（修正后应为 0） | %d |" % summary["drifted"],
        "",
        "## 已归位 A 类的消费点表（折算链路现状，不是待办）",
        "",
        "| 表名 | records | 域 | 判定依据 |",
        "|---|---|---|---|",
    ]
    for n in promoted:
        e = m["tables"][n]
        out.append("| `%s` | %d | %s | %s |" % (
            n, e.get("records", 0), e.get("domain", ""), e.get("reason", "")))
    out += [
        "",
        "活动数值 / 任务链：`config_adapter.ACTIVITY_CONFIG` 覆盖 %d 类活动子消息"
        % len(_adapter_types()),
        "（blackhole / card / carnival23 / anniversary / winter23 / refreshdun /",
        "explorefund / comebacknew 等）。注意「限时活动已过期」只对**需要官服运行时",
        "真值**的部分成立：任务链、楼层、基金档位、副本列表这些取值在客户端配置表里",
        "齐全的，服务端可以直接按表折算，不该继续挂在「等抓包」上。",
        "",
        "## 修正前的漂移明细",
        "",
    ]
    if not rows:
        out.append("已全部归位，无漂移。")
        out.append("")
    else:
        out += [
            "| 表名 | 当前 tier | records | 域 | 消费点文件 | 处置 |",
            "|---|---|---|---|---|---|",
        ]
        for r in rows:
            out.append("| `%s` | %s | %d | %s | %s | %s |" % (
                r["table"], r["tier"], r["records"], r["domain"],
                ", ".join("`%s`" % c for c in r["consumers"]), r["action"]))
        out.append("")
    out += [
        "## 剩余 B 类表的处置原则",
        "",
        "1. **AUTO**（可做）：结构规整、字段能 1:1 映射 proto、且已有 L3 handler",
        "   调用点 → 走 `config_adapter.proto_view()` + `enrich_activity()` 的",
        "   best-effort（失败维持原状、零回归）。",
        "2. **MANUAL**：需二次映射（`exploration.chip_pool` 是芯片池 id）、",
        "   官服随机生成无真值（新层格子布局/掉落倍率/保底）、proto 无对应字段",
        "   （`SC_EXPLORATION_RewardsShow` 无 `backStm`）、客户端无调用方",
        "   （30317 `SettleFloor`）→ 不编造，标 🟡。",
        "3. **SKIP**：C 类 223 张（表现/文案/UI/音频）协议无对应字段；",
        "   限时活动已过期、官服无法再采真值 → 走 `docs/BOUNDARIES.md` 声明。",
        "",
        "## 纪律",
        "",
        "- 本工具**不重建** `config_tables.json.gz`；`--fix-tier` 只改 manifest 的",
        "  `tier/reason/tier_lists/counts`，快照 76,179 条记录零改动。",
        "- 分级修正后 `python nc.py data check` 仍须 PASS（表名/记录数不变）。",
        "- 新增静态扫描形态必须做负向验证（`selftest_config_consumption.py`）。",
        "",
    ]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="配置表消费点扫描 / 分级漂移修正")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--fix-tier", action="store_true")
    a = ap.parse_args(argv)
    rows, summary = scan()
    fixed = fix_tier(rows) if a.fix_tier else None
    if fixed:
        rows, summary = scan()      # 修正后重扫，报告反映新事实
        summary["tier_fix"] = fixed
    if a.report:
        os.makedirs(os.path.dirname(REPORT), exist_ok=True)
        with open(REPORT, "w", encoding="utf-8") as f:
            f.write(render(rows, summary))
        print("[*] 报告 -> %s" % os.path.relpath(REPORT, ROOT))
    if a.json:
        print(json.dumps({"summary": summary, "rows": rows,
                          "fixed": fixed}, ensure_ascii=False))
    elif not a.report:
        print("[*] 表 %d / 记录 %d · A=%d B=%d C=%d · 源码命中 %d · 漂移 %d"
              % (summary["tables"], summary["total_records"],
                 summary["tier_A"], summary["tier_B"], summary["tier_C"],
                 summary["referenced_tables"], summary["drifted"]))
        for r in rows:
            print("  %-38s tier=%s rec=%-5d %s"
                  % (r["table"], r["tier"], r["records"],
                     ",".join(r["consumers"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
