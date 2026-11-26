#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""训练室 3 条（30211 入槽 / 30213 结算 / 30215 详情）。

## 客户端唯一状态源是 `detail.data`（map<槽位序号, TrainingSlotBase>）

`Game.Training.TrainingNetworkCtrl.lua` 三个 SC handler 全部只做一件事：

```lua
for k, v in pairs(msg.detail.data) do self:__UpdateSlotData(v) end
```

`__UpdateSlotData(data)` 用 `data.idx` 去 `PlayerDataCenter.trainingSlotDatas[index]`
里找槽，**找不到就 error("Training slot index is null")**。所以：

* `idx` 必须落在 1..N（N = `training[Slot]` 的条数，本地配置是 **5**）；
* **空槽绝不能下发**。`TrainingSlotData:UpdateTrainingData()` 是逐字段整体覆盖，
  proto3 未设标量读出来是 `0` 而不是 `nil`，一旦把空槽下发成 `hero=0`，
  客户端就会认为「0 号英雄在训练」，进结算界面时
  `PlayerDataCenter.heroDic[0]` 为 nil → `error("找不到玩家，id=0")`。
  正确做法：Detail 只发**有人的槽**，空槽保持 `InitTrainingData()` 的 nil 状态。

## 时长与效率都来自本地配置，服务端只做落盘 + 回显

* 时长：`game_config.trainingTimeCfg = [1, 2, 60]`，`effType` 1/2/3 → 1/2/60 分钟；
* 效率：`training[3]`（Efficiency）是 10 档表，`effectiveness` 是 **0-based** 下标
  （客户端 `UITrainingState` 里 `type_id = effectiveness + 1` 反查 `training_para`）。

## 诚实边界

结算只清槽位并回 `realExp`，**英雄经验不真的入账**：30214 的 proto 没有
`syncUpdateDiff`，客户端也不校验英雄经验，服务端凭空补一条 30026 属于另一域
的副作用，收益小于风险。要让英雄真升级，得走 `feature_hero_growth` 的经验链路。
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "training"
DETAIL_CS = 30215
DETAIL_SC = 30216

SLOT_GROUP = 1        # training[1] = Slot 表
EFF_GROUP = 3         # training[3] = Efficiency 表
DEFAULT_SLOTS = 5


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now():
    return int(time.time())


def _slot_cfgs():
    """`training[Slot]` 原始 list（脏数据一律返回空 list，不抛）。"""
    try:
        table = CFG.get("training") or []
        grp = table[SLOT_GROUP - 1] if len(table) >= SLOT_GROUP else []
        return grp if isinstance(grp, list) else []
    except Exception:
        return []


def _slot_count():
    n = len(_slot_cfgs())
    return n if n > 0 else DEFAULT_SLOTS


def _eff_at(effectiveness):
    """按 0-based 下标取效率档的 `training_para`（每分钟经验）。"""
    try:
        table = CFG.get("training") or []
        grp = table[EFF_GROUP - 1]
        idx = max(0, _int(effectiveness))
        if 0 <= idx < len(grp):
            return _int(grp[idx].get("training_para"), 0)
    except Exception:
        pass
    return 0


def _minutes(eff_type):
    """`effType` → 训练分钟数（trainingTimeCfg 1-based）。默认 2 分钟。"""
    try:
        g = CFG.get("game_config") or {}
        cfg = g.get("trainingTimeCfg") or []
        i = _int(eff_type, 1) - 1
        if 0 <= i < len(cfg):
            return max(1, _int(cfg[i], 2))
    except Exception:
        pass
    return 2


def _state(ctx):
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if st.get("_inited"):
        return st
    st = {"slots": {}, "_inited": True}
    _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _fill_slot(msg, p):
    msg.idx = _int(p.get("idx"))
    msg.hero = _int(p.get("hero"))
    msg.effectiveness = _int(p.get("effectiveness"))
    msg.startTm = _int(p.get("startTm"))
    msg.overTm = _int(p.get("overTm"))
    msg.extraNum = _int(p.get("extraNum"))


def _ack(ctx, sc_cmd, slot=None, extra=None):
    """ret=0 + detail.data（只含本次变化的槽）。"""
    def fill(m):
        if slot:
            _fill_slot(m.detail.data[_int(slot.get("idx"))], slot)
        if extra:
            for k, v in extra.items():
                # proto3 未赋值的标量读出来就是 0（falsy），不能用取值判存在，
                # 必须查 DESCRIPTOR —— 否则 realExp 这类字段永远写不进去。
                if k in m.DESCRIPTOR.fields_by_name:
                    setattr(m, k, v)

    raw, _ = Response.build(sc_cmd, fill=fill)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "training")]


# ---------------------------------------------------------------- 30215 详情
def _detail(ctx, cs_cmd, payload):
    """30215 -> 30216：只下发有人的槽（空槽必须缺席，理由见模块头）。

    ⚠️ 2026-11-19 真机实证：`CS_TRAINING_Detail` 16 次请求里 12 次回 **0 字节**。
    原因是「只发有人的槽」被写成了「没有槽就什么都不填」—— `m.detail` 从未被
    touch，proto3 不序列化空子消息 → 整包 0B。而客户端第一行就是
    `for k, v in pairs(msg.detail.data)`，`msg.detail` 为 nil → `pairs(nil)` →
    LuaException → **训练页整页打不开**。

    正确做法：`detail` 子消息必须存在（`SetInParent`），`data` 是空 map。
    这样 `pairs({})` 安全跳过、槽位保持 `InitTrainingData()` 的未训练状态，
    同时绝不出现 `hero=0` 的伪槽位（模块头那条边界的本意）。
    """
    st = _state(ctx)
    slots = st.get("slots") or {}

    def fill(m):
        m.detail.SetInParent()          # 空的 detail 也必须在 wire 上（否则 0 字节）
        for p in slots.values():
            _fill_slot(m.detail.data[_int(p.get("idx"))], p)

    raw, _ = Response.build(DETAIL_SC, fill=fill)
    if raw is None:
        return None
    return [ctx.emit(DETAIL_SC, raw, "training")]


# ---------------------------------------------------------------- 30211 入槽
def _slot_hero(ctx, cs_cmd, payload):
    """30211 CS_TRAINING_SlotHero{heroId, slotIdx, effType} -> 30212。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero = _int(getattr(req, "heroId", 0))
    idx = _int(getattr(req, "slotIdx", 0))
    eff = _int(getattr(req, "effType", 1))
    n = _slot_count()
    if hero <= 0 or not (1 <= idx <= n):
        ctx.log("[训练室] 入槽忽略：hero=%s slot=%s（有效槽 1..%d）" % (hero, idx, n))
        return _ack(ctx, 30212)
    st = _state(ctx)
    # 同一个英雄不能同时占两个槽（客户端列表里也不会给，但存档里可能残留）
    for k, p in list(st["slots"].items()):
        if _int(p.get("hero")) == hero:
            st["slots"].pop(k, None)
    now = _now()
    slot = {
        "idx": idx, "hero": hero,
        "effectiveness": max(0, eff - 1),       # 客户端 0-based 索引
        "startTm": now,
        "overTm": now + _minutes(eff) * 60,
        "extraNum": 0,
    }
    st["slots"][str(idx)] = slot
    _save(ctx, st)
    ctx.log("[训练室] 槽%d 放入英雄%s（%d 分钟，效率档%d）"
            % (idx, hero, _minutes(eff), slot["effectiveness"]))
    return _ack(ctx, 30212, slot)


# ---------------------------------------------------------------- 30213 结算
def _settle(ctx, cs_cmd, payload):
    """30213 CS_TRAINING_Settle{slotIdx} -> 30214。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    idx = _int(getattr(req, "slotIdx", 0))
    st = _state(ctx)
    slot = st["slots"].get(str(idx))
    if slot is None:
        ctx.log("[训练室] 结算槽%d 忽略：槽位为空" % idx)
        return _ack(ctx, 30214, {"idx": idx})
    minutes = max(0, (_int(slot.get("overTm")) - _int(slot.get("startTm"))) // 60)
    real_exp = _eff_at(slot.get("effectiveness")) * minutes
    st["slots"].pop(str(idx), None)
    _save(ctx, st)
    ctx.log("[训练室] 槽%d 结算英雄%s，获得经验 %d" % (idx, slot.get("hero"), real_exp))
    # 只回 idx（其余字段缺省）：客户端拿到后会自己 Empty() 清槽
    return _ack(ctx, 30214, {"idx": idx},
                extra={"realExp": real_exp, "refund": 0, "overflow": 0})


def register_all():
    REGISTRY.register(Feature(
        "training_detail", [DETAIL_CS], STATE_FILE, "P2", _detail,
        shape_from="TrainingNetworkCtrl:__OnRecvTrainingDetail"))
    REGISTRY.register(Feature(
        "training_slot_hero", [30211], STATE_FILE, "P2", _slot_hero,
        shape_from="TrainingNetworkCtrl:__OnRecvSlotHero"))
    REGISTRY.register(Feature(
        "training_settle", [30213], STATE_FILE, "P2", _settle,
        shape_from="TrainingNetworkCtrl:__OnRecvTrainingSettle"))


register_all()
