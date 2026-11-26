#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抽卡（LOTTERY）本地演算逻辑 —— 配置表驱动 + 确定性 PRNG。

输入：pool_id、抽取次数 count、配置表、账号种子、抽取序号。
输出：LotteryElem 的 dict 列表：{"item": <id>, "num": <数量>, "firstReward": <bool>}。

⚠️ 这是**本地替代演算**，非官方抽卡；详见 边界说明「数值演算方案选型」。
"""
from .prng import SeededPRNG, lottery_seed
from .config_table import load_table, weighted_pick, pool_of, ConfigTableError

DEFAULT_POOL = "1"


def draw(pool_id, count, table, account_seed=0, draw_seq=0):
    """从 table['pools'][pool_id] 抽取 count 次，返回 LotteryElem dict 列表。

    任何配置/权重异常都返回空列表（由调用方决定兜底行为），不抛出。
    """
    if count <= 0:
        return []
    pool = pool_of(table, pool_id, DEFAULT_POOL)
    if not pool:
        return []
    entries = pool.get("entries") or []
    if not entries:
        return []
    try:
        rng = SeededPRNG(lottery_seed(pool_id, draw_seq, account_seed))
        out = []
        for _ in range(count):
            e = weighted_pick(rng, entries)
            out.append({
                "item": int(e.get("id", 0)),
                "num": int(e.get("num", 1)),
                "firstReward": bool(e.get("firstReward", False)),
            })
        return out
    except ConfigTableError:
        return []
