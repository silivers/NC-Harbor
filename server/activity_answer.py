#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""限时周问答（EventWeeklyQA）账号级进度域：35230 记分 / 35232 真发货。

============================================================ 为什么单独做
`nc_dispatch.GAP_ACK_CS` 原有 35230（纯回显、零状态写入）：玩家答题提交后服务端
什么都不记，重登即丢；35232 则挂在 `activity_claim.PENDING_CLAIMS`，被标注
「答题正确数无产出源」，按无真值处理（不发奖）。本模块把这块真值补上：

  * 期次由**服务端时间 + 配表**算出（不读 33742 基线里的陈旧 order=144）；
  * 原始选择按 (order, qid) 落盘，同题重发不重复计分；
  * 领奖真值 = 本域落盘的 correct 数（经 activity_claim provider 契约暴露）；
  * 领奖走 `live.add_items` → 账本 + 30012 diff，按 (order, needScore) 幂等。

============================================================ 33742 的边界（2026-11-24 纠错，务必先读）
【旧结论已作废】此前无条件**剥离** activityAnswer，理由是"客户端读本地配表
end_time、服务端改不动，下发任何 order 都会崩"。逐行复核解包 Lua 后确认这是
**误判**：崩溃与否取决于下发 order 对应的本地配表 end_time，换未过期 order 就
不进崩溃分支。

  EventWeeklyQAData:InitEventWeeklyQADataByMsg(msg)
    `order = msg.order`
    `_problemCfg = ConfigData.activity_answer_problem[actId][order]`
    `self.endTm = _problemCfg.end_time`      ← 取客户端本地配表（服务端字段确实改不动）
  EventWeeklyQAController:InitWeeklyQA(msg)
    `if data:HasQADataExpiredTm() then AddActivityDataUpdateTimeListen(..., endTm+1, ...)`
  ActivityFrameController.lua:787
    `if time <= PlayerDataCenter.timestamp then error(" time is error , frameId is:27006")`
    error() 未包 pcall → 33742 后续字段全不处理（真机崩溃，见 nc_time_patch 注释）。

基线冻结帧的 activityAnswer = order 144（end 2023-04-03，end+1 <= now）⇒ 崩，
这是当初剥离的根因。但解包配表实有 order 151（end 1795985999 / 2026-11-30，
真机客户端自带，且 activity_answer_main[6]/reward[6]/10 道 library 题目齐全），
其 end+1 > now ⇒ 判定为假 ⇒ 不崩。

【现行行为】`nc_time_patch._build_activity_answer` 调本模块 `current_period()`
动态选出当前有效期次，`_patch_activity_concrete` 据此**重建最小 activityAnswer**
（只填 actId/order，choice/rewardGot/opProblemId 清空）注入 33742/33745，
答题页因此可显示；无可用期次时降级为剥离（旧安全行为）。选期是动态的，order
151 到期后自动切下一期，不存在过期死结。
本模块仍不回显进度：答题真值落 write/activity_answer.json，提交走 35230、
领奖走 35232，与 33742 的 choice 字段无关。
【真机边界】order 151 是否在任何真机客户端配表版本都存在，需真机冷启验收
LUA Error=0 才能最终确认；离线自检只验证「选期正确 + end+1>now 不进崩溃分支」。

============================================================ 回包
35230/35232 都走 `feature_restore.build_write_ack`（ret 与 diff 成对）。35231 的
官服真帧（official_20261115_0952_gap_truth.json）带 quest.update，本模块**不回放
字节、不伪造 quest 字段**；纯 ret=0 ack 的 0B 包在官服采样里也出现过，且客户端
`SC_Activity_Answer_Choice` 对 nil syncUpdateDiff 有保护（NetworkDiffDeliver:668）。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402
import time  # noqa: E402

import config_tables as _cfg_tables  # noqa: E402
import state_store  # noqa: E402
from state_store import StateResult  # noqa: E402
from feature_restore import Feature, REGISTRY, decode_req, build_write_ack  # noqa: E402
from nc_registry import REG  # noqa: E402
import activity_claim  # noqa: E402

DOMAIN = "activity_answer"
STATE_FILE = DOMAIN
SCHEMA = 1

CS_CHOICE = 35230
SC_CHOICE = 35231
CS_REWARD = 35232
SC_REWARD = 35233

# 客户端 EventWeeklyQAQuestionData:ctor 把 answer_1right 作为 options[1] 且
# isRight=true（见 analysis/luascripts_dec/Game.EventWeeklyQA.Data.
# EventWeeklyQAQuestionData.lua:26）；choice 传的是 logicIndex，故正确选项恒为 1。
RIGHT_CHOICE = 1

__all__ = ["DOMAIN", "STATE_FILE", "AnswerStore", "AnswerResult",
           "current_period", "current_order", "reward_tiers",
           "register_all", "handle", "CS_CHOICE", "CS_REWARD"]


def _now():
    return int(time.time())


# ---------------------------------------------------------------- 配置读取
def _cfg(name):
    """配表读取（缺表/损坏返回 None，不抛给业务）。"""
    try:
        return _cfg_tables.get(name)
    except Exception as e:
        print("[!] activity_answer 配表读取失败 %s: %s" % (name, e))
        return None


def _rows(value):
    """把 [[rows]] / [rows] / dict 统一成行列表（不编造行）。"""
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list):
        return []
    out = []
    for x in value:
        if isinstance(x, list):
            out.extend(y for y in x if isinstance(y, dict))
        elif isinstance(x, dict):
            out.append(x)
    return out


def current_period(at=None):
    """按时间戳从配表选当前期；返回 ``{"act_id", "order", "row"}`` 或 None。

    order 在每个活动内独立编号（如活动 6 的 order 1..166），所以**必须带上
    act_id** 才能反查客户端的 ``activity_answer_problem[actId][order]``。
    多期同时命中（配置异常重叠）时取 start_time 最大的一期，避免选到旧期。
    """
    when = _now() if at is None else int(at)
    problems = _cfg("activity_answer_problem")
    if not isinstance(problems, list):
        return None
    best = None
    for idx, group in enumerate(problems, 1):
        for row in _rows(group):
            try:
                start = int(row.get("start_time", 0))
                end = int(row.get("end_time", 0))
                order = int(row.get("order", 0))
            except (TypeError, ValueError):
                continue
            if start <= 0 or order <= 0 or start > when:
                continue
            # end_time == -1 是「长期有效」的官方写法（配置最后一期）。
            if end != -1 and when >= end:
                continue
            if best is None or start > best[0]:
                best = (start, idx, order, row)
    if best is None:
        return None
    return {"act_id": best[1], "order": best[2], "row": best[3]}


def current_order(at=None):
    """当前期 order（int）或 None；只按配表时间算，不读存档基线。"""
    p = current_period(at)
    return p["order"] if p else None


def problems_of(act_id, order):
    """当前期的 problem_group（题目 id 列表），取不到返回空列表。"""
    p = current_period()
    if p is None or p["act_id"] != int(act_id) or p["order"] != int(order):
        return []
    return [int(x) for x in (p["row"].get("problem_group") or [])
            if str(x).lstrip("-").isdigit()]


def _items_of(row):
    """奖励行 -> ``[(itemId, num), ...]``。

    activity_answer_reward 同时写了 rewardIds/rewardNums 与 score_reward 字符串，
    两者冲突时以 score_reward 为准（如活动 6 的 10 档：ids=[6003,5007] 但
    nums 缺省，score_reward 才是 6003=1|5007=5）。没有可用奖励就返回空，
    不补默认值、不编造道具。
    """
    if not isinstance(row, dict):
        return []
    out = []
    txt = row.get("score_reward")
    if isinstance(txt, str) and "=" in txt:
        for part in txt.split("|"):
            if "=" not in part:
                continue
            a, _, b = part.partition("=")
            try:
                iid, num = int(a.strip()), int(b.strip())
            except ValueError:
                continue
            if iid > 0 and num > 0:
                out.append((iid, num))
        if out:
            return out
    ids = row.get("rewardIds") or []
    nums = row.get("rewardNums") or []
    if isinstance(ids, list) and ids:
        for i, iid in enumerate(ids):
            num = nums[i] if isinstance(nums, list) and i < len(nums) else 1
            try:
                iid, num = int(iid), int(num)
            except (TypeError, ValueError):
                continue
            if iid > 0 and num > 0:
                out.append((iid, num))
    return out


def reward_tiers(act_id):
    """``{needScore: [(itemId, num), ...]}``，取自 activity_answer_reward。"""
    table = _cfg("activity_answer_reward")
    if not isinstance(table, list):
        return {}
    # 配表顶层 id 常年是 1（见 config_tables 快照），活动身份其实在**数组下标**
    # 或嵌套档位的 id 上：activity_answer_reward[5] 的各档都是 id=6。
    row = None
    for idx, r in enumerate(table, 1):
        if not isinstance(r, dict):
            continue
        nested_ids = {int(v.get("id", 0)) for v in r.values()
                      if isinstance(v, dict) and str(v.get("id", "")).isdigit()}
        if idx == int(act_id) or int(act_id) in nested_ids:
            row = r
            break
    if row is None:
        return {}
    out = {}
    for key, tier in row.items():
        if not str(key).isdigit() or not isinstance(tier, dict):
            continue
        items = _items_of(tier)
        if items:
            out[int(key)] = items
    return out


# ---------------------------------------------------------------- 状态
class AnswerResult(StateResult):
    """答题状态变更结果；域特有字段走 StateResult.extra，账本/幂等桶共用形状。"""

    FIELDS = StateResult.FIELDS + ("order", "qid", "choice", "need_score")

    def __init__(self, key, order=0, qid=0, choice=0, need_score=0, **kw):
        super().__init__(key, **kw)
        self.order = int(order)
        self.qid = int(qid)
        self.choice = int(choice)
        self.need_score = int(need_score)

    def to_dict(self):
        out = super().to_dict()
        out.update({"order": self.order, "qid": self.qid,
                    "choice": self.choice, "need_score": self.need_score})
        return out


class AnswerStore(state_store.StateStore):
    """账号级答题真相源：``write/activity_answer.json``。

    ``claimed`` 保留布尔语义（该期是否领过奖），``claimed_scores`` 记录每档
    needScore 的领取时间 —— 配置里每期有 3/6/10 三档，单布尔无法表达「6 档
    已领但 10 档还能领」，所以用两个字段并存：幂等按档、布尔按期。
    """

    DOMAIN = DOMAIN

    @staticmethod
    def _blank():
        return {"version": SCHEMA, "periods": {}, "idem": {}}

    def _normalize(self, raw):
        out = self._blank()
        if not isinstance(raw, dict):
            return out
        out["version"] = raw.get("version", SCHEMA)
        periods = raw.get("periods")
        if isinstance(periods, dict):
            for k, v in periods.items():
                if not isinstance(v, dict):
                    continue
                answered = v.get("answered")
                scores = v.get("claimed_scores")
                out["periods"][str(k)] = {
                    "answered": ({str(q): int(c) for q, c in answered.items()
                                  if str(q).lstrip("-").isdigit()
                                  and str(c).lstrip("-").isdigit()}
                                 if isinstance(answered, dict) else {}),
                    "correct": int(v.get("correct", 0) or 0),
                    "claimed": bool(v.get("claimed", False)),
                    "claimed_scores": ({str(s): ts for s, ts in scores.items()
                                        if str(s).lstrip("-").isdigit()}
                                       if isinstance(scores, dict) else {}),
                    "updated": int(v.get("updated", 0) or 0),
                }
        idem = raw.get("idem")
        out["idem"] = {str(k): v for k, v in idem.items()} if isinstance(idem, dict) else {}
        return out

    def _restore_result(self, op, payload):
        p = dict(payload or {})
        p["replay"] = True
        p["changed"] = False
        return AnswerResult(**{k: v for k, v in p.items()
                               if k in AnswerResult.FIELDS or k in
                               StateResult.FIELDS})

    def _ledger_fields(self, op, result):
        return {"order": result.order, "qid": result.qid,
                "need_score": result.need_score}

    @staticmethod
    def _period(doc, order):
        p = doc["periods"].setdefault(str(int(order)), {
            "answered": {}, "correct": 0, "claimed": False,
            "claimed_scores": {}, "updated": 0})
        return p

    @staticmethod
    def _recount(period):
        period["correct"] = sum(1 for c in period["answered"].values()
                                if int(c) == RIGHT_CHOICE)

    # ------------------------------------------------------------ 读
    def current_order(self, at=None):
        """当前期 order（配置决定，不读存档）；提供实例方法便于调用方注入。"""
        return current_order(at)

    def state_of_order(self, order):
        """某期状态的只读副本；不存在的期返回空结构（不写盘）。"""
        d = self._load()
        p = d["periods"].get(str(int(order)))
        if not isinstance(p, dict):
            return {"answered": {}, "correct": 0, "claimed": False,
                    "claimed_scores": {}, "updated": 0}
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in p.items()}

    # ------------------------------------------------------------ 写
    def record_answer(self, order, qid, choice, *, reason, source, idem_key):
        """落盘原始 choice；同 (order, qid) 只认第一次，重发不重复计分。"""
        self._require_idem(idem_key)
        order, qid, choice = int(order), int(qid), int(choice)

        def _mutate(doc):
            p = self._period(doc, order)
            at = _now()
            old = p["answered"].get(str(qid))
            changed = old is None
            if changed:
                p["answered"][str(qid)] = choice
                self._recount(p)
                p["updated"] = at
            return AnswerResult("answer:%s:%s" % (order, qid), order=order,
                                qid=qid, choice=choice, value=choice,
                                changed=changed, at=at, reason=reason,
                                source=source, idem_key=idem_key)

        return self._commit("answer", idem_key, _mutate)

    def mark_claimed(self, order, need_score, *, reason, source, idem_key):
        """登记 (order, needScore) 已领；重复调用不再发货。"""
        self._require_idem(idem_key)
        order, need_score = int(order), int(need_score)

        def _mutate(doc):
            p = self._period(doc, order)
            at = _now()
            scores = p.setdefault("claimed_scores", {})
            changed = str(need_score) not in scores
            if changed:
                scores[str(need_score)] = at
                p["claimed"] = True
                p["updated"] = at
            return AnswerResult("claim:%s:%s" % (order, need_score),
                                order=order, need_score=need_score,
                                changed=changed, at=at, reason=reason,
                                source=source, idem_key=idem_key)

        return self._commit("claim", idem_key, _mutate)


def path(write_dir):
    return _os.path.join(write_dir, STATE_FILE + ".json")


def ledger_path(write_dir):
    return _os.path.join(write_dir, "ledger.jsonl")


# ---------------------------------------------------------------- 接线辅助
def _store_of(ctx):
    """从 ctx.store / ctx.live.dir 取账号级 store（不写默认账号）。"""
    st = getattr(ctx, "store", None)
    if st is not None:
        if isinstance(st, AnswerStore):
            return st
        d = getattr(st, "dir", None) or getattr(st, "write_dir", None)
        return AnswerStore(d) if d else None
    live = getattr(ctx, "live", None)
    d = getattr(live, "dir", None)
    return AnswerStore(d) if d else None


def _progress_provider(ctx, cs, act_id):
    """activity_claim 的真值源：本期答对题数（拿不到真值返回 None）。"""
    period = current_period()
    if period is None or int(act_id) != period["act_id"]:
        return None
    store = _store_of(ctx)
    if store is None:
        return None
    try:
        return int(store.state_of_order(period["order"]).get("correct", 0) or 0)
    except Exception as e:
        print("[!] activity_answer provider 读点失败: %s" % e)
        return None


# 注册到活动领奖引擎的 provider 契约（35232 已移入 CLAIMS）。
activity_claim.register_progress_provider(CS_REWARD, _progress_provider)


def _ack(ctx, sc, ret=activity_claim.ERR_OK, rewards=None, diff=None):
    return build_write_ack(ctx, sc, ret=ret, rewards=rewards, diff=diff)


# ---------------------------------------------------------------- Handlers
def _answer_choice(ctx, cs_cmd, payload):
    """35230 CS_Activity_Answer_Choice{actId,questionId,choice} -> 35231。

    期次按服务端时间从配表算；questionId 必须属于当前期 problem_group，否则
    只回合法确认、不落盘（不替客户端猜测题目归属）。
    """
    req = decode_req(cs_cmd, payload)
    sc = REG.pair_sc(cs_cmd) or SC_CHOICE
    if req is None:
        return _ack(ctx, sc)
    qid = int(getattr(req, "questionId", 0) or 0)
    choice = int(getattr(req, "choice", 0) or 0)
    period = current_period()
    if period is None or qid <= 0 or choice <= 0 or qid not in problems_of(
            period["act_id"], period["order"]):
        return _ack(ctx, sc)
    store = _store_of(ctx)
    if store is None:
        return _ack(ctx, sc)
    try:
        r = store.record_answer(
            period["order"], qid, choice,
            reason="activity_answer_choice", source="cs:35230",
            idem_key="answer:%s:%s" % (period["order"], qid))
        if getattr(r, "replay", False):
            ctx.log("[限时周问答] order=%s qid=%s 重复提交，本次零计分"
                    % (period["order"], qid))
        elif choice == RIGHT_CHOICE and getattr(r, "changed", False):
            # 答对且该题首次落盘：扇出到 15026「答对 10 道知识问答」周任务。
            # 门控维持关闭（见 cycle_truth 模块文档），这里只写进度/账本，
            # 不在答题页真机未验前反向卡玩家领奖。无 store 时静默 fail-open。
            try:
                import cycle_truth
                from progress_store import ProgressStore
                write_dir = getattr(_store_of(ctx), "write_dir", None)
                if write_dir:
                    cycle_truth.on_answer_correct(
                        ProgressStore(write_dir), period["order"], qid,
                        at=period["row"].get("start_time"))
            except Exception as e:
                print("[!] 15026 周期扇出失败 qid=%s: %s" % (qid, e))
    except Exception as e:
        print("[LEDGER-ALERT] activity_answer 答题落盘失败 qid=%s: %s" % (qid, e))
    return _ack(ctx, sc)


def _answer_reward(ctx, cs_cmd, payload):
    """35232 CS_Activity_Answer_Reward{actId,needScore} -> 35233（真发货）。

    真值链：本域 correct（provider）→ 校验 needScore 档位 → (order, need)
    幂等落盘 → live.add_items → 账本 + resource diff → ret/rewards/diff 成对回包。
    """
    req = decode_req(cs_cmd, payload)
    sc = REG.pair_sc(cs_cmd) or SC_REWARD
    if req is None:
        return _ack(ctx, sc)
    act_id = int(getattr(req, "actId", 0) or 0)
    need = int(getattr(req, "needScore", 0) or 0)
    if act_id <= 0 or need <= 0:
        return _ack(ctx, sc, activity_claim.ERR_INVALID_ID)
    period = current_period()
    if period is None or act_id != period["act_id"]:
        return _ack(ctx, sc)
    tiers = reward_tiers(act_id)
    if need not in tiers:
        return _ack(ctx, sc, activity_claim.ERR_NO_ACT_CFG)
    prog = activity_claim._progress_of(ctx, act_id, cs=cs_cmd)
    if prog is None or int(prog) < need:
        ctx.log("[限时周问答] order=%s need=%s 真值不足(%s)，拒绝发奖"
                % (period["order"], need, prog))
        return _ack(ctx, sc)
    items = tiers[need]
    if not items or getattr(ctx, "live", None) is None:
        return _ack(ctx, sc)
    store = _store_of(ctx)
    if store is None:
        return _ack(ctx, sc)
    try:
        r = store.mark_claimed(
            period["order"], need, reason="activity_answer_reward",
            source="cs:35232",
            idem_key="claim:answer:%s:%s" % (period["order"], need))
        if getattr(r, "replay", False) or not getattr(r, "changed", False):
            ctx.log("[限时周问答] order=%s need=%s 已领，本次零发放"
                    % (period["order"], need))
            return _ack(ctx, sc)
    except Exception as e:
        print("[LEDGER-ALERT] activity_answer 领奖落盘失败 need=%s: %s" % (need, e))
        return _ack(ctx, sc)
    rewards, diff = activity_claim._grant(ctx, items)
    if not rewards:
        return _ack(ctx, sc)
    ctx.log("[限时周问答] order=%s need=%s 真发货 %s"
            % (period["order"], need, rewards))
    return _ack(ctx, sc, rewards=rewards, diff=diff)


def handle(ctx, cs_cmd, payload):
    cs = int(cs_cmd)
    if cs == CS_CHOICE:
        return _answer_choice(ctx, cs, payload)
    if cs == CS_REWARD:
        return _answer_reward(ctx, cs, payload)
    return None


def register_all(verbose=False):
    """登记两条写类 Feature；必须在 activity_handler 通用 ack 之前。"""
    n = 0
    for cs, name, shape in (
            (CS_CHOICE, "activity_answer_choice", "config:activity_answer_problem"),
            (CS_REWARD, "activity_answer_reward", "config:activity_answer_reward")):
        if REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(name, [cs], DOMAIN, "P1", handle, shape_from=shape))
        n += 1
    if verbose:
        print("[*] 限时周问答已登记 %d 条 CS" % n)
    return n


def selftest_contract():
    """结构自检（不依赖运行时）：公开 API + 文件路径函数化。"""
    assert callable(current_order) and callable(current_period)
    assert callable(reward_tiers)
    st = AnswerStore.__new__(AnswerStore)
    assert callable(st.record_answer) and callable(st.mark_claimed)
    assert path("x").endswith("activity_answer.json")
    assert ledger_path("x").endswith("ledger.jsonl")
    return True


if __name__ == "__main__":
    print(json.dumps({"order": current_order(), "contract": selftest_contract()},
                     ensure_ascii=False))
