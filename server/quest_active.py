#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录包回灌「活跃度网关任务」的真实进度（10005.questGroup.received）。

## 它解决什么（官服 2026-11-25 taskpage.pcap 真帧证据）

玩家视角症状（真机截图 ``_shots/wb_bp_task.png``）：底部活跃度条 ``140/100``
已满，但「今日日常活跃度达到100」任务显示 ``10/100`` 未完成 → 领不了奖。

根因：``sections.json`` 的 10005 基线里，活跃度网关任务 15027/15028 的
``schedule=10`` 是**静态录制值**。客户端 ``TaskData:CheckComplete()`` 判据是
``schedule >= aim``，schedule 恒 10 永远够不到 aim(50/100)，玩家卡死。

官服 30239 真帧给出权威形状与真值链：

  * 日常活跃度 = 背包 item 7（``task[type=4].rewardIds[0]=7``），周任务活跃度
    = item 8（``task[type=5].rewardIds[0]=8``）；
  * ``GetItemCount(pointId)`` 里的 pointId 来自 ``active`` 表 activeId
    （cat2=8 / cat3=9），日常类 cat1 缺省项由 condition=34 的网关任务承接；
  * ``task_step[qid] = [{finish_condition:34, finish_value: aim}]``，
    condition 34 = 活跃度口径；官服 quest.update 的 ``schedule`` 随 item 7/8
    动态增长（10→30→…→aim），到 aim 即 Completed 可领取。

本模块把账号真实 item 7/8 的当前值回灌进 10005 的
``questGroup.received[qid].schedule``，让 ``CheckComplete()`` 按真值判定。

## 硬边界

* **只读**：读 ``write/resource.json`` 的背包计数，从不写盘、不记 ledger，
  余额真相仍唯一归 Backpack/LiveState。
* **不硬编码 qid**：哪些任务是活跃度网关由 ``task_step.finish_condition==34``
  配表驱动；日常/周按 ``task.type``(4/5) 选 item 7/8。
* **并集语义**：只上调已有任务的 schedule，不新建任务、不删字段、不改 aim
  （aim 与门控同源，仍由 task_step.finish_value 决定）。
* **无真值不动包**：item 计数缺失/为 0、任务不在 received 里、schedule 已
  达标，一律返回 None，上层保持原字节。
* **不构造 syncUpdateDiff**：走 ``_apply_patches`` 的字节级补丁链，不碰
  DIFF_KEEP_CMDS / wire_contract。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json

from google.protobuf import json_format  # noqa: E402

from nc_registry import REG  # noqa: E402

__all__ = ["SUPPORTED_SC", "ACTIVE_ITEM", "COND_ACTIVE", "patch",
           "patch_sync_user_data_dict"]

SUPPORTED_SC = (10005,)

#: condition=34 = 活跃度口径（task_step.finish_condition 真值）
COND_ACTIVE = 34
#: 活跃度 item：日常=7（task type 4 rewardIds[0]）、周任务=8（type 5）
ACTIVE_ITEM = {4: 7, 5: 8}


def _item_count(write_dir, item_id):
    """从账号 resource.json 背包读 item 计数；缺失返回 0（绝不造数）。"""
    try:
        path = _os.path.join(write_dir, "resource.json")
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        node = ((d.get("backpack") or {}).get(str(item_id)) or
                (d.get("backpack") or {}).get(item_id) or {})
        return max(0, int(node.get("count") or 0)) if isinstance(node, dict) else 0
    except (OSError, ValueError, TypeError):
        return 0


def _active_quests():
    """扫 task_step，返回 {qid: (kind, aim)} 仅 condition=34 的活跃度网关任务。

    kind 取自 ``task[qid].type``（4=daily / 5=weekly），不按 qid 顺序猜
    （15024/15025/15027/15028 是 daily，15026 是 weekly，已实测）。
    """
    try:
        import config_tables as ct
        steps = ct.get("task_step") or {}
        tasks = ct.get("task") or {}
    except Exception as e:
        print("[!] quest_active 读配表失败（保持原包）: %s" % e)
        return {}
    out = {}
    for key, rows in steps.items():
        if not isinstance(rows, list) or not rows:
            continue
        first = rows[0]
        if not isinstance(first, dict):
            continue
        # finish_condition 配置是 list（例：15027=[34]），也可能是标量；
        # 活跃度口径 = list 里含 34 即认（task_step 真值，不硬编码 qid）。
        conds = first.get("finish_condition")
        if isinstance(conds, (list, tuple)):
            conds = [int(c) for c in conds if isinstance(c, (int, float))] if conds else []
        else:
            try:
                conds = [int(conds)]
            except (TypeError, ValueError):
                conds = []
        if COND_ACTIVE not in conds:
            continue
        try:
            aim = int(first.get("finish_value") or 0)
        except (TypeError, ValueError):
            continue
        if aim <= 0:
            continue
        qid = int(key)
        task = tasks.get(str(qid)) or tasks.get(qid) or {}
        kind = int(task.get("type") or 0) if isinstance(task, dict) else 0
        if kind not in ACTIVE_ITEM:
            continue
        out[qid] = (kind, aim)
    return out


def patch_sync_user_data_dict(d, write_dir):
    """10005：用真实 item 7/8 刷新活跃度网关任务的 schedule（只增不减）。

    返回是否改了字典。只动 ``questGroup.received`` 里**已存在**的任务节点，
    schedule 上调到 min(真实活跃度, aim)（到 aim 即完成，与官服一致）。
    """
    active = _active_quests()
    if not active:
        return False
    counts = {}
    changed = False
    received = (((d.get("quest") or {}).get("questGroup") or {}).get("received") or {})
    if not received:
        # 兼容扁平结构：部分基线把 questGroup 直接挂在顶层
        received = ((d.get("questGroup") or {}).get("received") or {})
    if not received:
        return False
    for qid, (kind, aim) in active.items():
        node = received.get(str(qid))
        if not isinstance(node, dict):
            continue
        item_id = ACTIVE_ITEM[kind]
        if item_id not in counts:
            counts[item_id] = _item_count(write_dir, item_id)
        live = counts[item_id]
        if live <= 0:
            continue
        target = min(live, aim)
        cur = int(node.get("schedule") or 0)
        if cur >= target:
            continue
        node["schedule"] = target
        changed = True
    return changed


def patch(sc_cmd, data, store):
    """``_apply_patches`` 分派入口：有活跃度真值才回重序列化字节。

    ``store`` 必须是带 ``dir`` 的 FeatureStore；没有 write_dir 一律原样返回，
    避免误写 default 账号。
    """
    write_dir = getattr(store, "dir", None)
    if not write_dir or int(sc_cmd) not in SUPPORTED_SC:
        return None
    cls = REG.msg_class_by_cmd(int(sc_cmd))
    if cls is None:
        return None
    try:
        d = json_format.MessageToDict(cls.FromString(data),
                                      preserving_proto_field_name=True)
    except Exception as e:
        print("[!] quest_active 解码失败 cmd=%s: %s" % (sc_cmd, e))
        return None
    if not patch_sync_user_data_dict(d, write_dir):
        return None
    try:
        m = cls()
        json_format.ParseDict(d, m, ignore_unknown_fields=True)
        return m.SerializeToString()
    except Exception as e:
        print("[!] quest_active 编码失败 cmd=%s（保持原包）: %s" % (sc_cmd, e))
        return None
