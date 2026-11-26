#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""月卡每日奖励：按天补发 + 状态持久化（33504 -> 33505）。

2026-11-11 之前的诚实边界：`_fake_recharge` 买月卡只发**首次奖励** +
`DIFF_MONTHCARD(20)` 激活分片，客户端显示「剩余 31 天 / 今日已领取」，
但之后每天再登录不会有任何每日奖励 —— 服务端没有任何按天累计的状态。

本模块补上闭环：
  · `activate(ctx, product)` 由 `nc_handlers._fake_recharge` 在月卡购买时调用，
    落盘 `month_card.json`（激活日 / 到期 / 最后领取日 / 每日奖励清单）；
  · `CS_MONTH_CARD_Detail(33504)` 进来时按「今天 - 最后领取日」补发天数，
    奖励从 **配置表 month_card.daily_award_ids/nums** 取，增量写入 live 背包，
    再回 `SC_MONTH_CARD_Detail(33505)` 的真实 MonthCardInfo；
    同时补推一帧 30012（flag[16]）让顶部货币即时刷新。
  · 幂等：同一天重复请求不会重复发；到期后不再发；天数上限取 duration_days。

官服边界：客户端「每日签到」是否另走 34053 领奖未实采，这里按「服务端按天
补发到背包」实现，避免依赖未还原的签到任务链；数值全部来自本地配置快照。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402
import config_tables as CFG  # noqa: E402
import nc_registry as R  # noqa: E402
from google.protobuf import json_format  # noqa: E402

CS_MONTH_CARD_BUY = 33500
SC_MONTH_CARD_BUY = 33501
CS_MONTH_CARD_DETAIL = 33504
SC_MONTH_CARD_DETAIL = 33505
CARD_FILE = "month_card"

# message/error_code.proto:912-916 —— 客户端 SC_MONTH_CARD_BUY 收到非 None
# 就直接 `error("HeroNetworkCtrl:SC_MONTH_CARD_BUY error:..")`，所以这几个值
# 只在**真的不该卖**时用，不要拿来做「先占位后补」。
ERR_CONFIG = -17001        # MONTH_CARD_CONFIG_ERROR
ERR_DAYS_OVER = -17002     # MONTH_CARD_DURATIONS_DAY_OVER
ERR_ONLY_PAY_ITEM = -17004  # MONTH_CARD_ONLY_PAY_ITEM


def _today():
    return time.strftime("%Y-%m-%d", time.localtime())


def _day_diff(a, b):
    """b - a 的自然日差（忽略时分秒），异常时返回 0。"""
    try:
        ta = time.mktime(time.strptime(a, "%Y-%m-%d"))
        tb = time.mktime(time.strptime(b, "%Y-%m-%d"))
        return max(0, int((tb - ta) // 86400))
    except Exception:
        return 0


def _load(ctx):
    try:
        return ctx.store.load(CARD_FILE) or {}
    except Exception:
        return {}


def activate(ctx, product):
    """购买月卡时登记状态；重复购买同一张卡续期、不重置已领天数。"""
    cid = int(product.get("card_id") or 0)
    if cid <= 0:
        return None
    dur = int(product.get("duration_days") or 30)
    d = _load(ctx)
    cards = d.setdefault("cards", {})
    key = str(cid)
    daily = {str(k): int(v) for k, v in (product.get("daily_awards") or {}).items()}
    now = int(time.time())
    old = cards.get(key) or {}
    # 续期：从未过期的到期时间往后加；过期则从现在重新起算
    base = max(now, int(old.get("expire_at") or 0))
    cards[key] = {
        "pay_id": int(product.get("pay_id") or 0),
        "activated_at": int(old.get("activated_at") or now),
        "expire_at": base + dur * 86400,
        "last_claim": old.get("last_claim") or _today(),  # 购买当天算已领
        "days_claimed": int(old.get("days_claimed") or 0),
        "daily_awards": daily or old.get("daily_awards") or {},
        "duration_days": dur,
    }
    d["cards"] = cards
    try:
        ctx.store.save(CARD_FILE, d)
    except Exception:
        return None
    return cards[key]


def backfill(ctx):
    """从充值账本回填旧购买（新模块上线前买的月卡没有 month_card.json）。

    只在「账本里买过月卡、但状态文件里没有该卡」时补记，用账本里的购买时间
    作为激活日，避免把 14:15 买的卡算成今天买（那样会白送一天）。
    返回新增的卡片数。
    """
    d = _load(ctx)
    cards = d.setdefault("cards", {})
    try:
        grants = (ctx.store.load("recharge") or {}).get("grants") or []
    except Exception:
        return 0
    try:
        import pay_catalog as PC
        cat = PC.get_catalog()
    except Exception:
        return 0
    added = 0
    for g in grants:
        try:
            pid = int(g.get("goodId") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        prod = cat.resolve(pid)
        if not prod or prod.get("kind") != PC.KIND_MONTH_CARD:
            continue
        cid = str(int(prod.get("card_id") or 0))
        if cid in cards:
            continue
        dur = int(prod.get("duration_days") or 30)
        at = int(g.get("at") or time.time())
        daily = {str(k): int(v) for k, v in (prod.get("daily_awards") or {}).items()}
        cards[cid] = {
            "pay_id": pid,
            "activated_at": at,
            "expire_at": at + dur * 86400,
            "last_claim": time.strftime("%Y-%m-%d", time.localtime(at)),
            "days_claimed": 0,
            "daily_awards": daily,
            "duration_days": dur,
            "backfilled": True,
        }
        added += 1
    if added:
        d["cards"] = cards
        try:
            ctx.store.save(CARD_FILE, d)
        except Exception:
            pass
    return added


def _card_info(rec, cid):
    return {
        "id": int(cid),
        "expireAt": int(rec.get("expire_at") or 0),
        "nextSendAt": int(rec.get("expire_at") or 0),
        "notifyAt": 0,
        "discountDuration": 0,
        "isPrivilege": False,
    }


def claim_due(ctx):
    """按天补发所有未领天数，返回 {(itemId): count, 'days': n, 'cards': {...}}。"""
    d = _load(ctx)
    cards = d.get("cards") or {}
    today = _today()
    now = int(time.time())
    granted, total_days, infos = {}, 0, {}
    changed = False
    for cid, rec in cards.items():
        expire = int(rec.get("expire_at") or 0)
        if expire and expire <= now:
            infos[cid] = _card_info(rec, cid)
            continue
        due = _day_diff(rec.get("last_claim") or today, today)
        due = min(due, int(rec.get("duration_days") or 30))
        if due > 0:
            for k, v in (rec.get("daily_awards") or {}).items():
                try:
                    granted[int(k)] = granted.get(int(k), 0) + int(v) * due
                except (TypeError, ValueError):
                    continue
            total_days += due
            rec["last_claim"] = today
            rec["days_claimed"] = int(rec.get("days_claimed") or 0) + due
            changed = True
        infos[cid] = _card_info(rec, cid)
    if granted and ctx.live is not None:
        ctx.live.add_items({int(k): int(v) for k, v in granted.items()})
    if changed:
        try:
            ctx.store.save(CARD_FILE, d)
        except Exception:
            pass
    return {"granted": granted, "days": total_days, "cards": infos}


def _detail(ctx, cs_cmd, payload):
    if decode_req(cs_cmd, payload) is None:
        return None
    backfill(ctx)
    res = claim_due(ctx)
    if not res["cards"]:
        # 一张卡都没有时不回 33505：旧版服务端对 33504 完全不应答，客户端页面
        # 靠登录包（10005 的 monthCard 段）渲染；此时回一帧空 monthCards 反而
        # 会把页面清空。等真正买到卡（activate 落盘）后再接管应答。
        return None
    fill = {"data": {"monthCards": res["cards"]}}

    def _fill(m):
        json_format.ParseDict(fill, m, ignore_unknown_fields=True)

    ack, _ = Response.build(SC_MONTH_CARD_DETAIL, fill=_fill)
    if ack is None:
        return None
    out = [ctx.emit(SC_MONTH_CARD_DETAIL, ack, "monthcard_detail")]
    # 背包即时刷新（客户端 33505 不走通用 diff 管道）
    if res["granted"] and ctx.live is not None:
        try:
            cls2 = R.REG.msg_class("proto_csmsg.SC_RESOURCE_SyncUpdateDiff")
            m2 = cls2()
            json_format.ParseDict({"backpack": {"updates": {
                str(k): {"id": int(k),
                         "count": int(ctx.live.backpack_count(int(k)))}
                for k in res["granted"]
            }}}, m2, ignore_unknown_fields=True)
            out.append(ctx.emit(30012, m2.SerializeToString(),
                                "monthcard_daily_push"))
        except Exception:
            pass
    ctx.log("月卡每日奖励：补发 %d 天 / %d 种（卡片 %d 张）"
            % (res["days"], len(res["granted"]), len(res["cards"])))
    return out


def cards_by_id():
    """`month_card` 快照按 id 索引。

    ⚠️ 这张表在快照里是**列表**（3 行），不是 dict（`daily_challenge` 那种才是
    dict）。直接 `CFG.get("month_card")[cid]` 会按行下标取到别的卡，且 id 与下标
    只差 1 时错得毫无声响。
    """
    tbl = CFG.get("month_card") or []
    rows = tbl.values() if isinstance(tbl, dict) else tbl
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            cid = int(row.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if cid > 0:
            out[cid] = row
    return out


def _left_days(rec):
    """剩余天数，与客户端 `UpadteMonthCardData` 同一算法：
    `math.ceil((expireAt - now) / 86400)`。两边算法不一致会直接打架 ——
    客户端认为不能再买、服务端认为能买（或反之）。
    """
    try:
        left = int(rec.get("expire_at") or 0) - int(time.time())
    except (TypeError, ValueError):
        return 0
    if left <= 0:
        return 0
    return -(-left // 86400)          # 向上取整，不引入 math


def _buy(ctx, cs_cmd, payload):
    """CS_MONTH_CARD_BUY(33500) → 33501：**只做购买前置校验，不发奖、不落盘**。

    ## 这一帧不是「购买」，是「购买前的门禁」

    `UINMonthCard:OnClickBuy`（`Game.ShopMain.UINMonthCard.lua:184-197`）：

    ```lua
    local network = NetworkManager:GetNetwork(NetworkTypeID.DailySignIn)
    network:CS_MONTH_CARD_BUY(self.monthCardId, self.monthCardCfg.price)   -- 或 discount_price
    self.waitingMonthCardreward = true
    ```

    `DailySignInNetworkCtrl:SC_MONTH_CARD_BUY` 收到 ret==0 后**同帧继续**：

    ```lua
    local payCtr = ControllerManager:GetController(ControllerTypeId.Pay)
    payCtr:ReqPay(productId, 1)          -- productId = month_card[id].price / discount_price
    ```

    也就是说真实发卡在支付链路（离线是 `_fake_recharge` → `activate()` + 首充奖励 +
    `DIFF_MONTHCARD(20)` 分片）。所以这里**绝不能顺手 activate**：用户点了购买
    却在支付框上取消，卡就已经到手了。

    ## 回空包 = 买不了

    `ret` 是 `optional ErrorCode`，我们若回 0 字节，客户端拿到 `msg.ret == nil`，
    `nil ~= ErrorCode.None` 成立 → `error(...)` 抛 Lua 错误 + 不调 ReqPay。
    这正是 33500 之前的状态：**点「购买月卡」什么都不会发生**（无报错气泡，
    只在 logcat 里一条 error）。所以 ret==0 也必须显式写出来，并带 `id`。

    ## 三条校验（与客户端 IsLimitMonthCardBuy / GetIsMonthCardUnlock 对齐）

    1. 卡不在 `month_card` 表 → CONFIG_ERROR；
    2. `payId` 不等于该卡的 `price` / `discount_price` → ONLY_PAY_ITEM
       （客户端就是这么填的，见上面两行 Lua）；
    3. 剩余天数 + `duration_days` > `max_days` → DURATIONS_DAY_OVER
       （客户端算法：`max_days < monthCardLeftCount + duration_days`）。

    ⚠️ 不校验 `pre_condition`：客户端 `GetIsMonthCardUnlock` 已用
    `CheckCondition.CheckLua(pre_condition, pre_para1, pre_para2)` 拦过一遍
    （如卡 2 的 `pre_para2=1692287999` 已过期，按钮本身不可点），服务端没有
    等价的通用条件引擎，硬编条件 id 反而会误伤。见 边界说明。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    cid = int(getattr(req, "monthCardId", 0) or 0)
    pay_id = int(getattr(req, "payId", 0) or 0)
    card = cards_by_id().get(cid)
    ret = 0
    reason = ""
    if card is None:
        ret, reason = ERR_CONFIG, "配置无此卡"
    else:
        price = int(card.get("price") or 0)
        disc = int(card.get("discount_price") or 0)
        if pay_id <= 0 or pay_id not in (price, disc):
            ret, reason = ERR_ONLY_PAY_ITEM, "payId=%d 不属该卡(%d/%d)" % (
                pay_id, price, disc)
        else:
            max_days = int(card.get("max_days") or 0)
            dur = int(card.get("duration_days") or 0)
            rec = (_load(ctx).get("cards") or {}).get(str(cid)) or {}
            left = _left_days(rec)
            if max_days and dur and left + dur > max_days:
                ret, reason = ERR_DAYS_OVER, "已余 %d 天 + %d > 上限 %d" % (
                    left, dur, max_days)

    def fill(m):
        m.ret = ret
        if ret == 0:
            m.id = cid

    raw, err = Response.build(SC_MONTH_CARD_BUY, fill=fill)
    if err or raw is None:
        print("[!] 33501 构造失败: %s" % err)
        return None
    ctx.log("月卡购买前置校验 id=%s payId=%d ret=%d %s"
            % (cid, pay_id, ret, reason))
    return [ctx.emit(SC_MONTH_CARD_BUY, raw, "monthcard_buy")]


def register_all():
    REGISTRY.register(Feature(
        "monthcard_detail", [CS_MONTH_CARD_DETAIL], "month_card", "P2", _detail,
        shape_from="config:month_card daily_award_ids/nums + month_card.json"))
    REGISTRY.register(Feature(
        "monthcard_buy", [CS_MONTH_CARD_BUY], "month_card", "P2", _buy,
        shape_from="config:month_card price/discount_price/max_days/duration_days"))


register_all()
