#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号级状态存储基类 —— 一套机制，多个域。

## 为什么有它

`progress_store.py` 原本把「原子落盘 + STATE_LOCK + 业务幂等 + 审计流水」
四件事，和「进度四段（counters/completed/claimed/idem）」焊死在一个类里。

角色系统要的是**状态**（某角色几级、几星、某技能几级），不是**进度**
（过了几关、领了哪一档）。硬把状态塞进 progress 的 `counters`，会让
`progress.json` 变成杂物堆：三百多条技能等级记录会淹没 `nc.py progress show`
的输出，而且「等级」是状态、不是可累加的进度，语义本来就错配。

所以把**机制**和**域**拆开：

    StateStore      ← 机制：读 / 写 / 幂等 / 审计，与具体域无关
      ├─ ProgressStore   progress.json    进度（计数 / 完成 / 已领）
      └─ HeroStateStore  hero_state.json  角色状态（等级 / 星级 / 技能等级）

两者共用同一把 `STATE_LOCK`、同一个 `FeatureStore` 原子落盘（tmp + os.replace
+ state_journal 差分）、同一本 `ledger.jsonl` 审计流水。这是**同一个会计制度
的两个装订册**，不是两套并行框架 —— 新增第三个域时只写 `_blank()` 和业务方法，
不重复实现锁 / 落盘 / 幂等。

## 硬边界

* 子类必须给 `DOMAIN`（决定文件名）并实现 `_blank()`（空文档结构）。
* 所有 mutating 操作必须显式传非空 `idem_key`（业务幂等键），缺失直接抛错。
  这是基类硬闸，不靠调用方自觉。
* 账本写失败只告警 `[LEDGER-ALERT]`、不阻断业务（`NC_LEDGER_STRICT=1` 才抛）。
  审计绝不能反过来把已经生效的状态改坏。
* **不持有余额、不发奖**。货币是 itemId 物品，余额真相源是 `resource.json`；
  本层只记录状态事实，发货归 Backpack / RewardService。
* 不写别人的文件：一个 `DOMAIN` 一个文件，跨域读写走对方的公开 API。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import os  # noqa: E402
import time  # noqa: E402

import ledger  # noqa: E402
from feature_restore import FeatureStore  # noqa: E402

__all__ = ["StateResult", "StateStore", "ledger_path", "now"]


def now():
    """统一时间戳（秒）。调用时求值，禁模块级常量。"""
    return int(time.time())


class StateResult:
    """一次状态变更的结果对象，各域共用同一形状。

    为什么放在机制层：幂等桶（``doc["idem"][key]["result"]``）与账本行都按
    **这个形状**序列化/还原。每个域各写一个结果类，迟早出现「这个域多存了
    一个字段、还原时丢了」的静默不一致 —— 所以只有一份。

    :param extra: 域特有字段（如 `add_exp` 的 `level`）。合并进 ``to_dict()``
        但不进 ``FIELDS`` —— 还原时原样喂回构造器即可。
    """

    FIELDS = ("key", "value", "delta", "cap", "changed", "replay",
              "at", "reason", "source", "idem_key")

    def __init__(self, key, value=None, delta=0, cap=None, changed=False,
                 replay=False, at=0, reason="", source="", idem_key="",
                 **extra):
        self.key = key
        self.value = value
        self.delta = delta
        self.cap = cap
        self.changed = changed
        self.replay = replay
        self.at = at
        self.reason = reason
        self.source = source
        self.idem_key = idem_key
        self.extra = extra

    def __getattr__(self, name):
        # 域特有字段按属性访问（res.level），未定义时照常抛 AttributeError
        try:
            return object.__getattribute__(self, "extra")[name]
        except KeyError:
            raise AttributeError(name)

    def to_dict(self):
        out = {f: getattr(self, f) for f in self.FIELDS}
        out.update(self.extra or {})
        return out

    def __repr__(self):
        return "<%s %r>" % (type(self).__name__, self.to_dict())


def ledger_path(write_dir):
    """账号级账本路径；按调用时求值，与 state_journal 同口径。"""
    return os.path.join(write_dir, "ledger.jsonl")


class StateStore:
    """账号级状态真相源的共同机制层。同一 ``write_dir`` 的多个实例共享磁盘真相。"""

    #: 落盘文件名（不含 .json）与账本 domain 名；子类必须覆盖
    DOMAIN = ""
    #: 文档结构版本；子类可覆盖
    SCHEMA = 1

    def __init__(self, write_dir):
        if not write_dir:
            raise ValueError(
                "%s 需要 write_dir（不能写默认账号）" % type(self).__name__)
        self.write_dir = write_dir
        # FeatureStore 负责建目录 + tmp/os.replace + state_journal 差分记账
        self._store = FeatureStore(write_dir)

    # ------------------------------------------------------------ 路径
    def path(self):
        return os.path.join(self.write_dir, self.DOMAIN + ".json")

    def ledger_path(self):
        return ledger_path(self.write_dir)

    # ------------------------------------------------------------ 子类契约
    def _blank(self):
        """空文档结构（必须含 ``idem`` 段）；子类实现。"""
        raise NotImplementedError(
            "%s 必须实现 _blank()" % type(self).__name__)

    def _normalize(self, raw):
        """把读到的原始文档规整成合法结构；子类按需覆盖（默认原样透传）。"""
        return raw if isinstance(raw, dict) else self._blank()

    def _restore_result(self, op, payload):
        """从幂等桶还原首次结果；子类覆盖以返回自己的结果对象。"""
        out = dict(payload or {})
        out["replay"] = True
        out["changed"] = False
        return out

    def _ledger_fields(self, op, result):
        """把结果里域特有的字段摊进账本行；子类按需覆盖。"""
        return {}

    # ------------------------------------------------------------ 读
    def _load(self):
        """读盘；缺文件/损坏都按空状态处理，绝不因读失败阻断业务。"""
        try:
            d = self._store.load(self.DOMAIN)
        except Exception as e:
            print("[!] %s 读盘失败（按空状态处理）: %s" % (self.DOMAIN, e))
            d = None
        return self._normalize(d)

    # ------------------------------------------------------------ 写（内部）
    @staticmethod
    def _require_idem(idem_key):
        """所有 mutating 方法的业务幂等键硬闸：缺失/空白一律拒绝。"""
        if idem_key is None or not str(idem_key).strip():
            raise ValueError("mutating 操作必须显式传非空 idem_key（业务幂等键）")

    def _write_ledger(self, op, result):
        """每次首次应用写一条 ``kind=<domain>`` 账本行；失败只告警不阻断。"""
        rec = {
            "domain": self.DOMAIN,
            "op": op,
            "key": str(getattr(result, "key", "")),
            "changed": bool(getattr(result, "changed", False)),
            "reason": getattr(result, "reason", ""),
            "source": getattr(result, "source", ""),
            "idem_key": getattr(result, "idem_key", ""),
            "at": getattr(result, "at", 0),
        }
        rec.update(self._ledger_fields(op, result) or {})
        try:
            ledger.write(self.ledger_path(), self.DOMAIN, **rec)
        except Exception as e:      # 审计绝不能反过来打断业务
            print("[LEDGER-ALERT] %s 记账失败 op=%s: %s"
                  % (self.DOMAIN, op, e))

    def _apply_by_content(self, op, mutate):
        """无幂等桶的原子提交：是否落盘由 ``mutate`` 的 ``changed`` 决定。

        用于「每次登录都跑、只补缺失」的 seed：幂等由**内容**保证（目标已存在
        就不改），不能走 ``_commit`` —— 固定 idem 键会在第二次登录后短路，
        补不到后来新解锁的角色。
        """
        with ledger.STATE_LOCK:
            doc = self._load()
            result = mutate(doc)
            if result.changed:
                if not self._store.save(self.DOMAIN, doc):
                    print("[!] %s 落盘失败 op=%s key=%s"
                          % (self.DOMAIN, op, getattr(result, "key", "")))
                self._write_ledger(op, result)
            return result

    def _commit(self, op, idem_key, mutate):
        """带业务幂等的单次原子提交（读→幂等检查→mutate→落盘→记账）。

        ``mutate(doc)`` 原地改 doc 并返回 result 对象。整段在 ``STATE_LOCK`` 内，
        FeatureStore.save 复用同一把 RLock，可重入不死锁。
        """
        self._require_idem(idem_key)
        ikey = "%s:%s" % (op, str(idem_key))
        with ledger.STATE_LOCK:
            doc = self._load()
            idem = doc.get("idem")
            if not isinstance(idem, dict):
                idem = {}
                doc["idem"] = idem
            hit = idem.get(ikey)
            if hit is not None:
                return self._restore_result(op, hit.get("result"))
            result = mutate(doc)
            idem[ikey] = {"at": now(), "result": result.to_dict()}
            if not self._store.save(self.DOMAIN, doc):
                print("[!] %s 落盘失败 op=%s key=%s"
                      % (self.DOMAIN, op, getattr(result, "key", "")))
            self._write_ledger(op, result)
            return result
