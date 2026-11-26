#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务 / 成就 / 周常 6 条领奖协议（30231 / 30236 / 30240 / 30506 / 30523 / 30525）。

## 为什么这 6 条是「日常循环第二道墙」

`story_handler.py` 早就把 30233（提交任务）/ 30238（一键领取）做成了配置驱动的真结算，
但**进入任务链路的入口与其它领奖口**一直是空包：

| CS | 现象 |
|---|---|
| 30231 UpgradeSchedule | 任务「进阶」点了不动，客户端 `lastSendDataList` 永不消费 |
| 30236 ClientAddSchedule | 任务列表拉不出日程，`StartWait` 永久挂起 |
| 30240 HeroOneKeyPick | 人形任务页「一键领取」按钮无响应 |
| 30506 Achievement OneKeyPick | 成就等级奖励一键领取无效 |
| 30523 / 30525 QuestPeriod | 日常/周常/周挑战活跃度奖励领不到 |

## 客户端取证（analysis/luascripts_dec/Game.Task.TaskNetworkCtrl.lua）

* `OnRecvUpgradeSchedule`：只 `HandleDiff(msg.syncUpdateDiff)`，**没有** `StartWait`
  的回调数据。而 `TaskData:UpdateTaskData` 消费 `state / acceptedTm / expiredTm /
  disappearTm / stepIdx / schedule / aim` 七个字段，**缺字段等于把本地状态清零**。
* `SC_QUEST_ClientAddSchedule`：先 `HandleDiff` 再判 ret；ret==0 分支既不
  `RemoveWait` 也不 `AddWaitData` ⇒ **成功包必须带至少一条 quest.update**，
  否则这次 StartWait 永远挂着（官方没这么设计，是因为官方一定带数据）。
* `SC_QUESTPERIOD_RewardOnePicked` 用 `CollectDiffReward(diff)` 取奖励 ⇒ 与背包同源，
  必须走 `syncUpdateDiff.resource.backpack.updates`。
* `SC_QUESTPERIOD_Detail` 的真实字段是 `daily/weekly/weeklyChallenge`（任务 id 数组）
  **加上** `dailyRewards/weeklyRewarsd/weeklyChallengeRewards`（已领档位 map，
  官方拼写 `Rewarsd` 是错的但不能改）。本地 `sections.json['30522']` 只有前三项 ⇒
  周常页永远「全部可领」，领完也不会变灰。本模块补上后三项。
* 人形任务：`UIHeroTask` 的数据源是 `ConfigData.training_task[heroData.dataId]`，
  每条含 `indx / param(等级门槛) / rewardIds / rewardCounts`；
  `HeroData:HasGetQuestReward(indx)` = `questRecord & (1 << indx) > 0`
  ⇒ 领奖就是在 `Hero.basic.questRecord` 上置位。

## 落盘（write/quest_extra.json）

    steps        {qid: stepIdx}          30231 进阶到的阶段
    quests       {qid: {...}}            30236 下发的日程快照
    achieve      {lv: ts}                成就等级已领
    period_tier  {cat: {idx: ts}}        周常活跃档位已领
    period_quest {cat: {qid: ts}}        周常单任务已领**留痕**（判据已迁到
                                         progress.json 的 quest.claim:<qid>，
                                         本桶只用于迁移与审计，不再参与判定）
    hero_quest   {uid: {indx: ts}}       人形任务已领（真值在 questRecord 位图）
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                        # noqa: E402
import account_progress as AP                                      # noqa: E402  P2 账号进度状态
import quest_progress                                              # noqa: E402  P2-04 单一领奖账本
from feature_restore import (Response, Feature, REGISTRY,          # noqa: E402
                             decode_req)
from progress_store import ProgressStore                            # noqa: E402

STATE_FILE = "quest_extra"

QUEST_STATE_RECEIVED = 1     # proto_object.QuestStateReceived
PERIOD_KEYS = {1: "dailyRewards", 2: "weeklyRewarsd", 3: "weeklyChallengeRewards"}


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now():
    return int(time.time())


def _task(qid):
    try:
        return (CFG.get("task") or {}).get(str(_int(qid))) or {}
    except Exception:
        return {}


def _rewards_of_row(row):
    """从任意配置行取 {itemId: num}（rewardIds/rewardNums 或 rewardCounts）。"""
    ids = list(row.get("rewardIds") or [])
    nums = list(row.get("rewardNums") or row.get("rewardCounts") or [])
    out = {}
    for i, cid in enumerate(ids):
        cid = _int(cid)
        if cid <= 0:
            continue
        n = _int(nums[i]) if i < len(nums) else 0
        if n > 0:
            out[cid] = out.get(cid, 0) + n
    return out


def _state(ctx):
    d = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    for k in ("steps", "quests", "achieve", "period_tier", "period_quest", "hero_quest"):
        if not isinstance(d.get(k), dict):
            d[k] = {}
    return d


def _save(ctx, d):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, d)


def _claimed_levels(ctx, fallback):
    """30507 回显用的「已领等级」全量并集（P2）。

    优先取账号进度状态（它已合并 ``ach_claimed`` / ``quest_extra.achieve``
    两个历史桶）；读不到就退回本模块的 ``achieve`` 桶，保证不比 P1 更差。
    """
    try:
        got = AP.claimed_levels(ctx.store)
        if got:
            return got
    except Exception:
        pass
    return {str(k) for k in (fallback or {}).keys()}


def _grant(ctx, gains):
    """发奖并返回 resource diff 字节（走 live 背包，绝对数量）。"""
    if not gains or ctx.live is None:
        return None
    touched = ctx.live.add_items(gains)
    if not touched:
        return None
    try:
        return ctx.live.res_diff_payload(item_ids=touched)
    except Exception as e:
        print("[!] 任务奖励 diff 构造失败: %s" % e)
        return None


def _quest_node(qid, step_idx=1, schedule=1, aim=1, accepted=None):
    """构造一条 quest.update 子消息（字段必须给全，缺字段会把客户端状态清零）。"""
    return {
        "id": int(qid),
        "state": QUEST_STATE_RECEIVED,
        "acceptedTm": int(accepted if accepted is not None else _now()),
        "expiredTm": 0,
        "disappearTm": 0,
        "stepIdx": int(step_idx),
        "schedule": int(schedule),
        "aim": int(aim),
    }


def _emit_quest(ctx, sc_cmd, nodes, resource_diff=None, rewards=None,
                extra_fill=None):
    """统一构造 quest 系应答：quest.update + 可选 resource / rewards。"""
    def fill(m):
        d = m.syncUpdateDiff
        d.flag[11] = True                       # DIFF_QUEST
        for qid, node in (nodes or {}).items():
            e = d.quest.update[int(qid)]
            for k, v in node.items():
                setattr(e, k, v)
        if resource_diff:
            d.flag[16] = True
            d.resource.ParseFromString(resource_diff)
        if hasattr(m, "rewards") and rewards:
            for iid, num in rewards.items():
                m.rewards[int(iid)] = int(num)
        if extra_fill:
            extra_fill(m)

    raw, _ = Response.build(sc_cmd, fill=fill)
    return [ctx.emit(sc_cmd, raw, "quest")] if raw is not None else None


# ---------------------------------------------------------------- 30231 进阶日程
def _upgrade_schedule(ctx, cs_cmd, payload):
    """30231 CS_QUEST_UpgradeSchedule{qusetId, questStep} -> 30232。

    客户端把任务推进到第 questStep 阶段。服务端把该阶段标成「已达目标、待提交」
    （schedule == aim），这样玩家随后点提交就能走 30233 的真实结算链路 ——
    这是离线环境下让主线真正能往前走的关键一步。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    qid = _int(getattr(req, "qusetId", 0))
    step = _int(getattr(req, "questStep", 0))
    if qid <= 0 or not _task(qid):
        ctx.log("[任务] 进阶跳过：qid=%s 不在 task 配置里" % qid)
        return None

    st = _state(ctx)
    step = max(1, step)
    node = _quest_node(qid, step_idx=step, schedule=1, aim=1)
    st["steps"][str(qid)] = step
    st["quests"][str(qid)] = node
    _save(ctx, st)

    ctx.log("[任务] 进阶 qid=%s -> step %s（schedule=aim=1，可提交）" % (qid, step))
    return _emit_quest(ctx, 30232, {qid: node})


# ---------------------------------------------------------------- 30236 补发日程
def _client_add_schedule(ctx, cs_cmd, payload):
    """30236 CS_QUEST_ClientAddSchedule{} -> 30237。

    客户端拉日程。**成功包必须带至少一条 quest.update**，否则它的
    `StartWait` 永远不结束（见模块 docstring 的取证）。
    选任务顺序：本地进行中的 -> task 表里最小 order 且未领过的主线（type=1）。
    """
    st = _state(ctx)
    claimed = {}
    try:
        claimed = (ctx.store.load("story_state") or {}).get("quests_claimed") or {}
    except Exception:
        claimed = {}

    qid = 0
    for k, node in st["quests"].items():
        if _int(k) > 0 and str(k) not in claimed:
            qid = _int(k)
            break
    if not qid:
        try:
            rows = [r for r in (CFG.get("task") or {}).values()
                    if _int(r.get("type")) == 1 and str(_int(r.get("id"))) not in claimed]
            rows.sort(key=lambda r: (_int(r.get("order")), _int(r.get("id"))))
            if rows:
                qid = _int(rows[0].get("id"))
        except Exception:
            qid = 0
    if not qid:
        ctx.log("[任务] 拉日程：没有可下发的任务")
        return None

    node = st["quests"].get(str(qid)) or _quest_node(qid)
    st["quests"][str(qid)] = node
    _save(ctx, st)
    ctx.log("[任务] 拉日程 -> 下发 qid=%s" % qid)
    return _emit_quest(ctx, 30237, {qid: node})


# ---------------------------------------------------------------- 30240 人形一键领
def _hero_onekey(ctx, cs_cmd, payload):
    """30240 CS_QUEST_HeroOneKeyPick{heroId, idx{indx:true}} -> 30241。

    `training_task[dataId]` 每条 = {indx, param(等级门槛), rewardIds, rewardCounts}；
    已领标记是 `Hero.basic.questRecord` 的位图（`rec & (1 << indx)`）。
    回包必须带**完整 Hero 节点**：客户端 HeroData 逐字段覆盖，缺字段会清零。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    uid = _int(getattr(req, "heroId", 0))
    try:
        want = {int(k) for k, v in req.idx.items() if v}
    except Exception:
        want = set()
    if uid <= 0 or not want:
        return None
    hero = ctx.hero_full(uid) if ctx.hero_full else None
    if not isinstance(hero, dict) or not hero:
        ctx.log("[任务] 人形任务领取：拿不到 uid=%s 的完整 Hero 节点，放弃（不伪造）" % uid)
        return None

    basic = hero.get("basic") or {}
    data_id = _int(basic.get("id") or 0)
    level = _int(basic.get("level") or 0)
    record = _int(basic.get("questRecord") or 0)
    try:
        rows = (CFG.get("training_task") or {}).get(str(data_id)) or []
    except Exception:
        rows = []

    gains, picked = {}, []
    for row in rows:
        indx = _int(row.get("indx"))
        if indx <= 0 or indx >= 32 or indx not in want:
            continue
        if _int(row.get("param")) > level:
            continue
        if record & (1 << indx):
            continue
        for cid, num in _rewards_of_row(row).items():
            gains[cid] = gains.get(cid, 0) + num
        record |= (1 << indx)
        picked.append(indx)

    if not picked:
        ctx.log("[任务] 人形任务 uid=%s：没有可领项（want=%s level=%s rec=%s）"
                % (uid, sorted(want), level, record))
        return None

    diff = _grant(ctx, gains)
    st = _state(ctx)
    hq = st["hero_quest"].setdefault(str(uid), {})
    for indx in picked:
        hq[str(indx)] = _now()
    _save(ctx, st)

    hero2 = json.loads(json.dumps(hero))
    hero2.setdefault("basic", {})["questRecord"] = int(record)

    def extra(m):
        d = m.syncUpdateDiff
        d.flag[9] = True                        # DIFF_HERO
        from google.protobuf import json_format
        # map 字段要**先取 entry 子消息**再 ParseDict：直接对 map 容器
        # ParseDict 会抛 TypeError（"expected message, got MessageMap"）。
        json_format.ParseDict(hero2, d.hero.update[int(uid)],
                              ignore_unknown_fields=True)

    ctx.log("[任务] 人形任务 uid=%s 领取 %s -> %s" % (uid, picked, gains))
    return _emit_quest(ctx, 30241, {}, resource_diff=diff, rewards=gains,
                       extra_fill=extra)


# ---------------------------------------------------------------- 30506 成就一键领
def _achievement_onekey(ctx, cs_cmd, payload):
    """30506 CS_ACHIEVEMENT_OneKeyPick{lvs{lv:true}} -> 30507。

    奖励来自 `achievement_level[id == lv].rewardIds/rewardNums`。
    已领集合以 `syncUpdateDiff.achievement.levelRewradsPicked` **全量**下发
    （客户端是 map 整体覆盖，只回增量会把别的档位洗掉）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    try:
        want = [int(k) for k, v in req.lvs.items() if v]
    except Exception:
        want = []
    if not want:
        return None

    try:
        rows = {_int(r.get("id")): r for r in (CFG.get("achievement_level") or [])}
    except Exception:
        rows = {}

    st = _state(ctx)
    claimed = st["achieve"]
    gains, fresh = {}, []
    for lv in want:
        if lv <= 0 or str(lv) in claimed:
            continue
        row = rows.get(lv) or {}
        part = _rewards_of_row(row)
        if not part:
            continue
        for cid, num in part.items():
            gains[cid] = gains.get(cid, 0) + num
        claimed[str(lv)] = _now()
        fresh.append(lv)

    if not fresh:
        ctx.log("[成就] 一键领取：没有可领档位（请求 %s）" % want)
        return None
    _save(ctx, st)
    # P2：成就已领档位同步进账号级进度状态（旧桶仍是发奖幂等真相源）。
    # 失败只告警，绝不影响已发出的奖励与应答。
    try:
        AP.mark_level_picked(ctx.store, fresh)
    except Exception as e:
        print("[!] 成就进度状态写入失败（不影响发奖）: %s" % e)
    # truth-ownership-migration 第三刀：成就等级已领写点收敛到 progress。
    # 30506 一键领与 30503 单领（write_handlers）都显式调唯一写入口；
    # 旧发奖幂等桶 quest_extra.achieve 继续写、不清。失败只告警不影响发奖。
    try:
        import progress_achievement
        progress_achievement.record_level_picked(
            getattr(ctx.store, "dir", None), fresh, source="achievement:30506")
    except Exception as e:
        print("[!] 成就已领 progress 写点失败（不影响发奖）: %s" % e)
    diff = _grant(ctx, gains)

    def fill(m):
        d = m.syncUpdateDiff
        d.flag[2] = True                        # DIFF_ACHIEVEMENT
        # 客户端是 map 整体覆盖：回全量并集（quest_extra + ach_claimed +
        # account_progress），只回本模块那一桶会把别的档位洗掉。
        for k in _claimed_levels(ctx, claimed):
            d.achievement.levelRewradsPicked[int(k)] = True
        if diff:
            d.flag[16] = True
            d.resource.ParseFromString(diff)
        if hasattr(m, "rewards"):
            for iid, num in gains.items():
                m.rewards[int(iid)] = int(num)

    raw, _ = Response.build(30507, fill=fill)
    ctx.log("[成就] 一键领取 %s -> %s（累计已领 %d 档）"
            % (fresh, gains, len(claimed)))
    return [ctx.emit(30507, raw, "quest")] if raw is not None else None


# ---------------------------------------------------------------- 30523 周常档位
def _active_rows(cat):
    """取 active 表第 cat 类（1=daily 2=weekly 3=weeklyChallenge）的档位列表。"""
    try:
        table = CFG.get("active") or []
        idx = _int(cat) - 1
        if 0 <= idx < len(table):
            return list(table[idx] or [])
    except Exception:
        pass
    return []


# ------------------------------------------------------- 活跃档位领奖（状态机）
# 「全部领取」与「单个档位领取」发的是同一个东西：active 档位 id，不是任务 qid。
# 客户端 TaskController:GetTaskIds 把 `taskPeriodDatas[type][stcData.id]` 塞进
# 30525 的 quest map；`stcData` 来自 ConfigData.active，首档 id 缺省为 1、
# 其余为 2..5。旧实现按 qid 查 task 表 → 全部落空 → 30526 空包 → 按钮像坏了。
#
# 档位已领真值收敛到 ProgressStore（与 quest.claim 同一账本），旧桶
# quest_extra.period_tier 退为兼容镜像：读点取并集，写点只由本模块负责。
PERIOD_TIER_KEY_FMT = "period.tier:%d:%d"       # cat:idx（claimed 桶）
PERIOD_TIER_IDEM_FMT = "claim:period:tier:%d:%d"  # 跨 30523/30525 一把锁


def _tier_store(ctx):
    """与 quest_progress.store_for 同一路径；拿不到写目录返回 None（fail-open）。"""
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    if not write_dir:
        return None
    try:
        return ProgressStore(write_dir)
    except Exception as e:
        print("[!] 活跃档位进度账本不可用: %s" % e)
        return None


def _tier_index(rows, aid):
    """active 档位 id -> 1 起下标；首档无 id 字段，按位置视作 1。"""
    try:
        target = int(aid)
    except (TypeError, ValueError):
        return None
    if target <= 0 or not rows:
        return None
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            continue
        raw = row.get("id")
        try:
            rid = int(raw) if raw is not None else i
        except (TypeError, ValueError):
            rid = i
        if rid == target:
            return i
    return None


def _tier_legacy(st, cat, idx):
    return str(idx) in (st["period_tier"].get(str(cat)) or {})


def _tier_claim(ctx, st, cat, idx, source):
    """登记档位已领；返回 True 仅表示**本次真的发了奖**。

    * 旧桶里有、状态机里没有（存量账号）→ 只补写状态机，不发奖；
    * 状态机里已有 → replay，零发放；
    * 两侧都没有 → claim + 旧桶镜像，返回 True。
    """
    key = PERIOD_TIER_KEY_FMT % (cat, idx)
    legacy = _tier_legacy(st, cat, idx)
    store = _tier_store(ctx)
    if store is None:
        return False                         # 无账本：旧桶仍挡重复，不发奖
    try:
        if isinstance(store.get(key), dict):
            return False
    except Exception as e:
        print("[!] 活跃档位已领查询失败（回旧桶）: %s" % e)
        return False
    fresh = False
    try:
        r = store.claim(
            key, "period_tier:%d:%d" % (cat, idx),
            reason="period_tier",
            source=("migrate:period_tier:%d:%d" % (cat, idx)) if legacy
                   else str(source),
            idem_key=PERIOD_TIER_IDEM_FMT % (cat, idx))
        if getattr(r, "replay", False):
            return False
        fresh = not legacy
    except Exception as e:
        print("[LEDGER-ALERT] 活跃档位 claim 失败（退回旧桶）: %s" % e)
        fresh = not legacy
    if fresh or legacy:
        st["period_tier"].setdefault(str(cat), {})[str(idx)] = _now()
        _save(ctx, st)
    return fresh


def _period_detail(ctx):
    """构造带已领状态的 30522 详情（nc_handlers 下发 30522 时也用它）。"""
    base = {}
    if ctx.shard is not None:
        base = ctx.shard.frame(30522) or {}
    st = _state(ctx)
    fill_d = {
        "daily": base.get("daily") or [],
        "weekly": base.get("weekly") or [],
        "weeklyChallenge": base.get("weeklyChallenge") or [],
    }
    # 读点取并集：状态机（新真相）+ period_tier 旧桶（兼容镜像）。
    # 只回增量会让客户端整体覆盖 map 时把别的档位洗掉，所以每次都回全量。
    state_tiers = {}
    store = _tier_store(ctx)
    if store is not None:
        try:
            for k in store.claimed():
                parts = str(k).split(":")
                if len(parts) == 4 and parts[0] == "period" and parts[1] == "tier":
                    state_tiers.setdefault(_int(parts[2]), set()).add(_int(parts[3]))
        except Exception as e:
            print("[!] 活跃档位状态机读点失败（仅用旧桶）: %s" % e)
    for cat, key in PERIOD_KEYS.items():
        tiers = {_int(k) for k in (st["period_tier"].get(str(cat)) or {}) if _int(k) > 0}
        tiers |= {i for i in state_tiers.get(cat, ()) if i > 0}
        fill_d[key] = {str(i): True for i in sorted(tiers)}
    return fill_d


def _push_period_detail(ctx):
    """领奖后补推一条 30522，让周常页立刻变灰（否则要重开界面才刷新）。"""
    try:
        import nc_registry as R
        from google.protobuf import json_format
        fill_d = _period_detail(ctx)
        cls = R.REG.msg_class_by_cmd(30522)
        if cls is None:
            return None
        m = cls()
        m.ret = 0
        json_format.ParseDict(fill_d, m, ignore_unknown_fields=True)
        raw = m.SerializeToString()
        return ctx.emit(30522, raw, "quest")
    except Exception as e:
        print("[!] 周常详情补推失败: %s" % e)
        return None


def _period_tier_pick(ctx, cs_cmd, payload):
    """30523 CS_QUESTPERIOD_RewardPicked{cat, idx} -> 30524。

    `cat` = eTaskPeriodType（1 日常 / 2 周常 / 3 周挑战），
    `idx` = active[cat-1] 里的档位下标（1 起）。官方只 HandleDiff，不弹奖励。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    cat = _int(getattr(req, "cat", 0))
    idx = _int(getattr(req, "idx", 0))
    rows = _active_rows(cat)
    if idx <= 0 or idx > len(rows):
        ctx.log("[周常] 档位领取跳过：cat=%s idx=%s（共 %d 档）" % (cat, idx, len(rows)))
        return None

    st = _state(ctx)
    gains = _rewards_of_row(rows[idx - 1])
    if not gains:
        ctx.log("[周常] 档位 cat=%s idx=%s 无奖励配置" % (cat, idx))
        return None

    if not _tier_claim(ctx, st, cat, idx, "period:30523"):
        ctx.log("[周常] 档位 cat=%s idx=%s 已领过（状态机幂等跳过）" % (cat, idx))
        return None
    diff = _grant(ctx, gains)

    def fill(m):
        d = m.syncUpdateDiff
        if diff:
            d.flag[16] = True
            d.resource.ParseFromString(diff)

    raw, _ = Response.build(30524, fill=fill)
    out = [ctx.emit(30524, raw, "quest")] if raw is not None else []
    extra = _push_period_detail(ctx)
    if extra:
        out.append(extra)
    ctx.log("[周常] 档位 cat=%s idx=%s -> %s" % (cat, idx, gains))
    return out or None


def _period_one_pick(ctx, cs_cmd, payload):
    """30525 CS_QUESTPERIOD_RewardOnePicked{quest{id:true}, cat} -> 30526。

    按任务 id 逐个领（周常任务是 task 表里的普通任务行），奖励走 `rewards` 顶层
    + resource diff —— 客户端对这条 SC 会 `CollectDiffReward` 弹奖励页。

    P2-04b 起「已领」判据从本模块的 `period_quest[cat][qid]` 换成
    `quest_progress.claim_quest()`（统一账本 `quest.claim:<qid>`）。这样
    30233/30238 的「快速领取」与本协议领同一个任务时，第二方拿到 replay 直接
    跳过，不会双发 —— 以前两本账互不知情，同一任务能被两条协议各发一次。
    `period_quest` 仍继续写，但只作审计留痕，**不再作为判据**。

    ⚠️ 2026-11-23「全部领取不生效」根因：客户端 `GetTaskIds` 往 quest map
    里塞的是 **active 档位 id**（2/3/4/5，`taskPeriodDatas[type][stcData.id]`），
    不是任务 qid。旧实现只按 qid 查 task 表，档位 id 全部落空 → 30526 空包。
    现在按 active 档位表分流：档位 id 走 `_tier_claim`（与 30523 共用
    `period.tier:<cat>:<idx>` 状态机 key 和一把幂等锁），真任务 qid 仍走
    `quest_progress.claim_quest()`。两条路都从配置表取奖励，不造数。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    cat = _int(getattr(req, "cat", 0))
    try:
        want = [int(k) for k, v in req.quest.items() if v]
    except Exception:
        want = []
    if not want:
        return None

    st = _state(ctx)
    shadow = st["period_quest"].setdefault(str(cat), {})
    store = quest_progress.store_for(ctx)
    quest_progress.migrate_legacy_claims(store)
    gains, fresh = {}, []
    rows = _active_rows(cat)

    # A) 活跃度档位奖励（「全部领取」的实际载荷）。档位 id 与 30523 的 idx
    #    同号（active 表首档 id 缺省=1），因此两条协议共用同一把状态机锁。
    for aid in want:
        idx = _tier_index(rows, aid)
        if idx is None:
            continue
        part = _rewards_of_row(rows[idx - 1])
        if not part:
            ctx.log("[周常] 档位 id=%s 无奖励配置，跳过" % aid)
            continue
        if not _tier_claim(ctx, st, cat, idx, "period:30525:tier"):
            ctx.log("[周常] 档位 id=%s 已由其他协议领取，本次零发放" % aid)
            continue
        for cid, num in part.items():
            gains[cid] = gains.get(cid, 0) + num
        fresh.append(aid)

    # B) 真正的周期任务 qid（历史调用方仍可能直接传任务 id）。
    for qid in want:
        if qid <= 0 or _tier_index(rows, qid) is not None:
            continue
        # P2-04c：condition-28 周期任务（6400/6401/9600/9601）在本协议也要
        # 门控。只拦 30238 会留下「主页快速领取被拦、周期页点一下就领到」的
        # 漏洞 —— 两条协议必须共用 `quest_progress.blocks()` 同一判据。
        if quest_progress.blocks(store, qid):
            ctx.log("[周常] 任务 %s 完成条件未达成，拒绝领取" % qid)
            continue
        part = _rewards_of_row(_task(qid))
        if not part:
            ctx.log("[周常] 任务 %s 无奖励配置，跳过" % qid)
            continue
        if not quest_progress.claim_quest(store, qid, "quest_reward",
                                          "period:%d" % cat):
            ctx.log("[周常] 任务 %s 已由其他协议领取，本次零发放" % qid)
            continue
        for cid, num in part.items():
            gains[cid] = gains.get(cid, 0) + num
        shadow[str(qid)] = _now()
        fresh.append(qid)

    if not fresh:
        return None
    _save(ctx, st)
    diff = _grant(ctx, gains)

    def fill(m):
        d = m.syncUpdateDiff
        if diff:
            d.flag[16] = True
            d.resource.ParseFromString(diff)
        if hasattr(m, "rewards"):
            for iid, num in gains.items():
                m.rewards[int(iid)] = int(num)

    raw, _ = Response.build(30526, fill=fill)
    out = [ctx.emit(30526, raw, "quest")] if raw is not None else []
    extra = _push_period_detail(ctx)
    if extra:
        out.append(extra)
    ctx.log("[周常] 单任务 cat=%s 领取 %s -> %s" % (cat, fresh, gains))
    return out or None


def register_all():
    REGISTRY.register(Feature(
        "quest_upgrade_schedule", [30231], STATE_FILE, "P1", _upgrade_schedule,
        shape_from="Game.Task.TaskNetworkCtrl:OnRecvUpgradeSchedule + config:task"))
    REGISTRY.register(Feature(
        "quest_client_add_schedule", [30236], STATE_FILE, "P1", _client_add_schedule,
        shape_from="TaskNetworkCtrl:SC_QUEST_ClientAddSchedule(必须带 quest.update)"))
    REGISTRY.register(Feature(
        "quest_hero_onekey", [30240], STATE_FILE, "P1", _hero_onekey,
        shape_from="hero.training_task[dataId] + Hero.basic.questRecord 位图"))
    REGISTRY.register(Feature(
        "achievement_onekey", [30506], STATE_FILE, "P1", _achievement_onekey,
        shape_from="config:achievement_level + SC_ACHIEVEMENT_SyncUpdateDiff"))
    REGISTRY.register(Feature(
        "quest_period_tier", [30523], STATE_FILE, "P1", _period_tier_pick,
        shape_from="config:active[cat-1][idx-1] + SC_QUESTPERIOD_Detail"))
    REGISTRY.register(Feature(
        "quest_period_one", [30525], STATE_FILE, "P1", _period_one_pick,
        shape_from="config:task + SC_QUESTPERIOD_RewardOnePicked.rewards"))


register_all()
