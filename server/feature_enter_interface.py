#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""10109 CS_Client_Enter_Interface —— 「进入界面/关卡」通知的兜底接管。

## 归属纠正（2026-11-14 复核反编译 Lua，推翻旧结论）

旧推断称「NormalEnterLobby（Anniversary23 大厅，cat=40）走 10109」——**这是错的**。
逐文件核对结论：

- ``CS_Client_Enter_Interface`` 的**唯一调用方**是
  ``Game.ActivityWinter23.Data.ActivityWinter23Controller.lua:306``：

      local interfaceId = isRepeat and 2 or 1
      NetworkManager:GetNetwork(NetworkTypeID.Object):CS_Client_Enter_Interface(
          interfaceId, self.nowStageId)

  即 **Winter23 进关卡**（interfaceId 1=首次 / 2=重复；dungeonId=关卡 id）。

- ``NormalEnterLobby`` 是 ``Game.Jump.JumpManager.lua:1607`` 的**纯客户端本地闭包**，
  **不发任何 CS**：它取 ActivityLobbyCtrl → 设场景加载回调 →
  ``SectorEntranceHandler:DealOpenAct(activityFrameData, lastPlayData)`` → 场景加载完
  再调对应活动控制器（Anniversary23 走 ``OpenAnniversary23Obj``）。它对 ``actCat``
  逐个分支派发（``Anniversary23 = 40``，见 ``ActivityFrameEnum.lua:50``）；只有
  ``activityFrameData.actCat == 40`` 且 ``DealOpenAct`` 成功加载场景才会进大厅，
  否则所有 if 都不匹配 → **什么都不做 = 表现上的「静默不进」**。

- 服务端侧为该大厅准备的前置条件**本就满足**：``unlock.open.activity`` 为
  ``mode=all + permanent_open``，``danger_cats`` 不含 40，故 40001/40002（type40）
  已开放；活动数据由 ``activity_single``（type40 → activityAnniv）下发。若仍进不去，
  属客户端 ``DealOpenAct`` 场景加载问题（客户端补丁/资源），非本 handler 能解决。

## 本模块仍然有价值

10109 是真实存在的命令（Winter23 等会发）。此前 server 对 10109 **无 handler**：
dispatcher 落到 ``_reply(10109)``，而 cmdmap 无配对 SC（proto 仅 CS 侧）→ 返回
None → 零帧 → 客户端 StartWait 挂起。本模块接管它：

- 解码 interfaceId / dungeonId，落盘 ``write/enter_interface.json``（账号隔离，走
  ``ctx.store``）。
- 返回 ``[]``：无配对 SC，客户端不等待专属回包（与 10108 ``return []`` 同模式）。

## 诚实边界

- 仅「接管 + 记录」，不臆造推送；10109 不是周年庆大厅的修复点。
- interfaceId 真实取值靠离线模式本地 ``traffic.jsonl`` / 落盘反推（官服设备侧
  tcpdump 在本环境抓不到模拟器流量，已确诊）。
"""
from __future__ import annotations

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY,  # noqa: E402
                            decode_req)

STATE_FILE = "enter_interface"
FQ_CS = "proto_csmsg.CS_Client_Enter_Interface"


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def client_enter_interface(ctx, cs_cmd, payload):
    """10109 CS_Client_Enter_Interface -> []（已处理、不发帧）。

    解码 interfaceId/dungeonId 落盘，供离线流量日志反推真实取值。
    """
    req = decode_req(cs_cmd, payload, require_fields=False)
    d = (ctx.store.load(STATE_FILE) if ctx.store is not None else None) or {}
    d = dict(d)
    if req is not None:
        interface_id = int(getattr(req, "interfaceId", 0) or 0)
        dungeon_id = int(getattr(req, "dungeonId", 0) or 0)
        d["last_interface_id"] = interface_id
        d["last_dungeon_id"] = dungeon_id
        d["last_at"] = _now()
        entries = list(d.get("entries") or [])
        entries.append({"interfaceId": interface_id,
                       "dungeonId": dungeon_id,
                       "ts": _now()})
        d["entries"] = entries[-200:]
        ctx.log("[enter_interface] interfaceId=%s dungeonId=%s"
                % (interface_id, dungeon_id))
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, d)
    return []


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "client_enter_interface", [10109], "enter_interface", "P2",
        client_enter_interface,
        shape_from="proto:CS_Client_Enter_Interface{interfaceId,dungeonId}; "
                   "无配对 SC（与 10108 同模式 return []）"))
