#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E1 + E2 · 剧情结算（统一框架 Feature 实现）。

接管四条协议：
    31021 CS_AVG_Complete          -> 31022 SC_AVG_Complete
    31023 CS_AVG_Complete_Multi    -> 31024 SC_AVG_Complete_Multi
    30233 CS_QUEST_CommitQuest     -> 30234 SC_QUEST_CommitQuest
    30238 CS_QUEST_OneKeyPick      -> 30239 SC_QUEST_OneKeyPick

为什么以前"剧情播完没反应"（证据：`analysis/story_gap_probe_20261108.json`）
------------------------------------------------------------------
四个 SC 实采都是 **0B 空消息**：proto 空包 `ret=0`，但
`rewards=0`、`syncUpdateDiff=[]`。客户端逐字行为：

  Game.Avg.AvgNetwork.lua:SC_AVG_Complete
      AddWaitData(..., msg.rewards)          -- 没有奖励 -> 不弹 CommonReward
      NetworkManager:HandleDiff(msg.syncUpdateDiff)  -- flag 空 -> 什么都不做
  Game.Task.TaskNetworkCtrl.lua:OnRecvCommitQuest
      NetworkManager:HandleDiff(msg.syncUpdateDiff)  -- flag 空 -> 任务不删不增
  NetworkDiffDeliver.lua:OnRecvSyncUpdateDiff
      msg.delete 里 reason=1 才 RecordCompletedMainTask + RemoveTaskData
      msg.update 才是下一条主线任务出现的地方

⇒ 只回 ret=0 不够。**必须带 quest / resource 两个 diff 块**。

客户端硬约束（违反会抛 LuaException / 断连）
--------------------------------------------
1. `NetworkDiffDeliver:HandleDiff` 按 flag 调 diffFuncTable；flag 设了但子消息
   为 nil → `error("can't apply diff")`。所以 flag 与子消息必须成对。
2. `OnRecvSyncUpdateDiff` 对 `update` 的每个 key 都查 `ConfigData.task[k]`，
   查不到直接 `error("Cant't find taskCfg")` ⇒ next_task 必须是配置里真实存在的 id
   （`gen_story_config.py` 生成时已过滤）。
3. `TaskData:UpdateTaskData` 读 state/acceptedTm/stepIdx/schedule/aim，
   缺字段会让 `CheckComplete()` 拿到 nil ⇒ 新任务显示异常。
4. 主线推进由 `delete[taskId]=QuestDeleteReasonCompleted(1)` 驱动，不是 rewards。
5. `SC_QUEST_CommitQuest` **没有 rewards 字段**（只有 ret + syncUpdateDiff），
   奖励展示走 `MsgCenter:Broadcast(TaskCommitComplete)` + resource diff；
   `SC_QUEST_OneKeyPick` 才有 rewards（用于弹 CommonReward）。

配置来源
--------
`story_rules.json`（由 `gen_story_config.py` 生成并提交进仓库），不依赖
`analysis/` 或 `state/` 这些被 .gitignore 的可再生目录。

持久化（账号级 `write/story_state.json`）
----------------------------------------
`avg_played` / `quests_claimed` / `completed_tasks` / `unread`。
登录时由 `unlock_inject.UnlockInjector` 回灌到 10005 的
`avg.data` 与 `quest.mainLineQuest`，实现冷启动保持（E3 的"未读→已读"状态机）。

E4 四条支线剧情（26419 / 29009 / 30028 / 37057）
------------------------------------------------
这四条 SC **实采 0B 的根因不是「没实现」**：proto 里所有字段都是默认值，
只回 `ret=0` 时 `SerializeToString()` 就是空字节串。真正缺的是**结算内容**：
- 26419 `SC_ACTIVITY_Interact_Story_Award.rewards` 是**奖励显示与入包**的数据源：
  客户端 `BaseActivityStoryData:FinishTeamStoryCallback` 用 `pairs(msg.rewards)`
  拼奖励弹窗。0B 时它仍能续播 `avg_1/avg_2`（空表不会中断回调），但玩家
  看不到奖励、背包也不增加；真正的剧情链断点是 `ret != 0`
  （`SC_ACTIVITY_Interact_Story_Award` 会 `RemoveWait` 并 return）。
  所以这里补的是「结算内容 + 可播窗口」，不是「让 0B 变成能播」。
- 29009 / 30028 只有 `syncUpdateDiff`，奖励必须走 resource 差分入包。
- 37057 `SC_WarChess_AvgOver` **只有 ret 一个字段，永远不可能非空**；
  客户端也只读 ret、不调 HandleDiff。所以战棋奖励必须由额外 `30012` 主动推，
  「37057 是 0B」本身是协议的正常行为，不是缺陷。

诚实边界
--------
- 奖励取 `LuaConfigs.task.lua` / `LuaConfigs.story_avg.lua` /
  `LuaConfigs.training_task.lua` / `LuaConfigs.activity_interact_story_level.lua`
  的**配置真值**；AVG / 支线 id 不在快照里时用 1002:20 作离线占位（日志会标注）。
- **30233 是通用任务提交协议**（主线、成就、战令、活动、抽奖等都调它），
  入口只拦「`task` 配置表 4900 条里根本不存在」的 id（如 777）。接受提交后
  只处理「本次真的付过钱」的任务：主线走 `story_rules.json` 的 186 条
  （发奖 + `completed_tasks`，后者会经 `unlock_inject._apply_story_state`
  回灌 10005 `quest.mainLineQuest`）；战令任务由 `feature_bp_task_exp` 发
  经验（33604），付过钱才删除；其余（日常/周常/成就等）不 delete、不记账、
  不发奖，留给各自领奖口（30525 / 30506 / 30507），避免净损失与跨协议双领。
- **主线进度门控（P2-04）**：186 条主线里 62 条是「关卡通关」条件
  （`task_step.finish_condition == [1, stageId]`），服务端有真值
  （`quest_progress` + `ProgressStore` 的 `quest.task:<qid>`）。30233 提交这类
  任务时若进度未达 `aim` → `-10458 QUEST_STEP_NOT_COMPLETED`，零副作用；
  30238 则逐条丢弃，其余照常结算（客户端「快速领取」会把主线/日常/周常/
  活动合成一包，整包拒会误伤）。另外 124 条是计数器条件、服务端算不出进度，
  一律 fail-open，只打一次 weak/ungated 日志。
- 30233 的 SC 没有 `rewards` 字段，`quest_rewards` 对非 story_rules 的 qid
  返回 `{}` 是正确行为：既不重复发奖，也不影响任务提交本身。
- AVG 配置里没有奖励的就是没有奖励，不编造；`agvType=2` 的战棋 tip 文本
  本来就不带奖励，只回合法 ack + 落盘标记。
- `activityRewardIds` 属活动限定，离线态不发。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, decode_req  # noqa: E402
import nc_registry as R  # noqa: E402
import config_tables as CFG  # noqa: E402
import quest_progress  # noqa: E402  (P2-04 主线进度门控)
from progress_store import ProgressStore  # noqa: E402

STORY_RULES = os.path.join(HERE, "story_rules.json")

# all.proto: SyncUpdateDiffEnum / QuestState / QuestDeleteReason
DIFF_RESOURCE = 16
DIFF_QUEST = 11
QUEST_STATE_RECEIVED = 1       # QuestStateReceived
QUEST_DELETE_COMPLETED = 1     # QuestDeleteReasonCompleted

# 任务 id 不在主线快照时的离线占位奖励已**取消**：30233/30238 走严格校验，
# 未登记 qid 一律拒绝。保留常量只会诱导后续调用方再次「填坑发奖」，故删除。
# E4 支线剧情仍保留占位（配置里确实存在无奖励的解锁档）。
FALLBACK_SIDE_REWARD = {1002: 20}

# 30238 是「一键领取所有可领」，不是「只选 N 个」：上限取 512，超限只截断
# 处理前 512 条并打 [!] 告警，**不整包拒绝**（否则进度深的正常玩家永远领不了）。
# 客户端单包没有字符上限，曾实测 4900 个 qid 一并提交。
MAX_QUEST_IDS_PER_REQ = 512

# proto_csmsg_ErrorCode.QUEST_NO_CONFIG_ID = -10451（任务无该 id 配置）
# 注意：旧值 -10201 是 BACKPACK_ITEM_OVERFLOW（背包物品溢出），不是“参数非法”；
# message__error_code.proto 里并不存在 ERR_INVALID_PARAM 这个枚举。
ERR_QUEST_NO_CONFIG = -10451
# 30238 的参数错用 QUEST_ONE_KEY_PARAM_ID，与 30233 区分（同一批 id 在两条
# 协议里的失败语义不同：单提交是「id 非法」，一键领取是「这包参数里有非法 id」）。
ERR_QUEST_ONE_KEY_PARAM = -10465
# 30233 专用：该任务步骤未完成（进度门控拒绝）。30238 不用它 —— 一键领取是
# 逐条丢弃，不整包拒绝。
ERR_QUEST_STEP_NOT_COMPLETED = -10458

FALLBACK_RULES = {"avg": {}, "quest": {}, "playable": [], "side": {}}

# E4：CS -> (SC, 类别)。四条统一走 `_settle_side`。
SIDE_CS_SC = {
    26418: (26419, "activity_interact"),
    29008: (29009, "fairy_story"),
    30027: (30028, "hero_quest"),
    37056: (37057, "warchess_avg"),
}


# ---------------------------------------------------------------- 静态规则
class StoryRules:
    """只读加载 story_rules.json；缺文件/损坏时安全降级为空规则。"""

    def __init__(self, path=None):
        self.path = path or STORY_RULES
        self._d = None
        self._loaded_ok = False

    def _data(self):
        if self._d is None:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    import json
                    self._d = json.load(f)
                self._loaded_ok = True
            except Exception as e:
                print("[!] story_rules.json 读取失败，剧情结算降级为占位奖励: %s" % e)
                self._d = dict(FALLBACK_RULES)
                self._loaded_ok = False
        return self._d

    def available(self):
        """规则表是否真实可用（用于「脏数据清洗」的 fail-safe 判断）。

        规则文件缺失时 `_data()` 会降级成空表；此时若照样做交集清洗，会把
        所有合法进度全部清空 —— 所以清洗必须先用本方法确认规则表可信。
        """
        return self._loaded_ok and bool(self._data().get("quest"))

    def avg(self, aid):
        return self._data()["avg"].get(str(int(aid)))

    def group_id(self, aid):
        row = self.avg(aid)
        return int(row["g"]) if row else int(aid)

    def avg_rewards(self, aid):
        row = self.avg(aid)
        if not row:
            return {}
        return {int(k): int(v) for k, v in (row.get("r") or {}).items()
                if int(k) > 0 and int(v) > 0}

    def quest(self, qid):
        return self._data()["quest"].get(str(int(qid)))

    def has_quest(self, qid):
        """qid 是否是 `story_rules.json` 登记的主线任务（`task.type==1`）。

        这是 `completed_tasks` 的白名单（会回灌 10005 mainLineQuest），
        **不是** 30233/30238 的入口白名单 —— 入口用 `has_task`（4900 条），
        否则成就/战令/活动任务会被误杀。
        """
        try:
            qid = int(qid)
        except (TypeError, ValueError):
            return False
        return qid > 0 and self.quest(qid) is not None

    def quest_rewards(self, qid):
        """配置真值奖励；**非主线 qid 返回空表**，不在本协议重复发奖。

        入口用 task 表放行通用提交（成就/战令/活动），本方法只认
        `story_rules.quest` 的主线奖励；非主线任务的奖励各有独立领取协议。
        `completed_tasks` 写入前另有 `has_quest` 186 条白名单，双保险。
        """
        row = self.quest(qid)
        if not row:
            return {}
        return {int(k): int(v) for k, v in (row.get("r") or {}).items()
                if int(k) > 0 and int(v) > 0}

    def quest_aim(self, qid):
        row = self.quest(qid)
        return max(1, int(row.get("a") or 1)) if row else 1

    def next_tasks(self, qids, excluded=()):
        """返回「本次提交后应当出现在客户端任务列表里」的下一条任务 id。

        过滤掉：本次已提交的任务、历史已完成的任务、配置里不存在的 id。
        """
        skip = {int(x) for x in qids} | {int(x) for x in excluded}
        out, seen = [], set()
        for q in qids:
            row = self.quest(q)
            if not row:
                continue
            for n in row.get("n") or []:
                n = int(n)
                if n <= 0 or n in skip or n in seen:
                    continue
                if self.quest(n) is None:
                    continue
                seen.add(n)
                out.append(n)
        return sorted(out)

    def playable(self):
        return [int(x) for x in self._data().get("playable", [])]

    # ------------------------------------------------------------ E4 支线
    def side(self):
        return self._data().get("side") or {}

    def activity_levels(self, act_id):
        """活动互动剧情逐档奖励 + avg_1/avg_2 播放链（按 actLongId 索引）。"""
        return (self.side().get("activity_levels") or {}).get(
            str(int(act_id))) or []

    def hero_task(self, hero_id, idx):
        """人形训练任务（training_task.lua）：key = 'heroId:indx'。"""
        return (self.side().get("hero_tasks") or {}).get(
            "%d:%d" % (int(hero_id), int(idx)))

    def side_playable(self):
        """四类支线剧情的代表 AVG id（登录包可播窗口）。"""
        return [int(x) for x in (self.side().get("playable") or [])]


RULES = StoryRules()

# `task` 表（4900 条）的 id 索引，一次性构建；None 表示表不可用（fail-open）。
_TASK_ID_INDEX = None
_TASK_TABLE_WARNED = False


def _task_id_index():
    """返回 task 表全部 id 的 str 集合；表缺失/异常时返回 None（fail-open）。"""
    global _TASK_ID_INDEX, _TASK_TABLE_WARNED
    if _TASK_ID_INDEX is not None:
        return _TASK_ID_INDEX
    try:
        table = CFG.get("task") or {}
    except Exception as e:
        if not _TASK_TABLE_WARNED:
            _TASK_TABLE_WARNED = True
            print("[!] task 配置表读取失败，30233/30238 入口白名单 fail-open: %s" % e)
        return None
    if not table:
        if not _TASK_TABLE_WARNED:
            _TASK_TABLE_WARNED = True
            print("[!] task 配置表为空，30233/30238 入口白名单 fail-open")
        return None
    idx = set()
    for k in table:
        try:
            idx.add(str(int(k)))
        except (TypeError, ValueError):
            idx.add(str(k))
    _TASK_ID_INDEX = idx
    return _TASK_ID_INDEX


def has_task(qid):
    """qid 是否存在于任务配置表（4900 条），30233/30238 的入口白名单。

    为什么不用 `story_rules.quest`（186 条）：30233 是**通用任务提交协议**，
    成就（2001）、战令（6300/7819）、活动翻转卡、雾礼、抽奖等都走它；只用
    186 条主线会把这些提交全部误判为非法，战令经验链随之断掉。

    为什么 fail-open 安全：接受提交后还有三道写侧闸门 ——
      1. `quest_rewards` 只认 story_rules 真值，非主线 qid 返回 `{}`，**不发奖**；
      2. `completed_tasks` 写入前用 186 条主线白名单过滤，不会污染 10005；
      3. 战令经验由 `feature_bp_task_exp` 自己读 task 表真值 + per-quest 幂等。
    """
    try:
        qid = int(qid)
    except (TypeError, ValueError):
        return False
    if qid <= 0:
        return False
    idx = _task_id_index()
    if idx is None:
        return True
    return str(qid) in idx


def sanitize_story_state(state):
    """清洗历史脏数据（就地修改），两个桶用两套白名单。

    `completed_tasks`：白名单 = `story_rules.json` 的 186 条主线（`task.type==1`）。
    它会被 `unlock_inject._apply_story_state`（unlock_inject.py:732/764-769）
    逐条灌进每次登录 10005 的 `quest.mainLineQuest`，直接决定主线任务链是否
    可见；历史版本把任意 qid 写进来，4900 条「主线已完成」等于毁档。

    `quests_claimed`：白名单 = `task` 配置表 4900 条。它是通用发奖幂等账本，
    历史数据/旧版本可能记录成就、战令、活动任务；按 186 条清洗会误删这些
    合法账本项（虽然本轮 30233 已只给主线记账，清洗仍需兼容存量）。

    fail-safe：各自白名单不可用（`RULES.available()` 为假 / task 表为空）时
    **跳过该桶、不清理** —— 宁可保留脏数据，也不能因为读不到配置误删合法进度。

    :return: (removed_ids, changed)。`removed_ids` 仅用于日志。
    """
    removed, changed = [], False

    def _drop(bucket, is_legal):
        nonlocal changed
        if not isinstance(bucket, dict):
            return
        for raw in list(bucket.keys()):
            try:
                ok = int(raw) > 0 and is_legal(int(raw))
            except (TypeError, ValueError):
                ok = False
            if ok:
                continue
            removed.append(int(raw) if str(raw).lstrip("-").isdigit() else raw)
            del bucket[raw]
            changed = True

    if RULES.available():
        quests = RULES._data().get("quest") or {}
        _drop(state.get("completed_tasks"), lambda q: str(q) in quests)

    task_idx = _task_id_index()
    if task_idx is not None:
        _drop(state.get("quests_claimed"), lambda q: str(q) in task_idx)

    return removed, changed


# ---------------------------------------------------------------- 账号状态
class StoryState:
    """账号级剧情进度，落在 write/story_state.json（原子写由 FeatureStore 保证）。"""

    FILE = "story_state"

    def __init__(self, store):
        self.store = store

    def load(self):
        d = self.store.load(self.FILE)
        for k in ("avg_played", "quests_claimed", "completed_tasks", "unread"):
            if not isinstance(d.get(k), (dict, list)):
                d[k] = [] if k == "unread" else {}
        # 修复历史脏数据：旧版本把任意 qid 写进 completed_tasks，登录回灌会
        # 让客户端主线全部消失。每次载入做交集并只在确有脏数据时落盘（幂等）。
        removed, changed = sanitize_story_state(d)
        if changed:
            self.save(d)
            print("[story] 已清洗 story_state 中 %d 条未登记任务 id: %s"
                  % (len(removed), removed[:8]))
        return d

    def save(self, d):
        return self.store.save(self.FILE, d)

    @staticmethod
    def _ids(values):
        out = []
        for v in values or []:
            try:
                i = int(v)
                if i > 0:
                    out.append(i)
            except (TypeError, ValueError):
                continue
        return out

    def mark_avg_played(self, aids):
        """标记 AVG 已播/已结算；返回本次**首次**结算的 id 列表（幂等）。"""
        d = self.load()
        played = d["avg_played"]
        fresh = []
        for a in aids:
            k = str(a)
            if k in played:
                continue
            played[k] = int(time.time())
            fresh.append(a)
        if fresh:
            keys = {str(a) for a in fresh}
            d["unread"] = [x for x in d["unread"] if str(x) not in keys]
        d["last_avg"] = {"ids": [int(x) for x in aids],
                         "ts": int(time.time())}
        self.save(d)
        return fresh

    def mark_quests_claimed(self, qids):
        """标记任务已领取；返回本次首次结算的 id 列表（幂等）。

        `quests_claimed` 是发奖幂等账本；`completed_tasks` 是主线完成真值，
        只记 `story_rules.json` 的 186 条 —— 它会被回灌 10005 mainLineQuest。
        `_settle` 入口已按主线/非主线分流，只把 payable 传进来；这里保留
        `has_quest` 二次筛选作为纵深防御（非主线即使误传也不会进 completed）。
        """
        d = self.load()
        claimed = d["quests_claimed"]
        done = d["completed_tasks"]
        fresh = []
        fresh_mainline = []
        for q in qids:
            k = str(q)
            if k in claimed:
                continue
            claimed[k] = int(time.time())
            if RULES.has_quest(q):
                done[k] = int(time.time())
                fresh_mainline.append(q)
            fresh.append(q)
        if fresh:
            d["last_quest"] = {"ids": [int(x) for x in fresh],
                               "ts": int(time.time())}
        self.save(d)
        # truth-ownership-migration 第二刀：主线完成真值写点收敛到 progress。
        # completed_tasks 仍是兼容镜像（老存档不丢 10005 显示），但在线读点
        # 一律以 progress.quest.task 为准（见 unlock_inject._apply_story_state）。
        # 只写 story_rules 白名单主线；幂等由 record_done 内部保证，失败不影响发奖。
        if fresh_mainline:
            try:
                import progress_mainline
                _wd = getattr(self.store, "dir", None)
                for q in fresh_mainline:
                    progress_mainline.record_done(
                        _wd, q, source="story:30233",
                        idem_key="mainline:story:%d" % int(q))
            except Exception as e:
                print("[!] 主线完成 progress 写点失败（不影响发奖）: %s" % e)
        return fresh

    def completed(self):
        return self._ids(self.load()["completed_tasks"].keys())

    def unread(self):
        return self._ids(self.load()["unread"])

    def played_ids(self):
        return self._ids(self.load()["avg_played"].keys())

    def keep_unread(self, aids):
        """把「接下来要播」的 AVG 显式标为未读，供登录包回灌时保留。

        ⚠️ 这是 E4「补剧情」的关键：26419 的 rewards 会让客户端在**本次**
        续播 avg_1/avg_2；但如果服务端同时把它们标成已读，重登后
        `CompleteAllAvg` 会跳过、`IsAvgPlayed` 为真 —— 剧情就再也不播了。
        所以「播放链的下一批剧情」必须进 unread，而不是 avg_played。
        """
        aids = self._ids(aids)
        if not aids:
            return
        d = self.load()
        cur = {str(x) for x in (d.get("unread") or [])}
        cur.update(str(a) for a in aids)
        d["unread"] = sorted(int(x) for x in cur)
        self.save(d)

    # ---------------------------------------------------------- E4 支线结算
    def side_count(self, kind):
        """该类别已结算的条目数（用于活动剧情的逐档推进）。"""
        d = self.load()
        return len((d.get("side_claimed") or {}).get(kind) or {})

    def mark_side(self, kind, key, meta=None):
        """标记一条支线剧情已结算；返回本次的 1-based 序号，重复返回 None。

        与 `mark_avg_played` 同构：幂等由「key 是否已存在」保证，重复点击
        仍会让 handler 回合法 ack（客户端 cs_WaitNetworkResponse 不会卡死）。
        """
        d = self.load()
        all_side = d.setdefault("side_claimed", {})
        bucket = all_side.setdefault(kind, {})
        k = str(key)
        if k in bucket:
            return None
        row = {"ts": int(time.time())}
        if meta:
            row.update(meta)
        bucket[k] = row
        d["last_side"] = {"kind": kind, "key": k, "index": len(bucket)}
        self.save(d)
        return len(bucket)


# ---------------------------------------------------------------- 通用结算
def _merge(dst, src):
    for k, v in (src or {}).items():
        k, v = int(k), int(v)
        if k > 0 and v > 0:
            dst[k] = dst.get(k, 0) + v


def _reject(ctx, sc_cmd, reason, err=None):
    """拒绝应答：`ret != 0` + 空 diff。不发奖、不落盘。

    客户端 `TaskNetworkCtrl.OnRecvCommitQuest` 只调 HandleDiff，不看 ret；
    但 30238 的领取界面会按 ret 提示失败。回归重点是**服务端副作用为零**：
    脏 qid 绝不能进 `completed_tasks`（会经登录包毁掉主线）。

    `err` 由调用方按协议给定（30234 = -10451，30239 = -10465，
    进度门控 = -10458），默认沿用 `ERR_QUEST_NO_CONFIG`。
    """
    code = ERR_QUEST_NO_CONFIG if err is None else int(err)

    def fill(m):
        if hasattr(m, "ret"):
            m.ret = code

    raw, _ = Response.build(sc_cmd, fill=fill)
    if raw is None:
        return None
    ctx.log("[story] 拒绝 sc=%s ret=%d: %s" % (sc_cmd, code, reason))
    return [ctx.emit(sc_cmd, raw, "story_reject")]


def _filter_quest_ids(ctx, sc_cmd, quest_ids):
    """30233/30238 的 qid 截断 + 入口白名单。

    两条规则：
      1. 超过 `MAX_QUEST_IDS_PER_REQ`（512）只处理前 512 条并告警 —— 30238 是
         「一键领取所有可领」，整包拒绝会误伤进度深的正常玩家；
      2. 保留下来的 qid 必须存在于 `task` 配置表（4900 条）：30233 是**通用
         任务提交协议**，以下客户端调用点都走它，不能只放行主线：
           UIAchievementSystem:192（成就）、UINBattlePassTaskListItemActivity:20
           （战令）、UIActivityFlipCardTaskWindow:83（翻转卡）、
           UIActivityHazeGiftMain:306（雾礼）、UINDrawLotteryTaskItem:76（抽奖）。
         只拦配置里根本不存在的 id（如 777）。

    实测口径：task 表 4900 行，`type==1` 共 186 条，且这 186 条与
    `story_rules.quest` 逐条相等（差集为 0）。因此 completed_tasks 继续用
    186 条白名单是等价且安全的；入口则必须用 4900 条的 task 表。

    本函数只做**存在性**校验（参数错）；「进度是否达成」由
    `_gate_quest_ids` 在其后单独处理（P2-04）。参数错码按协议区分：
    30234 用 `QUEST_NO_CONFIG_ID(-10451)`，30239 用
    `QUEST_ONE_KEY_PARAM_ID(-10465)`。

    :return: (kept_ids, refused_frames)；`refused_frames` 非 None 表示拒绝。
    """
    if len(quest_ids) > MAX_QUEST_IDS_PER_REQ:
        ctx.log("[!] [story] sc=%s 任务 id 数 %d 超过上限 %d，仅处理前 %d 条"
                % (sc_cmd, len(quest_ids), MAX_QUEST_IDS_PER_REQ,
                   MAX_QUEST_IDS_PER_REQ))
        quest_ids = quest_ids[:MAX_QUEST_IDS_PER_REQ]
    bad = [q for q in quest_ids if not has_task(q)]
    if bad:
        err = (ERR_QUEST_ONE_KEY_PARAM if sc_cmd == 30239
               else ERR_QUEST_NO_CONFIG)
        return None, _reject(ctx, sc_cmd, "任务配置表不存在 id=%s（共 %d 个）"
                             % (bad[:8], len(bad)), err=err)
    return quest_ids, None


def _progress_store(ctx):
    """从 ctx 取账号进度存储；拿不到写入目录时返回 None（门控 fail-open）。"""
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    if not write_dir:
        return None
    try:
        return ProgressStore(write_dir)
    except Exception as e:
        ctx.log("[!] [story] ProgressStore 不可用，主线门控 fail-open: %s" % e)
        return None


def _gate_quest_ids(ctx, sc_cmd, quest_ids):
    """30233 / 30238 的**主线进度门控**（必须在 `_settle` 之前调用）。

    语义按协议分开，因为两者的客户端行为完全不同：

    * **30234（30233 单 id 提交）**：该 id 是主线 + gateable + 进度未达
      `aim` → 回 `-10458 QUEST_STEP_NOT_COMPLETED`，**零副作用**（不发奖、
      不写 quests_claimed/completed_tasks、不带任何 diff）。
    * **30239（30238 一键领取）**：**逐条丢弃**未达成的 gateable 主线并留痕，
      其余照常结算；即使全被丢弃也回**合法** `ret=0`。原因是客户端主页/导航栏
      的「快速领取」会把主线 + 日常 + 周常 + 活动任务合成一个 ids map 发一包，
      整包拒绝会连带正常任务一起领不了。

    非主线 id 与 124 条非门控主线（计数器条件，服务端无进度真值）一律放行，
    由 `quest_progress.blocks()` 统一判定，不在本函数里重复口径。

    :return: (kept_ids, refused_frames)
    """
    if not quest_ids:
        return quest_ids, None
    store = _progress_store(ctx)
    blocked = [q for q in quest_ids if quest_progress.blocks(store, q)]
    if not blocked:
        return quest_ids, None
    if sc_cmd == 30239:
        drop = set(blocked)
        kept = [q for q in quest_ids if q not in drop]
        ctx.log("[story] sc=30239 丢弃未达成主线 %s（其余 %d 条照常结算）"
                % (blocked[:8], len(kept)))
        return kept, None
    return None, _reject(
        ctx, sc_cmd, "主线任务 %s 步骤未完成（进度门控）" % blocked[:1],
        err=ERR_QUEST_STEP_NOT_COMPLETED)


def _bp_quest_keys(ctx):
    """已由战令经验账本（battlepass_task_exp.json）付过钱的 qid 集合。

    只读 `{"quests": {passId: {qid: {...}}}}`；不改 `feature_bp_task_exp` 的
    任何签名/落盘格式。用于判断 `BPT.apply_quests` 本次真正结算了哪些任务，
    只有这些任务才允许进 `quest.delete`（付过钱才删）。
    """
    try:
        d = ctx.store.load("battlepass_task_exp") or {}
    except Exception:
        return set()
    out = set()
    for seen in (d.get("quests") or {}).values():
        if not isinstance(seen, dict):
            continue
        for q in seen:
            try:
                out.add(int(q))
            except (TypeError, ValueError):
                continue
    return out


def _settle(ctx, sc_cmd, avg_ids, quest_ids):
    """构造 4 个 SC 的统一结算：rewards + quest/resource diff + 落盘。

    只删除 / 只记账 / 只发奖「本次真的付过钱」的任务，三条通路互不重叠：
      * 主线（story_rules 186）→ 现有 story lane（发奖 + completed_tasks）；
      * 周期任务（`task.type` ∈ `PERIOD_QUEST_TYPES` = 4/5，即日常/周常）→
        与 30525 共用**同一本账**（`quest.claim:<qid>`），奖励取 `task` 表真值。
        这是 P2-04b 的终态：官服这份 30239 本来就会发日常/周常奖励
        （见 `captures/official_20261115_0952_decoded.json`：删 15001 同时发
        `{7:10, 11:5}`，与 `task[15001].rewardIds/rewardNums` 逐项相等），
        旧的「周期任务一律零副作用」只是过渡态，会吞掉快速领取的奖励。
      * 战令任务 → 由 `feature_bp_task_exp.apply_quests` 发经验（33604），
        调用前后按 `battlepass_task_exp.json` 差集判定谁真的付了钱，付过才删；
      * 其余（成就 / 英雄任务等）→ 本协议不发放：不 delete、不记 claimed、
        不发奖，只留日志。它们各有独立领奖口（成就 30506/30507、人形 30240），
        在这里删掉会变成「任务消失 + 奖励零发放」的净损失。

    `refreshPeriodQuest` 的语义是「服务端在本帧删了周期任务，客户端要重拉
    30522 周期详情」—— 只有当本次真的付了周期任务时才置 True。无脑置 True
    会让客户端每交一条主线就重拉一次周期页；恒 False 则周期任务被删后
    日常/周常页残留灰行。
    """
    if ctx.store is None:
        return None
    quest_ids = StoryState._ids(quest_ids)
    if quest_ids:
        # 纵深防御：handler 入口已经过 `_filter_quest_ids` + `_gate_quest_ids`，
        # 这里再筛一次，保证任何绕过入口直接调 `_settle` 的调用方也不会把
        # 配置里不存在的 id 写进 completed_tasks。
        quest_ids, refused = _filter_quest_ids(ctx, sc_cmd, quest_ids)
        if refused is not None:
            return refused
    st = StoryState(ctx.store)
    now = int(time.time())

    # 1) 分流：主线走 story lane；周期任务走统一账本；其余先不记账（可能被战令付钱）
    payable = [q for q in quest_ids if RULES.has_quest(q)]
    others = [q for q in quest_ids if not RULES.has_quest(q)]
    periodic = [q for q in others
                if quest_progress.task_type(q) in quest_progress.PERIOD_QUEST_TYPES]
    rest = [q for q in others if q not in set(periodic)]

    # 2) 幂等：只有「首次结算」才发奖；重复点击仍回合法应答（避免客户端卡等待）
    #    入口用 task 表存在性放行（30233 是通用提交协议）；写 completed_tasks
    #    前由 mark_quests_claimed 再用 story_rules 186 条筛一次（第二道纵深防御），
    #    该字段会被 unlock_inject 逐条回灌 mainLineQuest，绝不能混入非主线 id。
    fresh_avg = st.mark_avg_played(avg_ids) if avg_ids else []
    fresh_q = st.mark_quests_claimed(payable) if payable else []

    rewards = {}
    for a in fresh_avg:
        _merge(rewards, RULES.avg_rewards(a))
    for q in fresh_q:
        _merge(rewards, RULES.quest_rewards(q))

    # 2b) 周期任务：跨协议一把锁（与 30525 共用 `quest.claim:<qid>`）。
    #     顺序铁律是**先记账再发奖** —— 记账落在 `ProgressStore` 里带 idem 键，
    #     第二个协议进来直接命中 replay，不会重复发；反过来说如果这里先发奖再
    #     记账，两条协议并发就会各发一次。
    #     迁移只在批里真有周期任务时做：没有周期任务就没有领取动作，纯主线批
    #     不必每次多读一遍旧账桶（30525 侧进门同样会迁移）。
    periodic_paid = []
    if periodic:
        store = _progress_store(ctx)
        quest_progress.migrate_legacy_claims(store)
        for q in periodic:
            part = quest_progress.task_rewards(q)
            if not part:
                ctx.log("[story] cs=%s 周期任务 %s 配置无奖励，跳过不记账"
                        % (sc_cmd, q))
                continue
            # 单个任务的账本异常不能拖垮整包：走到这里时主线已经写进
            # `quests_claimed`（`mark_quests_claimed` 之上已落盘），抛出去会让
            # 「主线标记已领、奖励一帧都没发」变成永久净损失。
            try:
                fresh = quest_progress.claim_quest(store, q, "quest_reward",
                                                   "story:%d" % sc_cmd)
            except Exception as e:
                ctx.log("[LEDGER-ALERT] cs=%s 周期任务 %s 记账异常，本包跳过它: %s"
                        % (sc_cmd, q, e))
                continue
            if not fresh:
                ctx.log("[story] cs=%s 周期任务 %s 已由其他协议领取，本次零副作用"
                        % (sc_cmd, q))
                continue
            for iid, num in part.items():
                rewards[int(iid)] = rewards.get(int(iid), 0) + int(num)
            periodic_paid.append(q)

    # 3) 资源入包；Backpack.grant 返回的是 SC_RESOURCE_SyncUpdateDiff 的
    #    序列化字节，可直接灌进 syncUpdateDiff.resource（同一消息类型）。
    #    发奖异常必须响亮：2b 的记账已经落盘，静默吞异常会变成「永久少发」。
    res_diff = None
    if rewards and ctx.backpack is not None:
        key = "a:%s|q:%s" % (",".join(map(str, fresh_avg)),
                             ",".join(map(str, fresh_q + periodic_paid)))
        try:
            touched, res_diff = ctx.backpack.grant(
                rewards, dedupe_key=key, dedupe_bucket="story_granted")
        except Exception as e:
            ctx.log("[LEDGER-ALERT] cs=%s 任务已记账但发奖失败，需人工补偿 "
                    "rewards=%s 主线=%s 周期=%s err=%s"
                    % (sc_cmd, rewards, fresh_q, periodic_paid, e))

    # 4) 战令经验：非主线任务也可能付钱（7819 的 item15 = 战令 activeItemId），
    #    由 BPT 自己按 (pass, quest) 落盘幂等；只有账本新增的 qid 才允许删。
    extra = []
    bp_paid = []
    if rest:
        try:
            import feature_bp_task_exp as BPT
            before_bp = _bp_quest_keys(ctx)
            extra = BPT.apply_quests(ctx, rest) or []
            bp_paid = [q for q in rest if q in (_bp_quest_keys(ctx) - before_bp)]
        except Exception as e:
            ctx.log("[story] 战令任务经验结算异常（不影响任务本身）: %s" % e)

    deleted = payable + periodic_paid + bp_paid
    unpaid = [q for q in rest if q not in set(bp_paid)]
    if unpaid:
        ctx.log("[story] sc=%s 任务 %s 非主线且本协议不发放（成就走 30506/30507，"
                "人形走 30240，战令走 33604），不删除不记账"
                % (sc_cmd, unpaid[:8]))

    # 5) 任务链：delete 掉本次真正付过钱的任务，update 出下一条
    next_ids = RULES.next_tasks(payable, excluded=st.completed()) \
        if payable else []

    def fill(m):
        if hasattr(m, "rewards"):
            for iid, num in rewards.items():
                m.rewards[int(iid)] = int(num)
        if hasattr(m, "refreshPeriodQuest"):
            # 语义 = 「本帧删了周期任务，客户端需重拉 30522」。只有真删了才置 True。
            m.refreshPeriodQuest = bool(periodic_paid)
        d = m.syncUpdateDiff
        if res_diff:
            d.flag[DIFF_RESOURCE] = True
            d.resource.ParseFromString(res_diff)
        if deleted:
            d.flag[DIFF_QUEST] = True
            for q in deleted:
                d.quest.delete[int(q)] = QUEST_DELETE_COMPLETED
            for n in next_ids:
                e = d.quest.update[int(n)]
                e.id = int(n)
                e.state = QUEST_STATE_RECEIVED
                e.acceptedTm = now
                e.expiredTm = 0
                e.disappearTm = 0
                e.stepIdx = 1
                e.schedule = 0
                # aim 与门控同源：判定用的目标值就是这里下发的 target，
                # 改口径只能改 quest_progress.aim_of 一处。
                e.aim = quest_progress.aim_of(n)

    ack, _ = Response.build(sc_cmd, fill=fill)
    if ack is None:
        return None

    ctx.log(
        "[story] cs=%s -> sc=%s | avg=%s(首次%s) 主线=%s(首次%s) "
        "周期=%s(本次付%s) 其余=%s(战令付%s) next=%s rewards=%s diff=%s%s"
        % (_last_cs(ctx, sc_cmd), sc_cmd,
           avg_ids, fresh_avg, payable, fresh_q, periodic, periodic_paid,
           rest[:8], bp_paid[:8],
           next_ids, rewards,
           "resource" if res_diff else "-",
           "+quest" if deleted else ""))
    return [ctx.emit(sc_cmd, ack, "story")] + list(extra)


def _last_cs(ctx, sc_cmd):
    return {31022: 31021, 31024: 31023,
            30234: 30233, 30239: 30238}.get(sc_cmd, "?")


# ---------------------------------------------------------------- 4 个 handler
def handle_avg_complete(ctx, cs_cmd, payload):
    """31021 CS_AVG_Complete{avgId, op} -> 31022。"""
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    aid = int(getattr(req, "avgId", 0) or 0)
    if aid <= 0:
        return None
    return _settle(ctx, 31022, [aid], [])


def handle_avg_complete_multi(ctx, cs_cmd, payload):
    """31023 CS_AVG_Complete_Multi{avgIds[], op} -> 31024。"""
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    ids = StoryState._ids(getattr(req, "avgIds", []) or [])
    if not ids:
        return None
    return _settle(ctx, 31024, ids, [])


def handle_quest_commit(ctx, cs_cmd, payload):
    """30233 CS_QUEST_CommitQuest{qusetId} -> 30234。

    注意 proto 字段名是 `qusetId`（官方拼写错误），不要改成 questId。

    入口顺序（P2-04）：存在性校验（-10451）→ 主线进度门控（-10458）→ 结算。
    门控必须在 `_settle` 之前，否则「拒绝」也已经发出去了奖励与完成记录。
    """
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    qid = int(getattr(req, "qusetId", 0) or 0)
    if qid <= 0:
        return None
    ids, refused = _filter_quest_ids(ctx, 30234, [qid])
    if refused is not None:
        return refused
    ids, refused = _gate_quest_ids(ctx, 30234, ids)
    if refused is not None:
        return refused
    return _settle(ctx, 30234, [], ids)


def handle_quest_onekey(ctx, cs_cmd, payload):
    """30238 CS_QUEST_OneKeyPick{ids: map<uint32,bool>} -> 30239。

    门控是**逐条丢弃**（不是整包拒绝）：这包通常是「快速领取」把主线 +
    日常 + 周常 + 活动合成的一个 map，整包拒会误伤正常任务。
    """
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    raw = getattr(req, "ids", None)
    try:
        keys = list(raw.keys()) if raw is not None else []
    except AttributeError:
        keys = list(raw or [])
    ids = StoryState._ids(keys)
    if not ids:
        return None
    ids, refused = _filter_quest_ids(ctx, 30239, ids)
    if refused is not None:
        return refused
    ids, refused = _gate_quest_ids(ctx, 30239, ids)
    if refused is not None:
        return refused
    return _settle(ctx, 30239, [], ids)


# ------------------------------------------------------------ E4 支线结算
def _settle_side(ctx, sc_cmd, kind, key, rewards,
                 unlock_avg_ids=(), played_avg_ids=(), level=0, fallback=False):
    """四条支线剧情 SC 的统一结算（配置真值奖励 + 幂等 + 剧情链推进）。

    与 `_settle` 不能硬套，因为四条 SC 的形状各不相同：
    - 26419：`rewards`(map) + `syncUpdateDiff` + `StoryLevelAwardGot`。
      `rewards` 是**剧情链的一部分**（客户端拿它续播 avg_1/avg_2）。
    - 29009 / 30028：只有 `syncUpdateDiff`，奖励全靠 resource 差分。
    - 37057：**没有任何可填字段**，只有 ret。奖励必须由额外 30012 主动推。

    `unlock_avg_ids` = 本次结算后「接下来要播」的剧情（进 unread，保留可播）；
    `played_avg_ids` = 本次结算前「已经播完」的剧情（进 avg_played，冷启动保持）。
    """
    if ctx.store is None:
        return None
    st = StoryState(ctx.store)
    idx = st.mark_side(
        kind, key,
        meta={"sc": sc_cmd, "fallback": bool(fallback)})
    fresh = idx is not None
    pay = ({int(k): int(v) for k, v in rewards.items()
            if int(k) > 0 and int(v) > 0} if fresh else {})

    if fresh and unlock_avg_ids:
        st.keep_unread(unlock_avg_ids)      # ← 补剧情：保留可播窗口
    if fresh and played_avg_ids:
        st.mark_avg_played(played_avg_ids)  # ← 已播完，冷启动保持

    res_diff = None
    if pay and ctx.backpack is not None:
        _, res_diff = ctx.backpack.grant(
            pay, dedupe_key="%s:%s" % (kind, key),
            dedupe_bucket="story_side")

    def fill(m):
        if hasattr(m, "rewards"):
            for iid, num in pay.items():
                m.rewards[int(iid)] = int(num)
        if hasattr(m, "StoryLevelAwardGot"):
            # 即使重复提交也回填已领层级：既让 26419 非空，也告诉客户端
            # 「领到第几档」，避免 FinishTeamStoryCallback 拿到空 args。
            m.StoryLevelAwardGot = int(level or idx or st.side_count(kind))
        d = getattr(m, "syncUpdateDiff", None)
        if d is not None:
            d.SetInParent()                 # 让字段存在，回包不再是 0B
            if res_diff:
                m.syncUpdateDiff.flag[DIFF_RESOURCE] = True
                m.syncUpdateDiff.resource.ParseFromString(res_diff)

    ack, _ = Response.build(sc_cmd, fill=fill)
    if ack is None:
        return None

    out = []
    # 37057 没有 syncUpdateDiff：资源差分只能作为独立 30012 帧主动推送。
    if sc_cmd == 37057 and res_diff:
        out.append(ctx.emit(30012, res_diff, "story"))
    out.append(ctx.emit(sc_cmd, ack, "story"))

    cs = next((c for c, (s, _) in SIDE_CS_SC.items() if s == sc_cmd), "?")
    ctx.log("[story-side] cs=%s -> sc=%s | kind=%s key=%s idx=%s(首次%s) "
            "rewards=%s diff=%s push30012=%s unlock_avg=%s%s"
            % (cs, sc_cmd, kind, key, idx, fresh, pay,
               "resource" if res_diff else "-",
               bool(sc_cmd == 37057 and res_diff),
               list(unlock_avg_ids),
               " [fallback]" if fallback else ""))
    return out


def _side_rewards(rule_rewards, label):
    """配置真值优先；缺失时给占位并在日志/文档里标注，不假装是官服奖励。"""
    r = {int(k): int(v) for k, v in (rule_rewards or {}).items()
         if int(k) > 0 and int(v) > 0}
    return (r or dict(FALLBACK_SIDE_REWARD)), not r


def handle_activity_interact_story_award(ctx, cs_cmd, payload):
    """26418 CS_ACTIVITY_Interact_Story_Award{actLongId} -> 26419。

    按已领档数从 `activity_interact_story_level.lua` 取下一档奖励，并把
    该档的 `avg_1/avg_2` 放进 unread —— 这是「补剧情」的实际动作：
    登录包回灌时保留这些 AVG 未读，客户端才会真正播放它们。
    ⚠️ 24003 第 1 档（`level=2`）在配置里只有 avg_1、**没有奖励**，
    属于「解锁档」；此时沿用项目既有的离线占位（日志标 [fallback]），
    第 2 档起全部是配置真值。
    """
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    act = int(getattr(req, "actLongId", 0) or 0)
    if act <= 0:
        return None
    levels = RULES.activity_levels(act)
    done = StoryState(ctx.store).side_count("activity_interact")
    step = levels[min(done, len(levels) - 1)] if levels else {}
    rewards, fallback = _side_rewards(step.get("r"), "activity:%s" % act)
    return _settle_side(
        ctx, 26419, "activity_interact", str(act), rewards,
        unlock_avg_ids=step.get("avg") or [],
        level=int(step.get("level") or (done + 1)),
        fallback=fallback)


def handle_fairy_story_rewards(ctx, cs_cmd, payload):
    """29008 CS_Fairy_StoryRewards{uid, storyId} -> 29009。"""
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    uid = int(getattr(req, "uid", 0) or 0)
    story_id = int(getattr(req, "storyId", 0) or 0)
    if story_id <= 0:
        return None
    rewards, fallback = _side_rewards(
        RULES.avg_rewards(story_id), "fairy:%s" % story_id)
    return _settle_side(
        ctx, 29009, "fairy_story", "%s:%s" % (uid, story_id), rewards,
        played_avg_ids=[story_id], fallback=fallback)


def handle_hero_quest_finish(ctx, cs_cmd, payload):
    """30027 CS_HERO_QuestFinish{heroId, idx} -> 30028。

    奖励取 `training_task.lua`（93 个人形 × 5 档），key 正好是 `heroId:idx`。
    """
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    hero = int(getattr(req, "heroId", 0) or 0)
    idx = int(getattr(req, "idx", 0) or 0)
    if hero <= 0 or idx <= 0:
        return None
    row = RULES.hero_task(hero, idx)
    rewards, fallback = _side_rewards(
        (row or {}).get("r"), "hero:%s:%s" % (hero, idx))
    return _settle_side(
        ctx, 30028, "hero_quest", "%s:%s" % (hero, idx), rewards,
        fallback=fallback)


def handle_warchess_avg_over(ctx, cs_cmd, payload):
    """37056 CS_WarChess_AvgOver{avgId, agvType} -> 37057。

    `agvType=1` 是 AVG（id 在 story_avg 里，有配置奖励）；`agvType=2` 是
    `warchess_tip` 文本，配置里本来就没有奖励 —— 只回合法 ack + 落盘标记，
    让客户端的 `QuickExeWCGuideActions` 继续推进，不编造奖励。
    """
    req = decode_req(cs_cmd, payload, require_fields=True)
    if req is None:
        return None
    avg_id = int(getattr(req, "avgId", 0) or 0)
    typ = int(getattr(req, "agvType", 0) or 0)
    if avg_id <= 0:
        return None
    r = RULES.avg_rewards(avg_id) if typ == 1 else {}
    fallback = False
    if typ == 1 and not r:
        r, fallback = dict(FALLBACK_SIDE_REWARD), True
    return _settle_side(
        ctx, 37057, "warchess_avg", "%s:%s" % (typ, avg_id), r,
        played_avg_ids=[avg_id] if typ == 1 else [],
        fallback=fallback)


# ---------------------------------------------------------------- 自检入口
def selftest():
    """不依赖游戏运行时的结构性自检。"""
    import json
    ok = True

    def chk(name, cond, note=""):
        nonlocal ok
        print("  [%s] %s %s" % ("OK" if cond else "FAIL", name, note))
        ok = ok and bool(cond)

    print("=== story_handler 自检 ===")
    chk("规则快照存在", os.path.exists(STORY_RULES))
    d = RULES._data()
    chk("AVG 规则数 >= 2000", len(d["avg"]) >= 2000, str(len(d["avg"])))
    chk("主线任务规则数 >= 180", len(d["quest"]) >= 180,
        str(len(d["quest"])))
    chk("第一章可播窗口非空", len(RULES.playable()) > 0,
        str(len(RULES.playable())))
    chk("第一章 AVG 有配置奖励",
        all(RULES.avg_rewards(a) for a in RULES.playable()))
    q = sorted(int(x) for x in d["quest"])[0]
    chk("主线首任务有 next_task", bool(RULES.next_tasks([q])),
        "id=%s next=%s" % (q, RULES.next_tasks([q])))
    chk("主线首任务有真实奖励", bool(RULES.quest_rewards(q)),
        str(RULES.quest_rewards(q)))
    chk("未登记 qid 无奖励(不发兜底)", RULES.quest_rewards(777) == {},
        str(RULES.quest_rewards(777)))

    # 每个 SC 都应能构造出带 diff 的应答
    import tempfile
    from feature_restore import FeatureStore

    class _Live:
        """最小 LiveState 替身：能产出真实形状的 SC_RESOURCE_SyncUpdateDiff。"""

        def __init__(self):
            self.items = []

        def add_items(self, items):
            self.items.extend(items)
            return [int(i) for i, _ in items]

        def res_diff_payload(self, item_ids=None, currency_ids=None):
            cls = R.REG.msg_class("proto_csmsg.SC_RESOURCE_SyncUpdateDiff")
            m = cls()
            for iid, num in self.items:
                if item_ids is not None and int(iid) not in item_ids:
                    continue
                e = m.backpack.updates[int(iid)]
                e.id = int(iid)
                e.count = int(num)
            return m.SerializeToString()

    from feature_restore import Backpack

    class _Ctx:
        """轻量 FeatureContext 替身（避免自检反向依赖 feature_handlers）。"""

        def __init__(self, store):
            self.emit = lambda c, p, t: (c, p, t)
            self.store = store
            self.backpack = Backpack(_Live(), store)
            self.live = None
            self.shard = None

        def log(self, msg):
            print("    " + msg)

    def make_ctx():
        # ⚠️ 每个 case 必须用独立账号目录：四个协议共用同一批 id 时，
        #    幂等去重会让后一个 case 变成「重复结算」，自检会误报 FAIL。
        store = FeatureStore(tempfile.mkdtemp(prefix="story_selftest_"))
        return store, _Ctx(store)

    aid = RULES.playable()[0]
    cases = [
        (31021, 31022, handle_avg_complete, {"avgId": aid, "op": 0}),
        (31023, 31024, handle_avg_complete_multi, {"avgIds": [aid], "op": 0}),
        (30233, 30234, handle_quest_commit, {"qusetId": q}),
        (30238, 30239, handle_quest_onekey, {"ids": {str(q): True}}),
    ]
    last = None
    for cs, sc, fn, body in cases:
        store, ctx = make_ctx()
        cls = R.REG.msg_class(R.REG.fq_of(cs))
        m = cls()
        from google.protobuf import json_format
        json_format.ParseDict(body, m)
        payload = m.SerializeToString()
        out = fn(ctx, cs, payload)
        chk("%s -> %s 有应答" % (cs, sc), bool(out),
            "%dB" % (len(out[0][1]) if out else 0))
        if not out:
            continue
        rcls = R.REG.msg_class(R.REG.fq_of(sc))
        r = rcls()
        r.ParseFromString(out[0][1])
        flags = list(r.syncUpdateDiff.flag.keys()) if r.HasField("syncUpdateDiff") else []
        chk("%s ret=0" % sc, int(r.ret) == 0, str(flags))
        chk("%s 带 resource diff" % sc, DIFF_RESOURCE in flags, str(flags))
        if sc in (30234, 30239):
            chk("%s 带 quest diff" % sc, DIFF_QUEST in flags, str(flags))
            chk("%s delete 含提交任务" % sc,
                int(q) in dict(r.syncUpdateDiff.quest.delete),
                str(dict(r.syncUpdateDiff.quest.delete)))
            chk("%s update 含下一条" % sc,
                len(r.syncUpdateDiff.quest.update) > 0,
                str(list(r.syncUpdateDiff.quest.update.keys())))
        if hasattr(r, "rewards"):
            chk("%s rewards 非空" % sc, len(r.rewards) > 0,
                str(dict(r.rewards)))
        # 落盘
        state = StoryState(store).load()
        chk("%s 状态已落盘" % sc,
            bool(state["avg_played"]) or bool(state["quests_claimed"]))
        if sc == 30234:
            last = (store, ctx)

    # 幂等：用「刚提交过 30233」的那份账号状态再提交一次
    store, ctx = last
    before = len(StoryState(store).load()["quests_claimed"])
    cls = R.REG.msg_class(R.REG.fq_of(30233))
    m = cls()
    from google.protobuf import json_format
    json_format.ParseDict({"qusetId": q}, m)
    out = handle_quest_commit(ctx, 30233, m.SerializeToString())
    r = R.REG.msg_class(R.REG.fq_of(30234))()
    r.ParseFromString(out[0][1])
    chk("重复提交仍回合法应答", int(r.ret) == 0 and len(out) == 1)
    chk("重复提交不再发奖", not dict(r.rewards) if hasattr(r, "rewards") else True)
    chk("claimed 数不增长",
        len(StoryState(store).load()["quests_claimed"]) == before)

    # --------------------------------------- E4 四条支线剧情（同一 _settle_side）
    from google.protobuf import json_format as _jf
    side = RULES.side()
    chk("side.activity_levels 非空", bool(side.get("activity_levels")),
        str(list((side.get("activity_levels") or {}).keys())))
    chk("side.hero_tasks >= 400", len(side.get("hero_tasks") or {}) >= 400,
        str(len(side.get("hero_tasks") or {})))
    chk("支线可播窗口非空", len(RULES.side_playable()) > 0,
        str(len(RULES.side_playable())))

    act = int(list(side["activity_levels"])[0])
    hero, hidx = [int(x) for x in list(side["hero_tasks"])[0].split(":")]
    sid = next((a for a in RULES.side_playable() if RULES.avg_rewards(a)),
               RULES.side_playable()[0])
    side_cases = [
        (26418, 26419, handle_activity_interact_story_award,
         {"actLongId": act}, "activity_interact"),
        (29008, 29009, handle_fairy_story_rewards,
         {"uid": 1, "storyId": sid}, "fairy_story"),
        (30027, 30028, handle_hero_quest_finish,
         {"heroId": hero, "idx": hidx}, "hero_quest"),
        (37056, 37057, handle_warchess_avg_over,
         {"avgId": sid, "agvType": 1}, "warchess_avg"),
    ]
    for cs, sc, fn, body, kind in side_cases:
        store, ctx = make_ctx()
        m = R.REG.msg_class(R.REG.fq_of(cs))()
        _jf.ParseDict(body, m)
        out = fn(ctx, cs, m.SerializeToString())
        frame = next((f for f in (out or []) if f[0] == sc), None)
        chk("%s -> %s 有应答" % (cs, sc), frame is not None,
            "%d 帧" % len(out or []))
        if frame is None:
            continue
        r = R.REG.msg_class(R.REG.fq_of(sc))()
        r.ParseFromString(frame[1])
        chk("%s ret=0" % sc, int(r.ret) == 0)
        has_diff = hasattr(r, "syncUpdateDiff") and r.HasField("syncUpdateDiff")
        if sc == 26419:
            chk("26419 rewards 非空（驱动续播剧情）", len(r.rewards) > 0,
                str(dict(r.rewards)))
            chk("26419 StoryLevelAwardGot>0", int(r.StoryLevelAwardGot) > 0,
                str(r.StoryLevelAwardGot))
            chk("26419 带 resource diff",
                has_diff and DIFF_RESOURCE in r.syncUpdateDiff.flag)
            state = StoryState(store).load()
            chk("26419 播放链进入 unread（补剧情）",
                bool(state.get("unread")), str(state.get("unread")[:4]))
        elif sc in (29009, 30028):
            chk("%s 带 resource diff" % sc,
                has_diff and DIFF_RESOURCE in r.syncUpdateDiff.flag,
                str(list(r.syncUpdateDiff.flag.keys()) if has_diff else []))
            chk("%s 回包非 0B" % sc, len(frame[1]) > 0,
                "%dB" % len(frame[1]))
        elif sc == 37057:
            push = next((f for f in (out or []) if f[0] == 30012), None)
            chk("37057 额外推 30012（唯一奖励通道）", push is not None)
            if push:
                rd = R.REG.msg_class(R.REG.fq_of(30012))()
                rd.ParseFromString(push[1])
                chk("37057 的 30012 含资源更新",
                    len(rd.backpack.updates) > 0,
                    str(list(rd.backpack.updates.keys())))
        state = StoryState(store).load()
        chk("%s side_claimed 落盘" % sc,
            bool((state.get("side_claimed") or {}).get(kind)))

        # 幂等：重复点击仍回合法应答，且不再发奖
        out2 = fn(ctx, cs, m.SerializeToString())
        f2 = next((f for f in (out2 or []) if f[0] == sc), None)
        chk("%s 重复提交仍回合法应答" % sc, f2 is not None)
        r2 = R.REG.msg_class(R.REG.fq_of(sc))()
        if f2:
            r2.ParseFromString(f2[1])
            chk("%s 重复提交不再发奖" % sc,
                (not dict(r2.rewards) if hasattr(r2, "rewards") else True)
                and (DIFF_RESOURCE not in r2.syncUpdateDiff.flag
                     if hasattr(r2, "syncUpdateDiff") else True))
        chk("%s side 计数不增长" % sc,
            StoryState(store).side_count(kind) == 1)

    print("=== 结果: %s ===" % ("PASS" if ok else "FAIL"))
    return ok


if __name__ == "__main__":
    sys.exit(0 if selftest() else 1)
