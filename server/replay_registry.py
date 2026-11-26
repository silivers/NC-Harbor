#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号状态域「登录/详情回灌」覆盖登记表（2026-11-15 逐文件审计）。

## 它是什么

一张**静态登记的事实清单**，回答「这个域玩家改完之后，重登还能看见吗」。
数据来源是逐文件阅读 ``nc_login.py`` / ``live_state.py`` / ``nc_time_patch.py`` /
``unlock_inject.py`` / ``feature_*.py`` 的回灌落点，再与
``state/saves/<acct>/write/*.json`` 的域名交叉比对得出。

## 它不是什么（重要）

- **不改变任何运行时行为**。这里没有注册回调、没有自动注入 diff。
  想让某个域真正重登保持，必须去对应的 ``patch_detail`` / ``_overlay_*`` /
  10005 注入链路里补实现，并同步改本表 —— 顺序不能反。
- **「已回灌」不等于「已修复原玩法」**：很多域只是把客户端上报值回灌，
  服务端并未演算（见 ``边界说明``）。
- **「无回灌」不是待办队列**：其中十余个域**没有可依据的 SC 形状**
  （写应答是 ``ret=0`` 空壳、无详情帧、未登记 ``DIFF_KEEP_CMDS``）。
  硬塞 ``syncUpdateDiff`` 会触发 ``can't apply diff`` 甚至断连。
  要补必须先拿到该域的真实 SC 形状（官服抓包或逐域确认 proto 字段）。
  2026-11-15 逐域复核后把豁免分成两类：**A 缺形状**（官服无详情帧、配对 SC
  只有 ``{ret, syncUpdateDiff}``）、**B 语义豁免**（形状采到了但故意不回填，
  例如 ``recharge`` 是审计流水，硬塞会把花掉的货币顶回去）。
  另需留意 10005 里存在 ``dormData/timingBrief/rechargeStat/record/
  giftTypeInfos`` 五个分片，子消息形状需逐项核验且大包改错会触发 Lua nil
  断连，当前不走该路径。

## 为什么要有

P0/P1 的 ``state_journal`` 解决的是「变动有没有被记下来」；本表解决的是
「记下来了，重登能不能看见」。这两件事此前混在一起，导致「落盘了」
被误当成「进度保住了」。``nc.py state coverage`` 直接把两者并排列出来。

## 维护纪律

1. 新增落盘域必须在此登记（``REPLAY`` 或 ``NO_REPLAY`` 二选一），
   否则 ``检查脚本`` 与 CLI 的 ``⚠️ 未登记`` 会报出来。
2. ``REPLAY[domain]["via"]`` 必须能在 ``server/`` 源码里 grep 到，
   自检会逐条验证，防止「表里写已回灌、代码里其实没有」。
3. 登记 ``REPLAY`` 前必须确认该 SC 的形状合法（flag 与子消息成对、
   已进 ``DIFF_KEEP_CMDS`` 或走 10005 基线注入），别把审计表当开关。
4. 新域实现落地前先做「前置登记」：未拿到 SC 形状、``via`` 无法在
   ``server/`` grep 到时一律 ``NO_REPLAY``。禁止先写 ``REPLAY`` 后补证据，
   禁止为了让表好看而假造 ``via``（progress 于 2026-11-22 先按此纪律
   登记 NO_REPLAY；同日拿到官服 10005/30279/30502 真帧并补上
   ``progress_replay.patch`` 后才转 REPLAY；idempotency 仍 NO_REPLAY）。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

# ---------------------------------------------------------------- 已回灌
# domain -> {sc: 承载回灌的 SC 命令号, via: 源码锚点(函数名/方法名), note: 说明}
REPLAY = {
    "resource":            {"sc": [10005, 30012], "via": "_overlay_resource",
                            "note": "登录 10005 回灌背包/货币；30012 即时增量"},
    "stm":                 {"sc": [10005, 30932, 30302], "via": "_overlay_stm_item",
                            "note": "密钥余额与恢复参数"},
    "sector_stage":        {"sc": [30279, 30277], "via": "_overlay_stages",
                            "note": "通关位/最大关卡；真值所有权已迁到 progress.json "
                                    "stage.cleared:*（写点唯一=progress_stage.record_clear），"
                                    "30279/30277 由 progress 优先回灌，sector_stage 退为兼容镜像"},
    "user_profile":        {"sc": [10005], "via": "patch_user_brief",
                            "note": "改名/头像/称号等 userBrief 字段"},
    "hero_specweapons":    {"sc": [10005], "via": "_p_hero_weapons",
                            "note": "专武注入 10005 heroGroup；真值所有权已迁"
                                    " hero_state.json（specWeapon），本域只读兼容"},
    "hero_levels":         {"sc": [10005, 30030], "via": "_p_hero_levels",
                            "note": "10005 注入 + 升级即时 diff.hero；"
                                    "真值所有权已迁 hero_state.json（level），本域只读兼容"},
    "hero_stars":          {"sc": [10005], "via": "_p_hero_stars",
                            "note": "星级注入 10005；真值所有权已迁 hero_state.json，"
                                    "本域退为迁移期只读镜像"},
    "hero_potentials":     {"sc": [10005], "via": "_p_hero_potentials",
                            "note": "潜能注入 10005；真值所有权已迁 hero_state.json，"
                                    "本域退为迁移期只读镜像"},
    # 2026-11-23：角色四类状态（star/level/exp/potential/skills）统一收敛到
    # hero_state.json 一个域，10005 注入的四个步骤都读它。
    "hero_state":          {"sc": [10005, 30030, 30035, 30037, 30045],
                            "via": "_hero_state",
                            "note": "角色状态唯一真相源（星级/等级/经验/潜能/技能）；"
                                    "写入点=HeroStateStore（30029/30034/30025/30031/30036/30044）"},
    "formations":          {"sc": [10005], "via": "_p_teams",
                            "note": "编队列表型状态，回全量"},
    "command_skills":      {"sc": [10005], "via": "_patch_sync_user_data",
                            "note": "指挥技能注入 10005"},
    "story_state":         {"sc": [10005], "via": "_p_story",
                            "note": "剧情已读标记注入 10005 avg；主线完成真值已迁 progress.quest.task，"
                                    "10005 读点取 progress∪completed_tasks 并集"},
    "fairy":               {"sc": [29001], "via": "patch_fairy_detail",
                            "note": "圣灵详情 29001 回放改名/进阶/归返"},
    "fairy_deleted":       {"sc": [29001], "via": "patch_fairy_detail",
                            "note": "已放归圣灵，避免详情里复活"},
    "quest_extra":         {"sc": [30522], "via": "_patch_quest_period",
                            "note": "周常已领档位补进详情"},
    # 2026-11-24：周挑战积分账号级真值（write/weekly_challenge.json，存 CS 上报
    # 原始次数）；34003 详情按当前期次现算分回灌 wc.current.score。
    # 形状由 REG.msg_class(34003) 运行时确认，via 锚点在 weekly_challenge.py。
    "weekly_challenge":    {"sc": [34003], "via": "_patch_34003",
                            "note": "周挑战积分账号级域（原始次数落盘）；34003 "
                                    "详情 wc.current.score 由当前期次 raw 经配表现算回灌；"
                                    "写点=feature_config_gaps 的 34010 score / "
                                    "33453+34004 start；score2 无真值不写"},
    "expl_session":        {"sc": [30312], "via": "detail_overlay",
                            "note": "探索局内事件 + 会话，30312 详情回灌"},
    "factory":             {"sc": [], "via": "_detail",
                            "note": "工厂详情帧回灌（DETAIL_SC 由模块定义）"},
    "month_card":          {"sc": [33505], "via": "_detail",
                            "note": "月卡详情 33505"},
    "dungeon_tower":       {"sc": [35004, 32503], "via": "_detail",
                            "note": "无尽塔详情 + 结算 diff"},
    "sign_activity":       {"sc": [34052], "via": "_detail",
                            "note": "签到详情 34052"},
    "warchess_session":    {"sc": [37018], "via": "_detail",
                            "note": "战棋局内会话详情"},
    "warchess_season":     {"sc": [37022], "via": "_detail",
                            "note": "战棋赛季详情"},
    "store_bought":        {"sc": [30252], "via": "_store_detail",
                            "note": "商店限购已购数量回带货架"},
    "main_preset":         {"sc": [35306], "via": "_patch_main_preset",
                            "note": "主界面预设详情 35306"},
    "ath_state":           {"sc": [30702], "via": "patch_detail",
                            "note": "30702 只回 heroSlot 本地替代 lv/exp（30710 派生，"
                                    "非官服权威）；30702.data 客户端不读已停灌，"
                                    "deleted/重组/芯片属性无权威形状不灌"},
    "mail":                {"sc": [30620], "via": "_patch_mail_inbox",
                            "note": "邮件已读/已删状态"},
    "sector_reward":       {"sc": [30272], "via": "patch_achiv",
                            "note": "扇区成就完成度/宝箱已领"},
    "training":            {"sc": [], "via": "_detail",
                            "note": "训练详情回灌"},
    "hero_skins":          {"sc": [10005], "via": "_worn_skins",
                            "note": "穿着注入 10005 basic.skinId；真值所有权已迁"
                                    " hero_state.json（skin/skins），账号根本域只读兼容"},
    "account_progress":    {"sc": [10005, 30502], "via": "patch_sync_user_data",
                            "note": "P2 成就已领/已完成 + 等级经验 + 解锁集合；"
                                    "10005 与 30502 详情回灌，取基线并集；"
                                    "成就等级已领真值已迁 progress.claimed，并集含 progress"},
    # 2026-11-22 官服冷启真帧确认形状后，progress 从 NO_REPLAY 转 REPLAY。
    # progress_replay.patch 是统一可 grep 锚点：只读 progress.json，并集进
    # 10005.quest.mainLineQuest / 30279.data+records / 30502.levelRewradsPicked，
    # 三处 SC 形状见 真帧记录 §6。
    "progress":            {"sc": [10005, 30279, 30502], "via": "patch",
                            "note": "统一进度域权威回灌；写点唯一=progress_store/"
                                    "progress_stage/progress_mainline/progress_achievement；"
                                    "登录详情取 progress 并集，旧兼容桶不清"},
    # 2026-11-15 逐域复核：这两条此前误登记在 NO_REPLAY。
    # lottery 的 30059 详情帧本来就按 live.lottery 落盘状态派生重建
    # （lottery_handler.detail：total/records 取 write/lottery.json），
    #   登记表「抽卡累计/记录重登回退」与代码矛盾 → 修正为已回灌。
    # dorm 的 30818 有官服 1673B 完整详情形状，本轮在 _apply_patches
    #   叠加 write/dorm.json 的房间装修/改名/串门状态（基线节点内覆盖）。
    "lottery":             {"sc": [30059], "via": "detail",
                            "note": "抽卡详情 30059 从 live.lottery 落盘状态派生重建"},
    "dorm":                {"sc": [30818], "via": "patch_detail",
                            "note": "宿舍详情 30818 官服形状基线 + 账号状态叠加；"
                                    "真值所有权已迁 dorm_state.json（houses/bound/heroTalks）"},
}

# ---------------------------------------------------------------- 无回灌
# domain -> 为什么重登会回退（不是待办，是形状/语义边界）
NO_REPLAY = {
    "activity_actions": "仅活动侧写记录，无详情 patch",
    # 2026-11-24：限时周问答（35230 记分 / 35232 真发货）。携带界面态的
    # 33742 activityAnswer 继续由 nc_time_patch 剥离：客户端用**本地配表**
    # activity_answer_problem[actId][order].end_time 判过期，未包 pcall 的
    # error 会吃掉后续字段（真机 27006 崩溃，见 activity_answer.py 文件头）；
    # 本域只把期次进度与领取真值落到 StateStore，无独立安全详情帧可回灌。
    "activity_answer": "限时周问答期次进度域（write/activity_answer.json）："
                       "35230 按 (order,qid) 落 choice、35232 按 (order,needScore) "
                       "幂等领奖真发货。33742/33745 的 activityAnswer 于 2026-11-24 "
                       "改为按当前有效期次重建最小对象（actId/order，choice 清空），"
                       "只让答题页可见、不回显玩家已答进度——choice/rewardGot 的真值"
                       "在 activity_answer.json 供领奖校验，不依赖界面帧，故仍 NO_REPLAY。"
                       "基线 order144（2023）会触发 error(27006)，重建用未过期 order 规避",
    "archive_granted": "领奖去重桶，本身不参与界面状态",
    "archive_state": "档案室写 handler 读改写（人形档案/白情相册/卡牌墙）；"
                     "相册 35419 详情请求时从本域构造（请求即回灌），"
                     "其余无独立详情帧。33312 签名/10108 客户端记录已移交 "
                     "user_profile（登录包回灌）",
    "battle_sessions": "写 handler 回空壳 SC，无详情帧形状",
    "battle_dungeon_session": "战斗会话，无详情帧回灌",
    "building_collect": "30081/30085 空壳应答，未登记 DIFF_KEEP_CMDS",
    "chip_layout": "芯片装配布局（30722/30724/30726 写 installed 槽位->芯片 uid），"
                   "自带专用真值；登录 10005 无对应字段、无独立详情帧可回灌，"
                   "写类 SC 即带装配结果（dedicated，不进底座）",
    "ath_overlay": "ATH 芯片账号级叠加层（装配/卸载/锁定/重构/删除的写结果），"
                   "不作为独立 SC 域回灌；登录签发 30728 时由 "
                   "nc_time_patch._patch_ath_blobs → ath_catalog.patch_detail_batch "
                   "把叠加层灌进原始芯片对象（via 在 patch 层，非独立详情帧）；"
                   "自身无独立回灌 SC，按 dedicated 登记 NO_REPLAY（不进底座）",
    "enter_interface": "A 缺形状：10109 paired_sc=[]，客户端不等待专属回包",
    "guide": "触发式引导完成记录（write/guide.json）：33401 上报 id 落盘；"
             "fresh 新号 10005 由 feature_guide.patch_sync_user_data 回灌 "
             "userBase.triggerGuidance（播一条记一条、重登不重播）。"
             "非 fresh 老账号不回灌、保持 nc_state 55 条全 true 静默兜底；"
             "无独立详情帧，dedicated + NO_REPLAY",
    "event_selects": "设计上「记录，不改应答」",
    "exploration_drop": "A 缺形状/内部桶：30323 战斗结算掉落去重桶（dedupe_bucket），"
                        "物品效果已进 resource.json（REPLAY via _overlay_resource）；"
                        "桶本身无详情帧、无界面状态，不回灌",
    "hero_dungeon": "已废弃：34525 经客户端实证是「点星标收藏常用人形」"
                    "（UIPlotDungeon:OnClickFavouriteBtn），非挑战协议；"
                    "服务端不再写该域（旧脏数据不删，仅不再新增）",
    "hero_favourite": "A 缺形状：34525 星标收藏，客户端状态是纯本地内存"
                      "（HeroData.__isFavouriteHero），10005 无该字段，"
                      "只有审计留痕、无界面真值可回灌",
    "hero_vows": "A 缺形状：31221/31223/31225 官服抓包全缺席，pb 仅写应答",
    "pay_gift": "B 语义豁免：34501/34543/10103 有官服形状但都是即时写应答，"
                "自选结果消费后无详情帧可读",
    "recharge": "B 语义豁免：审计流水，10103 有官服形状但余额真相源是 "
                "resource.json，硬塞会把花掉的货币顶回去",
    "story_side": "A 缺形状：支线去重桶，无界面状态、无详情 CS/SC",
    "timing_pick": "A 缺形状：34906 官服缺席，pb 仅 {ret,syncUpdateDiff}；"
                   "10005 timingBrief 分片形状未核验，暂不注入",
    "building": "建筑状态无详情 patch（与 factory 详情不同域）",
    "friends": "好友名单由登录突发静态下发，非账号进度",
    "assist": "助战状态由登录突发静态下发",
    "backpack_used": "背包使用记录，无详情帧",
    "battlepass_taken": "通行证领奖去重，无详情 patch",
    "milestone": "里程碑领奖去重，无详情 patch",
    # ---- 2026-11-22 P0-04 前置登记（idempotency）----
    # progress 已于同日拿到官服 10005/30279/30502 真帧形状并补上
    # progress_replay.patch 锚点，移入上方 REPLAY；本处只剩内部桶 idempotency。
    "idempotency": "A 缺形状/内部桶：幂等事实落 activity_gaps_claims.json / "
                   "config_grants_claims.json 等内部桶（mark_once/progress idem），"
                   "无界面状态、无详情 CS/SC；ack 只用于重复请求回显而非登录回灌，"
                   "无 via 锚点可 grep",
    # ---- 2026-11-22 回灌闭环：三个内部桶补登记（消除 ⚠️ 未登记）----
    # 三者的玩家可见效果都已在别的域回灌（resource / story_state），
    # 桶本身只做写请求判重或服务端强校验，无详情 CS/SC，按纪律登记 NO_REPLAY。
    "activity_gaps_claims": "A 缺形状/内部桶：领奖幂等桶（mark_once 写），发奖效果已进 "
                            "resource.json（REPLAY via _overlay_resource）；桶只用于写请求"
                            "判重，无界面状态、无详情帧，不回灌",
    "pay_gift_limit": "无需回灌：服务端每次 CS_Gift_Buy 强校验的限额计数，客户端上限来自"
                      "配置；无详情 CS/SC 承载，硬回灌会与服务端真相源冲突",
    "story_granted": "A 缺形状/内部桶：剧情发奖去重桶（Backpack.grant→mark_once），物品"
                     "效果已进 resource.json、剧情完成已进 story_state.json（均已 REPLAY）；"
                     "桶本身无详情帧、无界面状态，不回灌",
    "granted": "A 缺形状/内部桶：Backpack.grant 的默认幂等去重桶（dedupe_bucket="
               "\"granted\"），战令/活动领奖去重流水（如 bp:2:0:3）；发奖效果已进 "
               "resource.json、战令领奖位已进 battlepass_state.json，桶本身无详情帧、"
               "无界面状态，不回灌（与 story_granted/archive_granted 同类）",
    "battlepass_state": "战令进度专用真值（lv/exp/unlockSenior/taken），由 33601 "
                        "SC_BATTLEPASS_Detail 经 nc_time_patch._fill_battlepass/"
                        "_apply_bp_progress 回灌界面；本域是服务端落盘真相，无独立详情帧，"
                        "dedicated + NO_REPLAY（与 ath_overlay 同类）",
    "explore_fund": "探索基金解锁位/领取掩码账号级真相，由 33611/33613 的 "
                    "activityExploreFund 分片即时回灌；奖励效果已进 resource.json/"
                    "背包，本域无独立详情帧，dedicated + NO_REPLAY",
}

# 2026-11-15 审计时 ``write/*.json`` 实际出现过的域（自检用来锁「全部登记」）。
KNOWN_DOMAINS = frozenset([
    "account_progress", "activity_actions", "activity_answer", "archive_granted", "archive_state",
    "battle_dungeon_session", "battle_sessions", "battlepass_state",
    "building_collect", "command_skills", "dorm", "dungeon_tower",
    "explore_fund",
    "enter_interface", "event_selects", "expl_session", "exploration_drop",
    "factory", "fairy",
    "granted", "fairy_deleted", "formations", "guide", "hero_dungeon", "hero_favourite",
    "hero_levels", "hero_state",
    "hero_potentials", "hero_specweapons", "hero_stars", "hero_vows",
    "lottery", "month_card", "pay_gift", "quest_extra", "recharge", "resource",
    "sector_stage", "sign_activity", "stm", "store_bought", "story_side",
    "story_state", "timing_pick", "user_profile", "warchess_season",
    "warchess_session", "weekly_challenge",
])


# ---------------------------------------------------------------- 域属性登记
# 回答三个问题（与上面「能不能回灌」正交）：
#   1. 这个域**该不该**进统一状态机（kind）
#   2. 它有没有**唯一写入口**（writer；空串 = 尚未收口，多处裸写）
#   3. 它的写入**有没有账本行**（ledger；True 时必须在 server/ 找得到
#      `DOMAIN = "<domain>"` 的 StateStore 子类或等价的 state_journal 落点）
#
# kind 取值：
#   state     —— 进 StateStore 的「现在什么样」（锁/原子落盘/业务幂等/domain 账本）
#   state_pending —— 语义是 state，但写点还没收到 StateStore（待迁的散点）
#   progress  —— 进 ProgressStore 的「做过什么」（counters/completed/claimed）
#   balance   —— 余额（货币=itemId 物品；本层不持有，真相源 resource.json/stm）
#   dedicated —— 自带专用真值文件（独立子系统或官方详情帧专用），**不该**并入底座
#   bucket    —— 内部去重桶（幂等/去重），无界面状态，不该并入
#   session   —— 局内会话（战斗/探索/战棋），随场景生灭，不属账号状态
#   legacy    —— 迁移后只读镜像（写点已迁走，文件仅作兼容读）
#   sealed    —— 语义上不该回灌（审计流水 / 登录静态下发 / 余额派生）
#
# 维护纪律：新增落盘域在本表登记一行；`writer` 非空时必须能在 server/ 源码
# 里 grep 到同名函数/方法，`ledger=True` 时必须能 grep 到 `DOMAIN = "<domain>"`
# 的 StateStore 子类（或等价的 state_journal 落点）。填错会被
# `检查脚本` 打回 —— 与 via 同一套「表不能离开代码」的规矩。
# `writer` 留空串是**有信息量**的：表示该域尚未收口到唯一写入口，正是要暴露的「散」。
DOMAIN_META = {
    # ---- 状态域（已进 StateStore）----
    "hero_state":           ("state", "HeroStateStore", True),
    "fairy":                ("state", "FairyStateStore", True),
    "dorm":                 ("state", "DormStateStore", True),
    # ---- 进度域 ----
    "progress":             ("progress", "ProgressStore", True),
    "quest_extra":          ("progress", "", True),
    "account_progress":     ("progress", "", True),
    "sector_reward":        ("progress", "", True),
    "sign_activity":        ("progress", "feature_p3_sign", True),
    # 限时周问答：StateStore 状态域，唯一写入口 AnswerStore，写点收敛在
    # activity_answer（35230 记分 / 35232 真发货）；33742 界面态维持剥离，
    # 无详情帧回灌，故 REPLAY/NO_REPLAY 归 NO_REPLAY。
    "activity_answer":      ("state", "AnswerStore", True),
    # 周挑战积分：StateStore 状态域，唯一写入口 WeeklyChallengeStore，
    # 写点收敛在 feature_config_gaps（34010 结算 / 33453+34004 开局）。
    "weekly_challenge":     ("state", "WeeklyChallengeStore", True),
    # ---- 余额 ----
    "resource":             ("balance", "", True),
    "stm":                  ("balance", "", True),
    # ---- 迁移后只读镜像 ----
    "hero_levels":          ("legacy", "", False),
    "hero_stars":           ("legacy", "", False),
    "hero_potentials":      ("legacy", "", False),
    "hero_skins":           ("legacy", "", False),
    "hero_specweapons":     ("legacy", "", False),
    "fairy_deleted":        ("legacy", "", False),
    "hero_dungeon":         ("legacy", "", False),
    # ---- 待迁（语义上是 state，尚未接入 StateStore；接入后改成 state + writer）----
    # 2026-11-23：hero_* 八个子域已全部收口进 hero_state，
    # 待迁清单由此清零；下一个候选是下面这些自带专用真值的子系统（不建议动）。
    "formations":           ("dedicated", "", True),
    "command_skills":       ("dedicated", "", True),
    # ---- 自带专用真值（不该并入底座）----
    "sector_stage":         ("dedicated", "", True),
    "story_state":          ("dedicated", "", True),
    "lottery":              ("dedicated", "", True),
    "month_card":           ("dedicated", "", True),
    "dungeon_tower":        ("dedicated", "", True),
    "warchess_season":      ("dedicated", "", True),
    "store_bought":         ("dedicated", "", True),
    "main_preset":          ("dedicated", "", True),
    "ath_state":            ("dedicated", "", True),
    "mail":                 ("dedicated", "", True),
    "training":             ("dedicated", "", True),
    "factory":              ("dedicated", "", True),
    "building":             ("dedicated", "", True),
    "building_collect":     ("dedicated", "", True),
    "timing_pick":          ("dedicated", "", True),
    "archive_state":        ("dedicated", "", True),
    # 芯片装配布局：30722/30724/30726 写，专用真值（installed 槽位 -> 芯片 uid），
    # 语义上不属于底座状态也不属于进度，留在 dedicated；writer 有唯一模块。
    "chip_layout":          ("dedicated", "feature_handlers", True),
    # 战令进度：feature_bp_state 唯一写入口，33601 详情帧回灌界面（本域 dedicated）。
    "battlepass_state":     ("dedicated", "feature_bp_state", True),
    # 探索基金：feature_explore_fund.ExploreFundStore 唯一写入口，
    # 33611/33613 activityExploreFund 分片即时回灌（本域 dedicated）。
    "explore_fund":         ("dedicated", "ExploreFundStore", True),
    # ATH 芯片账号级叠加层：ath_catalog 唯一写入口，登录经 30728 patch 回灌，
    # 自身无独立详情帧，dedicated + NO_REPLAY（与 chip_layout 同类）。
    "ath_overlay":          ("dedicated", "ath_catalog", True),
    "hero_favourite":       ("dedicated", "", True),
    "hero_vows":            ("dedicated", "", True),
    "user_profile":         ("dedicated", "", True),
    # 触发式引导完成记录：feature_guide 唯一写入口，fresh 账号 10005 patch 回灌，
    # 无独立详情帧，dedicated + NO_REPLAY（与 chip_layout/ath_overlay 同类）。
    "guide":                ("dedicated", "feature_guide", True),
    # ---- 局内会话 ----
    "battle_sessions":      ("session", "", True),
    "battle_dungeon_session": ("session", "", False),
    "expl_session":         ("session", "", True),
    "event_selects":        ("session", "", True),
    "warchess_session":     ("session", "", True),
    # ---- 内部去重桶 ----
    "idempotency":          ("bucket", "", False),
    # Backpack.grant 的默认幂等去重桶（dedupe_bucket="granted"）；与
    # story_granted/archive_granted 同类，领奖去重流水，不参与界面状态回灌。
    "granted":              ("bucket", "", False),
    "activity_gaps_claims": ("bucket", "", False),
    "pay_gift_limit":       ("bucket", "", False),
    "story_granted":        ("bucket", "", False),
    "archive_granted":      ("bucket", "", False),
    "activity_actions":     ("bucket", "", True),
    "backpack_used":        ("bucket", "", False),
    "battlepass_taken":     ("bucket", "", False),
    "milestone":            ("bucket", "", False),
    "exploration_drop":     ("bucket", "", False),
    "story_side":           ("bucket", "", False),
    "enter_interface":      ("bucket", "", False),
    # ---- 语义豁免 ----
    "recharge":             ("sealed", "", True),
    "pay_gift":             ("sealed", "", True),
    "friends":              ("sealed", "", False),
    "assist":               ("sealed", "", False),
}

# kind 枚举（自检用；写错 kind 会被打回）
KINDS = frozenset(("state", "state_pending", "progress", "balance", "dedicated",
                   "bucket", "session", "legacy", "sealed"))


def meta(domain):
    """取一个域的三项属性 ``{"kind","writer","ledger"}``；未登记返回 None。"""
    row = DOMAIN_META.get(domain)
    if not row:
        return None
    return {"kind": row[0], "writer": row[1], "ledger": bool(row[2])}


def coverage(domain):
    """查一个域的回灌覆盖；未登记返回 None（CLI 会标 ⚠️）。

    返回 ``{"replay": bool, "sc": [...], "via"/"note": str, "registered": True}``，
    并附带 ``kind/writer/ledger`` 三项属性（未登记属性时为 None）。
    """
    m = meta(domain)
    if domain in REPLAY:
        d = dict(REPLAY[domain])
        d["replay"] = True
        d["registered"] = True
        d.update(m or {"kind": None, "writer": "", "ledger": False})
        return d
    if domain in NO_REPLAY:
        out = {"replay": False, "sc": [], "via": "",
               "note": NO_REPLAY[domain], "registered": True}
        out.update(m or {"kind": None, "writer": "", "ledger": False})
        return out
    return None


def all_domains():
    """表内已登记的域全集（供自检与 CLI 汇总）。"""
    return frozenset(REPLAY) | frozenset(NO_REPLAY)
