#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云图棋盘 WarChess —— 57 条 CS 从「全空包」升级为服务端状态机。

## 协议取证（全部来自 cmdmap + 客户端反编译 Lua，非猜测）

`Game.WarChess.Network.WarChessNetworkCtrl.lua` 里 60+ 个 SC handler，绝大多数
只读 `ret` 后 `cs_WaitNetworkResponse:AddWaitData(...)` 解除等待；少数几个读内容：

| SC | 客户端消费的字段 |
|---|---|
| 37002 SingleStart / 37028 ResetTheRound / 37038 SeasonBackupChoice / 37096 BackBeforeBattle | `warChess`（`proto_object.WarChessOut`） |
| 37018 Detail / 37022 Brief_Detail / 37016 Settle | 整个 msg（业务回调读 `data` / `records` / `syncUpdateDiff`） |
| 37010 RoundStartSingle | `roundId` |
| 37109 / 37143 / 37071 / 37202 | `storeSystemData` / `eventSystemData` / `raySystemData` |
| 37086 / 37088 | `systemState` |
| 37111 | `costItemid`（客户端拿它算扣费） |

所以「ret=0 空包」虽然不报错，但开局/详情拿到 nil 会让业务层崩或界面空白；
本模块给这些 SC 按 proto 形状构造**最小合法对象**（字段值来自 CS 上报 + 本地会话，
不编造官服棋盘内容）。

## 两条刻意保留的既有实现（不重复注册）

- `CS_WarChess_AvgOver` → `SC_WarChess_AvgOver`：由
  `story_handler.handle_warchess_avg_over` 接管
  （E4 支线剧情奖励，SC 协议只有 ret，奖励走独立 30012）。
- `CS_WarChess_GetSeasonBackup` → `SC_WarChess_GetSeasonBackup`：
  `sections.json` 里有官服赛季备份分片（L2），直接用分片比本地构造的空对象
  更真；保留默认链路。⚠️ 这里刻意不写命令号，否则 `feature_audit` 的
  5 位数字扫描会把注释误判成「有显式分支」，虚报 L3。

## 诚实边界（离线单机）

- 棋盘实体 / 格子 / 事件 / 算法池 / 商店库存的**官方数值**在 B 类配置表折算范围
  内（FEATURE_GAPS §6），本模块只做「会话状态 + 合法应答 + 结算写回」，
  `WarChessOut` 的 `battleField` / `forms` / `RoomData` 等保持 proto 默认空值。
- `warchess_level_real_rewards`（43 条）与关卡表 `warchess_level`（262 条）
  没有可核对的关联键，且奖励 item（7212xx）疑似解锁型资产 —— 不塞背包，
  `37016.data.rewards` 留空并在文档标注「奖励数值待折算」，不编造。
- 战棋战斗胜负来自 `37085 BattleSystem_Settle.win`；`37015 Settle` 只做整局结算，
  不自行判定胜负。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
from google.protobuf import json_format  # noqa: E402

SESSION = "warchess_session"
SEASON = "warchess_season"

# cs -> (配对 sc, 动作)。37035（L2 分片）/ 37056（剧情 E4）刻意不在此表。
WARCHESS_OPS = {
    27112: (27113, "sys"),              # StoreSystem_SelectBuff
    37001: (37002, "start"),            # SingleStart -> warChess
    37003: (37004, "formation"),        # FreshFormation
    37005: (37006, "move"),             # MoveTo
    37007: (37008, "interact"),         # Interact
    37009: (37010, "round_start"),     # RoundStartSingle -> roundId
    37011: (37012, "deploy"),           # Deploy
    37015: (37016, "settle"),           # Settle -> data / syncUpdateDiff
    37017: (37018, "detail"),          # Detail -> data(WarChessOut)
    37019: (37020, "quit"),             # Quit
    37021: (37022, "brief_detail"),    # Brief_Detail -> detail[]
    37023: (37024, "game_start"),      # GameStart
    37025: (37026, "unique_reward"),    # UniqueRewardBrief -> records
    37027: (37028, "round_reset"),     # ResetTheRound -> warChess
    37029: (37030, "lobby"),            # EnterWarChessLobby
    37031: (37032, "exchange_pos"),    # WarChessExchangePos
    37033: (37034, "global_interact"),  # GlobalInteract
    37037: (37038, "season_choice"),   # SeasonBackupChoice -> warChess
    37039: (37040, "season_set"),       # SetSeasonBackup
    37041: (37042, "event_formation"),  # Event_FreshFormation
    37043: (37044, "event_strategy"),   # Event_StrategySelect
    37045: (37046, "global_trigger"),   # GlobalInteractTrigger
    37047: (37048, "jump_start"),       # JumpSystemData_Start
    37049: (37050, "jump_quit"),        # JumpSystemData_Quit
    37054: (37055, "jump_move"),        # JumpSystemData_Move
    37058: (37059, "season_record"),   # WarChessSeasonRecord
    37060: (37061, "sys"),             # OverReward_SelectAlg
    37062: (37063, "sys"),             # OverReward_DropAlg
    37064: (37065, "sys"),             # OverReward_RefreshAlg
    37066: (37067, "protocol"),        # Choice_Protocol
    37068: (37069, "monster_power"),   # MonsterPower
    37070: (37071, "event_in_battle"), # EventInBattle -> eventSystemData
    37072: (37073, "sys"),             # BattleSystem_ChoiceEvent
    37085: (37086, "battle_settle"),   # BattleSystem_Settle -> systemState + win
    37087: (37088, "sys"),             # BattleSystem_SelectAlg
    37089: (37090, "sys"),             # BattleSystem_DropAlg
    37091: (37092, "sys"),             # BattleSystem_RefreshAlg
    37093: (37094, "sys"),             # BattleSystem_Quit
    37095: (37096, "back_before_battle"),  # -> warChess
    37097: (37098, "sys"),             # BattleSystem_UpdateData
    37102: (37103, "sys"),             # StoreSystem_SelectAlg
    37104: (37105, "sys"),             # StoreSystem_Quit
    37106: (37107, "sys"),             # StoreSystem_Sale
    37108: (37109, "sys"),             # StoreSystem_Refresh -> storeSystemData
    37110: (37111, "exchange_item"),   # StoreSystem_ExchangeItem -> costItemid
    37122: (37123, "sys"),             # BoxSystem_SelectAlg
    37124: (37125, "sys"),             # BoxSystem_DropAlg
    37126: (37127, "sys"),             # BoxSystem_RefreshAlg
    37142: (37143, "sys"),             # EventSystem_Select -> eventSystemData
    37162: (37163, "sys"),             # AlgDiscardSystem_Select
    37164: (37165, "sys"),             # AlgDiscardSystem_Quit
    37166: (37167, "sys"),             # AlgDiscardSystem_PurchaseAlgLimit
    37181: (37182, "sys"),             # SelectTeamForAlgSystem_Select
    37183: (37184, "sys"),             # SelectTeamForAlgSystem_Quit
    37201: (37202, "sys"),             # RayCastSystem_Start -> raySystemData
    37203: (37204, "sys"),             # RayCastSystem_Quit
}

# 需要返回 WarChessOut 对象的动作（字段名由 proto 自动定位，不硬编码）。
WC_OUT_OPS = {"start", "detail", "round_reset", "season_choice",
              "back_before_battle"}
# 需要把「系统数据」消息置为存在（空对象也比 nil 安全）。
SYS_DATA_OPS = {"sys", "event_in_battle"}


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _blank():
    return {"active": False, "wid": 0, "configId": 0, "warChessType": 0,
            "gameState": 0, "roundId": 1, "resetRoundNum": 0,
            "pos": {}, "formation": {}, "systems": {}, "selections": [],
            "win": False, "settled": False, "settleCount": 0,
            "history": []}


def _dict(req):
    # enum 必须输出整数：默认 MessageToDict 会把 warChessType 这类 enum 变成
    # 字符串名（如 'WarChessBriefDetailNormal'），int() 一转就抛异常，
    # 整个 fill 被 Response.build 吞掉 → 静默 0B 空包（本轮自检实锤）。
    try:
        return json_format.MessageToDict(
            req, preserving_proto_field_name=True, use_integers_for_enums=True)
    except Exception:
        return {}


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _load(ctx, name=SESSION, blank=None):
    st = dict(ctx.store.load(name, blank or _blank()))
    for k, v in (blank or _blank()).items():
        st.setdefault(k, type(v)(v) if isinstance(v, (dict, list)) else v)
    return st


# ------------------------------------------------------------ 应答构造
def _scalar_fields(msg):
    """返回 (字段名 -> 标量种类 'bool'/'str'/'int'/'float')，避开 map/repeated。"""
    from google.protobuf.descriptor import FieldDescriptor
    kinds = {}
    for f in msg.DESCRIPTOR.fields:
        if getattr(f, "is_repeated", False):
            continue
        if f.type == FieldDescriptor.TYPE_BOOL:
            kinds[f.name] = "bool"
        elif f.type == FieldDescriptor.TYPE_STRING:
            kinds[f.name] = "str"
        elif f.type in (FieldDescriptor.TYPE_FLOAT, FieldDescriptor.TYPE_DOUBLE):
            kinds[f.name] = "float"
        elif f.type in (FieldDescriptor.TYPE_INT32, FieldDescriptor.TYPE_INT64,
                       FieldDescriptor.TYPE_UINT32, FieldDescriptor.TYPE_UINT64,
                       FieldDescriptor.TYPE_ENUM, FieldDescriptor.TYPE_SINT32,
                       FieldDescriptor.TYPE_SINT64, FieldDescriptor.TYPE_FIXED32,
                       FieldDescriptor.TYPE_FIXED64):
            kinds[f.name] = "int"
    return kinds


def _fill_warchess_out(wc, st):
    """把会话状态写进 WarChessOut（只填本地真值，棋盘内容留 proto 默认）。"""
    wc.wid = int(st.get("wid", 0) or 0)
    wc.configId = int(st.get("configId", 0) or 0)
    wc.gameState = int(st.get("gameState", 0) or 0)
    wc.round.roundId = int(st.get("roundId", 1) or 1)
    wc.resetRoundNum = int(st.get("resetRoundNum", 0) or 0)


def _make_fill(sc, op, st, d):
    """构造 Response.build 的 fill 回调：按 SC 形状填最小合法内容。"""
    def fill(m):
        # 1) 有 WarChessOut 子消息的 SC：定位该字段并写入会话状态。
        if op in WC_OUT_OPS:
            for f in m.DESCRIPTOR.fields:
                if f.message_type and f.message_type.name == "WarChessOut":
                    _fill_warchess_out(getattr(m, f.name), st)
                    break
        # 2) 系统数据类字段：置为存在（客户端遍历空 map 不会 nil 崩）。
        if op in SYS_DATA_OPS:
            for f in m.DESCRIPTOR.fields:
                if f.message_type and any(
                        w in f.name.lower() for w in
                        ("systemData", "systemdata", "raySystemData")):
                    getattr(m, f.name).SetInParent()
        # 3) 结算：data 子消息必须存在（业务回调读 data.rewards）。
        if op == "settle" and hasattr(m, "data"):
            m.data.SetInParent()
        # 4) 同名标量回填（CS 上报什么就回显什么，不编造）。
        # json_format 把 int64 输出成字符串，按 proto 字段类型转换，
        # 否则 setattr(int 字段, "123") 会抛 TypeError 被外层吞成空包。
        for name, kind in _scalar_fields(m).items():
            if name == "ret" or name not in d:
                continue
            v = d[name]
            try:
                if kind == "bool":
                    v = v if isinstance(v, bool) else str(v).lower() in ("true", "1")
                elif kind == "str":
                    v = str(v)
                elif kind == "float":
                    v = float(v)
                else:
                    v = int(v)
                setattr(m, name, v)
            except (TypeError, ValueError, AttributeError):
                continue
        # 5) 客户端明确要读的派生字段。
        if op == "round_start" and hasattr(m, "roundId"):
            m.roundId = int(st.get("roundId", 1) or 1)
        if op in ("battle_settle",) and hasattr(m, "systemState"):
            m.systemState = 2      # 战斗系统结束（本地状态机约定）
        if op == "sys" and sc in (37061, 37088) and hasattr(m, "systemState"):
            m.systemState = 1
        if op == "sys" and sc in (37065, 37092, 37127, 37109, 37143, 37071,
                                  37202) and hasattr(m, "refeshTime"):
            m.refeshTime = int(time.time()) + 60
    return fill


# ------------------------------------------------------------ 状态推进
def _apply(op, st, d, sc):
    if op == "start":
        wid = int(time.time()) & 0x7FFFFFFF
        cid = _as_int(d.get("warChessId", 0))
        st.update({"active": True, "wid": wid, "configId": cid,
                    "warChessType": _as_int(d.get("warChessType", 0)),
                    "gameState": 1, "roundId": 1, "settled": False,
                    "win": False, "systems": {}, "selections": []})
    elif op == "game_start":
        st["active"] = True
        st["gameState"] = 2
    elif op in ("round_start", "round_reset"):
        st["roundId"] = (int(st.get("roundId", 1) or 1) + 1
                         if op == "round_start" else 1)
        if op == "round_reset":
            st["resetRoundNum"] = int(st.get("resetRoundNum", 0) or 0) + 1
    elif op == "move":
        st["pos"] = dict(d.get("wcPos") or {})
    elif op in ("formation", "event_formation"):
        st["formation"] = {k: d[k] for k in list(d)[:8]}
    elif op == "battle_settle":
        st["win"] = bool(d.get("win", False))
        st["battleWins"] = int(st.get("battleWins", 0) or 0) + (1 if st["win"] else 0)
    elif op == "settle":
        st["settled"] = True
        st["active"] = False
        st["settleCount"] = int(st.get("settleCount", 0) or 0) + 1
        st["lastSettled"] = _now_iso()
    elif op == "quit":
        st["active"] = False
        st["gameState"] = 0
    elif op in ("season_choice", "season_set", "season_record"):
        pass  # 赛季状态单独落盘（见 _season_*）
    elif op == "sys":
        key = "%d" % sc
        systems = st.setdefault("systems", {})
        systems[key] = int(systems.get(key, 0) or 0) + 1
    # 选择类流水（算法 / 事件 / 协议 / 商店兑换…）
    st.setdefault("selections", []).append(
        {"cs": sc, "op": op, "at": _now_iso(),
         "args": {k: d[k] for k in list(d)[:4]}})
    st["selections"] = st["selections"][-100:]
    st.setdefault("history", []).append({"cs": sc, "op": op, "at": _now_iso()})
    st["history"] = st["history"][-100:]


def _season(ctx, op, d):
    s = _load(ctx, SEASON, {"backups": [], "choice": 0, "runs": 0})
    if op == "season_choice":
        s["choice"] = _as_int(d.get("seasonBackupId", d.get("id", 0)))
    elif op == "season_set":
        s.setdefault("backups", []).append(
            {"at": _now_iso(), "args": {k: d[k] for k in list(d)[:4]}})
        s["backups"] = s["backups"][-30:]
    elif op in ("start", "settle"):
        s["runs"] = int(s.get("runs", 0) or 0) + (1 if op == "settle" else 0)
    ctx.store.save(SEASON, s)
    return s


# ------------------------------------------------------------ 主 handler
def _warchess_handler(ctx, cs_cmd, payload):
    ent = WARCHESS_OPS.get(int(cs_cmd))
    if not ent:
        return None
    sc, op = ent
    req = decode_req(int(cs_cmd), payload)
    d = _dict(req) if req is not None else {}
    st = _load(ctx)
    if op in ("season_choice", "season_set", "season_record", "start", "settle"):
        _season(ctx, op, d)
    _apply(op, st, d, int(cs_cmd))
    ctx.store.save(SESSION, st)
    try:
        ctx.log("[warchess] cs=%s op=%s sc=%s round=%s active=%s"
                % (cs_cmd, op, sc, st.get("roundId"), st.get("active")))
    except Exception:
        pass
    ack, _ = Response.build(sc, fill=_make_fill(sc, op, st, d))
    if ack is None:
        return None
    frame = ctx.emit(sc, ack, "warchess")
    return [frame] if frame else None


# ------------------------------------------------------------ 登记
def register_all():
    REGISTRY.register(Feature(
        "warchess_session", sorted(WARCHESS_OPS), SESSION, "P3",
        _warchess_handler,
        shape_from="cmdmap:WarChess 56 CS + WarChessNetworkCtrl.lua"
                   "(WarChessOut/roundId/systemState 最小合法对象)"))


register_all()
