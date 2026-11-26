#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真·新号详情帧裁剪（2026-11-25 玩家视角：章节进度总览页全空/错乱）。

## 为什么需要这一层

2026-11-25 中午官服真·新号抓包（newaccount.pcap，470 帧）给出权威真值：

* ``SC_DUNGEON_STATIC_Detail``(31172) = **0B 空包**（seq=18）。这是"章节进度总览"
  页的唯一数据源：``PlayerDataCenter:UpdateDungeonBattleTimes`` 读
  ``totalBattleTimes`` 建立 ``dungeonTotalBattleTimes``，
  ``DungeonStageData:__UpdateStage`` 据此判定每个副本节点 unlock/completed。
* 本服 ``sections.json['31172']`` 带 222 条老号副本通关（totalBattleTimes），
  直连 active fresh 账号发 31171 实测回包 1626B / 222 条 —— 老号数据穿透。

症状：新号 30279 已按官服清成 0B（关卡全未通关），但 31172 又说 222 个副本
全通关，两套数据自相矛盾 → 客户端章节总览页渲染错乱（NO.07 / 全空都源于这组
不一致；上一轮只清 mainLineQuest 让 NO.07 消失，但 31172 未清 → 页面仍空）。

## 修法

fresh 账号下，31172 按官服新号回 0B（清空 totalBattleTimes / dailyBattleTimes /
quickChallengeModule / info / syncUpdateDiff）。玩家真实副本通关进度由 30323
战斗结算等写点落盘，后续若需要回灌走 progress 域，不从老号静态基线继承。

## 边界

* 只作用 fresh 账号（account_progress.json 的 ``fresh`` 开关）；非 fresh 老账号
  保持基线字节，绝不改动。
* 只读 progress/account 状态，不写盘、不记 ledger。
* 解码/序列化失败一律返回 None（保持原包），不把客户端打崩。
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from google.protobuf import json_format  # noqa: E402

from nc_registry import REG  # noqa: E402

__all__ = ["SUPPORTED_SC", "patch_detail"]

# 官服真·新号 31172 是 0B；只处理这一条详情帧，不扩大到其他 cmd。
SUPPORTED_SC = (31172,)


def _is_fresh(store):
    try:
        import account_progress as AP
        return bool(AP.load(store).get("fresh"))
    except Exception as e:
        print("[!] fresh 判定失败（31172 保持原包）: %s" % e)
        return False


def patch_detail(sc_cmd, data, store):
    """fresh 账号 31172 清空老号副本通关计数，对齐官服新号 0B 真值。

    返回 ``b""`` 表示要下发 0B 空包；返回 None 表示不改（沿用原字节）。
    """
    if int(sc_cmd) not in SUPPORTED_SC or store is None:
        return None
    if not _is_fresh(store):
        return None
    cls = REG.msg_class_by_cmd(int(sc_cmd))
    if cls is None or not data:
        return None
    try:
        m = cls()
        m.ParseFromString(data)
    except Exception as e:
        print("[!] 31172 解码失败（保持原包）: %s" % e)
        return None
    # 已是空包则不动（幂等）
    try:
        d = json_format.MessageToDict(
            m, preserving_proto_field_name=True, use_integers_for_enums=True)
    except Exception:
        return None
    if not d:
        return None
    print("[*] fresh 31172 清老号副本通关（%d 条 → 0，对齐官服新号 0B）" %
          len(d.get("totalBattleTimes") or {}))
    # proto3 全空 message 序列化即 0B，与官服真帧一致
    return cls().SerializeToString()
