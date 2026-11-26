#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新手引导完成上报 33401（CS_GUIDE_TriggerComplete → SC_GUIDE_TriggerComplete 33402）。

## 为什么要这条（2026-11-25 玩家视角补齐）

官服全新账号抓包 newaccount.pcap 实证：新号走新手探索、通关某关后客户端上报
`CS_GUIDE_TriggerComplete{id:108}`，服务端回 **0B 空包**（ret 默认 0）。
这是「触发式引导播完一条 → 服务端记账」的真实写链，本服此前**无 handler**
（协议在 nc_registry 登记了但从没人处理），且 `10005.userBrief.userBase.triggerGuidance`
被 `nc_state.user_brief()` 全量标 true 55 条（老账号静默修复），所以本服从来
没有「引导播完记一笔、重登不重播」的能力。

## 真值与边界

* 官服新号 triggerGuidance = **空 map**（一条都没播）；老号抓包 41 条；
  本服老账号约定 55 条全 true（静默，防 UX-15 遮罩吃点击，已真机验证的兜底）。
* fresh 账号（真·新号）应走「空起步 + 逐条记账」：
  - 10005 下发 `triggerGuidance` = 本账号已完成的引导 id（初始为空）；
  - 客户端按条件渐进触发（不是登录即全弹：id 108 条件是 SectorStage，
    通关对应关卡才触发），不会因全解锁同时满足 55 条而连锁弹窗；
  - 33401 上报 → 落 `write/guide.json` → 回 33402 空包；
  - 重登从 guide.json 回填，已播的不重播（重登保持）。
* 非 fresh 账号**完全不动**：维持 nc_state 全量 55 条 true 静默，
  不把已修的 UX-15 卡死引回来。

## 为什么空 map 不等于 UX-15 卡死

UX-15 已排除「triggerGuidance 空」为根因（问题记录：页级初始化协程中断，
M1 方向，与引导无关）。`GuideManager.InitCompleteTriggerGuide` 对空 map 只是把
`__allTriggerGuideComplete=false`，之后 `HandleTriggerGuide` 按
`FuncUnlock/SectorStage/HasItem/...` 条件**逐条**触发，不是登录瞬间全弹。
真·新号按此渐进播放才是官服行为。

落盘：`write/guide.json` = `{"_inited":true,"completed":{"108":ts,...}}`，
由 FeatureStore 自动记 state_change 差分，与其他账号级状态同构。
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "guide"
DETAIL_CS = 33401
DETAIL_SC = 33402


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _state(ctx):
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if not st.get("_inited"):
        st = {"_inited": True, "completed": {}}
        _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _ack(ctx, sc_cmd):
    """33402 官服 0B 空包（ret 默认 0）；build 不置任何 flag。"""
    raw, _ = Response.build(sc_cmd)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "guide")]


def _trigger_complete(ctx, cs_cmd, payload):
    """33401 CS_GUIDE_TriggerComplete{id} → 33402，落账号级完成标记。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    gid = _int(getattr(req, "id", 0))
    if gid <= 0:
        ctx.log("[引导] 忽略非法 guide id=%s" % gid)
        return _ack(ctx, DETAIL_SC)
    st = _state(ctx)
    completed = st.setdefault("completed", {})
    if str(gid) not in completed:
        completed[str(gid)] = int(time.time())
        _save(ctx, st)
        ctx.log("[引导] 完成 id=%s（累计 %d 条）" % (gid, len(completed)))
    else:
        ctx.log("[引导] id=%s 已完成（幂等跳过）" % gid)
    return _ack(ctx, DETAIL_SC)


# ---------------------------------------------------------------- 10005 回灌
def completed_map(store):
    """账号完成的引导 id → 完成时间（未建档返回空）。"""
    if store is None:
        return {}
    try:
        st = store.load(STATE_FILE) or {}
        return {str(k): int(v) for k, v in (st.get("completed") or {}).items()}
    except Exception:
        return {}


def patch_sync_user_data(d, store, *, fresh=False):
    """10005 回填 userBrief.userBase.triggerGuidance。

    只有 fresh 账号才有意义：从空起步，把已完成的引导 id 标 true，实现
    「播一条记一条、重登不重播」。非 fresh 账号保持 nc_state 全量 55 条 true
    静默不动（改它会把 UX-15 引回来）。返回是否改动。
    """
    if not fresh:
        return False
    comp = completed_map(store)
    # 必须 setdefault 挂回 d：user_brief() 在 all_story=False 时不出 userBase，
    # 用 `or {}` 取到的是游离 dict，改了也不会挂回包（曾踩过这个静默失败）。
    wb = d.setdefault("userBrief", {})
    if not isinstance(wb, dict):
        return False
    ub = wb.setdefault("userBase", {})
    if not isinstance(ub, dict):
        return False
    # 真·新号：以 guide.json 为唯一完成真相源。空 map = 一条都没播（官服新号
    # 真值），客户端 GuideManager 逐条按条件触发，不是登录瞬间全弹。
    # 完成一条 → 33401 落盘 → 重登回填 true → 不重播（重登保持）。
    ub["triggerGuidance"] = {str(k): True for k in comp}
    return True


def register_all():
    REGISTRY.register(Feature(
        "guide_trigger_complete", [DETAIL_CS], STATE_FILE, "P2",
        _trigger_complete,
        shape_from="GuideManager:33401 CS_GUIDE_TriggerComplete"))


register_all()
