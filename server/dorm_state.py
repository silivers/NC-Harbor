#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿舍/家园状态真相源 —— `dorm_state.json`（StateStore 的第四个域）。

## 它管什么

「宿舍现在**是什么样**」：

| 字段 | 含义 | 写入点 |
|------|------|--------|
| `houses.{hid}.purchased` | 房屋已购 | 30813 购买 |
| `houses.{hid}.rooms.{pos}` | 房间装修（name/wallId/floorId/door） | 30819 房间编辑 / 30823 改名 |
| `bound.{roomPos}` | 房间绑定的人形 | 30821 / 30839 绑定 |
| `heroTalks.{hid}` | 已看过的对话 index | 30837 保存对话 |

## 为什么先「拆 log」再接

接入前 `dorm.json` 是 `{houses, heroTalks, log}`，其中 `log` 是**请求流水**
（每条 CS 追加 `{cs, req, ts}`，保留 200 条）。它既不是状态、也不该进
「状态文档」：每写一次状态就顺带写一条日志，账本（`ledger.jsonl`）里却看不到。

2026-11-23 接入时把 `log` 剥出来：审计交给 `ctx.log`（运行日志）与
`ledger.jsonl`（domain=dorm 行），状态文档只留状态。

## 结构演进与兼容

旧 `dorm.json` 把绑定关系塞在 `houses._bound` 里（`houses` 既是房屋表又是杂项桶）。
本域把它提升为独立 `bound` 段；`_normalize` 读旧文件时自动搬移并清掉脏键，
写点只写新结构。

## 硬边界

* 不造真值：串门（30860/30862/30864/30866）是联机行为，单机没有「别人」，
  不落任何访问痕迹；舒适度数值、heroTalk 的 uint32 语义都未采到官服真值，
  保持基线不动。
* 不发货：舒适度奖励走 `DOMAIN_CALC_ROUTES` 的本地演算，本层不参与。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import state_store  # noqa: E402

DOMAIN = "dorm"
SCHEMA = 1

__all__ = ["DOMAIN", "DormStateStore"]


def _i(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class DormStateStore(state_store.StateStore):
    """宿舍状态真相源。同一 ``write_dir`` 的多个实例共享磁盘真相。"""

    DOMAIN = DOMAIN
    SCHEMA = SCHEMA

    # ------------------------------------------------------------ 结构
    def _blank(self):
        return {"version": SCHEMA, "houses": {}, "bound": {},
                "heroTalks": {}, "idem": {}}

    def _normalize(self, raw):
        out = self._blank()
        if not isinstance(raw, dict):
            return out
        houses = raw.get("houses")
        if isinstance(houses, dict):
            for hid, hv in houses.items():
                if not isinstance(hv, dict):
                    continue
                out["houses"][str(hid)] = dict(hv)
        # 旧结构：绑定关系藏在 houses["_bound"]
        legacy_bound = out["houses"].pop("_bound", None)
        bound = raw.get("bound")
        if not isinstance(bound, dict):
            bound = legacy_bound if isinstance(legacy_bound, dict) else {}
        out["bound"] = {str(k): _i(v, 0) for k, v in bound.items() if _i(v, 0) > 0}
        talks = raw.get("heroTalks")
        if isinstance(talks, dict):
            for hid, idxs in talks.items():
                if isinstance(idxs, list):
                    out["heroTalks"][str(hid)] = list(idxs)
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
        return {"value": result.value}

    # ------------------------------------------------------------ 读
    def snapshot(self):
        """返回可直接给 mutator / 回灌用的三个段（深一层浅拷贝）。"""
        doc = self._load()
        return {
            "houses": {k: dict(v) for k, v in doc["houses"].items()},
            "bound": dict(doc["bound"]),
            "heroTalks": {k: list(v) for k, v in doc["heroTalks"].items()},
        }

    def house(self, house_id):
        return dict(self._load()["houses"].get(str(_i(house_id, 0))) or {})

    def bound_of(self, room_pos):
        v = self._load()["bound"].get(str(_i(room_pos, 0)))
        return _i(v, 0) or None

    # ------------------------------------------------------------ 写
    def update(self, mutate, *, op, source, idem_key):
        """一次原子提交：``mutate(doc)`` 原地改 ``houses/bound/heroTalks``。

        一条 CS 可能同时改多个段（例如编辑房间顺手改名），分多次提交会出现
        「装修改了、名字没改」的中间态，账本也要记多行。
        """
        return self._commit(op, idem_key, mutate)
