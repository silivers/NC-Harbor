#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 养成深度（续）：宿舍 / 家园（Dorm）编辑与摆件 15 条写类 CS。

走 feature_restore 框架（解析 → 落盘 → 构造 ret=0 SC），由 feature_handlers.register_all
统一登记进全局 REGISTRY，经 WriteHandlers 委托分发。

覆盖（FEATURE_GAPS §3-G「宿舍/家园」，除已本地演算的 30841 与详情类 30817）：
  30811 房间分解 / 30813 购买 / 30815 房屋编辑 / 30819 房间编辑 /
  30821 绑定人形 / 30823 房间改名 / 30835 房间换位 / 30837 保存对话 /
  30839 一键绑定 / 30844 解锁简要 / 30846 房屋房间绑定解绑 /
  30860 串门 / 30862 随机串门 / 30864 串门好感 / 30866 串门可用集合

诚实边界（离线单机，2026-11-22 联机无害化更新）：
- 宿舍状态落盘 write/dorm.json（房屋/绑定人形/房间/对话），并对 30813/30819/
  30823/30821/30839/30837 做语义字段累加，使「操作后状态可回查」。
  串门（30860/30862/30864/30866）是访问他人宿舍的联机行为，**不再落
  visits、不再回灌 visitByMe**；30861/30863 回带安全空 rooms 的 ack
  （不 SetInParent 客户端 pairs(nil) 崩）。见 NETWORK_MODULE_NEUTRALIZATION.md。
- 30817 详情仍走静态分片（官服 1673B 的 30818 基线，本模块不接管路由），
  但在 `_apply_patches` 出口用 `patch_detail()` 把账号落盘状态**叠加到基线上**（A3 模式，
  与 30702 ATH / 30502 账号进度同构）。不构造 syncUpdateDiff、不需要 DIFF_KEEP_CMDS。
- 10005 含 dormData 段，但**不注入**（避免填错子消息让 10005 解析崩溃，
  且 30818 已是客户端真正读取的详情帧）。
- 只覆盖基线上已存在的 house/room 节点的 name/wallId/floorId/door；
  visit.visitByMe 属联机串门痕迹，2026-11-22 起不再回灌；heroTalk 的
  uint32 值语义、绑定人形字段、舒适度数值均未采到官服真值 → 保持基线，
  不编造。
- 30841 舒适度奖励已在 DOMAIN_CALC_ROUTES 本地演算 → 不重复。
"""
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
import state_store  # noqa: E402
from google.protobuf import json_format  # noqa: E402
from nc_registry import REG  # noqa: E402


def _to_dict(req):
    try:
        return json_format.MessageToDict(req, preserving_proto_field_name=True)
    except Exception:
        return {}


# ------------------------------------------------------------ 语义 mutator
def _d_purchase(d, st):
    # 2026-11-24 真机回归发现的覆盖式丢字段：旧版直接整体赋值
    # `houses[hid] = {"purchased": True}`，把已落盘的 rooms/name 全抹掉。
    # 购买房屋只是追加 purchased 标记，不能覆盖同节点的其它状态。
    hv = st.setdefault("houses", {}).setdefault(str(d.get("houseId", 0)), {})
    hv["purchased"] = True
    return st


def _d_room_edit(d, st):
    # 2026-11-24 真机回归：30823 改名后紧接 30819 改墙纸，旧版整体替换
    # `rooms[rp] = {wallId,floorId,door}` 把刚落盘的 name 抹掉，冷启后
    # patch_detail 回灌 30818 就没有名字（玩家侧表现为「改名重登丢失」）。
    # 房间编辑只更新本次带过来的字段，未出现的字段一律保留；None 不写盘。
    h, rp = str(d.get("houseId", 0)), str(d.get("roomPos", 0))
    room = st.setdefault("houses", {}).setdefault(h, {}).setdefault("rooms", {}).setdefault(rp, {})
    for k in ("wallId", "floorId", "door"):
        if d.get(k) is not None:
            room[k] = d[k]
    return st


def _d_rename_room(d, st):
    h, rp = str(d.get("houseId", 0)), str(d.get("roomPos", 0))
    st.setdefault("houses", {}).setdefault(h, {}).setdefault("rooms", {}).setdefault(rp, {})["name"] = d.get("name")
    return st


def _d_bind(d, st):
    # data 为 BindUnBind 消息：30821 是单条（opt:msg），30839 是 repeated。
    # 协议字段（已核对 all.proto）：heroId:int64 / houseId:int32 / roomPos:int64 /
    # elemIdx:int32 / bindHero:**bool**（绑定标志，不是人形 id）。
    # 落盘语义：bindHero=True 且 heroId>0 → roomPos -> heroId；bindHero=False → 解绑。
    #
    # ⚠️ 旧实现 `hid = entry.get("heroId") or entry.get("bindHero")` 把 BOOL 当
    # heroId：只带 {roomPos:3, bindHero:true} 时会落盘 {"3": true}（脏状态）。
    # 2026-11-23：绑定关系从 `houses._bound` 提升为独立 `bound` 段。
    data = d.get("data") or []
    if isinstance(data, dict):
        data = [data]
    bh = st.setdefault("bound", {})
    for entry in data:
        if not isinstance(entry, dict):
            continue
        rp = entry.get("roomPos") if entry.get("roomPos") is not None else entry.get("pos")
        if rp is None:
            continue
        # bindHero 未出现时按 proto 默认 False（= 解绑），不再默认 True
        if not bool(entry.get("bindHero", False)):
            bh.pop(str(rp), None)
            continue
        try:
            hid = int(entry.get("heroId") or 0)
        except (TypeError, ValueError):
            hid = 0
        if hid > 0:
            bh[str(rp)] = hid
    return st


def _d_hero_talk(d, st):
    hid, idx = str(d.get("heroId", 0)), d.get("index")
    st.setdefault("heroTalks", {}).setdefault(hid, [])
    if idx is not None and idx not in st["heroTalks"][hid]:
        st["heroTalks"][hid].append(idx)
    return st


# 30860/30862/30864/30866 串门（访问他人宿舍）本质是联机行为：
# 单机服务端没有可访问的"别人"，旧实现落盘 visits 并记录"我访问了谁"
# 是伪造联机状态。2026-11-22 联机无害化后：这四条 mut 全为 None，
# 只在 log 里留一条审计（本地行为痕迹，不产生联机真相）。
DORM_OPS = {
    30811: (30812, None),
    30813: (30814, _d_purchase),
    30815: (30816, None),
    30819: (30820, _d_room_edit),
    30821: (30822, _d_bind),
    30823: (30824, _d_rename_room),
    30835: (30836, None),
    30837: (30838, _d_hero_talk),
    30839: (30840, _d_bind),
    30844: (30845, None),
    30846: (30847, None),
    30860: (30861, None),   # 串门：无害化，不落 visits
    30862: (30863, None),   # 随机串门：无害化
    30864: (30865, None),   # 串门好感：无害化，不落 visits
    30866: (30867, None),   # 串门可用集合：无害化（msgCS 由 wire_contract 保护）
}

# 串门详情 SC 的 `rooms` 是 singular message（DormVisitOut）；客户端
# DormController:RecvDormOtherDetailData 成功分支无条件 `pairs(msg.rooms.data)`，
# 不 SetInParent 会 LuaException。回空必须回"安全的空"——补空实例。
_VISIT_ROOMS_SC = frozenset((30861, 30863))


def _store(ctx):
    """账号级 ``DormStateStore``；拿不到 write_dir 时返回 None（降级写旧桶）。"""
    wd = getattr(getattr(ctx, "store", None), "dir", None)
    if not wd:
        return None
    import dorm_state as DS
    return DS.DormStateStore(wd)


def _request_key(cs_cmd, d):
    """幂等键：CS 不带包序号，用「命令 + 请求内容指纹」。

    这些操作本身是幂等的状态赋值（把 wallId 设成 10、把房间绑定到某人），
    所以「同一内容重发」等价于「同一次操作的重放」——用内容指纹当键既不会
    误吞玩家连续两次相同意图，又能挡住重连重发带来的重复记账。
    """
    try:
        blob = json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = str(d)
    return "cs%d:%s" % (int(cs_cmd),
                        hashlib.md5(blob.encode("utf-8")).hexdigest()[:16])


def _dorm_handler(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    op = DORM_OPS.get(int(cs_cmd))
    if not op:
        return None
    sc, mut = op
    d = _to_dict(req)
    st = _store(ctx)
    if st is not None:
        def _mutate(doc, _mut=mut, _d=d, _cs=int(cs_cmd)):
            view = {"houses": doc["houses"], "bound": doc["bound"],
                    "heroTalks": doc["heroTalks"]}
            if _mut:
                _mut(_d, view)
            # view 与 doc 共享同一批可变对象（dict 引用），改 view 即改 doc
            return state_store.StateResult(
                "dorm:%d" % _cs, value=1, changed=bool(_mut),
                at=state_store.now(), reason="cs", source="cs:%d" % _cs,
                idem_key=_request_key(_cs, _d))

        st.update(_mutate, op="cs%d" % int(cs_cmd), source="cs:%d" % int(cs_cmd),
                  idem_key=_request_key(cs_cmd, d))
    else:
        # 降级：没有 write_dir 时退回旧桶（log 仍不写，审计交运行日志）
        store = ctx.store.load("dorm")
        if mut:
            store = mut(d, store)
        ctx.store.save("dorm", store)
    # 请求流水改走运行日志（原先 append 进 dorm.json 的 log 数组，200 条上限，
    # 与状态混装且账本里看不见）
    ctx.log("dorm cs=%d req=%s" % (int(cs_cmd), d))

    if sc in _VISIT_ROOMS_SC:
        # 空 rooms 实例：pairs(rooms.data) 空表安全，不崩、不造他人宿舍。
        def fill(m):
            m.rooms.SetInParent()

        ack, _ = Response.build(sc, fill=fill)
    else:
        ack, _ = Response.build(sc)
    return [ctx.emit(sc, ack, "dorm")] if ack is not None else None


# ------------------------------------------------------------ 详情回灌（30818）
def patch_detail(out, store):
    """SC_DORM_GlobalDetail(30818) 下发前，把账号落盘状态叠加到静态基线上。

    形状依据（不是猜）：
      - 官服 2026-11-12 13:10 抓包 ``official_1310_down.json`` 的 1673B 30818 帧；
      - ``msg_dorm.pb`` 的 ``DormHouse``/``DormRoom``/``DormVisit`` 定义：
        ``house[houseId].data[roomPos] -> {name, wallId, floorId, door, unbind}``、
        ``visit.visitByMe -> repeated uint64``。

    纪律：只覆盖基线里**已经存在**的 house/room 节点；基线没有的房间一律跳过，
    绝不凭空造房间/家具/舒适度（那是编造官服数值）。heroTalk 是
    ``map<uint32,uint32>``，账号侧存的是对话 index 列表，值的数值语义未采到
    真值 → 保持基线不动。返回 None = 不改字节（沿用原应答）。
    """
    if not out or store is None:
        return None
    try:
        wd = getattr(store, "dir", None)
        if wd:
            import dorm_state as DS
            snap = DS.DormStateStore(wd).snapshot()
            st = {"houses": snap["houses"]}
        else:
            st = store.load("dorm") or {}
    except Exception:
        return None
    if not st:
        return None

    room_patches = {}
    for hid, hv in (st.get("houses") or {}).items():
        if not str(hid).isdigit() or not isinstance(hv, dict):
            continue
        for rp, rv in (hv.get("rooms") or {}).items():
            if not str(rp).isdigit() or not isinstance(rv, dict):
                continue
            kv = {k: rv[k] for k in ("name", "wallId", "floorId", "door")
                  if rv.get(k) is not None}
            if kv:
                room_patches[(int(hid), int(rp))] = kv
    # 联机无害化（2026-11-22）：不再回灌 visits → visitByMe。
    # 串门是访问他人宿舍的联机行为，单机无可访问的"别人"，回灌历史
    # visits 等于伪造联机痕迹。仅回灌单机养成真值（房间装修/改名/门）。
    if not room_patches:
        return None

    cls = REG.msg_class("proto_csmsg.SC_DORM_GlobalDetail")
    if cls is None:
        return None
    m = cls()
    try:
        m.ParseFromString(out)
    except Exception:
        return None

    applied = 0
    for (hid, rp), kv in room_patches.items():
        # protobuf map：用 `in` 判存在，避免 upb 的 map.get 兼容差异；
        # 基线无此房屋/房间就不造（形状未采到真值）。
        if hid not in m.house:
            continue
        house = m.house[hid]
        if rp not in house.data:
            continue
        room = house.data[rp]
        try:
            if "name" in kv:
                room.name = str(kv["name"])
            if "wallId" in kv:
                room.wallId = int(kv["wallId"] or 0)
            if "floorId" in kv:
                room.floorId = int(kv["floorId"] or 0)
            if "door" in kv and isinstance(kv["door"], dict):
                json_format.ParseDict(kv["door"], room.door,
                                      ignore_unknown_fields=True)
            applied += 1
        except Exception as e:
            print("[!] 30818 房间回灌跳过 hid=%s rp=%s: %s" % (hid, rp, e))
    if not applied:
        return None
    return m.SerializeToString()


# ------------------------------------------------------------ 登记
def register_all():
    for cs in DORM_OPS:
        REGISTRY.register(Feature(
            "dorm_%d" % cs, [cs], "dorm", "P2", _dorm_handler,
            shape_from="none(10005 dormData 不注入；30818 详情基线叠加账号状态)"))


register_all()
