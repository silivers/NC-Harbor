#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主线任务进度真值（P2-04）：`stageId -> 主线任务` 与「关卡通关」计数。

## 为什么需要它

30233 `CS_QUEST_CommitQuest` / 30238 `CS_QUEST_OneKeyPick` 是**通用任务提交协议**，
旧实现只校验「qid 在 task 配置表里存在」就发奖 + 写完成记录 —— 构造一个请求
就能把 186 条主线奖励全部领走。要修就必须有**进度真值**，而主线任务的进度
真值只有一个来源：**关卡通关**（`task_step.finish_condition == [1, stageId]`）。

本模块只做三件事：
  1. 从配置推导 `stageId -> [主线 qid]`（**不硬编码常量表**，避免与配置漂移）；
  2. 定义进度 key（`quest.task:<qid>`）与目标值 `aim` 的唯一来源；
  3. 一次性把存量账号的「旧通关记录」seed 进进度存储（否则升级当天主线停摆）。

真正的写盘仍由 `progress_store.ProgressStore` 负责（唯一真相源
`write/progress.json`，每次推进落一条 `domain=progress` 账本行）。

## 映射是怎么算出来的（可复核）

`config_tables.get("task_step")` = 4900 行，结构是
`{qid: [ {"finish_condition": [type, param], "finish_value"?: int}, ... ]}`。
⚠️ 实测 `finish_condition` 是**扁平二元组** `[type, param]`（不是 `[[type, param]]`），
且 828 个 step 元素是**空 list**（活动/英雄任务族的占位），必须跳过非 dict 元素。

判定「通关某关」= `finish_condition[0] == 1`，`finish_condition[1]` 即 `stageId`。

**必须先用 `story_rules.json` 的 186 条主线白名单过滤。** 反例（别删这段）：
不过滤直接遍历全表、只保留 `param` 在 `sector_stage` 配置里的行，会得到
**260 个 sid / 320 个 qid**（混入活动/英雄/战令任务族），比正确值 62 大 5 倍；
连 `sector_stage` 存在性都不筛则是 314 sid / 374 qid。过滤后正好 **58 sid / 62 qid**。

三个一对多（同一个关卡推进多条主线，正常配置，不是脏数据）：
    1110 -> [6, 8999]
    1112 -> [7, 21, 9000]
    2115 -> [11, 22]

## 门控口径（只有 62 条参与门控，其余 124 条 fail-open）

实测（2026-11-22 全量复核，别改成约数）：**62 条 gateable 的 `aim` 全为 1**
（`finish_value` 缺失或就是 1）；多 stage step 的主线 **0 例**、`finish_value`
冲突 **0 例**。所以本门控在这 62 条上的实际语义是「**该关卡是否通关过**」的
布尔判定，不是「刷够 N 次」。`aim > 1` 只可能出现在 124 条**非门控**主线上
（如 1103 的录制 aim = 5），而那些根本不参与门控 —— 所以 `aim_of` 的三级回落
在这 62 条上是恒等的，保留回落链是为了口径统一、避免两处各算一套。

186 条主线里只有 62 条是「关卡通关」条件；另外 124 条是计数器条件
（`finish_condition[0]` = 108/109/305/603… 或只有单元素 `[108]`），本模块
**没有**它们的真值来源，因此 `is_gateable()` 返回 False，`blocks()` 恒 False
（放行）—— 宁可少拦，也不能把玩家卡死在一条我们算不出进度的任务上。
首次遇到非门控主线时打一条 `weak/ungated` 日志（模块级 flag，只打一次）。

## 顺序铁律（seed 与在线扇出必须用不同真相源）

* **seed（一次性迁移）**：读**旧**真相源（`first_clear.legacy_cleared` →
  `battle_first_clear` / `sector_stage.stages[*].state` / `sector_reward.first`），
  已通关才把 `quest.task:<tid>` 推到 `aim`。
* **在线扇出（30323 / 33103）**：**绝不**读旧真相源。扇出发生在
  `mark_cleared` 写 `sector_stage` **之后**，此时旧源已经被本次通关污染，
  再查一次会把每次新通关都误判成 legacy。在线只认 `quest_keys` 参数
  （由 `main_tasks_for_stage()` 从配置派生）。

用法::

    from quest_progress import quest_key, main_tasks_for_stage, blocks
    fanout(write_dir, stage, src, quest_keys=[quest_key(t) for t in
                                              main_tasks_for_stage(stage)])
    if blocks(store, qid): ...      # True = 门控应拒绝
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402

import config_tables as CFG  # noqa: E402
from feature_restore import FeatureStore  # noqa: E402
from progress_store import ProgressStore  # noqa: E402

__all__ = [
    "QUEST_KEY_FMT", "CLAIM_KEY_FMT", "PERIOD_QUEST_TYPES",
    "STAGE_TO_MAIN_TASKS", "COND28_KEY_FMT", "COND28_TASKS",
    "COND28_STAGE_TO_TASKS",
    "QUEST603_KEY_FMT", "QUEST603_TASKS", "QUEST603_GATEABLE",
    "STAGE_TO_603_SUBTYPES",
    "quest_key", "claim_key", "cond28_key", "quest603_key", "progress_key",
    "main_tasks_for_stage", "quest603_subtypes_for_stage",
    "advance_quest603",
    "cond28_quests_for_stage", "advance_cond28", "seed_cond28_from_legacy",
    "aim_of", "is_gateable", "reached", "blocks", "seed_from_legacy",
    "task_row", "task_type", "task_rewards", "store_for",
    "is_claimed", "claim_quest", "absorb_legacy_claims",
    "migrate_legacy_claims",
    # 周期任务（非官服替代规则）：按日/周隔离的进度与领奖 key
    "CYCLE_TASKS", "cycle_tag", "cycle_progress_key", "cycle_claim_key",
    "cycle_claim_idem_key", "advance_cycle", "is_cycle_gateable",
    # 待接真值接口（16+2 / 23 条）：留槽位，不启门控、不造进度
    "PENDING_CYCLE_TASKS", "CYCLE_TRUTH_PROVIDERS", "register_cycle_truth",
    "cycle_interface_status",
]

HERE = _os.path.dirname(_os.path.abspath(__file__))
STORY_RULES = _os.path.join(HERE, "story_rules.json")

# 进度 key 格式：quest.task:<qid>（counters 桶，值为 int）
QUEST_KEY_FMT = "quest.task:%d"
# 领奖幂等 key：quest.claim:<qid>（claimed 桶，值为事实 dict）
# ⚠️ 与 quest.task 分字段分语义：前者是「完成度」，后者是「奖励已领」。
CLAIM_KEY_FMT = "quest.claim:%d"
# 领奖幂等**业务键**：两个协议必须传同一个字符串，才能真正互斥。
# `ProgressStore._commit` 把 `claim:<idem>` 记进 idem 桶，第二次调用返回
# replay=True / changed=False —— 这就是「跨协议一把锁」的实现方式。
CLAIM_IDEM_FMT = "claim:quest:%d"

# 周期任务里唯一有服务端真值的完成条件：28 = 「通关 finish_condition[1:]
# 列出的关卡中任意 N 个」（N = finish_value）。那 12 个 id 就是 sector_stage
# 的关卡 key（9 位，例如 250031102），与主线共用首通/结算扇出。
# progress key 与主线 `quest.task:` 分开，避免两种计数语义混在一个桶里。
COND28_KEY_FMT = "quest.cond28:%d"
COND28_IDEM_FMT = "migrate:cond28:%d"
COND28_COND = 28

# 周期任务（日常 4 / 周常 5）：由 30233/30238 与 30525 两条协议共同服务。
PERIOD_QUEST_TYPES = (4, 5)

# task_step.finish_condition[0] 的「通关关卡」枚举值（实测唯一真值来源）
COND_STAGE_CLEAR = 1

# ---------------------------------------------------------------- 周期任务（非官服替代规则）
# 2026-11-22 用户授权替代规则后，把「服务端有确定真实事件」的周期任务接入门控。
# 只登记能拿到幂等真值的任务；无真值的维持 fail-open，绝不造进度。
# qid -> (周期类型, 事件码, 服务端扇出源)
#   周期类型: "daily" 按自然日隔离 / "weekly" 按 ISO 周隔离
#   事件码:   finish_condition[0]（用于自检核对配置一致性）
#   源:       标识真实写事件的字符串（写进账本 source）
CYCLE_TASKS = {
    # 108 登录游戏：服务端登录是 100% 真实事件，最干净的日常样板。
    15001: ("daily", 108, "login"),
}

# ---------------------------------------------------------------- 待接真值接口（23 条）
# 2026-11-22 用户口径「留接口然后合并，先把框架搭好最重要」：
# 下列 23 条周期任务**没有可信完成度真值**（关卡无 battle_dungeon 映射、
# 工厂/绿洲是假发货链路、活跃度/助战/问答本服无事件）。因此：
#   * 不加入 CYCLE_TASKS  → is_gateable/blocks 仍 False，玩家请求即付款（维持现状）；
#   * 只登记「接进来要用什么周期 + 缺什么真值」→ 后续接入方一处改动即可；
#   * provider 未注册时 advance_cycle 不写任何进度，绝不造数。
# kind 取自 `task` 配置 type 真值（4=daily / 5=weekly），**不能按 qid 顺序猜**：
# 实测 15024/15025/15027/15028 是 daily，而 15026 是 weekly。
# qid -> (kind, finish_condition[0], 缺的真值)
PENDING_CYCLE_TASKS = {
    15002: ("daily", 205, "provider 真机已回归；aim=150 用本地 stm_cost=5 量纲不可达，维持 fail-open"),
    15004: ("daily", 603, "碎片搜索无 stage→subtype 映射"),
    15006: ("daily", 106, "provider 真机已回归（0→1）；aim=1 可达，门控审慎维持关闭"),
    15007: ("daily", 605, "缺 battle_dungeon 关卡映射"),
    15008: ("daily", 503, "工厂订单写事件未接入（现为假发货链）"),
    15009: ("daily", 501, "绿洲收取写事件未接入（现为假发货链）"),
    15010: ("daily", 408, "provider 真机已回归（0→1）；aim=1 可达，门控审慎维持关闭"),
    15011: ("weekly", 605, "缺 battle_dungeon 关卡映射"),
    15012: ("weekly", 205, "provider 真机已回归；aim=1000 > 密钥周恢复上限，量纲不可达，维持 fail-open"),
    15014: ("weekly", 603, "碎片搜索无 stage→subtype 映射"),
    15016: ("weekly", 19, "缺 battle_dungeon 关卡映射"),
    15017: ("weekly", 15, "工厂产能消耗账目未接入"),
    15018: ("weekly", 503, "工厂订单写事件未接入（现为假发货链）"),
    15019: ("weekly", 205, "provider 真机已回归；aim=2000 逼近密钥周恢复极限，量纲不可达，维持 fail-open"),
    15020: ("weekly", 205, "provider 真机已回归；aim=3000 超密钥周恢复上限（物理不可达），维持 fail-open"),
    15021: ("weekly", 603, "碎片搜索无 stage→subtype 映射"),
    15022: ("weekly", 603, "碎片搜索无 stage→subtype 映射"),
    15023: ("weekly", 26, "助战使用事件未接入（需确认本服有 CS）"),
    15024: ("daily", 12, "缺 battle_dungeon 关卡映射"),
    15025: ("daily", 19, "缺 battle_dungeon 关卡映射"),
    15026: ("weekly", 1760, "provider 已接（cycle_truth.on_answer_correct，答对题数）；aim=10 可达但门控审慎关闭"),
    15027: ("daily", 34, "日常活跃度口径未定义"),
    15028: ("daily", 34, "日常活跃度口径未定义"),
}

#: qid -> fn(*, qid, period, at, store) -> None | {"delta":int, "source":str, "idem":str}
#: 默认空表；provider 只负责「本次观测到多少真实事件」，框架负责 key/周期/幂等。
CYCLE_TRUTH_PROVIDERS = {}


def register_cycle_truth(qid, provider):
    """登记一条周期任务真值源；`provider=None` 可显式撤销。

    接入契约（三步，缺一不可）：
      1. provider 从**真实落盘事件/账目**取数，返回 `{"delta":>0, "source":...,
         "idem":...}`；拿不到真值返回 `None`（绝不返回 0 以外的兜底数）；
      2. 在对应真实事件写点调用 `advance_cycle(...)`，idem 用 provider 给的
         事件指纹（关卡类 stageId / 挑战类请求指纹，粒度不能按 qid 一刀切）；
      3. 验证进度正确后，才把 qid 从 `PENDING_CYCLE_TASKS` 移入 `CYCLE_TASKS`
         启用门控 —— **注册 provider 本身绝不开门控**，避免前方没写数就把
         玩家卡在门控上。
    """
    k = int(qid)
    if k not in PENDING_CYCLE_TASKS:
        raise KeyError("qid=%s 不在待接清单；有真值应直接登记 CYCLE_TASKS" % k)
    if provider is not None and not callable(provider):
        raise TypeError("provider must be callable or None")
    if provider is None:
        CYCLE_TRUTH_PROVIDERS.pop(k, None)
    else:
        CYCLE_TRUTH_PROVIDERS[k] = provider
    return k

CYCLE_KEY_FMT = "quest.cycle:%d:%s"        # qid:period
CYCLE_CLAIM_FMT = "quest.claim:%d:%s"      # qid:period（与原无周期 claim 分域）
CYCLE_IDEM_FMT = "claim:cycle:%d:%s"       # 跨协议一把锁（同一 qid+period）
CYCLE_ADVANCE_FMT = "cycle:%s:%s:%d"       # source:period:qid（扇出幂等）

_UNGATED_WARNED = False


def cycle_tag(kind, at=None):
    """周期标签：daily=YYYYMMDD / weekly=YYYY-Www（本地时钟，服务端真实日期）。

    用 `time.localtime` 而非客户端下发时间：周期任务的日/周重置是服务端口径，
    不能跟客户端 diffTime 漂移。
    """
    import time as _t
    tt = _t.localtime(at)
    if str(kind) == "weekly":
        iso = _t.strftime("%G-W%V", tt)
        return iso
    return _t.strftime("%Y%m%d", tt)


def cycle_progress_key(qid, period):
    return CYCLE_KEY_FMT % (int(qid), str(period))


def cycle_claim_key(qid, period):
    return CYCLE_CLAIM_FMT % (int(qid), str(period))


def cycle_claim_idem_key(qid, period):
    return CYCLE_IDEM_FMT % (int(qid), str(period))


def is_cycle_gateable(qid):
    return int(qid) in CYCLE_TASKS


def advance_cycle(store, qid, *, at=None, delta=1, source=None):
    """周期任务进度扇出：真值来自服务端真实事件，按 qid+周期隔离、幂等。

    两条路：
      * `CYCLE_TASKS`（已接真值，如 15001）：调用方直接给 delta/source；
      * `PENDING_CYCLE_TASKS`（待接 23 条）：必须注册 `CYCLE_TRUTH_PROVIDERS`，
        provider 返回 `{"delta", "source", "idem"}` 才写；返回 None / 抛异常
        → **不写任何进度**（fail-open，绝不造数）。
        未注册 provider 时本函数对 pending qid 是 inert 的，写点可以提前布好。

    返回 (period, ProgressResult)；store 不可用返回 (None, None)。
    """
    q = int(qid)
    cfg = CYCLE_TASKS.get(q)
    pending = PENDING_CYCLE_TASKS.get(q) if cfg is None else None
    if store is None or (cfg is None and pending is None):
        return None, None

    idem_key = None
    if cfg is not None:
        kind, _cond, default_src = cfg
        src = str(source or default_src)
    else:
        kind, _cond, _gap = pending
        default_src = "pending:%d" % q
        provider = CYCLE_TRUTH_PROVIDERS.get(q)
        if provider is None:
            return None, None          # 接口已留、真值未接：不写、不门控
        try:
            obs = provider(qid=q, period=cycle_tag(kind, at), at=at, store=store)
        except Exception as e:
            print("[!] 周期真值 provider 失败 qid=%s: %s" % (q, e))
            return None, None
        if not isinstance(obs, dict):
            return None, None
        try:
            delta = int(obs.get("delta") or 0)
        except (TypeError, ValueError):
            return None, None
        if delta <= 0:
            return None, None
        src = str(obs.get("source") or default_src or source or "provider")
        # provider 可指定事件指纹（关卡 stageId / 请求摘要）；缺省仍按 qid+周期，
        # 但那样同一周期只累计一次，接入方应按语义提供 idem。
        idem_key = str(obs.get("idem") or
                       CYCLE_ADVANCE_FMT % (src, cycle_tag(kind, at), q))

    period = cycle_tag(kind, at)
    if idem_key is None:
        idem_key = CYCLE_ADVANCE_FMT % (src, period, q)
    try:
        r = store.advance(
            cycle_progress_key(q, period), delta,
            reason="cycle_task", source=src,
            idem_key=idem_key, cap=aim_of(q))
        return period, r
    except Exception as e:
        print("[!] 周期任务扇出失败 qid=%s: %s" % (q, e))
        return period, None


def cycle_interface_status():
    """框架状态快照，供审计/自检：已接 / 待接已注册 / 待接空槽。"""
    return {
        "已接": sorted(CYCLE_TASKS),
        "待接已注册": sorted(q for q in CYCLE_TRUTH_PROVIDERS
                       if q in PENDING_CYCLE_TASKS),
        "待接空槽": sorted(q for q in PENDING_CYCLE_TASKS
                      if q not in CYCLE_TRUTH_PROVIDERS),
    }


def quest_key(qid):
    """主线任务的进度 key；qid 归一成 int，避免 "1032" 与 1032 两份域。"""
    return QUEST_KEY_FMT % int(qid)


# ---------------------------------------------------------------- 配置（只读）
_RULES = None          # story_rules.json 全文（读失败为 {})
_MAIN_QUESTS = None    # 186 条主线 qid 集合


def _rules():
    global _RULES
    if _RULES is None:
        try:
            with open(STORY_RULES, "r", encoding="utf-8") as f:
                _RULES = json.load(f) or {}
        except Exception as e:
            print("[!] quest_progress: story_rules.json 读取失败，"
                  "主线门控全量 fail-open: %s" % e)
            _RULES = {}
    return _RULES


def _main_quests():
    """`story_rules.quest` 的 186 条主线 qid；配置不可用时为空集（fail-open）。"""
    global _MAIN_QUESTS
    if _MAIN_QUESTS is None:
        try:
            _MAIN_QUESTS = {int(k) for k in (_rules().get("quest") or {})}
        except Exception:
            _MAIN_QUESTS = set()
    return _MAIN_QUESTS


def _steps_of(qid):
    """该 qid 的 task_step 行；结构异常时返回空列表。"""
    table = CFG.get("task_step") or {}
    steps = table.get(str(int(qid)))
    return steps if isinstance(steps, list) else []


def _stage_of(step):
    """单步的「通关关卡」stageId；不是关卡条件（或结构异常）返回 None。"""
    if not isinstance(step, dict):
        return None
    fc = step.get("finish_condition")
    if not isinstance(fc, list) or len(fc) < 2:
        return None
    try:
        if int(fc[0]) != COND_STAGE_CLEAR:
            return None
        return int(fc[1])
    except (TypeError, ValueError):
        return None


def _build_stage_map(whitelist):
    """`{stageId: [qid...]}`；`whitelist=None` 表示不过滤（仅供自检反向断言）。"""
    table = CFG.get("task_step") or {}
    out = {}
    for qid, steps in table.items():
        try:
            q = int(qid)
        except (TypeError, ValueError):
            continue
        if whitelist is not None and q not in whitelist:
            continue
        if not isinstance(steps, list):
            continue
        for step in steps:
            sid = _stage_of(step)
            if sid is None:
                continue
            out.setdefault(sid, []).append(q)
    for sid in list(out):
        out[sid] = sorted(set(out[sid]))
    return out


# 模块加载时算一次：58 个 sid / 62 个 qid（白名单过滤后）
STAGE_TO_MAIN_TASKS = _build_stage_map(_main_quests())

# 只有「关卡通关条件 + stageId 在 sector_stage 配置里」的主线才允许拒绝；
# 其余一律 fail-open（见模块文档「门控口径」）。
_sector_stages = CFG.get("sector_stage") or {}
_GATEABLE = {q for sid, qids in STAGE_TO_MAIN_TASKS.items()
             if str(sid) in _sector_stages for q in qids}

# 配置表不可用时的显式告警：`blocks()` 会因此对所有主线返回 False（全放行）。
# 没有这条日志，门控失效会**完全静默** —— 玩家照样能领，没人知道门控没了。
# （`_rules()` 读失败有 print，这条是它的非对称补充。）
if not STAGE_TO_MAIN_TASKS or not _GATEABLE:
    print("[!] [quest_progress] 门控表为空：stage_map=%d / gateable=%d —— "
          "task_step 或 sector_stage 配置不可用，主线进度门控整体 fail-open"
          "（所有主线提交都会被放行）。这不是正常运行状态，先查配表。"
          % (len(STAGE_TO_MAIN_TASKS), len(_GATEABLE)))


def main_tasks_for_stage(stage):
    """该关卡通关会推进的主线 qid 列表；无映射返回 `[]`（绝不给默认值）。"""
    try:
        sid = int(stage)
    except (TypeError, ValueError):
        return []
    return list(STAGE_TO_MAIN_TASKS.get(sid) or ())


# ------------------------------------------------------- condition 28（周期任务）
COND28_TASKS = {}              # qid -> {"stages": (sid...), "aim": int}
COND28_STAGE_TO_TASKS = {}     # sid -> [qid...]


def _build_cond28():
    """从 `task` + `task_step` 推导 condition-28 周期任务及其关卡集合。

    `task_step[6400].finish_condition = [28, <12 个 sector_stage id>]`，
    `finish_value = 2` —— 语义是「通关这 12 关中的任意 2 关」。同一个 id
    只能计一次，靠扇出 idem 键里的 stageId 保证（见 `cond28_key` 的调用方）。

    ⚠️ 全表用 condition 28 的任务有 333 条，但只有 `task.type ∈ (4,5)` 的
    4 条是我们能真正门控的周期任务；其余是活动/主线族，不能一起纳入。
    """
    tasks = CFG.get("task") or {}
    steps = CFG.get("task_step") or {}
    for raw_qid, row in tasks.items():
        if not isinstance(row, dict):
            continue
        try:
            q = int(raw_qid)
            if int(row.get("type") or 0) not in PERIOD_QUEST_TYPES:
                continue
        except (TypeError, ValueError):
            continue
        st = steps.get(str(q)) or []
        if not isinstance(st, list) or not st or not isinstance(st[0], dict):
            continue
        fc = st[0].get("finish_condition")
        if not isinstance(fc, list) or len(fc) < 2:
            continue
        try:
            if int(fc[0]) != COND28_COND:
                continue
        except (TypeError, ValueError):
            continue
        stages = set()
        for sid in fc[1:]:
            try:
                v = int(sid)
                if v > 0:
                    stages.add(v)
            except (TypeError, ValueError):
                continue
        if not stages:
            continue
        try:
            aim = max(1, int(st[0].get("finish_value") or 1))
        except (TypeError, ValueError):
            aim = 1
        COND28_TASKS[q] = {"stages": tuple(sorted(stages)), "aim": aim}
    for q, info in COND28_TASKS.items():
        for sid in info["stages"]:
            COND28_STAGE_TO_TASKS.setdefault(sid, []).append(q)
    for sid in COND28_STAGE_TO_TASKS:
        COND28_STAGE_TO_TASKS[sid] = sorted(set(COND28_STAGE_TO_TASKS[sid]))


_build_cond28()


def cond28_key(qid):
    """condition-28 任务的「已通关关卡数」进度 key（`quest.cond28:<qid>`）。"""
    return COND28_KEY_FMT % int(qid)


def progress_key(qid):
    """完成度所在的进度 key：主线 `quest.task:`，condition-28 `quest.cond28:`。

    两种计数的语义不同（前者是「某关是否通关」，后者是「N 个关里过了几个」），
    混用一个桶会让 `seed_from_legacy` 与 `seed_cond28_from_legacy` 互相污染。
    """
    q = int(qid)
    if q in QUEST603_GATEABLE:
        return quest603_key(q)
    return cond28_key(q) if q in COND28_TASKS else quest_key(q)


def cond28_quests_for_stage(stage):
    """通关该关会推进哪些 condition-28 周期任务；无映射返回 `[]`。

    返回值供结算扇出转成 `quest.cond28:<qid>` 进度 key 传给
    `SettlementService.fanout(quest_keys=...)`；fanout 的 idem 键里带 stageId，
    所以同一个关卡只会被计一次，换关卡才会再 +1。
    """
    try:
        sid = int(stage)
    except (TypeError, ValueError):
        return []
    return list(COND28_STAGE_TO_TASKS.get(sid) or ())


def advance_cond28(write_dir, stage, source):
    """通关某关后推进它涉及的 condition-28 任务计数（每个关卡只计一次）。

    ⚠️ 不能塞进 `SettlementService.fanout(quest_keys=...)`：那边的 idem 键
    带 `request_key`，同一关重打会生成新 request_key → 计数器 +1，于是玩家
    反复刷同一个关卡就能凑够「通关 12 个**不同**关卡中的 N 个」。
    这里改用 `(stage, qid)` 作业务幂等键，重打同一关恒 replay。

    :return: 本次 `ProgressResult` 列表（replay 的也在内，调用方可忽略）。
    """
    try:
        sid = int(stage)
    except (TypeError, ValueError):
        return []
    if not write_dir or sid <= 0:
        return []
    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] quest_progress cond28 扇出：ProgressStore 不可用: %s" % e)
        return []
    out = []
    for q in COND28_STAGE_TO_TASKS.get(sid, []):
        try:
            out.append(store.advance(
                cond28_key(q), 1, reason="cond28_clear", source=str(source),
                idem_key="cond28:stage:%d:qid:%d" % (sid, q),
                cap=COND28_TASKS[q]["aim"]))
        except Exception as e:
            print("[!] quest_progress cond28 扇出失败 qid=%s: %s" % (q, e))
    return out


# ---------------------------------------- condition 603（探索挑战周期任务样板）
# 8 条 603 周期任务：15003/15013(资源, sub=3)、15005/15015(算法, sub=5)、
# 15004/15014/15021/15022(碎片, sub=2)。subtype 语义来自 task_intro 官中文案
# （18753 碎片搜索 / 131260 资源采集 / 105999 算法采集）。
#
# 真值接入范围（样板，不扩权）：
#   * sub=3 / sub=5：33103 副本胜利的 stageId 可由 material_dungeon.stage_id
#     反查 ui_type（2=资源采集 / 3=算法采集，见 dungeon_info 文案 230305/135896）。
#     本地 149 个 stage_id 跨副本零冲突、与 sector_stage 零冲突；system_jump
#     103->1701 / 104->1703 也把入口钉到同一批副本。因此这两类可以真门控。
#   * sub=2（碎片搜索）：material_dungeon[1400].stage_id 为空，官服抓包实测
#     stageId=5186 只落在 activity 表，无法从结算 stage 反查 subtype —— 保持
#     fail-open，绝不拿别的关卡计数冒充碎片搜索完成度。
QUEST603_COND = 603
QUEST603_KEY_FMT = "quest.603:%d"
# task_step 的 subtype → material_dungeon.ui_type；只有这里登记的类型可门控。
QUEST603_SUBTYPE_TO_UI = {3: 2, 5: 3}
QUEST603_TASKS = {}          # qid -> {"subtype": int, "aim": int}
QUEST603_GATEABLE = set()    # 有服务端真值的 qid（subtype 3/5）
STAGE_TO_603_SUBTYPES = {}   # stageId -> (subtype, ...)


def _build_quest603():
    """从 `task` / `task_step` / `material_dungeon` 推导 603 任务与关卡映射。"""
    tasks = CFG.get("task") or {}
    steps = CFG.get("task_step") or {}
    md = CFG.get("material_dungeon") or {}
    stage_ui = {}
    for row in (md.values() if isinstance(md, dict) else md):
        if not isinstance(row, dict):
            continue
        try:
            ui = int(row.get("ui_type") or 0)
        except (TypeError, ValueError):
            continue
        for raw_sid in (row.get("stage_id") or []):
            try:
                sid = int(raw_sid)
            except (TypeError, ValueError):
                continue
            if sid > 0:
                stage_ui[sid] = ui
    for sid, ui in stage_ui.items():
        subs = tuple(sorted(sub for sub, u in QUEST603_SUBTYPE_TO_UI.items()
                            if u == ui))
        if subs:
            STAGE_TO_603_SUBTYPES[sid] = subs
    for raw_qid, row in tasks.items():
        if not isinstance(row, dict):
            continue
        try:
            q = int(raw_qid)
            if int(row.get("type") or 0) not in PERIOD_QUEST_TYPES:
                continue
        except (TypeError, ValueError):
            continue
        st = steps.get(str(q)) or []
        if not isinstance(st, list) or not st or not isinstance(st[0], dict):
            continue
        fc = st[0].get("finish_condition")
        if not isinstance(fc, list) or len(fc) < 2:
            continue
        try:
            if int(fc[0]) != QUEST603_COND:
                continue
            sub = int(fc[1])
        except (TypeError, ValueError):
            continue
        try:
            aim = max(1, int(st[0].get("finish_value") or 1))
        except (TypeError, ValueError):
            aim = 1
        QUEST603_TASKS[q] = {"subtype": sub, "aim": aim}
        if sub in QUEST603_SUBTYPE_TO_UI:
            QUEST603_GATEABLE.add(q)


_build_quest603()


def quest603_key(qid):
    """condition-603 的「挑战次数」进度 key（与主线/cond28 分桶）。"""
    return QUEST603_KEY_FMT % int(qid)


def quest603_subtypes_for_stage(stage):
    """该副本 stage 属于哪些 603 subtype；无可靠映射返回 `[]`。"""
    try:
        sid = int(stage)
    except (TypeError, ValueError):
        return []
    return list(STAGE_TO_603_SUBTYPES.get(sid) or ())


def advance_quest603(write_dir, stage, source, request_key=None, battle_id=None):
    """副本胜利结算推进 condition-603 任务（每次有效结算计一次，封顶 aim）。

    ⚠️ 与 cond28 不同：603 文案是「挑战 N 次」，同一关重打也要计数，所以
    idem 用 **请求指纹**（33103 上行字节摘要）而不是 stageId；同一请求重放
    不重复 +1，玩家再打一局则是新请求、可以继续累计。没有 request_key /
    battle_id 时直接返回 `[]`（宁可少记，不造进度）。
    """
    if not write_dir:
        return []
    subs = quest603_subtypes_for_stage(stage)
    if not subs:
        return []
    if not battle_id and not request_key:
        print("[!] quest_progress 603 扇出跳过：无 request_key/battle_id，"
              "不能凭一次结算重复计数 stage=%s" % stage)
        return []
    try:
        sid = int(stage)
    except (TypeError, ValueError):
        return []
    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] quest_progress 603 扇出：ProgressStore 不可用: %s" % e)
        return []
    rid = ("b:%s" % battle_id) if battle_id else ("r:%s" % request_key)
    out = []
    for q in sorted(QUEST603_GATEABLE):
        info = QUEST603_TASKS[q]
        if info["subtype"] not in subs:
            continue
        try:
            out.append(store.advance(
                quest603_key(q), 1, reason="quest603_challenge",
                source=str(source),
                idem_key="quest603:%s:stage:%d:sub:%d:qid:%d"
                         % (rid, sid, info["subtype"], q),
                cap=info["aim"]))
        except Exception as e:
            print("[!] quest_progress 603 扇出失败 qid=%s: %s" % (q, e))
    return out


# ---------------------------------------------------------------- aim / 进度
def _rule_aim(qid):
    """`story_rules.json` 的录制 aim（与 `story_handler.RULES.quest_aim` 同源）。

    优先用 story_handler 的实现，保证「门控」与「下发 aim」永远同一口径；
    该模块不可用（纯配置自检场景）时退回本地同构读取。
    """
    try:
        import story_handler as _SH        # 延迟导入：避免与 story_handler 循环依赖
        return int(_SH.RULES.quest_aim(qid))
    except Exception:
        row = (_rules().get("quest") or {}).get(str(int(qid))) or {}
        try:
            return max(1, int(row.get("a") or 1))
        except (TypeError, ValueError):
            return 1


def aim_of(qid):
    """该主线任务的进度目标值；**三级回落，顺序不能反**。

    1. `task_step` 里的 `finish_value`（配置真值，例：1106 → 5）；
    2. `story_rules.json` 的录制 aim（`RULES.quest_aim`，例：1103 → 5）；
    3. 都没有 → 1。

    这是 aim 的**唯一来源**：`_settle` 下发 `quest.update[n].aim` 也调本函数，
    保证「门控判定用的目标」与「客户端看到的 target」不会漂移。
    """
    q = int(qid)
    for step in _steps_of(q):
        if not isinstance(step, dict):
            continue
        if "finish_value" not in step:
            continue
        try:
            return max(1, int(step["finish_value"]))
        except (TypeError, ValueError):
            continue
    return max(1, _rule_aim(q))


def is_gateable(qid):
    """该 qid 是否允许门控拒绝：主线 + 关卡通关条件 + stageId 有配置。

    返回 False 的（非主线 4714 条、主线里的 124 条计数器任务、以及极端情况下
    stageId 不在 `sector_stage` 配置里的行）一律 fail-open —— 只放行、不拒绝。

    P2-04c 起 condition-28 周期任务（6400/6401/9600/9601）也纳入门控，
    其进度由通关扇出写入 `quest.cond28:<qid>`，与主线同一套判据。
    P2-05 起 603 中 subtype 3/5 的 4 条周期任务也纳入门控，进度由 33103
    副本胜利按 `material_dungeon.stage_id` 扇出到 `quest.603:<qid>`。
    """
    try:
        q = int(qid)
    except (TypeError, ValueError):
        return False
    return (q in _GATEABLE or q in COND28_TASKS or q in QUEST603_GATEABLE
            or q in CYCLE_TASKS)


def reached(store, qid, at=None):
    """进度是否已达 aim；`store` 为 None 时视为「已达成」（无真相源不拦截）。"""
    if store is None:
        return True
    key = progress_key(qid)
    if int(qid) in CYCLE_TASKS:
        kind = CYCLE_TASKS[int(qid)][0]
        key = cycle_progress_key(qid, cycle_tag(kind, at))
    cur = store.get(key, 0)
    if not isinstance(cur, (int, float)):
        return False
    return int(cur) >= aim_of(qid)


def _note_ungated(qid):
    """非门控主线只告警一次：这是「已知算不出进度、选择放行」的显式声明。"""
    global _UNGATED_WARNED
    if _UNGATED_WARNED:
        return
    _UNGATED_WARNED = True
    print("[*] [quest_progress] weak/ungated: qid=%s 的条件不是关卡通关"
          "（无进度真值），按 fail-open 放行；本日志只打一次" % qid)


def blocks(store, qid, at=None):
    """是否**必须**拒绝该提交：仅「gateable 且未达成」。

    非主线 / 非门控主线一律 False（放行），并对后者打一次 weak/ungated 日志。
    `at` 仅供自检固定时钟；线上省略，用服务端真实当日。
    """
    try:
        q = int(qid)
    except (TypeError, ValueError):
        return False
    if q in CYCLE_TASKS:
        return not reached(store, q, at=at)
    if q in QUEST603_GATEABLE or q in COND28_TASKS:
        return not reached(store, q)
    if q not in _main_quests():
        return False
    if q not in _GATEABLE:
        _note_ungated(q)
        return False
    return not reached(store, q)


# ---------------------------------------------------------------- 领奖单一账本
def claim_key(qid):
    """领奖幂等 key：`quest.claim:<qid>`。"""
    return CLAIM_KEY_FMT % int(qid)


def store_for(ctx):
    """从 handler 上下文取进度存储；拿不到写入目录返回 None（调用方须 fail-open）。

    与 `story_handler._progress_store` 同一口径，但放在本模块，
    让 30233/30238 与 30525 三条协议共用同一个获取路径。
    """
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    if not write_dir:
        return None
    try:
        return ProgressStore(write_dir)
    except Exception as e:
        print("[!] quest_progress: ProgressStore 不可用: %s" % e)
        return None


def is_claimed(store, qid, at=None):
    """该任务奖励是否已被任一协议领过（只读）。

    周期任务（CYCLE_TASKS）按当天/当周的 claim key 查询，实现「每天/每周可领一次」；
    其余任务保持原 `quest.claim:<qid>` 永久 key，不动已验收账本。
    """
    if store is None:
        return False
    key = claim_key(qid)
    if int(qid) in CYCLE_TASKS:
        kind = CYCLE_TASKS[int(qid)][0]
        key = cycle_claim_key(qid, cycle_tag(kind, at))
    try:
        node = store.get(key, None)
    except Exception:
        return False
    return isinstance(node, dict)


def claim_quest(store, qid, reward_key, source):
    """登记「该任务奖励已领」；返回 **True 表示本次是首次领取**，可以发奖。

    实现要点（这是「跨协议一把锁」的全部秘密）：
    `ProgressStore.claim` 内部用 `idem_key` 做业务幂等，键为 `claim:<idem>`。
    本函数对所有协议传**完全相同**的 `CLAIM_IDEM_FMT % qid`，于是第二个协议
    再调时 `_commit` 直接命中 idem 桶，返回 `replay=True`，本函数返回 False →
    调用方跳过发奖。既不需要额外的锁，也不存在「先查后写」的竞态窗口。

    `store is None`（拿不到账号目录）时 fail-open 返回 True：宁可重复发一次，
    也不能因为读不到进度就把玩家的正常领奖全部拒掉。

    ⚠️ 调用顺序必须是 **先 claim 再发奖**。若发奖抛异常，claim 已经落盘，
    该任务会变成「已领但没到账」—— 所以调用方必须把发奖包在 try/except 里并
    打 `[LEDGER-ALERT]` 级别日志，让这种极少数失败可见，而不是静默吞掉。
    """
    if store is None:
        return True
    q = int(qid)
    # 周期任务：进度与领奖都按日/周隔离，跨协议（30238/30525）用同一周期 idem。
    if q in CYCLE_TASKS:
        kind = CYCLE_TASKS[q][0]
        period = cycle_tag(kind)
        r = store.claim(cycle_claim_key(q, period), reward_key,
                        reason="cycle_claim", source=source,
                        idem_key=cycle_claim_idem_key(q, period))
        return not bool(getattr(r, "replay", False))
    r = store.claim(claim_key(q), reward_key, reason="quest_claim",
                    source=source, idem_key=CLAIM_IDEM_FMT % q)
    return not bool(getattr(r, "replay", False))


def absorb_legacy_claims(store, legacy, failures=None):
    """把旧账本（`quest_extra.period_quest[cat][qid]`）一次性并进新账本。

    为什么必须并：30525 的「已领」事实原先记在 `period_quest` 里，改走统一
    账本后，**存量账号的已领记录不迁移就会被重复领取**（历史领过的周常又能领
    一遍）。幂等键沿用 `CLAIM_IDEM_FMT`，所以并进来之后再走任何协议都是
    replay，不会重复发奖。

    :param legacy: 可迭代的 qid（调用方负责从旧结构里拍平）。
    :param failures: 可选 list；**迁移失败的 qid 会 append 进来**。调用方据此
        判断「这次不是完整迁移」，不要记「已迁移」标记（见 `migrate_legacy_claims`）。
    :return: 实际并入的 qid 列表（已领过的不会再计入）。
    """
    if store is None:
        return []
    out = []
    for raw in (legacy or ()):
        try:
            q = int(raw)
        except (TypeError, ValueError):
            continue
        if q <= 0 or is_claimed(store, q):
            continue
        # 周期任务的旧账迁移必须写进「带周期」的 claim key，否则迁移完
        # is_claimed() 仍查不到（它按当日 key 查），存量已领任务又被领一遍。
        if q in CYCLE_TASKS:
            kind = CYCLE_TASKS[q][0]
            period = cycle_tag(kind)
            ckey, idem = cycle_claim_key(q, period), cycle_claim_idem_key(q, period)
        else:
            ckey, idem = claim_key(q), CLAIM_IDEM_FMT % q
        try:
            store.claim(ckey, "legacy", reason="quest_claim_migrate",
                        source="migrate:period_quest", idem_key=idem)
        except Exception as e:
            print("[!] quest_progress 旧领奖账本并入失败 qid=%s: %s" % (q, e))
            if failures is not None:
                failures.append(q)
            continue
        out.append(q)
    return out


# ---------------------------------------------------------------- 一次性旧账迁移
_LEGACY_MIGRATED = set()      # {write_dir}：本进程内已迁移过的账号


def migrate_legacy_claims(store):
    """首次接触账号时，把旧领奖桶 `quest_extra.period_quest` 并入统一账本。

    **两条协议进门都必须先调它**（30233/30238 与 30525）。原因很具体：存量
    账号的「周常已领」事实原先只记在 `quest_extra.period_quest[cat][qid]` 里，
    改走统一账本后，谁先来领都会觉得「没领过」—— 历史领过的周常可以再领一遍。
    只在 30525 里迁移是不够的：玩家点「快速领取」走的是 30238，那条路不经过
    30525，照样能重复领。

    :return: 本次真正并入的 qid 列表（第二次调用恒为空列表）。
    """
    if store is None:
        return []
    tag = getattr(store, "write_dir", None)
    if tag in _LEGACY_MIGRATED:
        return []
    try:
        raw = FeatureStore(store.write_dir).load("quest_extra") or {}
    except Exception as e:
        # ⚠️ 这里**不能**记「已迁移」：读盘抖一次就永久放弃，存量账号的已领
        # 记录会一直不并入，之后每次领取都能重复发奖。宁可下次重试。
        print("[!] quest_progress 读旧领奖桶失败（本次跳过，下次重试）: %s" % e)
        return []
    legacy = []
    for bucket in (raw.get("period_quest") or {}).values():
        if isinstance(bucket, dict):
            legacy.extend(bucket.keys())
    if not legacy:
        # 确实没有旧账可迁：记标记省掉后续每次读盘。
        _LEGACY_MIGRATED.add(tag)
        return []
    failures = []
    got = absorb_legacy_claims(store, legacy, failures=failures)
    if failures:
        # 部分失败同样不记标记：失败项的「已领」事实还没写进新账本，
        # 放过它们等于给这几条留下重复领取的口子。
        print("[!] quest_progress 旧领奖桶有 %d 条迁移失败（下次重试）: %s"
              % (len(failures), failures[:8]))
        return got
    _LEGACY_MIGRATED.add(tag)
    if got:
        print("[quest] 旧领奖桶并入统一账本 %d 条: %s" % (len(got), got[:8]))
    return got


# ---------------------------------------------------------------- 任务配置
def task_row(qid):
    """`task` 配置行（缺失返回 `{}`，绝不返回 None 让调用方崩）。"""
    try:
        row = (CFG.get("task") or {}).get(str(int(qid))) or {}
        return row if isinstance(row, dict) else {}
    except Exception:
        return {}


def task_type(qid):
    """`task.type`；取不到返回 0（调用方按「非周期任务」处理）。"""
    try:
        return int(task_row(qid).get("type") or 0)
    except (TypeError, ValueError):
        return 0


def task_rewards(qid):
    """任务配置真值奖励；**复用 `feature_quest_extra._rewards_of_row`**。

    刻意不在这里重写一份解析逻辑：奖励解析口径必须只有一处，否则「30525 发
    一套、30238 发另一套」迟早出现同一任务两个数量。
    """
    row = task_row(qid)
    if not row:
        return {}
    try:
        from feature_quest_extra import _rewards_of_row     # 延迟导入避免循环
        return _rewards_of_row(row) or {}
    except Exception as e:
        print("[!] quest_progress 奖励解析失败 qid=%s: %s" % (qid, e))
        return {}


# ---------------------------------------------------------------- 一次性 seed
def seed_from_legacy(write_dir, is_cleared=None):
    """把旧通关记录一次性迁移成 `quest.task:<tid>` 进度（幂等，只读旧源）。

    :param write_dir: 账号写入目录（`write/progress.json` 所在）。
    :param is_cleared: `callable(stageId) -> bool`，判定旧真相源是否已通关；
                       默认用 `first_clear.legacy_cleared(write_dir, sid)`
                       （battle_first_clear / sector_stage.state / sector_reward.first）。
    :return: 本次真正推进的 `[(stageId, qid, ProgressResult), ...]`。

    幂等：`idem_key = migrate:stage:<sid>:task:<tid>`，重放不重复推进；
    另外「当前值已 >= aim」时直接跳过，连账本行都不写。

    ⚠️ 只允许在登录/迁移路径调用。**在线扇出绝不能查旧源**：fanout 一定在
    `mark_cleared` 写 `sector_stage` 之后跑，查旧源会把每次新通关都误判成
    legacy，进度就再也推不上去了。
    """
    if not write_dir:
        return []
    if is_cleared is None:
        try:
            import first_clear
        except Exception as e:
            print("[!] quest_progress seed: first_clear 不可用，跳过 seed: %s" % e)
            return []
        is_cleared = lambda sid: first_clear.legacy_cleared(write_dir, sid)  # noqa: E731

    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] quest_progress seed: ProgressStore 不可用: %s" % e)
        return []

    out = []
    for sid in sorted(STAGE_TO_MAIN_TASKS):
        try:
            cleared = bool(is_cleared(sid))
        except Exception as e:
            print("[!] quest_progress seed: 旧源判定失败 stage=%s: %s" % (sid, e))
            continue
        if not cleared:
            continue
        for tid in STAGE_TO_MAIN_TASKS[sid]:
            aim = aim_of(tid)
            cur = store.get(quest_key(tid), 0)
            try:
                cur = int(cur)
            except (TypeError, ValueError):
                cur = 0
            if cur >= aim:
                continue
            res = store.advance(
                quest_key(tid), aim - cur, reason="quest_migrate",
                source="migrate:stage:%d" % sid,
                idem_key="migrate:stage:%d:task:%d" % (sid, tid), cap=aim)
            out.append((sid, tid, res))
    return out


def seed_cond28_from_legacy(write_dir, is_cleared=None):
    """把存量账号已通关的 condition-28 关卡补进 `quest.cond28:<qid>`。

    与 `seed_from_legacy` 完全相同的顺序铁律：**只允许登录/迁移期调**。
    在线扇出绝不能查旧源 —— 扇出发生在 `mark_cleared` 写 `sector_stage`
    之后，此时旧源已被本次通关污染，再查会把每次新通关都误判成 legacy。

    每个已通关关卡单独一次 `advance`，idem 键带 stageId：既保证「同一关卡只
    计一次」，又不会和之后新通关的扇出 idem 撞键。

    :return: 本次真正推进的 `[(stageId, qid, ProgressResult), ...]`。
    """
    if not write_dir or not COND28_TASKS:
        return []
    if is_cleared is None:
        try:
            import first_clear
            is_cleared = lambda sid: first_clear.legacy_cleared(write_dir, sid)  # noqa: E731
        except Exception as e:
            print("[!] quest_progress cond28 seed: first_clear 不可用，跳过: %s" % e)
            return []
    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] quest_progress cond28 seed: ProgressStore 不可用: %s" % e)
        return []

    out = []
    for q, info in sorted(COND28_TASKS.items()):
        aim = info["aim"]
        cur = store.get(cond28_key(q), 0)
        try:
            cur = int(cur)
        except (TypeError, ValueError):
            cur = 0
        if cur >= aim:
            continue
        cleared = []
        for sid in info["stages"]:
            try:
                if is_cleared(sid):
                    cleared.append(sid)
            except Exception as e:
                print("[!] quest_progress cond28 seed: 旧源判定失败 stage=%s: %s"
                      % (sid, e))
        # 只数到 aim 为止；超过目标的关卡不写，避免账本里出现 12/2 这种值。
        cleared = cleared[:aim]
        if len(cleared) <= cur:
            continue
        for sid in cleared:
            res = store.advance(
                cond28_key(q), 1, reason="quest_migrate",
                source="migrate:stage:%d" % sid,
                idem_key="migrate:stage:%d:cond28:%d" % (sid, q), cap=aim)
            out.append((sid, q, res))
    return out


if __name__ == "__main__":
    import tempfile
    import shutil
    _d = tempfile.mkdtemp(prefix="nc_quest_progress_")
    try:
        assert len(STAGE_TO_MAIN_TASKS) == 58, len(STAGE_TO_MAIN_TASKS)
        assert main_tasks_for_stage(6202) == [1032]
        assert main_tasks_for_stage(1112) == [7, 21, 9000]
        assert main_tasks_for_stage(1) == []
        assert aim_of(1106) == 5 and aim_of(1103) == 5
        assert is_gateable(1032) and not is_gateable(1103)
        assert not is_gateable(7819)
        print("[*] quest_progress 结构自检通过（%d sid / %d qid）"
              % (len(STAGE_TO_MAIN_TASKS),
                 sum(len(v) for v in STAGE_TO_MAIN_TASKS.values())))
    finally:
        shutil.rmtree(_d, ignore_errors=True)
