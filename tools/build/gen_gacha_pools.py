#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从客户端配置表生成「全卡池」抽卡配置 calc/gacha_pools.json。

数据源（两级映射，见 gacha_rewards.py 的说明）：
  LuaConfigs.lottery.lua            lottery_id -> {reward_id: reward_type}
  LuaConfigs.lottery_reward_pool.lua reward_type -> [{item_reward: 真实 item id}]

产出的每个条目 `id` 都是**真实 item id**（`ConfigData.item` 里能找到），
客户端 `GenLtrResult` 才不会再抛 `Can't find item, id = 401`。

⚠️ 诚实声明（与 BOUNDARIES.md 数值演算方案选型一致）：
  - 卡池 id、档位（reward_type）、候选物品 id 全部取自真实客户端配置；
  - **档位权重没有还原**：`lottery_para.prob` 的语义未从客户端反推出来，
    这里退化为「全池候选物品等概率」，`num=1` / `firstReward=false` 同样是占位；
  - 十连保底、首抽折扣、UP 概率、special select 均未还原。

用法:
  python gen_gacha_pools.py [--out calc/gacha_pools.json]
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
sys.path.insert(0, HERE)

from gacha_rewards import load_pools, CONFIGS      # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "calc", "gacha_pools.json"))
    ap.add_argument("--configs", default=CONFIGS)
    args = ap.parse_args()

    pools = load_pools(args.configs)
    print("[*] 从 lottery.lua + lottery_reward_pool.lua 抽到 %d 个卡池" % len(pools))

    out = {
        "_comment": ("⚠️ 本地替代抽卡池 —— 概率非官方。卡池 id(lottery_id)、档位"
                     "(reward_type)、候选物品 id(item_reward) 全部取自真实客户端配置；"
                     "但档位权重未还原（退化为全池候选等概率），num=1 亦为占位。"
                     "仅用于离线单机可玩，不宣称还原官方抽卡（见 BOUNDARIES.md）。"),
        "_source": "gen_gacha_pools.py <- LuaConfigs.lottery.lua + lottery_reward_pool.lua",
        "pools": {},
    }

    n_items = 0
    for pid in sorted(pools, key=lambda x: int(x)):
        tiers = pools[pid]
        entries, seen = [], set()
        for rtype in sorted(tiers):
            for iid in tiers[rtype]:
                n_items += 1
                if iid in seen:            # 同池同物品不重复出现（否则隐性加权重）
                    continue
                seen.add(iid)
                entries.append({"id": int(iid), "reward_type": int(rtype),
                                "weight": 1, "num": 1, "firstReward": False})
        if not entries:
            continue
        out["pools"][str(pid)] = {
            "name": "池 %s" % pid,
            "tiers": len(tiers),
            "entries": entries,
        }

    print("[*] 写出 %d 个非空卡池（候选条目 %d 条，去重后 %d 条）"
          % (len(out["pools"]), n_items,
             sum(len(p["entries"]) for p in out["pools"].values())))

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("[*] 已写入 %s" % args.out)


if __name__ == "__main__":
    main()
