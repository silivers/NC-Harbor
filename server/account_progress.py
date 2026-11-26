#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 账号级进度状态：成就 / 玩家等级经验 / 解锁（2026-11-15）。

## 它是什么

一个账号一份 ``write/account_progress.json``，把此前散在**静态基线**和
**两个幂等去重桶**里的「成就 / 等级 / 解锁」提升为可查询、可追溯、
可登录回灌的账号状态。所有写入统一走 ``FeatureStore.save()``，
因此 P0 状态总线自动记 before→after 差分，账号隔离天然继承。

## 它不是什么（必须先读）

官服 2026-11-15 抓包对这三块**没有采到任何可用真值**：
  * 无 30502/30504/30505 成就帧、无 30501 handler、
    ``questFinishedRecords`` 只有 ``sections.json['30502']`` 的静态快照，
    没有 CS 上报完成度；
  * 无玩家级升级/加经验 CS、无独立等级详情 SC、``SC_Login`` 不带 level/exp、
    ``10005`` 官服样本解码 FAIL、**无玩家等级经验表**
    （``achievement_level.exp`` 是成就等级经验，语义不同）；
  * 无角色/皮肤/剧情「渐进解锁」CS，客户端完全依赖 10005 一次性全量下发。

所以本模块**不模拟官方规则**：不编造经验公式、成就进度值、解锁概率。
状态只在两种情况下推进：
  1. 真实 CS 事件（30503 领成就等级奖 / 30506 一键领取）；
  2. 显式本地操作（``nc.py progress`` CLI / 后续接入的本地入口）。

缺省状态**为空**，含义是「不覆盖基线」——不把静态基线值抄进账号文件
冒充进度。登录回灌时对成就取「基线 ∪ 账号新增」并集，
对等级只在账号有显式覆盖值时改写 ``userBrief.avatar.biref``。

## 与既有状态的关系（不要合并成一套）

* ``write/ach_claimed.json``（30503）与 ``write/quest_extra.json.achieve``
  （30506）是**发奖幂等去重桶**，各自被现有自检锁死，保持不变（truth-ownership
  第三刀也不清、不删这两个桶）；
* 本模块是**进度视图**，两个 handler 在发奖成功后同步写一笔；
  30502 详情回灌取并集，保证任何路径写入都能重登保持；
* truth-ownership-migration 第三刀：成就等级已领的**统一完成视图**收敛到
  ``progress.claimed['achievement.level:<lv>']``。写点在两个真实领奖 handler
  （write_handlers._achievement_reward / feature_quest_extra._achievement_onekey），
  唯一写入口 ``progress_achievement.record_level_picked``；登录 seed 幂等搬旧三桶，
  ``claimed_levels()`` 并集加入 progress。旧两个发奖幂等桶仍是去重真相源，
  progress 是新增的权威完成视图——两者职责不同，不是重复造轮子；
* 全解锁注入（``unlock_inject.py``）默认完全不变：``unlock.mode="all"``。
  只有显式切成 ``progressive`` 且给了集合，才在 10005 回灌时按集合裁剪
  四类 map（只删不增，形状沿用 10005，不引入新字段）。

## 回灌形状（都有依据，不硬塞 diff）

* ``30502 SC_ACHIEVEMENT_Detail.data``：``levelRewradsPicked``（官方拼写）、
  ``questFinishedRecords``、``lvBugCheck`` —— 来自 ``sections.json['30502']``
  与 ``proto_object.Achievement``；只改这两个已有 map，不构造 syncUpdateDiff。
* ``10005 SC_SyncUserData``：``userBrief.avatar.biref.lv/exp`` +
  ``heroGroup.hero`` / ``heroGroup.heroSkin`` / ``avg.data`` / ``function.data``
  —— 全部是登录基线里已有的字段。

两处都经 ``_emit`` 补丁链末尾分派，返回**重新序列化的完整字节**，
调用方需用「回读解码验字节数」确认不是 0B 空壳。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402
import time  # noqa: E402

import config_tables as CFG  # noqa: E402
from nc_registry import REG  # noqa: E402
from google.protobuf import json_format  # noqa: E402
import state_journal  # noqa: E402

DOMAIN = "account_progress"
SCHEMA = 2  # v2: 新增 fresh 域（真·新号开局裁剪，2026-11-25）

# 解锁四类：账号集合字段 -> 10005 里的 (父节点, map 字段)
UNLOCK_MAPS = {
    "heroes": ("heroGroup", "hero"),
    "skins": ("heroGroup", "heroSkin"),
    "stories": ("avg", "data"),
    "functions": ("function", "data"),
}

# 真·新号开局真值模板（首个全新官服账号抓包 newaccount.pcap，2026-11-25）。
# 只含结构/配置真值，账号专属字段（uid/name/时间戳）已剔除。
FRESH_TRUTH_FILE = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                 "data", "newaccount_truth.json")

# 只保留账号状态里真实发生变化的键；空状态 = 不覆盖基线
_EMPTY = {
    "achievement": {"level_picked": {}, "finished": {}},
    "player": {},
    "unlock": {"mode": "all", "heroes": [], "skins": [],
               "stories": [], "functions": []},
    "fresh": False,
}


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _now():
    return int(time.time())


def _iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def blank():
    """返回一份全新的空状态（绝不返回共享可变对象）。"""
    return {"schema": SCHEMA, "created": _iso(),
            "achievement": {"level_picked": {}, "finished": {}},
            "player": {},
            "unlock": {"mode": "all", "heroes": [], "skins": [],
                       "stories": [], "functions": []},
            # fresh=True 时 10005 按 newaccount_truth 全量裁成真·新号开局；
            # 只作用于本账号、不影响全局基线与其他预设。
            "fresh": False}


def normalize(d):
    """把任意历史/损坏内容收敛成合法状态；缺字段补默认，类型不对就重置。"""
    out = blank()
    if not isinstance(d, dict):
        return out
    out["created"] = str(d.get("created") or out["created"])
    ach = d.get("achievement")
    if isinstance(ach, dict):
        for k in ("level_picked", "finished"):
            if isinstance(ach.get(k), dict):
                out["achievement"][k] = {str(x): str(y)
                                         for x, y in ach[k].items()}
    pl = d.get("player")
    if isinstance(pl, dict):
        for k in ("lv", "exp"):
            if k in pl:
                out["player"][k] = _int(pl[k])
        if pl.get("source"):
            out["player"]["source"] = str(pl["source"])
    un = d.get("unlock")
    if isinstance(un, dict):
        if un.get("mode") in ("all", "progressive"):
            out["unlock"]["mode"] = un["mode"]
        for k in UNLOCK_MAPS:
            v = un.get(k)
            if isinstance(v, (list, tuple, set)):
                out["unlock"][k] = sorted({str(x) for x in v})
    out["fresh"] = bool(d.get("fresh"))
    return out


def load(store):
    """读账号状态；store 为 None / 文件不存在时返回空状态（不覆盖基线）。"""
    if store is None:
        return blank()
    try:
        return normalize(store.load(DOMAIN))
    except Exception as e:
        print("[!] account_progress 读盘失败（按空状态处理）: %s" % e)
        return blank()


def save(store, d):
    """写账号状态（FeatureStore.save 会自动记 state_change 差分）。"""
    if store is None:
        return False
    return store.save(DOMAIN, normalize(d))


def mutate(store, fn):
    """读 → fn(d) → 有变化才落盘；返回 (状态, 是否变化)。

    用 ``state_journal.diff`` 判变化，与账本口径一致（无变化不记噪声）。
    ⚠️ ``fn`` 会**原地改**传入的 dict，所以必须先留一份深拷贝快照再比较，
    否则 before 与 after 指向同一份数据，差分恒为空、状态永远不落盘。
    """
    before = load(store)
    snapshot = json.loads(json.dumps(before))
    after = normalize(fn(before))
    if state_journal.diff(snapshot, after) is None:
        return after, False
    save(store, after)
    return after, True


# ---------------------------------------------------------------- 写入口
def mark_level_picked(store, levels):
    """真实 CS（30503/30506）领了成就等级奖励后调用；返回新写入的等级列表。

    只记「已领」这一事实与时间戳，不记奖励数值（数值见配置表与资源账本）。
    """
    lvs = sorted({_int(x) for x in (levels or []) if _int(x) > 0})
    if not lvs:
        return []
    before = load(store)
    fresh = [lv for lv in lvs
             if str(lv) not in before["achievement"]["level_picked"]]
    if not fresh:
        return []

    def fn(d):
        for lv in lvs:
            d["achievement"]["level_picked"].setdefault(str(lv), _iso())
        return d

    mutate(store, fn)
    # truth-ownership-migration 第三刀：成就等级已领的统一完成视图写在
    # progress.claimed['achievement.level:<lv>']。写点不在本模块（本模块只维护
    # account_progress 视图，保持自身账本纯净），而由两个真实领奖 handler
    # （30503 / 30506）各自显式调 progress_achievement.record_level_picked。
    # 旧发奖幂等桶（ach_claimed / quest_extra.achieve）继续写、不清。
    return fresh


def mark_finished(store, ids):
    """显式登记「已完成成就 id」（无官方 CS 上报，只能本地显式记录）。"""
    aids = sorted({str(_int(x)) for x in (ids or []) if _int(x) > 0})
    if not aids:
        return []

    def fn(d):
        for aid in aids:
            d["achievement"]["finished"].setdefault(aid, str(_now()))
        return d

    before = load(store)
    st, changed = mutate(store, fn)
    if not changed:
        return []
    return [a for a in aids if a not in before["achievement"]["finished"]]


def set_player(store, lv=None, exp=None, source="local"):
    """显式设置玩家等级/经验覆盖值；None 表示该字段不覆盖基线。

    ⚠️ 无官方经验公式，**不做自动升级、不做通关加经验**。这里只是把
    「账号当前的等级/经验」变成一个可持久化的权威字段。
    """
    def fn(d):
        if lv is not None:
            d["player"]["lv"] = _int(lv)
        if exp is not None:
            d["player"]["exp"] = _int(exp)
        if d["player"]:
            d["player"]["source"] = str(source)
        return d

    st, changed = mutate(store, fn)
    return st, changed


def set_unlock(store, category, ids=None, mode=None):
    """显式记录账号解锁集合 / 切换模式。

    ``mode="all"``（默认）：全解锁注入行为完全不变，集合只作为台账。
    ``mode="progressive"``：10005 回灌时按集合裁剪四类 map（只删不增）。
    **空集合的类别不裁剪**，避免把账号打成空白存档。
    """
    if category is not None and category not in UNLOCK_MAPS:
        raise ValueError("未知解锁类别: %r" % category)
    if mode is not None and mode not in ("all", "progressive"):
        raise ValueError("未知解锁模式: %r" % mode)

    def fn(d):
        u = d["unlock"]
        if mode is not None:
            u["mode"] = mode
        if category is not None and ids is not None:
            u[category] = sorted({str(_int(x)) for x in ids if _int(x) > 0})
        return d

    return mutate(store, fn)


def set_fresh(store, enabled=True):
    """开关「真·新号开局裁剪」。开启后 10005 按 newaccount_truth 全量裁。

    只改本账号的 account_progress.json；不碰全局 sections 基线、不影响其他账号。
    """
    def fn(d):
        d["fresh"] = bool(enabled)
        return d
    return mutate(store, fn)


def fresh_truth():
    """读真·新号开局模板（脱敏）；缺失返回 None（fail-open，不裁剪）。"""
    try:
        with open(FRESH_TRUTH_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print("[!] 真·新号模板读取失败（不裁剪）: %s" % e)
        return None


# ---------------------------------------------------------------- 配置表
def _rewards_of_row(row):
    """从配置行取 {itemId: num}（官方静态数值，不编造）。"""
    ids = list(row.get("rewardIds") or [])
    nums = list(row.get("rewardNums") or row.get("rewardCounts") or [])
    out = {}
    for i, cid in enumerate(ids):
        cid = _int(cid)
        n = _int(nums[i]) if i < len(nums) else 0
        if cid > 0 and n > 0:
            out[cid] = out.get(cid, 0) + n
    return out


def level_reward(lv):
    """成就等级奖励：优先用官方 ``achievement_level`` 表，越界才回退离线占位。

    返回 ``(rewards, source)``；``source="official_table"`` 表示数值有据，
    ``"offline_placeholder"`` 表示沿用 P1 的线性占位（不宣称还原官方）。
    """
    try:
        rows = CFG.get("achievement_level") or []
    except Exception:
        rows = []
    for r in rows:
        if _int(r.get("id")) == _int(lv):
            got = _rewards_of_row(r)
            if got:
                return got, "official_table"
    return {1002: 50 + _int(lv) * 10}, "offline_placeholder"


# ---------------------------------------------------------------- 回灌
def claimed_levels(store):
    """成就已领等级并集：账号状态 + 两个历史幂等桶。

    两个旧桶是发奖去重真相源、被现有自检锁死，不迁移、不删除；
    详情回灌取并集，保证任何路径写入都能重登保持。
    """
    out = set()
    st = load(store)
    out |= set(st["achievement"]["level_picked"].keys())
    if store is not None:
        for name, key in (("ach_claimed", None), ("quest_extra", "achieve")):
            try:
                d = store.load(name) or {}
                src = d if key is None else (d.get(key) or {})
                if isinstance(src, dict):
                    out |= {str(k) for k in src.keys()}
            except Exception:
                pass
        # truth-ownership-migration 第三刀：并集加入 progress 完成视图。
        # progress 是权威视图，三个旧桶仅作发奖幂等与兼容回退；并集保证
        # 任何路径写入都能重登保持（与 progress_mainline 同口径）。
        try:
            import progress_achievement
            _wd = getattr(store, "dir", None)
            if _wd:
                out |= set(progress_achievement.picked_levels(_wd).keys())
        except Exception:
            pass
    # 成就等级从 1 起：空 payload 的 lv=0 会被旧幂等桶记成 "0"，
    # 直接回显会往 diff 里塞一个不存在的档位（基线自检实测）。
    return {k for k in out if str(k).isdigit() and int(k) > 0}


def finished_records(store):
    """账号级「已完成成就」记录（不含基线快照；基线由 30502 帧自带）。"""
    return dict(load(store)["achievement"]["finished"])


def _msg_dict(cls, data):
    m = cls()
    m.ParseFromString(data)
    return json_format.MessageToDict(
        m, preserving_proto_field_name=True, use_integers_for_enums=True)


def _serialize(cls, d):
    m = cls()
    json_format.ParseDict(d, m, ignore_unknown_fields=True)
    return m.SerializeToString()


def apply_fresh_to_dict(d, truth):
    """把老号全解锁 10005 dict 裁成真·新号开局（只删/覆盖，不造新字段）。

    真值源 `newaccount_truth.json` 来自全新官服账号首次登录帧，只含结构/配置真值。
    域：
      * heroGroup.hero     → 3 个初始角色（1001/1003/1005）
      * heroGroup.formation→ 新号编队 {1:{1:1001,2:1005,3:1003}}
      * function.data      → 29 个初始功能
      * resource.backpack  → 42 个初始物品 + 新号货币量
      * questGroup.received→ 370 条初始已接任务
      * userBrief.avatar   → lv/头像/头像框/底板 + stc 计数
      * dormData / logic / timingBrief / createTm → 新号初始量
    fail-safe：任何域真值为空都跳过该域，绝不把包裁成空壳（参照 progressive 铁律）。
    """
    if not isinstance(d, dict) or not isinstance(truth, dict):
        return d

    # 1) 角色：只留初始 3 个（真值 basic/skill 覆盖老号同名角色）
    # ★ 2026-11-25 真机崩修复：newaccount_truth.json 的 hero 是**提取时拍平**的
    #   {level,star,ts,career,company,skill:{skillId:lv}}，而客户端 HeroData:ctor
    #   读的是 `data.basic.{id,level,...}` 与 `data.skill.data`。此前直接 dict(v)
    #   塞回 → 3 个 hero 全缺 basic → `baseData.id` nil → 登录 1 秒后 TCP 断开，
    #   弹「已断开服务器连接！」。这里按官服新号原始帧（newaccount_decoded.json
    #   10005）的真实形状**重建嵌套**：basic 只放真值显式字段（其余 proto3 默认
    #   0，wire 不序列化，硬塞反而造字段），skill 包回 {"data": {...}}。
    heroes = truth.get("hero") or {}
    if heroes:
        hg = d.setdefault("heroGroup", {})
        rebuilt = {}
        for k, v in heroes.items():
            hid = _int(k)
            if hid <= 0 or not isinstance(v, dict):
                continue
            basic = {"id": hid}
            for field in ("level", "star", "ts", "career", "company"):
                if field in v:
                    basic[field] = _int(v[field])
            node = {"basic": basic}
            skills = v.get("skill") or {}
            if isinstance(skills, dict) and skills:
                node["skill"] = {"data": {str(sid): _int(lv, 1)
                                          for sid, lv in skills.items()}}
            rebuilt[str(hid)] = node
        if rebuilt:
            hg["hero"] = rebuilt
        form = truth.get("formation") or {}
        if form:
            hg["formation"] = {str(k): {"id": _int(k), "data": dict(v)}
                               for k, v in form.items()}
        # 新号没有皮肤/专武，删掉老号带过来的
        hg.pop("heroSkin", None)
        for hid, node in (hg.get("hero") or {}).items():
            if isinstance(node, dict):
                node.pop("spWeapon", None)

    # 2) 功能：只留初始 29 个
    funcs = truth.get("functions") or {}
    if funcs:
        d.setdefault("function", {})["data"] = {str(k): bool(v)
                                                for k, v in funcs.items()}

    # 2b) ★ 开局取名前置 102（2026-11-25 玩家视角真根因之一）。
    #   解包链：GuideUtil.UnlockOasisMask()（guide 13 step 1351）AVG 播完后
    #   判 `ValidateUnlock(SystemFunctionID_ChangeName=102)` 且改名道具足且
    #   renameCount==0 才 ShowWindow(UserNameCreate=401)；任一不满足则静默
    #   走 selectDescribeModeFunc()，取名页永远不会出现。
    #   102 官方解锁源是 system_open[102].pre_para1={100105}，但
    #   newaccount_truth 的 370 任务里没有 100105（该快照已过命名阶段），
    #   所以 fresh 包必须显式带 102，否则玩家走完 AVG 也看不到取名页。
    #   102 是官方 system_open 里真实存在的功能位，不是新造数据。
    fdata = ((d.get("function") or {}).get("data"))
    if isinstance(fdata, dict):
        fdata.setdefault("102", True)

    # 3) 背包：只留初始 42 个（数值用真值，避免老号中后期余额）
    bp = truth.get("backpack") or {}
    if bp:
        res = d.setdefault("resource", {})
        bpnode = res.setdefault("backpack", {})
        data = {str(k): {"id": _int(k), "count": _int(v.get("count") if isinstance(v, dict) else v),
                         **({"sheet": 3} if str(k) in ("1001", "1002", "1003", "1004", "1007", "1201") else {})}
                for k, v in bp.items()}
        bpnode["data"] = data
        res.pop("currency", None)   # 货币即物品，不留废弃字段

    # 4) 已接任务：换成新号 370 条（acceptedTm 用 createTm + offset 重建）
    born = _int(((d.get("createTm") or {}).get("createTm"))) or _now()
    qs = truth.get("quests") or {}
    if qs:
        received = {}
        for qid, row in qs.items():
            node = {k: v for k, v in row.items() if k != "acceptedOffset"}
            node["acceptedTm"] = born + _int(row.get("acceptedOffset"))
            received[str(qid)] = node
        d.setdefault("questGroup", {})["received"] = received

    # 4b) ★ 开局引导任务 30014（2026-11-25 玩家视角真根因之二）。
    #   解包链：GuideManager.TryTriggerGuide 只遍历 `guideTaskDatas`，
    #   而 AllTaskData:AddTaskData 只有 `guide_id` 非空的任务才进这个表。
    #   fresh 快照的 370 任务里 guide_id 任务 **0 个**（wire 实证），
    #   AVG 30100 又 `story2guide_condition=0` → 剧情播完没有任何引导
    #   可触发 → 玩家直接停在章节页、没有取名页、没有新手教程。
    #   30014 是官方 task.lua 里真实存在的引导任务：type=9,
    #   guide_id=__rt[664]={13,1301}，首步 1321 condition=9(InSectorLevel)
    #   正好在章节页触发 guide 13 → step 1351 UnlockOasisMask() →
    #   AVG cpt00_e_01_05 → 取名页 → step 1302+ 后续教程 → 完成后解锁 903。
    #   ★ 绝不补 30101（special_type=3=QuckEnterExploration）：它会被
    #   FristBattleGuideCtrl:TryStartFirstBattleGuide 拦去教学关，
    #   触发 BattleDungeonManager.lua:93 interfaceData nil 崩溃（已踩过）。
    qr = ((d.get("questGroup") or {}).get("received"))
    if isinstance(qr, dict) and "30014" not in qr:
        qr["30014"] = {"id": 30014, "state": "QuestStateReceived",
                       "acceptedTm": born, "aim": 0}

    # 4c) 玩家进度字段（2026-11-25 玩家视角修复）：官服真·新号 10005 的
    #   userBrief.userBase = {}（newaccount.pcap 实证，脱敏后无该字段）。
    #   此前 fresh 裁剪只清 triggerGuidance，却把老号基线的 chapterIds（21 个
    #   含第 7 章 600071）/ cliLastSecMent / mainQuestSchedule=999999 /
    #   guideSchedule=999999 / sectorExplorationSchedule / renameCount / astPoint
    #   全留在包里 → 客户端 InitSectorChapterUnlockShow(chapterIds) 直接解锁
    #   后期章节，主线选关页显示「NO.07 神质链」而非新号第 1 章 → 玩家看不到
    #   任何新号引导（不是数据没下发，是进度穿透把引导起点冲掉了）。
    #   按官服真值把 userBase 清成空：客户端 userBase 存在但字段全缺时走
    #   lastSectorMentionedId=0 / InitCompleteTriggerGuide({}) 分支 = 真新号。
    #   注意顺序：必须先清空，随后 feature_guide.patch_sync_user_data 才在这块
    #   空 userBase 上回填「已播引导 id」，实现播一条记一条、重登不重播。
    ub = (((d.get("userBrief") or {}).get("userBase")))
    if isinstance(ub, dict):
        ub.clear()

    # 5) 玩家外观计数（uid/name/bornTs 等账号专属字段一律不碰）
    brief = truth.get("brief") or {}
    avatar = (((d.get("userBrief") or {}).get("avatar") or {}).get("biref") or {})
    if brief and avatar:
        for key in ("avatar", "avatarFrame", "backgroudPlate"):
            if key in brief:
                avatar[key] = _int(brief[key])
        stc = (((d.get("userBrief") or {}).get("avatar") or {}).get("stc") or {})
        for key in ("heroNum", "oasisBuildingLevelSum"):
            if key in brief:
                stc[key] = _int(brief[key])

    # 6) 宿舍 / 引导 / 计时：新号初始量
    dorm = truth.get("dorm") or {}
    if dorm:
        d["dormData"] = dict(dorm)
    logic = truth.get("logic") or []
    if logic:
        d.setdefault("logic", {})["logic"] = [{"data": list(r)} for r in logic]
    timing = truth.get("timing") or {}
    if timing:
        d["timingBrief"] = dict(timing)

    # 7) 新号没有的域，删掉老号残留（避免中后期字段穿越到开局）
    for key in ("avg", "monsterAtlas", "record", "rechargeStat"):
        d.pop(key, None)

    # 7b) ★ 主线完成表 —— 2026-11-25 玩家视角「依旧错误」真根因。
    #   官服真·新号 10005 的 quest={}（newaccount_decoded.json 实证），
    #   本服基线 sections.json['10005'] 却带 mainLineQuest 200 条全 True +
    #   mileStoneTask。客户端 PlayerDataCenter.lua:262 把这表读进
    #   AllTaskData.completedMainTaskDic，章节解锁判定链
    #   SectorStageData:IsSctChapterUnlock→IsSectorUnlock→IsStageUnlock
    #   →CheckCondition(CompleteTask) 见主线全通 → 直接打开 NO.07 后期选关页，
    #   新号第 1 章与引导起点全被冲掉。此前清 userBase/30279 都没碰这张表，
    #   所以玩家两次反馈「依旧错误」。
    #   按官服真值把 quest 清成空。玩家真实通关进度由 patch 链后段
    #   progress_replay.patch_sync_user_data_dict 从 progress.json 并回
    #   （新号 progress 为空 → 保持空；真通关后才逐条写回），不清真进度。
    quest = d.get("quest")
    if isinstance(quest, dict):
        quest.pop("mainLineQuest", None)
        quest.pop("mileStoneTask", None)

    # 7c) 其余官服新号没有、老号基线带过来的中后期域（同一份抓包对比确认）：
    #   heroGroup.savingTree（心智树存档）/ favorId（好感已领）、
    #   userBrief.clientRecord（含 actLongIdEnter 老号活动入场记录）。
    #   都是 proto3 可选子消息，官服新号 wire 里不存在，清空对齐真值。
    hg = d.get("heroGroup")
    if isinstance(hg, dict):
        hg.pop("savingTree", None)
        hg.pop("favorId", None)
    wb = d.get("userBrief")
    if isinstance(wb, dict):
        wb.pop("clientRecord", None)
    return d


def patch_achievement_detail(data, store):
    """30502 详情回灌：把账号「已领等级 / 已完成记录」并进基线帧。

    并集语义 —— 绝不把 ``sections.json['30502']`` 里已有的 27 个已领档位
    与 149 条完成记录洗掉，否则重登比基线还少。
    """
    cls = REG.msg_class_by_cmd(30502)
    if cls is None:
        return None
    st = load(store)
    picked = claimed_levels(store)
    fin = finished_records(store)
    if not picked and not fin:
        return None
    try:
        d = _msg_dict(cls, data)
        ach = d.setdefault("data", {})
        lp = ach.setdefault("levelRewradsPicked", {})
        for k in picked:
            lp[str(k)] = True
        qr = ach.setdefault("questFinishedRecords", {})
        for aid, ts in fin.items():
            qr[str(aid)] = str(ts)
        return _serialize(cls, d)
    except Exception as e:
        print("[!] account_progress 30502 回灌失败（保持基线）: %s" % e)
        return None


def patch_sync_user_data(data, store):
    """10005 回灌：账号级等级/经验覆盖 + 可选渐进解锁裁剪。

    挂在 ``_apply_patches`` 末尾（在 UnlockInjector 全解锁注入之后），
    因此 mode=all 时本函数几乎不动包；只有账号显式写了覆盖值才改写。
    """
    cls = REG.msg_class_by_cmd(10005)
    if cls is None:
        return None
    st = load(store)
    pl = st.get("player") or {}
    un = st.get("unlock") or {}
    if not pl and un.get("mode") != "progressive" and not st.get("fresh"):
        return None
    try:
        d = _msg_dict(cls, data)
        # 真·新号：全量裁成官服新号开局（账号级开关）。
        #
        # 路线 B（2026-11-25）职责重定位：新号底子已在**建号时**由
        # account_preset.seed_fresh_sections 裁进 sections.json，且 UnlockInjector
        # 对 fresh 整体停手 —— 新号的正确性不再依赖本层。这里的 apply 降级为
        # 「幂等兜底」：
        #   * 落盘已裁的账号：apply_fresh_to_dict 二次作用等价（检查实证
        #     seeded==re-crop），本层纯 no-op，只多一次序列化；
        #   * 存量未裁的 fresh 账号（如路线 B 之前建号、sections 仍是 93 角色）：
        #     本层仍把它们裁回新号，避免升级后退回老号 —— 这是保留它的唯一理由。
        # 判断依据可通过 _trace_layer 的 account_progress 层 diff 观察：新账号
        # 该层输入输出字节一致（no-op），存量账号才有差异。
        if st.get("fresh"):
            truth = fresh_truth()
            if truth:
                d = apply_fresh_to_dict(d, truth)
                # 动态回灌（不可落盘静态化，与裁剪职责正交，路线 B 明确保留）：
                # 真·新号引导完成状态回填 —— 把 write/guide.json 已播的引导 id
                # 标进 userBase.triggerGuidance，实现「播一条记一条、重登不重播」。
                # 只在 fresh 分支做——非 fresh 老账号保持 nc_state 全量 true
                # 静默兜底（UX-15），绝不把卡死引回来。
                try:
                    import feature_guide as FG
                    FG.patch_sync_user_data(d, store, fresh=True)
                except Exception as e:
                    print("[!] 引导状态回填失败（保持裁剪包）: %s" % e)
                return _serialize(cls, d)
            # 真值模板缺失 = fail-open（保持原包，绝不裁成空壳）
            return None
        if pl:
            biref = (d.setdefault("userBrief", {})
                      .setdefault("avatar", {})
                      .setdefault("biref", {}))
            if "lv" in pl:
                biref["lv"] = _int(pl["lv"])
            if "exp" in pl:
                biref["exp"] = _int(pl["exp"])
        if un.get("mode") == "progressive":
            for cat, (parent, child) in UNLOCK_MAPS.items():
                allowed = set(un.get(cat) or [])
                if not allowed:
                    continue                      # 空集合 = 该类不裁剪
                node = d.get(parent)
                if not isinstance(node, dict):
                    continue
                cur = node.get(child)
                if not isinstance(cur, dict):
                    continue
                kept = {k: v for k, v in cur.items() if str(k) in allowed}
                if kept:                          # 裁成空会打坏客户端，宁可不裁
                    node[child] = kept
        return _serialize(cls, d)
    except Exception as e:
        print("[!] account_progress 10005 回灌失败（保持原包）: %s" % e)
        return None


def patch(sc_cmd, data, store):
    """给 ``_apply_patches`` 用的唯一分派入口；不认识的 cmd 返回 None。"""
    if store is None:
        return None
    if sc_cmd == 30502:
        return patch_achievement_detail(data, store)
    if sc_cmd == 10005:
        return patch_sync_user_data(data, store)
    return None
