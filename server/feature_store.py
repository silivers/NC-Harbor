#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""商店详情 CS_STORE_Detail(30251) -> SC_STORE_Detail(30252)：按 storeId 构造货架。

2026-11-11 真机抓包（补测「石英兑换」页空白）：
  点击补给 > 石英兑换，客户端连发 3 次 `CS_STORE_Detail(storeId=801)`（3B，
  hex `08a106`）；服务端一律回放 `sections.json['30252']` 的静态帧（1035B），
  那帧是 **storeId=704 的 49 个心智碎片货架**。
  客户端 `RechargeShopData:UpdateShopGoodsData` 按本地配置
  `shop_recharge[801]` 的 11 个 goods_shelves 去 `shopDataMsg.data[shelfId]`
  取 purchases / hasDouble / historyPurchases / FreshType —— 取到的是 704 货架，
  字段语义全错，页面渲染不出来，表现为整页空白。

修法：按请求 storeId 从**本地配置快照** `server/data/config_tables.json.gz`
  · shop_recharge[storeId]  → 货架清单（goods_shelves / pay_id / order / times）
  · pay_recharge[pay_id]    → 实际商品内容（rewardIdList / rewardNumList）
  · store_bought.json       → 已购次数（限购/库存，write_handlers 30253 落盘）
  · recharge.json           → 是否首购（hasDouble，配合首充双倍）
动态构造 CommonStore 下发；未收录的 storeId 回退静态帧并**只改 storeId**，
绝不比原来更差。

`build_shelf()` 同时供 `write_handlers._store_purchase` 回填 30254 的 data，
使购买后「已购/限购」状态即时可见（库存/限购闭环）。

2026-11-13 补：资源商店（`shop_resource`）不在本地 623 张配置快照里，
官服 30252 抓包也只覆盖 11 个 `shop_normal` 店。这些店的**快购条目**
真值在客户端反编译 `Game.Shop.ShopEnum.lua :: eQuickBuy`，见
`QUICK_BUY_GOODS`；家具币快购（301/3）就是「买了兑换不了」的断点。
"""
import gzip
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402
from google.protobuf import json_format  # noqa: E402

CS_STORE_DETAIL = 30251
SC_STORE_DETAIL = 30252

_TABLES = None


def _tables():
    global _TABLES
    if _TABLES is None:
        p = os.path.join(HERE, "data", "config_tables.json.gz")
        with gzip.open(p, "rt", encoding="utf-8") as f:
            d = json.load(f)
        _TABLES = d.get("tables", d)
    return _TABLES


# ---- 官方货架真值 overlay（2026-11-12 官服抓包逐帧解码 30252）----
# 覆盖全部 11 店：101/108/114/115/116/117/119/403/704/705/801。
# 每行已含 shelfId/itemId/itemNum/payType/discount/FreshType，
# 与客户端 shop_normal[storeId] 下标逐店对齐（0 号"整套购买"官方也不下发）。
# 旧的"只认 shop_recharge(801) + 其余回 704 静态帧"会让家具/时装店整页 SOLD OUT
# （shelfId 与 shop_normal 错位）→ 本文件现统一走 overlay。
#
# 2026-11-16：overlay 落地入库为 ``data/store_shelves.json``（30KB / 11 店 / 220 货架）。
# 原因：``captures/`` 整体在 .gitignore 里，而本模块**硬依赖**这份数据 —— 换机、
# ``git clean -xfd``、重装后 captures 一没，11 家店就整页变空，且官服已停无法重抓。
# 所以读取顺序固定为「先 data/（入库）→ 再 captures/（抓包原始件）」；两份都在时以
# 入库副本为准，``对应检查`` 断言二者内容一致，防静默漂移。
_OVERLAY = None


def _overlay():
    global _OVERLAY
    if _OVERLAY is None:
        _OVERLAY = {}
        # (路径, 取哪一层)：入库副本多包一层 "stores"，抓包原始件直接是店表。
        cands = [
            (os.path.join(HERE, "data", "store_shelves.json"), "stores"),
            (os.path.join(HERE, "captures", "official_store_20261112.json"), None),
        ]
        for path, wrap in cands:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
            except Exception as e:
                print("[!] 商店货架数据读取失败 %s: %s" % (path, e))
                continue
            _OVERLAY = (d.get(wrap) if wrap else d) or {}
            break
    return _OVERLAY


# ---- 资源商店「快购」货架真值（客户端 ShopEnum.eQuickBuy）----
# 证据（analysis/luascripts_dec/，均为反编译后的客户端源码，非推测）：
#   Game.Shop.ShopEnum.lua:70-131  eQuickBuy 逐条给出 shopId / shelfId / resourceIds；
#   Consts.ItemConsts.lua          DormCoin=1018 / SkinTicket=1020 / SkinUpTicket=1068；
#   LuaConfigs.game_config.lua:257 factoryEnergyItemId=1201；
#   Game.QuickPurchaseBox.New_UIQuickPurchaseBox.lua:703 `_ConvertCoinAndBuy`
#     取 shopData.shopGoodsDic[shelfId]，按 `needItemNum = ceil(缺额 / itemNum)`
#     发 CS_STORE_Purchase(shopId, shelfId, needItemNum)，回调里再执行 buyFunc()；
#   Game.Shop.ShopNetworkCtrl.lua:64 `SC_STORE_Purchase` 第一行就 HandleDiff。
# resourceIds 链尾即本次购买要兑换到的道具。本地 623 表缺 `shop_resource`
# （该 Lua 配置是字节码、未反编译），官服抓包也没覆盖 301/203，
# 所以**产出数量 itemNum 无法从配置折算**：离线单机按 §QUICK_BUY_FLOOR
# 一次性把余额补到道具持有上限，保证 buyFunc() 的余额校验一定通过。
# ⚠️ 这是离线近似（🟡），不是官方数值，勿当成官服抓包真值。
#
# 刻意排除 (301,1) stamina→1007 密钥：1007 是 auto-generate resource（ARG），
# 客户端 `__GetItemCount` 走 `allEffectorData:GetCurrentARGNum`，且
# `live_state.py` 独占 10005/30302 的密钥覆盖逻辑，塞背包会双份打架。
QUICK_BUY_GOODS = {
    (301, 2): 1201,   # factoryEnergy 工厂能量
    (301, 3): 1018,   # dormCoin 家具币   ★ 家具采购快购兑换
    (203, 6): 1020,   # skinTicket 时装兑换券
    (203, 16): 1068,  # skinUpTicket 时装升级券
}
# item[1018].holdlimit = 9999999，与项目既有「货币刷满」口径一致。
QUICK_BUY_FLOOR = 9999999

# ---- 203「常驻物资」：只有快购货架有真值 ----
# shop[203].shop_type=1（Normal），但 shop_normal[203] 的 21 条**只有**
# page/order/times，没有 itemId —— Normal 店的商品只能由服务端 data 给出。
# 全库唯一能查到 203 商品真值的是客户端 ShopEnum.eQuickBuy（上方
# QUICK_BUY_GOODS）：(203,6)=SkinTicket 1020 / (203,16)=SkinUpTicket 1068。
# 官服从未抓过 203 的 30252（历史流量只有本服的 5B 空包），其余 19 个货架
# 没有真值 → 一律不下发，绝不编造。payType=1002 石英砂与同组 204 一致，
# 其 item_currency 在客户端可查；itemNum=1 为保守下限（🟡 非官服数值）。
NORMAL_QUICK_BUY_STORES = {203: (6, 16)}
NORMAL_QUICK_BUY_PAY_TYPE = 1002


def _build_normal_quick_shelf(ctx, store_id, shelf_id):
    """203 快购货架；非快购架返回 None（保持诚实边界）。"""
    if int(store_id) not in NORMAL_QUICK_BUY_STORES:
        return None
    if int(shelf_id) not in NORMAL_QUICK_BUY_STORES[int(store_id)]:
        return None
    item = quick_buy_item(store_id, shelf_id)
    if item is None:
        return None
    b = _bought(ctx).get("%d:%d" % (int(store_id), int(shelf_id)), {})
    total = int(b.get("total", 0))
    return {
        "shelfId": int(shelf_id),
        "itemId": int(item),
        "itemNum": 1,
        "payType": NORMAL_QUICK_BUY_PAY_TYPE,
        "discount": 100,
        "FreshType": 0,
        "purchases": total,
        "historyPurchases": total,
        "order": int(shelf_id),
    }


def quick_buy_item(store_id, shelf_id):
    """(storeId, shelfId) 是否资源快购；是则返回目标 itemId，否则 None。"""
    try:
        return QUICK_BUY_GOODS.get((int(store_id), int(shelf_id)))
    except (TypeError, ValueError):
        return None


def _is_refresh_shop(store_id):
    """该商店在客户端是否走「刷新」组件（货架由服务端下发 + 挂 refreshComp）。

    ★ 判定必须以 **客户端选数据类的口径** 为准，而不是单一配置字段：
    `ShopController:ReqShopDetail` 用 `shopDataClasses[shopCfg.shop_type]`，
    `shop_type=10 (ResourceRefresh)` → `ResourceRefreshShopData`，其 ctor
    固定 `AddShopDataComp(timeLimit)` + `AddShopDataComp(refresh)`。

    只看 `isRefreshShop` 会漏掉 2064/2065（心智扩容商店：shop_type=10 但
    isRefreshShop=false）。这两家一旦 30252 不带 `freeFreshTm`，客户端
    `ShopData_refreshComp:UpdateShopDataComp` 会走「没有 serverData」分支去查
    counter 表（本服没有 CounterModuleStoreSystemReset）→
    `error("Cant get refrshTm")` + `freeFreshTm` 保持 nil →
    `GetRemainAutoRefreshTime()` 的 nil 运算打断交互层。
    真机表现：心智扩容页能打开，但兑换/购买点了没反应（「对换不了碎片」）。
    """
    cfg = (_tables().get("shop") or {}).get(str(int(store_id))) or {}
    if cfg.get("isRefreshShop"):
        return True
    # 10 = ShopEnum.eShopType.ResourceRefresh（客户端同类挂 refreshComp）
    return int(cfg.get("shop_type") or 0) == 10


# ---- 刷新型商店货架（`shop_resource` 真值）----
# 1002 故障协议区 / 1004 漏洞排查区 / 703 / 1005… 走
# `ShopEnum.eShopType.ResourceRefresh`（shop_type=10），客户端
# `Game.Shop.Data.ResourceShopData:UpdateShopGoodsData` 的渲染流程是：
#
#   local cfg = ConfigData.shop_resource[self.shopId]
#   for shelfId, data in pairs(cfg) do                     -- shelfId = 配置的键
#     if CheckCondition.CheckLua(data.pre_condition, …) then
#       serverData = shopDataMsg.data[shelfId]             -- 用同一个键取服务端数据
#       … purchases / hasDouble / historyPurchases …
#
# 即 **货架清单完全由客户端配置驱动**，服务端只负责补 `purchases` 三件套；
# 但 `ShopDataBase:UpdateShopGoodsData` 的基类分支会把 `data[shelfId]` 为空的
# 货架**删掉**（`self.shopGoodsDic[shelfId] = nil`）—— 1002/1004 用的正是被
# `ResourceShopData` 重写的版本，所以下发空包时仍会按配置自建。真正让页面
# 空掉的是**根本没有这一帧**（`ReqShopDetail` 里 `args.Count == 0` 直接 error）。
#
# 2026-11-16：`shop_resource` 原先不在本地 623 张配置快照里（该 Lua 是字节码、
# 批量反编译失败），本次补进快照（624 张）。服务端据此下发真实货架，
# 购买页的 `purchases` 回显与 30253 落盘闭环才成立。
def _resource_rows(store_id):
    """`shop_resource[storeId]` 归一化成 {shelfId: 配置}。

    两种写法都存在：顺序数组（`{ {itemId=…}, {goods_shelves=2,…} }`，第一条
    省掉 `goods_shelves`，语义上等于下标 1）与显式键（`[19] = {…}`，1004 的
    1-8 是顺序、19-35 是显式键）。缺 `goods_shelves` 时一律按 1-based 下标补，
    与客户端 `pairs()` 拿到的键一致。
    """
    raw = (_tables().get("shop_resource") or {}).get(str(int(store_id)))
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and str(k).isdigit():
                out[int(k)] = v
        return out
    if isinstance(raw, list):
        for i, v in enumerate(raw):
            if not isinstance(v, dict):
                continue
            sid = int(v.get("goods_shelves") or (i + 1))
            out[sid] = v
    return out


def _build_resource_shelf(ctx, store_id, shelf_id, row):
    """刷新型商店单个货架的 CommonStoreShelf。

    ResourceRefresh 的客户端分支（`m_HandleDifferData`）只从服务端读
    `purchases / hasDouble / historyPurchases`，itemId/itemNum/payType 一律以
    **本地配置为准**；这里仍把真值带上，因为 30253 发货链路
    （`write_handlers._store_purchase`）靠 build_shelf 拿 itemId × itemNum。
    FreshType 给 0：该分支不看它，给了反而会被当成限购类型解析。
    """
    iid = int(row.get("itemId") or 0)
    if iid <= 0:
        return None
    nums = row.get("itemNums") or []
    b = _bought(ctx).get("%d:%d" % (int(store_id), int(shelf_id)), {})
    total = int(b.get("total", 0))
    return {
        "shelfId": int(shelf_id),
        "itemId": iid,
        "itemNum": int(nums[0]) if nums else 1,
        "payType": int(row.get("currencyId") or 0),
        "discount": 100,
        "FreshType": 0,
        "purchases": total,
        "historyPurchases": total,
        "hasDouble": False,
        "order": int(row.get("order") or shelf_id),
    }


# ---- 204「标准购置区」货架（离线合成，非官服真值 🟡）----
# 204 是 `ShopEnum.eShopType.Random`（shop_type=2），客户端对它的处理
# （`ShopGoodData:m_HandleDifferData`）是 **完全不读任何本地配置**：
#     self.isLimit = true; self.limitType = Eternal; self.limitTime = 1
#     self.isSoldOut = 0 < self.purchases
# 也就是说货架内容、数量、货币全部由服务端说了算，客户端只负责按
# `itemId` 去 `ConfigData.item` 取图标/名字、按 `payType` 去
# `ConfigData.item_currency` 算价格（`m_HandleCurrency`）。
#
# 官服从未抓过 204 的 30252（本地 10363 帧全是本服回的，且 data 全空；
# 官服期 10-09~11-13 的抓包一帧都没有），因此**没有官方真值可抄**。
# 合成依据（都是可查的官方静态配置，不是拍脑袋）：
#   · `shop[204].name = 2465` → locale_text「标准购置区」
#   · `shop[204].refreshCostId = 1002` → `item[1002].name = 344062`「石英砂」
#   · `shop_classification[7].sub_ids = [204,1003,1002,1004,206]`，
#     name=117630「特供物资」—— 与 1002 故障协议区 / 1004 漏洞排查区同组
#   · 同组 1002/1004 的货架（`shop_resource` 真值）全是 25xx 芯片 + 18xx 材料
# 故 204 取「同组商品池 + 石英砂结算」，8 个槽位对应 `refresh_times=[1,2,5]`
# 的三档免费/付费刷新节奏。⚠️ 商品组合与槽位数是离线近似，不是官服数值。
SYNTHETIC_RANDOM_STORES = {
    # storeId -> [(shelfId, itemId, itemNum, payType, order), …]
    204: [
        (1, 2511, 1, 1002, 1),
        (2, 2512, 1, 1002, 2),
        (3, 2508, 1, 1002, 3),
        (4, 2519, 1, 1002, 4),
        (5, 2534, 1, 1002, 5),
        (6, 2536, 1, 1002, 6),
        (7, 1821, 2, 1002, 7),
        (8, 1822, 2, 1002, 8),
    ],
}


def _build_synthetic_shelf(ctx, store_id, shelf_id):
    """204 等随机商店的合成货架；不在表里返回 None。"""
    for sid, item, num, pay, order in SYNTHETIC_RANDOM_STORES.get(int(store_id)) or ():
        if sid != int(shelf_id):
            continue
        b = _bought(ctx).get("%d:%d" % (int(store_id), int(shelf_id)), {})
        total = int(b.get("total", 0))
        return {
            "shelfId": int(sid),
            "itemId": int(item),
            "itemNum": int(num),
            "payType": int(pay),
            "discount": 100,
            "FreshType": 0,
            "purchases": total,
            "historyPurchases": total,
            "order": int(order),
        }
    return None


def _store_out(sid, shelves):
    """SC_STORE_Detail.data 的统一出口。

    ★ 刷新型商店（204 标准购置区 / 1002 / 1004）**必须**带未来 `freeFreshTm`。
    客户端 `ShopData_refreshComp:UpdateShopDataComp` 只在 `0 < freeFreshTm` 时
    走正常分支；给 0（protobuf 默认值，线上等于不发）会让 `shopData.freeFreshTm`
    保持 nil，紧接着 `GetRemainAutoRefreshTime()` 做 `nil - timestamp` 抛 Lua
    error，把 UIShop 的交互层整个打断。
    真机表现（2026-11-16 复现）：进「特供物资 > 标准购置区」整页空白，
    点「返回」退不出去、左栏其它分类点了没反应、补给包里买不了东西 ——
    全是这一个 nil 引起的，与商店数据本身无关。
    """
    out = {"storeId": int(sid), "data": shelves,
           "freshCount": 0, "freeFreshTm": 0}
    if _is_refresh_shop(sid):
        try:
            from config_adapter import _future_epoch
            out["freeFreshTm"] = _future_epoch()
        except Exception:
            import time
            out["freeFreshTm"] = int(time.time()) + 7 * 24 * 3600
    return out


def _bought(ctx):
    try:
        return ctx.store.load("store_bought") or {}
    except Exception:
        return {}


def _is_first_buy(ctx, pay_id):
    """该 payId 是否从未买过（客户端据此显示首充双倍标）。"""
    try:
        grants = (ctx.store.load("recharge") or {}).get("grants") or []
        return not any(str(g.get("goodId")) == str(pay_id) for g in grants)
    except Exception:
        return True


def _grant_count(ctx, pay_id):
    """该 payId 在充值账本里的购买次数（直充类限购的唯一真相源）。

    石英兑换的货架是**付钱直充**，走 20003/10105 → 10103，**不走 30253**，
    所以 `store_bought` 永远是 0；限购必须从 `recharge.json.grants` 数。
    """
    try:
        grants = (ctx.store.load("recharge") or {}).get("grants") or []
    except Exception:
        return 0
    return sum(1 for g in grants if str(g.get("goodId")) == str(pay_id))


# ---- 商店限购解析（BUG-07 / P0-02）----
# 铁律：**映射不确定时一律放行（fail-open）**，绝不猜下标把正常购买拒掉。
# 真机已证 BUG-07：限购只靠客户端 UI 拦；但 11 个 overlay 店货架不带 `times`，
# `FreshType/purchases` 只是客户端售罄显示，不能反推服务端限次。下表映射来源
# 由经济复核实测（见 PLAYABLE_SERVER_ROADMAP §6.2）：
#   · 801  → shop_recharge[801]，按 goods_shelves==shelfId 命中，用 times/limit_type；
#   · 704  → shop_normal[704] 按「位置 = shelfId-1」取行（原始 Lua 是数组，
#            gz 快照写成 1-based 数字键，这里统一归一化成 0-based 列表）；
#   · 101/114/115/116 → shop_normal[store] 逐行校验 order==shelfId 后才启用；
#   · 403  → 本地无 shop_normal 配置 → 登记审计但**不限购、不猜下标**；
#   · 其余/overlay → 无可靠 times 真值 → 不限购。
class LimitRule(object):
    """一次商店购买的限购规则。

    `binding`（=verified 且 times>0）为真才允许服务端拒单；times<=0 表示
    「不限购」（含映射缺失、配置无 times、403 审计三种情形），必须放行。
    """
    __slots__ = ("store_id", "shelf_id", "times", "limit_type",
                 "source", "verified", "note")

    def __init__(self, store_id, shelf_id, times=0, limit_type=0,
                 source="none", verified=False, note=""):
        self.store_id = int(store_id)
        self.shelf_id = int(shelf_id)
        self.times = max(0, int(times or 0))
        self.limit_type = int(limit_type or 0)
        self.source = source
        self.verified = bool(verified)
        self.note = note

    @property
    def binding(self):
        """是否可用于服务端拒单（未正向确认映射时绝不拒单）。"""
        return self.verified and self.times > 0

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}

    def __repr__(self):
        return ("LimitRule(store=%d shelf=%d times=%d type=%d src=%s verified=%s)"
                % (self.store_id, self.shelf_id, self.times, self.limit_type,
                   self.source, self.verified))


class StoreLimitResolver(object):
    """把 (store_id, shelf_id) 解析成 LimitRule（BUG-07 / P0-02）。

    任何一步拿不到可靠配置行，都返回一个 `binding=False` 的规则（不限购），
    而不是猜一个下标去拒单。调用方据此在 `store_bought` 自增前做校验。
    """

    _RECHARGE_STORES = (801,)
    _NORMAL_INDEX_STORES = (704,)
    _NORMAL_ORDER_STORES = (101, 114, 115, 116)
    _AUDIT_ONLY_STORES = (403,)

    @classmethod
    def resolve(cls, store_id, shelf_id):
        sid = int(store_id or 0)
        sh = int(shelf_id or 0)
        if sid <= 0 or sh <= 0:
            return LimitRule(sid, sh, note="非法 storeId/shelfId，不限购")
        if sid in cls._RECHARGE_STORES:
            return cls._from_shop_recharge(sid, sh)
        if sid in cls._AUDIT_ONLY_STORES:
            return LimitRule(sid, sh, source="audit-only", verified=False,
                             note="403 无 shop_normal 配置，登记审计但不限购、不猜下标")
        if sid in cls._NORMAL_INDEX_STORES:
            return cls._from_shop_normal_index(sid, sh)
        if sid in cls._NORMAL_ORDER_STORES:
            return cls._from_shop_normal_order(sid, sh)
        # 其余店（含 11 个 overlay 店 108/117/119/705…）没有可靠 times 真值；
        # overlay 的 FreshType/purchases 只用于客户端售罄显示，不能反推限次。
        return LimitRule(sid, sh, source="unmapped", verified=False,
                         note="未登记映射/overlay 无 times，fail-open 不限购")

    @staticmethod
    def _from_shop_recharge(sid, sh):
        rows = (_tables().get("shop_recharge") or {}).get(str(sid))
        if not isinstance(rows, list):
            return LimitRule(sid, sh, source="shop_recharge",
                             note="shop_recharge 缺表，不限购")
        for r in rows:
            if not isinstance(r, dict):
                continue
            if int(r.get("goods_shelves") or 0) != sh:
                continue
            return LimitRule(sid, sh, times=r.get("times"),
                             limit_type=r.get("limit_type"),
                             source="shop_recharge", verified=True,
                             note="shop_recharge goods_shelves==shelfId 命中")
        return LimitRule(sid, sh, source="shop_recharge",
                         note="shop_recharge 无该货架行，不限购")

    @staticmethod
    def _normal_rows(sid):
        """shop_normal[sid] 归一化为 0-based 字典行列表。

        原始 Lua 是顺序数组；gz 快照把它写成以 1-based 下标为键的 dict，并
        混入表级 meta（order/page/times/showdiscount…）。这里只取**纯数字键**
        按数值排序还原数组，忽略 meta，避免把表级 times 误当某货架的限次。
        """
        raw = (_tables().get("shop_normal") or {}).get(str(int(sid)))
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        if isinstance(raw, dict):
            out = []
            for k in sorted(int(k) for k in raw if str(k).isdigit()):
                v = raw[str(k)]
                if isinstance(v, dict):
                    out.append(v)
            return out
        return []

    @classmethod
    def _from_shop_normal_index(cls, sid, sh):
        rows = cls._normal_rows(sid)
        idx = sh - 1
        if idx < 0 or idx >= len(rows):
            return LimitRule(sid, sh, source="shop_normal",
                             note="shop_normal 无 shelfId-1 位置，不限购")
        row = rows[idx]
        return LimitRule(sid, sh, times=row.get("times"),
                         limit_type=row.get("limit_type"),
                         source="shop_normal", verified=True,
                         note="shop_normal[shelfId-1] 命中")

    @classmethod
    def _from_shop_normal_order(cls, sid, sh):
        rows = cls._normal_rows(sid)
        for idx, row in enumerate(rows):
            # 首行常省略 order（语义 = 1），与客户端 pairs() 下标一致
            order = int(row.get("order") or (idx + 1))
            if order != sh:
                continue
            return LimitRule(sid, sh, times=row.get("times"),
                             limit_type=row.get("limit_type"),
                             source="shop_normal", verified=True,
                             note="shop_normal order==shelfId 命中")
        return LimitRule(sid, sh, source="shop_normal",
                         note="shop_normal 无 order==shelfId 行，不限购")


def build_shelf(ctx, store_id, shelf_id):
    """单个货架的 CommonStoreShelf 字典；未知货架返回 None。

    优先用官服抓包真值 overlay（11 店全覆盖，字段与 shop_normal 下标对齐）；
    仅当 storeId 不在 overlay 时才回落旧 shop_recharge(801) 配置逻辑。
    overlay 已带正确的 FreshType（家具/时装店不再整页 SOLD OUT），直接透传，
    绝不改写成 0（否则 704 时装店会被判整页售罄）。
    """
    ov = _overlay().get(str(store_id)) or _overlay().get(int(store_id))
    if ov:
        shelves = ov.get("shelves") or {}
        sh = shelves.get(str(shelf_id)) or shelves.get(int(shelf_id))
        if sh is not None:
            s = dict(sh)
            b = _bought(ctx).get("%d:%d" % (int(store_id), int(shelf_id)), {})
            total = int(b.get("total", 0))
            s["purchases"] = total
            s["historyPurchases"] = total
            s.setdefault("order", int(s.get("shelfId") or shelf_id))
            return s
    # 随机商店（204 标准购置区）：服务端独家决定货架，无本地配置可依
    s = _build_synthetic_shelf(ctx, store_id, shelf_id)
    if s is not None:
        return s
    # 203「常驻物资」：shop_normal 只给骨架，商品真值走 eQuickBuy 快购映射
    s = _build_normal_quick_shelf(ctx, store_id, shelf_id)
    if s is not None:
        return s
    # 刷新型商店（1002 故障协议区 / 1004 漏洞排查区…）：`shop_resource` 真值
    rows = _resource_rows(store_id)
    if rows:
        row = rows.get(int(shelf_id))
        if row is not None:
            s = _build_resource_shelf(ctx, store_id, shelf_id, row)
            if s is not None:
                return s
    # 兜底：旧 shop_recharge(801) 配置路径
    rows = (_tables().get("shop_recharge") or {}).get(str(store_id))
    if not isinstance(rows, list):
        return None
    for r in rows:
        if int(r.get("goods_shelves") or 0) != int(shelf_id):
            continue
        pay_id = str(r.get("pay_id") or "")
        pr = (_tables().get("pay_recharge") or {}).get(pay_id) or {}
        ids = pr.get("rewardIdList") or [1000]
        nums = pr.get("rewardNumList") or [1]
        times = int(r.get("times") or 0)
        limit_type = int(r.get("limit_type") or 0)
        b = _bought(ctx).get("%d:%d" % (int(store_id), int(shelf_id)), {})
        # 限购货架：直充次数（账本）优先，其次才是 30253 落盘的商店购买次数
        total = int(b.get("total", 0))
        if times > 0:
            total = max(total, _grant_count(ctx, pay_id))
        return {
            "shelfId": int(shelf_id),
            "itemId": int(ids[0]) if ids else 1000,
            "itemNum": int(nums[0]) if nums else 1,
            "payType": 0,
            "discount": 100,
            # times=0 → 不限购 → FreshType 必须为 0（eLimitType.None），
            # 否则客户端按 limitTime=0 判售罄。
            "FreshType": limit_type if times > 0 else 0,
            "purchases": total,
            "historyPurchases": total,
            "hasDouble": _is_first_buy(ctx, pay_id),
            "order": int(r.get("order") or shelf_id),
        }
    return None


def build_store(ctx, store_id):
    """构造 CommonStore（可直接 ParseDict 进 SC_STORE_Detail.data）。

    统一走官服 overlay：11 店货架 1:1 对齐客户端 shop_normal[storeId]，
    家具/时装店不再整页 SOLD OUT。purchases 动态取自 store_bought（限购/已购回显）。
    """
    sid = int(store_id)
    ov = _overlay().get(str(sid))
    if ov:
        shelves = {}
        for k, v in (ov.get("shelves") or {}).items():
            s = dict(v)
            b = _bought(ctx).get("%d:%s" % (sid, k), {})
            total = int(b.get("total", 0))
            s["purchases"] = total
            s["historyPurchases"] = total
            s.setdefault("order", int(s.get("shelfId") or k))
            shelves[k] = s
        return _store_out(sid, shelves)
    # 随机商店（204）：按合成表整店下发
    if SYNTHETIC_RANDOM_STORES.get(sid):
        shelves = {}
        for shelf_id, _item, _num, _pay, _order in SYNTHETIC_RANDOM_STORES[sid]:
            s = _build_synthetic_shelf(ctx, sid, shelf_id)
            if s:
                shelves[str(shelf_id)] = s
        return _store_out(sid, shelves)
    # 刷新型商店（1002 / 1004 / 703 / 1005…）：按 `shop_resource` 真值整店下发
    rows = _resource_rows(sid)
    if rows:
        shelves = {}
        for shelf_id, row in rows.items():
            s = _build_resource_shelf(ctx, sid, shelf_id, row)
            if s:
                shelves[str(shelf_id)] = s
        if shelves:
            return _store_out(sid, shelves)
    # 203「常驻物资」：只下发 eQuickBuy 有真值的 2 个货架（其余 19 个不编造）
    if int(sid) in NORMAL_QUICK_BUY_STORES:
        shelves = {}
        for shelf_id in NORMAL_QUICK_BUY_STORES[int(sid)]:
            s = _build_normal_quick_shelf(ctx, sid, shelf_id)
            if s:
                shelves[str(shelf_id)] = s
        if shelves:
            return _store_out(sid, shelves)
    # 兜底：旧 shop_recharge(801) 配置路径
    rows = (_tables().get("shop_recharge") or {}).get(str(sid))
    shelves = {}
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, dict):
                continue
            s = build_shelf(ctx, sid, int(r.get("goods_shelves") or 0))
            if s:
                shelves[str(s["shelfId"])] = s
    if shelves:
        return _store_out(sid, shelves)
    # 未收录商店（如家具主题店 301，本地快照缺 shop_normal[301] 货架）：
    # 客户端靠本地配置仍能渲染商品，但 30252 的 data 全空会让
    # `shopDataMsg.data[shelfId]` 为 nil → 购买后「已购/限购」不刷新。
    # 至少把已购过的货架回带，保证状态可见（宁可少，也不留 nil）。
    known = {}
    for k, v in (_bought(ctx) or {}).items():
        try:
            sid_s, shelf_s = str(k).split(":", 1)
            if int(sid_s) != sid:
                continue
            sh_id = int(shelf_s)
        except (TypeError, ValueError):
            continue
        total = int(v.get("total", 0)) if isinstance(v, dict) else 0
        known[str(sh_id)] = {"shelfId": sh_id, "purchases": total,
                             "historyPurchases": total, "order": sh_id}
    return _store_out(sid, known)


def _store_detail(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sid = int(getattr(req, "storeId", 0) or 0)
    if sid <= 0:
        return None
    store = build_store(ctx, sid)
    fill = {"ret": 0, "data": store}

    def _fill(m):
        json_format.ParseDict(fill, m, ignore_unknown_fields=True)

    ack, _ = Response.build(SC_STORE_DETAIL, fill=_fill)
    if ack is None:
        return None
    ctx.log("商店详情 storeId=%d 货架=%d 个（按配置表构造）"
            % (sid, len(store["data"])))
    return [ctx.emit(SC_STORE_DETAIL, ack, "store_detail")]


def register_all():
    REGISTRY.register(Feature(
        "store_detail", [CS_STORE_DETAIL], "store", "P2", _store_detail,
        shape_from="config:shop_recharge + pay_recharge + store_bought"))


register_all()
