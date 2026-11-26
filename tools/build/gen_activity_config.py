#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 activity_cs_map.json —— 活动玩法「通用应答映射」的离线快照。

为什么需要这一步
----------------
`FEATURE_GAPS.md` 附录 J 的结论是：活动玩法 80+ 条 CS 全部只回 proto 空消息，
不落盘、不登记、不可审计。`analysis/proto/cmdmap.csv` 里其实已经把每条 CS 与
它配对的 SC 列全了（165 条活动相关 CS），但 `analysis/` 在 .gitignore 里，
运行时直接读会在换机器/清缓存后静默退化。所以把最小必要的映射固化成
仓库内 JSON，运行时只读 `activity_cs_map.json`。

诚实边界
--------
本表只提供「CS -> 合法 SC 应答」的形状，**不声称还原官方玩法数值**。
官方活动产出、概率、任务链、奖励表都未还原（BOUNDARIES.md）。
`activity_handler.py` 用它给每条活动 CS 一个 ret=0 的应答 + 账号级动作落盘，
后续要逐个还原玩法，只需把该 CS 从表里移出、注册专用 Feature 即可。

用法：
    py -3.13 gen_activity_config.py            # 写 server/activity_cs_map.json
    py -3.13 gen_activity_config.py --print    # 只打印统计，不落盘
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import csv
import hashlib
import json
import os
import sys
import time

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.abspath(os.path.join(HERE, ".."))
CMDMAP = os.path.join(ROOT, "analysis", "proto", "cmdmap.csv")
OUT = os.path.join(HERE, "activity_cs_map.json")

# cmdmap.enum_name 里活动家族的关键词。刻意不放 LOTTERY / HERO / QUEST 等，
# 那些域已有专用 handler（或不属于「活动」）。
KEYWORDS = ("ACTIVITY", "Activity", "SIGNACTIVITY", "WARCHESS", "WarChess")

# 已有专用实现、绝不能被通用兜底覆盖的 CS。
# 依据：feature_p3_sign.py / feature_p3_friend.py / story_handler.py /
#       feature_p2.py / archive_handler.py / lottery_handler.py / nc_handlers.py
RESERVED_CS = frozenset({
    # 活动主表 / 详情 / 微信（nc_handlers.py 专用分支）
    33701, 33706, 33741, 33742, 33745,
    # 签到（feature_p3_sign.py）
    34051, 34053,
    # 好友 / 助战（feature_p3_friend.py）
    34701, 34703, 34705, 34707, 34713, 34715, 34724,
    34751, 34753, 34755, 34757,
    # E4 支线剧情（story_handler.py）
    26418, 29008, 30027, 37056,
    # 档案室 / 人形档案（archive_handler.py）
    29400, 35409, 35411, 35419, 35421,
    # 卡牌（feature_p2.py）
    29300, 29304, 29318,
    # 抽卡详情（lottery_handler.py）
    30058, 30059,
    # 剧情结算（story_handler.py）
    31021, 31023, 30233, 30238,
})


def _load_cmdmap():
    with open(CMDMAP, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def build_pairs():
    rows = _load_cmdmap()
    # cmd_id -> fq_type，用来确认配对 SC 是 proto_csmsg.SC_* 消息
    fq = {}
    for r in rows:
        try:
            fq[int(r["cmd_id"])] = r.get("fq_type") or ""
        except (TypeError, ValueError):
            continue
    out = []
    seen = set()
    for r in rows:
        if r.get("direction") != "CS":
            continue
        name = r.get("enum_name") or ""
        if not any(k in name for k in KEYWORDS):
            continue
        try:
            cs = int(r["cmd_id"])
            sc = int(r.get("paired_sc") or 0)
        except (TypeError, ValueError):
            continue
        if not sc or cs in RESERVED_CS or cs in seen:
            continue
        sc_fq = fq.get(sc, "")
        if not sc_fq.startswith("proto_csmsg.SC"):
            continue
        seen.add(cs)
        out.append({"cs": cs, "sc": sc, "name": name,
                    "sc_name": sc_fq.split(".")[-1]})
    out.sort(key=lambda x: x["cs"])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成活动玩法通用应答映射")
    ap.add_argument("--print", action="store_true", help="只打印统计")
    a = ap.parse_args(argv)
    pairs = build_pairs()
    payload = {
        "_meta": {
            "source": "analysis/proto/cmdmap.csv",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "cs_count": len(pairs),
            "keywords": list(KEYWORDS),
            "reserved_count": len(RESERVED_CS),
            "note": "只提供 CS->SC 形状，不还原官方玩法数值",
        },
        "pairs": pairs,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    payload["_meta"]["sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    if a.print:
        print("[*] 活动玩法通用应答映射：%d 条 CS（排除专用 %d 条）" %
              (len(pairs), len(RESERVED_CS)))
        for p in pairs[:12]:
            print("    %-6d -> %-6d %s" % (p["cs"], p["sc"], p["name"]))
        print("    ...")
        return 0
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("[*] 已写入 %s（%d 条 CS）" % (OUT, len(pairs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
