#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""芯片（算法）词条 / 共鸣 本地演算 —— 配置表驱动 + 确定性 PRNG。

涵盖命令：
  CS_ATH_ReconsitutionExec(30729) -> SC_ATH_ReconsitutionExec(30730)  共鸣重构
  CS_ATH_AthOptimize(30712)       -> SC_ATH_AthOptimize(30713)        芯片优化

演算规则（取自真实客户端配置 ath_reconsitution / ath_affix_pool）：
  1. 按「锁定词条数 lock_num」取该档的 quality_weight，抽一个品质 quality；
  2. 在指定词条池 pool_id 里按权重（配置未提供池内权重，故等权）抽一个词条；
  3. 该词条的数值 = attribute_num[ qualityIndexDic[quality] ]；
  4. 组装成 RecoEntry{key=词条槽位, value=reconsitutionElem{id, quality}}。

⚠️ 这是**本地替代演算**，非官方芯片演算；详见 边界说明「数值演算方案选型」。
   - 品质权重（quality_weight）与词条数值（attribute_num）取自真实配置；
   - 但官方是否还有保底 / 去重 / 锁定过滤等附加规则未知，未还原；
   - 词条池内权重配置里没有，按等权抽取 —— 与官方分布不同。
"""
from .prng import SeededPRNG, domain_seed
from .config_table import load_json, pick_weighted_index, ConfigTableError

DEFAULT_POOL = "1"
DEFAULT_LOCK_NUM = 0
RECO_SLOTS = 4          # 芯片词条槽位数（配置未给出，按客户端常见 4 槽占位）


def reconsitution(lock_num, pool_id, table, account_seed=0, seq=0, slots=RECO_SLOTS):
    """共鸣重构：返回 [{"key":槽位, "value":{"id":词条id, "quality":品质}}, ...]。

    lock_num 决定品质权重表；pool_id 决定词条池。任一步失败返回空列表。
    """
    if slots <= 0:
        return []
    rec = (table.get("reconsitution") or {}).get(str(int(lock_num)))
    if rec is None:
        rec = (table.get("reconsitution") or {}).get(str(DEFAULT_LOCK_NUM))
    if not rec:
        return []
    quality = rec.get("quality") or []
    weights = rec.get("quality_weight") or []
    entries = (table.get("affix_pools") or {}).get(str(int(pool_id))) or \
        (table.get("affix_pools") or {}).get(DEFAULT_POOL)
    if not entries or not quality or len(quality) != len(weights):
        return []

    out = []
    try:
        for slot in range(slots):
            rng = SeededPRNG(domain_seed("chip", pool_id * 100 + slot, seq, account_seed))
            qi = pick_weighted_index(rng, weights)
            q = int(quality[qi])
            # 品质 -> attribute_num 下标
            idx_map = entries[0].get("qualityIndexDic") or {}
            e = entries[rng.randint(0, len(entries) - 1)] if len(entries) > 1 else entries[0]
            idx_map = e.get("qualityIndexDic") or idx_map
            ai = int(idx_map.get(str(q), qi))
            nums = e.get("attribute_num") or []
            if not nums:
                value = 0
            else:
                # 下标越界（配置缺高档数值）时收敛到最后一档，避免产出 0
                ai = max(0, min(ai, len(nums) - 1))
                value = int(nums[ai])
            out.append({"key": slot, "value": {"id": int(e.get("id", 0)), "quality": q,
                                               "num": value}})
        return out
    except (ConfigTableError, ValueError, IndexError):
        return []


def optimize(account_seed=0, seq=0):
    """芯片优化：恒返回成功（本地替代，不做失败/消耗判定）。

    SC_ATH_AthOptimize{ret, failure, result}。官方有成功率与失败保护逻辑，
    此处一律 result=true / failure=0 —— 属本地简化，非官方数值。
    """
    return {"ret": 0, "failure": 0, "result": True}
