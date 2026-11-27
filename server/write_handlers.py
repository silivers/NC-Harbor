#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P4 写类 handler —— 让「写操作」真正生效（P3 只解决了「读」）。

背景：P3 之后所有上行都有应答（54/54，0 死路），但写类请求（升级 / 编队 /
收菜 / 誓约 / 指挥技能 / 定时领取…）只是回了个 `ret=0` 的空壳：状态既不落盘
也不回显，重登即丢。P4 补上另一半。

设计原则（照换肤 30046 的模板，2026-10-10 真机验证过的那个）：
  1. 解析 CS 明文（上行已在 nc_server._on_frame 用 nc_codec.decode_up 解密）
  2. 状态落盘到 `state/write/<name>.json`（tmp + os.replace 原子写）
  3. 构造 SC：`ret=0` + `syncUpdateDiff` 携带**相关状态**
  4. ⚠️ 失败一律返回 None → 交回默认链路（_state_reply / proto 空消息兜底），
     **绝不比原来的应答更差**

⚠️ 探索战斗类（30321 / 30323 / 30329 / 30401）以「不劣于原链路」为底线：
   30323 / 30329 的 over / showRewards / dropActiveAlg 语义已按官服抓包真值构造
   （analysis/official_20261114/30324_down_*.json、30330_down_*.json）。
   30321 原先只落盘、回空包；官服 30322 恒为 `{seed, times}`，空包会让客户端
   `AddWaitData(msg.seed)` 拿到 nil —— 2026-11-14 形状比对定位后补齐 seed。
   30401（事件选择）仍只落盘：本地探索格子全部合成为 monster（
   exploration.py `_grid_type_of`），evt 格在本地根本不出现，补应答等于造死代码。

⚠️ 换肤的前车之鉴：客户端 `AllSkinData:UpdateData` 是
   `self.skinDic[heroId] = v.unlockSkin` **整体替换**而非合并，
   所以 syncUpdateDiff 里凡是 map，都要回**全量**，不能只回增量。
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# 端到端「功能还原」框架：持久化 / 背包适配 / 静态分片读取 / 应答构造 / 验收矩阵
from feature_restore import (FeatureStore, Backpack, ShardReader,  # noqa: E402
                             Response, exploration_base, monster_template)
from google.protobuf import json_format                            # noqa: E402
import exploration as explr                                       # noqa: E402
import account_progress                                            # noqa: E402  P2 账号进度状态
import settlement_service                                          # noqa: E402  请求指纹（退化幂等键）
import hero_cost as HC                                             # noqa: E402  升星/潜能消耗真值
# 框架 Feature 登记（任务/芯片等在此注册进 REGISTRY，使分发层生效）
import feature_handlers  # noqa: E402  (导入即 register_all)

# 多账号：默认落点指向 default 账号目录（与 account_store 迁移布局一致）。
DEFAULT_ACCOUNT_DIR = os.path.join(HERE, "state", "saves", "default")
WRITE_DIR = os.path.join(DEFAULT_ACCOUNT_DIR, "write")

# 升星 / 潜能突破的**兜底**封顶。真实上限一律从配表推导（见 hero_cost）：
#   · 升星 → `max(hero_rank.rank)`（本配表 = 10）
#   · 潜能 → `min(hero_potential 档数 - 1, 6)`（本配表 = 6）
# 这两个常量只在配表不可用时兜底，任何业务判定都以 hero_cost 的结果为准。
MAX_STAR = 12
MAX_POTENTIAL = 10

# BUG-07 / P0-02：限购超额时 SC 回带的 ret（非 0 = 失败，不发货、不回 diff）。
# 客户端把任意非 0 当购买失败处理（ShowSCErrorMsg），不会走成功回调。
STORE_LIMIT_EXCEEDED = -1


class WriteHandlers:
    """写类请求的处理与持久化。

    :param reg:  nc_registry 的 REG（提供 fq_of / msg_class）
    :param emit: Dispatcher._emit(cmd, payload, tag) -> (cmd, payload, seq)
    """

    def __init__(self, reg, emit, base=None, verbose=True,
                 star_baseline=5, potential_baseline=0,
                 live=None, sections_path=None, hero_full=None, role=None):
        self.REG = reg
        self.emit = emit
        self.star_baseline = int(star_baseline)
        self.potential_baseline = int(potential_baseline)
        self.verbose = verbose
        self.stats = {}
        # —— 功能还原框架适配 ——
        # FeatureStore：账号级原子落盘（write/<domain>.json）
        # Backpack：把奖励变成背包/货币增量 + 30012 补推（依赖 live_state）
        # ShardReader：从 sections.json 只读抽取邮件附件
        self._dir = base or WRITE_DIR
        os.makedirs(self._dir, exist_ok=True)
        self.store = FeatureStore(self._dir)
        self.live = live
        self.backpack = Backpack(live, self.store)
        self.shard = ShardReader(sections_path)
        # hero_full(heroId) -> 完整 Hero 节点；即时 diff 用（见 nc_handlers._hero_full_snapshot）
        self.hero_full = hero_full
        # role() -> SC_Login.role（只读），feature 里需要真 uid/名字时用
        self.role = role

    @property
    def dir(self):
        """落盘根目录；赋值时同步给 FeatureStore，保证 `writers.dir = tmp` 重定向生效。"""
        return self._dir

    @dir.setter
    def dir(self, value):
        self._dir = value
        os.makedirs(self._dir, exist_ok=True)
        self.store.dir = value

    # ------------------------------------------------------------ 存储
    # 落盘统一委托 FeatureStore（账号级原子写，见 feature_restore.FeatureStore），
    # 此处不复刻实现，保证 write/<domain>.json 的唯一真相源（M1）。
    def load(self, name):
        return self.store.load(name)

    def save(self, name, d):
        self.store.save(name, d)

    # ------------------------------------------------------------ 工具
    def _req(self, cs_cmd, payload):
        fq = self.REG.fq_of(cs_cmd)
        if not fq:
            return None
        m = self.REG.msg_class(fq)()
        m.ParseFromString(payload)
        return m

    def _sc(self, sc_cmd, fill=None):
        """构造一个 ret=0 的 SC 并下发；fill 失败或消息不存在时返回 None。
        统一委托 feature_restore.Response.build 构造，避免与 Response 重复实现
        「ret=0 + diff」逻辑（M2）。返回 self.emit 的结果列表，保持旧调用契约。"""
        raw, _ = Response.build(sc_cmd, fill=fill)
        if raw is None:
            return None
        e = self.emit(sc_cmd, raw, "write")
        return [e] if e else None

    def _sc_flagged(self, sc_cmd, fill, flags=()):
        """带 diff flag 的 SC 构造；构造失败回落 ret=0 空包（不劣于原应答）。

        `flags` 与 `fill` 必须成对：`Response.build` 会校验 flag 对应子消息非空，
        否则跳过该 flag（PITFALLS H.3），绝不产出会触发 `can't apply diff` 的坏包。
        """
        raw, _ = Response.build(sc_cmd, fill=fill, flags=flags)
        if raw is None:
            raw, _ = Response.build(sc_cmd, fill=lambda m: setattr(m, "ret", 0))
        if raw is None:
            return None
        e = self.emit(sc_cmd, raw, "write")
        return [e] if e else None

    def _diff(self, m):
        return getattr(m, "syncUpdateDiff", None)

    def _log(self, msg):
        if self.verbose:
            print("[*] " + msg)

    # ------------------------------------------------------------ 分派表
    # cs_cmd -> (存储名, 处理方法名)
    TABLE = {
        30029: ("hero_state", "_hero_upgrade"),
        30038: ("formations", "_formation_fresh"),
        30080: ("building_collect", "_building_collect"),
        30084: ("building_collect", "_building_collect_group"),
        31054: ("command_skills", "_command_skill_save"),
        31220: ("hero_vows", "_hero_vow"),
        34905: ("timing_pick", "_timing_pick_all"),
        # —— 养成增量：星级突破 / 潜能升级（上行只报 hero，服务端累加并落盘绝对星）——
        30034: ("hero_state", "_hero_add_star"),
        30044: ("hero_state", "_hero_potential"),
        # 探索战斗：只落盘，不构造应答（见模块 docstring）
        30321: ("battle_sessions", "_battle_start"),
        30323: ("battle_sessions", "_battle_settle"),
        30329: ("battle_sessions", "_battle_alg_select"),
        30401: ("event_selects", "_event_select"),
        # —— 探索楼层 / 结算闭环（2026-11-14）：打通「通层 → 结算 → 拿奖励」——
        # 30307 下一层 / 30309 结算 / 30317 楼层次结算 / 30319 奖励展示。
        # 30309 原挂在 nc_common.DOMAIN_CALC_ROUTES（explore_settle），
        # 那条路径只有 calc 演算、拿不到会话与关卡配置，且下发的奖励 id 来自
        # exploration.chip_pool（池 id），item 表里根本不存在 → 客户端结算界面
        # `AddItemFunc` 直接 error。这里改为会话 + sector_stage 真值驱动。
        30307: ("exploration_flow", "_exploration_next_floor"),
        30309: ("exploration_flow", "_exploration_settle"),
        30317: ("exploration_flow", "_exploration_settle_floor"),
        30319: ("exploration_flow", "_exploration_rewards_show"),
        # —— P1 日常循环（FEATURE_GAPS §3-I / §4-P1）：邮件领取 ——
        30606: ("mail", "_mail_receive"),          # 单封领取附件 → 30607
        30610: ("mail", "_mail_oneclick"),         # 一键领取 → 30611
        # —— 邮件已读 / 删除（L1 → L3）——
        30604: ("mail", "_mail_read"),            # 标记已读 → 30605
        30608: ("mail", "_mail_delete"),          # 删除 → 30609
        # —— 邮件剩余三条（拉取 / 一键删除 / 收藏）——
        30602: ("mail", "_mail_fetch"),           # 拉取新邮件 → 30603（客户端自查 30620）
        30615: ("mail", "_mail_onekey_delete"),   # 一键删除 → 30616
        30617: ("mail", "_mail_favorite"),        # 收藏 / 取消收藏 → 30618
        # ⚠️ `CS_MAIL_Detail`(30613) 刻意**不接管**：客户端 MailNetworkCtrl 只注册了
        # 30601/30603/30605/30607/30609/30611/30612/30616/30618/30620 十个 SC handler，
        # 30614 在客户端**没有接收方**（NetworkProto.lua:988 只有常量字符串）。
        # 官方即使回数据也没人接，回空包与官方一致 —— 别再"顺手补"一次。
        # —— P1 成就领取（§3-I）——
        30503: ("achievement", "_achievement_reward"),   # 等级奖励 → 30504
        # —— P1 商店购买扣减（§3-H / §4-P1）：限购次数/库存落盘 ——
        30253: ("store_bought", "_store_purchase"),      # → 30254
        # 批量购买（房间主题一键购）：30261 自带 data[] + 内嵌 resource diff，
        # 已登记 DIFF_KEEP_CMDS（PITFALLS BF / msg_store.pb 的 data 是 repeated）。
        30260: ("store_bought", "_store_purchase_batch"),  # → 30261
    }

    def handle(self, cs_cmd, payload):
        """返回 [(sc, payload, seq)] 或 None（None = 交回默认链路）。"""
        ent = self.TABLE.get(cs_cmd)
        if not ent:
            # 框架分发层：TABLE 未命中的写类请求委托 feature_restore.REGISTRY。
            # 使「功能还原框架」成为真实可运行的分发层（feature_handlers 注册的
            # 任务/芯片等 Feature 在这里被实际分发，而非仅被 3 个旧 handler 私用原语）。
            try:
                from feature_restore import REGISTRY
                if REGISTRY.get(cs_cmd) is not None:
                    return REGISTRY.dispatch(cs_cmd, payload, self._feature_ctx())
            except Exception as e:
                print("[!] 框架分发异常 cs=%s: %s" % (cs_cmd, e))
            return None
        name, meth = ent
        fn = getattr(self, meth, None)
        if fn is None:
            return None
        try:
            out = fn(payload)
        except Exception as e:
            print("[!] 写类 handler %s 异常: %s" % (cs_cmd, e))
            return None
        return out

    def _feature_ctx(self):
        """构造/复用传给 Feature handler 的上下文（含框架原语）。"""
        if getattr(self, "_fctx", None) is None:
            self._fctx = feature_handlers.FeatureContext(
                emit=self.emit, live=self.live, store=self.store,
                shard=self.shard, backpack=self.backpack, log=self._log,
                hero_full=self.hero_full, role=self.role,
                star_baseline=self.star_baseline)
        return self._fctx

    # ------------------------------------------------------------ 各 handler
    def _hero_upgrade(self, payload):
        """30029 CS_HERO_Upgrade{hero, aimLv} -> 30030。

        直接采用客户端上报的 aimLv：等级由客户端按资源算好再上报，
        服务端自行 clamp 反而可能算出配置表里不存在的值。

        等级真值归 `hero_state`（与 30034 星级、30036 技能同一域、同一套机制）。
        幂等键用 **目标等级** 而不是「当前等级」：30029 是绝对赋值语义，
        同一目标重复点不该重复记账；拿到 write_dir 时才有新域，否则退回旧桶。
        """
        req = self._req(30029, payload)
        if req is None:
            return None
        hero, lv = int(req.hero), int(req.aimLv)
        if hero > 0 and lv > 0:
            import hero_truth as HT
            st = HT.state_of(self.store)
            if st is not None:
                st.set_level(hero, lv, source="cs:30029",
                             idem_key="cs30029:%d@%d" % (hero, lv))
                n_lv = len(st.all_heroes())
            else:
                d = self.load("hero_levels")
                d[str(hero)] = lv
                self.save("hero_levels", d)
                n_lv = len(d)
            self._log("升级 hero=%d -> lv=%d（共 %d 个角色已记录）"
                      % (hero, lv, n_lv))
        return self._sc(30030, lambda m: self._fill_hero_level(m, hero, lv))

    def _fill_hero_level(self, m, hero, lv):
        diff = self._diff(m)
        if diff is None:
            return
        hv = diff.hero.update[hero]
        hv.basic.id = hero
        hv.basic.level = lv

    def _formation_fresh(self, payload):
        """30038 CS_HERO_FormationFresh{id, data, fairyUid} -> 30039。

        落盘**编队本体**（Formation 兼容 dict），供 unlock_inject 在 10005
        登录包里合并进 heroGroup.formation（客户端服务器权威重建编队，
        不注入则重登丢编队）。

        ⚠️ 字段号陷阱：CS_HERO_FormationFresh.fairyUid=3，而 Formation.fairyUid=8，
        两者**不能**字节级互解（否则 fairyUid 会被错塞进 name 字符串）。
        所以这里按字段名逐个转 dict，而不是整体 CopyFrom。
        data 在运行时是 ScalarMapContainer（单 map，尽管 proto 写 repeated map），
        MessageToDict 后是 {slot: heroDataId}。
        """
        req = self._req(30038, payload)
        if req is None:
            return None
        fid = int(req.id)
        if fid <= 0:
            return self._sc(30039)        # 非法 fid 不落盘（V2 合法性下限）
        data = {int(k): int(v) for k, v in req.data.items()}
        d = self.load("formations")
        # source/savedAt 是「玩家真的点过保存」的证据。旧桶（无 source）不能
        # 压过较新的 10005 账号基线；expl_formation / unlock_inject 共用此判据。
        d[str(fid)] = {
            "id": fid,
            "data": data,                  # {slot: heroDataId}
            "fairyUid": str(getattr(req, "fairyUid", 0) or 0),
            "source": "cs:30038",
            "savedAt": int(__import__("time").time()),
        }
        self.save("formations", d)
        self._log("编队保存 id=%d（共 %d 套）" % (fid, len(d)))
        # formation 的完整 proto 由登录注入回显，这里只回 ret=0
        return self._sc(30039)

    def _building_collect(self, payload):
        """30080 CS_BUILDING_Collect{id} -> 30081。"""
        req = self._req(30080, payload)
        if req is None:
            return None
        bid = int(req.id)
        d = self.load("building_collect")
        d.setdefault("single", {})[str(bid)] = int(__import__("time").time())
        self.save("building_collect", d)
        self._log("建筑收菜 id=%d" % bid)
        return self._sc(30081)

    def _building_collect_group(self, payload):
        """30084 CS_BUILDING_CollectGroup{gruop} -> 30085（注意原字段名拼错成 gruop）。"""
        req = self._req(30084, payload)
        if req is None:
            return None
        g = int(getattr(req, "gruop", 0) or 0)
        d = self.load("building_collect")
        d.setdefault("group", {})[str(g)] = int(__import__("time").time())
        self.save("building_collect", d)
        self._log("建筑一键收菜 gruop=%d" % g)
        return self._sc(30085)

    def _command_skill_save(self, payload):
        """31054 CS_COMMANDSKILL_SaveFromFormation{formId, commandTrees, tree} -> 31055。

        落盘指挥树本体，供 10005 登录包合并进 heroGroup.formation[fid]
        （指挥技能与编队同源：客户端从编队字节重建，重登不注入即丢）。

        commandTrees 运行时是 MessageMapContainer（单 map，尽管 proto 写 repeated map），
        MessageToDict 后是 {cid: {id, skills:[{skillId, lv}]}}；tree 是 uint32。
        """
        req = self._req(31054, payload)
        if req is None:
            return None
        fid = int(req.formId)
        if fid <= 0:
            return self._sc(31055)        # 非法 fid 不落盘（V2 合法性下限）
        ct = {}
        for cid, tree in req.commandTrees.items():
            ct[str(cid)] = {
                "id": int(tree.id),
                "skills": [{"skillId": int(s.skillId), "lv": int(s.lv)}
                           for s in tree.skills],
            }
        d = self.load("command_skills")
        d[str(fid)] = {"commandTrees": ct, "tree": int(getattr(req, "tree", 0) or 0)}
        self.save("command_skills", d)
        self._log("指挥技能保存 formId=%d（共 %d 套）" % (fid, len(d)))
        return self._sc(31055)

    def _hero_vow(self, payload):
        """31220 CS_HERO_Vow{heroId, cost2} -> 31221。

        必须落 ``ts``：31220 由本 TABLE 抢先接管，archive_handler 里唯一会写
        ``vows.ts`` 的 ``_vow`` 因 SHADOWED_BY_TABLE 永不执行；而登录 10005 回灌
        ``unlock_inject._p_hero_vows`` 靠 ``vowTime>0`` 判定「已誓约」。
        这里不落 ts → 重登客户端读到空 vow → 誓约视觉回退（真机实测）。
        """
        req = self._req(31220, payload)
        if req is None:
            return None
        hid = int(req.heroId)
        d = self.load("hero_vows")
        row = dict(d.get(str(hid)) or {})
        row["cost2"] = int(getattr(req, "cost2", 0) or 0)
        # 首次缔结才记 ts；重复点誓约不覆盖原始缔结时间（幂等、可审计）。
        row.setdefault("ts", int(time.time()))
        d[str(hid)] = row
        self.save("hero_vows", d)
        self._log("誓约 heroId=%d（共 %d 个）" % (hid, len(d)))
        return self._sc(31221)

    def _timing_pick_all(self, payload):
        """34905 CS_TimingProduct_PickAll{moduleId} -> 34906。"""
        req = self._req(34905, payload)
        if req is None:
            return None
        mid = int(req.moduleId)
        d = self.load("timing_pick")
        d[str(mid)] = int(__import__("time").time())
        self.save("timing_pick", d)
        self._log("定时产出领取 moduleId=%d" % mid)
        return self._sc(34906)

    # ------------------------------------------------------------ 养成增量
    def _count(self, item_id):
        """背包当前数量；无 live 时返回 0（拒绝写入，绝不假设"材料够"）。"""
        if self.live is None:
            return 0
        return int(self.live.backpack_count(item_id) or 0)

    def _consume(self, costs, reason):
        """扣材料并返回受影响的 itemId 列表（扣费前必须已校验过余额）。"""
        if not costs or self.live is None:
            return []
        return self.live.add_items([(iid, -abs(int(num))) for iid, num in costs],
                                   reason=reason)

    def _apply_res_diff(self, m, touched):
        """把本次扣材料的资源 diff 灌进 `syncUpdateDiff.resource`。"""
        if not touched or self.live is None:
            return False
        raw = self.live.res_diff_payload(item_ids=touched)
        if not raw:
            return False
        m.syncUpdateDiff.resource.ParseFromString(raw)
        return True

    def _hero_add_star(self, payload):
        """30034 CS_HERO_AddStar{hero} -> 30035。

        客户端契约（`HeroNetworkCtrl:_GetHeroStarDiffData`，逐条核过）：
          · 必须带 `syncUpdateDiff.hero.update[hero].basic.star`，且 hero 只允许 1 条；
          · 可选 `syncUpdateDiff.resource.backpack.updates`（用来展示"消耗了什么"）。

        消耗真值（`HeroData.StarNeedFrag/StarNeedCurrencyNum` + 配表）：
          `hero_rank[rank].upgrade_star_frag_cost` 个 `hero_data[hero].fragment`
          + `hero_rank[rank].upgrade_star_extra_cost[1]`（itemId/num）

        ⚠️ 旧实现是「报个 hero 就 +1 星，不校验、不扣材料」，配 starter 塞满的背包
        等于**无成本升满**。现在：满星 → HERO_STAR_MAX；材料不足 → NO_ENOUGH_ITEM；
        两者都不写盘、不扣费。
        """
        req = self._req(30034, payload)
        if req is None:
            return None
        hero = int(req.hero)
        if hero <= 0:
            return self._sc(30035, lambda m: setattr(m, "ret", HC.ERR_HERO_ID))

        # 星级真值归 `hero_state`（与 30036 技能共用一套 StateStore 机制）；
        # 旧 `hero_stars.json` 只在迁移期由 `hero_truth.current_star` 并集读取。
        # ★ 必须区分「显式记录 0/低星」与「完全没有记录」：
        # `current_star` 只在**两处都没有记录**时才回落到注入基线。
        import hero_truth as HT
        cur = HT.current_star(self.store, hero, baseline=self.star_baseline)

        costs, err = HC.star_next(hero, cur)
        if costs is None:
            self._log("突破拒绝 hero=%d rank=%d err=%d" % (hero, cur, err))
            return self._sc(30035, lambda m: setattr(m, "ret", int(err)))

        short = HC.missing(costs, self._count)
        if short:
            self._log("突破材料不足 hero=%d rank=%d 缺 %s" % (hero, cur, short))
            return self._sc(30035, lambda m: setattr(m, "ret", HC.ERR_NO_ENOUGH_ITEM))

        new = cur + 1
        touched = self._consume(costs, "hero_star:%d:%d->%d" % (hero, cur, new))
        # 写点唯一：`hero_state`；拿不到 write_dir 时退回旧桶，不让真实的
        # 加星静默丢失（与 30036 的降级路径同构）。
        st = HT.state_of(self.store)
        if st is not None:
            st.set_star(hero, new, source="cs:30034",
                        idem_key="cs30034:%d@%d" % (hero, cur))
            n_star = len(st.all_heroes())
        else:
            d = self.load("hero_stars")
            d[str(hero)] = new
            self.save("hero_stars", d)
            n_star = len(d)
        self._log("突破 hero=%d star %d->%d 扣 %s（共 %d 个角色已突破）"
                  % (hero, cur, new, costs, n_star))

        def fill(m):
            hv = m.syncUpdateDiff.hero.update[hero]
            hv.basic.id = hero
            hv.basic.star = new
            # 2026-11-24 真机：`HeroData:UpdateHeroData` 无条件执行
            # `self.level = baseData.level`，只回 star 会把等级覆盖成 proto
            # 默认 0 → `error("Can't find heroLevelCfg, level = 0")`，协程中断，
            # 扩容按钮永久「连接中...」。必须把服务端已知的完整基本字段一起回：
            # 等级取 10005 真值 ∪ 本服落盘，潜能取当前真值（否则会被置 0）。
            lv = self._hero_level(hero) or 1
            hv.basic.level = int(lv)
            hv.basic.potentialLvl = int(
                HT.current_potential(self.store, hero,
                                     default=self.potential_baseline))
            # 2026-11-23：升星跨过 `hero_skill.open_star` 时，新解锁的技能必须
            # 随同一帧下发。客户端 `HeroData:UpdateHeroRank()` 只改 star/rare，
            # 不会把 `HeroSkillData.level` 从 0 提到 1 —— 少这一步，1→6 星后
            # 生活技能仍是「LV.0 未解锁」，且没有任何 SC 会再补。
            merged = HT.merge_skills(hero, new,
                                     HT.saved_skills(self.store, hero))
            for sid, lv in merged.items():
                hv.skill.data[int(sid)] = int(lv)
            self._apply_res_diff(m, touched)

        flags = ("HERO",) + (("RESOURCE",) if touched else ())
        return self._sc_flagged(30035, fill, flags)

    def _hero_potential(self, payload):
        """30044 CS_HERO_PotentialUpgrade{hero} -> 30045。

        消耗真值（`HeroData.AblePotential` + 配表）：
          `hero_potential[hero][cur].cost`（map itemId→num），
          前置 `hero.level >= hero_potential[hero][cur].level_max`，
          上限 `GetMaxPotential()` = min(档数-1, 6)。

        ⚠️ 同上：旧实现白给一级潜能，现在按配表扣材料、校验等级前置与上限。
        """
        req = self._req(30044, payload)
        if req is None:
            return None
        hero = int(req.hero)
        if hero <= 0:
            return self._sc(30045, lambda m: setattr(m, "ret", HC.ERR_HERO_ID))

        d = self.load("hero_potentials")
        key = str(hero)
        # 潜能真值归 `hero_state.potential`（与星级/等级/技能同一域）；
        # 旧 `hero_potentials.json` 在迁移期由 `current_potential` 并集兜底。
        # `potential_baseline` 是「两个来源都没记录」时的注入基线 ——
        # 潜能 0 是**正常档位**（新角色），不能当成"没记录"。
        import hero_truth as HT
        cur = HT.current_potential(self.store, hero, self.potential_baseline)

        costs, lv_req, err = HC.potential_step(hero, cur)
        if costs is None:
            self._log("潜能拒绝 hero=%d cur=%d err=%d" % (hero, cur, err))
            return self._sc(30045, lambda m: setattr(m, "ret", int(err)))

        hero_lv = self._hero_level(hero)
        if hero_lv > 0 and lv_req > 0 and hero_lv < lv_req:
            self._log("潜能等级不足 hero=%d lv=%d 需 %d" % (hero, hero_lv, lv_req))
            return self._sc(30045, lambda m: setattr(m, "ret", HC.ERR_LV_CANNOT_POTENTIAL))

        short = HC.missing(costs, self._count)
        if short:
            self._log("潜能材料不足 hero=%d 缺 %s" % (hero, short))
            return self._sc(30045, lambda m: setattr(m, "ret", HC.ERR_NO_ENOUGH_ITEM))

        new = cur + 1
        touched = self._consume(costs, "hero_potential:%d:%d->%d" % (hero, cur, new))
        st = HT.state_of(self.store)
        if st is not None:
            st.set_potential(hero, new, source="cs:30044",
                             idem_key="cs30044:%d@%d" % (hero, cur))
            n_pot = len(st.all_heroes())
        else:
            d[str(hero)] = new
            self.save("hero_potentials", d)
            n_pot = len(d)
        self._log("潜能 hero=%d potentialLvl %d->%d 扣 %s（共 %d 个角色已升潜能）"
                  % (hero, cur, new, costs, n_pot))

        def fill(m):
            hv = m.syncUpdateDiff.hero.update[hero]
            hv.basic.id = hero
            hv.basic.potentialLvl = new
            self._apply_res_diff(m, touched)

        flags = ("HERO",) + (("RESOURCE",) if touched else ())
        return self._sc_flagged(30045, fill, flags)

    def _hero_level(self, hero_id):
        """角色当前等级。三级来源，先本服落盘、再登录 10005 真值。

        1. `hero_truth.current_level`——`hero_state.level`（30029/30025/30031
           统一写点）∪ 旧 `hero_levels.json`，取较大者（等级只升不降）；
        2. `hero_full(heroId).basic.level` —— 本次登录实际下发的 10005 帧；
        3. 都拿不到 → 0（视为未知，调用方跳过等级前置校验，不误拒）。
        """
        try:
            import hero_truth as HT
            lv = HT.current_level(self.store, hero_id, 0)
            if lv > 0:
                return lv
        except Exception:
            pass
        try:
            if self.hero_full is not None:
                node = self.hero_full(int(hero_id))
                if isinstance(node, dict) and node:
                    return int((node.get("basic") or {}).get("level") or 0)
        except Exception:
            pass
        return 0

    # --- 探索战斗：开局 / 结算 / 选卡 ---
    def _battle_start(self, payload):
        """30321 CS_EXPLORATION_BATTLE_Start -> 30322：必须回 `seed`。

        官服真值（analysis/official_20261114/30322_down_*.json，两次采样都是 8B）：
            {seed: <uint32>, times: 1}
        `seed` 是战斗随机种子，客户端 `AddWaitData(msg.seed)` 直接取用，
        空包拿到 nil —— 与 33102 `SC_BATTLE_StartBattleWithForm` 同一个坑
        （见 feature_battle.py:307 的注释）。旧实现只落盘、返回 None，
        于是 30322 走 `_reply` 回 0B 空壳，形状比对里表现为「本地 0 条路径」。

        `times` 官服两次采样都是 1，按「本局已重试次数」理解，这里沿用 1。
        """
        req = self._req(30321, payload)
        if req is None:
            return None
        pos = int(getattr(req, "position", 0) or 0)
        d = self.load("battle_sessions")
        d["start"] = {"position": pos,
                      "n": d.get("start", {}).get("n", 0) + 1}
        self.save("battle_sessions", d)
        import time
        seed = int(time.time() * 1000) & 0x7FFFFFFF
        d["start"]["seed"] = seed
        self.save("battle_sessions", d)
        fill = {"ret": 0, "seed": seed, "times": 1}
        e = self._sc(30322, lambda m: json_format.ParseDict(
            fill, m, ignore_unknown_fields=True))
        self._log("战斗开始 pos=%d seed=%d" % (pos, seed))
        return e

    def _battle_settle(self, payload):
        """30323 CS_EXPLORATION_BATTLE_Settle -> 30324：**真正回结算**（重登保持）。

        官服 2026-11-12 18:28 抓包真值（`SC_EXPLORATION_BATTLE_Settle`）：
          syncUpdateDiff{flag{7}, exploration{epOp, epGrid{monster{pos:{...}}}}}
          + showRewards{data:[{id,num,stacking}]}

        ★ 为什么必须带 `epGrid.monster[pos]` 且 `alg` 非空：
        客户端 `ExplorationController:UpdateNextRoomInfo` 收到 epGrid 就
        `roomData:InitBattleData(v)`，其中 `alg` 被灌进 `rewardChipList`；
        战斗胜利后 `__SelectChipComplete` 前会检查
        `if #chipList == 0 then error("rewardChipList.count == 0")` ——
        旧版回空壳 → chipList 为 0 → **选芯片界面永远打不开，打完卡住**。
        `roleGroup` 同样不可省：`InitBattleData -> __InitMonsterOrNeutralData`
        直接 `pairs(monsterGroup.roleGroup)`，nil 会抛 Lua 错。
        因此网格用官服模板（含完整 roleGroup），只替换 coordination/alg。

        进度写入（通关位 + 首通奖励）在 `nc_handlers.Dispatcher._live_after`
        里做，与「补推资源增量」放在一起，避免两处都写导致重复发奖。
        """
        req = self._req(30323, payload)
        if req is None:
            return None
        win = bool(getattr(req, "win", False))
        d = self.load("battle_sessions")
        n = d.get("settle", {}).get("n", 0) + 1
        pos = int(getattr(req, "position", 0) or 0)
        expl = self._expl_session()
        if not pos:
            pos = int(getattr(expl, "cur_pos", 0) or 0)
        offers = self._battle_chip_offers(pos, n, 3)
        d["settle"] = {"n": n, "win": win, "position": pos, "alg": offers}
        self.save("battle_sessions", d)

        mon = self._monster_template()
        if mon is None:
            self._log("战斗结算 #%d win=%s（无怪物模板，回落默认链路）" % (n, win))
            return None
        mon["coordination"] = pos
        if offers:
            mon["alg"] = list(offers)

        fill = {
            "ret": 0,
            "syncUpdateDiff": {
                "flag": {"7": True},          # EXPLORATION
                "exploration": {
                    "epOp": self._ep_op(
                        expl, pos,
                        "ExplorationCurGridStateBattleALGWaiting" if win
                        else "ExplorationCurGridState_Over"),
                    "epGrid": {"monster": {str(pos): mon}},
                    # 官服 30324 同帧还带 epBackpack（局内金币/道具/芯片上限，
                    # 见 30324_down_0.json）。旧实现只发 epOp+epGrid，客户端
                    # 局内背包条拿不到整包状态。本地用基线静态值（没有局内
                    # 掉落经济模型，属本地替代，不声称还原官方数值）。
                    "epBackpack": exploration_base().get("epBackpack") or {},
                },
            },
        }
        if win:
            # 官服同一场的 showRewards 与 epGrid.monster.rewards 同值
            rw = mon.get("rewards") or {"data": [{"id": 1, "num": 5, "stacking": 1}]}
            fill["showRewards"] = rw
            # 局内掉落**真的入背包**并记进本局账单：
            # 30310 结算界面的 rewards.rewards 就是这份累计（显示的东西必须
            # 真的是玩家到手的，不能只画不实）。id 走 valid_pairs 过滤，
            # 客户端 AddItemFunc 遇到未知 id 会 error 整页空白。
            pairs = explr.valid_pairs(
                [(it.get("id"), it.get("num")) for it in (rw.get("data") or [])])
            if pairs:
                self._grant_exploration_drop(expl, pairs, pos, payload)
        raw, _ = Response.build(
            30324,
            fill=lambda m: json_format.ParseDict(
                fill, m, ignore_unknown_fields=True),
            flags=("EXPLORATION",))
        if raw is None:
            self._log("战斗结算 #%d 构造失败，回落默认链路" % n)
            return None
        e = self.emit(30324, raw, "exploration")
        self._log("战斗结算 #%d win=%s pos=%s 选卡=%s 回 %dB"
                  % (n, win, pos, offers, len(raw)))
        return [e] if e else None

    def _exploration_drop_key(self, expl, pos, payload):
        """30323 普通掉落的 request 级幂等键。

        维度 = 关卡 + 本局 run_id + 格子 position。30323 上行不带 battleId，
        所以「哪一局」只能由 30301 Start 自增出来的 `ExplorationState.run_id`
        代表（同一局内同一格重复结算 = 重放 → 只发一次；换局/换格 = 不同 key）。
        拿不到 run_id（升级前就已在局中的老会话）时退化为请求字节指纹：
        只能防**字节级重放**，非 battle 级幂等。
        """
        stage = 0
        if self.live is not None:
            try:
                stage = int(self.live.current_stage() or 0)
            except Exception:
                stage = 0
        run_id = int(getattr(expl, "run_id", 0) or 0)
        if run_id > 0:
            return "30323:%d:%d:%d" % (stage, run_id, pos)
        rk = settlement_service.request_key(payload) or "req:unknown"
        return "30323:%d:%s:%d" % (stage, rk[4:], pos)

    def _grant_exploration_drop(self, expl, pairs, pos, payload):
        """30323 普通掉落真正入包（带幂等），并把本局账单记进 run_loot。

        重放同一份上行时 `Backpack.grant` 返回 `([], None)`：**不发货、不累加
        run_loot**，但 30324 的 showRewards 仍照常回同一份（客户端 UI 只认
        这一帧）。余额一致性由 `nc_dispatch._live_after` 的 30012 绝对余额补推
        兜底 —— 客户端不会因为少这一帧而停在旧数字上。
        """
        if self.live is None:
            self._log("战斗掉落入账跳过（无 live 上下文）：%s" % (pairs,))
            return
        key = self._exploration_drop_key(expl, pos, payload)
        try:
            touched, _diff = self.backpack.grant(
                pairs, dedupe_key=key, dedupe_bucket="exploration_drop")
        except Exception as e:
            print("[!] 探索战斗掉落入账失败 %s: %s" % (pairs, e))
            return
        if not touched:
            self._log("战斗掉落幂等命中 %s：%s 不重复入包" % (key, pairs))
            return
        expl.add_loot(pairs)
        expl.dump()

    def _battle_alg_select(self, payload):
        """30329 CS_EXPLORATION_BATTLE_ALGSelect -> 30330：选定芯片后推进格子。

        官服真值：`syncUpdateDiff{flag{7(,18)}, exploration{epOp(state=Over),
        epBackpack}}`。本地把 idx 映射回 30324 给出的 alg 列表（chipId<<4|level），
        写进 epBackpack.algData —— 这就是「探索>资源」里局内芯片的入账口径。
        """
        req = self._req(30329, payload)
        if req is None:
            return None
        idx = int(getattr(req, "idx", 0) or 0)
        pos = int(getattr(req, "position", 0) or 0)
        d = self.load("battle_sessions")
        d.setdefault("alg", []).append(idx)
        settle = d.get("settle") or {}
        offers = settle.get("alg") or []
        picked = int(offers[idx]) if 0 <= idx < len(offers) else 0
        settle["picked"] = picked
        d["settle"] = settle
        self.save("battle_sessions", d)

        expl = self._expl_session()
        if not pos:
            pos = int(settle.get("position") or getattr(expl, "cur_pos", 0) or 0)
        bp = dict(exploration_base().get("epBackpack") or {})
        alg_diff = None
        if picked:
            algd = dict(bp.get("algData") or {})
            algs = dict(algd.get("alg") or {})
            cid = str(picked >> 4)
            algs[cid] = int(algs.get(cid, 0)) + 1
            algd["alg"] = algs
            bp["algData"] = algd
            # 官服 30330 = SC_BATTLE_NtfAlgDiff：
            #   diff[moduleId=2].update[algId] = 1
            # 两个官服样本都是 moduleId=2（探索战斗模块），algId 量级与 chipId 一致
            # （15212 / 10225），因此用 picked>>4 的 chipId，不再叠 level 低 4 位。
            # 少了这段，客户端不知道"这张卡已被选走"，同一张卡可反复选。
            alg_diff = {"diff": {"2": {"update": {cid: 1}}}}
        fill = {
            "ret": 0,
            "syncUpdateDiff": {
                "flag": {"7": True},
                "exploration": {
                    "epOp": self._ep_op(expl, pos,
                                        "ExplorationCurGridState_Over"),
                    # 官服 30330 必带 epCommon（data{2:5} / monster{lv,exp}）；
                    # 本地的值直接取录制基线（data/exploration_base.json），
                    # 不自行编造成长数值。
                    "epCommon": dict(exploration_base().get("epCommon") or {}),
                    "epBackpack": bp,
                },
            },
        }
        if alg_diff:
            fill["syncUpdateDiff"]["flag"]["18"] = True
            fill["syncUpdateDiff"]["alg"] = alg_diff
        raw, _ = Response.build(
            30330,
            fill=lambda m: json_format.ParseDict(
                fill, m, ignore_unknown_fields=True),
            flags=("EXPLORATION", "ALG") if alg_diff else ("EXPLORATION",))
        if raw is None:
            return None
        e = self.emit(30330, raw, "exploration")
        self._log("选卡 idx=%s -> chip=%s（pos=%s）回 %dB"
                  % (idx, (picked >> 4) if picked else "-", pos, len(raw)))
        return [e] if e else None

    # ------------------------------------------------------------ 探索楼层 / 结算闭环
    #
    # 这四条是「主线能不能打通」的关键。契约全部来自反编译客户端，不是猜的：
    #   `Game.Exploration.ExplorationNetworkCtrl.lua`
    #     SC_EXPLORATION_NextFloor   → 只 HandleDiff，真正的换层在
    #                                  SC_EXPLORATION_SyncUpdateDiff 里回调
    #     SC_EXPLORATION_Settle      → HandleDiff + rewards/overflow 处理
    #     SC_EXPLORATION_SettleFloor → HandleDiff + AddWaitData
    #     SC_EXPLORATION_RewardsShow → 仅失败时补拉，读 msg.rewards / msg.backStm
    #   `Game.Exploration.Ctrl.ExplorationResultCtrl.lua`
    #     _RewardSplit → firstClearRewards / rewards.rewards / normalRewards /
    #                    challengeQuestIds 各自进哪个展示区
    #     AddItemFunc  → **未知 item id 直接 error("can't get itemCfg with id")**
    #   所以所有下发奖励都过 `explr.valid_pairs()` 过滤。

    def _popped_fill(self, sc_cmd, fill):
        """构造一条探索 SC 并下发（fill 为 dict）。返回 emit 结果列表或 None。"""
        raw, _ = Response.build(
            sc_cmd,
            fill=lambda m: json_format.ParseDict(
                fill, m, ignore_unknown_fields=True))
        if raw is None:
            return None
        e = self.emit(sc_cmd, raw, "exploration")
        return [e] if e else None

    def _exploration_next_floor(self, payload):
        """30307 CS_EXPLORATION_NextFloor{id} -> 30308：切到下一层。

        ★ 为什么应答必须带完整 `epMap`：
          客户端 `SC_EXPLORATION_NextFloor` 自己只做 HandleDiff；换层动作发生在
          `SC_EXPLORATION_SyncUpdateDiff` 里 —— 当 `lastSendDataList` 顶部是
          NextFloor 时会调 `ExplorationManager:OnEnterNextSectionExploration(msg)`
          → `EnterSectionExploration` → `epMapData:InitMapData(msg.epMap, msg.epNext, op)`。
          只回 ret=0 的话 InitMapData 拿不到地图，换层直接卡在旧层。

        楼层 id 取**真配置**：`sector_stage[dungeonId].exploration_list`
        （基线 floorId=280101 / floor=2 与之逐字吻合）。格子布局沿用上一层
        （官方地图是服务端随机生成，我们没有真值，不假装还原）。
        """
        req = self._req(30307, payload)
        target = int(getattr(req, "id", 0) or 0) if req is not None else 0
        expl = self._expl_session()
        nf = expl.next_floor(target)
        if nf is None:
            self._log("下一层：无可推进楼层 dungeon=%s idx=%s floors=%s（回 ret=0）"
                      % (expl.dungeon_id(), expl.floor_idx, expl.floors()))
            return self._sc(30308, None)
        expl.dump()
        fill = {
            "ret": 0,
            "syncUpdateDiff": {
                "flag": {"7": True},          # EXPLORATION
                "exploration": {
                    "epMap": nf["ep_map"],
                    "epOp": nf["ep_op"],
                    "epNext": nf["ep_next"],
                },
            },
        }
        out = self._popped_fill(30308, fill)
        self._log("下一层：floorId=%s floorIdx=%s（共 %d 层）"
                  % (nf["floor_id"], expl.floor_idx, len(expl.floors())))
        return out

    def _exploration_settle(self, payload):
        """30309 CS_EXPLORATION_Settle -> 30310：本局结算。

        三个数据来源，全部可追溯：
          · `rewards.rewards`      = 本局**真发到背包**的掉落累计
                                     （30324 战斗奖励在 `_battle_settle` 里入账并记账）
          · `firstClearRewards`    = 30323 那次 `mark_cleared` 记下的首通奖励**回显**
                                     （奖已发过，这里绝不能再发一次，否则重复发奖）
          · `backStm`              = 0（胜利结算不返还密钥；失败路径由 30319 单独处理）

        不下发 `syncUpdateDiff`：这一帧没有需要刷新的状态，而「置了 flag 但子消息
        为空」会被客户端 `HandleDiff` 判 `can't apply diff` 整包丢弃（PITFALLS H.3），
        宁可什么都不带。
        """
        req = self._req(30309, payload)
        pos = int(getattr(req, "position", 0) or 0) if req is not None else 0
        expl = self._expl_session()
        pairs = explr.valid_pairs(list((expl.run_loot or {}).items()))
        first = explr.valid_pairs(expl.clear_show)
        # 只发 `rewards.rewards`（真到手的东西）。`exp/cstExp/exByte/eplGold`
        # 客户端结算界面**一个都不读**（_RewardSplit 只认 rewards.rewards /
        # firstClearRewards / normalRewards / challengeQuestIds），
        # 没有消费点的字段就不下发 —— 免得将来有人看到 50 金币以为是我们编的。
        rewards = {"rewards": {str(i): int(n) for i, n in pairs}}
        fill = {
            "ret": 0,
            "backStm": 0,                     # 胜利结算不返还密钥
        }
        if pairs:
            fill["rewards"] = rewards
        if first:
            fill["firstClearRewards"] = {str(i): int(n) for i, n in first}
        # 30319 只在失败时被调用，必须能原样再给一遍 → 存快照
        expl.remember_settle({"rewards": rewards, "backStm": 0})
        # 本局结束：清掉落、清首通回显、关闭会话（下次 Start 重新记）
        expl.run_loot = {}
        expl.clear_show = []
        expl.started = False
        expl.dump()
        out = self._popped_fill(30310, fill)
        self._log("探索结算 pos=%s 掉落=%s 首通回显=%s 回 %dB"
                  % (pos, pairs or "无", first or "无",
                     len(out[0][1]) if out else 0))
        return out

    def _exploration_settle_floor(self, payload):
        """30317 CS_EXPLORATION_SettleFloor{position} -> 30318：楼层次结算。

        ⚠️ 诚实边界：本版客户端**没有调用方** ——
        `ExplorationManager:SendFloorSettle` 已定义但无任何 Lua 调用点
        （全量 grep 只有定义处）。仍然实现，是为了 protobuf 覆盖完整 +
        将来换客户端版本时不至于回空包。
        `rewardsRecord` 语义 = 本层累计收获，用本局掉落兜底。
        """
        expl = self._expl_session()
        pairs = explr.valid_pairs(list((expl.run_loot or {}).items()))
        fill = {"ret": 0,
                "rewardsRecord": {str(i): int(n) for i, n in pairs}}
        out = self._popped_fill(30318, fill)
        self._log("楼层次结算：rewardsRecord=%s（本版客户端无调用方）" % (pairs or "无"))
        return out

    def _exploration_rewards_show(self, payload):
        """30319 CS_EXPLORATION_RewardsShow -> 30320：失败后补拉结算内容。

        客户端 `ExplorationResultCtrl:_ReqFailRewardShowAndShow` 只在 isWin=false
        时调用，读 `msgData.rewards` 与 `msgData.backStm` 重开失败结算页。
        所以原样回放上一次 30309 存下的快照即可。
        """
        expl = self._expl_session()
        snap = expl.settle_snap or {}
        rw = snap.get("rewards") or {}
        fill = {"ret": 0}
        if rw.get("rewards"):
            fill["rewards"] = rw
        # ⚠️ SC_EXPLORATION_RewardsShow 的 proto 只有 {ret, syncUpdateDiff, rewards}，
        # **没有 backStm**（客户端 Lua 却读 msgData.backStm —— 客户端比本版 proto 新，
        # 读到 nil 会走 FailExploration 的默认分支，不崩）。所以这里不能塞 backStm，
        # 塞了 json_format 会因未知字段被 ignore，看着"写了"其实没发。
        out = self._popped_fill(30320, fill)
        self._log("奖励展示回放：rewards=%d 项" % len(rw.get("rewards") or {}))
        return out

    # ------------------------------------------------------------ 探索辅助
    def _expl_session(self):
        """当前账号的探索会话（与 Dispatcher 同一文件，读盘即最新）。

        2026-11-24 串档收口：旧实现在账号级会话读盘失败时 `except` 回退到
        `ExplorationState()` 无参构造 —— 那会用模块级全局 `server/expl_session.json`，
        导致 A 账号会话损坏/缺失时读到 B 账号的探索进度（真串档）。改为降级也
        用本账号 `self._dir` 下的路径建空白会话：最多丢一次局内进度，绝不跨号。
        """
        path = os.path.join(self._dir, "expl_session.json")
        try:
            return explr.ExplorationState.load(session_path=path)
        except Exception as e:
            self._log("探索会话读盘失败，降级为本账号空白会话（不落全局）: %s" % e)
            return explr.ExplorationState(session_path=path)

    @staticmethod
    def _ep_op(expl, pos, state):
        return {
            "curPostion": int(pos),
            "state": state,
            "path": list(getattr(expl, "path", [0]) or [0]),
            "epFloorWalked": dict(getattr(expl, "walked", {"0": True}) or {}),
        }

    @staticmethod
    def _monster_template():
        """官服 epGrid.monster 模板（含完整 roleGroup），取不到返回 None。

        实现已收敛到 `feature_restore.monster_template()`（单一信息源）：
        30305 点格子与 30324 结算都必须用它，两处各自实现迟早会分叉。
        """
        return monster_template()

    @staticmethod
    def _battle_chip_offers(pos, n_settle, count=3):
        """按位置/次数确定性抽 `count` 个可选芯片，编成客户端 serverId
        （`chipId << 4 | level`，见 `ExplorationManager.ChipServerIdConvert`）。"""
        try:
            from feature_store import _tables
            chips = _tables().get("chip") or {}
        except Exception:
            return []
        ids = sorted(int(k) for k in chips.keys() if str(k).isdigit())
        if not ids:
            return []
        h = (int(pos) * 131 + int(n_settle) * 17 + 7) & 0x7FFFFFFF
        out, used = [], set()
        while len(out) < count and len(used) < len(ids):
            h = (h * 1103515245 + 12345) & 0x7FFFFFFF
            cid = ids[h % len(ids)]
            if cid in used:
                continue
            used.add(cid)
            out.append((cid << 4) | 1)
        return out

    def _event_select(self, payload):
        req = self._req(30401, payload)
        if req is None:
            return None
        d = self.load("event_selects")
        d[str(int(getattr(req, "position", 0) or 0))] = int(getattr(req, "idx", 0) or 0)
        self.save("event_selects", d)
        self._log("探索事件选择（记录，不改应答）")
        return None

    # ------------------------------------------------------------ 供注入使用
    def hero_levels(self):
        return self.load("hero_levels")

    def formations(self):
        return self.load("formations")

    def command_skills(self):
        return self.load("command_skills")

    def hero_vows(self):
        return self.load("hero_vows")

    def summary(self):
        if not self.stats:
            return "无写类请求"
        return ", ".join("cmd %d x%d" % (c, n) for c, n in sorted(self.stats.items()))


    # ------------------------------------------------------------ P1 邮件领取 / 已读 / 删除
    def _mail_receive(self, payload):
        """30606 CS_MAIL_ReceiveAttachment{uid} -> 30607。

        离线单机：附件形状来自录制基线 30620 分片（ShardReader 只读解析），
        授予背包后**幂等**记录已领 uid（重发不重复给），并补推 30012。
        30607 不再回空壳（可交互）：补 status=Received + att.received + 奖励弹窗
        （rewards）+ 背包绝对数量（resource.backpack.updates），与官服 128B 同形。
        """
        req = self._req(30606, payload)
        if req is None:
            return None
        uid = int(req.uid)
        att = self.shard.mail_attachments(uid)
        entry = self.shard.mail_entry(uid) or {}
        out = []
        granted = {}
        if att:
            touched, diff = self.backpack.grant(
                att, dedupe_key=str(uid), dedupe_bucket="mail_claimed")
            if diff:
                out.append(self.emit(30012, diff, "mail"))
            # ★ 只有**本次真的入包**才把 att 传给回包。
            # 旧写法无条件传 att：重复点击时 `grant` 已幂等跳过（不给奖励），
            # 但 30607 仍带全量 rewards → 客户端照样弹「获得 1002×2026」，
            # 玩家以为又领到了。回包必须与真实副作用一致。
            if touched:
                granted = att
        ack = self._build_mail_ack(30607, uid, entry, granted)
        if ack is not None:
            out.append(self.emit(30607, ack, "mail"))
        self._log("邮件领取 uid=%s 本次授予%s（附件总计%s）" % (uid, granted, att))
        return out or None

    def _build_mail_ack(self, sc, uid, entry, att):
        """构造邮件类 SC（30607 单封领取 / 30611 一键领取）的富回包字节。

        `entry` 是 30620 收件箱条目（uid/info/att/status），与 mail.update 子消息同构；
        `att` 是附件 map {itemId: num}（已授予背包）。返回 bytes 或 None。
        """
        from google.protobuf import json_format
        upd = dict(entry)
        upd.pop("status", None)
        upd["status"] = "Status_Received"
        att_data = (entry.get("att") or {}).get("data") or {}
        # replay 假发货防护（2026-11-22 30605 真帧推进）：att.received 是
        # **本次授予事件**的证据，绝不能从录制基线继承（基线里可能残留上一次
        # 录制的 received，重复领取时照样弹窗）。先无条件清掉，再只在真发货
        # （att 非空 = grant 确实 touched）时按本条目 att.data 重写。
        # 客户端 New_MailController 据 received 生成 realRewardDic 弹奖励窗，
        # 背包/账本零变化时弹窗就是假发货。
        att_upd = dict(upd.get("att") or {})
        att_upd.pop("received", None)
        if att and att_data:
            att_upd["received"] = [int(k) for k in att_data.keys()]
        if (entry.get("att") or {}) or att_upd:
            upd["att"] = att_upd
        fill_d = {
            "syncUpdateDiff": {
                # flag 必须与实际填的子消息成对（2026-11-19 修）：att 为空时
                # （无附件 / 重复领取）仍硬置 16=RESOURCE，客户端按 flag 找不到
                # resource 段就会走 "can't apply diff" 分支；实测 30607 出现
                # 24B 包 + flag{16,10} + 无 resource。这里改成按 att 条件置位。
                "flag": ({"16": True} if att else {}),
                "mail": {"update": {str(uid): upd}},
            },
            "rewards": {str(k): v for k, v in (att or {}).items()},
        }
        fill_d["syncUpdateDiff"]["flag"]["10"] = True     # 10 = MAIL
        # resource.backpack.updates：绝对数量（从 live 取，客户端整值覆盖）
        if self.live is not None and att:
            upd_bp = {}
            for iid, num in att.items():
                rec = (self.live.res.get("backpack") or {}).get(str(iid)) or {}
                upd_bp[str(iid)] = {
                    "id": int(iid),
                    "count": int(rec.get("count", num)),
                    "sheet": int(rec.get("sheet", 3)),
                }
            fill_d["syncUpdateDiff"]["resource"] = {"backpack": {"updates": upd_bp}}
        # flag 必须与实际填的子消息成对：重复领取时 rewards 为空、resource 也不填，
        # 硬置 RESOURCE 会被 Response.build 跳过并打告警（噪音，易被误读为故障）。
        flags = ("MAIL",) + (("RESOURCE",) if att else ())
        try:
            raw, _ = Response.build(
                sc,
                fill=lambda m: json_format.ParseDict(
                    fill_d, m, ignore_unknown_fields=True),
                flags=flags)
            return raw
        except Exception as e:
            print("[!] _build_mail_ack 失败 sc=%s uid=%s: %s" % (sc, uid, e))
            return None

    def _mail_read(self, payload):
        """30604 CS_MAIL_Read{uid} -> 30605：标记已读（内容可见）。

        回 syncUpdateDiff{flag{MAIL}, mail{update{uid:{status:Read, info, att}}}，
        客户端据此把该邮件从"未读"翻成"已读"；落盘 read 集合供重登保持。
        """
        req = self._req(30604, payload)
        if req is None:
            return None
        uid = int(req.uid)
        entry = self.shard.mail_entry(uid) or {}
        from google.protobuf import json_format
        upd = dict(entry)
        upd.pop("status", None)
        upd["status"] = "Status_Read"
        fill_d = {
            "syncUpdateDiff": {
                "flag": {"10": True},
                "mail": {"update": {str(uid): upd}},
            }
        }
        try:
            raw, _ = Response.build(
                30605,
                fill=lambda m: json_format.ParseDict(
                    fill_d, m, ignore_unknown_fields=True),
                flags=("MAIL",))
        except Exception as e:
            print("[!] 邮件已读构造失败 uid=%s: %s" % (uid, e))
            return None
        out = []
        if raw is not None:
            out.append(self.emit(30605, raw, "mail"))
            self._mark_mail("read", uid)
        return out or None

    def _mail_delete(self, payload):
        """30608 CS_MAIL_Delete{uid} -> 30609：删除（内容可见）。

        回 syncUpdateDiff{flag{MAIL}, mail{delete{uid:true}}}，客户端据此从列表剔除；
        落盘 deleted 集合并在 30620 收件箱下发时剔除（重登保持）。
        """
        req = self._req(30608, payload)
        if req is None:
            return None
        uid = int(req.uid)
        from google.protobuf import json_format
        fill_d = {
            "syncUpdateDiff": {
                "flag": {"10": True},
                "mail": {"delete": {str(uid): True}},
            }
        }
        try:
            raw, _ = Response.build(
                30609,
                fill=lambda m: json_format.ParseDict(
                    fill_d, m, ignore_unknown_fields=True),
                flags=("MAIL",))
        except Exception as e:
            print("[!] 邮件删除构造失败 uid=%s: %s" % (uid, e))
            return None
        out = []
        if raw is not None:
            out.append(self.emit(30609, raw, "mail"))
            self._mark_mail("deleted", uid)
        return out or None

    def _mark_mail(self, bucket, uid):
        """把 uid 记进 write/mail.json 的 read / deleted 集合（幂等）。"""
        m = self.store.load("mail")
        m.setdefault(bucket, [])
        if uid not in m[bucket]:
            m[bucket].append(uid)
        self.store.save("mail", m)

    def _mail_fetch(self, payload):
        """30602 CS_MAIL_Fetch{} -> 30603：拉取邮件。

        客户端 `SC_MAIL_Fetch` 成功后只做两件事：`MailController:RecvMailFetch()`
        与 `HandleDiff`，即**自己再去拉 30620 收件箱**。所以 30603 只需 ret=0，
        不需要塞任何数据（塞了也没人读）。
        """
        ack, _ = Response.build(30603)
        if ack is None:
            return None
        self._log("邮件拉取（客户端随后自行请求 30620 收件箱）")
        return [self.emit(30603, ack, "mail")]

    def _mail_onekey_delete(self, payload):
        """30615 CS_MAIL_OneKeyDelete{} -> 30616：一键删除。

        官方语义是「清掉已读/已领的空邮件」，这里取 `read ∪ mail_claimed`
        作为目标集合（未读且未领的邮件保留，避免玩家一键把没看过的附件删掉）。
        回 `mail.delete{uid:true}` 全量，客户端据此从列表剔除。
        """
        from google.protobuf import json_format
        mail = self.load("mail")
        read = {int(x) for x in (mail.get("read") or [])}
        deleted = {int(x) for x in (mail.get("deleted") or [])}
        claimed = {int(x) for x in (self.load("mail_claimed") or {}).keys()}
        targets = sorted((read | claimed) - deleted)

        fill_d = {"syncUpdateDiff": {"flag": {"10": True},
                                     "mail": {"delete": {}}}}
        for uid in targets:
            fill_d["syncUpdateDiff"]["mail"]["delete"][str(uid)] = True
        if targets:
            raw, _ = Response.build(
                30616,
                fill=lambda m: json_format.ParseDict(
                    fill_d, m, ignore_unknown_fields=True),
                flags=("MAIL",))
        else:
            # 无目标也要回合法应答：客户端 StartWait 等的是 30616 本身
            raw, _ = Response.build(30616)
        if raw is None:
            return None
        mail["deleted"] = sorted(deleted | set(targets))
        self.save("mail", mail)
        self._log("邮件一键删除：%d 封（已读或已领）" % len(targets))
        return [self.emit(30616, raw, "mail")]

    def _mail_favorite(self, payload):
        """30617 CS_MAIL_Favorite{mailUid, favorite} -> 30618。

        收藏是纯客户端可见状态，回 `mail.update{uid:{favorite, info.favorite}}`
        （两处都写：有的界面读 MailDetail.favorite，有的读 info.favorite），
        并落盘 `mail.favorite{uid:bool}` 供 30620 下发时回填。
        """
        req = self._req(30617, payload)
        if req is None:
            return None
        uid = int(getattr(req, "mailUid", 0) or 0)
        fav = bool(getattr(req, "favorite", False))
        if uid <= 0:
            return None
        from google.protobuf import json_format
        upd = dict(self.shard.mail_entry(uid) or {})
        upd["favorite"] = fav
        info = dict(upd.get("info") or {})
        info["favorite"] = fav
        upd["info"] = info
        fill_d = {"syncUpdateDiff": {"flag": {"10": True},
                                     "mail": {"update": {str(uid): upd}}}}
        raw, _ = Response.build(
            30618,
            fill=lambda m: json_format.ParseDict(
                fill_d, m, ignore_unknown_fields=True),
            flags=("MAIL",))
        if raw is None:
            return None
        mail = self.load("mail")
        favm = mail.get("favorite")
        if not isinstance(favm, dict):
            favm = {}
        favm[str(uid)] = fav
        mail["favorite"] = favm
        self.save("mail", mail)
        self._log("邮件收藏 uid=%s favorite=%s" % (uid, fav))
        return [self.emit(30618, raw, "mail")]

    def _mail_oneclick(self, payload):
        """30610 CS_MAIL_OneClickPickUp{} -> 30611。

        一键领取：把 30620 分片里**所有**有附件的邮件一次性领取（逐 uid 幂等）。

        ⚠️ 旧实现只回 `Response.build(30611)` —— ret=0 是 proto3 默认值，
        序列化后是 **0 字节**：客户端 `SC_MAIL_OneClickPickUp` 里
        `syncUpdateDiff.mail.update == nil` ⇒ 不 `AddWaitData`、界面不动，
        玩家看到的就是「点了一键领取，邮件还在、奖励看不到」。

        现在按 30607 的同款形状回：`mail.update[uid]`（status=Received +
        att.received）+ 合计 `rewards` + `resource.backpack.updates` 绝对数量，
        且必须登记 `DIFF_KEEP_CMDS`（否则被通用清 diff 抹回空包）。
        """
        out = []
        fr = self.shard.frame(30620)
        claimed = set(self.store.load("mail_claimed").keys())
        updates = {}
        rewards = {}
        touched_all = []
        if fr:
            from google.protobuf import json_format
            import nc_registry as R
            try:
                m = R.REG.msg_class_by_cmd(30620)()
                json_format.ParseDict(fr, m, ignore_unknown_fields=True)
                for uid, d in m.data.items():
                    if str(uid) in claimed:
                        continue
                    att = ({int(k): int(v)
                            for k, v in (d.att.data.items() if d.att and d.att.data else {})})
                    if not att:
                        continue
                    touched, _diff = self.backpack.grant(
                        att, dedupe_key=str(uid), dedupe_bucket="mail_claimed")
                    if not touched:
                        continue              # 幂等桶已记过 → 本次不重复发
                    touched_all.append(touched)
                    for iid, num in att.items():
                        rewards[iid] = rewards.get(iid, 0) + num
                    entry = dict(self.shard.mail_entry(int(uid)) or {})
                    entry.pop("status", None)
                    entry["status"] = "Status_Received"
                    entry.setdefault("att", {})["received"] = [int(k) for k in att]
                    updates[str(uid)] = entry
            except Exception as e:
                print("[!] 邮件一键领取解析失败: %s" % e)
                return None

        # 背包增量合并成一条 30012（官方一次领取只推一帧资源）
        if touched_all:
            merged = sorted({int(i) for t in touched_all for i in t})
            diff = self.live.res_diff_payload(item_ids=merged) if self.live else None
            if diff:
                out.append(self.emit(30012, diff, "mail"))

        raw = self._build_oneclick_ack(30611, updates, rewards)
        if raw is not None:
            out.append(self.emit(30611, raw, "mail"))
        self._log("邮件一键领取：%d 封 / %d 项材料（已领过的自动跳过）"
                  % (len(updates), len(rewards)))
        return out or None

    def _build_oneclick_ack(self, sc, updates, rewards):
        """构造 30611 的富回包字节（mail.update + rewards + resource）。"""
        from google.protobuf import json_format
        fill_d = {
            "syncUpdateDiff": {
                "flag": {"16": True, "10": True},
                "mail": {"update": updates or {}},
            },
        }
        if rewards:
            fill_d["rewards"] = {str(k): v for k, v in rewards.items()}
            upd_bp = {}
            for iid in rewards:
                rec = (self.live.res.get("backpack") or {}).get(str(iid)) or {}
                upd_bp[str(iid)] = {"id": int(iid),
                                    "count": int(rec.get("count", 0)),
                                    "sheet": int(rec.get("sheet", 3))}
            fill_d["syncUpdateDiff"]["resource"] = {"backpack": {"updates": upd_bp}}
        if not updates and not rewards:
            # 没有可领的邮件：仍要回一个**非空**包（客户端靠 30611 结束等待）
            fill_d["syncUpdateDiff"] = {"flag": {"10": True},
                                        "mail": {"update": {}}}
        try:
            raw, _ = Response.build(
                sc,
                fill=lambda m: json_format.ParseDict(
                    fill_d, m, ignore_unknown_fields=True),
                flags=("RESOURCE", "MAIL") if rewards else ("MAIL",))
            return raw
        except Exception as e:
            print("[!] _build_oneclick_ack 失败 sc=%s: %s" % (sc, e))
            return None

    # ------------------------------------------------------------ P1 成就领取
    def _achievement_reward(self, payload):
        """30503 CS_ACHIEVEMENT_LevelReward{lv} -> 30504。

        P2（2026-11-15）三处升级：
          * 奖励数值改读官方 ``achievement_level`` 表（``rewardIds/rewardNums``），
            越界才回退 P1 的线性占位，不再无条件用 ``50 + lv*10``；
          * 已领等级同步写进账号级 ``account_progress.json``（状态总线自动记账），
            与原有 ``ach_claimed.json`` 幂等桶并存，详情回灌取并集；
          * 30504 补 ``flag[2] + achievement.levelRewradsPicked`` **全量**已领档位，
            让「领完变灰」当场生效；必须登记 ``DIFF_KEEP_CMDS``，否则会被
            通用清 diff 抹成 0B 空包。形状沿用 30506 已实跑的同款 diff。

        ⚠️ 曾先尝试 `ShardReader.achievement_reward(lv)` 从 30502 分片抽奖——
        实测该分片只有 `levelRewradsPicked` / `questFinishedRecords` / `lvBugCheck`，
        没有任何 repeated `{id,num}` 结构，**恒返回 {}**，等于每次都走默认分支。
        那段"形状驱动抽取"是死路径，已连同 `_extract_reward_map` 一起删除。
        """
        req = self._req(30503, payload)
        if req is None:
            return None
        lv = int(req.lv)
        reward, src = account_progress.level_reward(lv)
        touched, diff = self.backpack.grant(
            reward, dedupe_key=str(lv), dedupe_bucket="ach_claimed")
        out = []
        if diff:
            out.append(self.emit(30012, diff, "achievement"))
        # 成就等级从 1 起。空/畸形 payload 的 lv=0 仍按 P1 原样发奖 + 空壳
        # 应答，不写进度状态、不构造成就 diff（否则会回显一个不存在的档位）。
        picked = set()
        if lv > 0:
            account_progress.mark_level_picked(self.store, [lv])
            # truth-ownership-migration 第三刀：成就等级已领写点收敛到 progress。
            # 30503 单领与 30506 一键领（feature_quest_extra）都显式调唯一写入口；
            # 旧发奖幂等桶 ach_claimed 继续写、不清。失败只告警不影响发奖。
            try:
                import progress_achievement
                progress_achievement.record_level_picked(
                    getattr(self.store, "dir", None), [lv], source="achievement:30503")
            except Exception as e:
                print("[!] 成就已领 progress 写点失败（不影响发奖）: %s" % e)
            picked = account_progress.claimed_levels(self.store)

        def fill(m):
            d = m.syncUpdateDiff
            if picked:
                d.flag[2] = True                 # DIFF_ACHIEVEMENT
                for k in picked:
                    d.achievement.levelRewradsPicked[int(k)] = True
            if hasattr(m, "rewards"):
                for iid, num in reward.items():
                    m.rewards[int(iid)] = int(num)

        if lv > 0:
            try:
                ack, _ = Response.build(30504, fill=fill)
            except Exception as e:
                # 不比原链路更差：形状异常时退回 P1 的 ret=0 空壳
                print("[!] 30504 成就 diff 构造失败（回退空壳）: %s" % e)
                ack, _ = Response.build(30504)
        else:
            ack, _ = Response.build(30504)
        if ack is not None:
            out.append(self.emit(30504, ack, "achievement"))
        self._log("成就领取 lv=%d 奖励%s source=%s" % (lv, reward, src))
        return out or None

    # ------------------------------------------------------------ P1 商店限购（BUG-07 / P0-02）
    def _store_limit_rule(self, store_id, shelf_id):
        """解析限购规则；解析异常一律 fail-open（不限购），绝不误拒正常购买。"""
        try:
            from feature_store import StoreLimitResolver
            return StoreLimitResolver.resolve(store_id, shelf_id)
        except Exception as e:
            self._log("限购映射解析失败 store=%d shelf=%d：%s（按不限购放行）"
                      % (store_id, shelf_id, e))
            return None

    def _store_limit_violation(self, rule, bought, store_id, shelf_id, cnt):
        """rule 可绑定且「已购 + 本次 > times」时记审计并返回 True。"""
        if rule is None:
            return False
        if not rule.binding:
            # 403 / overlay / 映射缺失：只登记审计，不限购
            if rule.note:
                self._log("限购审计 store=%d shelf=%d：%s"
                          % (store_id, shelf_id, rule.note))
            return False
        key = "%d:%d" % (int(store_id), int(shelf_id))
        cur = int((bought.get(key) or {}).get("total", 0))
        if cur + int(cnt) > rule.times:
            self._log("限购拒绝 store=%d shelf=%d：已购%d + 本次%d > 上限%d（源 %s）"
                      % (store_id, shelf_id, cur, cnt, rule.times, rule.source))
            return True
        return False

    def _store_limit_ack(self, sc_cmd):
        """限购拒绝应答：只回 ret!=0 的 SC，无 data、无 diff、不落任何状态。"""
        def _fill(m):
            setattr(m, "ret", STORE_LIMIT_EXCEEDED)

        raw, _ = Response.build(sc_cmd, fill=_fill)  # flags=() → 无 diff flag
        if raw is None:
            return None
        e = self.emit(sc_cmd, raw, "store_limit")
        return [e] if e else None

    # ------------------------------------------------------------ P1 商店购买扣减
    def _store_plan(self, store_id, shelf_id, cnt):
        """记一次已购 + 算出该货架的收益，**不发包、不动背包**。

        30253 单买与 30260 批量购买共用这段。抽出来是为了让批量能做到
        「先把每一格都算完，再一次 grant」——逐格 grant 会产出多个互相覆盖的
        diff，且中间态可能已扣未发（与 PITFALLS BE「先算后扣」同一类风险）。

        ★ 限购校验必须在 `store_bought` 自增**之前**（BUG-07 / P0-02）：
        超额直接返回 None（调用方回 ret!=0，不记已购、不发货、不回 diff）。
        fail-open 规则（403/overlay/映射缺失）只记审计，绝不拒单。

        顺序不可换：先落 `store_bought`，`build_shelf()` 才能回显新的
        `purchases/historyPurchases`（它自己读 `_bought()`）。

        返回 `(shelf_dict, gains, quick_id, rec)`；限购超额返回 `None`。
        """
        bought = self.store.load("store_bought") or {}
        key = "%d:%d" % (int(store_id), int(shelf_id))
        # ---- 限购校验（自增前）----
        rule = self._store_limit_rule(store_id, shelf_id)
        if self._store_limit_violation(
                rule, bought, store_id, shelf_id, cnt):
            return None
        rec = bought.get(key, {"storeId": store_id, "shelfId": shelf_id,
                               "total": 0, "times": 0})
        rec["total"] = int(rec.get("total", 0)) + cnt
        rec["times"] = int(rec.get("times", 0)) + 1
        rec["last"] = int(__import__("time").time())
        bought[key] = rec
        self.store.save("store_bought", bought)

        # 货架（官服 overlay 真值；含 itemId/itemNum/payType）
        shelf = None
        try:
            from feature_store import build_shelf
            shelf = build_shelf(self._feature_ctx(), store_id, shelf_id)
        except Exception:
            shelf = None

        item_id, item_num = 0, 0
        if shelf:
            try:
                item_id = int(shelf.get("itemId") or 0)
                item_num = int(shelf.get("itemNum") or 0)
            except (TypeError, ValueError):
                item_id, item_num = 0, 0

        gains = {}
        if item_id > 0:
            gains[item_id] = max(1, item_num) * cnt

        quick_id = None
        try:
            from feature_store import quick_buy_item, QUICK_BUY_FLOOR
            quick_id = quick_buy_item(store_id, shelf_id)
            if quick_id:
                have = int(self.live.backpack_count(quick_id)) if self.live else 0
                want = max(0, int(QUICK_BUY_FLOOR) - have)
                if want > 0:
                    gains[quick_id] = gains.get(quick_id, 0) + want
        except Exception as e:
            self._log("快购真值查询失败 store=%d shelf=%d: %s"
                      % (store_id, shelf_id, e))
            quick_id = None

        if not shelf:
            shelf = {"shelfId": shelf_id, "purchases": rec["total"],
                     "historyPurchases": rec["total"], "order": shelf_id}
        return shelf, gains, quick_id, rec

    def _store_purchase(self, payload):
        """30253 CS_STORE_Purchase{storeId, shelfId, cnt} -> 30254 + 30012。

        离线单机"买不花钱"（货币由 post_push 补满），但**限购次数/库存必须落盘**，
        否则玩家看不到"已购"状态、无法做购买类任务。记录 (storeId,shelfId)->累计 cnt。

        ★ 2026-11-13 修复「买了兑换不了」：客户端 `ShopNetworkCtrl:SC_STORE_Purchase`
        第一行就是 `NetworkManager:HandleDiff(msg.syncUpdateDiff)`，官服抓包也是
        `30254 → 30012(资源 diff)` 成对。旧实现**只记已购次数、从不发货**，且对
        未收录商店 30254 的 `data` 为 nil，结果货架被标「已购/永久限购用尽」，
        背包里却什么都没有 → 真机现象：家具采购「珠白地瓷」买完无法兑换/使用。
        现按 overlay 货架的 itemId × itemNum × cnt 走 `backpack.grant` 真发货；
        本地快照缺 `shop_resource` 的资源快购（301/3 家具币等）改走
        `feature_store.QUICK_BUY_GOODS` 真值补到持有上限。
        ★ 发货的**绝对余额必须内嵌在 30254.syncUpdateDiff.resource**：
        `SC_STORE_Purchase` 第一行 HandleDiff，随后 AddWaitData 回调同步执行
        `_ConvertCoinAndBuy:buyFunc()` 校验余额；独立 30012 到得太晚，
        真机已证「买了兑换不了」。30254 已登记 DIFF_KEEP_CMDS 防止被清 diff。
        解析不出商品 id 的直充类（801）只记账、不假发货；30254 始终带 data，
        避免客户端 AddWaitData 拿到 nil。
        """
        req = self._req(30253, payload)
        if req is None:
            return None
        store_id = int(getattr(req, "storeId", 0) or 0)
        shelf_id = int(getattr(req, "shelfId", 0) or 0)
        cnt = int(getattr(req, "cnt", 1) or 1)
        if cnt <= 0:
            cnt = 1
        # ---- 真发货 ----
        # (a) overlay / shop_recharge 货架：按 itemId × itemNum × cnt 发实物；
        # (b) 资源快购货架（301/3 家具币等）：本地 623 表缺 shop_resource，
        #     build_shelf 解析不出 itemId，旧逻辑直接「不发货」→ 客户端
        #     `_ConvertCoinAndBuy` 的 buyFunc() 看到余额仍为 0 卡死。
        #     按客户端 ShopEnum.eQuickBuy 真值把目标货币补到 FLOOR。
        plan = self._store_plan(store_id, shelf_id, cnt)
        if plan is None:
            # 限购超额：store_bought / 背包 / diff 全未动，只回 ret!=0
            return self._store_limit_ack(30254)
        shelf, gains, quick_id, rec = plan
        self._log("商店购买 store=%d shelf=%d x%d（累计 %d 次）" % (
            store_id, shelf_id, cnt, rec["times"]))

        diff = None
        if gains:
            touched, diff = self.backpack.grant(gains)
            self._log("商店发货 %s（触及 %d 项）"
                      % (", ".join("%d x%d" % (k, v) for k, v in gains.items()),
                         len(touched)))
        else:
            self._log("商店货架无 itemId（store=%d shelf=%d，直充/未收录），"
                      "本次不发货" % (store_id, shelf_id))

        # 快购已刷满时 grant 不会再改背包（diff=None），但客户端 buyFunc()
        # 仍要读到最新绝对余额 —— 直接现构造一份 resource diff 回带。
        if quick_id and diff is None and self.live is not None:
            try:
                diff = self.live.res_diff_payload(item_ids=[int(quick_id)])
            except Exception:
                diff = None

        # ---- 30254 应答：data + 内嵌 syncUpdateDiff ----
        fill = {"ret": 0, "data": shelf}

        def _fill(m):
            from google.protobuf import json_format
            json_format.ParseDict(fill, m, ignore_unknown_fields=True)
            if diff:
                # ★ 客户端 ShopNetworkCtrl:SC_STORE_Purchase 第一行就是
                #   HandleDiff(msg.syncUpdateDiff)，而 _ConvertCoinAndBuy 的
                #   buyFunc() 在 30254 的 AddWaitData 回调里同步执行。
                #   独立 30012 到得太晚（且不带 flag），单独补推真机已证无效，
                #   必须把资源 diff 内嵌进 30254 本体。
                m.syncUpdateDiff.resource.ParseFromString(diff)

        out = []
        ack, _ = Response.build(30254, fill=_fill,
                                flags=("RESOURCE",) if diff else ())
        if ack is not None:
            out.append(self.emit(30254, ack, "store"))
        # 官服形状：30254 之后仍补推 30012（其他监听者 / 全局资源页）
        if diff:
            out.append(self.emit(30012, diff, "store"))
        return out or None

    def _store_purchase_batch(self, payload):
        """30260 CS_STORE_Purchase_Batch{storeId, shelf2Cnt} -> 30261 + 30012。

        ★ 形状以 `server/data/pb/msg_store.pb` 为准：`SC_STORE_Purchase_Batch.data`
        是 **repeated CommonStoreShelf**（label=3）。`analysis/proto/all.proto` 里
        写成 `required CommonStoreShelf data = 2`，是合并时丢的修饰（与 35103 的
        `numPerInterval` 同一类错误）。客户端消费代码可以反证这一点：

            local CommonStoreShelfDataList = objList[0]
            for k, CommonStoreShelfData in pairs(CommonStoreShelfDataList) do
              self:RefreshGoodsData(CommonStoreShelfData, storeId)   -- 取 .shelfId

        `data` 若是单个 shelf，`pairs()` 迭代出的是**字段值**（数字/字符串），
        `RefreshGoodsData` 再取 `.shelfId` 就是索引一个 number → Lua 崩
        （PITFALLS BF 当时因此判「补了会崩」，缺的是「pb 才是真源」这一步）。
        现在传列表：`objList[0]` 是列表，`pairs` 逐格给 shelf → 与客户端严丝合缝。

        语义：对 `shelf2Cnt` 里每一格复用单买那条链（`_store_plan`），
        先把每格都算完，再 `backpack.grant` **一次**，最后一帧 30261 带
        全部货架 + 一个合并后的 resource diff（客户端第一行就 HandleDiff）。
        """
        req = self._req(30260, payload)
        if req is None:
            return None
        store_id = int(getattr(req, "storeId", 0) or 0)
        items = []
        try:
            for sid, n in (req.shelf2Cnt or {}).items():
                items.append((int(sid), max(1, int(n or 1))))
        except Exception as e:
            self._log("批量购买 shelf2Cnt 解析失败 store=%d: %s" % (store_id, e))
            items = []
        # 同一货架出现两次只算一次（map 语义本不会重复，防手工构造的畸形包）
        dedup = {}
        for sid, n in items:
            if sid in dedup:
                dedup[sid] = max(dedup[sid], n)
            else:
                dedup[sid] = n
        items = sorted(dedup.items())

        # ---- 限购整体预检（BUG-07 / P0-02）----
        # _store_plan 会立刻落盘 store_bought，所以必须先把所有格子查完：
        # 任一格超额 → 整批拒绝（不记已购、不发货、不回 diff），绝不留中间态。
        bought_all = self.store.load("store_bought") or {}
        for shelf_id, cnt in items:
            rule = self._store_limit_rule(store_id, shelf_id)
            if self._store_limit_violation(
                    rule, bought_all, store_id, shelf_id, cnt):
                return self._store_limit_ack(30261)

        shelves = []
        merged = {}
        quick_want = {}
        for shelf_id, cnt in items:
            plan = self._store_plan(store_id, shelf_id, cnt)
            if plan is None:  # 理论不可达（已整体预检），防御性兜底
                return self._store_limit_ack(30261)
            shelf, gains, quick_id, rec = plan
            shelves.append(shelf)
            for k, v in gains.items():
                # 快购货币是「补到 FLOOR」的绝对值，不是可累加的产出：
                # 两格都指向同一种货币时取 max，否则会叠成 2×FLOOR。
                if quick_id and int(k) == int(quick_id):
                    quick_want[int(k)] = max(quick_want.get(int(k), 0), v)
                else:
                    merged[int(k)] = merged.get(int(k), 0) + v
            self._log("批量购买 store=%d shelf=%d x%d（累计 %d 次）" % (
                store_id, shelf_id, cnt, rec["times"]))
        merged.update(quick_want)

        diff = None
        if merged:
            touched, diff = self.backpack.grant(merged)
            self._log("批量发货 %s（触及 %d 项）"
                      % (", ".join("%d x%d" % (k, v)
                                   for k, v in sorted(merged.items())),
                         len(touched)))
        else:
            self._log("批量购买无 itemId（store=%d，%d 格），本次不发货"
                      % (store_id, len(items)))

        # 快购已满 / 无实物时 grant 不改背包（diff=None），但客户端仍要读绝对余额
        if diff is None and quick_want and self.live is not None:
            try:
                diff = self.live.res_diff_payload(
                    item_ids=sorted(int(x) for x in quick_want))
            except Exception:
                diff = None

        fill = {"ret": 0, "data": shelves}

        def _fill(m):
            from google.protobuf import json_format
            json_format.ParseDict(fill, m, ignore_unknown_fields=True)
            if diff:
                # 与 30254 同理：客户端 SC_STORE_Purchase_Batch 第一行就是
                # HandleDiff(msg.syncUpdateDiff)，回调同步刷新货架。
                m.syncUpdateDiff.resource.ParseFromString(diff)

        out = []
        ack, _ = Response.build(30261, fill=_fill,
                                flags=("RESOURCE",) if diff else ())
        if ack is not None:
            out.append(self.emit(30261, ack, "store"))
        if diff:
            out.append(self.emit(30012, diff, "store"))
        return out or None
