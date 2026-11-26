#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""progress 域统一回灌锚点（官服 10005/30279/30502 真帧形状）。

## 它解决什么

三刀真值所有权迁移把通关 / 主线 / 成就已领写进了 ``write/progress.json``，
读点也已分别迁到 30279 / 10005 / 30502；但 ``replay_registry`` 里 progress
仍是 NO_REPLAY——缺的是一个**可 grep、统一分派、且形状有官服证据**的回灌锚点。

2026-11-22 官服冷启抓包（`official_login_truth_20261122_2204.pcap`）给出三处
权威形状，本模块只把 progress 真值并进这些**已存在的 SC 字段**，不造 via：

* 10005 `quest.mainLineQuest` = map<questId, bool>（完成）
* 30279 `data[stageId]` = `DungeonStageState`、`records[stageId].passAt` = uint64
  （官服帧里大量 stage=2，但本仓 proto `DungeonStageStateCompleted=1`；
  这里只取「map 键 + passAt 子消息」形状，值沿用本仓 `progress_stage.STATE_COMPLETED`，
  不把官服数值 2 当作 Completed 复制）
* 30502 `data.levelRewradsPicked` = map<level, bool>（已领；官方拼写）

## 硬边界

* **只读 progress.json**：本模块从不写盘、不记 ledger；账本仍由写点模块负责。
* **并集语义**：只增不删，基线里已有的字段一律保留，避免冷启比迁移前少内容。
* **不构造 syncUpdateDiff**：三处都是登录/详情基线字段，走 `_apply_patches`
  的字节级补丁链，不碰 DIFF_KEEP_CMDS / wire_contract。
* **没有 progress 真值就不动包**：返回 None 让上层保持原字节。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from google.protobuf import json_format  # noqa: E402

from nc_registry import REG  # noqa: E402

__all__ = ["SUPPORTED_SC", "patch", "patch_sync_user_data_dict",
           "patch_sector_detail_dict", "patch_achievement_detail_dict"]

SUPPORTED_SC = (10005, 30279, 30502)


def _msg_dict(cls, data):
    m = cls()
    m.ParseFromString(data)
    return json_format.MessageToDict(
        m, preserving_proto_field_name=True, use_integers_for_enums=True)


def _serialize(cls, d):
    m = cls()
    json_format.ParseDict(d, m, ignore_unknown_fields=True)
    return m.SerializeToString()


def patch_sync_user_data_dict(d, write_dir):
    """10005：把 ``progress.quest.task:*`` 并进 ``quest.mainLineQuest``。

    形状来自官服 10005 真帧（25276B）；与 unlock_inject 的全解锁注入同形，
    这里只做 progress 真值并集，重复置位不产生新字节变化。
    """
    try:
        import progress_mainline
        done = progress_mainline.done_map(write_dir)
    except Exception as e:
        print("[!] progress 10005 读点失败（保持原包）: %s" % e)
        return False
    if not done:
        return False
    quest = d.setdefault("quest", {})
    main = quest.setdefault("mainLineQuest", {})
    changed = False
    for qid in done:
        k = str(int(qid))
        if main.get(k) is not True:
            main[k] = True
            changed = True
    return changed


def patch_sector_detail_dict(d, write_dir):
    """30279：把 ``progress.stage.cleared:*`` 并进 ``data`` / ``records``。

    形状来自官服 30279 真帧（5042B）：``data`` 是 stageId→DungeonStageState，
    ``records[stageId].passAt`` 是 uint64（MessageToDict 里表现为字符串）。
    官服数值 2 在本仓 proto 是 Picked，不能照搬；用 progress_stage 的语义常量。

    ★ 真·新号（2026-11-25 玩家视角修复）：官服全新账号 30279 是 **0B 空包**
    （newaccount.pcap seq 实证），没有任何已通关关卡。本服 sections 基线
    30279 带几百个 `DungeonStageStatePicked`（含第 7 章 600071 系列），照发给
    新号 → 客户端认为全章节通关 → 主线选关页直接显示「NO.07 抑质链」后期
    章节、新号起点与引导全被冲掉。fresh 账号先把 data/records 清成空，玩家
    真通关后 progress.stage.cleared 会经本函数下半段再并进来（不清空真进度）。
    """
    # fresh 账号：按官服新号把关卡进度基线清成空包（先清，后并玩家真进度）
    changed = False
    try:
        import account_progress as AP
        from feature_restore import FeatureStore
        if AP.load(FeatureStore(write_dir)).get("fresh"):
            if d.get("data") or d.get("records"):
                changed = True  # 清掉老号基线关卡本身就是一个需要下发的变更
            d.pop("data", None)
            d.pop("records", None)
    except Exception as e:
        print("[!] 30279 fresh 判定失败（保持原逻辑）: %s" % e)
    try:
        import progress_stage
        cleared = progress_stage.cleared_map(write_dir)
    except Exception as e:
        print("[!] progress 30279 读点失败（保持原包）: %s" % e)
        return changed
    if not cleared:
        return changed
    data = d.setdefault("data", {})
    records = d.setdefault("records", {})
    for sid, node in cleared.items():
        k = str(int(sid))
        state = int(node.get("state") or progress_stage.STATE_COMPLETED) \
            if isinstance(node, dict) else int(progress_stage.STATE_COMPLETED)
        if data.get(k) != state:
            data[k] = state
            changed = True
        pass_at = int(node.get("passAt") or 0) if isinstance(node, dict) else 0
        if pass_at > 0:
            rec = records.setdefault(k, {})
            if str(rec.get("passAt")) != str(pass_at):
                rec["passAt"] = str(pass_at)
                changed = True
    return changed


def patch_achievement_detail_dict(d, write_dir):
    """30502：把 ``progress.achievement.level:*`` 并进 ``levelRewradsPicked``。

    形状来自官服 30502 真帧（1806B）；与 account_progress 的旧桶并集同形。
    """
    try:
        import progress_achievement
        picked = progress_achievement.picked_levels(write_dir)
    except Exception as e:
        print("[!] progress 30502 读点失败（保持原包）: %s" % e)
        return False
    if not picked:
        return False
    lp = d.setdefault("data", {}).setdefault("levelRewradsPicked", {})
    changed = False
    for lv in picked:
        k = str(lv)
        if lp.get(k) is not True:
            lp[k] = True
            changed = True
    return changed


def patch(sc_cmd, data, store):
    """``_apply_patches`` 分派入口：有 progress 真值才回重序列化字节。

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
        d = _msg_dict(cls, data)
    except Exception as e:
        print("[!] progress 回灌解码失败 cmd=%s: %s" % (sc_cmd, e))
        return None
    if int(sc_cmd) == 10005:
        changed = patch_sync_user_data_dict(d, write_dir)
    elif int(sc_cmd) == 30279:
        changed = patch_sector_detail_dict(d, write_dir)
    else:
        changed = patch_achievement_detail_dict(d, write_dir)
    if not changed:
        return None
    try:
        return _serialize(cls, d)
    except Exception as e:
        print("[!] progress 回灌编码失败 cmd=%s（保持原包）: %s" % (sc_cmd, e))
        return None
