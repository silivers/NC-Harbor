#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端功能缺口审计（静态）：把「协议命令表」对齐到「服务端实现等级」。

目的：为服务端功能补全排优先级 —— 回答"客户端会发哪些请求、我们目前只会回空包"。

输出三个等级（从强到弱）：
  L3 专用逻辑   代码里有显式分支（nc_handlers if cmd_id / DOMAIN_CALC_ROUTES /
                write_handlers 路由表 / lottery 本地演算 / 探索战场），有真实数据或落盘
  L2 状态应答   配对 SC 在 state/sections.json 里有分片（P3 从存档实时编码）
  L1 空包兜底   只有 proto 定义，回 ret=0 的空消息（客户端不崩，但界面空/不可操作）
  L0 未定义     协议表里没有该消息（基本不会发生）

用法：
    py -3.13 tools/ops/feature_audit.py                # 打印模块汇总
    py -3.13 tools/ops/feature_audit.py --detail LOTTERY   # 看某模块逐条明细
    py -3.13 tools/ops/feature_audit.py --json > out.json
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import json
import os
import re
import sys

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.dirname(HERE)

CMDMAP = os.path.join(HERE, "data", "cmdmap.json")
SECTIONS = os.path.join(HERE, "state", "sections.json")

HANDLER_FILES = ["nc_handlers.py", "write_handlers.py", "domain_handlers.py",
                 "read_handlers.py", "exploration.py", "recharge.py",
                 "lottery_handler.py", "story_handler.py", "archive_handler.py",
                 "activity_handler.py", "activity_single.py", "unlock_inject.py",
                 # ⚠️ 2026-11-16 补：四域演算路由 `DOMAIN_CALC_ROUTES` 定义在这里，
                 # 而 domain_handlers.py 里那三个命令号**只出现在注释/docstring 里**
                 # （会被 _strip_noncode 剥掉）⇒ 30729/30712/33113 明明实现完整、
                 # nc_dispatch 也真的在按 DOMAIN_CALC_ROUTES 分派，却一直被误判成
                 # L1 空包。这个文件里能命中 5 位正则的只有 DOMAIN_CALC_ROUTES 的键
                 # 与 LOGIN_CMDS（均真实实现），不会带进假绿。
                 "nc_common.py",
                 # 2026-11-16 补：假充值 20003 与免费充值 10105 归一在
                 # nc_recharge._fake_recharge，分派在 nc_dispatch 用
                 # nc_recharge.FAKE_RECHARGE_CMDS；此前「10105」只出现在
                 # docstring（会被 _strip_noncode 剥掉），文件又不在清单里 =>
                 # 完整实现被判 L1。该文件代码命中：20003/10103/30012/86400
                 # + 新增常量 10105，逐条核对均为真实现或非命令号（86400 秒）。
                 "nc_recharge.py",
                 # 2026-11-21 补：整页构造层 `page_handlers.py` 是读类页面协议的
                 # 第四真值源（writers → StateReplier 分片 → page_handlers → 空包），
                 # 分派接在 nc_login._state_reply 里。此前不在清单 ⇒ 35101
                 # （11-19 已由 build_rank_detail 实现、真机可见排名条）一直被误判
                 # L1 空包，差点重复实现。该文件代码只命中 30216/30902/35102
                 # 三个真实实现的 SC 号（无注释/docstring 假绿），纳入后
                 # 35101（配对 35102）由 L1 升 L3，口径与运行时一致。
                 "page_handlers.py"]
# ⚠️ 2026-11-11 修正：功能还原框架（feature_*.py）才是大量写类协议的真实落点。
# 旧清单漏了它们，把已实现的 30036/34527/30134/25150… 全误判成 L1 空包，
# 导致 FEATURE_GAPS §C「人形养成」看起来永远补不完。这里按目录自动纳入。
HANDLER_FILES += sorted(
    fn for fn in os.listdir(HERE)
    if fn.startswith("feature_") and fn.endswith(".py"))

# 代码里出现的 5 位命令号（10001~99999），只认这些形态：
#   if cmd_id == 30029 / if sc_cmd == 33702 / cmd_id in (33113, 33111)
#   ROUTES 字典键 "30029:" / DOMAIN_CALC_ROUTES 键 "33113:"
_CMD_RE = re.compile(r"\b(1\d{4}|[2-9]\d{4})\b")


def _module_of(proto_type):
    """CS_LOTTERY_ExecOnce -> LOTTERY；CS_ATH_Detail -> ATH。"""
    t = proto_type or ""
    for pre in ("CS_", "SC_"):
        if t.startswith(pre):
            t = t[len(pre):]
            break
    return t.split("_")[0] or "OTHER"


def _strip_noncode(text):
    """剥离 `#` 行注释与三引号 docstring，但**保留普通字符串字面量**。

    普通字符串里可能含合法命令号（如 write_handlers.TABLE 的 `"30606":`、
    REGISTRY.register 的 `"mail_claim"`），剥掉会漏报；而误报来源是文件头
    docstring / 行内注释里"顺带提到"的命令号（如 feature_dorm 注释里的 30817），
    必须剥掉。用 tokenize 区分：只跳过 COMMENT 与三引号 STRING。
    """
    try:
        import io
        import tokenize
        out = []
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.type == tokenize.STRING and tok.string[:3] in ('"""', "'''"):
                continue
            out.append(tok.string)
        return " ".join(out)
    except Exception:
        return text  # 退化：tokenize 失败（语法异常）就回退原文


def _collect_handler_cmds(cmds=None):
    """从 handler 源码里抽命令号集合（粗粒度：任何 5 位数字都算嫌疑）。

    为了不误报，只保留同时出现在 cmdmap 里的命令号。
    另：战斗协议 `C2S_FIGHT_*` 是 **4 位命令号**（如 5001），5 位正则永远
    匹配不到；这里按 cmdmap 里实际存在的 4 位 CS 单独扫描，避免把已实现的
    FIGHT 匹配误判成 L1（8 条里永远差 1 条）。
    """
    ids = set()
    files = []
    for fn in HANDLER_FILES:
        p = os.path.join(HERE, fn)
        if not os.path.exists(p):
            continue
        text = open(p, "r", encoding="utf-8", errors="replace").read()
        text = _strip_noncode(text)
        files.append(text)
        for m in _CMD_RE.finditer(text):
            ids.add(int(m.group(1)))
    if cmds:
        short_cs = {c["cmd_id"] for c in
                     (cmds["commands_main"] + cmds.get("commands_fight", []))
                     if c.get("direction") == "CS" and c["cmd_id"] < 10000}
        for cid in short_cs:
            pat = re.compile(r"\b%d\b" % cid)
            if any(pat.search(t) for t in files):
                ids.add(cid)
    return ids


def build():
    cmds = json.load(open(CMDMAP, encoding="utf-8"))
    all_cmds = cmds["commands_main"] + cmds.get("commands_fight", [])
    by_id = {c["cmd_id"]: c for c in all_cmds}
    sc_sections = set()
    if os.path.exists(SECTIONS):
        sc_sections = {int(k) for k in json.load(open(SECTIONS, encoding="utf-8")).keys()}

    handler_ids = _collect_handler_cmds(cmds) & set(by_id)

    rows = []
    for c in all_cmds:
        if c.get("direction") != "CS" or not c.get("defined"):
            continue
        cs = c["cmd_id"]
        mod = _module_of(c.get("proto_type"))
        paired = c.get("paired_sc") or [cs + 1]
        levels = []
        if cs in handler_ids or any(p in handler_ids for p in paired):
            levels.append("L3")
        if any(p in sc_sections for p in paired):
            levels.append("L2")
        if not levels:
            levels.append("L1")
        rows.append({
            "cs": cs,
            "enum": c.get("enum_name"),
            "proto": c.get("proto_type"),
            "module": mod,
            "paired_sc": paired,
            "level": levels[0],
            "all_levels": levels,
        })

    # 模块聚合
    mod = {}
    for r in rows:
        m = mod.setdefault(r["module"], {"total": 0, "L3": 0, "L2": 0, "L1": 0, "items": []})
        m["total"] += 1
        m[r["level"]] += 1
        m["items"].append(r)
    return {"total_cs": len(rows), "modules": mod, "rows": rows}


def main():
    rep = build()
    if "--json" in sys.argv:
        json.dump(rep, sys.stdout, ensure_ascii=False, indent=1)
        return 0

    detail = None
    if "--detail" in sys.argv:
        detail = sys.argv[sys.argv.index("--detail") + 1].upper()

    mods = rep["modules"]
    if detail:
        m = mods.get(detail)
        if not m:
            print("无此模块，可选：", " ".join(sorted(mods)))
            return 1
        print("%s：%d 条 CS" % (detail, m["total"]))
        for r in sorted(m["items"], key=lambda x: x["cs"]):
            print("  %-6d %-34s SC=%-18s %s" % (r["cs"], r["enum"], r["paired_sc"], r["level"]))
        return 0

    print("CS 命令总数（已定义）：%d" % rep["total_cs"])
    hdr = "%-18s %5s %5s %5s %5s   %s" % ("模块", "总数", "L3", "L2", "L1", "缺口率")
    print(hdr)
    print("-" * len(hdr))
    for name, m in sorted(mods.items(), key=lambda kv: -(kv[1]["L1"])):
        gap = m["L1"] / m["total"] * 100
        print("%-18s %5d %5d %5d %5d   %5.0f%%" % (name, m["total"], m["L3"], m["L2"], m["L1"], gap))
    total_l1 = sum(m["L1"] for m in mods.values())
    total_l3 = sum(m["L3"] for m in mods.values())
    total_l2 = sum(m["L2"] for m in mods.values())
    print("-" * len(hdr))
    print("%-18s %5d %5d %5d %5d   %5.0f%%" % ("合计", rep["total_cs"], total_l3, total_l2, total_l1,
                                              total_l1 / rep["total_cs"] * 100))
    return 0


if __name__ == "__main__":
    sys.exit(main())
