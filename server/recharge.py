#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线支付系统 4.0 —— 服务端支付绕过 + 审计流水（余额在 live 背包）。

4.0（2026-11-11 夜）：购买内容改为**按商品实际配置发放**，由
`pay_catalog.py` 从 623 张配置表快照查 payId → 真实奖励清单；本模块
`grant()` 同时接受 `{"items": {...}}`（商品目录）与 `{"currency": {...}}`
（recharge_rewards.json 覆盖/兜底），两者都是「本次发放量」。

设计定位（替代规则，非原玩法；见 边界说明）：
  - RMB 购买在客户端经 pay_bypass.lua 劫持 Game.Pay.PayController.ReqPay，
    改发 CS_RECHARGE_FakeRecharge(20003)，由本模块在服务端落地并回
    SC_RECHARGE_ConfirmRewards(10103)。不经过真支付宝/微信 SDK。
  - 每个 goodId 的奖励来自 recharge_rewards.json（`currency` 是**每次发放的
    实际数量**，不是绝对目标值）。
  - 购买时按增量写入 `live_state` 背包（`write/resource.json`，余额唯一真相源），
    `recharge.json` 只记「买过什么 / 累计发过多少」的审计流水。
  - ⚠️ **登录不回填**：花掉的货币就是花掉了，重登/重启服务端都不补；
    只有再买一次礼包才按配置数量再加一次（用户 2026-11-11 定稿语义）。

货币语义：客户端把货币当**背包物品**处理（PlayerDataCenter:GetItemCount(currencyId)）。
⚠️ 2026-11-11 真机校正：货币走 `resource.backpack.updates[id].count`，
写 `resource.currency.data` 客户端**根本不消费**（服务端落盘、界面纹丝不动）。
登录包 10005 的 resource 里也只有 backpack、没有 currency。
且 10103 走的是 PayController.__OnRecPayRewardFunc，只认 rb 奖励简报、
不消费 syncUpdateDiff → 必须由 nc_handlers 在 10103 之后再补推一帧
SC_RESOURCE_SyncUpdateDiff(30012) 走通用管道，界面才会即时变数字。

本模块只做「账本 + 奖励表」的纯数据逻辑，不依赖 protobuf（帧由 nc_handlers 构造）。
"""
import json
import os

import state_journal  # P1：充值审计流水也进统一状态总线

HERE = os.path.dirname(os.path.abspath(__file__))
REWARDS_PATH = os.path.join(HERE, "recharge_rewards.json")

# 单次发放量的 sanity 上限（防配置表手误写出天文数字）。
# ⚠️ 只限「一次发多少」，**不**限玩家余额 —— 买几次就加几次。
CAP = 9_999_999

# 兜底奖励：recharge_rewards.json 缺失时用。数值与配置文件保持一致，
# 客户端把货币当背包物品处理，id 空间是 1001/1002/1003/1007/1008 而非 1..26。
DEFAULT_REWARD = {
    "currency": {
        "1001": 88888,      # 石英
        "1002": 9999999,    # 金币
        "1003": 9999999,    # 数值资源
        "1007": 999,        # 密钥
        "1008": 9999,       # 通用材料
    }
}


def load_rewards(path=REWARDS_PATH):
    """加载 goodId -> 奖励表；缺文件或损坏回退到仅含 __default__ 的表。"""
    try:
        d = json.load(open(path, encoding="utf-8"))
        if isinstance(d, dict) and d:
            d.setdefault("__default__", DEFAULT_REWARD)
            return d
    except Exception:
        pass
    return {"__default__": DEFAULT_REWARD}


class RechargeLedger:
    """账号级充值**审计**账本（不是余额账本）。

    recharge.json = {"currency": {itemId: 累计发放量},
                     "bought": [goodId],
                     "grants": [{goodId, at, rewards}]}
    玩家余额在 live_state 的 write/resource.json 背包里，本类不持有、也不回注。
    """

    def __init__(self, write_dir):
        # write_dir 来自 Dispatcher(write_base=ac.write_dir)，缺省落到 default 账号。
        self.dir = write_dir or os.path.join(
            HERE, "state", "saves", "default", "write")
        self.path = os.path.join(self.dir, "recharge.json")
        self._cache = None

    # ------------------------------------------------------------ 读写
    def _load(self):
        if self._cache is not None:
            return self._cache
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = {"currency": {}, "bought": []}
        d.setdefault("currency", {})
        d.setdefault("bought", [])
        d.setdefault("grants", [])
        self._cache = d
        return d

    def save(self):
        """P1：审计流水也进统一状态总线（只记过程，绝不用于登录回填余额）。"""
        return state_journal.write_json(self.path, self._load(), "recharge",
                                        reason_hint="recharge_ledger")

    # ------------------------------------------------------------ 查询
    def currency(self):
        """账本「累计发放量」{int(itemId): int(total)}。⚠️ **不是玩家余额**。

        玩家当前余额的唯一真相源是 `live_state` 的 `write/resource.json` 背包；
        本表只用于审计（买了多少、发过多少），登录时**绝不**据此回填背包。
        """
        return {int(k): int(v) for k, v in self._load()["currency"].items()}

    def bought(self):
        return list(self._load()["bought"])

    # ------------------------------------------------------------ 记账
    def grant(self, good_id, reward):
        """登记一次购买，**返回本次实际发放的增量** {int(itemId): int(amount)}。

        2026-11-11 语义修正（用户要求「花掉就花掉、只有再买礼包才补、
        补实际的数量而不是补满」）：
          - 旧版返回「账本绝对货币表」，调用方拿它 set-max → 每买一次都把
            余额顶到固定值，连重登都会被 `_login()` 再顶一次 → 花掉的货币
            凭空回来，消耗不跨登录持久；
          - 新版只返回**这个礼包配置里的实际数量**，由
            `nc_handlers._fake_recharge` 调 `live.add_items()` 做增量。
          - 账本 `currency` 改记「累计发放量」，`grants` 记每次发放流水；
            `bought` 保持去重（记录买过哪些 goodId）。三者都只是审计信息，
            **不再参与余额计算**。

        2026-11-11 支付 4.0：`reward` 可以是
          - `{"items": {...}}`  —— 商品目录查出的**真实奖励清单**（含皮肤/家具）
          - `{"currency": {...}}` —— 旧 `recharge_rewards.json` 覆盖/兜底
        两者语义相同，都是「本次发放量」，只影响审计流水的 `kind` 备注。
        """
        d = self._load()
        cur = d["currency"]
        grants = d.setdefault("grants", [])
        granted = {}
        source_items = reward.get("items")
        if source_items is None:
            source_items = reward.get("currency") or {}
        for k, v in (source_items or {}).items():
            try:
                kk, vv = int(k), int(v)
            except Exception:
                continue
            if kk <= 0 or vv <= 0:
                continue
            # 单次发放量的 sanity 上限，防配置表手误写出天文数字；
            # **不**对累计余额封顶（买几次就加几次，余额由 live 背包自己管）。
            amount = min(CAP, vv)
            granted[kk] = amount
            cur[str(kk)] = int(cur.get(str(kk), 0)) + amount
        gid = str(good_id)
        entry = {"goodId": gid, "at": int(__import__("time").time()),
                 "rewards": {str(k): v for k, v in granted.items()}}
        if reward.get("kind"):
            entry["kind"] = reward["kind"]
        if reward.get("gift_id"):
            entry["giftId"] = int(reward["gift_id"])
        grants.append(entry)
        # 流水只留最近 200 条，避免无限增长（离线单机够用）
        if len(grants) > 200:
            del grants[:-200]
        if gid not in d["bought"]:
            d["bought"].append(gid)
        self.save()
        return granted


if __name__ == "__main__":
    # 自检：同一礼包买两次，发放量恒定（增量语义），累计发放量翻倍。
    import tempfile
    td = tempfile.mkdtemp()
    led = RechargeLedger(td)
    rw = load_rewards()["__default__"]
    r = led.grant(1001, rw)
    print("[grant 1001] types:", len(r), "sample:", dict(list(r.items())[:3]))
    r2 = led.grant(1001, rw)
    assert r2 == r, "同一礼包每次发放的实际数量应一致"
    total = led.currency()
    assert all(total[k] == 2 * v for k, v in r.items()), "累计发放量应为两倍"
    assert len(led._load()["grants"]) == 2, "应有两条发放流水"
    print("[grant 1001 again] 增量累加 OK（累计=%s）" % dict(list(total.items())[:3]))
    print("[RESULT] PASS ✅")
