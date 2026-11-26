#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""背包协议 4 条（30013 / 30015 / 30017 / 30019）—— 补「有物品用不了」。

## 为什么必须补

`server/` 里这四条此前**零命中**：客户端发出去没有任何应答。而
`Game.Warehouse.WarehouseNetwork.lua` 对四条全部 `StartWait`，所以表现是
「点使用没反应、按钮卡住」，重进界面才恢复。

## 客户端取证（analysis/luascripts_dec/Game.Warehouse.WarehouseNetwork.lua）

```lua
function WarehouseNetwork:SC_BACKPACK_UseItem(msg)
  if msg.ret ~= 0 then ... ShowSCErrorMsg ...
  else
    local rewardDic = GameGlobalUtil.CollectDiffReward(msg.syncUpdateDiff)
    NetworkManager:HandleDiff(msg.syncUpdateDiff)
    cs_WaitNetworkResponse:AddWaitData(..., rewardDic)   -- 弹「获得物品」
  end
end
```

`GameGlobalUtil.CollectDiffReward` 只遍历 `diff.resource.backpack.updates`
（**绝对数量**，与客户端现值比较取差）与 `diff.ath`。⇒ 奖励**只能**走
`syncUpdateDiff.resource`，这四条 SC 的 proto 里根本没有 `rewards` 顶层字段。
`UseItemGroup` 更简单：只 `HandleDiff`，不弹奖励。

## 道具语义（`config:item.action_type` = `proto_csmsg.ItemActionType`）

| action_type | 名字 | 本地可解析性 |
|---|---|---|
| 802 | RandomReward | `giftIdList/giftCountList` 有值（221 个道具）→ **可开** |
| 801 | FixedItem | 本地 item 表 `giftIdList` **全空**（真实内容在服务端 `pay_gift`） |
| 803/804/806 | 自选箱 | 同上，且必须带 `selected`，只能走 30015 |
| 1001 | Replace | 30017 的唯一调用点是抽卡补券（`LotteryController` 传 `PaidSubItem=1002`） |

**铁律：配置解析不出产出，就绝不扣道具。** 宁可回 `ret=0` 且不消耗（玩家点
一下没反应），也不能把道具吞掉还不给东西 —— 后者是不可逆的数据损坏。所以
801/803/804/806 在本地 `giftIdList` 为空时一律走「不消耗 + 日志」分支。

## 四条命令

| CS | 上行 | SC | 行为 |
|---|---|---|---|
| 30013 UseItem | `{id, num}` | 30014 | 开 num 个（802 随机 / 801 固定），扣 num 发产出 |
| 30015 SelectItem | `{id, num, selected}` | 30016 | 自选箱：只发 selected 里的项 × num |
| 30017 Exchange | `{toId, num}` | 30018 | 抽卡补券：发 `toId × num`（等价免费充值，与 10105 同义） |
| 30019 UseItemGroup | `{group: {id:num}}` | 30020 | 批量开箱，逐个解析后一次性扣发 |
"""
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                        # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402
import cycle_truth  # noqa: E402  (开出 1007 -> 周期任务 15010 provider 样板)

# proto_csmsg.ItemActionType（Framework.Network.NetworkProto.lua:2856 起）
ACT_FIXED = 801          # 固定内容礼包
ACT_RANDOM = 802         # 随机奖励礼包
ACT_CHOICE = (803, 804, 806)   # 自选箱：803 RadioChoiceGift / 804 RadioChoiceGift2 / 806 MultChoiceNoDup
ACT_REPLACE = 1001       # 兑换（抽卡补券）

STATE_FILE = "backpack_used"

# 自检要可复现：默认按「道具 id + 本次次数」派生种子，不用系统时间。
_RNG_SALT = 20261112


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _item(item_id):
    """取 item 配置行（读不到返回 {}）。"""
    try:
        table = CFG.get("item") or {}
        return table.get(str(_int(item_id))) or {}
    except Exception:
        return {}


def _gift_pairs(it):
    """把 giftIdList/giftCountList 拍成 [(childId, num)]；数量缺省按 1。

    `giftCountList` 里 0 是真实存在的情况（如 1036 全 0），含义是"给 1 个"，
    不是"给 0 个" —— 照 0 发等于开箱开出空气，玩家会以为东西被吞了。
    """
    ids = list(it.get("giftIdList") or [])
    nums = list(it.get("giftCountList") or [])
    out = []
    for i, cid in enumerate(ids):
        cid = _int(cid)
        if cid <= 0:
            continue
        n = _int(nums[i]) if i < len(nums) else 0
        out.append((cid, n if n > 0 else 1))
    return out


def _roll_random(pairs, times, seed_key=0):
    """随机礼包开 times 次；每次从 gift 列表里抽一项。"""
    if not pairs or times <= 0:
        return {}
    rng = random.Random(_RNG_SALT * 1000003 + seed_key * 7919 + times)
    out = {}
    for _ in range(times):
        cid, n = pairs[rng.randrange(len(pairs))]
        out[cid] = out.get(cid, 0) + n
    return out


def _roll_fixed(pairs, times):
    """固定礼包开 times 次：每个子项都按数量 × times。"""
    out = {}
    for cid, n in pairs or []:
        out[cid] = out.get(cid, 0) + n * max(1, times)
    return out


def _apply(ctx, costs, gains):
    """扣 costs、发 gains（都是 {id: num}），返回 (touched_ids, diff_bytes)。"""
    if ctx.live is None:
        return [], None
    touched = set()
    for iid, n in (costs or {}).items():
        if _int(n) <= 0:
            continue
        if ctx.live.add_item(iid, -_int(n)):
            touched.add(_int(iid))
    for iid, n in (gains or {}).items():
        if _int(n) <= 0:
            continue
        if ctx.live.add_item(iid, _int(n)):
            touched.add(_int(iid))
    if not touched:
        return [], None
    try:
        return sorted(touched), ctx.live.res_diff_payload(item_ids=sorted(touched))
    except Exception as e:
        print("[!] 背包 diff 构造失败: %s" % e)
        return sorted(touched), None


def _ack(ctx, sc_cmd, diff):
    """构造 ret=0 + resource diff 的应答。"""

    def fill(m):
        if diff:
            m.syncUpdateDiff.resource.ParseFromString(diff)

    raw, _ = Response.build(sc_cmd, fill=fill if diff else None,
                            flags=("RESOURCE",) if diff else ())
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "backpack")]


def _audit(ctx, action, detail):
    """把动作记进 write/backpack_used.json（有上限，避免无限膨胀）。"""
    if ctx.store is None:
        return
    try:
        st = ctx.store.load(STATE_FILE)
        log = st.setdefault("log", [])
        log.append(dict(detail, action=action))
        st["log"] = log[-200:]
        ctx.store.save(STATE_FILE, st)
    except Exception:
        pass


def _maybe_cycle_key_recover(ctx, gains, item_id):
    """真开出 1007 才扇出周期任务 15010；失败绝不阻断背包主流程。"""
    if not gains or int(gains.get(1007, 0) or 0) <= 0:
        return
    try:
        cycle_truth.on_key_recovered_ctx(ctx, gains, item_id)
    except Exception as e:
        print("[!] cycle_truth 密钥恢复扇出跳过: %s" % e)


# ---------------------------------------------------------------- 30013 使用道具
def _use_item(ctx, cs_cmd, payload):
    """30013 CS_BACKPACK_UseItem{id,num} -> 30014。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    item_id = _int(getattr(req, "id", 0))
    num = _int(getattr(req, "num", 0))
    if item_id <= 0 or num <= 0:
        return _ack(ctx, 30014, None)

    it = _item(item_id)
    act = _int(it.get("action_type"))
    pairs = _gift_pairs(it)
    have = ctx.live.backpack_count(item_id) if ctx.live is not None else 0
    if have < num:
        ctx.log("[背包] 使用 %s 失败：持有 %s < 请求 %s" % (item_id, have, num))
        return _ack(ctx, 30014, None)

    if act == ACT_RANDOM and pairs:
        gains = _roll_random(pairs, num, seed_key=item_id)
    elif act == ACT_FIXED and pairs:
        gains = _roll_fixed(pairs, num)
    else:
        # 配置解析不出产出（801/803/804/806 的 gift 在服务端），**不消耗**。
        ctx.log("[背包] 使用 %s：本地无产出配置 action_type=%s gift=%d，"
                "不扣道具（宁可没反应，也不吞物品）"
                % (item_id, act, len(pairs)))
        return _ack(ctx, 30014, None)

    touched, diff = _apply(ctx, {item_id: num}, gains)
    ctx.log("[背包] 使用 %s x%d -> 产出 %s（触及 %d 项）"
            % (item_id, num, gains, len(touched)))
    _audit(ctx, "use", {"item": item_id, "num": num, "gains": gains})
    _maybe_cycle_key_recover(ctx, gains, item_id)
    return _ack(ctx, 30014, diff)


# ---------------------------------------------------------------- 30015 自选箱
def _select_item(ctx, cs_cmd, payload):
    """30015 CS_BACKPACK_SelectItem{id,num,selected} -> 30016。

    自选箱（803/804/806）：`selected` 是 map<子项 id, bool>，**每开 1 个箱子
    选 1 项**，所以选中的项按 `giftCount × num` 发。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    item_id = _int(getattr(req, "id", 0))
    num = _int(getattr(req, "num", 0))
    if item_id <= 0 or num <= 0:
        return _ack(ctx, 30016, None)

    it = _item(item_id)
    act = _int(it.get("action_type"))
    pairs = dict(_gift_pairs(it))
    try:
        selected = [int(k) for k, v in req.selected.items() if v]
    except Exception:
        selected = []

    have = ctx.live.backpack_count(item_id) if ctx.live is not None else 0
    if have < num or act not in ACT_CHOICE or not selected:
        ctx.log("[背包] 自选 %s 跳过：act=%s 选中=%s 持有=%s 请求=%s"
                % (item_id, act, selected, have, num))
        return _ack(ctx, 30016, None)

    gains = {}
    for cid in selected:
        if cid <= 0:
            continue
        # 子项不在 gift 列表里就不发（防止客户端报一个不存在的 id 白拿）
        n = pairs.get(cid)
        if not n:
            continue
        gains[cid] = gains.get(cid, 0) + n * num
    if not gains:
        ctx.log("[背包] 自选 %s：选中项均不在配置 %s 内，不消耗" % (item_id, pairs))
        return _ack(ctx, 30016, None)

    touched, diff = _apply(ctx, {item_id: num}, gains)
    ctx.log("[背包] 自选 %s x%d -> %s（触及 %d 项）"
            % (item_id, num, gains, len(touched)))
    _audit(ctx, "select", {"item": item_id, "num": num, "gains": gains})
    _maybe_cycle_key_recover(ctx, gains, item_id)
    return _ack(ctx, 30016, diff)


# ---------------------------------------------------------------- 30017 兑换
def _exchange(ctx, cs_cmd, payload):
    """30017 CS_BACKPACK_Exchange{toId,num} -> 30018。

    唯一调用点是抽卡「道具不够 → 去买」：`LotteryController` 传
    `toId = ConstGlobalItem.PaidSubItem(1002)`、`num = 还差几个`。
    离线没有真实支付通道，这里与 10105 免费充值同义：**直接发放 toId × num**，
    并记 `write/backpack_used.json` 供审计（不写 recharge 账本，避免污染
    「花掉就花掉」的货币语义）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    to_id = _int(getattr(req, "toId", 0))
    num = _int(getattr(req, "num", 0))
    if to_id <= 0 or num <= 0:
        return _ack(ctx, 30018, None)

    touched, diff = _apply(ctx, {}, {to_id: num})
    ctx.log("[背包] 兑换 %s x%d（离线下等价免费充值）" % (to_id, num))
    _audit(ctx, "exchange", {"to": to_id, "num": num})
    return _ack(ctx, 30018, diff)


# ---------------------------------------------------------------- 30019 批量使用
def _use_group(ctx, cs_cmd, payload):
    """30019 CS_BACKPACK_UseItemGroup{group:{id:num}} -> 30020。

    客户端只 `HandleDiff`（不弹奖励），所以整批一次性扣发、回一个 diff。
    任何一项配置不可解析就跳过该项（不扣），其余照常。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    try:
        group = {int(k): int(v) for k, v in req.group.items() if int(v) > 0}
    except Exception:
        group = {}
    if not group:
        return _ack(ctx, 30020, None)

    costs, gains = {}, {}
    for item_id, num in group.items():
        it = _item(item_id)
        act = _int(it.get("action_type"))
        pairs = _gift_pairs(it)
        have = ctx.live.backpack_count(item_id) if ctx.live is not None else 0
        if have < num:
            ctx.log("[背包] 批量跳过 %s：持有 %s < %s" % (item_id, have, num))
            continue
        if act == ACT_RANDOM and pairs:
            part = _roll_random(pairs, num, seed_key=item_id)
        elif act == ACT_FIXED and pairs:
            part = _roll_fixed(pairs, num)
        else:
            ctx.log("[背包] 批量跳过 %s：无产出配置 action_type=%s" % (item_id, act))
            continue
        costs[item_id] = num
        for cid, n in part.items():
            gains[cid] = gains.get(cid, 0) + n

    if not costs:
        return _ack(ctx, 30020, None)

    touched, diff = _apply(ctx, costs, gains)
    ctx.log("[背包] 批量使用 %s -> %s（触及 %d 项）"
            % (costs, gains, len(touched)))
    _audit(ctx, "group", {"costs": costs, "gains": gains})
    _maybe_cycle_key_recover(ctx, gains, 0)
    return _ack(ctx, 30020, diff)


def register_all():
    REGISTRY.register(Feature(
        "backpack_use", [30013], STATE_FILE, "P1", _use_item,
        shape_from="analysis/luascripts_dec/Game.Warehouse.WarehouseNetwork.lua"
                   " + config:item.action_type"))
    REGISTRY.register(Feature(
        "backpack_select", [30015], STATE_FILE, "P1", _select_item,
        shape_from="ItemActionType 803/804/806 + item.giftIdList"))
    REGISTRY.register(Feature(
        "backpack_exchange", [30017], STATE_FILE, "P2", _exchange,
        shape_from="Game.Lottery.LotteryController:ReqExchangeGoods(PaidSubItem=1002)"))
    REGISTRY.register(Feature(
        "backpack_group", [30019], STATE_FILE, "P1", _use_group,
        shape_from="SC_BACKPACK_UseItemGroup 仅 HandleDiff"))


register_all()
