#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从客户端配置表生成四域本地演算配置 —— B 方案「配置表驱动」的数据来源。

产出（均在 server/calc/ 下）：
  chip_tables.json     芯片词条 / 共鸣（重构 ath_reconsitution / ath_affix_pool…）
  sweep_tables.json    关卡扫荡收益（sector_stage / material_dungeon）
  explore_tables.json  探索掉落随机（exploration / exploration_type / treasure）
  dorm_tables.json     宿舍与建筑（科技）加成（dorm_comfort / oasis_building_level）

数据源：analysis/decompiled/configs/LuaConfigs.*.lua（反编译的真实客户端配置）。

⚠️ 诚实声明（与 BOUNDARIES.md「数值演算方案选型」一致）：
  这里抽取的**表结构与数值（权重、奖励 id/数量、加成参数）取自真实客户端配置**，
  但以下环节仍未还原官方逻辑，属本地替代：
    - 芯片：词条抽取用配置里的 quality_weight / attribute_num，但官方是否
      还有保底、去重、锁定过滤等附加规则未知；
    - 探索：chip_pool 里的值是「芯片池 id」，池 → 具体芯片 id 的二次映射
      未还原（不在已抽取的表里），故掉落只下发池 id；
    - 宿舍/科技：dorm_comfort 的奖励与加成参数是真实的，但「当前舒适度」
      由服务端按本地规则给出，非客户端真实累计值；
    - 扫荡：奖励取 sector_stage 的首通奖励，官方扫荡还有掉落倍率/额外随机
      掉落等未还原。
  仅用于离线单机可玩，不宣称还原官方数值。

用法:
  python gen_domain_tables.py [--out-dir calc]
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import sys
import json
import argparse

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
CONFIGS = os.path.join(HERE, "..", "analysis", "decompiled", "configs")

sys.path.insert(0, HERE)
from lua_table import load_bound  # noqa: E402

HONEST = ("⚠️ 本地替代演算配置 —— 结构与数值取自真实客户端 LuaConfigs，"
          "但演算规则（保底/去重/二次映射/倍率）未还原官方，详见 "
          "gen_domain_tables.py 头部声明与 BOUNDARIES.md。")


def _cfg(name):
    """读取一张配置表；缺失或解析失败返回 None（不抛）。"""
    p = os.path.join(CONFIGS, "LuaConfigs.%s.lua" % name)
    if not os.path.isfile(p):
        print("  [!] 缺失配置表: %s" % name)
        return None
    try:
        return load_bound(p)
    except Exception as e:
        print("  [!] 解析失败 %s: %s" % (name, e))
        return None


def _rows(t):
    """把配置表统一成 [(key, row_dict), ...]，跳过非 dict 行。"""
    out = []
    if isinstance(t, dict):
        items = t.items()
    elif isinstance(t, list):
        items = enumerate(t, 1)
    else:
        return out
    for k, v in items:
        if isinstance(v, dict):
            out.append((str(k), v))
    return out


def _ints(seq):
    """把序列安全转成 int 列表，跳过无法解析的元素（配置里有 '_' 之类占位）。"""
    out = []
    for x in seq or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 芯片
def gen_chip():
    print("[*] 芯片域 …")
    recons, pool, aflv, suit, eff, area, shard = (
        _cfg(n) for n in ("ath_reconsitution", "ath_affix_pool", "ath_affix_lv",
                          "ath_suit", "ath_efficiency", "ath_area", "ath_shard"))

    # 重构（共鸣）：lock_num -> {quality[], quality_weight[]}
    reconsitution = {}
    for k, r in _rows(recons):
        qw = _ints(r.get("quality_weight"))
        if not any(x > 0 for x in qw):
            continue
        reconsitution[k] = {
            "lock_num": _int(r.get("lock_num", k)),
            "quality": _ints(r.get("quality")),
            "quality_weight": qw,
        }

    # 词条池：pool_id -> [ {id, affix_para, affix_type, attribute_num[], qualityIndexDic} ]
    affix_pools = {}
    for _, r in _rows(pool):
        pid = r.get("pool_id")
        if pid is None:
            continue
        affix_pools.setdefault(str(_int(pid)), []).append({
            "id": _int(r.get("id")),
            "affix_para": r.get("affix_para"),
            "affix_type": r.get("affix_type"),
            "attribute_num": _ints(r.get("attribute_num")),
            "qualityIndexDic": {str(kk): _int(vv) for kk, vv in
                                (r.get("qualityIndexDic") or {}).items()},
        })

    doc = {
        "_comment": HONEST,
        "_source": "gen_domain_tables.py <- ath_reconsitution / ath_affix_pool / "
                   "ath_affix_lv / ath_suit / ath_efficiency / ath_area / ath_shard",
        "reconsitution": reconsitution,
        "affix_pools": affix_pools,
        "affix_lv": [r for _, r in _rows(aflv)],
        "efficiency": [r for _, r in _rows(eff)],
        "area": [r for _, r in _rows(area)],
        # ath_suit 每项是该套装的「件数档位列表」（2 件 / 3 件 …）
        "suit": {k: [x for x in v if isinstance(x, dict)]
                 for k, v in ((k, v) for k, v in
                              ((str(k2), v2) for k2, v2 in
                               (suit.items() if isinstance(suit, dict) else [])))
                 if isinstance(v, list)},
        "shard": {k: r for k, r in _rows(shard)},
    }
    print("    重构档 %d / 词条池 %d / 词条等级 %d / 套装 %d / 效率 %d"
          % (len(reconsitution), len(affix_pools), len(doc["affix_lv"]),
             len(doc["suit"]), len(doc["efficiency"])))
    return doc


# ---------------------------------------------------------------- 扫荡
def gen_sweep():
    print("[*] 扫荡域 …")
    stage, mat = _cfg("sector_stage"), _cfg("material_dungeon")

    stages = {}
    for k, r in _rows(stage):
        ids = _ints(r.get("first_reward_ids"))
        nums = _ints(r.get("first_reward_nums"))
        if not ids:
            continue
        stages[k] = {
            "id": _int(r.get("id", k)),
            "combat": r.get("combat"),
            "first_reward_ids": ids,
            "first_reward_nums": nums,
        }

    dungeons = {}
    for k, r in _rows(mat):
        dungeons[k] = {
            "id": _int(r.get("id", k)),
            "dungeon_type": r.get("dungeon_type"),
            "frequency_day": r.get("frequency_day"),
            "stage_id": _ints(r.get("stage_id")),
        }

    doc = {
        "_comment": HONEST,
        "_source": "gen_domain_tables.py <- sector_stage / material_dungeon",
        "stages": stages,
        "dungeons": dungeons,
    }
    print("    关卡 %d / 日常副本 %d" % (len(stages), len(dungeons)))
    return doc


# ---------------------------------------------------------------- 探索
def gen_explore():
    print("[*] 探索域 …")
    ex, etp, tre = (_cfg(n) for n in
                    ("exploration", "exploration_type", "exploration_treasure"))

    explorations = {}
    for k, r in _rows(ex):
        pool = _ints(r.get("chip_pool"))
        if not pool:
            continue
        explorations[k] = {
            "id": _int(r.get("id", k)),
            "chip_pool": pool,
            "map_logic": r.get("map_logic"),
            "scene_id": r.get("scene_id"),
        }

    types = {k: r for k, r in _rows(etp)}
    treasure = {k: r for k, r in _rows(tre)}

    doc = {
        "_comment": HONEST + " 注意：chip_pool 内是「芯片池 id」，"
                             "池 → 芯片 id 的二次映射未还原，掉落只下发池 id。",
        "_source": "gen_domain_tables.py <- exploration / exploration_type / "
                   "exploration_treasure",
        "explorations": explorations,
        "types": types,
        "treasure": treasure,
    }
    print("    探索条目 %d / 类型 %d / 宝箱 %d"
          % (len(explorations), len(types), len(treasure)))
    return doc


# ---------------------------------------------------------------- 宿舍 / 科技
def gen_dorm():
    print("[*] 宿舍·科技域 …")
    comfort, blv, bbuff = (_cfg(n) for n in
                           ("dorm_comfort", "oasis_building_level", "building_buff"))

    levels = []
    for _, r in _rows(comfort):
        levels.append({
            "level": _int(r.get("level")),
            "comfort": _int(r.get("comfort")),
            "logic": _ints(r.get("logic")),
            "para1": _ints(r.get("para1")),
            "para2": _ints(r.get("para2")),
            "para3": _ints(r.get("para3")),
            "rewardIds": _ints(r.get("rewardIds")),
            "rewardNums": _ints(r.get("rewardNums")),
        })
    levels.sort(key=lambda x: x["level"])

    # 建筑（含科技类建筑）等级 -> 加成 logic/para
    # oasis_building_level 的每项是「该建筑各等级的列表」，等级 = 下标
    building_levels = {}
    if isinstance(blv, dict):
        for k, v in blv.items():
            if not isinstance(v, list):
                continue
            ent = []
            for i, r in enumerate(v, 1):
                if not isinstance(r, dict):
                    continue
                ent.append({
                    "level": i,
                    "logic": _ints(r.get("logic")),
                    "para1": _ints(r.get("para1")),
                    "para2": _ints(r.get("para2")),
                    "para3": _ints(r.get("para3")),
                    "custom_logic": _ints(r.get("custom_logic")),
                })
            if ent:
                building_levels[str(k)] = ent

    buffs = {k: r for k, r in _rows(bbuff)}

    doc = {
        "_comment": HONEST,
        "_source": "gen_domain_tables.py <- dorm_comfort / oasis_building_level / "
                   "building_buff",
        "comfort_levels": levels,
        "building_levels": building_levels,
        "building_buff": buffs,
    }
    print("    舒适档 %d / 建筑 %d / buff 文案 %d"
          % (len(levels), len(building_levels), len(buffs)))
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=os.path.join(HERE, "calc"))
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    for fname, fn in (("chip_tables.json", gen_chip),
                      ("sweep_tables.json", gen_sweep),
                      ("explore_tables.json", gen_explore),
                      ("dorm_tables.json", gen_dorm)):
        doc = fn()
        p = os.path.join(args.out_dir, fname)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
        print("[*] 已写入 %s (%d B)" % (p, os.path.getsize(p)))


if __name__ == "__main__":
    main()
