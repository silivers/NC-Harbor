#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""圣灵状态真相源 —— `fairy_state.json`（StateStore 的第三个域）。

## 它管什么

「这些圣灵现在**是什么样**」：

| 字段 | 含义 | 写入点 |
|------|------|--------|
| `fairies.{uid}.level` | 当前等级 | 29002 升级 / 29017 快速升级 |
| `fairies.{uid}.rank` | 当前位阶 | 29004 进阶 / 29017 快速升级 |
| `fairies.{uid}.exp` | 累计经验 | 29002 / 29017 |
| `fairies.{uid}.name` | 改名 | 29011 |
| `fairies.{uid}.favor` | 收藏 | 29013 |
| `fairies.{uid}.keptSkills` | 快速升级保留的技能 | 29006 / 29019 |
| `deleted` | 已放归的 uid 列表 | 29015 归返 |

## 为什么它需要接底座（原来裸写 `fairy.json`）

接入前的实现直接 `ctx.store.save("fairy", rec)`，只拿到了原子落盘，
缺三样别处已经有的东西：

1. **业务幂等闸**：同一条 CS 重发就再执行一次（升级重发 = 再升一级）；
2. **读改写进锁**：`load → mutate → save` 在锁外，两个并发请求互相覆盖；
3. **账本 domain 行**：`nc.py ledger gaps/coverage` 看不到这个域，审计盲区。

## 结构演进与兼容

旧 `fairy.json` 是**扁平**的 `{uid: {level, rank, ..., base, skill, action}}`，
把「状态」和「这次做了什么」（`action` / `updated`）混在一层。新结构分成
`fairies` / `deleted` / `idem` 三段，`_normalize` 会把旧扁平整体认成
`fairies` 段（`action` 之类一次性字段丢弃 —— 审计已由 `ledger.jsonl` 承担）。

`fairy_deleted.json`（`{uids: [...]}`）也并进本域的 `deleted` 段，
读点仍兼容旧文件，写点只写本域。

## 硬边界

* **不造真值**：技能槽数值无官服依据，`skill` 原样存取，不解释、不补。
* **不发货**：归返返还量由调用方（`feature_fairy._return_amount`）按配置算，
  本层只记「这只圣灵没了」。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import state_store  # noqa: E402

DOMAIN = "fairy"
SCHEMA = 1

__all__ = ["DOMAIN", "FairyStateStore"]


def _i(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _node(uid, raw):
    """把「基线 Fairy」或「旧扁平落盘记录」统一成本域节点。"""
    if not isinstance(raw, dict):
        raw = {}
    base = raw.get("base") if isinstance(raw.get("base"), dict) else raw
    out = {
        "dataId": _i(base.get("dataId"), 0),
        "level": _i(base.get("level"), 1) or 1,
        "exp": _i(base.get("exp"), 0),
        "rank": _i(base.get("rank"), 1) or 1,
        "name": str(base.get("name") or ""),
        "favor": bool(base.get("favor") or False),
    }
    skill = raw.get("skill")
    if isinstance(skill, dict) and skill:
        out["skill"] = skill
    kept = raw.get("keptSkills")
    if isinstance(kept, list) and kept:
        out["keptSkills"] = [_i(x, 0) for x in kept if _i(x, 0) > 0]
    return out


class FairyStateStore(state_store.StateStore):
    """圣灵状态真相源。同一 ``write_dir`` 的多个实例共享磁盘真相。"""

    DOMAIN = DOMAIN
    SCHEMA = SCHEMA

    # ------------------------------------------------------------ 结构
    def _blank(self):
        return {"version": SCHEMA, "fairies": {}, "deleted": [], "idem": {}}

    def _normalize(self, raw):
        out = self._blank()
        if not isinstance(raw, dict):
            return out
        fairies = raw.get("fairies")
        if not isinstance(fairies, dict):
            # 旧扁平格式：顶层 key 就是 uid（数字串），整份当作 fairies 段
            fairies = {k: v for k, v in raw.items()
                       if str(k).isdigit() and isinstance(v, dict)}
        for uid, node in fairies.items():
            uid_i = _i(uid, 0)
            if uid_i <= 0:
                continue
            out["fairies"][str(uid_i)] = _node(uid_i, node)
        deleted = raw.get("deleted")
        if not isinstance(deleted, list):
            deleted = raw.get("uids")          # 旧 fairy_deleted.json 的形状
        if isinstance(deleted, list):
            seen = []
            for x in deleted:
                x_i = _i(x, 0)
                if x_i > 0 and x_i not in seen:
                    seen.append(x_i)
            out["deleted"] = seen
        idem = raw.get("idem")
        if isinstance(idem, dict):
            out["idem"] = {str(k): v for k, v in idem.items()}
        return out

    def _restore_result(self, op, payload):
        out = dict(payload or {})
        out["replay"] = True
        out["changed"] = False
        return state_store.StateResult(**out)

    def _ledger_fields(self, op, result):
        return {"value": result.value, "delta": result.delta}

    # ------------------------------------------------------------ 读
    def all_fairies(self):
        """全部圣灵状态（浅拷贝）；供 29001 回灌与 diff 构造遍历。"""
        return {k: dict(v) for k, v in self._load()["fairies"].items()}

    def get(self, uid):
        node = self._load()["fairies"].get(str(_i(uid, 0))) or {}
        return dict(node)

    def level_of(self, uid, default=None):
        node = self._load()["fairies"].get(str(_i(uid, 0))) or {}
        if "level" not in node:
            return default
        return _i(node.get("level"), 0) or default

    def deleted_uids(self):
        """已放归的 uid 列表（升序，去重）。"""
        return sorted(set(_i(x, 0) for x in self._load()["deleted"] if _i(x, 0) > 0))

    # ------------------------------------------------------------ 写
    def update(self, mutate, *, op, source, idem_key):
        """一次原子批量提交：``mutate(doc)`` 原地改 ``doc["fairies"]`` / ``deleted``。

        为什么是批量而不是「每只圣灵一个方法」：一条 CS（29015 归返、
        29017 快速升级）可能同时改多只 —— 主体升级 + 材料圣灵删除。分多次
        提交会出现「升级成功但材料没删」的中间态，而且账本要记多行。
        """
        def _mutate(doc):
            return mutate(doc)

        return self._commit(op, idem_key, _mutate)
