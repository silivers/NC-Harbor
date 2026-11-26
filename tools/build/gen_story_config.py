#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 story_rules.json —— 剧情结算的离线规则快照（提交进仓库）。

为什么需要这一步
----------------
`analysis/decompiled/configs/` 与 `state/` 都在 .gitignore 里（可再生解包产物 /
运行时数据）。服务端运行时如果直接读它们，换一台机器 / 清一次缓存就会
"剧情结算静默退化成空包"。所以把**最小必要的静态规则**固化成仓库内 JSON，
运行时只读 `story_rules.json`。

数据来源
--------
- `analysis/decompiled/configs/LuaConfigs.story_avg.lua`  2159 条 AVG
    → id / group_id / sectorId / type / rewardIds+rewardNums
- `analysis/decompiled/configs/LuaConfigs.task.lua`       4900 条任务
    → type=1 主线 186 条：next_task 链 + rewardIds/rewardNums
- `state/sections.json` 10005.questGroup.received          → 任务 aim 基线

产物结构
--------
{
  "_meta": {来源 / 生成时间 / 条数 / sha256},
  "avg":   {"<avgId>": {"g": group_id, "r": {itemId: num}, "s": sectorId, "t": type}},
  "quest": {"<taskId>": {"n": [nextTaskId...], "r": {itemId: num}, "a": aim}},
  "playable": [第一章 sectorId=1 的 avgId ...],
  "side": {
    "activity_levels": {"<actLongId>": [{"level":N,"r":{...},"avg":[avgId...]}]},
    "hero_tasks":      {"<heroId>:<indx>": {"r":{...},"param":N}},
    "playable":        [四类支线剧情代表 avgId ...]
  }
}

用法：
    py -3.13 gen_story_config.py            # 写 server/story_rules.json
    py -3.13 gen_story_config.py --print    # 只打印统计，不落盘
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import hashlib
import json
import os
import sys
import time

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, ".."))
CONFIGS = os.path.join(ROOT, "analysis", "decompiled", "configs")
SECTIONS = os.path.join(HERE, "state", "sections.json")
OUT = os.path.join(HERE, "story_rules.json")

from lua_table import load_bound  # noqa: E402


def _int(v, default=0):
    try:
        if v is None or isinstance(v, bool):
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


def _rewards(row, ids_key="rewardIds", nums_key="rewardNums"):
    """把 rewardIds/rewardNums 两个并行数组合成 {itemId: num}，同名累加。"""
    ids = row.get(ids_key) or []
    nums = row.get(nums_key) or []
    out = {}
    for i, raw_id in enumerate(ids):
        iid = _int(raw_id)
        num = _int(nums[i]) if i < len(nums) else 0
        if iid <= 0 or num <= 0:
            continue
        out[iid] = out.get(iid, 0) + num
    return {str(k): v for k, v in sorted(out.items())}


def _baseline_aims():
    """从登录包 10005 的 questGroup.received 读真实 aim 基线。"""
    try:
        sec = json.load(open(SECTIONS, encoding="utf-8"))
        rec = sec["10005"]["frames"][0]["questGroup"]["received"]
        return {str(k): max(1, _int(v.get("aim"), 1))
                for k, v in rec.items()}
    except Exception:
        return {}


def _as_ids(v):
    """把 avg_1(标量) / avg_2(数组) 统一成 int 列表。"""
    if v is None:
        return []
    if not isinstance(v, (list, tuple)):
        v = [v]
    out = []
    for x in v:
        i = _int(x)
        if i > 0:
            out.append(i)
    return out


def _side_rules(avg_cfg, avg, playable=()):
    """生成 E4 四条支线剧情的奖励规则 + 支线可播窗口。

    数据来源（全部是配置真值，不编造）：
    - `LuaConfigs.activity_interact_story_level.lua`：活动互动剧情的**逐档**
      `reward_ids/reward_nums` 与 `avg_1/avg_2` 播放链。
      26419 的 `rewards` 供 `BaseActivityStoryData:FinishTeamStoryCallback`
      拼奖励弹窗；`avg_1/avg_2` 才是客户端续播的剧情 id。
    - `LuaConfigs.training_task.lua`：93 个人形的 5 档「训练任务」真实奖励，
      键为 `heroId:indx`（正好对应 30027 的两个上行参数）。
    - 29009（妖精故事）/ 37057（战棋 AVG）的上行 storyId/avgId 直接复用
      `story_avg` 的 rewardIds/rewardNums（已在 `avg` 域里），不另建表。
    - 支线可播窗口：从四类支线各取代表 id，解除「全解锁把 2143 条 AVG
      全标已读 → 支线剧情一帧都播不了」的前置阻塞。
    """
    levels = {}
    p = os.path.join(CONFIGS, "LuaConfigs.activity_interact_story_level.lua")
    if os.path.exists(p):
        for act_id, rows in (load_bound(p) or {}).items():
            arr = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                arr.append({
                    "level": _int(row.get("level")),
                    "r": _rewards(row, "reward_ids", "reward_nums"),
                    "avg": _as_ids(row.get("avg_1")) + _as_ids(row.get("avg_2")),
                })
            if arr:
                levels[str(_int(act_id))] = arr

    hero_tasks = {}
    p = os.path.join(CONFIGS, "LuaConfigs.training_task.lua")
    if os.path.exists(p):
        for hid, rows in (load_bound(p) or {}).items():
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                key = "%s:%s" % (_int(row.get("hero_id"), _int(hid)),
                                 _int(row.get("indx")))
                r = _rewards(row, "rewardIds", "rewardCounts")
                if r:
                    hero_tasks[key] = {"r": r, "param": _int(row.get("param"))}

    # 支线可播窗口：四类各取代表，且必须真实存在于 story_avg（否则 10005
    # 的 avg.data 里没有这个 key，删了也没效果）。
    by_type = {}
    for k, v in avg.items():
        by_type.setdefault(int(v.get("t") or 0), []).append(int(k))
    side_playable = []
    # 活动互动剧情：优先用关卡表里明确引用的 avg_1/avg_2
    for arr in levels.values():
        for step in arr:
            for a in step["avg"]:
                if str(a) in avg and a not in side_playable:
                    side_playable.append(a)
    # 其余三类：type=3(支线/妖精) / type=6(活动) / type=7(节日剧情)
    for t in (3, 6, 7):
        picked = [i for i in sorted(by_type.get(t, []))
                  if i not in side_playable][:4]
        side_playable.extend(picked)
    side_playable = sorted(set(side_playable) - set(playable))

    return {
        "activity_levels": levels,
        "hero_tasks": hero_tasks,
        "playable": side_playable,
    }


def build():
    avg_path = os.path.join(CONFIGS, "LuaConfigs.story_avg.lua")
    task_path = os.path.join(CONFIGS, "LuaConfigs.task.lua")
    for p in (avg_path, task_path):
        if not os.path.exists(p):
            raise SystemExit("[!] 缺少反编译配置：%s\n"
                             "    请先跑 analysis/lua53_decompile.py 生成"
                             % p)

    avg_cfg = load_bound(avg_path)
    task_cfg = load_bound(task_path)
    aims = _baseline_aims()

    avg = {}
    for key, row in avg_cfg.items():
        aid = _int(row.get("id"), _int(key))
        if aid <= 0:
            continue
        r = _rewards(row)
        # activityReward* 是活动限定奖励，客户端只在对应活动开启时领取；
        # 离线单机不注入活动态，避免发不该发的道具。
        item = {"g": _int(row.get("group_id"), aid),
                "s": _int(row.get("sectorId")),
                "t": _int(row.get("type"))}
        if r:
            item["r"] = r
        avg[str(aid)] = item

    # 主线任务：先收集全部合法 task id，再过滤 next_task（客户端
    # OnRecvSyncUpdateDiff 对 update 的每个 key 都会查 ConfigData.task，
    # 查不到直接 error → 绝不能下发不存在的 id）
    all_task_ids = {_int(row.get("id"), _int(k))
                    for k, row in task_cfg.items()}
    quest = {}
    for key, row in task_cfg.items():
        if _int(row.get("type")) != 1:
            continue
        tid = _int(row.get("id"), _int(key))
        if tid <= 0:
            continue
        nxt = [_int(x) for x in (row.get("next_task") or [])]
        nxt = [x for x in nxt if x > 0 and x in all_task_ids]
        item = {"n": nxt,
                "a": max(1, aims.get(str(tid), 1))}
        r = _rewards(row)
        if r:
            item["r"] = r
        quest[str(tid)] = item

    # 默认「剧情可播窗口」：第一章 sectorId=1 的 16 条主线 AVG。
    # 全解锁会把所有 AVG 标已读，客户端 CompleteAllAvg 就永远不发 31021；
    # 保留这一小段未读，剧情链路才能真正跑起来（其余全解锁不变）。
    chapter1 = sorted(
        (int(k) for k, v in avg.items()
         if v.get("s") == 1 and v.get("t") == 1),
    )
    playable = chapter1

    side = _side_rules(avg_cfg, avg, playable)

    rules = {
        "_meta": {
            "generated_by": "tools/build/gen_story_config.py",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "sources": [
                "analysis/decompiled/configs/LuaConfigs.story_avg.lua",
                "analysis/decompiled/configs/LuaConfigs.task.lua",
                "analysis/decompiled/configs/LuaConfigs.activity_interact_story_level.lua",
                "analysis/decompiled/configs/LuaConfigs.training_task.lua",
                "state/sections.json#10005.questGroup.received (aim)",
            ],
            "avg_rows": len(avg),
            "quest_rows": len(quest),
            "playable_rows": len(playable),
            "side_activity_acts": len(side["activity_levels"]),
            "side_hero_tasks": len(side["hero_tasks"]),
            "side_playable_rows": len(side["playable"]),
            "note": "静态规则快照；运行时不依赖 analysis/ 与 state/ 之外的可再生目录",
        },
        "avg": avg,
        "quest": quest,
        "playable": playable,
        "side": side,
    }
    return rules


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true", help="只打印统计")
    args = ap.parse_args()
    rules = build()
    blob = json.dumps(rules, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True)
    rules["_meta"]["sha256"] = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    text = json.dumps(rules, ensure_ascii=False, indent=1, sort_keys=True)
    if args.print:
        print(json.dumps(rules["_meta"], ensure_ascii=False, indent=2))
        print("size ~= %d bytes" % len(text.encode("utf-8")))
        return
    with open(OUT + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(OUT + ".tmp", OUT)
    print("[*] 已写入 %s (%d bytes)" % (OUT, len(text.encode("utf-8"))))
    print("[*] %s" % json.dumps(rules["_meta"], ensure_ascii=False))
    print("[*] 第一章可播 AVG: %s" % rules["playable"][:20])


if __name__ == "__main__":
    main()
