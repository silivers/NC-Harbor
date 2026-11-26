#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一进度最小核（P0-03，PLAYABLE_SERVER_ROADMAP §7）。

## 它是什么

一个账号一份 ``write/progress.json``，把「行为推进了多少进度、完成了哪档、
领了哪份奖励」收敛到**唯一真相源**。所有 mutating 方法都必须带业务幂等键
``idem_key``；重放同一键不会重复推进、不会重复记账。

## 它不是什么（硬边界，先读）

* **不持有余额**：余额唯一真相源仍是 ``write/resource.json`` 的 backpack，
  货币即 itemId。``claim()`` 只登记「这份奖励已被认领」的事实，不 `grant()`。
  真发货由 RewardService / Backpack 负责，本模块绝不碰资源。
* **不抢写专用真相源**：只写 ``progress.json``（+ 同一份 ``ledger.jsonl`` 审计），
  不写 ``sector_stage.json`` / ``stm.json`` / ``lottery.json`` /
  ``battlepass_state.json`` 等已有真值文件；只登记/消费事件。
* **不模拟经验公式 / 完成度 / 渐进解锁**：没有官服真值的规则保持原口径，
  本模块只记录真实事件带来的计数与完成事实。
* **不做双写**：老模块按 strangler 渐进迁移，迁移完成前不并行写两份进度。

## 复用既有基础设施（不另起低层写盘路径）

* 原子落盘用 ``feature_restore.FeatureStore.save()``（tmp + os.replace +
  state_journal 差分记账，domain 即文件名 ``progress``）。
* 全程在 ``ledger.STATE_LOCK``（RLock）内，读旧值→改→写盘→记账不被并发撕裂。
* 每次应用（非重放）额外写一条 ``kind=progress, domain=progress`` 账本行，
  记 op/key/reason/source/idem_key/值变化。账本写失败默认只告警
  ``[LEDGER-ALERT]``、不阻断业务（``NC_LEDGER_STRICT=1`` 才抛）。
* 路径一律函数化派生（``progress_path`` / ``ledger_path``），禁模块级派生常量。

用法::

    ps = ProgressStore(write_dir)
    ps.advance("quest.daily:weekly_1", 1, reason="quest_commit",
               source="event:quest_commit", idem_key="settle:30321:123:b1",
               cap=10)
    ps.complete("activity.1001.level.1", 1, reason="claim",
                source="claim:35221", idem_key="claim:35221:1001:1")
    ps.claim("claim:35221:1001:1", "1228:1", reason="claim",
             source="claim:35221", idem_key="claim:35221:1001:1")
    ps.snapshot({"daily": "quest.daily:weekly_1"})
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import os  # noqa: E402
import time  # noqa: E402

import ledger  # noqa: E402
import state_store  # noqa: E402

DOMAIN = "progress"
SCHEMA = 1

__all__ = ["DOMAIN", "ProgressResult", "ClaimResult", "ProgressStore",
           "progress_path", "ledger_path"]


# ---------------------------------------------------------------- 路径（函数化派生）
def progress_path(write_dir):
    """进度真相源文件路径；按调用时求值，禁存模块级常量。"""
    return os.path.join(write_dir, DOMAIN + ".json")


def ledger_path(write_dir):
    """账号级账本路径（与 state_journal.ledger_path 同口径，调用时求值）。"""
    return os.path.join(write_dir, "ledger.jsonl")


def _now():
    return int(time.time())


# ---------------------------------------------------------------- 返回值（轻量值对象）
class ProgressResult:
    """``advance`` / ``complete`` 的返回值；``to_dict`` 供账本与回灌使用。"""

    FIELDS = ("key", "value", "delta", "cap", "level", "changed", "replay",
              "at", "reason", "source", "idem_key")

    def __init__(self, key, value=None, delta=0, cap=None, level=None,
                 changed=False, replay=False, at=0, reason="", source="",
                 idem_key=""):
        self.key = key
        self.value = value
        self.delta = delta
        self.cap = cap
        self.level = level
        self.changed = changed
        self.replay = replay
        self.at = at
        self.reason = reason
        self.source = source
        self.idem_key = idem_key

    def to_dict(self):
        return {f: getattr(self, f) for f in self.FIELDS}

    def __repr__(self):
        return "<ProgressResult %r>" % (self.to_dict(),)


class ClaimResult(ProgressResult):
    """``claim`` 的返回值，额外带 ``reward_key``。"""

    FIELDS = ProgressResult.FIELDS + ("reward_key",)

    def __init__(self, key, reward_key=None, **kw):
        super().__init__(key, **kw)
        self.reward_key = reward_key

    def __repr__(self):
        return "<ClaimResult %r>" % (self.to_dict(),)


# ---------------------------------------------------------------- 存储
class ProgressStore(state_store.StateStore):
    """账号级进度真相源。同一 ``write_dir`` 的多个实例共享磁盘真相。

    机制（锁 / 原子落盘 / 幂等 / 审计）全部继承 ``state_store.StateStore``；
    本类只定义「进度」这个域的结构（counters/completed/claimed/idem）与语义。
    角色状态走同级的 ``hero_state.HeroStateStore``，两者共用一套机制。
    """

    DOMAIN = DOMAIN

    def __init__(self, write_dir):
        # 基类负责 write_dir 非空校验 + FeatureStore（原子落盘 + state_journal）
        super().__init__(write_dir)

    @staticmethod
    def _blank():
        return {"version": SCHEMA, "counters": {}, "completed": {},
                "claimed": {}, "idem": {}}

    def _load(self):
        """读盘；缺文件/损坏都按空状态处理，绝不因读失败阻断业务。"""
        try:
            d = self._store.load(DOMAIN)
        except Exception as e:
            print("[!] progress_store 读盘失败（按空状态处理）: %s" % e)
            d = None
        out = self._blank()
        if isinstance(d, dict):
            out["version"] = d.get("version", SCHEMA)
            for sec in ("counters", "completed", "claimed", "idem"):
                v = d.get(sec)
                if isinstance(v, dict):
                    out[sec] = {str(k): x for k, x in v.items()}
        return out

    # ------------------------------------------------------------ 读
    def get(self, key, default=0):
        """按 key 读进度：counter 返回值（int），completed/claimed 返回事实 dict。"""
        d = self._load()
        k = str(key)
        node = d["counters"].get(k)
        if node is not None:
            return node.get("value", default) if isinstance(node, dict) else node
        for sec in ("completed", "claimed"):
            node = d[sec].get(k)
            if node is not None:
                return node
        return default

    def snapshot(self, field_map):
        """回灌快照：``{输出字段: 进度 key}`` -> ``{输出字段: 值}``。

        只经 ``get`` 取值，不把内部字段（更新时间/来源/幂等桶）直接塞给客户端。
        """
        out = {}
        for name, key in (field_map or {}).items():
            out[str(name)] = self.get(key)
        return out

    def counters(self):
        """公开只读：返回 ``counters`` 桶的浅拷贝 ``{key: node_dict}``。

        所有权迁移的读点模块（progress_stage）用它枚举 ``stage.cleared:*``，
        不直接摸 ``_load``。返回的是浅拷贝，调用方改它不影响落盘真相。
        """
        d = self._load()
        return {str(k): dict(v) if isinstance(v, dict) else v
                for k, v in d["counters"].items()}

    def claimed(self):
        """公开只读：返回 ``claimed`` 桶的浅拷贝 ``{key: node_dict}``。

        所有权迁移的读点模块（progress_achievement）用它枚举
        ``achievement.level:*``，不直接摸 ``_load``。
        """
        d = self._load()
        return {str(k): dict(v) if isinstance(v, dict) else v
                for k, v in d["claimed"].items()}

    # ------------------------------------------------------------ 写（内部）
    # 业务幂等硬闸 `_require_idem` 与原子提交 `_commit` 由 state_store.StateStore
    # 统一提供（同一把锁、同一套幂等桶、同一本账本），此处不再重复实现。
    @staticmethod
    def _restore_result(op, payload):
        """从 idem 桶还原首次结果，标记 replay；不重新应用、不记账。"""
        p = dict(payload or {})
        p["replay"] = True
        p["changed"] = False
        if op == "claim":
            return ClaimResult(**{k: v for k, v in p.items()
                                  if k in ClaimResult.FIELDS})
        return ProgressResult(**{k: v for k, v in p.items()
                                 if k in ProgressResult.FIELDS})

    def _write_ledger(self, op, result):
        """每次首次应用写一条 domain=progress 账本行；失败只告警不阻断。"""
        rec = {"domain": DOMAIN, "op": op, "key": str(result.key),
               "changed": bool(result.changed), "reason": result.reason,
               "source": result.source, "idem_key": result.idem_key,
               "at": result.at}
        if op == "advance":
            rec.update({"delta": result.delta, "cap": result.cap,
                        "value": result.value})
        elif op == "complete":
            rec["level"] = result.level
        elif op == "claim":
            rec["reward_key"] = result.reward_key
        try:
            ledger.write(self.ledger_path(), "progress", **rec)
        except Exception as e:      # 审计绝不能反过来打断业务
            print("[LEDGER-ALERT] progress 记账失败 op=%s: %s" % (op, e))

    # ------------------------------------------------------------ 写（公开 API）
    def advance(self, key, delta, *, reason, source, idem_key, cap=None):
        """计数推进；``cap`` 为上限（超出则截断），返回 ``ProgressResult``。"""
        self._require_idem(idem_key)
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            raise ValueError("advance delta 必须是整数: %r" % (delta,))
        if cap is not None:
            try:
                cap = int(cap)
            except (TypeError, ValueError):
                raise ValueError("advance cap 必须是整数或 None: %r" % (cap,))

        def _mutate(doc):
            k = str(key)
            node = doc["counters"].get(k)
            if not isinstance(node, dict):
                node = {}
            try:
                cur = int(node.get("value", 0))
            except (TypeError, ValueError):
                cur = 0
            new = cur + delta
            if cap is not None and new > cap:
                new = cap
            at = _now()
            changed = not (new == cur and node)
            if changed:
                out = {"value": new, "updatedAt": at, "source": str(source)}
                if cap is not None:
                    out["cap"] = cap
                doc["counters"][k] = out
            return ProgressResult(k, value=new, delta=delta, cap=cap,
                                  changed=changed, at=at, reason=reason,
                                  source=source, idem_key=idem_key)

        return self._commit("advance", idem_key, _mutate)

    def complete(self, key, level, *, reason, source, idem_key):
        """标记某 key 的某档位已完成；同 idem_key 重放不重复写。"""
        self._require_idem(idem_key)

        def _mutate(doc):
            k = str(key)
            at = _now()
            doc["completed"][k] = {"at": at, "level": level,
                                   "source": str(source)}
            return ProgressResult(k, level=level, changed=True, at=at,
                                  reason=reason, source=source,
                                  idem_key=idem_key)

        return self._commit("complete", idem_key, _mutate)

    def annotate(self, key, fields, *, source):
        """给已存在的 counter 节点补写附加字段（如 ``passAt``），不做推进、不记账。

        与 ``advance`` 配套：``advance`` 负责业务计数 + 幂等 + 账本，``annotate``
        只补「随事件一起到达但不影响计数」的元数据。整段在 ``STATE_LOCK`` 内读改写，
        FeatureStore.save 原子落盘。节点不存在时静默返回 False（不创建幽灵进度）。

        这是 public API 而非私有访问：所有权迁移的写点模块（progress_stage）
        通过它补 passAt，避免直接摸 ``_load/_store``。
        """
        if not fields:
            return False
        with ledger.STATE_LOCK:
            doc = self._load()
            node = doc["counters"].get(str(key))
            if not isinstance(node, dict):
                return False
            for k, v in fields.items():
                node[str(k)] = v
            node["source"] = str(source)
            return bool(self._store.save(DOMAIN, doc))

    def claim(self, key, reward_key, *, reason, source, idem_key):
        """登记「奖励已被认领」事实；不发货、不碰资源（RewardService 的职责）。"""
        self._require_idem(idem_key)

        def _mutate(doc):
            k = str(key)
            at = _now()
            doc["claimed"][k] = {"at": at, "rewardKey": reward_key,
                                 "source": str(source), "idemKey": str(idem_key)}
            return ClaimResult(k, reward_key=reward_key, changed=True, at=at,
                               reason=reason, source=source, idem_key=idem_key)

        return self._commit("claim", idem_key, _mutate)

    def selftest_contract(self):
        """轻量结构自检（不依赖游戏运行时）：API 形状 + 路径函数化。"""
        assert callable(self.get) and callable(self.advance)
        assert callable(self.complete) and callable(self.claim)
        assert callable(self.snapshot)
        assert progress_path(self.write_dir).endswith("progress.json")
        assert ledger_path(self.write_dir).endswith("ledger.jsonl")
        return True


if __name__ == "__main__":
    import tempfile
    import shutil
    _d = tempfile.mkdtemp(prefix="nc_progress_")
    try:
        _ps = ProgressStore(_d)
        _ps.selftest_contract()
        print("[*] progress_store 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
