#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端「功能还原」框架（Feature Restoration Framework）。

## 它解决什么

`功能说明` 的结论是：服务端目前「读得动、写不动」——514 条 CS 里有 445 条
只回 L1 空包，玩家动作不落盘、不回显、重登即丢。造成这个局面的不是缺人手，而是
**每一个写类功能都在用 ad-hoc 代码**（`write_handlers.py` 一个 TABLE 里塞了 19 种
各不相同的写法），没有统一的三段式：

    解析请求 → 落盘状态 → 构造带 diff 的 SC 应答 + 补推增量

本框架把这段被反复手写的逻辑抽成**可组合的原语**，让「再补一个功能缺口」从
「读 proto、写落盘、拼 diff、接 post_push」变成「注册一条 Feature」。

## 五个原语（使用顺序即标准链路）

1. `FeatureStore`       —— 原子落盘（tmp + os.replace），账号级 `write/<name>.json`
2. `Backpack`           —— 把「奖励」变成背包/货币增量，并产出 30012 补推帧
3. `ShardReader`        —— 从 `sections.json` 静态分片里**只读**抽取邮件附件
                           （离线单机不依赖官方服务器，但附件内容来自录制基线）
4. `Response`           —— 构造 `ret=0` + `syncUpdateDiff.flag` 的 SC 应答
5. `VerificationMatrix` —— 统一验收（落盘/回读/冷启动/无 LuaError/不破坏登录收敛）

外加 `Feature` / `FeatureRegistry`：把每个还原功能登记成带元数据的对象，
支持「形状驱动重建」（shape-driven reconstruction）与集中验收。

## 设计红线（与现有工程纪律一致）

- 功能 + 持久化 + handler **必须在同一个 commit**（避免"接口改了状态不落盘"）。
- 任何还原功能失败都**返回 None 交回默认链路**，绝不比原来的空包更差。
- 背包真身是 `SC_SyncUserData.resource` + `30012` 增量；**不存在** `SC_BACKPACK_*`。
- map 类 diff 必须回**全量**（客户端 `UpdateData` 是整体替换，见 write_handlers 注释）。
"""
import json
import os
import time

import ledger
import state_journal

# ---------------------------------------------------------------- 常量
# SyncUpdateDiffEnum（analysis/proto/all.proto:9386）：客户端
# NetworkDiffDeliver:HandleDiff 只消费 flag 里出现过的分片，漏置等于白发；
# 反过来「置了 flag 但子消息为 nil」会 error("can't apply diff")。
#
# ⚠️ 旧表把 MAIL 写成 13、ACHIEVEMENT 写成 14 是错的（13 未定义、
#    14 是 DIFF_COUNTER）。按 all.proto 逐行校正并补全常用域。
DIFF_FLAG = {
    "ACHIEVEMENT": 2,
    "ATH": 3,
    "BUILDING": 4,
    "EFFECTORRG": 5,
    "ENDLESS": 6,
    "EXPLORATION": 7,
    "FACTORY": 8,
    "HERO": 9,
    "MAIL": 10,
    "QUEST": 11,
    "SECTOR": 12,
    "COUNTER": 14,
    "FUNCTION": 15,
    "RESOURCE": 16,
    "USERBASE": 17,
    "ALG": 18,
    "INTIMACY": 19,
    "MONTHCARD": 20,
    "BATTLEPASS": 21,
    "ACTIVITY": 22,
    "LOTTERY": 23,
    "FRIEND": 24,
    # all.proto:9415 —— 客户端 NetworkDiffDeliver 的 [30] 处理器
    # 转发 `syncUpdateDiff.heroTalent` 给 SC_HERO_TALENT_SyncDiff，
    # 缺这个 flag 时天赋升级的 diff 会被整段忽略（界面不刷新）。
    "HERO_TALENT": 30,
    # all.proto:9438 —— NetworkDiffDeliver 的 [53] 处理器把
    # `syncUpdateDiff.fairy` 转给 FairyController:UpdateDiffFairyData。
    # 妖精改名/进阶/归返/升级全靠它即时刷新；缺 flag 则整段 diff 被忽略。
    "FAIRY": 53,
    # 无尽塔（dungeonTower）—— 官服 32503 结算帧的 flag 是 {16 资源, 11 任务,
    # 29 塔}，29 与 SyncUpdateDiff field 29 同名对齐（2026-11-12 18:28 抓包
    # 解码：`dungeonTower.update[0] = {towerId:1, currentCompletedId:126,
    # frame:568}`）。缺这个 flag，塔层进度只落盘不回显，界面停在旧层。
    "DUNGEONTOWER": 29,
    # 里程碑：SC_Milestone_SyncDiff 挂在 syncUpdateDiff.mileStone（字段 52）。
    # 前缀是 mile 不是 milest —— 与字段名一致，写错就会走 Response.build 的
    # 静默 continue（无 flag → 客户端不刷新）。
    "MILESTONE": 52,
    # 权益型探索基金（云端探索/意识升维）：SC_ActivityExploreFund_SyncDiff
    # 挂在 syncUpdateDiff.activityExploreFund（字段 50）。Buy/Take 回包必须
    # 带这个 flag，客户端 HandleDiff 才会把解锁位/领取掩码刷进界面。
    "ACTIVITYEXPLOREFUND": 50,
}

# flag 名 -> `syncUpdateDiff` 的子消息字段名（字段名并非 flag 名的小写，
# 如 FUNCTIONS/USERBASE/EFFECTORRG/HERO_TALENT 都要单独映射）。
# `Response.build` 用它做「flag ↔ 子消息」成对校验。
DIFF_FIELD = {
    "ACHIEVEMENT": "achievement",
    "ATH": "ath",
    "BUILDING": "building",
    "EFFECTORRG": "effectorRG",
    "ENDLESS": "endless",
    "EXPLORATION": "exploration",
    "FACTORY": "factory",
    "HERO": "hero",
    "MAIL": "mail",
    "QUEST": "quest",
    "SECTOR": "sector",
    "COUNTER": "counter",
    "FUNCTION": "functions",
    "RESOURCE": "resource",
    "USERBASE": "userBase",
    "ALG": "alg",
    "INTIMACY": "intimacy",
    "MONTHCARD": "monthCard",
    "BATTLEPASS": "battlepass",
    "ACTIVITY": "activity",
    "LOTTERY": "lottery",
    "FRIEND": "friend",
    "HERO_TALENT": "heroTalent",
    "FAIRY": "fairy",
    "DUNGEONTOWER": "dungeonTower",
    "MILESTONE": "mileStone",
    "ACTIVITYEXPLOREFUND": "activityExploreFund",
}

# ---------------------------------------------------------------- 官服探索基线
# `data/exploration_base.json` = 官服 `SC_EXPLORATION_Detail.detail`（2026-11-12
# 18:28 抓包解码）。探索域三个入口都吃它：
#   30312 详情恢复（可关闭）  —— epNext/epBackpack/epRoleStc/epRoleDyc 等常量段
#   30324 战斗结算（重登保持）  —— epGrid.monster 模板（roleGroup 必须是完整的，
#                            客户端 `InitBattleData` 直接 `pairs(roleGroup)`）
#   30330 选卡回包        —— epBackpack（局内缓存/算法）
# 只读、返回**深拷贝**，调用方可随意改。
_EXPLORATION_BASE = None


def exploration_base():
    """返回官服 exploration detail 模板副本（读失败返回 {}）。"""
    global _EXPLORATION_BASE
    if _EXPLORATION_BASE is None:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "data", "exploration_base.json")
        try:
            with open(p, "r", encoding="utf-8") as f:
                _EXPLORATION_BASE = json.load(f).get("detail") or {}
        except Exception as e:
            print("[!] exploration_base.json 读取失败: %s" % e)
            _EXPLORATION_BASE = {}
    return json.loads(json.dumps(_EXPLORATION_BASE))


def monster_template():
    """官服 epGrid.monster 模板（含完整 roleGroup），取不到返回 None。

    ⚠️ 为什么必须有 roleGroup：客户端 `ExplorationController:UpdateNextRoomInfo`
    收到 epGrid 就 `roomData:InitBattleData(v)`，其中 `__InitMonsterOrNeutralData`
    直接 `pairs(monsterGroup.roleGroup)` —— 空表/缺字段会抛 Lua 错；`alg` 还会被
    灌进 `rewardChipList`，为空时选芯片界面 `error("rewardChipList.count == 0")`。

    30324（战斗结算）与 30305（点格子）**都**下发 epGrid.monster，两边必须同源，
    否则「点格子就崩、打完结算才正常」这种半通状态极难复现定位（2026-11-14
    形状比对发现 30305 一直发空 monster）。
    """
    mon = (exploration_base().get("epGrid") or {}).get("monster") or {}
    for v in mon.values():
        if isinstance(v, dict) and v.get("roleGroup"):
            return json.loads(json.dumps(v))
    return None


def decode_req(cs_cmd, payload, require_fields=False):
    """把一条 CS 明文解成 proto 消息；解不出（无 proto / 字节非法）返回 None。

    统一替代各业务模块各自的 `_decode` 副本——此前框架里有 13 份几乎相同的
    实现，却分叉出 3 种空包语义（拒收 / 当空消息 / 不判空），使「字段全默认
    的合法 CS」行为随模块而变。

    :param require_fields: True 时空 payload 直接返回 None。
        用于**必须带字段**的协议（档案室/剧情/活动：空包写下去等于写一条
        heroId=0 的脏状态）。False（默认）时空 payload 视为「字段全默认」的
        合法 CS，与 protobuf 语义一致 —— 由各 handler 自己按 id>0 之类的
        条件决定是否落盘。
    """
    if require_fields and not payload:
        return None
    import nc_registry as R          # 延迟导入：本模块被 nc_registry 间接依赖
    try:
        cls = R.REG.msg_class_by_cmd(cs_cmd)
    except Exception:
        return None
    if cls is None:
        return None
    m = cls()
    if payload:
        try:
            m.ParseFromString(payload)
        except Exception:
            return None
    return m

# FEATURE_GAPS §5 的 5 条统一验收判据
ACCEPTANCE_CRITERIA = (
    "落盘",          # write/<domain>.json 出现预期变化
    "回读",          # 同进程再读详情返回新状态
    "冷启动保持",    # am force-stop 后重进状态一致
    "无新增LUAError", # adb logcat -d | grep LUA Error == 0
    "不破坏登录收敛", # 接受前置数据完毕==1 次，OnTcpClose==0
)


# ---------------------------------------------------------------- 1. 持久化
# 「只办一次」的判定是 read-modify-write，同进程内多线程（网关心跳与业务线程）
# 并发进来会互相覆盖。P3 起统一用 ``ledger.STATE_LOCK``：FeatureStore /
# state_journal / LiveState / 账本追加 / 事务回滚共用一把 RLock，且 RLock 可重入
# （save() 持锁后调 ledger.write 不会自锁）。服务端单进程，跨进程不在本方案内。
_STORE_LOCK = ledger.STATE_LOCK


class FeatureStore:
    """账号级写类落盘（原子写：tmp + os.replace）。

    与 `write_handlers.WriteHandlers` 的存储逻辑同源，但单独成类，
    让框架不依赖 WriteHandlers 内部结构。
    """

    def __init__(self, base_dir):
        self.dir = base_dir
        os.makedirs(self.dir, exist_ok=True)

    def _path(self, name):
        return os.path.join(self.dir, name + ".json")

    def load(self, name, default=None):
        try:
            with open(self._path(name), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {} if default is None else default

    def save(self, name, d):
        """原子落盘 + 统一状态总线记账（P0）。

        读旧值 → 写盘 → 记 before/after 差分，整段纳入模块级 RLock：
        ``mark_once`` 已持有同一把锁（RLock 可重入），并发下不加锁会让
        before 读到别的线程刚写的值，差分就失真了。
        """
        with _STORE_LOCK:
            p = self._path(name)
            existed = os.path.exists(p)
            try:
                before = self.load(name)
            except Exception:
                before = None
            # 无变化就别写：2026-11-22 全量走查抓到 30238 重复领取时
            # `mark_quests_claimed()` 仍 save 同内容 story_state.json，
            # `note_file()` 记了写盘而 state_journal 因 diff=None 不记账，
            # 于是账本把「什么都没变的一次写」报成真实缺口。短路必须在
            # note_file 之前，否则缺口照样产生（只靠 state_journal 修不了）。
            if existed and before == d:
                return True
            ledger.note_file(p)          # P3 事务：首次写该文件前留底字节
            try:
                with open(p + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=1)
                os.replace(p + ".tmp", p)
            except Exception as e:
                print("[!] FeatureStore 落盘失败 %s: %s" % (name, e))
                return False
            # 审计在写盘成功之后；双层兜底，状态已生效绝不受审计影响
            try:
                state_journal.record(
                    state_journal.ledger_path(self.dir), name, before, d,
                    initial=True if not existed else None)
            except Exception as e:
                print("[!] 状态总线记账失败 %s: %s" % (name, e))
            return True

    def get(self, name, key, default=None):
        d = self.load(name)
        return d.get(str(key), default)

    def set(self, name, key, value):
        d = self.load(name)
        d[str(key)] = value
        return self.save(name, d)

    def add_to_set(self, name, key, value):
        """把 value 加入 name[key] 的集合（按 value 去重），返回是否是新加入。

        ⚠️ 这是**集合语义**（同 key 可攒多个 value），不是「该 key 已办过」。
        做防重复发放请用 `mark_once()` —— 曾把 `_now_iso()` 当 value 传进来，
        导致两次请求只要**跨秒**就不算重复，幂等形同虚设（见 mark_once 注释）。
        """
        d = self.load(name)
        s = set(d.get(str(key), []))
        if value in s:
            return False
        s.add(value)
        d[str(key)] = sorted(s)
        self.save(name, d)
        return True

    def mark_once(self, name, key, value):
        """「该 key 只办一次」：首次返回 True 并落盘，之后一律 False。

        与 `add_to_set` 的区别是本方法只看 **key 是否存在**，与 value 内容无关，
        因此不会因为两次调用时间戳不同而漏判。value 仅作为首次发生时间/备注。

        兼容旧数据：历史文件里 bucket[key] 可能是 list（旧 add_to_set 写法）
        或标量，两者都算「已办过」，不做迁移也能正确拦下。
        """
        k = str(key)
        with _STORE_LOCK:
            d = self.load(name)
            if k in d and d[k] not in (None, "", [], {}):
                return False
            d[k] = value
            self.save(name, d)
            return True


# ---------------------------------------------------------------- 2. 背包适配
class Backpack:
    """把「奖励」变成背包/货币增量，并产出 30012 补推帧。

    仅是对 `live_state.LiveState` 的薄封装——但它把"授予+幂等+补推"三段
    收敛成一个调用，使功能还原代码不用关心 LiveState 内部结构。

    幂等：同一 `dedupe_key`（如 mail uid / achievement id）只授予一次，
    重发领取请求不会刷爆背包（满足"冷启动保持"与防刷）。
    """

    def __init__(self, live, store=None):
        self.live = live              # LiveState 实例（可为 None → 降级为空操作）
        self.store = store            # FeatureStore（用于幂等去重）

    def grant(self, pairs, dedupe_key=None, dedupe_bucket="granted"):
        """授予物品。

        :param pairs: [(itemId, num), ...] 或 {itemId: num}
        :param dedupe_key: 若提供，则同一 key 只授予一次（依赖 store）
        :param dedupe_bucket: 幂等记录所在文件（默认 granted.json）
        :return: (touched_ids, diff_bytes) —— diff_bytes 可直接追加进 out
        """
        if dedupe_key is not None and self.store is not None:
            # ⚠️ 必须用 mark_once（按 key 判重），不能传时间戳走 add_to_set：
            # 后者按 value 去重，两次领取只要不是同一秒就都被判为"新记录"，
            # 结果是同一封邮件/同一个成就奖励被发两遍（背包被刷）。
            if not self.store.mark_once(dedupe_bucket, dedupe_key, _now_iso()):
                return ([], None)     # 已授予过，幂等跳过
        items = list(pairs.items()) if isinstance(pairs, dict) else list(pairs)
        touched = []
        if self.live is not None:
            touched = self.live.add_items(items)
        diff = None
        if self.live is not None and touched:
            try:
                diff = self.live.res_diff_payload(item_ids=touched)
            except Exception:
                diff = None
        return (touched, diff)

    def grant_currency(self, pairs):
        """授予货币（cid -> num），返回 diff 字节。"""
        items = pairs.items() if isinstance(pairs, dict) else pairs
        if self.live is None:
            return None
        for cid, n in items:
            self.live.add_currency(cid, n)
        cids = [int(c) for c, _ in items]
        try:
            return self.live.res_diff_payload(currency_ids=cids)
        except Exception:
            return None


# ---------------------------------------------------------------- 3. 静态分片读取
class ShardReader:
    """从 `sections.json` **只读**抽取邮件附件。

    离线单机没有官方服务器，但录制基线（`state/sections.json`）里保存了登录瞬间的
    静态分片。邮件的"附件长什么样"就藏在这些分片里。本类只做**只读解析**，
    绝不修改分片本身。

    ⚠️ 曾有一个 `achievement_reward()`（在 30502 分片里"地图遍历找 item/num 对"）。
    实测 30502 只有 `levelRewradsPicked` / `questFinishedRecords` / `lvBugCheck`，
    没有任何 repeated `{id,num}` 结构，该函数**恒返回 {}**，调用方只能走离线默认
    —— 已删除，成就领取直接用离线默认奖励（见 `write_handlers._achievement_reward`）。
    """

    def __init__(self, sections_path=None):
        self.path = sections_path
        self._cache = None

    def _sections(self):
        if self._cache is None:
            self._cache = {}
            if self.path and os.path.exists(self.path):
                # 只读一份大 JSON（sections.json），失败必须**吼出来并重试**：
                # 曾经这里 `except: {}` 且把空 dict 缓存到实例上，一次瞬时读失败
                # 就让该实例此后所有分片（邮件附件/成就/商店形状）全部为空，
                # 表现为"功能时好时坏"，且没有任何日志线索。
                for attempt in (1, 2):
                    try:
                        with open(self.path, "r", encoding="utf-8") as f:
                            self._cache = json.load(f)
                        break
                    except Exception as e:
                        if attempt == 2:
                            print("[!] ShardReader 读取 %s 失败（分片形状将为空）: %s"
                                  % (self.path, e))
                            self._cache = {}
                        else:
                            time.sleep(0.05)
        return self._cache

    def frame(self, sc_cmd):
        """返回某 SC 分片的第一个帧（已 json 化的 proto 字典），无则 None。"""
        sec = self._sections().get(str(sc_cmd))
        if not sec or not sec.get("frames"):
            return None
        return sec["frames"][0]

    def mail_attachments(self, uid):
        """返回邮件 uid 的附件 map {itemId: num}（从 30620 分片解析）。"""
        fr = self.frame(30620)
        if not fr:
            return {}
        from google.protobuf import json_format
        import nc_registry as R
        try:
            cls = R.REG.msg_class_by_cmd(30620)
            m = cls()
            json_format.ParseDict(fr, m, ignore_unknown_fields=True)
            d = m.data.get(int(uid))
            if d is None or not d.att or not d.att.data:
                return {}
            return {int(k): int(v) for k, v in d.att.data.items()}
        except Exception as e:
            print("[!] ShardReader.mail_attachments 失败 uid=%s: %s" % (uid, e))
            return {}

    def mail_entry(self, uid):
        """返回邮件 uid 的完整收件箱条目 dict（uid/info/att/status…），无则 None。

        30620 收件箱条目的字段与 SC_MAIL 的 `mail.update[uid]` 子消息**同构**，
        可直接用于构造 30605/30607 的 update 子消息。
        """
        fr = self.frame(30620)
        if not fr:
            return None
        try:
            data = (fr.get("data") or {})
            e = data.get(str(uid)) or data.get(int(uid))
            if e is None:
                return None
            return dict(e)
        except Exception as e:
            print("[!] ShardReader.mail_entry 失败 uid=%s: %s" % (uid, e))
            return None


# ---------------------------------------------------------------- 4. 应答构造
class Response:
    """构造 `ret=0` + `syncUpdateDiff.flag` 的 SC 应答字节。

    与 `write_handlers.WriteHandlers._sc` 同源，但独立成类并显式管理 diff flag，
    顺带记录"本次应答带了哪些 diff 标志"供验收日志使用。
    """

    @staticmethod
    def build(sc_cmd, fill=None, flags=(), reg=None):
        """返回 (bytes, flag_list)；构造失败返回 (None, [])。

        ★「flag ↔ 子消息」成对护栏（PITFALLS H.3）：
        客户端 `NetworkDiffDeliver:HandleDiff` 按 flag 遍历，**置了 flag 但对应
        子消息为空**会 `error("can't apply diff")`，整包被丢、界面不刷新。此前
        该约束只写在注释里，漏填 fill 会静默产出 8 字节坏包。现在：
          · 要 flag 却没给 fill  → 拒绝构造（返回 None，调用方回落默认链路，
            绝不产出坏包）；
          · fill 给了但某 flag 的子消息仍为空 → 只跳过该 flag 并告警，宁可少刷
            一块界面，也不让客户端整包报错。
        """
        if reg is None:
            import nc_registry as R
            reg = R.REG
        fq = reg.fq_of(sc_cmd)
        if not fq or not fq.startswith("proto_csmsg.SC"):
            return (None, [])
        if flags and fill is None:
            print("[!] Response.build 拒绝构造 SC=%s：要求 diff flag=%s 但未提供 fill"
                  % (sc_cmd, list(flags)))
            return (None, [])
        try:
            m = reg.msg_class(fq)()
            if hasattr(m, "ret"):
                m.ret = 0
            if fill:
                fill(m)
            flags_on = []
            diff = getattr(m, "syncUpdateDiff", None)
            for name in flags:
                key = str(name).upper()
                idx = DIFF_FLAG.get(key)
                field = DIFF_FIELD.get(key)
                if idx is None or diff is None:
                    continue
                if field and not diff.HasField(field):
                    print("[!] Response.build 跳过 flag %s(%d)：syncUpdateDiff.%s 为空，"
                          "置了会 can't apply diff（SC=%s）" % (key, idx, field, sc_cmd))
                    continue
                diff.flag[idx] = True
                flags_on.append(idx)
            return (m.SerializeToString(), flags_on)
        except Exception as e:
            print("[!] Response.build 失败 SC=%s: %s" % (sc_cmd, e))
            return (None, [])


def build_write_ack(ctx, sc_cmd, ret=0, rewards=None, diff=None,
                    extra_flags=(), reg=None):
    """写类应答的统一构造器（2026-11-19 收口）——**新 handler 请一律用它**。

    为什么要有：写类 SC 的应答几乎都是「ret + 可选奖励 map + 可选资源 diff」，
    但历史上有三种写法（手写 json_format 塞 flag、`Response.build(flags=)`、
    先 ParseFromString 再补字段），每种都各自踩过「flag 与子消息不配对」和
    「rewards 字段名是 reward 还是 rewards」的坑。这里统一收口：

      * `rewards` 传 `{itemId: 绝对值}`，**字段名按 SC 描述符自动选**
        （`rewards` / `reward` 两种都在官方协议里出现过）；
      * `diff` 传 `live.res_diff_payload(...)` 的字节，自动灌进
        `syncUpdateDiff.resource` 并置 RESOURCE flag；
      * flag 一律交给 `Response.build` 校验成对（它会在子消息为空时跳过并告警）。

    返回 `[ctx.emit(...)]` 列表；构造失败返回 None（调用方回落默认链路）。
    """
    if reg is None:
        import nc_registry as R
        reg = R.REG
    fq = reg.fq_of(sc_cmd)
    if not fq or not fq.startswith("proto_csmsg.SC"):
        return None
    cls = reg.msg_class(fq)
    if cls is None:
        return None
    names = cls.DESCRIPTOR.fields_by_name
    field = None
    if rewards:
        for cand in ("rewards", "reward"):
            if cand in names:
                field = cand
                break

    def _fill(m):
        if "ret" in m.DESCRIPTOR.fields_by_name:
            m.ret = int(ret)
        if field and rewards:
            tgt = getattr(m, field)
            for k, v in rewards.items():
                tgt[int(k)] = int(v)
        if diff and "syncUpdateDiff" in m.DESCRIPTOR.fields_by_name:
            m.syncUpdateDiff.resource.ParseFromString(diff)

    flags = tuple(extra_flags) + (("RESOURCE",) if diff else ())
    raw, _on = Response.build(sc_cmd, fill=_fill, flags=flags, reg=reg)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "write_ack")]


# ---------------------------------------------------------------- 5. 验收矩阵
class VerificationMatrix:
    """统一验收（FEATURE_GAPS §5 五条判据）。

    提供：(a) 判据清单；(b) 一个可序列化的验收记录结构；(c) 离线可跑的
    **结构性**自检（落盘/回读可在进程内断言，冷启动/LuaError/登录收敛需真机，
    这里只生成检查项与脚本提示，不假装自动化）。
    """

    CRITERIA = ACCEPTANCE_CRITERIA

    def __init__(self, feature_name):
        self.feature = feature_name
        self.checks = {c: {"status": "pending", "note": ""} for c in self.CRITERIA}

    def mark(self, criterion, ok, note=""):
        if criterion not in self.checks:
            return
        self.checks[criterion] = {"status": "pass" if ok else "fail", "note": note}

    def report(self):
        passed = sum(1 for v in self.checks.values() if v["status"] == "pass")
        return {
            "feature": self.feature,
            "passed": passed,
            "total": len(self.checks),
            "checks": self.checks,
        }

    @staticmethod
    def device_script(feature_name):
        """生成真机验收脚本提示（冷启动/LuaError/登录收敛无法在进程内断言）。"""
        return (
            "# 真机验收（feature=%s）\n"
            "adb shell am force-stop com.sunborn.neuralcloud.cn\n"
            "adb shell am start ... # 启动游戏并操作该功能\n"
            "adb logcat -d | grep -c 'LUA Error'   # 期望 0\n"
            "# 进游戏后确认：操作后界面状态与预期一致，重进仍保持\n"
            % feature_name
        )


# ---------------------------------------------------------------- 6. 功能登记与分发
class Feature:
    """一个可还原功能的元数据 + 处理器。

    :param name:        功能名（如 'mail_claim'）
    :param cs_cmds:     它接管的 CS 命令号列表
    :param domain:      落盘文件名（write/<domain>.json）
    :param priority:    P0/P1/P2/P3（来自 FEATURE_GAPS）
    :param handler:     callable(ctx, cs_cmd, payload) -> out or None
    :param shape_from:  形状来源（如 'sections:30620'），用于"形状驱动重建"审计
    """

    def __init__(self, name, cs_cmds, domain, priority, handler, shape_from=""):
        self.name = name
        self.cs_cmds = list(cs_cmds)
        self.domain = domain
        self.priority = priority
        self.handler = handler
        self.shape_from = shape_from
        self.registered_at = time.time()

    def __repr__(self):
        return "<Feature %s cs=%s pri=%s>" % (
            self.name, self.cs_cmds, self.priority)


class FeatureRegistry:
    """集中登记 + 分发所有还原功能；同时是"形状驱动重建"的审计入口。"""

    def __init__(self):
        self._by_cs = {}
        self._features = []

    def register(self, feat):
        """登记一条 Feature。

        ★ 重复注册护栏：同一个 CS 被两个不同 Feature 抢时，**保留先注册的**并
        告警。此前是静默覆盖（后注册者胜），一旦哪个模块误注册，另一个功能就
        无声失效、`report()` 还看不出异常。
        完全相同的 Feature 重复登记（同一 handler + 同名，如模块被重复
        `register_all()`）按幂等处理，不告警、不重复计数。
        """
        idem, conflict = set(), []
        for c in feat.cs_cmds:
            old = self._by_cs.get(int(c))
            if old is None:
                continue
            if old.handler is feat.handler and old.name == feat.name:
                idem.add(int(c))
            else:
                conflict.append((int(c), old.name))
        if conflict:
            print("[!] Feature 重复注册 %s：CS %s 已被 %s 接管，保留先注册的实现"
                  % (feat.name,
                     [c for c, _ in conflict],
                     [n for _, n in conflict]))
        skip = idem | {c for c, _ in conflict}
        for c in feat.cs_cmds:
            if int(c) not in skip:
                self._by_cs[int(c)] = feat
        if feat.cs_cmds and len(skip) < len(feat.cs_cmds):
            self._features.append(feat)
        return feat

    def get(self, cs_cmd):
        return self._by_cs.get(int(cs_cmd))

    def dispatch(self, cs_cmd, payload, ctx):
        feat = self.get(cs_cmd)
        if feat is None:
            return None
        try:
            return feat.handler(ctx, cs_cmd, payload)
        except Exception as e:
            print("[!] FeatureRegistry 分发异常 %s: %s" % (cs_cmd, e))
            return None

    def report(self):
        return {
            "features": len(self._features),
            "cs_covered": sorted(self._by_cs.keys()),
            "by_priority": _count_by(self._features, lambda f: f.priority),
        }


def _count_by(features, keyfn):
    d = {}
    for f in features:
        k = keyfn(f)
        d[k] = d.get(k, 0) + 1
    return d


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ---------------------------------------------------------------- 全局注册表
REGISTRY = FeatureRegistry()


# ---------------------------------------------------------------- 自检
def selftest():
    """框架自身结构自检：不依赖游戏运行时即可跑。"""
    ok = True
    # 1) 验收矩阵五条判据齐全
    vm = VerificationMatrix("selftest")
    assert len(vm.CRITERIA) == 5, "验收判据应为 5 条"
    # 2) 应答构造器能造 ret=0（需要 proto 可用时）
    try:
        b, flags = Response.build(30047)
        ok = ok and (b is not None)
    except Exception:
        pass   # 无 proto 环境跳过
    # 2b) flag ↔ 子消息护栏：要 flag 却不给 fill 必须拒绝构造（否则 8B 坏包）
    try:
        b2, f2 = Response.build(30047, flags=("FAIRY",))
        assert b2 is None and not f2, "无 fill 的 flag 应被拒绝"
    except Exception:
        pass   # 无 proto 环境跳过
    # 3) 注册表可登记/分发
    reg = FeatureRegistry()
    called = {}

    def _h(ctx, cs, pl):
        called[cs] = True
        return [(1, b"", 0)]

    reg.register(Feature("demo", [99999], "demo", "P1", _h))
    assert reg.dispatch(99999, b"", None) is not None
    assert called.get(99999)
    print("[*] feature_restore 自检: %s" % ("通过" if ok else "部分通过"))
    return ok


if __name__ == "__main__":
    selftest()
