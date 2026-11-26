#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地玩家状态 —— stub 服务端的数据源。

目标：生成一份「全解锁」的玩家数据，供 SC_SyncUserData 等消息填充：
  - 角色：全部 hero（id 来自配置表），可配等级/星级/潜能
  - 皮肤：全部 skin（heroId -> skinId 列表）
  - 剧情：全部 avg 已读标记
  - 章节：全部 chapterIds 解锁
  - 功能：全部 SystemFunctionID 解锁
  - 资源：可配数量（默认无限）

数据源 `unlock_data.json` 由 `gen_unlock_data.py` 从游戏配置表生成。
文件不存在时降级为「空数据 + 少量占位」，stub 仍能启动（只是没内容），
此时运行 `gen_unlock_data.py` 即可补全。
"""
import os
import json
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(HERE, "unlock_data.json")


class PlayerState:
    def __init__(self, cfg, data_path=DATA_PATH):
        self.cfg = cfg
        u = cfg.get("unlock", {})
        self.all_heroes = bool(u.get("all_heroes", True))
        self.all_skins = bool(u.get("all_skins", True))
        self.all_story = bool(u.get("all_story", True))
        self.all_chapters = bool(u.get("all_chapters", True))
        self.all_functions = bool(u.get("all_functions", True))
        self.hero_level = int(u.get("hero_level", 70))
        self.hero_star = int(u.get("hero_star", 5))
        self.hero_potential = int(u.get("hero_potential", 5))
        self.resource_amount = int(u.get("resource_amount", 9999999))
        self.avatar_frame = int(u.get("avatar_frame", 0))
        p = cfg.get("player", {})
        self.player_id = int(p.get("id", 100000001))
        self.player_name = p.get("name", "教授")
        self.version = p.get("version", "3.0.0.22")

        self.data = self._load_data(data_path)

    # ------------------------------------------------------------------ 数据
    def _load_data(self, path):
        if not os.path.exists(path):
            return {"hero_ids": [], "skin_by_hero": {}, "avg_ids": [],
                    "chapter_ids": [], "function_ids": [], "currency_ids": [],
                    "item_ids": [], "_source": "missing"}
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def reload(self, path=DATA_PATH):
        self.data = self._load_data(path)

    @property
    def hero_ids(self):
        return self.data.get("hero_ids", [])

    @property
    def skin_by_hero(self):
        return self.data.get("skin_by_hero", {})

    @property
    def avg_ids(self):
        return self.data.get("avg_ids", [])

    @property
    def chapter_ids(self):
        return self.data.get("chapter_ids", [])

    @property
    def function_ids(self):
        return self.data.get("function_ids", [])

    def summary(self):
        d = self.data
        return (f"heroes={len(d.get('hero_ids', []))} "
                f"skin_heroes={len(d.get('skin_by_hero', {}))} "
                f"avg={len(d.get('avg_ids', []))} "
                f"chapters={len(d.get('chapter_ids', []))} "
                f"functions={len(d.get('function_ids', []))} "
                f"(source={d.get('_source', '?')})")

    # ------------------------------------------------- 构造各消息的字段字典
    def login_role(self):
        """SC_Login.role : RoleBrief"""
        return {
            "name": self.player_name,
            "id": str(self.player_id),
            "timezone_offset": 8,
            "timestamp": int(time.time()),
            "curActiveTime": int(time.time()) - 86400,
        }

    def hero_group(self):
        """SC_SyncUserData.heroGroup（全角色 + 全皮肤）"""
        hero = {}
        if self.all_heroes:
            for hid in self.hero_ids:
                hero[str(hid)] = {
                    "basic": {
                        "id": int(hid),
                        "level": self.hero_level,
                        "exp": 0,
                        "star": self.hero_star,
                        "ts": int(time.time()) - 86400 * 30,
                        "potentialLvl": self.hero_potential,
                        "skinId": 0,
                        "archive": 1,
                        "audio": 1,
                    },
                }
        hero_skin = {}
        if self.all_skins:
            for hid, skins in self.skin_by_hero.items():
                unlock = {str(s): True for s in skins}
                hero_skin[str(hid)] = {"heroId": int(hid), "unlockSkin": unlock}
        return {"hero": hero, "heroSkin": hero_skin}

    def function_data(self):
        """SC_SyncUserData.function（全功能解锁）"""
        if not self.all_functions:
            return {}
        # map 字段在 ParseDict 下必须是 {key: value} 字典形式
        return {"data": {str(int(f)): True for f in self.function_ids}}

    def resource(self):
        """SC_SyncUserData.resource（货币）"""
        cur = {}
        for cid in self.data.get("currency_ids", [])[:64]:
            cur[str(cid)] = self.resource_amount
        if not cur:                      # 无配置表时的兜底常见货币 id
            cur = {str(i): self.resource_amount for i in (1, 2, 3, 4, 5)}
        return {"currency": cur}

    def _trigger_guide_ids(self):
        """`ConfigData.guide.trigger_guide_list` 的全部 id（客户端引导总清单）。

        为什么需要它：`PlayerDataCenter.SyncUserData` 登录时会调

            GuideManager:InitCompleteTriggerGuide(userData.userBrief.userBase.triggerGuidance)

        传进去的 map 表示「哪些 trigger 引导已经播完」。传空 map（我们此前就是这样，
        因为 user_brief() 是合成字段，把基线里的 triggerGuidance 整块覆盖掉了）会让
        `isAllCompelete = false`，于是客户端认为 55 条触发式引导**一条都没做过**，
        进大厅就挨个弹遮罩（"点击进入人形资料模块"那种），并且遮罩会吃掉所有点击。

        修法：把配置表里的 trigger_guide_list 全量标成 true。客户端 `GuideManager`
        的 `HandleTriggerGuide` / `TryStartTriggerTypeGuide` 第一句都是
        `if self.__allTriggerGuideComplete then return end`，标满即彻底静默。
        """
        if getattr(self, "_guide_ids", None) is not None:
            return self._guide_ids
        ids = []
        try:
            p = os.path.join(HERE, "..", "analysis", "decompiled", "configs",
                             "LuaConfigs.guide.lua")
            with open(p, "r", encoding="utf-8") as f:
                raw = f.read()
            i = raw.find("trigger_guide_list")
            if i >= 0:
                seg = raw[i:i + 4000]
                j = seg.find("{")
                k = seg.find("}", j)
                ids = [int(x) for x in re.findall(r"\d+", seg[j + 1:k])]
        except Exception as e:
            print(f"[!] 读取 guide.lua 失败（引导将照常弹出）: {e}")
        self._guide_ids = ids
        return ids

    def user_brief(self):
        """SC_SyncUserData.userBrief（章节 / 主线进度 / 引导进度）"""
        guides = self._trigger_guide_ids() if self.all_story else []
        ub = {
            "chapterIds": [int(c) for c in self.chapter_ids]
            if self.all_chapters else [],
            "mainQuestSchedule": 999999 if self.all_chapters else 0,
            "sectorExplorationSchedule": 999999 if self.all_chapters else 0,
            # guideSchedule 是「引导排期」，客户端 Lua 侧没有读取点（只在 C# 里用），
            # 这里沿用此前值 999999（= 没有待播的排期引导）。
            "guideSchedule": 999999,
            "renameCount": 0,
            "sectorUnlockVideo": 1,
        }
        if guides:
            # 全量标记为已完成 → 客户端 __allTriggerGuideComplete = true
            ub["triggerGuidance"] = {str(g): True for g in guides}
        return {"userBase": ub}

    def avg_group(self):
        """SC_SyncUserData.avg（剧情已读标记）"""
        if not self.all_story:
            return {}
        return {"data": {str(a): True for a in self.avg_ids}}


if __name__ == "__main__":
    st = PlayerState({"unlock": {}, "player": {}})
    print("[*] PlayerState summary:", st.summary())
    print("[*] role:", st.login_role())
    hg = st.hero_group()
    print(f"[*] hero entries={len(hg['hero'])} skin entries={len(hg['heroSkin'])}")
    print(f"[*] function={len(st.function_data().get('data', []))} "
          f"avg={len(st.avg_group().get('data', {}))} "
          f"chapters={len(st.user_brief()['userBase']['chapterIds'])}")
