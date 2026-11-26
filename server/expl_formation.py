#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索/无限模式编队的真实来源与 SC 回灌（2026-11-23）。

问题背景
--------
`server/data/exploration_base.json` 是 2026-11-12 官服单帧抓包，里面的
`epRoleStc.heroes` 只有一个角色 1068（晨曦）。旧实现把这份单帧直接送进
`30302` / `30312` / `30805`，于是玩家在 10005 里编好的队伍一进探索就被
官服抓包里的晨曦覆盖。

真值分层
--------
1. **玩家保存的编队**：`write/formations.json`，只有带 `source="cs:30038"`
   的记录才算真正的 CS 保存证据；历史无 source 的旧桶只作兜底。
2. **账号 10005 基线**：`shard.frame(10005)["heroGroup"]["formation"]`。
   来自官方账号存档，比本机 10 月的旧 `formations.json` 新，且账本里从未
   出现过 30038 —— 此时官方基线才是真值。
3. **角色属性**：`ctx.hero_full(id)`（本次登录实际下发的英雄节点）＋
   `config_tables` 的 hero_star/hero_level/hero_potential 成长公式。
   不做官服数值照搬，也不凭空造数值；技能/算法/妖精等叠加加成服务端无真值，
   故只下发可推导的基础属性。

写点
----
`30301 CS_EXPLORATION_Start.formInfo.formationId` 若带值，记进
`expl_session.json` 的 `events.formation.id`；设备实测该帧只有 6 字节、
未带 formInfo，此时沿用默认编队 1（与 10005 基线一致）。

`30313 CS_EXPLORATION_FreshFromation` 带 `map<string uid, int32 pos>`：客户端在
每场战斗结束后把**局内调整后的站位**上行（
`ExplorationBattleCtrl.lua:ReqBattleFreshFormation`，pos 由
`BattleUtil.XYCoord2Pos(role.x, role.y)` 得出）。旧实现无 handler，站位随会话
丢失，下次 30312/30805 按编队档位重建 → 玩家局内摆的位置被回退。
现在落到 `events.positions`，并在 `formation_snapshot` 里覆盖
`epRoleDyc.role.role[uid].dync.formationIdx`（客户端 `DynPlayer:InitHeroTeam`
就是按这个字段排序上阵位次）。
"""
import os
import sys as _sys

_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config_tables as C  # noqa: E402

DEFAULT_FORMATION_ID = 1
SAVED_SOURCE = "cs:30038"


def _i(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return int(default)


def _hero_group(ctx):
    """从只读分片取 10005 的 heroGroup（不是写入态）。"""
    shard = getattr(ctx, "shard", None)
    if shard is None or not hasattr(shard, "frame"):
        return {}
    try:
        frame = shard.frame(10005) or {}
    except Exception:
        return {}
    if isinstance(frame, dict) and "heroGroup" in frame:
        return frame.get("heroGroup") or {}
    return {}


def _baseline_formation(ctx, fid):
    rec = (_hero_group(ctx).get("formation") or {}).get(str(fid)) or {}
    return rec if isinstance(rec, dict) else {}


def _saved_formation(ctx, fid):
    store = getattr(ctx, "store", None)
    if store is None or not hasattr(store, "load"):
        return {}
    try:
        recs = store.load("formations") or {}
    except Exception:
        return {}
    rec = recs.get(str(fid)) or {}
    return rec if isinstance(rec, dict) else {}


def resolve_formation(ctx, fid=None):
    """返回 (fid, formation_dict)；找不到真值时返回 (fid, {})。

    优先级见模块 docstring。带 source 的存档是新增 30038 writer 写入的，
    代表玩家确实点过保存；旧桶（无 source）不能压过较新的 10005 基线。
    """
    fid = _i(fid, DEFAULT_FORMATION_ID) or DEFAULT_FORMATION_ID
    saved = _saved_formation(ctx, fid)
    base = _baseline_formation(ctx, fid)
    if saved.get("source") == SAVED_SOURCE:
        return fid, saved
    if base.get("data"):
        return fid, base
    return fid, saved


def formation_id_from_start(session):
    """从探索会话读本次开局编队 id；没有就回默认 1。"""
    ev = getattr(session, "events", None)
    if not isinstance(ev, dict):
        return DEFAULT_FORMATION_ID
    rec = ev.get("formation")
    return _i(rec.get("id"), DEFAULT_FORMATION_ID) if isinstance(rec, dict) \
        else DEFAULT_FORMATION_ID


def remember_formation(session, fid):
    """把 30301 携带的 formationId 记进会话（整体替换，fid<=0 忽略）。"""
    fid = _i(fid, 0)
    if fid <= 0 or session is None:
        return False
    if not isinstance(getattr(session, "events", None), dict):
        try:
            session.events = {}
        except Exception:
            return False
    rec = session.events.get("formation")
    if not isinstance(rec, dict):
        rec = {}
    old = _i(rec.get("id"), 0)
    rec["id"] = fid
    session.events["formation"] = rec
    return old != fid


def remember_positions(session, pos_map):
    """记录 30313 的局内站位 {uid: pos}；返回是否有变化（需要落盘）。

    `pos_map` 可能是 protobuf map 或普通 dict，key 一律转 str 存储。
    空表 / 非法值一律忽略，**绝不用空结果覆盖**已有站位（否则一次空上行
    就会把玩家摆好的阵型清掉）。
    """
    if session is None or pos_map is None:
        return False
    clean = {}
    for k, v in (pos_map or {}).items():
        uid, pos = _i(k, -1), _i(v, -1)
        if uid >= 0 and pos >= 0:
            clean[str(uid)] = pos
    if not clean:
        return False
    if not isinstance(getattr(session, "events", None), dict):
        try:
            session.events = {}
        except Exception:
            return False
    if session.events.get("positions") == clean:
        return False
    session.events["positions"] = clean
    return True


def positions_of(session):
    """读会话里的站位真值 {uid_str: pos}；无记录返回空 dict。"""
    ev = getattr(session, "events", None)
    if not isinstance(ev, dict):
        return {}
    rec = ev.get("positions")
    if not isinstance(rec, dict):
        return {}
    out = {}
    for k, v in rec.items():
        uid, pos = _i(k, -1), _i(v, -1)
        if uid >= 0 and pos >= 0:
            out[str(uid)] = pos
    return out


def base_attrs(hero_id, level, rank, potential):
    """按客户端 HeroData:__UpdateBaseArriDic 推导基础属性数组（33 位）。

    只使用官方配置表 + 玩家真实等级/星级/潜能；技能/算法/妖精加成服务端
    没有真值，不下发（不造数）。公式与
    `Game.PlayerData.Hero.HeroData.lua:240-264` 一致。
    """
    hid = _i(hero_id)
    level = max(1, min(70, _i(level, 1)))
    rank = max(1, min(10, _i(rank, 1)))
    potential = max(0, min(6, _i(potential, 0)))
    stars = (C.get("hero_star") or {}).get(str(hid)) or []
    if rank > len(stars):
        return [0] * 33
    star = stars[rank - 1] or {}
    levels = C.get("hero_level") or []
    if level > len(levels):
        return [0] * 33
    growth = _i((levels[level - 1] or {}).get("level_growth"), 0)
    hero = (C.get("hero_data") or {}).get(str(hid)) or {}
    attr = [0] * 33
    extra = star.get("atrExtraDic") or {}
    for key, val in (star.get("atrGrowthDic") or {}).items():
        idx = _i(key) - 100
        if 0 <= idx < len(attr):
            attr[idx] = _i(val) * growth // 1000000 + _i(extra.get(key), 0)
    for key, val in (star.get("atrBaseDic") or {}).items():
        idx = _i(key) - 100
        if 0 <= idx < len(attr):
            attr[idx] += _i(val)
    pot = ((C.get("hero_potential") or {}).get(str(hid)) or {}).get(str(potential)) or {}
    for key, val in (pot.get("atrDic") or {}).items():
        idx = _i(key) - 100
        if 0 <= idx < len(attr):
            attr[idx] += _i(val)
    # potential.extra 的键是属性数组下标（如 15），不是 1xx 属性 id。
    for key, val in (pot.get("extra") or {}).items():
        idx = _i(key)
        if 0 <= idx < len(attr):
            attr[idx] += _i(val)
    attr[8] = _i(hero.get("move_spd"), 0)
    attr[16] = _i(hero.get("range"), 0)
    return attr


def _hero_full(ctx, hero_id):
    """在线英雄节点 + 账号 10005 基线补全。

    `ctx.hero_full()` 取的是 `state.hero_group()`，它只合成 `basic`（等级/星级
    用在线真值），**不带 skill / spWeapon**。探索 `epRoleStc` 需要 skillGroup，
    否则客户端拿到的技能等级为 0。账号基线帧有这些字段，因此以它为底、
    在线节点覆盖其上；`basic` 再逐字段合并，避免旧基线等级把在线等级打回去。
    """
    fn = getattr(ctx, "hero_full", None)
    live = {}
    if fn is not None:
        try:
            live = fn(hero_id) or {}
        except Exception:
            live = {}
    if not isinstance(live, dict):
        live = {}
    base = ((_hero_group(ctx).get("hero") or {}).get(str(hero_id)) or {})
    if not isinstance(base, dict) or not base:
        return live
    merged = dict(base)
    merged.update(live)
    basic = dict(base.get("basic") or {})
    basic.update(live.get("basic") or {})
    merged["basic"] = basic
    return merged


def formation_snapshot(ctx, fid=None, session=None):
    """构造 {data, epRoleStc, epRoleDyc}；无真实英雄时返回 None。

    uid 用编队槽位（1..N），与客户端 `msg.data[fmtIdx]=uid` 的既有约定一致；
    `epRoleDyc.role.role[uid].dync.formationIdx` 决定前后台站位。

    `session` 带局内站位真值（30313）时，formationIdx 用玩家最后摆的位置覆盖
    槽位默认值；没有 30313 记录的 uid 仍回槽位。不传 session 时行为不变。
    """
    fid, fmt = resolve_formation(ctx, fid)
    data = fmt.get("data")
    if not isinstance(data, dict) or not data:
        return None
    pos_map = positions_of(session) if session is not None else {}
    heroes, dyc, data_map = {}, {}, {}
    for slot_s, hero_s in sorted(data.items(), key=lambda kv: _i(kv[0], 999)):
        slot, hid = _i(slot_s), _i(hero_s)
        if slot <= 0 or hid <= 0:
            continue
        node = _hero_full(ctx, hid)
        basic = node.get("basic") if isinstance(node.get("basic"), dict) else {}
        if not basic:
            continue                      # 账号没有该英雄：绝不下发假角色
        hero_meta = (C.get("hero_data") or {}).get(str(hid)) or {}
        level = _i(basic.get("level"), 1)
        rank = _i(basic.get("star"), 1)
        potential = _i(basic.get("potentialLvl"), 0)
        skills = {}
        skill_node = node.get("skill") if isinstance(node.get("skill"), dict) else {}
        for k, v in (skill_node.get("data") or {}).items():
            skills[str(k)] = _i(v, 1)
        uid = slot
        heroes[str(uid)] = {
            "uid": uid,
            "dataId": hid,
            "level": level,
            "rank": rank,
            "intensity": _i(hero_meta.get("intensity"), 0),
            "career": _i(basic.get("career"), _i(hero_meta.get("career"), 0)),
            "camp": _i(basic.get("company"), _i(hero_meta.get("camp"), 0)),
            "potential": potential,
            "skillGroup": skills,
            "attr": base_attrs(hid, level, rank, potential),
        }
        sp = node.get("spWeapon")
        if sp:
            heroes[str(uid)]["specWeapon"] = sp
        vow = node.get("vow") if isinstance(node.get("vow"), dict) else {}
        if _i(vow.get("vowTime"), 0):
            heroes[str(uid)]["vowed"] = True
        skin = _i(basic.get("skinId"), 0)
        if skin:
            heroes[str(uid)]["skinId"] = skin
        fmt_idx = pos_map.get(str(uid), slot)
        dyc[str(uid)] = {
            # proto_object.EplBattleRoleType.BattleRoleNormal = 0（proto3 可省略）。
            # 写成 1 会被客户端当助战，走 EpRoleHeroData 分支而不是玩家自己的英雄。
            "dync": {"hpPer": 10000, "formationIdx": fmt_idx},
            "roleType": 0,
        }
        data_map[str(slot)] = uid
    if not heroes:
        return None
    return {
        "data": data_map,
        "formationId": fid,
        "epRoleStc": {"heroes": heroes},
        "epRoleDyc": {"role": {"role": dyc, "initial": True}},
    }


def _merge(base, snap):
    """把真实编队字段覆盖到官服基线子消息上（其余字段保持抓包形状）。"""
    out = dict(base or {})
    stc = dict(out.get("epRoleStc") or {})
    stc["heroes"] = snap["epRoleStc"]["heroes"]
    out["epRoleStc"] = stc
    dyc = dict(out.get("epRoleDyc") or {})
    role = dict(dyc.get("role") or {})
    role["role"] = snap["epRoleDyc"]["role"]["role"]
    role["initial"] = True
    dyc["role"] = role
    out["epRoleDyc"] = dyc
    out["data"] = snap["data"]
    return out


def overlay_detail(ctx, detail, fid=None, session=None):
    """就地覆盖 detail 的编队段；无真值时保持原样，绝不写空队伍。"""
    if not isinstance(detail, dict):
        return False
    snap = formation_snapshot(ctx, fid, session=session)
    if snap is None:
        return False
    detail.update(_merge(detail, snap))
    return True


def overlay_formation_detail(ctx, body, fid=None, session=None):
    """覆盖 30805 的顶层编队段（客户端据此恢复探索存档队伍）。"""
    if not isinstance(body, dict):
        return False
    snap = formation_snapshot(ctx, fid, session=session)
    if snap is None:
        return False
    body.update(_merge(body, snap))
    return True


def _selftest():
    class _Shard:
        def frame(self, cmd):
            return {"heroGroup": {"formation": {
                "1": {"id": 1, "data": {"1": 1001, "2": 1005, "3": 1003,
                                        "4": 1025, "5": 1057}}}}}

    class _Store:
        def load(self, name):
            return {"1": {"id": 1, "data": {"1": 1001}}}  # 历史无 source 旧桶

    class _Ctx:
        shard = _Shard()
        store = _Store()

        def hero_full(self, hid):
            return {"basic": {"id": hid, "level": 70, "star": 10,
                              "potentialLvl": 6, "career": 1, "company": 2},
                    "skill": {"data": {hid * 100: 1}}}

    ctx = _Ctx()
    fid, fmt = resolve_formation(ctx, 1)
    assert fid == 1 and len(fmt["data"]) == 5, fmt
    snap = formation_snapshot(ctx, 1)
    assert snap and len(snap["epRoleStc"]["heroes"]) == 5, snap
    assert all(v["dataId"] != 1068 for v in snap["epRoleStc"]["heroes"].values())
    a = base_attrs(1068, 70, 10, 6)
    assert a[2] > 0 and a[8] == 150 and a[15] == 1406, a
    body = {"epRoleStc": {"heroes": {"1": {"dataId": 1068}}},
            "epRoleDyc": {"role": {"role": {}}}}
    assert overlay_formation_detail(ctx, body, 1)
    assert len(body["data"]) == 5 and len(body["epRoleStc"]["heroes"]) == 5
    print("expl_formation 检查通过")


if __name__ == "__main__":
    _selftest()
