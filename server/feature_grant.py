#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自包含发奖类缺口的真实逻辑（2026-11-15 第二批，2026-11-22 P2 收口）。

覆盖三条此前只有「合法确认应答」(GAP_ACK) 的 L1 空白缺口：

  - 34542 CS_Hero_Fragment_Redeem   碎片兑换   -> SC 34543
  - 31003 CS_INTIMACY_Presentation  好感度赠送 -> SC 31004
  - 35701 CS_ActivityRound_ExecLottery 活动轮盘抽奖 -> SC 35702

三条 handler 都登记进 `feature_restore.REGISTRY`，由 `WriteHandlers.handle`
在 TABLE 未命中时委托分发（ctx 为 `feature_handlers.FeatureContext`）。
因此**禁止**再依赖 `ctx._emit` 这类 Dispatcher 私有接口，统一走
`feature_restore.build_write_ack(ctx, ...)`（它内部调 `ctx.emit`）。

经济语义（2026-11-22 修订，此前三条都存在问题）：

  · 34542 碎片兑换：CS 的 `data` 是**成本**（要销毁的碎片），不是奖励。
    产出必须查配置反推（`hero_data.fragment` → `spec_weapon_basic_config`
    的 `fragment_redeem`），换算关系见客户端
    `UIHeroFragConvert:__addFragSelect`：`converDic[itemId] * realAddNum`
    （realAddNum = 本次兑换的碎片数）。旧实现把成本当奖励加进背包 =
    **兑换一次碎片反而变多**（无限刷碎片），本版已反转。
  · 31003 好感赠送：赠送物是**成本**，必须校验持有量；不足回 ret≠0，
    不再让 `add_item` 把负数静默夹到 0。「好感度数值」不在 SC 字段里
    （客户端 StartWait 闭包自带 newExp/newLevel），不在这里编造。
  · 35701 活动抽奖：**没有可确认的奖池来源**（详见 `_resolve_activity_pool`），
    一律回 `ret=FUNCTION_NOT_OPEN(-10100)`，绝不回「ret=0 + 空 rewards」
    ——后者会让客户端 `ipairs(rewardElem)` 拿到 nil 直接 Lua Error。

幂等边界：
  · 34542 / 31003 的 CS 无唯一键，靠**资源守恒**兜底：先校验持有量、
    再扣成本、最后发产出。重放同一请求时第二次必然因余额不足失败，
    不会凭空增殖。
  · 35701 无任何发放路径（未确认奖池），不存在刷奖风险。

绝不直接 import nc_handlers / nc_dispatch（避免循环依赖）；只依赖
feature_restore 原语、REG、config_tables 与 LiveState 接口。
"""
from feature_restore import (Feature, REGISTRY, build_write_ack,  # noqa: F401
                             decode_req)
from nc_registry import REG
from nc_common import DIFF_FLAG_RESOURCE  # 16 = 资源 diff 标志（resource_diff_payload 用）

# proto_csmsg.ErrorCode（analysis/proto/message__error_code.proto）
ERR_CODE_DEFAULT = -10001        # CodeDefault：请求本身非法（空表/负数）
ERR_FUNCTION_NOT_OPEN = -10100   # FUNCTION_NOT_OPEN
ERR_CONFIG_ITEM = -10101         # CONFIG_ITEM_ID_ERROR：配置里查不到该物品/兑换关系
ERR_NO_ENOUGH_ITEM = -10203      # BACKPACK_NO_ENOUGH_ITEM：持有量不足


# ---------------------------------------------------------------- 资源 diff 构造
def resource_diff_payload(live, item_ids):
    """构造 syncUpdateDiff{flag:{16:True}, resource:{backpack:{updates:{...}}}} **dict**。

    ⚠️ 返回 dict 只能用于 `json_format.ParseDict(...)`（当前唯一调用方是
    `feature_collect_fortune`）。`build_write_ack(diff=...)` 要的是
    `live.res_diff_payload()` 返回的**字节**，两者不可混用。

    先落盘（add_items 已落），再读绝对余额填 diff，保证客户端用终值覆盖旧值。
    """
    bp = live.res.get("backpack", {})
    updates = {}
    for iid in item_ids:
        it = bp.get(str(iid)) or {}
        node = {"id": int(it.get("id") or iid), "count": int(it.get("count") or 0)}
        if it.get("sheet"):
            node["sheet"] = int(it["sheet"])
        updates[str(iid)] = node
    return {
        "flag": {str(int(DIFF_FLAG_RESOURCE)): True},
        "resource": {"backpack": {"updates": updates}},
    }


# ---------------------------------------------------------------- map 解析
def _decode_map(msg, field):
    """取出 map<int32,int32> 字段 -> {int:id: int:count}（只收 id>0 且 count>0）。

    成本/消耗语义下，0 或负数**不是**「反向发放」，而是非法请求；这里一律
    丢弃，调用方再用 `_map_has_nonpositive()` 判定整包是否该拒绝。
    """
    out = {}
    if msg is None:
        return out
    m = getattr(msg, field, None)
    if m is None:
        return out
    try:
        for k, v in m.items():
            k, v = int(k), int(v)
            if k > 0 and v > 0:
                out[k] = v
    except Exception:
        pass
    return out


def _map_has_nonpositive(msg, field):
    """请求 map 里是否出现 id<=0 或 count<=0 的条目（出现即整包拒绝）。"""
    if msg is None:
        return False
    m = getattr(msg, field, None)
    if m is None:
        return False
    try:
        return any(int(k) <= 0 or int(v) <= 0 for k, v in m.items())
    except Exception:
        return True


# ---------------------------------------------------------------- 34542 碎片兑换
_FRAG_TABLE = None          # fragId -> {"hero": heroId, "weapon": weaponId, "out": {itemId: perFrag}}


def _frag_redeem_table():
    """构建 fragId -> 兑换产出 的反查表（懒加载，失败不缓存）。

    链路（客户端 `HeroData:IsCouldFragConvert` + `UIHeroFragConvert`）：
        hero_data[heroId].fragment == fragId
        -> spec_weapon_basic_config[weaponId].hero_id == heroId
        -> 该行 fragment_redeem（每 1 个碎片换多少产出）
        -> 产出 = fragment_redeem[outId] * 本次兑换碎片数

    · 没有专武的英雄（如 1001/1003/1004）或 `fragment_redeem` 为空的专武
      不入表 —— 调用方回 CONFIG_ITEM_ID_ERROR，绝不编造产出。
    · 一个英雄挂多把专武时无法判定该用哪把，同样不入表（宁可拒绝，不乱发）。
    """
    global _FRAG_TABLE
    if _FRAG_TABLE is not None:
        return _FRAG_TABLE
    table = {}
    try:
        import config_tables as CT
        heroes = CT.get("hero_data") or {}
        weapons = CT.get("spec_weapon_basic_config") or {}

        hero_of_frag = {}
        for hid, h in heroes.items():
            if not isinstance(h, dict):
                continue
            try:
                hid, fid = int(hid), int(h.get("fragment") or 0)
            except (TypeError, ValueError):
                continue
            if hid > 0 and fid > 0:
                hero_of_frag[fid] = hid

        weapons_of_hero = {}
        for wid, w in weapons.items():
            if not isinstance(w, dict):
                continue
            try:
                wid, hid = int(wid), int(w.get("hero_id") or 0)
            except (TypeError, ValueError):
                continue
            if wid > 0 and hid > 0:
                weapons_of_hero.setdefault(hid, []).append((wid, w))

        for fid, hid in hero_of_frag.items():
            ws = weapons_of_hero.get(hid) or []
            if len(ws) != 1:
                continue
            wid, w = ws[0]
            out = {}
            for oid, onum in (w.get("fragment_redeem") or {}).items():
                try:
                    oid, onum = int(oid), int(onum)
                except (TypeError, ValueError):
                    continue
                if oid > 0 and onum > 0:
                    out[oid] = onum
            if out:
                table[fid] = {"hero": hid, "weapon": wid, "out": out}
    except Exception as e:
        # 不缓存失败结果：配置快照瞬时不可读时，下一次请求应能重试成功。
        print("[!] 碎片兑换配置读取失败（本次按查不到处理）: %s" % e)
        return {}
    _FRAG_TABLE = table
    return table


def frag_redeem(ctx, cs_cmd, payload):
    """CS_Hero_Fragment_Redeem{data: map<fragId,count>} -> SC 34543。

    `data` = 成本（销毁的碎片）。产出按配置反查（见 `_frag_redeem_table`），
    应答 `rewards` 只用于客户端弹窗回显，资源真相是 syncUpdateDiff。

    幂等：无唯一业务键，靠资源守恒兜底 —— 先校验余额，再扣成本，最后发产出；
    同一请求重放时余额已不足，不会增殖。
    """
    sc_cmd = cs_cmd + 1
    req = decode_req(cs_cmd, payload)
    costs = _decode_map(req, "data")
    if req is None or not costs or _map_has_nonpositive(req, "data"):
        return build_write_ack(ctx, sc_cmd, ret=ERR_CODE_DEFAULT)

    live = getattr(ctx, "live", None)
    if live is None:
        return build_write_ack(ctx, sc_cmd, ret=ERR_CODE_DEFAULT)

    # 1) 先按配置算产出；任何一项查不到兑换关系整包拒绝（不半发）。
    gain = {}
    for fid, num in costs.items():
        info = _frag_redeem_table().get(fid)
        if not info:
            return build_write_ack(ctx, sc_cmd, ret=ERR_CONFIG_ITEM)
        for oid, per_frag in info["out"].items():
            gain[oid] = gain.get(oid, 0) + per_frag * num
    if not gain:
        return build_write_ack(ctx, sc_cmd, ret=ERR_CONFIG_ITEM)

    # 2) 校验持有量（不足不扣、不发）。
    for fid, num in costs.items():
        if live.backpack_count(fid) < num:
            return build_write_ack(ctx, sc_cmd, ret=ERR_NO_ENOUGH_ITEM)

    # 3) 扣成本 → 发产出 → 汇总 diff（绝对余额）。
    touched = live.add_items([(fid, -num) for fid, num in costs.items()],
                             reason="frag_redeem_cost")
    touched += live.add_items(list(gain.items()), reason="frag_redeem_gain")
    touched = sorted(set(touched))
    diff = live.res_diff_payload(item_ids=touched) if touched else None
    return build_write_ack(ctx, sc_cmd, ret=0, rewards=gain, diff=diff)


# ---------------------------------------------------------------- 31003 好感度赠送
def intimacy_present(ctx, cs_cmd, payload):
    """CS_INTIMACY_Presentation{heroId, data: map<giftId,count>} -> SC 31004。

    赠送物是成本：校验持有量 → 不足回 ret≠0（客户端 RemoveWait，不刷新）
    → 足够则扣减并回 syncUpdateDiff（扣后绝对余额）。

    好感度数值不在本 SC 字段里（客户端闭包自带 newExp/newLevel），不编造。
    """
    sc_cmd = cs_cmd + 1
    req = decode_req(cs_cmd, payload)
    hero_id = int(getattr(req, "heroId", 0) or 0) if req is not None else 0
    gifts = _decode_map(req, "data")
    if req is None or hero_id <= 0 or not gifts or _map_has_nonpositive(req, "data"):
        return build_write_ack(ctx, sc_cmd, ret=ERR_CODE_DEFAULT)

    live = getattr(ctx, "live", None)
    if live is None:
        return build_write_ack(ctx, sc_cmd, ret=ERR_CODE_DEFAULT)

    for gid, num in gifts.items():
        if live.backpack_count(gid) < num:
            return build_write_ack(ctx, sc_cmd, ret=ERR_NO_ENOUGH_ITEM)

    touched = live.add_items([(gid, -num) for gid, num in gifts.items()],
                             reason="intimacy_present")
    diff = live.res_diff_payload(item_ids=touched) if touched else None
    _tlog_intimacy(hero_id, gifts)
    return build_write_ack(ctx, sc_cmd, ret=0, diff=diff)


def _tlog_intimacy(hero_id, gifts):
    try:
        from nc_common import _tlog
        _tlog("info", "好感度赠送（真实扣礼）", heroId=hero_id,
              gifts={str(k): v for k, v in gifts.items()})
    except Exception:
        pass


# ---------------------------------------------------------------- 35701 活动轮盘抽奖
def activity_lottery(ctx, cs_cmd, payload):
    """CS_ActivityRound_ExecLottery{actId,num,roundId} -> SC 35702。

    ⚠️ 奖池来源**未确认**（2026-11-22 核实结论）：
      · 旧实现拿 `gacha_rewards.load_pools()` 的普通抽卡池 1..901 去撞
        roundId/actId，属**张冠李戴**：活动轮盘真正读的是
        `ConfigData.activity_time_limit_pool_para[roundId]`
        （客户端 `RoundDataLottery:UpdateRewardPoolLotteryData`）——
        11 个池，`poolContent` 按 `num` 拆成洗牌数组，`rewardId/rewardNum`
        才是奖品，且 `elemNumber` 必须是 `poolContent` 的 key（客户端
        `CheckShuffleResult` 会逐项比对）。
      · 正确实现还需要 `roundSeed/roundTimes/roundIndex` 轮次状态机、
        `FixRandom` 洗牌算法对齐、`costId=1021 × costNum=100` 扣费、
        以及 `SC_ActivityRound_NextLotteryRound` 的轮次同步。这些属于
        独立的轮盘玩法还原，不在本次发奖收口范围（不确认就不实现）。
      · 因此当前一律走 `ret=FUNCTION_NOT_OPEN(-10100)`：
        客户端 `ShowSCErrorMsg` 给出明确错误，**不会** `ipairs(nil)` 崩溃。
        绝不回「ret=0 + 空 rewards」，也绝不从普通抽卡池编造活动奖励。

    结构保留「命中奖池 → 真发货」分支，等轮盘配置语义确认后填入即可。
    """
    sc_cmd = cs_cmd + 1
    req = decode_req(cs_cmd, payload)
    num = max(1, min(int(getattr(req, "num", 1) or 1), 10)) if req is not None else 1
    act_id = int(getattr(req, "actId", 0) or 0) if req is not None else 0
    round_id = int(getattr(req, "roundId", 0) or 0) if req is not None else 0

    elems = _resolve_activity_pool(round_id, act_id, num)
    if not elems:
        # 空池 = 功能未开放（配置语义未确认），不是「抽到空气」。
        return build_write_ack(ctx, sc_cmd, ret=ERR_FUNCTION_NOT_OPEN)

    live = getattr(ctx, "live", None)
    if live is None:
        return build_write_ack(ctx, sc_cmd, ret=ERR_CODE_DEFAULT)
    pairs = [(int(e["item"]), int(e["num"])) for e in elems
             if int(e.get("item") or 0) > 0 and int(e.get("num") or 0) > 0]
    if not pairs:
        return build_write_ack(ctx, sc_cmd, ret=ERR_FUNCTION_NOT_OPEN)
    touched = live.add_items(pairs, reason="activity_lottery")
    diff = live.res_diff_payload(item_ids=touched) if touched else None

    # rewards 是 repeated elem（{id,num,elemNumber}），不是 map，build_write_ack
    # 的 rewards 参数不支持；先构造 ret/diff，再二次序列化补 rewards。
    acks = build_write_ack(ctx, sc_cmd, ret=0, diff=diff)
    if not acks or not acks[0]:
        return None
    raw = acks[0][1]
    m = REG.msg_class(REG.fq_of(sc_cmd))()
    m.ParseFromString(raw)
    for e in elems:
        node = m.rewards.add()
        node.id = int(e["item"])
        node.num = int(e["num"])
        node.elemNumber = int(e.get("elemNumber") or 0)
    raw = m.SerializeToString()
    return [ctx.emit(sc_cmd, raw, "activity_lottery")]


def _resolve_activity_pool(round_id, act_id, num):
    """roundId/actId -> [{item, num, elemNumber}]；无可确认奖池返回 []。

    当前恒返回 []（原因见 `activity_lottery` docstring）：活动轮盘的奖池是
    `activity_time_limit_pool_para[roundId].poolContent`，但完整的抽奖语义
    （轮次状态机 / FixRandom 洗牌 / 扣费 / 轮次同步）尚未确认，不能只凭
    roundId 猜一个 item 列表就发货 —— 那等于换一种方式编造奖励。
    """
    return []


# ---------------------------------------------------------------- 登记
_HANDLERS = {
    34542: frag_redeem,
    31003: intimacy_present,
    35701: activity_lottery,
}

_SHAPE_FROM = {
    34542: "config:hero_data.fragment -> spec_weapon_basic_config.fragment_redeem",
    31003: "proto:CS_INTIMACY_Presentation.data(gift cost)",
    35701: "config:activity_time_limit_pool_para（语义待确认，当前 ret=FUNCTION_NOT_OPEN）",
}


def handle(ctx, cs_cmd, payload):
    fn = _HANDLERS.get(int(cs_cmd))
    if fn is None:
        return None
    return fn(ctx, cs_cmd, payload)


def register_all(verbose=False):
    """把三条 CS 注册进 REGISTRY（必须在 activity_handler 通用 ack 之前）。"""
    n = 0
    for cs in sorted(_HANDLERS):
        if REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(
            "grant_%d" % cs, [cs], "grant", "P2", handle,
            shape_from=_SHAPE_FROM[cs]))
        n += 1
    if verbose:
        print("[*] 自包含发奖已登记 %d 条 CS" % n)
    return n


# 导入即登记（feature_handlers 在 activity_handler 之前 import 本模块，
# 保证 35701 不被活动通用 ack 抢走）。
register_all()
