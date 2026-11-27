#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""战斗演出（BATTLE 20 + FIGHT 8）—— 从 L1 空包兜底升级为服务端状态机。

## 为什么这 28 条以前「点了没反应」

协议与客户端 Lua 双向取证（`Game.BattleDungeon.BattleDungeonNetworkCtrl.lua`）：

1. **挑战 ≠ 通关**：`CS_BATTLE_DungeonEnter(32508)` 只带 `stageId`（进副本），
   `CS_BATTLE_BattleSettle(33103)` 才带 `win`（胜负）。通关必须由结算驱动。
   此前 33103 是 L1 空包 → 打赢不落盘、进度不推进；而人形专属副本
   `34525`（`feature_skin_dungeon.py`）又只有 `heroId`、没有胜负字段，
   上一轮删掉「挑战即通关」的错误后，`hero_dungeon.cleared` 就再也没有来源。
   本模块把两条链路接上：32508 记「在打哪关」，34525 记「在打谁的副本」，
   33103 只有 `win=True` 才写通关 + 首通奖励 + 专属副本 cleared。
2. **光回 ack 不够，等待不收敛**：客户端 `StartWait` 同时等一个广播帧——
   `DungeonEnter` 等 `SC_BATTLE_NtfEnter(32501)`（读 `dungeonId`，取不到会
   `error("dungeon stage cfg is null")`），`BattleSettle` 等
   `SC_BATTLE_NtfOverRewards(32503)`。空包兜底永远不推这两帧，客户端就一直
   卡在等待态。本模块在对应 CS 的应答里一并补推。
3. `SC_BATTLE_StartBattleWithForm(33102)` 客户端读 `msg.seed` 作为战斗随机种子，
   空包会拿到 nil。本模块回一个本地 seed 并落盘。

## 诚实边界（离线单机）

- 战斗过程（波次 / 伤害 / 卡牌效果 / 函数卡池概率）是客户端本地演算，服务端
  只做状态记录、等待收敛与结算写回；不伪造官服战斗数值。
- 首通奖励严格取 `stage_rewards.first_clear_rewards(stage_id)` 配置真值；
  查不到就不发，不编造。图内掉落（`NtfOverRewards.innerRewards` 等）留空，
  `result` 只回填 CS 上报的 win。
- FIGHT 8 条是 PVP 决斗协议：单机没有对手，实现为「本地邀请状态机 +
  合法 ack + 明确过期时间」，不假装匹配到真人。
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
import first_clear  # noqa: E402  (P0-05 跨链共享首通去重)
import settlement_service as settle  # noqa: E402  (P0-05 结算扇出)
import quest_progress  # noqa: E402  (P2-04 主线进度真值)

# ------------------------------------------------------------ 协议表
# cs -> (配对 sc, 动作)。命令号来自 server/data/cmdmap.json（514 条 CS 全量）。
BATTLE_OPS = {
    32504: (32505, "quit"),                 # BATTLE_Quit
    32506: (32507, "restart"),             # BATTLE_Restart
    32508: (32509, "enter"),               # BATTLE_DungeonEnter —— 只是挑战
    32510: (32511, "formation"),           # BATTLE_FormationFresh
    32512: (32513, "chip_group"),           # BATTLE_SelectChipGroup
    33101: (33102, "start"),                # BATTLE_StartBattleWithForm
    33103: (33104, "settle"),               # BATTLE_BattleSettle —— 唯一通关来源
    33105: (33106, "alg_select"),           # BATTLE_AlgSelect
    33107: (33108, "alg_giveup"),           # BATTLE_AlgGiveUp
    33109: (33110, "alg_opening"),          # BATTLE_OpeningAlgSelect
    33200: (33201, "card_select"),          # BATTLE_Card_Select
    33202: (33203, "card_enter"),           # BATTLE_Card_Enter
    33204: (33205, "card_refresh"),         # BATTLE_Card_Refresh
    33206: (33207, "card_buy"),             # BATTLE_Card_Buy
    33208: (33209, "card_over"),            # BATTLE_Card_Over（SC 无字段，合法 0B）
    33210: (33211, "card_recover"),         # BATTLE_CARD_Recover_FORM
    33213: (33214, "card_round_next"),      # BATTLE_Card_Round_Next
    33215: (33216, "card_round_select"),    # BATTLE_Card_Round_Select
    33217: (33218, "card_round_reset"),     # BATTLE_Card_Round_Reset
    33219: (33220, "card_round_over"),      # BATTLE_Card_Round_Over
}

# FIGHT：5001/20100 共用 proto_csmsg.CS_FIGHT_Match，5002/20101 共用
# proto_csmsg.SC_FIGHT_Match（见 cmdmap 的 fq 映射）。
FIGHT_OPS = {
    5001: (5002, "match"),
    20100: (20101, "match"),
    20102: (20107, "duel_invite"),         # SC_FIGHT_DuelInvitation{duelId,expireTm}
    20105: (20106, "duel_accept"),
    20109: (20110, "duel_pick"),
    20114: (20115, "duel_toggle"),
    20118: (20119, "duel_cancel"),
    20121: (20122, "duel_decline"),
}

ALL_OPS = dict(BATTLE_OPS)
ALL_OPS.update(FIGHT_OPS)

STATE_FILE = "battle_dungeon_session"
HERO_DUNGEON_FILE = "hero_dungeon"
FIRST_CLEAR_BUCKET = "battle_first_clear"
# 34525 挑战后等待结算的时间窗（秒）：超时不认领，避免别的战斗误记通关。
PENDING_TTL = 3600


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _blank():
    return {"active": False, "stageId": 0, "seed": 0, "wave": 0,
            "round": 1, "attempts": 0, "clears": {}, "algs": [],
            "cards": {}, "formation": {}, "chipGroup": 0,
            "duels": {}, "invitationEnabled": True,
            "history": []}


def _dict(req):
    # enum 输出整数（默认会变成字符串名，int() 转换会炸 → 静默 0B 空包）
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


def _load(ctx):
    st = dict(ctx.store.load(STATE_FILE, _blank()))
    for k, v in _blank().items():
        st.setdefault(k, v if not isinstance(v, (dict, list)) else type(v)(v))
    return st


def _note(st, cs, op, d):
    st["history"].append({"cs": cs, "op": op, "at": _now_iso(),
                           "args": {k: d[k] for k in list(d)[:6]}})
    st["history"] = st["history"][-100:]


def _emit_ack(ctx, sc, fill=None, flags=()):
    ack, _ = Response.build(sc, fill=fill, flags=flags)
    if ack is None:
        return []
    frame = ctx.emit(sc, ack, "battle")
    return [frame] if frame else []


# ------------------------------------------------------------ 广播帧
_SCENE_CACHE = None


def _default_scene():
    """战斗场景 id：从随包 scene 配置表派生，绝不写死。

    客户端 `BattleDungeonController:Start()` 把 `dungeonData.wave` 直接交给
    `EnterDungeonScene`，后者读 `wave.scene` 去查 `ConfigData.scene[scene]`：
    空 wave 会让 scene=0 → `error("scene config is null,id:0")` → 场景加载失败，
    玩家卡在进场、反复重发 32508。官方 32501 实测 1200B 含完整 wave/role/player，
    本服不伪造战斗角色数值（离线演算红线），但场景坐标是配置真值、可安全回填。
    取随包 scene 表最小合法 id 作为通用战斗场景（不臆造新 id）。
    """
    global _SCENE_CACHE
    if _SCENE_CACHE is not None:
        return _SCENE_CACHE
    try:
        with gzip.open(os.path.join(HERE, "data", "config_tables.json.gz"),
                       "rt", encoding="utf-8") as f:
            cfg = json.load(f)
        ids = sorted(int(r["id"]) for r in (cfg.get("scene") or [])
                     if r.get("id"))
        _SCENE_CACHE = ids[0] if ids else 0
    except Exception as e:
        print("[!] 32501 战斗场景真值读取失败（保持空 wave）: %s" % e)
        _SCENE_CACHE = 0
    return _SCENE_CACHE


def _ntf_enter(stage_id):
    """SC_BATTLE_NtfEnter：客户端按 dungeonId 查 battle_dungeon 配置表。

    直接回填 CS 32508 的 stageId —— 客户端是从该配置表里选的关卡，天然合法，
    无需服务端再猜一个 id（配置表 battle_dungeon 不在本地 623 表快照内）。
    wave.scene 取随包配置真值，避免空场景 id 让客户端进场崩溃。
    """
    scene = _default_scene()

    def fill(m):
        m.dungeonId = int(stage_id)
        if scene:
            m.wave.scene = int(scene)

    raw, _ = Response.build(32501, fill=fill)
    return raw


# 钥匙 / 密钥的 itemId。官方 32509 的 `effectorRG.autoRg[].itemId` 与
# `resource.backpack.updates` 都是它（2026-11-12 18:xx 抓包，进碎片搜索
# 扣 5 把 → 余额 235）。
KEY_ITEM_ID = 1007


def _enter_diff(ctx):
    """32509 的 syncUpdateDiff：钥匙生效段 + 绝对余额（官方 79B 同形）。

    官方实测（`captures/cap_res_2.pcap`）：

        syncUpdateDiff.flag        {16 资源, 5 effector, 14 counter}
        effectorRG.autoRg[0]       {itemId:1007, startTm:"1794486050"}
        resource.backpack.updates  {1007:{id:1007, count:235, sheet:3}}

    `autoRg` 是「自动恢复开始时间」——钥匙(密钥)走时间恢复，客户端靠这段
    启动恢复计时器。余额回**绝对值**（不是增量），与货币口径一致。

    ⚠️ 暂不扣减：进本消耗（碎片搜索 5 / 黑洞 0）来自 `battle_dungeon` /
    `material_dungeon` 的消耗字段，两者都不在本地 623 表快照里
    （`material_dungeon[1400]` 只有 frequency_day=10，没有 cost）。
    按离线单机惯例「不拦进图、不心疼钥匙」，只回余额不动它；
    等拿到带消耗的配置表或再抓一次进本前后的余额差再接上扣减。
    """
    live = getattr(ctx, "live", None)
    if live is None:
        print("[!] 32509 未带钥匙段：ctx.live 为空（FeatureContext 未接 LiveState）")
        return None
    cnt = None
    # 钥匙就是密钥（体力）系统：界面「235/240」= backpack[1007] 的 count，
    # 且带时间恢复。`stm_value()` 算出的才是当前真实可用的值。
    try:
        cnt = int(live.stm_value())
    except Exception as e:
        print("[!] 32509 取密钥值失败，回退背包计数: %s" % e)
        try:
            cnt = int(live.backpack_count(KEY_ITEM_ID))
        except Exception as e2:
            print("[!] 32509 取背包计数也失败（本帧回空壳）: %s" % e2)
            return None
    now = int(time.time())
    return {
        "effectorRG": {"autoRg": [{"itemId": KEY_ITEM_ID,
                                    "startTm": str(now)}]},
        "resource": {"backpack": {"updates": {
            str(KEY_ITEM_ID): {"id": KEY_ITEM_ID, "count": cnt, "sheet": 3}}}},
    }


def _ntf_over_rewards(win, tower_update=None):
    """SC_BATTLE_NtfOverRewards：result 回填客户端上报的 win，奖励字段留空。

    `StartWait(33103, ..., 33104, 32503)` 必须收到这一帧才会收敛；
    空包兜底没有它，战斗结束后客户端就一直挂在等待态。

    `tower_update` 非空时（无尽塔战斗）额外带 `syncUpdateDiff.dungeonTower`：
    官方同帧形状 `flag{16,11,29}` + `dungeonTower.update[{towerId,
    currentCompletedId, frame}]`，缺它则塔层进度只落盘不回显，界面停在旧层。
    """
    def fill(m):
        m.result = bool(win)
        if tower_update:
            json_format.ParseDict(
                {"dungeonTower": tower_update}, m.syncUpdateDiff,
                ignore_unknown_fields=True)

    flags = ("DUNGEONTOWER",) if tower_update else ()
    raw, _ = Response.build(32503, fill=fill, flags=flags)
    return raw


# ------------------------------------------------------------ 通关结算
def _first_clear_rewards(stage_id):
    """配置真值优先；缺失返回空（不编造）。"""
    try:
        import stage_rewards
        return stage_rewards.first_clear_rewards(stage_id) or []
    except Exception as e:
        print("[!] 首通奖励查询失败 stage=%s: %s" % (stage_id, e))
        return []


def _grant_first_clear(ctx, stage_id):
    """首通奖励入包 + 30012 补推帧。

    P0-05：跨链并轨后，**先问共享 helper**，只有共享域判定首通才发奖。
    旧 ``battle_first_clear`` bucket 仍写（兼容老代码/老存档），但它不再是唯一
    门禁：30323 链若已领过首通，共享 claim 会拦下这里的发放。
    """
    sid = int(stage_id or 0)
    if sid <= 0:
        return []
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    try:
        if not first_clear.claim(write_dir, sid, source="settle:33103"):
            return []
    except Exception as e:
        # 判定失败一律按「非首通」处理，宁可少发，绝不能跨链双发。
        print("[!] 33103 共享首通判定失败（按非首通跳过发奖）: %s" % e)
        return []
    pairs = _first_clear_rewards(sid)
    if not pairs or ctx.backpack is None:
        return []
    _touched, diff = ctx.backpack.grant(
        pairs, dedupe_key="stage:%d" % sid,
        dedupe_bucket=FIRST_CLEAR_BUCKET)
    if not diff:
        return []
    frame = ctx.emit(30012, diff, "battle")
    return [frame] if frame else []


def _claim_sub_dungeon(ctx, win):
    """把显式登记的「专属副本待认领」结算成 hero_dungeon.cleared。

    ⚠️ 2026-11-23 语义纠正：34525 `CS_HERO_SUB_DUNGEON` 经客户端实证是
    「点星标收藏常用人形」（`UIPlotDungeon:OnClickFavouriteBtn`），**不是挑战**，
    因此 `feature_skin_dungeon` 已不再写 `lastHero/lastTryAt`。
    本函数只认显式登记的 `pendingSubDungeon`（带 heroId + 时间戳），
    没有写者时 fail-closed —— 绝不再让"随便一场战斗胜利"冒充副本通关。
    """
    if not win:
        return None
    hd = ctx.store.load(HERO_DUNGEON_FILE, {}) or {}
    hero = int(hd.get("pendingSubDungeon") or 0)
    at = float(hd.get("pendingAt") or 0)
    if hero <= 0 or not at or (time.time() - at) > PENDING_TTL:
        return None
    rec = hd.setdefault(str(hero), {"cleared": 0, "tries": 0})
    rec["cleared"] = int(rec.get("cleared", 0) or 0) + 1
    hd["pendingSubDungeon"] = 0
    hd["pendingAt"] = 0
    ctx.store.save(HERO_DUNGEON_FILE, hd)
    return hero


# ------------------------------------------------------------ 主 handler
def _battle_handler(ctx, cs_cmd, payload):
    ent = ALL_OPS.get(int(cs_cmd))
    if not ent:
        return None
    sc, op = ent
    req = decode_req(int(cs_cmd), payload)
    d = _dict(req) if req is not None else {}
    st = _load(ctx)

    out = []
    fill = None
    flags = ()
    ntf = []
    grant = []

    if op == "enter":
        # ★ 挑战：只记「在打哪关」，绝不记通关。
        stage = _as_int(d.get("stageId", 0))
        st["active"] = True
        st["stageId"] = stage
        st["attempts"] = int(st.get("attempts", 0) or 0) + 1
        st["wave"] = 0
        st["round"] = 1
        if stage > 0:
            raw = _ntf_enter(stage)
            if raw is not None:
                ntf.append(ctx.emit(32501, raw, "battle"))
        # 32509 带钥匙生效段 + 绝对余额（官服 79B 同形）；没有 live 就回空壳
        diff = _enter_diff(ctx)
        if diff:
            def _fill(m, _d=diff):
                json_format.ParseDict(_d, m.syncUpdateDiff,
                                      ignore_unknown_fields=True)
            fill = _fill
        enter_flags = ("EFFECTORRG", "RESOURCE") if diff else ()
        flags = enter_flags
    elif op == "start":
        # 客户端 AddWaitData(msg.seed)，nil 会破坏本地战斗演算。
        seed = int(time.time() * 1000) & 0x7FFFFFFF
        st["seed"] = seed
        st["active"] = True
        fill = lambda m: setattr(m, "seed", seed)
    elif op == "settle":
        # ★ 通关唯一来源：win=True 才写进度；win=False 只留一次尝试。
        win = bool(d.get("win", False))
        stage = _as_int(st.get("stageId", 0))
        # 无尽塔：塔战走 35001 进本、**没有 32508**，所以 stageId 恒为 0；
        # 普通副本一定有 32508（stage>0）。两者都走 33103 结算，必须靠这个区分，
        # 否则「进塔 → 退出 → 打资源本」会把副本层号当成塔层推进。
        tower_update = None
        if stage <= 0:
            try:
                import feature_tower
                frame_no = _as_int((d.get("misc") or {}).get("totalFrame", 0))
                tower_update = feature_tower.settle_update(ctx, win, frame_no)
            except Exception as e:
                print("[!] 塔层进度结算失败（不影响普通战斗）: %s" % e)
        if win:
            key = str(stage) if stage > 0 else "0"
            clears = st.setdefault("clears", {})
            clears[key] = int(clears.get(key, 0) or 0) + 1
            st["lastWinAt"] = _now_iso()
            if stage > 0:
                grant += _grant_first_clear(ctx, stage)
                # P0-05：胜利结算显式扇出到 ProgressStore。无 battleId（proto 未带），
                # 这里用上行字节摘要做 request 级审计，不声称 battle 级业务幂等。
                try:
                    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
                    settle.SettlementService.fanout(
                        write_dir, stage, settle.SOURCE_33103, win=True,
                        request_key=settle.request_key(payload),
                        # P2-04：主线任务进度真值，key 只由配置派生。
                        # 不查 legacy 通关源（详见 nc_dispatch 同位置注释）。
                        quest_keys=[quest_progress.quest_key(t)
                                    for t in
                                    quest_progress.main_tasks_for_stage(stage)])
                    # condition-28 独立 advance，idem=(stage, qid)：同一关重打
                    # 不能凑数（12 个不同关卡里过 N 个，不是刷 N 次）。
                    quest_progress.advance_cond28(
                        write_dir, stage, settle.SOURCE_33103)
                    # condition-603 样板：资源采集/算法采集按副本 stageId 反查
                    # subtype 后累计挑战次数；idem 用上行请求指纹，重打新局可继续
                    # 累计，同一请求重放不重复计数（碎片搜索无可靠 stage 映射，
                    # 模块内自动 fail-open）。
                    quest_progress.advance_quest603(
                        write_dir, stage, settle.SOURCE_33103,
                        request_key=settle.request_key(payload))
                except Exception as e:
                    print("[!] 33103 结算扇出失败（不影响主链路）: %s" % e)
            hero = _claim_sub_dungeon(ctx, True)
            if hero:
                st["lastClearedHero"] = hero
        st["active"] = False
        raw = _ntf_over_rewards(win, tower_update)
        if raw is not None:
            ntf.append(ctx.emit(32503, raw, "battle"))
    elif op == "quit":
        st["active"] = False
        st["stageId"] = 0
    elif op == "restart":
        st["active"] = True
        st["wave"] = 0
        st["round"] = 1
        st["attempts"] = int(st.get("attempts", 0) or 0) + 1
    elif op == "formation":
        st["formation"] = {k: d[k] for k in ("formationId", "fairyUid", "support")
                           if k in d}
    elif op == "chip_group":
        st["chipGroup"] = _as_int(d.get("chipGroupId", d.get("chipGroup", 0)))
    elif op in ("alg_select", "alg_giveup", "alg_opening"):
        st.setdefault("algs", []).append({"op": op, "at": _now_iso(),
                                           "id": _as_int(d.get("algId", 0))})
        st["algs"] = st["algs"][-50:]
    elif op.startswith("card_"):
        cards = st.setdefault("cards", {})
        if op == "card_enter":
            cards["entered"] = True
            cards["round"] = 1
        elif op == "card_round_next":
            cards["round"] = int(cards.get("round", 1) or 1) + 1
        elif op == "card_round_reset":
            cards["round"] = 1
        elif op in ("card_over", "card_round_over"):
            cards["over"] = True
        cards["lastOp"] = op
        cards["lastArgs"] = {k: d[k] for k in list(d)[:4]}
    # FIGHT ------------------------------------------------------------
    elif op == "match":
        # 无真人对手：给一个明确的匹配过期时间，不伪造房间。
        fill = lambda m: setattr(m, "ExpiredTm", int(time.time()) + 15)
    elif op == "duel_invite":
        duels = st.setdefault("duels", {})
        duel_id = int(max([int(x) for x in duels] or [0])) + 1
        expire = int(time.time()) + 60
        duels[str(duel_id)] = {"state": "invited", "expireTm": expire,
                               "at": _now_iso()}
        fill = lambda m: (setattr(m, "duelId", duel_id),
                         setattr(m, "expireTm", expire))
    elif op == "duel_toggle":
        st["invitationEnabled"] = bool(d.get("isOpen", d.get("enable", True)))
    elif op in ("duel_accept", "duel_pick", "duel_cancel", "duel_decline"):
        st.setdefault("duelEvents", []).append({"op": op, "at": _now_iso(),
                                                 "args": {k: d[k] for k in list(d)[:4]}})
        st["duelEvents"] = st["duelEvents"][-50:]

    _note(st, int(cs_cmd), op, d)
    ctx.store.save(STATE_FILE, st)
    try:
        ctx.log("[battle] cs=%s op=%s sc=%s win=%s stage=%s"
               % (cs_cmd, op, sc, d.get("win", "-"), st.get("stageId")))
    except Exception:
        pass

    out += _emit_ack(ctx, sc, fill=fill, flags=flags)
    out += [f for f in ntf if f]
    out += [f for f in grant if f]
    return out or None


# ------------------------------------------------------------ 登记
def register_all():
    REGISTRY.register(Feature(
        "battle_dungeon", sorted(BATTLE_OPS), STATE_FILE, "P0", _battle_handler,
        shape_from="cmdmap:BATTLE 20 + BattleDungeonNetworkCtrl.lua"
                   "(32501 NtfEnter / 32503 NtfOverRewards / 33102 seed)"))
    REGISTRY.register(Feature(
        "fight_duel", sorted(FIGHT_OPS), STATE_FILE, "P3", _battle_handler,
        shape_from="cmdmap:FIGHT 8 + DormFightNetworkCtrl.lua(单机无对手)"))


register_all()
