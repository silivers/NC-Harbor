#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索局内 15 条 GAP_ACK 缺口：真实状态机 + 落盘 + 30312 详情回放。

官服 2026-11-15 抓包真值（official_20261115_0952）：
  这些 CS 的 SC 一律带 `syncUpdateDiff{flag[7], exploration.*}`，其中
  epOp / epGrid / epBackpack / epBuff / epClock / epCommon / epRoleDyc 是局内会话
  状态；部分还带 flag[18] alg.diff。此前本地只回「确认应答」= 零状态写入，
  重连后客户端拉 30312 Detail 拿到的还是基线 → 视觉回退。

本模块的做法（诚实边界，见 边界说明）：
  * 状态落进**同一份** `expl_session.json`（ExplorationState.events），不另建
    文件，避免与 cur_pos/path/walked 双份串档；
  * 只持久化「请求里真实给出的值 + 会话真值」——position/idx/algId/id/param/
    level、选择/锁定/刷新/出售/升级/超频/退出的语义结果、当前位置与路径；
    **不编造**物品 id、算法明细、金币数值（客户端权威，服务端没有配置源）；
  * 即时 SC 只带我们真实持有的 exploration 子域 + epOp（会话真值），
    flag 与子消息成对，不置 alg/resource flag（无真实数据，置了会
    `can't apply diff`）；
  * 重连时 `nc_handlers._exploration_detail` 调 `detail_overlay()` 把落盘子域
    回灌进 30312 Detail，实现「重登/重连后进度保持」。

⚠️ 所有 SC 必须登记 `nc_handlers.DIFF_KEEP_CMDS`，否则 `_apply_patches`
通用清 diff 会把 syncUpdateDiff 抹成 0B（「点了没反应」）。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402
import time  # noqa: E402
from google.protobuf import json_format  # noqa: E402

import exploration as explr  # noqa: E402
from feature_restore import (Response, Feature, REGISTRY, decode_req,
                             exploration_base)  # noqa: E402

STATE_NAME = "expl_session"
SESSION_FILE = "expl_session.json"

# cs -> (语义名, 配对 SC, 是否带 diff)
# 30315 NtfServerEnter 官服 SC 无 syncUpdateDiff（纯通知），故 with_diff=False。
SPECS = {
    30315: ("ntf_server_enter", 30316, False),
    30337: ("give_up_alg", 30338, True),
    30341: ("item_select", 30342, True),
    30343: ("item_quit", 30344, True),
    30345: ("lock_unlock", 30346, True),
    30347: ("item_fresh", 30348, True),
    30363: ("store_quit", 30364, True),
    30365: ("store_sold", 30366, True),
    30367: ("store_refresh", 30368, True),
    30407: ("alg_upgrade", 30408, True),
    30409: ("specify_exit", 30410, True),
    30453: ("overclock_buy", 30454, True),
    30461: ("upper_limit_sold", 30462, True),
    30463: ("upper_limit_purchase_limit", 30464, True),
    30465: ("upper_limit_exit", 30466, True),
}

# events 子域 -> 30312 Detail / syncUpdateDiff.exploration 字段名
_OVERLAY = (
    ("backpack", "epBackpack"),
    ("grid", "epGrid"),
    ("buff", "epBuff"),
    ("clock", "epClock"),
    ("common", "epCommon"),
    ("role_dyc", "epRoleDyc"),
)


# ---------------------------------------------------------------- 状态存取
def _session(ctx):
    """取当前账号的探索会话（与 WriteHandlers 同一 write/ 目录）。"""
    path = _os.path.join(ctx.store.dir, SESSION_FILE)
    return explr.ExplorationState.load(session_path=path)


def _ensure(ev):
    """首次初始化：局内背包常量段取官服 detail 模板（非编造数值）。"""
    if ev.get("backpack"):
        return
    try:
        base = dict((exploration_base() or {}).get("epBackpack") or {})
    except Exception:
        base = {}
    # 保留官服 detail 的全部常量段（algData / focusLimit / algUpperLimit /
    # eplGold），只把本局物品表清成空 —— 丢 algData 会让 30312 详情缺段。
    base["item"] = {}
    ev["backpack"] = base
    for key in ("selected", "locked", "sold", "refresh", "upgraded",
                "overclock", "purchase_limit", "grid", "buff", "clock",
                "common", "role_dyc"):
        ev.setdefault(key, {})
    ev.setdefault("quit", [])
    ev.setdefault("ops", [])
    ev.setdefault("entered", False)
    ev.setdefault("give_up_alg", 0)


def _advance(expl, position):
    """把事件所在格推进到会话真值（官服 epOp.curPostion 在这些 SC 里确实在变）。

    不动 `moves`（那是 30304 走格计数），避免与 Select 链路互相污染。
    """
    p = int(position or 0)
    if p <= 0:
        return
    expl.cur_pos = p
    if p not in expl.path:
        expl.path.append(p)
    expl.walked[str(p)] = True


def _append(ev, key, value):
    seq = ev.setdefault(key, [])
    if value not in seq:
        seq.append(value)
    ev[key] = seq[-200:]


def _toggle(ev, key, pos, idx):
    bucket = ev.setdefault(key, {}).setdefault(str(pos), [])
    if idx in bucket:
        bucket.remove(idx)
    else:
        bucket.append(idx)
    return bucket


def _bump(ev, group, pos):
    g = ev.setdefault("refresh", {}).setdefault(group, {})
    k = str(pos)
    g[k] = int(g.get(k) or 0) + 1
    return g[k]


# ---------------------------------------------------------------- 逐条语义
def _m_ntf_server_enter(ev, req, expl):
    ev["entered"] = True
    return {}


def _m_give_up_alg(ev, req, expl):
    ev["give_up_alg"] = int(ev.get("give_up_alg") or 0) + 1
    return {}


def _m_item_select(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    idx = int(getattr(req, "idx", 0) or 0)
    ev.setdefault("selected", {})[str(pos)] = idx
    _advance(expl, pos)
    return {}


def _m_item_quit(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    _append(ev, "quit", pos)
    _advance(expl, pos)
    return {}


def _m_lock_unlock(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    idx = int(getattr(req, "idx", 0) or 0)
    _toggle(ev, "locked", pos, idx)
    return {}


def _m_item_fresh(ev, req, expl):
    _bump(ev, "item", int(getattr(req, "position", 0) or 0))
    return {}


def _m_store_quit(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    _append(ev, "quit", pos)
    _advance(expl, pos)
    return {}


def _m_store_sold(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    alg = int(getattr(req, "algId", 0) or 0)
    bucket = ev.setdefault("sold", {}).setdefault(str(pos), [])
    if alg and alg not in bucket:
        bucket.append(alg)
    # 只移除我们真实持有的条目；局内背包基线没有该算法时不凭空扣钱/加钱。
    items = ev.setdefault("backpack", {}).setdefault("item", {})
    if alg:
        items.pop(str(alg), None)
    return {}


def _m_store_refresh(ev, req, expl):
    _bump(ev, "store", int(getattr(req, "position", 0) or 0))
    return {}


def _m_alg_upgrade(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    alg = int(getattr(req, "algId", 0) or 0)
    if alg:
        ev.setdefault("upgraded", {})[str(pos)] = alg
    return {}


def _m_specify_exit(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    _append(ev, "specify_exit", pos)
    _advance(expl, pos)
    return {}


def _m_overclock_buy(ev, req, expl):
    cid = int(getattr(req, "id", 0) or 0)
    if cid:
        ev.setdefault("overclock", {})[str(cid)] = {
            "param": int(getattr(req, "param", 0) or 0),
            "level": int(getattr(req, "level", 0) or 0),
        }
    return {}


def _m_upper_limit_sold(ev, req, expl):
    return _m_store_sold(ev, req, expl)


def _m_upper_limit_purchase_limit(ev, req, expl):
    pos = int(getattr(req, "position", 0) or 0)
    ev.setdefault("purchase_limit", {})[str(pos)] = True
    return {}


def _m_upper_limit_exit(ev, req, expl):
    return _m_item_quit(ev, req, expl)


MUTATORS = {
    "ntf_server_enter": _m_ntf_server_enter,
    "give_up_alg": _m_give_up_alg,
    "item_select": _m_item_select,
    "item_quit": _m_item_quit,
    "lock_unlock": _m_lock_unlock,
    "item_fresh": _m_item_fresh,
    "store_quit": _m_store_quit,
    "store_sold": _m_store_sold,
    "store_refresh": _m_store_refresh,
    "alg_upgrade": _m_alg_upgrade,
    "specify_exit": _m_specify_exit,
    "overclock_buy": _m_overclock_buy,
    "upper_limit_sold": _m_upper_limit_sold,
    "upper_limit_purchase_limit": _m_upper_limit_purchase_limit,
    "upper_limit_exit": _m_upper_limit_exit,
}


# ---------------------------------------------------------------- 构造 / 分发
def _expl_body(expl, ev, extra):
    """只带真实持有的 exploration 子域；epOp 恒为会话真值。"""
    ex = {"epOp": expl._op(expl.cur_pos)}
    for key, field in _OVERLAY:
        v = ev.get(key)
        if v:
            ex[field] = v
    ex.update(extra or {})
    return {"syncUpdateDiff": {"exploration": ex}}


def handle(ctx, cs_cmd, payload):
    """Feature handler：解析 → 改状态 → 落盘 → 带 diff 的 SC。"""
    spec = SPECS.get(int(cs_cmd))
    if spec is None:
        return None
    name, sc, with_diff = spec
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    expl = _session(ctx)
    ev = expl.events
    _ensure(ev)
    extra = MUTATORS[name](ev, req, expl) or {}
    ops = ev.setdefault("ops", [])
    ops.append({"cmd": int(cs_cmd), "name": name, "t": int(time.time())})
    ev["ops"] = ops[-200:]
    expl.events = ev
    expl.dump()                       # ← 落盘：跨登录保持的真相源

    if not with_diff:
        data, _ = Response.build(sc)
    else:
        body = _expl_body(expl, ev, extra)
        data, _ = Response.build(
            sc,
            fill=lambda m: json_format.ParseDict(body, m, ignore_unknown_fields=True),
            flags=("EXPLORATION",))
    if data is None:
        return None
    return [ctx.emit(sc, data, "expl_events")]


def detail_overlay(ev):
    """30312 Detail 回灌：把落盘的局内子域覆盖进详情（只回真实持有的）。

    由 `nc_handlers._exploration_detail` 在构造 det 后调用。重连/重登时客户端
    靠这条详情帧恢复「选到哪 / 锁了哪些 / 卖过什么 / 刷新几次 / 超频等级」。
    """
    out = {}
    if not ev:
        return out
    for key, field in _OVERLAY:
        v = ev.get(key)
        if v:
            out[field] = v
    return out


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "expl_events", sorted(SPECS), STATE_NAME, "P1", handle,
        shape_from="official_20261115_0952:303xx/304xx syncUpdateDiff.exploration"))
    if verbose:
        print("[*] expl_events 已登记 %d 条探索局内写命令" % len(SPECS))
