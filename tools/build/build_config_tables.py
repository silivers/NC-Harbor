#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建「服务端本地配置表快照」——把解包产物一次性规范化成自包含数据。

用法（在有解包资源的机器上，仅**构建时**需要 analysis/decompiled/）：
    python tools/build/build_config_tables.py
    python tools/build/build_config_tables.py --source <解包配置目录>
    python tools/build/build_config_tables.py --check          # 不重建，只校验现有快照

产物（全部落在 server/data/，随仓库入库，运行时零外部依赖）：
    config_tables.json.gz          622 张 LuaConfigs 全量（gzip JSON，约 1.5 MB）
    config_tables_manifest.json    全量清单 + 服务端可用性分级 + 判定依据

纪律：
  - 只导**静态官方配置**（游戏内公开数值），不含账号数据、抓包字节、原始 APK。
  - 运行时一律经 config_tables.py 读 server/data/，禁止映射到 analysis/ 解包目录。
  - 解包源可缺失：有快照就能跑服务端；缺源时 --check 仍可完整自检。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import glob
import gzip
import json
import os
import re
import sys
import time

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
DATA = os.path.join(HERE, "data")
SNAPSHOT = os.path.join(DATA, "config_tables.json.gz")
MANIFEST = os.path.join(DATA, "config_tables_manifest.json")
DEFAULT_SOURCE = os.path.join(os.path.dirname(HERE), "analysis", "decompiled", "configs")

sys.path.insert(0, HERE)
from lua_table import load_bound  # noqa: E402

PREFIX = "LuaConfigs."

# ---- 服务端源码实际引用过的表（自动扫描，避免人工清单漂移） ----
# 2026-11-15 修扫描盲区：旧版只认 ``LuaConfigs.<表名>`` 字面量，而 9161097 之后
# 的折算链路一律走访问层 ``config_tables.get("X")`` / ``CT.get`` / ``CFG.get`` /
# ``_cfg().get`` 与 ``proto_view("X")`` —— 这些表已被真实消费，manifest 却仍标
# B（reason 还写着「尚无消费点」）。三种形态一起认，分级才与代码事实一致。
_REF_RE = re.compile(r"LuaConfigs\.([a-z0-9_]+)", re.I)
_GET_RE = re.compile(
    r"(?:config_tables|CT|CFG|ct|_cfg\(\))\.get\(\s*[\"']([a-z0-9_]+)[\"']", re.I)
_VIEW_RE = re.compile(r"proto_view\(\s*[\"']([a-z0-9_]+)[\"']", re.I)
_REF_PATTERNS = (_REF_RE, _GET_RE, _VIEW_RE)

# ---- 客户端专属：服务端不会下发，也不该进应答 ----
CLIENT_ONLY = re.compile(
    r"(_text|_lang|_lang_|lang_|text_|^text|audio|voice|sound|font|"
    r"lobby_effect|timeline|float_text|model_|bindpoint|effect|特效|"
    r"ui_|_ui|icon|atlas|prefab|animation|anim_|shader|particle|"
    r"professor_sex|character_switch|interact_icon|dialogue|avg_text|"
    r"story_text|battle_.*(show|action|behavior|numfactor|spec|manual)|"
    r"camera|scene_|weather|postprocess)", re.I)

# ---- 服务端可折算使用：官方数值源，需按 proto 字段映射 ----
SERVER_USEFUL = re.compile(
    r"(^activity|activity_|^act_|^active|^task|task_|_task|quest|"
    r"reward|award|drop|_bp|pool|prob|lottery|gacha|rate|shop|purchase|"
    r"mall|^item|^hero|hero_|unit|skill|sector|stage|dungeon|chapter|"
    r"sign|checkin|handbook|archive|illustrat|collection|chip|suit|"
    r"weapon|equip|training|guide|friendship|sweep|exploration|"
    r"weekly|daily|achievement|level|exp|coin|currency|package)", re.I)

DOMAIN_RULES = [
    ("活动主表/玩法", r"(^activity|activity_|^act_|^active)"),
    ("任务链", r"(task|quest|training)"),
    ("奖励表", r"(reward|award|drop|_bp|sign)"),
    ("概率/卡池", r"(pool|prob|lottery|gacha|rate)"),
    ("商店/付费", r"(shop|purchase|mall|package|pay)"),
    ("剧情/文本", r"(story|avg|text|lang|dialogue)"),
    ("角色/养成", r"(hero|unit|skill|chip|suit|weapon|equip|friendship)"),
    ("关卡/场景", r"(sector|stage|dungeon|chapter|exploration|map)"),
    ("道具/资源", r"(^item|item_|coin|currency|exp|level)"),
    ("音频/表现", r"(audio|voice|sound|effect|timeline|model|anim)"),
    ("战斗计算", r"(battle|fight|pvp|warchess|buff)"),
    ("系统/其他", r".*"),
]


def domain_of(name):
    for label, pat in DOMAIN_RULES:
        if re.search(pat, name):
            return label
    return "系统/其他"


def referenced_tables():
    """扫 server/**/*.py 的三种配置表引用形态，返回 {表名: [文件名]}。

    只扫 ``server/``（L1 运行时），不进 ``tools/``/``analysis/``：后者是构建与
    分析脚本，命中了也不代表服务端运行时真的会下发这张表。
    """
    refs = {}
    for p in sorted(glob.glob(os.path.join(HERE, "**", "*.py"), recursive=True)):
        if "__pycache__" in p:
            continue
        txt = open(p, "r", encoding="utf-8", errors="replace").read()
        names = set()
        for pat in _REF_PATTERNS:
            names.update(pat.findall(txt))
        for name in names:
            refs.setdefault(name, []).append(os.path.basename(p))
    return refs


def classify(name, refs):
    if name in refs:
        return "A", "服务端源码已引用（%s）" % ",".join(sorted(refs[name])[:3])
    if CLIENT_ONLY.search(name):
        return "C", "客户端表现/文案/UI 资源，服务端协议无对应下发字段"
    if SERVER_USEFUL.search(name):
        return "B", "官方静态数值，服务端可按 proto 字段折算进应答（尚无消费点）"
    return "C", "未识别为服务端数值域，保守判为客户端专属/暂不使用"


def source_inventory():
    root = os.path.dirname(HERE)
    analysis = os.path.join(root, "analysis")
    items = {}
    for key, path, pattern in [
        ("decompiled_lua", os.path.join(analysis, "decompiled", "configs"),
         "LuaConfigs.*.lua"),
        ("extracted_lua", os.path.join(analysis, "extracted", "configs"),
         "LuaConfigs.*.lua"),
        ("protobuf_descriptors", os.path.join(analysis, "extracted", "pb"), "*.pb"),
        ("csharp_tables", os.path.join(analysis, "extracted", "tables"), "*"),
    ]:
        files = glob.glob(os.path.join(path, pattern)) if os.path.isdir(path) else []
        items[key] = {
            "path": os.path.relpath(path, root).replace("\\", "/"),
            "count": len([f for f in files if os.path.isfile(f)]),
            "tracked_by_git": False,
            "note": "解包原始产物，被 .gitignore 排除，仅构建时用",
        }
    return items


def build(source):
    files = sorted(glob.glob(os.path.join(source, PREFIX + "*.lua")))
    if not files:
        raise SystemExit("[x] 解包源无 LuaConfigs.*.lua：%s\n"
                         "    已有快照可直接使用，无需重建（--check 可自检）" % source)
    refs = referenced_tables()
    data, meta, errors = {}, {}, []
    t0 = time.time()
    for p in files:
        name = os.path.basename(p)[len(PREFIX):-4]
        try:
            val = load_bound(p)
        except Exception as e:
            errors.append({"table": name, "error": str(e)[:120]})
            continue
        if val is None:
            errors.append({"table": name, "error": "parse returned None"})
            continue
        payload = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
        data[name] = val
        tier, reason = classify(name, refs)
        fields = []
        if isinstance(val, dict):
            fields = sorted({k for v in val.values() if isinstance(v, dict)
                             for k in v})[:16]
        elif isinstance(val, list):
            fields = sorted({k for v in val if isinstance(v, dict) for k in v})[:16]
        meta[name] = {
            "domain": domain_of(name), "tier": tier, "reason": reason,
            "records": len(val) if hasattr(val, "__len__") else 0,
            "bytes": len(payload.encode("utf-8")),
            "fields": fields,
            "shape": type(val).__name__,
        }
    tiers = {"A": [], "B": [], "C": []}
    for n, m in meta.items():
        tiers[m["tier"]].append(n)
    manifest = {
        "_NOTICE": "客户端资源解包得到的静态官方配置（公开数值）；不含账号数据/抓包字节。"
                   "运行时只读 server/data/，禁止依赖 analysis/ 解包目录。",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": os.path.relpath(source, os.path.dirname(HERE)).replace("\\", "/")
                  if os.path.exists(source) else source,
        "snapshot": "server/data/config_tables.json.gz",
        "runtime_api": "server/config_tables.py  ->  get(name) / available() / tables(tier=)",
        "tiers": {
            "A": "服务端直接可用：源码已有消费点或快照已折算（可直接填应答）",
            "B": "服务端可折算使用：官方数值源，按 proto 字段映射后可用（待接入）",
            "C": "客户端专属/暂不使用：表现、文案、UI、音频等，服务端协议无对应字段",
        },
        "counts": {
            "source_files": len(files),
            "parsed": len(data), "parse_errors": len(errors),
            "A": len(tiers["A"]), "B": len(tiers["B"]), "C": len(tiers["C"]),
            "total_records": sum(m["records"] for m in meta.values()),
        },
        "source_assets": source_inventory(),
        "parse_errors": errors,
        "tables": meta,
        "tier_lists": {k: sorted(v) for k, v in tiers.items()},
    }
    os.makedirs(DATA, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(SNAPSHOT, "wb") as f:
        f.write(gzip.compress(raw, 9))
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    print("[*] 解析 %d/%d 张，%.1fs" % (len(data), len(files), time.time() - t0))
    print("[*] 快照 %.2f MB -> gzip %.2f MB" %
          (len(raw) / 1048576, os.path.getsize(SNAPSHOT) / 1048576))
    print("[*] 分级 A(直接可用)=%d B(可折算)=%d C(客户端专属)=%d" %
          (len(tiers["A"]), len(tiers["B"]), len(tiers["C"])))
    print("[*] manifest -> %s" % os.path.relpath(MANIFEST, os.path.dirname(HERE)))


def check():
    if not (os.path.exists(SNAPSHOT) and os.path.exists(MANIFEST)):
        raise SystemExit("[x] 缺少服务端本地快照，请先跑 build_config_tables.py")
    with gzip.open(SNAPSHOT, "rt", encoding="utf-8") as f:
        data = json.load(f)
    m = json.load(open(MANIFEST, encoding="utf-8"))
    assert len(data) == m["counts"]["parsed"], "表数量不一致"
    assert set(data) == set(m["tables"]), "manifest 与快照表名不一致"
    for probe in ("activity", "task", "item", "sector_stage", "story_avg",
                  "sign_activity", "lottery_reward_pool"):
        assert probe in data, "缺少关键表 " + probe
    print("[OK] 快照自包含：%d 张表 / %d 条记录 / A=%d B=%d C=%d" %
          (len(data), m["counts"]["total_records"], m["counts"]["A"],
           m["counts"]["B"], m["counts"]["C"]))
    print("[OK] 关键表可读：activity=%d task=%d item=%d sector_stage=%d" %
          (len(data["activity"]), len(data["task"]), len(data["item"]),
           len(data["sector_stage"])))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", default=DEFAULT_SOURCE, help="解包配置目录（仅构建时用）")
    ap.add_argument("--check", action="store_true", help="只校验现有快照，不重建")
    a = ap.parse_args()
    if a.check:
        check()
    else:
        build(a.source)
        check()


if __name__ == "__main__":
    main()
