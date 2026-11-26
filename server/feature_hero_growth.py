#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人形养成「剩余项」—— FEATURE_GAPS §C 里最后一批仍在 L1 空包的 HERO 协议。

接管 5 条 CS（客户端 Lua 取证见各自 handler 的 docstring）：

| CS   | SC   | 语义 | 客户端消费点 |
|------|------|------|--------------|
| 30025 | 30026 | 一键升级（吃道具直达等级） | `HeroNetworkCtrl:SC_HERO_GoLevel` → `_GetHeroStarDiffData(msg)` |
| 30031 | 30032 | 加经验（吃经验道具） | 协议定义了但客户端 Lua 无调用点（保留实现，见诚实边界） |
| 30040 | 30041 | 人形碎片合成 | `UINHeroInfoFrageState:__OnClickUnlock` → `CS_HERO_MERGE(fragId)` |
| 30042 | 30043 | 编队改名 | `UINFmtTopNode:EditFormationName` → 回调刷新 + 10005 注入保持 |
| 34529 | 34530 | 天赋详情 | `HeroNetworkCtrl:SC_HERO_TALENT_Detail` → `allHeroTalentData:UpdateHeroTalent` |

设计红线（与全项目一致）：
- 功能 + 持久化 + handler + 自检同一个 commit；落盘一律走 `ctx.store`（账号级）。
- 货币/道具消耗一律走 `ctx.live.add_item(id, -n)`，与抽卡/首通奖励同一份背包状态。
- 带 `syncUpdateDiff` 的 SC **必须**登记进 `nc_handlers.DIFF_KEEP_CMDS`，
  否则 `_emit -> _apply_patches` 会 ClearField 抹掉（PITFALLS R 章 / H.2 R2）。
- `flag` 与子消息必须成对：`NetworkDiffDeliver:HandleDiff` 按 flag 遍历，
  flag 置了但子消息为空会 `error("can't apply diff")`（H.3）。

诚实边界（别把占位说成还原）：
- 30031 客户端**从不发送**（全库反编译 Lua 只有协议枚举，无调用点），
  经验道具的单位经验在 623 张本地配置表里**没有对应表** → 统一用本地占位
  值（每单位 100 经验），日志标 `[placeholder]`，不冒充官方数值。
- 30040 全解锁已下发 93 个角色，服务端不再「发放新角色」，只按
  `hero_merge[rank].frag_merge` 扣碎片并留痕；`GetHero` 弹窗由客户端回调负责。
- 30025 的等级来自 `hero_golevel[itemId].go_level` 配置真值；
  30031 的等级来自 `hero_level` 经验曲线真值。
"""
import time

import nc_registry as R
import config_tables as CT
from feature_restore import REGISTRY, Feature, Response, decode_req
import cycle_truth  # noqa: E402  (30025 经验卡升级 -> 周期任务 15006 provider 样板)

# 30031 没有经验道具配置表（客户端也不发这条协议）—— 本地占位，仅供协议闭环。
EXP_PER_ITEM_PLACEHOLDER = 100


# ------------------------------------------------------------ 公共原语
def _emit_ack(ctx, sc_cmd, tag, fill=None, flags=()):
    """统一收尾：Response.build(fill, flags) -> ctx.emit。失败仍回合法 ack。"""
    ack, _ = Response.build(sc_cmd, fill=fill, flags=flags)
    if ack is None:
        ack, _ = Response.build(sc_cmd)
    return [ctx.emit(sc_cmd, ack, tag)] if ack is not None else None


def _state(ctx):
    """账号级 ``HeroStateStore``；拿不到 store 目录时返回 None（降级走旧桶）。

    等级 / 经验与星级 / 技能同属 `hero_state.json` 一个域 —— 同一个角色页面上的
    数据不再分住多个文件。
    """
    try:
        import hero_truth as HT
        return HT.state_of(getattr(ctx, "store", None))
    except Exception:
        return None


def _hero_node(ctx, hid):
    """取该角色**完整** Hero 节点；拿不到返回 None（只回最小 basic，避免清零）。

    与 feature_p2._spec_diff_fill 同源：客户端 `HeroData:UpdateHeroData` 是
    逐字段覆盖，只给改动字段会把 level/star/potential/skill 全部清零。
    """
    try:
        if getattr(ctx, "hero_full", None) is not None:
            node = ctx.hero_full(int(hid))
            if isinstance(node, dict) and node:
                return dict(node)
    except Exception:
        pass
    return None


def _consume(ctx, pairs):
    """按 {itemId: 数量} 扣背包，返回 (balances, short)。

    balances = {itemId: 扣完后的绝对数量}，直接下发 diff；
    short    = {itemId: (现有, 需求)}，背包不足的项。

    离线语义：**不因余额不足拒绝操作**——客户端已按本地数据算过，若服务端账本
    与客户端漂移，硬拒会表现为"点了没反应"；但差额必须显式回报，不能像以前那样
    让 `live_state.add_item(-n)` 把负数静默 clamp 到 0、日志里看不出"余额不足被吞"。
    """
    balances, short = {}, {}
    if ctx.live is None:
        return balances, short
    for iid, n in pairs.items():
        try:
            iid, n = int(iid), int(n)
        except (TypeError, ValueError):
            continue
        if iid <= 0 or n <= 0:
            continue
        try:
            have = int(ctx.live.backpack_count(iid) or 0)
        except Exception:
            have = 0
        if have < n:
            short[iid] = (have, n)
        ctx.live.add_item(iid, -n)
        balances[iid] = ctx.live.backpack_count(iid)
    return balances, short


def _hero_resource_fill(ctx, hid, level=None, exp=None, balances=None):
    """构造 `syncUpdateDiff.hero.update[hid]` + `resource.backpack.updates` 的 fill。

    ⚠️ `SC_HERO_GoLevel` 的 `_GetHeroStarDiffData` 要求 hero.update **恰好 1 个**
    （多/少都会 `error("starup has mult hero data change")`），所以这里只放一个角色。
    """
    node = _hero_node(ctx, hid)
    if node is None:
        node = {"basic": {"id": int(hid)}}
    else:
        node = dict(node)
    basic = dict(node.get("basic") or {})
    basic["id"] = int(hid)
    if level is not None:
        basic["level"] = int(level)
    if exp is not None:
        basic["exp"] = int(exp)
    node["basic"] = basic
    diff = {"hero": {"update": {str(int(hid)): node}}}
    if balances:
        diff["resource"] = {"backpack": {"updates": {
            str(k): {"id": int(k), "count": int(v)} for k, v in balances.items()
        }}}
    from google.protobuf import json_format

    def _fill(m):
        json_format.ParseDict({"syncUpdateDiff": diff}, m, ignore_unknown_fields=True)

    return _fill, bool(balances)


# ------------------------------------------------------------ 30025 一键升级
def _go_level(ctx, cs_cmd, payload):
    """CS_HERO_GoLevel{heroId, itemId} -> SC_HERO_GoLevel(30026)。

    `UIHeroQuickLvUpMain.lua:31` 用 `ConfigData.hero_golevel[itemCfg.id].go_level`
    算目标等级；服务端按同一张配置表取真值，不猜、不照抄客户端上报。
    落盘 `hero_levels.json`（与 30029 共用，unlock_inject 会注入 10005）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hid = int(getattr(req, "heroId", 0) or 0)
    item = int(getattr(req, "itemId", 0) or 0)
    if hid <= 0:
        return _emit_ack(ctx, 30026, "hero_golevel")

    cfg = (CT.get("hero_golevel") or {}).get(str(item)) or {}
    target = int(cfg.get("go_level", 0) or 0) if isinstance(cfg, dict) else 0
    import hero_truth as HT
    cur = HT.current_level(ctx.store, hid, 0)
    st = _state(ctx)
    if target > 0:
        if st is not None:
            # 幂等键含「当前等级」：30025 是「吃一个道具」的转换语义，
            # 同一转化只记一次；吃了第二个同类道具时 cur 已变，键不同。
            st.set_level(hid, target, source="cs:30025",
                         idem_key="cs30025:%d:%d@%d" % (hid, item, cur))
        else:
            d = ctx.store.load("hero_levels")
            d[str(hid)] = target
            ctx.store.save("hero_levels", d)
    else:
        target = cur                      # 配置缺失：等级不动，但仍给合法 hero diff
    # 周期任务 15006：只有等级真的提高才算「使用作战经验升级人形 1 次」。
    # provider 样板不启门控；扇出失败不能影响升级主流程。
    if target > cur:
        try:
            cycle_truth.on_hero_level_up_ctx(ctx, hid, item, cur, target)
        except Exception as e:
            print("[!] cycle_truth 升级扇出跳过: %s" % e)
    balances, short = _consume(ctx, {item: 1}) if item > 0 else ({}, {})
    fill, has_res = _hero_resource_fill(ctx, hid, level=target, balances=balances)
    flags = ("HERO", "RESOURCE") if has_res else ("HERO",)
    ctx.log("一键升级 hero=%d item=%d lv=%s->%s（配置%s）消耗=%s%s"
            % (hid, item, cur, target, "命中" if cfg else "缺失", balances,
               ("  余额不足(现有,需求)=%s 已按离线语义放行" % short) if short else ""))
    return _emit_ack(ctx, 30026, "hero_golevel", fill=fill, flags=flags)


# ------------------------------------------------------------ 30031 加经验
def _level_of_exp(total):
    """按 `hero_level` 经验曲线把累计经验折算成等级（表内 exp 是升到该级的阈值）。"""
    curve = CT.get("hero_level") or []
    lv = 1
    for row in curve:
        try:
            if int(total) >= int(row.get("exp", 0) or 0):
                lv = int(row.get("level", lv) or lv)
        except (TypeError, ValueError):
            continue
    return lv


def _add_exp(ctx, cs_cmd, payload):
    """CS_HERO_AddExp{hero, items: map<itemId,count>} -> SC_HERO_AddExp(30032)。

    ⚠️ 客户端反编译里没有任何 `CS_HERO_AddExp` 调用点（只在 NetworkProto 枚举里），
    属于**已定义但未使用**的协议。这里仍做完整闭环（扣道具 + 累计经验 +
    按 hero_level 曲线折算等级 + hero/resource diff），方便后续接入或探针触发。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hid = int(getattr(req, "hero", 0) or 0)
    if hid <= 0:
        return _emit_ack(ctx, 30032, "hero_addexp")
    try:
        items = {int(k): int(v) for k, v in req.items.items()}
    except Exception:
        items = {}
    gain = 0
    for iid, n in items.items():
        if iid <= 0 or n <= 0:
            continue
        gain += EXP_PER_ITEM_PLACEHOLDER * n
    balances, short = _consume(ctx, items)
    import hero_truth as HT
    st = _state(ctx)
    if st is not None:
        # 一次提交同时落「累计经验」和「折算等级」：等级只升不降（跨旧桶也成立），
        # 曲线仍由本模块的 `_level_of_exp`（配置 `hero_level`）给出，状态层不猜公式。
        prev_exp = st.exp_of(hid, 0)
        total, final_level = st.add_exp(
            hid, gain, source="cs:30031",
            idem_key="cs30031:%d+%d@%d" % (hid, gain, prev_exp),
            level_of=lambda t: max(HT.current_level(ctx.store, hid, 0),
                                   _level_of_exp(t)))
    else:
        d = ctx.store.load("hero_exp")
        rec = dict(d.get(str(hid)) or {})
        total = int(rec.get("exp", 0) or 0) + gain
        level = _level_of_exp(total)
        d[str(hid)] = {"exp": total, "level": level}
        ctx.store.save("hero_exp", d)
        lv = ctx.store.load("hero_levels")
        # 只升不降：30025 一键升级可能已把角色顶到 40/70 级，
        # 而累计经验曲线算出来的等级更低，直接覆盖会把等级打回去。
        old_lv = int(lv.get(str(hid), 0) or 0)
        final_level = max(old_lv, level)
        lv[str(hid)] = final_level
        ctx.store.save("hero_levels", lv)
    if final_level <= 0:
        # 无经验增量（gain=0）且状态里没记录时，别把 0 当成等级下发
        final_level = HT.current_level(ctx.store, hid, 0)
    fill, has_res = _hero_resource_fill(
        ctx, hid, level=(final_level if final_level > 0 else None),
        exp=total, balances=balances)
    flags = ("HERO", "RESOURCE") if has_res else ("HERO",)
    ctx.log("加经验 hero=%d items=%s exp+%d -> total=%d lv=%d [placeholder]%s"
            % (hid, items, gain, total, final_level,
               ("  余额不足(现有,需求)=%s 已按离线语义放行" % short) if short else ""))
    return _emit_ack(ctx, 30032, "hero_addexp", fill=fill, flags=flags)


# ------------------------------------------------------------ 30040 碎片合成
def _merge(ctx, cs_cmd, payload):
    """CS_HERO_MERGE{itemId=fragId} -> SC_HERO_MERGE(30041)。

    `HeroData:GetIsCouldMerge()` 用 `ConfigData.hero_merge[defaultRank].frag_merge`
    算所需碎片数；服务端按同一张表扣，`hero_data[id].fragment` 反查角色。
    离线全解锁已有 93 角色，不再「发放新角色」，只扣碎片 + 留痕。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    frag = int(getattr(req, "itemId", 0) or 0)
    hid, rank = 0, 0
    if frag > 0:
        for k, cfg in (CT.get("hero_data") or {}).items():
            if isinstance(cfg, dict) and int(cfg.get("fragment", 0) or 0) == frag:
                hid, rank = int(k), int(cfg.get("rank", 0) or 0)
                break
    need = 0
    if rank > 0:
        mcfg = (CT.get("hero_merge") or {}).get(str(rank))
        if isinstance(mcfg, dict):
            need = int(mcfg.get("frag_merge", 0) or 0)
    import hero_truth as HT
    st = HT.state_of(ctx.store)
    balances, short = {}, {}
    merge_count = 0
    if frag > 0:
        if st is not None:
            # 先落状态，非重放才扣碎片（扣费在幂等闸之后，不会先扣后丢）。
            # ⚠️ 幂等键含**融合前的次数**：30040 只带 itemId、无流水号，
            # 服务端无法区分「重发包」与「玩家又攒够碎片融合一次」。取含次数
            # 的键 ⇒ 真实二次融合不会被挡（否则玩家点第二次没反应）；代价是
            # 重发包也会再融合一次 —— 与修复前一致，属协议边界，不假装做到。
            cur = int((st.merge_of(frag) or {}).get("count", 0) or 0)
            r = st.add_merge(frag, hid, rank, source="cs:30041",
                             idem_key="cs30041:%d@%d" % (frag, cur))
            merge_count = int(r.value or 0)
            if not r.replay and need > 0:
                balances, short = _consume(ctx, {frag: need})
        else:
            # 极端降级：拿不到 write_dir 时退回旧桶
            if need > 0:
                balances, short = _consume(ctx, {frag: need})
            d = ctx.store.load("hero_merges")
            key = str(frag)
            rec = dict(d.get(key) or {})
            rec["hero"] = hid
            rec["rank"] = rank
            rec["count"] = int(rec.get("count", 0) or 0) + 1
            rec["lastAt"] = int(time.time())
            d[key] = rec
            ctx.store.save("hero_merges", d)
            merge_count = rec["count"]
    if balances:
        from google.protobuf import json_format
        diff = {"resource": {"backpack": {"updates": {
            str(k): {"id": int(k), "count": int(v)} for k, v in balances.items()
        }}}}

        def _fill(m):
            json_format.ParseDict({"syncUpdateDiff": diff}, m,
                                  ignore_unknown_fields=True)

        out = _emit_ack(ctx, 30041, "hero_merge", fill=_fill, flags=("RESOURCE",))
    else:
        out = _emit_ack(ctx, 30041, "hero_merge")
    ctx.log("碎片合成 frag=%d -> hero=%d rank=%d 扣=%d 次数=%d%s"
            % (frag, hid, rank, need, merge_count,
               ("  余额不足(现有,需求)=%s 已按离线语义放行" % short) if short else ""))
    return out


# ------------------------------------------------------------ 30042 编队改名
def _formation_name(ctx, cs_cmd, payload):
    """CS_HERO_FormationNameFresh{id, name} -> SC_HERO_FormationNameFresh(30043)。

    客户端 `UINFmtTopNode:__OnEditFormationNameComplete` 只在**本地**改名字，
    服务端必须落盘，否则 `unlock_inject` 用服务器权威的 heroGroup.formation
    重建编队时名字回到默认。名字单独存 `formation_names.json`，避免和
    30038 的「编队本体整体替换」语义互相污染（30038 会整段覆盖 data/fairyUid）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    fid = int(getattr(req, "id", 0) or 0)
    name = str(getattr(req, "name", "") or "")
    if fid > 0 and name:
        d = ctx.store.load("formation_names")
        d[str(fid)] = name
        ctx.store.save("formation_names", d)
        ctx.log("编队改名 id=%d name=%s" % (fid, name))
    return _emit_ack(ctx, 30043, "hero_fmtname")


# ------------------------------------------------------------ 34529 天赋详情
def _talent_state(d, hid):
    """把 `hero_talents.json` 的 {heroId: {node:lv, choice_N:idx}} 折算成协议节点。"""
    per = d.get(str(hid)) or {}
    if not isinstance(per, dict):
        return {}
    choices = {}
    for k, v in per.items():
        if str(k).startswith("choice_"):
            try:
                choices[int(str(k)[7:])] = int(v)
            except (TypeError, ValueError):
                continue
    nodes = {}
    for k, v in per.items():
        if str(k).startswith("choice_"):
            continue
        try:
            nid = int(k)
        except (TypeError, ValueError):
            continue
        nodes[str(nid)] = {"id": nid, "lv": int(v), "idx": choices.get(nid, 0)}
    return nodes


def _talent_detail(ctx, cs_cmd, payload):
    """CS_HERO_TALENT_Detail（空请求）-> SC_HERO_TALENT_Detail(34530).data.talents。

    ⚠️ 客户端 `AllHeroTalentData:UpdateHeroTalent` 对 **_dic 里没有的 heroId**
    直接 `error("talent is nil")`；`HeroTalentData:UpdateHeroTalent` 对配置里
    没有的 nodeId 也会 error。所以只回 `hero_talent` 配置表里有、且**确实点过**
    天赋的角色/节点 —— 空状态就回空 talents（合法，客户端 pairs({}) 空转）。
    """
    import hero_truth as HT
    d = HT.all_saved_talents(ctx.store)
    cfg = CT.get("hero_talent") or {}
    talents = {}
    for hid_s in d.keys():
        if str(hid_s) not in cfg:
            continue
        nodes = _talent_state(d, hid_s)
        if not nodes:
            continue
        talents[str(hid_s)] = {"heroId": int(hid_s), "nodes": nodes}
    try:
        from google.protobuf import json_format
        m = R.REG.msg_class("proto_csmsg.SC_HERO_TALENT_Detail")()
        json_format.ParseDict({"data": {"talents": talents}}, m,
                              ignore_unknown_fields=True)
        body = m.SerializeToString()
    except Exception as e:
        print("[!] 34530 天赋详情构造失败: %s" % e)
        return None
    ctx.log("天赋详情 回显 %d 个角色的天赋节点" % len(talents))
    return [ctx.emit(34530, body, "hero_talent_detail")]


def talent_detail_data(store):
    """供 feature_p2 的 34527/34532 即时 diff 复用：返回 {hid: {heroId,nodes}}。"""
    import hero_truth as HT
    d = HT.all_saved_talents(store)
    cfg = CT.get("hero_talent") or {}
    out = {}
    for hid_s in d.keys():
        if str(hid_s) not in cfg:
            continue
        nodes = _talent_state(d, hid_s)
        if nodes:
            out[str(hid_s)] = {"heroId": int(hid_s), "nodes": nodes}
    return out


# ------------------------------------------------------------ 登记
def register_all():
    REGISTRY.register(Feature("hero_golevel", [30025], "hero_levels", "P2",
                              _go_level, shape_from="config:hero_golevel"))
    REGISTRY.register(Feature("hero_addexp", [30031], "hero_exp", "P2",
                              _add_exp, shape_from="config:hero_level"))
    REGISTRY.register(Feature("hero_merge", [30040], "hero_merges", "P2",
                              _merge, shape_from="config:hero_data+hero_merge"))
    REGISTRY.register(Feature("hero_fmtname", [30042], "formation_names", "P2",
                              _formation_name, shape_from="inject:10005 formation.name"))
    REGISTRY.register(Feature("hero_talent_detail", [34529], "hero_talents", "P2",
                              _talent_detail, shape_from="native:34530 data.talents"))


register_all()
