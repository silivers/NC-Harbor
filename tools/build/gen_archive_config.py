#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 `archive_rules.json`（档案室写协议表 + 好感剧情奖励表）。

数据来源（仓库内、可复现；运行时不依赖 analysis/）：
  - `analysis/decompiled/configs/LuaConfigs.friendship_award.lua`
    好感剧情奖励。结构为 friendship_award[heroID][level] = {awardIds=__rt_N,
    awardNums=__rt_M, friendship_level=L, heroID=H, ...}；缺省字段由
    `local __default_values` + metatable 继承，解析时必须合并默认值。
  - `analysis/proto/cmdmap.csv`：CS → SC 配对。

用法：py -3.13 tools/build/gen_archive_config.py
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import csv
import json
import os
import re

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.dirname(HERE)
LUA = os.path.join(ROOT, "analysis", "decompiled", "configs",
                   "LuaConfigs.friendship_award.lua")
CMDMAP = os.path.join(ROOT, "analysis", "proto", "cmdmap.csv")
OUT = os.path.join(HERE, "archive_rules.json")

# 档案室 / 人形资料 / 誓约 / 白情相册 / 玩家资料 的写协议。
# 每一条都在 analysis/luascripts_dec/ 里核实过客户端调用点：
#   Game.Hero.NewUI.HeroInfo.UINHeroInfoStrotyNode.lua:80 (30048 typ=1)
#   Game.Hero.NewUI.HeroInfo.UINHeroInfoVoiceNodeItem.lua:52 (30048 typ=0)
#   Game.PlayerData.ObjectNetworkCtrl.lua:523 (10108)
#   Game.VowSystem.VowSystemCtrl.lua:292/295/298 (31220/31222/31224)
#   Game.ActivityWhiteDay.ActivityWhiteDayNetworkCtrl.lua (35409/35411/35419/35421)
#   Game.HandBook.HandBookController.lua:319 (35419)
ARCHIVE_CS = [
    (30048, "hero_record",       "人形档案：好感剧情领奖(typ=1)/语音已听(typ=0)"),
    (10108, "client_record",     "客户端记录：设置/称号已读/活动答题/入口记录"),
    (31220, "hero_vow",          "誓约订立"),
    (31222, "hero_vow_sign",     "誓约签名"),
    (31224, "hero_vow_name",     "誓约签名改名"),
    (35409, "polariod_lottery",  "白情相册抽取照片"),
    (35411, "polariod_select",   "白情相册自选照片"),
    (35419, "polariod_history",  "白情历史相册（必须返回非空 data）"),
    (35421, "polariod_buy_skin", "白情相册兑换皮肤"),
    (33312, "user_signature",    "玩家资料签名（档案室同域）"),
    (29308, "factor_card_save",  "卡牌墙/因子卡保存（档案室同域）"),
]


def build_commands():
    pairs = {}
    with open(CMDMAP, "r", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if len(row) >= 7 and row[0].strip().isdigit():
                sc = row[6].strip()
                pairs[int(row[0])] = {
                    "name": row[3].strip(),
                    "sc": int(sc) if sc.isdigit() else None,
                }
    out = {}
    for cs, key, desc in ARCHIVE_CS:
        p = pairs.get(cs)
        if p is None:
            raise SystemExit("cmdmap.csv 缺少 CS %s" % cs)
        out[str(cs)] = {"key": key, "sc": p["sc"],
                        "name": p["name"], "desc": desc}
    return out


def parse_friendship():
    with open(LUA, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    text = "\n".join(lines)

    # 1) local __rt_N = {2501, 2502, ...} —— 单行常量表
    rt = {}
    for ln in lines:
        m = re.match(r"^local\s+(__rt_\d+)\s*=\s*\{([^}]*)\}", ln)
        if m:
            rt[m.group(1)] = [int(x) for x in re.findall(r"-?\d+", m.group(2))]

    # 2) metatable 默认值（缺省 awardIds/awardNums 会继承它）
    def_ids, def_nums = [2501], [1]
    m = re.search(r"local\s+__default_values\s*=\s*\{(.*?)\n\}", text, re.S)
    if m:
        a = re.search(r"awardIds\s*=\s*(__rt_\d+)", m.group(1))
        b = re.search(r"awardNums\s*=\s*(__rt_\d+)", m.group(1))
        if a:
            def_ids = rt.get(a.group(1), def_ids)
        if b:
            def_nums = rt.get(b.group(1), def_nums)

    # 3) 主体：friendship_award[heroID][level] = {...}
    awards = {}
    hero = level = None
    entry = None
    for ln in lines:
        m = re.match(r"^\s{2}\[(\d+)\]\s*=\s*\{\s*$", ln)
        if m:
            hero, level, entry = int(m.group(1)), None, None
            continue
        if hero is None:
            continue
        m = re.match(r"^\s{4}\[(\d+)\]\s*=\s*\{\s*$", ln)
        if m:
            level, entry = int(m.group(1)), {}
            continue
        if entry is None:
            if re.match(r"^\s{2}\}\s*,?\s*$", ln):
                hero = None
            continue
        m = re.match(r"^\s{6}(\w+)\s*=\s*(.+?)\s*,?\s*$", ln)
        if m:
            entry[m.group(1)] = m.group(2).strip().rstrip(",")
            continue
        if re.match(r"^\s{4}\}\s*,?\s*$", ln):
            ids_ref = entry.get("awardIds", "")
            nums_ref = entry.get("awardNums", "")
            ids = rt.get(ids_ref, def_ids) if ids_ref.startswith("__rt_") else def_ids
            nums = rt.get(nums_ref, def_nums) if nums_ref.startswith("__rt_") else def_nums
            items = [[ids[i], nums[i] if i < len(nums) else 1]
                     for i in range(len(ids))]
            try:
                lv = int(entry.get("friendship_level") or level or 0)
                hid = int(entry.get("heroID") or hero or 0)
            except ValueError:
                lv = hid = 0
            if hid and lv and items:
                awards.setdefault(str(hid), {})[str(lv)] = items
            entry = None
    return awards


def main():
    awards = parse_friendship()
    rules = {
        "_generated_by": "gen_archive_config.py",
        "_source": {
            "friendship_award": "analysis/decompiled/configs/LuaConfigs.friendship_award.lua",
            "commands": "analysis/proto/cmdmap.csv",
        },
        "hero_count": len(awards),
        "award_count": sum(len(v) for v in awards.values()),
        "friendship_award": awards,
        # 誓约 / 相册的离线占位值：官方活动数值未还原，仅保证 UI 不报错、
        # 动作可追溯。想还原官方数值需替换这里并写专用结算。
        "vow_reward": [[1002, 20]],
        "polariod": {
            "photo_id_start": 2501,
            "default_skin_supply": True,
            "seed_history": [[1, 1]],
        },
        "commands": build_commands(),
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(rules, f, ensure_ascii=False, separators=(",", ":"))
    print("[*] 好感奖励：%d 个人形 / %d 档 / 命令 %d 条 -> %s (%d bytes)" %
          (len(awards), sum(len(v) for v in awards.values()),
           len(rules["commands"]), OUT, os.path.getsize(OUT)))


if __name__ == "__main__":
    main()
