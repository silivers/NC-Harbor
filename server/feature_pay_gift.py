#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""支付 4.0 · 礼包领取 CS_Gift_Buy(34500) → SC_Gift_Buy(34501)。

2026-11-11 审计发现：补给界面的礼包在客户端走的是**两段式**购买
（`Game.PayGift.PayGiftController.lua:420-445`）：

    CS_Gift_Buy(giftId, params)            -> SC_Gift_Buy(34501)
      └─ 成功回调里判断付费方式：
         · IsUseItemPay()（pay_type=2 / costId>0）→ 到此结束，礼包奖励由
           **SC_Gift_Buy.rewards** 当场发放；
         · 否则 ReqPay(payId, 1, callback) → 20003 → 10103，奖励由
           **SC_RECHARGE_ConfirmRewards.rb.rewards** 发放。

旧服务端**完全没有 34500 handler**（grep 零命中），所以 `SC_Gift_Buy` 只是
默认空包回落：道具付费礼包点了没任何奖励，RMB 礼包的成功回调也接不上，
紧接着的 ReqPay 更是被 `__default__` 发成固定货币。

本模块按 `pay_catalog` 的 `pay_gift` 配置发放**礼包的实际内容**：
  - 道具付费：校验并扣 costId/costCount（不足拒绝），按 awardIds/awardCounts
    增量入 backpack，回 `SC_Gift_Buy.rewards` + `syncUpdateDiff.resource`；
  - RMB 礼包：**只回 ret=0**（无 rewards、**无空 syncUpdateDiff**），奖励留给
    10103，否则会双份发放；
  - 皮肤/家具只在 rewards 里展示，不进 backpack.updates（解锁型资产）。
  - **限购（2026-11-22）**：pay_gift.times + limit_type=4（Eternal，永久累计）
    由服务端强制，已购次数落 `write/pay_gift_limit.json`；达上限回
    ret=STORE_PURCHSE_LIMIT_1(-10488)，不扣费/不发奖/不写状态。周期型
    （Day/Week/Month/Subscription）需要官方 counter(nextExpiredTm) 轮次真值，
    未确认前不实现，只透传字段（见 `LIMIT_ETERNAL` 注释）。

2026-11-11 补齐：自选礼包 `CS_Gift_Buy.params` 按 `customized_gift` 组配置
折算（`_custom_select`）：type=5 的组把选中 itemId 对应的 param2 数量作为
额外奖励；道具付费礼包当场并入 34501，RMB 礼包先落 `pay_gift.json` 的
`custom_select`，由 `take_pending()` 在 10103 发奖时一次性合并，避免双份。
诚实边界：type=2 英雄卡只记录选中的 heroId，人形解锁链路未还原。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Feature, REGISTRY, build_write_ack,  # noqa: E402
                             decode_req)
import pay_catalog  # noqa: E402
import state_journal  # noqa: E402  P1 散点状态写盘出口

CS_GIFT_BUY = 34500
SC_GIFT_BUY = 34501
CS_RECHARGE_CONFIRM = 10104     # CS_RECHARGE_ConfirmRewards（奖励弹窗确认）

# proto_csmsg.ErrorCode
ERR_CODE_DEFAULT = -10001       # CodeDefault：服务端拒绝（额度落盘失败等内部拒绝）
ERR_NO_ENOUGH_ITEM = -10203     # BACKPACK_NO_ENOUGH_ITEM
ERR_PURCHASE_LIMIT = -10488     # STORE_PURCHSE_LIMIT_1（购买次数上限）

# ShopEnum.eLimitType：只有 4（Eternal，永久累计上限）有明确的「不重置」
# 语义并可在服务端无 counter 轮次真值时成立。Day/Week/Month/Subscription/
# EternalSubscription 需要官方 counter(nextExpiredTm) 的刷新窗口，未确认前
# 不实现（不自己造周期），703 是未知新值同样不碰。
LIMIT_ETERNAL = 4
LIMIT_DOMAIN = "pay_gift_limit"     # write/pay_gift_limit.json（与购买历史分离）


def _limit_cap(product):
    """永久累计上限；0 表示不限制（含周期型/未知型，见 LIMIT_ETERNAL 注释）。"""
    if int(product.get("limit_type") or 0) != LIMIT_ETERNAL:
        return 0
    return max(0, int(product.get("times") or 0))


def _bought_count(ctx, gift_id):
    """已购次数（冷启动回读落盘；store 缺失视为 0 次）。"""
    store = getattr(ctx, "store", None)
    if store is None:
        return 0
    counts = (store.load(LIMIT_DOMAIN) or {}).get("counts") or {}
    try:
        return int(counts.get(str(int(gift_id)), 0) or 0)
    except (TypeError, ValueError):
        return 0


def _bump_bought(ctx, gift_id):
    """已购次数 +1 并落盘；**落盘失败返回 None**（调用方必须拒绝本次购买）。

    ⚠️ `FeatureStore.save` 失败时只 print + 返回 False，**不抛异常**。旧实现
    直接忽略返回值并回一个看起来正常的次数，于是「礼包已发、额度没记上」
    会完全静默：永久限购（limit_type=4）的商品因此可以无限购买，日志里
    `已购=1/1` 还显示得挺对。这是资损，不是显示问题。

    `store is None` 时返回 0（拿不到账号目录，限购无从谈起，保持放行）。
    """
    store = getattr(ctx, "store", None)
    if store is None:
        return 0
    d = store.load(LIMIT_DOMAIN) or {}
    counts = dict(d.get("counts") or {})
    k = str(int(gift_id))
    counts[k] = int(counts.get(k, 0) or 0) + 1
    d["counts"] = counts
    if not store.save(LIMIT_DOMAIN, d):
        return None
    return counts[k]


def _record(ctx, gift_id, product, granted):
    """账号级购买记录（审计/幂等排查用，不参与余额）。"""
    d = ctx.store.load("pay_gift") or {}
    history = d.setdefault("history", [])
    history.append({
        "giftId": int(gift_id),
        "payId": product.get("pay_id", 0),
        "kind": product.get("kind"),
        "at": int(time.time()),
        "rewards": {str(k): int(v) for k, v in granted.items()},
    })
    d["history"] = history[-200:]
    # ⚠️ `bought` 必须**独立累加**：旧实现从被截断到 200 条的 history 反推
    # `sorted({giftId for x in history})`，买满 200 次后早期礼包的"已购"记录会
    # 凭空消失（排查/自选回看都会误判）。
    bought = {str(x) for x in (d.get("bought") or [])}
    bought.add(str(int(gift_id)))
    d["bought"] = sorted(bought)
    ctx.store.save("pay_gift", d)


def _custom_select(req, cat, product):
    """展开 CS_Gift_Buy.params（customized_gift 自选结果）。

    客户端 `PayGiftInfo:SetSelfSelectInfo` 把每个自选组选中的 id 打包成
    `{param=<chosen>}` 列表（`SelfSelectGiftDealFunc.lua:116-140`）；服务端
    按礼包配置的 `params`（组 id 列表）逐个查 `customized_gift`：
      · type=5 且带 param2  → 直接物品清单，选中 itemId 对应 param2[idx] 数量，
        作为**额外奖励**叠加到礼包固定奖励上；
      · type=1/3 或 type=2（英雄卡）→ selected 只是「选了哪个」，实际物品由
        礼包的 awardIds 决定（英雄卡还要走人形解锁），这里只记录不重复发放。

    返回 (selected, extra)；extra = {itemId: count}。
    """
    groups = product.get("custom_groups") or []
    selected = []
    try:
        for e in getattr(req, "params", []) or []:
            p = int(getattr(e, "param", 0) or 0)
            if p > 0:
                selected.append(p)
    except Exception:
        selected = []
    extra = {}
    for i, chosen in enumerate(selected):
        if i >= len(groups):
            break
        cfg = cat.customized(groups[i])
        if not cfg:
            continue
        ids = cfg.get("param1") or []
        nums = cfg.get("param2") or []
        if int(cfg.get("type") or 0) == 5 and nums:
            for j, iid in enumerate(ids):
                if int(iid) == chosen and j < len(nums):
                    try:
                        n = int(nums[j])
                    except (TypeError, ValueError):
                        continue
                    if n > 0:
                        extra[chosen] = extra.get(chosen, 0) + n
                    break
    return selected, extra


def _save_pending(ctx, gift_id, product, selected, extra):
    """RMB 自选礼包：34500 只回 ret=0，奖励由 10103 发，先暂存自选结果。"""
    if not (selected or extra):
        return
    d = ctx.store.load("pay_gift") or {}
    pend = d.setdefault("custom_select", {})
    pend[str(gift_id)] = {
        "payId": int(product.get("pay_id") or 0),
        "selected": selected,
        "extra": {str(k): int(v) for k, v in extra.items()},
        "at": int(time.time()),
    }
    d["custom_select"] = pend
    ctx.store.save("pay_gift", d)


def take_pending(write_base, gift_id):
    """供 `nc_handlers._fake_recharge` 取走并消费一次自选结果。

    RMB 礼包两段式购买：34500（带 params）→ 20003 → 10103。
    10103 才真正发奖，所以自选折算量必须在这里合并；取完即删，避免重复。
    """
    import json
    p = os.path.join(write_base, "pay_gift.json") if write_base else None
    if not p or not os.path.exists(p) or not gift_id:
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        pend = d.get("custom_select") or {}
        rec = pend.pop(str(gift_id), None)
        d["custom_select"] = pend
        state_journal.write_json(p, d, "pay_gift",
                                 reason_hint="pay_gift_consume")
        if not rec:
            return {}
        return {int(k): int(v) for k, v in (rec.get("extra") or {}).items()}
    except Exception:
        return {}


def _gift_buy(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    gift_id = int(getattr(req, "giftId", 0) or 0)
    cat = pay_catalog.get_catalog()
    product = cat.gift(gift_id) if gift_id > 0 else None
    if product is None:
        # 未知礼包不接管，交回默认应答链（绝不比原来更差）
        return None

    # 限购门禁：必须在任何扣费/发奖/落盘之前。limit_type=4（永久累计）
    # 达到 times 次即拒绝；周期型/未知型不在此强制（见 LIMIT_ETERNAL）。
    cap = _limit_cap(product)
    if cap > 0 and _bought_count(ctx, gift_id) >= cap:
        ctx.log("礼包 giftId=%d 已达上限 %d 次，拒绝（不扣费/不发奖/不写状态）"
                % (gift_id, cap))
        return build_write_ack(ctx, SC_GIFT_BUY, ret=ERR_PURCHASE_LIMIT)

    # 先占额度、再发货（顺序不能反）：额度是限购的唯一凭据，落盘失败必须
    # 拒绝整单，否则「已发货但额度没记上」等于把永久限购变成无限刷。
    # ⚠️ 必须放在**余额校验之后**：钱不够回 -10203 是「没买成」，不该消耗额度。
    item_pay = (product["kind"] == pay_catalog.KIND_ITEM_GIFT)
    cost = product.get("cost") or {}
    cid, cnum = int(cost.get("id") or 0), int(cost.get("count") or 0)

    # 道具付费礼包：先校验持有量（官方客户端会先提示/兑换，这里只做服务端
    # 兜底；不足必须拒绝，不能让 add_item 把负数夹到 0 变成免费礼包）。
    if item_pay and cid > 0 and cnum > 0 and ctx.live is not None:
        if ctx.live.backpack_count(cid) < cnum:
            return build_write_ack(ctx, SC_GIFT_BUY, ret=ERR_NO_ENOUGH_ITEM)

    bought = _bump_bought(ctx, gift_id)
    if bought is None:
        ctx.log("[LEDGER-ALERT] 礼包 giftId=%d 已购计数落盘失败，本次拒绝"
                "（不扣费/不发奖），需查 %s" % (gift_id, LIMIT_DOMAIN))
        return build_write_ack(ctx, SC_GIFT_BUY, ret=ERR_CODE_DEFAULT)

    # 自选礼包：把 CS_Gift_Buy.params 按 customized_gift 配置折算成额外奖励。
    # 道具付费礼包当场发（34501），RMB 礼包暂存给 10103（见 take_pending）。
    # 注意：_save_pending 会写盘，因此必须放在限购/余额门禁之后。
    selected, extra = _custom_select(req, cat, product)
    items = dict(product.get("items") or {})
    if item_pay and extra:
        for k, v in extra.items():
            items[k] = items.get(k, 0) + v
    elif extra or selected:
        _save_pending(ctx, gift_id, product, selected, extra)

    if item_pay:
        # 道具付费礼包：这里就是发奖点，10103 不会再发一次。
        touched = []
        if ctx.live is not None:
            if cid > 0 and cnum > 0:
                ctx.live.add_item(cid, -cnum, reason="pay_gift_cost")
                touched.append(cid)
            pack = {int(k): int(v) for k, v in product.get("pack_items", {}).items()}
            if extra:
                for k, v in extra.items():
                    if pay_catalog.item_kind(int(k)) == "pack":
                        pack[int(k)] = pack.get(int(k), 0) + int(v)
            if pack:
                touched += ctx.live.add_items(pack, reason="pay_gift_award")
        diff = None
        if ctx.live is not None and touched:
            try:
                diff = ctx.live.res_diff_payload(item_ids=sorted(set(touched)))
            except Exception:
                diff = None
        out = build_write_ack(ctx, SC_GIFT_BUY, ret=0, rewards=items, diff=diff)
        if out is None:
            return None
        if items:
            _record(ctx, gift_id, product, items)
        ctx.log("礼包 giftId=%d kind=%s 发奖=%d种 已购=%s"
                % (gift_id, product["kind"], len(items),
                   ("%d/%d" % (bought, cap)) if cap else bought))
        return out

    # RMB 礼包：rewards 保持空，避免与 10103 双发；**不塞空 syncUpdateDiff**
    # （build_write_ack 只在有真实 diff 字节时才置 flag + 子消息，
    # 客户端 HandleDiff(nil) 有显式判空）。
    # 本服 20003 是假充值、10103 恒成功，故以 34500 受理为购买计数点；
    # 若将来接真实支付回调，计数点应移到 10103 的成功分支。
    out = build_write_ack(ctx, SC_GIFT_BUY, ret=0)
    if out is None:
        return None
    ctx.log("礼包 giftId=%d kind=gift 由 10103 发奖（避免双份）已购=%s"
            % (gift_id, ("%d/%d" % (bought, cap)) if cap else bought))
    return out


def _confirm_rewards(ctx, cs_cmd, payload):
    """CS_RECHARGE_ConfirmRewards(10104) —— 客户端「奖励弹窗已看完」的确认包。

    2026-11-11 真机验收（cef0a05）发现：这个 CS 只是 `SendMsg`，客户端
    **不 StartWait**（`Game.Pay.PayNetworkCtrl.lua:33-35`），但服务端按
    `cmdmap.paired_sc` 回放了 `sections.json['10103']` 的静态基线帧
    （208B，只有 syncUpdateDiff、**没有 rb**）。客户端
    `SC_RECHARGE_ConfirmRewards` 在 `WaitPayFinish` 已被消费时会走
    `PayController:ShowPayReward(msg.rb)`（`PayNetworkCtrl.lua:24`），
    rb=nil → `PayController.lua:272 attempt to index a nil value
    (local 'rechargeRewardsBrief')`。风尚包（带皮肤/家具）购买后必现，
    普通礼包因 wait 尚未消费而侥幸绕过。

    修法：接管 10104 并**不回任何帧**（返回空列表）。客户端不等应答，
    因此既不报错也不影响奖励展示；同时 `config.json` 的 post_push
    也去掉 10104→30012，避免再推一帧把货币刷回 9999999（违反
    「花掉就花掉、只有再买礼包才补」的货币语义 3.0）。
    """
    ctx.log("10104 奖励确认：客户端不等待应答，跳过静态 10103（防 rb=nil）")
    return []


def register_all():
    REGISTRY.register(Feature(
        "pay_gift_buy", [CS_GIFT_BUY], "pay_gift", "P2", _gift_buy,
        shape_from="config:pay_gift awardIds/awardCounts + SC_Gift_Buy.rewards"))
    REGISTRY.register(Feature(
        "pay_confirm_rewards", [CS_RECHARGE_CONFIRM], "pay_gift", "P2",
        _confirm_rewards,
        shape_from="no reply (client fire-and-forget, sections 10103 has no rb)"))


register_all()
