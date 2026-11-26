#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置表加载器 —— B 方案「数据驱动」核心。

配置表是 JSON 文档（未来可替换为 APK LuaConfigs 反推表）。
约定结构：
  {
    "_comment": "人类可读说明",
    "pools": {
      "<pool_id 字符串>": {
        "name": "池名",
        "entries": [
          {"id": <物品/英雄 id>, "weight": <整数权重>, "num": <数量,默认1>, "firstReward": <bool,默认false>},
          ...
        ]
      }
    }
  }

weighted_pick 按 weight 抽取单项；权重为 0 的项永不中出。
"""
import os
import json


class ConfigTableError(Exception):
    """配置表缺失或结构非法。"""


def load_table(path):
    """加载配置表 JSON；缺失或结构非法抛 ConfigTableError。"""
    if not os.path.isfile(path):
        raise ConfigTableError(f"配置表不存在: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise ConfigTableError(f"配置表解析失败: {e}")
    if not isinstance(data, dict) or "pools" not in data:
        raise ConfigTableError("配置表缺少 'pools' 字段")
    if not isinstance(data["pools"], dict):
        raise ConfigTableError("'pools' 必须是对象")
    return data


def load_json(path):
    """加载任意域配置 JSON（不要求 'pools' 结构），失败抛 ConfigTableError。

    与 load_table 的区别：load_table 面向「抽卡池」结构做校验；
    load_json 只保证是 dict，供 chip/sweep/explore/dorm 等域使用。
    """
    if not os.path.isfile(path):
        raise ConfigTableError(f"配置表不存在: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise ConfigTableError(f"配置表解析失败: {e}")
    if not isinstance(data, dict):
        raise ConfigTableError("域配置必须是 JSON 对象")
    return data


def pick_weighted_index(rng, weights):
    """按整数权重列表抽取下标；权重和 <=0 时抛 ConfigTableError。"""
    ws = [max(0, int(w or 0)) for w in weights]
    total = sum(ws)
    if total <= 0:
        raise ConfigTableError("权重和为 0，无法抽取")
    r = rng.random() * total
    upto = 0
    for i, w in enumerate(ws):
        upto += w
        if r < upto:
            return i
    return len(ws) - 1


def weighted_pick(rng, entries):
    """按 weight 抽取一项，返回该项 dict。entries 必须非空且权重和 > 0。"""
    total = sum(max(0, int(e.get("weight", 0))) for e in entries)
    if total <= 0:
        raise ConfigTableError("权重和为 0，无法抽取")
    r = rng.random() * total
    upto = 0
    for e in entries:
        upto += max(0, int(e.get("weight", 0)))
        if r < upto:
            return e
    return entries[-1]


def pool_of(table, pool_id, default_pool="1"):
    """从 table['pools'] 取池；缺失则返回默认池（仍缺失返回 None）。"""
    pools = table.get("pools", {})
    p = pools.get(str(pool_id))
    if p is None and isinstance(pool_id, int):
        p = pools.get(str(int(pool_id)))
    if p is None:
        p = pools.get(str(default_pool))
    return p
