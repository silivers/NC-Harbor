#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lua 补丁常驻守护（PC 侧）——解决「游戏进程重启后必须手动重打」。

现状（2026-11-19 复核）：六个补丁走 frida attach + xLua 进程内注入，改的是
运行时 Lua 表/闭包，不落盘；`p1_luaprobe.py` 注入完 detach，`gateway/state.json`
只记 `patched_pid`，`status()` 发现 pid 变了**仅提示**、不自动重打。

本守护把「提示」变成「动作」：
  - 每 ``--interval`` 秒读一次游戏 pid 与 `state.json` 的 `patched_pid`；
  - pid 变化 / 从未打过 / `--force` → 调 ``start_offline.do_patch()`` 重打；
  - 默认打十补丁（清单唯一真相源 = ``start_offline.DEFAULT_PATCHES``，
    ``对应检查`` 断言本守护不自己拼清单）；``--notice`` 追加
    `notice_fix.lua`（公告空数据修复）。
  - ``--dry-run`` 只算决策、不注入，供离线自检使用；仍会**只读**探测 pid，
    否则永远误报 game_not_running（2026-11-15 真机复核修正）。

★ 托管纪律（三服 11-13 定案）：守护进程**不能由 agent 会话内启动**，必须由
  稳定宿主拉起 —— 双击 `run.bat`、Web 面板，或 Windows 计划任务。
  它自身是普通前台循环，不 DETACHED、不写注册表、不开端口。

设备侧（Magisk 开机模块 / frida-gadget）是另一条路，需 ARM 设备 + Magisk
真机验证，本轮**不提供未验证骨架**，见 操作说明。

用法::

    python nc.py serve patchd --once --dry-run          # 离线自检
    python nc.py serve patchd --loop --interval 15      # 常驻（稳定宿主启动）
    python nc.py serve patchd --once --notice           # 顺带打公告补丁
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import nc_bootstrap  # noqa: E402

import argparse
import json
import os
import sys
import time

GATEWAY = os.path.join(nc_bootstrap.ROOT, "gateway") \
    if hasattr(nc_bootstrap, "ROOT") else os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, GATEWAY)
import start_offline as so  # noqa: E402


def should_repatch(state, pid, force=False):
    """纯决策函数：返回 (bool, reason)。离线自检可直接调用，不碰设备。"""
    if force:
        return True, "forced"
    if pid is None:
        return False, "game_not_running"
    old = (state or {}).get("patched_pid")
    if old is None:
        return True, "never_patched"
    try:
        old_i = int(old)
    except (TypeError, ValueError):
        return True, "bad_state_pid"
    if old_i != int(pid):
        return True, "pid_changed:%s->%s" % (old_i, pid)
    return False, "already_patched"


def probe_pid():
    """只读探测游戏 pid；无设备/未安装 adb 时降级 None（不抛）。"""
    try:
        return so.game_pid()
    except Exception:
        return None


def once(dry_run=False, notice=False, force=False, state=None, pid=None,
         patcher=None, lua=None):
    """检查一次并按需重打；返回决策 dict（不抛设备异常）。

    lua: 只打这一支补丁（诊断用，传 gateway/lua/ 下的具体补丁文件）。
         与 notice 互斥：传了 lua 就不再追加 notice_fix。
    """
    st = state if state is not None else so.load_state()
    cur_pid = pid if pid is not None else probe_pid()
    need, reason = should_repatch(st, cur_pid, force=force)
    extra = [(so.NOTICE_PATCH, "NCNOTICE")] if (notice and not lua) else None
    result = {"pid": cur_pid, "patched_pid": (st or {}).get("patched_pid"),
              "need_repatch": need, "reason": reason,
              "notice": bool(notice), "lua": lua,
              "dry_run": bool(dry_run), "applied": False}
    if need and not dry_run:
        try:
            fn = patcher or so.do_patch
            if lua:
                result["applied"] = bool(fn(lua_file=lua, extra_patches=extra))
            else:
                result["applied"] = bool(fn(extra_patches=extra))
        except Exception as e:
            result["error"] = "%s: %s" % (type(e).__name__, e)
    return result


def loop(interval=15, notice=False, dry_run=False):
    """前台常驻循环；单轮异常只告警，不退出守护。"""
    print("[patchd] 常驻启动 interval=%ds notice=%s dry_run=%s"
          % (interval, notice, dry_run))
    while True:
        try:
            r = once(dry_run=dry_run, notice=notice)
            if r["need_repatch"]:
                print("[patchd] %s -> %s"
                      % (r["reason"], "applied" if r.get("applied")
                         else "skipped/failed"),
                      r.get("error", ""))
        except Exception as e:
            print("[patchd] 本轮异常（继续守护）: %s" % e)
        time.sleep(max(1, interval))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Lua 补丁常驻守护")
    ap.add_argument("--once", action="store_true", help="只检查一次")
    ap.add_argument("--loop", action="store_true", help="前台常驻循环")
    ap.add_argument("--interval", type=int, default=15)
    ap.add_argument("--notice", action="store_true",
                    help="追加 notice_fix.lua（公告空数据修复）")
    ap.add_argument("--lua", default=None,
                    help="只打这一支补丁（诊断用，传 gateway/lua/ 下的具体补丁文件）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只算决策，不碰设备（离线自检）")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.loop:
        loop(a.interval, notice=a.notice, dry_run=a.dry_run)
        return 0
    r = once(dry_run=a.dry_run, notice=a.notice, force=a.force, lua=a.lua)
    if a.json:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
