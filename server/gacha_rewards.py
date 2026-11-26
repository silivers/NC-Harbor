#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抽卡奖励映射：`lottery` × `lottery_reward_pool` → 真实 item id。

## 为什么需要这一层

`calc/gacha_pools.json` 早先直接把 `lottery.lua` 的 **reward_id**（401/402/403…）
当成物品 id 塞进 `SC_LOTTERY_ExecTen.elem.item`。客户端拿到后会走

    -- Game.Lottery.LotteryController.lua: GenLtrResult
    local itemCfg = ConfigData.item[elem.item]
    if itemCfg == nil then error("Can't find item, id = " .. tostring(itemId)) end

`item` 表里没有 401/402/901 这些 id → 抽卡结果界面直接抛 LUA Error。

真实的二级映射在 `LuaConfigs.lottery_reward_pool.lua`：

    lottery[lottery_id]          = { [reward_id] = {lottery_id, reward_type} }
    lottery_reward_pool[rtype]   = { [n]         = {item_reward = <真实 item id>} }

即 reward_type 是「档位」，档位下挂若干候选条目，条目里的 `item_reward` 才是
能进背包、能被 `ConfigData.item` 认出来的物品 id。

## 诚实边界

- 卡池 id / 档位 / 候选物品 id **都来自真实配置表**（可在游戏里逐条对照）；
- 但**档位权重没有还原**：`lottery_para.prob` 的语义未从客户端代码反推出来，
  这里按「档等权、档内均等」生成，不是官方概率；
- 十连保底 / 首抽折扣 / UP 机制同样未还原。

用法：
    from gacha_rewards import load_pools
    pools = load_pools()          # {lottery_id: {reward_type: [item_id, ...]}}
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIGS = os.path.join(HERE, "..", "analysis", "decompiled", "configs")

LOTTERY = "LuaConfigs.lottery.lua"
REWARD_POOL = "LuaConfigs.lottery_reward_pool.lua"
LOTTERY_GROUP = "LuaConfigs.lottery_group.lua"


def _read(name, configs=CONFIGS):
    p = os.path.join(configs, name)
    if not os.path.isfile(p):
        raise IOError("找不到配置表: " + p)
    with open(p, "r", encoding="utf-8") as f:
        return f.read()


def _rt_table(raw):
    """收集 `local __rt_<n> = { ... }` 定义，供 N 层引用解析。

    注意 `__rt[N]`（方括号形态，见 PITFALLS J4）在本表里没有，但保险起见一并
    归一成 `__rtidx_N` 以便后续按符号取。
    """
    raw = re.sub(r"__rt\s*\[\s*(\d+)\s*\]", r"__rtidx_\1", raw)
    out = {}
    for m in re.finditer(r"local\s+__rt(?:idx)?_(\d+)\s*=\s*\{([^{}]*)\}", raw):
        out[m.group(1)] = m.group(2)
    return out


def parse_lottery(configs=CONFIGS):
    """`lottery.lua` → {lottery_id: {reward_id: reward_type}}。

    表体有两种顶层写法，必须都认：

        local lottery = {
          {                          <- 数组形式：lottery_id 在行内
            [101] = {lottery_id = 1, reward_type = 101},
          },
          [901] = {                  <- 显式 key：行内反而没写 lottery_id
            [90101] = {reward_type = 90101},
          },
        }

    所以：行内 `lottery_id` 优先，缺省时回落当前顶层块的 key。
    """
    raw = _read(LOTTERY, configs)
    i = raw.find("local lottery = {")
    j = raw.find("local __default_values")
    if i < 0 or j < 0:
        raise ValueError("lottery.lua 结构不符合预期")
    body = raw[i:j]

    pools, cur = {}, None
    for line in body.splitlines():
        # 顶层块开始：`  {` 或 `  [N] = {`（两个空格缩进）
        if re.match(r"^  \{", line):
            cur = None                       # 数组形态，lottery_id 靠行内
            continue
        m = re.match(r"^  \[(\d+)\]\s*=\s*\{", line)
        if m:
            cur = int(m.group(1))
            pools.setdefault(cur, {})
            continue
        # 条目行：`    [rid] = {lottery_id = N, reward_type = R}`
        m = re.match(r"\s+\[(\d+)\]\s*=\s*\{([^{}]*)\}", line)
        if not m:
            continue
        rid, fields = int(m.group(1)), m.group(2)
        mr = re.search(r"reward_type\s*=\s*(\d+)", fields)
        if not mr:
            continue
        ml = re.search(r"lottery_id\s*=\s*(\d+)", fields)
        pid = int(ml.group(1)) if ml else cur
        if pid is None:
            continue
        pools.setdefault(pid, {})[rid] = int(mr.group(1))
    return pools


def parse_reward_pool(configs=CONFIGS):
    """`lottery_reward_pool.lua` → {reward_type: [item_id, ...]}（保序、允许重复）。"""
    raw = _read(REWARD_POOL, configs)
    rts = _rt_table(raw)
    i = raw.find("local lottery_reward_pool = {")
    j = raw.find("local __default_values")
    if i < 0 or j < 0:
        raise ValueError("lottery_reward_pool.lua 结构不符合预期")
    body = raw[i:j]

    out, cur = {}, None
    for line in body.splitlines():
        m = re.match(r"\s{2}\[(\d+)\]\s*=\s*\{", line)
        if m:
            cur = int(m.group(1))
            out.setdefault(cur, [])
            continue
        m = re.match(r"\s+\[(\d+)\]\s*=\s*(__rt(?:idx)?_(\d+)|\{[^{}]*\})", line)
        if not m or cur is None:
            continue
        seg = rts.get(m.group(3), "") if m.group(3) else m.group(2)
        im = re.search(r"item_reward\s*=\s*(\d+)", seg)
        if im:
            out[cur].append(int(im.group(1)))
    return out


def load_pools(configs=CONFIGS):
    """合并两张表：{lottery_id: {reward_type: [item_id, ...]}}（只保留有候选的档位）。"""
    lottery = parse_lottery(configs)
    rp = parse_reward_pool(configs)
    pools = {}
    for pid, rewards in lottery.items():
        tiers = {}
        for _rid, rtype in rewards.items():
            items = rp.get(rtype)
            if items:
                tiers[rtype] = list(items)
        if tiers:
            pools[pid] = tiers
    return pools


# lottery_para 的 `__default_values`（未显式写 cost 的池用这套）
DEFAULT_COST_ID = 3001
DEFAULT_COST_NUM1 = 1
DEFAULT_COST_NUM2 = 10


def parse_costs(configs=CONFIGS):
    """`lottery_para.lua` → {lottery_id: {"cost_id": int, "num1": int, "num2": int}}。

    池 999/901（妖精显现）显式写了 `costId1 = costId2 = 3002`（心智检索券），
    其余池多半不写，走 `__default_values` 的 3001 / 1 / 10。
    """
    raw = _read("LuaConfigs.lottery_para.lua", configs)
    i = raw.find("local lottery_para = {")
    j = raw.find("local __default_values")
    if i < 0 or j < 0:
        raise ValueError("lottery_para.lua 结构不符合预期")
    body = raw[i:j]

    out, cur, cur_lid = {}, None, None
    for line in body.splitlines():
        m = re.match(r"^  \[(\d+)\]\s*=\s*\{", line)
        if m:                                   # 显式顶层块
            cur_lid = int(m.group(1))
            cur = {}
            out[cur_lid] = cur
            continue
        if re.match(r"^  \{", line):            # 数组形态：lottery_id 靠行内
            cur = {}
            cur_lid = None
            continue
        m = re.match(r"\s+(lottery_id|costId1|costId2|costId3|costNum1|costNum2|costNum3)\s*=\s*(\d+)", line)
        if m and cur is not None:
            k, v = m.group(1), int(m.group(2))
            if k == "lottery_id":
                if cur_lid is None:
                    cur_lid = v
                    out[v] = cur
                continue
            cur[k] = v
            continue
        # 条目行（`[101] = {lottery_id = 1, reward_type = 101}`）里也可能只在这带 lottery_id
        if cur is not None and cur_lid is None:
            m2 = re.search(r"lottery_id\s*=\s*(\d+)", line)
            if m2:
                cur_lid = int(m2.group(1))
                out[cur_lid] = cur

    # ``__default_values`` 段：第三档价（costId3/costNum3）就写在这里 ——
    # 池 1/4/6 共用 ``costId3=1001, costNum3=50``（池 5 在主表里显式覆盖成 0）。
    # 只截主表会把第三档读成 0，30056 特殊单抽就变成完全不扣券。
    defaults = {}
    md = re.search(r"local __default_values\s*=\s*\{(.*?)\n\}", raw[j:], re.S)
    if md:
        for k in ("costId1", "costId3", "costNum1", "costNum3"):
            mm = re.search(r"\b%s\s*=\s*(\d+)" % k, md.group(1))
            if mm:
                defaults[k] = int(mm.group(1))

    result = {}
    for lid, d in out.items():
        if lid is None:
            continue
        cost_id = int(d.get("costId2") or d.get("costId1") or DEFAULT_COST_ID)
        num1 = int(d.get("costNum1") or DEFAULT_COST_NUM1)
        num2 = int(d.get("costNum2") or DEFAULT_COST_NUM2)
        if cost_id <= 0:
            continue
        # id1/num1 与 id3/num3 是另外两条抽卡入口的价目：
        #   30065 自定义数量 = costId1 × quantities；30056 特殊单抽 = costId3/num3。
        # 不能拿上面的 cost_id(costId2) 顶替 —— 那是十连价，自定义 3 连会多扣。
        result[int(lid)] = {
            "cost_id": cost_id, "num1": num1, "num2": num2,
            "id1": int(d.get("costId1") or defaults.get("costId1")
                       or DEFAULT_COST_ID),
            "id3": int(d.get("costId3", defaults.get("costId3", 0)) or 0),
            "num3": int(d.get("costNum3", defaults.get("costNum3", 0)) or 0),
        }
    return result


def cost_of_custom(pool_id, quantities, configs=CONFIGS):
    """(cost_item_id, need_num) —— 30065 自定义数量抽：costId1 × quantities。

    客户端 `LotteryController:LtrCustomDraw` 自己算的是
    ``costNum = curLtrPoolCfg.costNum1 * ltrNum``（不是 costNum2），服务端必须
    用同一口径，否则 3 连会按十连价扣券，玩家看到的可抽次数与实际不一致。
    """
    c = parse_costs(configs).get(int(pool_id))
    if not c:
        if int(pool_id) == 1:
            c = {"id1": DEFAULT_COST_ID, "num1": DEFAULT_COST_NUM1}
        else:
            return None, 0
    n = max(1, int(quantities))
    return c.get("id1"), int(c.get("num1") or DEFAULT_COST_NUM1) * n


def cost_of_special(pool_id, configs=CONFIGS):
    """(cost_item_id, need_num) —— 30056 特殊单抽：costId3 / costNum3。

    只有 ``lottery_para`` 里显式写了 costId3 的池（4/5/6）才有第三档；其余池
    客户端 ``curLtrPoolCfg.costNum3`` 读不到就不会发这条请求，这里退化为普通
    单抽价只为「异常路径也有确定行为」。
    """
    c = parse_costs(configs).get(int(pool_id))
    if not c:
        if int(pool_id) == 1:
            return DEFAULT_COST_ID, DEFAULT_COST_NUM1
        return None, 0
    # num3 <= 0 视为「该池没有第三档」（池 5 显式写成 0）。此时不扣券：客户端
    # ``itemCount >= curLtrPoolCfg.costNum3`` 在 costNum3=0 时恒真，照样会发，
    # 服务端若退化成按 costId1 扣就会凭空多扣一次单抽价。
    if c.get("id3") and int(c.get("num3") or 0) > 0:
        return c["id3"], int(c["num3"])
    return None, 0


def cost_of(pool_id, count=1, configs=CONFIGS):
    """(cost_item_id, need_num)；无配置返回 (None, 0)。

    `lottery_para` 的第一块是「默认池」（不写 lottery_id，靠 `__default_values`
    的 lottery_id=1 兜底），所以池 1 在表里查不到 —— 这里回落到默认消耗。
    """
    c = parse_costs(configs).get(int(pool_id))
    if not c:
        if int(pool_id) == 1:
            c = {"cost_id": DEFAULT_COST_ID, "num1": DEFAULT_COST_NUM1,
                 "num2": DEFAULT_COST_NUM2}
        else:
            return None, 0
    return c["cost_id"], (c["num1"] if int(count) <= 1 else c["num2"])


def pool_item_ids(pools, pool_id):
    """某池全部可能产出的 item id（去重、保序）。"""
    out, seen = [], set()
    for items in (pools.get(int(pool_id)) or {}).values():
        for iid in items:
            if iid not in seen:
                seen.add(iid)
                out.append(iid)
    return out


def parse_lottery_groups(configs=CONFIGS):
    """`lottery_group.lua` → {group_id: [pool_id, ...]}（真实分组选中标的来源）。

    官服 30059 实采的 6 个 `selectedPoolId` 解包成 (group, pool)：
    (5,87) (8,117) (9,131) (10,133) (15,175) (16,177)，
    与这张表逐组对得上（group 5={86,87}、8={117,118}、9={130,131}…）。
    所以 `selectedPoolId` 不是账号私有数据，而是「每组当前选中的池」，
    开放所有卡池时可按本表为**每一组**生成打包值，不需要照抄官服数值。
    """
    raw = _read(LOTTERY_GROUP, configs)
    out = {}
    for m in re.finditer(
            r"list\s*=\s*\{([^}]*)\}\s*,\s*lottery_group\s*=\s*(\d+)", raw):
        ids = [int(x) for x in re.findall(r"\d+", m.group(1))]
        if ids:
            out[int(m.group(2))] = ids
    return out


if __name__ == "__main__":
    pools = load_pools()
    total_items = sum(len(v) for v in pools.values())
    print("[*] 卡池 %d 个，档位 %d 个" % (len(pools), total_items))
    for pid in (1, 4, 901, 999):
        tiers = pools.get(pid) or {}
        print("  池 %-4s 档位 %d：%s" % (
            pid, len(tiers),
            {k: len(v) for k, v in list(tiers.items())[:6]}))
    # 自检：抽卡候选全部能落在 item 表里
    try:
        import sys
        sys.path.insert(0, HERE)
        from lua_table import load_named_table
        item = load_named_table(os.path.join(CONFIGS, "LuaConfigs.item.lua"), "item")
        all_ids = set()
        for tiers in pools.values():
            for items in tiers.values():
                all_ids.update(items)
        bad = sorted(i for i in all_ids if str(i) not in item)
        print("[*] 候选 item %d 个，item 表缺失 %d 个 %s"
              % (len(all_ids), len(bad), bad[:10]))
    except Exception as e:                       # 配置表缺失时不影响主流程
        print("[!] item 表自检跳过:", e)
