#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扇区领奖 3 条（30275 成就宝箱 / 30280 首通奖励 / 30282 驻民解锁）。

## 客户端取证（analysis/luascripts_dec/Game.Sector.SectorNetworkCtrl.lua）

```lua
function SectorNetworkCtrl:OnRecvPickReward(msg)          -- 30276
  if msg.ret == None then
    PlayerDataCenter.sectorAchievementDatas:UpdateAchivData(msg)   -- 只用 sectorId + id
    MsgCenter:Broadcast(eMsgEventId.SectorPickReward, msg.sectorId, msg.id)
  ...
  NetworkManager:HandleDiff(msg.syncUpdateDiff)
end

function SectorNetworkCtrl:On_SECTOR_BattleFirstRewardPick(msg)   -- 30281
  if msg.ret == None then
    MsgCenter:Broadcast(eMsgEventId.PickFirstReward, msg.rewards)  -- 用 rewards 弹窗
  ...
end

function SectorNetworkCtrl:SC_SECTOR_Resident_Unlock(msg)         -- 30283
  ... PlayerDataCenter.sectorStage:SetSectorCostBuy(self._Resident_Unlock_Tab.sectorId)
end
```

`SectorAchievementData:UpdateAchivData` 只读 `msg.sectorId` / `msg.id` 把
`boxPicked[achivId] = true`，**不看 diff**。所以 30276 只要 `ret=0` 带上这两个字段
即可让界面变灰，奖励另走 `resource` diff。

## 奖励来源

* 30275 → `sector_achievement`（list of 分组，每组是成就 list，按 `id` 匹配，
  取 `achivRewardIds / achivRewardNums`）
* 30280 → `sector_stage[id].first_reward_ids / first_reward_nums`

**配置查不到就不发**（返回 ret=0，界面依然标记已领）。宁可少发也不编造物品 id。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
import first_clear                                           # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "sector_reward"


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _pairs(ids, nums):
    out = {}
    ids = list(ids or [])
    nums = list(nums or [])
    for i, iid in enumerate(ids):
        iid = _int(iid)
        if iid <= 0:
            continue
        n = _int(nums[i]) if i < len(nums) else 0
        out[iid] = out.get(iid, 0) + (n if n > 0 else 1)
    return out


def _achiv_groups():
    try:
        table = CFG.get("sector_achievement") or []
    except Exception:
        return []
    return list(table.values()) if isinstance(table, dict) else list(table)


def _achiv_rows(sector_id):
    """`sector_achievement[sectorId-1]`：sector 配置里 achievement=30N 对应第 N 组。

    配置实况（623 表快照）：`sector` 119 条里只有 **1~5 号** 带
    `achievement = 301~305`，`sector_achievement` 正好 5 组 × 3 条（id=1/2/3，
    第一组首条省略 id 字段但语义上是 1）。所以「扇区成就」只存在 1~5 号。
    """
    groups = _achiv_groups()
    idx = _int(sector_id) - 1
    if 0 <= idx < len(groups):
        grp = groups[idx]
        rows = list(grp.values()) if isinstance(grp, dict) else list(grp or [])
        return [r for r in rows if isinstance(r, dict)]
    return []


def achiv_ids(sector_id):
    """该扇区的成就 id 列表（缺 `id` 字段的按行号补 1-based）。"""
    out = []
    for i, row in enumerate(_achiv_rows(sector_id)):
        out.append(_int(row.get("id")) or (i + 1))
    return out


def _achiv_reward(sector_id, achiv_id):
    """按扇区分组取成就奖励，返回 {itemId: num}。"""
    target = _int(achiv_id)
    if target <= 0:
        return {}
    rows = _achiv_rows(sector_id)
    for i, row in enumerate(rows):
        rid = _int(row.get("id")) or (i + 1)
        if rid == target:
            return _pairs(row.get("achivRewardIds"), row.get("achivRewardNums"))
    return {}


def _first_reward(stage_id):
    """sector_stage[stageId] 的首通奖励。"""
    try:
        row = (CFG.get("sector_stage") or {}).get(str(_int(stage_id))) or {}
    except Exception:
        return {}
    return _pairs(row.get("first_reward_ids"), row.get("first_reward_nums"))


def _state(ctx):
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if not st.get("_inited"):
        st = {"box": {}, "first": {}, "_inited": True}
        _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _grant(ctx, gains, dedupe_key):
    """发奖并返回 resource diff 字节（幂等）。"""
    if not gains or ctx.backpack is None:
        return None
    _, diff = ctx.backpack.grant(gains, dedupe_key=dedupe_key)
    return diff


# ---------------------------------------------------------------- 30275 成就宝箱
def _pick_reward(ctx, cs_cmd, payload):
    """30275 CS_SECTOR_PickReward{sectorId,id} -> 30276。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sector_id = _int(getattr(req, "sectorId", 0))
    achiv_id = _int(getattr(req, "id", 0))
    if sector_id <= 0 or achiv_id <= 0:
        return None
    st = _state(ctx)
    key = "%d:%d" % (sector_id, achiv_id)
    if st["box"].get(key):
        # 已领过也必须回包：客户端 `SendPickReward` 是 StartWait，
        # 不回包 → 这次等待永挂（之后所有扇区操作排队）。
        ctx.log("[扇区] 宝箱 %s 已领过，只回 ack 不重复发" % key)

        def fill_dup(m):
            m.sectorId = sector_id
            m.id = achiv_id

        raw, _ = Response.build(30276, fill=fill_dup)
        if raw is None:
            return None
        return [ctx.emit(30276, raw, "sector")]
    gains = _achiv_reward(sector_id, achiv_id)
    diff = _grant(ctx, gains, "sector_box:" + key)
    st = _state(ctx)
    st["box"][key] = True
    _save(ctx, st)
    ctx.log("[扇区] 领奖 sector=%s achiv=%s -> %s" % (sector_id, achiv_id, gains))

    def fill(m):
        m.sectorId = sector_id
        m.id = achiv_id
        if diff:
            m.syncUpdateDiff.resource.ParseFromString(diff)

    raw, _ = Response.build(30276, fill=fill,
                            flags=("RESOURCE",) if diff else ())
    if raw is None:
        return None
    return [ctx.emit(30276, raw, "sector")]


# ---------------------------------------------------------------- 30280 首通奖励
def _first_reward_pick(ctx, cs_cmd, payload):
    """30280 CS_SECTOR_BattleFirstRewardPick{id} -> 30281（回 rewards 弹窗）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    stage_id = _int(getattr(req, "id", 0))
    if stage_id <= 0:
        return None
    st = _state(ctx)
    gains = _first_reward(stage_id)
    private_key = str(stage_id)
    private_already = bool(st["first"].get(private_key))
    # P1-02A：30280 的旧私有桶必须与 33103/30323 的共享首通域并轨。
    # 先问共享 claim，只有「私有桶没领过 且 共享域判首通」才真发奖；
    # 旧 bucket/sector_stage/sector_reward.first 均由 first_clear.claim 迁移后返回 False。
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    try:
        shared_first = first_clear.claim(write_dir, stage_id,
                                         source="settle:30280")
    except Exception as e:
        # 判定失败宁可少发，绝不能跨链双发。
        ctx.log("[扇区] 共享首通判定失败（按已领处理）stage=%s err=%s"
                % (stage_id, e))
        shared_first = False
    can_grant = (not private_already) and shared_first
    diff = None
    if can_grant:
        diff = _grant(ctx, gains, "sector_first:%d" % stage_id)
    else:
        ctx.log("[扇区] 首通 %s 已由私有桶/共享域判定领取过，只回包不重复发"
                % stage_id)

    # 私有桶继续写，兼容旧读路径；共享域已是唯一跨链门禁。
    if not private_already:
        st = _state(ctx)
        st["first"][private_key] = True
        _save(ctx, st)

    def fill(m):
        for iid, n in (gains if can_grant else {}).items():
            m.rewards[int(iid)] = int(n)
        if diff:
            m.syncUpdateDiff.resource.ParseFromString(diff)

    raw, _ = Response.build(30281, fill=fill,
                            flags=("RESOURCE",) if diff else ())
    if raw is None:
        return None
    ctx.log("[扇区] 首通 %s -> %s" % (stage_id, gains if can_grant else {}))
    return [ctx.emit(30281, raw, "sector")]


# ---------------------------------------------------------------- 30282 驻民解锁
def _resident_unlock(ctx, cs_cmd, payload):
    """30282 CS_SECTOR_Resident_Unlock{sectorId} -> 30283。

    客户端成功分支只调 `SetSectorCostBuy(sectorId)`，不看应答内容 ⇒ `ret=0` 足够。
    落盘只为审计（当前没有消费点会读它）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sector_id = _int(getattr(req, "sectorId", 0))
    st = _state(ctx)
    st.setdefault("resident", {})[str(sector_id)] = True
    _save(ctx, st)
    raw, _ = Response.build(30283)
    if raw is None:
        return None
    ctx.log("[扇区] 驻民解锁 sector=%s" % sector_id)
    return [ctx.emit(30283, raw, "sector")]


# ---------------------------------------------------------------- 30272 详情补数据
def patch_achiv(store, shard):
    """把 `SC_SECTOR_Achievement.sectorData` 补出来（否则成就页是空的）。

    ## 为什么必须补

    `sections.json['30272']` 的 `data` 是 **`{}`** —— 官方帧没有录制到内容。
    客户端 `SectorAchievementData:__InitData` 直接把 `sectorData` 当字典用：

    ```lua
    self.sectorDataDic = sectorData
    ...
    function SectorAchievementData:GetIsComplete(sectorId, taskId)
      if self.sectorDataDic[sectorId] == nil then return false end
      return self.sectorDataDic[sectorId].completed[taskId]
    ```

    `sectorDataDic` 空 ⇒ 每个成就 `GetIsComplete` 恒 false ⇒ 宝箱全是锁的 ⇒
    30275 永远点不到（本轮补的领奖命令没有入口）。

    ## 补法

    遍历 `sector` 配置里 `achievement > 0` 的扇区（实况只有 1~5 号），
    按 `sector_achievement[sectorId-1]` 的成就条数把 `completed` 全部置 true
    （离线单机不校验完成条件，与成就 30506 / 周常 30523 同口径），
    `boxPicked` 取 `write/sector_reward.json` 的已领记录 ⇒ 重开保持变灰。
    `state` 沿用 30279 基线的关卡状态（缺省 0，客户端只用于扇区整体表现）。
    """
    st = (store.load(STATE_FILE) or {}) if store is not None else {}
    picked = st.get("box") or {}
    stage_state = {}
    try:
        fr = (shard.frame(30279) or {}) if shard is not None else {}
        stage_state = fr.get("data") or {}
    except Exception:
        stage_state = {}
    out = {}
    for sector_id in (1, 2, 3, 4, 5):
        ids = achiv_ids(sector_id)
        if not ids:
            continue
        completed = {str(i): True for i in ids}
        box = {}
        for i in ids:
            if picked.get("%d:%d" % (sector_id, i)):
                box[str(i)] = True
        out[str(sector_id)] = {
            "completed": completed,
            "boxPicked": box,
            "state": _enum_of(stage_state.get(str(sector_id))),
        }
    return out


def _enum_of(v):
    """30279 的 `data` 是 `sectorId -> 'DungeonStageStatePicked'` 字符串枚举。"""
    if isinstance(v, str) and v:
        try:
            import nc_registry as R
            field = R.REG.msg_class("proto_csmsg.SC_SECTOR_Achievement") \
                .DESCRIPTOR.fields_by_name["sectorData"].message_type \
                .fields_by_name["value"].message_type.fields_by_name["state"]
            return int(field.enum_type.values_by_name[v].number)
        except Exception:
            return 0
    if isinstance(v, int):
        return v
    return 0


def register_all():
    REGISTRY.register(Feature(
        "sector_pick_reward", [30275], STATE_FILE, "P2", _pick_reward,
        shape_from="Game.Sector.SectorNetworkCtrl.lua:UpdateAchivData"))
    REGISTRY.register(Feature(
        "sector_first_reward", [30280], STATE_FILE, "P2", _first_reward_pick,
        shape_from="SectorNetworkCtrl:On_SECTOR_BattleFirstRewardPick(msg.rewards)"))
    REGISTRY.register(Feature(
        "sector_resident", [30282], STATE_FILE, "P3", _resident_unlock,
        shape_from="SectorNetworkCtrl:SetSectorCostBuy"))


register_all()
