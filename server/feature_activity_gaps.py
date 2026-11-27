#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""活动类 7 条协议缺口（28 条真该补之第二批，2026-11-21）。

分档（三组 Explore 调研逐条读过 client completion 回调）：

====================  =============  ==========================================
CS                    SC             关键约束（崩溃边界 / 真值）
====================  =============  ==========================================
35221 Flappy_Settle   35222          rewards 是 MAP；score 回显 CS；档位按配置
35223 Flappy_Progress 35224          progress 单值；flappy_bird.progress_precent
35225 Flappy_SelfRank 35226          beyond/highest 单值；account 派生
38006 TinyGame_Reward 38007          rewards MAP；activity_tiny_game_point 按 level 折算
34021 WC_RankPage     34022          **selfRange 必须 SetInParent**（msg.selfRange.inRank 无守卫）
35901 TinyGame_Settle 35902          **game 必须 SetInParent**（singleMsg.uid 无守卫）
25200 TreasureHunt_Dig 25201         **actData 必须 SetInParent**（msg.actData.actId 无守卫）
====================  =============  ==========================================

## 后 3 条是「空包必崩」的安全项

PITFALLS BF：客户端回调对 singular 子消息做无保护二级索引，空包 → nil 索引 →
LuaException。修法统一为 `m.<子消息>.SetInParent()` 先让子消息上 wire，再填
请求回显的真值（actId/uid/rankCat 都来自 CS，不是编造）。

## 真值口径（诚实边界）

- **score/uid/actId/rankCat/level**：一律回显 CS 请求，服务端不编造玩家分数。
- **rewards（35221/38006/25200）**：从官服配置表折算，不手写数值：
  flappy_bird.progress_award_data / activity_tiny_game_point.level_reward_* /
  activity_treasurehunt_treasure_detail.rewardIds+Nums。
- **highest/beyond（35225）**：本服无跨局排行榜，用请求/account 可知分数；
  真名次单机永远拿不到 → 诚实 0，不编造 NPC 分数。
- **34021 的 rank[]**：他人榜单机无真值 → 留空数组（客户端 ipairs 安全）。
  真实名次需抓包，登记边界。

## 真发货（P0-01，2026-11-22）
35221/38006/25200 的 rewards 不再只是 SC 弹窗字段：handler 先按业务自然键
`mark_once`（落 `write/activity_gaps_claims.json`），命中首次才 `grant` 真入包
（资源真相 `write/resource.json`），再把 `res_diff_payload` 灌进 SC 的
`syncUpdateDiff.resource`。SC rewards 仅作客户端弹窗回显（配置绝对值），
幂等命中/无发货能力时留空 —— 绝不「弹奖励不发货」。读类 35223/35225/34021/
35901 仍不构造 diff，沿用 `_clear_sync_diff` 自动清理；34022 无 syncUpdateDiff。

⚠️ 35222/38007/25201 的 resource diff 依赖 `nc_handlers.DIFF_KEEP_CMDS`
   登记（P0-01 team-lead 裁定 A 已补入），否则完整 Dispatcher 的通用清 diff
   会把内嵌 resource 抹成 0B，退化成「弹奖励不发货」。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nc_registry import REG  # noqa: E402
from feature_restore import (Response, Feature, REGISTRY, decode_req,  # noqa: E402
                             FeatureStore, build_write_ack)
import time as _time  # noqa: E402

# CS -> (语义名, 配对 SC)
SPECS = {
    35221: ("flappy_settle", 35222),
    35223: ("flappy_progress", 35224),
    35225: ("flappy_self_rank", 35226),
    38006: ("tinygame_reward", 38007),
    34021: ("wc_rank_page", 34022),
    35901: ("tinygame_settle", 35902),
    25200: ("treasure_dig", 25201),
    # 历史活动（type18 ActivityHistoryTinyGame）专属三条：此前完全空包、
    # 不落盘，任务刷新与积分领奖重登即丢。接入同一套配置折算 + 真发货链。
    25100: ("htg_refresh_single", 25101),
    25102: ("htg_refresh_all", 25103),
    25104: ("htg_active_reward", 25105),
}

# 领奖幂等落盘域：write/activity_gaps_claims.json（替代旧的进程内 `_CLAIMED = set()`）。
# 三条真发货（35221/38006/25200）按业务自然键只发一次；落盘 mark_once /
# Backpack.grant(dedupe_key=) 复用 feature_restore 原语，跨冷启仍只发一次。
IDEM_BUCKET = "activity_gaps_claims"


def _store_of(ctx):
    """幂等落盘 store：优先 ctx.store；缺失时从 ctx.live.dir 派生（同一账号目录）。"""
    st = getattr(ctx, "store", None)
    if st is not None:
        return st
    live = getattr(ctx, "live", None)
    d = getattr(live, "dir", None)
    return FeatureStore(d) if d else None


def _now():
    return _time.strftime("%Y-%m-%dT%H:%M:%S", _time.localtime())


# ---------------------------------------------------------------- 配置真值
def _cfg(name):
    try:
        import config_tables as C
        return C.get(name)
    except Exception:
        return None


def _flappy_cfg(bird_id=1):
    rows = _cfg_rows("flappy_bird")
    for r in rows:
        if int(r.get("bird_id", 0)) == int(bird_id):
            return r
    return rows[0] if rows else {}


def _award_map(items):
    """[{itemId,count}] -> {itemId: count}（proto3 map<int32,int32>）。"""
    out = {}
    for it in items or []:
        try:
            iid = int(it.get("itemId", 0))
            cnt = int(it.get("count", 0))
            if iid > 0 and cnt > 0:
                out[iid] = out.get(iid, 0) + cnt
        except (TypeError, ValueError):
            continue
    return out


def _cfg_rows(name):
    """配置表可能是 [row,...] 或 [[row,...]] （PITFALLS：嵌套层数不统一）。"""
    v = _cfg(name) or []
    if isinstance(v, list) and len(v) == 1 and isinstance(v[0], list):
        return v[0]
    return v if isinstance(v, list) else []


def _tinygame_rewards(act_id, level):
    rows = _cfg_rows("activity_tiny_game_point")
    for r in rows:
        if not isinstance(r, dict):
            continue
        if int(r.get("id", 0)) == int(act_id) and int(r.get("level", 0)) == int(level):
            ids = r.get("level_reward_ids") or []
            nums = r.get("level_reward_nums") or []
            return {int(i): int(n) for i, n in zip(ids, nums) if int(i) > 0 and int(n) > 0}
    return {}


def _treasure_rewards(seq):
    """seq -> 配置 rewardIds/rewardNums（activity_treasurehunt_treasure_detail）。"""
    rows = _cfg_rows("activity_treasurehunt_treasure_detail")
    for r in rows:
        if not isinstance(r, dict):
            continue
        if int(r.get("sequence", -1)) == int(seq):
            ids = r.get("rewardIds") or []
            nums = r.get("rewardNums") or []
            return {int(i): int(n) for i, n in zip(ids, nums) if int(i) > 0 and int(n) > 0}
    return {}


# ---------------------------------------------------------------- 应答构造
def _emit(ctx, sc, fill=None, tag="activity_gaps"):
    data, _ = Response.build(sc, fill=fill)
    if data is None:
        return None
    return [ctx.emit(sc, data, tag)]


def _grant_and_emit(ctx, sc, pairs, dedupe_key, extra_fill=None,
                    tag="activity_gaps"):
    """配置奖励真发货 + SC 弹窗回显 + 资源 diff（35221/38006/25200 统一走这里）。

    - ``pairs``：配置表折算出的 ``[(itemId, count), ...]``；
    - ``dedupe_key``：业务自然键，落 ``activity_gaps_claims.json`` 幂等；
    - ``extra_fill``：回显字段（score / actData 等，值来自 CS 请求，不编造）；
    - SC ``rewards`` **只做客户端弹窗回显**（填配置绝对值）；资源真相是
      ``write/resource.json``，客户端以 ``syncUpdateDiff.resource`` 刷新余额。

    幂等命中或没有发货能力（薄 ctx）时 ``rewards`` 留空 —— 绝不「弹奖励不发货」。
    """
    popup = {}
    for iid, cnt in pairs:
        try:
            iid, cnt = int(iid), int(cnt)
        except (TypeError, ValueError):
            continue
        if iid > 0 and cnt > 0:
            popup[iid] = popup.get(iid, 0) + cnt

    touched, diff = [], None
    # 配置缺奖励：不发货、也不占用幂等 key（缺表时回明确 ret，不伪造资源、
    # 更不能让空奖励把后续有效领取误拦 —— res→0 绝不作为幂等证据）。
    real_pairs = list(popup.items())
    store = _store_of(ctx)
    live = getattr(ctx, "live", None)
    backpack = getattr(ctx, "backpack", None)
    dk = str(dedupe_key) if dedupe_key is not None else None
    if real_pairs and dk is not None and store is not None:
        if backpack is not None:
            # 首选：Backpack.grant 自带 mark_once(dedupe_bucket) + 资源 diff
            touched, diff = backpack.grant(real_pairs, dedupe_key=dk,
                                           dedupe_bucket=IDEM_BUCKET)
        elif live is not None:
            # 兜底：薄 ctx 有 live 无 backpack 时，自己 mark_once + add_items
            if store.mark_once(IDEM_BUCKET, dk, _now()):
                touched = live.add_items(real_pairs, reason=tag)
                if touched:
                    try:
                        diff = live.res_diff_payload(item_ids=touched)
                    except Exception:
                        diff = None
    if not touched:
        popup = {}                      # 幂等命中 / 无发货能力 → 不弹窗

    # 统一走 build_write_ack（rewards 自动选字段、diff 自动灌 resource + flag）。
    # 不在本函数里另起 Response.build(sc, ...)：那是动态命令号构造点，
    # diff_whitelist 闸门要求每次新增都人工复核，复用统一构造器最稳。
    acks = build_write_ack(ctx, sc, ret=0, rewards=popup or None, diff=diff)
    if not acks or not acks[0]:
        return None
    raw = acks[0][1]
    if extra_fill and raw is not None:
        # 回显字段（score / actData）来自 CS，build_write_ack 不覆盖 → 补填后再序列化
        m = REG.msg_class(REG.fq_of(sc))()
        m.ParseFromString(raw)
        extra_fill(m)
        raw = m.SerializeToString()
    return [ctx.emit(sc, raw, tag)]


def _flappy_settle(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    score = int(getattr(req, "score", 0) or 0) if req is not None else 0
    act_id = int(getattr(req, "actLongId", 0) or 0) if req is not None else 0
    bird_id = int(getattr(req, "birdId", 1) or 1) if req is not None else 1
    cfg = _flappy_cfg(bird_id)
    # 按分数选档：progress_award_data 是按档数组，每档无明确门槛字段 →
    # 只按「已过档数」保守折算，不编造 beyond 数值。
    awards = cfg.get("progress_award_data") or []
    reward = _award_map(awards[0]) if awards else {}
    # 真发货 + diff；score 回显 CS（自然键 act+bird：同一档只发一次）。
    return _grant_and_emit(
        ctx, sc, list(reward.items()), ("flappy_settle", act_id, bird_id),
        extra_fill=lambda m: setattr(m, "score", score),
        tag="activity_gaps:flappy_settle")


def _flappy_progress(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    cfg = _flappy_cfg(getattr(req, "birdId", 1) if req is not None else 1)
    # progress_precent 是每档百分比数组：本服无跨局进度存档，回 0（诚实）。
    return _emit(ctx, sc, lambda m: setattr(m, "progress", 0),
                 "activity_gaps:flappy_progress")


def _flappy_self_rank(ctx, cs, payload, sc):
    # 单机无他人榜 → beyond=0 / highest=0，不编造 NPC 分数。
    return _emit(ctx, sc, tag="activity_gaps:flappy_self_rank")


def _tinygame_reward(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    act_id = int(getattr(req, "actLongId", 0) or 0) if req is not None else 0
    level = int(getattr(req, "level", 0) or 0) if req is not None else 0
    reward = _tinygame_rewards(act_id, level)
    return _grant_and_emit(
        ctx, sc, list(reward.items()), ("tinygame_reward", act_id, level),
        tag="activity_gaps:tinygame_reward")


def _wc_rank_page(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    cat = int(getattr(req, "rankCat", 0) or 0) if req is not None else 0
    hist = bool(getattr(req, "history", False)) if req is not None else False
    def _fill(m):
        m.rankCat = cat
        m.history = hist
        # ⚠️ selfRange 是 singular message，客户端 `msg.selfRange.inRank` 无守卫
        # → 必须 SetInParent 让子消息上 wire（PITFALLS BM 同源）。
        m.selfRange.SetInParent()
        m.selfRange.inRank = False
        # rank[] 他人榜单机无真值，留空（客户端 ipairs 安全）
    return _emit(ctx, sc, _fill, "activity_gaps:wc_rank")


def _tinygame_settle(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    uid = int(getattr(req, "uid", 0) or 0) if req is not None else 0
    score = int(getattr(req, "score", 0) or 0) if req is not None else 0
    def _fill(m):
        # ⚠️ game.uid 无守卫（ActivityFrameController:UpdateSingleTinyGame）
        m.game.SetInParent()
        m.game.uid = uid
        m.game.score = score
    return _emit(ctx, sc, _fill, "activity_gaps:tinygame_settle")


def _treasure_dig(ctx, cs, payload, sc):
    req = decode_req(cs, payload)
    act_id = int(getattr(req, "actId", 0) or 0) if req is not None else 0
    seq = int(getattr(req, "seq", 0) or 0) if req is not None else 0
    reward = _treasure_rewards(seq)

    def _fill(m):
        # ⚠️ msg.actData.actId 无守卫，空包必崩
        m.actData.SetInParent()
        m.actData.actId = act_id

    return _grant_and_emit(
        ctx, sc, list(reward.items()), ("treasure_dig", act_id, seq),
        extra_fill=_fill, tag="activity_gaps:treasure_dig")


# ------------------------------------------------- 历史活动（type18）专项
# 客户端模块 ActivityHistoryTinyGame：25100/25102/25104 此前走通用空 ack，
# 任务刷新与积分领奖不落盘、重登即丢。这里复用本文件已有的配置折算 + 真发货链。
# 真值口径：actId/taskId/need_point/reward 全部来自随包配置表或 CS 请求，
# 不编造玩家分数 / 排名；active 只在玩家真实领到某档后按该档 need_point 抬高。
HTG_STATE = "history_tinygame"


def _htg_main_cfg():
    rows = _cfg_rows("activity_tiny_game_main")
    return rows[0] if rows and isinstance(rows[0], dict) else {}


def _htg_point_rows(act_id):
    out = []
    for r in _cfg_rows("activity_tiny_game_point"):
        if isinstance(r, dict) and int(r.get("id", 0)) == int(act_id):
            out.append(r)
    return sorted(out, key=lambda r: int(r.get("level", 0)))


def _htg_load(ctx):
    store = _store_of(ctx)
    if store is None:
        return {}
    try:
        return store.load(HTG_STATE) or {}
    except Exception:
        return {}


def _htg_save(ctx, data):
    store = _store_of(ctx)
    if store is None:
        return False
    try:
        store.save(HTG_STATE, data)
        return True
    except Exception as e:
        print(f"[!] 历史活动状态落盘失败: {e}")
        return False


def _htg_row(data, act_id):
    key = str(int(act_id))
    row = dict(data.get(key) or {})
    data[key] = row
    return row


def _htg_refresh_single(ctx, cs, payload, sc):
    """25100：换一条每日任务。taskId 来自 activity_tiny_game_main 配表。"""
    req = decode_req(cs, payload)
    act = int(getattr(req, "actId", 0) or 0) if req is not None else 0
    old = int(getattr(req, "toReplaceTaskId", 0) or 0) if req is not None else 0
    cfg = _htg_main_cfg()
    daily = [int(x) for x in (cfg.get("activity_daily_task") or [])]
    pool = daily + [int(x) for x in (cfg.get("task_list") or [])]
    st = _htg_load(ctx)
    row = _htg_row(st, act)
    cur = [int(x) for x in (row.get("dailyTask") or daily)]
    candidates = [t for t in pool if t not in cur]
    new_id = candidates[0] if candidates else old
    if old and old in cur and new_id:
        cur[cur.index(old)] = new_id
    row["dailyTask"] = cur
    row["refreshTime"] = int(row.get("refreshTime") or 0) + 1
    _htg_save(ctx, st)

    def _fill(m):
        m.newTaskId = int(new_id)

    return _emit(ctx, sc, _fill, "activity_gaps:htg_refresh_single")


def _htg_refresh_all(ctx, cs, payload, sc):
    """25102：整批刷新每日任务 + nextExpiredTm 未来化。"""
    req = decode_req(cs, payload)
    act = int(getattr(req, "actId", 0) or 0) if req is not None else 0
    cfg = _htg_main_cfg()
    daily = [int(x) for x in (cfg.get("activity_daily_task") or [])]
    limit = int(cfg.get("daily_task_max") or len(daily))
    pool = daily + [int(x) for x in (cfg.get("task_list") or [])]
    st = _htg_load(ctx)
    row = _htg_row(st, act)
    seed = int(row.get("taskSeq") or 0)
    picked = ([pool[(seed + i) % len(pool)] for i in range(min(limit, len(pool)))]
              if pool else [])
    row["dailyTask"] = picked
    row["taskSeq"] = seed + len(picked)
    row["refreshTime"] = 0
    _htg_save(ctx, st)

    def _fill(m):
        m.newTaskId.extend(int(x) for x in picked)
        m.nextExpiredTm = int(_time.time()) + 86400

    return _emit(ctx, sc, _fill, "activity_gaps:htg_refresh_all")


def _htg_active_reward(ctx, cs, payload, sc):
    """25104：积分档领奖。all=false 时 CS.active 就是该档 need_point（客户端传参语义）。"""
    req = decode_req(cs, payload)
    act = int(getattr(req, "actId", 0) or 0) if req is not None else 0
    all_flag = bool(getattr(req, "all", False)) if req is not None else False
    point = int(getattr(req, "active", 0) or 0) if req is not None else 0
    rows = _htg_point_rows(act)
    st = _htg_load(ctx)
    row = _htg_row(st, act)
    picked = row.get("picked") or {}
    pairs, chosen = {}, []
    for r in rows:
        lvl = int(r.get("level", 0))
        need = int(r.get("need_point", 0))
        if str(lvl) in picked:
            continue
        if all_flag:
            # all=true 时 CS.active=0（客户端源码），无可达档位真值；用落盘
            # 已确认达标的最大 active 保守筛选，未达标不发。
            reached = int(row.get("active") or 0)
            if not reached or need > reached:
                continue
        elif point <= 0 or need != point:
            # 单档：CS.active 精确对应档位 need_point，不匹配就不发。
            continue
        ids, nums = r.get("level_reward_ids") or [], r.get("level_reward_nums") or []
        for iid, num in zip(ids, nums):
            iid, num = int(iid), int(num)
            if iid > 0 and num > 0:
                pairs[iid] = pairs.get(iid, 0) + num
        chosen.append(lvl)
    if not chosen or not pairs:
        return _emit(ctx, sc, None, "activity_gaps:htg_active_reward:empty")
    result = _grant_and_emit(ctx, sc, list(pairs.items()),
                             ("htg_active", act, tuple(chosen)),
                             tag="activity_gaps:htg_active_reward")
    if result:
        for lvl in chosen:
            picked[str(lvl)] = int(_time.time())
        row["picked"] = picked
        if not all_flag and point > int(row.get("active") or 0):
            row["active"] = point
        _htg_save(ctx, st)
    return result


def patch_concrete(sc_cmd, raw, store):
    """把历史活动账号进度叠加到 33742/33745 的 activityTinyGame（登录回灌）。

    只写账号落盘真值：dailyTask / active / pickedActiveReward。基线里已有的
    actId / nextExpiredTm 由 nc_time_patch / activity_single 负责，这里不覆盖。
    """
    if sc_cmd not in (33742, 33745) or store is None:
        return None
    fq = ("proto_csmsg.SC_ACTIVITY_ConcreteInfos" if sc_cmd == 33742
          else "proto_csmsg.SC_ACTIVITY_SingleConcreteInfo")
    cls = REG.msg_class(fq)
    if cls is None:
        return None
    try:
        m = cls()
        m.ParseFromString(raw or b"")
        if not m.HasField("activityTinyGame"):
            return None
        state = store.load(HTG_STATE) or {}
        row = None
        for v in state.values():
            if isinstance(v, dict):
                row = v
                break
        if not row:
            return None
        tg = m.activityTinyGame
        changed = False
        daily = [int(x) for x in (row.get("dailyTask") or [])]
        if daily and list(tg.dailyTask) != daily:
            tg.ClearField("dailyTask")
            tg.dailyTask.extend(daily)
            changed = True
        active = int(row.get("active") or 0)
        if active > int(tg.active):
            tg.active = active
            changed = True
        picked = row.get("picked") or {}
        need_by_level = {int(r.get("level", 0)): int(r.get("need_point", 0))
                         for r in _htg_point_rows(int(tg.actId or 1))}
        for lvl in picked:
            need = need_by_level.get(int(lvl), 0)
            # proto 的 value 是 bool（客户端只判 key 存在），落盘时间戳仅作审计。
            if need and need not in tg.pickedActiveReward:
                tg.pickedActiveReward[need] = True
                changed = True
        if not changed:
            return None
        return m.SerializeToString()
    except Exception as e:
        print(f"[!] 历史活动回灌异常（{sc_cmd}）: {e}")
        return None


_HANDLERS = {
    "flappy_settle": _flappy_settle,
    "flappy_progress": _flappy_progress,
    "flappy_self_rank": _flappy_self_rank,
    "tinygame_reward": _tinygame_reward,
    "wc_rank_page": _wc_rank_page,
    "tinygame_settle": _tinygame_settle,
    "treasure_dig": _treasure_dig,
    "htg_refresh_single": _htg_refresh_single,
    "htg_refresh_all": _htg_refresh_all,
    "htg_active_reward": _htg_active_reward,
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
            "activity_gaps_%s" % name, [cs], "activity_gaps", "P1", handle,
            shape_from="client BF guards + config_tables"))
        n += 1
    if verbose:
        print("[*] 活动缺口已登记 %d 条 CS" % n)
    return n
