#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通行证 2 + 里程碑 2 + 商店 2（33602/33605/30640/30642/30255/30257）。

## 六个命令的客户端契约（各不相同，写错就「点了没反应」）

| CS | SC | 客户端**真正读**什么 | 结论 |
|---|---|---|---|
| 33602 Take | 33603 | `msg.reward.data[]`（`{id,num}` 列表）→ 弹奖励窗 | **必须带 reward**，否则空窗 |
| 33605 Buy | 33606 | 只看 `ret`，成功才 `payCtr:ReqPay(payId)` | `ret=0` 足够 |
| 30640 Module_Reward | 30641 | `msg.rewards` → `AddWaitData` | **必须带 rewards** |
| 30642 Band_Reward | 30643 | `msg.rewards` → `AddWaitData` | **必须带 rewards** |
| 30255 Fresh | 30256 | `msg.data`（`CommonStore`）→ `AddWaitData` | **必须带 data** |
| 30257 Recharge | 30258 | 只看 `ret`（30258 的 proto 只有 ret） | `ret=0` 足够 |

`BattlePassEnum.TakeWay = {Base=0, Senior=1, BaseAndSenior=2, All=3, Overflow=4}`
（`Game.BattlePass.BattlePassEnum.lua:3`）。UI 传 0/1/3；`lv == 0` 表示「一次全领」
（`UIEventBattlePass.lua:130` 就是这么调的）。

## 数据源

* 通行证等级奖励：`battlepass[passId]` 是 list，每项
  `{id, level, exp, base_item_ids/nums, senior_item_ids/nums}`
* 里程碑模块：`milestones_module_reward[moduleId-1]` 是档位 list，
  每项 `{score, reward_level, reward:{itemId:num}}`
* 里程碑波段：`milestones_mile_band[bandId]` 有 `score:[...]` 与
  `reward1Ids/Nums`、`reward2Ids/Nums`、`reward3Ids/Nums`
* 已领进度：`10005.userBrief.stc.milestone.{module,band}[id].rewardScore`

## 里程碑的「已领」语义 = rewardScore

`SC_Milestone_SyncDiff.{module,band}` 的元素只有 `score` 与 `rewardScore`，
没有「已领档位列表」。所以领奖就是把 `rewardScore` 推到本档 score，客户端据此
渲染「已领」。落盘 `write/milestone.json` 与 10005 基线取**较大值**合并。
"""

import os
import sys
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402
import feature_bp_state as BS                                # noqa: E402

BP_FILE = "battlepass_taken"
MS_FILE = "milestone"


def _bp_state(ctx):
    """取账号级战令进度真相源（Phase1）；base 用 33601 基线真采 3 个 id。"""
    base = {}
    try:
        sec = json.load(open(os.path.join(HERE, "state", "sections.json"),
                             encoding="utf-8"))
        base = ((sec.get("33601") or {}).get("frames") or [{}])[0]\
            .get("data", {}).get("infos", {}) or {}
    except Exception:
        base = {}
    return BS.BPState(getattr(ctx, "store", None), base_infos=base)

WAY_BASE = 0
WAY_SENIOR = 1
WAY_BOTH = 2
WAY_ALL = 3
WAY_OVERFLOW = 4


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _pairs(ids, nums):
    out = {}
    ids = list(ids or [])
    nums = list(nums or [])
    for i, iid in enumerate(ids):
        iid = _int(iid)
        if iid <= 0:
            continue
        n = _int(nums[i]) if i < len(nums) else 0
        out[iid] = out.get(iid, 0) + (n if n > 0 else 1)
    return out


def _merge(a, b):
    out = dict(a or {})
    for k, v in (b or {}).items():
        out[k] = out.get(k, 0) + v
    return out


def _grant(ctx, gains, dedupe_key):
    if not gains or ctx.backpack is None:
        return None
    _, diff = ctx.backpack.grant(gains, dedupe_key=dedupe_key)
    return diff


# ================================================================ 33602 通行证领取
def _bp_levels(pass_id):
    """battlepass[passId] 的等级列表（按 level 升序）。

    ⚠️ 配置表里 `battlepass[pid]` 可能是 **list** 也可能是 **dict**（按 level
    作键）。只写 `[r for r in rows]` 时，dict 会被迭代成 key 字符串 → 全被过滤
    → `levels` 空 → 走「无等级配置，只回包」分支 → 领奖永远不发奖
    （201 期就是 dict 形态，自检实测）。
    """
    try:
        rows = (CFG.get("battlepass") or {}).get(str(_int(pass_id))) or []
    except Exception:
        return []
    if isinstance(rows, dict):
        rows = list(rows.values())
    rows = [r for r in rows if isinstance(r, dict)]
    rows.sort(key=lambda r: _int(r.get("level")))
    # ⚠️ 每期第 1 档往往**省略 `level` 字段**（proto3 默认值不落库），
    # 只按 `level` 匹配就会出现「lv=1 领不到」—— 客户端点的正是第 1 档。
    # 缺字段的按排序后的行号补 1-based。
    fixed = []
    for i, r in enumerate(rows):
        lv = _int(r.get("level"))
        if lv <= 0:
            r = dict(r)
            r["level"] = i + 1
            lv = i + 1
        fixed.append(r)
    return fixed


def _bp_taken(ctx):
    return ctx.store.load(BP_FILE) if ctx.store is not None else {}


def _bp_save(ctx, d):
    if ctx.store is not None:
        ctx.store.save(BP_FILE, d)


def _bp_take(ctx, cs_cmd, payload):
    """33602 CS_BATTLEPASS_Take{id,lv,way} -> 33603（reward.data 弹窗）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pass_id = _int(getattr(req, "id", 0))
    want_lv = _int(getattr(req, "lv", 0))
    way = _int(getattr(req, "way", WAY_BOTH))
    if pass_id <= 0:
        return None
    levels = _bp_levels(pass_id)
    if not levels:
        ctx.log("[通行证] %s 无等级配置，只回包" % pass_id)
        raw, _ = Response.build(33603)
        return [ctx.emit(33603, raw, "battlepass")] if raw is not None else None

    st = _bp_taken(ctx)
    key = str(pass_id)
    taken = st.setdefault(key, {})
    want_base = way in (WAY_BASE, WAY_BOTH, WAY_ALL, WAY_OVERFLOW)
    want_senior = way in (WAY_SENIOR, WAY_BOTH, WAY_ALL, WAY_OVERFLOW)

    # ── 等级门禁（消除空壳白嫖）──────────────────────────────
    # 旧实现只查「配置里有没有该行」，任何等级都能领 → 空壳。
    # 现在读账号进度：只能领到当前 lv；高级奖励必须 unlockSenior。
    state = _bp_state(ctx)
    cur = state.get(pass_id)
    cur_lv = cur["lv"] if cur else 1
    senior_ok = bool(cur and cur.get("unlockSenior"))
    if want_senior and not senior_ok:
        ctx.log("[通行证] %s 高级奖励未解锁（unlockSenior=false），跳过 senior" % pass_id)

    gains, picked = {}, {}
    for row in levels:
        lv = _int(row.get("level"))
        if want_lv > 0 and lv != want_lv:
            continue
        if want_lv == 0 and lv <= 0:
            continue
        # 未达等级：不领（一键全领 want_lv=0 也要卡在 cur_lv）
        if lv > cur_lv:
            continue
        cell = taken.setdefault(str(lv), {})
        if want_base and not cell.get("base"):
            gains = _merge(gains, _pairs(row.get("base_item_ids"),
                                         row.get("base_item_nums")))
            picked.setdefault(str(lv), {})["base"] = True
        if want_senior and senior_ok and not cell.get("senior"):
            gains = _merge(gains, _pairs(row.get("senior_item_ids"),
                                         row.get("senior_item_nums")))
            picked.setdefault(str(lv), {})["senior"] = True

    if not picked:
        ctx.log("[通行证] %s lv=%s way=%s 无可领（已领或未达等级）"
                % (pass_id, want_lv, way))
        raw, _ = Response.build(33603)
        return [ctx.emit(33603, raw, "battlepass")] if raw is not None else None

    for lvkey, flags in picked.items():
        cell = taken.setdefault(lvkey, {})
        cell.update(flags)
        # 双写进度真相源（taken 供 33601 回灌 + 下次门禁判重）
        state.mark_taken(pass_id, int(lvkey),
                         base=bool(flags.get("base")),
                         senior=bool(flags.get("senior")))
    _bp_save(ctx, st)
    dedupe = "bp:%d:%s:%s" % (pass_id, want_lv, way)
    diff = _grant(ctx, gains, dedupe)
    ctx.log("[通行证] 领取 %s lv=%s way=%s -> %s"
            % (pass_id, want_lv, way, gains))

    def fill(m):
        for iid, n in gains.items():
            e = m.reward.data.add()
            e.id = int(iid)
            e.num = int(n)
        d = m.syncUpdateDiff
        # ⚠️ battlepass.update 是 **map<uint32, BattlepassInfo>**（不是 repeated），
        # 用 `.add()` 会抛 `MessageMapContainer has no attribute 'add'`，
        # 而该异常被 Response.build 的 except 吞掉 → 静默 0B 空包。
        info = d.battlepass.update[pass_id]
        info.id = pass_id
        for lvkey, flags in picked.items():
            aw = info.taken[int(lvkey)]
            aw.base = bool(flags.get("base"))
            aw.senior = bool(flags.get("senior"))
        if diff:
            d.resource.ParseFromString(diff)

    raw, _ = Response.build(33603, fill=fill,
                            flags=("BATTLEPASS",) + (("RESOURCE",) if diff else ()))
    if raw is None:
        return None
    return [ctx.emit(33603, raw, "battlepass")]


# ---------------------------------------------------------------- 33605 购买
#: 战令三档 payId 的语义（真值来自 battlepass_type[*] 的价格字段）
BP_KIND_SENIOR = "senior"      # 高级版：unlockSenior
BP_KIND_ULTIMATE = "ultimate"  # 典藏版：unlockUltimate（同时给 ultimate_expadd 经验）
BP_KIND_SUPPLY = "supply"      # 等级直升包：加 ultimate_expadd 经验（supply_price）
_BP_PRICE_FIELDS = (
    ("ultimate_price", BP_KIND_ULTIMATE),
    ("senior_price", BP_KIND_SENIOR),
    ("supply_price", BP_KIND_SUPPLY),
)


def _pass_by_pay_id(pay_id):
    """payId → ``[(pass_id, kind), ...]``，kind ∈ senior/ultimate/supply。

    真值全部来自 `battlepass_type[*]` 的 `senior_price` / `ultimate_price` /
    `supply_price`。多个战令共用同一 payId（100718 对应 40/41/…共 33 个），
    无法从 payId 唯一反推期数 —— 返回全部匹配，由调用方按「当前有进度的
    战令」优先选，绝不编造单一映射。

    2026-11-25 修复：旧版只认 senior_price，导致 100719（典藏版）与
    100720（等级直升包 supply_price）都回空包、点了没反应。
    """
    out = []
    tbl = CFG.get("battlepass_type") or {}
    if pay_id <= 0:
        return out
    for k, v in tbl.items():
        if not isinstance(v, dict):
            continue
        try:
            pid = int(k)
        except (TypeError, ValueError):
            continue
        for field, kind in _BP_PRICE_FIELDS:
            if _int(v.get(field)) == pay_id:
                out.append((pid, kind))
    return sorted(set(out))


def _pick_bp_target(candidates, state):
    """从 payId 候选中挑目标战令。

    优先级：**Web 面板激活的战令**（unlock.battlepass_active_id）> 玩家已有
    进度 > 配置序第一个。100718/100719/100720 各对应 33 个战令，单显开启后
    客户端只显示激活的那一个，玩家只可能买它；若按「有进度优先」挑，base
    种子给每个战令都种了进度 → 永远选中配置序第一个（40），买 A 却给 B
    升级。所以激活 id 是最强信号（与 33601/33702 收敛同一口径）。
    """
    if not candidates:
        return None, None
    try:
        cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
        active = int((cfg.get("unlock") or {}).get("battlepass_active_id") or 0)
    except Exception:
        active = 0
    if active > 0:
        for pid, kind in candidates:
            if pid == active:
                return pid, kind
    for pid, kind in candidates:
        if state.get(pid) is not None:
            return pid, kind
    return candidates[0]


def _bp_buy(ctx, cs_cmd, payload):
    """33605 CS_BATTLEPASS_Buy{payId} -> 33606 + 33609（成功解锁高级版）。

    ⚠️ **33606 `SC_BATTLEPASS_Buy` 的 proto 只有 `ret/id`，没有
    `syncUpdateDiff`**（已用 REG.REG.msg_class 逐字段核对）。所以解锁状态
    不能塞进 33606 —— 2026-11-19 首次实现就是这么写，Response.build 直接
    `失败 SC=33606: syncUpdateDiff`，回落成裸 ret=0 空包，界面不刷新。

    客户端真正的刷新入口是 33609 `SC_BATTLEPASS_Changed_Ntf{syncUpdateDiff}`：
        BattlePassNetworkCtrl:SC_BATTLEPASS_Changed_Ntf(msg)
          -> NetworkManager:HandleDiff(msg.syncUpdateDiff)
          -> MsgCenter:Broadcast(eMsgEventId.BattlePassBuy)
    故这里回两帧：33606 只确认支付（客户端随后 payCtr:ReqPay 走离线假充值），
    33609 推 `battlepass.update[passId].unlockSenior=true` 让界面即时生效。

    33609 必须登记 DIFF_KEEP_CMDS，否则通用 ClearField 会把 diff 抹成 0B。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pay_id = _int(getattr(req, "payId", 0))
    state = _bp_state(ctx)
    candidates = _pass_by_pay_id(pay_id)
    target, kind = _pick_bp_target(candidates, state)

    # 三档语义（真值来自配置，不猜）：
    #   senior   -> unlockSenior
    #   ultimate -> unlockUltimate + 补 ultimate_expadd 经验
    #   supply   -> 只补 ultimate_expadd 经验（等级直升包）
    applied = False
    if target is not None:
        cfg = (CFG.get("battlepass_type") or {}).get(str(target)) or {}
        exp_add = _int(cfg.get("ultimate_expadd") or 0)
        if kind == BP_KIND_SENIOR:
            state.unlock(target, ultimate=False)
            applied = True
        elif kind == BP_KIND_ULTIMATE:
            state.unlock(target, ultimate=True)
            if exp_add > 0:
                state.add_exp(target, exp_add)
            applied = True
        elif kind == BP_KIND_SUPPLY and exp_add > 0:
            state.add_exp(target, exp_add)
            applied = True
        ctx.log("[通行证] 购买 payId=%s -> passId=%s kind=%s expAdd=%s applied=%s"
                % (pay_id, target, kind, exp_add, applied))
    else:
        # payId 无映射（如常数道具/未知商品）：仍回 ret=0 让支付链路走完，
        # 但不记解锁（诚实：不凭空授予）。
        ctx.log("[通行证] 购买 payId=%s 无战令映射，仅转支付链路" % pay_id)

    # 帧 1：33606 只能回 ret/id（proto 无 syncUpdateDiff）
    def fill_ack(m):
        m.ret = 0
        if applied:
            m.id = int(target)

    raw, _ = Response.build(33606, fill=fill_ack)
    if raw is None:
        return None
    out = [ctx.emit(33606, raw, "battlepass")]

    # 帧 2：33609 才是解锁/升级的搬运工（客户端 Changed_Ntf 会 HandleDiff）
    if applied:
        e = state.get(target) or {}

        def fill_diff(m):
            d = m.syncUpdateDiff
            info = d.battlepass.update[target]
            info.id = target
            # 等级直升包也要下发最新 lv/exp，客户端进度条才会跳
            info.lv = int(e.get("lv") or 0)
            if kind in (BP_KIND_ULTIMATE, BP_KIND_SUPPLY):
                info.exp = int(e.get("exp") or 0)
            if kind == BP_KIND_SENIOR:
                info.unlockSenior = True
            elif kind == BP_KIND_ULTIMATE:
                info.unlockUltimate = True
                info.unlockSenior = True

        ntf, _ = Response.build(33609, fill=fill_diff, flags=("BATTLEPASS",))
        if ntf is None:
            # 不静默：解锁已落盘但客户端不刷新 = 「买了没反应」，必须留日志
            ctx.log("[通行证] 33609 变化通知构造失败，解锁已落盘但界面不会刷新")
        else:
            out.append(ctx.emit(33609, ntf, "battlepass"))
    return out


# ---------------------------------------------------------------- 33607 买经验
def _bp_buy_exp(ctx, cs_cmd, payload):
    """33607 CS_BATTLEPASS_Buy_Exp{id,num} -> 33608。

    真值：每级扣 `price_id=1002` × `price_num=80`，加 `80*num` 经验？
    —— 不：协议 num 是「级数」，每级固定 `EXP_PER_LEVEL=100` exp，
    扣费 = price_num × num 个道具。先算总价→查余额→扣费→加经验升级（先算后扣）。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pass_id = _int(getattr(req, "id", 0))
    num = _int(getattr(req, "num", 0))
    if pass_id <= 0 or num <= 0:
        return None
    price_id, price_num = BS.price_of(pass_id)
    if price_id <= 0 or price_num <= 0 or ctx.live is None:
        # 常数战令（bp2 price_id=0）不可买经验；无背包上下文也不扣
        ctx.log("[通行证] %s 无买经验定价(price=%s/%s)，回错误" %
                (pass_id, price_id, price_num))
        return _bp_buy_exp_reply(ctx, BS.ERR_INVALID_PARAM, pass_id)

    have = _item_count(ctx, price_id)
    cost = price_num * num
    if have < cost:
        ctx.log("[通行证] %s 买 %s 级需 %s×%s，持有 %s 不足" %
                (pass_id, num, price_id, cost, have))
        return _bp_buy_exp_reply(ctx, BS.ERR_NO_ENOUGH_ITEM, pass_id)

    state = _bp_state(ctx)
    result = state.buy_levels(pass_id, num)       # 先算好升级结果
    # 再扣费（先算后扣，PITFALLS BE）
    touched = ctx.live.add_items([(price_id, -cost)],
                                 reason="battlepass_buy_exp:%d:%d" % (pass_id, num))
    diff = ctx.live.res_diff_payload(item_ids=touched) if touched else None
    ctx.log("[通行证] 买经验 %s num=%s 扣 %s×%s -> lv/exp=%s" %
            (pass_id, num, price_id, cost, result))
    return _bp_buy_exp_reply(ctx, 0, pass_id, result=result,
                             resource_diff=diff, levels=result[0] if result else 0,
                             exp=result[1] if result else 0)


def _item_count(ctx, item_id):
    live = getattr(ctx, "live", None)
    if live is None:
        return 0
    for name in ("backpack_count", "item_count", "get_item_count", "count_item"):
        fn = getattr(live, name, None)
        if callable(fn):
            try:
                return _int(fn(item_id))
            except Exception:
                pass
    # LiveState 常见：items map
    items = getattr(live, "items", None)
    if isinstance(items, dict):
        return _int(items.get(int(item_id)) or items.get(str(item_id)))
    return 0


def _bp_buy_exp_reply(ctx, ret, pass_id, result=None, resource_diff=None,
                      levels=0, exp=0):
    """构造 33608 SC_BATTLEPASS_Buy_Exp：ret + battlepass/resource diff。"""
    has_progress = ret == 0 and result is not None

    def fill(m):
        m.ret = int(ret)
        if not has_progress:
            return
        d = m.syncUpdateDiff
        info = d.battlepass.update[pass_id]
        info.id = pass_id
        info.lv = int(levels)
        info.exp = int(exp)

    flags = ()
    if has_progress:
        flags = ("BATTLEPASS",) + (("RESOURCE",) if resource_diff else ())
    # 需在 fill 里把 resource diff 灌入
    def fill2(m):
        fill(m)
        if has_progress and resource_diff:
            m.syncUpdateDiff.resource.ParseFromString(resource_diff)

    raw, _ = Response.build(33608, fill=fill2, flags=flags)
    if raw is None:
        raw, _ = Response.build(33608, fill=lambda m: setattr(m, "ret", int(ret)))
    if raw is None:
        return None
    return [ctx.emit(33608, raw, "battlepass")]


# ================================================================ 里程碑
def _ms_base(ctx):
    """10005 基线里的 stc.milestone（进度真相源）。

    ⚠️ 路径是 `userBrief.avatar.stc.milestone` —— `stc` 挂在 **avatar** 下
    （biref / stc 两兄弟），不是 userBrief 直下。写错就恒返回 {}，
    表现是「里程碑点了没反应」（_ms_progress 永远是 (0,0)）。
    """
    try:
        fr = (ctx.shard.frame(10005) or {}) if ctx.shard is not None else {}
        av = ((fr.get("userBrief") or {}).get("avatar") or {})
        stc = av.get("stc") or {}
        return stc.get("milestone") or {}
    except Exception:
        return {}


def _ms_state(ctx):
    st = ctx.store.load(MS_FILE) if ctx.store is not None else {}
    if not st.get("_inited"):
        st = {"module": {}, "band": {}, "_inited": True}
        _save_ms(ctx, st)
    return st


def _save_ms(ctx, st):
    if ctx.store is not None:
        ctx.store.save(MS_FILE, st)


def _ms_progress(ctx, kind, mid):
    """(当前积分, 已领 rewardScore)：落盘与 10005 基线取较大值。"""
    st = _ms_state(ctx)
    base = (_ms_base(ctx).get(kind) or {}).get(str(mid)) or {}
    mine = (st.get(kind) or {}).get(str(mid)) or {}
    score = max(_int(base.get("score")), _int(mine.get("score")))
    done = max(_int(base.get("rewardScore")), _int(mine.get("rewardScore")))
    return score, done


def _ms_module_reward(ctx, cs_cmd, payload):
    """30640 CS_Milestone_Module_Reward{moduleId} -> 30641。

    档位来自 `milestones_module_reward[moduleId-1]`：领**所有**
    `rewardScore < score <= 当前积分` 的档，合并发放，rewardScore 推到最高档。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    mid = _int(getattr(req, "moduleId", 0))
    if mid <= 0:
        return None
    try:
        table = CFG.get("milestones_module_reward") or []
        rows = table[mid - 1] if 0 <= mid - 1 < len(table) else []
    except Exception:
        rows = []
    score, done = _ms_progress(ctx, "module", mid)
    gains, top = {}, done
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        need = _int(row.get("score"))
        if need <= done or need > score:
            continue
        gains = _merge(gains, {_int(k): _int(v)
                               for k, v in (row.get("reward") or {}).items()
                               if _int(k) > 0 and _int(v) > 0})
        top = max(top, need)
    if top <= done:
        ctx.log("[里程碑] 模块 %s 无可领（积分 %s 已领到 %s）" % (mid, score, done))
        raw, _ = Response.build(30641)
        return [ctx.emit(30641, raw, "milestone")] if raw is not None else None

    st = _ms_state(ctx)
    st.setdefault("module", {})[str(mid)] = {"score": score, "rewardScore": top}
    _save_ms(ctx, st)
    diff = _grant(ctx, gains, "msm:%d:%d" % (mid, top))
    ctx.log("[里程碑] 模块 %s 领到 %s 分 -> %s" % (mid, top, gains))

    def fill(m):
        for iid, n in gains.items():
            m.rewards[int(iid)] = int(n)
        d = m.syncUpdateDiff
        el = d.mileStone.module[mid]        # map<uint32, moduleElem>
        el.score = score
        el.rewardScore = top
        if diff:
            d.resource.ParseFromString(diff)

    raw, _ = Response.build(30641, fill=fill,
                            flags=("MILESTONE",) + (("RESOURCE",) if diff else ()))
    if raw is None:
        return None
    return [ctx.emit(30641, raw, "milestone")]


def _ms_band_reward(ctx, cs_cmd, payload):
    """30642 CS_Milestone_Band_Reward{bandId} -> 30643。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    bid = _int(getattr(req, "bandId", 0))
    if bid <= 0:
        return None
    try:
        row = (CFG.get("milestones_mile_band") or {}).get(str(bid)) or {}
    except Exception:
        row = {}
    steps = [_int(x) for x in (row.get("score") or []) if _int(x) > 0]
    steps.sort()
    score, done = _ms_progress(ctx, "band", bid)
    gains, top = {}, done
    for i, need in enumerate(steps):
        if need <= done or need > score:
            continue
        gains = _merge(gains, _pairs(row.get("reward%dIds" % (i + 1)),
                                     row.get("reward%dNums" % (i + 1))))
        top = max(top, need)
    if top <= done:
        ctx.log("[里程碑] 波段 %s 无可领（积分 %s 已领到 %s）" % (bid, score, done))
        raw, _ = Response.build(30643)
        return [ctx.emit(30643, raw, "milestone")] if raw is not None else None

    st = _ms_state(ctx)
    st.setdefault("band", {})[str(bid)] = {"score": score, "rewardScore": top}
    _save_ms(ctx, st)
    diff = _grant(ctx, gains, "msb:%d:%d" % (bid, top))
    ctx.log("[里程碑] 波段 %s 领到 %s 分 -> %s" % (bid, top, gains))

    def fill(m):
        for iid, n in gains.items():
            m.rewards[int(iid)] = int(n)
        d = m.syncUpdateDiff
        el = d.mileStone.band[bid]          # map<uint32, bandElem>
        el.score = score
        el.rewardScore = top
        if diff:
            d.resource.ParseFromString(diff)

    raw, _ = Response.build(30643, fill=fill,
                            flags=("MILESTONE",) + (("RESOURCE",) if diff else ()))
    if raw is None:
        return None
    return [ctx.emit(30643, raw, "milestone")]


# ================================================================ 商店
def _store_fresh(ctx, cs_cmd, payload):
    """30255 CS_STORE_Fresh{storeId} -> 30256（data 必须非空）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    store_id = _int(getattr(req, "storeId", 0))
    try:
        import feature_store as FS
        data = FS.build_store(ctx, store_id)
    except Exception as e:
        ctx.log("[商店] 刷新 %s 构造失败: %s" % (store_id, e))
        data = None
    if not data or not data.get("data"):
        # 该 storeId 没有官服 overlay 语料（build_store 会返回空货架）。
        # 回空 CommonStore 会让商店整页空白，比「不接管」更糟 —— 返回 None
        # 交回默认链路（_state_reply 会用 30252 基线分片）。
        ctx.log("[商店] 刷新 store=%s 无 overlay 语料，交回默认链路" % store_id)
        return None

    def fill(m):
        from google.protobuf import json_format
        json_format.ParseDict(data, m.data, ignore_unknown_fields=True)

    raw, _ = Response.build(30256, fill=fill)
    if raw is None:
        return None
    ctx.log("[商店] 刷新 store=%s（%d 个货架）"
            % (store_id, len((data.get("data") or {}))))
    return [ctx.emit(30256, raw, "store")]


def _store_recharge(ctx, cs_cmd, payload):
    """30257 CS_STORE_Recharge{payId} -> 30258（proto 只有 ret）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pay_id = _int(getattr(req, "payId", 0))
    raw, _ = Response.build(30258)
    if raw is None:
        return None
    ctx.log("[商店] 补货充值 payId=%s（转支付链路）" % pay_id)
    return [ctx.emit(30258, raw, "store")]


def register_all():
    REGISTRY.register(Feature(
        "battlepass_take", [33602], BP_FILE, "P2", _bp_take,
        shape_from="Game.BattlePass.BattlePassNetworkCtrl.lua:msg.reward.data"))
    REGISTRY.register(Feature(
        "battlepass_buy", [33605], BP_FILE, "P3", _bp_buy,
        shape_from="BattlePassNetworkCtrl:payCtr:ReqPay(payId); "
                   "battlepass_type[id].senior_price"))
    REGISTRY.register(Feature(
        "battlepass_buy_exp", [33607], BP_FILE, "P2", _bp_buy_exp,
        shape_from="CS_BATTLEPASS_Buy_Exp{id,num} / price_id=1002 price_num=80 "
                   "/ SC_BATTLEPASS_Buy_Exp{ret,syncUpdateDiff}"))
    REGISTRY.register(Feature(
        "milestone_module", [30640], MS_FILE, "P2", _ms_module_reward,
        shape_from="SC_Milestone_SyncDiff.module{score,rewardScore}"))
    REGISTRY.register(Feature(
        "milestone_band", [30642], MS_FILE, "P2", _ms_band_reward,
        shape_from="SC_Milestone_SyncDiff.band{score,rewardScore}"))
    REGISTRY.register(Feature(
        "store_fresh", [30255], "store_bought", "P3", _store_fresh,
        shape_from="feature_store.build_store（官服 overlay）"))
    REGISTRY.register(Feature(
        "store_recharge", [30257], "store_bought", "P3", _store_recharge,
        shape_from="SC_STORE_Recharge 只有 ret"))


register_all()
