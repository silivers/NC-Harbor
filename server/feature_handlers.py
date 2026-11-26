#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端功能还原框架的 Feature 登记与实现（落盘 + 应答统一走 feature_restore）。

本模块把「框架」真正接入分发：每个 Feature 的 handler 用 feature_restore 原语
（FeatureStore / Backpack / ShardReader / Response）实现
「解析 → 落盘 → 构造带 diff 的 SC」，并登记进 feature_restore.REGISTRY。

WriteHandlers.handle() 在 TABLE 未命中时委托 REGISTRY 分发，使框架成为真实
可运行的分发层（而非仅被 3 个旧 handler 私下调用原语）。

诚实边界（与 FEATURE_GAPS §6 一致）：
- 任务：**已更正**。早期「离线单机没有 quest 配置（30232 分片为空）」的结论过时了：
  `analysis/decompiled/configs/LuaConfigs.task.lua` 反编译后有 4900 条任务，
  其中 type=1 主线 186 条，带 `next_task` 链与真实 `rewardIds/rewardNums`。
  现在 30233/30238 连同 31021/31023 一并由 `story_handler.py` 用
  `story_rules.json` 快照配置驱动结算（FEATURE_GAPS E1/E2，P0）。
- 芯片（2026-11-24 更正）：30702 只含 heroSlot/batchSize，但 30728 两帧共有
  400 件**完整芯片对象**（sections.json 官服抓包真值），登录时会下发。
  install/uninstall 现在从该目录取完整对象构造 updateAth diff，修残缺对象
  触发客户端 ArithmeticData error 的卡死；目录缺失时只落盘、不回残缺 diff。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY, decode_req)  # noqa: E402
import ath_catalog  # noqa: E402  (30728 完整芯片对象：修残缺 updateAth 卡死)

# 注册 P2 养成深度 Feature（导入即执行 register_all，注入全局 REGISTRY）。
import feature_p2  # noqa: E402,F401
import feature_hero_growth  # noqa: E402,F401  (人形养成剩余 5 条 CS，P2)
import feature_fairy  # noqa: E402,F401  (妖精养成 8 条 CS，P2；本轮补 DIFF_FAIRY 即时回显)
import feature_pay_gift  # noqa: E402,F401  (34500 礼包领取，支付 4.0 按实际内容发奖)
import feature_store  # noqa: E402,F401  (30251 商店详情按 storeId 构造，修石英兑换页空白)
import feature_monthcard  # noqa: E402,F401  (33500 购买门禁 + 33504 月卡每日奖励按天发放)
import feature_dorm  # noqa: E402,F401  (宿舍编辑与摆件 15 条 CS，P2)
import feature_skin_dungeon  # noqa: E402,F401  (皮肤升级/L2D + 专属副本，P2)
import feature_p3_sign  # noqa: E402,F401
import feature_battle  # noqa: E402,F401 (BATTLE 20 + FIGHT 8，含 33103 通关结算)
import feature_tower  # noqa: E402,F401 (无尽塔 35001/35003/35006，探险「进阶」页爬塔)
import feature_warchess  # noqa: E402,F401 (WarChess 56 条会话状态机)
import feature_p3_friend  # noqa: E402,F401
import feature_backpack  # noqa: E402,F401  (背包 30013/30015/30017/30019)
import feature_quest_extra  # noqa: E402,F401  (任务/成就/周常 6 条领奖)
import feature_main_preset  # noqa: E402,F401  (主界面预设 6 条，35301~35313)
import feature_building  # noqa: E402,F401  (建筑 5 条，30071/30073/30075/30082/30086)
import feature_sector_reward  # noqa: E402,F401  (扇区领奖 3 条，30275/30280/30282)
import feature_bp_milestone  # noqa: E402,F401  (通行证/里程碑/商店 6 条)
import feature_bp_state  # noqa: E402,F401  (战令进度真相源：33601 回灌/领奖门禁)
import feature_bp_task_exp  # noqa: E402,F401  (任务经验 -> 33604 战令增量)
import feature_user_profile  # noqa: E402,F401
import feature_guide  # noqa: E402,F401  (33401 CS_GUIDE_TriggerComplete, fresh 新号引导完成落盘)  (用户外观 10 条，含登录包 biref 回填)
import feature_factory  # noqa: E402,F401  (加工厂 7 条写命令 + 30108 详情重造)
import feature_training  # noqa: E402,F401  (训练室 3 条，30216 详情 / 入槽 / 结算)
import story_handler  # noqa: E402,F401  (E1/E2 剧情结算，P0)
import archive_handler  # noqa: E402  (档案室 11 类写协议，显式 register_all)
import activity_handler  # noqa: E402  (活动玩法通用应答，显式 register_all)
import activity_claim    # noqa: E402  (活动领奖/结算引擎，必须早于通用 ack)
import activity_answer   # noqa: E402  (限时周问答 35230/35232：期次进度+真发货)
import feature_explore_fund  # noqa: E402  (探索基金 33610/33611/33612/33613：解锁回显+普通档真发货)
import feature_enter_interface  # noqa: E402  (10109 通用进入界面，补「静默不进」缺口)
import feature_grant  # noqa: E402,F401  (自包含发奖 3 条：34542/31003/35701 真实发奖)
import feature_expl_events  # noqa: E402  (探索局内 15 条：状态机+落盘+30312 回放)
import feature_expl_gaps  # noqa: E402  (28 条缺口之探索 6 条：会话真值+诚实应答)
import feature_activity_gaps  # noqa: E402  (28 条缺口之活动 7 条：配置真值+崩溃边界)
import feature_config_gaps  # noqa: E402  (28 条缺口之配置 A 档 4 条：完整 detail)
import feature_config_grants  # noqa: E402  (28 条缺口之配置 B 档 3 条：真发货)
import feature_ath_state  # noqa: E402  (ATH 芯片 7 条：状态机+落盘+30702 回放)
import feature_periodic  # noqa: E402  (周期挑战 33451 详情：id 合法性 + 空 randomData 修崩)
import feature_share  # noqa: E402  (分享奖励 30630：share 表真配置 + 落盘限次)
import feature_recommand  # noqa: E402  (推荐编队 33421/33423：自己的英雄组确定性阵容)
import feature_factor_card  # noqa: E402  (因子卡列表 29306：default_issue_list 初始配发卡)
import feature_collect_fortune  # noqa: E402  (集福抽奖 25190：前置配发+消耗+奖池演算+落盘)
import feature_fresh_detail  # noqa: E402  (31172 章节进度总览：fresh 按官服新号回 0B)


class FeatureContext:
    """传给每个 Feature handler 的运行上下文。"""

    def __init__(self, emit, live=None, store=None, shard=None, backpack=None, log=None,
                 hero_full=None, role=None, star_baseline=5):
        self.emit = emit        # Dispatcher._emit(cmd, payload, tag) -> (cmd,payload,seq)
        self.live = live        # LiveState（可为 None）
        self.store = store      # FeatureStore（落盘）
        self.shard = shard      # ShardReader（只读分片）
        self.backpack = backpack  # Backpack（奖励→背包+30012）
        # 角色星级缺失时的注入基线（与 NCState.hero_star / WriteHandlers.star_baseline
        # 同一个真值来源）。技能解锁/上限都要按「当前星级」算，不能各写一个 5。
        self.star_baseline = int(star_baseline)
        # hero_full(heroId) -> 完整 Hero 节点 dict | None。
        # 即时 diff 必须带**完整** hero（客户端 HeroData 逐字段覆盖，缺字段会被清零），
        # 数据源是本次登录实际下发的 10005 帧（nc_handlers._hero_full_snapshot）。
        self.hero_full = hero_full
        # role() -> SC_Login.role dict（只读）：需要真 uid / 玩家名时取这里，
        # 不要编「教授」「0」。可为 None（离线自检没装配 Dispatcher 时）。
        self.role = role
        self._log = log or (lambda *a, **k: None)

    def log(self, msg):
        """统一日志出口（写操作日志）。"""
        try:
            self._log(msg)
        except Exception:
            pass


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ------------------------------------------------------------ P0 剧情结算（E1/E2）
# 31021/31023（AVG 播放完成）与 30233/30238（主线任务提交 / 一键领取）
# 全部迁到 story_handler.py：配置驱动的真实奖励 + quest/resource 差分 +
# 账号级落盘 + 登录回灌。旧实现「只回 ret=0 空壳、另补 30012 发 1002:20」
# 在这里删除 —— 30234/30239 的 syncUpdateDiff 恒空正是 FEATURE_GAPS E2 的根因。
# （旧账号 write/quests.json 的 committed 记录保留不动，不迁移、不影响新逻辑。）


# ------------------------------------------------------------ P1-8 芯片穿戴
def _chip_install(ctx, cs_cmd, payload):
    """30724 CS_ATH_OneKeyInstall{heroId, slots:[{slotId, athGroup}]} -> 30725。

    athGroup 的 key 是被安装芯片 uid。2026-11-24 两次真机回归结论：
      1. 回包必须带完整对象（mainAttrCfgId/affix/ts），否则客户端
         ArithmeticData:ctor error → 卡在「连接中...」；
      2. **必须置 ATH diff flag(3)**，否则 NetworkDiffDeliver 直接忽略整包，
         玩家看到的是「自动装配点了没反应」；
      3. 一个槽可能装多颗芯片，layout 必须存列表（旧版只存 uids[0]，
         导致「全部卸载」漏卸其余芯片）；
      4. 绑定写进账号叠加层，冷启 30728 才不会退回原状。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero_id = int(getattr(req, "heroId", 0) or 0)
    layout = ctx.store.load("chip_layout")
    installed = layout.get("installed", {})
    hero_slots = dict(installed.get(str(hero_id), {}))
    updates = {}
    for slot in (getattr(req, "slots", []) or []):
        slot_id = int(getattr(slot, "slotId", 0) or 0)
        ag = getattr(slot, "athGroup", None)
        grids = {}          # uid -> 客户端算好的格子号（map value，不是 key）
        if ag is not None:
            try:
                grids = {int(k): int(v) for k, v in ag.items()}
            except (TypeError, ValueError):
                grids = {}
        if slot_id > 0 and grids:
            hero_slots[str(slot_id)] = list(grids.keys())   # 多芯片槽：整组落盘
            for uid, grid in grids.items():
                bind = {"id": hero_id, "idx": slot_id, "grid": grid}
                ath_catalog.set_binding(ctx.store, uid, bind)
                ath_catalog.unmark_deleted(ctx.store, [uid])
                obj = ath_catalog.complete(ctx.store, uid, {"bindInfo": bind})
                if obj is not None:
                    updates[str(int(uid))] = obj
    installed[str(hero_id)] = hero_slots
    layout["installed"] = installed
    ctx.store.save("chip_layout", layout)
    fill = None
    if updates:
        from google.protobuf import json_format
        fill = lambda m: json_format.ParseDict(  # noqa: E731
            {"syncUpdateDiff": {"ath": {"updateAth": updates}}}, m,
            ignore_unknown_fields=True)
    ack, _ = Response.build(30725, fill=fill,
                            flags=("ATH",) if updates else ())
    return [ctx.emit(30725, ack, "chip")] if ack is not None else None


def _chip_uninstall(ctx, cs_cmd, payload):
    """30726 CS_ATH_OneKeyUninstall{heroId, slotIds:[int]} -> 30727。

    真机 13:09:22：`30727` 曾回 138B 但没有 ATH flag → 客户端忽略；
    这里同时修 flag、多芯片槽、叠加层解绑三件事。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    hero_id = int(getattr(req, "heroId", 0) or 0)
    layout = ctx.store.load("chip_layout")
    installed = layout.get("installed", {})
    hero_slots = dict(installed.get(str(hero_id), {}))
    updates = {}
    slot_ids = [int(s) for s in (getattr(req, "slotIds", []) or []) if int(s or 0) > 0]
    # CS 只给 heroId + slotIds。官方基线里已经装配的芯片带 bindInfo 下发在
    # 30728，但本服 chip_layout 可能没有任何记录（真机图灵 13:36:53 回 0B）。
    # 从同一批完整对象反推真实绑定，缺哪个槽补哪个槽，不重复也不伪造。
    for sid in slot_ids:
        if str(sid) in hero_slots:
            continue
        derived = [uid for uid, chip in
                   ath_catalog.bound_chips(ctx.store, hero_id, [sid])]
        if derived:
            hero_slots[str(sid)] = derived
    for sid in slot_ids:
        old = hero_slots.pop(str(sid), None)
        if old is None:
            continue
        old_uids = old if isinstance(old, list) else [old]
        for uid in old_uids:
            try:
                uid = int(uid)
            except (TypeError, ValueError):
                continue
            ath_catalog.set_binding(ctx.store, uid, None)
            obj = ath_catalog.complete(ctx.store, uid, {"bindInfo": None})
            if obj is not None:
                updates[str(uid)] = obj
    installed[str(hero_id)] = hero_slots
    layout["installed"] = installed
    ctx.store.save("chip_layout", layout)
    fill = None
    if updates:
        from google.protobuf import json_format
        fill = lambda m: json_format.ParseDict(  # noqa: E731
            {"syncUpdateDiff": {"ath": {"updateAth": updates}}}, m,
            ignore_unknown_fields=True)
    ack, _ = Response.build(30727, fill=fill,
                            flags=("ATH",) if updates else ())
    return [ctx.emit(30727, ack, "chip")] if ack is not None else None


def _chip_move(ctx, cs_cmd, payload):
    """30722 CS_ATH_Move{uid, gridId} -> 30723。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    uid = int(getattr(req, "uid", 0) or 0)
    grid_id = int(getattr(req, "gridId", 0) or 0)
    layout = ctx.store.load("chip_layout")
    moves = layout.get("moves", [])
    moves.append({"uid": uid, "gridId": grid_id, "ts": _now_iso()})
    layout["moves"] = moves[-200:]
    ctx.store.save("chip_layout", layout)
    ack, _ = Response.build(30723)
    return [ctx.emit(30723, ack, "chip")] if ack is not None else None


def _rank_percent(ctx, cs_cmd, payload):
    """35103 CS_Rank_Percent{rankId,IntervalStart,IntervalEnd} -> 35104。

    客户端 `UIActivityLuckyRaffle:ReqRafflePercent` 把回调里的 `objList[0]`
    直接当数据源：`data.numPerInterval` 逐档索引（`perInterval[id] or 0`）、
    `data.total` 做分母（`UINLuckyRafflePageItem:SetRafflePercent` 有
    `totalNum ~= 0` 除零保护）。

    联机模块无害化（2026-11-22）：排行榜本质是**全服玩家分布**，单机服务端
    没有真实人数。旧实现造 `[1,0,...] / total=1` 冒充「离线只有本账号」，
    是伪造联机数据（与造 NPC 好友同构），已移除。现在保留 SC 帧存在性、
    回 `numPerInterval=[] / total=0` 空分布：客户端每档显示 0.00%，
    不崩、不假装有其他玩家。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    rank_id = int(getattr(req, "rankId", 0) or 0)
    start = int(getattr(req, "IntervalStart", 0) or 0)
    end = int(getattr(req, "IntervalEnd", 0) or 0)
    # 空分布：repeated 为空、total=0（proto3 默认值，wire 不序列化）。
    # 不按区间造 repeated —— 客户端 `perInterval[id] or 0` 对空表安全。
    raw, _ = Response.build(35104)
    if raw is None:
        return None
    ctx.log("[排名] 35103 rank=%s interval=%s..%s -> 35104 空分布(联机无害化)"
            % (rank_id, start, end))
    return [ctx.emit(35104, raw, "rank_percent")]


def _wechat_follow_reject(ctx, cs_cmd, payload):
    """33704 CS_ACTIVITY_Wechat_Follow_Take -> 33705「明确拒绝」无害化。

    微信关注领奖依赖**外部微信平台的关注状态**，单机服务端无从验证玩家
    是否真关注，属于必须移除的联机内容。旧实现无 handler → 33705 回 0B
    空包（ret=0）→ 客户端 `ActivityFrameNetworkCtrl` 回调**无条件**
    `UpdateWechatActivityRedeemed(id)` 标记已领却不发货 —— 典型 replay 假成功。

    回 `ret=FUNCTION_NOT_OPEN(-10100)` 让客户端 `ShowSCErrorMsg + RemoveWait`
    立刻明确拒绝、不标记已领；与 20108 PVP 开房的拒绝范式一致。回一帧而非
    静默丢，避免 StartWait 12 秒超时。
    """
    FUNCTION_NOT_OPEN = -10100  # proto_csmsg_ErrorCode.FUNCTION_NOT_OPEN

    def fill(m):
        m.ret = FUNCTION_NOT_OPEN

    raw, _ = Response.build(33705, fill=fill)
    if raw is None:
        return None
    ctx.log("[联机无害化] 33704 微信关注领奖 -> 33705 明确拒绝(FUNCTION_NOT_OPEN)")
    return [ctx.emit(33705, raw, "net_reject")]


# ------------------------------------------------------------ 登记
def register_all():
    # —— P0 剧情链路（E1 + E2）：统一走 story_handler 的结算原语 ——
    REGISTRY.register(Feature(
        "story_avg_complete", [31021], "story_state", "P0",
        story_handler.handle_avg_complete,
        shape_from="story_rules.json:avg + probe:31022(0B)"))
    REGISTRY.register(Feature(
        "story_avg_complete_multi", [31023], "story_state", "P0",
        story_handler.handle_avg_complete_multi,
        shape_from="story_rules.json:avg + probe:31024(0B)"))
    REGISTRY.register(Feature(
        "quest_commit", [30233], "story_state", "P0",
        story_handler.handle_quest_commit,
        shape_from="story_rules.json:quest + probe:30234(0B)"))
    REGISTRY.register(Feature(
        "quest_onekey", [30238], "story_state", "P0",
        story_handler.handle_quest_onekey,
        shape_from="story_rules.json:quest + probe:30239(0B)"))
    # —— P1 支线剧情（E4）：活动互动 / 妖精 / 人形 / 战棋，统一 `_settle_side` ——
    REGISTRY.register(Feature(
        "story_activity_interact_award", [26418], "story_state", "P1",
        story_handler.handle_activity_interact_story_award,
        shape_from="story_rules.json:side.activity_levels + probe:26419(0B)"))
    REGISTRY.register(Feature(
        "story_fairy_story_rewards", [29008], "story_state", "P1",
        story_handler.handle_fairy_story_rewards,
        shape_from="story_rules.json:avg + probe:29009(0B)"))
    REGISTRY.register(Feature(
        "story_hero_quest_finish", [30027], "story_state", "P1",
        story_handler.handle_hero_quest_finish,
        shape_from="story_rules.json:side.hero_tasks + probe:30028(0B)"))
    REGISTRY.register(Feature(
        "story_warchess_avg_over", [37056], "story_state", "P1",
        story_handler.handle_warchess_avg_over,
        shape_from="story_rules.json:avg + probe:37057(0B)"))
    REGISTRY.register(Feature("chip_install", [30724], "chip_layout", "P1",
                              _chip_install,
                              shape_from="sections:30702(仅 heroSlot/batchSize)"))
    REGISTRY.register(Feature("chip_uninstall", [30726], "chip_layout", "P1",
                              _chip_uninstall, shape_from="sections:30702"))
    REGISTRY.register(Feature("chip_move", [30722], "chip_layout", "P1",
                              _chip_move, shape_from="sections:30702"))
    # —— 官服已采样 L1 缺口的真实状态机（2026-11-15）——
    # 必须在活动通用应答之前登记（后者会跳过 REGISTRY 已占用的 CS）。
    # 两条都从 GAP_ACK_CS 移出：不再是零状态写入的确认应答，而是
    # 「改状态 → 落盘 → 详情帧回灌」的跨登录保持实现。
    feature_expl_events.register_all(verbose=False)
    # —— 探索 6 条协议缺口（28 条真该补之 A 档，2026-11-21）——
    # 与上面 15 条同域（expl_session）但语义不同：这 6 条是「确认/详情」
    # 而非局内操作状态机。30325/30483 空包会卡死/崩客户端，属安全必补；
    # 不构造 syncUpdateDiff，无需 DIFF_KEEP_CMDS。
    feature_expl_gaps.register_all(verbose=False)
    feature_ath_state.register_all(verbose=False)
    # —— 周期挑战（日常挑战）33451 → 33452 ——
    # `data.randomData` 客户端不判空、`data.id` 三处直取配置不判空，
    # 空包会让 dataHasError=true（挑战卡/buff/chip 全空白）。必须早于活动通用应答。
    feature_periodic.register_all(verbose=False)
    # —— 分享奖励 30630 → 30631 ——
    # 客户端 `objList.Count ~= 1` 直接 error，所以**必须回包**；`rewards` 可为空。
    feature_share.register_all(verbose=False)
    # —— 推荐编队 33421/33423 → 33422/33424 ——
    # 空包不崩但 `#list==0` 弹「暂无推荐」= 按钮白点；用自己的英雄组一套阵容。
    feature_recommand.register_all(verbose=False)
    # —— 因子卡列表 29306 → 29307 ——
    # type59 前置帧登录即构造、客户端 AddActData 自动发；空包会让卡库恒空且
    # GetRfFactorCardDataDic() 从此非 nil 不再请求。回 default_issue_list 初始卡。
    feature_factor_card.register_all(verbose=False)
    feature_collect_fortune.register_all(verbose=False)
    # —— 档案室 11 类写协议（archive_rules.json）——
    # 必须在活动通用应答之前：通用映射会跳过 REGISTRY 已登记的 CS。
    archive_handler.register_all(verbose=False)
    # —— 排行榜区间人数 35103 -> 35104（2026-11-21）——
    # 绿洲星运速递 `ReqRafflePercent` 拿它算每档百分比；空包 = 每档 0%。
    # 必须在通用活动 ack 之前登记，否则会被 `activity_handler` 抢先接管成空包。
    REGISTRY.register(Feature(
        "rank_percent", [35103], "rank_percent", "P3", _rank_percent,
        shape_from="UIActivityLuckyRaffle:ReqRafflePercent -> "
                   "SC_Rank_Percent{ret,numPerInterval[],total}"))
    # —— 微信关注领奖 33704 -> 33705 明确拒绝（联机无害化 2026-11-22）——
    # 依赖外部微信关注状态，单机无法验证；必须在活动通用 ack 之前登记。
    REGISTRY.register(Feature(
        "wechat_follow_reject", [33704], "net_neutral", "P3",
        _wechat_follow_reject,
        shape_from="SC_ACTIVITY_Wechat_Follow_Take{ret=FUNCTION_NOT_OPEN}"))
    # —— 活动「领奖/结算」统一引擎（2026-11-19）——
    # 必须早于下面的 activity_handler.register_all：后者的通用 ack 只接管
    # REGISTRY 里没登记过的 CS（先到先得），放后面就会被通用 ack 抢走。
    # —— 限时周问答 35230/35232（2026-11-24）——
    # 必须早于 activity_claim.register_all：35232 的专用 handler 读 needScore
    # 分档（引擎通用 _mk_level 读不到该字段），先注册才能占住 CS。
    activity_answer.register_all(verbose=False)
    activity_claim.register_all(verbose=False)
    # —— 探索基金 33610/33612（2026-11-24）——
    # 服务端此前无 handler，点「解锁」CS 挂起（跳真支付/卡住）、领普通档无反馈。
    feature_explore_fund.register_all(verbose=False)
    # —— 配置发奖 3 条缺口（28 条真该补之第三批 B，2026-11-21）——
    # 必须早于 activity_handler 通用 ack；35413 同时从 nc_dispatch.GAP_ACK_CS
    # 移除（BUG-02），否则专用 handler 被抢先、玩家点了不发货。
    feature_config_grants.register_all(verbose=False)
    # —— 配置类 4 条缺口（28 条真该补之第三批 A，2026-11-21）——
    # 33453/34004 的 explorationStart.detail 必须完整，否则客户端
    # __NewExploration 在 msg.epMap.dungeonId 必崩（空子消息 1a00 不够）。
    feature_config_gaps.register_all(verbose=False)
    # —— 活动类 7 条缺口（28 条真该补之第二批，2026-11-21）——
    # 必须早于 activity_handler 的通用 ack；其中 34021/35901/25200
    # 空包必崩（singular 子消息无保护索引），必须先构造子消息上 wire。
    feature_activity_gaps.register_all(verbose=False)
    # —— 活动玩法通用应答（activity_cs_map.json，97 条 CS）——
    # 必须放在所有专用 Feature 之后：register_all() 会跳过 REGISTRY 中
    # 已登记的 CS，保证签到 / 好友 / 剧情 / 档案室等专用实现优先级更高。
    activity_handler.register_all(verbose=False)
    # —— 10109 进入界面/关卡（真实调用方：Winter23 进关卡 interfaceId=1/2）——
    # 无配对 SC、客户端不等待专属回包（与 10108 同模式 return []），
    # 仅接管+落盘 interfaceId/dungeonId。注：NormalEnterLobby（周年庆大厅）是
    # 纯客户端 JumpManager 闭包、不发此命令，见 feature_enter_interface 文档纠正。
    feature_enter_interface.register_all(verbose=False)


register_all()
