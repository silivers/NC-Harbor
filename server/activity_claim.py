#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""活动「领奖 / 结算」统一引擎（2026-11-19）。

## 为什么需要它

审计结论：活动 116 条 CS 里 **97 条**挂的是 `activity_generic_*` 通用 ack ——
只往 `activity_actions.json` 记一句「玩家点了这个按钮」，`generic_reward=false`
（不发奖、不扣道具、不推进状态）。玩家感受就是「活动页能进，点领奖没反应」。

本轮把其中**结果类**（领奖/结算）单独抽成引擎，而不是一个活动写一个 handler：

  * 奖励真值统一从配置表取（`activity_season_reward` / `activity_carnival_exp` /
    `activity_bond_reward` / `activity_blackhole_reward` / `activity_hero_token_reward` /
    `activity_general_quest_bp`），**不编造任何数值**；
  * 配置表的字段命名极不统一（`rewardIds/rewardNums`、`level_reward_ids/
    level_reward_nums`、`reward={id:num}`、`level_reward="id=num|id=num"`），
    归一化只在 `_items_of()` 一处做；
  * 回包形状按 **SC 描述符**动态取字段名（`rewards` / `reward` 两种都见过），
    不按协议名猜；
  * 幂等按 `(actId, level)` 记在 `activity_claims.json`，重复点不重复发；
  * 发奖走 `ctx.live.add_items` → 自动进账本（见 ledger.reconcile_scope）。

## 领取条件口径（替代规则 / 非官服）

配置门槛字段（`total_exp/totalExp/need_token/point/score`）是官服活动 token/exp
的分值，本服**没有任何玩法产出这些 token**（背包 1822-1825 恒空，且这些 id
本身就是奖励），所以不能用「玩家有没有 1000 exp」来判。历史实现里
`_progress_of()` 恒 `None` 触发「离线全解锁」：一键领能搬空 100+ 档、单档请求
可直接跳到最高档 —— 这是真资损，不是边界。

2026-11-22 用户**授权替代规则**后，改为**顺序解锁**（显式标注非官服口径）：

  1. 配置里没有该活动 / 该档位 → 回 `ERR_NO_ACT_CFG`(-16036)，什么都不发；
  2. 该档位已领过 → `ret=0` + 空 rewards（幂等，客户端不弹奖励窗）；
  3. 进度真值 = **已领档位账本**（`activity_claims.json` 的 `levels`），
     下一可领档 = `max(已领 level) + 1`；只放行这一档，越级请求发空包；
  4. `all` 一键领取每次**只发下一档**，不再一次搬空全部。

真值只来自本服真实领取记录，不伪造积分/物品，也不读 33745 的 enrich 展示值。
这是**替代规则、不是官服逻辑**：官服按活动 token 分值，本服按已领顺序逐档解锁。
若将来接入活动 token 产出，`_progress_of()` 换真值源即可，引擎其余部分不用改。

## 待接真值接口（2026-11-22：先搭框架，真值逐条接）

另外 15 条领奖 + 2 条结算（ Official 活动已下架，本服无完成度真值）不在这
12 条里，仍走 `activity_handler` 的 generic ack（`ret=0` 空包、不发奖）。
这不是漏接：**没有真值时发奖就是造进度**。本轮只把接入点固定下来：

  * `PENDING_CLAIMS`：17 条 cs 的身份 + 缺哪种真值（审计清单，不改行为）；
  * `register_progress_provider(cs, fn)`：接入方实现 `fn(ctx, cs, act_id) -> int|None`
    （`None` = 本次无真值），注册后引擎自动改用该真值判档；
  * 接入一条 = 把 cs 从 `PENDING_CLAIMS` 移入 `CLAIMS` + 注册 provider，
    **引擎的发奖/幂等/回包出口一行都不用改**。未注册 provider 的 pending
    cs 即使误加入 `CLAIMS` 也只回空包（`_progress_of` 返回 None），不会误发。

## 错误码口径（2026-11-22 修正）

`analysis/proto/message__error_code.proto`（`enum ErrorCode`）是**唯一真源**：
服务端回的每个 ret 都必须能在其中反查到，且语义要和错因同域。

历史事故：本文件曾定义 `ERR_INVALID_PARAM = -10201`，而 `-10201` 的真名是
`BACKPACK_ITEM_OVERFLOW`（背包物品溢出）—— 活动奖励配置缺失时，客户端拿到
的是「背包溢出」语义，错因被误导；当时还以「与 story_handler.py 同源」当作
依据，把误用当惯例传播（该说法已从两个文件里一起删掉）。

现口径（两个码都在 proto 里，且都是配置/活动域）：

  * 请求里的 id 非法（`actId` / `level` <= 0）→ `CONFIG_ITEM_ID_ERROR`(-10101)；
  * 活动奖励配置缺失（无档位行 / 该档位不存在 / 循环奖励记录为空）
    → `ACTIVITY_NO_CFG`(-16036)。

「已领过」「进度未达标」两条**不返回错误码**（见上节 2/3 条），因此本模块
**不定义** already-picked / condition 类常量：定义了也只会被下一个维护者
顺手拿去当「参数非法」用，正是这次事故的成因。

防漂移门禁：`检查脚本`（E1-E5）。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from nc_registry import REG                    # noqa: E402
from feature_restore import (Response, Feature, REGISTRY, decode_req,  # noqa: E402
                             build_write_ack)

DOMAIN = "activity_claims"

# 错误码见文件头「错误码口径」。唯一真源是 analysis/proto/message__error_code.proto。
ERR_OK = 0
# CONFIG_ITEM_ID_ERROR = -10101 ｜ 请求里的 actId/level 非法（<=0），配置侧查不到该 id
ERR_INVALID_ID = -10101
# ACTIVITY_NO_CFG = -16036 ｜ 活动在奖励配置表里查不到：无档位行 / 该档位不存在 /
# 循环奖励记录缺失或为空
ERR_NO_ACT_CFG = -16036

# 每个 (actId, level) 只发一次；circle 类按次计数
_STORE = {}


# ---------------------------------------------------------------- 配置归一化
def _cfg(name):
    try:
        import config_tables as C
        return C.get(name)
    except Exception:
        return None


def _pick(table, act_id):
    """从配置表里取出某个 actId 的记录。

    配置快照的形状不统一（PITFALLS AZ）：
      * `{actId: [...]}`           → 直接取；
      * `[[...]]`（单 key 被拍平）  → 取唯一一层；
      * `[{...}]`                  → 直接当记录列表用。
    """
    if table is None:
        return None
    if isinstance(table, dict):
        for k in (str(act_id), int(act_id) if str(act_id).isdigit() else None):
            if k is not None and k in table:
                return table[k]
        return None
    if isinstance(table, list):
        if len(table) == 1 and isinstance(table[0], list):
            return table[0]
        return table
    return None


def _flat(seq):
    """把 `[[rows]]` 这种多包一层的结构剥平。"""
    if not isinstance(seq, list):
        return []
    if seq and all(isinstance(x, list) for x in seq):
        out = []
        for x in seq:
            out.extend(x)
        return out
    return seq


def _items_of(row):
    """奖励行 -> [(itemId, num), ...]。

    覆盖官方配置里出现过的四种写法（都在快照里实测到过）：
      rewardIds + rewardNums
      level_reward_ids + level_reward_nums
      reward = {id: num}
      level_reward = "1018=200|1920=500"
    """
    if not isinstance(row, dict):
        return []
    out = []
    ids = row.get("rewardIds") or row.get("level_reward_ids") \
        or row.get("cir_reward_ids") or []
    nums = row.get("rewardNums") or row.get("level_reward_nums") \
        or row.get("cir_reward_nums") or []
    if isinstance(ids, list) and ids:
        for i, iid in enumerate(ids):
            num = nums[i] if isinstance(nums, list) and i < len(nums) else 1
            try:
                out.append((int(iid), int(num)))
            except Exception:
                continue
        return out
    rw = row.get("reward")
    if isinstance(rw, dict):
        for k, v in rw.items():
            try:
                out.append((int(k), int(v)))
            except Exception:
                continue
        return out
    txt = row.get("level_reward") or row.get("score_reward") or ""
    if isinstance(txt, str) and "=" in txt:
        for part in txt.split("|"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            try:
                out.append((int(k), int(v)))
            except Exception:
                continue
    return out


def _level_of(row, idx):
    for key in ("level", "lv", "id"):
        v = row.get(key)
        if isinstance(v, int) and v > 0:
            return v
    return idx + 1



def _rows_of(table_name, act_id):
    """取某个活动的档位行（已剥平、已按活动隔离、已过滤非 dict 行）。

    坑（2026-11-22）：`activity_herolite_token_reward` 是 6 个活动的 list-of-lists，
    `activity_carnival_exp` 是 2 期混合；`_flat` 会把它们全拍平，导致请求 actId=1
    却拿到 6 个活动的档位（level1 同时发 4 种令牌），顺序解锁的账本也会串。
    因此：**行里带 activity_id/id 身份字段时，只保留匹配本次 actId 的行**；
    单活动表（season/general_bp）无身份字段，保持原样。
    """
    raw = _pick(_cfg(table_name), act_id)
    rows = [r for r in _flat(raw) if isinstance(r, dict)]
    identity = None
    for key in ("activity_id", "actId", "activityId"):
        if rows and key in rows[0]:
            identity = key
            break
    if identity is None and rows and "id" in rows[0] and "level" not in rows[0]:
        # carnival 分期表用 id 标识期（但 hero_token 的 id 是档位 id，不能混用）
        identity = "id"
    if identity is not None:
        try:
            target = int(act_id)
        except Exception:
            target = act_id
        rows = [r for r in rows
                if r.get(identity) == act_id or r.get(identity) == target
                or str(r.get(identity)) == str(act_id)]
    return rows


# ---------------------------------------------------------------- 进度（可插拔）
#: 替代规则标记（非官服口径，用户 2026-11-22 授权）：进度真值 = 已领档位账本。
#: 引擎在回包/日志里显式标注，避免后来人误以为这是官服的 token 分值校验。
ALT_RULE = "seq_unlock_by_claimed_levels"


def _progress_of(ctx, act_id, cs=None):
    """进度真值（可插拔）：返回 int = 已解锁档位；返回 None = 无真值、禁止发奖。

    两条真值源，优先级从高到低：

    1. **provider**（`register_progress_provider(cs, fn)`）：为待接的 15+2 条准备。
       `fn(ctx, cs, act_id) -> int|None`；`None` 表示本次没有可信完成度，
       引擎回空包、不写账、不发奖。provider 抛异常同样按「无真值」处理，
       绝不因为接入方代码出错就退化成全放行（那是历史资损的成因）。
    2. **已领档位账本**（默认，12 条已验收领奖）：`activity_claims.json` 的
       `levels` 最大值；下一档 = max+1 顺序解锁，不越级、不一键搬空。

    `cs=None` 时只走第 2 条，保持旧调用契约逐字节不变。
    """
    if cs is not None:
        k = int(cs)
        provider = PROGRESS_PROVIDERS.get(k)
        if k in PENDING_CLAIMS and provider is None:
            # 待接条目没有真值源时一律返回 None：即使有人误把 cs 加进 CLAIMS，
            # 也只回空包，不会按「已领 max=0 → 下一档 1」白发出第一档。
            return None
        if provider is not None:
            try:
                v = provider(ctx, int(cs), int(act_id))
            except Exception as e:
                print("[!] activity_claim provider 失败 cs=%s act=%s: %s"
                      % (cs, act_id, e))
                return None
            if v is None:
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

    d = _claims(ctx).get(str(act_id)) or {}
    try:
        levels = [int(x) for x in (d.get("levels") or [])]
    except Exception:
        levels = []
    return max(levels) if levels else 0


# ---------------------------------------------------------------- 待接真值清单（15+2）
#: cs -> (family, table, mode, 缺哪种真值)
#: 这 17 条在 `activity_cs_map.json` 里确认有 CS->SC 形状，但官方活动已下架、
#: 本服没有完成度事件，因此**不注册 handler**（继续走 activity_handler 的
#: generic ack：ret=0 空包、不发奖）。清单只用于审计和自检锚点，
#: 不是「已实现」；接入时把 cs 移入 CLAIMS 并注册 provider，两处即可。
#: 前 15 条是领奖，最后 2 条是结算（mode="settle"，需 provider 返回档位）。
PENDING_CLAIMS = {
    29150: ("bond", "activity_bond_reward", "level", "羁绊积分无产出源"),
    29102: ("blackhole", "activity_blackhole_reward", "level", "黑洞积分无产出源"),
    33750: ("sector_hero", "activity_sector_hero", "level", "阵营英雄日常任务完成数无产出源"),
    33756: ("sector_hero", "activity_sector_hero", "all", "同上（一键）"),
    33760: ("herolite", "activity_sector_hero_lite", "level", "Lite 日常任务完成数无产出源"),
    33766: ("herolite", "activity_sector_hero_lite", "all", "同上（一键）"),
    33631: ("sign_theater", "sign_theater_main", "level", "剧场签到最终档无完成度事件"),
    25162: ("save_money", "activity_saveMoney_rewards", "level", "存钱数额无产出源"),
    26154: ("hard_dungeon", "activity_hard_dungeon", "level", "副本积分无产出源"),
    25104: ("tiny_game", "activity_tiny_game_point", "level", "小游戏活跃点无产出源"),
    25122: ("daily_challenge", "activity_dailychallenge_award", "level", "挑战积分无产出源"),
    26401: ("key_exertion", "activity_keyExertion_main", "all", "发力值无产出源"),
    26303: ("halloween", "activity_hallowmas_exp", "level", "万圣节经验无产出源"),
    26305: ("halloween", "activity_hallowmas_exp", "all", "同上（一键）"),
    26309: ("halloween", "activity_hallowmas_achievement", "level", "万圣节成就无产出源"),
    25059: ("refresh_dungeon", "activity_refresh_dungeon_dun", "settle", "副本结算事件未回写完成度"),
    35415: ("game_2048", "activity_game_2048", "settle", "2048 结算分数未回写完成度"),
}

#: cs -> fn(ctx, cs, act_id) -> int|None。默认空：**没有任何待接条目能发奖**。
PROGRESS_PROVIDERS = {}


def register_progress_provider(cs, provider):
    """接入一条待接领奖/结算的真值源；`provider=None` 可显式撤销。

    调用方契约（必须遵守，否则等于重开越级资损）：
      * 只返回本服真实事件/账本派生的已解锁档位（int >= 0）；
      * 拿不到真值就返回 `None`，不要返回「猜的 0」以外的兜底；
      * 同一 act_id 的结果必须稳定可重放（幂等由 activity_claims 保证）。
    """
    k = int(cs)
    if provider is not None and not callable(provider):
        raise TypeError("provider must be callable or None")
    if provider is None:
        PROGRESS_PROVIDERS.pop(k, None)
    else:
        PROGRESS_PROVIDERS[k] = provider
    return k


# ---------------------------------------------------------------- 幂等落盘
def _claims(ctx):
    """当前账号的领取记录（惰性从 store 读一次）。

    缓存按 store 目录分键：`_STORE` 是模块级字典，若只用一个 key，同一进程里
    多个账号（或自检里的多个临时目录）会互相串数据 —— 表现为「明明没领过却
    幂等跳过」。
    """
    st = getattr(ctx, "store", None)
    if st is None:
        return _STORE.setdefault("__nostore__", {})
    key = getattr(st, "dir", None) or "__nostore__"
    if key not in _STORE:
        try:
            _STORE[key] = st.load(DOMAIN, {}) or {}
        except Exception:
            _STORE[key] = {}
    return _STORE[key]


def _save(ctx):
    st = getattr(ctx, "store", None)
    if st is None:
        return
    key = getattr(st, "dir", None) or "__nostore__"
    try:
        st.save(DOMAIN, _STORE.get(key) or {})
    except Exception as e:
        print("[!] activity_claims 落盘失败: %s" % e)


def _taken(ctx, act_id, level):
    d = _claims(ctx).get(str(act_id)) or {}
    return int(level) in [int(x) for x in (d.get("levels") or [])]


def _mark(ctx, act_id, level):
    d = _claims(ctx).setdefault(str(act_id), {})
    lv = d.setdefault("levels", [])
    if int(level) not in [int(x) for x in lv]:
        lv.append(int(level))
        lv.sort()
    _save(ctx)


def _bump_circle(ctx, act_id):
    d = _claims(ctx).setdefault(str(act_id), {})
    d["circle"] = int(d.get("circle") or 0) + 1
    _save(ctx)
    return d["circle"]


# ---------------------------------------------------------------- 回包构造

def _build(ctx, cs, ret, rewards=None, diff_bytes=None):
    """统一走 `feature_restore.build_write_ack`（2026-11-19 框架收口）。

    这一段曾经自己拼 json_format + 手置 flag，踩过「flag 16 置了但 resource 为空」
    和「字段名 rewards/reward 不统一」两个坑；现在全部交给统一构造器，
    本函数只负责把 cs 换成配对的 SC。
    """
    sc = REG.pair_sc(cs) or (cs + 1)
    out = build_write_ack(ctx, sc, ret=ret, rewards=rewards, diff=diff_bytes)
    return out


def _grant(ctx, items):
    """发奖：走 live（自动记账）→ 返回 (rewards_map, diff_bytes)。"""
    live = getattr(ctx, "live", None)
    if live is None or not items:
        return {}, None
    touched = live.add_items(list(items), reason="activity_claim")
    if not touched:
        return {}, None
    rewards = {}
    for iid in touched:
        rec = (live.res.get("backpack") or {}).get(str(iid)) or {}
        rewards[str(int(iid))] = int(rec.get("count") or 0)
    try:
        diff = live.res_diff_payload(item_ids=touched)
    except Exception:
        diff = None
    return rewards, diff


def _merge(dst, src):
    for k, v in (src or []):
        dst[int(k)] = dst.get(int(k), 0) + int(v)
    return dst


# ---------------------------------------------------------------- 各形态
def _claim_levels(ctx, cs, act_id, want_level=None, table=None):
    """通用按档领取（level / all 两种）。"""
    rows = _rows_of(table, act_id)
    if not rows:
        ctx.log("[活动领奖] cs=%s act=%s 无配置，拒绝" % (cs, act_id))
        return _build(ctx, cs, ERR_NO_ACT_CFG)

    # 替代规则（非官服）：进度真值 = provider（待接 15+2）或已领档位账本（已验收 12 条）。
    # 真值源是落盘的领取记录；本服无活动 token/exp 产出，官服 need 分值不可核验。
    prog = _progress_of(ctx, act_id, cs=cs)
    if prog is None:
        # 无真值：不发奖、不写账。这里必须 early-return，绝不能回退成 prog=0，
        # 否则待接活动会被「下一档=1」当成已解锁而白发奖励。
        ctx.log("[活动领奖] cs=%s act=%s 无可信完成度真值（provider 返回 None），拒绝发奖"
                % (cs, act_id))
        return _build(ctx, cs, ERR_OK)
    next_level = int(prog) + 1

    pairs = []
    for idx, row in enumerate(rows):
        lv = _level_of(row, idx)
        if want_level is not None and lv != int(want_level):
            continue
        items = _items_of(row)
        if not items:
            continue
        if _taken(ctx, act_id, lv):
            continue
        # 越级（超过下一档）一律跳过；all 模式天然只发下一档，不搬空配置。
        if lv > next_level:
            continue
        pairs.append((lv, items))

    if not pairs:
        if want_level is not None:
            # 档位不存在 vs 已领/越级：前者是配置缺失，后两者幂等成功（空包）
            exists = any(_level_of(r, i) == int(want_level)
                         for i, r in enumerate(rows))
            return _build(ctx, cs, ERR_OK if exists else ERR_NO_ACT_CFG)
        return _build(ctx, cs, ERR_OK)

    merged = {}
    for _lv, items in pairs:
        _merge(merged, items)
    rewards, diff = _grant(ctx, merged.items())
    if not rewards:
        return _build(ctx, cs, ERR_OK)
    for lv, _items in pairs:
        _mark(ctx, act_id, lv)
    ctx.log("[活动领奖] cs=%s act=%s 领取 %d 档，发放 %s"
            % (cs, act_id, len(pairs), rewards))
    return _build(ctx, cs, ERR_OK, rewards=rewards, diff_bytes=diff)


# ---------------------------------------------------------------- handler 工厂
def _mk_level(table):
    def _h(ctx, cs, payload):
        req = decode_req(cs, payload)
        act_id = int(getattr(req, "actId", 0) or 0) if req is not None else 0
        lv = int(getattr(req, "level", 0) or 0) if req is not None else 0
        if act_id <= 0:
            return _build(ctx, cs, ERR_INVALID_ID)
        if lv <= 0:
            return _build(ctx, cs, ERR_INVALID_ID)
        return _claim_levels(ctx, cs, act_id, want_level=lv, table=table)
    return _h


def _mk_all(table):
    def _h(ctx, cs, payload):
        req = decode_req(cs, payload)
        act_id = int(getattr(req, "actId", 0) or 0) if req is not None else 0
        if act_id <= 0:
            return _build(ctx, cs, ERR_INVALID_ID)
        return _claim_levels(ctx, cs, act_id, table=table)
    return _h



# ---------------------------------------------------------------- 注册表
#: cs -> (family, table, mode)
CLAIMS = {
    # 赛季（沉梦迎光一族）：档位 / 一键 / 循环
    38000: ("season", "activity_season_reward", "level"),
    38002: ("season", "activity_season_reward", "all"),
    38004: ("season", "activity_season_reward", "all"),
    # 嘉年华
    25083: ("carnival", "activity_carnival_exp", "level"),
    25085: ("carnival", "activity_carnival_exp", "all"),
    25090: ("carnival", "activity_carnival_exp", "all"),
    # 阵营英雄（本篇 + Lite）：令牌档位
    33752: ("hero_token", "activity_hero_token_reward", "level"),
    33754: ("hero_token", "activity_hero_token_reward", "all"),
    33762: ("herolite_token", "activity_herolite_token_reward", "level"),
    33764: ("herolite_token", "activity_herolite_token_reward", "all"),
    # 通用任务战令
    26430: ("quest_bp", "activity_general_quest_bp", "all"),
    33221: ("quest_bp", "activity_general_quest_bp", "all"),
    # 限时周问答（2026-11-24）：真值源由 activity_answer 域经
    # register_progress_provider(35232) 注入（本期答对数），专用 handler 也
    # 在该模块（needScore 分档不是本引擎的 level 语义）。已从 PENDING 移出。
    35232: ("answer", "activity_answer_reward", "level"),
}


def _hero_token_handler(table):
    """阵营令牌：level 字段是 tokenRewardLv。"""
    def _h(ctx, cs, payload):
        req = decode_req(cs, payload)
        act_id = int(getattr(req, "actId", 0) or 0) if req is not None else 0
        lv = int(getattr(req, "tokenRewardLv", 0) or 0) if req is not None else 0
        if act_id <= 0:
            return _build(ctx, cs, ERR_INVALID_ID)
        if lv <= 0:
            return _claim_levels(ctx, cs, act_id, table=table)
        return _claim_levels(ctx, cs, act_id, want_level=lv, table=table)
    return _h


def _quest_bp_handler(table):
    """通用任务战令：CS 带 point/term，SC 回 rewards。"""
    def _h(ctx, cs, payload):
        req = decode_req(cs, payload)
        act_id = int(getattr(req, "actLongId", 0) or 0) if req is not None else 0
        if act_id <= 0:
            return _build(ctx, cs, ERR_INVALID_ID)
        return _claim_levels(ctx, cs, act_id, table=table)
    return _h


def register_all(verbose=False):
    """注册领奖类 Feature；必须在 `activity_handler.register_all` 之前调用。"""
    n = 0
    for cs, (family, table, mode) in sorted(CLAIMS.items()):
        if REGISTRY.get(cs) is not None:
            continue
        if family in ("hero_token", "herolite_token"):
            h = _hero_token_handler(table)
        elif family == "quest_bp":
            h = _quest_bp_handler(table)
        elif mode == "level":
            h = _mk_level(table)
        else:
            h = _mk_all(table)
        REGISTRY.register(Feature(
            "activity_claim_%s_%s" % (family, cs), [cs], DOMAIN, "P1",
            h, shape_from="config:%s" % table))
        n += 1
    if verbose:
        print("[*] 活动领奖引擎已登记 %d 条 CS" % n)
    return n


# ---------------------------------------------------------------- 自检辅助
def coverage():
    """返回 {cs: family}，供审计/自检核对「哪些领奖 CS 已真实现」。"""
    return {cs: v[0] for cs, v in CLAIMS.items()}


def pending_coverage():
    """返回 {cs: (family, gap)}，供审计核对「接口已留、真值未接」的 17 条。"""
    return {cs: (v[0], v[3]) for cs, v in PENDING_CLAIMS.items()}


def interface_status():
    """一次性给出框架状态：已接管 / 待接（已注册 provider）/ 待接（空槽）。"""
    return {
        "接管": sorted(CLAIMS),
        "待接已注册": sorted(c for c in PROGRESS_PROVIDERS if c in PENDING_CLAIMS),
        "待接空槽": sorted(c for c in PENDING_CLAIMS if c not in PROGRESS_PROVIDERS),
    }


if __name__ == "__main__":
    print(json.dumps({"claims": coverage(), "registered": register_all(True)},
                     ensure_ascii=False, indent=1))
