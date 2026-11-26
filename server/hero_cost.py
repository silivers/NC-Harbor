#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色养成消耗真值（升星 / 潜能）—— 配置驱动，**绝不白给**。

## 为什么需要这个模块

`30034 CS_HERO_AddStar` / `30044 CS_HERO_PotentialUpgrade` 原先的离线实现是
「上行报个 hero → 服务端 +1 星 / +1 潜能，不校验、不扣材料」。客户端因为本服
背包被 starter 塞到千万级，`AbleUpgradeStar()` / `AblePotential()` 全部放行，
表现就是**无成本无限升到封顶**。这不是"能玩"，是把养成主循环整个跳过了。

## 真值来源（客户端反编译 + 配表，逐条可核）

升星（`Game.PlayerData.Hero.HeroData`）：
- `StarNeedFrag()`      = `hero_rank[rank].upgrade_star_frag_cost`
- `GetHeroFragCount()`  = `背包[hero_data[hero].fragment].count`
- `StarNeedCurrencyNum()` = `hero_rank[rank].upgrade_star_extra_cost[1]` → `{itemId, num}`
- `IsFullRank()`        = `rank >= hero_rank 的最大 rank`（本配表 = 10）
- `UpdateHeroRank(r)`   → `self.star = hero_rank[r].star`，即 **rank 与 star 同值**

潜能（同上 + `UIHeroPotential`）：
- 当前档 N 的配置 = `hero_potential[hero][N]`
- 消耗 = 该档 `cost`（map itemId→num）
- 前置 = `hero.level >= hero_potential[hero][N].level_max`
- 上限 = `GetMaxPotential()` = `min(档数 - 1, 6)`，满级错误码 `HERO_POTENTIAL_LV_MAX`

## 不变式

- 本模块**只算账，不动状态**（纯函数 + 只读配置），便于单测与复用。
- 配置缺失时返回 `None`，调用方必须**拒绝写入**（`NO_CFG`），不得默认放行。
- 不伪造数值：所有数字都来自配表，没有一个字面量常量参与业务计算。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_CACHE = {}

# 错误码（analysis/proto/message__error_code.proto）
ERR_NO_ENOUGH_ITEM = -10203          # BACKPACK_NO_ENOUGH_ITEM
ERR_STAR_MAX = -10309                # HERO_STAR_MAX
ERR_POTENTIAL_MAX = -10317           # HERO_POTENTIAL_LV_MAX
ERR_POTENTIAL_NO_CFG = -10318        # HERO_POTENTIAL_CONFIG_ERROR
ERR_LV_CANNOT_POTENTIAL = -10338      # HERO_LV_CANNOT_POTENTIAL
ERR_HERO_ID = -10103                 # CONFIG_HERO_ID_ERROR


def _table(name):
    """读配置表（进程内缓存；配置是只读快照，会话内不会变）。"""
    if name not in _CACHE:
        import config_tables as C
        _CACHE[name] = C.get(name) or {}
    return _CACHE[name]


def _by_rank():
    """`hero_rank` → {rank: cfg}。配表是 list（rank 升序），也容忍 dict 形态。"""
    if "_by_rank" in _CACHE:
        return _CACHE["_by_rank"]
    raw = _table("hero_rank")
    out = {}
    rows = raw.values() if isinstance(raw, dict) else raw
    for row in rows or []:
        if isinstance(row, dict) and row.get("rank") is not None:
            out[int(row["rank"])] = row
    _CACHE["_by_rank"] = out
    return out


def max_rank():
    """升星上限（本配表 = 10）。无配置返回 0 → 调用方必须拒绝。"""
    ranks = _by_rank()
    return max(ranks) if ranks else 0


def hero_cfg(hero_id):
    return _table("hero_data").get(str(int(hero_id))) or {}


def fragment_of(hero_id):
    """该角色升星用的碎片 itemId；配置缺失返回 0。"""
    return int(hero_cfg(hero_id).get("fragment") or 0)


def star_cost(hero_id, rank):
    """从 `rank` 升到 `rank+1` 的消耗。

    :return: (frag_item, frag_num, [(item_id, num), ...]) 或 None（配置缺失）
             frag_item 为 0 表示该档不需要碎片。
    """
    row = _by_rank().get(int(rank))
    if row is None:
        return None
    frag_num = int(row.get("upgrade_star_frag_cost") or 0)
    frag_item = fragment_of(hero_id) if frag_num > 0 else 0
    extras = []
    for cost in (row.get("upgrade_star_extra_cost") or []):
        if not isinstance(cost, dict):
            continue
        iid = int(cost.get("itemId") or 0)
        num = int(cost.get("num") or 0)
        if iid > 0 and num > 0:
            extras.append((iid, num))
    return (frag_item, frag_num, extras)


def star_next(hero_id, rank):
    """一次合法升星的完整消耗清单；不合法时返回 (None, err)。

    返回 `(costs, 0)`：costs = [(itemId, num), ...]（已过滤 0 值）。
    `rank >= max_rank` → `(None, HERO_STAR_MAX)`；配置缺失 → `(None, HERO_ID)`。
    """
    cap = max_rank()
    if cap <= 0:
        return (None, ERR_HERO_ID)
    if int(rank) >= cap:
        return (None, ERR_STAR_MAX)
    got = star_cost(hero_id, rank)
    if got is None:
        return (None, ERR_HERO_ID)
    frag_item, frag_num, extras = got
    if frag_num > 0 and frag_item <= 0:
        # 配表要求碎片、但 hero_data 里查不到 fragment → 配置缺失，必须拒绝。
        # 曾经这里会静默跳过碎片，让人形白嫖一级星（只扣底格币）。
        return (None, ERR_HERO_ID)
    costs = []
    if frag_item > 0 and frag_num > 0:
        costs.append((frag_item, frag_num))
    costs.extend(extras)
    if not costs:
        # 该档配表消耗为 0（如 rank1 起始档）：合法但免费，仍算"可升"
        return ([], 0)
    return (costs, 0)


def _pot_cfg(hero_id):
    return _table("hero_potential").get(str(int(hero_id))) or {}


def _pot_keys(hero_id):
    """潜能档位数字键（升序）。配表里还混有 hero_id / atrDic 等非数字键。"""
    cfg = _pot_cfg(hero_id)
    keys = []
    for k in cfg:
        try:
            keys.append(int(k))
        except (TypeError, ValueError):
            continue
    return sorted(keys)


def potential_cap(hero_id):
    """潜能上限 = min(档数 - 1, 6)，与客户端 `GetMaxPotential()` 同口径。

    客户端：`math.min(table.count(cfg) - 1, potentialMaxNum)`，其中
    `potentialMaxNum` 在解锁 `SystemFunctionID_Potential_2_70` 时为 6，否则 5。
    本服功能全解锁 → 取 6 作为硬上限，但仍以配表档数为准（取 min）。
    """
    keys = _pot_keys(hero_id)
    if len(keys) < 2:
        return 0
    return min(max(keys), 6)


def potential_step(hero_id, cur):
    """从 `cur` 升到 `cur+1` 的消耗 / 前置 / 校验。

    :return: (costs, level_required, 0) 或 (None, 0, err)
    """
    keys = _pot_keys(hero_id)
    if not keys:
        return (None, 0, ERR_POTENTIAL_NO_CFG)
    cur = int(cur)
    if cur >= potential_cap(hero_id):
        return (None, 0, ERR_POTENTIAL_MAX)
    cfg = _pot_cfg(hero_id).get(str(cur))
    if not isinstance(cfg, dict):
        return (None, 0, ERR_POTENTIAL_NO_CFG)
    lv_req = int(cfg.get("level_max") or 0)
    costs = []
    for k, v in (cfg.get("cost") or {}).items():
        iid, num = int(k), int(v or 0)
        if iid > 0 and num > 0:
            costs.append((iid, num))
    if not costs:
        return (None, 0, ERR_POTENTIAL_NO_CFG)
    return (costs, lv_req, 0)


def missing(costs, count_of):
    """返回不满足的 [(itemId, need, have), ...]；空列表 = 材料够。

    `count_of(item_id) -> int` 由调用方提供（LiveState.backpack_count 等）。
    """
    short = []
    for iid, num in costs:
        have = int(count_of(iid) or 0)
        if have < num:
            short.append((iid, num, have))
    return short


# ------------------------------------------------------------------ 自检
def _selftest():
    ok = fail = 0

    def chk(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  [OK]   %s %s" % (name, extra))
        else:
            fail += 1
            print("  [FAIL] %s %s" % (name, extra))

    print("== hero_cost 配置真值自检 ==")
    cap = max_rank()
    chk("升星上限来自配表", cap == 10, "max_rank=%d" % cap)

    # 1001 满星：必须被拒
    costs, err = star_next(1001, cap)
    chk("满星拒绝", costs is None and err == ERR_STAR_MAX, "err=%s" % err)

    # 1001 从 rank5 升：碎片 2501×40 + 底格币 1003×4000
    costs, err = star_next(1001, 5)
    chk("rank5 消耗取自配表",
        costs == [(2501, 40), (1003, 4000)], str(costs))

    # rank2 -> 3：碎片 5 / 底格币 1000（取 hero_rank[2] 行，即"当前档"的消耗）
    costs, err = star_next(1002, 2)
    chk("rank2 消耗", costs == [(2502, 5), (1003, 1000)], str(costs))

    # 无配置 hero
    costs, err = star_next(999999, 3)
    chk("未知英雄拒绝", costs is None and err == ERR_HERO_ID, "err=%s" % err)

    # 潜能：1001 共 0..6 七档 → cap 6
    pcap = potential_cap(1001)
    chk("潜能上限", pcap == 6, "cap=%d" % pcap)
    costs, lv, err = potential_step(1001, 6)
    chk("潜能满级拒绝", costs is None and err == ERR_POTENTIAL_MAX, "err=%s" % err)
    costs, lv, err = potential_step(1001, 0)
    chk("潜能0档消耗", costs == [(1003, 500), (1801, 10)], str(costs))
    # 0 档自身没写 level_max，真值来自 __default_values（level_max=10）。
    # 这就是 lua_table.NESTED_DEFAULTS_TABLES 必须含 hero_potential 的原因。
    chk("潜能0档等级前置取默认值 10", lv == 10, "lv=%d" % lv)

    # missing 判定
    have = {2501: 39, 1003: 999999}
    short = missing([(2501, 40), (1003, 4000)], lambda i: have.get(i, 0))
    chk("碎片不足能识别", short == [(2501, 40, 39)], str(short))
    short = missing([(1003, 4000)], lambda i: have.get(i, 0))
    chk("材料足够为空", short == [], str(short))

    print("\n%d OK / %d FAIL" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(_selftest())
