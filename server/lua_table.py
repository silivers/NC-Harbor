#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纯 Python 的 Lua 配置表解析器（无 lupa 依赖，离线可复现）。

用途：从「已反编译的 LuaConfigs.*.lua」抽取结构化数据。游戏配置表是简单
Lua 表字面量（`local x = { ... }` 或 `return { ... }`），字段多为
`name = value` / `[key] = value`，value 可为标量或嵌套 `{ ... }`。

设计取舍：
  - 不追求完整 Lua 语义（函数调用 / 表达式 / 运算符一律忽略，配置表里没有）。
  - 只解析「表」与「标量」，足够覆盖 LuaConfigs 的静态定义。
  - 容错：遇到解析歧义就尽量跳过该字段，绝不整文件失败。

典型用法：
  from lua_table import load_lua_config
  d = load_lua_config("LuaConfigs.activity.lua")   # -> 顶层 dict / list
"""
import os
import re


# ---------------------------------------------------------------- 扫描器
_TOKEN_RE = re.compile(r"""
    (?P<string>  "([^"\\]|\\.)*" | '([^'\\]|\\.)*' )
  | (?P<number> -?\d+(?:\.\d+)? )
  | (?P<ident>  [A-Za-z_][A-Za-z0-9_]* )
  | (?P<op>     \[ | \] | \{ | \} | = | , | ; | \. )
""", re.VERBOSE)


# ------------------------------------------- 反编译临时表「定义 / 引用」规范化
# 反编译器会把重复出现的共用子表抽成临时表，定义与引用各有两种写法：
#   A. local __rt_56 = {...}          定义（ident = {，符号表可收集）
#      {__rt_56} / k = __rt_56       引用（裸 ident）
#   B. __rt[1] = {...}               定义（ident [ N ] = {，旧逻辑漏收）
#      {__rt[585]} / k = __rt[585]   引用（ident [ N ]）
#
# 旧解析器的两处缺陷：
#   - B 的引用端被 _parse_table 当成「[键] = 值」分支，']' 之后找不到 '='
#     却仍继续吃下一个值，把配对的 '}' 吞掉 → 括号失配 → 后续 '{' 层层
#     嵌套 → RecursionError（task_step 表栈溢出的真正原因，
#     该文件真实嵌套只有 4 层）。
#   - A 的裸 ident 引用在 _parse_table 里被「单独标识符跳过」丢弃，
#     而 load_bound.resolve() 本来就是设计来按符号名还原它们的。
#
# 解法：在 token 化之前把「引用端」折成字符串字面量、「定义端」折成普通
# ident。字符串会走 _parse_value 进入容器，之后 resolve() 按符号名还原成
# 实际子表；定义端则能被符号收集器正常识别。只影响含 __rt 的 17 张表，
# 其余表的文本逐字不变。
_RT_INDEX_DEF = re.compile(r"(?<![A-Za-z0-9_])__rt\[(\d+)\]\s*=\s*(?=\{)")
_RT_INDEX_REF = re.compile(r"(?<![A-Za-z0-9_])__rt\[(\d+)\]")
_RT_NAMED_REF = re.compile(r"(?<![A-Za-z0-9_])__rt_(\d+)\b(?!\s*=\s*\{)")


def _normalize_rt_refs(text):
    """规范化反编译临时表的定义/引用，返回等价的可解析文本。"""
    # 定义端 __rt[1] = {  ->  __rt_at_1_ = {（保留原符号名语义，可供 resolve 命中）
    text = _RT_INDEX_DEF.sub(lambda m: "__rt_at_%s_ =" % m.group(1), text)
    # 引用端 __rt[585]  ->  "__rt_at_585_"（字符串值进入容器）
    text = _RT_INDEX_REF.sub(lambda m: '"__rt_at_%s_"' % m.group(1), text)
    # 命名临时表引用 __rt_56（非定义位置）-> "__rt_56"
    text = _RT_NAMED_REF.sub(lambda m: '"__rt_%s"' % m.group(1), text)
    return text


def _strip_comments(text):
    """去掉 -- 行注释与 --[[ ... ]] 块注释（简单处理）。"""
    out = []
    i = 0
    n = len(text)
    while i < n:
        if text[i:i + 2] == "--[[":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i:i + 2] == "[[":
                    depth += 1
                    i += 2
                elif text[i:i + 2] == "]]":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        if text[i:i + 2] == "--":
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _tokenize(text):
    clean = _strip_comments(text)
    pos = 0
    toks = []
    while pos < len(clean):
        m = _TOKEN_RE.match(clean, pos)
        if m:
            kind = m.lastgroup
            toks.append((kind, m.group(0)))
            pos = m.end()
        else:
            pos += 1  # 跳过无关字符（换行/空格/运算符等）
    return toks


def _parse_value(toks, i):
    """从 toks[i] 解析一个值，返回 (value, next_i)。"""
    if i >= len(toks):
        return None, i
    kind, val = toks[i]
    if kind == "op" and val == "{":
        return _parse_table(toks, i)
    if kind == "string":
        return _unquote(val), i + 1
    if kind == "number":
        return _num(val), i + 1
    if kind == "ident":
        low = val.lower()
        if low == "true":
            return True, i + 1
        if low == "false":
            return False, i + 1
        if low == "nil":
            return None, i + 1
        # 裸标识符当字符串（配置表里偶有无引号 key）
        return val, i + 1
    # 其它（多余运算符）跳过
    return None, i + 1


def _parse_table(toks, i):
    """toks[i] == '{' 开始，解析到匹配的 '}'。返回 (container, next_i)。

    Lua 表可同时含「数组部分」（顺序元素）与「哈希部分」（name= / [k]=）。
    本实现分别收集：
      - 纯数组表  -> 返回 list；
      - 纯哈希表  -> 返回 dict；
      - 混合表    -> 返回 dict，数组部分额外以 1-based 字符串下标并入
                     （符合 Lua 语义，避免 `ath_shard[3]` 里 size=2 这类
                     顺序元素被丢弃）。
    """
    # i 处必须是 '{'
    container = {}     # 哈希部分
    pos_vals = []      # 数组部分（顺序元素）
    has_keyed = False
    i += 1  # 吞掉 '{'
    while i < len(toks):
        kind, val = toks[i]
        if kind == "op" and val == "}":
            i += 1
            break
        if kind == "op" and val == "[":
            # 方括号键 [key] = value
            j = i + 1
            kval, j = _parse_value(toks, j)
            if j < len(toks) and toks[j][0] == "op" and toks[j][1] == "]":
                j += 1
            if j < len(toks) and toks[j][0] == "op" and toks[j][1] == "=":
                j += 1
            v, j = _parse_value(toks, j)
            if kval is not None:
                container[str(kval)] = v
            has_keyed = True
            i = j
            continue
        if kind == "op" and val == "{":
            # 裸子表（顺序元素）
            v, i = _parse_table(toks, i)
            pos_vals.append(v)
            continue
        if kind == "ident":
            # name = value
            nxt = i + 1
            if nxt < len(toks) and toks[nxt][0] == "op" and toks[nxt][1] == "=":
                nxt += 1
                v, nxt = _parse_value(toks, nxt)
                container[val] = v
                has_keyed = True
                i = nxt
                continue
            # 单独标识符（无意义）跳过
            i += 1
            continue
        if kind == "number":
            v, i = _parse_value(toks, i)
            pos_vals.append(v)
            continue
        if kind == "string":
            # 字符串作裸值或 key 都少见，当值
            v, i = _parse_value(toks, i)
            pos_vals.append(v)
            continue
        # 多余标点（逗号/分号）——跳过
        i += 1
    if not has_keyed:
        # 纯数组表（含空表 -> 空 list）
        return pos_vals, i
    if pos_vals:
        # 混合表：把数组部分以 1-based 字符串下标并入，不覆盖已有键
        for idx, v in enumerate(pos_vals, 1):
            container.setdefault(str(idx), v)
    return container, i


def _unquote(s):
    inner = s[1:-1]
    inner = inner.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")
    return inner


def _num(s):
    try:
        if "." in s or "e" in s.lower():
            return float(s)
        return int(s)
    except Exception:
        return s


def load_lua_config(path):
    """加载一个 LuaConfigs.*.lua 文件，返回顶层表（dict / list / scalar）。

    自动剥离开头的 `local NAME =` 或 `return`，定位第一个 '{' 起解析。
    ⚠️ 对有 `local __rt_N = {...}` 临时表前缀的文件，首个 '{' 可能是临时表；
    需要正确定位主表时请用 load_named_table(path, name)。
    """
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    toks = _tokenize(text)
    # 找到第一个 '{'
    for i, (k, v) in enumerate(toks):
        if k == "op" and v == "{":
            val, _ = _parse_table(toks, i)
            return val
    return None


def load_named_table(path, name):
    """按**变量名**定位并解析顶层表（规避 `__rt_N` 临时表前缀）。

    查找 `local <name> = {` 或 `<name> = {`（要求左侧是独立标识符，避免
    命中 `local __rt_1 = {` 之类）。定位失败时回退到 load_lua_config。
    """
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    m = re.search(r"(?<![A-Za-z0-9_.])" + re.escape(name) + r"\s*=\s*\{", text)
    if m:
        start = text.index("{", m.start())
        toks = _tokenize(text[start:])
        if toks and toks[0][0] == "op" and toks[0][1] == "{":
            val, _ = _parse_table(toks, 0)
            return val
    return load_lua_config(path)


def main_symbol(path):
    """推断配置表文件的「主表变量名」。

    反编译产物一律以 `return NAME` 结尾，且 NAME 通常与文件名主体一致
    （LuaConfigs.ath_suit.lua -> ath_suit）。优先级：
      1. 文件末尾 `return <ident>`；
      2. 文件名主体（剥掉 `LuaConfigs.` 前缀与 `.lua` 后缀）；
      3. 键数最多的非 `__` 前缀表（排除 base / __rawdata 等元表）。
    都失败时返回 None。
    """
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    m = re.findall(r"(?m)^\s*return\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", text)
    if m:
        return m[-1]
    stem = os.path.basename(path)
    if stem.startswith("LuaConfigs."):
        stem = stem[len("LuaConfigs."):]
    if stem.endswith(".lua"):
        stem = stem[:-4]
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", stem) and not stem.startswith("__"):
        return stem
    return None


def load_bound(path, name=None, apply_defaults=True):
    """绑定感知加载：解析 `local __rt_N = {...}` 引用与 `__default_values` 默认值。

    反编译出来的 LuaConfigs 大量使用：
      local __rt_1 = { ... }        -- 临时表，被主表以「变量名」引用
      local main = { {x = __rt_1}, ... }
      local __default_values = { ... }; setmetatable(v, __index=defaults)
      local __rawdata = {__basemetatable = base}   -- 元表，不是数据
    普通解析器会把 `__rt_N` 当字符串、把缺省字段当不存在。本函数在整文件
    顶层收集所有 `ident = {` 赋值，再递归把「值恰为某符号名」的字符串还原
    成对应的表，并把 __default_values 合并进主表元素（不覆盖已有键）。

    name 为 None 时用 main_symbol(path) 推断主表（末尾 `return NAME` /
    文件名主体），避免误取末尾的 `__rawdata` 元表。
    """
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    # 只有 load_bound 需要符号还原；其它入口（load_lua_config / load_named_table）
    # 保持原行为，避免波及 gacha_rewards 等既有调用方。
    toks = _tokenize(_normalize_rt_refs(text))
    symbols = {}
    order = []
    i = 0
    n = len(toks)
    while i < n:
        k, v = toks[i]
        if (k == "ident" and i + 2 < n and toks[i + 1][0] == "op"
                and toks[i + 1][1] == "=" and toks[i + 2][0] == "op"
                and toks[i + 2][1] == "{"):
            val, j = _parse_table(toks, i + 2)
            symbols[v] = val
            order.append(v)
            i = j
            continue
        i += 1

    def resolve(x, depth=0):
        if depth > 8:
            return x
        if isinstance(x, str) and x in symbols:
            return resolve(symbols[x], depth + 1)
        if isinstance(x, list):
            return [resolve(e, depth + 1) for e in x]
        if isinstance(x, dict):
            return {kk: resolve(vv, depth + 1) for kk, vv in x.items()}
        return x

    main_name = name or main_symbol(path)
    main = resolve(symbols.get(main_name)) if main_name else None
    if main is None:
        # 兜底：跳过 __rawdata / __default_values / base 等元表，取键数最多的表
        cands = [(v, len(symbols[v])) for v in order
                 if not v.startswith("__") and v != "base"
                 and isinstance(symbols[v], (dict, list))]
        if cands:
            cands.sort(key=lambda x: x[1], reverse=True)
            main = resolve(cands[0][0])
    if main is None:
        return load_lua_config(path)

    if apply_defaults and "__default_values" in symbols:
        defaults = resolve(symbols["__default_values"])
        if isinstance(defaults, dict):
            def merge(e):
                # Lua 的 ``{}`` 既可能是空数组也可能是空字典，反编译后统一被解析成
                # ``[]``。整表写成 ``local t = {{}}``（数据全在 __default_values 里）
                # 的表就卡在这里：元素 ``[]`` 不是 dict，旧版直接返回，默认值永远合
                # 并不进来 —— 2026-11-15 实测 66 张表受影响，其中 34 张整表变空
                # （activity_refresh_dungeon 的 20 个字段、
                #  activity_explore_main 的 group_id={1,2} 全丢）。
                # 有 defaults 时把空 list 视作空 dict，才与客户端 metatable 视角一致。
                if isinstance(e, list) and not e:
                    e = {}
                if not isinstance(e, dict):
                    return e
                out = dict(defaults)
                out.update(e)
                return out

            # ★ 合并层数必须跟着「客户端真正把 metatable 挂在哪一层」走。
            # 反编译产物里 77 张表都写成了双层循环
            # ``for k,v in pairs(t) do for k1,v1 in pairs(v) do setmetatable(v1,base)``
            # —— 但绝大多数表的 v 根本不是「容器」而是记录本身（v 里就一个内嵌
            # 子表，其余字段全在 defaults），照字面双层合并会把外层字段丢掉
            # （act_general_repeat_dg 的 45001 会从 16 个字段塌成 5 个子表键）。
            # 所以**不能按源码形状自动判**，只能按「服务端真正要读哪一层」：
            #   shop_resource 是唯一的三层表（店 → 货架 → 字段），客户端
            #   `ResourceShopData:UpdateShopGoodsData` 遍历的是「店 → 货架」，
            #   货架上的 currencyId/itemId/times 全部来自 defaults，必须合到
            #   货架层；合到店层会变成 16 个裸字段（被当成 shelfId 误用）。
            nested = main_name in NESTED_DEFAULTS_TABLES
            if nested:
                def merge_level2(v):
                    if isinstance(v, dict):
                        return {k2: merge(v2) for k2, v2 in v.items()}
                    if isinstance(v, list):
                        return [merge(x) for x in v]
                    return v
                if isinstance(main, list):
                    main = [merge_level2(e) for e in main]
                elif isinstance(main, dict):
                    main = {kk: merge_level2(vv) for kk, vv in main.items()}
            elif isinstance(main, list):
                main = [merge(e) for e in main]
            elif isinstance(main, dict):
                main = {kk: merge(vv) for kk, vv in main.items()}
    return main


# ``__default_values`` 必须合到「第二层」的配置表（三层：容器 → 记录 → 字段）。
#
# - ``shop_resource``：`shop_resource[shopId][shelfId]` 才是货架记录，客户端
#   `ResourceShopData:UpdateShopGoodsData` 遍历的是「店 → 货架」，货架上的
#   currencyId/itemId/times 全部来自 defaults，必须合到货架层。
# - ``hero_potential``（2026-11-19 新增）：`hero_potential[heroId][potential]`，
#   客户端 `HeroData:AblePotential` 直接用 `hero_potential[dataId][self.potential]`
#   读 `cost` / `level_max`。该表 **0 档缺 level_max/potential_level/extra**，
#   全靠 metatable 继承 `__default_values`（level_max=10）。不合到档位层时
#   0 档 `level_max` 为 None，服务端无法判断「潜能 0→1 需角色 10 级」，
#   会把前置校验静默跳过。另 `GetMaxPotential()` 用 `table.count(cfg)` 数数组
#   部分，合到 hero 层会把 level_max 等裸字段混进 hero 记录，档位数被算错。
#
# 新增时必须同时确认客户端的 Data 类确实是「两层 pairs 遍历」语义，
# 否则会把默认值灌到错误层（见 load_bound 里的回归说明）。
NESTED_DEFAULTS_TABLES = frozenset({"shop_resource", "hero_potential"})


# ---------------------------------------------------------------- 配置专用抽取
def activity_ids_from(lua_path):
    """从 LuaConfigs.activity.lua 提取全部活动 id（顶层键）。

    返回去重后的有序 int 列表（id>0）。
    """
    top = load_lua_config(lua_path)
    if not isinstance(top, dict):
        return []
    ids = set()
    for k in top.keys():
        try:
            i = int(k)
        except Exception:
            continue
        if i > 0:
            ids.add(i)
    return sorted(ids)


def lottery_pools_from(lua_path):
    """从 LuaConfigs.lottery.lua 提取全部抽卡池。

    返回 (pool_ids:set, pools:dict) 其中
      pools[pool_id] = [reward_id_int, ...]   （该池包含的所有奖励条目 id）
    顶层表混合「顺序子表」与「[N]={...}」键控子表；每个子表内是
      [reward_id] = {lottery_id=.., reward_type=..}
    故 pool_id 取子表内任一 lottery_id，reward 取子表键。
    """
    top = load_lua_config(lua_path)
    pools = {}
    pool_ids = set()
    if isinstance(top, list):
        elements = top
    elif isinstance(top, dict):
        elements = list(top.values())
    else:
        return pool_ids, pools
    for elem in elements:
        if not isinstance(elem, dict):
            continue
        lid = None
        rewards = []
        for k, v in elem.items():
            try:
                rid = int(k)
            except Exception:
                # 非整数键（如 lottery_id 字段本身）= 跳过
                continue
            rewards.append(rid)
            if isinstance(v, dict):
                lv = v.get("lottery_id")
                if lv is not None:
                    try:
                        lid = int(lv)
                    except Exception:
                        pass
        if lid is None and rewards:
            lid = rewards[0] // 100  # 兜底：reward_id 前段近似 pool（不保证准确）
        if lid is not None:
            pool_ids.add(lid)
            pools.setdefault(lid, [])
            for r in rewards:
                if r not in pools[lid]:
                    pools[lid].append(r)
    return pool_ids, pools


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        p = sys.argv[1]
        top = load_lua_config(p)
        print(type(top), (len(top) if hasattr(top, "__len__") else top))
        if "activity" in p:
            ids = activity_ids_from(p)
            print("activity_ids:", len(ids), ids[:10], "...", ids[-5:])
        if "lottery" in p:
            pids, pools = lottery_pools_from(p)
            print("pool_ids:", len(pids), sorted(pids)[:20], "...", sorted(pids)[-5:])
