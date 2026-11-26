#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿舍舒适度 / 建筑（科技）加成 本地演算 —— 配置表驱动。

数据来源（真实客户端配置）：
  - dorm_comfort          ：舒适度档位 -> 阈值 / 加成 logic+para / 领取奖励
  - oasis_building_level  ：建筑各等级 -> 加成 logic+para1/2/3（含科技类建筑）
  - building_buff         ：buff id -> 文案（仅展示用）

涵盖命令：
  CS_DORM_PickConfortRewards(30841) -> SC_DORM_PickConfortRewards(30842)

⚠️ 这是**本地替代演算**，非官方加成结算；详见 边界说明：
   - 档位阈值、加成参数（logic/para）、奖励 id/数量均取自真实配置；
   - 但「当前舒适度」由服务端按本地规则给出（默认取最高档以便全奖励可领），
     不是客户端真实累计值；
   - 加成如何作用到战斗/产出由客户端自行计算，服务端不下发加成数值 ——
     本模块产出的 buff 仅用于日志与 Web 面板查询，不宣称影响官方数值。
"""


def comfort_level_of(comfort, table):
    """给定舒适度返回已达档位 dict（取 comfort 阈值 <= 给定值的最后一档）。"""
    levels = (table or {}).get("comfort_levels") or []
    cur = None
    for lv in sorted(levels, key=lambda x: x.get("level", 0)):
        if int(comfort or 0) >= int(lv.get("comfort", 0)):
            cur = lv
    return cur


def max_comfort_level(table):
    """返回配置里的最高舒适档（本地默认「当前舒适度」取此档）。"""
    levels = (table or {}).get("comfort_levels") or []
    if not levels:
        return None
    return max(levels, key=lambda x: x.get("level", 0))


def comfort_level_by_id(level, table):
    """按档位 level（CS_DORM_PickConfortRewards.id，客户端传的就是它）取档位 dict。

    与 `comfort_level_of(comfort, ...)` 的区别：后者由舒适度阈值反推，用于
    「当前舒适度」演算；本函数直接按配置里的 level 主键取，用于领奖时
    「发哪个档的奖励」必须与客户端弹窗的 comfortLevelCfg.rewardIds 同档。
    """
    levels = (table or {}).get("comfort_levels") or []
    for lv in levels:
        if int(lv.get("level", 0)) == int(level):
            return lv
    return None


def comfort_rewards(comfort, table):
    """返回 (档位 dict, [(itemId, num), ...])；无配置时返回 (None, [])。"""
    lv = comfort_level_of(comfort, table)
    if not lv:
        return None, []
    ids = lv.get("rewardIds") or []
    nums = lv.get("rewardNums") or []
    out = [(int(ids[i]), int(nums[i]) if i < len(nums) else 1)
           for i in range(min(len(ids), len(nums)))]
    return lv, out


def comfort_buffs(comfort, table):
    """返回该舒适档的加成参数 [{logic, para1, para2, para3}, ...]（按索引对齐）。"""
    lv = comfort_level_of(comfort, table)
    if not lv:
        return []
    logic = lv.get("logic") or []
    out = []
    for i, lg in enumerate(logic):
        out.append({
            "logic": int(lg),
            "para1": lv.get("para1", [])[i] if i < len(lv.get("para1", [])) else 0,
            "para2": lv.get("para2", [])[i] if i < len(lv.get("para2", [])) else 0,
            "para3": lv.get("para3", [])[i] if i < len(lv.get("para3", [])) else 0,
        })
    return out


def building_buffs(build_id, level, table):
    """返回某建筑某等级的加成参数列表；查不到返回 []。

    level 为 1-based，对应 oasis_building_level[build_id] 的下标。
    """
    lv = ((table or {}).get("building_levels") or {}).get(str(int(build_id)))
    if not lv:
        return []
    i = max(1, int(level or 1)) - 1
    if i >= len(lv):
        return []
    e = lv[i]
    return [{
        "logic": lg,
        "para1": e.get("para1", [])[j] if j < len(e.get("para1", [])) else 0,
        "para2": e.get("para2", [])[j] if j < len(e.get("para2", [])) else 0,
        "para3": e.get("para3", [])[j] if j < len(e.get("para3", [])) else 0,
    } for j, lg in enumerate(e.get("logic") or [])]
