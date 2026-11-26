#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""活动玩法「通用应答 + 账号级动作落盘」框架。

## 它解决什么

`功能说明` 附录 J：活动玩法 80+ 条 CS 全部只回 proto 空消息，不落盘、
不登记、不可审计。`analysis/proto/cmdmap.csv` 已经把每条 CS 与配对 SC 列全
（生成器 `gen_activity_config.py` 固化为 `activity_cs_map.json`，153 条）。

本模块给每条活动 CS 一个**统一的三段式**：

    解析请求（尽力）→ 账号级落盘动作 → 构造 ret=0 的 SC 应答

于是所有活动玩法至少「点了有反应、动作可追溯、重登不丢记录」，后续要逐个
还原玩法时，只需把该 CS 从映射里移出并注册专用 Feature，不影响其它条目。

## 诚实边界（重要）

- **不还原官方玩法数值**：任务链、概率、商店库存、奖励表、剧情结算都未还原。
  通用应答只是合法 ack，不声称玩法可用（边界说明）。
- 默认**不发奖励**。`config.json` 的 `unlock.open.activity.generic_reward.enabled`
  默认 false；打开后也只对名字含 Pick/Reward/Award/Claim 的 CS 发一份
  **离线占位奖励**（默认 1002:20），日志会标注 `placeholder`。想要官方数值
  必须为该 CS 写专用 Feature。
- 已实现的签到 / 好友 / 抽卡 / 剧情支线 / 档案室等专用 handler 优先级更高：
  `register_all()` 会跳过 `REGISTRY` 里已登记的 CS。

## 账号隔离红线

落盘只用 `ctx.store`（由 `WriteHandlers._feature_ctx()` 按账号 `write_base`
注入），**不**读 config 里的 active_account、不 import 任何模块级账号目录常量。
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY,  # noqa: E402
                            decode_req)

MAP_PATH = os.path.join(HERE, "activity_cs_map.json")
CONFIG_PATH = os.path.join(HERE, "config.json")
ACTION_FILE = "activity_actions"
MAX_ACTIONS = 300

# 只有这些语义才配发「领取类」占位奖励，避免进图/刷新类请求也刷资源。
PICK_WORDS = ("PICK", "REWARD", "AWARD", "CLAIM", "SETTLE")

_MAP_CACHE = None
_REWARD_CFG = None


def load_map():
    """只读加载 activity_cs_map.json；缺文件/损坏返回空列表（绝不抛错）。"""
    global _MAP_CACHE
    if _MAP_CACHE is not None:
        return _MAP_CACHE
    try:
        with open(MAP_PATH, "r", encoding="utf-8") as f:
            pairs = json.load(f).get("pairs") or []
        _MAP_CACHE = [p for p in pairs
                      if isinstance(p, dict) and p.get("cs") and p.get("sc")]
    except Exception as e:
        print("[!] activity_cs_map.json 读取失败，通用活动应答停用: %s" % e)
        _MAP_CACHE = []
    return _MAP_CACHE


def _reward_cfg():
    """静态配置（模块级读一次）：通用占位奖励开关。"""
    global _REWARD_CFG
    if _REWARD_CFG is not None:
        return _REWARD_CFG
    cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = (((json.load(f).get("unlock") or {}).get("open") or {})
                   .get("activity") or {}).get("generic_reward") or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    _REWARD_CFG = cfg
    return _REWARD_CFG


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _generic(ctx, cs_cmd, payload):
    """通用活动 Feature handler：`(ctx, cs_cmd, payload) -> out | None`。"""
    pair = PAIRS.get(int(cs_cmd))
    if pair is None:
        return None
    sc = int(pair["sc"])
    try:
        # 1) 账号级动作落盘（限长环形，避免长跑把存档撑爆）
        d = ctx.store.load(ACTION_FILE)
        actions = list(d.get("actions") or [])
        req = decode_req(cs_cmd, payload, require_fields=True)
        brief = ""
        if req is not None:
            try:
                from google.protobuf import json_format
                brief = json.dumps(
                    json_format.MessageToDict(
                        req, preserving_proto_field_name=True),
                    ensure_ascii=False)[:180]
            except Exception:
                brief = ""
        actions.append({"cs": int(cs_cmd), "sc": sc,
                        "name": pair.get("name", ""),
                        "ts": _now_iso(), "req": brief})
        d["actions"] = actions[-MAX_ACTIONS:]
        d["updated_at"] = _now_iso()
        ctx.store.save(ACTION_FILE, d)

        # 2) 合法 SC 应答（ret=0，不带 syncUpdateDiff flag）
        # ★ 必须显式置 ret：proto3 的 ret=0 是默认值、不序列化，裸 `Response.build(sc)`
        #   会得到 **0 字节** —— 客户端 `objList.Count ~= 1` 判定收不到应答，
        #   于是等满 12s 超时（真机表现「点了转圈然后没反应」）。
        #   这是 97 条通用 ack 的共同坑，统一在这里兜住。
        def _fill(m):
            m.SetInParent()
            if "ret" in m.DESCRIPTOR.fields_by_name:
                m.ret = 0
        ack, _ = Response.build(sc, fill=_fill)
        if ack is None:
            return None
        out = [ctx.emit(sc, ack, "activity")]

        # 2b) 显式声明边界：这条是「未实现·仅记录点击」，不是真玩法。
        #     写进账本后，`nc.py ledger tail --kind generic_ack` 能直接列出
        #     「玩家点了但功能没实现」的协议，不再需要靠猜。
        try:
            import ledger as _led
            _lp = getattr(getattr(ctx, "live", None), "ledger_path", None)
            if _lp:
                _led.write(_lp, "generic_ack", cs=int(cs_cmd), sc=sc,
                           name=pair.get("name", ""), rewarded=False)
        except Exception:
            pass

        # 3) 可选占位奖励（默认关闭；开启时也是离线约定，非官方数值）
        rcfg = _reward_cfg()
        name = (pair.get("name") or "").upper()
        if (rcfg.get("enabled") and any(w in name for w in PICK_WORDS)
                and ctx.backpack is not None):
            items = rcfg.get("items") or {"1002": 20}
            pairs = [(int(k), int(v)) for k, v in items.items()]
            key = "activity:%s:%s" % (cs_cmd, _now_iso()[:10])
            _, diff = ctx.backpack.grant(pairs, dedupe_key=key,
                                         dedupe_bucket="activity_granted")
            if diff is not None:
                out.append(ctx.emit(30012, diff, "activity_reward"))
                ctx.log("活动通用占位奖励 cs=%s items=%s (placeholder)" %
                        (cs_cmd, items))
        return out
    except Exception as e:
        # 框架红线：任何失败交回默认链路，绝不比原来的空包更差
        print("[!] 活动通用 handler 异常 cs=%s: %s" % (cs_cmd, e))
        return None


PAIRS = {}


def register_all(verbose=True):
    """把映射里的每条 CS 登记进 REGISTRY；返回实际登记条数。

    已在 REGISTRY 里的 CS（签到/好友/剧情/档案室等专用实现）一律跳过，
    保证通用兜底不会覆盖专用 handler。
    """
    global PAIRS
    pairs = load_map()
    # PAIRS 是「CS → SC」的事实表，与 REGISTRY 里是否已有 Feature 无关。
    # 必须无条件重建：早期版本只在「该 CS 未登记」时才写入 PAIRS，
    # 一旦运行时由 feature_handlers 统一登记过、随后重复调用或外部清空，
    # _generic() 就会拿到空映射而整体失灵（活动玩法全部无应答）。
    PAIRS = {int(p["cs"]): p for p in pairs}
    n = 0
    for cs, p in PAIRS.items():
        if REGISTRY.get(cs) is not None:
            continue        # 专用实现优先；也保证本函数可重入
        REGISTRY.register(Feature(
            "activity_generic_%s" % cs, [cs], ACTION_FILE, "P2",
            _generic, shape_from="activity_cs_map.json:%s" % cs))
        n += 1
    if verbose:
        print("[*] 活动玩法通用应答已登记 %d 条 CS（已有专用/已登记跳过 %d 条）" %
              (n, len(PAIRS) - n))
    return n


def report():
    """运行时视图：映射条数 / 实际挂在 REGISTRY 上的通用 Feature 条数。"""
    mapped = load_map()
    generic = 0
    for p in mapped:
        f = REGISTRY.get(int(p["cs"]))
        if f is not None and str(f.name).startswith("activity_generic_"):
            generic += 1
    return {
        "mapped": len(mapped),
        "pairs": len(PAIRS),
        "generic_registered": generic,
        "reserved_or_missing": len(mapped) - generic,
        "generic_reward": bool(_reward_cfg().get("enabled")),
    }


if __name__ == "__main__":
    print(json.dumps({"map": load_map()[:3],
                      "count": len(load_map()),
                      "reward_cfg": _reward_cfg()},
                     ensure_ascii=False, indent=1))
