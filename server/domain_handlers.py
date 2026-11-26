#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四域本地演算 handler —— B 方案第二批落地（芯片 / 扫荡 / 探索 / 宿舍）。

与 lottery_handler.py 同构：用 calc/ 的配置表 + 确定性 PRNG 构造 SC 响应 proto。

路由（CS -> SC）：
  30729 CS_ATH_ReconsitutionExec   -> 30730   芯片共鸣重构
  30712 CS_ATH_AthOptimize         -> 30713   芯片优化
  33113 CS_Dungeon_Quick           -> 33114   关卡扫荡
  33111 CS_DailyDungeon_Quick      -> 33112   日常副本一键扫荡
  30309 CS_EXPLORATION_Settle      -> 30310   探索结算（掉落）
  30841 CS_DORM_PickConfortRewards -> 30842   宿舍舒适度奖励

⚠️ 诚实声明：本模块全部是**本地替代演算**，非官方数值。配置表里的
品质权重 / 奖励 id 与数量 / 加成参数是真实的（取自客户端 LuaConfigs），
但演算规则（保底、去重、掉落倍率、二次映射）未还原。详见各 calc 模块
头部说明与 边界说明「数值演算方案选型」。
"""
import os

from nc_registry import REG
from sc_build import build_sc

from calc import chip as chip_calc
from calc import sweep as sweep_calc
from calc import explore as explore_calc
from calc import dorm as dorm_calc
from calc.config_table import load_json, ConfigTableError

HERE = os.path.dirname(os.path.abspath(__file__))
CALC_DIR = os.path.join(HERE, "calc")

CHIP_PATH = os.path.join(CALC_DIR, "chip_tables.json")
SWEEP_PATH = os.path.join(CALC_DIR, "sweep_tables.json")
EXPLORE_PATH = os.path.join(CALC_DIR, "explore_tables.json")
DORM_PATH = os.path.join(CALC_DIR, "dorm_tables.json")

_CACHE = {}


def _table(key, path):
    """懒加载并缓存域配置表；缺失/非法时回退空表（演算返回空，由调用方兜底）。"""
    if key not in _CACHE:
        try:
            _CACHE[key] = load_json(path)
        except ConfigTableError:
            _CACHE[key] = {}
    return _CACHE[key]


# ---------------------------------------------------------------- 芯片
def ath_reconsitution_exec(lock_num=0, pool_id=1, uid=0, account_seed=0, seq=0):
    """30729 -> 30730：共鸣重构结果。"""
    t = _table("chip", CHIP_PATH)
    reco = chip_calc.reconsitution(lock_num, pool_id, t, account_seed, seq)
    fill = {"ret": 0}
    if reco:
        # ArithmeticReconsitution.reco 是 map<uint32, reconsitutionElem>，
        # 且 reconsitutionElem 只有 {id, quality} 两个字段（num 仅本地记账用）。
        fill["reconsitution"] = [{
            "uid": int(uid or 0),
            "reco": {str(e["key"]): {"id": int(e["value"]["id"]),
                                     "quality": int(e["value"]["quality"])}
                     for e in reco},
        }]
    return build_sc("proto_csmsg.SC_ATH_ReconsitutionExec", fill), reco


def ath_optimize(uid=0, idx=0, sect=0, account_seed=0, seq=0):
    """30712 -> 30713：芯片优化（本地恒成功）。"""
    fill = chip_calc.optimize(account_seed, seq)
    return build_sc("proto_csmsg.SC_ATH_AthOptimize", fill)


# ---------------------------------------------------------------- 扫荡
def dungeon_quick(dungeon_id=0, times=1, account_seed=0, seq=0):
    """33113 -> 33114：关卡扫荡收益。"""
    t = _table("sweep", SWEEP_PATH)
    rw = sweep_calc.dungeon_quick(dungeon_id, times, t, account_seed, seq)
    fill = {"ret": 0}
    if rw:
        # SC_Dungeon_Quick.rewards 是 map<uint32,uint32>
        fill["rewards"] = {str(k): int(v) for k, v in rw}
    return build_sc("proto_csmsg.SC_Dungeon_Quick", fill), rw


def daily_dungeon_quick(module_id=0, account_seed=0, seq=0):
    """33111 -> 33112：日常副本一键扫荡。

    ⚠️ 已知缺口：material_dungeon 的 stage_id（10011 / 12000 这类）不在
    sector_stage 奖励表里，日常副本的掉落表未从客户端抽取出来，故多数
    moduleId 的 commonRewards 为空 —— 只回 ret=0，不编造奖励数字。
    """
    t = _table("sweep", SWEEP_PATH)
    groups = sweep_calc.daily_quick(module_id, t, account_seed, seq)
    fill = {"ret": 0}
    if groups:
        fill["dungeonElem"] = [
            {"commonRewards": {str(k): int(v) for k, v in g}} for g in groups]
    return build_sc("proto_csmsg.SC_DailyDungeon_Quick", fill), groups


# ---------------------------------------------------------------- 探索
def default_exploration_id():
    """探索 id 兜底值：配置表里第一个 exploration id。

    CS_EXPLORATION_Settle 上行不带探索 id（只有 position），服务端也没有
    持久化的「当前探索类型」，故用配置首项兜底；可用环境变量
    NC_EXPLORE_ID 覆盖。这是本地简化，非官方行为。
    """
    try:
        eid = int(os.environ.get("NC_EXPLORE_ID", "0") or 0)
    except ValueError:
        eid = 0
    if eid > 0:
        return eid
    t = _table("explore", EXPLORE_PATH)
    ids = [int(k) for k in (t.get("explorations") or {}).keys() if str(k).isdigit()]
    return min(ids) if ids else 0


def exploration_settle(exploration_id=0, account_seed=0, seq=0):
    """30309 -> 30310：探索结算掉落。

    掉落来自 exploration.chip_pool（真实芯片池 id）；池 → 芯片 id 的二次
    映射未还原，故下发的是池 id。
    """
    t = _table("explore", EXPLORE_PATH)
    if not exploration_id:
        exploration_id = default_exploration_id()
    drops = explore_calc.settle(exploration_id, t, account_seed, seq)
    fill = {"ret": 0, "backStm": 0}
    if drops:
        fill["rewards"] = {"rewards": {str(k): int(v) for k, v in drops}}
    return build_sc("proto_csmsg.SC_EXPLORATION_Settle", fill), drops


# ---------------------------------------------------------------- 宿舍
def dorm_pick_comfort_rewards(comfort=None, account_seed=0, seq=0, level=None):
    """30841 -> 30842：领取舒适度奖励。

    level 不为 None（CS_DORM_PickConfortRewards.id，客户端传的就是档位 level）
    时按该档取奖励；否则 comfort 为 None 取配置最高档（本地默认全档可达）。
    返回 (bytes, 档位dict, [(itemId,num),...])。

    ⚠️ SC_DORM_PickConfortRewards 只有 {ret, syncUpdateDiff} 两个字段，
    ret=0 时序列化为 0 字节（proto3 默认值不落盘）。**奖励不再只记日志**：
    由 nc_handlers._domain_calc 用同一次 rewards 真发货（幂等桶按 level）并把
    resource 绝对值灌进 syncUpdateDiff —— 客户端 DormNetworkCtrl:234 第一行
    HandleDiff，奖励弹窗用本地 comfortLevelCfg，服务端只需同步余额。
    此处只产出字节骨架，发货/回灌在调用层（保持本模块纯计算）。
    """
    t = _table("dorm", DORM_PATH)
    if level is not None:
        lv = dorm_calc.comfort_level_by_id(level, t)
        rewards = ([(int(i), int(n)) for i, n in
                    zip(lv.get("rewardIds") or [], lv.get("rewardNums") or [])]
                   if lv else [])
    else:
        if comfort is None:
            top = dorm_calc.max_comfort_level(t)
            comfort = (top or {}).get("comfort", 0)
        lv, rewards = dorm_calc.comfort_rewards(comfort, t)
    data = build_sc("proto_csmsg.SC_DORM_PickConfortRewards", {"ret": 0})
    return data, lv, rewards


# ---------------------------------------------------------------- 查询（Web 面板 / 自测）
def query(domain, **kw):
    """只读查询某域演算结果，供 Web 面板与自测使用。返回 dict。"""
    if domain == "chip":
        t = _table("chip", CHIP_PATH)
        return {"reco": chip_calc.reconsitution(
            kw.get("lock_num", 0), kw.get("pool_id", 1), t,
            kw.get("seed", 0), kw.get("seq", 0))}
    if domain == "sweep":
        t = _table("sweep", SWEEP_PATH)
        return {"rewards": sweep_calc.dungeon_quick(
            kw.get("dungeon_id", 0), kw.get("times", 1), t,
            kw.get("seed", 0), kw.get("seq", 0))}
    if domain == "explore":
        t = _table("explore", EXPLORE_PATH)
        eid = int(kw.get("exploration_id") or 0) or default_exploration_id()
        return {"exploration_id": eid,
                "drops": explore_calc.settle(eid, t, kw.get("seed", 0), kw.get("seq", 0))}
    if domain == "dorm":
        t = _table("dorm", DORM_PATH)
        comfort = kw.get("comfort")
        if comfort is None:
            comfort = (dorm_calc.max_comfort_level(t) or {}).get("comfort", 0)
        lv, rw = dorm_calc.comfort_rewards(comfort, t)
        return {"level": lv, "rewards": rw,
                "buffs": dorm_calc.comfort_buffs(comfort, t)}
    return {}
