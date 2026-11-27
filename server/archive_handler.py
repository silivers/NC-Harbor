#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""档案室写协议补全（HandBook / UIHeroInformation / 白情相册）。

覆盖 `archive_rules.json` 的 11 条 CS 里的 9 条：解析 → 账号级落盘 → 合法 SC 应答。
另 2 条（33312 签名 / 10108 客户端记录）已移交 `feature_user_profile`，
因为它们的真值只在登录包 `userBrief` 里，必须与外观字段共用同一回填点。

核心 `CS_HERO_Record(30048)`：
  - `typ=1`（`eHeroInfoenum.recordType.archives`）= 好感剧情领奖，
    按 `friendship_award[heroId][friendship_level]` 发真实配置奖励，幂等；
  - `typ=0`（`recordType.audio`）= 语音已听标记，只落盘不发奖。
  客户端依据：`UINHeroInfoStrotyNode.lua:80` / `UINHeroInfoVoiceNodeItem.lua:52`
  / `eHeroInfoenum.lua:7`。

`SC_Activity_Polariod_History(35420)` 必须带非空 `data`：
`UIWhiteDayHistoryAlbum.lua:40` 会在 `args.Count == 0` 时 `error()`，
空包会直接 LuaException。故这里恒填至少一条 `data.data`。

## 账号隔离红线
落盘一律走 `ctx.store`（`FeatureStore`，由账号级 write_base 注入），
**不读** `config.active_account` / `profiles.active`、**不 import** 任何指向
default 账号的模块级目录常量。静态规则（奖励表/命令表）与账号无关，可模块级加载。

## 诚实边界
誓约奖励、相册照片 id、皮肤供给是**离线占位**（`archive_rules.json` 可替换）；
官方活动数值、抽取概率、任务链、剧情结算未还原。好感剧情奖励是实采配置。
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY,  # noqa: E402
                            decode_req)

RULES_PATH = os.path.join(HERE, "archive_rules.json")
STATE_FILE = "archive_state"
MAX_ACTIONS = 200
FALLBACK_REWARD = [[1002, 20]]


def load_rules():
    try:
        with open(RULES_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception as e:
        print("[!] archive_rules.json 读取失败，档案室写协议停用: %s" % e)
        return {}


RULES = load_rules()
COMMANDS = {}
for _k, _v in (RULES.get("commands") or {}).items():
    try:
        COMMANDS[int(_k)] = _v
    except (TypeError, ValueError):
        pass


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _state(ctx):
    return ctx.store.load(STATE_FILE)


def _put(ctx, d):
    d["updated_at"] = _now()
    ctx.store.save(STATE_FILE, d)


def _action(ctx, d, kind, **kw):
    acts = list(d.get("actions") or [])
    row = {"kind": kind, "ts": _now()}
    row.update(kw)
    acts.append(row)
    d["actions"] = acts[-MAX_ACTIONS:]


def _ack(ctx, sc, fill=None):
    """构造 ret=0 的 SC；无配对 SC（10108）返回空列表表示「已处理、不发帧」。"""
    if sc is None:
        return []
    try:
        ack, _ = Response.build(sc, fill=fill)
    except Exception as e:
        print("[!] 档案室 SC 构造失败 %s: %s" % (sc, e))
        return []
    if ack is None:
        return []
    return [ctx.emit(sc, ack, "archive")]


def _pairs(xs):
    out = []
    for x in xs or []:
        try:
            out.append((int(x[0]), int(x[1])))
        except Exception:
            pass
    return out


def _award_pairs(hero, val):
    """好感剧情奖励：优先实采配置，缺档时给占位并在动作日志标 fallback。"""
    tbl = RULES.get("friendship_award") or {}
    items = (tbl.get(str(hero)) or {}).get(str(val))
    if items:
        return _pairs(items), False
    return _pairs(RULES.get("vow_reward") or FALLBACK_REWARD), True


def _grant(ctx, out, pairs, key):
    """发奖并追加 30012；任何异常都吞掉，保证 ack 不丢。"""
    if ctx.backpack is None or not pairs:
        return
    try:
        _, diff = ctx.backpack.grant(
            pairs, dedupe_key=key, dedupe_bucket="archive_granted")
        if diff is not None:
            out.append(ctx.emit(30012, diff, "archive_reward"))
    except Exception as e:
        print("[!] 档案室发奖异常 %s: %s" % (key, e))


# ------------------------------------------------------------ 人形档案 / 语音
def _hero_record(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    hero = int(getattr(req, "heroId", 0) or 0)
    typ = int(getattr(req, "typ", 0) or 0)
    val = int(getattr(req, "val", 0) or 0)
    d = _state(ctx)
    records = dict(d.get("records") or {})
    rec = dict(records.get(str(hero)) or {})
    out = []
    if typ == 1:                      # archives：好感剧情领奖
        ck = "%s:%s" % (hero, val)
        claimed = set(rec.get("claimed") or [])
        rec["archives"] = sorted(set(rec.get("archives") or []) | {val})
        first = ck not in claimed
        if first:
            claimed.add(ck)
            pairs, fallback = _award_pairs(hero, val)
            _grant(ctx, out, pairs, "archive:%s" % ck)
        else:
            fallback = False
        rec["claimed"] = sorted(claimed)
        _action(ctx, d, "hero_record_award", hero=hero, level=val,
                first=first, fallback=fallback)
    else:                             # audio：语音已听
        rec["audio"] = sorted(set(rec.get("audio") or []) | {val})
        _action(ctx, d, "hero_record_audio", hero=hero, val=val)
    records[str(hero)] = rec
    d["records"] = records
    _put(ctx, d)
    return _ack(ctx, 30049) + out


# ------------------------------------------------------------ 客户端记录（无 SC）
# 2026-11-23：33312 签名 / 10108 客户端记录已移交 `feature_user_profile`
# （落 write/user_profile.json，由 patch_user_brief 在 10005 回填）。
# 旧实现在这里落 archive_state.signature / client_record，登录无人回填 →
# 改完重登即回到官服抓包基线。本模块不再登记这两条，函数一并删除，
# 避免「同一字段两个写者」。


# ------------------------------------------------------------ 誓约
def _vow(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    hero = int(getattr(req, "heroId", 0) or 0)
    d = _state(ctx)
    vows = dict(d.get("vows") or {})
    first = str(hero) not in vows
    vows[str(hero)] = {"cost2": bool(getattr(req, "cost2", False)),
                       "ts": _now()}
    d["vows"] = vows
    pairs = _pairs(RULES.get("vow_reward") or FALLBACK_REWARD)
    out = []
    if first:
        _grant(ctx, out, pairs, "vow:%s" % hero)

    def fill(m):
        # reward 是 map<uint32,uint32>（ScalarMapContainer），用下标赋值。
        for k, v in pairs:
            m.reward[k] = v

    _action(ctx, d, "hero_vow", hero=hero, first=first)
    _put(ctx, d)
    return _ack(ctx, 31221, fill=fill) + out


def _vow_sign(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    hero = int(getattr(req, "heroId", 0) or 0)
    try:
        signs = [int(x) for x in (getattr(req, "sign", []) or [])]
    except Exception:
        signs = []
    d = _state(ctx)
    m = dict(d.get("vow_signs") or {})
    m[str(hero)] = signs
    d["vow_signs"] = m
    _action(ctx, d, "hero_vow_sign", hero=hero, signs=signs[:20])
    _put(ctx, d)
    return _ack(ctx, 31223)


def _vow_name(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    hero = int(getattr(req, "heroId", 0) or 0)
    name = str(getattr(req, "name", "") or "")
    d = _state(ctx)
    m = dict(d.get("vow_names") or {})
    m[str(hero)] = name
    d["vow_names"] = m
    # 改名冷却真值：客户端 HeroVow.nextModifyNameTm（field 4, int64）据此判断
    # 能否再次改名，但 31225 只回 {ret, heroId}，时间只能靠 10005 回灌注入。
    # 与 vow_names 同写 archive_state.json、按 hero id 字符串隔离；落盘经
    # _put(ctx) -> ctx.store（账号级 write_base 注入），不碰 default 账号路径。
    times = dict(d.get("vow_name_times") or {})
    times[str(hero)] = int(time.time())
    d["vow_name_times"] = times
    _action(ctx, d, "hero_vow_name", hero=hero, name=name[:60])
    _put(ctx, d)
    return _ack(ctx, 31225, fill=lambda m: setattr(m, "heroId", hero))


def _polariod_lottery(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    d = _state(ctx)
    pol = dict(d.get("polariod") or {})
    unlocked = dict(pol.get("unlocked") or {})
    pid = int((RULES.get("polariod") or {}).get("photo_id_start", 2501)) \
        + len(unlocked)
    unlocked[str(pid)] = True
    pol["unlocked"] = unlocked
    d["polariod"] = pol
    _action(ctx, d, "polariod_lottery",
            actId=int(getattr(req, "actId", 0) or 0), photoId=pid)
    _put(ctx, d)
    return _ack(ctx, 35410, fill=lambda m: setattr(m, "photoId", pid))


def _polariod_select(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    pid = int(getattr(req, "selectId", 0) or 0)
    d = _state(ctx)
    pol = dict(d.get("polariod") or {})
    unlocked = dict(pol.get("unlocked") or {})
    if pid:
        unlocked[str(pid)] = True
    pol["unlocked"] = unlocked
    d["polariod"] = pol
    _action(ctx, d, "polariod_select",
            actId=int(getattr(req, "actId", 0) or 0), photoId=pid)
    _put(ctx, d)
    return _ack(ctx, 35412)


def _polariod_history(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    d = _state(ctx)
    pol = dict(d.get("polariod") or {})
    unlocked = dict(pol.get("unlocked") or {})
    bought = [int(x) for x in (pol.get("bought_skins") or [])]
    pcfg = RULES.get("polariod") or {}
    rows = [[int(k), 1] for k, _ in (pcfg.get("seed_history") or [[1, 1]])]
    for k in unlocked:
        try:
            rows.append([int(k), 1])
        except (TypeError, ValueError):
            pass
    rows = rows[:200]

    def fill(m):
        m.data.SetInParent()          # 关键：HasField("data") 必须为真
        # data.data 是 map<uint32,bool>；bought 才是 repeated scalar。
        for k, v in rows:
            m.data.data[int(k)] = bool(v)
        for b in bought[:200]:
            m.data.bought.append(int(b))
        m.data.skinSupply = bool(pcfg.get("default_skin_supply", True))

    _action(ctx, d, "polariod_history",
            actId=int(getattr(req, "actId", 0) or 0), rows=len(rows))
    _put(ctx, d)
    return _ack(ctx, 35420, fill=fill)


def _polariod_buy_skin(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    pid = int(getattr(req, "photoId", 0) or 0)
    d = _state(ctx)
    pol = dict(d.get("polariod") or {})
    bought = list(pol.get("bought_skins") or [])
    if pid and pid not in bought:
        bought.append(pid)
    pol["bought_skins"] = bought[-200:]
    d["polariod"] = pol
    _action(ctx, d, "polariod_buy_skin", photoId=pid)
    _put(ctx, d)
    return _ack(ctx, 35422)


# ------------------------------------------------------------ 玩家资料 / 卡牌墙
def _factor_card_save(ctx, cs_cmd, payload):
    req = decode_req(cs_cmd, payload, require_fields=True)
    d = _state(ctx)
    cards = dict(d.get("factor_cards") or {})
    cards["last_saved_at"] = _now()
    if req is not None:
        try:
            from google.protobuf import json_format
            cards["last_request"] = json.dumps(
                json_format.MessageToDict(req,
                                          preserving_proto_field_name=True),
                ensure_ascii=False)[:300]
        except Exception:
            cards["last_request"] = ""
    d["factor_cards"] = cards
    _action(ctx, d, "factor_card_save")
    _put(ctx, d)
    return _ack(ctx, 29309)


HANDLERS = {
    "hero_record": _hero_record,
    "hero_vow": _vow,
    "hero_vow_sign": _vow_sign,
    "hero_vow_name": _vow_name,
    "polariod_lottery": _polariod_lottery,
    "polariod_select": _polariod_select,
    "polariod_history": _polariod_history,
    "polariod_buy_skin": _polariod_buy_skin,
    "factor_card_save": _factor_card_save,
}


# 已被 `write_handlers.WriteHandlers.TABLE` 抢先接管的 CS。
# 分发顺序是 TABLE → REGISTRY（见 WriteHandlers.handle），所以这里再登记也
# 永远拿不到请求，只会让 `report()` 的"已登记"虚高一条。
# 31220 誓约由 TABLE 的 `_hero_vow` 落盘 write/hero_vows.json（专项检查依赖），
# 档案室的通用 `_vow` 实现不再登记，但 COMMANDS 里保留该协议以便报表说明。
SHADOWED_BY_TABLE = {31220}

# 语义已纠正、移交给更合适的域（避免同一字段两个写者）：
#   33312 签名 / 10108 客户端记录 -> feature_user_profile（10005 登录包回灌同源）
OWNED_ELSEWHERE = {33312, 10108}


def register_all(verbose=True):
    """登记档案室 11 类写协议；跳过 REGISTRY 已有的专用实现与被 TABLE 遮蔽的。"""
    n = 0
    for cs, meta in COMMANDS.items():
        fn = HANDLERS.get(meta.get("key"))
        if fn is None or cs in SHADOWED_BY_TABLE or cs in OWNED_ELSEWHERE \
                or REGISTRY.get(cs) is not None:
            continue
        REGISTRY.register(Feature(
            "archive_%s" % meta["key"], [cs], STATE_FILE, "P1", fn,
            shape_from="archive_rules.json:%s" % cs))
        n += 1
    if verbose:
        print("[*] 档案室写协议已登记 %d 条 CS（共 %d 条，%d 条由 TABLE 接管，"
              "%d 条已移交 user_profile）" %
              (n, len(COMMANDS), len(SHADOWED_BY_TABLE), len(OWNED_ELSEWHERE)))
    return n


def report():
    reg = sum(1 for cs in COMMANDS if REGISTRY.get(cs) is not None)
    shadow = sorted(cs for cs in COMMANDS if cs in SHADOWED_BY_TABLE)
    moved = sorted(cs for cs in COMMANDS if cs in OWNED_ELSEWHERE)
    return {"commands": len(COMMANDS),
            "registered": reg + len(shadow) + len(moved),
            "registered_by_registry": reg,
            "shadowed_by_table": shadow,
            "moved_to_user_profile": moved,
            "heroes": RULES.get("hero_count", 0),
            "awards": RULES.get("award_count", 0),
            "state_file": STATE_FILE + ".json"}


if __name__ == "__main__":
    print(json.dumps({"rules": RULES_PATH, "report": report()},
                     ensure_ascii=False, indent=1))
