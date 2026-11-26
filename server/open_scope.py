#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用「开放域」框架（open scope）—— 一处配置，多个内容域共用。

## 为什么要有这一层

`refresh_time_patch(33702)` 里原本写死了两套互不相干的开关：
`unlock.activity_mode`（活动）+ `unlock.lottery_open_ids`（抽卡池白名单），
判定逻辑散落在 `if actCat == 5 / else` 分支里。想再加「开放所有剧情 /
开放所有商店 / 开放所有活动」就得再复制一套 if-else，而且「全开」会
踩到客户端单例崩溃（PITFALLS §K/`ActivityLimitTaskCtrl`）。

本模块把「开放哪些 id」抽象成**域（domain）**：

    OpenScope(domain, mode, include, exclude, safety)
        .is_open(item_id, meta) -> bool

每个域只注册一份元数据（安全规则 + 默认模式），判定逻辑只有一份。
新增域 = 在 `DOMAIN_SPECS` 里加一条，不需要改 33702 注入代码。

## 域划分（当前基于 SC_ACTIVITY_Detail 33702，互斥且无遗漏）

| 域 | 取哪些活动帧 | 客户端入口 | 默认模式 |
|---|---|---|---|
| `lottery` | actCat=5（495 帧 / 495 个唯一池 id） | 抽卡界面（无 ct，不在活动列表） | `all` |
| `activity` | actCat!=5（291 帧 / 78 个唯一 actId） | 活动列表 / 关卡界面 | `visible` |

⚠️ 33702 的 `actId` **不是全局唯一键**：活动域 291 帧只对应 78 个 actId
（47 个 id 横跨多个 actCat），且与抽卡池 id 重号 76 个。所以判定必须
**逐帧**进行并带 `actCat`；`enumerate_universe()` 以帧 key 为索引保留全部帧，
只有 `lottery` 域的 actId 恰好与池 id 一一对应，可直接给 30059 用。

## 四种模式

| mode | 含义 |
|---|---|
| `none` | 全关（等价旧 `activity_mode=wait`） |
| `whitelist` | 只开 `include` 里显式列出的 id |
| `visible` | 只开 `meta.has_ct` 为真的（等价旧 `activity_mode=open` 的非卡池部分） |
| `all` | 开全集，减去 `exclude` 与 `safety` 判定的危险项 |

优先级（高→低）：`exclude` > `include`（强制开）> `mode` 判定 > `safety`。

## 安全护栏（safety=true，可关）

- `activity`：`actCat=30`（ActvtLimitTask，基线里 8 个）同时置 OpenState 会
  二次调用 `ActivityLimitTaskCtrl:InitActLimitTaskCtrl` 单例 → `error(...)` →
  帧链中断断连（2026-10-10 真机两次复现，PITFALLS §K）。`all` 模式默认排除。
- `lottery`：暂无已知必崩类；495 池全开时 491 个 `lifeCat=1` 会走 `os.date`，
  但 `forever_tm()` 已保证落在 32 位 time_t 内，通用时间守卫再兜一层。

## 红线

- 抓包/录制基线**只作形状依据**；本模块只读 `state/sections.json` 的
  **字段结构**（actCat/actId/lifeCat/ct），不回放任何字节。
- 「开放所有」是**本地单人环境的约定状态**，不是官方运营状态；
  官方档位概率 / 活动配置语义仍未还原（边界说明）。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SECTIONS_PATH = os.path.join(HERE, "state", "sections.json")
CONFIG_PATH = os.path.join(HERE, "config.json")
POOLS_PATH = os.path.join(HERE, "calc", "gacha_pools.json")
ACTIVITY_CMD = 33702

MODES = ("none", "whitelist", "visible", "all")
LOTTERY_CAT = 5
UNSAFE_ACTIVITY_CATS = frozenset((30,))       # ActvtLimitTask 单例崩溃

# 「必须有至少一个真·OpenState 帧」的活动类。
# actCat=1 BattlePass：Game.Skin.SkinController:GetActFrameDataBySkinCfg 在
# 找不到对应活动帧时，会 fallback 到
#   GetShowByActType(eActivityType.BattlePass)
# 并直接 `pairs(curBPActDataDic)`；_openCatDic[1] 为 nil 时抛
# "bad argument #1 to 'for iterator' (table expected, got nil)"
# → 皮肤列表渲染中断 → 图灵等角色皮肤界面卡死（2026-11-08 真机复现）。
# 客户端未做 nil 保护，只能由服务端保证这个类目有已开放帧。
DEFAULT_ANCHOR_CATS = (1,)

_CACHE = {}


# ---------------------------------------------------------------- 安全规则
def _lottery_unsafe(meta):
    """抽卡池当前没有已知必崩类；留钩子供后续扩展。"""
    return False


def _activity_unsafe(meta):
    """`all` 模式下要避开的危险活动类。"""
    try:
        return int(meta.get("actCat", 0)) in UNSAFE_ACTIVITY_CATS
    except (TypeError, ValueError):
        return False


DOMAIN_SPECS = {
    "lottery": {
        "desc": "抽卡池（33702 actCat=5）",
        "cat": LOTTERY_CAT,
        "safety": _lottery_unsafe,
        "default_mode": "whitelist",
        "default_include": (901, 999),
    },
    "activity": {
        "desc": "活动（33702 actCat!=5）",
        "cat": None,
        "safety": _activity_unsafe,
        "default_mode": "visible",
        "default_include": (),
    },
}


# ---------------------------------------------------------------- 数据工具
def _as_int_set(values):
    out = set()
    for v in values or []:
        try:
            out.add(int(v))
        except (TypeError, ValueError):
            continue
    return frozenset(out)


def _sections(sections_path=None):
    """读 33702 帧（带 mtime 缓存）；只取结构字段，不做语料回放。"""
    path = os.path.abspath(sections_path or SECTIONS_PATH)
    key = ("sections", path)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    hit = _CACHE.get(key)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        frames = d[str(ACTIVITY_CMD)]["frames"]
        data = frames[0].get("data", frames[0])
    except Exception:
        data = {}
    _CACHE[key] = (mt, data)
    return data


def enumerate_universe(domain, sections_path=None):
    """域全集 → {frame_key: meta}，**逐帧保留、不按 actId 去重**。

    meta 只含结构字段（actId/actCat/lifeCat/has_ct），不含任何账号数值，
    也不回放任何字节。逐帧是必须的：活动域 291 帧只有 78 个唯一 actId。
    """
    if domain not in DOMAIN_SPECS:
        raise KeyError("未注册的开放域: %s（可用: %s）" %
                       (domain, ", ".join(sorted(DOMAIN_SPECS))))
    data = _sections(sections_path)
    out = {}
    for key, v in data.items():
        if not isinstance(v, dict):
            continue
        try:
            cat = int(v.get("actCat", 0))
            item_id = int(v.get("actId", 0))
        except (TypeError, ValueError):
            continue
        if not item_id:
            continue
        if (cat == LOTTERY_CAT) != (domain == "lottery"):
            continue
        ct = v.get("ct") or {}
        out[_to_int(key)] = {
            "frame_key": _to_int(key),
            "actId": item_id,
            "actCat": cat,
            "lifeCat": _to_int(v.get("lifeCat", 1)),
            "has_ct": bool(ct.get("nameId") or ct.get("enterType")),
        }
    return out


def _to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def pools_with_local_candidates():
    """`calc/gacha_pools.json` 里有真实候选 item 的池 id（抽卡演算可用）。"""
    try:
        with open(POOLS_PATH, "r", encoding="utf-8") as f:
            pools = json.load(f).get("pools", {})
        return frozenset(int(p) for p in pools if pools[p].get("entries"))
    except Exception:
        return frozenset()


# ---------------------------------------------------------------- 判定核心
class OpenScope(object):
    """一个域的开放判定器（纯逻辑、无 IO，可安全放进每帧热路径）。"""

    __slots__ = ("domain", "mode", "include", "exclude", "safety_on",
                 "safety", "legacy", "source", "stats")

    def __init__(self, domain, mode="whitelist", include=(), exclude=(),
                 safety_on=True, legacy=False, source="config"):
        self.domain = domain
        self.mode = mode if mode in MODES else DOMAIN_SPECS[domain]["default_mode"]
        self.include = _as_int_set(include)
        self.exclude = _as_int_set(exclude)
        self.safety_on = bool(safety_on)
        self.safety = DOMAIN_SPECS[domain]["safety"]
        self.legacy = bool(legacy)
        self.source = source
        self.stats = {"checked": 0, "open": 0, "by_include": 0,
                      "by_exclude": 0, "by_safety": 0}

    def reset_stats(self):
        """把逐帧统计归零（批量预演后调用，避免伪增计数）。"""
        self.stats = {k: 0 for k in self.stats}
        return self.stats

    def is_open(self, item_id, meta=None):
        """判定单个 id 是否开放；meta 提供 actCat/has_ct 等结构信息。"""
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            return False
        s = self.stats
        s["checked"] += 1
        if iid in self.exclude:
            s["by_exclude"] += 1
            return False
        if iid in self.include:
            s["by_include"] += 1
            s["open"] += 1
            return True
        if self.mode == "none":
            return False
        if self.mode == "whitelist":
            return False
        if self.mode == "visible":
            ok = bool((meta or {}).get("has_ct"))
            s["open"] += int(ok)
            return ok
        # mode == "all"
        if self.safety_on and self.safety(meta or {}):
            s["by_safety"] += 1
            return False
        s["open"] += 1
        return True

    def resolve_ids(self, universe=None, sections_path=None):
        """返回该域实际开放的 **actId 集合**（逐帧判定后去重）。

        lottery 域的 actId 就是池 id，可直接给 30059 用；activity 域的
        actId 与池 id 重号，只能当统计/预览用，判定请始终逐帧 + 带 actCat。
        """
        if universe is None:
            universe = enumerate_universe(self.domain, sections_path)
        snap = {k: 0 for k in self.stats}
        out = {meta["actId"] for meta in universe.values()
               if self.is_open(meta["actId"], meta)}
        # resolve_ids 是批量统计，不要污染逐帧 stats
        self.stats = snap
        return frozenset(out)

    def count_open_frames(self, universe):
        """逐帧统计真正会被置 OpenState 的帧数（预览用）。"""
        snap = {k: 0 for k in self.stats}
        n = sum(1 for meta in universe.values()
                if self.is_open(meta["actId"], meta))
        self.stats = snap
        return n

    def describe(self):
        return {
            "domain": self.domain,
            "mode": self.mode,
            "include": sorted(self.include),
            "exclude": sorted(self.exclude),
            "safety": self.safety_on,
            "legacy": self.legacy,
            "source": self.source,
        }


# ---------------------------------------------------------------- 配置解析
def _legacy_scope(domain, cfg):
    """兼容旧 `activity_mode` + `lottery_open_ids`（不写新 `open` 段时）。

    逐条对齐旧 refresh_time_patch 的判定，保证既有自检与线上行为不变：
      open       -> lottery whitelist(ids) / activity visible
      wait       -> 两域 none
      open_all / true / 1 -> 两域 all（safety 关闭，保持旧语义）
    """
    raw = str(cfg.get("activity_mode", "open") or "open").lower()
    try:
        ids = cfg.get("lottery_open_ids")
        ids = tuple(int(x) for x in ids) if ids else DOMAIN_SPECS["lottery"]["default_include"]
    except (TypeError, ValueError):
        ids = DOMAIN_SPECS["lottery"]["default_include"]
    if raw == "wait":
        mode = "none"
    elif raw in ("open_all", "true", "1"):
        mode = "all"
    elif domain == "lottery":
        mode = "whitelist"
    else:
        mode = "visible"
    return OpenScope(domain, mode=mode,
                     include=ids if domain == "lottery" and mode == "whitelist" else (),
                     safety_on=False, legacy=True, source="legacy(activity_mode=%s)" % raw)


def resolve(domain, unlock_cfg, sections_path=None):
    """构造域判定器。优先新 `unlock.open.<domain>`，缺段时回落旧配置。

    `sections_path` 仅为将来账号级分片预留；判定器本身不依赖它。
    """
    if domain not in DOMAIN_SPECS:
        raise KeyError("未注册的开放域: %s" % domain)
    cfg = unlock_cfg or {}
    block = (cfg.get("open") or {}).get(domain)
    if not isinstance(block, dict) or not block:
        return _legacy_scope(domain, cfg)
    spec = DOMAIN_SPECS[domain]
    mode = str(block.get("mode", spec["default_mode"]) or spec["default_mode"]).lower()
    include = block.get("include")
    if include is None and mode == "whitelist":
        include = cfg.get("lottery_open_ids") if domain == "lottery" else ()
        if include is None:
            include = spec["default_include"]
    return OpenScope(domain, mode=mode, include=include or (),
                     exclude=block.get("exclude") or (),
                     safety_on=block.get("safety", True),
                     legacy=False, source="config(unlock.open.%s)" % domain)


def anchor_cats(domain, unlock_cfg):
    """返回该域「必须保证至少一个真·OpenState 帧」的 actCat 集合。

    配置：`unlock.open.activity.anchor_cats`，默认 `(1,)`（BattlePass）。
    置 `[]` 可关闭（仅调试；会让皮肤界面重新卡死）。
    """
    if domain != "activity":
        return frozenset()
    cfg = unlock_cfg or {}
    block = (cfg.get("open") or {}).get("activity") or {}
    vals = block.get("anchor_cats", DEFAULT_ANCHOR_CATS)
    return _as_int_set(vals)


def anchor_act_ids(domain, unlock_cfg):
    """返回 `{actCat: frozenset(actId)}` —— 按「类别 + 活动」精确指定的锚点。

    `anchor_cats` 是「每类取 id 最大的那一帧」，对签到（actCat=4）不合适：
    19 帧里 id 最大的是节日签到 actId=22（sign_type=2），
    而通用入口是新手签到 actId=1（sign_type=1）。

    ⚠️ 不能只用 actId 全局匹配 —— actId 在不同 actCat 间**会重号**
    （基线 786 帧里 actCat=4/59/5 都有 actId=1 的帧），
    全局匹配会被 id 更大的其它类别帧抢占。

    配置：`unlock.open.activity.anchor_act_ids`，例 `{"4": [1]}`。
    每个 (actCat, actId) 组合最多命中 1 帧（同组合多帧时取 id 最大者）。
    """
    if domain != "activity":
        return {}
    cfg = unlock_cfg or {}
    block = (cfg.get("open") or {}).get("activity") or {}
    raw = block.get("anchor_act_ids")
    out = {}
    if isinstance(raw, dict):
        for cat_s, ids in raw.items():
            cat = _to_int(cat_s, -1)
            if cat < 0:
                continue
            s = _as_int_set(ids)
            if s:
                out[cat] = s
    return out


def full_open_cats(domain, unlock_cfg):
    """返回「该类别**全部**开放帧都真正 OpenState」的 actCat 集合。

    与 `anchor_cats`（每类 1 帧）的区别：全开会为该类别每一帧建立客户端
    OpenState，副作用是每帧都会触发 `ActivityFrameOpenFunc[cat]`，
    对 SevenDayLogin 而言会连续弹出 N 次签到自动引导。
    故默认空，仅在明确需要「整类全开」时才配置。

    配置：`unlock.open.activity.full_open_cats`，默认 `[]`。
    """
    if domain != "activity":
        return frozenset()
    cfg = unlock_cfg or {}
    block = (cfg.get("open") or {}).get("activity") or {}
    return _as_int_set(block.get("full_open_cats"))


def open_ids(domain, unlock_cfg, sections_path=None):
    """便捷入口：直接拿到开放 id 集合（带缓存，key 含配置与源文件 mtime）。"""
    if domain not in DOMAIN_SPECS:
        raise KeyError("未注册的开放域: %s" % domain)
    path = os.path.abspath(sections_path or SECTIONS_PATH)
    key = ("ids", domain, json.dumps(unlock_cfg or {}, sort_keys=True,
                                     ensure_ascii=False, default=str),
           path)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = 0
    hit = _CACHE.get(key)
    if hit and hit[0] == mt:
        return hit[1]
    scope = resolve(domain, unlock_cfg)
    ids = scope.resolve_ids(sections_path=path)
    _CACHE[key] = (mt, ids)
    return ids


def preview(domain, unlock_cfg=None, sections_path=None, mode=None):
    """CLI/自检用：算出全集、开放集、排除明细。"""
    if unlock_cfg is None:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                unlock_cfg = json.load(f).get("unlock", {})
        except Exception:
            unlock_cfg = {}
    if mode:
        cfg = dict(unlock_cfg or {})
        op = dict(cfg.get("open") or {})
        blk = dict(op.get(domain) or {})
        blk["mode"] = mode
        op[domain] = blk
        cfg["open"] = op
        unlock_cfg = cfg
    universe = enumerate_universe(domain, sections_path)
    scope = resolve(domain, unlock_cfg)
    opened = scope.resolve_ids(universe)
    open_frames = scope.count_open_frames(universe)
    all_ids = {m["actId"] for m in universe.values()}
    safety_hit = sorted(m["frame_key"] for m in universe.values()
                        if scope.safety_on and scope.safety(m))
    return {
        "domain": domain,
        "scope": scope.describe(),
        "frames": len(universe),
        "unique_ids": len(all_ids),
        "opened": len(opened),
        "open_frames": open_frames,
        "closed_frames": len(universe) - open_frames,
        "sample_opened": sorted(opened)[:10],
        "safety_excluded_frames": safety_hit,
        "explicit_excluded": sorted(scope.exclude & all_ids),
        "local_candidates": len(pools_with_local_candidates() & all_ids)
        if domain == "lottery" else None,
    }


# ---------------------------------------------------------------- CLI / 自检
def _cli(argv):
    import argparse
    p = argparse.ArgumentParser(description="通用开放域预览")
    p.add_argument("--domain", default="lottery", choices=sorted(DOMAIN_SPECS))
    p.add_argument("--mode", choices=MODES, help="临时覆盖模式（不改配置）")
    p.add_argument("--config", help="指定 config.json 路径")
    p.add_argument("--sections", help="指定 sections.json 路径")
    p.add_argument("--json", action="store_true")
    p.add_argument("--selftest", action="store_true")
    a = p.parse_args(argv)
    cfg = {}
    if a.config:
        with open(a.config, "r", encoding="utf-8") as f:
            cfg = json.load(f).get("unlock", {})
    if a.selftest:
        return _selftest()
    r = preview(a.domain, cfg or None, a.sections, a.mode)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        s = r["scope"]
        print("[%s] mode=%s safety=%s source=%s" %
              (r["domain"], s["mode"], s["safety"], s["source"]))
        print("  帧 %d（唯一 actId %d）→ 开放帧 %d / 开放 id %d / 关闭帧 %d" %
              (r["frames"], r["unique_ids"], r["open_frames"],
               r["opened"], r["closed_frames"]))
        if r["domain"] == "lottery":
            print("  其中有本地抽卡候选的池: %d" % (r["local_candidates"] or 0))
        print("  开放样例: %s" % r["sample_opened"])
        print("  显式排除: %s" % r["explicit_excluded"])
        print("  安全护栏命中帧: %s" % r["safety_excluded_frames"][:12])
    return 0


def _selftest():
    """框架纯逻辑自检；不依赖真机、不读录制字节做回放。"""
    ok = bad = 0

    def chk(name, cond, detail=""):
        nonlocal ok, bad
        if cond:
            ok += 1
            print("  [OK] %s %s" % (name, detail))
        else:
            bad += 1
            print("  [FAIL] %s %s" % (name, detail))

    print("[1] 模式语义")
    s = OpenScope("lottery", "all")
    chk("all 开放任意池", s.is_open(120, {"actCat": 5}))
    chk("exclude 优先于 all", not OpenScope("lottery", "all", exclude=[120]).is_open(120, {}))
    chk("include 强制开", OpenScope("lottery", "none", include=[120]).is_open(120, {}))
    chk("none 全关", not OpenScope("lottery", "none").is_open(120, {}))
    chk("whitelist 默认关", not OpenScope("lottery", "whitelist").is_open(120, {}))
    chk("visible 看 has_ct",
        OpenScope("activity", "visible").is_open(1, {"actCat": 1, "has_ct": True})
        and not OpenScope("activity", "visible").is_open(2, {"actCat": 1, "has_ct": False}))
    chk("all + safety 排除 actCat=30",
        not OpenScope("activity", "all").is_open(3, {"actCat": 30}))
    chk("关掉 safety 后 actCat=30 可开",
        OpenScope("activity", "all", safety_on=False).is_open(3, {"actCat": 30}))

    print("[2] 旧配置兼容（activity_mode + lottery_open_ids）")
    legacy = {"activity_mode": "open", "lottery_open_ids": [901, 999]}
    l = resolve("lottery", legacy)
    a = resolve("activity", legacy)
    chk("lottery 走 whitelist", l.mode == "whitelist" and l.legacy,
        "%s / %s" % (l.mode, sorted(l.include)))
    chk("901/999 开、120 关", l.is_open(901, {}) and l.is_open(999, {})
        and not l.is_open(120, {}))
    chk("activity 走 visible", a.mode == "visible" and a.legacy)
    chk("带 ct 开、不带 ct 关",
        a.is_open(1, {"has_ct": True}) and not a.is_open(2, {"has_ct": False}))
    chk("wait 两域全关", resolve("lottery", {"activity_mode": "wait"}).mode == "none"
        and resolve("activity", {"activity_mode": "wait"}).mode == "none")
    chk("open_all 两域 all", resolve("lottery", {"activity_mode": "open_all"}).mode == "all"
        and resolve("activity", {"activity_mode": "open_all"}).mode == "all")

    print("[3] 新配置 + 真实 33702 形状")
    cfg = {"open": {"lottery": {"mode": "all", "safety": True},
                    "activity": {"mode": "visible", "safety": True}}}
    u_l = enumerate_universe("lottery")
    u_a = enumerate_universe("activity")
    chk("lottery 495 帧 / 495 唯一池 id",
        len(u_l) == 495 and len({m["actId"] for m in u_l.values()}) == 495,
        "%d 帧" % len(u_l))
    chk("activity 291 帧 / 78 唯一 actId（actId 不唯一）",
        len(u_a) == 291 and len({m["actId"] for m in u_a.values()}) == 78,
        "%d 帧" % len(u_a))
    chk("两域按帧互斥且合计 786",
        not (set(u_l) & set(u_a)) and len(u_l) + len(u_a) == 786)
    ids_l = resolve("lottery", cfg).resolve_ids(u_l)
    ids_a = resolve("activity", cfg).resolve_ids(u_a)
    chk("新配置开放全部 495 池", len(ids_l) == 495, str(len(ids_l)))
    chk("activity visible 与旧语义一致（243 帧 / 78 id）",
        len(ids_a) == len(resolve("activity", legacy).resolve_ids(u_a))
        and resolve("activity", cfg).count_open_frames(u_a) == 243,
        "id=%d" % len(ids_a))
    all_a = resolve("activity", {"open": {"activity": {"mode": "all"}}})
    n_cat30 = sum(1 for m in u_a.values() if m["actCat"] == 30)
    n_open_a = all_a.count_open_frames(u_a)
    chk("all + safety 排除全部 actCat=30 帧",
        n_open_a == len(u_a) - n_cat30,
        "%d/%d, cat30=%d" % (n_open_a, len(u_a), n_cat30))
    chk("exclude 生效", 120 not in resolve(
        "lottery", {"open": {"lottery": {"mode": "all", "exclude": [120]}}}).resolve_ids(u_l))

    print("[4] 缓存与便捷入口")
    chk("open_ids 返回 frozenset", isinstance(open_ids("lottery", cfg), frozenset))
    chk("open_ids 与 resolve_ids 一致",
        open_ids("lottery", cfg) == resolve("lottery", cfg).resolve_ids(u_l))
    try:
        resolve("unknown", {})
        chk("未注册域抛 KeyError", False)
    except KeyError:
        chk("未注册域抛 KeyError", True)

    print("-" * 52)
    print("%s  %d 通过 / %d 失败" % ("PASS" if bad == 0 else "FAIL", ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
