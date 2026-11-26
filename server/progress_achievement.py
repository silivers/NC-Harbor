#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成就等级已领真值收敛到 ProgressStore（truth-ownership-migration 第三刀）。

## 为什么需要它

「某个成就等级奖励是否已领」长期写在三个独立 json：

* ``write/ach_claimed.json`` —— 30503 单领的发奖幂等桶（Backpack dedupe bucket）；
* ``write/quest_extra.json.achieve`` —— 30506 一键领的发奖幂等桶；
* ``write/account_progress.json.achievement.level_picked`` —— 进度视图。

``account_progress.claimed_levels()`` 读三者并集回灌 30502/30504/30507。
问题：三个 json 各写一份、没有单一真相，换账号/清桶/迁移时容易漏。

## 三段式（strangler，与前两刀同构）

1. **写点唯一**：``record_level_picked()`` 把「已领」登记到
   ``progress.claimed['achievement.level:<lv>']``。挂点在
   ``write_handlers._achievement_reward`` (30503) 与
   ``feature_quest_extra._achievement_onekey`` (30506) 两个真实领奖 handler
   **各自显式调用**；不在 ``account_progress.mark_level_picked()`` 内挂接，
   否则会给 account_progress 引入跨模块账本副作用、破坏其账本纯净性断言。
   两个旧发奖幂等桶**继续写、不清**、保持防重复发货语义；progress 是新增的
   **统一完成视图**，不是发奖桶。
2. **存量 seed**：登录时 ``seed_from_buckets()`` 只读一次三个旧桶，幂等搬进
   progress（idem=``achievement.level:<lv>``，与在线领奖同一把锁），老玩家不丢已领显示。
3. **读点迁移**：``claimed_levels()`` 的并集加入 progress 来源；progress 是
   权威视图，旧桶仅作发奖幂等与兼容回退。

## 硬边界

* **不碰发奖逻辑**：ProgressStore.claim 只登记事实，不发货；发奖仍由
  Backpack.grant + 两个 dedupe bucket 去重，一个都不删、不改。
* **不造真值**：只登记客户端确已上报的 30503/30506 领奖；seed 只搬旧桶里
  真实存在的档位（过滤 lv<=0 与非数字）。
* 本模块不改 replay_registry；progress 已于 2026-11-22 22:04 拿到官服
  10005/30279/30502 真帧后转 ``REPLAY``（``progress_replay.patch``），
  回灌只读并集，不回写本模块写点。
* ``account_progress`` 的玩家等级经验、成就已完成（finished）、解锁集合
  不在本刀范围——它们没有客户端权威 CS，维持空/显式操作边界。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os  # noqa: E402
import sys as _sys  # noqa: E402
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from progress_store import ProgressStore  # noqa: E402

__all__ = ["KEY_FMT", "KEY_PREFIX", "level_key", "record_level_picked",
           "picked_levels", "seed_from_buckets"]

KEY_FMT = "achievement.level:%d"
KEY_PREFIX = "achievement.level:"


def level_key(lv):
    """成就等级已领 key；lv 归一成 int，避免 "29" 与 29 两份域。"""
    return KEY_FMT % int(lv or 0)


def _valid_levels(levels):
    out = set()
    for lv in (levels or ()):
        try:
            n = int(lv)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out.add(n)
    return out


def record_level_picked(write_dir, levels, *, source="achievement"):
    """成就等级已领的唯一写入口：登记到 progress.claimed。

    :return: 本次真实新登记的等级列表（已领的不重复登记）。
    """
    wd = _os.path.normpath(write_dir) if write_dir else None
    fresh = _valid_levels(levels)
    if not wd or not fresh:
        return []
    store = ProgressStore(wd)
    out = []
    for lv in sorted(fresh):
        key = level_key(lv)
        node = store.get(key)
        if isinstance(node, dict) and node:
            continue       # 已登记，幂等跳过
        store.claim(key, key, reason="achievement_level_picked",
                    source=str(source), idem_key="achievement.level:%d" % lv)
        out.append(lv)
    return out


def picked_levels(write_dir):
    """读 progress 里所有已领成就等级：``{str(lv): 节点}``。"""
    out = {}
    if not write_dir:
        return out
    try:
        claimed = ProgressStore(write_dir).claimed()
    except Exception:
        return out
    for k, node in claimed.items():
        s = str(k)
        if not s.startswith(KEY_PREFIX):
            continue
        lv = s[len(KEY_PREFIX):]
        if lv.isdigit() and int(lv) > 0 and isinstance(node, dict):
            out[lv] = node
    return out


def seed_from_buckets(write_dir, *, ach_claimed=None, quest_achieve=None,
                      level_picked=None):
    """登录一次性搬三个旧桶的已领档位到 progress（只读旧源）。

    ``ach_claimed`` / ``quest_achieve`` / ``level_picked`` 分别是三个旧桶的
    已领集合（可迭代的等级值）；调用方从 json 读出后传入。幂等键与在线
    ``record_level_picked`` 相同，重复 seed 零新增。

    :return: 本次真实迁移的等级列表。
    """
    wd = _os.path.normpath(write_dir) if write_dir else None
    if not wd:
        return []
    all_levels = set()
    for bucket in (ach_claimed, quest_achieve, level_picked):
        all_levels |= _valid_levels(bucket)
    return record_level_picked(wd, all_levels, source="migrate:achievement")


if __name__ == "__main__":
    import shutil
    import tempfile
    _d = tempfile.mkdtemp(prefix="nc_ach_")
    try:
        assert record_level_picked(_d, [29, 30], source="selfcheck") == [29, 30]
        assert record_level_picked(_d, [29], source="selfcheck") == []
        assert set(picked_levels(_d)) == {"29", "30"}
        assert seed_from_buckets(_d, ach_claimed=["31"], quest_achieve=["29"],
                                 level_picked=[32]) == [31, 32]
        print("[*] progress_achievement 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
