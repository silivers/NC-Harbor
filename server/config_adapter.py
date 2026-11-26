#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 类配置表按 proto 折算的访问与投影层。

为什么存在
----------
build_config_tables 把 623 张 LuaConfigs 原始配置导进 ``server/data/config_tables.json.gz``，
并按可用性分级：A=服务端已直接消费、B=**官方静态数值，可按 proto 字段折算进应答（尚无消费点）**、
C=客户端专属。本项目里 B 类有 **376 张**，是「服务端能发但还没发真实数值」的主要缺口。

本模块是 B 类表的「折算引擎」：
  1. ``normalize``    —— 把 LuaConfigs 原始字符串值（``"[1,2,3]"`` / ``"True"`` / ``"50001"``）
                        解析为原生 Python 类型，使 B 表可被安全地投影到 proto 字段。
  2. ``proto_view``  —— 按主键归一化的强类型视图（list[dict] / dict[id->dict] / list[list]），
                        任何 handler 都能直接拉取官方数值。
  3. ``enrich_activity`` —— 把官方数值 / 任务链 / 概率折算进 33745 活动子消息；
                        **两步 best-effort**：先 ``_e_generic`` 通用时间填充（覆盖**全部**含
                        ``startTm``/``expiredTm`` 字段的活动类型，时间取自 activity 主表，
                        过滤 0/-1 防 epoch 注入），再按类型 ``_ENRICH`` 针对性折算（任务链 /
                        楼层 / 扇区等）。任一异常被吞，退化为调用方已构造的最小合法结构。

纪律
----
- 只读 ``server/data/config_tables.json.gz``（经 config_tables），**绝不引用 analysis/ 解包目录**。
- 不落盘任何官服账号数据 / 不回放官服字节（沿用 official_activity_extract 纪律）。
- enrichment 全部 best-effort：任一字段映射失败仅跳过该字段，已有结构（actId / _fill_cardset）
  不受影响 —— 保证「折算失败 = 维持原状」，零回归风险。
"""
import json
import time

import config_tables as CT

__all__ = [
    "normalize", "normalize_row", "proto_view", "clear_view_cache",
    "enrich_activity", "ACTIVITY_CONFIG", "b_coverage", "activity_actid_for_type",
]


# --------------------------------------------------------------------------- #
# 1. 原始值归一化
# --------------------------------------------------------------------------- #
def normalize(v):
    """LuaConfigs 原始值 -> 原生 Python 类型。

    ``"[1,2,3]"`` -> ``[1,2,3]``；``"True"`` -> ``True``；``"50001"`` -> ``50001``；
    ``"[]"`` -> ``[]``；``""`` / ``"nil"`` -> ``None``。非数值字符串原样返回。
    """
    if v is None:
        return None
    if isinstance(v, (int, float, bool)):
        return v
    # 已经是原生容器就原样返回。旧写法对 dict 走 ``str(v)`` 再做 json.loads，
    # 而 Python 的 ``str(dict)`` 用单引号 —— json.loads 必失败，于是**整个 dict
    # 退化成字符串**：``activity_collectfortune_trad_item`` 的
    # ``[[{pool_id:1,..},{pool_id:2,..}]]`` 经 _build_view 的 list 分支后变成
    # ``["{'id': 1, 'pool_id': 1, ...}"]``，调用方拿到的"行"根本不是 dict，
    # 一取 ``row.get`` 就 AttributeError（2026-11-16 实证：type 50 的 poolId
    # 折算静默失效，because enrich 异常被 best-effort 吞掉）。
    if isinstance(v, (dict, list)):
        return v
    s = str(v).strip()
    if s == "":
        return None
    if s[0] in "[{" and s[-1] in "]}":
        try:
            return json.loads(s)
        except (ValueError, TypeError):
            pass
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("nil", "none", "null"):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def normalize_row(row):
    if not isinstance(row, dict):
        return row
    return {k: normalize(v) for k, v in row.items()}


def _norm_deep(v):
    """递归归一化，**保留容器结构**。

    ``_build_view`` 的「顺序列表」分支要用它：``list[list[dict]]`` 这类三层表
    （集福的 ``trad_item``、``award_pool``）内层是行 dict，直接丢给 ``normalize``
    会被 ``str()`` 压成字符串（见 ``normalize`` 里的注释），调用方再也取不到字段。
    """
    if isinstance(v, dict):
        return {k: _norm_deep(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm_deep(x) for x in v]
    return normalize(v)


# --------------------------------------------------------------------------- #
# 2. 强类型视图
# --------------------------------------------------------------------------- #
# 进程级归一化视图缓存（F7）：配置快照只读不变，``_master_row`` 每帧都会拉
# ``activity`` 全表（800 行），33702 路径 786 帧 => 786 次重复解析。缓存后
# 同名单次解析、后续 O(1) 命中。
# ⚠️ 返回的是**共享只读视图**，调用方只能读，禁止原地修改；自检里 monkeypatch
#    ``CT.get`` 注入假表前必须先调 ``clear_view_cache()``，否则读到旧缓存。
_VIEW_CACHE = {}


def clear_view_cache():
    """清空归一化视图缓存（自检注入假表 / 配置快照热更新时调用）。"""
    _VIEW_CACHE.clear()


def _build_view(name, key):
    d = CT.get(name)
    if d is None:
        return None
    if isinstance(d, dict):
        return {str(k): (normalize_row(v) if isinstance(v, dict) else v)
                for k, v in d.items()}
    if isinstance(d, list):
        # F6：按**原表行类型**显式判定，不再用 ``all(isinstance(v, ...))``
        # 启发式（拿归一化后的值形态反推原表形态）。旧写法还有个实打实的
        # 缺陷：非 dict 行走 ``normalize(list)``，会把 Python list 经 str() ->
        # json.loads 往返；行内含字符串时 loads 失败，整行退化成一个字符串。
        # 现在：出现任意 dict 行 => 主键索引视图；全是标量/列表行 => 顺序列表视图，
        # 且列表行逐元素归一化，不再 str/json 往返。
        if any(isinstance(row, dict) for row in d):
            out = {}
            for i, row in enumerate(d):
                if isinstance(row, dict):
                    kid = row.get(key)
                    out[str(kid if kid is not None else i)] = normalize_row(row)
                else:
                    out[str(i)] = normalize(row)
            return out
        # 列表行逐元素归一化，别把 Python list 经 str() -> json.loads 往返
        # （含单引号字符串时会解析失败退化成字符串）。内层若还是 dict/list
        # （三层表），交给 _norm_deep 递归保留结构。
        return [_norm_deep(row) for row in d]
    return d


def proto_view(name, key="id"):
    """取一张 B 表，返回归一化视图（**只读**，进程级缓存）。

    - dict 表（如 ``activity`` / ``task``）：``{str(id): normalized_row}``
    - list[dict]（如 ``activity_card_main``）：同上，按 ``key`` 字段（默认 ``id``）索引
    - list[list] / list[scalar]（如 ``activity_blackhole_floor``）：``[row, ...]``，保留顺序
    - 缺失表：返回 ``None``（结果同样缓存）
    """
    ck = (name, key)
    if ck not in _VIEW_CACHE:
        _VIEW_CACHE[ck] = _build_view(name, key)
    return _VIEW_CACHE[ck]


# --------------------------------------------------------------------------- #
# 3. 活动类型 -> 配置表投影（覆盖优先级类型）
# --------------------------------------------------------------------------- #
# 仅登记「服务端能折算、且客户端确实会读」的类型；其余类型走 activity_single
# 既有的最小合法结构。新增类型在此登记即可获得 B 表折算能力。
# 已登记折算的活动类型（type = ActivityFrameEnum.eActivityType 数值）。
# 除「针对性折算」外，所有类型还会经过 _e_generic 通用时间填充（见 enrich_activity）。
ACTIVITY_CONFIG = {
    10:  {"tables": ["activity", "task"],
          "note": "英雄成长：questList 填真实 task id"},
    11:  {"tables": ["activity", "task"],
          "note": "英雄二期：questList 填真实 task id"},
    12:  {"tables": ["activity", "task"],
          "note": "白情：onceQuests 填真实 task id"},
    13:  {"tables": ["activity_refresh_dungeon", "activity_refresh_dungeon_dun"],
          "note": "刷新副本：dungeons 取 dun 表真实 dungeon id；expiredTm 未来化"},
    15:  {"tables": ["activity", "task"],
          "note": "任务链：onceQuests 填真实 task id"},
    17:  {"tables": ["activity_carnival"],
          "note": "狂欢节：nextExpiredTm 未来化（客户端 timer 不接受过去时间）"},
    18:  {"tables": ["activity_tiny_game_main"],
          "note": "历史小游戏：nextExpiredTm 未来化"},
    19:  {"tables": ["activity_dailychallenge"],
          "note": "每日挑战：nextUnlockRefreshTime 未来化"},
    20:  {"tables": ["activity_summer_main"],
          "note": "扇区III：quest.expiredTm + tech.nextRefreshTime 双未来化"},
    22:  {"tables": ["activity_hallowmas_main"],
          "note": "万圣节：quest.expireTm 未来化 + warChessRecord 给空结构"},
    25:  {"tables": ["activity_winter23_main"],
          "note": "冬日2023：recordSectorId 取主表 normal_sector"},
    26:  {"tables": ["activity_invitation", "activity_invitation_reward",
                     "activity_invitation_task_group"],
          "note": "邀请：questIds 取 task_group[actId] 的 player_type=1 任务组"},
    33:  {"tables": ["activity_carnival23_main"],
          "note": "嘉年华2023：recordSectorId 取主表 normal_sector"},
    36:  {"tables": ["activity_card_main", "activity_card_reward_bp"],
          "note": "委任布战主表 / BP 奖励档"},
    40:  {"tables": ["activity_anniversary_main"],
          "note": "三周年主表（子消息仅 actId）"},
    41:  {"tables": ["activity_flipcards_main", "activity_flipcards_round"],
          "note": "翻牌：round 取本活动第一轮真实轮次 id（否则牌池为空）"},
    42:  {"tables": ["activity_blackhole_main", "activity_blackhole_floor",
                     "activity_blackhole_reward"],
          "note": "质量寻测主/层/奖励：楼层数=activity_blackhole_floor 条数"},
    38:  {"tables": ["activity_explore_main", "activity_explore_fund",
                     "activity_explore_reward"],
          "note": "探索基金：funds 按 group_id 逐档建条目，位掩码全 0"},
    44:  {"tables": ["activity_return_newSystem"],
          "note": "回归新系统：modules 取 module_id（嵌套 [[{...}]] 需展平）"},
    54:  {"tables": ["activity_herolite_main", "activity_herolite_task_daily",
                     "activity_herolite_normal_dungeon"],
          "note": "英雄成长V3：服务端字段全为账号进度，已审计无缺口（空实现）"},
}


def b_coverage():
    """已登记折算的活动类型及其配置表可用性（供自检 / 报表）。"""
    rep = {}
    for typ, spec in ACTIVITY_CONFIG.items():
        rep[typ] = {
            "tables": spec["tables"],
            "available": [t for t in spec["tables"] if CT.get(t) is not None],
            "note": spec["note"],
        }
    return rep


def activity_actid_for_type(typ, default=None, require_tables=()):
    """从本地 ``activity`` 表查某活动类型的真实 activity_id（actId）。

    用于把 33742 注入里的硬编码 actId 改为配置驱动。查不到时返回 ``default``
    （保持「配置缺失=维持原状」的零回归纪律）。

    ``require_tables``：要求候选帧 id（= ``activity.activity_id``）在这些配置表里
    **都有行**，否则跳过。同一个 ``type`` 常常有多个历史实例（如 type=40 周年23
    有 40001/40002 两帧），而客户端是按 **帧 id** 去查 ``activity_general_quest_bp``
    / ``activity_monster_card`` / ``activity_hard_dungeon`` 的 —— 挑到配置残缺的
    那一帧，客户端会 `error("cant get activity_general_quest_bp config!!")`。
    所以注入 actId 时要按「配置完备」而不是「表里第一条」来选。

    选法：先按 ``require_tables`` 过滤，全部满足的优先；没有全满足的，退一步取
    「命中最多的那个」（判据可解释，避免静默挑到最差的一帧）；再没有就
    ``default``。

    ⚠️ 键是**帧 id**（``activity.id``，如 40002），不是 actId（``activity.activity_id``，
    如 2）。客户端 ``ConfigData.activity_general_quest_bp[self:GetActFrameId()]``
    取的是帧 id；两者混用会永远查不到行（2026-11-16 实测踩过）。
    """
    act = proto_view("activity") or {}
    want = tuple(t for t in (require_tables or ()) if t)
    cands = []                                    # [(命中数, actId, 帧 id)]
    for row in act.values():
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("type", -1) or -1) != typ:
                continue
            aid = row.get("activity_id")
            if aid is None:
                continue
            aid = int(aid)
        except (TypeError, ValueError):
            continue
        if not want:
            return aid
        fid = row.get("id")
        hit = 0
        for tname in want:
            tb = proto_view(tname)
            if isinstance(tb, dict):
                if str(fid) in tb:
                    hit += 1
            elif isinstance(tb, list) and any(
                    isinstance(r, dict) and str(r.get("id")) == str(fid) for r in tb):
                hit += 1
        cands.append((hit, aid, fid))
    if not cands:
        return default
    best_hit = max(h for h, _, _ in cands)
    if best_hit == 0:
        return default
    # 同分取最小的 actId（确定性；只在命中数相同才用到，不影响「配置完备优先」）
    for hit, aid, _fid in sorted(cands, key=lambda x: (-x[0], x[1])):
        if hit == best_hit:
            return aid
    return default


# --------------------------------------------------------------------------- #
# 4. 折算分发：把官方数值填入 33745 子消息
# --------------------------------------------------------------------------- #
# 真实 epoch 下限：2020-01-01。activity 主表用 0 / -1 表示「未设置 / 永久」，
# 过滤掉它们，避免把 epoch-0 注入下行时间字段（会触发 time_guard 纪律里的 UI 崩）。
_EPOCH_FLOOR = 1577836800
# 主表字段 -> 子消息候选字段名（按优先级取第一个存在的）
_TIME_MAP = [
    ("start_time",     ["startTm", "startTime"]),
    ("rewardEnd_time", ["expiredTm", "endTm", "endTime", "rewardEnd_time"]),
]


def _safe_epoch(v):
    """把主表时间值规整为合法 epoch；0 / -1 / 过小 / 非数字返回 None。"""
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return None
    if iv <= _EPOCH_FLOOR:
        return None
    return iv


def _master_row(frame_id=None, act_id=None):
    """从 activity 主表取某活动的行（含 start_time / rewardEnd_time）。"""
    act = proto_view("activity") or {}
    for key in (str(act_id), str(frame_id)):
        if key and key in act:
            return act[key]
    # 退一步：按 activity_id 扫描（act_id 可能是 int）
    if act_id is not None:
        for row in act.values():
            if isinstance(row, dict) and int(row.get("activity_id", -1) or -1) == int(act_id):
                return row
    return None


def _e_generic(sub, act_row):
    """通用折算：把主表真实开放/结束时间填进子消息的 startTm / expiredTm。

    适用于**所有**活动类型（无论是否登记针对性折算），是本轮「扩展覆盖」的主要收益。
    仅当主表值是合法正 epoch 才写，0/-1 保持不动（客户端按「未设置/永久」处理）。
    """
    if not isinstance(act_row, dict):
        return
    for src, cands in _TIME_MAP:
        val = _safe_epoch(act_row.get(src))
        if val is None:
            continue
        for cand in cands:
            f = sub.DESCRIPTOR.fields_by_name.get(cand)
            if f is None or f.message_type:
                continue
            if f.type in (f.TYPE_INT32, f.TYPE_INT64, f.TYPE_UINT32, f.TYPE_UINT64,
                          f.TYPE_SINT32, f.TYPE_SINT64, f.TYPE_FIXED32, f.TYPE_FIXED64):
                try:
                    setattr(sub, cand, val)
                except Exception:
                    pass
                break


def _fill_task_list(container, limit=16):
    """把 task 表真实 id 追加进一个 repeated int32 字段（questList / onceQuests）。"""
    tasks = proto_view("task") or {}
    n = 0
    for t in list(tasks.values()):
        if isinstance(t, dict) and t.get("id") is not None:
            try:
                container.append(int(t["id"]))
                n += 1
                if n >= limit:
                    break
            except (TypeError, ValueError):
                # F5：只吞「数值转换失败」。container.append 的其它异常
                # （AttributeError 等）不再被伪装成「这行跳过」，而是冒泡到
                # enrich_activity 的 best-effort 顶层，避免掩盖接线错误。
                continue
    return n


def enrich_activity(typ, sub, ctx=None):
    """把官方数值折算进 ``sub``（33745 的某活动子消息）。

    分两步，全部 best-effort（任一异常被吞，退化为调用方已构造的最小合法结构）：
      1. ``_e_generic`` —— 通用时间填充，覆盖**所有**含时间字段的活动类型；
      2. ``_ENRICH[typ]`` —— 针对性折算（任务链 / 楼层 / 扇区等）。

    ``ctx`` 至少含 ``frame_id`` 与 ``act_id``。
    """
    ctx = dict(ctx or {})
    if "act_row" not in ctx:
        ctx["act_row"] = _master_row(ctx.get("frame_id"), ctx.get("act_id"))
    try:
        _e_generic(sub, ctx.get("act_row"))
    except Exception:
        pass
    fn = _ENRICH.get(typ)
    if fn is None:
        return
    try:
        fn(sub, ctx)
    except Exception:
        # best-effort：折算失败不影响既有结构
        pass


def _set_map_entry(container, key, value=None):
    """在 protobuf map 容器里建/取一个条目（兼容 upb MessageMapContainer）。"""
    entry = container[key]
    if value is not None:
        for fld, val in value.items():
            try:
                setattr(entry, fld, val)
            except Exception:
                pass
    return entry


def _e_quest(sub, ctx):
    """type 15 活动任务链：startTm 由 ``_e_generic`` 通用时间填充负责（活动主表
    start_time -> sub.startTm，经 _safe_epoch 过滤 0/-1）；本函数只负责把
    onceQuests（repeated int32 任务 id 列表）填真实 task id。

    注：早先版本在此手写 startTm 填充，与 ``_e_generic`` 重复——F3 去重已删。
    """
    _fill_task_list(sub.onceQuests)


def _e_blackhole(sub, ctx):
    """type 42 质量寻测：楼层数=activity_blackhole_floor 真实条数；每层的
    floorId/level 用真实索引填充（highScore/isReset 等进度项置 0）。"""
    floors = CT.get("activity_blackhole_floor") or []
    if not isinstance(floors, list):
        return
    for i, _ in enumerate(floors, 1):
        _set_map_entry(sub.blackHoleDatas, i,
                       {"floorId": i, "floorLevel": 1,
                        "highScore": 0, "isReset": 0, "niceTime": 0})
    sub.currentFloor = 1


def _e_card(sub, ctx):
    """type 36 委任布战：BP 奖励档存在即有奖励档（activity_card_reward_bp 条数）。
    结构（storage / rankRoundData）由 activity_single._fill_cardset 负责，
    这里只补 config 派生的最小标记。"""
    bp = proto_view("activity_card_reward_bp") or {}
    if bp:
        try:
            sub.bp.level = 1
        except Exception:
            pass


def _e_record_sector(sub, ctx, main_table):
    """把某活动主表（如 ``activity_winter23_main`` / ``activity_carnival23_main``）里
    的 ``normal_sector`` 真实值写进 ``sub.recordSectorId``。type 25 / 33 共用此函数，
    避免两版近 100% 重复（F4 去重）。无 ``normal_sector`` 时不动，维持调用方已构造结构。"""
    main = proto_view(main_table) or {}
    for row in main.values():
        if isinstance(row, dict) and row.get("normal_sector"):
            try:
                sub.recordSectorId = int(row["normal_sector"])
                return
            except (TypeError, ValueError):
                continue


def _e_winter23(sub, ctx):
    """type 25 冬日2023：recordSectorId 取主表 normal_sector（共用 ``_e_record_sector``）。

    ★ ``bird`` 必须是**存在的空实例**（同 type 59 reinforceCard，2026-11-18）：
    `Game.ActivityWinter23.Data.ActivityWinter23Data:InitWinter23Data` 第 25-27 行
    无条件索引 ``msg.bird.highestScore`` / ``msg.bird.joinRewards``，xLua protobuf
    对未设置的 submessage 返回 nil → `attempt to index a nil value` 直接从
    InitWinter23Data 中断，后续 RecordSector / 科技树 / 每日任务刷新全丢。
    配置表 activity_winter23_main 无 bird 真值（highestScore/joinRewards 是账号
    进度，属 account-state），故只补空实例让索引合法；0/false 即「没打过」
    的正确语义，不编造数值。bird 子字段 birdId/day/highestScore/joinRewards
    均为标量或 map，空实例下客户端所有读取都合法。
    """
    _e_record_sector(sub, ctx, "activity_winter23_main")
    sub.bird.SetInParent()


def _e_carnival23(sub, ctx):
    """type 33 嘉年华2023：recordSectorId 取主表 normal_sector（共用 ``_e_record_sector``）。"""
    _e_record_sector(sub, ctx, "activity_carnival23_main")


def _e_sectorhero(sub, ctx):
    """type 10 / 11 英雄成长：questList 是 repeated int32（任务 id 列表），
    填真实 task id，让客户端读到「有任务可接」。"""
    _fill_task_list(sub.questList)


def _e_valentine(sub, ctx):
    """type 12 白情：onceQuests 是 repeated int32（任务 id 列表），填真实 task id。"""
    _fill_task_list(sub.onceQuests)


# 客户端会对「过期时间」注册一次性回调，且**不做** ``time > now`` 前置判断：
#   ActRefreshDunController:UpdataSingleRefreshDunActivity
#     -> ActivityFrameController:AddActivityDataUpdateTimeListen(frameId, expiredTm + 1, cb)
#     -> if time <= PlayerDataCenter.timestamp then error(" time is error ...")
# 所以 expiredTm 由服务端下发时**必须**是未来时间；填配置表里的历史 rewardEnd_time
# 会直接把每次进页变成一条 LUA Error（PITFALLS 时间纪律同源问题）。
_FUTURE_WINDOW = 7 * 24 * 3600      # 7 天，足够覆盖一次调试窗口


def _future_epoch():
    """返回一个「未来」epoch，供客户端注册过期回调用；永不返回历史时间。"""
    return int(time.time()) + _FUTURE_WINDOW


def _e_refreshdun(sub, ctx):
    """type 13 刷新副本：``dungeons`` 填配置里的真实副本 id + expiredTm 未来化。

    * ``dungeons{dungoenId,completed}``：id 取自 ``activity_refresh_dungeon_dun``
      的 ``dungeon`` 列（按 ``activity_id`` 过滤；同 id 多难度只留一条以免重复）。
    * ``completed`` 一律 0 —— 那是账号进度，首次进入本来就没打过。
    * ``expiredTm`` 必须覆盖成未来时间（见 ``_FUTURE_WINDOW`` 注释），且要在
      ``_e_generic`` 之后执行才能盖掉它填进来的历史 ``rewardEnd_time``。
    """
    rows = proto_view("activity_refresh_dungeon_dun") or {}
    if isinstance(rows, list):
        rows = {str(i): r for i, r in enumerate(rows)}
    try:
        act_id = int(ctx.get("act_id") or 0)
    except (TypeError, ValueError):
        act_id = 0
    seen = set()
    for row in rows.values():
        if not isinstance(row, dict):
            continue
        if act_id and int(row.get("activity_id") or -1) != act_id:
            continue
        did = row.get("dungeon")
        if not did:
            continue
        try:
            did = int(did)
        except (TypeError, ValueError):
            continue
        if did in seen:
            continue
        seen.add(did)
        e = sub.dungeons.add()
        e.dungoenId = did
        e.completed = 0
    if seen:
        f = sub.DESCRIPTOR.fields_by_name.get("expiredTm")
        if f is not None and not f.message_type:
            try:
                sub.expiredTm = _future_epoch()
            except Exception:
                pass


def _e_explorefund(sub, ctx):
    """type 38 探索基金：``funds`` 每档一条，位掩码全 0。

    客户端 ``ActivityExplorationFundData``：
      - ``_funds = msg.funds``，按 ``msgFund.id`` 建单基金数据；
      - ``_rewardCfgs = ConfigData.activity_explore_reward[id]``（本地表，不依赖服务端）；
      - ``GetNeedHideExplorationFund()`` 在 ``funds`` 为空时返回 **true**，会把整个
        活动 ``HideActivityByExtraLogic`` 隐藏掉 —— 所以「给空 funds」比不给还糟。
    ``rewardMask`` / ``seniorRewardMask`` 是 ``1 << order`` 位掩码，全 0 表示一档未领，
    对应 ``_isFundOver=false``（活动保持可见、奖励显示可领取）。
    只填 ``activity_explore_fund`` 里真实存在的 fund_id：客户端按 id 取
    ``activity_explore_fund[id]`` 算价格，表里没有的 id 会拿到 nil。
    """
    catalog = proto_view("activity_explore_fund", key="fund_id") or {}
    known = set()
    for k, row in (catalog.items() if isinstance(catalog, dict) else []):
        try:
            known.add(int(k))
        except (TypeError, ValueError):
            if isinstance(row, dict) and row.get("fund_id"):
                try:
                    known.add(int(row["fund_id"]))
                except (TypeError, ValueError):
                    pass
    ids = []
    main = proto_view("activity_explore_main") or {}
    if isinstance(main, dict):
        for row in main.values():
            if isinstance(row, dict) and isinstance(row.get("group_id"), list):
                for x in row["group_id"]:
                    try:
                        ids.append(int(x))
                    except (TypeError, ValueError):
                        continue
                break
    if not ids:
        ids = sorted(known)
    for fid in ids:
        if known and fid not in known:
            continue
        e = sub.funds.add()
        e.id = fid
        e.rewardMask = 0
        e.seniorRewardMask = 0
        e.unlockSenior = 0


def _e_comebacknew(sub, ctx):
    """type 44 老玩家回归新系统：``modules`` 按 ``activity_return_newSystem`` 的
    真实 ``module_id`` 建条目。

    该表是**嵌套结构**：``[[{module_id=1,...},{module_id=2,...}, ...]]``（外层 1 行）。
    客户端 ``ActivityComebackController:AddComebackNewSystem`` 只用 ``module.questIds``
    做任务红点，``questIds`` 留空只是「没有红点」，不会崩；模块卡片标题/图仍由本地
    配置渲染。故这里只保证 ``moduleId`` 覆盖全。
    """
    table = CT.get("activity_return_newSystem")
    mods = []
    if isinstance(table, list):
        for blk in table:
            if isinstance(blk, list):
                mods.extend(r for r in blk if isinstance(r, dict))
            elif isinstance(blk, dict):
                mods.append(blk)
    seen = set()
    for r in mods:
        mid = r.get("module_id")
        if not mid:
            continue
        try:
            mid = int(mid)
        except (TypeError, ValueError):
            continue
        if mid in seen:
            continue
        seen.add(mid)
        e = sub.modules.add()
        e.moduleId = mid


def _e_invitation(sub, ctx):
    """type 26 邀请：``questIds`` 取 ``activity_invitation_task_group[actId]`` 里
    ``player_type=1``（CommonUser）的任务组。

    客户端链路（``Game.ActivityInvitation.Data.ActivityInvitationData.lua``）：
      - ``InitInvitationData`` 读本地表 ``activity_invitation`` / ``_reward`` /
        ``_task_group``（按 actId 位置索引，表长 6 覆盖 actId 1..6）；
      - ``UpdataInvitationData -> UpdateInvitationTask(msg.questIds)``，对每个 id
        调 ``PlayerDataCenter.allTaskData:GetTaskDataById(id, true)`` —— 第二参 true
        表示「玩家没有该任务时用 ``ConfigData.task[id]`` 建一条已接取任务」，
        所以 id 必须真实存在于 ``task`` 表，否则 ``CreatePickedTaskData(nil)`` 崩。

    ``invitationCode`` / ``invitees`` / ``rewardMask`` / ``pickReward`` / ``isReturnUser``
    / ``isNewUser`` / ``inviteer`` / ``loginCnt`` / ``canJoin`` 全是**账号态**：单机环境
    没有真实邀请关系，保持默认（空/0/false）即「未邀请过任何人」，不编造。

    ``_UserType`` 默认 ``CommonUser``（两个 bool 都是 false），故只取 player_type=1；
    player_type 2/3 分别是 ReturnUser / NewUser 的任务组，单机不启用。
    ``activity_invitation_task_group`` 缺 actId=1（26001，2023-03 首期无任务组），
    该帧保持空 questIds（客户端 ``UpdateInvitationTask(nil)`` 直接 return，安全）。
    """
    groups = CT.get("activity_invitation_task_group")
    if not isinstance(groups, dict):
        return
    try:
        act_id = int(ctx.get("act_id") or 0)
    except (TypeError, ValueError):
        return
    rows = groups.get(str(act_id))
    if rows is None:
        rows = groups.get(act_id)
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("player_type") or 0) != 1:
                continue
        except (TypeError, ValueError):
            continue
        for tid in (row.get("task_group") or []):
            try:
                sub.questIds.append(int(tid))
            except (TypeError, ValueError):
                continue
        return


def _set_future(sub, names):
    """把子消息里的**刷新时间**字段覆盖成未来 epoch，返回命中的字段名（无则 None）。

    这些字段的共同点：客户端拿去 ``AddActivityDataUpdateTimeListen(fid, tm + 1, cb)``
    注册一次性回调，而该函数开头就是 ``if time <= timestamp then error(" time is
    error")``（``ActivityFrameController.lua:787``）。空壳下发时字段为 0，+1 = 1970，
    点一次卡片就是一条 LUA Error —— 所以必须未来化，理由同 ``_e_refreshdun``。
    """
    for name in names:
        f = sub.DESCRIPTOR.fields_by_name.get(name)
        if f is None or f.message_type:
            continue
        try:
            setattr(sub, name, _future_epoch())
            return name
        except Exception:
            continue
    return None


def _e_carnival(sub, ctx):
    """type 17 狂欢节：``nextExpiredTm`` 未来化。

    ``ActivityCarnivalController:AddCarnivalAct`` 无条件执行
    ``AddActivityDataUpdateTimeListen(frameId, data:GetCarnivalTaskNextTm() + 1, cb)``，
    而 ``_questNextRefreshTm = msg.nextExpiredTm``（``__UpdateTask``）。空壳 -> 0 -> 1970
    -> 必报 ``time is error``。其余字段（level/exp/quests/tech/dungeonFrame）都是账号
    进度，空即「一级没升、一关没打」，不编造。
    """
    _set_future(sub, ("nextExpiredTm",))


def _e_dailychallenge(sub, ctx):
    """type 19 每日挑战：``nextUnlockRefreshTime`` 未来化。

    同源陷阱：``ActivityDailyChallengeController`` 用 ``GetADCKeyItemRecure() + 1``
    注册回调，取值就是 ``msg.nextUnlockRefreshTime``。其余（dungeonPoint / rewardGotPoint
    / maxDamage）是账号进度。
    """
    _set_future(sub, ("nextUnlockRefreshTime",))


def _e_tinygame(sub, ctx):
    """type 18 历史小游戏：``nextExpiredTm`` 未来化。

    ``ActivityHistoryTinyGameController:UpdataSingleActivity`` 用
    ``GetTinyGameNextTm() + 1`` 注册回调，取值即 ``msg.nextExpiredTm``。
    """
    _set_future(sub, ("nextExpiredTm",))


def _e_halloween(sub, ctx):
    """type 22 万圣节：``quest.expireTm`` 未来化 + ``warChessRecord`` 存在性。

    ``ActivityHallowmasData:__UpdateHallowmas`` 里两处**无条件**索引：
      - ``self._taskRefTimes = msg.quest.refreshCnt`` / ``self._expiredTm = msg.quest.expireTm``
        -> ``quest`` 未设置时 Lua 侧是 nil，直接 ``attempt to index a nil value``；
      - ``GetHallowmasWarChessRecord().difficultyRecord`` 也直接索引 ``_warChessRecord``。
    故 ``quest`` 必须存在且 ``expireTm`` 未来（``AddHallowmas`` 用
    ``max(expireTm, 主表 task_time) + 1`` 注册回调，主表 task_time 是 2023 历史值）。
    ``warChessRecord`` 只做 ``SetInParent()`` 给个空结构，不填任何战绩。
    """
    try:
        sub.quest.expireTm = _future_epoch()
    except Exception:
        pass
    try:
        sub.warChessRecord.SetInParent()
    except Exception:
        pass


def _e_sector3(sub, ctx):
    """type 20 扇区III（协议名 activitySummer2022）：``quest.expiredTm`` 与
    ``tech.nextRefreshTime`` 同时未来化。

    ``ActivitySectorIIIData:UpdateSectorIIIData`` 无条件读 ``msg.quest.ids /
    expiredTm / refreshCnt`` 与 ``msg.tech.nextRefreshTime``（quest/tech 未设置时
    Lua 侧 nil 直接崩）；``ActivitySectorIIIController:UpdateSectorIIIAct`` 再取
    ``min(tech.nextRefreshTime, quest.expiredTm) + 1`` 注册回调 —— 两者任一为 0，
    min 就是 0，1970 必报 ``time is error``。故两个时间都要给未来值。
    任务 id（quest.ids）是账号进度，保持空。
    """
    f = _future_epoch()
    try:
        sub.quest.expiredTm = f
    except Exception:
        pass
    try:
        sub.tech.nextRefreshTime = f
    except Exception:
        pass


def _e_flipcards(sub, ctx):
    """type 41 翻牌：``round`` 填本活动第一轮的真实轮次 id。

    ``ActivityFlipCardData:InitFlipCardData`` 用 ``msg.round`` 调
    ``SetFlipChooseNewRound -> GetFlipPoolRewardCount(_roundCfg[round])``：轮次 id 对
    不上配置时该函数返回 0，``_rewardGets`` 就是空表 —— 页面能开但**一张牌都没有**。
    ``activity_flipcards_round`` 是**按 actId 位置索引的嵌套表** ``[[{...}, ...], ...]``，
    外层第 N 项对应 actId=N。``record``（已翻记录）是账号进度，保持空。
    """
    table = CT.get("activity_flipcards_round")
    if not isinstance(table, list):
        return
    try:
        act_id = int(ctx.get("act_id") or 0)
    except (TypeError, ValueError):
        act_id = 0
    rounds = None
    if act_id and 0 < act_id <= len(table):
        rounds = table[act_id - 1]
    if not isinstance(rounds, list):
        for blk in table:
            if isinstance(blk, list) and blk:
                rounds = blk
                break
    if not isinstance(rounds, list) or not rounds:
        return
    for row in rounds:
        if not isinstance(row, dict):
            continue
        rid = row.get("round") or row.get("id")
        try:
            sub.round = int(rid)
            return
        except (TypeError, ValueError):
            continue


def _e_anniv24(sub, ctx):
    """type 59 周年24：``reinforceCard`` 必须是**存在的空实例**，不能留 nil。

    `Game.ActivityAnniversary24.Data.ActAnniversary24Data:UpdateAnniversary24Data`
    第 35 行是无保护的嵌套索引：

        if msg.reinforceCard.factorUpdate ~= nil then

    xLua 的 protobuf 对**未设置**的 submessage 返回 nil（不是空 table），
    所以只下发 actId 时这一行就是 `attempt to index a nil value`，
    ``InitActData`` 从这行中断 —— 后面的 ``highExploration`` / ``getLenReward`` /
    ``recordSectorId`` 全部丢失，入口红点与探索进度都读不到。

    补空实例是零风险：`ReinforceCardDataAll:InitRfCardDataAll` 开头就有
    ``if msg == nil then return``，而客户端所有 ``highExploration.xxx`` 读取
    都写成 ``if self.highExploration == nil or ... then``（378-399 行实证），
    故空 message 与 nil 在数据层等价，唯一区别就是那个未加保护的索引点。

    ``misc`` / ``highExploration`` 不在这里补：全库无 ``msg.misc`` 读取点，
    而 ``highExploration`` 的赋值（``self.highExploration = msg.highExploration``）
    允许 nil。只补**有证据会崩**的那一个，避免滥发字段改变字节形状。
    """
    sub.reinforceCard.SetInParent()


def _e_collectfortune(sub, ctx):
    """type 50 集福：``poolId`` 必须是**有效奖池下标**，留 0 会让 UI 崩。

    `UINActivityCollectFortuneLotteryNode:OnShow`（第 57-59 行，反编译源码）：

        local poolId = self._actData:GetActCollectFortunePoolId()
        local toggleItem = self._toggleItemList[poolId]
        toggleItem:SetToggleItemIsSelected(true)      -- poolId=0 ⇒ nil 索引

    而 ``GetActCollectFortunePoolId`` 原样返回 ``InitCollectFortuneData`` 存下的
    ``msg.poolId``（``ActivityCollectFortuneData:8`` / ``:61``），中间没有任何
    「0 表示未选择」的兜底。离线首进该活动时 account 记录为空，服务端若不下发
    poolId 就是 0 —— 这一帧点进去必崩在 ``SetToggleItemIsSelected``。

    官方线上此时 poolId 是 1（第一个池），不是 0：``activity_collectfortune_trad_item``
    第 1 组给出 ``pool_id = 1 / 2`` 两档，``_toggleItemList`` 也按 tradCfg 顺序
    1..N 建，故取配置里**最小的 pool_id**（真值，不硬编码）。无配置时不填，
    保持 0 —— 那种情况下 UI 早在 ``mainCfg == nil`` 处 error 退出了。

    其余字段不补：``rewardGot`` 是 map（空即「没领过任何奖」，正确语义），
    ``InitCollectFortuneItemRevert`` 对 ``activity_general_gift_item`` 缺失有
    ``if self._generalGiftCfg == nil then return`` 保护（:30-32）。
    """
    groups = proto_view("activity_collectfortune_trad_item") or []
    if isinstance(groups, dict):
        groups = list(groups.values())
    try:
        act_id = int(ctx.get("act_id") or 0)
    except (TypeError, ValueError):
        act_id = 0
    pool_ids = []
    for grp in groups:
        if not isinstance(grp, list):
            continue
        for row in grp:
            if not isinstance(row, dict):
                continue
            try:
                rid = int(row.get("id"))
            except (TypeError, ValueError):
                rid = None
            if act_id and rid is not None and rid != act_id:
                continue
            try:
                pool_ids.append(int(row.get("pool_id")))
            except (TypeError, ValueError):
                continue
    if pool_ids:
        sub.poolId = min(pool_ids)


_ENRICH = {
    10: _e_sectorhero,
    11: _e_sectorhero,
    12: _e_valentine,
    13: _e_refreshdun,
    15: _e_quest,
    17: _e_carnival,
    18: _e_tinygame,
    19: _e_dailychallenge,
    20: _e_sector3,
    22: _e_halloween,
    25: _e_winter23,
    26: _e_invitation,
    33: _e_carnival23,
    36: _e_card,
    38: _e_explorefund,
    40: lambda s, c: None,   # 子消息仅 actId，无 config 派生字段
    41: _e_flipcards,
    42: _e_blackhole,
    44: _e_comebacknew,
    # type 54 英雄成长V3：服务端 4 个字段全是账号进度，无配置可折算。
    #   ``costNum`` —— 客户端只在 ``RefreshHeroGrowV3Data`` 里赋值（
    #     ``self._costNum = msg.costNum``），全库再无读取点（grep 实证 1 处），
    #     故缺省合法。
    #   ``dailyTaskFullReward`` / ``FinishedDailyTask`` / ``tokenRewardLevel`` ——
    #     三个 repeated 都是「已满/已完成/已领档位」，离线首进本来就该全空；
    #     客户端对它们只做 ``ipairs`` 建 dic，空即「一项没达成」（正确语义）。
    #   进 UI 的判据 ``IsActivityRunning()`` 走 ``actInfo:IsInRuningState()``，
    #     读的是 33702 帧状态（已永久开放），**不读**本地表时间。
    #   故登记空实现，把「已审计、确认无缺口」这件事固化下来（同 type 40）。
    54: lambda s, c: None,

    # ---- 2026-11-16：33745 剩余 14 帧的定性（原 status=pending）----
    # 共同结论：**只下发 actId 是合法的**，不需要补数据。逐条判据如下，
    # 三条都成立才算「无缺口」，任何一条不成立就不能登记空实现。
    #   ① 客户端不注册 AddActivityDataUpdateTimeListen（无 ``time is error``
    #      风险）。这 11 个类型全库 grep 无命中。
    #   ② 配置表按 actId 有行（能建 Data，静态部分由本地配置渲染）：
    #      activity_season_main[1] / activity_lucky_raffle_main[1] /
    #      activity_23steinsgate_main[1] / activity_collectfortune_main[1] /
    #      activity_treasurehunt_main[1] / activity_carnival24_main[1] /
    #      activity_bond_main[1] / delivery_activity_main[1] /
    #      activity_anniversary24_main[1] 全部存在。
    #   ③ 剩余字段要么是 map（客户端一律 pairs 遍历，空即「没有记录」），
    #      要么是标量账号进度（0 就是「没打过」），没有无保护的嵌套 message
    #      索引 —— 两个例外：type 59 的 reinforceCard（见 _e_anniv24）、
    #      type 50 的 poolId（见 _e_collectfortune）。
    # 日常任务那一路（31/45/51/56/59 都调 __InitDailyTaskData）已由
    # nc_time_patch._inject_general_tasks 通过 33742 下发未来 nextRefreshTime
    # 覆盖（activity_general_daily_task 的 17 帧含 31001/45001/51001/56001/59001）。
    31: lambda s, c: None,   # Season：tech 只由 _mainCfg.tech_id 建树，不读 msg.tech
    34: lambda s, c: None,   # LuckyRaffle：vote 是 map
    45: lambda s, c: None,   # SteinsGate：highestScore 是 map
    49: lambda s, c: None,   # DrawLottery：stagesPicked 是标量
    50: _e_collectfortune,   # CollectFortune：poolId=0 会让集福页 nil 索引崩
    51: lambda s, c: None,   # TreasureHunt：hunted/nextFreshTm 是标量
    53: lambda s, c: None,   # SoundPlayMiniGame：33745 里无人消费该字段（只有 single 回调读）
    55: lambda s, c: None,   # SignInLiveStream：actLongId 由 activity_single 直接赋值，无配置可折算
    56: lambda s, c: None,   # Carnival24：cur 有 nil 保护，stages 是 map
    57: lambda s, c: None,   # Bond：bondStageGroup 是 map
    58: lambda s, c: None,   # DeliverySimulator：highestScore 是 map
    59: _e_anniv24,           # Anniv24：reinforceCard 被无保护索引 —— 必须补空实例
    60: lambda s, c: None,   # Brotato：同 53
}
