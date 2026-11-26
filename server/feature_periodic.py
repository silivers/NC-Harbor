#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""周期挑战（日常挑战）详情 33451 → 33452。

## 客户端取证

`Game.Sector.SectorNetworkCtrl.lua:127`：

```lua
function SectorNetworkCtrl:CS_DAILYCHALLENGE_Detail(callback)
  self:SendMsg(proto_csmsg_MSG_ID.MSG_CS_DAILYCHALLENGE_Detail,
               proto_csmsg.CS_DAILYCHALLENGE_Detail, table.emptytable)
  cs_WaitNetworkResponse:StartWait(...)
end
```

请求体是 `table.emptytable` —— **没有任何上行参数**，所以回什么完全由服务端
自己的状态决定（这也是 l1_triage 把它归到 `build-from-config` 的原因）。

`Game.PlayerData.PeriodicChallengeData.lua:10`：

```lua
function PeriodicChallengeData:UpdateFromDailyChallengeMsg(msg)
  self.isDailyOutOfData = false
  self.dataHasError = nil
  if msg.data == nil then
    print("daily challenge mag data is nil")
    self.dataHasError = true
    return
  end
  self.dailyChallengeId = msg.data.id
  self.dailyBuffList = msg.data.randomData.buffList        -- randomData 无判空
  self.dailyChipPoolList = msg.data.randomData.algPoolList -- randomData 无判空
  self:__GenChipList()                                     -- 立即展开池
  ...
```

⇒ **`data` 与 `data.randomData` 都必须存在**；只给 `ret=0` 的空包会让
`dataHasError=true`，「周期挑战」页面的挑战卡片、buff 列表、chip 预览全部空白。

`__GenChipList`：

```lua
for _, chipPoolId in ipairs(self.dailyChipPoolList) do
  local chipPoolCfg = ConfigData.ep_function_pool[chipPoolId]
  for _, chipId in ipairs(chipPoolCfg.function_pool) do   -- chipPoolCfg 可为 nil
```

**没有判空** ⇒ `algPoolList` 里只要有一个非法池 id 就是
`attempt to index a nil value (local 'chipPoolCfg')`。

`data.id` 会流进三处**同样无判空**的 `ConfigData.daily_challenge[id]`：

* `Game.PeriodicChallenge.UI.UINPeriodicInfoItem.lua:12-13`（`cfg.name` 直取）
* `Game.Sector.SectorStageDetailHelper.lua:111-115`
* `Game.Exploration.ExplorationManager.lua:299-305`

⇒ `id` 必须是 `daily_challenge` 的合法 key（1401–1404），否则进界面即崩。

`data.heroList` 全库无消费点（`grep '\.heroList'` 命中的全是别的模块），留空。

## 取值口径

* **`id`**：`daily_challenge` 四档 1401–1404 的配置**完全等价**
  （`name`/`introduce`/`fun_pool`/`daily_dropIds`/`pic_small` 全同），实机差异
  未知 ⇒ 取**最小合法档**。不按日期编造轮换（没有官服真值支撑）。
* **`buffList`**：取 `activity_dailychallenge_dungeon` 里 `dungeon_id` 最小关卡的
  `buffGroup` key 集合。实测全部 30 个 dungeon 的 `buffGroup` key **100% 命中
  `exploration_buff` 且 `is_listshow=true`**；客户端 `RefreshBuffs` 逐条查表并
  判空（`if buffCfg ~= nil and buffCfg.is_listshow`），即使有非法 id 也只是不显示。
* **`algPoolList`**：**留空**。`daily_challenge.fun_pool` 的 728 个 id
  （20243–20970）里有 653 个在客户端 `chip` / `exploration_buff` 两张候选表里
  **都不存在**（原始 lua 与快照条数一致，不是快照缺表），无法映射成合法池 id；
  填错直接崩，故空。`ipairs({})` 安全，代价是「关卡详情」页的 chip 预览区为空。
  这是**已知边界**，不是遗漏：见 边界说明。

## 边界

不写状态：`33451` 是纯读协议，回包不带 `syncUpdateDiff`（没有 flag 就不用登记
`DIFF_KEEP_CMDS`，也没有 `can't apply diff` 风险）。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
from feature_restore import Response, Feature, REGISTRY       # noqa: E402

CS_DETAIL = 33451
SC_DETAIL = 33452

DOMAIN = "periodic_challenge"


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def daily_challenge_ids():
    """`daily_challenge` 的合法档位 id（升序）。

    客户端有三处 `ConfigData.daily_challenge[id]` 不做判空，所以下发前必须先
    确认这批 id 存在；空表（配置缺失）时返回 `[]`，调用方放弃接管、交回兜底链路。
    """
    tbl = CFG.get("daily_challenge") or {}
    if not isinstance(tbl, dict):
        return []
    return sorted(i for i in (_int(k) for k in tbl) if i > 0)


def first_daily_dungeon():
    """日常挑战里 `dungeon_id` 最小的关卡配置 dict；取不到返回 `{}`。

    `activity_dailychallenge_dungeon` 的真实形状是
    `[{dungeonId: cfg}, {dungeonId: cfg}]`（两组：普通 / 无限）。**不要用
    `dungeon_order` 排序** —— 该字段在首条记录上会被解析层提到容器层而缺失，
    排序会把它排到最后；`dungeon_id` 本身单调，稳定。
    """
    groups = CFG.get("activity_dailychallenge_dungeon") or []
    if not isinstance(groups, list):
        return {}
    rows = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        for key, cfg in grp.items():
            # 容器层会混进 `activity_id` / `buffGroup` 这类裸字段（双层默认值
            # 合并所致），只认「数字 key + 带 buffGroup 的 dict」。
            if not str(key).isdigit() or not isinstance(cfg, dict):
                continue
            if not isinstance(cfg.get("buffGroup"), dict):
                continue
            rows.append((_int(key), cfg))
    if not rows:
        return {}
    rows.sort(key=lambda kv: kv[0])
    return rows[0][1]


def daily_buff_list():
    """日常挑战首个关卡的 buff id 列表（`exploration_buff` 合法 id，升序）。"""
    cfg = first_daily_dungeon()
    if not cfg:
        return []
    group = cfg.get("buffGroup") or {}
    if not isinstance(group, dict):
        return []
    return sorted(i for i in (_int(k) for k in group) if i > 0)


def _daily_detail(ctx, cs_cmd, payload):
    """33451 CS_DAILYCHALLENGE_Detail（无上行参数）-> 33452。"""
    ids = daily_challenge_ids()
    if not ids:
        # 配置缺失时不要接管：回一个编造的 id 只会让客户端在
        # `ConfigData.daily_challenge[id].name` 上崩。
        ctx.log("[周期挑战] daily_challenge 配置缺失，33451 不接管")
        return None

    challenge_id = ids[0]
    buffs = daily_buff_list()

    def fill(m):
        m.data.id = challenge_id
        # randomData 存在性比内容更重要：客户端读 `msg.data.randomData.buffList`
        # 之前不判空，子消息缺失即 Lua error。
        rnd = m.data.randomData
        rnd.SetInParent()
        for buff_id in buffs:
            rnd.buffList.append(buff_id)
        # algPoolList 刻意留空：fun_pool 的 id 段无法映射到 ep_function_pool。
        # 空 repeated 在客户端 ipairs 下安全，非空的非法 id 会崩。

    raw, _ = Response.build(SC_DETAIL, fill=fill)
    if raw is None:
        return None
    ctx.log("[周期挑战] 33451 详情 id=%d buffs=%d chips=0 buf=%dB"
            % (challenge_id, len(buffs), len(raw)))
    return [ctx.emit(SC_DETAIL, raw, DOMAIN)]


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "periodic_daily_detail", [CS_DETAIL], DOMAIN, "P1",
        _daily_detail,
        shape_from="proto:SC_DAILYCHALLENGE_Detail + client:PeriodicChallengeData"))
    if verbose:
        print("[periodic] 已登记 %d（日常挑战详情）" % CS_DETAIL)


register_all(verbose=False)
