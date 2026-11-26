#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主线完成真值收敛到 ProgressStore（truth-ownership-migration 第二刀）。

## 为什么需要它

「某个主线任务是否完成」长期有两份真相：

* ``write/story_state.json`` 的 ``completed_tasks`` —— 由 30233 提交写入，
  ``unlock_inject._apply_story_state`` 读它回灌 10005 ``quest.mainLineQuest``；
* ``write/progress.json`` 的 ``counters['quest.task:<qid>']`` —— 由 30323/33103
  结算扇出（配置派生 ``main_tasks_for_stage``）写入，``quest_progress.blocks()``
  读它做门控。

结果：同一 qid 在两份 json 里各算一份，10005 显示与门控判定可能对不上——
这就是「真值所有权未迁移」的第二处确凿双写（第一处是关卡通关，已由
``progress_stage`` 收敛）。

## 三段式（strangler，与第一刀同构）

1. **写点唯一**：``record_done()`` 是主线完成事实的唯一写入口，只写
   ``progress.json.counters['quest.task:<qid>']``。``StoryState.mark_quests_claimed``
   在写 ``completed_tasks`` 后调它，兼容窗口内旧字段仍写（老存档不丢显示），
   但在线读点一律以 progress 为准。
2. **存量 seed**：``seed_from_story()`` 仅在登录读一次旧 ``completed_tasks``，
   幂等搬进 progress（idem=``migrate:task:<qid>``），保留原时间戳；在线提交
   绝不读旧源。
3. **读点迁移**：``merged_completed()`` 返回 ``progress ∪ story_state`` 并集，
   progress 优先。``unlock_inject._apply_story_state`` 用它替代直接读
   ``completed_tasks`` —— 老玩家不丢显示，新提交以 progress 为真。

## 硬边界

* 不碰余额、不写 resource.json；只写 progress.json + ledger domain=progress。
* 不造真值：只登记客户端确已上报的 30233 提交事件；没有 story_rules 主线条目
  的 qid 由调用方白名单过滤，本模块不自行编造任务完成。
* 值语义沿用 ``quest.task:<qid>`` 的「计数」口径（主线 aim 实测全为 1），
  ``record_done`` 检测到已有值即幂等跳过，避免通关扇出与提交各 +1 变成 2。
* 本模块不改 replay_registry；progress 已于 2026-11-22 22:04 拿到官服真帧后转
  ``REPLAY``（``progress_replay.patch``），回灌只读并集，不回写本模块写点。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os  # noqa: E402
import sys as _sys  # noqa: E402
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import time  # noqa: E402

from progress_store import ProgressStore  # noqa: E402

__all__ = ["KEY_FMT", "KEY_PREFIX", "task_key", "record_done",
           "seed_from_story", "done_map", "merged_completed"]

KEY_FMT = "quest.task:%d"
KEY_PREFIX = "quest.task:"


def task_key(qid):
    """主线任务完成 key；qid 归一成 int，避免 "1032" 与 1032 两份域。"""
    return KEY_FMT % int(qid or 0)


def record_done(write_dir, qid, *, source, idem_key=None):
    """主线完成事实的唯一写入口：写 progress.quest.task，已有值则幂等跳过。

    :return: ``ProgressResult``（首次）/ ``None``（无 qid / 无 write_dir / 已完成）。
    """
    q = int(qid or 0)
    if q <= 0 or not write_dir:
        return None
    store = ProgressStore(write_dir)
    key = task_key(q)
    # 通关扇出已经记过这一条 → 提交只是发奖动作，不再 +1（值保持 aim=1）。
    if store.get(key, 0):
        return None
    return store.advance(
        key, 1, reason="mainline", source=str(source),
        idem_key=idem_key or "mainline:%d" % q)


def seed_from_story(write_dir, completed_tasks, *, story_rules_quests=None):
    """登录时一次性搬旧 ``completed_tasks`` 到 progress（只读旧源）。

    ``story_rules_quests`` 传入 story_rules.json 的主线白名单（约 186 条），
    只 seed 白名单内的 qid —— 与 ``sanitize_story_state`` 的口径一致，
    绝不把历史脏 qid 灌进 progress。

    :return: ``[(qid, ProgressResult)]``，只含本次真实迁移的条目。
    """
    out = []
    if not write_dir or not completed_tasks:
        return out
    store = ProgressStore(write_dir)
    allowed = None
    if story_rules_quests is not None:
        allowed = {str(q) for q in story_rules_quests}
    for qid, ts in (completed_tasks or {}).items():
        try:
            q = int(qid)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        if allowed is not None and str(q) not in allowed:
            continue
        key = task_key(q)
        if store.get(key, 0):
            continue  # 通关扇出/在线提交已记过，seed 不覆盖
        res = store.advance(
            key, 1, reason="mainline_migrate", source="migrate:story",
            idem_key="migrate:task:%d" % q)
        if res and not res.replay:
            # passAt 语义复用：把旧完成时间补进 counter 节点，回灌不回退到迁移时刻。
            old_ts = 0
            try:
                old_ts = int(ts or 0)
            except (TypeError, ValueError):
                old_ts = 0
            if old_ts > 0:
                try:
                    store.annotate(key, {"doneAt": old_ts}, source="migrate:story")
                except Exception as e:
                    print("[!] progress_mainline seed doneAt 补写失败: %s" % e)
        out.append((q, res))
    return out


def done_map(write_dir):
    """读 progress 里所有已完成主线：``{qid(int): counter节点}``。"""
    out = {}
    if not write_dir:
        return out
    try:
        counters = ProgressStore(write_dir).counters()
    except Exception:
        return out
    for k, node in counters.items():
        if not str(k).startswith(KEY_PREFIX):
            continue
        try:
            q = int(str(k)[len(KEY_PREFIX):])
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        v = node.get("value", 0) if isinstance(node, dict) else node
        try:
            done = int(v or 0) > 0
        except (TypeError, ValueError):
            done = False
        if done:
            out[q] = node
    return out


def merged_completed(story_completed, write_dir):
    """读点统一：``progress ∪ story_state``，progress 完成集优先并补齐旧档。

    ``completed_tasks`` 的值只是「完成时间戳」，客户端只按 key 判定完成，
    所以并集时 progress 侧用当前时间补位即可；同 key 的旧值保留，
    保证冷启不比迁移前少任何一条显示。
    """
    out = {}
    for qid, ts in (story_completed or {}).items():
        out[str(qid)] = ts
    now = int(time.time())
    for q in done_map(write_dir):
        k = str(q)
        if k not in out:
            out[k] = now
    return out


if __name__ == "__main__":
    import shutil
    import tempfile
    _d = tempfile.mkdtemp(prefix="nc_mainline_")
    try:
        assert record_done(_d, 1032, source="selfcheck") is not None
        assert record_done(_d, 1032, source="selfcheck") is None   # 幂等
        assert 1032 in done_map(_d)
        m = merged_completed({"1033": 111}, _d)
        assert "1032" in m and "1033" in m
        print("[*] progress_mainline 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
