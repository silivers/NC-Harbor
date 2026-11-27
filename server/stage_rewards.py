#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关卡首通奖励（真实配置表抽取）—— 背包的第一个**真实**物品来源。

数据源（按优先级）：
  1. 随包 ``data/config_tables.json.gz`` 的 ``sector_stage`` 表（发布包唯一真值源）
     字段 ``first_reward_ids`` / ``first_reward_nums``（长度一一对应）；
  2. ``analysis/decompiled/configs/LuaConfigs.sector_stage.lua``（仅开发树可选回退）。

发布包按最小化裁剪不含 analysis/，旧实现只读那份解包 Lua → FileNotFound →
返回空 → 所有关卡首通奖励静默不发（与誓约 ts、32501 wave 同构的裁剪缺陷）。

为什么单独一个模块（而不是直接用 lua_table.load_bound）：
  这份配置表 `first_reward_ids` 有两种引用写法
    1) `first_reward_ids = __rt_3`      —— load_bound 能解
    2) `first_reward_ids = __rt[102]`   —— 反编译产物里的「数组下标」写法，
       `lua_table` 的花括号键解析会把 `[102]` 当哈希键、把 `__rt` 当字符串，
       值直接丢掉。
  这里先把 `__rt[N]` 预处理成 `__rtidx_N`（普通 `ident = {` 赋值），
  再统一收集符号表并递归解析，两种写法都能覆盖。

诚实说明：
  - id / num 全部来自客户端配置表，**不是**编的；
  - 只做「首通一次性给奖」，不还原星级/挑战模式/额外掉落等分支；
  - 奖励里的 item id 会先跟 `LuaConfigs.item` 比对，表里没有的丢弃
    （避免往背包塞客户端不认识的 id）。
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_DIR = os.path.join(os.path.dirname(HERE), "analysis", "decompiled", "configs")
STAGE_LUA = os.path.join(CFG_DIR, "LuaConfigs.sector_stage.lua")
ITEM_LUA = os.path.join(CFG_DIR, "LuaConfigs.item.lua")

_CACHE = None


def _parse_symbols(text):
    """收集顶层 `ident = { ... }` 全部符号表（含 __rt_N / __rtidx_N）。"""
    from lua_table import _tokenize, _parse_table
    toks = _tokenize(text)
    syms = {}
    i, n = 0, len(toks)
    while i < n:
        k, v = toks[i]
        if (k == "ident" and i + 2 < n
                and toks[i + 1][0] == "op" and toks[i + 1][1] == "="
                and toks[i + 2][0] == "op" and toks[i + 2][1] == "{"):
            val, j = _parse_table(toks, i + 2)
            syms[v] = val
            i = j
            continue
        i += 1
    return syms


def _resolve(x, syms, depth=0):
    if depth > 8:
        return x
    if isinstance(x, str) and x.startswith("__rt"):
        return _resolve(syms.get(x), syms, depth + 1)
    if isinstance(x, list):
        return [_resolve(y, syms, depth + 1) for y in x]
    if isinstance(x, dict):
        return {k: _resolve(v, syms, depth + 1) for k, v in x.items()}
    return x


def _load_item_ids():
    """物品表里存在的 id 集合（用来过滤奖励里的非法 id）。"""
    try:
        from lua_table import load_named_table
        if not os.path.isfile(ITEM_LUA):
            return None
        d = load_named_table(ITEM_LUA, "item")
        return {str(k) for k in d.keys()}
    except Exception as e:
        print("[!] item 表加载失败（跳过 id 过滤）: %s" % e)
        return None


def _load_from_config_tables():
    """从随包快照读取首通奖励；表不可用时抛异常，交由 Lua 回退处理。

    JSON 化会把 Lua 的 __default_values 合并进每条记录，sector_stage 的
    ``first_reward_ids`` / ``first_reward_nums`` 是逐条真实字段，长度一一对应。
    """
    try:
        import config_tables
    except Exception as e:
        raise IOError("config_tables 不可用: %s" % e)
    try:
        main = config_tables.get("sector_stage")
        if not isinstance(main, dict) or not main:
            raise ValueError("config_tables 缺少 sector_stage 表")
        item = config_tables.get("item")
    except Exception as e:
        raise IOError("读取 sector_stage/item 失败: %s" % e)

    valid = {str(k) for k in item} if isinstance(item, dict) and item else None
    out = {}
    for sid, e in main.items():
        if not isinstance(e, dict) or not str(sid).isdigit():
            continue
        ids = e.get("first_reward_ids")
        nums = e.get("first_reward_nums")
        if not isinstance(ids, list):
            continue
        if not isinstance(nums, list):
            nums = []
        pairs = []
        for idx, iid in enumerate(ids):
            try:
                iid = int(iid)
            except Exception:
                continue
            if valid is not None and str(iid) not in valid:
                continue
            try:
                num = int(nums[idx]) if idx < len(nums) else 1
            except Exception:
                continue
            if num <= 0:
                continue
            pairs.append((iid, num))
        if pairs:
            out[str(sid)] = pairs
    return out


def load():
    """返回 {stageId(str): [(itemId, num), ...]}；失败返回 {}（不影响主链路）。"""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    try:
        _CACHE = _load_from_config_tables()
        return _CACHE
    except Exception as e:
        print("[!] config_tables 首通奖励加载失败，尝试 Lua 回退: %s" % e)

    # 可选回退：开发树里的解包 Lua（发布包无 analysis/，仅本地调试用）
    out = {}
    try:
        raw = open(STAGE_LUA, "r", encoding="utf-8", errors="replace").read()
        raw = re.sub(r"__rt\s*\[\s*(\d+)\s*\]", r"__rtidx_\1", raw)
        syms = _parse_symbols(raw)
        main = syms.get("sector_stage") or {}
        valid = _load_item_ids()
        for sid, e in main.items():
            if not isinstance(e, dict):
                continue
            if not str(sid).isdigit():
                continue
            ids = _resolve(e.get("first_reward_ids"), syms)
            nums = _resolve(e.get("first_reward_nums"), syms)
            if not isinstance(ids, list):
                continue
            if not isinstance(nums, list):
                nums = []
            pairs = []
            for idx, iid in enumerate(ids):
                try:
                    iid = int(iid)
                except Exception:
                    continue
                if valid is not None and str(iid) not in valid:
                    continue
                num = int(nums[idx]) if idx < len(nums) else 1
                if num <= 0:
                    continue
                pairs.append((iid, num))
            if pairs:
                out[str(sid)] = pairs
    except Exception as e:
        print("[!] 首通奖励表加载失败: %s" % e)
        out = {}
    _CACHE = out
    return out


def first_clear_rewards(stage_id):
    """取某关卡的「可发放」首通奖励；无配置返回 []。"""
    try:
        return list(load().get(str(int(stage_id))) or [])
    except Exception:
        return []


if __name__ == "__main__":
    d = load()
    print("[*] 关卡首通奖励 %d 关" % len(d))
    for sid in ("1101", "1102", "6128"):
        print("   %s -> %s" % (sid, first_clear_rewards(sid)))
