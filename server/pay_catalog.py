#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线支付 4.0 · 商品目录（配置驱动，支付按商品实际内容与数量发放）。

背景（2026-11-11 用户审计）：
  「补给界面也不止有礼包，还有月卡、家具皮肤等等（不止这些），现在是购买
  任何东西都返回货币」。根因是 `_fake_recharge` 只用 recharge_rewards.json
  的 `__default__`（固定 5 种货币）兜底，客户端所有 RMB 购买
  （`PayController:ReqPay(payId, num)` → pay_bypass.lua → 20003）都被发成
  同一批货币，商品本身的内容从未被读取。

本模块把「payId / giftId → 真实奖励清单」做成只读索引，数据来源是运行时
配置表快照 `server/data/config_tables.json.gz`（623 张表，L1 允许读 data/，
**绝不**依赖 analysis/ 解包目录）：

  pay_recharge   11 档直充       rewardIdList / rewardNumList（1000 付费石英等）
  pay_gift       499 个礼包       awardIds / awardCounts（含皮肤 3xxxxx、家具 72xxxx）
  pay_gift_type  499 个分组       inPage / inShop / tagType（补给界面分页）
  pay_product    430 个 payId     sdk_id / name（商品名，仅展示）
  month_card     3 张月卡         price=payId, first_award_* / daily_award_*
  activity_explore_fund 基金      senior_price=payId，高级档内容 = 该 fund_id 全部
                                 activity_explore_reward.senior_item 之和
  customized_gift 自选礼包        param1 / param2（暂不展开，诚实边界见下）

商品类型（kind）：
  quartz      直充档位          —— 实际内容就是石英（1000/1001）
  gift        RMB 礼包          —— 支付成功后由 10103 发（rebates 由 34501 走空）
  item_gift   道具付费礼包      —— 不经 ReqPay，由 34501 直接发
  month_card  月卡              —— 即时首充奖励 + 状态落盘
  fund        权益型基金高级档   —— senior_item 汇总（如 3001 高级检索指令）；
                                 普通档 base_item 由 33612 Take 逐档领，不在此发
  battlepass  战令权益型商品      —— 高级/典藏版(100718/100719)+等级直升包(100720)，
                                 items 空；权益由 33605 _bp_buy 解锁 + 33609 下发，
                                 10103 只回空 rb、不落 __default__ 货币
  unknown     未命中            —— 交回 recharge_rewards.json __default__ 兜底

2026-11-11 补齐的原有占位（详见 FEATURE_GAPS 附录 L.4）：
- **首充双倍**：`doubleRewardIdList/NumList` 是首充档总奖励，由
  `nc_handlers._fake_recharge` 按 `recharge.json.bought` 判定首购后替换基础档；
  `limitedRewardIdList`（限时加赠）仍不判定（无官服活动时间依据）。
- **customized_gift 自选**：`Catalog.customized(group_id)` 暴露组配置，
  `feature_pay_gift` 按 `CS_Gift_Buy.params` 折算实际发放量；type=2 英雄卡
  只记录选中 id，人形解锁链路仍未还原。
- **月卡每日奖励**：`daily_awards` / `duration_days` 由 `feature_monthcard`
  落盘并按天补发，本模块只负责提供配置。
- 数值全部来自本地 623 张表快照，官服概率/任务链/充值统计仍未还原。
"""
import gzip
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(HERE, "data", "config_tables.json.gz")

# 单次发放量上限（与 recharge.CAP 同源，防配置表手误写出天文数字）
CAP = 9_999_999

# id 段：皮肤 3xxxxx、宿舍家具 7xxxxx（见 skin / dorm_furniture 表）
SKIN_MIN, SKIN_MAX = 300_000, 400_000
FURNITURE_MIN, FURNITURE_MAX = 700_000, 800_000

KIND_QUARTZ = "quartz"
KIND_GIFT = "gift"
KIND_ITEM_GIFT = "item_gift"
KIND_MONTH_CARD = "month_card"
# 权益型基金（云端探索基金 / 意识升维基金）：payId = activity_explore_fund.senior_price，
# 高级档内容 = 该 fund_id 全部 activity_explore_reward.senior_item 之和。
# 2026-11-24 前这类 payId 只在 pay_product 登记、无奖励定义 → 走 __default__
# 固定货币，玩家买了基金拿到的是 5 种货币而不是「高级检索指令」等本来内容。
KIND_FUND = "fund"
# 战令高级/典藏版、等级直升包（100718/100719/100720）：纯权益型商品。
# 这些 payId 只在 pay_product/pay_sdk 登记名字，无任何奖励定义；权益由
# 33605 Buy → _bp_buy 落 unlockSenior/unlockUltimate + 33609 diff 下发，
# **不经 10103 发货**。若落 __default__ 会发 5 种巨额货币 —— 正是用户
# 「买了战令到账的是货币、不是战令本身」的根因。登记为空 items 的
# KIND_BP，让 _fake_recharge 走「空 rb、零发货」而不是货币兜底。
KIND_BP = "battlepass"


def item_kind(iid):
    """把 itemId 归到「进背包 / 皮肤 / 家具」，决定要不要写 backpack.updates。

    皮肤和家具是**解锁型资产**，不是可计数的背包物品：官服靠
    `rb.newSkinIds` / 皮肤 diff 下发，把它们塞进 resource.backpack.updates
    会让客户端把皮肤显示成一个「数量 1 的材料」。所以奖励弹窗照常展示，
    但背包增量只收 pack 类。
    """
    i = int(iid)
    if SKIN_MIN <= i < SKIN_MAX:
        return "skin"
    if FURNITURE_MIN <= i < FURNITURE_MAX:
        return "furniture"
    return "pack"


def _merge(pairs, out):
    """把 (ids, nums) 两列并进 out；重复 id 累加，负数/0 丢弃。"""
    ids, nums = pairs
    for i, n in zip(ids or [], nums or []):
        try:
            i, n = int(i), int(n)
        except (TypeError, ValueError):
            continue
        if i <= 0 or n <= 0:
            continue
        out[i] = min(CAP, out.get(i, 0) + min(CAP, n))
    return out


def _product(kind, pay_id, items, **extra):
    """规范化商品描述；items 恒为 {int(itemId): int(count)}。"""
    items = {int(k): int(v) for k, v in (items or {}).items()
             if int(k) > 0 and int(v) > 0}
    p = {
        "kind": kind,
        "pay_id": int(pay_id or 0),
        "items": items,
        "pack_items": {k: v for k, v in items.items()
                       if item_kind(k) == "pack"},
        "skins": [k for k in items if item_kind(k) == "skin"],
        "furniture": [k for k in items if item_kind(k) == "furniture"],
    }
    p.update(extra)
    return p


class Catalog:
    """只读商品目录；首次访问才解压（1.6MB gz），进程内缓存。"""

    def __init__(self, path=None):
        self.path = path or CATALOG_PATH
        self._tables = None
        self._by_pay = {}       # str(payId) -> product
        self._by_gift = {}      # str(giftId) -> product
        self._month = {}        # str(payId) -> 月卡配置
        self._recharge = {}     # str(payId) -> 直充配置
        self._known = set()     # pay_product 登记过的所有 payId（含权益型）
        self._stats = {}

    # ------------------------------------------------------------ 加载
    def _load(self):
        if self._tables is not None:
            return self._tables
        try:
            with gzip.open(self.path, "rt", encoding="utf-8") as f:
                self._tables = json.load(f)
        except Exception as e:
            print("[!] 商品目录加载失败（回退 __default__ 兜底）: %s" % e)
            self._tables = {}
        self._index()
        return self._tables

    def table(self, name):
        return self._load().get(name) or {}

    @staticmethod
    def _gift_rows(node):
        """pay_gift 是 {group: {giftId: cfg}}，个别表是 list —— 统一摊平成 cfg 列表。

        标量（params 里的数字、字符串等）直接跳过：早期版本递归到 int 时
        `"awardIds" in node` 会抛 TypeError，整个目录加载失败。
        """
        if isinstance(node, dict):
            if "awardIds" in node or "awardCounts" in node:
                yield node
                return
            for v in node.values():
                for row in Catalog._gift_rows(v):
                    yield row
        elif isinstance(node, list):
            for v in node:
                for row in Catalog._gift_rows(v):
                    yield row

    def _index(self):
        t = self._tables
        gifts = list(self._gift_rows(t.get("pay_gift") or {}))
        # 分组名（补给界面页签）只作展示，不参与发放
        group_names = {}
        for gid, g in (t.get("pay_gift_type") or {}).items():
            if isinstance(g, dict):
                group_names[str(gid)] = str(g.get("name") or g.get("id") or gid)

        for cfg in gifts:
            items = _merge((cfg.get("awardIds"), cfg.get("awardCounts")), {})
            # rewards 字符串（"5002=20|5007=10"）与两列等价，优先两列，缺失时兜底
            if not items and cfg.get("rewards"):
                raw = {}
                for seg in str(cfg["rewards"]).split("|"):
                    if "=" in seg:
                        k, _, v = seg.partition("=")
                        _merge(([k], [v]), raw)
                items = raw
            cost_id = int(cfg.get("costId") or 0)
            is_item_pay = (int(cfg.get("pay_type") or 0) == 2 or cost_id > 0)
            p = _product(
                KIND_ITEM_GIFT if is_item_pay else KIND_GIFT,
                int(cfg.get("payId") or 0), items,
                gift_id=int(cfg.get("id") or 0),
                group=str(cfg.get("group") or ""),
                group_name=group_names.get(str(cfg.get("group") or ""), ""),
                cost={"id": cost_id, "count": int(cfg.get("costCount") or 0)},
                # 限购真值（客户端 PayGiftInfo:IsSoldOut / GetLimitBuyCount）：
                #   times      = 上限次数
                #   limit_type = ShopEnum.eLimitType（0=None,1=Day,2=Week,
                #                3=Month,4=Eternal,801=Subscription,
                #                1001=EternalSubscription；703 为未知新值）
                # 只有 limit_type=4（永久累计）由服务端强制；周期型需要
                # counter(nextExpiredTm) 轮次真值，本模块只透传、不解释。
                times=int(cfg.get("times") or 0),
                limit_type=int(cfg.get("limit_type") or 0),
                # params = customized_gift 组 id 列表（自选礼包），顺序与
                # CS_Gift_Buy.params 一一对应；空列表表示非自选礼包。
                custom_groups=[int(x) for x in (cfg.get("params") or [])
                               if str(x).isdigit()],
                source="pay_gift",
            )
            self._by_gift[str(p["gift_id"])] = p
            if p["pay_id"] > 0 and str(p["pay_id"]) not in self._by_pay:
                self._by_pay[str(p["pay_id"])] = p

        # 自选礼包组（customized_gift）：group_id -> {param1: 可选 itemId,
        # param2: 对应数量, type}。客户端 CS_Gift_Buy.params[i].param 是玩家
        # 从 param1 里选中的 itemId，服务端据此折算实际发放量。
        self._customized = {}
        for k, v in (t.get("customized_gift") or {}).items():
            if isinstance(v, dict):
                self._customized[str(k)] = v

        for pid, cfg in (t.get("pay_recharge") or {}).items():
            if not isinstance(cfg, dict):
                continue
            items = _merge((cfg.get("rewardIdList"), cfg.get("rewardNumList")), {})
            # doubleRewardIdList/NumList = **首充档总奖励**（含基础量），
            # 不是「额外赠送」。首次购买该档用它，之后回到基础 items。
            dbl = _merge((cfg.get("doubleRewardIdList"),
                          cfg.get("doubleRewardNumList")), {})
            self._recharge[str(pid)] = _product(
                KIND_QUARTZ, pid, items, double_items=dbl,
                source="pay_recharge")

        for cfg in (t.get("month_card") or []):
            if not isinstance(cfg, dict):
                continue
            items = _merge((cfg.get("first_award_ids"),
                            cfg.get("first_award_nums")), {})
            for key in ("price", "discount_price"):
                pid = int(cfg.get(key) or 0)
                if not pid:
                    continue
                self._month[str(pid)] = _product(
                    KIND_MONTH_CARD, pid, items,
                    card_id=int(cfg.get("id") or 0),
                    duration_days=int(cfg.get("duration_days") or 0),
                    daily_awards=_merge((cfg.get("daily_award_ids"),
                                         cfg.get("daily_award_nums")), {}),
                    source="month_card.%s" % key)

        # 基金高级档（2026-11-24）：activity_explore_fund 的 senior_price 是
        # payId，真正的「本来内容」在该 fund_id 的 activity_explore_reward.*
        # senior_item（如 3001 高级检索指令）。客户端点「解锁 ¥68」走
        # ReqPay(senior_price) → NCPAY → 20003 → 10103，必须发这些 item 而
        # 不是 __default__ 货币。汇总按 fund_id 分组、重复 id 累加，数值全取
        # 配表（不编造）。普通档 base_item 由 33612 Take 逐档领，不在此处发。
        self._fund = {}
        funds = t.get("activity_explore_fund") or {}
        fund_rows = funds.values() if isinstance(funds, dict) else funds
        rewards = t.get("activity_explore_reward") or {}
        reward_rows = rewards.values() if isinstance(rewards, dict) else rewards
        flat_rewards = []
        for r in reward_rows:
            if isinstance(r, list):
                flat_rewards.extend(x for x in r if isinstance(x, dict))
            elif isinstance(r, dict):
                flat_rewards.append(r)
        for f in fund_rows:
            if not isinstance(f, dict):
                continue
            try:
                fid = int(f.get("fund_id") or 0)
                pid = int(f.get("senior_price") or 0)
            except (TypeError, ValueError):
                continue
            if fid <= 0 or pid <= 0:
                continue
            senior = {}
            for r in flat_rewards:
                try:
                    if int(r.get("fund_id") or 0) != fid:
                        continue
                except (TypeError, ValueError):
                    continue
                _merge((list((r.get("senior_item") or {}).keys()),
                        list((r.get("senior_item") or {}).values())), senior)
            p = _product(KIND_FUND, pid, senior, fund_id=fid,
                         source="activity_explore_fund")
            self._fund[str(pid)] = p
            # payId 唯一；基金走自己的权益内容，不覆盖已索引的礼包/月卡
            if str(pid) not in self._by_pay:
                self._by_pay[str(pid)] = p

        # 战令权益型 payId（2026-11-25）：battlepass_type[*].senior_price /
        # ultimate_price（100718/100719）与等级直升包（100720）都是纯权益，
        # 没有奖励列。全部登记为 KIND_BP、items 为空，使 _fake_recharge
        # 对它们回空 rb、零发货；真正的解锁由 33605 _bp_buy 落盘+33609 下发。
        # 不写死常量：从配置派生所有战令价格 payId，再并入 pay_sdk 里
        # 与战令同批登记的等级包（100720 = sdk_id 37）。
        bp_ids = set()
        for row in (t.get("battlepass_type") or {}).values():
            if not isinstance(row, dict):
                continue
            for key in ("senior_price", "ultimate_price", "supply_price"):
                try:
                    pid = int(row.get(key) or 0)
                except (TypeError, ValueError):
                    continue
                if pid > 0:
                    bp_ids.add(pid)
        # 等级直升包：pay_product name=61415「多信道通行栈升级」——战令
        # 同族权益，按文案 key 反查 payId（配置漂移也不怕，name key 是锚点）。
        BP_LEVEL_NAME_KEY = 61415
        for pid, row in (t.get("pay_product") or {}).items():
            if isinstance(row, dict) and int(row.get("name") or 0) == BP_LEVEL_NAME_KEY:
                try:
                    bp_ids.add(int(pid))
                except (TypeError, ValueError):
                    pass

        self._bp = {}
        for pid in sorted(bp_ids):
            p = _product(KIND_BP, pid, {}, source="battlepass_type")
            self._bp[str(pid)] = p
            if str(pid) not in self._by_pay:
                self._by_pay[str(pid)] = p

        # 623 张表里同时带 payId 与奖励列的是 pay_gift / pay_recharge /
        # month_card / activity_explore_fund（已全部索引）。其余 payId 只在
        # pay_product 里登记价格、没有奖励定义 —— 战令 / 签到等权益型商品
        # 的权益由各自玩法协议发放，不经 10103。
        self._known = {str(k) for k in (t.get("pay_product") or {})}
        self._stats = {
            "gift": len(gifts),
            "pay_recharge": len(self._recharge),
            "month_card": len({p["card_id"] for p in self._month.values()}),
            "fund": len(self._fund),
            "battlepass": len(self._bp),
            "by_pay": len(self._by_pay),
            "known_pay_ids": len(self._known),
        }

    # ------------------------------------------------------------ 查询
    def resolve(self, pay_id):
        """payId(ReqPay 的 productId) -> 商品描述；未命中返回 None。"""
        self._load()
        key = str(int(pay_id or 0))
        # 优先级：月卡 > 礼包 > 直充。同一 payId 理论上唯一，月卡的 price
        # 可能与某个礼包 payId 撞号时以月卡为准（它也带 first_award）。
        for idx in (self._month, self._by_pay, self._recharge):
            if key in idx:
                return dict(idx[key])
        return None

    def gift(self, gift_id):
        """giftId(CS_Gift_Buy.giftId) -> 商品描述；未命中返回 None。"""
        self._load()
        p = self._by_gift.get(str(int(gift_id or 0)))
        return dict(p) if p else None

    def customized(self, group_id):
        """自选组配置；未命中返回 None。"""
        self._load()
        v = self._customized.get(str(group_id))
        return dict(v) if v else None

    def is_known(self, pay_id):
        """payId 在 pay_product 里登记过、但没有奖励定义 → 权益型商品。

        用于日志诊断：这类商品仍会走 __default__ 货币兜底，但日志会明确标出
        「已登记但无奖励定义」，避免用户误以为目录漏了某个品类却无从定位。
        """
        self._load()
        return str(int(pay_id or 0)) in self._known

    def describe(self, pay_id):
        p = self.resolve(pay_id)
        if not p:
            return "未登记商品 payId=%s（走 __default__）" % pay_id
        return "%s payId=%s items=%d种%s" % (
            p["kind"], pay_id, len(p["items"]),
            (" giftId=%s" % p["gift_id"]) if p.get("gift_id") else "")

    def stats(self):
        self._load()
        return dict(self._stats)


# 进程级单例：三服共用一个索引，避免每次购买都解压 1.6MB
_SINGLETON = None


def get_catalog(path=None):
    global _SINGLETON
    if path is not None:
        return Catalog(path)
    if _SINGLETON is None:
        _SINGLETON = Catalog()
    return _SINGLETON


if __name__ == "__main__":
    c = get_catalog()
    print("[stats]", c.stats())
    for pid in (100101, 100001, 100693, 100491, 100309, 999999):
        print(" ", c.describe(pid), "->", (c.resolve(pid) or {}).get("items"))
