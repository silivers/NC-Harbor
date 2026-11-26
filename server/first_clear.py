#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享首通去重域（P0-05，PLAYABLE_SERVER_ROADMAP §8）。

## 为什么需要它

33103 副本链用 ``battle_first_clear`` bucket（key=``stage:<stageId>``）去重，
30323 探索链用 ``sector_stage.stages[stageId].state`` 守卫。两条链的去重域互不相通，
同一个 stageId 各打一次就会各发一份首通奖励（🔴 双发风险）。

本模块把「首通是否发过奖励」收敛到 ProgressStore 的一个共享 claim key：

    first_clear:<stageId>

两条链在发奖前都先问一次 ``claim()``；首次返回 True，重放/迁移返回 False。
旧 ``battle_first_clear`` bucket、旧 ``sector_stage`` 通关位与
``sector_reward.first`` 私有领取位都会被 **seed 进共享域**，
老玩家绝不会因为这次并轨重新领到首通奖励。

## 硬边界

* 只登记「这份首通奖励已被认领」的事实；**不发货**（真发货仍由
  Backpack / LiveState 负责），不碰 resource.json。
* 只经 ``ProgressStore.claim`` 写 progress.json + ledger domain=progress；
  不改 progress_store.py，不写 sector_stage 等专用真相源（读旧数据做迁移除外）。
* 迁移是只读旧真相源 → seed 共享域；不删、不改旧真相源的任何字段。

用法::

    from first_clear import claim
    if claim(write_dir, stage_id, source="settle:33103"):
        ...  # 发首通奖励 + 补推 30012
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402

from progress_store import ProgressStore  # noqa: E402

__all__ = ["SHARED_PREFIX", "LEGACY_BUCKET", "SECTOR_FILE", "SECTOR_REWARD_FILE",
           "shared_key", "legacy_cleared", "claim", "is_claimed"]

SHARED_PREFIX = "first_clear:"
LEGACY_BUCKET = "battle_first_clear"     # feature_battle 旧去重桶（stage:<id>）
SECTOR_FILE = "sector_stage"             # live_state 关卡真相（stages.<id>.state）
SECTOR_REWARD_FILE = "sector_reward"     # feature_sector_reward 旧首通领取位


def shared_key(stage_id):
    """共享 claim key；stageId 统一归一成 int，避免 "1102" 与 1102 两份域。"""
    return "%s%d" % (SHARED_PREFIX, int(stage_id or 0))


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def legacy_cleared(write_dir, stage_id):
    """旧真相源是否已判过这一关首通（迁移用，只读）。

    命中任一即为旧数据：
      1. ``battle_first_clear.json`` 里有非空 ``stage:<id>``（33103 旧桶）；
      2. ``sector_stage.json`` 的 ``stages[<id>].state >= 1``（30323 旧通关位，
         state=1 通关未领奖 / state=2 已领奖，都算已首通）；
      3. ``sector_reward.json`` 的 ``first[<stageId>]`` 为真（30280 旧首通领取位）。
    """
    if not write_dir or int(stage_id or 0) <= 0:
        return False
    sid = int(stage_id)
    bucket = _read_json(_os.path.join(write_dir, LEGACY_BUCKET + ".json"))
    for k, v in bucket.items():
        if str(k) == "stage:%d" % sid and v not in (None, "", [], {}):
            return True
    sector = _read_json(_os.path.join(write_dir, SECTOR_FILE + ".json"))
    node = (sector.get("stages") or {}).get(str(sid))
    if isinstance(node, dict):
        try:
            if int(node.get("state") or 0) >= 1:
                return True
        except (TypeError, ValueError):
            pass
    reward = _read_json(_os.path.join(write_dir, SECTOR_REWARD_FILE + ".json"))
    if (reward.get("first") or {}).get(str(sid)):
        return True
    return False


def is_claimed(write_dir, stage_id):
    """只读：共享域是否已认领（自检/诊断用）。"""
    if not write_dir or int(stage_id or 0) <= 0:
        return False
    node = ProgressStore(write_dir).get(shared_key(stage_id))
    return isinstance(node, dict) and bool(node)


def claim(write_dir, stage_id, source="unknown"):
    """首通门禁：首次返回 True，重放/旧数据迁移返回 False。

    调用顺序要求：30323 链必须在 ``mark_cleared`` **写 sector_stage 之前**调用，
    否则本次刚写的通关位会被 ``legacy_cleared()`` 误判成「旧数据」→ 永远不发首通。
    """
    sid = int(stage_id or 0)
    if sid <= 0 or not write_dir:
        return False
    ps = ProgressStore(write_dir)
    key = shared_key(sid)
    # 旧数据 seed：用同一个 idem_key 先登记一次，后续 claim 自然是 replay → False。
    if legacy_cleared(write_dir, sid):
        ps.claim(key, "legacy", reason="first_clear_migrate",
                 source="migrate:legacy", idem_key=key)
    res = ps.claim(key, key, reason="first_clear",
                   source="first_clear:%s" % source, idem_key=key)
    return bool(res.changed and not res.replay)


if __name__ == "__main__":
    import tempfile
    import shutil
    _d = tempfile.mkdtemp(prefix="nc_first_clear_")
    try:
        assert claim(_d, 1102, source="selfcheck") is True
        assert claim(_d, 1102, source="selfcheck") is False
        assert is_claimed(_d, 1102)
        print("[*] first_clear 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
