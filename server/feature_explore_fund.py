#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""权益型探索基金（云端探索 / 意识升维）账号级真值域与写协议。

## 为什么需要这个模块（2026-11-24 用户真机反馈）

截图实证三个现象，根因都在服务端、与客户端支付框架无关：

1. 「云端探索基金」点「解锁 ¥68」→ 跳真支付 / 卡住：
   服务端**没有** `CS_ActivityExploreFund_Buy(33610)` /
   `CS_ActivityExploreFund_Take(33612)` handler，CS 发出去无人应答 →
   客户端 `WaitNetworkResponse` 挂起，既不回奖励也不刷新。
2. 「意识升维基金」支付后到账**货币**而不是本来的内容：
   客户端 ReqPay(senior_price) 被 NCPAY 劫持走 20003，服务端 `_fake_recharge`
   查 `pay_catalog`，但基金 payId（100557/100558）此前没有奖励定义 → 落
   `__default__` 固定货币。`pay_catalog` 现已索引 `KIND_FUND`（见该模块），
   买基金自动到账 `senior_item`（如 3001 高级检索指令）——这是通用框架修复，
   不逐界面硬编。
3. 领取普通档无反馈：同 1，33612 没有 handler。

## 真值口径（红线）

* 奖励内容 100% 来自 `activity_explore_reward`（fund_id → 各 order 的
  `base_item` / `senior_item`），不硬编码、不编造道具。
* 解锁位的**唯一写者**是支付链：NCPAY → 20003 → `_fake_recharge` 识别
  `KIND_FUND` 后调 `mark_unlocked(fundId)`。33610 Buy handler 只读状态回
  ret=0 让客户端继续走 ReqPay，**不写解锁位**（避免双写/凭空解锁）。
* 领取按 `(fundId, order)` 位掩码幂等：同一档只发一次，重发空包。
  客户端只在条件满足（ERewardState.Complete）时点「全部领取」，一次 Take
  请求带 (actId, fundId) 无 order，服务端发该基金所有「掩码未置位」的档
  并置位回灌——这与官服 `SC_Take{rewards, syncUpdateDiff}` 语义一致。
* 领取发**普通档 base_item**；高级档 senior_item 由购买时 10103 发放。
  两条路径不重叠，不会重复发。

## 回包形状（proto 运行时确认）

* `SC_ActivityExploreFund_Buy(33611)` = ret + syncUpdateDiff
  （fill 里塞 activityExploreFund 解锁位回显）。
* `SC_ActivityExploreFund_Take(33613)` = ret + syncUpdateDiff + rewards
  （rewards 是 map<int32,int32>；syncUpdateDiff 带 resource + activityExploreFund 掩码）。

DIFF_FLAG `ACTIVITYEXPLOREFUND=50` / DIFF_FIELD `activityExploreFund` 已在
feature_restore 登记，Response.build 会做「flag ↔ 子消息」成对校验。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import config_tables as CFG  # noqa: E402
from nc_registry import REG  # noqa: E402
from state_store import StateStore, StateResult, now  # noqa: E402
from feature_restore import Response, decode_req  # noqa: E402

DOMAIN = "explore_fund"
STATE_FILE = DOMAIN
CS_BUY = 33610
SC_BUY = 33611
CS_TAKE = 33612
SC_TAKE = 33613
SCHEMA = 1

__all__ = ["DOMAIN", "STATE_FILE", "ExploreFundStore", "FundResult",
           "reward_rows", "register_all", "mark_unlocked_for_pay",
           "CS_BUY", "SC_BUY", "CS_TAKE", "SC_TAKE"]


def _to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def reward_rows(fund_id):
    """该基金全部奖励档配置，按 order 升序；缺表返回空（不编造）。"""
    v = CFG.get("activity_explore_reward")
    rows = []
    if isinstance(v, dict):
        nodes = list(v.values())
    elif isinstance(v, list):
        nodes = v
    else:
        return []
    for node in nodes:
        for r in (node if isinstance(node, list) else [node]):
            if not isinstance(r, dict):
                continue
            if _to_int(r.get("fund_id")) != int(fund_id):
                continue
            rows.append(r)
    rows.sort(key=lambda r: _to_int(r.get("order")))
    return rows


def _items(row, key):
    """配置里的 item map → {int id: int num}；跳过非正/非法项。"""
    out = {}
    for k, val in (row.get(key) or {}).items():
        iid, num = _to_int(k), _to_int(val)
        if iid > 0 and num > 0:
            out[iid] = out.get(iid, 0) + num
    return out


class FundResult(StateResult):
    FIELDS = StateResult.FIELDS + ("fund_id", "order", "tier", "unlocked")

    def __init__(self, key, fund_id=0, order=0, tier="", unlocked=0, **kw):
        super().__init__(key, **kw)
        self.fund_id = int(fund_id)
        self.order = int(order)
        self.tier = str(tier)
        self.unlocked = int(unlocked)

    def to_dict(self):
        out = super().to_dict()
        out.update({"fund_id": self.fund_id, "order": self.order,
                    "tier": self.tier, "unlocked": self.unlocked})
        out.update(self.extra or {})
        return out


class ExploreFundStore(StateStore):
    """账号级基金状态：``write/explore_fund.json``。"""

    DOMAIN = DOMAIN

    @staticmethod
    def _blank():
        return {"version": SCHEMA, "funds": {}, "idem": {}}

    def _normalize(self, raw):
        out = self._blank()
        if not isinstance(raw, dict):
            return out
        out["version"] = raw.get("version", SCHEMA)
        for k, v in (raw.get("funds") or {}).items():
            if not isinstance(v, dict):
                continue
            out["funds"][str(_to_int(k, k))] = {
                "unlockedSenior": _to_int(v.get("unlockedSenior")),
                "rewardMask": _to_int(v.get("rewardMask")),
                "seniorRewardMask": _to_int(v.get("seniorRewardMask")),
            }
        idem = raw.get("idem")
        out["idem"] = {str(k): v for k, v in idem.items()} if isinstance(idem, dict) else {}
        return out

    def _restore_result(self, op, payload):
        p = dict(payload or {})
        p["replay"] = True
        p["changed"] = False
        return FundResult(**{k: v for k, v in p.items()
                             if k in FundResult.FIELDS or k in StateResult.FIELDS})

    def _ledger_fields(self, op, result):
        return {"fund_id": result.fund_id, "order": result.order,
                "tier": result.tier}

    @staticmethod
    def _fund(doc, fund_id):
        return doc["funds"].setdefault(str(int(fund_id)), {
            "unlockedSenior": 0, "rewardMask": 0, "seniorRewardMask": 0})

    # ------------------------------------------------------------ 读
    def state_of(self, fund_id):
        d = self._load()
        f = d["funds"].get(str(int(fund_id)))
        return dict(f) if isinstance(f, dict) else {
            "unlockedSenior": 0, "rewardMask": 0, "seniorRewardMask": 0}

    # ------------------------------------------------------------ 写
    def mark_unlocked(self, fund_id, *, reason, source, idem_key):
        """支付链独占：把某基金高级档标记为已解锁。"""
        self._require_idem(idem_key)
        fund_id = int(fund_id)

        def _mutate(doc):
            f = self._fund(doc, fund_id)
            changed = not f["unlockedSenior"]
            f["unlockedSenior"] = 1
            return FundResult("unlock:%s" % fund_id, fund_id=fund_id,
                              unlocked=1, changed=changed, at=now(),
                              reason=reason, source=source, idem_key=idem_key)

        return self._commit("unlock", idem_key, _mutate)

    def take(self, fund_id, *, reason, source, idem_key):
        """领取该基金所有未领档；返回本次实际发放 {itemId: num}。

        奖励只取配置；按 `(fundId, order, tier)` 幂等，同一档只发一次。
        `idem_key` 由调用方带请求指纹（fundId + 掩码快照），整体幂等。
        """
        self._require_idem(idem_key)
        fund_id = int(fund_id)
        rows = reward_rows(fund_id)

        def _mutate(doc):
            f = self._fund(doc, fund_id)
            reward = {}
            mask = f["rewardMask"]
            for row in rows:
                order = _to_int(row.get("order"))
                if order <= 0:
                    continue
                bit = 1 << order
                if mask & bit:
                    continue
                for iid, num in _items(row, "base_item").items():
                    reward[iid] = reward.get(iid, 0) + num
                mask |= bit
            changed = bool(reward)
            if changed:
                f["rewardMask"] = mask
            return FundResult("take:%s" % fund_id, fund_id=fund_id,
                              changed=changed, at=now(), reason=reason,
                              source=source, idem_key=idem_key,
                              value=sum(reward.values()), reward=reward)

        return self._commit("take", idem_key, _mutate)

    @staticmethod
    def _take_rewards(result):
        """本次发放量明细；重放/无变化时为空（不重复发放）。"""
        if getattr(result, "replay", False) or not getattr(result, "changed", False):
            return {}
        reward = getattr(result, "reward", None)
        return {int(k): int(v) for k, v in reward.items()
                } if isinstance(reward, dict) else {}


def fund_id_of_pay(pay_id):
    """payId → fund_id（来自 pay_catalog 商品描述）；非基金返回 0。"""
    import pay_catalog as _pc
    p = _pc.get_catalog().resolve(pay_id)
    if p and p.get("kind") == _pc.KIND_FUND:
        return _to_int(p.get("fund_id"))
    return 0


def mark_unlocked_for_pay(write_dir, pay_id, *, reason="explore_fund_unlock",
                          source="fake_recharge"):
    """支付链独占：买中基金 payId 后把对应 fund 的高级档标记解锁。

    由 `nc_recharge._fake_recharge` 在识别 `KIND_FUND` 后调用；幂等键用
    `payId`（同一商品重复购买不重复改状态），无 write_dir / 非基金静默跳过。
    返回 ExploreFundStore 结果对象或 None。
    """
    fund_id = fund_id_of_pay(pay_id)
    if fund_id <= 0 or not write_dir:
        return None
    try:
        store = ExploreFundStore(write_dir)
        return store.mark_unlocked(
            fund_id, reason=reason, source=source,
            idem_key="unlock:pay:%s" % int(pay_id))
    except Exception as e:
        print("[!] 探索基金解锁位落盘失败 fundId=%s: %s" % (fund_id, e))
        return None


def path(write_dir):
    return _os.path.join(write_dir, STATE_FILE + ".json")


# ---------------------------------------------------------------- 接线辅助
def _store_of(ctx):
    write_dir = None
    st = getattr(ctx, "store", None)
    if st is not None:
        write_dir = getattr(st, "dir", None) or getattr(st, "write_dir", None)
    if not write_dir:
        live = getattr(ctx, "live", None)
        write_dir = getattr(live, "dir", None) or getattr(live, "write_dir", None)
    return ExploreFundStore(write_dir) if write_dir else None


def _fund_state_diff(fund_id, state):
    """构造 activityExploreFund 掩码分片（SyncUpdateDiff 字段 50）。"""
    return {
        "data": [{
            "actId": 1,
            "funds": [{
                "id": int(fund_id),
                "rewardMask": int(state.get("rewardMask", 0)),
                "seniorRewardMask": int(state.get("seniorRewardMask", 0)),
                "unlockSenior": bool(state.get("unlockedSenior")),
            }],
        }],
    }


# ---------------------------------------------------------------- Handlers
def _buy(ctx, cs_cmd, payload):
    """33610 CS_ActivityExploreFund_Buy → 33611，只读回显，继续走 ReqPay。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    fund_id = _to_int(getattr(req, "fundId", 0))
    if fund_id <= 0:
        return None
    store = _store_of(ctx)
    state = store.state_of(fund_id) if store else {
        "unlockedSenior": 0, "rewardMask": 0, "seniorRewardMask": 0}
    fs = _fund_state_diff(fund_id, state)

    def fill(m):
        m.syncUpdateDiff.activityExploreFund.ParseFromString(
            _serialize_diff(fs))

    raw, _ = Response.build(SC_BUY, fill=fill,
                            flags=("ACTIVITYEXPLOREFUND",))
    if raw is None:
        return None
    ctx.log("[探索基金] Buy fundId=%s 回显（解锁位由支付链独占写入）" % fund_id)
    return [ctx.emit(SC_BUY, raw, "explore_fund")]


def _serialize_diff(fs):
    from google.protobuf import json_format
    cls = REG.msg_class("proto_csmsg.SC_ActivityExploreFund_SyncDiff")
    m = cls()
    json_format.ParseDict(fs, m, ignore_unknown_fields=True)
    return m.SerializeToString()


def _take(ctx, cs_cmd, payload):
    """33612 CS_ActivityExploreFund_Take → 33613（真发普通档奖励 + 掩码回灌）。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    fund_id = _to_int(getattr(req, "fundId", 0))
    if fund_id <= 0:
        return None
    store = _store_of(ctx)
    if store is None:
        return None
    idem = "take:%s:%s" % (fund_id, store.state_of(fund_id).get("rewardMask", 0))
    result = store.take(
        fund_id, reason="explore_fund_take", source="cs:33612", idem_key=idem)
    rewards = ExploreFundStore._take_rewards(result)
    state = store.state_of(fund_id)
    fs = _fund_state_diff(fund_id, state)
    diff_bytes = _serialize_diff(fs)

    # reserve diff from live if available（货币类 base_item 要真进背包）
    from feature_restore import DIFF_FLAG as _DF
    res_diff = b""
    live = getattr(ctx, "live", None)
    if rewards and live is not None:
        try:
            live.add_items(rewards)
            res_diff = live.res_diff_payload()
        except Exception as e:
            print("[!] 探索基金奖励入包失败（仍回弹窗）: %s" % e)

    def fill(m):
        for iid, num in rewards.items():
            m.rewards[int(iid)] = int(num)
        m.syncUpdateDiff.activityExploreFund.ParseFromString(diff_bytes)
        if res_diff:
            m.syncUpdateDiff.resource.ParseFromString(res_diff)

    flags = ["ACTIVITYEXPLOREFUND"]
    if res_diff:
        flags.append("RESOURCE")
    raw, _ = Response.build(SC_TAKE, fill=fill, flags=flags)
    if raw is None:
        return None
    ctx.log("[探索基金] Take fundId=%s 发 %s 种 / 掩码=%s"
            % (fund_id, len(rewards), state.get("rewardMask")))
    return [ctx.emit(SC_TAKE, raw, "explore_fund")]


def register_all(verbose=False):
    n = 0
    for cs, name, handler, shape in (
            (CS_BUY, "explore_fund_buy", _buy,
             "CS_ActivityExploreFund_Buy{actId,fundId}/33611 ret+activityExploreFund"),
            (CS_TAKE, "explore_fund_take", _take,
             "CS_ActivityExploreFund_Take -> 33613 rewards+activityExploreFund")):
        from feature_restore import REGISTRY, Feature
        if REGISTRY.get(cs) is None:
            REGISTRY.register(Feature(name, [cs], DOMAIN, "P2", handler,
                                      shape_from=shape))
            n += 1
    if verbose:
        print("[*] 探索基金已登记 %d 条 CS" % n)
    return n


def selftest_contract():
    assert callable(mark_unlocked_for_pay) and callable(reward_rows)
    st = ExploreFundStore.__new__(ExploreFundStore)
    assert callable(st.mark_unlocked) and callable(st.take)
    assert path("x").endswith("explore_fund.json")
    return True


if __name__ == "__main__":
    import json
    print(json.dumps({"contract": selftest_contract(),
                      "reward_rows_f1": len(reward_rows(1))},
                     ensure_ascii=False))
