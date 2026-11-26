#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""集福抽奖 25190 整段玩法链（2026-11-17）。

CS_ActCollectFortune_Draw{actId, item1..item5} -> SC_ActCollectFortune_Draw{err,
rewards, syncUpdateDiff, actData{actId,poolId,rewardGot}}。

为什么这条是「整段玩法链」而不是单条读协议：
  按钮 `OnClickBtnDraw` 先跑 `ActivityCollectFortuneData:GetActCollectFortuneIsCouldDraw()`，
  它遍历 `activity_general_gift_item[actFrameId]` 的 item_send / item_receive 五对
  （本活动 1247-1251 / 1252-1256），**每一对至少有一个 count>0 才返回 true**，
  否则直接 return、根本不发 CS。本机背包这 10 个物品全为 0 ⇒ 前置不可达，
  只补 handler 也是白点。

三段前置全部落地：
  1. 前置物品：config.json 的 live.starter_items 一次性配发 item_send（1247-1251）
     各 40 个（复用 LiveState._ensure_starter 的 _starter_done）。40 不是拍脑袋：
     pool1 九档 quantity 合计 30，配到 40 才走得到「抽满 pool1 → poolId 升 2」，
     否则整条链只能演一半。与 29306 用 default_issue_list 同理 —— 是活动随附
     道具，不是伪造账号存档。
  2. 消耗：CS 的 item1..item5 是客户端按 `chooseId`（receive 优先）挑出的 5 个
     物品 id。服务端逐个校验余额 >=1 再 add_item(id, -1) 真实扣减并回 resource
     diff；余额不足回 err=-10203（BACKPACK_NO_ENOUGH_ITEM），不扣不抽。
  3. 回包：客户端 `SC_ActCollectFortune_Draw` 无条件读 `msg.actData.rewardGot`
     / `.poolId`，且先 `HandleDiff(msg.syncUpdateDiff)`；actData 与 diff 都必须带。

奖池语义（配置真值，来自 activity_collectfortune_award_pool）：
  - pool 1（9 项）：quantity 是**份数上限**（<999，UI 显示 gotCount/quantity），
    抽中后 rewardGot[reward_id]++；已抽满的项不再参与。全部抽满 → poolId 升 2。
  - pool 2（5 项）：quantity=999 无限池，不判上限。
  - rewardGot 的 key 是**池内下标** poolRewardId（`UINActivityCollectFortuneLotteryNode:
    RefreshCollectFortuneLotteryList` 用 `ipairs(poolCfgWithId)`），配置里
    reward_id 恰好与下标一致（pool1/pool2 各自 1..N）。
  抽奖按「剩余可抽项的 quantity 权重」确定性轮转（seed = 已抽总次数 + actId），
  不编造 item id；权重/随机分布未还原官服算法（🟡 边界，同 gacha B 方案）。

诚实边界：
  - 前置 send 物品配发是离线单人的「活动随附初始态」，官方是好友赠送获得；
    离线无好友系统，用 starter 一次性配发等价「新玩家进活动领到的一份」。
  - poolId 切换按配置份数判定（pool1 全满→2），与 UI 的「已抽满置灰」一致；
    不照抄官服账号的当前池进度。
  - SC 自带 syncUpdateDiff，必须登记 nc_handlers.DIFF_KEEP_CMDS（25191），
    否则 _emit→_apply_patches 通用清 diff 会把包抹掉 →「点了没反应」。

依赖：REG / Response.build / LiveState.add_items / FeatureStore /
feature_grant.resource_diff_payload。绝不直接 import nc_handlers / nc_dispatch。
"""
from google.protobuf import json_format

from nc_registry import REG
from feature_restore import Feature, REGISTRY, Response
from feature_grant import resource_diff_payload

CS_DRAW = 25190
SC_DRAW = 25191
DOMAIN = "collect_fortune"
STATE_FILE = "collect_fortune"

_ACT_AWARD = "activity_collectfortune_award_pool"
_ACT_TRAD = "activity_collectfortune_trad_item"

ERR_NO_ITEM = -10203  # proto_csmsg_ErrorCode.BACKPACK_NO_ENOUGH_ITEM


def _cfg_table(name):
    """config_tables.get(name) -> 扁平 dict 行列表。

    配置快照的嵌套层数不统一：award_pool 是 [[[row,...],[row,...]]]，
    trad_item 是 [[row,row]]，main 是 [row]。递归剥到 dict 再交给调用方，
    否则 award_pool 会被当成「两层 list」整组跳过（曾因此 _pools() = {}）。
    """
    try:
        import config_tables as C
        d = C.get(name)
    except Exception:
        return []
    out = []

    def walk(x):
        if isinstance(x, dict):
            out.append(x)
        elif isinstance(x, (list, tuple)):
            for y in x:
                walk(y)

    walk(d)
    return out


def _pools():
    """{pool_id: [{reward_id, item, num, quantity}, ...]}，按配置顺序。"""
    out = {}
    for row in _cfg_table(_ACT_AWARD):
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("pool_id"))
            rid = int(row.get("reward_id"))
            qty = int(row.get("quantity"))
        except (TypeError, ValueError):
            continue
        reward = row.get("reward") or {}
        if not isinstance(reward, dict) or not reward:
            continue
        iid, num = next(iter(reward.items()))
        try:
            iid, num = int(iid), int(num)
        except (TypeError, ValueError):
            continue
        out.setdefault(pid, []).append(
            {"reward_id": rid, "item": iid, "num": num, "quantity": qty})
    return out


def _pool_ids():
    """trad 表给出的 pool_id 列表（升序），poolId 初值 = 最小值。"""
    ids = set()
    for row in _cfg_table(_ACT_TRAD):
        if isinstance(row, dict) and row.get("pool_id") is not None:
            try:
                ids.add(int(row["pool_id"]))
            except (TypeError, ValueError):
                pass
    return sorted(ids)


def _blank_state():
    pid = _pool_ids()
    return {"rewardGot": {}, "poolId": pid[0] if pid else 0, "drawn": 0}


def _state(ctx):
    if ctx.store is None:
        return _blank_state()
    st = ctx.store.load(STATE_FILE, None)
    if not isinstance(st, dict):
        return _blank_state()
    st.setdefault("rewardGot", {})
    st.setdefault("poolId", (_pool_ids() or [0])[0])
    st.setdefault("drawn", 0)
    return st


def _draw(pool_rows, reward_got, seed):
    """按剩余 quantity 权重确定性选一项；pool 全满返回 None。

    pool 2（quantity=999）视为无限，权重恒 999；pool 1 的每项扣掉已抽次数，
    剩余 <=0 的项排除。用 seed 在「按权重展开的候选序列」上取模，
    保证同一状态同一结果、且高 quantity 项权重更大。
    """
    weighted = []
    for row in pool_rows:
        rid = row["reward_id"]
        qty = row["quantity"]
        if qty >= 999:
            remain = 999
        else:
            remain = qty - int(reward_got.get(str(rid), reward_got.get(rid, 0)) or 0)
        if remain <= 0:
            continue
        weighted.append((row, remain))
    if not weighted:
        return None
    pick = seed % sum(w for _, w in weighted)
    acc = 0
    for row, w in weighted:
        acc += w
        if pick < acc:
            return row
    return weighted[-1][0]


def _enough(live, iids):
    """逐个校验 item1..item5 的余额 >=1（客户端不会发没道具的组合）。"""
    if live is None:
        return True
    for iid in iids:
        if int(live.backpack_count(iid) or 0) < 1:
            return False
    return True


def draw(ctx, cs_cmd, payload):
    """25190 抽奖 handler —— 校验 + 演算 + 消耗 + 落盘 + 回包。

    顺序很重要（2026-11-18 审查 S3/S4）：**先算结果、再扣道具**。旧版先扣后判，
    奖池为空 / 配置不一致时会「扣了道具、rewards 空、err=0」静默吞掉玩家道具。
    """
    _, rmsg = REG.decode(cs_cmd, payload)
    act_id = int(getattr(rmsg, "actId", 0) or 0) if rmsg else 0

    pools = _pools()
    pids = _pool_ids()
    st = _state(ctx)
    rg = st["rewardGot"]
    pid = int(st.get("poolId") or 0)
    if pid not in pools:
        pid = pids[0] if pids else 0

    consume = []
    if rmsg:
        for i in range(1, 6):
            iid = int(getattr(rmsg, "item%d" % i, 0) or 0)
            if iid > 0:
                consume.append(iid)

    def reply_err(code, why):
        """回错误码让客户端弹提示 —— 绝不静默吞请求，也绝不扣不落盘。"""
        ctx.log("[集福] 25190 %s，拒绝抽奖（不扣不落盘）" % why)

        def fill_err(m):
            m.err = code
            m.actData.actId = act_id
            m.actData.poolId = pid

        raw, _ = Response.build(SC_DRAW, fill=fill_err)
        return [ctx.emit(SC_DRAW, raw, DOMAIN)] if raw else []

    # ① 必须带消耗：客户端 GetActCollectFortuneIsCouldDraw 保证至少一对 count>0，
    #    但服务端不依赖客户端 —— 空消耗等于白嫖抽奖，直接拒绝（审查 S4）。
    if not consume:
        return reply_err(ERR_NO_ITEM, "未带前置道具")
    if len(set(consume)) != len(consume):
        return reply_err(ERR_NO_ITEM, "前置道具重复 ids=%s" % consume)
    if ctx.live is None:
        return reply_err(ERR_NO_ITEM, "无背包上下文")
    if not _enough(ctx.live, consume):
        return reply_err(ERR_NO_ITEM, "前置道具不足 ids=%s" % consume)

    # ② 先算抽奖结果，再扣道具（审查 S3）：空池 / 配置不一致时「不扣、不抽」。
    seed = int(st.get("drawn", 0) or 0) + act_id
    cur_rows = pools.get(pid, [])
    chosen = _draw(cur_rows, rg, seed) if cur_rows else None
    if chosen is None:
        return reply_err(ERR_NO_ITEM, "奖池为空或已抽满（poolId=%d rows=%d）"
                         % (pid, len(cur_rows)))

    # ③ 扣前置道具（余额已在 ① 逐个校验 >=1）
    touched = ctx.live.add_items([(iid, -1) for iid in consume],
                                 reason="collect_fortune_draw")

    rewards = {chosen["item"]: chosen["num"]}
    rid = str(chosen["reward_id"])
    rg[rid] = int(rg.get(rid, 0) or 0) + 1
    st["drawn"] = int(st.get("drawn", 0) or 0) + 1

    # pool1 全抽满 → 升到下一个池（真值：配置份数）。
    # 只判有上限的项（quantity<999）：无限池永远抽不满，不能被「恒满」
    # 判定当成已满而立刻跳过（审查 M2）。
    finite = [r for r in cur_rows if r["quantity"] < 999]
    if finite and all(
        int(rg.get(str(r["reward_id"]), 0) or 0) >= r["quantity"]
        for r in finite
    ):
        later = [p for p in pids if p > pid]
        if later:
            pid = later[0]
    st["poolId"] = pid

    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)

    # 发奖：chosen 的 item 落入背包（rewards 已含）；走 add_items 落盘 + diff
    if ctx.live is not None and rewards:
        granted = ctx.live.add_items(
            [(iid, n) for iid, n in rewards.items()], reason="collect_fortune_reward")
        touched = list(dict.fromkeys(touched + granted))

    def fill(m):
        m.err = 0
        for iid, num in rewards.items():
            m.rewards[int(iid)] = int(num)
        m.actData.actId = act_id
        m.actData.poolId = pid
        for rid, cnt in rg.items():
            m.actData.rewardGot[int(rid)] = int(cnt)
        if touched:
            json_format.ParseDict(resource_diff_payload(ctx.live, touched),
                                  m.syncUpdateDiff, ignore_unknown_fields=True)

    raw, _ = Response.build(SC_DRAW, fill=fill)
    if raw is None:
        return []
    ctx.log("[集福] 25190 -> 25191 抽中 %s poolId=%d buf=%dB"
            % (rewards, pid, len(raw)))
    return [ctx.emit(SC_DRAW, raw, DOMAIN)]


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "collect_fortune_draw", [CS_DRAW], DOMAIN, "P2",
        draw, shape_from="config:activity_collectfortune_award_pool"))
    if verbose:
        print("  [feature_collect_fortune] 25190 集福抽奖注册完成")
