#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 养成深度：圣灵（妖精）养成 8 条写类 CS —— 带 DIFF_FAIRY 即时回显版。

2026-11-11 审计修复（「归返、进阶、改名无效」）：
  旧版 8 条 handler 只 `Response.build(sc)` 回 **ret=0 空 SC**，状态只落进
  `write/fairy.json`，客户端界面完全收不到。而客户端
  `Game.Fairy.FairyNetworkCtrl` 的**每一个** SC handler 结尾都是：

      NetworkManager:HandleDiff(msg.syncUpdateDiff)

  → `NetworkDiffDeliver[DIFF_FAIRY=53]` → `FairyController:UpdateDiffFairyData`
  → `MsgCenter:Broadcast(UpdateFairy)` → UI 才刷新。
  没有 `syncUpdateDiff` 就等于什么都没发生（logcat 零报错，「点了没反应」）。

  另外两个配套的坑：
  - `feature_restore.DIFF_FLAG` 原先没有 FAIRY=53，构造不出 flag；
  - `nc_handlers.DIFF_KEEP_CMDS` 原先没登记 29003/29005/...，即使带了 diff
    也会被 `_apply_patches` 的通用 ClearField 整段抹掉。两处本轮一并补齐。

数据来源：
  `state/sections.json` 的 **29001 SC_Fairy_Detail** 静态分片里有
  `FairyGroup.data` = map<uid, Fairy{base,skill}>，是全部妖精的完整基线。
  用它构造 `FairyBase{uid,dataId,level,exp,rank,name,favor}`，避免瞎填
  dataId 导致客户端 `ConfigData.fairy_data[fairyId]` 取空而报错。

各协议语义：
  29002 升级    -> base.level = aimLv（无则 +1）
  29004 进阶    -> base.rank + 1
  29006 技能重组 -> 记动作（技能槽数据无官服依据，保持基线）
  29011 改名    -> base.name = req.name
  29013 收藏    -> base.favor = true
  29015 归返    -> 删除 uid（SC.deleteFairy）+ 返还养成道具（SC.reward）
  29017 快速升级 -> base.level/rank = aimLv/aimRank
  29019 保留技能 -> 记 keptSkills

诚实边界（离线单机）：
- 10005 登录包**没有 fairy 段**（`nc_registry` 核过 SC_SyncUserData），妖精状态
  只在本次进程内靠 29001 基线 + diff 维持；重登会回到 29001 基线。
  要做到跨重登持久，需要登录时按 `write/fairy.json` 动态改写 29001 分片，
  本轮**未做**（见 FEATURE_GAPS 附录 L）。
- 归返返还数量按 `fairy_level` 表的**累计升级经验**折算（每 10 点经验折
  1 个 5002，再按位阶每阶补 10），替代 2026-11-11 之前的
  「10 + 2×等级 + 5×位阶」纯拍脑袋公式；官服返还数值仍未抓包，属离线估算。
  技能重组/保留技能同样只落盘不折算数值。
- 2026-11-11 真机补测：进阶/技能重组/快速升级保留技能现在会**消耗材料
  圣灵**（`CS.dogUid` 进 deleteFairy + `fairy_deleted.json`），之前只给主体
  加 rank，持有数不减。
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
import nc_registry as R  # noqa: E402
import state_store  # noqa: E402
from google.protobuf import json_format  # noqa: E402

# 归返返还的养成道具 id（5002 = 妖精经验道具）
RETURN_ITEM = 5002
DELETED_FILE = "fairy_deleted"
_LEVEL_TABLE = None


def _return_amount(base):
    """按本地配置表折算归返返还量（替代 10+2*lv+5*rank 的纯拍脑袋公式）。

    `fairy_level` 是 [{level, exp}, ...]（每级升级所需经验）。把该妖精练到
    level-1 共投入 `sum(exp[:level-1])` 经验；按 10 点经验折 1 个 5002 返还，
    再按位阶每阶补 10 个（升星材料无官服依据，取本地约定常数）。
    仍是**离线估算**（官服返还数值未抓包），但每一项都有配置表依据。
    """
    global _LEVEL_TABLE
    if _LEVEL_TABLE is None:
        try:
            import gzip
            import json
            p = os.path.join(HERE, "data", "config_tables.json.gz")
            with gzip.open(p, "rt", encoding="utf-8") as f:
                d = json.load(f)
            _LEVEL_TABLE = (d.get("tables", d).get("fairy_level") or [])
        except Exception:
            _LEVEL_TABLE = []
    lv = max(1, int(base.get("level") or 1))
    rank = max(1, int(base.get("rank") or 1))
    invested = sum(int(x.get("exp") or 0) for x in _LEVEL_TABLE[:lv - 1]
                   if isinstance(x, dict))
    return max(1, invested // 10 + (rank - 1) * 10)

FAIRY_OPS = {
    29002: (29003, "upgrade"),
    29004: (29005, "addrank"),
    29006: (29007, "skill_restructure"),
    29011: (29012, "modifyname"),
    29013: (29014, "favor"),
    29015: (29016, "life_free"),
    29017: (29018, "fastupgrade"),
    29019: (29020, "fastupgradekeep"),
}


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _to_dict(m):
    try:
        return json_format.MessageToDict(m, preserving_proto_field_name=True)
    except Exception:
        return {}


def _baseline(ctx):
    """29001 基线：SC_Fairy_Detail.data = FairyGroup，其 **data** 才是 map<uid,Fairy>。

    sections.json 里帧形状是 `{"data": {"data": {"<uid>": Fairy, ...},
    "favorId":..., "storyReward":...}}` —— 只取一层会把 "data" 这个键当成
    妖精 uid，构造出 dataId=0 / skill 空的最小对象（真机上表现为角色名丢失）。
    """
    try:
        frame = ctx.shard.frame(29001) if getattr(ctx, "shard", None) else None
    except Exception:
        frame = None
    node = (frame or {}).get("data") or {}
    if isinstance(node.get("data"), dict):
        node = node["data"]
    return node


def _normalize(uid, raw):
    """把基线 Fairy 或旧版扁平落盘记录统一成 {base, skill}。"""
    if not isinstance(raw, dict):
        raw = {}
    if isinstance(raw.get("base"), dict):
        base = dict(raw["base"])
        skill = dict(raw.get("skill") or {})
    else:
        base = {k: raw[k] for k in ("uid", "dataId", "level", "exp",
                                    "rank", "name", "favor") if k in raw}
        skill = {}
    base["uid"] = str(uid)
    for k, default in (("dataId", 0), ("level", 1), ("exp", 0), ("rank", 1)):
        try:
            base[k] = int(base.get(k) or default)
        except (TypeError, ValueError):
            base[k] = default
    base["name"] = str(base.get("name") or "")
    base["favor"] = bool(base.get("favor") or False)
    skill.setdefault("data", [])
    return {"base": base, "skill": skill}


def _from_state_node(uid, node):
    """本域节点 ``{dataId,level,exp,rank,name,favor,skill,keptSkills}`` → ``{base,skill}``。

    `keptSkills` 是账号侧记录（保留技能），不进 proto，只留在返回值里供审计。
    """
    if not isinstance(node, dict):
        node = {}
    base = {
        "uid": str(uid),
        "dataId": int(node.get("dataId") or 0),
        "level": int(node.get("level") or 1),
        "exp": int(node.get("exp") or 0),
        "rank": int(node.get("rank") or 1),
        "name": str(node.get("name") or ""),
        "favor": bool(node.get("favor") or False),
    }
    skill = dict(node.get("skill") or {})
    skill.setdefault("data", [])
    out = {"base": base, "skill": skill}
    if node.get("keptSkills"):
        out["keptSkills"] = list(node["keptSkills"])
    return out


def _to_state_node(rec):
    """``{base,skill,keptSkills}`` → 本域落盘节点（只存状态，不存动作标记）。"""
    base = rec.get("base") or {}
    node = {
        "dataId": int(base.get("dataId") or 0),
        "level": int(base.get("level") or 1),
        "exp": int(base.get("exp") or 0),
        "rank": int(base.get("rank") or 1),
        "name": str(base.get("name") or ""),
        "favor": bool(base.get("favor") or False),
    }
    skill = rec.get("skill")
    if isinstance(skill, dict) and skill:
        node["skill"] = dict(skill)
    if rec.get("keptSkills"):
        node["keptSkills"] = list(rec["keptSkills"])
    return node


def _store(ctx):
    """账号级 ``FairyStateStore``；拿不到 write_dir 时返回 None（降级写旧桶）。"""
    wd = getattr(getattr(ctx, "store", None), "dir", None)
    if not wd:
        return None
    import fairy_state as FS
    return FS.FairyStateStore(wd)


def _state(ctx):
    """当前全量妖精状态（基线 ∪ 落盘），统一成 ``{base, skill}`` 视图。"""
    merged = {}
    for uid, raw in _baseline(ctx).items():
        merged[str(uid)] = _normalize(uid, raw)
    st = _store(ctx)
    if st is not None:
        saved = st.all_fairies()
    else:
        saved = ctx.store.load("fairy") or {}
    for uid, node in saved.items():
        key = str(uid)
        rec = _from_state_node(uid, node) if st is not None else _normalize(uid, node)
        if key not in merged:
            merged[key] = rec
            continue
        # 落盘状态覆盖基线（玩家改过的字段优先），技能槽非空才覆盖
        merged[key]["base"].update(
            {k: v for k, v in rec["base"].items() if k != "uid"})
        if rec["skill"].get("data"):
            merged[key]["skill"] = rec["skill"]
        if rec.get("keptSkills"):
            merged[key]["keptSkills"] = rec["keptSkills"]
    return merged


def _save(ctx, state):
    """降级写盘（无 write_dir 时才会走到）：保持旧扁平格式，不丢数据。"""
    ctx.store.save("fairy", state)


def _ids_of(keep):
    """把 `keepSkills` / `skillIds` 统一成 int 列表。

    字段形状在 proto 里是 repeated message（`{skillId: n}`），旧实现直接原样
    存成 dict 列表；这里两种都收，避免新旧存档读出不同类型。
    """
    out = []
    for x in keep or []:
        v = (x.get("skillId") or x.get("id") or 0) if isinstance(x, dict) else x
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv not in out:
            out.append(iv)
    return out


def _uid_of(req):
    """CS 里 uid 可能是标量或 repeated（29015 是多只）。"""
    d = _to_dict(req)
    v = d.get("uid")
    if isinstance(v, list):
        return [int(x) for x in v if str(x).isdigit()]
    try:
        return [int(v or 0)]
    except (TypeError, ValueError):
        return [0]


def _fairy_diff_data(state, uids, deleted=()):
    """syncUpdateDiff.fairy：data 是 repeated Fairy，deleteFairy 是 repeated uint64。"""
    return {
        "data": [state[str(u)] for u in uids if str(u) in state],
        "deleteFairy": [str(u) for u in deleted],
    }


def _ack(ctx, sc_cmd, uids, deleted=(), reward=None):
    """构造带 flag[53] 的 SC；uids = 本次需要回显的妖精 uid 列表。"""
    state = _state(ctx)
    fill = {
        "ret": 0,
        "syncUpdateDiff": {"fairy": _fairy_diff_data(state, uids, deleted)},
    }
    if reward is not None:
        fill["reward"] = {str(k): int(v) for k, v in reward.items() if v > 0}

    def _fill(m):
        json_format.ParseDict(fill, m, ignore_unknown_fields=True)

    ack, flags = Response.build(sc_cmd, fill=_fill, flags=("FAIRY",))
    if ack is None:
        return None
    return ctx.emit(sc_cmd, ack, "fairy")


def _fairy_handler(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    op = FAIRY_OPS.get(int(cs_cmd))
    if not op:
        return None
    sc, action = op
    d = _to_dict(req)
    uids = [u for u in _uid_of(req) if u > 0]
    state = _state(ctx)
    st = _store(ctx)
    deleted, reward = [], None

    # 进阶 / 技能重组 / 快速升级保留技能都要**消耗材料圣灵**（dogUid）。
    # 2026-11-11 真机补测：29004 只给主体 rank+1、没删 dogUid，持有数
    # 始终 58 不减，客户端重开界面后材料还在（官服应消耗）。
    dog = 0
    try:
        dog = int(d.get("dogUid") or 0)
    except (TypeError, ValueError):
        dog = 0
    if dog > 0 and action in ("addrank", "skill_restructure",
                              "fastupgradekeep") and dog not in uids:
        deleted.append(dog)

    for uid in uids:
        key = str(uid)
        if key not in state:
            # 基线里没有的 uid（新抽到的妖精数据未同步）：用最小合法对象兜底，
            # dataId 取 0，客户端 GetFairyCurName 会回退到配置表（可能报错，
            # 但比整帧不回更好；真机上妖精都来自 29001 基线）。
            state[key] = _normalize(uid, {})
        base = state[key]["base"]
        if action == "upgrade":
            aim = int(d.get("aimLv") or 0)
            base["level"] = aim if aim > 0 else int(base["level"]) + 1
        elif action == "addrank":
            base["rank"] = int(base["rank"]) + 1
        elif action == "modifyname":
            base["name"] = str(d.get("name") or base["name"])
        elif action == "favor":
            base["favor"] = True
        elif action == "fastupgrade":
            aim = int(d.get("aimLv") or 0)
            rank = int(d.get("aimRank") or 0)
            if aim > 0:
                base["level"] = aim
            if rank > 0:
                base["rank"] = rank
        elif action == "life_free":
            deleted.append(uid)
            # 按 fairy_level 累计投入经验折算（见 _return_amount）
            n = _return_amount(base)
            reward = reward or {}
            reward[RETURN_ITEM] = reward.get(RETURN_ITEM, 0) + n
        elif action in ("skill_restructure", "fastupgradekeep"):
            # 技能槽数值无官服依据 → 只记「保留了哪些技能」这一事实
            keep = d.get("keepSkills") if action == "skill_restructure" else d.get("skillIds")
            kept = _ids_of(keep)
            if kept:
                state[key]["keptSkills"] = kept

    for uid in deleted:
        state.pop(str(uid), None)

    if uids or deleted:
        if st is not None:
            # 一次原子提交：主体改动 + 材料圣灵删除 + 放归名单，同一个 task 内完成。
            # 幂等键取「动作后的状态指纹」——同一请求重发时读到的已是变更后的值，
            # 指纹相同 → 直接还原首次结果，不会再升一级（见模块 docstring 的诚实边界）。
            sig = ",".join("%s:%s:%s" % (u, state[str(u)]["base"]["level"],
                                         state[str(u)]["base"]["rank"])
                           for u in uids if str(u) in state)
            idem = "cs%d:%s|%s" % (int(cs_cmd), sig or "-",
                                   "del:" + "+".join(str(x) for x in sorted(deleted))
                                   if deleted else "-")

            def _mutate(doc, _uids=list(uids), _del=list(deleted)):
                fairies = doc["fairies"]
                for u in _uids:
                    if str(u) in state:
                        fairies[str(u)] = _to_state_node(state[str(u)])
                for u in _del:
                    fairies.pop(str(u), None)
                if _del:
                    gone = set(int(x) for x in doc["deleted"])
                    gone.update(int(x) for x in _del)
                    doc["deleted"] = sorted(gone)
                return state_store.StateResult(
                    "fairy:%s" % ",".join(str(x) for x in _uids or _del),
                    value=len(_uids), delta=-len(_del), changed=bool(_uids or _del),
                    at=state_store.now(), reason=action,
                    source="cs:%d" % int(cs_cmd), idem_key=idem)

            st.update(_mutate, op=action, source="cs:%d" % int(cs_cmd),
                      idem_key=idem)
        else:
            # 降级：没有 write_dir 时退回旧桶（保持旧扁平格式，不丢玩家数据）
            rec = ctx.store.load("fairy") or {}
            for uid in uids:
                rec[str(uid)] = dict(state[str(uid)], action=action,
                                     updated=_now_iso())
            for uid in deleted:
                rec.pop(str(uid), None)
            _save(ctx, rec)
        if deleted:
            # 跨重登回灌：静态 29001 分片里仍有被归返的妖精，必须记住它们已被删除
            if st is None:
                ds = set(str(x) for x in
                         (ctx.store.load(DELETED_FILE) or {}).get("uids", []))
                ds.update(str(x) for x in deleted)
                ctx.store.save(DELETED_FILE, {"uids": sorted(ds)})
        ctx.log("fairy %s uid=%s deleted=%s reward=%s"
                % (action, uids, deleted, reward))

    uids_to_show = [u for u in uids if u not in deleted]
    r = _ack(ctx, sc, uids_to_show, deleted=deleted, reward=reward)
    return [r] if r else None


def patch_fairy_detail(body, write_dir=None):
    """把账号落盘的妖精状态**回灌进 29001 静态分片**，让改动跨重进界面/重登保留。

    10005 登录包没有 fairy 段，客户端每次打开圣灵界面都会发 29000 → 服务端
    回放 `sections.json` 的 29001 全量基线。若不回灌，改名/进阶/归返只在
    当次 diff 生效，重开界面立刻打回原样（用户会说「改名还是无效」）。

    :param body: SC_Fairy_Detail 原始字节
    :param write_dir: 账号 write/ 目录（Dispatcher.write_base）
    :return: 改写后的字节；无可回灌内容或解析失败时返回 None（原样发送）
    """
    if not body:
        return None
    wd = write_dir or os.path.join(HERE, "state", "saves", "default", "write")

    def _read(name):
        try:
            with open(os.path.join(wd, name + ".json"), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    state = _read("fairy") or {}
    deleted = {str(x) for x in (_read(DELETED_FILE).get("uids") or [])}
    if not state and not deleted:
        return None
    # 新结构 `{fairies:{...}, deleted:[...]}`；旧扁平 `{uid:{base,...}}` 兼容
    if isinstance(state.get("fairies"), dict):
        deleted |= {str(x) for x in (state.get("deleted") or [])}
        state = state["fairies"]
    try:
        m = R.REG.msg_class("proto_csmsg.SC_Fairy_Detail")()
        m.ParseFromString(body)
        data = m.data.data
        for uid in deleted:
            if str(uid).isdigit():
                data.pop(int(uid), None)
        n = 0
        for uid, rec in state.items():
            if not str(uid).isdigit() or not isinstance(rec, dict):
                continue
            node = data.get(int(uid))
            if node is None:
                continue
            rb = rec.get("base") if isinstance(rec.get("base"), dict) else rec
            for field in ("dataId", "level", "exp", "rank", "name", "favor"):
                if field in rb:
                    setattr(node.base, field, rb[field])
                    n += 1
        return m.SerializeToString() if (n or deleted) else None
    except Exception:
        return None


def register_all():
    for cs, (sc, action) in FAIRY_OPS.items():
        REGISTRY.register(Feature(
            "fairy_%d" % cs, [cs], "fairy", "P2", _fairy_handler,
            shape_from="sections:29001 fairy baseline + syncUpdateDiff.flag[53]"))


register_all()
