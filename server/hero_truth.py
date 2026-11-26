#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色系统真值框架 —— 技能解锁 / 升级上限 / Hero 节点合成的**唯一出口**。

## 为什么单独成模块（而不是再散一处）

角色数据原先分散在六个地方：

  · `nc_state.hero_group()`      —— 10005 基底（只带 basic）
  · `unlock_inject._p_hero_*`    —— 登录注入（等级/星级/潜能/技能/专武）
  · `write_handlers`             —— 30029 升级 / 30034 加星 / 30044 潜能
  · `feature_p2`                 —— 30036 技能升级 / 天赋 / 好感 / 专武
  · `feature_hero_growth`        —— 30025 一键升级 / 30040 碎片合成
  · `hero_cost`                  —— 升星 / 潜能成本

技能这条链因此断成两截：登录注入只回玩家**主动升过**的技能
（`hero_skills.json`），配置里 `open_star` 已达标的初始 1 级从未下发。
客户端 `HeroData` 的 `HeroSkillData.level` 初始为 0，只有 `data.skill` 里
有该项才会 `UpdateSkill(level)`：

    if data.skill ~= nil then
      for skillId, skillLevel in pairs(data.skill.data) do
        skillDic[skillId]:UpdateSkill(skillLevel)      -- 不在此表 = 保持 0
      end
    end

于是 93 个全解锁角色虽然等级/星级满，技能页三个槽全是「LV.0 未解锁」。

本模块把「角色某一刻应该长什么样」收敛成一个纯函数出口：
**登录注入（10005）与写类回包（30035/30037）共用同一份合成结果**，
新增角色字段只改这里，不再各自补一段。

## 真值来源（全部可查，无字面量参与业务判断）

| 事实 | 来源 |
|------|------|
| 角色拥有哪些技能 | `hero_data[hid].skill_list` |
| 技能解锁星级 | `hero_skill[sid].open_star` |
| 技能等级上限 | `min(hero_skill[sid].lv, hero_rank[star].skill_level_max)` |
| 玩家技能等级 | `hero_skills.json`（30036 落盘，缺失=从未升级） |
| 玩家星级 | `hero_stars.json`（30034 落盘，缺失=注入基线） |

## 诚实边界

- **初始等级取 1**，不是猜：`HeroSkillData:GetIsUnlock()` 就是 `level > 0`，
  官方新角色的技能即「1 级、已解锁」，升级才往上加。
- 星级缺失按 **1 星** 兜底（角色至少 1 星），绝不伪造高星来「骗」解锁。
- 存档里出现配置未收录的技能 id 时**原样保留**（不删玩家进度），
  只是不参与基线计算，也不参与上限裁剪。
- 生活技能（`type=3`，`open_star=6`）在 6 星前保持未解锁 —— 这是官方设计，
  不要为了「看起来全解锁」把它提前点亮。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import config_tables as CT  # noqa: E402
import hero_state as HS  # noqa: E402

# 角色至少 1 星：星级存档缺失时的保守下限（不是伪造高星）
STAR_FLOOR = 1

# 技能未解锁 / 不归属 / 已满级的错误码（analysis/proto/message__error_code.proto）
ERR_SKILL_ID = -10305        # HERO_SKILL_ID_ERROR
ERR_SKILL_LOCKED = -10306    # HERO_SKILL_ID_LOCKED
ERR_SKILL_MAX = -10307       # HERO_SKILL_LEVEL_LIMITED


# ------------------------------------------------------------ 配置读取
def hero_cfg(hero_id):
    """`hero_data[hid]`；没有返回 {}（调用方据此 fail-open）。"""
    return (CT.get("hero_data") or {}).get(str(int(hero_id))) or {}


def skill_ids(hero_id):
    """该角色的技能 id 列表（配置顺序，客户端 `skill_list` 同源）。"""
    out = []
    for sid in (hero_cfg(hero_id).get("skill_list") or []):
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            continue
        if sid > 0:
            out.append(sid)
    return out


def skill_cfg(skill_id):
    """`hero_skill[sid]`；没有返回 {}。"""
    return (CT.get("hero_skill") or {}).get(str(int(skill_id))) or {}


def rank_cfg(star):
    """`hero_rank` 里 star 对应的一行（本配表 star == rank）；缺失返回 {}。"""
    star = int(star or 0)
    for row in (CT.get("hero_rank") or []):
        if not isinstance(row, dict):
            continue
        if int(row.get("rank") or row.get("star") or 0) == star:
            return row
    return {}


def open_star(skill_id):
    """技能解锁所需星级（配置缺失按 0 = 不设限）。"""
    return int(skill_cfg(skill_id).get("open_star") or 0)


def max_skill_level(skill_id, star):
    """该技能在指定星级下的等级上限。

    同时受两处约束（与客户端 `HeroSkillData:GetMaxLevel()` +
    `GetNextLevelRankCfg()` 一致）：技能自身 `lv` 与 `hero_rank.skill_level_max`。
    配置缺失返回 0 → 调用方按「不可升级」处理。
    """
    own = int(skill_cfg(skill_id).get("lv") or 0)
    if own <= 0:
        return 0
    cap = int(rank_cfg(star).get("skill_level_max") or 0)
    return min(own, cap) if cap > 0 else own


# ------------------------------------------------------------ 合成
def baseline_skills(hero_id, star):
    """官方初始技能等级：`open_star <= star` 的技能各 1 级。

    这是「新角色到手时服务端本该下发的东西」，不是补偿逻辑。
    """
    star = max(int(star or 0), STAR_FLOOR)
    out = {}
    for sid in skill_ids(hero_id):
        if star < open_star(sid):
            continue
        if max_skill_level(sid, star) <= 0:
            continue
        out[sid] = 1
    return out


def merge_skills(hero_id, star, saved):
    """基线 ∪ 玩家存档 —— Hero.skill.data 的最终形态。

    :param saved: {skillId(int|str): level}，来自 `hero_skills.json`。
    :return: {skillId(int): level(int)}，只含 lv>0 的项。

    规则：
      · 基线技能先置 1；
      · 存档值覆盖基线，但按当前星级上限裁剪（配置存在时）；
      · 配置查不到该技能 → 原样保留存档值（不删玩家进度）。
    """
    out = baseline_skills(hero_id, star)
    for k, v in (saved or {}).items():
        try:
            sid, lv = int(k), int(v)
        except (TypeError, ValueError):
            continue
        if lv <= 0:
            continue
        cap = max_skill_level(sid, star)
        out[sid] = max(1, min(lv, cap)) if cap > 0 else lv
    return out


def skill_belongs_to(hero_id, skill_id):
    """该技能是否属于这个角色（用于拒绝伪造技能 id）。"""
    return int(skill_id) in set(skill_ids(hero_id))


# ------------------------------------------------------------ 存档读取
def state_of(store):
    """从 ``FeatureStore`` 推导同账号的 ``HeroStateStore``；拿不到 write_dir 返回 None。

    角色状态真值归 ``hero_state.json``（StateStore 的第二个域），本模块只负责
    「按配置算出该长什么样」，不拥有数据。一切读点都走这里，避免各处自己
    拼路径、各自 load 出不同结果。
    """
    wd = getattr(store, "dir", None)
    if not wd:
        return None
    return HS.HeroStateStore(wd)


def _legacy_skills(store, hero_id):
    """旧 ``hero_skills.json`` 的该项（迁移期兼容只读，新写点不再写入）。"""
    try:
        d = store.load("hero_skills") or {}
    except Exception:
        return {}
    per = d.get(str(int(hero_id))) or {}
    out = {}
    for k, v in per.items():
        try:
            sid, lv = int(k), int(v)
        except (TypeError, ValueError):
            continue
        if sid > 0 and lv > 0:
            out[sid] = lv
    return out


def saved_skills(store, hero_id):
    """玩家技能等级真值 ``{skillId: lv}``：``hero_state`` 优先 ∪ 旧桶兼容。

    并集取 ``max``：迁移前玩家升过的等级在旧桶，迁移后升的在新域，
    谁更新谁生效，不会因为「读到旧值」把玩家等级打回去。
    """
    out = {}
    st = state_of(store)
    if st is not None:
        out.update(st.skills_of(hero_id))
    for sid, lv in _legacy_skills(store, hero_id).items():
        out[sid] = max(out.get(sid, 0), lv)
    return out


def saved_talents(store, hero_id):
    """玩家天赋原始映射 ``{nodeId: lv, "choice_<nid>": idx}``：新域优先 ∪ 旧桶补缺。

    与 `saved_skills` 的差别：技能是「同 key 取 max」的数值，天赋的
    ``choice_`` 键是分支**选择**而非大小，取 max 会选错分支，所以按
    「新域有该键就用新域，没有才用旧桶」逐键覆盖。
    """
    per = {}
    for k, v in _legacy_talents(store, hero_id).items():
        per[str(k)] = v
    st = state_of(store)
    if st is not None:
        per.update(st.talents_of(hero_id))
    return per


def all_saved_talents(store):
    """账号级天赋映射 ``{heroId(str): {...}}``：新域 ∪ 旧桶补缺（迁移期）。"""
    out = {}
    try:
        d = store.load("hero_talents") or {}
        for hid, p in d.items():
            if isinstance(p, dict) and p:
                out[str(hid)] = {str(k): v for k, v in p.items()}
    except Exception:
        out = {}
    st = state_of(store)
    if st is not None:
        for hid, p in st.all_talents().items():
            out.setdefault(str(hid), {}).update(p)
    return out


def _legacy_talents(store, hero_id):
    """旧 ``hero_talents.json`` 的该角色项（迁移期只读）。"""
    try:
        d = store.load("hero_talents") or {}
        per = d.get(str(int(hero_id))) or {}
        return dict(per) if isinstance(per, dict) else {}
    except Exception:
        return {}


def current_star(store, hero_id, baseline=5):
    """玩家当前星级真值：``hero_state`` 优先，旧桶次之，配置初始星级兜底。

    优先级来自「谁更权威」：玩家真实突破记在 hero_state（30034 写点），
    迁移前的历史在旧桶，两者都没有时用 **配置 `hero_data[hid].rank`**
    （= 官方初始星级，`hero_rank` 里 rank == star），最后才用注入基线。

    这样「首次突破 +1」从真实星级起算，不会因为固定 baseline=5 让 4 星角色跳星；
    也不需要登录期把显示星级回写存档（注入器保持纯读）。
    """
    st = state_of(store)
    if st is not None:
        v = st.star_of(hero_id)
        if v is not None:
            return max(int(v), STAR_FLOOR)
    try:
        d = store.load("hero_stars") or {}
    except Exception:
        d = {}
    v = d.get(str(int(hero_id)))
    if v is not None:
        try:
            return max(int(v), STAR_FLOOR)
        except (TypeError, ValueError):
            return int(baseline)
    cfg = int(hero_cfg(hero_id).get("rank") or 0)
    return cfg if cfg > 0 else int(baseline)


def _legacy_numeric(store, name, hero_id):
    """旧 ``hero_levels/hero_potentials.json`` 的该项原始值；无记录返回 None。

    旧桶是扁平 ``{heroId: 数值}``，历史上 30029 也允许写成 ``{heroId: {level: n}}``
    （见 `write_handlers._hero_level` 的兼容分支），两种形状都收。
    """
    try:
        d = store.load(name) or {}
    except Exception:
        return None
    v = d.get(str(int(hero_id)))
    if isinstance(v, dict):
        v = v.get("level")
    return v


def current_level(store, hero_id, default=0):
    """玩家当前等级：``hero_state.level`` ∪ 旧 ``hero_levels.json``，取较大者。

    取 ``max`` 而不是「新域优先」：等级只升不降，两个来源都只可能是真实升级
    留下的痕迹，谁高谁生效，不会因为「新域还没 seed」把玩家等级打回去。
    """
    vals = []
    st = state_of(store)
    if st is not None:
        v = st.level_of(hero_id)
        if v:
            vals.append(int(v))
    v = _legacy_numeric(store, "hero_levels", hero_id)
    if v is not None:
        try:
            if int(v) > 0:
                vals.append(int(v))
        except (TypeError, ValueError):
            pass
    return max(vals) if vals else int(default)


def current_potential(store, hero_id, default=0):
    """玩家当前潜能阶：``hero_state.potential`` 优先，旧桶次之。

    潜能 **0 是合法档位**（新角色），所以不能用「有无值」判断，必须用
    「有无记录」——`potential_of` 返回 None 才表示没记录。
    """
    st = state_of(store)
    if st is not None:
        v = st.potential_of(hero_id)
        if v is not None:
            return int(v)
    v = _legacy_numeric(store, "hero_potentials", hero_id)
    if v is not None:
        try:
            return int(v)
        except (TypeError, ValueError):
            return int(default)
    return int(default)


# ------------------------------------------------------------ 回包构造
def apply_skill_diff(msg, hero_id, skills):
    """把技能表写进 `msg.syncUpdateDiff.hero.update[hid]`（flag 由调用方置）。

    客户端 `HeroNetworkCtrl:On_SC_HERO_SkillUpgrade` 只做
    `NetworkManager:HandleDiff(msg.syncUpdateDiff)`；空 diff 等于「点了没反应」，
    所以写类回包必须带完整技能表（而不仅是本次 +1 的那一条）。
    """
    hid = int(hero_id)
    hv = msg.syncUpdateDiff.hero.update[hid]
    hv.basic.id = hid
    for sid, lv in (skills or {}).items():
        hv.skill.data[int(sid)] = int(lv)
    return hv
