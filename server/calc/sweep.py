#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关卡扫荡收益 本地演算 —— 配置表驱动（sector_stage / material_dungeon）。

涵盖命令：
  CS_Dungeon_Quick(33113)       -> SC_Dungeon_Quick(33114)       普通关卡扫荡
  CS_DailyDungeon_Quick(33111)  -> SC_DailyDungeon_Quick(33112)  日常副本一键扫荡

演算规则（取自真实客户端配置）：
  - 关卡扫荡：以 sector_stage 的**首通奖励**（first_reward_ids / first_reward_nums）
    为基础，乘以扫荡次数 time，得到 rewards（map<itemId, num>）；
  - 日常副本：按 moduleId 匹配 material_dungeon 的 dungeon_type（匹配不到则按 id），
    取其 stage_id 列表里各关卡的首通奖励合并为 commonRewards。

⚠️ 这是**本地替代演算**，非官方扫荡收益：
   - 奖励 id/数量取自真实配置，但官方扫荡还有掉落倍率、额外随机掉落、
     双倍活动加成等规则，均未还原；
   - 首通奖励被当作「每次扫荡都产出」，官方首通只给一次 —— 属本地简化。
"""
from .prng import SeededPRNG, domain_seed

DEFAULT_TIMES = 1
MAX_TIMES = 20


def _stage_rewards(table, stage_id, times=1):
    """取某关卡首通奖励 × times，返回 [(id, num), ...]。"""
    st = (table.get("stages") or {}).get(str(int(stage_id)))
    if not st:
        return []
    ids = st.get("first_reward_ids") or []
    nums = st.get("first_reward_nums") or []
    out = []
    for i, rid in enumerate(ids):
        n = int(nums[i]) if i < len(nums) else 1
        if n > 0:
            out.append((int(rid), n * max(1, int(times))))
    return out


def dungeon_quick(dungeon_id, times=DEFAULT_TIMES, table=None, account_seed=0, seq=0):
    """CS_Dungeon_Quick -> 返回 [(itemId, num), ...]。

    dungeonId 优先当 sector_stage id；查不到则当 material_dungeon id，
    用其 stage_id[0] 再查。times 上限 MAX_TIMES 防刷。
    """
    if not table:
        return []
    times = max(1, min(int(times or DEFAULT_TIMES), MAX_TIMES))
    rw = _stage_rewards(table, dungeon_id, times)
    if rw:
        return rw
    dg = (table.get("dungeons") or {}).get(str(int(dungeon_id)))
    if dg:
        for sid in (dg.get("stage_id") or []):
            rw = _stage_rewards(table, sid, times)
            if rw:
                return rw
    return []


def daily_quick(module_id, table=None, account_seed=0, seq=0):
    """CS_DailyDungeon_Quick -> 返回 [[(itemId, num), ...], ...]（每个副本一组）。

    moduleId 按 material_dungeon.dungeon_type 匹配；匹配不到再按 id 精确匹配。
    """
    if not table:
        return []
    dungeons = table.get("dungeons") or {}
    mid = str(int(module_id))
    hits = [d for d in dungeons.values() if str(d.get("dungeon_type")) == mid]
    if not hits:
        d = dungeons.get(mid)
        hits = [d] if d else []
    out = []
    for d in hits:
        merged = {}
        for sid in (d.get("stage_id") or []):
            for rid, num in _stage_rewards(table, sid, 1):
                merged[rid] = merged.get(rid, 0) + num
        if merged:
            out.append(sorted(merged.items()))
    return out
