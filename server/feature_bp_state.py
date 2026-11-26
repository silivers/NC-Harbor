#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""战令进度真相源（lv / exp / unlockSenior / taken）—— 全链路 ACID 落盘。

## 为什么需要这一层

33602 领奖原本只查「配置里有没有该 lv」就发奖、33605 购买只回空包、
33607 买经验根本没有 handler —— 三者都缺一个**账号级进度真相源**：
领奖要拦截「等级不够」，购买要记住「已解锁高级版」，买经验要累加 exp 并升级。
本模块把进度集中到 `write/battlepass_state.json`，一次写入、处处读取。

## 真值来源（不编造）

* **基线进度**：`sections.json['33601'].frames[0].data.infos` 里官服真采的
  3 个战令（id=64/2/102）带 lv/exp/taken/weeklyExp —— 只把它们作为初始值，
  其余 75 个由 `nc_time_patch._fill_battlepass` 补 lv=1 空实例（既有逻辑）。
* **每级经验**：客户端 `ConfigData.battlepass[id][lv].exp == 100`（真机探针
  `bp_cfg_probe.lua` 实测 bp24/64/40 全 100）；配置快照里 exp 被 proto3 默认值
  省略，故用常量 `EXP_PER_LEVEL=100`，并允许 `config.battlepass.exp_per_level` 覆盖。
* **买经验价格**：`battlepass_type[id].price_id=1002`、`price_num=80`/级（真值）。
* **购买解锁 payId**：`battlepass_type[id].senior_price`（38 个战令有值，
  如 bp64=100718 / bp2=100202 / bp102=100574）；bp24 是常驻免费战令
  （senior_price=0），没有高级版可买。
* **任务经验**：战令任务（官服 33601 `dailyQuests`，如 7819-7828）奖励道具
  15×180；战令经验换算规则在运营侧、抓包不可见。取「活跃道具 1:1 记 exp」
  作为**推断真值**（10 任务×180=1800，接近 weekly_exp=2250，量级自洽），
  并允许 `config.battlepass.task_exp_per_active` 覆盖。禁用时设 0。

## 落盘格式

    {
      "24": {"lv": 3, "exp": 50, "unlockSenior": false, "unlockUltimate": false,
             "taken": {"1": {"base": true}}, "weeklyExp": 360,
             "dailyQuests": [7819, ...]},
      ...
    }

`cfg=None` 时全部方法降级为纯内存/只读，绝不崩溃（与 feature_bp_milestone 同风格）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402

STATE_FILE = "battlepass_state"

EXP_PER_LEVEL = 100          # 真机探针实测：ConfigData.battlepass[id][lv].exp
MAX_LEVEL_FALLBACK = 50      # bp24/64/40 的 max_level
WEEKLY_EXP_FALLBACK = 2250   # battlepass_type.weekly_exp 真值

# 错误码（proto_csmsg_ErrorCode）
ERR_NO_ENOUGH_ITEM = -10203  # BACKPACK_NO_ENOUGH_ITEM
ERR_INVALID_PARAM = -1


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _bp_cfg(bid):
    try:
        return (CFG.get("battlepass_type") or {}).get(str(_int(bid))) or {}
    except Exception:
        return {}


def max_level(bid):
    """战令最大等级：配置 battlepass[id] 行数（真值），缺省 50。"""
    try:
        rows = (CFG.get("battlepass") or {}).get(str(_int(bid))) or []
    except Exception:
        rows = []
    if isinstance(rows, dict):
        rows = list(rows.values())
    n = len([r for r in rows if isinstance(r, dict)])
    return n if n > 0 else MAX_LEVEL_FALLBACK


def price_of(bid):
    """(price_id, price_num)：买 1 级消耗的道具与数量。"""
    c = _bp_cfg(bid)
    return _int(c.get("price_id")), _int(c.get("price_num"))


def senior_pay_id(bid):
    """高级版 payId；0 表示该战令没有高级版（如常驻战令 24）。"""
    return _int(_bp_cfg(bid).get("senior_price"))


def exp_per_level():
    return _int(_cfg_k("exp_per_level"), EXP_PER_LEVEL)


def task_exp_per_active():
    """每个活跃道具折算的战令经验（推断真值，可配置关闭）。"""
    return _int(_cfg_k("task_exp_per_active"), 1)


def _cfg():
    try:
        f = os.path.join(HERE, "config.json")
        import json
        with open(f, "r", encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("battlepass") or {}
    except Exception:
        return {}


def _cfg_k(key):
    try:
        return _cfg().get(key)
    except Exception:
        return None


def blank(pass_id, daily_quests=None):
    """一个零进度战令实例（与 nc_time_patch._fill_battlepass 形状一致）。"""
    return {
        "lv": 1,
        "exp": 0,
        "unlockSenior": False,
        "unlockUltimate": False,
        "taken": {},
        "weeklyExp": 0,
        "dailyQuests": list(daily_quests or []),
    }


def normalize(entry):
    """把落盘/基线 entry 规整成统一形状（字段缺省补零，taken 键转 str）。"""
    d = dict(entry or {})
    d["lv"] = max(1, _int(d.get("lv"), 1))
    d["exp"] = max(0, _int(d.get("exp")))
    d["unlockSenior"] = bool(d.get("unlockSenior", False))
    d["unlockUltimate"] = bool(d.get("unlockUltimate", False))
    taken = d.get("taken") or {}
    d["taken"] = {str(k): dict(v) for k, v in taken.items() if isinstance(v, dict)}
    d["weeklyExp"] = max(0, _int(d.get("weeklyExp")))
    dq = d.get("dailyQuests") or []
    d["dailyQuests"] = [_int(x) for x in dq if _int(x) > 0]
    return d


class BPState:
    """账号级战令进度；store 为 FeatureStore（可为 None）。"""

    def __init__(self, store=None, base_infos=None):
        self.store = store
        raw = store.load(STATE_FILE) if store is not None else {}
        if not isinstance(raw, dict):
            raw = {}
        self.data = {str(k): normalize(v) for k, v in raw.items()
                     if isinstance(v, dict)}
        # 基线只做「初始种子」：内存里没有的 pass 才种入，绝不覆盖已落盘进度
        for k, v in (base_infos or {}).items():
            sk = str(k)
            if sk not in self.data and isinstance(v, dict):
                self.data[sk] = normalize(v)

    def get(self, pass_id):
        return self.data.get(str(pass_id))

    def ensure(self, pass_id, daily_quests=None):
        k = str(pass_id)
        if k not in self.data:
            self.data[k] = blank(pass_id, daily_quests)
        return self.data[k]

    def save(self):
        if self.store is None:
            return False
        return self.store.save(STATE_FILE, self.data)

    def add_exp(self, pass_id, amount):
        """加经验并按每级 100 升级；返回 (new_lv, new_exp, levels_gained)。

        ★ 先算后写：升级结果完全算出后才改内存并落盘，避免中途异常留下半截进度
        （PITFALLS BE：算错/空池时不能先扣后判）。
        """
        amount = _int(amount)
        if amount <= 0:
            return None
        e = self.ensure(pass_id)
        lv, exp = e["lv"], e["exp"]
        cap = max_level(pass_id)
        per = exp_per_level()
        gained = 0
        rest = amount
        # 用 while 而非整除：中途到满级后停止，满级不再吃经验
        while rest > 0 and lv < cap:
            need = max(0, per - exp)
            if rest < need:
                exp += rest
                rest = 0
            else:
                rest -= need
                exp = 0
                lv += 1
                gained += 1
        e["lv"], e["exp"] = lv, exp
        self.save()
        return (lv, exp, gained)

    def buy_levels(self, pass_id, num):
        """买经验：扣费由调用方做（先算后扣）；这里只加 num×每级经验。"""
        return self.add_exp(pass_id, _int(num) * exp_per_level())

    def unlock(self, pass_id, ultimate=False):
        e = self.ensure(pass_id)
        if ultimate:
            e["unlockUltimate"] = True
        else:
            e["unlockSenior"] = True
        self.save()
        return e

    def is_unlocked(self, pass_id):
        e = self.get(pass_id)
        return bool(e and e.get("unlockSenior"))

    def can_take(self, pass_id, level, senior=False):
        """领奖门禁：等级必须达到 lv，高级奖励必须已解锁高级版。"""
        e = self.get(pass_id)
        if e is None:
            return False
        if level > e["lv"]:
            return False
        if senior and not e["unlockSenior"]:
            return False
        return True

    def mark_taken(self, pass_id, level, base=False, senior=False):
        e = self.ensure(pass_id)
        cell = e["taken"].setdefault(str(level), {})
        if base:
            cell["base"] = True
        if senior:
            cell["senior"] = True
        self.save()
        return cell

    def to_proto_infos(self):
        """导出成 SC_BATTLEPASS_Detail.infos 的 map 形状（key→dict）。"""
        return {k: {"id": _int(k),
                    "lv": v["lv"], "exp": v["exp"],
                    "unlockSenior": v["unlockSenior"],
                    "unlockUltimate": v["unlockUltimate"],
                    "taken": v["taken"], "weeklyExp": v["weeklyExp"],
                    "dailyQuests": v["dailyQuests"]}
                for k, v in self.data.items()}


def _selftest():
    ok = bad = 0

    def chk(name, cond, detail=""):
        nonlocal ok, bad
        if cond:
            ok += 1
            print("  [OK] %s %s" % (name, detail))
        else:
            bad += 1
            print("  [FAIL] %s %s" % (name, detail))

    print("[1] 纯逻辑（无 store）")
    chk("max_level(24)=50", max_level("24") == 50, str(max_level("24")))
    chk("price_of(24)=(1002,80)", price_of("24") == (1002, 80), str(price_of("24")))
    chk("senior_pay_id(24)=0（免费战令）", senior_pay_id("24") == 0)
    chk("senior_pay_id(64)=100718", senior_pay_id("64") == 100718)

    print("[2] 升级换算")
    s = BPState(None)
    r = s.add_exp(24, 100)
    chk("100exp 升 1 级", r == (2, 0, 1), str(r))
    r = s.add_exp(24, 250)
    chk("250exp 升 2 级余 50", r == (4, 50, 2), str(r))
    r = s.buy_levels(24, 3)
    chk("买3级 = 300exp 升3级", r == (7, 50, 3), str(r))

    print("[3] 门禁与解锁")
    chk("lv7 可领 lv5", s.can_take(24, 5))
    chk("lv7 不可领 lv8", not s.can_take(24, 8))
    chk("未解锁不可领高级", not s.can_take(24, 1, senior=True))
    s.unlock(24)
    chk("解锁后可领高级", s.can_take(24, 1, senior=True))

    print("[4] 落盘 + 回读（冷启动保持）")
    import tempfile
    from feature_restore import FeatureStore
    with tempfile.TemporaryDirectory() as td:
        st = FeatureStore(td)
        a = BPState(st)
        a.add_exp(64, 200)
        a.unlock(64)
        a.mark_taken(64, 1, base=True)
        b = BPState(st)
        e = b.get(64)
        chk("回读 lv 保持", e and e["lv"] == 3, str(e and e["lv"]))
        chk("回读 unlockSenior 保持", e and e["unlockSenior"])
        chk("回读 taken 保持", e and e["taken"].get("1", {}).get("base"))
        # 基线种子不覆盖落盘
        c = BPState(st, base_infos={"64": {"lv": 1, "exp": 0}})
        chk("基线不覆盖已落盘进度", c.get(64)["lv"] == 3,
            str(c.get(64)["lv"]))

    print("-" * 52)
    print("%s  %d 通过 / %d 失败" % ("PASS" if bad == 0 else "FAIL", ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(_selftest())
