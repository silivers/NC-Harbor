#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从游戏配置表（已反编译的 LuaConfigs.*.lua）生成「全解锁」数据 unlock_data.json。

原理：这些配置表是纯 Lua 表字面量 + `return <table>`，用 lupa（Lua 5.4 运行时）
直接执行并转成 Python dict，再挑出 stub 需要的 ID 集合：
  - hero_ids        <- LuaConfigs.hero_data.lua
  - skin_by_hero    <- LuaConfigs.skin.lua (皮肤 -> 归属角色)
  - avg_ids         <- LuaConfigs.story_avg.lua + extracted_story/story.json
  - chapter_ids     <- LuaConfigs.sector_chapter_chapters.lua
  - function_ids    <- proto/cmdmap.json 的 SystemFunctionID
  - currency_ids    <- LuaConfigs.item.lua（category 为货币的条目）

用法:
  python gen_unlock_data.py [--out unlock_data.json]
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import re
import sys
import json
import argparse

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ANALYSIS = os.path.join(os.path.dirname(HERE), "analysis")
CONFIGS = os.path.join(ANALYSIS, "decompiled", "configs")
STORY_JSON = os.path.join(ANALYSIS, "extracted_story", "story.json")
CMDMAP = os.path.join(HERE, "data", "cmdmap.json")
# 注：CONFIGS / STORY_JSON 仍指向解包目录，仅**重建 unlock_data.json 时**需要；
# 运行时读 server/data/ 快照，不依赖这些路径（见 config_tables.py）。

try:
    from lupa import LuaRuntime
except ImportError:
    sys.exit("[!] 需要 lupa: pip install lupa")


# ---------------------------------------------------------------- Lua 执行
def load_lua_table(path, name_hint=None, maxdepth=3):
    """执行配置表文件，返回顶层 table 转成的 Python 对象。

    游戏配置表是 `setmetatable(tbl, {__index = __rawdata})` 的稀疏表：
    热更条目在 tbl 自身，全量条目在 __rawdata。这里在 Lua 侧把两者合并，
    否则只能读到空的稀疏部分。
    """
    src = open(path, "r", encoding="utf-8").read()
    lua = LuaRuntime(unpack_returned_tuples=False)
    wrapped = (
        "(function() "
        "  local t = (function() " + src + " end)()\n"
        "  local mt = getmetatable(t)\n"
        "  local raw = mt and mt.__index\n"
        "  if type(raw) == 'table' and raw ~= t then\n"
        "    for k, v in pairs(raw) do if t[k] == nil then t[k] = v end end\n"
        "  end\n"
        "  return t\n"
        "end)()"
    )
    try:
        t = lua.eval(wrapped)
    except Exception as e:
        raise RuntimeError(f"lua exec failed {os.path.basename(path)}: {e}")
    return lua_table_to_py(t, maxdepth=maxdepth)


def lua_table_to_py(t, depth=0, maxdepth=3):
    """递归把 Lua table 转成 dict/list（限制深度避免爆炸）。"""
    if depth > maxdepth:
        return "<deep>"
    # 标量优先：Lua number/string/boolean 必须原样返回，
    # 否则会被下面的 table 分支误判成空 dict。
    if t is None or isinstance(t, (bool, int, float, str)):
        return t
    try:
        # lupa table: 支持 len()/索引/iterate
        items = {}
        n = None
        try:
            n = len(t)
        except Exception:
            n = None
        seq = []
        have_seq = False
        if n:
            for i in range(n):
                try:
                    seq.append(lua_table_to_py(t[i], depth + 1, maxdepth))
                    have_seq = True
                except Exception:
                    break
        # 迭代所有 key（含非数组键）
        try:
            for k, v in t.items():
                if not isinstance(k, (int, float)):
                    k = str(k)
                items[str(k)] = lua_table_to_py(v, depth + 1, maxdepth)
        except Exception:
            pass
        if items:
            return items
        if have_seq:
            return seq
        return {}
    except Exception:
        return t if isinstance(t, (int, float, str, bool)) else str(t)


def keys_int(d):
    out = []
    for k in (d or {}).keys():
        try:
            out.append(int(k))
        except Exception:
            pass
    return sorted(set(out))


# ---------------------------------------------------------------- 各表提取
def extract_heroes():
    p = os.path.join(CONFIGS, "LuaConfigs.hero_data.lua")
    if not os.path.exists(p):
        return [], "missing"
    t = load_lua_table(p)
    ids = keys_int(t)
    # hero_data 的 id 一般 >= 1000；过滤掉明显是元数据的键
    ids = [i for i in ids if i >= 100]
    return ids, f"hero_data.lua ({len(ids)})"


def extract_skins():
    """返回 {heroId: [skinId, ...]}。skin 表主键为皮肤 id，内含 hero 归属字段。"""
    p = os.path.join(CONFIGS, "LuaConfigs.skin.lua")
    if not os.path.exists(p):
        return {}, "missing"
    t = load_lua_table(p)
    by_hero = {}
    # 皮肤表主键通常是皮肤 id；值内含 heroId / characterId 之类字段
    for k, v in (t or {}).items():
        if not isinstance(v, dict):
            continue
        try:
            sid = int(k)
        except Exception:
            continue
        hid = None
        for field in ("heroId", "hero_id", "characterId", "charId", "heroID",
                      "char_id", "roleId", "role_id"):
            if field in v and isinstance(v[field], (int, float)):
                hid = int(v[field])
                break
        if hid is None:
            # 兜底：皮肤 id 前 3-4 位常为角色号（如 306205 -> 3062）
            hid = sid // 100
        by_hero.setdefault(hid, []).append(sid)
    return {str(k): sorted(v) for k, v in by_hero.items()}, f"skin.lua ({len(by_hero)} heroes)"


def extract_avg():
    """剧情已读 id：取自 LuaConfigs.story_avg.lua（键即 avg id，如 580011）。

    注意 story.json 的键是剧情组名（如 'cpt_olivia_00'），不是 proto 里的
    AvgGroup.data 键，不能用作解锁 id。
    """
    p = os.path.join(CONFIGS, "LuaConfigs.story_avg.lua")
    if not os.path.exists(p):
        return [], "missing"
    t = load_lua_table(p, maxdepth=2)
    ids = [i for i in keys_int(t) if i > 100]
    return sorted(set(ids)), f"story_avg.lua ({len(ids)})"


def extract_avg_groups():
    """剧情组 id：story_avg 的 group_id（≠id 的有 707 条）。

    档案室按「组」索引剧情，只注入 id 会漏掉 group_id 不在 id 集合里的那些组，
    所以两组 id 都要写进 avg.data（客户端只查它认识的键，多写无害）。
    """
    p = os.path.join(CONFIGS, "LuaConfigs.story_avg.lua")
    if not os.path.exists(p):
        return [], "missing"
    t = load_lua_table(p, maxdepth=2)
    gids = set()
    for _k, v in (t or {}).items():
        if not isinstance(v, dict):
            continue
        g = v.get("group_id")
        try:
            gi = int(g)
        except Exception:
            continue
        if gi > 100:
            gids.add(gi)
    return sorted(gids), f"story_avg.lua group_id ({len(gids)})"


def extract_sector_stages():
    """主线关卡 id：LuaConfigs.sector_stage.lua。

    SC_SECTOR_Detail 里只有「<player>」打过的 225 个关卡（state=Picked），
    配置表实际有 1648 个。档案室的主线剧情按关卡通关状态解锁，不补齐的
    话大部分主线剧情仍是锁的。
    """
    p = os.path.join(CONFIGS, "LuaConfigs.sector_stage.lua")
    if not os.path.exists(p):
        return [], "missing"
    t = load_lua_table(p, maxdepth=2)
    ids = [i for i in keys_int(t) if i > 0]
    return sorted(set(ids)), f"sector_stage.lua ({len(ids)})"


def extract_chapters():
    p = os.path.join(CONFIGS, "LuaConfigs.sector_chapter_chapters.lua")
    if not os.path.exists(p):
        return [], "missing"
    t = load_lua_table(p)
    ids = keys_int(t)
    return ids, f"sector_chapter_chapters.lua ({len(ids)})"


def extract_functions():
    if not os.path.exists(CMDMAP):
        return [], "missing"
    m = json.load(open(CMDMAP, "r", encoding="utf-8"))
    ids = [e["id"] for e in m.get("system_function_ids", [])
           if isinstance(e.get("id"), int) and e["id"] > 0]
    return sorted(set(ids)), f"cmdmap SystemFunctionID ({len(ids)})"


def extract_anniv_cards():
    """周年活动「卡牌收藏」全部卡面 id。

    资料室(HandBook) 的卡牌墙解锁判据 = `handBookCtrl.cardHistoryData[cardId]`，
    该字典来自 cmd 29401 SC_ActivityAnniv24_LastHistoryData 的 `cards` 字段。
    语料里 29401 是 0B 空包 → 整面卡牌墙全锁。这里从配置表补出全部卡面 id。
    """
    p = os.path.join(CONFIGS, "LuaConfigs.reinforce_card_card_main.lua")
    if not os.path.exists(p):
        return [], "missing"
    # packGroup 挂在 __rawdata（metatable.__index）里，load_lua_table 的
    # 合并路径拿不到，这里直接走 Lua 侧的 __index 取值。
    from lupa import LuaRuntime
    lua = LuaRuntime(unpack_returned_tuples=False)
    lua.execute("function __nc_load(s) return (loadstring or load)(s)() end")
    _load = lua.globals().__nc_load
    cm = _load("return (function() " + open(p, encoding="utf-8").read() + " end)()")

    ids = set()
    try:
        pg = cm["packGroup"]
        for _, tags in pg.items():
            for _, arr in tags.items():
                try:
                    for i in range(1, len(arr) + 1):
                        ids.add(int(arr[i]))
                except Exception:
                    pass
    except Exception as e:
        return {}, f"packGroup fail: {str(e)[:60]}"

    # 每张卡的最高星级：reinforce_card_card_star[cardId] = {[star] => {...}}
    star_of = {}
    try:
        sp = os.path.join(CONFIGS, "LuaConfigs.reinforce_card_card_star.lua")
        st = _load("return (function() " + open(sp, encoding="utf-8").read() + " end)()")
        for k, v in st.items():
            try:
                cid = int(k)
            except Exception:
                continue
            lv = [int(x) for x in keys_int(v)]
            if lv:
                star_of[cid] = max(lv)
    except Exception:
        star_of = {}

    if not ids:
        return {}, "no cards"
    out = {str(c): int(star_of.get(c, 1)) for c in sorted(ids)}
    return out, f"reinforce_card_card_main.lua packGroup ({len(out)})"


def extract_currency():
    """货币 id：item 表中 category/type 字段为货币类的条目。"""
    p = os.path.join(CONFIGS, "LuaConfigs.item.lua")
    if not os.path.exists(p):
        return [], "missing"
    try:
        t = load_lua_table(p)
    except Exception as e:
        return [], f"parse fail: {str(e)[:40]}"
    ids = []
    for k, v in (t or {}).items():
        if not isinstance(v, dict):
            continue
        cat = v.get("category", v.get("type", v.get("itemType")))
        try:
            iid = int(k)
        except Exception:
            continue
        if isinstance(cat, (int, float)) and int(cat) in (1, 2, 3):
            ids.append(iid)
    if not ids:
        ids = [i for i in keys_int(t) if i < 100][:32]
    return sorted(set(ids))[:64], f"item.lua ({len(ids)})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "unlock_data.json"))
    args = ap.parse_args()

    print("[*] 从配置表生成全解锁数据 …")
    out = {"_source": "gen_unlock_data.py"}
    steps = [
        ("hero_ids", extract_heroes),
        ("skin_by_hero", extract_skins),
        ("avg_ids", extract_avg),
        ("avg_group_ids", extract_avg_groups),
        ("sector_stage_ids", extract_sector_stages),
        ("chapter_ids", extract_chapters),
        ("function_ids", extract_functions),
        ("currency_ids", extract_currency),
        ("anniv_card_ids", extract_anniv_cards),
    ]
    for key, fn in steps:
        try:
            val, note = fn()
        except Exception as e:
            val, note = ([] if key != "skin_by_hero" else {}), f"ERROR {e}"
        out[key] = val
        n = len(val)
        print(f"    {key:14s} {n:6d}  <- {note}")

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"[*] 写入 {args.out}")


if __name__ == "__main__":
    main()
