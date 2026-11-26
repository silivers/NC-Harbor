#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ATH 芯片 7 条 GAP_ACK 缺口：真实状态机 + 落盘 + 30702 详情回放。

官服 2026-11-15 抓包真值（official_20261115_0952）：
  30705/30707/30717/30734 -> syncUpdateDiff{flag[3], ath.updateAth[uid]};
  30711 -> flag{16,3} + ath.heroSlot[heroId] + resource.backpack;
  30721 -> flag{16,3} + ath.deleteAth[uid] + data + resource;
  30738 -> ret + slots[]（suit/affix 统计，不带 diff）。

本模块的做法（诚实边界）：
  * 状态落进账号隔离的 `write/ath_state.json`（FeatureStore，原子写）：
    芯片 uid -> 绑定信息 / 锁定状态 / 已删除、英雄槽位等级、重组保存、查询记录；
  * 只持久化「请求里真实给出的值」+ 本地派生的槽位等级；**不编造**
    mainAttrCfgId / affix / 分解返还货币 / 统计 ratio（服务端没有权威配置源）；
  * 即时 SC 只带我们真实持有的 ath 子域（updateAth/deleteAth/heroSlot），
    flag 与子消息成对；不置 RESOURCE flag（无真实消耗/返还数据）；
  * 重登时 `TimePatchMixin._apply_patches` 对 30702 调 `patch_detail()`，
    把落盘状态回灌进 SC_ATH_Detail，实现跨登录保持。

⚠️ 30705/30707/30711/30717/30721/30734 必须登记 DIFF_KEEP_CMDS。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import time  # noqa: E402
from google.protobuf import json_format  # noqa: E402

import nc_registry as R  # noqa: E402
import ath_catalog  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_NAME = "ath_state"

# cs -> (语义名, 配对 SC)
SPECS = {
    30704: ("refill", 30705),
    30706: ("uninstall", 30707),
    30710: ("slot_upgrade", 30711),
    30716: ("lock", 30717),
    30720: ("one_key_deco", 30721),
    30733: ("recon_save", 30734),
    30737: ("stat", 30738),
}


def _blank():
    return {"ath": {}, "hero_slot": {}, "deleted": [],
            "recon_save": {}, "stat": {}, "ops": []}


def _load(ctx):
    d = ctx.store.load(STATE_NAME)
    if not isinstance(d, dict) or not d:
        return _blank()
    for k, v in _blank().items():
        d.setdefault(k, v if not isinstance(v, list) else list(v))
    return d


def _uid(req):
    return int(getattr(req, "uid", 0) or 0)


def _map_keys(m):
    """protobuf map -> int key 列表（含 0 值也要保留语义）。"""
    try:
        return [int(k) for k in m.keys()]
    except Exception:
        return []


def _full(store, uid, changes=None):
    """从 30728 抓包目录取完整芯片对象并叠加变更。

    目录缺该 uid 时返回 None —— 调用方必须**放弃回 updateAth**，
    绝不回残缺对象（客户端 ArithmeticData.lua:26-30 会 error 卡死）。
    """
    return ath_catalog.complete(store, uid, changes)


# ---------------------------------------------------------------- 逐条语义
def _m_refill(st, req, store):
    uid = _uid(req)
    hero = int(getattr(req, "heroId", 0) or 0)
    slot = int(getattr(req, "slotIdx", 0) or 0)
    grid = int(getattr(req, "gridId", 0) or 0)
    op = int(getattr(req, "op", 0) or 0)
    if uid <= 0:
        return None
    rec = st["ath"].setdefault(str(uid), {"uid": uid})
    rec["bindInfo"] = {"id": hero, "idx": slot, "grid": grid}
    rec["op"] = op
    rec.pop("deleted", None)
    # 即时回包 + 登录 30728 共用同一叠加层，避免「当次生效、重登还原」。
    ath_catalog.set_binding(store, uid, rec["bindInfo"])
    ath_catalog.unmark_deleted(store, [uid])
    # 完整对象来自 30728 抓包目录；缺失时宁可不回 diff，也不能回残缺对象卡死客户端。
    obj = _full(store, uid, {"bindInfo": rec["bindInfo"]})
    if obj is None:
        return None
    return {"updateAth": {str(uid): obj}}


def _m_uninstall(st, req, store):
    uid = _uid(req)
    if uid <= 0:
        return None
    rec = st["ath"].setdefault(str(uid), {"uid": uid})
    rec.pop("bindInfo", None)          # 解绑：官服 30707 的 updateAth 也不带 bindInfo
    ath_catalog.set_binding(store, uid, None)
    obj = _full(store, uid, {"bindInfo": None})
    if obj is None:
        return None
    return {"updateAth": {str(uid): obj}}


def _m_slot_upgrade(st, req, store):
    hero = int(getattr(req, "heroId", 0) or 0)
    slot = int(getattr(req, "slotId", 0) or 0)
    if hero <= 0:
        return None
    # 2026-11-24 真机回归：旧实现从 0 自增写了 lv=1，覆盖了 sections 30702
    # 的官服基线（如 hero 1025 是 lv=6），玩家点完升级反而被打回 1.0x。
    # 现在以「官服基线 ∪ 本服历史记录」取大者作为起点，再 +1：
    # 既有账号的历史 lv=1 会被抬回基线 6，下一次点击从 6→7，不再倒退。
    base = ath_catalog.baseline_hero_slot(store, hero)
    cur = st["hero_slot"].setdefault(str(hero), {"lv": 0, "exp": 0})
    start_lv = max(int(cur.get("lv") or 0), int(base.get("lv") or 0))
    cur["lv"] = start_lv + 1             # 本地派生（🟡 非官服数值）
    cur["exp"] = max(int(cur.get("exp") or 0), int(base.get("exp") or 0))
    cur["slotId"] = slot
    cur["materials"] = {str(k): int(v) for k, v in
                        dict(getattr(req, "item", {}) or {}).items()}
    return {"heroSlot": {str(hero): {"lv": cur["lv"], "exp": cur["exp"]}}}


def _m_lock(st, req, store):
    uid = _uid(req)
    if uid <= 0:
        return None
    rec = st["ath"].setdefault(str(uid), {"uid": uid})
    rec["lockUnlock"] = not bool(rec.get("lockUnlock"))
    ath_catalog.set_lock(store, uid, bool(rec["lockUnlock"]))
    obj = _full(store, uid, {"lockUnlock": bool(rec["lockUnlock"])})
    if obj is None:
        return None
    return {"updateAth": {str(uid): obj}}


def _m_one_key_deco(st, req, store):
    uids = _map_keys(getattr(req, "uids", {}) or {})
    if not uids:
        return None
    deleted = {}
    for u in uids:
        if u <= 0:
            continue
        st["ath"].pop(str(u), None)
        if str(u) not in st["deleted"]:
            st["deleted"].append(str(u))
        deleted[str(u)] = True
    st["deleted"] = st["deleted"][-500:]
    if deleted:
        ath_catalog.mark_deleted(store, deleted.keys())
    return {"deleteAth": deleted} if deleted else None


def _m_recon_save(st, req, store):
    """30733 CS_ATH_ReconsitutionSave{idx} -> 30734。

    CS 只带结果下标，真正要保存哪颗芯片、哪些词条，来自 30729 执行时
    服务端记下的 pending_reco（aimUid + 狗粮 + 本地演算词条）。旧实现
    「按本地 ops 列表第 idx 个 uid 取一颗芯片」回的是完全无关的旧对象，
    真机表现就是「重构成功→退回原状」。

    ⚠️ 演算词条非官服权威（见 calc/chip.py），但它是服务端真实产生的
    上下文；这里只做「执行时产生什么、保存时就落什么」，不凭空造数字。
    """
    idx = int(getattr(req, "idx", 0) or 0)
    pending = ath_catalog.take_reco(store)
    st["recon_save"][str(idx)] = {"t": int(time.time())}
    if not pending:
        return None
    uid = int(pending.get("aimUid") or 0)
    if uid <= 0:
        return None
    base = ath_catalog.complete(store, uid)
    if base is None:
        return None
    st["recon_save"][str(idx)]["uid"] = uid

    entries = pending.get("entries") or []
    by_key = {}
    for i, e in enumerate(entries):
        try:
            by_key[int(e.get("key", i))] = e
        except (TypeError, ValueError):
            continue
    new_affix = []
    for i, aff in enumerate(base.get("affix") or []):
        aff = dict(aff)
        if aff.get("lock"):
            new_affix.append(aff)       # 锁定词条：客户端页面也保留原值
            continue
        e = by_key.get(i) or (entries[i] if i < len(entries) else None)
        if isinstance(e, dict):
            if int(e.get("id") or 0) > 0:
                aff["id"] = int(e["id"])
            if int(e.get("quality") or 0) > 0:
                aff["quality"] = int(e["quality"])
            aff.setdefault("level", 1)
        new_affix.append(aff)
    ath_catalog.set_affix(store, uid, new_affix)
    obj = ath_catalog.complete(store, uid)
    if obj is None:
        return None

    dogfood = [int(x) for x in (pending.get("dogFood") or []) if int(x or 0) > 0]
    if dogfood:
        ath_catalog.mark_deleted(store, dogfood)
        for d in dogfood:
            st["ath"].pop(str(d), None)
            if str(d) not in st["deleted"]:
                st["deleted"].append(str(d))
        st["deleted"] = st["deleted"][-500:]
    patch = {"updateAth": {str(uid): obj}}
    if dogfood:
        patch["deleteAth"] = {str(d): True for d in dogfood}
    return patch


def _m_stat(st, req, store):
    """30737 -> 30738：从服务端真实持有的芯片词条算使用占比。

    客户端 `UINAthUsingRate.lua:59` 直接索引 `heroAthStat.slots[areaId].affix`；
    空 slots 会抛 LuaException（真机 13:09:18 实证）。这里按账号真实芯片
    的 bindInfo/affix 统计三个算法区，比例 = 该词条出现次数 / 总条数 ×10000，
    不编造未持芯片的数据。
    """
    hero = int(getattr(req, "heroId", 0) or 0)
    rec = st["stat"].setdefault(str(hero), {"queries": 0})
    rec["queries"] = int(rec.get("queries") or 0) + 1
    rec["last_t"] = int(time.time())

    uids = set(ath_catalog.load(store).keys()) | \
        set((ath_catalog.overlay(store).get("chips") or {}).keys())
    per_area = {1: {}, 2: {}, 3: {}}
    for uid in uids:
        chip = ath_catalog.complete(store, uid)
        if not chip:
            continue
        bind = chip.get("bindInfo") or {}
        try:
            if int(bind.get("id") or 0) != hero:
                continue
            area = int(bind.get("idx") or 0)
        except (TypeError, ValueError):
            continue
        if area not in per_area:
            continue
        for aff in (chip.get("affix") or []):
            try:
                aid = int(aff.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if aid > 0:
                per_area[area][aid] = per_area[area].get(aid, 0) + 1

    slots = []
    for area in (1, 2, 3):
        counts = per_area[area]
        total = sum(counts.values()) or 1
        affix = [{"id": aid, "ratio": int(n * 10000 // total)}
                 for aid, n in sorted(counts.items())]
        slots.append({"affix": affix, "suit": []})
    rec["slots"] = slots
    return {"statSlots": slots}


MUTATORS = {
    "refill": _m_refill,
    "uninstall": _m_uninstall,
    "slot_upgrade": _m_slot_upgrade,
    "lock": _m_lock,
    "one_key_deco": _m_one_key_deco,
    "recon_save": _m_recon_save,
    "stat": _m_stat,
}


# ---------------------------------------------------------------- 构造 / 分发
def handle(ctx, cs_cmd, payload):
    """Feature handler：解析 → 改状态 → 落盘 → 合法 SC。"""
    spec = SPECS.get(int(cs_cmd))
    if spec is None:
        return None
    name, sc = spec
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    st = _load(ctx)
    ath_patch = MUTATORS[name](st, req, ctx.store)
    ops = st.setdefault("ops", [])
    ops.append({"cmd": int(cs_cmd), "name": name, "t": int(time.time())})
    st["ops"] = ops[-200:]
    ctx.store.save(STATE_NAME, st)     # ← 落盘：跨登录保持的真相源

    body = {}
    flags = ()
    if ath_patch:
        patch = dict(ath_patch)
        stat_slots = patch.pop("statSlots", None)   # 30738 专用，不属于 ath diff
        if patch:
            body["syncUpdateDiff"] = {"ath": patch}
            flags = ("ATH",)
        if sc == 30738 and stat_slots is not None:
            body["slots"] = stat_slots
    fill = (lambda m: json_format.ParseDict(body, m, ignore_unknown_fields=True)) \
        if body else None
    data, _ = Response.build(sc, fill=fill, flags=flags)
    if data is None:
        return None
    return [ctx.emit(sc, data, "ath_state")]


def patch_detail(data, store):
    """30702 SC_ATH_Detail 回灌（由 TimePatchMixin._apply_patches 调用）。

    2026-11-22 统一状态机调研后的诚实边界（见 PLAYABLE_SERVER_ROADMAP）：

    - **不再回灌 data**：客户端 AllAthData:InitAllAthData 完全不读 30702.data，
      芯片字典只由 30728 DetailBatch 建立。此前往 data 塞 uid/bindInfo/
      lockUnlock 只是让 protobuf/自检看起来「回灌成功」，玩家界面零作用，
      属死字段自欺（而且 bindInfo 来自本地翻转、lockUnlock 是 not 翻转，
      都不是权威值）。芯片的权威形状需要 30728 的完整对象
      （mainAttrCfgId/affix/ts），残缺塞入会触发 ArithmeticData.lua 的
      error()——本服无此真值，故整体缺席。
    - **heroSlot.lv/exp 保留，但明确标注为本地替代规则**：真值来自玩家
      30710 升级 CS，服务端按「旧值+1」本地派生（官服 30711 下发绝对
      lv/exp，服务端无该映射公式）。它与 factory 的 60s 计时同类，是
      本地替代、非官服权威真值。保留是为了玩家升级后重登仍可见，
      但不得对外宣称权威进度。基线的官服真值槽位用 setdefault 保留，
      只叠加玩家本地点过的槽位。
    - deleted / reconsitution / 芯片属性无权威承载形状，不回灌。
      SC_ATH_Detail.reconsitution 是 repeated（不是 map），按 {idx:...}
      灌会抛 "repeated field reconsitution must be in []"。
    """
    st = store.load(STATE_NAME)
    if not isinstance(st, dict) or not st:
        return None
    hero_slot = st.get("hero_slot") or {}
    if not hero_slot:
        return None          # 无本地替代槽位 → 保留基线官服真值
    cls = R.REG.msg_class("proto_csmsg.SC_ATH_Detail")
    if cls is None:
        return None
    try:
        m = cls()
        m.ParseFromString(data)
        d = json_format.MessageToDict(
            m, preserving_proto_field_name=True, use_integers_for_enums=True)
        # 基线 heroSlot 是官服真值（如 1057:lv9/exp110）；setdefault 保留
        # 其余英雄，只叠加玩家本地点过的槽位（本地替代，非权威）。
        slots = d.setdefault("heroSlot", {})
        for hid, rec in hero_slot.items():
            if not isinstance(rec, dict) or not str(hid).isdigit():
                continue
            # 绝不把官服基线打低：历史 bug 写的 lv=1 必须被基线 lv=6 抬起，
            # 否则玩家点一次效率升级反而从 1.6x 退回 1.0x（真机实证）。
            base = ath_catalog.baseline_hero_slot(store, int(hid))
            cur = slots.setdefault(str(hid), {})
            cur["lv"] = max(int(rec.get("lv") or 0),
                            int(base.get("lv") or 0),
                            int(cur.get("lv") or 0))
            cur["exp"] = max(int(rec.get("exp") or 0),
                             int(base.get("exp") or 0),
                             int(cur.get("exp") or 0))
        mm = cls()
        json_format.ParseDict(d, mm, ignore_unknown_fields=True)
        return mm.SerializeToString()
    except Exception as e:
        print("[!] ath_state 30702 回灌失败: %s" % e)
        return None


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "ath_state", sorted(SPECS), STATE_NAME, "P1", handle,
        shape_from="official_20261115_0952:307xx syncUpdateDiff.ath"))
    if verbose:
        print("[*] ath_state 已登记 %d 条 ATH 写命令" % len(SPECS))
