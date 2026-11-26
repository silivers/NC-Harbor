#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L1 缺口分类清单：把「195 个待补」拆成可执行的几类（纯离线）。

口径纠偏（2026-11-15）：
  ``CAPTURE_INDEX.md`` 写「L1 227 − 已采真值 32 = 195」，但那之后又有 25 条
  被实现升为 L3。当前 ``feature_audit`` 的 L1 是 **202**，与 11-15 的
  gap_truth 快照交集只剩 7 条 → ``202 − 7 = 195``。数值巧合，含义不同。
  本工具固定「当前 audit + 指定 truth 快照」，避免数字漂移。

分类依据（全部离线可读）：
  - ``feature_audit.build()`` 取当前 L1 与 paired_sc / module；
  - ``server/data/cmdmap.json`` + ``nc_registry.REG`` 反推 SC proto 字段；
  - ``analysis/code_restore_plan.json`` 的 A/B/C/D 难度档（按客户端消费字段）；
  - ``official_*_gap_truth.json`` 判断是否已采到官服真值。

动作分档：
  ``skip``（A 档：ret(+diff) 空包已等价，零工作量）、
  ``construct-from-truth``（已有官服 **SC 明文帧样本**，可直接照抄构造；
    仅 CS 出现、sc_seen=false 的不算 —— 那种没有真值可抄）、
  ``declare-boundary``（限时活动已过期/死协议，写进 BOUNDARIES 而不是编造）、
  ``capture``（探索局内 30403–30491 等需设备触发）、
  ``capture-or-config``（**兜底档**：未登记真值来源时的旧口径）、
  ``need-proto``（连 proto 都没有）。

真值来源（2026-11-15 细化，替代原来的「capture-or-config」含糊档）：
  42 条 ``capture-or-config`` 已逐条定性到 ``analysis/l1_truth_source.json``
  （附客户端 handler 位置 + 依据配置表），由此派生更精确的动作：

  ==================  ======================  ==============================
  truth_source        action                  meaning
  ==================  ======================  ==============================
  ``config``          ``build-from-config``   取值全在 config_tables，按表构造
  ``account``         ``build-from-account``  取值在本机存档，写 handler 拼 diff
  ``server-gen``      ``build-from-algorithm``服务端算（seed/抽卡/掉落），不需官服
  ``official``        ``capture-official``    官服全局他人数据（榜单），只能采样
  ``boundary``        ``declare-boundary``    GM/调试/官方 CDK/被替代的死协议
  ==================  ======================  ==============================

  判据不是「我觉得能推」，而是：客户端 handler 实际读哪些 ``msg.*`` 字段
  （``client_fields``）+ 该字段的数值源是否在 ``server/data/config_tables``
  或本地存档里。``official`` 一档必须显式承认「抓包只能采样、不能推算」。

产物落在 ``reports/``（入库的是统计与分类，不是抓包字节）。
用法::

    python nc.py capture triage            # 摘要
    python nc.py capture triage --json     # 机器可读
    python nc.py capture triage --report   # 生成 md + json 清单
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import glob
import json
import os
import re
import sys
from collections import Counter

ROOT = os.path.dirname(nc_bootstrap.SERVER)
SERVER = nc_bootstrap.SERVER
OUT_MD = os.path.join(nc_bootstrap.GENERATED, "l1_triage.md")
OUT_JSON = os.path.join(nc_bootstrap.GENERATED, "l1_triage.json")
TRUTH_SRC = os.path.join(ROOT, "analysis", "l1_truth_source.json")
MANIFEST = os.path.join(SERVER, "data", "config_tables_manifest.json")
sys.path.insert(0, SERVER)
sys.path.insert(0, os.path.join(nc_bootstrap.TOOLS, "ops"))

import feature_audit as FA  # noqa: E402
from nc_registry import REG  # noqa: E402
from google.protobuf import descriptor_pb2  # noqa: E402

# truth_source -> 落地的动作名（见模块 docstring 的对照表）
SOURCE_ACTION = {
    "config": "build-from-config",
    "account": "build-from-account",
    "server-gen": "build-from-algorithm",
    "official": "capture-official",
    "boundary": "declare-boundary",
}


def _plan_by_cs():
    p = os.path.join(ROOT, "analysis", "code_restore_plan.json")
    if not os.path.isfile(p):
        return {}
    d = json.load(open(p, encoding="utf-8"))
    out = {}
    for tier, items in (d.get("tiers") or {}).items():
        for it in items or []:
            try:
                cs = int(it["cmd"])
            except (KeyError, TypeError, ValueError):
                continue
            out.setdefault(cs, {"tier": tier,
                               "fields": it.get("fields") or [],
                               "has_corpus": bool(it.get("has_corpus"))})
    return out


def _truth_cs():
    hits = sorted(glob.glob(os.path.join(SERVER, "captures",
                                        "official_*_gap_truth.json")))
    if not hits:
        return set(), None
    p = hits[-1]
    d = json.load(open(p, encoding="utf-8"))
    out = set()
    cs_only = set()
    for k, v in (d.get("sampled_gaps") or {}).items():
        try:
            cs = int(k)
        except (TypeError, ValueError):
            continue
        # 2026-11-17：sampled_gaps 的 key 只表示「CS 在官服出现过」，
        # 不等于「采到了 SC 真值」。10106 客户端点击埋点 sc_seen=false /
        # sc_count=0，只有 CS 记录，却被 has_truth 算成「可直接构造」——
        # 假绿。construct-from-truth 必须有 SC 明文帧样本才成立。
        if isinstance(v, dict) and v.get("sc_seen") and v.get("sc_samples"):
            out.add(cs)
        else:
            cs_only.add(cs)
    return out, {"file": os.path.basename(p), "meta": d.get("meta") or {},
                 "sampled": len(out), "cs_only": sorted(cs_only)}


def _truth_source(cs):
    """取该 CS 的真值来源登记（``analysis/l1_truth_source.json``）。

    文件是**手工定性 + 机器校验**的产物：每条都记了客户端 handler 位置、
    实际消费的 ``msg.*`` 字段、以及依据的配置表名。这里只做读取，真实性由
    ``selftest_l1_truth_source.py`` 校验（表名存在、句柄存在、枚举合法）。
    未登记返回 None —— 落回 ``capture-or-config`` 兜底档，绝不默认「能推」。
    """
    d = _TRUTH_DOC
    if not d:
        return None
    return (d.get("rows") or {}).get(str(cs))


def _load_truth_doc():
    if not os.path.isfile(TRUTH_SRC):
        return {}
    try:
        with open(TRUTH_SRC, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # 损坏就当没有，别让清单工具整体崩
        print("[!] 真值来源登记读取失败: %s" % e)
        return {}


_TRUTH_DOC = _load_truth_doc()


def _config_tables():
    if not os.path.isfile(MANIFEST):
        return set()
    try:
        with open(MANIFEST, encoding="utf-8") as f:
            return set((json.load(f).get("tables") or {}).keys())
    except Exception:
        return set()


def validate_truth_doc(doc=None, tables=None, l1_cs=None):
    """校验真值来源登记表，返回问题清单（空 = 通过）。

    机器可查的三件事：
      1. ``source`` 必须在允许枚举里，且 ``why`` 不能为空（不许「我觉得」）；
      2. 引用的配置表必须真的存在于 ``config_tables_manifest.json``；
      3. 登记了 ``client`` 的，句柄文件必须存在且确实含该 ``SC_`` 函数
         （``client`` 为 None 只允许出现在 ``boundary``，即「客户端根本没有调用点」）。
    另加：登记的 CS 必须仍在当前 L1 里（否则清单过期，得重跑审计）。
    """
    doc = _TRUTH_DOC if doc is None else doc
    tables = _config_tables() if tables is None else tables
    problems = []
    rows = (doc or {}).get("rows") or {}
    names = (doc or {}).get("sources") or {}
    lua_dir = os.path.join(ROOT, "analysis", "decompiled", "all")
    cache = {}
    for cs, r in sorted(rows.items()):
        src = r.get("source")
        if src not in SOURCE_ACTION:
            problems.append("%s: source 非法 %r" % (cs, src))
        if not (r.get("why") or "").strip():
            problems.append("%s: why 为空（必须写清依据）" % cs)
        for t in r.get("tables") or []:
            if t not in tables:
                problems.append("%s: 配置表不存在 %r" % (cs, t))
        loc = r.get("client")
        if not loc:
            if src != "boundary":
                problems.append("%s: 非 boundary 却无客户端 handler 证据" % cs)
            continue
        fn, _, ln = loc.partition(":")
        p = os.path.join(lua_dir, fn)
        if not os.path.isfile(p):
            problems.append("%s: 客户端文件不存在 %s" % (cs, fn))
            continue
        if p not in cache:
            cache[p] = open(p, encoding="utf-8", errors="ignore").read()
        # 2026-11-17：少数协议 CS/SC 异名（如 10106 CLIENT_OP_SYNC →
        # SC_RECHARGE_SYNC），登记表可用 sc_name 显式指定 SC 名；缺省仍用 name。
        sc_name = r.get("sc_name") or r.get("name") or ""
        if not re.search(r"function\s+[\w\.:]*:\s*\w*SC_%s\s*\("
                         % re.escape(sc_name), cache[p]):
            problems.append("%s: %s 里找不到 SC_%s" % (cs, fn, sc_name))
    if l1_cs is not None:
        stale = sorted(int(c) for c in rows if int(c) not in l1_cs)
        if stale:
            problems.append("登记已过期（不在当前 L1）：%s" % stale[:8])
    return problems


def _sc_fields(sc):
    fq = REG.fq_of(sc)
    cls = REG.msg_class(fq) if fq else None
    if cls is None:
        return None, []
    try:
        fd = descriptor_pb2.DescriptorProto()
        cls().DESCRIPTOR.CopyToProto(fd)
        return fq, [(f.name, descriptor_pb2.FieldDescriptorProto.Type.Name(f.type))
                    for f in fd.field]
    except Exception:
        return fq, []


def build_rows():
    rep = FA.build()
    plan = _plan_by_cs()
    truth, truth_meta = _truth_cs()
    rows = []
    for r in rep["rows"]:
        if r.get("level") != "L1":
            continue
        cs = int(r["cs"])
        paired = r.get("paired_sc") or [cs + 1]
        sc = int(paired[0])
        fq, fields = _sc_fields(sc)
        pinfo = plan.get(cs) or {}
        tier = pinfo.get("tier")
        if not tier:
            names = [n for n, _t in fields]
            trivial = not names or set(names) <= {"ret", "syncUpdateDiff"}
            tier = "A" if trivial else "D"
        module = (r.get("module") or "").upper()
        has_truth = cs in truth
        ts = _truth_source(cs) or {}
        src = ts.get("source")
        if tier == "A":
            action = "skip"
        elif has_truth:
            action = "construct-from-truth"
        elif fq is None:
            action = "need-proto"
        elif src in SOURCE_ACTION:
            action = SOURCE_ACTION[src]
        elif module.startswith("ACTIVITY"):
            action = "declare-boundary"
        elif 30403 <= cs <= 30491:
            action = "capture"
        else:
            action = "capture-or-config"
        rows.append({
            "cs": cs, "sc": sc, "enum": r.get("enum"), "module": r.get("module"),
            "sc_fq": fq, "sc_fields": [n for n, _t in fields],
            "has_proto_shape": fq is not None,
            "difficulty_tier": tier,
            "client_consumer_fields": pinfo.get("fields") or [],
            "has_truth": has_truth,
            # 设备依赖只看 final action：build-from-config 之类不需要模拟器
            "needs_device_capture": action in ("capture", "capture-official",
                                               "capture-or-config"),
            "action": action,
            "truth_source": src,
            "truth_why": ts.get("why"),
            "truth_tables": ts.get("tables") or [],
            "client_handler": ts.get("client"),
            "client_fields": ts.get("client_fields") or [],
        })
    rows.sort(key=lambda x: (x["action"], x["module"] or "", x["cs"]))
    summary = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "audit": {"total_cs": rep["total_cs"], "l1": len(rows)},
        "truth_snapshot": truth_meta,
        "still_l1_with_truth": sum(1 for x in rows if x["has_truth"]),
        "unsampled_l1": sum(1 for x in rows if not x["has_truth"]),
        "actions": dict(Counter(x["action"] for x in rows)),
        "tiers": dict(Counter(x["difficulty_tier"] for x in rows)),
        "has_proto_shape": sum(1 for x in rows if x["has_proto_shape"]),
        "no_proto_shape": sum(1 for x in rows if not x["has_proto_shape"]),
        "truth_sources": dict(Counter(x["truth_source"] for x in rows
                                      if x["truth_source"])),
        "deviceless_work": sum(1 for x in rows
                               if x["action"] in ("build-from-config",
                                                  "build-from-account",
                                                  "build-from-algorithm")),
        "needs_device": sum(1 for x in rows if x["needs_device_capture"]),
    }
    return rows, summary


def render(rows, summary):
    out = [
        "# L1 缺口分类清单（自动生成）",
        "",
        "> 由 `tools/ops/gap_triage.py` 生成；依据 `feature_audit` + cmdmap/pb +",
        "> `analysis/code_restore_plan.json` + 官服 gap_truth 快照。纯离线。",
        "> 生成时间：%s" % summary["generated_at"],
        "",
        "## 口径",
        "",
        "- 当前 `feature_audit` L1 = **%d**（不是历史快照的 227）。"
        % summary["audit"]["l1"],
        "- 仍属 L1 且已采到官服真值 = %d；未采真值 = %d。"
        % (summary["still_l1_with_truth"], summary["unsampled_l1"]),
        "- 有 SC proto 形状 = %d；无形状 = %d。"
        % (summary["has_proto_shape"], summary["no_proto_shape"]),
        "- truth 快照：`%s`（sampled=%s，decoded_at=%s）。"
        % ((summary["truth_snapshot"] or {}).get("file", "none"),
           (summary["truth_snapshot"] or {}).get("sampled", 0),
           ((summary["truth_snapshot"] or {}).get("meta") or {}).get("decoded_at", "-")),
        "- 真值来源已登记 %d 条（`analysis/l1_truth_source.json`）：%s。"
        % (sum((summary.get("truth_sources") or {}).values()),
           ", ".join("%s=%d" % (k, v) for k, v in
                     sorted((summary.get("truth_sources") or {}).items(),
                            key=lambda x: -x[1])) or "none"),
        "- 其中**不需要模拟器**就能做的 = %d 条；必须上设备的 = %d 条。"
        % (summary.get("deviceless_work", 0), summary.get("needs_device", 0)),
        "",
        "## 动作分档",
        "",
        "| action | 条数 | 含义 |",
        "|---|---|---|",
    ]
    meaning = {
        "skip": "A 档：ret(+diff) 空包已等价，零工作量，不要铺人力",
        "construct-from-truth": "已有官服 SC 明文帧样本，可照抄补 handler + 落盘 + 自检（CS-only 不算）",
        "declare-boundary": "限时活动已过期/GM/调试/官方 CDK，写进 BOUNDARIES 不编造",
        "capture": "探索局内事件 30403–30491，需设备触发抓包",
        "capture-official": "官服全局他人数据（榜单），只能抓包采样，不可推算",
        "build-from-config": "取值全在 config_tables，按表构造 handler（无需设备）",
        "build-from-account": "取值在本机账号存档，写 handler 拼 diff（无需设备）",
        "build-from-algorithm": "服务端按算法/概率生成，不需官服真值（无需设备）",
        "capture-or-config": "兜底档：真值来源未登记，先补 l1_truth_source.json",
        "need-proto": "连 proto 定义都没有，先补 .pb/cmdmap",
    }
    for k, n in sorted(summary["actions"].items(), key=lambda x: -x[1]):
        out.append("| `%s` | %d | %s |" % (k, n, meaning.get(k, "")))
    out += [
        "",
        "难度档 A/B/C/D：`%s`（来自 code_restore_plan 的客户端消费字段分级）。"
        % json.dumps(summary["tiers"], ensure_ascii=False),
        "",
    ]

    # ---- 已登记真值来源的 42 条：逐条证据表 ----
    reg = [x for x in rows if x.get("truth_source")]
    if reg:
        out += [
            "## 已定性条目（真值来源 + 客户端证据）",
            "",
            "> 判据：客户端 handler 实际读哪些 `msg.*`，其数值源是否在",
            "> `server/data/config_tables` 或本机存档。`client_fields` 为空表示",
            "> handler 只做 `HandleDiff`/转交 UI（靠 diff 刷新，不靠 payload）。",
            "",
            "| CS | 协议 | source | action | 依据（配置表 / 说明） | 客户端 handler |",
            "|---|---|---|---|---|---|",
        ]
        for x in sorted(reg, key=lambda r: (r["truth_source"], r["cs"])):
            ev = ", ".join("`%s`" % t for t in x["truth_tables"])
            if ev and x["truth_why"]:
                ev += "；"
            ev += x["truth_why"] or ""
            ev = ev or "—"
            out.append("| %d | %s | `%s` | `%s` | %s | %s |" % (
                x["cs"], x["enum"] or x["sc_fq"] or "-", x["truth_source"],
                x["action"], ev, x["client_handler"] or "**无调用点**"))
        out.append("")

    # ---- 下次抓包目标清单 ----
    cap = [x for x in rows if x["action"] in ("capture", "capture-official")]
    out += [
        "## 下次上设备的抓包目标（%d 条）" % len(cap),
        "",
        "> 这一档的共同点：数值是**官服运行时产物**（他人排行/探索局内随机/全局分布），",
        "> 本地无法推算；抓包只能采样、不能反推公式。别在这里编造数值。",
        "",
    ]
    if cap:
        out += ["| CS | 协议 | action | 为什么必须抓 |", "|---|---|---|---|"]
        for x in cap:
            out.append("| %d | %s | `%s` | %s |" % (
                x["cs"], x["enum"] or "-", x["action"], x["truth_why"] or "—"))
        out.append("")
    else:
        out += ["（当前无）", ""]

    # ---- 可直接落地（不需模拟器） ----
    dev = [x for x in rows if x["action"] in ("build-from-config",
                                              "build-from-account",
                                              "build-from-algorithm")]
    out += [
        "## 无需模拟器即可落地（%d 条）" % len(dev),
        "",
        "| CS | 协议 | action | 依据 |",
        "|---|---|---|---|",
    ]
    for x in dev:
        ev = ", ".join("`%s`" % t for t in x["truth_tables"]) or "账号存档"
        out.append("| %d | %s | `%s` | %s |" % (
            x["cs"], x["enum"] or "-", x["action"], ev))
    out += [
        "",
        "## 纪律",
        "",
        "- 「有 proto 形状」≠「有可下发真值」；`has_truth=false` 的条目不得编造数值。",
        "- 真值来源登记只认三样证据：客户端 handler 位置、它读的 `msg.*` 字段、",
        "  该字段的数值源（配置表名或账号存档）。缺一样就留在 `capture-or-config`。",
        "- ACTIVITY 与 Activity 的大小写分裂已在 action 归一（统一转大写判定）。",
        "- 每次 `feature_audit` 变化都要重跑本工具，别沿用旧清单数字。",
        "",
    ]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="L1 缺口分类清单")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    rows, summary = build_rows()
    if a.report:
        os.makedirs(os.path.dirname(OUT_MD), exist_ok=True)
        with open(OUT_MD, "w", encoding="utf-8") as f:
            f.write(render(rows, summary))
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "rows": rows}, f,
                      ensure_ascii=False, indent=1)
        print("[*] 报告 -> %s / %s"
              % (os.path.relpath(OUT_MD, ROOT), os.path.relpath(OUT_JSON, ROOT)))
    if a.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False))
    else:
        print("[*] L1=%d · 已采真值仍 L1=%d · 未采真值=%d · 有 proto 形状=%d"
              % (summary["audit"]["l1"], summary["still_l1_with_truth"],
                 summary["unsampled_l1"], summary["has_proto_shape"]))
        for k, n in sorted(summary["actions"].items(), key=lambda x: -x[1]):
            print("    %-24s %d" % (k, n))
        ts = summary.get("truth_sources") or {}
        if ts:
            print("[*] 真值来源已登记 %d 条：%s"
                  % (sum(ts.values()),
                     " · ".join("%s=%d" % (k, v)
                                for k, v in sorted(ts.items(), key=lambda x: -x[1]))))
            print("    无需模拟器可做 = %d 条；必须上设备 = %d 条"
                  % (summary.get("deviceless_work", 0),
                     summary.get("needs_device", 0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
