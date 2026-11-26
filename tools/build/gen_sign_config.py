#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 sign_activity.json（签到活动 + 每日奖励快照）。

数据来源：
- `analysis/decompiled/configs/LuaConfigs.sign_activity.lua`
  （22 个签到活动 id / 名称 / order / sign_type 等）
- `analysis/decompiled/configs/LuaConfigs.sign_activity_award.lua`
  （按活动 id 分组，每天一条 `award = "itemId=count|itemId=count"`）

⚠️ 第二个文件在**原始发行包里是 xLua 定制的 Lua 5.3 字节码**
（`\x1bLua` + 32 字节定制头），unluac 直解报 "non-standard lua format: 1"。
本脚本在 `.lua` 缺失时，自动调用项目自带的 `analysis/lua53_decompile.py`
（它会把定制头规范化成标准 33 字节头再喂 unluac），反编译到临时目录后再解析。

用法：
    python gen_sign_config.py                 # 写 server/sign_activity.json
    python gen_sign_config.py --print         # 只打印不落盘
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import re
import struct
import sys
import json
import argparse

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ANALYSIS = os.path.join(os.path.dirname(HERE), "analysis")
CONFIGS = os.path.join(ANALYSIS, "decompiled", "configs")
EXTRACTED = os.path.join(ANALYSIS, "extracted", "configs")

SIGN_ACT_LUA = os.path.join(CONFIGS, "LuaConfigs.sign_activity.lua")
SIGN_AWARD_LUA = os.path.join(CONFIGS, "LuaConfigs.sign_activity_award.lua")
SIGN_AWARD_BIN = os.path.join(EXTRACTED, "LuaConfigs.sign_activity_award.lua")
OUT = os.path.join(HERE, "sign_activity.json")


# ---------------------------------------------------------------- 字节码兜底
def decompile_award_lua():
    """从发行包里的字节码反编译出 sign_activity_award.lua，返回其路径。

    复用项目自带 `analysis/lua53_decompile.py`（它把 xLua 定制的 32 字节头
    规范化成标准 33 字节头再喂 unluac —— 直解 unluac 会报
    "non-standard lua format: 1"）。
    """
    if not os.path.exists(SIGN_AWARD_BIN):
        return None
    try:
        import tempfile
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "lua53_decompile", os.path.join(ANALYSIS, "lua53_decompile.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tmpdir = tempfile.mkdtemp(prefix="signaward_")
        st, name, info = mod.decompile_file(SIGN_AWARD_BIN, tmpdir,
                                            os.path.dirname(SIGN_AWARD_BIN))
        if st != "ok":
            print("[!] 字节码反编译失败: %s" % info)
            return None
        dst = os.path.join(tmpdir, os.path.splitext(
            os.path.basename(SIGN_AWARD_BIN))[0] + ".lua")
        return dst if os.path.exists(dst) else None
    except Exception as e:
        print("[!] 调用 lua53_decompile 失败: %s" % e)
        return None


# ---------------------------------------------------------------- 主流程
def parse_award_string(s):
    """`"1002=500|5009=2"` -> {1002: 500, 5009: 2}"""
    out = {}
    for part in (s or "").split("|"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        a, _, b = part.partition("=")
        try:
            iid, num = int(a.strip()), int(b.strip())
        except ValueError:
            continue
        if iid > 0 and num > 0:
            out[str(iid)] = out.get(str(iid), 0) + num
    return out


def build():
    acts = []
    awards = {}

    # --- 活动清单
    try:
        from lua_table import load_bound
        data = load_bound(SIGN_ACT_LUA)
        if isinstance(data, list):
            for e in data:
                if not isinstance(e, dict):
                    continue
                acts.append({
                    "id": int(e.get("id", 0) or 0),
                    "order": int(e.get("order", 999) or 999),
                    "sign_type": int(e.get("sign_type", 1) or 1),
                    "forbid_hide_after_completion": bool(e.get("forbid_hide_after_completion")),
                    "forbid_popup": bool(e.get("forbid_popup")),
                })
        acts.sort(key=lambda x: x["id"])
    except Exception as e:
        print("[!] sign_activity.lua 解析失败: %s" % e)

    # --- 奖励表（优先已反编译的 .lua，回退字节码抽取）
    raw = {}
    if os.path.exists(SIGN_AWARD_LUA):
        try:
            from lua_table import load_bound
            data = load_bound(SIGN_AWARD_LUA)
            if isinstance(data, list):
                for grp in data:
                    if not isinstance(grp, list):
                        continue
                    for e in grp:
                        if not isinstance(e, dict):
                            continue
                        aid = int(e.get("id", 0) or 0)
                        day = int(e.get("day", 0) or 0)
                        if aid <= 0 or day <= 0:
                            continue
                        rw = parse_award_string(e.get("award"))
                        if rw:
                            raw.setdefault(str(aid), {})[str(day)] = rw
        except Exception as e:
            print("[!] sign_activity_award.lua 解析失败: %s" % e)

    if not raw:
        # 回退：发行包里是字节码 → 先反编译再解析
        dec = decompile_award_lua()
        if dec:
            try:
                from lua_table import load_bound
                data = load_bound(dec)
                if isinstance(data, list):
                    for grp in data:
                        if not isinstance(grp, list):
                            continue
                        for e in grp:
                            if not isinstance(e, dict):
                                continue
                            aid = int(e.get("id", 0) or 0)
                            day = int(e.get("day", 0) or 0)
                            if aid <= 0 or day <= 0:
                                continue
                            rw = parse_award_string(e.get("award"))
                            if rw:
                                raw.setdefault(str(aid), {})[str(day)] = rw
                print("[*] 走字节码反编译兜底：%d 个活动" % len(raw))
            except Exception as e:
                print("[!] 字节码反编译结果解析失败: %s" % e)

    for aid, dm in raw.items():
        awards[aid] = {d: rw for d, rw in sorted(dm.items(), key=lambda kv: int(kv[0]))}

    return {
        "_source": "LuaConfigs.sign_activity.lua + LuaConfigs.sign_activity_award.lua",
        "_note": ("奖励严格取自配置表；由 gen_sign_config.py 生成，"
                  "award 串形如 '1002=500|5009=2'"),
        "activities": acts,
        "awards": awards,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--print", action="store_true")
    args = ap.parse_args()

    data = build()
    txt = json.dumps(data, ensure_ascii=False, indent=1)
    if args.print:
        print(txt)
        return 0
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(txt)
    n_act = len(data["activities"])
    n_award = len(data["awards"])
    n_days = sum(len(v) for v in data["awards"].values())
    print("[✓] 写出 %s：%d 个活动 / %d 个活动有奖励 / 共 %d 天奖励" % (
        os.path.basename(args.out), n_act, n_award, n_days))
    if data["awards"]:
        a1 = data["awards"].get("1", {})
        print("    活动 1 第 1 天 = %s" % a1.get("1"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
