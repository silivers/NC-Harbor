#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""显示层一键注入脚本（可被 Web 面板 web_admin.py 以 subprocess 调用）。

把 ncoffline/scripts/actbook_unlock.lua 注入「正在运行」的游戏 Lua 运行时
（xLua + frida 进程级）。这是客户端显示层（档案室「行动记录」/ 剧情回顾全亮）
唯一可行的兜底手段 —— 服务端数据层已全解锁，但界面亮灯判定写死在客户端 Lua。

复用 gateway/start_offline.py 的 do_patch()，它本身不依赖 venv 的 frida
（内部用 find_frida_py 定位系统 Python 再 subprocess 调 p1_luaprobe）。

真机 / 模拟器前置：
  1) adb 已连接且已授权（adb devices 可见该设备）
  2) 设备端 /data/local/tmp/frida-server 已 push 并 chmod 755（脚本会尝试启动）
  3) 系统 Python 已 `pip install frida frida-tools`
  4) 游戏已启动（--no-wait 时游戏必须已在运行；否则最多等 --wait 秒）

退出码：0 = 成功；非 0 = 失败（Web 面板据此判断）。
--json 时最后一行输出结构化的 {"ok":bool,"stage":..,"message":..}，供面板解析。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import start_offline as so  # noqa: E402


def inject(wait_game=120, json_out=False):
    if not so.device_online():
        msg = ("无 adb 设备：请先连接手机 / 模拟器（adb devices 可见且已授权），"
               "并确保已 root + 在 /data/local/tmp 部署 frida-server。")
        if json_out:
            print(json.dumps({"ok": False, "stage": "device",
                              "message": msg}, ensure_ascii=False))
        else:
            print("[!!] " + msg)
        return False
    try:
        ok = so.do_patch(wait_game=wait_game, tries=3)
    except Exception as e:  # pragma: no cover - 防御性
        msg = "注入异常: %r" % e
        if json_out:
            print(json.dumps({"ok": False, "stage": "inject",
                              "message": msg}, ensure_ascii=False))
        else:
            print("[!!] " + msg)
        return False
    if json_out:
        print(json.dumps({
            "ok": bool(ok),
            "stage": "done",
            "message": ("显示层补丁已注入（进程级，游戏重启后需重打）"
                        if ok else "注入失败，详见上方日志"),
        }, ensure_ascii=False))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-wait", action="store_true",
                    help="游戏必须已在运行，不等待（wait_game=0）")
    ap.add_argument("--wait", type=int, default=120,
                    help="等待游戏启动的最长时间（秒），默认 120")
    ap.add_argument("--json", action="store_true",
                    help="输出 JSON 结果（供 Web 面板解析）")
    a = ap.parse_args()
    wait_game = 0 if a.no_wait else max(0, a.wait)
    ok = inject(wait_game=wait_game, json_out=a.json)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
