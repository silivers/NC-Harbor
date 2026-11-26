#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""算法芯片完整对象目录（30728 官服抓包真值 + 账号本地叠加层）。

背景（2026-11-24 HERO_GROWTH_DEFECTS §3）：
  * `feature_ath_state._m_refill` 曾只回 `updateAth[uid]={uid,bindInfo}`；
    客户端 `ArithmeticData:ctor` 读 `mainAttrCfgId=nil` → `error()` →
    `OnInstallAthComplete()` 永不执行 → 「连接中...」遮罩卡死。
  * 方案①真值源：`sections.json` 的 30728 两帧 × 200 件 = 400 件完整芯片
    （`uid/mainAttrCfgId/affix/ts`，40 件带官服 `bindInfo`），由
    `nc_time_patch._patch_ath_blobs` 在登录时签发。

2026-11-24 二次真机回归补充：
  * 上一版只把完整对象用于即时回包，`chip_layout` 的装配/卸载布局、
    30733 重构保存的新增词条都**没有回灌 30728**，所以冷启/再次进入页面
    就退回原状；
  * 现在引入账号级叠加层 `write/ath_overlay.json`：只记录玩家真实写操作
    产生的 `bindInfo / affix / lockUnlock / deleted`，不编造主属性、ts 等
    抓包真值。即时回包和登录 30728 都走同一份 merged 视图，保证「当次」
    与「冷启」一致。

诚实边界：
  * 目录里没有的 uid → `complete()` 返回 None，调用方不得构造残缺对象；
  * 叠加层只承载本地真实写点；重构词条来自本地演算（非官服权威），
    文档须明确标注；
  * 按账号目录隔离，绝不写默认账号或跨账号拷贝。

缓存按 (路径, mtime, size) 失效，避免每条 CS 都重读 17KB JSON。
"""
import os as _os
import json as _json
import copy as _copy

from google.protobuf import json_format as _json_format

import nc_registry as _R

_CACHE = {}

DEFAULT_SECTIONS = _os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)), "state", "sections.json")

OVERLAY_NAME = "ath_overlay"


def sections_path(store):
    """按账号派生 sections.json 路径（跨账号隔离，不写默认账号）。"""
    d = getattr(store, "dir", None)
    if d:
        cand = _os.path.join(_os.path.dirname(d), "sections.json")
        if _os.path.exists(cand):
            return cand
    return DEFAULT_SECTIONS if _os.path.exists(DEFAULT_SECTIONS) else None


def load(store=None):
    """返回 30728 抓包目录 ``{str(uid): 完整芯片对象}``（不含本地叠加）。"""
    path = sections_path(store)
    if not path:
        return {}
    try:
        st = _os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime_ns, st.st_size)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    try:
        with open(path, "r", encoding="utf-8") as f:
            secs = _json.load(f)
        obj = {}
        for frame in (secs.get("30728") or {}).get("frames") or []:
            for uid, chip in (frame.get("data") or {}).items():
                if isinstance(chip, dict) and chip.get("mainAttrCfgId") is not None:
                    obj[str(uid)] = chip
    except Exception as e:
        print("[!] ath_catalog 30728 目录读取失败: %s" % e)
        return {}
    _CACHE.clear()
    _CACHE[key] = obj
    return obj


def _blank_overlay():
    return {"chips": {}, "deleted": [], "pending_reco": None}


def _migrate_legacy(store, d):
    """把旧版 chip_layout / ath_state 的一次性状态迁进叠加层。

    2026-11-24 之前的一键装配只写 chip_layout（标量 uid），重构/分解只写
    ath_state。新代码不能要求玩家重新点一遍才恢复这些真实写点，故在首次
    读叠加层时做**只读迁移**：只取两类文件里明确存在的绑定/删除记录，
    不编造任何芯片属性。
    """
    layout = store.load("chip_layout") or {}
    for hero, slots in (layout.get("installed") or {}).items():
        if not isinstance(slots, dict):
            continue
        for slot, val in slots.items():
            uids = val if isinstance(val, list) else [val]
            for uid in uids:
                try:
                    u = str(int(uid))
                except (TypeError, ValueError):
                    continue
                if u == "0":
                    continue
                d["chips"].setdefault(u, {})["bindInfo"] = {
                    "id": int(hero), "idx": int(slot), "grid": 0}
    st = store.load("ath_state") or {}
    for uid, rec in (st.get("ath") or {}).items():
        if not isinstance(rec, dict):
            continue
        u = str(int(uid)) if str(uid).isdigit() else None
        if not u or u == "0":
            continue
        if "bindInfo" in rec:
            d["chips"].setdefault(u, {})["bindInfo"] = _copy.deepcopy(rec["bindInfo"])
        if "lockUnlock" in rec:
            d["chips"].setdefault(u, {})["lockUnlock"] = bool(rec["lockUnlock"])
    for u in (st.get("deleted") or []):
        u = str(int(u)) if str(u).isdigit() else None
        if u and u != "0" and u not in d["deleted"]:
            d["deleted"].append(u)
    d["deleted"] = d["deleted"][-500:]


def overlay(store):
    """读账号叠加层；鼓励只通过 mutate_overlay 写。"""
    if store is None:
        return _blank_overlay()
    d = store.load(OVERLAY_NAME)
    if not isinstance(d, dict) or not d:
        d = _blank_overlay()
        try:
            _migrate_legacy(store, d)
            if d["chips"] or d["deleted"]:
                store.save(OVERLAY_NAME, d)
        except Exception as e:
            print("[!] ath_catalog 旧状态迁移失败（从空叠加层继续）: %s" % e)
    for k, v in _blank_overlay().items():
        d.setdefault(k, v if not isinstance(v, list) else list(v))
    if not isinstance(d.get("chips"), dict):
        d["chips"] = {}
    if not isinstance(d.get("deleted"), list):
        d["deleted"] = []
    return d


def mutate_overlay(store, fn):
    """原子读改写；fn(d) 原地修改，返回 (是否真变化, 叠加层)。"""
    if store is None:
        return False, None
    d = overlay(store)
    before = _json.dumps(d, sort_keys=True, ensure_ascii=False)
    result = fn(d)
    after = _json.dumps(d, sort_keys=True, ensure_ascii=False)
    if after != before:
        store.save(OVERLAY_NAME, d)
    return after != before, d


def _apply_changes(obj, changes):
    for k, v in (changes or {}).items():
        if v is None:
            obj.pop(k, None)
        else:
            obj[k] = _copy.deepcopy(v)


def complete(store, uid, changes=None):
    """完整对象副本：抓包基线 → 账号叠加层 → 本次调用变更。

    任一阶段缺 uid（基线里不存在）都返回 None，绝不回残缺对象。
    """
    uid = str(int(uid or 0))
    base = load(store).get(uid)
    if base is None:
        return None
    obj = _copy.deepcopy(base)
    obj["uid"] = uid
    _apply_changes(obj, overlay(store).get("chips", {}).get(uid))
    _apply_changes(obj, changes)
    return obj


# ------------------------------------------------------------------ 写点
def set_binding(store, uid, bind_info):
    """写装配绑定；bind_info=None 表示解绑（叠加层显式删字段）。"""
    uid = str(int(uid or 0))
    if not uid or uid == "0":
        return

    def _mut(d):
        d["chips"].setdefault(uid, {})["bindInfo"] = (
            _copy.deepcopy(bind_info) if bind_info is not None else None)
        if bind_info is not None and uid in d["deleted"]:
            d["deleted"].remove(uid)

    mutate_overlay(store, _mut)


def set_lock(store, uid, locked):
    uid = str(int(uid or 0))
    if not uid or uid == "0":
        return

    def _mut(d):
        d["chips"].setdefault(uid, {})["lockUnlock"] = bool(locked)

    mutate_overlay(store, _mut)


def set_affix(store, uid, affix):
    """重构保存：只覆盖词条，主属性/ts 保持抓包真值。"""
    uid = str(int(uid or 0))
    if not uid or uid == "0":
        return

    def _mut(d):
        d["chips"].setdefault(uid, {})["affix"] = _copy.deepcopy(affix)

    mutate_overlay(store, _mut)


def mark_deleted(store, uids):
    def _mut(d):
        changed = False
        for u in uids:
            u = str(int(u or 0))
            if u == "0" or u in d["deleted"]:
                continue
            d["deleted"].append(u)
            changed = True
        d["deleted"] = d["deleted"][-500:]
        return changed

    mutate_overlay(store, _mut)


def unmark_deleted(store, uids):
    def _mut(d):
        for u in uids:
            u = str(int(u or 0))
            if u in d["deleted"]:
                d["deleted"].remove(u)

    mutate_overlay(store, _mut)


def bound_chips(store, hero, areas=None):
    """从当前 merged 30728 视图反推「该英雄真实装着哪些芯片」。

    一键卸载的 CS 只带 heroId + slotIds；老实现只查本服 chip_layout，
    于是官服基线已绑定（30728 自带 bindInfo）的芯片完全不在服务端视野里，
    回 0B → 真机「全部卸载点了没反应」。这里直接读已经下发给客户端的
    同一批完整对象，取其中 bindInfo 命中的芯片，不编造绑定。
    """
    hero = int(hero or 0)
    areas = set(int(x) for x in (areas or []) if int(x or 0) > 0)
    ov = overlay(store)
    deleted = set(ov.get("deleted") or [])
    out = []
    uids = set(load(store).keys()) | set((ov.get("chips") or {}).keys())
    for uid in sorted(uids, key=lambda x: int(x)):
        if uid in deleted:
            continue
        chip = complete(store, uid)
        if not chip:
            continue
        bind = chip.get("bindInfo") or {}
        try:
            if int(bind.get("id") or 0) != hero:
                continue
            area = int(bind.get("idx") or 0)
        except (TypeError, ValueError):
            continue
        if areas and area not in areas:
            continue
        out.append((int(uid), chip))
    return out


def record_reco(store, aim_uid, dogfood_uids, total_times, entries):
    """30729 生成重构候选时记下真上下文，供 30733 保存时按 idx 落真值。"""
    def _mut(d):
        d["pending_reco"] = {
            "aimUid": str(int(aim_uid or 0)),
            "dogFood": [str(int(x or 0)) for x in (dogfood_uids or []) if int(x or 0) > 0],
            "totalTimes": int(total_times or 0),
            "entries": _copy.deepcopy(entries or []),
            "t": _now(),
        }

    mutate_overlay(store, _mut)


def take_reco(store):
    """读取并清空 pending_reco（保存/放弃都只允许消费一次）。"""
    got = [None]

    def _mut(d):
        got[0] = d.get("pending_reco")
        d["pending_reco"] = None

    mutate_overlay(store, _mut)
    return got[0]


def _now():
    import time
    return int(time.time())


# ------------------------------------------------------------------ 基线槽位
_BASELINE_SLOT_CACHE = {}


def baseline_hero_slot(store, hero):
    """sections.json 30702 的官服 heroSlot 基线（默认账号外的账号走自己目录）。"""
    path = sections_path(store)
    if not path:
        return {"lv": 0, "exp": 0}
    try:
        st = _os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        if key in _BASELINE_SLOT_CACHE:
            slots = _BASELINE_SLOT_CACHE[key]
        else:
            with open(path, "r", encoding="utf-8") as f:
                secs = _json.load(f)
            frames = (secs.get("30702") or {}).get("frames") or []
            slots = (frames[0].get("heroSlot") or {}) if frames else {}
            _BASELINE_SLOT_CACHE.clear()
            _BASELINE_SLOT_CACHE[key] = slots
        rec = slots.get(str(int(hero))) or {}
        return {"lv": int(rec.get("lv") or 0), "exp": int(rec.get("exp") or 0)}
    except Exception as e:
        print("[!] ath_catalog 30702 heroSlot 基线读取失败: %s" % e)
        return {"lv": 0, "exp": 0}


# ------------------------------------------------------------------ 登录回灌
def patch_detail_batch(store, raw):
    """把账号叠加层灌进一帧 30728（装配/卸载/重构保存冷启保持）。"""
    cls = _R.REG.msg_class("proto_csmsg.SC_ATH_DetailBatch")
    if cls is None or not raw:
        return raw
    ov = overlay(store)
    if not ov.get("chips") and not ov.get("deleted"):
        return raw
    try:
        m = cls()
        m.ParseFromString(raw)
        changed = False
        for uid in ov.get("deleted") or []:
            try:
                k = int(uid)
            except (TypeError, ValueError):
                continue
            if k in m.data:
                del m.data[k]
                changed = True
        for uid in (ov.get("chips") or {}).keys():
            try:
                k = int(uid)
            except (TypeError, ValueError):
                continue
            if k not in m.data:
                continue
            obj = complete(store, uid)
            if obj is None:
                continue
            m.data[k].Clear()
            _json_format.ParseDict(obj, m.data[k], ignore_unknown_fields=True)
            changed = True
        return m.SerializeToString() if changed else raw
    except Exception as e:
        print("[!] ath_catalog 30728 回灌失败（保留基线）: %s" % e)
        return raw
