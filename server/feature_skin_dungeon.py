#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 养成深度（续）：人形皮肤（Skin）升级 / L2D 设置 + 人形专属副本（SubDungeon）。

走 feature_restore 框架（解析 → 落盘 → 构造 ret=0 SC），由 feature_handlers.register_all
统一登记进全局 REGISTRY，经 WriteHandlers 委托分发。

覆盖（FEATURE_GAPS §3-C「人形养成」皮肤 / 专属副本）：
  30130 皮肤 L2D 隐藏 / 30132 皮肤 L2D 语音开关 / 30134 皮肤升级
  34525 人形专属副本挑战

诚实边界（离线单机）：
- 10005 只有 heroGroup（含 basic.skinId 由 30046 换肤注入），**无 skinLevel / L2D 字段段**，
  故皮肤升级级别 / L2D 开关状态只落盘 write/hero_skins.json + 回合法 SC，重登保留依赖
  客户端本地缓存，与天赋/好感同档（标注诚实边界）。
- 30134 皮肤升级为本地自增（+1/次，无官服封顶信息），非官服数值。
- 30046 换肤（穿着）已在 nc_handlers._hero_skin_change 落盘 + 注入 10005 basic.skinId，
  本模块不做穿着，只做"升级 / L2D 设置"两类附加操作。
- 34525 **不是**「挑战专属副本」，而是「点星标收藏常用人形」
  （`UIPlotDungeon:OnClickFavouriteBtn` 唯一调用点；CS 只带 heroId、无胜负）。
  故只落 write/hero_favourite.json 作审计，**不写 hero_dungeon 进度域**；
  旧实现把它当挑战并留 `lastTryAt` 待认领，会让任意战斗胜利误记「副本通关+1」。
  通关标记若将来有真值来源，走 `feature_battle._claim_sub_dungeon` 的显式
  `pendingSubDungeon` 标记（当前无写者 → fail-closed）。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
from google.protobuf import json_format  # noqa: E402


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _to_dict(req):
    try:
        return json_format.MessageToDict(req, preserving_proto_field_name=True)
    except Exception:
        return {}


# ------------------------------------------------------------ 皮肤（30130/30132/30134）
SKIN_OPS = {
    30130: (30131, "l2dHidden", "hide"),
    30132: (30133, "l2dAudioOff", "off"),
    30134: (30135, "skinLevel", None),
}


def _skin_handler(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    op = SKIN_OPS.get(int(cs_cmd))
    if not op:
        return None
    sc, field, flag = op
    d = _to_dict(req)
    hero = int(d.get("hero", 0) or 0)
    if hero <= 0:
        ack, _ = Response.build(sc)
        return [ctx.emit(sc, ack, "skin")] if ack is not None else None
    skin = str(d.get("skin", 0) or 0)
    import hero_truth as HT
    st = HT.state_of(ctx.store)
    if st is not None:
        # 幂等键必须含「转换前状态」：开关是 A→B→A 的合法序列，
        # 只按键+目标值会在第三次命中幂等桶、静默不写盘。
        det = st.skins_of(hero)
        cur = int((det.get(field) or {}).get(skin, 0) or 0)
        if field == "skinLevel":
            st.set_skin_state(hero, field, skin, 1, source="cs:%d" % int(cs_cmd),
                              idem_key="cs%d:%d:%s@%d"
                              % (int(cs_cmd), hero, skin, cur))
        else:
            st.set_skin_state(hero, field, skin, bool(d.get(flag, False)),
                              source="cs:%d" % int(cs_cmd),
                              idem_key="cs%d:%d:%s@%d"
                              % (int(cs_cmd), hero, skin, cur))
        ctx.log("皮肤 %s hero=%d skin=%s %d->%s"
                % (field, hero, skin, cur,
                   "开关" if field != "skinLevel" else cur + 1))
    else:
        # 极端降级：拿不到 write_dir 时退回旧桶
        store = ctx.store.load("hero_skins")
        h = store.setdefault(str(hero), {})
        sub = h.setdefault(field, {})
        if field == "skinLevel":
            sub[skin] = int(sub.get(skin, 0) or 0) + 1
        else:
            sub[skin] = bool(d.get(flag, False))
        ctx.store.save("hero_skins", store)
    ack, _ = Response.build(sc)
    return [ctx.emit(sc, ack, "skin")] if ack is not None else None


# ------------------------------------------------------------ 常用人形标记（34525）
FAVOURITE_FILE = "hero_favourite"


def _favourite_handler(ctx, cs_cmd, payload):
    """34525 CS_HERO_SUB_DUNGEON{heroId} -> 34526。

    ⚠️ **这不是"挑战专属副本"**（2026-11-23 客户端实证）：唯一发送点是
    `Game.Friendship.PlotDungeon.UIPlotDungeon:OnClickFavouriteBtn` ——
    玩家在「人形专属副本」列表点星标时，先用 `SetIsFavouriteHero(not old)`
    改本地状态，再发这条 CS。CS 里只有 heroId，**没有胜负、没有结算、没有
    toggle 方向**（方向由客户端本地翻转）。

    旧实现把它当挑战处理（`tries+1` + 留 `lastHero/lastTryAt` 待认领标记），
    后果是：点一次星标 → 1 小时内任意一场战斗胜利都会被
    `feature_battle._claim_sub_dungeon` 记成「专属副本通关 +1」，凭空造进度。
    真机账本里该域一直是 0 条，正是因为这个误挂还没被踩到。

    现在只记「谁被标过」的审计事实，**不写任何进度域**；客户端侧的红星是
    纯本地内存状态（`HeroData.__isFavouriteHero`，10005 无该字段），
    服务端不声称能还原它。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    d = _to_dict(req)
    hero = int(d.get("heroId", 0) or 0)
    if hero <= 0:
        ack, _ = Response.build(34526)
        return [ctx.emit(34526, ack, "favourite")] if ack is not None else None
    store = ctx.store.load(FAVOURITE_FILE, {}) or {}
    marks = dict(store.get("marks") or {})
    rec = dict(marks.get(str(hero)) or {})
    rec["times"] = int(rec.get("times", 0) or 0) + 1
    rec["lastAt"] = _now_iso()
    # 红星方向：客户端点星标时先本地 SetIsFavouriteHero(not old) 再发这条
    # 只有 heroId 的 CS，服务端无从直接观测方向，只能按每次请求翻转记账；
    # 回灌侧读 marks[heroId]["on"] 写 basic.subscribeDungeon 复原红星。
    rec["on"] = not bool(rec.get("on", False))
    marks[str(hero)] = rec
    store["marks"] = marks
    store["lastHero"] = hero
    store["lastAt"] = time.time()
    ctx.store.save(FAVOURITE_FILE, store)
    ack, _ = Response.build(34526)
    return [ctx.emit(34526, ack, "favourite")] if ack is not None else None


# ------------------------------------------------------------ 登记
def register_all():
    for cs, (sc, field, flag) in SKIN_OPS.items():
        REGISTRY.register(Feature(
            "skin_%d" % cs, [cs], "hero_skins", "P2", _skin_handler,
            shape_from="none(10005 无 skinLevel/L2D 段；只落盘+回显)"))
    REGISTRY.register(Feature(
        "hero_favourite", [34525], FAVOURITE_FILE, "P2", _favourite_handler,
        shape_from="none(客户端本地星标；CS 只带 heroId，无进度真值)"))


register_all()
