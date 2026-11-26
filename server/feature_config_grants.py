#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置类 B 档 3 条发奖缺口（28 条真该补之第三批 B，2026-11-21）。

覆盖：29316 高探奖励、35413 活动任务提交、29324 助战因子奖励。
三条都是**真发货**（live.add_items → 账本 + diff），不是空 ack。

====================  ====  ====================================================
CS                    SC    奖励真值（配置）+ 幂等键
====================  ====  ====================================================
29316 HighExploration_Reward 29317  reinforce_exploration_reward_group 按 value 档；
                                    (activityId,stageId,score,layer) 幂等
35413 Activity_Quest_Commit  35414  task[questId].rewardIds/rewardNums（4900 行全有）;
                                    (id=actFrameId, questId) 幂等
29324 AssisFactorReward      29325  reinforce_exploration_main[59001].one_friend_reward
                                    = {1282:50}; (activityId, itemId) 幂等
====================  ====  ====================================================

## 35413 的 BUG-02（分发抢先）

`nc_dispatch.GAP_ACK_CS` 原有 {10106,35230,35413}，分支在 `writers.handle`
**之前** ⇒ 35413 永远走 `_gap_ack`（纯回显、零状态写入），REGISTRY 专用
handler 永不可达。本模块注册后必须把 35413 从 GAP_ACK_CS 移除（见 nc_dispatch
注释）。修完后走本 handler：真发货 + diff。

## 35414 回包形状（2026-11-22 真帧修正，勿再当「纯 ack」）

29325 仍是纯 ack；但 35414 **不是**：2026-11-22 官服真帧（见
`真帧记录` §1）是 96B 满 diff：
`quest.delete{qid:1}` + `resource.backpack.updates` + 完整
`activityHeroDivergent.data[]{quest{nextRefreshTm,questIds,completedNum,completeIds},heroes}`。
旧口径「35414 空包=成功」和「只回 resource」均已被推翻。本模块现在按官服
形状回灌：`quest.delete` 用本次真实 qid，AHD 从 33742 基线深拷贝完整 elem、
从 questIds 移除已领 qid，completedNum/completeIds 由本服幂等账本派生
（`_build_activity_quest_ack`）。客户端消费语义见该函数注释——残缺 AHD 会
清空任务列表或崩，故缺真值宁可不回。

客户端奖励弹窗数值来自本地 `taskData:GetTaskCfgRewards()` / 配置折算，
**不看 rewards 字段**；服务端职责是「真把物品发进背包 + diff 同步 + 任务/进度回灌」。
29317 的 `rewards` 是 MAP，客户端 `CreateCRDataUseDic(msg.rewards)` pairs 遍历。

⚠️ 35414/29325 的 diff 必须登记 `nc_handlers.DIFF_KEEP_CMDS`，
否则 `_apply_patches` 通用清 diff 会把发货同步抹成 0B（玩家背包不涨）。
29317 同理。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nc_registry import REG  # noqa: E402
from feature_restore import (Feature, REGISTRY, decode_req,  # noqa: E402
                             build_write_ack, FeatureStore, Response)
from activity_claim import _grant  # noqa: E402

import json as _json
import copy as _copy
import time as _time  # noqa: E402
from google.protobuf.json_format import ParseDict  # noqa: E402

SPECS = {
    29316: ("high_exploration_reward", 29317),
    35413: ("activity_quest_commit", 35414),
    29324: ("assis_factor_reward", 29325),
}

# 幂等落盘域：write/config_grants_claims.json（替代旧的进程内 `_CLAIMED = set()`）。
# 同一 (语义, 主键) 首次 mark_once 成功才发货；重复请求/冷启后重发一律命中旧 key，
# 不再发第二份。mark_once 复用 feature_restore 的落盘 + RLock，不另起低层写盘路径。
IDEM_DOMAIN = "config_grants_claims"


def _store_of(ctx):
    """幂等落盘 store：优先 ctx.store；缺失时从 ctx.live.dir 派生（同一账号目录）。

    生产由 FeatureContext 注入 store；薄 ctx（自检/直连）可能只有 live，
    这时从 live.dir 派生 —— 落点仍是同一账号 write/ 目录，跨冷启可靠。
    """
    st = getattr(ctx, "store", None)
    if st is not None:
        return st
    live = getattr(ctx, "live", None)
    d = getattr(live, "dir", None)
    return FeatureStore(d) if d else None


def _now():
    return _time.strftime("%Y-%m-%dT%H:%M:%S", _time.localtime())


def _cfg(name):
    try:
        import config_tables as C
        return C.get(name)
    except Exception:
        return None


def _cfg_rows(name):
    v = _cfg(name) or []
    if isinstance(v, list) and len(v) == 1 and isinstance(v[0], list):
        return v[0]
    return v if isinstance(v, list) else []


def _pairs_rewards(ids, nums):
    out = []
    try:
        for i, n in zip(ids or [], nums or []):
            if int(i) > 0 and int(n) > 0:
                out.append((int(i), int(n)))
    except (TypeError, ValueError):
        pass
    return out


def _task_rewards(quest_id):
    """task[questId].rewardIds/rewardNums（配置真值，不编造）。"""
    t = _cfg("task") or {}
    row = t.get(str(int(quest_id))) or t.get(int(quest_id))
    if not row:
        return []
    return _pairs_rewards(row.get("rewardIds"), row.get("rewardNums"))


def _reinforce_rewards(score=0, layer=0):
    """reinforce_exploration_reward_group 按 value 档（取不超过 score 的最高档）。

    配置是三层：`[[{'7000': {...}, '20000': {...}}, ...]]` —— 外层 list 含
    group_id 分组，内层 dict 的 key 是 value 字符串。必须递归剥到行，
    否则顶层 dict 没有 `value` 键（PITFALLS：配置快照嵌套层数不统一）。
    """
    def _rows_of(v):
        if isinstance(v, list):
            for x in v:
                yield from _rows_of(x)
        elif isinstance(v, dict):
            if "value" in v:
                yield v
            else:
                for x in v.values():
                    yield from _rows_of(x)

    best = None
    for g in _rows_of(_cfg("reinforce_exploration_reward_group") or []):
        try:
            value = int(g.get("value", 0))
        except (TypeError, ValueError):
            continue
        if 0 < value <= int(score) and (best is None or value > best[0]):
            best = (value, _pairs_rewards(g.get("reward_item_ids"),
                                          g.get("reward_item_nums")))
    return best[1] if best else []


def _friend_rewards():
    """reinforce_exploration_main[59001].one_friend_reward（配置真值）。"""
    main = _cfg("reinforce_exploration_main") or {}
    row = main.get("59001") or main.get(59001) or {}
    if not row:
        rows = _cfg_rows("reinforce_exploration_main")
        row = next((r for r in rows
                    if isinstance(r, dict) and int(r.get("id", 0)) == 59001), {})
    raw = row.get("one_friend_reward") or {}
    return [(int(k), int(v)) for k, v in raw.items() if int(k) > 0 and int(v) > 0]


def _ack(ctx, sc, rewards=None, diff=None):
    return build_write_ack(ctx, sc, ret=0, rewards=rewards, diff=diff)


# ---------------------------------------------------------------- 35414 回灌
# 官服 35414 真帧（真帧记录 §1，2026-11-22 抓包）
# 是 96B 满 diff：quest.delete + resource + activityHeroDivergent.quest。本服此前
# 只回 resource，导致「背包涨了但任务卡不消失、活动进度不 +1」。
#
# ⚠️ 客户端消费语义（analysis/decompiled + luascripts_dec 双向核对）：
#   * quest.delete 只按 qid 删 taskData，deleteReason 仅登记完成记录 —— 安全。
#   * activityHeroDivergent 是**按 actId 增量 merge**，但 actId 内部 quest 是
#     **整体替换**（ActivityDivergentData:UpdateDivergentData），且 heroes /
#     questIds 被 ipairs() 无保护索引。残缺 elem 会清空任务列表或崩客户端。
#   * questIds 里若残留已领 qid，GetTaskDataById(id,true) 会用
#     CreatePickedTaskData 造 state=Picked 假卡重显（CheckComplete 恒 false）。
#   * completeIds 客户端零引用；completedNum 只进 UI 计数。
# 结论：回灌必须给**完整** elem，且从 questIds 移除已领 qid；真值只取本服
# 基线（33742）+ 已领账本，不凭空造 nextRefreshTm/heroes/curHeroId。

#: SyncUpdateDiffEnum：QUEST=11 RESOURCE=16 ACTIVITY_HERO_DIVERGENT=49
_DF_QUEST, _DF_RESOURCE, _DF_AHD = 11, 16, 49
_QUEST_DELETE_COMPLETED = 1          # QuestDeleteReasonCompleted
_AHD_BASELINE_CMD = "33742"          # SC_ACTIVITY_ConcreteInfos（sections.json 的 key 是字符串）
_AHD_BASELINE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "state", "sections.json")


def _ahd_baseline_elems():
    """本服 AHD 基线 elem（深拷贝）。读失败返回 []，绝不返回共享可变引用。"""
    try:
        with open(_AHD_BASELINE_FILE, encoding="utf-8") as f:
            sections = _json.load(f)
        frames = (sections.get(_AHD_BASELINE_CMD) or {}).get("frames") or []
        elems = []
        for fr in frames:
            elems.extend((fr.get("activityHeroDivergent") or []))
        return _copy.deepcopy(elems)
    except Exception as e:
        print("[!] 35414 AHD 基线读取失败，跳过活动进度回灌: %s" % e)
        return []


def _is_divergent_quest(qid, elems):
    """qid 是否属于某 AHD 活动的 questIds —— 归属真值来自基线，不猜 type。"""
    return any(int(q) == int(qid)
               for e in elems for q in (e.get("quest") or {}).get("questIds") or [])


def _claimed_divergent(ctx, act, elems):
    """本服已领 divergent qid（按 35413 幂等账本派生，不凭空造完成度）。

    只对基线里存在的 divergent qid 计数；同一 qid 的幂等 key 已在本次 mark_once
    成功写入，所以返回的集合天然含本次领奖。按 act 过滤，避免跨活动串进度。
    """
    ids = set()
    store = _store_of(ctx)
    if store is None:
        return ids
    try:
        claims = store.load(IDEM_DOMAIN, {}) or {}
    except Exception:
        return ids
    valid = {int(q) for e in elems for q in (e.get("quest") or {}).get("questIds") or []}
    for k in claims:
        # key 形如 activity_quest|<actFrameId>|<qid>
        parts = str(k).split("|")
        if len(parts) == 3 and parts[0] == "activity_quest" and parts[1] == str(act):
            try:
                q = int(parts[2])
            except (TypeError, ValueError):
                continue
            if q in valid:
                ids.add(q)
    return ids


def _build_activity_quest_ack(ctx, sc, qid, act, diff):
    """35414 回包：resource + quest.delete[qid] + 完整 AHD elem（真值回灌）。

    只在本服基线认定 qid 属 divergent 活动时回 AHD；否则只回 resource +
    quest.delete（如 6037 属 activityQuest，不碰 AHD，避免污染别的活动域）。
    """
    def _fill(m):
        d = m.syncUpdateDiff
        # resource：与 _ack 同款背包余额 diff（先算后扣的绝对值）
        if diff and "syncUpdateDiff" in m.DESCRIPTOR.fields_by_name:
            d.resource.ParseFromString(diff)
            d.flag[_DF_RESOURCE] = True
        # 任务完成删除：本次真实领取的 qid
        d.quest.delete[int(qid)] = _QUEST_DELETE_COMPLETED
        d.flag[_DF_QUEST] = True
        # 活动进度回灌：完整 elem + 从 questIds 移除已领 qid
        elems = _ahd_baseline_elems()
        if _is_divergent_quest(qid, elems):
            claimed = _claimed_divergent(ctx, act, elems)
            filled = False
            for e in elems:
                if int(e.get("actId", 0)) != 1:
                    continue
                q = e.setdefault("quest", {})
                qids = [int(x) for x in q.get("questIds") or [] if int(x) not in claimed]
                q["questIds"] = qids
                q["completedNum"] = len(claimed)
                q["completeIds"] = sorted(claimed)
                x = d.activityHeroDivergent.data.add()
                ParseDict(e, x, ignore_unknown_fields=True)
                filled = True
            if filled:
                d.flag[_DF_AHD] = True

    raw, _on = Response.build(sc, fill=_fill)
    if raw is None:
        # 构造失败：回落到只发 resource 的普通 ack（宁可少刷界面，不发坏包）
        return _ack(ctx, sc, diff=diff)
    return [ctx.emit(sc, raw, "write_ack")]


def _grant_once(ctx, key, items, sc, sc_rewards=False, on_success=None):
    """幂等真发货：首次 mark_once 成功才发 + diff；重复领回 ret=0 空奖励。

    幂等 key 落盘（config_grants_claims.json），跨进程/冷启仍只发一次；
    `res→0`（空奖励）绝不作为幂等证据 —— 这里判断依据是 mark_once 返回值。
    """
    if not items or getattr(ctx, "live", None) is None:
        return _ack(ctx, sc)          # 无背包真相源：不假装发货
    store = _store_of(ctx)
    if store is None:
        return _ack(ctx, sc)          # 无落盘能力：不为「幂等」造假
    idem_key = "|".join(str(x) for x in key)
    if not store.mark_once(IDEM_DOMAIN, idem_key, _now()):
        return _ack(ctx, sc)          # 已领过：不再发货
    rewards, diff = _grant(ctx, items)
    if not rewards:
        return _ack(ctx, sc)
    if on_success is not None:
        # 写类专用 diff（35414 的 quest.delete + AHD 回灌）；只在真发货后调用，
        # 重复领走上分支 early-return，不会二次回灌任务删除/活动进度。
        return on_success(ctx, sc, diff)
    if sc_rewards:
        # 29317 有 rewards MAP（客户端 CreateCRDataUseDic 弹窗）**且**有
        # syncUpdateDiff（客户端 ReinforceNetCtrl:145-153 第一行 HandleDiff）。
        # 旧写法只回 rewards 丢弃 diff → 弹窗有数字但背包不刷新（违反 30254
        # 真帧确立的「一次 diff 原子同步」范式）。两者同时回，rewards 供弹窗、
        # diff 供背包，取自同一次 _grant 的绝对值。
        return _ack(ctx, sc, rewards=rewards, diff=diff)
    return _ack(ctx, sc, diff=diff)


def _high_exploration_reward(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    if req is None:
        return _ack(ctx, sc)
    act = int(getattr(req, "activityId", 0) or 0)
    stage = int(getattr(req, "stageId", 0) or 0)
    score = int(getattr(req, "rewardStageScore", 0) or 0)
    layer = int(getattr(req, "rewardStageLayer", 0) or 0)
    items = _reinforce_rewards(score, layer)
    return _grant_once(ctx, ("high_exploration", act, stage, score, layer),
                       items, sc, sc_rewards=True)


def _activity_quest_commit(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    if req is None:
        return _ack(ctx, sc)
    act = int(getattr(req, "id", 0) or 0)
    qid = int(getattr(req, "questId", 0) or 0)
    items = _task_rewards(qid)

    def _on_success(c, sc_cmd, res_diff):
        return _build_activity_quest_ack(c, sc_cmd, qid, act, res_diff)

    return _grant_once(ctx, ("activity_quest", act, qid), items, sc,
                       on_success=_on_success)


def _assis_factor_reward(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    act = int(getattr(req, "activityId", 0) or 0) if req is not None else 0
    return _grant_once(ctx, ("assis_factor", act), _friend_rewards(), sc)


_HANDLERS = {
    "high_exploration_reward": _high_exploration_reward,
    "activity_quest_commit": _activity_quest_commit,
    "assis_factor_reward": _assis_factor_reward,
}


def handle(ctx, cs_cmd, payload):
    spec = SPECS.get(int(cs_cmd))
    if spec is None:
        return None
    name, sc = spec
    return _HANDLERS[name](ctx, cs_cmd, payload, sc)


def register_all(verbose=False):
    n = 0
    for cs, (name, sc) in sorted(SPECS.items()):
        if REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(
            "config_grants_%s" % name, [cs], "config_grants", "P1", handle,
            shape_from="config:task / reinforce_exploration_* + official diff"))
        n += 1
    if verbose:
        print("[*] 配置发奖缺口已登记 %d 条 CS" % n)
    return n
