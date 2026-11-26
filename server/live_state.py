#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 · 玩家实时状态（关卡进度 / 背包货币 / 密钥体力）。

## 为什么需要这一层

前面几轮把「读」修通了：登录、大厅、活动、抽卡、探索都能跑。但所有**产出**
都无处安放 —— 打完关卡进度不回写、抽到的东西不进背包、密钥永远是 0/250。
本模块就是那个「安放处」，并把状态**覆盖回任意下行 SC**。

## 与 write_handlers 的分工（别混）

    write_handlers：CS 上行 → 落盘 + 造一条应答（写类请求专用）
    live_state   ：落盘状态 → 覆盖到下行 SC（读类/P3 静态分片也带上）+ 增量推送帧

这样即便某条 SC 走的是 `sections.json` 静态分片，也能带出真实进度/背包/密钥，
不用去改每一个 SC 的构造代码。

## 落点（账号级 write 目录，与 WriteHandlers 同一个 base）

    sector_stage.json  {"stages": {"<sid>": {"state": 1, "passAt": ts}},
                        "current": <sid>, "maxStageId": n}
    resource.json      {"currency": {"<cid>": n},
                        "backpack": {"<iid>": {"id":.., "count":.., "sheet":..}},
                        "deleted": [<iid>...]}
    stm.json           {"value": n, "recoveTm": ts, "speed": s, "updated": ts}

## 覆盖目标（PATCH_CMDS）

`PATCH_CMDS` 是本层**声明**要覆盖的下行 SC，但「声明」不等于「本层重建」。
`patch()` 里真正有重建分支的只有 A 组；B 组是没有任何分支的纯声明（表比现实
乐观，2026-11-22 盘出，由 `对应检查` 的 A8 闸门
守着）；C 组由别的层覆盖。**删 B 组任何一条之前先读这张表** —— 它们不是死代码，
是「这一帧目前不需要本层回灌」的显式记录。

### A. 本层重建（`patch()` 里有 `sc_cmd == <cmd>` 分支）

| cmd | SC | 覆盖内容 | 分支 |
|---|---|---|---|
| 10005 | SC_SyncUserData | 背包（resource 整块）+ 背包[1007] = 密钥数量 | `_overlay_resource` + `_overlay_stm_item` |
| 30279 | SC_SECTOR_Detail | data[sid]=Completed、records[sid].passAt（stages 为空时不产出） | `_overlay_stages` |
| 30302 | SC_EXPLORATION_Start | 进图扣减后的密钥（backpack.updates[1007] + autoRg.startTm），且**本层独占 syncUpdateDiff**（见 `DIFF_OWNER_CMDS`） | `_overlay_stm_start` |
| 30932 | SC_EFFECTOR_ResourceGenerator | autoResData[1007].startTm / frag | `_overlay_stm_arg` |

### B. 声明覆盖但本层不重建（= 常量 `PATCH_DECLARED_ONLY`，A8 闸门守着）

| cmd | SC | 为什么不重建 |
|---|---|---|
| 30310 | SC_EXPLORATION_Settle | 官服该帧不携带需要回灌的账号态；将来若要回灌 stm 必须在此实现分支 |
| 30324 | SC_EXPLORATION_BATTLE_Settle | 同上；该帧的 diff 由探索链路自构并已登记 `DIFF_KEEP_CMDS`，不归本层 |
| 35306 | SC_MainInterface_Detail | 由 `nc_time_patch._patch_main_preset` 覆盖（`nc_login.py:157-161`），只是不在这张网里 |

### C. 一个字段一个拥有者（`DIFF_OWNER_CMDS`）

这些 cmd 的 `syncUpdateDiff` 由本层**完整重建**，`_apply_patches` 的通用
clear_diff 必须让路；声明了却没有重建分支 = 空头支票，A4 闸门会红。

## 密钥为什么不是「一个数字」

客户端 `Game.PlayerData.StaminaData` 取的是
`allEffectorData.AutoResourceGeneratorDic[1007]:GetCurrentNum()`，而
`Game.Effector.Data.AutoResourceGeneratorData` 的算法是：

    num = 背包[1007].数量 + floor((frag + (now - startTm) * genSpeed) / 100000)

再按 `playerBonus:GetWarehouseCapcity(1007)`（玩家 bonus 下发的 250）截断。
所以只改背包数量没用：基线里 `startTm` 还是 2024 年的老时间，interval 几千万秒，
客户端一算就顶满，界面永远 250/250。每次下发都必须把 startTm 刷成「现在」。

`syncUpdateDiff.userBase.stm` 与专用推送 10006（SC_SyncUserBaseDiff）实测对大厅
密钥**完全没有影响**，已弃用 —— 别被 cmd 名 `SC_SyncUserBaseDiff` 骗了。

## 诚实边界

- 只记录「本服务端确实观察到的事实」，不推测官方数值；
- **密钥单关消耗 5 / 每 300 秒回 1 点是本地约定**（config.live.stm_cost /
  stm_speed）；上限 250 与客户端一致（由玩家 bonus 的 ResourceLimit 下发，
  服务端不生成它，只是照着这个上限截断）；
- 掉落物品 id 来自本地演算表（`calc/`），非官方掉落表；
- 关卡状态枚举取自 proto（`DungeonStageState`）：0 None / 1 Completed / 2 Picked，
  这里只写 1（通关未领奖），与录制基线的 2（已领奖）区分。
"""
import functools
import json
import os
import time

import ledger
import state_journal
from nc_registry import REG
import first_clear  # noqa: E402  (P0-05 跨链共享首通去重)


def _locked(fn):
    """P3：让资源三出口的「改内存 → 落盘 → 记账」整体在同一把锁内。

    用装饰器而不是重写三个方法体，是为了保持原有逻辑逐字不变（这三条
    是 P0 确认的唯一资源变动出口，任何改写都可能破坏 req/delta 夹取语义）。
    ``ledger.STATE_LOCK`` 是 RLock，内部再调 ``_save`` / ``_ledger`` 可重入。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with ledger.STATE_LOCK:
            return fn(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------- 常量
STATE_NONE = 0
STATE_COMPLETED = 1

# 会被覆盖状态的下行 SC
PATCH_CMDS = {
    10005,      # SC_SyncUserData（登录全量：背包含密钥物品 1007）
    30279,      # SC_SECTOR_Detail（关卡列表 / 进度）
    30302,      # SC_EXPLORATION_Start（进图：扣密钥 + 刷 ARG 计时起点）
    30310,      # SC_EXPLORATION_Settle
    30324,      # SC_EXPLORATION_BATTLE_Settle
    30932,      # SC_EFFECTOR_ResourceGenerator（登录：密钥自动恢复计时器）
    35306,      # SC_MainInterface_Detail（大厅）
}

# `PATCH_CMDS` 中「声明覆盖、但本层 `patch()` 不重建」的条目（2026-11-22 盘出）。
#
# 它们不是死代码：这张表回答「这一帧为什么不需要本层回灌」。**加进来必须写
# 理由，删掉也必须写理由** —— 理由写空的条目在 A8 闸门里算「没理由」。
# `对应检查` 的 A8 断言（静态，不看运行时行为）：
#     PATCH_CMDS - (patch() 里实际的 sc_cmd == <int> 分支) == set(PATCH_DECLARED_ONLY)
#     PATCH_DECLARED_ONLY ∩ implemented == ∅
# 任何一边多出一条就 FAIL：新增一条 PATCH_CMDS 却忘了实现分支会红，
# 实现了/删掉了分支却忘了同步这张表也会红。
PATCH_DECLARED_ONLY = {
    30310: "探索结算：官服该帧不携带需要回灌的账号态；"
           "将来要回灌 stm 必须在此实现分支",
    30324: "战斗结算：同上；该帧 diff 由探索链路自构并已登记 DIFF_KEEP_CMDS，"
           "不归本层",
    35306: "主界面详情：由 nc_time_patch._patch_main_preset 覆盖"
           "（nc_login.py:157-161），只是不在这张网里",
}

# syncUpdateDiff **由本层独自拥有**的下行 SC：clear_diff 必须让路。
# 一个字段一个拥有者 —— 否则就是「补丁套补丁」（前一层白干，后一层才是真值）。
DIFF_OWNER_CMDS = {30302}

DEFAULT_STM_MAX = 250
DEFAULT_STM_COST = 5
DEFAULT_STM_SPEED = 300          # 秒/点（本地约定，非官方）
STM_SHEET = 3                    # 密钥物品的 sheet（官方抓包 10005/30302 里都是 3）
STM_ITEM_ID = 1007               # ConstGlobalItem.SKey —— 密钥就是背包物品 1007

# 未注入账号目录时是否允许写默认账号（详见 __init__ 里的注释）。
# 默认禁止：静默回落是「两份真值」的入口，必须显式承认。
ALLOW_DEFAULT_WRITE_ENV = "NC_ALLOW_DEFAULT_WRITE"


def _now():
    return int(time.time())


class LiveState:
    """玩家可变状态的唯一写入口 + 下行覆盖层。"""

    def __init__(self, base=None, sections_path=None, cfg=None, verbose=True):
        # 余额唯一根目录：必须与 FeatureStore / state_journal 用同一个默认值。
        # 历史上这里写死 server/state/write（单租户遗留），而 state_journal 的
        # 默认是 saves/default/write —— 同一个请求的两笔账被劈到两个目录，
        # 真机上表现为「账本只有 1.7%，且资源记录落在全局目录里」。
        # 统一走 state_journal.default_write_dir()，一处定义、两处复用。
        #
        # 2026-11-19：**回落分支从「打印一句」改成「拒绝写入」**。
        # 原来缺 write_base 时会静默落到 default 账号目录，表现是同一个语义
        # 有两份 resource.json / ledger.jsonl，而且门禁跑一遍就把 default 账号
        # 的账本灌成 9.5MB（26600 行全是自检产生的差分）。静默回落等于把
        # 「工具忘了注入目录」这个 bug 变成数据损坏，所以这里必须硬失败：
        #   - 生产：nc_server 一律传 ac.write_dir，不会走到 else。
        #   - 自检/临时脚本：显式传 base（检查工具）。
        #   - 确实要写 default 账号（人工排查）：设 NC_ALLOW_DEFAULT_WRITE=1，
        #     这时会额外打印，且调用方在账本里能看到来源。
        if base:
            self.dir = base
        elif os.environ.get(ALLOW_DEFAULT_WRITE_ENV) == "1":
            self.dir = state_journal.default_write_dir()
            print("[!] LiveState 按 %s=1 显式写入默认账号 %s"
                  "（生产路径必须由 Dispatcher 传 write_base）"
                  % (ALLOW_DEFAULT_WRITE_ENV, self.dir))
        else:
            raise RuntimeError(
                "LiveState 未注入账号目录：拒绝静默写入默认账号 %s。"
                "生产由 nc_server 传 write_base=ac.write_dir；自检请用 "
                "临时写入工具 传 base；确需写默认账号请设 %s=1。"
                % (state_journal.default_write_dir(), ALLOW_DEFAULT_WRITE_ENV))
        os.makedirs(self.dir, exist_ok=True)
        # 可追溯性账本：与 resource.json 同目录，随账号目录天然隔离
        self.ledger_path = os.path.join(self.dir, "ledger.jsonl")
        self.sections_path = sections_path
        self.verbose = verbose
        live = (cfg or {}).get("live") or {}
        self.stm_max = int(live.get("stm_max", DEFAULT_STM_MAX))
        self.stm_cost = int(live.get("stm_cost", DEFAULT_STM_COST))
        self.stm_speed = int(live.get("stm_speed", DEFAULT_STM_SPEED))
        self.stm_enabled = bool(live.get("stm", True))
        self.push_diff = bool(live.get("push_diff", True))
        # 启动补给：离线单人环境里没有活动/商店产出，抽卡券这类「必须有才能操作」
        # 的消耗品会一直卡在 0（客户端按钮本地判定 GetItemCount，服务端管不了）。
        # 这里按 config.live.starter_items 幂等补到下限，只补不扣。
        self.starter_items = live.get("starter_items") or {}
        self._stages = None
        self._res = None
        self._stm = None
        self._lottery = None
        self._baseline = None
        self._ensure_starter()

    def _ensure_starter(self):
        """把 config.live.starter_items 里的物品补到配置下限 —— **只补一次**。

        必须是「一次性」的：抽卡会扣券，若每次启动都补回下限，券就永远用不完，
        「扣券」这件事等于没做（真机上表现为抽 10 连后券数纹丝不动）。发放过就
        记在 resource.json 的 `_starter_done` 里，之后不再补。
        """
        if not self.starter_items:
            return
        done = self.res.get("_starter_done") or []
        before_done = list(done)
        done_set = set(str(x) for x in done)
        changed = []
        for k, n in self.starter_items.items():
            if str(k) in done_set:
                continue
            try:
                iid, want = int(k), int(n)
            except Exception:
                continue
            cur = self.backpack_count(iid)
            if cur < want:
                self.add_item(iid, want - cur)
                changed.append("%d:%d→%d" % (iid, cur, want))
            done_set.add(str(k))
        if changed or len(done_set) != len(done):
            after_done = sorted(done_set)
            self.res["_starter_done"] = after_done
            self._save("resource", self.res)
            self._state_change("resource", {"_starter_done": before_done},
                               {"_starter_done": after_done},
                               reason_hint="startup_starter",
                               scope="_starter_done")
        if changed and self.verbose:
            print("[*] 启动补给已发放（一次性，本地约定，非官方产出）: "
                  + ", ".join(changed))

    # ------------------------------------------------------------ 存储
    def _path(self, name):
        return os.path.join(self.dir, name + ".json")

    def _load(self, name, default):
        try:
            with open(self._path(name), "r", encoding="utf-8") as f:
                d = json.load(f)
                return d if isinstance(d, dict) else default
        except Exception:
            return default

    def _save(self, name, d):
        p = self._path(name)
        # P3：与 FeatureStore / state_journal / 账本共用一把可重入锁；
        # 写前登记字节快照，请求异常时由事务还原。
        with ledger.STATE_LOCK:
            ledger.note_file(p)
            try:
                with open(p + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=1)
                os.replace(p + ".tmp", p)
            except Exception as e:
                print("[!] live_state 落盘失败 %s: %s" % (name, e))

    def _ledger(self, kind, **fields):
        """记一笔状态差分。req/cmd 由 ledger.begin() 的线程上下文自动带上。"""
        return ledger.write(self.ledger_path, kind, **fields)

    def _state_change(self, domain, before, after, reason_hint="state_change",
                      **extra):
        """非资源类状态变动的统一记账出口（P0 统一状态总线）。

        为什么不是给 ``_save`` 直接挂钩：``add_item/add_currency/spend_stm``
        已有带 req 夹取语义的专用账本，若再挂一层会「一次变动两条记录」，
        破坏 ``检查脚本`` 锁死的一对一契约。所以这里由各业务分支
        显式给出「紧凑摘要」的 before/after（不塞 map_json 这类大对象）。
        """
        try:
            return state_journal.record(
                self.ledger_path, domain, before, after,
                reason_hint=reason_hint, **extra)
        except Exception as e:      # 审计绝不能反过来打断业务
            print("[!] 状态总线记账失败 %s: %s" % (domain, e))
            return None

    @property
    def lottery(self):
        """抽卡累计 / 当日次数，落盘 lottery.json（官服 30052/30054 的
        syncUpdateDiff.lottery.update 形状，数值由本地状态派生）。"""
        if self._lottery is None:
            self._lottery = self._load("lottery", {"pools": {}, "records": []})
            self._lottery.setdefault("pools", {})
            self._lottery.setdefault("records", [])
        return self._lottery

    def add_draw_record(self, pool_id, elems, ts=None):
        """追加一条抽卡记录（per-draw），落盘 lottery.json 的 records。

        `elems` 同 `_attach_rewards`：[{item, num}, ...]。本地没有官服的
        账号历史记录服务，这里只保存本地生成的抽卡流水（上限 50 条，最新的在前），
        供 30059 detail 的 `records` 字段回显，满足「抽卡记录」离线持久化。
        """
        if self._lottery is None:
            self.lottery   # 触发加载
        recs = self._lottery.setdefault("records", [])
        before = {"count": len(recs),
                  "head": dict(recs[0]) if recs else None}
        now = int(ts if ts is not None else _now())
        for e in (elems or []):
            iid = int(e.get("item") or 0)
            if iid <= 0:
                continue
            recs.insert(0, {
                "ts": str(now),
                "poolId": int(pool_id),
                "itemId": iid,
                "way": 2,
                "transform": False,
            })
        # 上限保护：只留最近 50 条
        if len(recs) > 50:
            recs[:] = recs[:50]
        self._save("lottery", self._lottery)
        self._state_change("lottery", before,
                           {"count": len(recs),
                            "head": dict(recs[0]) if recs else None},
                           reason_hint="lottery_record", scope="records",
                           pool=int(pool_id))
        return recs

    def add_draw(self, pool_id, count):
        """记一次抽卡并返回官服形状的 LotteryStatistic dict。

        官服实采：update[poolId] = {total, dayNum{tm,times}, norUp, pt,
        poolId, pickBig, custom}；dayNum.tm 是当日 0 点的 Unix 秒。
        本地没有保底/UP 统计，norUp/pt/pickBig 一律本地约定值 0。
        """
        pools = self.lottery["pools"]
        key = str(int(pool_id))
        rec = pools.get(key) or {"total": 0, "day_tm": 0, "day_times": 0}
        before = dict(rec)
        now = _now()
        day0 = (now // 86400) * 86400
        if int(rec.get("day_tm") or 0) != day0:
            rec["day_tm"] = day0
            rec["day_times"] = 0
        rec["total"] = int(rec.get("total") or 0) + int(count)
        rec["day_times"] = int(rec.get("day_times") or 0) + int(count)
        pools[key] = rec
        self._save("lottery", self.lottery)
        self._state_change("lottery", before, dict(rec),
                           reason_hint="lottery_draw",
                           scope="pools.%s" % key, pool=int(pool_id),
                           count=int(count))
        return {
            "total": rec["total"],
            "dayNum": {"tm": str(day0), "times": rec["day_times"]},
            "norUp": 0,
            "pt": 0,
            "poolId": 0,
            "pickBig": False,
        }

    @property
    def stages(self):
        if self._stages is None:
            self._stages = self._load("sector_stage", {"stages": {}})
            self._stages.setdefault("stages", {})
        return self._stages

    @property
    def res(self):
        if self._res is None:
            self._res = self._load("resource", {})
            self._migrate_currency(self._res)
            self._res.setdefault("backpack", {})
            self._res.setdefault("deleted", [])
        return self._res

    def _migrate_currency(self, res):
        """把历史 `currency` 字段折进背包，之后不再保留该字段。

        背景（2026-11-19 收口「同一语义两份真值」）：
          * 客户端 `PlayerDataCenter` 只有 `GetItemCount`，**没有**任何货币读取
            函数；登录包 10005 的 `resource` 也只有 `backpack`，没有 `currency`。
            也就是说货币在协议层就是物品（1001/1002/1003/1020/1068… 都带 sheet），
            `resource.currency` 是本地臆造的第二份真值。
          * 历史代码 `res.setdefault("currency", {})` 会在每个 resource.json 里
            钉下一个空对象，看着像「货币配置好了」，实际永远是 `{}`；同时
            `add_currency()` 又能往里写数，于是同一笔货币可能记在两个地方。
        """
        if not isinstance(res, dict):
            return
        cur = res.get("currency")
        if isinstance(cur, dict) and cur:
            bp = res.setdefault("backpack", {})
            for k, v in cur.items():
                key = str(k)
                try:
                    n = int(v or 0)
                except Exception:
                    continue
                if n <= 0:
                    continue
                slot = bp.get(key)
                if isinstance(slot, dict):
                    if int(slot.get("count") or 0) <= 0:
                        slot["count"] = n
                else:
                    bp[key] = {"id": int(key), "count": n}
            print("[*] resource.currency 已折入背包（%d 项，货币即物品）" % len(cur))
        if "currency" in res:
            res.pop("currency", None)

    @property
    def stm(self):
        if self._stm is None:
            self._stm = self._load("stm", {})
            # 首次运行：直接给满（离线单机不卖体力，给 0 只会让玩家第一步就卡住）
            if "value" not in self._stm:
                self._stm = {"value": self.stm_max, "recoveTm": 0,
                             "speed": self.stm_speed, "updated": _now()}
                self._save("stm", self._stm)
                self._state_change("stm", {}, dict(self._stm),
                                   reason_hint="stm_init", scope="init",
                                   initial=True)
        return self._stm

    # ------------------------------------------------------------ 基线（sections.json 10005）
    def baseline_resource(self):
        """登录基线里的 resource（用来给「首次触及」的物品做种子，避免覆盖掉原有数量）。"""
        if self._baseline is not None:
            return self._baseline
        self._baseline = {"backpack": {}, "currency": {}}
        try:
            with open(self.sections_path, "r", encoding="utf-8") as f:
                sec = json.load(f)
            fr = (sec.get("10005") or {}).get("frames") or [{}]
            r = (fr[0] or {}).get("resource") or {}
            self._baseline["backpack"] = {
                str(k): dict(v) for k, v in (r.get("backpack", {}) or {}).get("data", {}).items()}
            self._baseline["currency"] = dict(r.get("currency") or {})
            # 录制里货币在 30012 分片（登录后补推的资源同步）
            cur12 = ((sec.get("30012") or {}).get("frames") or [{}])[0]
            for k, v in ((cur12.get("currency") or {}).get("data") or {}).items():
                self._baseline["currency"].setdefault(str(k), v)
        except Exception:
            pass
        return self._baseline

    # ------------------------------------------------------------ 关卡进度
    def begin_stage(self, stage_id):
        """进图：记录当前关卡 + 扣密钥。返回扣完后的密钥值。"""
        sid = int(stage_id or 0)
        if sid > 0:
            before_current = self.stages.get("current")
            self.stages["current"] = sid
            self._save("sector_stage", self.stages)
            self._state_change("sector_stage", {"current": before_current},
                               {"current": sid}, reason_hint="stage_begin",
                               scope="current", stage=sid)
        if self.stm_enabled:
            v = self.spend_stm(self.stm_cost)
            if self.verbose:
                print("[*] 进图 stage=%s 扣密钥 %d -> %d/%d"
                      % (sid, self.stm_cost, v, self.stm_max))
            return v
        return self.stm_value()

    def current_stage(self):
        return int(self.stages.get("current") or 0)

    def mark_cleared(self, stage_id, tm=None, state=STATE_COMPLETED):
        """写通关位。返回 {"new": bool, "stage": sid, "rewards": [(iid,num)]}。

        `new` 仍只表示 **sector_stage 的新通关**（与共享首通域无关）；`rewards`
        则必须经过共享 helper：共享域判定非首通时 rewards 恒为空，绝不跨链双发。
        """
        sid = int(stage_id or 0)
        out = {"new": False, "stage": sid, "rewards": []}
        if sid <= 0:
            return out
        key = str(sid)
        cur = self.stages["stages"].get(key) or {}
        # P0-05：必须在**写 sector_stage 之前**问共享首通域 ——
        # first_clear.claim 会把已有通关位当旧数据 seed，先写再问会把本次刚写的
        # 关卡误判成「旧数据」→ 永远不发首通。判定失败按非首通处理（宁可少发）。
        try:
            shared_first = first_clear.claim(self.dir, sid, source="settle:30323")
        except Exception as e:
            print("[!] 30323 共享首通判定失败（按非首通处理，避免双发）: %s" % e)
            shared_first = False
        # 已通关（含已领奖 state=2）不降级、不重复发奖
        if cur and int(cur.get("state") or 0) >= int(state):
            before = dict(cur)
            self.stages["stages"][key].setdefault("passAt", int(tm or _now()))
            after = dict(self.stages["stages"][key])
            self._save("sector_stage", self.stages)
            self._state_change("sector_stage", before, after,
                               reason_hint="stage_cleared_noop",
                               scope="stages.%s" % key, stage=sid)
            return out
        before = dict(cur)
        entry = {"state": int(state), "passAt": int(tm or _now())}
        self.stages["stages"][key] = entry
        mx = int(self.stages.get("maxStageId") or 0)
        if sid > mx:
            self.stages["maxStageId"] = sid
        self._save("sector_stage", self.stages)
        self._state_change("sector_stage", before, dict(entry),
                           reason_hint="stage_cleared",
                           scope="stages.%s" % key, stage=sid,
                           max_stage_before=mx,
                           max_stage_after=int(self.stages.get("maxStageId") or 0))
        pairs = []
        if shared_first:
            pairs = self._first_clear_rewards(sid)
            if pairs:
                self.add_items(pairs)
        out.update({"new": True, "rewards": pairs})
        if self.verbose:
            print("[*] 关卡通关 stage=%d（累计 %d 关）首通奖励 %s"
                  % (sid, len(self.stages["stages"]),
                     ",".join("%d×%d" % p for p in pairs) or "无配置"))
        return out

    @staticmethod
    def _first_clear_rewards(stage_id):
        try:
            import stage_rewards
            return stage_rewards.first_clear_rewards(stage_id)
        except Exception as e:
            print("[!] 首通奖励查询失败 stage=%s: %s" % (stage_id, e))
            return []

    def on_battle_settle(self, payload):
        """30323 CS_EXPLORATION_BATTLE_Settle：win=True 就把**当前探索的关卡**记通关。

        ⚠️ 上行不带关卡 id（只有 position / 各怪血量），关卡 id 来自 30301 的
        dungeonId（见 begin_stage）。若服务端中途重启丢了 current，则不写进度，
        只记日志 —— 宁可不记，也不要记错关卡。

        返回 mark_cleared 的结果 dict；非胜利/无关卡返回 None。
        """
        win = False
        try:
            cls = REG.msg_class("proto_csmsg.CS_EXPLORATION_BATTLE_Settle")
            m = cls()
            m.ParseFromString(payload)
            win = bool(getattr(m, "win", False))
        except Exception as e:
            print("[!] 战斗结算上行解析失败: %s" % e)
            return None
        sid = self.current_stage()
        if not win:
            if self.verbose:
                print("[*] 战斗失败/未胜（stage=%s），不写进度" % (sid or "?"))
            return None
        if sid <= 0:
            print("[!] 战斗胜利但没有当前关卡（30301 未记录 dungeonId），跳过进度写入")
            return None
        return self.mark_cleared(sid)


    # ------------------------------------------------------------ 背包 / 货币
    @staticmethod
    def _as_int(k):
        try:
            return int(k)
        except Exception:
            return 0

    @_locked
    def add_item(self, item_id, num, sheet=None, reason=None):
        iid = int(item_id or 0)
        n = int(num or 0)
        if iid <= 0 or n == 0:
            return None
        bp = self.res["backpack"]
        key = str(iid)
        if key not in bp:
            base = self.baseline_resource()["backpack"].get(key) or {}
            bp[key] = {"id": iid,
                       "count": int(base.get("count") or 0),
                       "sheet": int(base.get("sheet") or (sheet or 0))}
        before = int(bp[key].get("count") or 0)
        after = before + n
        if after < 0:
            after = 0                       # 扣成负数夹到 0（离线不卡玩家）
        bp[key]["count"] = after
        if sheet is not None and not bp[key].get("sheet"):
            bp[key]["sheet"] = int(sheet or 0)
        self._save("resource", self.res)
        # 可追溯：req 是请求值，delta 是实际生效值，两者不同即说明被夹过
        self._ledger("resource_item", item=iid, before=before, after=after,
                     delta=after - before, req=n,
                     sheet=int(bp[key].get("sheet") or 0),
                     reason=reason or ledger.reason_from_ctx())
        return bp[key]

    def add_items(self, pairs, reason=None):
        """pairs: [(itemId, num), ...] 或 {id: num}。返回受影响的 id 列表。"""
        items = pairs.items() if isinstance(pairs, dict) else pairs
        touched = []
        for iid, n in items:
            r = self.add_item(iid, n, reason=reason)
            if r:
                touched.append(int(iid))
        return touched

    @_locked
    def add_currency(self, cid, num, reason=None):
        """货币发放 —— **等价于发对应 itemId 的物品**（单一真值 = 背包）。

        见 `_migrate_currency()`：客户端没有货币读取函数，货币就是 itemId 物品。
        `resource.currency` 这条独立通道已废弃，这里保留函数名只为兼容旧调用点，
        内部一律走 `add_item()`，账本记 `resource_item`（与真实读取路径一致）。
        """
        c = int(cid or 0)
        n = int(num or 0)
        if c <= 0 or n == 0:
            return None
        return self.add_item(c, n, reason=reason)

    def backpack_count(self, item_id):
        base = self.baseline_resource()["backpack"].get(str(item_id)) or {}
        v = (self.res["backpack"].get(str(item_id)) or {}).get("count")
        return int(v if v is not None else (base.get("count") or 0))

    # ------------------------------------------------------------ 密钥（体力）
    def stm_value(self):
        """按时间恢复后的当前密钥值（不落盘，纯计算）。"""
        s = self.stm
        v = int(s.get("value") or 0)
        if not self.stm_enabled:
            return self.stm_max
        if v >= self.stm_max:
            return self.stm_max
        rt = int(s.get("recoveTm") or 0)
        speed = int(s.get("speed") or self.stm_speed) or self.stm_speed
        now = _now()
        if rt <= 0:
            return v                       # 还没开始计时（视为刚扣完，稍后补）
        if now < rt:
            return v
        gain = (now - rt) // speed
        if gain <= 0:
            return v
        before = {"value": v, "recoveTm": rt,
                  "updated": int(s.get("updated") or 0)}
        new_v = min(self.stm_max, v + int(gain))
        s["recoveTm"] = 0 if new_v >= self.stm_max else rt + int(gain) * speed
        s["value"] = new_v
        s["updated"] = now
        self._save("stm", s)
        self._state_change("stm", before,
                           {"value": new_v, "recoveTm": s["recoveTm"],
                            "updated": now},
                           reason_hint="stm_recover", scope="recover",
                           gain=int(gain))
        return new_v

    @_locked
    def spend_stm(self, n, reason=None):
        """扣密钥；不足时扣到 0（离线单机不拦进图，避免卡死玩家）。返回扣后值。

        reason 缺省时按当前请求名推导（如 CS_BATTLE_Start → battle_start），
        否则账本里只剩一个笼统的 "spend"，看不出是哪条链路扣的。
        """
        n = int(n or 0)
        v = self.stm_value()
        if n <= 0:
            return v
        left = max(0, v - n)
        s = self.stm
        if v >= self.stm_max and left < self.stm_max:
            # 从满值开始掉 → 启动恢复计时
            s["recoveTm"] = _now() + int(s.get("speed") or self.stm_speed)
        s["value"] = left
        s["updated"] = _now()
        self._save("stm", s)
        # 周期任务 15002/15012/15019/15020：扣密钥是服务端真实事件。
        # 这里只扇出 provider 样板，不改门控；失败不能阻断进图。
        # 必须先扇出再写 stm 账本：账本"最后一行即本次扣减"的既有契约不能破。
        try:
            import cycle_truth
            cycle_truth.on_key_spent(
                self.dir, v - left, before=v, after=left,
                reason=reason or ledger.reason_from_ctx("spend"))
        except Exception as e:
            print("[!] cycle_truth 密钥扇出跳过: %s" % e)
        self._ledger("stm", key="stm", before=v, after=left,
                     delta=left - v, req=n,
                     reason=reason or ledger.reason_from_ctx("spend"))
        return left

    # ------------------------------------------------------------ 下行覆盖
    def owns_diff(self, sc_cmd):
        """该 cmd 的 ``syncUpdateDiff`` 由本层**完整重建**（先清空再构造）。

        分层契约（2026-11-20，缺口 3）：一个字段只能有一个拥有者。
        30302 的 diff 以前是「clear_diff 先抹掉、live_state 再手拼一个」——
        两层改同一字段，后写的赢，前一层纯属白干（报告里
        ``patch_layers_report.py`` 的「按字段」一节能看到这条）。
        现在改成：本层声明拥有 → clear_diff 跳过 → 本层自己 ``ClearField``
        再构造，且异常/未就绪时由 ``_apply_patches`` 兜底清一次。
        """
        return sc_cmd in DIFF_OWNER_CMDS

    def patch(self, sc_cmd, data):
        """把落盘状态覆盖到下行 SC 字节上；无需改动返回 None。

        注意：`b""` 是**合法输入**（proto 空消息兜底路径），不能当"没有数据"跳过 ——
        30302 就是空壳应答，密钥扣减正是要在它上面补出来。
        """
        if data is None or sc_cmd not in PATCH_CMDS:
            return None
        try:
            cls = REG.msg_class_by_cmd(sc_cmd)
        except Exception:
            cls = None
        if cls is None:
            return None
        try:
            m = cls()
            m.ParseFromString(data)
        except Exception:
            return None
        changed = False
        try:
            if sc_cmd == 10005:
                changed |= self._overlay_resource(m)
                changed |= self._overlay_stm_item(m)
            elif sc_cmd == 30279:
                changed |= self._overlay_stages(m)
            elif sc_cmd == 30932:
                changed |= self._overlay_stm_arg(m)
            elif sc_cmd == 30302:
                changed |= self._overlay_stm_start(m)
        except Exception as e:
            print("[!] live_state 覆盖失败 cmd=%s: %s" % (sc_cmd, e))
            return None
        if not changed:
            return None
        try:
            return m.SerializeToString()
        except Exception:
            return None

    def _overlay_resource(self, m):
        """10005：把背包叠加到 resource 块上（只覆盖我们管过的 id）。

        不再叠 `resource.currency`：货币即物品，已在 backpack 里；官方录制帧
        里本来也没有 currency 段，写进去只是自造字段。
        """
        if "resource" not in m.DESCRIPTOR.fields_by_name:
            return False
        bp = self.res["backpack"]
        deleted = self.res["deleted"]
        if not bp and not deleted:
            return False
        res = m.resource
        for k, v in bp.items():
            item = res.backpack.data[int(k)]
            item.id = int(v.get("id") or k)
            item.count = int(v.get("count") or 0)
            if v.get("sheet"):
                item.sheet = int(v["sheet"])
        for k in deleted:
            try:
                del res.backpack.data[int(k)]
            except Exception:
                pass
        return True

    def _overlay_stages(self, m):
        """30279：data[sid]=Completed + records[sid].passAt。

        truth-ownership-migration：读点从「sector_stage 单源」迁到
        「progress 优先 + sector_stage 兼容」。progress.json 的
        ``stage.cleared:*`` 现在是通关事实的真相源（写点唯一收敛在
        progress_stage.record_clear）；合并时取 progress ∪ sector_stage，
        progress 的值优先。未 seed 的存量关卡仍从旧源显示，避免老玩家重登丢失。
        """
        if "data" not in m.DESCRIPTOR.fields_by_name:
            return False
        # truth-ownership-migration：progress 是通关事实真相源；strangler 兼容
        # 窗口内取 progress ∪ sector_stage 并集，保证未 seed 的存量关卡不丢显示、
        # 新通关（progress 有、旧文件尚未回写）也不丢。progress 的值优先。
        st = {}
        try:
            import progress_stage
            st = progress_stage.cleared_map(self.dir)
        except Exception as e:
            print("[!] 30279 progress 关卡读点失败，回退 sector_stage: %s" % e)
        merged = {int(k): dict(v) for k, v in self.stages["stages"].items()}
        for sid, v in st.items():
            merged[int(sid)] = dict(v)
        if not merged:
            return False
        for sid, v in merged.items():
            state = int(v.get("state") or STATE_COMPLETED)
            m.data[sid] = state
            if int(v.get("passAt") or 0) > 0:
                m.records[sid].passAt = int(v["passAt"])
        return True

    # ------------------------------------------------ 密钥（= 背包物品 1007）
    # 客户端算法（analysis/luascripts_dec/Game.Effector.Data.AutoResourceGeneratorData.lua）：
    #
    #   originalValue = 背包[1007].count
    #   num = originalValue + floor((frag + (now - startTm) * genSpeed) / 100000)
    #   num 再按 warehouse 上限截断（玩家 bonus 下发，当前 250）
    #
    # 也就是说：**光改背包数字没用**，只要 startTm 还是基线里 2024 年的老时间，
    # interval 就是几千万秒，客户端一下算到上限，界面永远显示 250/250。
    # 所以每次下发都要把 autoResData/autoRg 的 startTm 刷成"现在"、frag 归零。
    # `userBase.stm`（10005 内嵌 diff 与 10006 SC_SyncUserBaseDiff）实测对大厅
    # 密钥数字完全没有影响，已全部弃用。
    def _overlay_stm_item(self, m):
        """10005：resource.backpack.data[1007].count = 当前密钥。"""
        if not self.stm_enabled:
            return False
        res = getattr(m, "resource", None)
        if res is None or "data" not in res.backpack.DESCRIPTOR.fields_by_name:
            return False
        it = res.backpack.data[STM_ITEM_ID]
        it.id = STM_ITEM_ID
        it.count = int(self.stm_value())
        it.sheet = STM_SHEET
        return True

    def _overlay_stm_arg(self, m):
        """30932：detail.autoResData[1007].startTm 刷成现在、frag 归零。"""
        if not self.stm_enabled:
            return False
        detail = getattr(m, "detail", None)
        if detail is None or "autoResData" not in detail.DESCRIPTOR.fields_by_name:
            return False
        node = detail.autoResData[STM_ITEM_ID]
        node.itemId = STM_ITEM_ID
        node.startTm = _now()
        node.frag = 0
        return True

    def _overlay_stm_start(self, m):
        """30302：进图应答里的 autoRg 计时器 + 背包 increments 一起刷新。

        官方 30302 就是这么发的（flag={16:resource, 5:effectorRG}）：
            effectorRG.autoRg[{itemId:1007, startTm:now}]
            resource.backpack.updates{1007:{id:1007, count:N, sheet:3}}
        """
        if not self.stm_enabled:
            return False
        if "syncUpdateDiff" not in m.DESCRIPTOR.fields_by_name:
            return False
        # 本层是这个字段的唯一拥有者：先清空再构造，基线里那半截 diff 不要叠加
        # （否则同一字段既有基线残留又有新构内容，客户端 apply 会半途失败）。
        m.ClearField("syncUpdateDiff")
        d = m.syncUpdateDiff
        v = int(self.stm_value())
        hit = None
        for e in d.effectorRG.autoRg:
            if int(e.itemId) == STM_ITEM_ID:
                hit = e
                break
        if hit is None:
            hit = d.effectorRG.autoRg.add()
            hit.itemId = STM_ITEM_ID
        hit.startTm = _now()
        hit.frag = 0
        up = d.resource.backpack.updates[STM_ITEM_ID]
        up.id = STM_ITEM_ID
        up.count = v
        up.sheet = STM_SHEET
        d.flag[16] = True      # resource
        d.flag[5] = True       # effectorRG
        return True

    # ------------------------------------------------------------ 增量推送帧
    def res_diff_payload(self, item_ids=None, currency_ids=None):
        """构造 SC_RESOURCE_SyncUpdateDiff(30012) 字节；无内容返回 None。

        `currency_ids` 只作兼容参数：货币就是物品，一律并进 `item_ids` 走
        `backpack.updates`。`resource.currency` 已废弃（见 `_migrate_currency()`），
        再往 `m.currency.data` 里写客户端不认，等于白推。
        """
        if currency_ids:
            ids = set(int(x) for x in item_ids) if item_ids is not None else set()
            ids |= {int(x) for x in currency_ids}
            item_ids = ids
        bp = self.res["backpack"]
        updates = {}
        for k, v in bp.items():
            if item_ids is not None and int(k) not in item_ids:
                continue
            updates[str(k)] = {"id": int(v.get("id") or k),
                               "count": int(v.get("count") or 0)}
            if v.get("sheet"):
                updates[str(k)]["sheet"] = int(v["sheet"])
        if not updates:
            return None
        cls = REG.msg_class("proto_csmsg.SC_RESOURCE_SyncUpdateDiff")
        if cls is None:
            return None
        m = cls()
        for k, v in updates.items():
            it = m.backpack.updates[int(k)]
            it.id = v["id"]
            it.count = v["count"]
            if v.get("sheet"):
                it.sheet = int(v["sheet"])
        return m.SerializeToString()

    def sector_diff_payload(self, stage_ids):
        """构造 SC_SECTOR_SyncUpdateDiff(30277) 字节。"""
        ids = [int(x) for x in (stage_ids or []) if int(x or 0) > 0]
        if not ids:
            return None
        cls = REG.msg_class("proto_csmsg.SC_SECTOR_SyncUpdateDiff")
        if cls is None:
            return None
        m = cls()
        # truth-ownership-migration：与 _overlay_stages 同口径，progress 优先、
        # 单个 sid 缺失时回退旧源（strangler 兼容窗口，避免未 seed 关卡被误标通关）。
        st = {}
        try:
            import progress_stage
            st = progress_stage.cleared_map(self.dir)
        except Exception as e:
            print("[!] 30277 progress 关卡读点失败，回退 sector_stage: %s" % e)
        old = self.stages["stages"]
        for sid in ids:
            v = st.get(sid) or old.get(str(sid)) or {}
            m.update[sid] = int(v.get("state") or STATE_COMPLETED)
            if int(v.get("passAt") or 0) > 0:
                m.updateStageRecord[sid].passAt = int(v["passAt"])
        return m.SerializeToString()

    # ------------------------------------------------------------ 统计 / 自检
    def summary(self):
        s = self.stages["stages"]
        return ("关卡 %d 关已通关 | 背包 %d 项（货币按 itemId 计入，无独立 currency）"
                " | 密钥 %d/%d"
                % (len(s), len(self.res["backpack"]),
                   self.stm_value(), self.stm_max))
