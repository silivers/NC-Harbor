#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整页详情构造层：给「没有分片、也没有专用 handler」的页面级读协议提供真值。

为什么需要这一层（2026-11-19）
------------------------------
服务端对读类请求原本只有两条路：
  ① `sections.json` 里的官服静态分片（48 个 SC，重编码后叠加 live 状态）
  ② `_reply` 的 proto 空消息兜底（**0 字节**）
两者之间是空的。于是「分片里没有的页面」一律 0 字节。真机实测 14 个读类详情
协议请求后全部 0B，其中两个是**致命**的 —— 客户端消费函数无条件索引子消息：

  CS_TRAINING_Detail(30215) → `for k,v in pairs(msg.detail.data)`
      proto 空消息里 `msg.detail` 是 nil → `pairs(nil)` → LuaException → 训练页打不开
  CS_STATION_Detail(30901)  → `PlayerDataCenter.allEnterData = msg.data.data`
      `msg.data` 是 nil → 索引 nil → 空间站页打不开

判据由 `tools/ops/page_audit.py` 静态扫描客户端消费函数得出（不靠猜）：
函数体里出现 `pairs(msg.X)` / `msg.X.Y` 且 X 是单值子消息、之前没有
`msg.X ~= nil` 保护 → 回空包必崩。

本层的位置
----------
    writers(写类 handler) → StateReplier(sections 分片) → **page_handlers** → _reply(空包)

刻意做成「独立一层」而不是往 `_apply_patches` 里再加一个补丁：补丁层是事后改写
字节（构造责任错放在修补层，见 项目约定 §14），这里是从配置/存档
**一次构造到位**。构造出来的包仍然走 `_emit` 的统一出口（时间守卫、资源对账），
所以不绕过任何横切关注点。

诚实边界
--------
只放「有真值」的字段：
  * 配置表里有的结构（训练槽位数、月卡档位）→ 按配置数量构造空实例；
  * 玩家自己的存档状态 → 覆盖上去；
  * 没有数据源的（如空间站入驻关系、排行榜他人数据）→ 空集合，
    **不编造 NPC 名次或虚假入驻**。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG                     # noqa: E402

try:
    import config_tables as CT
except Exception:                                # pragma: no cover
    CT = None


def _cfg(name):
    """取一张配置表；取不到返回 None（不抛，调用方决定怎么退化）。"""
    if CT is None:
        return None
    try:
        return CT.get(name)
    except Exception:
        return None


def _rows(table):
    """把配置表归一成 list[dict]。配置有三种形状：dict / list / [[...]]。"""
    if table is None:
        return []
    if isinstance(table, dict):
        vals = list(table.values())
        if vals and isinstance(vals[0], list):
            out = []
            for x in vals:
                out.extend(x if isinstance(x, list) else [x])
            return [r for r in out if isinstance(r, dict)]
        return [r for r in vals if isinstance(r, dict)]
    if isinstance(table, list):
        out = []
        for x in table:
            if isinstance(x, list):
                out.extend([r for r in x if isinstance(r, dict)])
            elif isinstance(x, dict):
                out.append(x)
        return out
    return []


def _store_of(ctx):
    st = getattr(ctx, "writers", None)
    return getattr(st, "store", None) if st is not None else None


def _load_json(ctx, name):
    store = _store_of(ctx)
    if store is None:
        return {}
    try:
        v = store.load(name)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


# ---------------------------------------------------------------- 训练（30215）
def build_training_detail(ctx, rmsg=None):
    """30216 SC_TRAINING_Detail。

    配置真值：`training` 表按 `eTrainingDataType` 分组，Slot 组（key=1）
    每一条就是**一个训练槽位**（客户端 `TrainingSlotData.InitAllTrainingSlotData`
    遍历 `ConfigData.training[1]`，用数组下标作槽位号）。

    所以槽位数 = `training[1]` 的条数；每个槽位下发一个 `idx=<下标>` 的空实例，
    客户端 `trainingSlotDatas[idx]` 命中后按「未训练」渲染（hero=0 / overTm=0）。
    存档里正在训练的状态（`write/training.json`）覆盖上去。
    """
    table = _cfg("training")
    slots = []
    if isinstance(table, dict):
        # key 可能是 "1" 或 1；Slot 组固定是 1（见 TrainEnum.eTrainingDataType.Slot）
        raw = table.get(1) or table.get("1")
        if raw is None and table:
            raw = list(table.values())[0]
        slots = _rows(raw)
    elif isinstance(table, list) and table:
        slots = _rows(table[0])

    saved = _load_json(ctx, "training")
    running = (saved.get("slots") or {}) if isinstance(saved, dict) else {}

    data = {}
    for i in range(1, len(slots) + 1):
        node = {"idx": i}
        rec = running.get(str(i)) or running.get(i)
        if isinstance(rec, dict):
            for k in ("hero", "effectiveness", "overTm", "startTm", "extraNum"):
                if rec.get(k):
                    node[k] = int(rec[k])
        data[str(i)] = node

    _fq, body = REG.encode(30216, {"detail": {"data": data}})
    return body


# ---------------------------------------------------------------- 空间站（30901）
def build_station_detail(ctx, rmsg=None):
    """30902 SC_STATION_Detail。

    客户端 `HeroEnterNetworkCtrl:SC_STATION_Detail` 第一行就是
    `PlayerDataCenter.allEnterData = msg.data.data` —— 未判空。空包必崩。

    结构：`SC_STATION_Detail.data` = `Station{ data: map<stationId, elem{data: map<...>}> }`。
    本服没有空间站配置表（全库无 station 表），入驻关系属于纯玩家行为数据，
    存档里没有就是「没有任何入驻」—— 下发**空集合而非编造 NPC**。

    存档（`write/station.json`）有数据时按原样回填，保证入驻后重登保持。
    """
    saved = _load_json(ctx, "station")
    station = {"data": {}}
    rows = saved.get("data") if isinstance(saved, dict) else None
    if isinstance(rows, dict):
        for sid, val in rows.items():
            if not isinstance(val, dict):
                continue
            inner = {}
            for bid, rec in (val.get("data") or {}).items():
                if isinstance(rec, dict) and rec:
                    inner[str(bid)] = rec
            station["data"][str(sid)] = {"data": inner}

    _fq, body = REG.encode(30902, {"data": station})
    return body


# ---------------------------------------------------------------- 排行榜（35101）
def build_rank_detail(ctx, rmsg=None):
    """35102 SC_Rank_Detail。

    客户端 `UICommonRank:ReceiveRankFromServer` 的第一句是
    `if msg.rankId ~= self.__rankCfg.id then return end` —— 空包（rankId=0）
    会被直接丢掉，**窗口保持空白**。所以 `rankId` 必须回显，这是「页面能不能渲染」
    的前置条件，与数据多少无关。

    榜单条目：本服是单机离线服，没有其他玩家，`rank` 留空（客户端显示暂无排名），
    `myRank.inRank=false` 表示自己未上榜。**不编造 NPC 名次与分数** —— 编出来的
    排行榜会让「奖励档位/百分比」变成假的，比空榜更糟。
    """
    rank_id = 0
    try:
        if rmsg is not None and "rankId" in rmsg.DESCRIPTOR.fields_by_name:
            rank_id = int(getattr(rmsg, "rankId", 0) or 0)
    except Exception:
        rank_id = 0
    if rank_id <= 0:
        return None                       # 拿不到 rankId 就不构造，交回空包（客户端本就会丢弃）
    cls = REG.msg_class_by_cmd(35102)
    if cls is None:
        return None
    try:
        m = cls()
        m.rankId = rank_id
        # ⚠️ `myRank` 全字段都是默认值（score=0 / inRank=false / rankPercent=0），
        # 用 dict 构造时 proto3 会认为空子消息不序列化 → 客户端 `msg.myRank` 为 nil。
        # 必须显式 SetInParent 让它出现在 wire 上（PITFALLS BM 同源）。
        m.myRank.SetInParent()
        m.myRank.inRank = False
        return m.SerializeToString()
    except Exception as e:
        print("[!] 35102 构造失败: %s" % e)
        return None


# ---------------------------------------------------------------- 注册表
# sc_cmd -> (构造函数, 说明)
#
# ⚠️ 只登记「确实没有任何 handler / 分片」的 SC。曾经想在这里再实现一份
# 30216（训练详情），实测发现 `feature_training` 已经接管，两份真值只会在
# 0 字节问题上互相掩盖 —— 那正是本次要消掉的病（ARCHITECTURE §14.6）。
# 30216 的正确修法是把 `m.detail.SetInParent()` 补在 feature_training 里。
PAGES = {
    30902: (build_station_detail, "空间站入驻（存档，无则空集合）"),
    35102: (build_rank_detail, "排行榜（rankId 回显 + 空榜，不编造名次）"),
}


def build(sc_cmd, ctx, rmsg=None):
    """给一个 SC 构造字节；不在注册表或构造失败返回 None（交回空包兜底）。"""
    ent = PAGES.get(int(sc_cmd))
    if ent is None:
        return None
    fn = ent[0]
    try:
        body = fn(ctx, rmsg)
    except Exception as e:
        print("[!] 整页构造失败 sc=%s: %s" % (sc_cmd, e))
        return None
    if not body:
        return None
    return body


def coverage():
    return {int(k): v[1] for k, v in PAGES.items()}
