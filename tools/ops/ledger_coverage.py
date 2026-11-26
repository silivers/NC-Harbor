#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本覆盖率度量 —— 回答「有多少请求真的留下了可追溯痕迹」。

背景（2026-11-19）：真机 16,449 次请求，账本只有 278 行（1.7%）；其中 1,189 次
真的给客户端下发了资源变动（下行 diff_flags 含 16=RESOURCE），账本里只有 15 条
``resource_item``。原因是余额存在第二条写路径，绕过 ``live.add_items``。

改造后（ledger.end_scope 收尾三步）：每个请求都有一行 ``kind=request``，
余额变动如果没被规范路径记账，会由 ``reconcile_scope`` 补记 ``via=reconcile``。
本工具就是这两件事的度量口径：

两种读数必须一起看：
  coverage      = 有 request 行的请求 / 全部请求（目标 100%）
  resource_hit  = 有 resource_item|currency 的请求 / 有 request 且 res>0 的请求
  reconcile_sh  = 补记条数 / 全部资源条数（越高说明旁路越多，是重构待办）
  dup_ratio     = 「同一键 + 同一 before→after」重复出现的条数 / 全部资源条数

**分母对不代表分子对**：2026-11-19 出现过 coverage=100% 但 dup_ratio=99.8%
的情况（出口对账读错快照键名，把盘上已有的余额全当成本请求新发放，
表现为同一物品在 88 个请求里都是 0→40，见 PITFALLS BP）。
dup_ratio 高就是账本在说假话，必须当故障处理。

用法：
  python nc.py ledger coverage              # 当前账号
  python nc.py ledger coverage --account all
  python nc.py ledger coverage --json
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import collections
import json
import os
import sys
import time as _time

# 近期窗口：只用最近 N 条资源账目算重复率。历史噪声是 append-only 改不掉的，
# 要判断「现在还在不在犯」得看窗口内，而不是看总量。
RECENT = 500

# 「写类拒回放」的时间窗口（小时）。账本是 append-only 的，修好之后旧记录
# 永远留在文件里；不计窗口的话，这个指标会把「已修复」永久报成「仍存在」
# （2026-11-21 BUG-06：报的是 4 小时前 35103 那 2 条，而 35103 早已补了真 handler）。
REPLAY_WINDOW_H = 24

STATE = os.path.join(nc_bootstrap.SERVER, "state")
SAVES = os.path.join(STATE, "saves")

# 本次「激活账号」是怎么定下来的：active（真源命中）/ fallback（兜底枚举）
_HOW = "active"

# 缺口豁免的单一真源在 server/ledger.py（record_gap 落盘时用它决定写不写）。
_sys.path.insert(0, nc_bootstrap.SERVER)
try:
    from ledger import is_benign_gap as _is_benign
except Exception:
    def _is_benign(label):
        return False


def _accounts(which="active"):
    """枚举有 write/ 的账号目录；which=all 时含 default 与遗留全局目录。"""
    out = []
    if which == "all":
        if os.path.isdir(SAVES):
            for d in sorted(os.listdir(SAVES)):
                w = os.path.join(SAVES, d, "write")
                if os.path.isdir(w):
                    out.append((d, w))
        legacy = os.path.join(STATE, "write")
        if os.path.isdir(legacy):
            out.append(("(legacy-global)", legacy))
        return out
    # 激活账号只有一处真源：state_journal.active_account_id()
    # （config.active_account > state/accounts.json 的 active > default）。
    # 这里以前读 state/active_account 这个**没有任何代码会写**的文件，于是
    # 永远走「最近写过的账号」兜底 —— 多账号时等于随机审计一个账号，
    # 而告警文案把结构性沉默说成「可能就是 default」，误导排查方向。
    try:
        import nc_bootstrap as _nb
        _sys.path.insert(0, _nb.SERVER)
        from state_journal import active_account_id
        v = (active_account_id() or "").strip()
        if v == "default":
            v = ""          # default 不参与「激活账号」判定，交给兜底/告警
    except Exception:
        v = ""
    if v and os.path.isdir(os.path.join(SAVES, v, "write")):
        return [(v, os.path.join(SAVES, v, "write"))]
    # 兜底：最近写过的账号
    global _HOW
    _HOW = "fallback"
    cands = [d for d in (os.listdir(SAVES) if os.path.isdir(SAVES) else [])
             if os.path.isdir(os.path.join(SAVES, d, "write"))]
    if not cands:
        return []
    cands.sort(key=lambda d: os.path.getmtime(os.path.join(SAVES, d, "write")),
               reverse=True)
    return [(cands[0], os.path.join(SAVES, cands[0], "write"))]


def scan(write_dir, since_ts=None):
    """统计一个 write/ 目录的账本构成。

    ``since_ts``（epoch 秒）只影响 **replay_blocked** 的口径：
    ``replay_blocked`` 是历史累计，``replay_recent`` 才是「窗口内还在发生」，
    报告与告警只看后者。其余指标本来就是 append-only 的累计口径。
    """
    st = {"requests": 0, "req_ok": 0, "req_fail": 0,
          "resource": 0, "reconcile": 0, "state_change": 0,
          "res_bearing_req": 0, "res_bearing_ledgered": 0,
          "kinds": collections.Counter(), "gaps": 0, "dup": 0,
          "recent": 0, "recent_dup": 0,
          # 写类被拒绝回放的次数（缺口 4 的一条判据：不该有本该成功的写类）
          # replay_blocked=历史累计（只为可追溯）；replay_recent=窗口内（告警依据）
          "replay_blocked": 0, "replay_recent": 0, "replay_undated": 0,
          "replay_cmds": collections.Counter(),
          "replay_recent_cmds": collections.Counter()}
    seen = collections.Counter()
    window = collections.deque(maxlen=RECENT)
    win_seen = collections.Counter()
    win_dup = 0
    lp = os.path.join(write_dir, "ledger.jsonl")
    if os.path.exists(lp):
        with open(lp, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                kind = r.get("kind") or "?"
                st["kinds"][kind] += 1
                if kind == "request":
                    st["requests"] += 1
                    if r.get("ok") is False:
                        st["req_fail"] += 1
                    else:
                        st["req_ok"] += 1
                    if int(r.get("res") or 0) > 0:
                        st["res_bearing_req"] += 1
                        st["res_bearing_ledgered"] += 1
                elif kind in ("resource_item", "resource_currency"):
                    st["resource"] += 1
                    if r.get("via") == "reconcile":
                        st["reconcile"] += 1
                    # 同一键 + 同一 before→after 出现多次 = 重复记（幽灵发放）。
                    # 正常账本里同键的 before/after 应该首尾相衔，不会原地重复。
                    key = (r.get("item") or r.get("currency"),
                           r.get("before"), r.get("after"))
                    seen[key] += 1
                    if seen[key] > 1:
                        st["dup"] += 1
                    # 滑动窗口：维护「当前窗口内重复图元个数」的增量值。
                    # 出窗时若该键在窗内仍有副本（计数减完仍 >0），才算少了一个重复。
                    if len(window) == window.maxlen:
                        ev = window[0]
                        win_seen[ev] -= 1
                        if win_seen[ev] > 0:
                            win_dup -= 1
                        else:
                            del win_seen[ev]
                    window.append(key)
                    win_seen[key] += 1
                    if win_seen[key] > 1:
                        win_dup += 1
                    st["recent"] = len(window)
                    st["recent_dup"] = win_dup
                elif kind == "state_change":
                    st["state_change"] += 1
                elif kind == "replay_blocked":
                    st["replay_blocked"] += 1
                    key = "%s %s" % (r.get("cmd"), r.get("name") or "")
                    st["replay_cmds"][key] += 1
                    ts = r.get("ts")
                    try:
                        ts = float(ts)
                    except (TypeError, ValueError):
                        ts = None
                    if ts is None:
                        # 没有 ts 的老记录不敢当「正在发生」，单列出来由人判断
                        st["replay_undated"] += 1
                    elif since_ts is None or ts >= since_ts:
                        st["replay_recent"] += 1
                        st["replay_recent_cmds"][key] += 1
                        st.setdefault("replay_recent_items", []).append(
                            {"cmd": r.get("cmd"), "name": r.get("name") or ""})
    gp = os.path.join(write_dir, "ledger_gaps.jsonl")
    if os.path.exists(gp):
        # 只数「真实缺口」：布局类写盘已在 server/ledger.py 的
        # BENIGN_WRITE_CMDS 里豁免（record_gap 不再落这类行，历史行也不算）。
        # 这里若照旧数原始行数，两个工具会对同一份账本给出两个缺口数。
        with open(gp, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    label = (json.loads(line) or {}).get("label")
                except ValueError:
                    st["gaps"] += 1
                    continue
                if not _is_benign(label):
                    st["gaps"] += 1
    return st


def _pct(a, b):
    return (100.0 * a / b) if b else 0.0


def _handled_sets():
    """返回 ``(CS 集合, SC 集合)``：现在**有专属处理层**的命令。

    为什么要两套号：`replay_blocked` 记的是 **CS** 号，而整页构造层
    `page_handlers.PAGES` 是**按 SC 登记**的（CS 35101 -> SC 35102）。
    只查一套就会漏判，把「早已修好」的继续报成「仍存在」—— 正是 BUG-06 的症状。

    * CS 侧：`feature_restore.REGISTRY`（启动时 `register_all()` 填充，346 条，0.12s）
    * SC 侧：`page_handlers.PAGES`

    查不到就返回空集 —— 全部按「未接管」告警。这个指标的失效方向必须是「吵」，
    不能是「静默」。
    """
    cs_set, sc_set = set(), set()
    if nc_bootstrap.SERVER not in sys.path:
        sys.path.insert(0, nc_bootstrap.SERVER)
    try:
        import feature_handlers
        feature_handlers.register_all()
        from feature_restore import REGISTRY
        cs_set |= {int(k) for k in REGISTRY._by_cs.keys()}
    except Exception:
        pass
    try:
        import page_handlers
        sc_set |= {int(k) for k in page_handlers.PAGES.keys()}
    except Exception:
        pass
    try:
        # 写类 handler 的真源是 `WriteHandlers.TABLE`（27 条 CS -> 方法名），
        # 不是模块级属性 —— 曾经写 `write_handlers.REGISTRY` 拿到 None，
        # 于是所有写类都被判成「未接管」，告警照样假红。
        from write_handlers import WriteHandlers
        cs_set |= {int(k) for k in WriteHandlers.TABLE.keys()}
    except Exception:
        pass
    try:
        # 活动领奖引擎的 CLAIMS（activity_claim.CLAIMS 是 cs -> (...)，接在
        # feature REGISTRY 之外单独登记的一份）
        from activity_claim import CLAIMS
        cs_set |= {int(k) for k in CLAIMS.keys()}
    except Exception:
        pass
    return cs_set, sc_set


def _sc_of(cs):
    try:
        from nc_registry import REG
        sc = REG.pair_sc(int(cs))
        return int(sc) if sc else 0
    except Exception:
        return 0


def _short(name):
    return (name or "").rsplit(".", 1)[-1]


def main(argv=None):
    ap = argparse.ArgumentParser(description="账本覆盖率度量")
    ap.add_argument("--account", default="active",
                    help="active（当前账号）| all（含 default 与遗留全局目录）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--replay-since", type=float, default=REPLAY_WINDOW_H,
                    metavar="HOURS",
                    help="「写类拒回放」只统计最近 N 小时（默认 %d；0 = 全量累计）"
                         % REPLAY_WINDOW_H)
    a = ap.parse_args(argv)

    window_h = a.replay_since
    since_ts = None if not window_h else (_time.time() - window_h * 3600.0)

    rows = []
    for name, wd in _accounts(a.account):
        st = scan(wd, since_ts=since_ts)
        st["account"] = name
        st["dir"] = wd
        st["replay_window_h"] = window_h
        rows.append(st)

    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0 if rows else 1

    if not rows:
        print("[!] 没找到任何账号的 write/ 目录")
        return 1

    tot = collections.Counter()
    for st in rows:
        for k in ("requests", "req_ok", "req_fail", "resource", "reconcile",
                  "state_change", "res_bearing_req", "gaps", "dup",
                  "replay_blocked", "replay_recent", "replay_undated"):
            tot[k] += st[k]

    print("=== 账本覆盖率 ===")
    if a.account == "active" and _HOW == "fallback":
        print("[!] 激活账号未确定（config.active_account 与 accounts.json 的 "
              "active 都为空）：本次按「最近写过的账号」兜底。"
              "命中 selfcheck/default 说明还有脚本没传 write_base")
    for st in rows:
        print("\n[%s]" % st["account"])
        print("  目录            %s" % st["dir"])
        print("  请求留痕        %d 条 request（ok %d / fail %d）"
              % (st["requests"], st["req_ok"], st["req_fail"]))
        print("  资源账目        %d 条（其中 reconcile 补记 %d，占 %.1f%%）"
              % (st["resource"], st["reconcile"],
                 _pct(st["reconcile"], st["resource"])))
        print("  状态变更        %d 条" % st["state_change"])
        print("  重复记          %d 条（同键同 before→after，占 %.1f%%；"
              ">5%% 说明账本在说假话）"
              % (st["dup"], _pct(st["dup"], st["resource"])))
        if st["recent"]:
            win = min(st["recent"], RECENT)
            print("  近 %d 条重复     %d 条（%.1f%%；这一段才是当前健康状况）"
                  % (win, st["recent_dup"], _pct(st["recent_dup"], win)))
        print("  未记账缺口      %d 条" % st["gaps"])
        if st["replay_blocked"]:
            win_lbl = ("近 %gh" % st.get("replay_window_h", 0)
                       if st.get("replay_window_h") else "全量累计")
            handled_cs, handled_sc = _handled_sets()
            live_bad = collections.Counter()
            residual = collections.Counter()
            for it in (st.get("replay_recent_items") or []):
                try:
                    c = int(it.get("cmd"))
                except (TypeError, ValueError):
                    c = -1
                key = "%s %s" % (it.get("cmd"), _short(it.get("name")))
                taken = c in handled_cs or _sc_of(c) in handled_sc
                (residual if taken else live_bad)[key] += 1
            st["replay_live_bad"] = sum(live_bad.values())
            if live_bad:
                top = ", ".join("%s×%d" % (k.strip(), v)
                                for k, v in live_bad.most_common(4))
                print("  写类拒回放      %d 条（%s：%s）"
                      "  ← 本该走 handler 的写类不该出现在这里"
                      % (sum(live_bad.values()), win_lbl, top))
            if residual:
                top = ", ".join("%s×%d [已接管]" % (k.strip(), v)
                                for k, v in residual.most_common(4))
                print("  写类拒回放(残留) %d 条（%s：%s）"
                      "  ← 该 SC 现在已有专属构造层，历史行无需处理"
                      % (sum(residual.values()), win_lbl, top))
            if not live_bad and not residual:
                hist = ", ".join("%s×%d" % (k.strip(), v)
                                 for k, v in st["replay_cmds"].most_common(4))
                note = "，另有 %d 条无时间戳" % st["replay_undated"] \
                    if st["replay_undated"] else ""
                print("  写类拒回放      0 条（%s内）；历史残留 %d 条（%s%s）"
                      "  ← 已不在发生，append-only 账本改不掉旧行"
                      % (win_lbl, st["replay_blocked"], hist, note))
        if st["res_bearing_req"]:
            print("  带资源请求命中  %d/%d (%.1f%%)"
                  % (st["res_bearing_ledgered"], st["res_bearing_req"],
                     _pct(st["res_bearing_ledgered"], st["res_bearing_req"])))

    print("\n=== 合计 ===")
    print("  请求留痕 %d 条；资源账目 %d 条（reconcile %d / 重复记 %d）；缺口 %d 条"
          % (tot["requests"], tot["resource"], tot["reconcile"], tot["dup"],
             tot["gaps"]))
    n_live = sum(st.get("replay_live_bad", 0) for st in rows)
    tot_win = ("近 %gh" % window_h) if window_h else "全量累计"
    if n_live:
        print("  写类拒回放 %d 条（%s，且该 CS 现在**仍无**专属处理层）"
              "—— 判据：这些 CS 里不该有本应由 handler 处理的写类"
              % (n_live, tot_win))
    elif tot["replay_blocked"]:
        print("  写类拒回放 0 条（%s内未接管为 0）；历史残留 %d 条 —— 已不在发生"
              % (tot_win, tot["replay_blocked"]))
    if tot["resource"] and _pct(tot["dup"], tot["resource"]) > 5.0:
        print("  ⚠ 重复记占比 %.1f%% —— 出口对账很可能拿错了 before（见 PITFALLS BP）"
              % _pct(tot["dup"], tot["resource"]))
    if len(rows) > 1:
        print("  ⚠ 存在多个账本目录：%s" % ", ".join(r["account"] for r in rows))
        print("    改造前（2026-11-19）真机的资源记录落在 (legacy-global)，"
              "而状态变更落在 default —— 同一个请求被劈成两处。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
