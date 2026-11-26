#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""周挑战积分 · 账号级落盘域（DOMAIN = "weekly_challenge"）。

## 为什么独立成域

`feature_periodic` 的 `periodic_challenge` 只负责日常挑战**详情**（纯读协议，
不写状态），而周挑战的分数来自 34010 `CS_WEEKLYCHALLENGE_ScorePreview` 的
`valid.score`（protobuf map<int32,int32>，值 = **原始次数**）。两者语义不同，
混用一个域会把「详情基线」和「玩家积分真值」搅在一起，故独立。

## 真值口径（红线）

* 分数**只来自 CS 上报的 `valid.score` 原始次数**；配表 `weekly_challenge_score`
  只提供「次数→分值」的折算规则（unit_score / max_score），**不提供分数本身**。
* **落盘存原始次数，不存折算分值**。折算放在读点（本模块 `fold_scores` 与
  `feature_config_gaps._weekly_score_preview` 同一规则），配表升级后旧数据
  用新规则重算，不僵死。
* 域内 `periods[<期次>].total` 是**原始次数之和**（不是分值），仅供审计观察；
  客户端看到的分数一律由 `fold_scores()` 现算。
* 折算算法与 P1-02B 已复核的 `_weekly_score_preview` 完全一致：逐项
  `raw * unit_score`，按该项 `max_score` 限幅后累加；配置查不到 / unit<=0 /
  raw<=0 的项跳过，全跳过时 `score=0`（不编造）。

## 期次标识

从 `weekly_challenge_config` 的时间窗派生：该表的行以 challenge_id 为键，
内部嵌套键是各期**结束时间戳**（如 "1791752400"，间隔 604800s = 1 周）。
取「大于当前时间戳的最小结束时间戳」作本期标识 `ts:<end>`，**不硬编码期次号**。
配置缺失 / 全部过期时安全兜底为 UTC 自然周 `utc:YYYY-Www`（docstring 即此说明），
保证任何情况下都有一个稳定、可隔离的键，绝不因算不出而崩或写默认账号。

## 回灌

`_patch_34003` 从本域读当前期次原始次数 → 现算分 → 写入 34003 的
`wc.current.score`（proto 形状已由 `REG.msg_class(34003)` 运行时确认：
`syncUpdateDiff / elem(map) / wc / lastEndTm`，`wc.current.score` 为 uint32）。
`wc.current.score2` 属 activity 榜另一路真值，本域无依据 → **不写**（保留基线）；
其余字段（last/maxScore/reward/elem）原样保留，不编造。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import time  # noqa: E402

import config_tables as CFG  # noqa: E402
from nc_registry import REG  # noqa: E402
from state_store import StateStore, StateResult, now  # noqa: E402

DOMAIN = "weekly_challenge"
STATE_FILE = DOMAIN
SC_DETAIL = 34003

__all__ = [
    "DOMAIN", "STATE_FILE", "current_period", "fold_scores",
    "WeeklyChallengeStore", "record_scores_to", "record_attempt_to",
    "_patch_34003", "patch_34003_blobs", "register_all",
]


def _to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


# ---------------------------------------------------------------- 配表读取
def _cfg_map(name):
    """把 `{id: row}` 配表按整数 id 建索引；非 dict 返回空（不猜值）。"""
    v = CFG.get(name)
    if not isinstance(v, dict):
        return {}
    out = {}
    for k, row in v.items():
        try:
            out[int(k)] = row
        except (TypeError, ValueError):
            continue
    return out


def _period_ends():
    """`weekly_challenge_config` 里所有期次结束时间戳（升序、去重）。

    嵌套键形如 "1791752400"（字符串数字），其 `time_end` 可能与键相同（即该
    键就是本期结束时刻）。这里**只取键**：它们是配置里唯一稳定、逐期递增的
    时间锚点；读不到就返回空，由 `current_period` 走 UTC 周兜底。
    """
    cfg = CFG.get("weekly_challenge_config")
    if not isinstance(cfg, dict):
        return []
    ends = set()
    for row in cfg.values():
        if not isinstance(row, dict):
            continue
        for k in row:
            s = str(k)
            if s.isdigit():
                ends.add(int(s))
    return sorted(ends)


def current_period(at=None):
    """当前期次标识：优先配置时间窗 `ts:<end>`，否则 UTC 周 `utc:YYYY-Www`。

    :param at: 可选时间戳（秒），仅用于自检构造跨期次场景；缺省用当前时间。
    """
    ts = _to_int(at, 0) or now()
    for end in _period_ends():
        if end > ts:
            return "ts:%d" % end
    # 配置全过期 / 缺失：UTC 自然周兜底（不硬编码期次号，不崩）。
    return "utc:" + time.strftime("%Y-W%W", time.gmtime(ts))


def fold_scores(raw_counts):
    """原始次数 → 当前期折算分。与 P1-02B `_weekly_score_preview` 同规则。

    只用于读点（落盘不调用它），因此配表升级后旧 raw 数据自动按新规则重算。
    """
    rows = _cfg_map("weekly_challenge_score")
    total = 0
    for sid, value in (raw_counts or {}).items():
        row = rows.get(_to_int(sid))
        if not isinstance(row, dict):
            continue
        unit = _to_int(row.get("unit_score"))
        value = _to_int(value)
        if unit <= 0 or value <= 0:
            continue
        points = value * unit
        cap = _to_int(row.get("max_score"))
        total += min(points, cap) if cap > 0 else points
    return max(0, int(total))


# ---------------------------------------------------------------- 状态存储
class WeeklyChallengeStore(StateStore):
    """周挑战积分真相源；机制（锁/原子落盘/幂等/账本）全部继承 StateStore。

    文档结构：:

        {
          "version": 1,
          "periods": {
            "<期次>": {"scores": {"<sid>": <raw>}, "total": <raw 之和>,
                       "updated": <ts>}
          },
          "attempts": {"<期次>": {"<cs>:<formId>": {...}}},
          "idem": {}
        }
    """

    DOMAIN = DOMAIN

    def __init__(self, write_dir):
        super().__init__(write_dir)

    @staticmethod
    def _blank():
        return {"version": 1, "periods": {}, "attempts": {}, "idem": {}}

    @staticmethod
    def _normalize(raw):
        out = {"version": 1, "periods": {}, "attempts": {}, "idem": {}}
        if not isinstance(raw, dict):
            return out
        out["version"] = _to_int(raw.get("version"), 1) or 1
        for sec in ("periods", "attempts", "idem"):
            v = raw.get(sec)
            if isinstance(v, dict):
                out[sec] = {str(k): x for k, x in v.items()}
        return out

    @staticmethod
    def _restore_result(op, payload):
        p = dict(payload or {})
        p["replay"] = True
        p["changed"] = False
        return StateResult(**{k: v for k, v in p.items()
                              if k in StateResult.FIELDS})

    # ------------------------------------------------------------ 读
    def scores_of(self, period=None):
        """某期 `{sid: raw}`（int→int）；无数据返回 `{}`。"""
        doc = self._load()
        node = doc["periods"].get(str(period or current_period())) or {}
        scores = node.get("scores") if isinstance(node, dict) else None
        if not isinstance(scores, dict):
            return {}
        out = {}
        for sid, raw in scores.items():
            k, v = _to_int(sid), _to_int(raw)
            if k > 0 and v > 0:
                out[k] = v
        return out

    # ------------------------------------------------------------ 写
    def record_scores(self, raw_counts, *, period=None, source="",
                      reason="weekly_score"):
        """落一次结算包的原始次数。

        幂等键 = `期次 + scoreId + 原始次数`（整包组合），同一结算包重发直接
        replay、不重复计分；同一 sid 多次上报取**较大原始次数**（不回退历史
        最好成绩）。返回 ``StateResult``，无有效项返回 None（不写盘）。
        """
        period = str(period or current_period())
        raw = {}
        for sid, value in (raw_counts or {}).items():
            k, v = _to_int(sid), _to_int(value)
            if k > 0 and v > 0:
                raw[k] = v
        if not raw:
            return None
        digest = "|".join("%d=%d" % (k, raw[k]) for k in sorted(raw))
        idem_key = "score:%s:%s" % (period, digest)
        stamp = now()

        def mutate(doc):
            node = doc["periods"].get(period)
            if not isinstance(node, dict):
                node = {"scores": {}, "total": 0, "updated": 0}
                doc["periods"][period] = node
            scores = node.get("scores")
            if not isinstance(scores, dict):
                scores = {}
                node["scores"] = scores
            changed = False
            for sid, value in raw.items():
                prev = _to_int(scores.get(str(sid)))
                if value > prev:
                    scores[str(sid)] = value
                    changed = True
            if changed:
                node["total"] = sum(_to_int(x) for x in scores.values())
                node["updated"] = stamp
            return StateResult(
                key=period, value=node.get("total", 0), delta=len(raw),
                changed=changed, at=stamp, reason=reason, source=source,
                idem_key=idem_key, period=period, raw=raw)

        return self._commit("record_scores", idem_key, mutate)

    def record_attempt(self, form_id, *, cs=34004, period=None, source=""):
        """记一次挑战开局（33453/34004），幂等键 = 期次 + CS + formId。"""
        period = str(period or current_period())
        fid, cmd = _to_int(form_id), _to_int(cs)
        if fid <= 0 or cmd <= 0:
            return None
        idem_key = "attempt:%s:%d:%d" % (period, cmd, fid)
        stamp = now()

        def mutate(doc):
            node = doc["attempts"].get(period)
            if not isinstance(node, dict):
                node = {}
                doc["attempts"][period] = node
            slot = "%d:%d" % (cmd, fid)
            changed = slot not in node
            if changed:
                node[slot] = {"form_id": fid, "cs": cmd, "at": stamp}
            return StateResult(
                key=period, value=slot, changed=changed, at=stamp,
                reason="weekly_attempt", source=source, idem_key=idem_key,
                period=period, form_id=fid)

        return self._commit("record_attempt", idem_key, mutate)


# ---------------------------------------------------------------- 模块级入口
def record_scores_to(write_dir, raw_counts, source=""):
    """feature_config_gaps 调用的写点入口；write_dir 为空则降级不写。"""
    if not write_dir or not raw_counts:
        return None
    return WeeklyChallengeStore(write_dir).record_scores(raw_counts,
                                                          source=source)


def record_attempt_to(write_dir, form_id, cs=34004, source=""):
    """feature_config_gaps 调用的开局写点入口。"""
    if not write_dir or not form_id:
        return None
    return WeeklyChallengeStore(write_dir).record_attempt(form_id, cs=cs,
                                                           source=source)


# ---------------------------------------------------------------- 34003 回灌
def _patch_34003(msg, write_dir):
    """把当前期折算分写进**已解析**的 34003 消息；无数据/异常返回 False。

    proto 形状由 `REG.msg_class(REG.fq_of(34003))` 运行时解出（见模块 docstring）：
    `wc` 与 `wc.current` 用 `SetInParent()` 保证 singular 消息不被误删；
    `score2`（activity 榜）本域无真值，**不写**，保留基线 0。
    """
    try:
        store = WeeklyChallengeStore(write_dir)
        raw = store.scores_of(current_period())
        if not raw:
            return False
        total = fold_scores(raw)
        if total <= 0:
            return False
        if "wc" not in msg.DESCRIPTOR.fields_by_name:
            return False
        msg.wc.SetInParent()
        cur = msg.wc.current
        cur.SetInParent()
        cur.score = int(total)
        return True
    except Exception as e:
        print("[!] 周挑战 34003 详情装配失败（保留基线）: %s" % e)
        return False


def patch_34003_blobs(blobs, write_dir):
    """把 `[(sc, bytes)]` 里的 34003 帧就地回灌；任何异常原样返回，不崩。"""
    if not blobs or not write_dir:
        return blobs
    try:
        cls = REG.msg_class(REG.fq_of(SC_DETAIL))
        if cls is None:
            return blobs
        out = []
        for cmd, body in blobs:
            if int(cmd) == SC_DETAIL:
                m = cls()
                m.ParseFromString(body)
                if _patch_34003(m, write_dir):
                    body = m.SerializeToString()
            out.append((cmd, body))
        return out
    except Exception as e:
        print("[!] 周挑战 34003 blobs 回灌失败（保留原帧）: %s" % e)
        return blobs


def register_all(verbose=False):
    """占位：本域无 CS handler（写点挂在 feature_config_gaps），仅同步登记用。"""
    if verbose:
        print("[weekly] 周挑战积分域已就绪: DOMAIN=%s" % DOMAIN)
    return 0


if __name__ == "__main__":
    print("[*] 周挑战期次: %s" % current_period())
