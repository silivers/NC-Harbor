#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索类 7 条协议缺口：会话真值 + 诚实应答（2026-11-21，2026-11-23 补 30313）。

覆盖 28 条真该补里的探索 6 条（三组 Explore 调研定性为「能补」）+ 后续发现的
局内换阵 30313：

====================  ================================  ============================
CS                    SC                                 关键约束
====================  ================================  ============================
30335 BATTLE_Focus    30336 {ret, value}                 value=0 安全（回调只判 ~=0）
30325 BATTLE_Restart  30326 {ret, data}                  **data 必须非空**，否则 wait 卡死
30331 BATTLE_Ambush   30332 {ret,diff,alg,seed}          ret=0 + 确定性 seed（server-gen），不构造 diff
30423 RECON_Fusion    30424 {ret, alg}                   alg=0（proto3 省略）→ 走通用成功提示
30425 RECON_Reconst.  30426 {ret, alg}                   同上；**不能回显 algId**（item 表可能没有）
30483 SnapshotRollback 30484 {ret, detail}               **detail 必须完整**，空 detail 必崩
30804 HERO_Formation  30805 {ret, data[], epRoleStc,..}  空数组＋基线角色，禁编造 uid
30313 FreshFromation  30314 {ret}                        落盘局内站位，回包只判 ret
====================  ================================  ============================

## 为什么这 6 条能补（PITFALLS BF 三层判定）

1. **客户端会发**：client_reach 实测每条都有 send 函数 + 调用点（UI=1 或 0）。
2. **补了不崩**：逐条读过 completion 回调；上面「关键约束」列是逐条核过的崩溃边界。
   其中 30483 / 30325 是「空包会崩/卡死」——属于**必须补**的安全项，不是可选优化。
3. **本服有真值**：
   - 30335/30325/30423/30425 是客户端权威操作，服务端只须确认（value=0 / 空 data
     / alg 省略），**不编造**战斗结果；
   - 30483 复用 `server/data/exploration_base.json` 的 11 段 detail（官服 2026-11-12
     抓包真值）+ `expl_session.json` 的会话 map/grid/events，与 30312 详情同源；
   -     30804 用同一份基线兜底；有 30301 开局编队 + 10005 真实英雄时，
    由 `expl_formation` 覆盖 epRoleStc/epRoleDyc/data，不再固定回 1068。
     三级索引 `epRoleDyc.role.role[uid]` 只在 `pairs(data)` 非空时触发，故 data 留空。

## 有意不做（诚实边界）

- 30331 Ambush 已按 server-generated 真值离线接入：`alg=0`（proto3 默认安全）、
  `seed` 由请求 position/data 确定性合成（可复现、不掷真随机、不发资源）；
  30403 / 30415 / 30419 仍需官服抓包定 wait-data 形状与位打包语义，
  本服无真值 → 登记边界，不硬编。35008 排行榜同样需抓包（本模块不接管）。
- 30483 的 detail 只回基线 + 局内会话真值，**不编造** NPC 名/其他玩家数据。

⚠️ 这些 SC 一律**不构造 syncUpdateDiff**（`_clear_sync_diff` 会自动清空；
   业务字段 value/data/alg/detail 不在清理范围），因此无需登记 DIFF_KEEP_CMDS。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import json  # noqa: E402
import time  # noqa: E402
from google.protobuf import json_format  # noqa: E402

import exploration as explr  # noqa: E402
import expl_formation  # noqa: E402  30312/30805 真实编队回灌
from nc_registry import REG  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_NAME = "expl_session"

# CS -> (语义名, 配对 SC, 处理器)
SPECS = {
    30325: ("battle_restart", 30326),
    30331: ("battle_ambush", 30332),
    30335: ("battle_focus", 30336),
    30423: ("reconstitution_fusion", 30424),
    30425: ("reconstitution_reconstitution", 30426),
    30483: ("snapshot_rollback", 30484),
    30804: ("hero_formation_detail", 30805),
    30313: ("battle_fresh_formation", 30314),
}


# ---------------------------------------------------------------- 会话真值
def _session(ctx):
    """取当前账号的探索会话（与 30312 详情/feature_expl_events 同一份盘）。

    2026-11-24 真机回归发现：旧版用 `ctx.writers.dir`，但 FeatureContext
    只有 `store`、没有 `writers`；AttributeError 被 except 吞后 path=None，
    ExplorationState 落到 server/expl_session.json 默认路径 —— 跨账号写。
    改为统一从 `ctx.store.dir` 派生（与 feature_expl_events._session 一致）。
    """
    path = None
    store = getattr(ctx, "store", None)
    wd = getattr(store, "dir", None)
    if wd:
        path = os.path.join(wd, "expl_session.json")
    return explr.ExplorationState.load(session_path=path)


def _detail_body(ctx):
    """构造完整 ExplorationDetail（官服基线 + 本地会话覆盖）。

    与 `nc_handlers._exploration_detail` 同构，但**不要求 started=True** ——
    30483 回滚即使在未开局时也要给客户端一份可安全索引的 detail。
    """
    with open(os.path.join(os.path.dirname(__file__), "data",
                           "exploration_base.json"), encoding="utf-8") as f:
        base = json.load(f)["detail"]
    det = {k: v for k, v in base.items()}
    expl = _session(ctx)
    if getattr(expl, "map_json", None):
        det["epMap"] = expl.map_json
    if getattr(expl, "grid_json", None):
        det["epGrid"] = expl.grid_json
    try:
        det["epOp"] = expl._op(expl.cur_pos)
    except Exception:
        pass
    try:
        import feature_expl_events as FEE
        det.update(FEE.detail_overlay(getattr(expl, "events", {})))
    except Exception:
        pass
    # 与 nc_handlers._exploration_detail 同源：玩家编队优先于官服单角色基线。
    expl_formation.overlay_detail(
        ctx, det, expl_formation.formation_id_from_start(expl), session=expl)
    return det


# ---------------------------------------------------------------- 各条处理
def _ack(ctx, cs, sc, fill=None):
    """统一构造 SC（ret=0 + 可选业务字段），不置任何 diff flag。"""
    data, _ = Response.build(sc, fill=fill)
    if data is None:
        return None
    return [ctx.emit(sc, data, "expl_gaps:%s" % cs)]


def _battle_focus(ctx, cs, payload, sc):
    # 回调只判 `value ~= 0`：0 = 无伏击/无潜行，安全默认。
    return _ack(ctx, cs, sc, lambda m: setattr(m, "value", 0))


def _battle_restart(ctx, cs, payload, sc):
    # ⚠️ SC handler 只在 `msg.data ~= nil` 时 AddWaitData；不填 data = wait 永不触发。
    # 填空 RestartBattleData 让客户端走默认重开（无战斗结算真值，不编造）。
    def _fill(m):
        m.data.SetInParent()
    return _ack(ctx, cs, sc, _fill)


def _battle_ambush(ctx, cs, payload, sc):
    """30332：ret=0 + server-gen 确定性 alg/seed，不构造 diff。

    alg 保持 proto3 默认 0（与其他 SC 一致的安全值）；seed 由请求
    position/data 确定性合成，同一请求必得同一 seed（可复现、不掷真随机），
    **不编造战斗结果/奖励**。客户端 SC handler 只 HandleDiff(nil)+AddWaitData；
    不构造 syncUpdateDiff，故无需登记 DIFF_KEEP_CMDS。
    """
    req = decode_req(cs, payload)
    position = int(getattr(req, "position", 0) or 0) if req is not None else 0
    mix = 0
    data = getattr(req, "data", None)  # protobuf map<int32,int32>
    if data is not None:
        for k, v in data.items():
            mix = (mix * 131 + int(k) * 7 + int(v)) & 0xFFFFFFFF
    seed = ((position * 1000003) ^ (mix * 7919) ^ 0x5A17) & 0x7FFFFFFF

    def _fill(m):
        m.alg = 0
        m.seed = seed

    return _ack(ctx, cs, sc, fill=_fill)


def _recon_fusion(ctx, cs, payload, sc):
    # alg=0 → proto3 不序列化 → 客户端 msg.alg=nil → 走通用成功提示（安全）。
    # 绝不能回显请求里的 algId：客户端会 `ConfigData.item[algId].name`，
    # 若该 id 不在 item 表就崩（Explore-1 实证）。
    return _ack(ctx, cs, sc)


def _recon_reconstitution(ctx, cs, payload, sc):
    return _recon_fusion(ctx, cs, payload, sc)


def _snapshot_rollback(ctx, cs, payload, sc):
    # 必须与 30312 同源的完整 detail；空 detail(1a00) 会让 OnRestartEpFloor
    # 在 msg.epMap.dungeonId 无保护索引处必崩。
    det = _detail_body(ctx)
    fq = REG.fq_of(sc)
    body = {"detail": det}
    cls = REG.msg_class(fq)
    if cls is None:
        return None
    m = cls()
    try:
        json_format.ParseDict(body, m, ignore_unknown_fields=True)
    except Exception as e:
        print("[!] 30484 detail 构造失败: %s" % e)
        return None
    return [ctx.emit(sc, m.SerializeToString(), "expl_gaps:30483")]


def _battle_fresh_formation(ctx, cs, payload, sc):
    """30313：把局内调整后的站位落进会话，回 ret=0 空包。

    客户端 `ExplorationBattleCtrl:ReqBattleFreshFormation` 每场战斗结束后上行
    `data = {heroUid: pos}`（pos 由 `BattleUtil.XYCoord2Pos(x, y)` 得出），
    `SC_EXPLORATION_FreshFromation` 只做 `HandleDiff` + 判 ret —— 回包不需要
    任何业务字段，**响应的价值全在落盘**：下次 30312/30805 重建 epRoleStc
    时按这份站位覆盖 `dync.formationIdx`，局内摆的阵型才不会回退。

    无 data（空上行）时不覆盖已有站位，避免一次空包清掉玩家阵型。
    """
    req = decode_req(cs, payload)
    data = getattr(req, "data", None) if req is not None else None
    expl = _session(ctx)
    changed = False
    try:
        changed = expl_formation.remember_positions(expl, dict(data or {}))
    except Exception as e:
        print("[!] 30313 站位解析失败: %s" % e)
    if changed:
        try:
            expl.dump()
        except Exception as e:
            print("[!] 30313 站位落盘失败: %s" % e)
            changed = False
    if not changed:
        ctx.log("[探索] 30313 站位无变化（%d 项）" % len(data or {}))
    return _ack(ctx, cs, sc)


def _hero_formation_detail(ctx, cs, payload, sc):
    # 无开局编队真值时 data 留空 + 基线角色（客户端 objList 守卫安全）；
    # 有真值时必须把 data/epRoleStc/epRoleDyc 一起覆盖成玩家队伍，否则
    # `EpFormationSaveData.CreateFmtSvDataByMsg` 按 data[fmtIdx]=uid 取到的
    # 还是官服抓包的 1068（晨曦）。
    with open(os.path.join(os.path.dirname(__file__), "data",
                           "exploration_base.json"), encoding="utf-8") as f:
        det = json.load(f)["detail"]
    body = {
        "epRoleStc": det.get("epRoleStc", {}),
        "epRoleDyc": det.get("epRoleDyc", {}),
    }
    expl = _session(ctx)
    expl_formation.overlay_formation_detail(
        ctx, body, expl_formation.formation_id_from_start(expl), session=expl)
    fq = REG.fq_of(sc)
    cls = REG.msg_class(fq)
    if cls is None:
        return None
    m = cls()
    try:
        json_format.ParseDict(body, m, ignore_unknown_fields=True)
    except Exception as e:
        print("[!] 30805 阵容构造失败: %s" % e)
        return None
    return [ctx.emit(sc, m.SerializeToString(), "expl_gaps:30804")]


_HANDLERS = {
    "battle_focus": _battle_focus,
    "battle_restart": _battle_restart,
    "battle_ambush": _battle_ambush,
    "reconstitution_fusion": _recon_fusion,
    "reconstitution_reconstitution": _recon_reconstitution,
    "snapshot_rollback": _snapshot_rollback,
    "hero_formation_detail": _hero_formation_detail,
    "battle_fresh_formation": _battle_fresh_formation,
}


def handle(ctx, cs_cmd, payload):
    spec = SPECS.get(int(cs_cmd))
    if spec is None:
        return None
    name, sc = spec
    return _HANDLERS[name](ctx, cs_cmd, payload, sc)


def register_all(verbose=False):
    n = 0
    for cs, (name, sc) in sorted(SPECS.items()):
        if REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(
            "expl_gaps_%s" % name, [cs], STATE_NAME, "P1", handle,
            shape_from="official_20261112_1828:ExplorationDetail + "
                       "client BF guards (objList/if msg.x ~= nil)"))
        n += 1
    if verbose:
        print("[*] 探索缺口已登记 %d 条 CS" % n)
    return n
