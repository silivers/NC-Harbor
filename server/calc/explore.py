#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索掉落 本地演算 —— 配置表驱动 + 确定性 PRNG（exploration.chip_pool）。

涵盖命令：
  CS_EXPLORATION_Settle(30309) -> SC_EXPLORATION_Settle(30310)  探索结算

演算规则（取自真实客户端配置）：
  - 按 explorationId 取该探索的 chip_pool（真实芯片池 id 列表）；
  - 用确定性 PRNG 从中抽 drop_n 个（可重复），产出 rewards.rewards（map<池id, num>）。

⚠️ 这是**本地替代演算**，非官方探索掉落；详见 边界说明：
   - chip_pool 里的值是「芯片池 id」，而**池 → 具体芯片 id 的二次映射未还原**
     （该映射不在已抽取的 620 张表里），故下发的是池 id 而非芯片 id；
   - 掉落数量、是否首次通关等规则均按本地简化处理。
"""
from .prng import SeededPRNG, domain_seed

DEFAULT_DROPS = 1
MAX_DROPS = 5


def settle(exploration_id, table=None, account_seed=0, seq=0, drops=DEFAULT_DROPS):
    """返回 [(pool_id, num), ...] —— 探索掉落的芯片池与数量。

    查不到该探索或池为空时返回空列表（由调用方决定兜底）。
    """
    if not table:
        return []
    ex = (table.get("explorations") or {}).get(str(int(exploration_id)))
    if not ex:
        return []
    pool = [int(p) for p in (ex.get("chip_pool") or []) if isinstance(p, (int, float))]
    if not pool:
        return []
    n = max(1, min(int(drops or DEFAULT_DROPS), MAX_DROPS))
    rng = SeededPRNG(domain_seed("explore", exploration_id, seq, account_seed))
    counts = {}
    for _ in range(n):
        p = pool[rng.randint(0, len(pool) - 1)]
        counts[p] = counts.get(p, 0) + 1
    return sorted(counts.items())
