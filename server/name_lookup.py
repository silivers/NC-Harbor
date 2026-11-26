# -*- coding: utf-8 -*-
"""ID -> 名称解析（Web 面板 /api/names 专用，纯 stdlib）。

名称来源优先级：
1. `server/data/lang_zh.json` —— text-id -> 中文名（2026-11-11 已接入：
   真相源是 `luascripts/configs.ab` 内的 `LuaConfigs.locale_text.lua`
   字节码，经 unluac 反编译提取 34269 条；`zh_cn.ab` 是空壳死路，
   详见 tools/build/extract_lang_zh.py 文档）。
2. `hero_data.name_en` —— 93/93 人形英文名（623 本地化表自带，兜底用）。
3. 均无 -> 返回 None，前端回退显示原始 id（绝不编造名称）。

注意：623 张 LuaConfigs 里所有 `name` 字段都是 text-id（整数），
不含可读文本；语言表不在 LuaConfigs 体系内（是 TextAsset），
因此「text_id -> 中文」只能走 lang_zh.json。
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
LANG_PATH = os.path.join(HERE, "data", "lang_zh.json")

_lang_cache = None


def _lang():
    """text-id -> 文本 的映射；文件不存在/损坏时返回 {}（不抛错）。"""
    global _lang_cache
    if _lang_cache is None:
        try:
            with open(LANG_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            _lang_cache = {str(k): str(v) for k, v in d.items()
                           if not str(k).startswith("_") and v}
        except Exception:
            _lang_cache = {}
    return _lang_cache


def lang_loaded():
    """语言表是否可用（决定面板能否中文化）。"""
    return bool(_lang())


def _ct(name):
    import config_tables as CT
    return CT.get(name) or {}


def _t(text_id):
    """text-id -> 中文（未命中返回 None）。"""
    if text_id is None:
        return None
    return _lang().get(str(text_id))


# ------------------------------------------------------------------ 人形
def hero_name(hid):
    """heroId -> 名称：中文（lang 命中）> 英文 name_en > None。"""
    h = _ct("hero_data").get(str(hid)) or {}
    return _t(h.get("name")) or h.get("name_en") or None


# ------------------------------------------------------------------ 物品
def item_name(iid):
    """itemId -> 名称（lang 命中才给，否则 None）。"""
    row = _ct("item").get(str(iid)) or {}
    return _t(row.get("name"))


# ------------------------------------------------------------------ 礼包
def gift_names():
    """giftId -> 展示名（分组名经 lang 解析；未命中返回 None 不入表）。"""
    out = {}
    try:
        import pay_catalog as PC
        cat = PC.Catalog()
        cat.table("pay_gift")            # 触发惰性加载 + 索引
        by_gift = getattr(cat, "_by_gift", {}) or {}
        for gid, p in by_gift.items():
            nm = _t(p.get("group_name"))
            if nm:
                out[str(gid)] = nm
    except Exception:
        pass
    return out


def gift_list():
    """[{giftId, name}] —— 礼包下拉用；name 可能为 None（lang 未接入）。"""
    out = []
    try:
        import pay_catalog as PC
        cat = PC.Catalog()
        cat.table("pay_gift")            # 触发惰性加载 + 索引
        by_gift = getattr(cat, "_by_gift", {}) or {}
        for gid in sorted(by_gift, key=lambda x: int(x) if str(x).isdigit() else 0):
            p = by_gift[gid]
            out.append({"giftId": int(gid) if str(gid).isdigit() else gid,
                        "name": _t(p.get("group_name"))})
    except Exception:
        pass
    return out


# ------------------------------------------------------------------ 汇总
def names_payload(item_ids=()):
    """面板一次性名称包：hero 全量 + item（指定 id 集）+ fairy + gift。

    item_ids 传当前存档实际持有的 itemId + 常用货币；lang 未就绪时
    这些条目值为 None，前端显示原始 id。
    """
    heroes = {}
    for hid in (_ct("hero_data") or {}):
        nm = hero_name(hid)
        if nm:
            heroes[str(hid)] = nm

    items = {}
    for iid in item_ids:
        nm = item_name(iid)
        if nm:
            items[str(iid)] = nm

    fairies = {}
    fd = _ct("fairy_data")
    for row in (fd if isinstance(fd, list) else []):
        nm = _t(row.get("name"))
        if nm:
            fairies[str(row.get("id"))] = nm

    return {"hero": heroes, "item": items, "fairy": fairies,
            "gift": gift_names(), "gift_list": gift_list(),
            "lang_loaded": lang_loaded()}


# ------------------------------------------------------------------ 自检
def selftest():
    heroes = _ct("hero_data")
    assert heroes, "hero_data 表缺失"
    n_en = sum(1 for h in heroes.values() if h.get("name_en"))
    assert n_en > 0, "hero_data 无 name_en"
    p = names_payload(item_ids=["1002", "6"])
    assert "hero" in p and "lang_loaded" in p
    print("[name_lookup] heroes=%d(name_en=%d) lang=%s"
          % (len(heroes), n_en, "loaded" if lang_loaded() else "missing"))
    return 0
