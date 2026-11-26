#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""推荐编队 33421/33423 → 33422/33424（把「推荐」变成玩家自己的阵容）。

## 客户端取证

`Game.Formation.RecommeFormationController.lua`：

* `ReqRecommeFormation(stageId)`（`:26`）→ `CS_RECOMMANDFORMATION_Detail(stageId)`；
  `IsCanReqRecomme`（`:13`）要求 `SystemFunctionID_Recommend(40201)` 已解锁
  且 `stageId > system_open[40201].pre_para1[1] = 1106`。本服
  `unlock.mode="all"` ⇒ 已解锁；`sector_stage` 有 1642 个 id > 1106 ⇒ **入口可达**。
* `ReqDunRecommeFormation(dungeonId)`（`:48`）→ `CS_RECOMMANDFORMATION_DungeonDetail`。
* `Receive...`（`:39/:57`）只做两件事：`GenRecommeSingleData(msg)` 然后
  `if #cache.list == 0 then 弹「暂无推荐」并 return end`，否则开窗。
  ⇒ **空包不会崩，但等于按钮白点**；要让功能真可用，`msg.data` 必须有内容。

`RecommeFormationSingleData:InitRecommeSingleData`（`:11`）读取：
`uid/name/level/mvp/cst/alg/hero`。其中 `HeroData:ctor` 又会读
`basic.id`（必须是 `hero_data` 里真存在的 id，否则 `:23` 直接
`error("hero cfg is null")`），并拿 `basic.star` 去索引 `hero_rank`
（`UpdateHeroRank:331` 在 rank 配置缺失时 **error**）。所以：

1. 英雄必须来自**玩家自己真正的英雄数据**（`ctx.hero_full`，与登录 10005 同源），
   不编 id；
2. `star` 必须钳制到 `hero_rank` 实际存在的 1..10，不能照抄可能越界的账号态。

`CalculateHeroData`（`:75`）按 `position` 的高 16 位分列：
`x == BuildinConfig.BenchX(100)` 算替补，其余按 (x,y) 升序排成 index。
普通关卡的 `formation_ruleCfg` 是 `formation_rule[0]`
（`RecommeFormationData:ctor:7`），即 **5 上场 + 3 替补**。

## 取值口径

官服推荐的是「别人的通关阵容」，本服没有跨玩家战绩库。这里退一步：
**用玩家自己的英雄组成一套确定性阵容**（按 id 升序取前 8 个已有英雄），
ui 上 `IsAllowCopy/CopyFormation` 只要求 `PlayerDataCenter.heroDic` 有该英雄，
所以这套阵容「使用」后确实能套到自己的编队里，不是假数据。

`power` 是**展示用的确定性估算**（`level*100 + star*100 + potential*50`），
不是官服战力真值 —— 真战力要算芯片/装备/技能全套属性，本服没有这条链路。
`cst`/`alg` 刻意留空：客户端 `__CollectSkill:56` 有默认指挥技能兜底，
`chipList` 为空只会把芯片区画成「空」。

不落盘、不发奖、无 diff —— 纯读协议。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                   # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

CS_DETAIL = 33421
SC_DETAIL = 33422
CS_DUNGEON = 33423
SC_DUNGEON = 33424
DOMAIN = "recommand_formation"

STAGE_NUM = 5      # formation_rule[0].stage_num
BENCH_NUM = 3      # formation_rule[0].bench_num
BENCH_X = 100      # Game.ConfigData.BuildinConfig.BenchX
MAX_HERO = STAGE_NUM + BENCH_NUM

# HeroBase 里我们实际会填的字段。逐字段 setattr 而不是 ParseDict：
# 快照 basic 可能带 proto 里没有的键，ParseDict 会直接抛。
HERO_BASE_FIELDS = ("id", "level", "exp", "star", "ts", "career", "company",
                    "potentialLvl", "skinId", "archive", "audio")


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _hero_ids():
    """按 id 升序返回本版配置里的英雄 id（不读账号态，只作候选顺序）。"""
    tbl = CFG.get("hero_data") or {}
    return sorted(_int(k) for k in tbl if str(k).isdigit() and _int(k) > 0)


def _rank_range():
    """hero_rank 的合法 rank 集合；空表时退回 1..10（客户端按 rank 索引）。"""
    tbl = CFG.get("hero_rank") or []
    ranks = set()
    if isinstance(tbl, dict):
        for k, row in tbl.items():
            ranks.add(_int(row.get("rank", k) if isinstance(row, dict) else k))
    else:
        for row in tbl:
            if isinstance(row, dict):
                ranks.add(_int(row.get("rank", 0)))
    ranks = {r for r in ranks if r > 0}
    return (min(ranks), max(ranks)) if ranks else (1, 10)


def _own_heroes(ctx, limit=MAX_HERO):
    """取玩家自己的英雄（与登录 10005 同一份 basic），最多 limit 个。

    `ctx.hero_full(id)` 返回 `{basic: {...}, spWeapon: ...}` 或 None；
    None 表示账号没有该英雄 —— 这种 id 绝不能下发，客户端 `CopyFormation`
    虽然不崩（会过滤掉），但「推荐了一个没有的角色」是假数据。
    """
    if ctx is None or getattr(ctx, "hero_full", None) is None:
        return []
    out = []
    for hid in _hero_ids():
        if len(out) >= limit:
            break
        try:
            node = ctx.hero_full(hid)
        except Exception:
            node = None
        basic = (node or {}).get("basic") if isinstance(node, dict) else None
        if not isinstance(basic, dict) or not basic:
            continue
        lo, hi = _rank_range()
        star = min(hi, max(lo, _int(basic.get("star"), lo)))
        level = max(1, _int(basic.get("level"), 1))
        potential = max(0, _int(basic.get("potentialLvl"), 0))
        out.append({
            "id": hid,
            "basic": basic,
            "star": star,
            "level": level,
            "potential": potential,
            "power": level * 100 + star * 100 + potential * 50,
        })
    return out


def _role(ctx):
    if ctx is None or getattr(ctx, "role", None) is None:
        return {}
    try:
        return ctx.role() or {}
    except Exception:
        return {}


def _build(ctx, stage_id):
    """返回 (rows, meta)；rows 为空表示账号没有可用英雄。"""
    heroes = _own_heroes(ctx)
    if not heroes:
        return [], {}
    role = _role(ctx)
    mvp = max(heroes, key=lambda h: h["power"])["id"]
    return heroes, {
        "uid": _int(role.get("id"), 0),
        "name": str(role.get("name") or "教授"),
        # SC_Login.role 不带玩家等级；用自己英雄的等级当展示等级
        # （本服 unlock.hero_level 默认 70），比写死 1 更接近真实观感。
        "level": max(h["level"] for h in heroes),
        "power": sum(h["power"] for h in heroes[:STAGE_NUM]),
        "mvp": mvp,
    }


def _fill(meta, heroes):
    if not heroes:
        # 账号没英雄时 meta 是空 dict，下面任何 meta[...] 都会抛 KeyError，
        # 让 Response.build 返回 None -> 0B -> 客户端 12s 超时。
        # 此时只回一个「有 ret=0、data 为空」的合法包，客户端弹「暂无推荐」。
        # ret=0 是 proto3 默认值不序列化，裸构造又变成 0B —— 借空的
        # syncUpdateDiff 把包撑到 2B（HandleDiff:668 对空 flagMap 安全：
        # 只会 Broadcast NetDiffSyncFinish，不会 error "can't apply diff"）。
        return lambda m: m.syncUpdateDiff.SetInParent()

    def fill(m):
        # ret 已由 Response.build 写成 0；data 非空时包自然非 0B。
        f = m.data.add()
        f.uid = meta["uid"]
        f.name = meta["name"]
        f.level = meta["level"]
        f.power = meta["power"]
        f.mvp = meta["mvp"]
        f.version = "1"
        for index, h in enumerate(heroes, 1):
            rh = f.hero[index]
            b = rh.basic
            for key in HERO_BASE_FIELDS:
                value = h["basic"].get(key)
                if key == "star":
                    value = h["star"]
                elif key == "level":
                    value = h["level"]
                elif key == "potentialLvl":
                    value = h["potential"]
                if value is None:
                    continue
                try:
                    setattr(b, key, value)
                except (TypeError, ValueError):
                    # audio 是 repeated uint32；basic 里偶有标量形态，跳过即可
                    pass
            rh.power = h["power"]
            if index <= STAGE_NUM:
                rh.position = (index - 1) << 16
            else:
                rh.position = (BENCH_X << 16) | (index - STAGE_NUM - 1)
        # cst.treeId 留 0 -> 客户端 __CollectSkill:56 回落到默认指挥技能；
        # alg 留空 -> chipList 为空，UI 画「空芯片」。
    return fill


def _reply(ctx, cs_cmd, sc_cmd, stage_id, tag):
    heroes, meta = _build(ctx, stage_id)
    raw, _ = Response.build(sc_cmd, fill=_fill(meta, heroes), flags=())
    if raw is None:
        return None
    if heroes:
        ctx.log("[推荐编队] %s=%d 返回 %d 人（上场 %d / 替补 %d）%dB"
                % (tag, stage_id, len(heroes),
                   min(STAGE_NUM, len(heroes)), max(0, len(heroes) - STAGE_NUM),
                   len(raw)))
    else:
        ctx.log("[推荐编队] %s=%d 账号无英雄，回空 data（客户端弹「暂无推荐」）"
                % (tag, stage_id))
    return [ctx.emit(sc_cmd, raw, DOMAIN)]


def _detail(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    stage_id = _int(getattr(req, "Id", 0) or getattr(req, "id", 0))
    return _reply(ctx, cs_cmd, SC_DETAIL, stage_id, "stage")


def _dungeon_detail(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    dungeon_id = _int(getattr(req, "id", 0) or getattr(req, "Id", 0))
    return _reply(ctx, cs_cmd, SC_DUNGEON, dungeon_id, "dungeon")


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "recommand_detail", [CS_DETAIL], DOMAIN, "P2", _detail,
        shape_from="account:hero_full + config:hero_data/hero_rank/formation_rule[0]"))
    REGISTRY.register(Feature(
        "recommand_dungeon_detail", [CS_DUNGEON], DOMAIN, "P2", _dungeon_detail,
        shape_from="account:hero_full + config:hero_data/hero_rank/formation_rule[0]"))
    if verbose:
        print("[recommand] 已登记 %d/%d（推荐编队详情）" % (CS_DETAIL, CS_DUNGEON))


register_all(verbose=False)
