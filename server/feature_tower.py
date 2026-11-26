#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无尽塔（DUNGEONTOWER 11 条）—— 探险「进阶」页的爬塔玩法。

## 为什么之前点「进阶 → 恩格玛黑洞」没反应

2026-11-12 20:09 官服抓包（`captures/cap_res_2.pcap`，进黑洞打穿 126C 一局）
拿到整条链路的真值：

    35001 CS_DUNGEONTOWER_Enter{towerId=1, floorId=126, formInfo, ...}
      → 35002 SC_DUNGEONTOWER_Enter  **0B（官方就是空包，只回 ret=0）**
      → 32501 SC_BATTLE_NtfEnter    1212B（dungeonId = **27126**）
      → 33001 SC_BATTLE_NtfMonsterData 1107B
    …… 打完之后 ……
    33103 CS_BATTLE_BattleSettle{win=true, misc.totalFrame=568}
      → 33104 SC_BATTLE_BattleSettle 0B
      → 32503 SC_BATTLE_NtfOverRewards{result, syncUpdateDiff.flag{16,11,29},
                                       syncUpdateDiff.dungeonTower.update[
                                         {towerId:1, currentCompletedId:126, frame:568}]}

在此之前 `server/` 里 **35001 零命中**：客户端发请求后没有任何应答，进塔按钮
点了就停在加载态；`dungeonTower` 也不在 `SyncUpdateDiff` 的 flag 映射里，
即使写了进度也不会回显。

## 关键推导（抓包 + 配置表双向校验）

* **dungeonId 不是随手编的**：`dungeon_tower` 表 220 行按 `tower_type` 分组，
  `tower_type=1` 200 行（`level_num` 1..200）、`101`/`102` 各 10 行。
  官方 `dungeonId=27126` 与 `(tower_type=1, level_num=126)` 的那行 id 完全相等，
  所以 `dungeon_id = dungeon_tower[tower_type==towerId && level_num==floorId].id`，
  查不到才退回 `27000 + floorId`。
* **towerId 语义**（`dungeon_tower_type` 表 + 本地化）：
  `1` = 广域寻奇（恩格玛黑洞，200 层，界面「挑战进度 125/200」正好对上
  基线 `35004` 里的 `currentCompletedId=125`）；`101` = 微子裂变、`102` = 能级跃迁
  （各 10 层，带 `racing` 计时排行段）。
* **frame 是"本场耗时帧数"**，来自 CS 33103 的 `misc.totalFrame`，
  官方回填值 568 与上报一致 —— 所以结算时回填上报值，不自己编。

## 四条命令

| CS | 做什么 | 应答 |
|---|---|---|
| 35001 Enter | 记「正在打哪座塔的第几层」 | 35002（0B）+ 32501（dungeonId 真值） |
| 35003 Detail | 打开塔界面 | 35004 = 录制基线 `towerData` + 本地进度覆盖 |
| 35006 Pick | 领层奖励 | 35007（ret=0），`rewardMask` 记账 |
| 35010 HeroPassDetail | 读英雄塔通关详情 | 35011（`stats[]`，无 per-hero 真值则空 repeated） |

## 诚实边界

* 塔内掉落/首通奖励仍走 `feature_battle` 的 `stage_rewards` 配置真值，
  本模块**不编造**奖励数值；只负责层进度与入口。
* `35007` 官服抓包里没出现（那次打完没点领奖），但 2026-11-22 核实客户端弹窗
  读本地 `racingCfg.reward_ids/nums`（奖励清单不在网络上飞，ISSUES §2 机理），
  真值在 `dungeon_tower_racing[towerId][rewardId]`。`35006` 现按 (towerId,
  rewardId) 查表 → `backpack.grant` 真发 + `syncUpdateDiff.resource` 回显 +
  独立幂等桶 `tower_racing_grants`；不是伪造发放帧，是按配置真值发货（FAKE-05 ✅）。
* 35008 排行榜需官服抓包（单机无排行真值），本模块不接管；35010 的 heroPass
  可由账号本地塔进度派生，已接入 35011（见 `_hero_pass_stats`）。
* 35011 的 `stats[]`（heroId/cnt/rate）：`tower_hero_data` 只有 cd/coin/sell
  公式、`dungeon_tower` 只有层信息，账号侧也无「某英雄某塔通关数/占比」真相源，
  因此**没有 per-hero 真值就回空 repeated**（客户端 `pairs(stats)` 安全），
  严禁编造 cnt/rate 或名次。客户端该 SC 只 AddWaitData、无 HandleDiff。
"""
import gzip
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
from google.protobuf import json_format  # noqa: E402

# cs -> (配对 sc, 动作)
TOWER_OPS = {
    35001: (35002, "enter"),
    35003: (35004, "detail"),
    35006: (35007, "pick"),
    35010: (35011, "hero_pass_detail"),
}

STATE_FILE = "dungeon_tower"
# 塔战会话有效期（秒）：进塔到结算超过这个时长就不认（挂机/切号/停服重开）
PENDING_TTL = 4 * 3600
# 查表失败时的兜底：`dungeon_tower` 里 tower_type=1 的 id 就是 27000 + level_num
FALLBACK_BASE = 27000

_TABLES = None


def _tables():
    global _TABLES
    if _TABLES is None:
        p = os.path.join(HERE, "data", "config_tables.json.gz")
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                d = json.load(f)
            _TABLES = d.get("tables", d)
        except Exception as e:
            print("[!] feature_tower 配置表读取失败: %s" % e)
            _TABLES = {}
    return _TABLES


def _rows(name):
    """把 `{id: row}` 或 `[row]` 统一成 row 列表。"""
    t = _tables().get(name) or {}
    return list(t.values()) if isinstance(t, dict) else list(t)


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _racing_rewards(tower_id, reward_id):
    """35006 竞速奖励真值：``dungeon_tower_racing[towerId][reward_id]``。

    客户端 ``UIDungeonTowerRacing:_OnRacingRewardPick`` 的奖励弹窗读**本地配置**
    ``racingCfg.reward_ids/reward_nums``（奖励清单不在网络上飞，见 ISSUES §2），
    服务端只要回 ret=0 就能弹对窗；此前只记 ``picked`` 不发货 ⇒ 弹窗有、背包不加
    （FAKE-05）。这里按 CS 上报的 (towerId, rewardId) 查同一张配置表折算真值，
    查不到返回 []（不编造），调用方据此决定发不发。

    表结构：``{towerId: [row, ...]}``，row 含 reward_id/reward_ids/reward_nums；
    towerId 来自 CS（101/102 竞速塔），reward_id 是玩家领取的档位。
    """
    tid, rid = _as_int(tower_id), _as_int(reward_id)
    rows = (_tables().get("dungeon_tower_racing") or {}).get(str(tid)) or []
    for row in rows:
        if not isinstance(row, dict) or _as_int(row.get("reward_id")) != rid:
            continue
        out = {}
        ids, nums = row.get("reward_ids") or [], row.get("reward_nums") or []
        for i, iid in enumerate(ids):
            iid, num = _as_int(iid), _as_int(nums[i] if i < len(nums) else 0)
            if iid > 0 and num > 0:
                out[iid] = out.get(iid, 0) + num
        return list(out.items())
    return []


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _blank():
    return {"towers": {}, "active": {}, "picked": {}, "attempts": 0,
            "history": []}


def _load(ctx):
    st = dict(ctx.store.load(STATE_FILE, _blank()) or {})
    for k, v in _blank().items():
        st.setdefault(k, v if not isinstance(v, (dict, list)) else type(v)(v))
    return st


def _save(ctx, st):
    st["history"] = (st.get("history") or [])[-100:]
    ctx.store.save(STATE_FILE, st)


def _hero_pass_stats(ctx, d):
    """35011 的 `stats[]` 真值（heroId/cnt/rate）——只透传账号真实记录。

    已核对配置真相源：`tower_hero_data` 仅 hero_id→cd/coin/sell 公式，
    `dungeon_tower` 仅层信息，均无「某英雄在某塔的通关数/占比」；账号塔状态
    也没有按英雄的通关明细。因此没有 per-hero 真值时返回 []（repeated 空安全），
    **不编造 cnt/rate、不伪造名次**。若将来账号侧真写入了 heroPass 明细，
    这里按原值透传（仍不做插值/估算）。
    """
    st = _load(ctx)
    tower_id = _as_int(d.get("towerId"))
    rec = st.get("towers", {}).get(str(tower_id)) or {}
    out = []
    for row in (rec.get("heroPass") or []):
        if not isinstance(row, dict):
            continue
        hero_id = _as_int(row.get("heroId"))
        if hero_id <= 0:
            continue
        out.append({"heroId": hero_id,
                    "cnt": _as_int(row.get("cnt")),
                    "rate": _as_int(row.get("rate"))})
    return out


def dungeon_id(tower_id, floor_id):
    """`dungeon_tower` 真值：tower_type=towerId 且 level_num=floorId 的那行 id。

    官方实证：towerId=1 / floorId=126 → dungeonId=27126（抓包 32501）。
    """
    tower_id, floor_id = _as_int(tower_id), _as_int(floor_id)
    if floor_id <= 0:
        return 0
    for r in _rows("dungeon_tower"):
        if (_as_int(r.get("tower_type")) == tower_id
                and _as_int(r.get("level_num")) == floor_id):
            return _as_int(r.get("id"))
    return FALLBACK_BASE + floor_id


def tower_total_level(tower_id):
    """塔总层数（界面「125/200」的分母）。"""
    for r in _rows("dungeon_tower_type"):
        if _as_int(r.get("id")) == _as_int(tower_id):
            return _as_int(r.get("total_level"))
    return 0


def _ntf_enter(dungeon):
    """SC_BATTLE_NtfEnter —— 只填 dungeonId。

    基线 32501 带 role/player/fairy 全量（我方队伍静态数据），客户端会以
    本地编队覆盖；探索战斗（32508）走同一条路已经真机验收，这里保持一致，
    不额外编造 role 段。
    """
    raw, _ = Response.build(
        32501, fill=lambda m: setattr(m, "dungeonId", int(dungeon)))
    return raw


_BASE_CACHE = None


def _tower_base():
    """官服 `SC_DUNGEONTOWER_Detail.towerData` 基线（`data/tower_base.json`）。

    固化成资产而不是每次读 `state/sections.json`：后者按账号分目录、且
    `Dispatcher.sections_path` 只在登录后才赋值，未登录/冷启动时是 None。
    """
    global _BASE_CACHE
    if _BASE_CACHE is None:
        p = os.path.join(HERE, "data", "tower_base.json")
        try:
            with open(p, "r", encoding="utf-8") as f:
                _BASE_CACHE = json.load(f).get("towerData") or {}
        except Exception as e:
            print("[!] tower_base.json 读取失败（塔详情退化为仅本地进度）: %s" % e)
            _BASE_CACHE = {}
    return json.loads(json.dumps(_BASE_CACHE))


# ------------------------------------------------------------ 主 handler
def _tower_handler(ctx, cs_cmd, payload):
    ent = TOWER_OPS.get(int(cs_cmd))
    if not ent:
        return None
    sc, op = ent
    req = decode_req(int(cs_cmd), payload)
    d = {}
    if req is not None:
        try:
            d = json_format.MessageToDict(
                req, preserving_proto_field_name=True,
                use_integers_for_enums=True)
        except Exception:
            d = {}
    st = _load(ctx)
    out = []
    fill = None
    ack_flags = ()    # 写类 ack 需置的 diff flag（如竞速领奖的 RESOURCE）
    ntf = []          # [(sc, raw)] —— 官方顺序：先 ack(35002) 再推 32501

    if op == "enter":
        tower_id = _as_int(d.get("towerId"))
        floor_id = _as_int(d.get("floorId"))
        rec = st["towers"].get(str(tower_id)) or {}
        if floor_id <= 0:
            # 客户端没带层号：按「已通关 + 1」进下一层
            floor_id = _as_int(rec.get("currentCompletedId")) + 1
        st["active"] = {"towerId": tower_id, "floorId": floor_id,
                        "at": _now_iso()}
        st["attempts"] = _as_int(st.get("attempts")) + 1
        dungeon = dungeon_id(tower_id, floor_id)
        if dungeon > 0:
            raw = _ntf_enter(dungeon)
            if raw is not None:
                ntf.append((32501, raw))
        ctx.log("[tower] enter tower=%s floor=%s -> dungeonId=%s"
                % (tower_id, floor_id, dungeon))

    elif op == "detail":
        data = {"towerData": _tower_base()}
        towers = (data.setdefault("towerData", {})
                      .setdefault("towers", []))
        by_id = {_as_int(t.get("towerId")): t for t in towers
                 if isinstance(t, dict)}
        for tid, rec in (st.get("towers") or {}).items():
            tid_i = _as_int(tid)
            local = _as_int(rec.get("currentCompletedId"))
            local_frame = _as_int(rec.get("frame"))
            if tid_i in by_id:
                node = by_id[tid_i]
                node["currentCompletedId"] = max(
                    _as_int(node.get("currentCompletedId")), local)
                if local_frame > 0:
                    node["frame"] = local_frame
            else:
                node = {"towerId": tid_i,
                        "currentCompletedId": local,
                        "frame": local_frame}
                towers.append(node)
                by_id[tid_i] = node

        def _fill(m):
            if not data:
                return
            json_format.ParseDict(data, m, ignore_unknown_fields=True)

        fill = _fill if data else None

    elif op == "pick":
        tower_id = _as_int(d.get("towerId"))
        reward_id = _as_int(d.get("rewardId"))
        got = st["picked"].setdefault(str(tower_id), [])
        if reward_id and reward_id not in got:
            got.append(reward_id)
        # FAKE-05 真发货（2026-11-22）：竞速档奖励真值在 dungeon_tower_racing，
        # 按 (towerId, rewardId) 查表 → backpack.grant 落背包 + 账本 + diff。
        # 幂等用独立桶 tower_racing_grants（key=towerId:rewardId），重发不刷包；
        # 查不到真值或有 ctx 无发货能力时回 ret=0，不弹空奖励、不伪造资源帧。
        rewards = _racing_rewards(tower_id, reward_id)
        grant_diff = None
        store = getattr(ctx, "store", None)
        backpack = getattr(ctx, "backpack", None)
        dedupe_key = "%s:%s" % (tower_id, reward_id)
        if rewards and store is not None and backpack is not None:
            touched, grant_diff = backpack.grant(
                rewards, dedupe_key=dedupe_key, dedupe_bucket="tower_racing_grants")
            if touched:
                ctx.log("[tower] pick 真发货 tower=%s reward=%s items=%r"
                        % (tower_id, reward_id, touched))
        ack_flags = ()
        if grant_diff is not None:
            # 把 resource diff 灌进 35007 的 syncUpdateDiff；flag 交给 Response.build
            # 校验成对（35007 需登记 DIFF_KEEP_CMDS，否则 _apply_patches 会清空 diff）。
            def _fill(m):
                m.syncUpdateDiff.resource.ParseFromString(grant_diff)
            fill = _fill
            ack_flags = ("RESOURCE",)
        ctx.log("[tower] pick tower=%s reward=%s rewards=%r"
                % (tower_id, reward_id, rewards))

    elif op == "hero_pass_detail":
        # 35011 只 AddWaitData、无 HandleDiff；stats 空 repeated 安全。
        # 真值仅来自账号已记录的 heroPass 明细，无则空，不编造 cnt/rate。
        stats = _hero_pass_stats(ctx, d)

        def _fill(m):
            for s in stats:
                e = m.stats.add()
                e.heroId = int(s["heroId"])
                e.cnt = int(s.get("cnt", 0))
                e.rate = int(s.get("rate", 0))

        fill = _fill
        ctx.log("[tower] hero_pass tower=%s floor=%s -> stats=%d"
                % (_as_int(d.get("towerId")), _as_int(d.get("floorId")),
                   len(stats)))

    st["history"].append({"cs": int(cs_cmd), "op": op, "at": _now_iso(),
                          "args": {k: d[k] for k in list(d)[:5]}})
    _save(ctx, st)

    out += _emit_ack(ctx, sc, fill=fill, flags=ack_flags)
    for c, raw in ntf:
        frame = ctx.emit(c, raw, "tower")
        if frame:
            out.append(frame)
    return out or None


def _emit_ack(ctx, sc, fill=None, flags=()):
    ack, _ = Response.build(sc, fill=fill, flags=flags)
    if ack is None:
        return []
    frame = ctx.emit(sc, ack, "tower")
    return [frame] if frame else []


# ------------------------------------------------------------ 结算联动
def settle_update(ctx, win, total_frame=0):
    """塔战结算：推进层进度，返回 `syncUpdateDiff.dungeonTower` 片段。

    由 `feature_battle` 在 33103 结算时调用（塔战没有 32508，只能靠本模块
    记下的 `active` 识别）。`win=False` 只清 active，不推进层。

    :return: `{"update": [{towerId, currentCompletedId, frame}]}` 或 None
    """
    st = _load(ctx)
    act = st.get("active") or {}
    tower_id = _as_int(act.get("towerId"))
    if tower_id <= 0:
        return None
    # TTL 护栏：进塔后隔太久才结算（挂机/切号/停服重开）不认，避免把无关战斗
    # 记成塔层。4 小时足够覆盖一场塔战的正常时长。
    try:
        at = time.mktime(time.strptime(str(act.get("at")), "%Y-%m-%dT%H:%M:%S"))
        if time.time() - at > PENDING_TTL:
            print("[!] 塔会话已过期（%.0f 分钟前），忽略本次结算"
                  % ((time.time() - at) / 60.0))
            st["active"] = {}
            _save(ctx, st)
            return None
    except Exception:
        pass
    if not win:
        st["active"] = {}
        _save(ctx, st)
        return None
    floor_id = _as_int(act.get("floorId"))
    rec = st["towers"].setdefault(str(tower_id), {})
    cur = max(_as_int(rec.get("currentCompletedId")), floor_id)
    rec["currentCompletedId"] = cur
    frame = _as_int(total_frame)
    if frame > 0:
        rec["frame"] = frame
    rec["lastClearAt"] = _now_iso()
    st["active"] = {}
    _save(ctx, st)
    ctx.log("[tower] settle tower=%s floor=%s -> completed=%s frame=%s"
            % (tower_id, floor_id, cur, rec.get("frame")))
    return {"update": [{"towerId": tower_id, "currentCompletedId": cur,
                        "frame": _as_int(rec.get("frame"))}]}


# ------------------------------------------------------------ 登记
def register_all():
    REGISTRY.register(Feature(
        "dungeon_tower", sorted(TOWER_OPS), STATE_FILE, "P1", _tower_handler,
        shape_from="captures/cap_res_2.pcap(35001->35002 0B + 32501 dungeonId"
                   " 27126; 32503 dungeonTower.update) + config:dungeon_tower"))


register_all()
