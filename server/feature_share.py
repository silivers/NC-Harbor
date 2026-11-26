#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""分享奖励 30630 → 30631。

## 客户端取证

`Game.Share.ShareNetWorkCtrl.lua:21`：

```lua
function ShareNetWorkCtrl:SC_Share(msg)
  NetworkManager:HandleDiff(msg.syncUpdateDiff)
  if msg.ret ~= 0 then ... RemoveWait ... return end
  cs_WaitNetworkResponse:AddWaitData(proto_csmsg_MSG_ID.MSG_CS_Share, msg)
end
```

调用方 `Game.Share.ShareController.lua:46`（`_OnShareEnd` 成功分支）：

```lua
self._shareNet:CS_Share(self._shareId, self._shareImgChannelType, function(objList)
  if objList.Count ~= 1 then
    error("objList.Count error:" .. tostring(objList.Count))   -- 不回包就崩
    return
  end
  local msg = objList[0]
  local rewardDic = msg.rewards
  if table.IsEmptyTable(rewardDic) then return end              -- 空 rewards 静默
  ... CreateCRDataUseDic(msg.rewards) ...                       -- 弹奖励窗
end)
```

⇒ **必须回包**（`StartWait` + `Count ~= 1` 直接 `error`），而 `rewards` 允许为空
（当作「本次不发奖」，静默返回）。这与「回空包」是两件事：空**包**会超时崩，
空 **rewards** 是合法状态。

`SC_Share.rewards` 在 descriptor 里是 `proto_csmsg.SC_Share.RewardsEntry`，
实测容器是 `ScalarMapContainer` —— 就是 `map<uint32,uint32>`（itemId → 数量），
和客户端 `CreateCRDataUseDic` 的 `for itemId, num in pairs(rewardDic)` 对应。

## 取值口径

* 奖励全在 `share` 配置表：`share[funcId] = {reward: {itemId: num}, reward_num: N}`。
  `reward_num` 是**该 shareId 的每日可领次数上限**（实测 18 条里绝大多数是 1）。
* 客户端 `ShareController:CanGetShareReward` 用
  `ConfigData.share[shareId]` + `getCounterElemData(CounterModuleShareReward, shareId)`
  判断按钮是否可点。服务端此前**没有**任何 `CounterModuleShareReward` 处理，
  也没有这条协议 —— 分享完成后的 30630 直接落兜底空包，客户端 `Count ~= 1` 报错。
* 每日次数由本模块自己落盘记账（`share_reward` 域，按本地日期跨天重置）。
  没有真 counter 下发，所以 UI 侧的「今日已领」红点不会随次数变化 ——
  这是**已知边界**（counter 通道属另一条协议族，见 边界说明）。

## 边界

* `sdkId`（分享渠道）不影响奖励，只用于官方统计，这里忽略。
* 未知 `funcId`（配置里没有）→ 回 `ret=0` + 空 rewards：不编造奖励，
  但**仍要回包**，否则客户端 12s 超时 + `Count ~= 1` error。
* 达到 `reward_num` 上限 → 同样回 `ret=0` + 空 rewards（客户端静默）。
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                   # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

CS_SHARE = 30630
SC_SHARE = 30631
DOMAIN = "share_reward"


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def _state(ctx):
    """读取当日分享记账；跨天自动归零（不写盘，等真正发奖时再落）。"""
    st = (ctx.store.load(DOMAIN) or {}) if ctx.store is not None else {}
    if not isinstance(st, dict):
        st = {}
    if st.get("date") != _today():
        st = {"date": _today(), "count": {}}
    if not isinstance(st.get("count"), dict):
        st["count"] = {}
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(DOMAIN, st)


def share_config(share_id):
    """`share[shareId]` 配置 dict；不存在返回 `{}`。"""
    tbl = CFG.get("share") or {}
    if not isinstance(tbl, dict):
        return {}
    row = tbl.get(str(share_id))
    return row if isinstance(row, dict) else {}


def share_reward(share_id):
    """该 shareId 的奖励 map `{itemId: num}`；配置缺失返回 `{}`。"""
    cfg = share_config(share_id)
    rw = cfg.get("reward")
    if not isinstance(rw, dict):
        return {}
    out = {}
    for k, v in rw.items():
        iid, num = _int(k), _int(v)
        if iid > 0 and num > 0:
            out[iid] = num
    return out


def share_daily_limit(share_id):
    """每日可领次数上限；配置缺 `reward_num` 时按 1 次（合法最小值）。"""
    cfg = share_config(share_id)
    n = _int(cfg.get("reward_num"), 0)
    return n if n > 0 else 1


def _ack(ctx, tag):
    """回 `ret=0` + 空 rewards：不回包会超时且客户端 `Count ~= 1` 直接 error。

    ⚠️ `ret=0` 在 proto3 是默认值，**裸构造出来是 0 字节** —— 0B 帧在网关/客户端
    等待链路上等不到「一条应答」，等于没回。`rewards` 是 map，`SetInParent()`
    对它无效（`ScalarMapContainer` 没有这个方法，实测 AttributeError）。
    所以借一个空的 `syncUpdateDiff` 把包撑到 2 字节：`HandleDiff` 对「有子消息但
    flag 全空」是安全的（PITFALLS R4 同款做法），客户端 `table.IsEmptyTable(msg.rewards)`
    仍为 true，静默 return，不弹空奖励窗。
    """
    raw, _ = Response.build(SC_SHARE, fill=lambda m: m.syncUpdateDiff.SetInParent())
    if raw is None:
        return None
    ctx.log("[分享] %s 只回 ack（不发奖，%dB）" % (tag, len(raw)))
    return [ctx.emit(SC_SHARE, raw, DOMAIN)]


def _share(ctx, cs_cmd, payload):
    """30630 CS_Share{funcId, sdkId} -> 30631。"""
    req = decode_req(cs_cmd, payload)
    share_id = _int(getattr(req, "funcId", 0)) if req is not None else 0

    gains = share_reward(share_id)
    if not gains:
        # 未知 funcId / 配置无奖励：不编造，但仍回包。
        return _ack(ctx, "funcId=%d 无配置奖励" % share_id)

    st = _state(ctx)
    key = str(share_id)
    used = _int(st["count"].get(key), 0)
    limit = share_daily_limit(share_id)
    if used >= limit:
        return _ack(ctx, "funcId=%d 今日已领 %d/%d" % (share_id, used, limit))

    diff = None
    if ctx.backpack is not None:
        _, diff = ctx.backpack.grant(
            gains, dedupe_key="share:%d:%s:%d" % (share_id, st["date"], used))
    st["count"][key] = used + 1
    _save(ctx, st)

    def fill(m):
        m.ret = 0
        for iid, num in gains.items():
            m.rewards[_int(iid)] = _int(num)
        if diff:
            m.syncUpdateDiff.resource.ParseFromString(diff)

    raw, _ = Response.build(SC_SHARE, fill=fill,
                           flags=("RESOURCE",) if diff else ())
    if raw is None:
        return None
    ctx.log("[分享] funcId=%d 发奖 %s（今日 %d/%d）%dB"
            % (share_id, gains, used + 1, limit, len(raw)))
    return [ctx.emit(SC_SHARE, raw, DOMAIN)]


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "share_reward", [CS_SHARE], DOMAIN, "P2",
        _share,
        shape_from="config:share + client:ShareController._OnShareEnd"))
    if verbose:
        print("[share] 已登记 %d（分享奖励）" % CS_SHARE)


register_all(verbose=False)
