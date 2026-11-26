#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议覆盖缺口盘点：**客户端真的会发** × **服务端只有空包**（纯离线）。

为什么需要这个工具（2026-11-15）：
  ``feature_audit`` 只回答「服务端实现了没」，它把所有未实现的 CS 都算成 L1。
  但 L1 里混着两类完全不同的东西：
    - 玩家点得到、服务端只回 ``ret=0`` 空包 → 真实缺口，界面会空/不可操作；
    - 客户端根本没有调用点（死协议、原生层 C# 发的、GM/调试面板）→ 补了也没人用。
  以前靠人工翻 ``analysis/decompiled/all`` 判断，结论没法复核。这里把
  「调用点」变成可数的证据。

判据（全部可机器复核）：
  - ``call``：``CS_<Name>`` 出现在非 ``NetworkProto.lua`` 的非定义行 —— 即有人
    真的调用这个封装函数；
  - ``def``：``function X:CS_<Name>(`` —— 只是定义了封装，不代表有人调；
  - ``proto``：只出现在 ``Framework.Network.NetworkProto.lua`` 的字符串映射表。

  ``call == 0`` 分两档，绝不混为一谈：
    - ``declared-only``：有封装函数但无调用点 → 死协议（如 30613 MAIL_Detail
      已被 MAIL_Detail_Batch 取代）；
    - ``proto-only``：连封装都没有 → 由原生层（C#/socket/战斗模拟）直接发，
      Lua 侧不可见，**必须真机抓包确认**，不能当成「没人发」。

输出：
  - 摘要：客户端会发但服务端 L1 的条数、其中玩家能点到的（UI 入口）条数；
  - ``reports/client_reach.md`` / ``.json``：逐条缺口 + 调用点证据。

用法::

    python nc.py capture reach            # 摘要
    python nc.py capture reach --report   # 出 md + json
    python nc.py capture reach --json     # 机器可读
    python nc.py capture reach --module LOTTERY
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import json
import os
import re
import sys
from collections import Counter

ROOT = os.path.dirname(nc_bootstrap.SERVER)
SERVER = nc_bootstrap.SERVER
LUA_DIR = os.path.join(ROOT, "analysis", "decompiled", "all")
OUT_MD = os.path.join(nc_bootstrap.GENERATED, "client_reach.md")
OUT_JSON = os.path.join(nc_bootstrap.GENERATED, "client_reach.json")
TRUTH_SRC = os.path.join(ROOT, "analysis", "l1_truth_source.json")
sys.path.insert(0, SERVER)
sys.path.insert(0, os.path.join(nc_bootstrap.TOOLS, "ops"))

import feature_audit as FA  # noqa: E402
import gap_triage as GT      # noqa: E402

PROTO_FILE = "Framework.Network.NetworkProto.lua"
# 函数定义（取方法名，用于判断「这一处是定义还是调用」）
_FUNC = re.compile(r"^function\s+[\w\.]+[:.](\w+)\s*\(", re.M)
# 方法调用：`obj:Name(` / `obj.Name(` / `):Name(`（GetNetwork(...):CS_X(...) 前面是 `)`）
_CALL = re.compile(r"[:.](\w+)\s*\(")
# 发送点：SendMsg(proto_csmsg_MSG_ID.MSG_CS_<Name>, ...)
_SEND = re.compile(r"SendMsg\(\s*proto_csmsg_MSG_ID\.MSG_CS_([A-Za-z0-9_]+)")


def _is_ui(fn):
    """UI 入口判定：文件名带 ``.UI.`` 或 UI 前缀 / Controller 后缀。"""
    base = os.path.basename(fn)
    return (".UI." in base) or base.startswith("UI") or "Controller" in base


def scan_index():
    """扫客户端 lua，建「发送函数 → 调用点」索引（不是简单搜 CS_ 名字）。

    为什么不能只搜 ``CS_<Name>``（第一版踩过的坑）：客户端的发送封装有一半
    不叫 ``CS_xxx``，比如 ``BUILDING_Construct`` 的发送入口是
    ``BuildingNetworkCtrl:SendBuildingConstruct(...)``，``ACTIVITY_Detail``
    的调用点是 ``NetworkManager:GetNetwork(...):CS_ACTIVITY_Detail(...)``
    （前面是 ``)``，名字匹配不到）。只按名字搜会把大量**在用的**协议判成死协议。

    正确判据是两步图：
      1. 谁在发：函数体里出现 ``SendMsg(proto_csmsg_MSG_ID.MSG_CS_<Name>``
         的那个函数，就是这个协议的 sender（名字任意）；
      2. 有没有人调 sender：在全部 lua 里数 ``<xxx>:sender(`` / ``<xxx>.sender(``
         的调用点（排除 ``function ...:sender(`` 定义行）。
    两者都成立才算「客户端会发」。纯离线，6400 文件 / 42MB 约 7s。

    返回 ``{cs_name: {"senders": [...], "calls": [(file, line)]}}``。
    """
    if not os.path.isdir(LUA_DIR):
        raise SystemExit("[!] 缺少客户端解包目录：%s（analysis/ 不入库，需在本机解包）"
                         % os.path.relpath(LUA_DIR, ROOT))
    texts = {}
    for fn in sorted(os.listdir(LUA_DIR)):
        if not fn.endswith(".lua"):
            continue
        texts[fn] = open(os.path.join(LUA_DIR, fn),
                         encoding="utf-8", errors="ignore").read()

    # 1) 调用索引：方法名 -> 调用点（定义行排除）
    calls = {}
    for fn, txt in texts.items():
        if "(" not in txt:
            continue
        defs = {m.start(1) for m in _FUNC.finditer(txt)}
        for m in _CALL.finditer(txt):
            if m.start(1) in defs:
                continue
            calls.setdefault(m.group(1), []).append(
                (fn, txt.count("\n", 0, m.start()) + 1))

    # 2) sender 归属：SendMsg(MSG_CS_X) 落在哪个函数里
    idx = {}
    for fn, txt in texts.items():
        if "SendMsg" not in txt:
            continue
        funcs = [(m.start(), m.group(1)) for m in _FUNC.finditer(txt)]
        if not funcs:
            continue
        for sm in _SEND.finditer(txt):
            name = sm.group(1)
            fname = None
            for pos, f in funcs:
                if pos <= sm.start():
                    fname = f
                else:
                    break
            if fname is None:
                continue
            slot = idx.setdefault(name, {"senders": [], "calls": []})
            slot["senders"].append("%s:%s" % (fn, fname))
            for c in calls.get(fname, []):
                if c not in slot["calls"]:
                    slot["calls"].append(c)
    return idx


def _truth():
    if not os.path.isfile(TRUTH_SRC):
        return {}
    try:
        with open(TRUTH_SRC, encoding="utf-8") as f:
            return (json.load(f).get("rows") or {})
    except Exception:
        return {}


def _triage_action():
    """CS -> ``capture triage`` 的动作档（skip/build-from-*/declare-boundary…）。

    「客户端会发 + 服务端 L1」并不等于「要补」：A 档（SC 只有 ret+diff）回空包
    与不实现等价，那是零工作；已声明边界的（GM/死协议）也不进排期。所以这里
    必须把 triage 的结论借过来，否则清单会把 200 条全算成活儿。
    """
    try:
        rows, _s = GT.build_rows()
    except Exception as e:
        print("[!] 借 triage 结论失败（只影响分层，不影响调用点统计）: %s" % e)
        return {}
    return {int(r["cs"]): r["action"] for r in rows}


def build(module=None):
    rep = FA.build()
    idx = scan_index()
    truth = _truth()
    triage = _triage_action()
    rows = []
    for r in rep["rows"]:
        if module and (r["module"] or "").upper() != module.upper():
            continue
        proto = r.get("proto") or ""
        if not proto.startswith("CS_"):
            continue
        name = proto[3:]
        slot = idx.get(name) or {}
        senders = slot.get("senders") or []
        calls = slot.get("calls") or []
        callers = sorted({h[0] for h in calls})
        ui_callers = sorted({h[0] for h in calls if _is_ui(h[0])})
        act = triage.get(r["cs"])
        if calls:
            reach = "called"        # sender 函数有人调 → 客户端能发出去
        elif senders:
            reach = "dead"          # 有 sender 函数但无人调用 → 死协议
        elif act == "declare-boundary":
            reach = "dead"          # 连 sender 都没有，且已定性不实现
        else:
            reach = "native"        # Lua 侧没有发送点：原生层（C#）直接发
        t = truth.get(str(r["cs"])) or {}
        rows.append({
            "cs": r["cs"], "enum": r["enum"], "module": r["module"],
            "level": r["level"], "paired_sc": r["paired_sc"],
            "reach": reach,
            "triage_action": act,
            "senders": senders[:4],
            "n_calls": len(calls),
            "n_callers": len(callers),
            "n_ui_callers": len(ui_callers),
            "ui_callers": ui_callers[:6],
            "callers": callers[:6],
            "first_call": ("%s:%d" % (calls[0][0], calls[0][1])) if calls else None,
            "truth_source": t.get("source"),
        })
    # 真缺口：客户端会发 + 服务端只有空包
    gaps = [x for x in rows if x["reach"] == "called" and x["level"] == "L1"]
    gaps.sort(key=lambda x: (-x["n_ui_callers"], -x["n_calls"], x["cs"]))
    dead = [x for x in rows if x["reach"] == "dead"]
    native = [x for x in rows if x["reach"] == "native"]
    visible = [x for x in gaps if x["n_ui_callers"] > 0]
    # 真缺口再按「要不要动手」切：零工作的 A 档 / 已声明边界 / 真该补
    skip = [x for x in gaps if x["triage_action"] == "skip"]
    boundary = [x for x in gaps if x["triage_action"] == "declare-boundary"]
    work = [x for x in gaps if x["triage_action"] not in ("skip", "declare-boundary")]
    summary = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "cs_defined": len(rows),
        "reach": dict(Counter(x["reach"] for x in rows)),
        "levels": dict(Counter(x["level"] for x in rows)),
        "gaps": len(gaps),
        "gaps_ui_visible": len(visible),
        "gaps_internal_only": len(gaps) - len(visible),
        "gaps_zero_work": len(skip),
        "gaps_declared_boundary": len(boundary),
        "gaps_to_build": len(work),
        "dead": len(dead),
        "native": len(native),
        "gaps_by_module": dict(Counter(x["module"] for x in work)),
    }
    return rows, gaps, work, dead, native, summary


def render(rows, gaps, work, dead, native, summary):
    cur = summary["generated_at"]
    out = [
        "# 协议覆盖缺口盘点（客户端会发 × 服务端空包）",
        "",
        "> 由 `tools/ops/client_reach.py` 生成（`python nc.py capture reach --report`）。",
        "> 判据：**发送函数是否被人调用**。发送函数 = 函数体里有",
        "> `SendMsg(proto_csmsg_MSG_ID.MSG_CS_<Name>` 的那个函数（名字任意，",
        "> 比如 `SendBuildingConstruct`）；它的调用点才算「客户端真的会发」。",
        "> 证据源：`analysis/decompiled/all/*.lua` 的调用点 + `feature_audit` 的实现等级。",
        "> 纯离线，不碰抓包字节。",
        "> 生成时间：%s" % cur,
        "",
        "## 口径",
        "",
        "- 已定义 CS 共 **%d** 条：`called`=%d · `dead`=%d · `native`=%d。"
        % (summary["cs_defined"],
           summary["reach"].get("called", 0),
           summary["reach"].get("dead", 0),
           summary["reach"].get("native", 0)),
        "- 实现等级分布：%s。" % json.dumps(summary["levels"], ensure_ascii=False),
        "- **真缺口（客户端会发 + 服务端 L1 空包）= %d 条**，其中玩家点得到"
        "（UI 入口有调用点）= **%d 条**，纯内部链路 = %d 条。"
        % (summary["gaps"], summary["gaps_ui_visible"],
           summary["gaps_internal_only"]),
        "- 这 %d 条再按「要不要动手」切：**真该补 = %d 条**；"
        "A 档零工作（SC 只有 ret+diff，空包与不实现等价）= %d 条；"
        "已声明边界（GM/死协议）= %d 条。"
        % (summary["gaps"], summary["gaps_to_build"],
           summary["gaps_zero_work"], summary["gaps_declared_boundary"]),
        "- 死协议（有发送函数但无人调用 / 已定性不实现，补了也没人调）= %d 条；"
        "原生层发送（Lua 侧无发送函数）= %d 条。"
        % (summary["dead"], summary["native"]),
        "",
        "说明：`called` 要求发送函数**在别处有调用点**，只定义不调用算 `dead`。",
        "只按 `CS_<Name>` 字面搜会漏掉一半协议 —— `BUILDING_Construct` 的入口叫",
        "`SendBuildingConstruct`，`ACTIVITY_Detail` 的调用点写作",
        "`GetNetwork(...):CS_ACTIVITY_Detail(...)`（前面是右括号）。",
        "`native` 不代表没人发 —— 10101 PING / 5001 FIGHT_Match 这类由原生层",
        "直接发，Lua 侧根本没有发送函数，只能真机抓包确认。",
        "",
        "## 真该补的缺口（按玩家可见度排序，前 40 条）",
        "",
        "| CS | 协议 | 模块 | UI 入口 | 总调用点 | 首个调用点 | triage |",
        "|---|---|---|---|---|---|---|",
    ]
    for x in work[:40]:
        out.append("| %d | %s | %s | %d | %d | %s | %s |" % (
            x["cs"], x["enum"] or "-", x["module"], x["n_ui_callers"],
            x["n_calls"], x["first_call"] or "-",
            ("`%s`" % x["triage_action"]) if x["triage_action"] else "-"))
    if not work:
        out.append("| — | 无 | — | 0 | 0 | — | — |")
    out += [
        "",
        "## 真缺口按模块分布（只算「真该补」）",
        "",
        "| 模块 | 条数 |",
        "|---|---|",
    ]
    for k, n in sorted(summary["gaps_by_module"].items(), key=lambda kv: -kv[1]):
        out.append("| %s | %d |" % (k, n))
    out += [
        "",
        "## 死协议（有封装但无调用点，不要为它写 handler）",
        "",
    ]
    if dead:
        out += ["| CS | 协议 | 模块 | 结论 |", "|---|---|---|---|"]
        for x in dead:
            out.append("| %d | %s | %s | 无调用点；确认被替代后写进 BOUNDARIES |"
                       % (x["cs"], x["enum"] or "-", x["module"]))
    else:
        out.append("（无）")
    out += [
        "",
        "## 原生层发送（Lua 无调用点，需真机抓包确认）",
        "",
    ]
    if native:
        out += ["| CS | 协议 | 模块 | 服务端等级 |", "|---|---|---|---|"]
        for x in native:
            out.append("| %d | %s | %s | %s |"
                       % (x["cs"], x["enum"] or "-", x["module"], x["level"]))
    else:
        out.append("（无）")
    out += [
        "",
        "## 纪律",
        "",
        "- 「客户端会发」只用调用点证明，不用「名字看着像会发」猜。",
        "- `declared-only` 不得进排期：补 handler 没有调用方，等于给死代码写实现。",
        "- `proto-only` 不得判死：原生层发送的命令要真机抓包才认。",
        "- 本清单与 `capture triage`（真值来源）互补：前者答「有没有人发」，",
        "  后者答「能发的东西拿什么值回」。",
        "",
    ]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="客户端可达性 × 服务端空包盘点")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--module", default=None)
    a = ap.parse_args(argv)
    rows, gaps, work, dead, native, summary = build(a.module)
    if a.report:
        os.makedirs(os.path.dirname(OUT_MD), exist_ok=True)
        with open(OUT_MD, "w", encoding="utf-8") as f:
            f.write(render(rows, gaps, work, dead, native, summary))
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "gaps": gaps, "work": work,
                       "dead": dead,
                       "native": native, "rows": rows}, f,
                      ensure_ascii=False, indent=1)
        print("[*] 报告 -> %s / %s"
              % (os.path.relpath(OUT_MD, ROOT), os.path.relpath(OUT_JSON, ROOT)))
    if a.json:
        print(json.dumps({"summary": summary,
                          "work": [{"cs": x["cs"], "enum": x["enum"],
                                    "module": x["module"],
                                    "n_ui_callers": x["n_ui_callers"],
                                    "n_calls": x["n_calls"]} for x in work]},
                         ensure_ascii=False))
        return 0
    print("[*] CS=%d · called=%d / dead=%d / native=%d"
          % (summary["cs_defined"], summary["reach"].get("called", 0),
             summary["dead"], summary["native"]))
    print("[*] 真缺口（会发+L1）= %d 条：玩家可见 %d / 纯内部 %d"
          % (summary["gaps"], summary["gaps_ui_visible"],
             summary["gaps_internal_only"]))
    print("[*] 其中真该补 = %d 条（零工作 %d / 已声明边界 %d）"
          % (summary["gaps_to_build"], summary["gaps_zero_work"],
             summary["gaps_declared_boundary"]))
    for x in work[:15]:
        print("    %-6d %-40s UI=%-2d calls=%-2d %s"
              % (x["cs"], x["enum"], x["n_ui_callers"], x["n_calls"],
                 x["first_call"] or "-"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
