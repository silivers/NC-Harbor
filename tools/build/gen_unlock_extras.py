#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把「活动」与「卡池」的真实配置数据合并进 unlock_data.json（全解锁数据源）。

设计：gen_unlock_data.py 的英雄/皮肤/剧情等抽取依赖 lupa，当前环境无 lupa，
重跑会清空这些已生成字段。本脚本**只增量合并**新字段，不触碰既有字段：

  - activity_ids      <- LuaConfigs.activity.lua（全部活动 id，id>0）
  - lottery_pool_ids  <- LuaConfigs.lottery.lua（全部抽卡池 id）
  - lottery_pools     <- 同上（pool_id -> [reward_id,...]，供前端/注入参考）

用法:
  python gen_unlock_extras.py [--unlock unlock_data.json]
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
ACTIVITY = os.path.join(CONFIGS, "LuaConfigs.activity.lua")
LOTTERY = os.path.join(CONFIGS, "LuaConfigs.lottery.lua")

sys.path.insert(0, HERE)
from lua_table import activity_ids_from, lottery_pools_from


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--unlock", default=os.path.join(HERE, "unlock_data.json"))
    args = ap.parse_args()

    if not os.path.exists(args.unlock):
        sys.exit("[!] 找不到 unlock_data.json: " + args.unlock)
    with open(args.unlock, "r", encoding="utf-8") as f:
        data = json.load(f)

    added = []
    if os.path.exists(ACTIVITY):
        aids = activity_ids_from(ACTIVITY)
        data["activity_ids"] = aids
        added.append(f"activity_ids={len(aids)}")
    else:
        print("[!] 找不到 activity.lua，跳过活动")

    if os.path.exists(LOTTERY):
        pids, pools = lottery_pools_from(LOTTERY)
        data["lottery_pool_ids"] = sorted(pids, key=lambda x: int(x))
        # 仅保留非空池，避免文件过大
        data["lottery_pools"] = {str(k): v for k, v in pools.items() if v}
        added.append(f"lottery_pool_ids={len(pids)}")
    else:
        print("[!] 找不到 lottery.lua，跳过卡池")

    with open(args.unlock, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("[*] 已合并: " + " | ".join(added))
    print(f"[*] 写入 {args.unlock}")


if __name__ == "__main__":
    main()
