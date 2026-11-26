#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置类 4 条协议缺口（28 条真该补之第三批 A，2026-11-21）。

覆盖：29314 因子卡起始列表、34521 英雄回归详情、
      33453 日常挑战 Start、34004 周常挑战 Start。

====================  ==========  ============================================
CS                    SC          关键约束（崩溃边界 / 真值）
====================  ==========  ============================================
29314 GetReinforce_StartList 29315  factorCardStartData repeated（空安全）
34521 HEROREVERT_Detail  34522      data repeated（空安全，官服抓包即空包）
33453 DAILYCHALLENGE_Start 33454    explorationStart.detail 必须完整（否则崩）
34004 WEEKLYCHALLENGE_Start 34005   同 33453
====================  ==========  ============================================

## 33453/34004 的强前置（PITFALLS BF）

客户端 `RecvEnterExploration(msg)` → `__NewExploration(msg.detail, false)`，
后者的无保护二级索引包括：
  msg.epMap.dungeonId / .logic、msg.epStc.formId、
  `pairs(msg.epRoleStc.heroes)`、msg.epBattleGrid / .epStmGoods / .astAv /
  .epWCscore / .epEffect 等。
⇒ **不能只回 `explorationStart:{}`（1a00）** —— 那样 detail 为空必崩。
本模块复用官服 30312 详情的 11 段基线（exploration_base.json），并把基线
缺失但 __NewExploration 会索引的子消息补成**空实例**（只防 nil，不编造数值）。

## 真值口径

- 29314：account 已保存的因子卡起始编队（无则空组）+ 配置 slots_num；
- 34521：account 回归活动状态（无则空列表，与官服抓包空包一致）；
- 33453/34004：formId 回显 CS，detail 用官服基线 + 空实例（诚实占位，
  不编造玩家局内进度）。

真值口径（2026-11-21 复核，P1-02B 2026-11-22 接入）：
- 29310→29311 `SC_Quest_Reinforce_Over`：`['factorCard','ret']`，运行时 pb **无
  syncUpdateDiff**；客户端 `ReinforceNetCtrl.lua:77-85` 虽调 `HandleDiff(msg.syncUpdateDiff)`
  但恒 nil。本帧只回 `ret=0` + `factorCard.SetInParent()`（防 singular nil），
  **不构造 diff、不发假奖励**；奖励若要发必须另走真发货帧，本任务不发。
    - 34010→34011 `SC_WEEKLYCHALLENGE_ScorePreview`：`['ret','syncUpdateDiff','score']`。
      score 按 `weekly_challenge_score` 表对请求 `valid.score[]`（原始次数）逐项折算：
      乘该行 unit_score、受 max_score 限幅后累加（证据链见函数 docstring）；配置
      查不到/请求无项就 score=0，**不编造 score**；不构造 diff。
二者已接入 SPECS/REGISTRY。真需抓包的是 35008/30403/30415/30419，本模块不接管。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import json  # noqa: E402
from google.protobuf import json_format  # noqa: E402

import exploration as explr  # noqa: E402
from nc_registry import REG  # noqa: E402
from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

SPECS = {
    29310: ("reinforce_over", 29311),
    29314: ("factor_start_list", 29315),
    34521: ("hero_revert_detail", 34522),
    33453: ("daily_challenge_start", 33454),
    34004: ("weekly_challenge_start", 34005),
    34010: ("weekly_score_preview", 34011),
}


def _cfg(name):
    try:
        import config_tables as C
        return C.get(name)
    except Exception:
        return None


def _cfg_rows(name):
    v = _cfg(name) or []
    if isinstance(v, list) and len(v) == 1 and isinstance(v[0], list):
        return v[0]
    return v if isinstance(v, list) else []


def _cfg_map(name):
    """把 `{id: row}` 配置表按整数 id 建索引；非 dict 表返回空（不猜值）。"""
    v = _cfg(name)
    if not isinstance(v, dict):
        return {}
    out = {}
    for k, row in v.items():
        try:
            out[int(k)] = row
        except (TypeError, ValueError):
            continue
    return out


def _emit(ctx, sc, fill=None, tag="config_gaps"):
    data, _ = Response.build(sc, fill=fill)
    if data is None:
        return None
    return [ctx.emit(sc, data, tag)]


# ---------------------------------------------------------------- 完整 detail
def _full_detail(ctx):
    """完整 ExplorationDetail：官服 11 段基线 + __NewExploration 所需空实例。"""
    with open(os.path.join(os.path.dirname(__file__), "data",
                           "exploration_base.json"), encoding="utf-8") as f:
        det = json.load(f)["detail"]
    det = dict(det)
    # 会话真值覆盖（与 30312/30483 同源）
    try:
        # 2026-11-24：FeatureContext 没有 writers，旧版 AttributeError 被吞后
        # 落到 server/expl_session.json（跨账号）。统一用 store.dir。
        wd = getattr(getattr(ctx, "store", None), "dir", None)
        path = os.path.join(wd, "expl_session.json") if wd else None
        expl = explr.ExplorationState.load(session_path=path)
        if getattr(expl, "map_json", None):
            det["epMap"] = expl.map_json
        if getattr(expl, "grid_json", None):
            det["epGrid"] = expl.grid_json
    except Exception:
        pass
    # 基线缺失但客户端 __NewExploration 会索引的子消息 → 空实例（防 nil，不造值）
    for key in ("epBattleGrid", "epStmGoods", "astAv", "epEffect", "epResident"):
        det.setdefault(key, {})
    det.setdefault("epWCscore", 0)
    return det


# ---------------------------------------------------------------- 各条处理
def _factor_start_list(ctx, cs, payload, sc):
    # repeated 空 → 客户端每个 slot 走 else 填默认空组（不崩）。
    # account 有编队时由 29306/feature_factor_card 那条链提供，此处不强造。
    return _emit(ctx, sc, tag="config_gaps:factor_start")


def _hero_revert_detail(ctx, cs, payload, sc):
    # 官服抓包 34522 即空包；data repeated 空 → pairs({}) 安全。
    return _emit(ctx, sc, tag="config_gaps:hero_revert")


def _reinforce_over(ctx, cs, payload, sc):
    """29311：ret=0 + `factorCard` 空实例（防客户端 singular nil）。

    运行时 pb 只有 factorCard/ret、**无 syncUpdateDiff**；客户端
    `ReinforceNetCtrl.lua:77-85` 调 HandleDiff(msg.syncUpdateDiff) 恒 nil。
    本帧不构造任何 diff、不发假奖励；奖励须另走真发货帧（本任务不发）。
    """
    def _fill(m):
        m.factorCard.SetInParent()

    return _emit(ctx, sc, fill=_fill, tag="config_gaps:reinforce_over")


def _weekly_score_preview(ctx, cs, payload, sc):
    """34011 score：按 `weekly_challenge_score` 配置对 `valid.score[]` 折算。

    ★ 永久真值记录（P1-02B，证据链经 team-lead 独立复核）：请求
    `valid.score` 是 protobuf map<int32,int32>（scoreId → **原始次数**），
    必须乘配置 `unit_score` 才是分值。四条独立证据：
      1. 本地化（server/data/lang_zh.json）：id1=251215「清理中级冲突区次数」、
         id2=335844「清理高级冲突区次数」、id4/5/6=102413/433685/112001
         「结算时蓝色/紫色/橙色函数数量」——全是次数/数量语义，不是分值；
      2. 上报点：analysis/luascripts_dec/GamePlay.SkillScripts 多处
         `LuaSkillCtrl:SetGameScoreValue(2, self.timeValue // 15)` /
         `SetGameScoreValue(4, self.barProgress/1000/80)`，传入的是原始次数；
      3. 配置 weekly_challenge_score 自带 unit_score（id1=10、id2=25、id6=30）
         与 max_score（9000），即「次数→分值」的折算与封顶规则就在表里；
      4. UI 反证：`UINWCDebuffResultItem.lua:52,75` 用
         `resultItemData.score // cfg.unit_score` 反推展示次数。
    实现：每项 scoreId 必须命中配置且 unit_score>0，points=value*unit_score，
    再按该档 max_score 限幅后累加；配置查不到/unit_score 缺失/请求无项 →
    score=0，**不编造 score**。ret=0 由 Response.build 统一置位；不构造 diff。
    """
    rows = _cfg_map("weekly_challenge_score")
    req = decode_req(cs, payload)
    total = 0
    valid = getattr(req, "valid", None) if req is not None else None
    scores = getattr(valid, "score", None)  # protobuf map<int32,int32>
    if scores is not None:
        for sid, value in scores.items():
            row = rows.get(int(sid))
            if row is None:
                continue
            unit = int(row.get("unit_score") or 0)
            if unit <= 0:
                continue
            value = int(value)
            if value <= 0:
                continue
            points = value * unit
            cap = int(row.get("max_score") or 0)
            total += min(points, cap) if cap > 0 else points
    score = max(0, int(total))

    # 账号级落盘副作用（只记原始次数，折算规则留给读点；不改变上面的折算与回包）。
    # 拿不到 ctx/write_dir 时降级不写，但用可见告警而不是静默吞异常。
    try:
        import weekly_challenge as WC
        wd = getattr(getattr(ctx, "store", None), "dir", None)
        if wd and scores is not None:
            raw = {}
            for sid, value in scores.items():
                try:
                    k, v = int(sid), int(value)
                except (TypeError, ValueError):
                    continue
                if k > 0 and v > 0:
                    raw[k] = v
            if raw:
                WC.record_scores_to(wd, raw, source="weekly_score:34010")
    except Exception as e:
        print("[!] 周挑战积分落盘失败（不影响回包）: %s" % e)

    def _fill(m):
        m.score = score

    return _emit(ctx, sc, fill=_fill, tag="config_gaps:weekly_score")


def _challenge_start(cs):
    def _h(ctx, cmd, payload, sc):
        req = decode_req(cmd, payload)
        form_id = int(getattr(req, "formId", 0) or 0) if req is not None else 0
        # 开局落盘副作用（只记 formId，不改回包）。缺 ctx/write_dir 降级不写。
        try:
            import weekly_challenge as WC
            wd = getattr(getattr(ctx, "store", None), "dir", None)
            if wd and form_id > 0:
                WC.record_attempt_to(wd, form_id, cs=cs,
                                     source="challenge_start:%d" % cs)
        except Exception as e:
            print("[!] 周挑战开局落盘失败（不影响回包）: %s" % e)
        det = _full_detail(ctx)
        if form_id > 0 and isinstance(det.get("epStc"), dict):
            det["epStc"]["formId"] = form_id
        cls = REG.msg_class(REG.fq_of(sc))
        m = cls()
        try:
            # ⚠️ 不能跨 SC 用 CopyFrom：pb 里 30302 的 SC_EXPLORATION_Start
            # 与 33454/34005 内嵌的同名类型是两个 descriptor 实例（upb 拒绝）。
            # 直接在目标 msg 的子消息实例上 ParseDict。
            json_format.ParseDict({"detail": det}, m.explorationStart,
                                  ignore_unknown_fields=True)
        except Exception as e:
            print("[!] %d explorationStart 装配失败: %s" % (cs, e))
            return None
        return [ctx.emit(sc, m.SerializeToString(), "config_gaps:challenge_start")]
    return _h


_HANDLERS = {
    "reinforce_over": _reinforce_over,
    "factor_start_list": _factor_start_list,
    "hero_revert_detail": _hero_revert_detail,
    "daily_challenge_start": _challenge_start(33453),
    "weekly_challenge_start": _challenge_start(34004),
    "weekly_score_preview": _weekly_score_preview,
}


def handle(ctx, cs_cmd, payload):
    spec = SPECS.get(int(cs_cmd))
    if spec is None:
        return None
    name, sc = spec
    return _HANDLERS[name](ctx, cs_cmd, payload, sc)


def register_all(verbose=False):
    n = 0
    for cs, (name, sc) in sorted(SPECS.items()):
        if REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(
            "config_gaps_%s" % name, [cs], "config_gaps", "P1", handle,
            shape_from="official_30312_detail + client __NewExploration BF guards"))
        n += 1
    if verbose:
        print("[*] 配置缺口 A 档已登记 %d 条 CS" % n)
    return n
