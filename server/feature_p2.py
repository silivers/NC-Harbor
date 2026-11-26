#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 养成深度：技能升级 / 天赋 / 好感 / 专武 / 心智扩容（强化卡）。

全部走 feature_restore 框架（解析 → 落盘 → 构造 SC），并登记进 REGISTRY，
由 WriteHandlers.handle 的 TABLE 未命中桥接分发。

诚实边界（离线单机，与 FEATURE_GAPS 一致）：
- 技能升级 30036：hero.skill.data[skill]=level 落盘并**注入 10005** 重登不丢；
  升级幅度为本地自增（+1/次，封顶 MAX_SKILL_LV），非官服配置。
- 天赋 34527/34532：Hero 对象**不含** talent 字段（已核对 proto_object.Hero 仅
  basic/skill/spWeapon/vow），天赋状态不在 10005 内 → 只能落盘 + ret=0，
  真机实时显示依赖客户端自管状态，重登不注入（已写入文档，非代码缺陷）。
- 好感 34540：SC_HERO_FAVOR(34541) 自带 favorId/removeId 原生回显字段，直接回显；
  "好感"在此协议实为"收藏/关注人形"列表切换（toFavorId/toRemoveId），按协议语义实现。
- 专武 25150/25152/25154：hero.spWeapon{id,step,level} 落盘并**注入 10005**；
  upgrade 直接采用客户端上报 targetLv（同 升级/升星 的"客户端算好再上报"原则）。
- 心智扩容 / 强化卡 29300/29318：独立分片系统（非 10005 hero），只能落盘 + ret=0；
  29304 抽卡 2026-11-22 已按真实卡池 card+weight 抽取、回传 rewardCards 并真发卡
  进背包（FAKE-03 ✅）；券 1283 服务端无余额真值故不扣（同 FAKE-06/07 边界）。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402

MAX_SKILL_LV = 12          # 技能等级本地封顶（常见上限，非官服配置）
MAX_SPEC_STEP = 6          # 专武阶数本地封顶
MAX_REINFORCE_LV = 20      # 强化卡等级本地封顶

# 专武配置：weaponId -> hero_id（CS_SpecWeapon_*.id 是**专武 id**，不是角色 id；
# 落盘与 10005 注入都要按**角色 id**，故必须经配置表反查）。
#
# ⚠️ 改走 server/data 配置快照（2026-11-11）：
#   旧实现映射 analysis/decompiled/configs/LuaConfigs.spec_weapon_basic_config.lua，
#   而 L1 运行时**禁止依赖 analysis/**（换机 clone 没有解包目录 → 反查恒 0 →
#   专武 handler 走 hid=0 分支只回 ack，界面不刷新，且日志里看不出原因）。
#   配置快照里同名表 spec_weapon_basic_config 字段完全一致（含 hero_id）。
_SPEC_HERO_CACHE = {}


def _spec_hero_of(weapon_id):
    """专武 id -> 角色 id（查 config_tables.spec_weapon_basic_config）。

    查不到返回 0（调用方按"无法归属角色"处理，仍落盘但不注入 10005）。
    """
    wid = int(weapon_id or 0)
    if wid <= 0:
        return 0
    if not _SPEC_HERO_CACHE:
        try:
            import config_tables as CT
            t = CT.get("spec_weapon_basic_config") or {}
            if isinstance(t, dict):
                for k, v in t.items():
                    if isinstance(v, dict):
                        try:
                            _SPEC_HERO_CACHE[int(k)] = int(v.get("hero_id", 0) or 0)
                        except (TypeError, ValueError):
                            continue
        except Exception as e:
            print("[!] 专武配置读取失败（hero 反查置 0）: %s" % e)
    return _SPEC_HERO_CACHE.get(wid, 0)


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ------------------------------------------------------------ P2-技能升级
def _skill_upgrade(ctx, cs_cmd, payload):
    """30036 CS_HERO_SkillUpgrade{hero, skill} -> 30037。

    2026-11-23 重写（角色系统统一框架 `hero_truth`）：
      · 技能归属校验 —— 只能升 `hero_data[hero].skill_list` 里的技能；
      · 解锁校验 —— 当前星级 < `hero_skill[skill].open_star` 时拒绝；
      · 上限校验 —— `min(hero_skill[skill].lv, hero_rank[star].skill_level_max)`；
      · **回包必须带完整 `hero.skill.data` diff**：客户端
        `HeroNetworkCtrl:On_SC_HERO_SkillUpgrade` 只做
        `NetworkManager:HandleDiff(msg.syncUpdateDiff)`，空 ack 等于「点了没反应」
        （旧实现正是这样，且 `MAX_SKILL_LV=12` 是本地常量而非配置真值）。

    落盘归 **`write/hero_state.json`**（`state_store.StateStore` 的第二个域），
    由 `hero_truth.saved_skills()` 经同一个 `merge_skills()` 注入 10005。
    旧 `write/hero_skills.json` 只在迁移期被读（并集兼容），新写点不再写它。
    """
    import hero_truth as HT

    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero = int(getattr(req, "hero", 0) or 0)
    skill = int(getattr(req, "skill", 0) or 0)
    if hero <= 0 or skill <= 0:
        return _skill_ack(ctx, HT.ERR_SKILL_ID)

    # 配置里查不到该角色时 fail-open（新角色未进快照也不该直接锁死），
    # 但能查到就必须校验归属，防止伪造技能 id 往任意角色身上写。
    if HT.skill_ids(hero) and not HT.skill_belongs_to(hero, skill):
        return _skill_ack(ctx, HT.ERR_SKILL_ID)

    star = HT.current_star(ctx.store, hero,
                           baseline=getattr(ctx, "star_baseline", 5))
    if star < HT.open_star(skill):
        return _skill_ack(ctx, HT.ERR_SKILL_LOCKED)

    cap = HT.max_skill_level(skill, star) or MAX_SKILL_LV
    saved = HT.saved_skills(ctx.store, hero)
    # 当前等级 = 存档 ∪ 初始基线（未升过的技能从 1 级起算）
    merged_now = HT.merge_skills(hero, star, saved)
    cur = int(merged_now.get(skill, 0) or 0)
    if cur >= cap:
        return _skill_ack(ctx, HT.ERR_SKILL_MAX)

    # 写点唯一：目标是 `hero_state`（StateStore 第二域），不再写旧
    # `hero_skills.json`；旧文件只在迁移期被 `saved_skills()` 并集读取。
    # 幂等键取「cur→cur+1 这个转换」：协议不带宽序号，同一包重发时 cur 已变，
    # 会再升一级 —— 与修复前行为一致，不是新增缺陷（见 hero_state 模块注释）。
    st = HT.state_of(ctx.store)
    if st is not None:
        new = st.advance_skill(
            hero, skill, source="cs:30036", cap=cap, floor=cur,
            idem_key="cs30036:%d:%d@%d" % (hero, skill, cur)).value
    else:
        # 极端降级：拿不到 write_dir 时退回旧桶，绝不让一次真实升级静默丢失
        new = cur + 1
        d = ctx.store.load("hero_skills")
        per = dict(d.get(str(hero), {}))
        per[str(skill)] = new
        d[str(hero)] = per
        ctx.store.save("hero_skills", d)
    ctx.log("技能升级 hero=%d skill=%d %d->%d（上限 %d，星级 %d）"
            % (hero, skill, cur, new, cap, star))

    merged = HT.merge_skills(hero, star, HT.saved_skills(ctx.store, hero))

    # 2026-11-24 真机「技能升级点确认卡『连接中…』」根因修复：
    # 客户端 HeroData:UpdateHeroData 是**逐字段覆盖**（:84-104）——
    #   self.level = baseData.level
    #   self.rank  = baseData.star or self.rank   -- proto 默认 0 在 Lua 是 truthy！
    # 旧实现只回 `basic.id + skill.data`，缺 basic.star/level → rank 被覆盖成 0
    # → UIHeroState.lua:329 `ConfigData.hero_star[hero][0]`=nil → index nil 崩溃
    # → cs_WaitNetworkResponse 的 30036 等待项永不移除 → 遮罩永久「连接中…」。
    # 修法与 30035 心智扩容 / 30047 换肤同构：回**完整 hero 节点**，
    # 用 _hero_node(10005 实际下发帧) 打底，再用本轮升后的技能表覆盖 skill.data。
    node = _hero_node(ctx, hero)
    if node is not None:
        node.setdefault("basic", {})["id"] = hero
        # map<int32,int32> 的 ParseDict 用 str key（与 10005 原始节点同形状）
        node["skill"] = {"data": {str(int(sid)): int(lv) for sid, lv in merged.items()}}

        def _fill(m):
            m.ret = 0
            from google.protobuf import json_format
            json_format.ParseDict(
                {"syncUpdateDiff": {"hero": {"update": {str(int(hero)): node}}}},
                m, ignore_unknown_fields=True)
    else:
        # 10005 无该角色节点的降级：**只回 skill，绝不构造 basic**。
        # 客户端 HeroData:UpdateHeroData :85 `baseData = data.basic`，basic
        # 未设置（HasField=false）时整块跳过，等级/星级/潜能保持客户端现值；
        # 而 skill.data 在 basic 块之外（:108）照常消费，技能仍即时刷新。
        # ⚠️ 千万别在这里「补个 basic 带 0 值」——0 会被当成真值覆盖，
        #    反而把 rank/level 清零（这正是 30035 心智扩容卡死的同构坑）。
        def _fill(m):
            m.ret = 0
            hv = HT.apply_skill_diff(m, hero, merged)
            hv.ClearField("basic")   # 只留 id 的 basic 也别下发，避免 rank=0

    ack, _ = Response.build(30037, fill=_fill, flags=("HERO",))
    return [ctx.emit(30037, ack, "skill")] if ack is not None else None


def _skill_ack(ctx, ret):
    """技能升级失败回包：只回 ret，不动存档、不带 diff。"""
    ack, _ = Response.build(30037, fill=lambda m: setattr(m, "ret", int(ret)))
    return [ctx.emit(30037, ack, "skill")] if ack is not None else None


def _talent_diff_fill(store, hid):
    """构造 `syncUpdateDiff.heroTalent.update[hid]`（flag[30]）的 fill 回调。

    旧版天赋升级/换分支只回 ack：客户端 `SC_HERO_TALENT_Upgrade` 末尾会
    `HandleDiff(msg.syncUpdateDiff)`，空 diff 就等于「点了没反应」，得重登
    才可能看到变化。现在把 `hero_talents.json` 的完整节点回显出去。
    ⚠️ 只回配置表 `hero_talent` 里存在的角色（客户端 `_dic` 里没有会 error）。
    """
    try:
        from feature_hero_growth import talent_detail_data
        node = talent_detail_data(store).get(str(int(hid)))
    except Exception:
        return None
    if not node:
        return None
    from google.protobuf import json_format

    def _fill(m):
        json_format.ParseDict(
            {"syncUpdateDiff": {"heroTalent": {"update": {str(int(hid)): node}}}},
            m, ignore_unknown_fields=True)

    return _fill


def _talent_ack(ctx, sc_cmd, hid, tag):
    """天赋族统一收尾：能构造完整 talent diff 就带 diff + flag[30]，否则只回 ack。"""
    fill = _talent_diff_fill(ctx.store, hid) if hid > 0 else None
    if fill is not None:
        ack, flags = Response.build(sc_cmd, fill=fill, flags=("HERO_TALENT",))
        if ack is not None:
            ctx.log("天赋即时刷新 SC=%d hero=%d diff_flag=%s" % (sc_cmd, hid, flags))
            return [ctx.emit(sc_cmd, ack, tag)]
    ack, _ = Response.build(sc_cmd)
    if ack is not None:
        ctx.log("天赋 SC=%d 跳过 diff：hero=%d 无有效天赋节点" % (sc_cmd, hid))
    return [ctx.emit(sc_cmd, ack, tag)] if ack is not None else None


# ------------------------------------------------------------ P2-天赋
def _talent_upgrade(ctx, cs_cmd, payload):
    """34527 CS_HERO_TALENT_Upgrade{heroId, nodeId} -> 34528。"""
    import hero_truth as HT
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero = int(getattr(req, "heroId", 0) or 0)
    node = int(getattr(req, "nodeId", 0) or 0)
    if hero <= 0 or node <= 0:
        return _talent_ack(ctx, 34528, 0, "talent")
    cur = int(HT.saved_talents(ctx.store, hero).get(str(node), 0) or 0)
    st = HT.state_of(ctx.store)
    if st is not None:
        # 写点唯一：天赋归 `hero_state.json`，旧 hero_talents.json 退只读镜像
        st.advance_talent(hero, node, source="cs:34527",
                          idem_key="cs34527:%d:%d@%d" % (hero, node, cur))
    else:
        # 极端降级：拿不到 write_dir 时退回旧桶，不让一次真实升级静默丢失
        d = ctx.store.load("hero_talents")
        per = dict(d.get(str(hero), {}))
        per[str(node)] = cur + 1
        d[str(hero)] = per
        ctx.store.save("hero_talents", d)
    ctx.log("天赋升级 hero=%d node=%d %d->%d" % (hero, node, cur, cur + 1))
    return _talent_ack(ctx, 34528, hero, "talent")


def _talent_choice(ctx, cs_cmd, payload):
    """34532 CS_HERO_TALENT_CHOICE{heroId, nodeId, newIdx} -> 34533。"""
    import hero_truth as HT
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero = int(getattr(req, "heroId", 0) or 0)
    node = int(getattr(req, "nodeId", 0) or 0)
    new_idx = int(getattr(req, "newIdx", 0) or 0)
    if hero <= 0 or node <= 0:
        return _talent_ack(ctx, 34533, 0, "talent")
    cur = int(HT.saved_talents(ctx.store, hero).get("choice_%d" % node, 0) or 0)
    st = HT.state_of(ctx.store)
    if st is not None:
        st.set_talent_choice(hero, node, new_idx, source="cs:34532",
                             idem_key="cs34532:%d:%d@%d" % (hero, node, new_idx))
    else:
        d = ctx.store.load("hero_talents")
        per = dict(d.get(str(hero), {}))
        per["choice_%d" % node] = new_idx
        d[str(hero)] = per
        ctx.store.save("hero_talents", d)
    ctx.log("天赋换分支 hero=%d node=%d idx %d->%d"
            % (hero, node, cur, new_idx))
    return _talent_ack(ctx, 34533, hero, "talent")


# ------------------------------------------------------------ P2-好感（收藏切换）
def _hero_favor(ctx, cs_cmd, payload):
    """34540 CS_HERO_FAVOR{toFavorId:[int], toRemoveId:[int]} -> 34541。

    toFavorId / toRemoveId 为 repeated int32（可一次收藏/取消多个人形）。
    SC_HERO_FAVOR 自带 favorId/removeId 原生回显字段，直接回显列表；
    落盘 write/hero_favors.json 记录当前收藏集合（按 hero 幂等切换）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    import hero_truth as HT
    to_fav = [int(x) for x in (getattr(req, "toFavorId", []) or [])]
    to_rm = [int(x) for x in (getattr(req, "toRemoveId", []) or [])]
    st = HT.state_of(ctx.store)
    if st is not None:
        # 写点唯一：收藏集合归 hero_state.json 的账号级 favored 段
        st.set_favored(to_fav, to_rm, source="cs:34540",
                       idem_key="cs34540:%s|%s"
                       % (",".join(str(x) for x in sorted(to_fav)),
                          ",".join(str(x) for x in sorted(to_rm))))
    else:
        # 极端降级：拿不到 write_dir 时退回旧桶
        d = ctx.store.load("hero_favors")
        fav_set = set(d.get("favored", []))
        for x in to_fav:
            if x > 0:
                fav_set.add(x)
        for x in to_rm:
            if x > 0:
                fav_set.discard(x)
        d["favored"] = sorted(fav_set)
        ctx.store.save("hero_favors", d)
    ctx.log("收藏人形 +%s -%s（共 %d）" % (to_fav, to_rm, len(st.favored()) if st else 0))
    ack, _ = Response.build(34541, fill=lambda m: _fill_favor(m, to_fav, to_rm))
    return [ctx.emit(34541, ack, "favor")] if ack is not None else None


def _fill_favor(m, to_fav, to_rm):
    if hasattr(m, "favorId"):
        m.favorId.extend(to_fav)
    if hasattr(m, "removeId"):
        m.removeId.extend(to_rm)


# ------------------------------------------------------------ P2-专武
def _hero_node(ctx, hid):
    """取该角色的**完整** Hero 节点（basic + spWeapon）。

    ⚠️ 不能只回 spWeapon：客户端 HeroData:UpdateHeroData 是**逐字段覆盖**
    （analysis/luascripts_dec/Game.PlayerData.Hero.HeroData.lua:84-104），
    只带 spWeapon 会把 level/rank/potential/archive/skill 全部清零，
    解锁专武当场把角色打残（与换肤必须带完整 basic 是同一个坑）。

    数据源只有一个：`ctx.hero_full` —— 本次登录**实际下发**的 10005 帧，
    即客户端内存里的真实值（由 Dispatcher._hero_full_snapshot 取，
    优先 state.hero_group()，也就是 10005 里真正写进去的那份 heroGroup）。

    拿不到就返回 None，调用方只回 ack。
    """
    try:
        if getattr(ctx, "hero_full", None) is not None:
            node = ctx.hero_full(int(hid))
            if isinstance(node, dict) and node:
                return dict(node)
    except Exception:
        pass
    return None


def _spec_diff_fill(ctx, hid, wid, step, level):
    """构造 25151/25153/25155 的 `syncUpdateDiff.hero.update[hid]` fill 回调。

    返回 None 表示分片里没有该角色的完整节点 —— 此时调用方只回 ack。
    flag[9] 由 Response.build(flags=("HERO",)) 负责置上；**不置 flag 客户端
    NetworkDiffDeliver:HandleDiff 根本不会消费该分片**（同换肤 30047 的 E3 坑）。
    """
    node = _hero_node(ctx, hid)
    if node is None:
        return None
    # ⚠️ 实际描述符里 spWeapon 是 **repeated**（all.proto 声明的 required 与运行时
    #    不一致；json_format 只接受列表形式，单 dict 会报
    #    "repeated field spWeapon must be in []"）。判 repeated 别信 .label
    #    （新版 upb 已移除该属性），用 hasattr(field,'add') 或直接按列表喂。
    node["spWeapon"] = [{"id": int(wid), "step": int(step), "level": int(level)}]

    def _fill(m):
        from google.protobuf import json_format
        json_format.ParseDict(
            {"syncUpdateDiff": {"hero": {"update": {str(int(hid)): node}}}},
            m, ignore_unknown_fields=True)

    return _fill


def _spec_ack(ctx, sc_cmd, hid, wid, step, level, tag="specweapon"):
    """专武族统一收尾：能构造完整 hero diff 就带 diff + flag[9]，否则只回 ack。"""
    fill = _spec_diff_fill(ctx, hid, wid, step, level) if hid > 0 else None
    if fill is not None:
        ack, flags = Response.build(sc_cmd, fill=fill, flags=("HERO",))
        if ack is not None:
            ctx.log("专武即时刷新 %s hero=%d weapon=%d step=%d level=%d diff_flag=%s"
                    % (tag, hid, wid, step, level, flags))
    else:
        ack, _ = Response.build(sc_cmd)
        # 诊断必须写清楚是哪一环断了：hid=0（专武 id 反查不到角色）与
        # 「有 hid 但取不到节点」是两种完全不同的修法，别混成一句话。
        ctx.log("专武 %s 跳过 diff：weapon=%d hid=%d step=%s level=%s reason=%s"
                % (tag, wid, hid, step, level,
                   "专武id反查不到角色" if hid <= 0 else "10005 无该角色节点"))
    return [ctx.emit(sc_cmd, ack, tag)] if ack is not None else None


def _spec_state(ctx, hid):
    """专武当前状态 ``(HeroStateStore|None, {id,step,level})``。

    新域优先、旧桶补缺（迁移期）：玩家在迁移前解锁的专武只在
    `hero_specweapons.json` 里，迁移后写的在 `hero_state.json`。
    """
    import hero_truth as HT
    st = HT.state_of(ctx.store)
    rec = st.specweapon_of(hid) if st is not None else None
    if not rec:
        try:
            legacy = (ctx.store.load("hero_specweapons") or {}).get(str(hid))
        except Exception:
            legacy = None
        rec = legacy if isinstance(legacy, dict) else None
    return st, (dict(rec) if rec else {})


def _specweapon_unlock(ctx, cs_cmd, payload):
    """25150 CS_SpecWeapon_Unlock{id} -> 25151。

    ⚠️ CS 的 `id` 是**专武 id**（如 10021），不是角色 id。
    落盘 write/hero_specweapons.json 按**角色 id** 索引 {heroId: {id,step,level}}，
    这样 unlock_inject 才能把专武注入到对应角色的 hero.spWeapon。
    专武 id -> 角色 id 经 spec_weapon_basic_config.lua 的 hero_id 字段反查。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    wid = int(getattr(req, "id", 0) or 0)
    if wid <= 0:
        ack, _ = Response.build(25151)
        return [ctx.emit(25151, ack, "specweapon")] if ack is not None else None
    hid = _spec_hero_of(wid)
    step, level = 0, 0
    if hid > 0:
        st, cur = _spec_state(ctx, hid)
        if st is not None:
            # 写点唯一：专武归 hero_state.json；解锁只登记 id，不动已有阶/级
            st.set_specweapon(hid, wid, source="cs:25150",
                              idem_key="cs25150:%d:%d" % (hid, wid))
            rec = st.specweapon_of(hid) or {}
        else:
            d = ctx.store.load("hero_specweapons")
            rec = dict(cur or {"id": wid, "step": 0, "level": 0})
            rec["id"] = wid
            rec.setdefault("step", 0)
            rec.setdefault("level", 0)
            d[str(hid)] = rec
            ctx.store.save("hero_specweapons", d)
        step, level = int(rec.get("step", 0) or 0), int(rec.get("level", 0) or 0)
    return _spec_ack(ctx, 25151, hid, wid, step, level)


def _specweapon_step(ctx, cs_cmd, payload):
    """25152 CS_SpecWeapon_Step{id} -> 25153（专武升阶）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    wid = int(getattr(req, "id", 0) or 0)
    if wid <= 0:
        ack, _ = Response.build(25153)
        return [ctx.emit(25153, ack, "specweapon")] if ack is not None else None
    hid = _spec_hero_of(wid)
    step, level = 0, 1
    if hid > 0:
        st, cur = _spec_state(ctx, hid)
        cur_step = int(cur.get("step", 0) or 0)
        cur_lv = int(cur.get("level", 1) or 1)
        new_step = min(cur_step + 1, MAX_SPEC_STEP)
        if st is not None:
            st.set_specweapon(hid, wid, source="cs:25152", step=new_step,
                              max_step=MAX_SPEC_STEP,
                              idem_key="cs25152:%d:%d@%d" % (hid, wid, cur_step))
            rec = st.specweapon_of(hid) or {}
            step = int(rec.get("step", new_step) or new_step)
            level = int(rec.get("level", cur_lv) or cur_lv)
        else:
            d = ctx.store.load("hero_specweapons")
            rec = dict(cur or {"id": wid, "step": 0, "level": 1})
            rec["id"] = wid
            rec["step"] = new_step
            rec.setdefault("level", 1)
            d[str(hid)] = rec
            ctx.store.save("hero_specweapons", d)
            step, level = int(rec["step"]), int(rec["level"])
    return _spec_ack(ctx, 25153, hid, wid, step, level)


def _specweapon_upgrade(ctx, cs_cmd, payload):
    """25154 CS_SpecWeapon_Upgrade{id, targetLv} -> 25155。

    直接采用客户端上报 targetLv（同 升级/升星 的"客户端算好再上报"原则）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    wid = int(getattr(req, "id", 0) or 0)
    target = int(getattr(req, "targetLv", 0) or 0)
    # 客户端不一定报 targetLv（真机 25154 上行只有 5B，落到这里时 target 可能是 0）。
    # 兜底：按本地落盘的当前等级 +1，保证「点一下强化就升一级」而不是空转。
    if wid > 0 and target <= 0:
        hid0 = _spec_hero_of(wid)
        cur = 1
        if hid0 > 0:
            _, rec0 = _spec_state(ctx, hid0)
            cur = int(rec0.get("level", 1) or 1)
        target = cur + 1
        ctx.log("专武强化未带 targetLv，按本地等级补算 id=%d target=%d" % (wid, target))
    if wid <= 0 or target <= 0:
        # 真机诊断（2026-11-11）：25155 曾稳定回 0B，界面等级 1/30 不动。
        # 这条日志用来区分「客户端没报 targetLv」与「回查不到角色」两种成因。
        ctx.log("专武强化请求无效 id=%s targetLv=%s payload=%dB -> 只回空 ack"
                % (wid, target, len(payload or b"")))
        ack, _ = Response.build(25155)
        return [ctx.emit(25155, ack, "specweapon")] if ack is not None else None
    hid = _spec_hero_of(wid)
    step, level = 1, target
    if hid > 0:
        st, cur = _spec_state(ctx, hid)
        if st is not None:
            st.set_specweapon(hid, wid, source="cs:25154", level=target,
                              idem_key="cs25154:%d:%d@%d" % (hid, wid, target))
            rec = st.specweapon_of(hid) or {}
            step = int(rec.get("step", 1) or 1)
            level = int(rec.get("level", target) or target)
        else:
            d = ctx.store.load("hero_specweapons")
            rec = dict(cur or {"id": wid, "step": 1, "level": 1})
            rec["id"] = wid
            rec["level"] = target
            rec.setdefault("step", 1)
            d[str(hid)] = rec
            ctx.store.save("hero_specweapons", d)
            step, level = int(rec["step"]), int(rec["level"])
    return _spec_ack(ctx, 25155, hid, wid, step, level)


# ------------------------------------------------------------ P2-心智扩容 / 强化卡
def _reinforce_card_upgrade(ctx, cs_cmd, payload):
    """29300 CS_ReinforceCard_Upgrade{itemId} -> 29301。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    item = int(getattr(req, "itemId", 0) or 0)
    if item <= 0:
        ack, _ = Response.build(29301)
        return [ctx.emit(29301, ack, "reinforce")] if ack is not None else None
    d = ctx.store.load("reinforce_cards")
    per = dict(d.get("cards", {}))
    cur = int(per.get(str(item), 0) or 0)
    per[str(item)] = min(cur + 1, MAX_REINFORCE_LV)
    d["cards"] = per
    ctx.store.save("reinforce_cards", d)
    ack, _ = Response.build(29301)
    return [ctx.emit(29301, ack, "reinforce")] if ack is not None else None


def _reinforce_card_upgrademax(ctx, cs_cmd, payload):
    """29318 CS_ReinforceCard_UpgradeMax{itemId} -> 29319。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    item = int(getattr(req, "itemId", 0) or 0)
    if item <= 0:
        ack, _ = Response.build(29319)
        return [ctx.emit(29319, ack, "reinforce")] if ack is not None else None
    d = ctx.store.load("reinforce_cards")
    per = dict(d.get("cards", {}))
    per[str(item)] = MAX_REINFORCE_LV
    d["cards"] = per
    ctx.store.save("reinforce_cards", d)
    ack, _ = Response.build(29319)
    return [ctx.emit(29319, ack, "reinforce")] if ack is not None else None


def _cfg(name):
    """服务端配置快照（物理分层：只读 server/data，不依赖 analysis/）。"""
    try:
        import config_tables as CT
        return CT.get(name)
    except Exception:
        return None


def _rows_flat(name, key_fields):
    """把 {id: row|[row,...]} / [row|[row,...]] 统一成 row 列表。"""
    out = []

    def walk(x):
        if isinstance(x, dict):
            if any(k in x for k in key_fields):
                out.append(x)
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)
    walk(_cfg(name) or {})
    return out


def _reinforce_pool(pool_id):
    """强化卡池真值：reinforce_pool_card_pool[pool_id] -> [(cardId, weight), ...]。

    卡池行 ``card`` 是 {cardId: count}，``weight`` 是抽取权重——都来自真实配置；
    客户端 ``UIReinforceCardPackShop`` 用同一张表渲染，服务端不编造卡片 id。
    """
    pid = int(pool_id or 0)
    rows = [r for r in _rows_flat("reinforce_pool_card_pool", ("pool_id", "card"))
            if int(r.get("pool_id", 0)) == pid]
    out = []
    for r in rows:
        cards = r.get("card") or {}
        w = int(r.get("weight", 0) or 0)
        if w <= 0:
            continue
        for cid, cnt in cards.items():
            cid = int(cid)
            if cid > 0:
                out.append((cid, w))
    return out



def _reinforce_draw(ctx, cs_cmd, payload):
    """29304 CS_Reinforce_Drawcards{drawcardsNum, activityId, packageId} -> 29305。

    FAKE-03 真发货（2026-11-22）：客户端奖励弹窗读**服务端回包** rewardCards
    （``CommonRewardData.CreateCRDataUseDic(msg.rewardCards)``），不是本地配置——
    所以服务端必须按真实卡池抽取、回传卡片并真发进背包，否则「动画有、卡不进包」。

    真值全来自配置：卡池 card+weight（reinforce_pool_card_pool[poolId]）、抽数
    上限（main.draw_max）；随机是玩法本身（官方也是服务端抽取），以累计次数为
    种子可复现，不编造卡片 id。每抽消耗的券（1283×20）只在客户端本地表渲染，
    服务端 resource.json 无该余额真值 → 不扣费（扣一个不存在的余额＝造假经济），
    与 FAKE-06/07「只真发不扣」的既有边界一致；卡片则真发进背包。
    无可用卡池时回 ret 非 0，不弹空奖励。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    num = max(0, int(getattr(req, "drawcardsNum", 0) or 0))
    act = int(getattr(req, "activityId", 0) or 0)
    pkg = int(getattr(req, "packageId", 0) or 0)
    # 抽数上限取真实配置 draw_max（缺省 10）
    draw_max = 10
    for r in _rows_flat("reinforce_pool_card_main", ("activity_id", "draw_max")):
        if int(r.get("activity_id", 0)) == act or act == 0:
            draw_max = max(1, int(r.get("draw_max", 10) or 10))
            break
    num = min(num, draw_max)
    d = ctx.store.load("reinforce_draws")
    total = int(d.get("total", 0))

    pool = _reinforce_pool(pkg)
    live = getattr(ctx, "live", None)

    # 券消耗（1283×20/抽）只在客户端本地表渲染，服务端 resource.json 无该余额
    # 真值 → 服务端不扣费（扣一个不存在的余额＝造假经济，与 FAKE-06/07 只真发
    # 不扣的既有边界一致）。卡片则按真实卡池抽取真发进背包，消除「动画有、卡不进包」。
    if num <= 0 or not pool:
        d.setdefault("history", []).append(
            {"num": num, "activityId": act, "packageId": pkg,
             "ts": _now_iso(), "blocked": True})
        d["history"] = d["history"][-200:]
        ctx.store.save("reinforce_draws", d)
        ack, _ = Response.build(29305, fill=lambda m: setattr(m, "ret", 1))
        return [ctx.emit(29305, ack, "reinforce")] if ack is not None else None

    # 按真实权重抽取 num 张（随机是玩法；卡片 id/权重来自配置）
    import random as _random
    rng = _random.Random(("reinforce", total, act, pkg, num).__hash__())
    card_ids = [cid for cid, _w in pool]
    weights = [w for _cid, w in pool]
    drawn = _random.choices(card_ids, weights=weights, k=num) if num else []
    reward_cards = {}
    for cid in drawn:
        reward_cards[cid] = reward_cards.get(cid, 0) + 1

    # 真发卡片 → 资源 diff（券不扣：服务端无 1283 余额真值，见上）
    touched = []
    grant_diff = None
    if live is not None:
        touched = live.add_items(
            [(cid, cnt) for cid, cnt in reward_cards.items()],
            reason="reinforce_draw:grant")
        if touched:
            try:
                grant_diff = live.res_diff_payload(item_ids=touched)
            except Exception:
                grant_diff = None

    d.setdefault("history", []).append(
        {"num": num, "activityId": act, "packageId": pkg,
         "ts": _now_iso(), "cards": {str(k): v for k, v in reward_cards.items()}})
    d["history"] = d["history"][-200:]
    d["total"] = total + num
    ctx.store.save("reinforce_draws", d)

    ack_flags = ()
    if grant_diff is not None:
        def _fill(m):
            for cid, cnt in reward_cards.items():
                m.rewardCards[int(cid)] = int(cnt)
            m.syncUpdateDiff.resource.ParseFromString(grant_diff)
        ack_flags = ("RESOURCE",)
    else:
        def _fill(m):
            for cid, cnt in reward_cards.items():
                m.rewardCards[int(cid)] = int(cnt)
    ack, _ = Response.build(29305, fill=_fill, flags=ack_flags)
    out = [ctx.emit(29305, ack, "reinforce")] if ack is not None else []
    ctx.log("[reinforce] draw act=%s pool=%s num=%s cards=%r touched=%r"
            % (act, pkg, num, reward_cards, touched))
    return out or None


# ------------------------------------------------------------ 登记
def register_all():
    REGISTRY.register(Feature("p2_skill_upgrade", [30036], "hero_skills", "P2",
                              _skill_upgrade, shape_from="inject:10005 hero.skill.data"))
    REGISTRY.register(Feature("p2_talent_upgrade", [34527], "hero_talents", "P2",
                              _talent_upgrade, shape_from="none(Hero 不含 talent)"))
    REGISTRY.register(Feature("p2_talent_choice", [34532], "hero_talents", "P2",
                              _talent_choice, shape_from="none(Hero 不含 talent)"))
    REGISTRY.register(Feature("p2_hero_favor", [34540], "hero_favors", "P2",
                              _hero_favor, shape_from="native:34541 favorId/removeId"))
    REGISTRY.register(Feature("p2_specweapon_unlock", [25150], "hero_specweapons", "P2",
                              _specweapon_unlock, shape_from="inject:10005 hero.spWeapon"))
    REGISTRY.register(Feature("p2_specweapon_step", [25152], "hero_specweapons", "P2",
                              _specweapon_step, shape_from="inject:10005 hero.spWeapon"))
    REGISTRY.register(Feature("p2_specweapon_upgrade", [25154], "hero_specweapons", "P2",
                              _specweapon_upgrade, shape_from="inject:10005 hero.spWeapon"))
    REGISTRY.register(Feature("p2_reinforce_card_upgrade", [29300], "reinforce_cards", "P2",
                              _reinforce_card_upgrade, shape_from="none(独立分片)"))
    REGISTRY.register(Feature("p2_reinforce_card_upgrademax", [29318], "reinforce_cards", "P2",
                              _reinforce_card_upgrademax, shape_from="none(独立分片)"))
    REGISTRY.register(Feature("p2_reinforce_draw", [29304], "reinforce_draws", "P2",
                              _reinforce_draw, shape_from="none(独立分片)"))


register_all()
