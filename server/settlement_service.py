#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结算扇出（P0-05，PLAYABLE_SERVER_ROADMAP §8.2 / §13 阶段 2）。

## 它做什么

把客户端上报的**胜利结算事件**显式扇出到 ProgressStore：

    stage.cleared:<stageId>   +1   （至少这一条，有 stageId 的胜利必推）
    quest.<config_key>        +1   （仅当调用方从配置真值解析出 key）
    activity.<config_key>     +1   （同上）
    achievement.<config_key>  +1   （同上）

quest/activity/achievement 的 key **必须由调用方显式传入**；本模块绝不根据
stageId 猜 key、不模拟经验公式、不把「大概有个日常任务」编成进度。没有真值就
传空，对应项不推进。

## 幂等口径（必须诚实，不要对外说成 battle 级业务幂等）

核过 proto：33103 ``CS_BATTLE_BattleSettle`` 与 30323 ``CS_EXPLORATION_BATTLE_Settle``
**都没有 battleId 字段**。所以这里只做 **request 级审计**：

* idem_key = ``settle:<source>:<stageId>:r:<request_key>``；
  ``request_key`` 是调用方给的请求指纹（上行字节摘要 / 会话 attempt 等），
  同一请求重放拿到同一个 key → 不重复推进；不同请求（哪怕同一关）是不同事件。
* 将来上行真带 battleId 时传 ``battle_id``，key 自动切成
  ``settle:<source>:<stageId>:b:<battleId>``，那才是 battle 级业务幂等。
* 没有 request_key / battleId 时退化为 ``...:req``，即「每个 source 每关只推一次」——
  这是保守兜底，不是业务幂等，别拿它当战斗去重依据。

## 硬边界

* 只写 progress.json + ledger domain=progress；**不写余额**、不写 resource.json，
  不写 sector_stage / battle_dungeon_session 等专用真相源。
* 不伪造战斗过程/战报；只推进「客户端上报的 win 事件」这一可验证事实。
* 失败只告警不抛（与主链路解耦）：扇出失败不能让 30323/33103 的 ack/首通回退。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import hashlib  # noqa: E402
import os as _os  # noqa: E402
import sys as _sys  # noqa: E402
import time  # noqa: E402
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from progress_store import ProgressStore  # noqa: E402
import progress_stage  # noqa: E402  (关卡进度唯一写入口，truth-ownership-migration)

__all__ = ["SOURCE_33103", "SOURCE_30323", "SettlementService",
           "request_key", "settle_stage_cleared", "fanout"]

SOURCE_33103 = "settle:33103"
SOURCE_30323 = "settle:30323"

_GROUPS = (
    ("quest", "settle_quest"),
    ("activity", "settle_activity"),
    ("achievement", "settle_achievement"),
)


def request_key(payload):
    """上行字节的稳定请求指纹（同一请求重放一致）；无 payload 返回 None。"""
    if not payload:
        return None
    try:
        return "req:" + hashlib.sha256(bytes(payload)).hexdigest()[:16]
    except Exception:
        return None


def _idem(source, stage_id, battle_id=None, request_key=None):
    parts = ["settle", str(source), str(int(stage_id))]
    if battle_id is not None and str(battle_id).strip():
        parts += ["b", str(battle_id)]
    elif request_key is not None and str(request_key).strip():
        parts += ["r", str(request_key)]
    else:
        parts += ["req"]
    return ":".join(parts)


def _clean_keys(keys):
    """去空白/去重/稳定顺序；只接受非空字符串 key（不编造、不转数字）。"""
    out = []
    seen = set()
    for k in (keys or ()):
        s = str(k).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


class SettlementService:
    """结算扇出门面；全部为 staticmethod，无实例状态。"""

    @staticmethod
    def settle_stage_cleared(write_dir, stage_id, source, *, win=True,
                             battle_id=None, request_key=None, ps=None):
        """推进 ``stage.cleared:<stageId>`` 一次；非胜利/无 stageId 返回 None。"""
        sid = int(stage_id or 0)
        if not win or sid <= 0 or not write_dir:
            return None
        store = ps or ProgressStore(write_dir)
        # truth-ownership-migration：关卡通关写入唯一收敛到 progress_stage.record_clear。
        # 幂等键沿用原 _idem（含 request/battle 指纹），不切换口径 → 老账本不重复推进。
        return progress_stage.record_clear(
            write_dir, sid, source=str(source), ps=store,
            idem_key=_idem(source, sid, battle_id, request_key))

    @staticmethod
    def fanout(write_dir, stage_id, source, *, win=True, battle_id=None,
               request_key=None, quest_keys=(), activity_keys=(),
               achievement_keys=()):
        """结算扇出；返回 ``{组名: ProgressResult / [ProgressResult]}``。

        ``quest_keys`` / ``activity_keys`` / ``achievement_keys`` 必须是调用方
        从配置真值解析出的进度 key；传空即「无真值，不推进」。
        """
        sid = int(stage_id or 0)
        if not win or sid <= 0 or not write_dir:
            return {}
        store = ProgressStore(write_dir)
        base = _idem(source, sid, battle_id, request_key)
        out = {}
        # truth-ownership-migration：唯一写点，passAt 用当前时间给 30279 回灌兜底。
        out["stage.cleared"] = progress_stage.record_clear(
            write_dir, sid, source=str(source), ps=store,
            pass_at=int(time.time()), idem_key=base)
        for group, reason in _GROUPS:
            keys = _clean_keys({
                "quest": quest_keys, "activity": activity_keys,
                "achievement": achievement_keys,
            }[group])
            out[group] = []
            for k in keys:
                out[group].append(store.advance(
                    k, 1, reason=reason, source=str(source),
                    idem_key="%s:%s:%s" % (base, group, k)))
        return out


# 模块级别名，调用方可按需选择函数式写法
settle_stage_cleared = SettlementService.settle_stage_cleared
fanout = SettlementService.fanout


if __name__ == "__main__":
    import tempfile
    import shutil
    _d = tempfile.mkdtemp(prefix="nc_settle_")
    try:
        r = fanout(_d, 1102, SOURCE_30323, request_key="req:abc")
        assert r["stage.cleared"].value == 1
        assert r["quest"] == []      # 无配置真值 → 不编造
        r2 = fanout(_d, 1102, SOURCE_30323, request_key="req:abc")
        assert r2["stage.cleared"].replay and r2["stage.cleared"].value == 1
        print("[*] settlement_service 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
