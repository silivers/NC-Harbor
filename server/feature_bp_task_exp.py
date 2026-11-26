#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务提交 -> 战令经验（30233 / 30238 的副产物 33604）。

## 真值链（不编造映射）

1. `battlepass_type[passId].activeItemId` 是该战令的「活跃经验道具」：
   * 201..206 -> 15；1..71（含 24/64）-> 11；101/102 -> 1037。
2. 官服 33601 实采 `analysis/official_20261114/33601_down_0.json`：
   pass 204（activeItemId=15）`dailyQuests=[7819..7828]`，即这批任务
   与 activeItemId=15 的战令一一对应。
3. `task[7819..7828].rewardIds=[15] rewardNums=[180]`，所以每完成一条
   任务给对应战令 180 点经验（1 活跃道具 = 1 exp）。

「1 道具 = 1 exp」是**推断真值**（官服 exp 增长没有直接抓包），
与 `feature_bp_state.task_exp_per_active()` 同源，可在
`config.json -> battlepass.task_exp_per_active` 覆盖；设 0 即关闭。

## 为什么单独推 33604

客户端 `BattlePassNetworkCtrl:SC_BATTLEPASS_SyncDiff` ->
`AllBattlePassData:UpdateAllBattlePass(msg.update)` 是战令进度变化的
唯一增量入口。33604 的 `UpdateEntry` 与 33601 的 `BattlepassInfo`
**字段集合完全相同**，所以这里必须下发**完整条目**（taken/dailyQuests/
时间字段都要带），否则 `BattlePassData:__UpdateBattlePass` 会把本地
进度读成 nil/0，红点与奖励格当场错乱。

`weeklyNextExpiredTm` / `dailyQuestsNextExpiredTm` 强制未来化
（PITFALLS：客户端 `AddEventTimer(past)` 会 error）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
import feature_bp_state as BS                                # noqa: E402
from feature_restore import Response                         # noqa: E402
from nc_common import forever_tm                            # noqa: E402

STATE_FILE = "battlepass_task_exp"
SC_BP_SYNC = 33604


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _task(qid):
    try:
        row = (CFG.get("task") or {}).get(str(_int(qid))) or {}
        return row if isinstance(row, dict) else {}
    except Exception:
        return {}


def _active_item_of(pass_id):
    try:
        cfg = (CFG.get("battlepass_type") or {}).get(str(_int(pass_id))) or {}
        return _int(cfg.get("activeItemId"))
    except Exception:
        return 0


def _weekly_cap(pass_id):
    try:
        cfg = (CFG.get("battlepass_type") or {}).get(str(_int(pass_id))) or {}
        return _int(cfg.get("weekly_exp"))
    except Exception:
        return 0


def _open_pass_ids(ctx):
    """活动帧 actCat=1 的 actId；取不到时退回已落盘的战令（都曾是开放帧）。"""
    out = set()
    try:
        sec = ctx.shard.frame(33702) if ctx.shard is not None else None
    except Exception:
        sec = None

    def walk(o):
        if isinstance(o, dict):
            try:
                if _int(o.get("actCat")) == 1 and _int(o.get("actId")) > 0:
                    out.add(_int(o.get("actId")))
            except Exception:
                pass
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(sec)
    if out:
        return out
    try:
        raw = ctx.store.load(BS.STATE_FILE) if ctx.store is not None else {}
        return {_int(k) for k in (raw or {}) if _int(k) > 0}
    except Exception:
        return set()


def _base_info(ctx, pass_id):
    """33601 原始基线里该战令的完整 info（没有就空字典）。"""
    try:
        fr = ctx.shard.frame(33601) if ctx.shard is not None else None
        infos = (((fr or {}).get("data") or {}).get("infos") or {})
        v = infos.get(str(pass_id)) or infos.get(pass_id) or {}
        return dict(v) if isinstance(v, dict) else {}
    except Exception:
        return {}


def _claimed(ctx):
    d = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    return d if isinstance(d, dict) else {}


def _save_claimed(ctx, d):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, d)


def apply_quests(ctx, quest_ids):
    """给已提交的战令任务加经验；返回需要下发的 33604 应答帧列表。

    只对 **首次提交** 的任务生效（调用方 story_handler 传 fresh_q），
    另有一层 write/battlepass_task_exp.json 幂等，避免账号状态回滚后重复加。
    """
    quest_ids = [_int(q) for q in (quest_ids or []) if _int(q) > 0]
    if not quest_ids or ctx.store is None:
        return []

    opened = _open_pass_ids(ctx)
    per = BS.task_exp_per_active()
    if per <= 0 or not opened:
        return []

    # quest -> {pass_id: exp}：只有 task 奖励里含该战令 activeItemId 才算
    gains = {}
    for qid in quest_ids:
        row = _task(qid)
        ids = [_int(x) for x in (row.get("rewardIds") or [])]
        nums = [_int(x) for x in (row.get("rewardNums") or [])]
        for i, iid in enumerate(ids):
            if iid <= 0:
                continue
            num = nums[i] if i < len(nums) else 0
            if num <= 0:
                continue
            for pid in opened:
                if _active_item_of(pid) == iid:
                    gains[pid] = gains.get(pid, 0) + num * per

    if not gains:
        return []

    claimed = _claimed(ctx)
    # 幂等必须按 (pass, quest) 记：同一个任务可同时给 201..206 六个战令经验，
    # 若只按 quest 记，先处理的战令会把后五个一起"吃掉"。
    seen = claimed.setdefault("quests", {})
    state = BS.BPState(ctx.store)
    changed = {}
    for pid, amount in sorted(gains.items()):
        pid_seen = seen.setdefault(str(pid), {})
        qids = [q for q in quest_ids
                if _active_item_of(pid) in
                [_int(x) for x in (_task(q).get("rewardIds") or [])]]
        if any(str(q) in pid_seen for q in qids):
            continue
        result = state.add_exp(pid, amount)  # 内部先算后写并落盘
        if result is None:
            continue
        e = state.get(pid)
        cap = _weekly_cap(pid)
        weekly = _int(e.get("weeklyExp")) + amount
        e["weeklyExp"] = min(weekly, cap) if cap > 0 else weekly
        state.save()
        for q in qids:
            pid_seen[str(q)] = {"exp": amount}
        changed[pid] = (e, result)
    if not changed:
        return []
    _save_claimed(ctx, claimed)

    ft = forever_tm()

    def fill(m):
        for pid, (e, _result) in changed.items():
            info = dict(_base_info(ctx, pid))
            # 落盘进度覆盖基线（完整条目，不能只发 lv/exp）
            info.update({
                "id": pid,
                "lv": e["lv"],
                "exp": e["exp"],
                "unlockSenior": bool(e["unlockSenior"]),
                "unlockUltimate": bool(e["unlockUltimate"]),
                "taken": e["taken"],
                "weeklyExp": e["weeklyExp"],
                "dailyQuests": e["dailyQuests"],
            })
            info["weeklyNextExpiredTm"] = ft
            info["dailyQuestsNextExpiredTm"] = ft
            if not info.get("startTm"):
                info["startTm"] = ft
            from google.protobuf import json_format
            json_format.ParseDict(info, m.update[pid],
                                  ignore_unknown_fields=True)

    raw, _ = Response.build(SC_BP_SYNC, fill=fill)
    if raw is None:
        ctx.log("[战令] 33604 增量通知构造失败（经验已落盘，客户端本次不刷新）")
        return []
    ctx.log("[战令] 任务 %s -> %s 经验 %s" %
            (quest_ids, {k: v[1] for k, v in changed.items()}, gains))
    return [ctx.emit(SC_BP_SYNC, raw, "battlepass_task_exp")]


def _selftest():
    import json
    import shutil
    import tempfile
    from feature_restore import FeatureStore

    ok = bad = 0

    def chk(name, cond, detail=""):
        nonlocal ok, bad
        if cond:
            ok += 1
            print("  [OK] %s %s" % (name, detail))
        else:
            bad += 1
            print("  [FAIL] %s %s" % (name, detail))

    print("[1] 真值映射")
    chk("activeItemId(204)=15", _active_item_of(204) == 15,
        str(_active_item_of(204)))
    chk("activeItemId(64)=11", _active_item_of(64) == 11,
        str(_active_item_of(64)))
    chk("task 7819 奖励 item15×180",
        _task(7819).get("rewardIds") == [15] and
        _task(7819).get("rewardNums") == [180])

    class _Shard:
        def frame(self, cmd):
            if cmd == 33702:
                return {"acts": [{"actCat": 1, "actId": 204},
                                 {"actCat": 1, "actId": 24},
                                 {"actCat": 2, "actId": 999}]}
            if cmd == 33601:
                return {"data": {"infos": {"204": {
                    "id": 204, "lv": 1, "exp": 0,
                    "weeklyNextExpiredTm": 1700000000}}}}
            return None

    class _Ctx:
        def __init__(self, store):
            self.store = store
            self.shard = _Shard()
            self.emitted = []

        def emit(self, cmd, raw, tag):
            self.emitted.append((cmd, raw, tag))
            return (cmd, raw, tag)

        def log(self, s):
            print("    " + s)

    print("[2] 经验入账 + 完整 33604")
    td = tempfile.mkdtemp(prefix="bp_task_exp_")
    try:
        st = FeatureStore(td)
        ctx = _Ctx(st)
        out = apply_quests(ctx, [7819])
        chk("产出 33604", len(out) == 1 and ctx.emitted[0][0] == 33604)
        e = BS.BPState(st).get(204)
        # 每级 100 exp：180 = 升 1 级余 80
        chk("204 加 180exp 后 lv=2/exp=80",
            e and e["exp"] == 80 and e["lv"] == 2,
            str(e and (e["lv"], e["exp"])))
        if out:
            m = __import__("nc_registry").REG.msg_class_by_cmd(33604)()
            m.ParseFromString(out[0][1])
            u = m.update.get(204)
            chk("33604 带 204 完整条目", u is not None)
            if u:
                chk("33604 exp/lv 一致", u.exp == 80 and u.lv == 2,
                    str((u.lv, u.exp)))
                import time as _time
                chk("33604 时间未来化",
                    u.weeklyNextExpiredTm > int(_time.time()),
                    str(u.weeklyNextExpiredTm))
                chk("33604 带 taken 合法", hasattr(u, "taken"))
        # 幂等
        before = BS.BPState(st).get(204)["exp"]
        apply_quests(ctx, [7819])
        chk("重复提交不再加经验",
            BS.BPState(st).get(204)["exp"] == before)
        # 冷启回读
        chk("回读保持", BS.BPState(FeatureStore(td)).get(204)["exp"] == 80)
        # 无匹配任务不产帧
        ctx2 = _Ctx(FeatureStore(tempfile.mkdtemp(prefix="bp_task_exp2_")))
        chk("非战令任务不产帧", apply_quests(ctx2, [1]) == [])
    finally:
        shutil.rmtree(td, ignore_errors=True)

    print("-" * 52)
    print("%s  %d 通过 / %d 失败" % ("PASS" if bad == 0 else "FAIL", ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(_selftest())
