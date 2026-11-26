#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""周期任务 provider 样板：把本服**真实写点**接到 7 条待接任务。

## 为什么是样板而不是直接开门控

`quest_progress` 的契约是「注册 provider 绝不开门控」。本模块只做三件事：

1. 在 7 条 `PENDING_CYCLE_TASKS` 上注册 provider；
2. 在真实写点把本服观察到的事件交给 `advance_cycle`；
3. 事件指纹、周期、cap、幂等全部沿用 `quest_progress` 框架。

玩家侧门控（`CYCLE_TASKS`）**不打开**。2026-11-23 真机回归已通过
（10 条 `cycle_task` 账本实证，见 `回归说明`），
但结论是「扇出链路可用 ≠ 门控可开」：15006/15010 的 aim=1 可达，而 4 条 205
任务的 aim=150/1000/2000/3000 用的是本地 `stm_cost=5` 量纲——密钥上限仅 250、
每周恢复上限约 2016，15020 的 3000 物理不可达。开门控会把这些周任务变成永久
卡死，比 fail-open 更糟，故维持 `blocks()` fail-open，进度照常写入 `progress.json`。

## 6 条真值源（都不是官服数值，显式标注本地替代）

| qid | 条件 | 真值写点 | 事件 delta |
|---|---|---|---|
| 15002 | 205 / 日 / 150 | `live_state.spend_stm()` 的 `stm` 账本行 | 实际扣掉的密钥数（本地 `stm_cost`，非官服配置） |
| 15012 | 205 / 周 / 1000 | 同上 | 同上 |
| 15019 | 205 / 周 / 2000 | 同上 | 同上 |
| 15020 | 205 / 周 / 3000 | 同上 | 同上 |
| 15006 | 106 / 日 / 1 | `feature_hero_growth._go_level()`（30025 消耗 909/910/911 跃升经验卡且等级真的提高） | 每次成功升级 1 |
| 15010 | 408 / 日 / 1 | `feature_backpack` 30013/30015/30019 真正扣道具并开出 1007 | 实际入包 1007 数 |
| 15026 | 1760 / 周 / 10 | `activity_answer._answer_choice`（35230 答对且首次记录） | 每次答对 1，按题目指纹幂等 |

15026 是「答对 10 道知识问答」周任务，真值就是答题域 `activity_answer.json` 的
本期答对数（aim=10 完全可达）。写点按 `(order, qid)` 指纹幂等，同一题重发不
重复计；周期用答题期 `start_time` 锚定的 ISO 周，避免一期跨周边界被切裂。
门控仍关闭：`activity_answer` 的 35232 领奖已走自己的按 order 幂等真值，
15026 只做进度展示/账本扇出，开门控会在答题页真机未验时反向卡玩家。

不得把 `stm_value()` 的绝对余额、`hero_levels.json` 的等级快照、
`FakeRecharge` 注入的 1007、配置文案或官服历史值当 delta。
"""
import os as _os
import sys as _sys
import threading
import time

_HERE = _os.path.dirname(_os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)

import quest_progress as QP  # noqa: E402
from progress_store import ProgressStore  # noqa: E402

KEY_SPEND_QIDS = (15002, 15012, 15019, 15020)
HERO_LEVEL_QIDS = (15006,)
KEY_RECOVER_QIDS = (15010,)
ANSWER_QIDS = (15026,)
# 工厂订单写事件（2026-11-25 FAKE-01 解除后已可接真值）：
#   15008 日常「完成 1 个工厂订单」aim=1；15018 周常「完成 5 个工厂订单」aim=5。
#   条件码 503，官服 30119 seq169 实证收取 4 单后 15018 schedule=5（本周第 5 次）。
#   delta = 本次收取的**订单个数**（与产出 num 无关——文案数的是"订单"）。
FACTORY_COLLECT_QIDS = (15008, 15018)
ALL_QIDS = (KEY_SPEND_QIDS + HERO_LEVEL_QIDS + KEY_RECOVER_QIDS
            + ANSWER_QIDS + FACTORY_COLLECT_QIDS)

_LOCAL = threading.local()

SRC_KEY_SPEND = "cycle:key_spend:local_stm"
SRC_HERO_LEVEL = "cycle:hero_level:30025"
SRC_KEY_RECOVER = "cycle:key_recover:backpack_1007"
SRC_ANSWER_CORRECT = "cycle:answer_correct:35230"
SRC_FACTORY_COLLECT = "cycle:factory_collect:30114_30118"


def _event_key(label, *parts):
    return "%s:%d:%s" % (label, time.time_ns(),
                         ":".join(str(p) for p in parts if p is not None))


def _provider(*, qid, period, at, store):
    """只消费**本次写点**放入线程局部的观察值；没有观察值就返回 None。

    这样即使有人手工对 pending qid 调 `advance_cycle`，也不会凭空造进度。
    """
    obs = getattr(_LOCAL, "pending", None)
    if not obs or int(qid) not in obs["qids"]:
        return None
    try:
        delta = int(obs["delta"])
    except (TypeError, ValueError):
        return None
    if delta <= 0:
        return None
    # idem 必须带 qid：ProgressStore 的 idem 桶是全局的，4 条 205 任务共用
    # 一次扣密钥事件时，若共用同一个 idem，后 3 条会被误判为 replay。
    return {
        "delta": delta,
        "source": str(obs["source"]),
        "idem": "%s:qid=%d" % (obs["event_key"], int(qid)),
    }


def register_all():
    """注册 6 条 provider；已转正式 `CYCLE_TASKS` 的 qid 自动跳过。

    重复调用安全（用函数身份判重），避免多个入口导入时互相覆盖。
    """
    for q in ALL_QIDS:
        if q not in QP.PENDING_CYCLE_TASKS:
            continue
        if QP.CYCLE_TRUTH_PROVIDERS.get(q) is not _provider:
            QP.register_cycle_truth(q, _provider)
    return sorted(ALL_QIDS)


def unregister_all():
    """只撤销本模块登记的 provider，供自检隔离使用。"""
    for q in ALL_QIDS:
        if QP.CYCLE_TRUTH_PROVIDERS.get(q) is _provider:
            QP.register_cycle_truth(q, None)
    return sorted(ALL_QIDS)


def status():
    st = QP.cycle_interface_status()
    return {
        "已接": st["已接"],
        "provider 样板": [q for q in ALL_QIDS
                      if q in st["待接已注册"]],
        "待接空槽": st["待接空槽"],
    }


def emit(store, qids, delta, source, event_key, at=None):
    """在真实事件写点同步扇出；拿不到 store 时静默 fail-open。

    `store` 必须带 `advance()`（通常是 `ProgressStore`）。每次 emit 只服务
    本次写点：finally 清掉线程局部观察值，防止后续手工调用误吃到旧事件。
    """
    if store is None or not qids:
        return {}
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        return {}
    if delta <= 0:
        return {}
    keys = tuple(int(q) for q in qids)
    old = getattr(_LOCAL, "pending", None)
    _LOCAL.pending = {
        "qids": keys,
        "delta": delta,
        "source": str(source),
        "event_key": str(event_key),
    }
    try:
        return {q: QP.advance_cycle(store, q, at=at) for q in keys}
    finally:
        _LOCAL.pending = old


# ---------------------------------------------------------------- 写点适配器
def on_key_spent(write_dir, spent, *, before=None, after=None,
                 reason=None, event_key=None, at=None):
    """`live_state.spend_stm()` 扣密钥后调用；spent 是**实际扣掉**的数。"""
    try:
        spent = int(spent)
    except (TypeError, ValueError):
        return {}
    if spent <= 0 or not write_dir:
        return {}
    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] cycle_truth.on_key_spent 无法取进度存储: %s" % e)
        return {}
    return emit(store, KEY_SPEND_QIDS, spent, SRC_KEY_SPEND,
                event_key or _event_key("stm_spend", before, after, reason), at=at)


def on_hero_level_up_ctx(ctx, hero_id, item_id, before, after, **kw):
    """从 handler context 取 ProgressStore 的便捷入口。"""
    return on_hero_level_up(QP.store_for(ctx), hero_id, item_id,
                            before, after, **kw)


def on_hero_level_up(store, hero_id, item_id, before, after, *, event_key=None,
                     at=None):
    """30025 经验卡升级成功后调用；跳级也只记 1 次「升级」。"""
    try:
        before, after = int(before), int(after)
    except (TypeError, ValueError):
        return {}
    if after <= before:
        return {}
    return emit(store, HERO_LEVEL_QIDS, 1, SRC_HERO_LEVEL,
                event_key or _event_key("hero_level", hero_id, item_id,
                                        before, after), at=at)


def on_key_recovered_ctx(ctx, gains, item_id=None, **kw):
    """从 handler context 取 ProgressStore 的便捷入口。"""
    return on_key_recovered(QP.store_for(ctx), gains, item_id, **kw)


def on_key_recovered(store, gains, item_id=None, *, event_key=None, at=None):
    """背包/自选/批量使用道具后调用；gains 里必须真的含 1007。"""
    try:
        amount = int(dict(gains or {}).get(1007, 0))
    except (TypeError, ValueError):
        return {}
    if amount <= 0:
        return {}
    return emit(store, KEY_RECOVER_QIDS, amount, SRC_KEY_RECOVER,
                event_key or _event_key("key_recover", item_id, amount), at=at)


def on_answer_correct(store, order, qid, *, event_key=None, at=None):
    """35230 答对且首次记录后调用；每答对一题扇出 1。

    调用方（activity_answer）保证只在 `choice==RIGHT_CHOICE` 且该题首次落盘
    时调用，所以这里 delta 恒为 1；`event_key` 用 `(order, qid)` 题目指纹，
    同题重发即使再次走到本函数也不会重复累计。`at` 传答题期 start_time，
    把整期锚在同一个 ISO 周，避免跨周边界把一期答对数切成两半。
    """
    try:
        order = int(order)
        qid = int(qid)
    except (TypeError, ValueError):
        return {}
    if order <= 0 or qid <= 0:
        return {}
    return emit(store, ANSWER_QIDS, 1, SRC_ANSWER_CORRECT,
                event_key or "answer_correct:%d:%d" % (order, qid), at=at)


def on_factory_collect_ctx(ctx, order_keys, *, event_key=None, at=None):
    """从 handler context 取 ProgressStore 的工厂收取扇出便捷入口。

    `order_keys` 是本次收取的订单实例 key 列表（mixId 字符串）；每个已交付订单
    算 1 次「完成工厂订单」，与产出 num 无关（官服文案 15008/15018 数的是订单）。
    由调用方保证只在**真实发货并清掉 process** 后调用，重复收取不会二次进入。
    """
    return on_factory_collect(QP.store_for(ctx), order_keys,
                              event_key=event_key, at=at)


def on_factory_collect(store, order_keys, *, event_key=None, at=None):
    keys = [str(k) for k in (order_keys or []) if str(k)]
    if not keys:
        return {}
    # event_key 按本次订单 key 集合排序拼接：同一次收取重放不重复计；
    # 两次不同订单集合即使时间相同也不会被误判为 replay。
    sig = ",".join(sorted(keys))
    return emit(store, FACTORY_COLLECT_QIDS, len(keys), SRC_FACTORY_COLLECT,
                event_key or "factory_collect:%s" % sig, at=at)


register_all()

if __name__ == "__main__":
    import json
    print(json.dumps(status(), ensure_ascii=False, indent=1))
