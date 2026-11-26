#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""33744 -> 33745 单个活动详情（SC_ACTIVITY_SingleConcreteInfo）应答构造。

## 为什么需要这个模块

客户端打开活动页时（``ActivityFrameOpenFunc.lua`` 的 41 个 ``eActivityType``
分支），会按 ``activityFrameData:GetActivityFrameId()`` 发
``CS_ACTIVITY_SingleConcreteInfo{id}``，并在回调里读 **一个且仅一个** 字段，
例如::

    CardSet(36)        -> msg.ActivityCard      -> InitActCardSet(...)
    Anniversary23(40)  -> msg.activityAnniv    -> AddAnniversary23(msg)
    Carnival23(33)     -> msg.activityCarnival2023
    BlackHole(42)      -> msg.activityBlackHole

离线服务端此前让这条请求走 ``_reply()`` 的「proto 空消息兜底」，回 **0B 空
应答**；``AddAnniversary23`` 这类消费者直接读 ``msg.actId``，拿不到数据就
表现为「活动静默不进 / 页面空白」（PITFALLS V.7）。

## 形状与数值来源（不依赖官服在线、不依赖解包目录）

* **字段形状**：``SC_ACTIVITY_SingleConcreteInfo`` 的 proto 定义 +
  ``SC_ACTIVITY_ConcreteInfos``(33742) 的官服全量形状
  （``analysis/official_activity_shape_20261108.json``，11 类活动真实字段）。
  二者是「单活动 / 全量活动」的同构消息，但**字段号不同**，不能整段字节互解。
* **活动类型映射**：``ActivityFrameEnum.eActivityType`` 数值表 +
  ``ActivityFrameOpenFunc.lua`` 回调读取的字段名，固化为 ``TYPE_FIELD``。
* **id -> (type, activity_id)**：本地快照 ``server/data/config_tables.json.gz``
  的 ``activity`` 表（800 条），**不读** ``analysis/decompiled/``。
* **进度数值**：只构造「合法最小进度」（actId / bp / storage 等），静态官方
  数值、任务链、概率、奖励表由客户端 ConfigData + 本地快照提供；
  **不落盘任何官服账号数据 / 不回放官服字节**（沿用 official_activity_extract
  纪律）。

## 重要边界（2026-11-10 官服实采修正）

官服已登录会话里抓 **不到** 33744/33745：官服登录突发下发的 33742 已包含
全部在架活动数据，且官服当前仅 1 个活动开放，客户端不会补拉单个详情。
所以「去官服抓按需详情帧」这条路本身不成立，只能按 proto + 33742 形状推导。
证据见 ``server/captures/official_session_20261110_1940.pcap``。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nc_registry import REG          # noqa: E402
import config_tables                 # noqa: E402
import config_adapter                # noqa: E402  (B 类表按 proto 折算：官方数值/任务链/概率)

FQ_SC = "proto_csmsg.SC_ACTIVITY_SingleConcreteInfo"
FQ_CS = "proto_csmsg.CS_ACTIVITY_SingleConcreteInfo"
CMD_CS = 33744
CMD_SC = 33745

# ActivityFrameEnum.eActivityType 数值 -> ActivityFrameOpenFunc 回调读取的 msg.字段
# 来源：analysis/luascripts_dec/Game.ActivityFrame.ActivityFrameEnum.lua:10-70
#       analysis/luascripts_dec/Game.ActivityFrame.ActivityFrameOpenFunc.lua
# 固化在这里是为了让运行时**不依赖解包目录**（移植性纪律）。
TYPE_FIELD = {
    10: "activtySectorHero",           # HeroGrow
    11: "activitySectorIIData",        # SectorII
    12: "activityValentine",           # WhiteDay
    13: "activityRefreshDungeon",      # RefreshDun
    14: "activityUserReturn",          # Comeback
    15: "activityQuest",               # Task
    16: "activityRound",               # Round
    17: "activityCarnival",            # Carnival
    18: "activityTinyGame",            # HistoryTinyGame
    19: "activityDailyChallenge",      # DailyChallenge
    20: "activitySummer2022",          # SectorIII
    21: "activityAnnivSign",           # SignInMiniGame
    22: "activityHalloween",           # Hallowmas
    24: "activitySpring",              # Spring
    25: "activityWinter23",            # Winter23
    26: "activityInvitation",          # Invitation
    27: "activityAnswer",              # EventWeeklyQA
    31: "activitySeason",              # Season
    32: "activitySaveMoney",           # SaveMoney
    33: "activityCarnival2023",        # ActivityCarnival23
    34: "activityLuckyRaffle",         # LuckyRaffle
    36: "ActivityCard",                # CardSet（委任布战）
    38: "activityExploreFund",         # ExplorationFund
    39: "activitySignTheater",         # ShortTheatre
    40: "activityAnniv",               # Anniversary23（三周年 / NormalEnterLobby）
    41: "activityFlipCards",           # FlipCard
    42: "activityBlackHole",           # ActBlackHole（质量寻测）
    43: "activitySkinLimit",           # SkinLimit
    44: "activityReturnNewSystem",     # 老玩家回归新系统（ComebackNewSystem；
                                       #   ActivityFrameNetworkCtrl:360 读 msg.activityReturnNewSystem）
    45: "activitySteinsGate",          # SteinsGate
    46: "activityMashUp",              # SteinsGateMiniGame
    48: "activityHazeGift",            # HazeGift
    49: "activityDrawLottery",         # DrawLottery
    50: "activityCollectFortune",      # CollectFortune
    51: "activityTreasureHunt",        # Spring24
    53: "tinyGameCenterGame",          # SoundPlayMiniGame
    54: "activtySectorHeroLite",       # HeroGrowV3
    55: "activtyOrder",                # SignInLiveStream
    56: "activityCarnival24",          # Carnival24
    57: "activityBound",               # Bond
    58: "activityDelivery",            # DeliverySimulator
    59: "activityAnniv24",             # ActAnniversary24
    60: "tinyGameCenterGame",          # Brotato
}


def frame_info(frame_id):
    """从本地 activity 快照查 (type, activity_id)；查不到返回 None。

    activity 表主键就是 actFrameId（如 36001），``type`` 是活动类型数值，
    ``activity_id`` 是 33742 各玩法 elem 里的 actId。
    """
    try:
        table = config_tables.get("activity")
    except Exception:
        return None
    row = table.get(str(frame_id)) or table.get(frame_id)
    if not isinstance(row, dict):
        return None
    try:
        typ = int(row.get("type") or int(frame_id) // 1000)
        act_id = int(row.get("activity_id") or 0)
    except (TypeError, ValueError):
        return None
    return typ, act_id


def _fill_cardset(e):
    """CardSet 单 elem 的完整合法字段（与 33742 注入同构，PITFALLS V.3 #5）。

    ActivityCardSetData:UpdateCardSetData 要 storage(cat 1/2)；
    CardSetData:_UpdRankRound 要 rankRoundData[1..8]；
    GetCardSetCurBattleNum 要 dungeonStep。缺任一条都会 LuaError。
    """
    e.bp.level = 1
    for cat in (1, 2):
        st = e.storage.add()
        st.cat, st.round, st.point, st.dungeonStep = cat, 1, 0, 0
        st.curRoundData.SetInParent()
    for rid in range(1, 9):
        rr = e.rankRoundData[rid]
        rr.cat, rr.round, rr.point, rr.dungeonStep = 2, rid, 0, 0
        rr.curRoundData.SetInParent()
    e.lastRankRoundId = 1
    return e


def build(frame_id, payload=None):
    """构造 33745 应答字节；任何异常都退化为「空但合法」的消息，绝不抛给客户端。
    ``payload`` 保留给调用方传入已解码请求（可选），当前只用 frame_id。
    """
    cls = REG.msg_class(FQ_SC)
    if cls is None:
        return None
    m = cls()
    info = frame_info(frame_id)
    if info is None:
        return m.SerializeToString()
    typ, act_id = info
    field = TYPE_FIELD.get(typ)
    if not field:
        return m.SerializeToString()
    fd = m.DESCRIPTOR.fields_by_name.get(field)
    if fd is None:
        # 字段号/名字与客户端版本不一致时静默退化，不污染应答
        return m.SerializeToString()
    try:
        # 不用 fd.label：新版 protobuf 的 upb FieldDescriptor 没有该属性
        # （2026-11-10 实测 AttributeError 会被下面的兜底吞掉 → 静默回 0B）。
        # 这些字段都是 message 类型，repeated 容器有 .add()、单消息没有。
        container = getattr(m, field)
        sub = container.add() if hasattr(container, "add") else _set_in_parent(container)
        if "actId" in sub.DESCRIPTOR.fields_by_name:
            sub.actId = act_id
        elif "actLongId" in sub.DESCRIPTOR.fields_by_name:
            # type 55 SignInLiveStream / 53 / 60 TinyGameCenter 的 elem 主键叫
            # ``actLongId``（= actFrameId，如 55001），不是 ``actId``。
            # 不给它赋值就是发一个**空 element**，而
            # ``ActSigninLiveStreamCtrl:UpdateSILSDataByMsg`` 第一二行是
            #     local actFrameId = msg.actLongId            -- 0
            #     local actFrameData = actFrameCtrl:GetActivityFrameData(0)  -- nil
            #     local actId = actFrameData:GetActId()       -- attempt to index nil
            # —— 空 element 比「不发这一帧」更糟：ipairs 会真的进循环一次然后崩。
            # 2026-11-16 实测 55001 每次登录都踩这一行（33745 bytes=3 的 a20300 就是它）。
            sub.actLongId = int(frame_id)
        if typ == 36:
            _fill_cardset(sub)
        # —— B 类表折算：把官方数值/任务链/概率折算进子消息（best-effort）——
        config_adapter.enrich_activity(typ, sub,
                                      {"frame_id": frame_id, "act_id": act_id})
    except Exception:
        # 子消息结构与预期不符（如 ActivityTinyGame 无 actId）：保留已设置的
        # 空消息字段即可，客户端至少拿到非 nil 的 msg.<field>。
        pass
    return m.SerializeToString()


def _set_in_parent(sub):
    sub.SetInParent()
    return sub


def describe(frame_id):
    """给日志/自检用的可读摘要。"""
    info = frame_info(frame_id)
    if info is None:
        return {"frame_id": frame_id, "known": False}
    typ, act_id = info
    field = TYPE_FIELD.get(typ)
    return {"frame_id": frame_id, "known": True, "type": typ,
            "activity_id": act_id, "field": field}


def decode_request(payload):
    """解出 CS_ACTIVITY_SingleConcreteInfo.id；失败返回 0。"""
    try:
        _, msg = REG.decode(CMD_CS, payload or b"")
        if msg is not None:
            return int(getattr(msg, "id", 0) or 0)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    import json
    ids = [int(x) for x in sys.argv[1:]] or [36001, 36003, 36005, 40001, 40002,
                                             33002, 42003]
    for i in ids:
        d = describe(i)
        blob = build(i)
        print("%-7d %-5s type=%-4s actId=%-3s field=%-24s %dB" %
              (i, "OK" if d["known"] else "MISS", d.get("type", "-"),
               d.get("activity_id", "-"), str(d.get("field")), len(blob or b"")))
