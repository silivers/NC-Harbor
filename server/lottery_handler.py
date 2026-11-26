#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LOTTERY 抽卡本地演算 handler —— B 方案首个落地实例。

路由：
  CS_LOTTERY_ExecOnce(30051)         -> SC_LOTTERY_ExecOnce(30052)         单抽
  CS_LOTTERY_ExecTen(30053)          -> SC_LOTTERY_ExecTen(30054)          十连
  CS_LOTTERY_ExecOnceSpecial(30056)  -> SC_LOTTERY_ExecOnceSpecial(30057)  特殊单抽（第三档券）
  CS_LOTTERY_Detail(30058)           -> SC_LOTTERY_Detail(30059)           抽卡详情页
  CS_LOTTERY_CustomisedQtt(30065)    -> SC_LOTTERY_CustomisedQtt(30066)    自定义数量抽

实现：用 calc/ 的配置表 + 确定性 PRNG 构造 SC 响应 proto 字节。

## 抽到的东西怎么入包（2026-11-08 修）

客户端 `Game.Lottery.LotteryNetworkCtrl:OnRecvExecTen` 同时消费两个东西：

    cs_WaitNetworkResponse:AddWaitData(..., msg.elem)            -- 展示用
    cs_WaitNetworkResponse:AddWaitData(..., msg.syncUpdateDiff)  -- 入包用
    NetworkManager:HandleDiff(msg.syncUpdateDiff)

也就是说「抽到的东西进背包」靠的不是 elem，而是随应答下发的
`syncUpdateDiff.resource.backpack.updates`。此前只填 elem、不填 diff，
结果抽完背包纹丝不动（只有界面上的卡片）。

同时 `elem.item` 必须是**真实 item id**（`ConfigData.item` 能查到），
否则 `GenLtrResult` 会 `error("Can't find item, id = ...")`；
reward_id → item id 的映射见 `gacha_rewards.py`。

⚠️ 诚实声明：本 handler 用**本地替代**概率演算抽卡结果（未还原官方档位概率），
并非官方抽卡算法。卡池/档位/物品 id 取自真实配置，概率不是。见 边界说明。
"""
import os
import time
from nc_registry import REG
from sc_build import build_sc
from google.protobuf import json_format
from calc.gacha import draw as gacha_draw
from calc.config_table import load_table, ConfigTableError
import gacha_rewards as GR

HERE = os.path.dirname(os.path.abspath(__file__))
POOLS_PATH = os.path.join(HERE, "calc", "gacha_pools.json")

_CFG_CACHE = {}


def _get_table():
    """懒加载并缓存配置表；缺失/非法时回退为空池（抽卡返回空结果）。"""
    if "table" not in _CFG_CACHE:
        try:
            _CFG_CACHE["table"] = load_table(POOLS_PATH)
        except ConfigTableError:
            _CFG_CACHE["table"] = {"pools": {}}
    return _CFG_CACHE["table"]


# syncUpdateDiff 里各分片的字段号（见 proto SyncUpdateDiff / PITFALLS J2）
DIFF_FLAG_RESOURCE = 16
DIFF_FLAG_LOTTERY = 23


def _attach_rewards(fill, elems, live, cost_id=None, cost_num=0, pool_id=None):
    """把抽到的物品写进背包（落盘）并挂到应答的 syncUpdateDiff 上。

    顺序很重要：**先落盘再构造 diff** —— diff 里的 count 必须是累加后的终值，
    否则客户端会用旧值覆盖服务端刚写的新值。

    抽卡券也一起扣：客户端不会本地扣（服务端权威），只发 elem 不扣券会导致
    无限抽卡且券数永远不变。

    `pool_id` 非空时再挂 `syncUpdateDiff.lottery`（官服 30052/30054 实采形状）：
      - update[pool] = LotteryStatistic（total / dayNum / norUp / pt ...），
        数值由 `live_state.add_draw()` 落盘派生，不是照抄官服账号数值；
      - recordUpdates 只回本次抽到的物品（官服回的是账号历史 20 条，
        本地没有历史记录服务，这里按本地状态派生）；
      - flag[23] 必须置上，否则客户端 HandleDiff 不会消费这个分片。
    """
    if live is None:
        return fill
    touched = []
    try:
        if cost_id and cost_num > 0:
            if live.add_item(int(cost_id), -int(cost_num)):
                touched.append(int(cost_id))
        pairs = [(int(e["item"]), int(e["num"])) for e in (elems or [])
                 if int(e.get("item") or 0) > 0]
        if pairs:
            touched.extend(live.add_items(pairs))       # 落盘 resource.json
    except Exception as e:
        print("[!] 抽卡入包失败: %s" % e)
        return fill
    touched = [i for i in dict.fromkeys(touched) if i > 0]
    if not touched:
        return fill
    bp = live.res["backpack"]
    updates = {}
    for iid in touched:
        it = bp.get(str(iid)) or {}
        node = {"id": int(it.get("id") or iid), "count": int(it.get("count") or 0)}
        if it.get("sheet"):
            node["sheet"] = int(it["sheet"])
        updates[str(iid)] = node
    diff = fill.setdefault("syncUpdateDiff", {})
    diff["resource"] = {"backpack": {"updates": updates}}
    flags = {str(DIFF_FLAG_RESOURCE): True}
    if pool_id and live is not None:
        try:
            stat = live.add_draw(pool_id, len(elems or []))
            flags[str(DIFF_FLAG_LOTTERY)] = True
            now = int(time.time())
            rec_updates = [
                {"ts": str(now), "poolId": int(pool_id),
                 "itemId": int(e["item"]), "way": 2, "transform": False}
                for e in (elems or []) if int(e.get("item") or 0) > 0
            ]
            diff["lottery"] = {
                "update": {str(int(pool_id)): stat},
                "specialMissFixUpdate": {},
                "recordUpdates": rec_updates,
            }
            # 抽卡记录落盘（per-draw），供 30059 detail 的 records 回显
            try:
                live.add_draw_record(pool_id, elems, ts=now)
            except Exception as e:
                print("[!] 抽卡记录落盘失败 pool=%s: %s" % (pool_id, e))
        except Exception as e:
            print("[!] 抽卡统计落盘失败 pool=%s: %s" % (pool_id, e))
    diff["flag"] = flags
    return fill


def _cost(pool_id, count):
    """查该池本次的消耗（券 id, 张数）。查不到返回 (None, 0) = 不扣。"""
    try:
        return GR.cost_of(pool_id, count)
    except Exception as e:
        print("[!] 抽卡消耗解析失败 pool=%s: %s" % (pool_id, e))
        return None, 0


def exec_once(pool_id, account_seed=0, draw_seq=0, live=None):
    elems = gacha_draw(pool_id, 1, _get_table(), account_seed, draw_seq)
    fill = {"ret": 0}
    if elems:
        e = elems[0]
        fill["elem"] = {"item": e["item"], "num": e["num"],
                        "firstReward": e["firstReward"]}
    cid, need = _cost(pool_id, 1)
    fill = _attach_rewards(fill, elems, live, cid, need, pool_id=pool_id)
    return build_sc("proto_csmsg.SC_LOTTERY_ExecOnce", fill)


def exec_ten(pool_id, account_seed=0, draw_seq=0, live=None):
    elems = gacha_draw(pool_id, 10, _get_table(), account_seed, draw_seq)
    fill = {
        "ret": 0,
        "elem": [{"item": e["item"], "num": e["num"],
                  "firstReward": e["firstReward"]} for e in elems],
    }
    cid, need = _cost(pool_id, 10)
    fill = _attach_rewards(fill, elems, live, cid, need, pool_id=pool_id)
    return build_sc("proto_csmsg.SC_LOTTERY_ExecTen", fill)


# 自定义数量抽的上限：客户端 game_config.DailyLotteryLimtNum=5000 是每日总次数，
# 不是单次上限；这里再收一道 200，避免异常上行（或改包）导致单条应答里塞几千个
# elem（protobuf 体积 + UI 列表都会被打爆）。正常 UI 输入框远小于这个值。
CUSTOM_QTT_MAX = 200


def exec_once_special(pool_id, account_seed=0, draw_seq=0, live=None):
    """30056 特殊单抽：抽 1 次，消耗 **costId3/costNum3**（第三档券）。

    客户端 `LotteryController:LtrDrawSpecialOne` 用的是
    ``curLtrPoolCfg.costId3 / costNum3``（lottery_para 的第三档，池 4/6 = 1001/50），
    与普通单抽的 costId1 不是一回事，所以不能复用 ``exec_once`` 的价格。
    应答形状与 30052 一致（ret + elem + syncUpdateDiff）。
    """
    elems = gacha_draw(pool_id, 1, _get_table(), account_seed, draw_seq)
    fill = {"ret": 0}
    if elems:
        e = elems[0]
        fill["elem"] = {"item": e["item"], "num": e["num"],
                        "firstReward": e["firstReward"]}
    try:
        cid, need = GR.cost_of_special(pool_id)
    except Exception as e:
        print("[!] 特殊单抽消耗解析失败 pool=%s: %s" % (pool_id, e))
        cid, need = None, 0
    fill = _attach_rewards(fill, elems, live, cid, need, pool_id=pool_id)
    return build_sc("proto_csmsg.SC_LOTTERY_ExecOnceSpecial", fill)


def custom_tt(pool_id, quantities, account_seed=0, draw_seq=0, live=None):
    """30065 自定义数量抽：抽 N 次，消耗 **costId1 × N**。

    客户端 `LtrCustomDraw(ltrNum)` 自己算 ``costNum1 * ltrNum``，服务端必须同口径
    （不能用 ``cost_of`` —— 它对 count>1 一律返回十连价 costNum2，3 连会多扣）。
    应答形状与 30054 一致（ret + syncUpdateDiff + elem repeated）。
    """
    try:
        n = int(quantities)
    except (TypeError, ValueError):
        n = 0
    n = max(1, min(n, CUSTOM_QTT_MAX))
    elems = gacha_draw(pool_id, n, _get_table(), account_seed, draw_seq)
    fill = {
        "ret": 0,
        "elem": [{"item": e["item"], "num": e["num"],
                  "firstReward": e["firstReward"]} for e in elems],
    }
    try:
        cid, need = GR.cost_of_custom(pool_id, n)
    except Exception as e:
        print("[!] 自定义数量抽消耗解析失败 pool=%s: %s" % (pool_id, e))
        cid, need = None, 0
    fill = _attach_rewards(fill, elems, live, cid, need, pool_id=pool_id)
    return build_sc("proto_csmsg.SC_LOTTERY_CustomisedQtt", fill)


_POOL_IDS_CACHE = None


# ---- 官服 30059 形状依据（2026-11-08 实采，见 analysis/official_shape_20261108.json）----
# 只借用「字段结构 + 协议规则」，所有数值都是本地约定值，不含任何账号数据、
# 不读取任何录制字节。抓包仅作重建依据，禁止当作录制语料回放。
OFFICIAL_DETAIL_POOLS = (1, 2, 7, 287, 288, 999)   # 官方 detail 出现的池键
OFFICIAL_MISS_FIX_IDS = (1, 3, 6, 7, 12)           # 官方 specialMissFix 键
# selectedPoolId 每位 = (groupPoolId << 32) | poolId。
# 客户端 AllLtrPoolData:UpdGroupSelectTagData 用 v>>32 / v&0xFFFFFFFF 解包；
# 上一版塞裸 [901, 999] 会全部落进 group 0（官服实采 6 组解包结果如下）。
OFFICIAL_SELECT_GROUP_POOL = ((5, 87), (8, 117), (9, 131),
                              (10, 133), (15, 175), (16, 177))


def _pack_select_tag(group, pool):
    return (int(group) << 32) | (int(pool) & 0xFFFFFFFF)


def _select_tags(open_ids):
    """按 `lottery_group.lua` 给每组挑一个当前开放的池，打包成 (group<<32)|pool。

    白名单模式（901/999 不属于任何组）→ 回落官服实采的 6 个分组值，
    既有行为与在线自检保持不变；开放所有卡池 → 按真实分组表扩展到全部组，
    不需要照抄官服账号数据（抓包只作形状依据）。
    """
    ids = set()
    for p in (open_ids or []):
        try:
            ids.add(int(p))
        except (TypeError, ValueError):
            pass
    tags = []
    try:
        groups = GR.parse_lottery_groups()
    except Exception:
        groups = {}
    for gr in sorted(groups):
        for pool in groups[gr]:
            if pool in ids:
                tags.append(_pack_select_tag(gr, pool))
                break
    if not tags:
        tags = [_pack_select_tag(g, p) for g, p in OFFICIAL_SELECT_GROUP_POOL]
    return tags


def detail(open_ids=None, base=None, live=None):
    """抽卡详情页 30059 —— 按官服形状**状态派生重建**，不回放基线字节。

    旧实现读 `sections.json['30059']` 的历史录制字节当基底，再把
    `selectedPoolId` 覆盖成裸 open_ids；本轮官服实采证明那 6 个值本来是
    `(group<<32)|pool` 打包值，覆盖反而把它破坏了。

    `base` 参数仅为兼容旧调用保留，**不再读取**（红线：抓包/基线不得回放）。
    `open_ids` 来自 `open_scope.open_ids("lottery", ...)`：
      - 白名单（901/999）→ detail 只多补这两个池，selectedPoolId 仍是官服 6 组；
      - 全开（495 池）→ 每个开放池都生成 detail 记录，避免客户端点开新池时
        查不到 `detail[pool]` 静默失败；selectedPoolId 按 lottery_group.lua
        扩展到全部真实分组（不照抄官服账号数值）。
    `live` 非空时，detail 的 `total` 取本地真实累计抽数（保底计数），
    `records` 取本地落盘的抽卡流水（满足「抽卡状态」离线持久化）。
    """
    cls = REG.msg_class("proto_csmsg.SC_LOTTERY_Detail")
    if cls is None:
        return None
    now = int(time.time())
    ids = set()
    for p in (open_ids or []):
        try:
            ids.add(int(p))
        except (TypeError, ValueError):
            pass
    detail_ids = sorted(ids | set(OFFICIAL_DETAIL_POOLS))
    # 本地真实累计（保底计数）：从 live.lottery.pools 取 total/day_times
    pools_state = {}
    if live is not None:
        try:
            pools_state = (getattr(live, "lottery", None) or {}).get("pools", {}) or {}
        except Exception:
            pools_state = {}
    obj = {
        "detail": {
            str(p): (
                # 有本地累计则用之（保底计数），否则本地约定值 0
                (lambda s: {"total": s.get("total", 0),
                            "dayNum": {"tm": str(s.get("day_tm", now)),
                                       "times": s.get("day_times", 0)}})(pools_state.get(str(p), {}))
                if str(p) in pools_state else
                {"total": 0, "dayNum": {"tm": str(now), "times": 0}}
            )
            for p in detail_ids
        },
        "specialMissFix": {str(i): {"id": i, "miss": 0}
                           for i in OFFICIAL_MISS_FIX_IDS},
        "records": [],                 # 由下方 live 落盘流水覆盖
        "drawHeroRankCount": 0,
        "selectedPoolId": [str(t) for t in _select_tags(ids)],
    }
    # records 单独从 live 取（与 pools 分开存）
    if live is not None:
        try:
            recs = (getattr(live, "lottery", None) or {}).get("records", []) or []
            obj["records"] = recs
        except Exception:
            obj["records"] = []
    m = cls()
    try:
        json_format.ParseDict(obj, m)
        return m.SerializeToString()
    except Exception as e:
        print("[!] 30059 形状构造失败: %s" % e)
        return None
