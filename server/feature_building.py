#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""建筑 5 条（30071 建造 / 30073 升级 / 30075 移动 / 30082 取消 / 30086 确认完成）。

## 为什么这 5 条必须回 diff，不能只回 ret=0

`Game.Oasis.BuildingNetworkCtrl.lua` 的成功分支只做两件事：
`CollectDiffReward` + `AddWaitData`，**完全不碰本地 `built` 表**。
建筑状态的唯一入口是 `OnRecvBuildingSyncUpdateDiff`：

```lua
function BuildingNetworkCtrl:OnRecvBuildingSyncUpdateDiff(msg)
  for _, v in pairs(msg.update) do self:UpdateBuildingData(v) end
  ...
  local lastData = table.remove(self.lastSendDataList, 1)
  if lastData.type == LastSendType.BuildingConstruct then
    oasisCtroller:ConstructComplete(lastData.id)     -- 播完成动画
  ...
```

而且 `OnRecvBuildingSyncUpdateDiff` 与 `syncUpdateDiff.building` 是**同一个函数**
（`Framework.Network.NetworkDiffDeliver.lua:88-91` 直接转发），所以回
`diff.building` 即可，不必额外推一条 30079。

## ★ 必须回**完整字段**，否则主城建筑会跳到原点

`OasisBuildingData:Update(data)` 是**整体赋值**：

```lua
self.level = data.level
self.state = data.state
self.position = Vector2.New(data.x, data.y)   -- 缺字段 = 0
self.over = data.over
self.area = data.area
```

所以 diff 里每条 `BuildingBase` 都必须带 `id/level/state/x/y/over/area`。
只回 `{id, level}` 会把 75 栋全部搬到 (0,0)。

## 基线从哪来：30078 只有 id/level/state

静态分片 `sections.json['30078']` 的 `data` 是 75 条 `{id, level, state}`，
**没有坐标**。而 `30079` 官方帧我们没录到（`sections.json` 里没有）。
⇒ 初始状态一律 `x=y=0, area=0, over=0`，与**现在客户端拿到的值完全一致**
（现在也是缺省 0，主城显示正常），所以升级不会造成任何位移。
坐标只在 30075 Move 时由客户端上报写入。

## 语义选择

| CS | 行为 | 理由 |
|---|---|---|
| 30071 Construct | 新增 `level=1, state=Normal` | 建造完成态。离线没有计时服务，留 `Create` 会永远转圈 |
| 30073 Upgrade | `level+1, state=Normal, over=0` | 同上，跳过升级倒计时 |
| 30075 Move | 改 x/y/area | 客户端上报什么就是什么 |
| 30082 Cancel | `state=Normal, over=0` | 取消建造/升级，回到正常态 |
| 30086 ConfirmOver | `state=Normal, over=0` | 确认完成 |

**护栏**：建造的 id 必须在 `oasis_building` 配置里且尚未建造；升级不超过
`oasis_building_level[build_id]` 的档位数。越界一律只回 `ret=0` 不改状态。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "buildings"
DETAIL_SC = 30078

STATE_NONE = 0
STATE_CREATE = 1
STATE_NORMAL = 2
STATE_UPGRADE = 3


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _max_level(build_id):
    """建筑等级档位数（`oasis_building_level[build_id]` 是 list，长度即上限）。"""
    try:
        table = CFG.get("oasis_building_level") or {}
        cfg = table.get(str(_int(build_id)))
        if isinstance(cfg, list):
            return len(cfg)
        if isinstance(cfg, dict):
            return len(cfg)
    except Exception:
        pass
    return 99          # 读不到就不拦（离线单机不该因为配置缺失而卡住玩法）


def _known(build_id):
    """建筑 id 是否在 `oasis_building` 配置里。"""
    try:
        table = CFG.get("oasis_building") or {}
        return str(_int(build_id)) in table
    except Exception:
        return True    # 读不到就放行（同上）


def _state(ctx):
    """读落盘状态；首次访问时从 30078 分片克隆 75 栋的 {id,level,state}。"""
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if st.get("_inited"):
        return st
    built = {}
    try:
        base = (ctx.shard.frame(DETAIL_SC) or {}) if ctx.shard is not None else {}
        for row in (base.get("data") or []):
            bid = _int(row.get("id"))
            if bid <= 0:
                continue
            built[str(bid)] = {
                "id": bid,
                "level": _int(row.get("level")),
                # 分片里是 enum 名（"BuildingStateNormal"），落盘统一存整数
                "state": _enum_num(row.get("state")),
                "x": 0, "y": 0, "area": 0, "over": 0, "fix": False,
            }
    except Exception as e:
        ctx.log("[建筑] 读取 30078 基线失败（用空集兜底）: %s" % e)
    st = {"built": built, "_inited": True}
    _save(ctx, st)
    return st


def _enum_num(v):
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        if v.endswith("Normal"):
            return STATE_NORMAL
        if v.endswith("Create"):
            return STATE_CREATE
        if v.endswith("Upgrade"):
            return STATE_UPGRADE
    return STATE_NORMAL


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _ack(ctx, sc_cmd, row=None):
    """构造 ret=0；row 非空时带 diff.building.update 一条完整记录。"""

    def fill(m):
        if not row:
            return
        e = m.syncUpdateDiff.building.update.add()
        e.id = _int(row.get("id"))
        e.level = _int(row.get("level"))
        e.state = _int(row.get("state"))
        e.x = _int(row.get("x"))
        e.y = _int(row.get("y"))
        e.over = _int(row.get("over"))
        e.area = _int(row.get("area"))
        e.fix = bool(row.get("fix", False))

    raw, _ = Response.build(sc_cmd, fill=fill if row else None,
                            flags=("BUILDING",) if row else ())
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "building")]


# ---------------------------------------------------------------- 30071 建造
def _construct(ctx, cs_cmd, payload):
    """30071 CS_BUILDING_Construct{id,x,y,area} -> 30072。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    bid = _int(getattr(req, "id", 0))
    if bid <= 0:
        return _ack(ctx, 30072)
    st = _state(ctx)
    if str(bid) in st["built"]:
        ctx.log("[建筑] 建造 %s 忽略：已存在" % bid)
        return _ack(ctx, 30072)
    if not _known(bid):
        ctx.log("[建筑] 建造 %s 忽略：oasis_building 无此配置" % bid)
        return _ack(ctx, 30072)
    row = {
        "id": bid, "level": 1, "state": STATE_NORMAL,
        "x": _int(getattr(req, "x", 0)),
        "y": _int(getattr(req, "y", 0)),
        "area": _int(getattr(req, "area", 0)),
        "over": 0, "fix": False,
    }
    st["built"][str(bid)] = row
    _save(ctx, st)
    ctx.log("[建筑] 建造 %s（共 %d 栋）" % (bid, len(st["built"])))
    return _ack(ctx, 30072, row)


# ---------------------------------------------------------------- 30073 升级
def _upgrade(ctx, cs_cmd, payload):
    """30073 CS_BUILDING_Upgrade{id} -> 30074。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    bid = _int(getattr(req, "id", 0))
    st = _state(ctx)
    row = st["built"].get(str(bid))
    if row is None:
        ctx.log("[建筑] 升级 %s 忽略：尚未建造" % bid)
        return _ack(ctx, 30074)
    cap = _max_level(bid)
    if _int(row.get("level")) >= cap:
        ctx.log("[建筑] 升级 %s 忽略：已达上限 %d 级" % (bid, cap))
        return _ack(ctx, 30074)
    row = dict(row)
    row["level"] = _int(row.get("level")) + 1
    row["state"] = STATE_NORMAL
    row["over"] = 0
    st["built"][str(bid)] = row
    _save(ctx, st)
    ctx.log("[建筑] 升级 %s -> %s 级" % (bid, row["level"]))
    return _ack(ctx, 30074, row)


# ---------------------------------------------------------------- 30075 移动
def _move(ctx, cs_cmd, payload):
    """30075 CS_BUILDING_Move{id,x,y,area} -> 30076。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    bid = _int(getattr(req, "id", 0))
    st = _state(ctx)
    row = st["built"].get(str(bid))
    if row is None:
        ctx.log("[建筑] 移动 %s 忽略：尚未建造" % bid)
        return _ack(ctx, 30076)
    row = dict(row)
    row["x"] = _int(getattr(req, "x", row.get("x", 0)))
    row["y"] = _int(getattr(req, "y", row.get("y", 0)))
    row["area"] = _int(getattr(req, "area", row.get("area", 0)))
    st["built"][str(bid)] = row
    _save(ctx, st)
    ctx.log("[建筑] 移动 %s -> (%s,%s) area=%s"
            % (bid, row["x"], row["y"], row["area"]))
    return _ack(ctx, 30076, row)


# ------------------------------------------------- 30082 取消 / 30086 确认完成
def _close_build(ctx, cs_cmd, payload, sc_cmd, label):
    """取消建造与确认完成是**同一个状态迁移**（state=NORMAL, over=0）。

    客户端那边只是两个入口：30082 中途取消、30086 看广告/等待后确认。
    原先两份实现逐字相同（2026-11-13 相似度 1.00），已合并 —— 以后若要加
    「取消返还资源」「完成后给首通奖励」这类逻辑，只改这一处即可，
    不会出现只补了一个入口的情况。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    bid = _int(getattr(req, "id", 0))
    st = _state(ctx)
    row = st["built"].get(str(bid))
    if row is None:
        return _ack(ctx, sc_cmd)
    row = dict(row)
    row["state"] = STATE_NORMAL
    row["over"] = 0
    st["built"][str(bid)] = row
    _save(ctx, st)
    ctx.log("[建筑] %s %s" % (label, bid))
    return _ack(ctx, sc_cmd, row)


def _cancel(ctx, cs_cmd, payload):
    """30082 CS_BUILDING_Cancel{id} -> 30083。"""
    return _close_build(ctx, cs_cmd, payload, 30083, "取消建造/升级，回到正常态")


def _confirm_over(ctx, cs_cmd, payload):
    """30086 CS_BUILDING_ConfirmOver{id} -> 30087。"""
    return _close_build(ctx, cs_cmd, payload, 30087, "确认完成")


def register_all():
    REGISTRY.register(Feature(
        "building_construct", [30071], STATE_FILE, "P2", _construct,
        shape_from="Game.Oasis.BuildingNetworkCtrl.lua:OnRecvBuildingConstruct"))
    REGISTRY.register(Feature(
        "building_upgrade", [30073], STATE_FILE, "P2", _upgrade,
        shape_from="BuildingNetworkCtrl:OnRecvBuildingUpgrade"))
    REGISTRY.register(Feature(
        "building_move", [30075], STATE_FILE, "P2", _move,
        shape_from="BuildingNetworkCtrl:OnRecvBuildingMove"))
    REGISTRY.register(Feature(
        "building_cancel", [30082], STATE_FILE, "P2", _cancel,
        shape_from="BuildingNetworkCtrl:OnRecvBuildingCancel"))
    REGISTRY.register(Feature(
        "building_confirm", [30086], STATE_FILE, "P2", _confirm_over,
        shape_from="BuildingNetworkCtrl:OnRecvBuildingConfirmOver"))


register_all()
