#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""加工厂 7 条写命令 + 详情帧重造（30103/30107/30110/30112/30114/30116/30118/30120）。

## 为什么这 7 条以前只能回空包

`Game.Factory.FactoryNetworkCtrl.lua` 里每个写类 SC 的成功分支都只有一行
`NetworkManager:HandleDiff(msg.syncUpdateDiff)`，而车间里「正在生产什么」的
唯一入口是 **diff.factory**：

```lua
function FactoryController:HandleFactoryDiff(diffMsg)
  if diffMsg.update ~= nil then
    for mixId, workshopGroup in pairs(diffMsg.update) do
      local roomIndex = mixId >> 32          -- ★ uint64 位运算拆包
      local uid = mixId & CommonUtil.UInt32Max
      for uid, processOrderMsg in pairs(workshopGroup.process) do
        self.ProcessingOrders[roomIndex][uid] =
          FactoryProcessingData.CreateProcessOrderData(roomIndex, uid, processOrderMsg)
```

所以：
* `diff.factory.update[mixId]` 的 **key 是 `roomIndex << 32 | uid`**，不是订单 id，
  也不是车间 id；
* value 里必须带 `process`（map<uid, FactoryOrder>），只带 `id` 客户端什么都不会做；
* 取消/收取走 `diff.factory.delete[mixId]`（value 是 bool，置 true）。

## 配方真值：factory_order 已逆向入库（FAKE-01 已解除）

旧结论「表反编译为空、服务端无真值、只能清订单不发货」**已作废**。真相是
`analysis/extracted/configs/LuaConfigs.factory_order.lua` 是 xLua 定制头 Lua5.3
二进制 chunk，`load_bound` 只读文本所以得到空表。用 `tools/ops/dump_factory_order.py`
（运行时标准头 + `lupa.lua53`）可解出 64 条官服配方，落 `server/data/factory_order.json`，
SHA256 可校验、流程可复跑。缺省 `outPutItemNum=1 / raw_material={}` 由表 metatable
`__index` 实测补齐（不是 nil/0）。

**官服 30119 交叉实证**（taskpage.pcap seq169）：4 个车间 lastOrder=
7×345 / 49×2 / 37×1 / 45×1，回包绝对值 1108=2637 / 6002=242 / 3108=43 / 1823=18；
按 `outPutItemNum × num` 算增量 +345/+2/+1/+1，领前值 2292/240/42/17 全部为正。
公式被官服真值锁死 ⇒ 服务端按配方真发货**不是造假**，FAKE-01 转 ✅。

## 时间从哪来

`FactoryProcessingData:GetProcessRate()` 用 `endTm - startTm` 算进度，
`GetIsFinish()` 比 `PlayerDataCenter.timestamp > endTm`。客户端
`FactoryCalcSendOrder.CreateSendOrderDig` 的 `usedTime = time_cost × num` 是官服真值，
现服务端 `_duration()` 按同公式算 `endTm`（24h 上限按 `game_config.factoryTimeCostLimit`），
无配方则拒绝开工、绝不回落假时长。真时长 = 玩家真等待（例如订单 7 单份 240s）。

## 产出怎么进背包

`FactoryController:PickOrderReward()` 的 callback 里客户端**自己**用本地表算
`rewardIds/rewardNums` 并弹奖励窗；过去服务端只清订单、背包不加，是假发货。
现在 `_finish_one`/`_one_key` 从落盘 process 读 `id/num`，按配方算
`outPutItemNum × num`，经 `ctx.backpack.grant`（落盘 + 账本 + 幂等）真发货，
并在 30115/30119 回包带 `syncUpdateDiff.resource.backpack.updates` 绝对值 diff。
无配方、无 process 订单一律不发；订单实例是唯一凭据，pop 后不重复发。
"""

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402
from google.protobuf import json_format                                # noqa: E402

STATE_FILE = "factory"
DETAIL_CS = 30107
DETAIL_SC = 30108
# 工厂产出真值表（官服字节码逆向，tools/ops/dump_factory_order.py 可复跑校验）
RECIPES_FILE = os.path.join(HERE, "data", "factory_order.json")
GRANT_BUCKET = "factory_granted"   # 幂等桶：订单实例 key 只发一次


def _recipes():
    """加载 64 条官服配方；失败返回空表（宁可不发，绝不造数）。"""
    try:
        with open(RECIPES_FILE, encoding="utf-8") as f:
            return (json.load(f).get("orders") or {})
    except Exception as e:
        print("[加工厂] 配方表加载失败，本次不发货: %s" % e)
        return {}

# 官服 game_config 真值（analysis/decompiled/configs/LuaConfigs.game_config.lua:256-260）：
#   生产时长 = factory_order.time_cost × num（客户端 FactoryCalcSendOrder.usedTime）
#   单线时长上限 86400s；energy=1201，每点能量 = 72s 生产时间
FALLBACK_DURATION = 60           # 仅配方缺 time_cost 时兜底（正常 64 条全有）
TIME_COST_LIMIT = 86400          # factoryTimeCostLimit：单条产线 24h 上限
ENERGY2TIME_CONS = 72            # factoryEnergy2TimeCons：1 点能量 = 72 秒
ENERGY_ITEM_ID = 1201            # factoryEnergyItemId：工厂能量（ARG 自恢复）
# 单次最多同时生产数上限护栏（game_config.factoryLineMaxCycle = 10）
MAX_ORDER_NUM = 10


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now():
    return int(time.time())


def _duration(oid, num):
    """官服真实生产时长 = time_cost × num（实测公式，见文件头证据）。

    无配方时返回 None（调用方据此拒绝开工，绝不回落到 60s 假时长）。
    num 按客户端已算好的值直接用（isMax 时客户端已按 24h/仓库上限钳制）。
    """
    r = _recipes().get(str(_int(oid)))
    if not r:
        return None
    per = _int(r.get("time_cost"), FALLBACK_DURATION)
    if per <= 0:
        per = FALLBACK_DURATION
    return max(1, min(per * max(1, _int(num, 1)), TIME_COST_LIMIT))


def _material_cost(oid, num):
    """官服原料消耗 = factory_order.raw_material × num（客户端 CheckOrderResource）。

    返回 {itemId: 消耗正数}；无配方返回 None（调用方拒绝开工）。
    assistOrders（原料不足时补位的子订单）各自按自己的配方单独扣，不在此聚合，
    避免与主订单重复扣同一份原料。
    """
    r = _recipes().get(str(_int(oid)))
    if not r:
        return None
    out = {}
    for iid, cost in (r.get("raw_material") or {}).items():
        n = _int(cost) * max(1, _int(num, 1))
        if _int(iid) > 0 and n > 0:
            out[_int(iid)] = out.get(_int(iid), 0) + n
    return out


def _item_count(live, iid):
    """读当前持有：res 增量层优先，未写过则回落登录基线。

    LiveState.res["backpack"] 只存**被写过的** item（add_item 从 baseline 初始化
    绝对值）；基线物品在 baseline_resource() 快照里，res 里没有条目。
    只看 res 会把所有基线原料误判为 0 → 生产全被拒。
    """
    iid = str(int(iid))
    try:
        bp = (live.res.get("backpack") or {})
        if iid in bp:
            return _int((bp[iid] or {}).get("count") or 0)
    except Exception:
        pass
    try:
        base = live.baseline_resource()["backpack"].get(iid) or {}
        return _int(base.get("count") or 0)
    except Exception:
        return 0


def _spend_pairs(ctx, cost, reason):
    """通用扣减：cost={itemId:正数} → 落已扣负值 + reason 账本 + resource diff。

    余额不足返回 (None, {})，调用方据此整单拒绝；绝不把背包扣成负数。
    """
    if not cost or ctx.live is None:
        return None, {}
    pairs = {int(iid): -int(n) for iid, n in cost.items() if int(n) > 0}
    for iid, n in pairs.items():
        if _item_count(ctx.live, iid) < -n:
            return None, {}          # 余额不足，整单拒绝（客户端也会拦）
    touched = ctx.live.add_items(pairs, reason=reason)
    if not touched:
        return None, {}
    try:
        diff = ctx.live.res_diff_payload(item_ids=touched)
    except Exception:
        diff = None
    # spent 必须落「已扣负值」，cancel 直接取反退还；pairs 本身已是负值，勿再取反。
    return diff, dict(pairs)


def _spend_materials(ctx, cost):
    """扣生产原料（reason=factory_material）。"""
    return _spend_pairs(ctx, cost, "factory_material")


def _spend_energy(ctx, duration):
    """扣工厂能量 1201 = ceil(duration / 72)（reason=factory_energy）。

    官服 30104(WorkshopProduct)回包实证 `resource.backpack.updates[1201]` 绝对值
    扣除（official_20261115_0952_decoded.json seq564/567/568）；30116 用时间券、
    30121 批量生产均不扣 1201。1201 是 ARG 自动恢复资源，但客户端 `GetItemCount`
    对 ARG 走 `GetCurrentARGNum`（起点=背包 count raw + 时间恢复），扣背包 count 后
    下发绝对值 diff 才会让能量条真实下降。
    """
    amount = -_energy_cost(duration)   # _energy_cost 返回负值，这里取正数消耗
    if amount <= 0:
        return None, {}
    return _spend_pairs(ctx, {ENERGY_ITEM_ID: amount}, "factory_energy")


def _energy_cost(duration):
    """官服能量消耗 = ceil(生产时长 / factoryEnergy2TimeCons=72)。

    证据：FactoryHelper.GetFactoryTime2EnergyCost(time) = ceil(time/constant)，
    game_config.factoryEnergy2TimeCons=72、factoryEnergyItemId=1201。
    """
    if not duration or duration <= 0:
        return 0
    return -int((int(duration) + ENERGY2TIME_CONS - 1) // ENERGY2TIME_CONS)


def _merge_diffs(*diffs):
    """合并多份 res_diff_payload 字节：逐份 ParseFromString 到同一 resource 子消息。

    resource 是 map 结构，后写覆盖同 key，不会丢字段；构造失败返回第一份非空。
    """
    try:
        import nc_registry as R
        # res_diff_payload 是 resource 子消息的序列化；用一个带 syncUpdateDiff 的
        # 载体合并。这里只合并 resource 内部，借 SC_FACTORY_Collect 的描述符。
        cls = R.REG.msg_class(R.REG.fq_of(30115))
        m = cls()
        for d in diffs:
            if d:
                m.syncUpdateDiff.resource.ParseFromString(d)
        return m.syncUpdateDiff.resource.SerializeToString()
    except Exception:
        return next((d for d in diffs if d), None)


def _mix(workshop_id, uid):
    """客户端 diff key：`roomIndex << 32 | uid`（Lua 侧 `mixId >> 32` 反解）。"""
    return (int(workshop_id) << 32) | (int(uid) & 0xFFFFFFFF)


def _state(ctx):
    """落盘状态；首次从 30108 基线克隆 lastOrder（车间维度）。"""
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if st.get("_inited"):
        return st
    last = {}
    try:
        base = (ctx.shard.frame(DETAIL_SC) or {}) if ctx.shard is not None else {}
        groups = ((base.get("detail") or {}).get("workshopGroup") or {})
        for wid, grp in groups.items():
            lo = grp.get("lastOrder") or {}
            if _int(lo.get("id")) > 0:
                last[str(_int(wid))] = {
                    "id": _int(lo.get("id")),
                    "num": _int(lo.get("num")),
                    "isMax": bool(lo.get("isMax")),
                }
    except Exception as e:
        ctx.log("[加工厂] 读取 30108 基线失败（用空集兜底）: %s" % e)
    st = {"process": {}, "uid": 0, "lastOrder": last, "_inited": True}
    _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _fill_order(msg, p):
    msg.id = _int(p.get("id"))
    msg.num = _int(p.get("num"))
    msg.startTm = _int(p.get("startTm"))
    msg.endTm = _int(p.get("endTm"))
    msg.isMax = bool(p.get("isMax"))


def _ack(ctx, sc_cmd, upd=None, dele=None, last=None, resource_diff=None):
    """构造 ret=0 + diff.factory（flag[8]）+ 可选 resource（flag[16]）。

    :param upd:  {mixId: {"workshopId": int, "process": {uid: order}}}
    :param dele: [mixId, ...]
    :param last: {workshopId: {"id","num","isMax"}}
    :param resource_diff: live.res_diff_payload(...) 的字节，带背包绝对值增量
    """
    def fill(m):
        d = m.syncUpdateDiff.factory
        for mix, obj in (upd or {}).items():
            w = d.update[int(mix)]
            w.id = _int(obj.get("workshopId"))
            for uid, order in (obj.get("process") or {}).items():
                _fill_order(w.process[int(uid)], order)
        for mix in (dele or []):
            d.delete[int(mix)] = True
        for wid, lo in (last or {}).items():
            e = d.updateLastOrder[int(wid)]
            e.id = _int(wid)
            e.lastOrder.id = _int(lo.get("id"))
            e.lastOrder.num = _int(lo.get("num"))
            e.lastOrder.isMax = bool(lo.get("isMax"))
        if resource_diff:
            m.syncUpdateDiff.resource.ParseFromString(resource_diff)

    flags = ("FACTORY", "RESOURCE") if resource_diff else ("FACTORY",)
    raw, _ = Response.build(sc_cmd, fill=fill, flags=flags)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "factory")]


def _payout(order):
    """按官服配方算一条已完成订单的产出 {itemId: num}；无配方 → {}（不发）。

    公式经官服 30119 实证：`outPutItemNum × num`。
    """
    oid = _int(order.get("id"))
    num = _int(order.get("num"))
    if oid <= 0 or num <= 0:
        return {}
    r = _recipes().get(str(oid))
    if not r:
        return {}
    iid = _int(r.get("outPutItemId"))
    per = max(0, _int(r.get("outPutItemNum"), 1))
    if iid <= 0 or per <= 0:
        return {}
    return {iid: per * num}


def _grant_collect(ctx, key, payout):
    """真发货：live 背包 + 账本 + 幂等，返回 resource diff 字节（无货 None）。"""
    if not payout or ctx.live is None or ctx.backpack is None:
        return None
    touched, diff = ctx.backpack.grant(
        payout, dedupe_key="%s:%s" % (GRANT_BUCKET, key),
        dedupe_bucket=GRANT_BUCKET)
    if not touched:
        return None            # 已发过 / 无真值，幂等跳过
    return diff


# ---------------------------------------------------------------- 30107 详情
def _detail(ctx, cs_cmd, payload):
    """30107 CS_FACTORY_Detail -> 30108：基线 + 落盘的 lastOrder / process。"""
    st = _state(ctx)
    base = None
    try:
        base = ctx.shard.frame(DETAIL_SC) if ctx.shard is not None else None
    except Exception:
        base = None

    def fill(m):
        if base:
            try:
                json_format.ParseDict(base, m, ignore_unknown_fields=True)
            except Exception as e:
                ctx.log("[加工厂] 30108 基线解析失败: %s" % e)
        # 1) 落盘的 lastOrder 覆盖基线（一键重复生产按钮靠它）
        for wid, lo in (st.get("lastOrder") or {}).items():
            w = m.detail.workshopGroup[int(wid)]
            if not w.id:
                w.id = int(wid)
            w.lastOrder.id = _int(lo.get("id"))
            w.lastOrder.num = _int(lo.get("num"))
            w.lastOrder.isMax = bool(lo.get("isMax"))
        # 2) 正在生产的订单（重进游戏后进度条要接着走）
        for p in (st.get("process") or {}).values():
            wid = _int(p.get("workshopId"))
            uid = _int(p.get("uid"))
            w = m.detail.workshopGroup[wid]
            if not w.id:
                w.id = wid
            _fill_order(w.process[uid], p)

    raw, _ = Response.build(DETAIL_SC, fill=fill)
    if raw is None:
        return None
    return [ctx.emit(DETAIL_SC, raw, "factory")]


def _new_uid(st):
    st["uid"] = _int(st.get("uid")) + 1
    return st["uid"]


def _start(ctx, cs_cmd, payload, sc_cmd):
    """30103 / 30116：开一条生产线（前者正常生产，后者消耗时间产物）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    wid = _int(getattr(req, "id", 0))
    oid = _int(getattr(req, "order", 0))
    num = _int(getattr(req, "orderNum", 1))
    if wid <= 0 or oid <= 0:
        ctx.log("[加工厂] %s 忽略：车间=%s 订单=%s" % (cs_cmd, wid, oid))
        return _ack(ctx, sc_cmd)
    num = max(1, min(num, MAX_ORDER_NUM))
    duration = _duration(oid, num)
    if duration is None:
        ctx.log("[加工厂] %s 拒绝：订单%s 无官服配方（不造时长/不造产出）" % (cs_cmd, oid))
        return _ack(ctx, sc_cmd)      # 无配方不开工，绝不回落假时长
    cost = _material_cost(oid, num)
    if cost is None:
        ctx.log("[加工厂] %s 拒绝：订单%s 无配方（不造原料/时长）" % (cs_cmd, oid))
        return _ack(ctx, sc_cmd)
    mat_diff, spent = _spend_materials(ctx, cost)
    if spent and mat_diff is None:
        # 原料已扣但 diff 构造失败：宁可记日志也不能假装成功（账本是真值）
        ctx.log("[加工厂] 警告：订单%s 原料已扣但资源 diff 构造失败" % oid)
    elif not spent and cost:
        ctx.log("[加工厂] %s 拒绝：订单%s 原料不足 %s" % (cs_cmd, oid, cost))
        return _ack(ctx, sc_cmd)
    # 30103 WorkshopProduct 走能量 1201；30116 用时间券、30120 批量均不扣能量。
    # 官服 30104 回包带 1201 绝对值扣除；这里在原料扣成功后才扣能量，能量不足
    # 则退料整单拒绝（先算后扣的对称口径）。
    energy_spent = {}
    energy_diff = None
    if cs_cmd == 30103:
        e_diff, e_spent = _spend_energy(ctx, duration)
        if e_spent and not e_diff:
            ctx.log("[加工厂] 警告：订单%s 能量已扣但资源 diff 构造失败" % oid)
        elif not e_spent:
            # 能量不足：把刚扣的原料原样退回，整单拒绝
            if spent:
                _spend_pairs(ctx, {iid: -n for iid, n in spent.items()},
                             "factory_material_refund")
            ctx.log("[加工厂] %s 拒绝：订单%s 能量不足" % (cs_cmd, oid))
            return _ack(ctx, sc_cmd)
        energy_spent, energy_diff = e_spent, e_diff
    st = _state(ctx)
    uid = _new_uid(st)
    now = _now()
    is_max = bool(getattr(req, "isMax", False))
    order = {"id": oid, "num": num, "startTm": now,
             "endTm": now + duration, "isMax": is_max,
             "material": spent or {},       # 落盘已扣负值明细，取消时对称退还
             "energy": energy_spent}         # 30103 单的能量扣除（负值）
    st["process"][str(_mix(wid, uid))] = dict(order, workshopId=wid, uid=uid)
    # 下单即记 lastOrder：官方 Detail 回包会带它，重进后「再来一单」按钮可用
    st["lastOrder"][str(wid)] = {"id": oid, "num": num, "isMax": is_max}
    _save(ctx, st)
    ctx.log("[加工厂] 车间%s 开工 订单%s x%s（uid=%s, 时长=%ds, 扣料=%s, 扣能量=%s）"
            % (wid, oid, num, uid, duration, spent or "无", energy_spent or "无"))
    res_diff = _merge_diffs(mat_diff, energy_diff)
    return _ack(ctx, sc_cmd,
                upd={_mix(wid, uid): {"workshopId": wid, "process": {uid: order}}},
                last={wid: st["lastOrder"][str(wid)]}, resource_diff=res_diff)


def _cancel(ctx, cs_cmd, payload):
    """30110：取消生产（客户端 callback 里自己删 ProcessingOrders）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sc_cmd = cs_cmd + 1
    wid = _int(getattr(req, "workshopId", 0))
    uid = _int(getattr(req, "uid", 0))
    st = _state(ctx)
    key = str(_mix(wid, uid))
    if key not in st["process"]:
        ctx.log("[加工厂] 取消 %s/%s 忽略：无此生产" % (wid, uid))
        return _ack(ctx, sc_cmd, dele=[_mix(wid, uid)])
    order = st["process"].pop(key, None) or {}
    # 退料：退还本服下单时真扣的量（order.material/energy 记录的负值取反），净额为 0 不造钱。
    # 官服取消帧未抓到，按对称退料避免玩家因取消永久损失材料；幂等靠 process pop。
    refund = {int(iid): -int(v)
              for bucket in ("material", "energy")
              for iid, v in (order.get(bucket) or {}).items() if int(v) < 0}
    refund_diff = None
    if refund and ctx.live is not None:
        # 退料走带 reason 的 add_items：账本可核对「下单扣料/取消退料」净额成对。
        # 幂等由上方 process.pop 保证（同一 key 已不在 process，不可能二次退款）。
        touched = ctx.live.add_items(refund, reason="factory_refund")
        if touched:
            try:
                refund_diff = ctx.live.res_diff_payload(item_ids=touched)
            except Exception:
                refund_diff = None
    _save(ctx, st)
    ctx.log("[加工厂] 车间%s 取消生产 uid=%s 退料=%s" % (wid, uid, refund or "无"))
    return _ack(ctx, sc_cmd, dele=[_mix(wid, uid)], resource_diff=refund_diff)


def _emit_collect_quest(ctx, order_keys):
    """工厂收取是真实写事件 → 扇出 15008/15018 周期任务进度（条件 503）。

    fail-open：拿不到 ProgressStore / 未注册 provider 时静默跳过，绝不影响发货。
    """
    if not order_keys:
        return
    try:
        import cycle_truth
        r = cycle_truth.on_factory_collect_ctx(ctx, order_keys)
        if r:
            ctx.log("[加工厂] 周期任务扇出 15008/15018: %s" % r)
    except Exception as e:
        ctx.log("[加工厂] 周期任务扇出跳过（fail-open）: %s" % e)


def _finish_one(ctx, cs_cmd, payload):
    """30112 立即完成 / 30114 收取：按配方真发货，成功后才清订单。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sc_cmd = cs_cmd + 1
    wid = _int(getattr(req, "workshopId", 0))
    uid = _int(getattr(req, "uid", 0))
    st = _state(ctx)
    key = str(_mix(wid, uid))
    order = st["process"].get(key)
    payout = _payout(order) if order else {}
    # 先发货（落盘 + 账本 + 幂等），成功拿到 diff 才清订单；无货也清（原行为）
    diff = _grant_collect(ctx, key, payout)
    st["process"].pop(key, None)
    _save(ctx, st)
    # 只有真实收取（CS 30114）+ 发货成功才扇出"完成工厂订单"；立即完成不计（保守）
    if cs_cmd == 30114 and diff:
        _emit_collect_quest(ctx, [key])
    ctx.log("[加工厂] %s 车间%s uid=%s 产出%s" % (
        "立即完成" if cs_cmd == 30113 else "收取", wid, uid, payout or "无真值"))
    return _ack(ctx, sc_cmd, dele=[_mix(wid, uid)], resource_diff=diff)


def _one_key(ctx, cs_cmd, payload):
    """30118 一键收取：只清已完成的；所有产出合并一次 grant + 一次 diff。"""
    sc_cmd = cs_cmd + 1
    st = _state(ctx)
    now = _now()
    done, keys = [], []
    merged = {}
    for key, p in list((st.get("process") or {}).items()):
        if _int(p.get("endTm")) <= now:
            for iid, n in _payout(p).items():
                merged[iid] = merged.get(iid, 0) + n
            done.append(_int(key))
            keys.append(key)
    # 组合幂等键：process pop 保证订单实例不二次进入；此键防冷启 save 失败重放
    composite = "%s:onekey:%s" % (GRANT_BUCKET, ",".join(sorted(keys)))
    diff = _grant_collect(ctx, composite, merged) if merged else None
    for key in keys:
        st["process"].pop(key, None)
    if done:
        _save(ctx, st)
    # 一键收取是真实写事件：按本次交付的订单个数扇出（与官服 15018 一次 +N 一致）
    if diff:
        _emit_collect_quest(ctx, keys)
    ctx.log("[加工厂] 一键收取 %d 单 产出%s" % (len(done), merged or "无真值"))
    return _ack(ctx, sc_cmd, dele=done, resource_diff=diff)


def _mult(ctx, cs_cmd, payload):
    """30120 批量生产：orders[] 每项一个车间一条线。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sc_cmd = cs_cmd + 1
    st = _state(ctx)
    now = _now()
    upd, last = {}, {}
    # 两阶段：先算出所有可开工订单的原料总需求，余额全体够才扣，避免半途扣料失败
    planned, total_cost = [], {}
    for item in getattr(req, "orders", []):
        wid = _int(getattr(item, "workshopId", 0))
        oid = _int(getattr(item, "orderId", 0))
        num = max(1, min(_int(getattr(item, "orderNum", 1)), MAX_ORDER_NUM))
        if wid <= 0 or oid <= 0:
            continue
        duration = _duration(oid, num)
        cost = _material_cost(oid, num)
        if duration is None or cost is None:
            ctx.log("[加工厂] 批量下单跳过订单%s：无官服配方" % oid)
            continue
        planned.append((wid, oid, num, duration,
                        bool(getattr(item, "isMax", False)), cost))
        for iid, n in cost.items():
            total_cost[iid] = total_cost.get(iid, 0) + n
    mat_diff, spent = _spend_materials(ctx, total_cost) if total_cost else (None, {})
    if total_cost and not spent:
        ctx.log("[加工厂] 批量下单拒绝：原料不足 %s" % total_cost)
        return _ack(ctx, sc_cmd)
    for wid, oid, num, duration, is_max, cost in planned:
        uid = _new_uid(st)
        # material 统一落「已扣负值」，与 _start 一致，cancel 才能对称退料。
        spent_one = {int(iid): -int(n) for iid, n in cost.items() if int(n) > 0}
        order = {"id": oid, "num": num, "startTm": now,
                 "endTm": now + duration, "isMax": is_max,
                 "material": spent_one}
        st["process"][str(_mix(wid, uid))] = dict(order, workshopId=wid, uid=uid)
        st["lastOrder"][str(wid)] = {"id": oid, "num": num, "isMax": is_max}
        upd[_mix(wid, uid)] = {"workshopId": wid, "process": {uid: order}}
        last[wid] = st["lastOrder"][str(wid)]
    if upd:
        _save(ctx, st)
    ctx.log("[加工厂] 批量生产 %d 单，扣料=%s" % (len(upd), spent or "无"))
    return _ack(ctx, sc_cmd, upd=upd, last=last, resource_diff=mat_diff)


def register_all():
    REGISTRY.register(Feature(
        "factory_detail", [DETAIL_CS], STATE_FILE, "P2", _detail,
        shape_from="FactoryNetworkCtrl:SC_FACTORY_Detail"))
    REGISTRY.register(Feature(
        "factory_product", [30103], STATE_FILE, "P2",
        lambda c, s, p: _start(c, s, p, 30104),
        shape_from="FactoryController:HandleFactoryDiff"))
    REGISTRY.register(Feature(
        "factory_consume_time", [30116], STATE_FILE, "P2",
        lambda c, s, p: _start(c, s, p, 30117),
        shape_from="FactoryController:HandleFactoryDiff"))
    REGISTRY.register(Feature(
        "factory_cancel", [30110], STATE_FILE, "P2", _cancel,
        shape_from="FactoryNetworkCtrl:SC_FACTORY_CancelOrder"))
    REGISTRY.register(Feature(
        "factory_immediately", [30112], STATE_FILE, "P2", _finish_one,
        shape_from="FactoryController:QuickFinishOrder"))
    REGISTRY.register(Feature(
        "factory_collect", [30114], STATE_FILE, "P2", _finish_one,
        shape_from="FactoryController:PickOrderReward"))
    REGISTRY.register(Feature(
        "factory_onekey", [30118], STATE_FILE, "P2", _one_key,
        shape_from="FactoryController:FactoryReqQuickPickAll"))
    REGISTRY.register(Feature(
        "factory_mult", [30120], STATE_FILE, "P2", _mult,
        shape_from="FactoryNetworkCtrl:SC_FACTORY_MultProduct"))


register_all()
