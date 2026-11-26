#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 账号进度的**显式本地入口**（成就 / 等级经验 / 解锁）。

为什么需要它：官服抓包对这三块没采到真值，协议里也**没有**
玩家升级、成就完成度上报、渐进解锁的 CS。没有客户端入口，等级和解锁
就永远只是静态基线。本 CLI 把「显式设置账号状态」变成一条可审计的
正规入口 —— 每次写入都过 ``FeatureStore.save()``，自动进 ``ledger.jsonl``。

⚠️ 它不是「官方规则模拟器」：不自动加经验、不自动升级、不推断成就完成度。
所有值都必须由操作者明确给出。

用法：
  python nc.py progress show                          # 当前激活账号
  python nc.py progress show --account X --json
  python nc.py progress set-level --lv 42 --exp 1234
  python nc.py progress mark-finished --ids 2050,2051
  python nc.py progress unlock --category heroes --ids 1001,1002 --mode progressive
  python nc.py progress unlock --mode all             # 恢复全解锁注入（默认）
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402

SERVER = nc_bootstrap.SERVER
_sys.path.insert(0, SERVER)
import account_progress as AP  # noqa: E402
from feature_restore import FeatureStore  # noqa: E402

SAVES = os.path.join(SERVER, "state", "saves")


def _active():
    try:
        d = json.load(open(os.path.join(SAVES, "profiles.json"), encoding="utf-8"))
        return d.get("active") or "default"
    except (OSError, ValueError):
        return "default"


def _ids(s):
    if not s:
        return []
    return [x.strip() for x in str(s).split(",") if x.strip()]


def main():
    ap = argparse.ArgumentParser(prog="progress", add_help=True)
    ap.add_argument("--account", default=None, help="账号 id；缺省 = 当前激活账号")
    sub = ap.add_subparsers(dest="action", required=True)

    p_show = sub.add_parser("show", help="查看账号进度状态")
    p_show.add_argument("--json", action="store_true", help="原样 JSON 输出")

    p_lv = sub.add_parser("set-level", help="显式设置玩家等级/经验覆盖值")
    p_lv.add_argument("--lv", type=int, default=None)
    p_lv.add_argument("--exp", type=int, default=None)
    p_lv.add_argument("--source", default="cli", help="来源标记（写入账本）")

    p_fin = sub.add_parser("mark-finished", help="显式登记已完成成就 id")
    p_fin.add_argument("--ids", required=True, help="逗号分隔的成就 id")

    p_un = sub.add_parser("unlock", help="记录解锁集合 / 切换模式")
    p_un.add_argument("--category", default=None,
                      choices=sorted(AP.UNLOCK_MAPS),
                      help="heroes/skins/stories/functions")
    p_un.add_argument("--ids", default=None, help="逗号分隔的 id；空集合=不裁剪")
    p_un.add_argument("--mode", default=None, choices=["all", "progressive"])

    a = ap.parse_args()
    acc = a.account or _active()
    wd = os.path.join(SAVES, acc, "write")
    store = FeatureStore(wd)

    if a.action == "show":
        st = AP.load(store)
        # 统一进度真相（truth-ownership-migration）：progress.json 是关卡/主线/
        # 成就已领的权威视图；旧 account_progress 状态只是发奖幂等桶。2026-11-22
        # 之前 show 只读旧桶，显示「成就 0」而 30502 已回灌 10 条，属口径错误。
        try:
            from progress_store import ProgressStore
            ps = ProgressStore(wd)
            counters = ps.counters()
            claimed = ps.claimed()
        except Exception:
            counters, claimed = {}, {}
        # 成就已领取并集口径（含 progress.json），与 30502 回灌一致
        claimed_levels = AP.claimed_levels(store)

        def _prefix_count(bucket):
            out = {}
            for k in bucket:
                p = str(k).split(":", 1)[0]
                out[p] = out.get(p, 0) + 1
            return out

        if a.json:
            print(json.dumps({
                "account": acc,
                "state": st,
                "progress": {
                    "counters": counters,
                    "claimed": claimed,
                    "counter_prefix": _prefix_count(counters),
                    "claimed_prefix": _prefix_count(claimed),
                },
                "achievement_levels_union": sorted(
                    claimed_levels, key=lambda x: int(x)),
            }, ensure_ascii=False, indent=1))
        else:
            ach = st["achievement"]
            un = st["unlock"]
            print("[progress] 账号 %s · 写盘目录 %s" % (acc, wd))
            print("  [统一进度真相 progress.json]")
            print("    counters %d：%s" % (
                len(counters), " ".join("%s=%d" % (k, v)
                                        for k, v in sorted(_prefix_count(counters).items()))
                or "（空）"))
            print("    claimed  %d：%s" % (
                len(claimed), " ".join("%s=%d" % (k, v)
                                       for k, v in sorted(_prefix_count(claimed).items()))
                or "（空）"))
            print("  [发奖幂等桶 account_progress.json（兼容镜像）]")
            print("    成就：已领等级 %d（并集口径） / 已完成记录 %d"
                  % (len(claimed_levels), len(ach["finished"])))
            print("  等级：%s" % (st["player"] or "未设置（沿用静态基线）"))
            print("  解锁：mode=%s · %s"
                  % (un["mode"], " ".join("%s=%d" % (k, len(un[k]))
                                          for k in AP.UNLOCK_MAPS)))
            print("  口径：progress.json = 关卡/主线/成就已领的权威视图；"
                  "account_progress.json 仅发奖幂等。空状态=不覆盖基线，不模拟官方规则。")
        return 0

    if a.action == "set-level":
        if a.lv is None and a.exp is None:
            print("[!] 至少给一个 --lv 或 --exp")
            return 2
        st, changed = AP.set_player(store, lv=a.lv, exp=a.exp, source=a.source)
        print("[progress] %s 等级状态%s：%s"
              % (acc, "已更新" if changed else "无变化", st["player"]))
        return 0

    if a.action == "mark-finished":
        fresh = AP.mark_finished(store, _ids(a.ids))
        print("[progress] %s 新增完成记录 %d 条：%s" % (acc, len(fresh), fresh))
        return 0

    if a.action == "unlock":
        if a.category is None and a.mode is None:
            print("[!] 至少给一个 --category 或 --mode")
            return 2
        st, changed = AP.set_unlock(
            store, a.category,
            ids=_ids(a.ids) if a.ids is not None else None,
            mode=a.mode)
        print("[progress] %s 解锁状态%s：mode=%s %s"
              % (acc, "已更新" if changed else "无变化", st["unlock"]["mode"],
                 " ".join("%s=%d" % (k, len(st["unlock"][k]))
                          for k in AP.UNLOCK_MAPS)))
        return 0
    return 2


if __name__ == "__main__":
    _sys.exit(main())
