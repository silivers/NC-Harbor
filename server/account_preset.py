#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号建档的两个固定动作（2026-11-25 用户视角重构：取消模板选择）。

从玩家视角，建号就两件事：
  * :func:`build_fresh`  —— 新建用户/新游戏：建一个真·新号开局账号。
    开局状态由官服全新账号抓包真值 ``server/data/newaccount_truth.json``
    驱动（3 初始角色 / 29 功能 / 42 背包 / 370 已接任务 / 新号货币），
    按账号级 fresh 开关在 10005 patch 链末尾裁剪；不回放字节、不搬账号数值、
    不动全局基线。
  * :func:`unlock_full`  —— 快速开局：把**当前账号**做成满级爽玩档
    （93 角色 70 级 / 5 星 / 5 潜能 + 主货币拉满），落在本账号 write/，
    不新建账号、不碰全局 config。

设计红线（为什么不碰全局 config / baseline）：
  * 所有参数只落**账号级**：等级/星级/潜能写 ``write/hero_state.json``，
    资源写 ``write/resource.json``，登录注入器按账号目录纯读采纳
    （见 nc_handlers 构造 UnlockInjector 时的 up.setdefault(write_base)），
    绝不动全局 ``config.json`` 的 unlock.* —— 那会污染所有已有账号。
    全局显示层的全解锁由「显示解锁」页单独承载，二者正交。
  * 角色 id 取 ``unlock_data.json`` 的 93 个真值，不臆造。

历史：本模块此前提供 PRESETS（blank/full/raid/custom）+ describe + 参数覆盖
机制，供前端「新建用户」弹窗选模板。2026-11-25 按用户决策移除：账号建好后
可在「功能」页调整角色数量/资源，建号阶段不需要模板。核心写入逻辑原样保留
在上述两个函数里，自检见 检查脚本 / 检查脚本。
"""
import os
import json

import hero_state as HS
import live_state as LS

HERE = os.path.dirname(os.path.abspath(__file__))
UNLOCK_DATA = os.path.join(HERE, "unlock_data.json")

# 主货币（货币即物品，1001/1002/1003 带 sheet；见 live_state / BOUNDARIES）
CURRENCY_IDS = (1001, 1002, 1003)

# 满级爽玩档的固定力度（原 full 模板参数，去掉覆盖机制后写死）
FULL_LEVEL = 70
FULL_STAR = 5
FULL_POTENTIAL = 5
FULL_CURRENCY = 9999999


def hero_ids():
    """真值角色 id 清单（unlock_data.json 的 93 个）。"""
    try:
        d = json.load(open(UNLOCK_DATA, encoding="utf-8"))
        return [int(x) for x in (d.get("hero_ids") or []) if int(x) > 0]
    except Exception:
        return []


def build_fresh(write_dir):
    """建真·新号开局（唯一建号动作）。

    不写任何角色/货币覆盖，只开 fresh 开关 + 把新号背包真值落到账号级
    resource.json。开局状态（3 角色/29 功能/370 任务）由 account_progress 的
    10005 裁剪层按 newaccount_truth 真值一次性下发；避免把 93 角色 setter 值
    写进 resource 又与新号背包真值打架。背包余额真相由 live/resource.json 管。

    返回 ``(ok, detail)``；缺 write_dir / 真值模板时不建半成品账号。
    """
    if not write_dir:
        return False, "缺少账号 write 目录（拒绝写全局）"
    import account_progress as AP
    from feature_restore import FeatureStore
    truth = AP.fresh_truth()
    if not truth:
        return False, "真·新号真值模板缺失，拒绝臆造开局状态"
    AP.set_fresh(FeatureStore(write_dir), True)
    # 新号货币/背包真值落到账号级 resource.json（登录 live.patch 会覆盖显示），
    # 保证「显示 = 余额真相」。用官方 setter：先按真值调整每个初始物品。
    live = LS.LiveState(base=write_dir)
    for iid, node in (truth.get("backpack") or {}).items():
        target = int((node or {}).get("count") if isinstance(node, dict) else node)
        cur = int((live.res.get("backpack") or {}).get(str(iid), {}).get("count") or 0)
        if target != cur:
            live.add_item(int(iid), target - cur, reason="preset:blank:newaccount")
    return True, {"kind": "fresh", "fresh": True,
                  "heroes": len(truth.get("hero") or {}),
                  "write_dir": write_dir}


def seed_fresh_sections(account_paths, truth=None):
    """建全新账号时把 sections.json 的 10005 裁成真·新号底子并原子落盘。

    路线 B（2026-11-25）的地基：让新号从**文件层**就是新号，而不是每次登录
    靠 ``apply_fresh_to_dict`` 在 10005 patch 链末尾运行时裁剪。落盘裁剪后，
    UnlockInjector 才能对 fresh 账号整体停手（跳过 16 步全解锁注入），
    否则注入器每次仍会把 93 角色/207 功能/200 章节写回。

    ★ 与运行时裁剪共用同一函数 ``AP.apply_fresh_to_dict``，杜绝两份逻辑分叉
      （硬编码 102 功能位 / 30014 引导任务也在其中，两处自动一致）。

    硬约束：
      * 只在 ``account_paths.sections_path`` **不存在**时执行 —— 绝不覆盖已有
        账号的 sections.json（switch/import/restore/ensure_default 都不会触发）；
      * 目标路径完全由传入的 AccountPaths 派生（不硬编码、不用 import 期常量，
        检查时可替换）；
      * 只裁 10005 的 ``frames[0]``，其余 47 个分片原样保留；
      * truth 缺失 / 模板无 10005 / 任何异常 → fail-open 返回 False，由调用方
        回退到普通模板复制，绝不落一个空壳 sections.json。

    返回 ``(ok, detail)``。
    """
    if account_paths is None or not getattr(account_paths, "id", None):
        return False, "账号 id 为空（拒绝裁剪）"
    target = getattr(account_paths, "sections_path", None)
    if not target or os.path.exists(target):
        return False, "sections.json 不存在守卫未通过（拒绝覆盖已有账号）"
    # 源模板从 SAVES_ROOT 下任一其他账号复制（运行时读 account_store.SAVES_ROOT，
    # 便于 检查时替换；与 account_store._seed_template 同源）。
    try:
        import account_store as AC
        saves_root = AC.SAVES_ROOT
        src = None
        for cand in sorted(os.listdir(saves_root)):
            csec = os.path.join(saves_root, cand, "sections.json")
            if cand != account_paths.id and os.path.exists(csec):
                src = csec
                break
        if not src:
            return False, "无可用模板源（真·首次账号保持空起步）"
    except Exception as e:
        return False, "模板源查找失败: %s" % e
    # truth=None 语义 = fail-open（契约见方案 §2.2）：调用方负责显式加载真值，
    # 缺失就不落裁剪文件，绝不裁成空壳。
    if not truth:
        return False, "真·新号真值模板缺失（fail-open，不裁剪）"
    try:
        import account_progress as AP
        with open(src, "r", encoding="utf-8") as f:
            sections = json.load(f)
        node = sections.get("10005") or {}
        frames = node.get("frames") or []
        if not frames or not isinstance(frames[0], dict):
            return False, "模板 10005 帧缺失（fail-open，不裁剪）"
        # 原地裁剪唯一帧；apply_fresh_to_dict 幂等、空域跳过、纯函数语义。
        AP.apply_fresh_to_dict(frames[0], truth)
        # 原子写：tmp + os.replace（参考 account_store 的落盘范式）。
        tmp = target + ".fresh.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sections, f, ensure_ascii=False)
        os.replace(tmp, target)
        return True, {"kind": "fresh_sections", "cropped": "10005",
                      "hero": len(truth.get("hero") or {}),
                      "function": len(truth.get("functions") or {}) + 1,
                      "quest": len(truth.get("quests") or {}) + 1,
                      "sections_path": target}
    except Exception as e:
        # 失败时清掉可能残留的 tmp，绝不留下半成品。
        try:
            if os.path.exists(target + ".fresh.tmp"):
                os.remove(target + ".fresh.tmp")
        except Exception:
            pass
        return False, "落盘裁剪失败（fail-open）: %s" % e


def unlock_full(write_dir):
    """把指定账号做成满级爽玩档（快速开局：作用于当前账号，不新建）。

    93 角色 70 级 / 5 星 / 5 潜能 + 主货币 9999999，全部用官方 setter
    （带账本幂等）写进账号级 write/，不碰全局 config、不影响其他账号。
    返回 ``(ok, detail)``。
    """
    if not write_dir:
        return False, "缺少账号 write 目录（拒绝写全局）"
    ids = hero_ids()
    if not ids:
        return False, "角色真值清单为空（unlock_data.json 缺失），拒绝臆造角色 id"

    st = HS.HeroStateStore(write_dir)
    for hid in ids:
        st.set_level(hid, FULL_LEVEL, source="preset:full",
                     idem_key="preset:full:level:%s" % hid)
        st.set_star(hid, FULL_STAR, source="preset:full",
                    idem_key="preset:full:star:%s" % hid)
        st.set_potential(hid, FULL_POTENTIAL, source="preset:full",
                         idem_key="preset:full:potential:%s" % hid)

    live = LS.LiveState(base=write_dir)
    base = live.baseline_resource().get("backpack") or {}
    for cid in CURRENCY_IDS:
        cur = int((base.get(str(cid)) or {}).get("count") or 0)
        delta = FULL_CURRENCY - cur
        if delta:
            live.add_item(cid, delta, reason="preset:full:currency")

    # 关键：清掉 fresh 开关。fresh=True 会让 UnlockInjector.patch() 对全部
    # 下行帧整体停手（见 unlock_inject.py:547），于是这里写进去的 93 角色/
    # 满级数值在下一次登录时被整段放行原包覆盖 —— 表现就是「点了快速开局，
    # 账号全解锁却没生效」。爽玩档与「真·新号裁剪」互斥，必须显式关掉。
    # 只作用于本账号 write/，与 build_fresh 设置 fresh 的路径对称。
    import account_progress as AP
    from feature_restore import FeatureStore
    AP.set_fresh(FeatureStore(write_dir), False)

    # 爽玩档同时跳过所有教程：画质选择窗 + 新手行动/教学关卡 + 首战引导。
    # 只作用于本账号 write/skip_tutorial.json，与 fresh 开关对称、可单独回退。
    import feature_skip_tutorial as FST
    FST.set_enabled(FeatureStore(write_dir), True)

    return True, {"kind": "full", "heroes": len(ids),
                  "level": FULL_LEVEL, "star": FULL_STAR,
                  "potential": FULL_POTENTIAL, "currency": FULL_CURRENCY,
                  "fresh": False, "skip_tutorial": True,
                  "write_dir": write_dir}
