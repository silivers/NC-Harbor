#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
p1_luaprobe.py — 往游戏 Lua 运行时里注入一段探针代码并回收 print 输出。

用法:
  python p1_luaprobe.py probe          # 运行内置探针 (avgPlayedDic / IsAvgPlayed 取证)
  python p1_luaprobe.py --code 'print("hi")'

输出看 logcat:  adb logcat -s Unity:*   (前缀 NCPROBE)
"""
import argparse
import os
import subprocess
import sys
import time

import frida

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "p1_luaprobe.js")
PKG = "com.sunborn.neuralcloud.cn"


def device_serial():
    """动态选设备：NC_DEVICE 优先，否则取 adb devices 里第一个在线设备。"""
    forced = os.environ.get("NC_DEVICE", "").strip()
    if forced:
        return forced
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True,
                             text=True, errors="replace", timeout=10,
                             check=True).stdout
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except Exception:
        pass
    raise RuntimeError("没有找到在线的 adb 设备（可用 NC_DEVICE 指定）")

PROBE = r'''
local function P(s) print("NCPROBE " .. tostring(s)) end
local ok, e = pcall(function()
  P("ControllerManager=" .. tostring(ControllerManager) .. " ControllerTypeId=" .. tostring(ControllerTypeId))
  local apc = ControllerManager:GetController(ControllerTypeId.AvgPlay, true)
  P("apc=" .. tostring(apc))
  local dic = apc.avgPlayedDic
  local n, hit, firstk, fktype = 0, 0, nil, nil
  for k, v in pairs(dic or {}) do
    n = n + 1
    if firstk == nil then firstk = tostring(k); fktype = type(k) end
    if tonumber(k) == 59001201 then hit = hit + 1 end
  end
  P("avgPlayedDic n=" .. n .. " hit59001201=" .. hit ..
    " firstkey=" .. tostring(firstk) .. "(" .. tostring(fktype) .. ")")
  local cfg = ConfigData.story_avg[59001201]
  P("cfg=" .. tostring(cfg) .. " gid=" .. tostring(cfg and cfg.group_id) ..
    " gidtype=" .. type(cfg and cfg.group_id))
  P("IsAvgPlayed(59001201)=" .. tostring(apc:IsAvgPlayed(59001201)) ..
    " IsAvgUnlock(59001201)=" .. tostring(apc:IsAvgUnlock(59001201)))
  P("IsAvgPlayed(1000001)=" .. tostring(apc:IsAvgPlayed(1000001)) ..
    " IsAvgUnlock(1000001)=" .. tostring(apc:IsAvgUnlock(1000001)))
end)
P("done ok=" .. tostring(ok) .. " err=" .. tostring(e))
'''

# ⚠️ 已废弃（2026-10-09 深夜）：IsAvgUnlock 恒 false 是"双语义"误伤补丁——
#   回顾页要 not IsAvgUnlock，但 HeroGrow/V3/科技线用正向 IsAvgUnlock，
#   恒 false 会把专属剧情/科技线锁死。请改用 actbook_unlock.lua（显示层兜底）。
#   保留此模式仅为向后兼容。
UNLOCK = r'''
local function P(s) print("NCUNLOCK " .. tostring(s)) end
local ok, e = pcall(function()
  local apc = ControllerManager:GetController(ControllerTypeId.AvgPlay, true)
  if apc.__NCUnlock then P("already patched") return end
  apc.__NCUnlock = true
  apc.IsAvgUnlock = function(self, avgId) return false end
  P("AvgPlayController.IsAvgUnlock -> false (patched, instance)")
end)
P("ok=" .. tostring(ok) .. " err=" .. tostring(e))
'''


def get_pid():
    out = subprocess.run(["adb", "-s", device_serial(), "shell", "pidof", PKG],
                         capture_output=True, text=True, errors="replace", timeout=20)
    pids = (out.stdout or "").split()
    if not pids:
        raise RuntimeError("游戏进程未运行 (pidof 空)")
    return int(pids[0])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="probe",
                    choices=["probe", "unlock"])
    ap.add_argument("--code", default=None,
                    help="自定义 Lua 块（优先于 mode）")
    ap.add_argument("--file", default=None,
                    help="从文件读取自定义 Lua 块（优先于 --code）")
    ap.add_argument("--logcat", default=None,
                    help="注入后自动抓 logcat 中含该关键字的行（如 NCPROBE）")
    ap.add_argument("--wait", type=float, default=4.0,
                    help="注入后等待秒数（默认 4）")
    args = ap.parse_args()

    if args.file:
        with open(args.file, encoding="utf-8") as f:
            chunk = f.read()
    elif args.code:
        chunk = args.code
    elif args.mode == "unlock":
        chunk = UNLOCK
    else:
        chunk = PROBE

    if not os.path.isfile(AGENT):
        raise RuntimeError("缺少 frida 注入代理 %s（发布包必须随包携带）" % AGENT)
    dev = frida.get_usb_device(timeout=10)
    pid = get_pid()
    print("  [adb] pid=%d device=%s" % (pid, device_serial()))
    sess = dev.attach(pid)
    with open(AGENT, encoding="utf-8") as f:
        script = sess.create_script(f.read())

    msgs = []

    def on_message(message, data):
        if message.get("type") == "send":
            msgs.append(message["payload"])
            print("  [js] " + str(message["payload"]))
        elif message.get("type") == "error":
            print("  [js-ERR] " + str(message.get("description"))[:300])

    script.on("message", on_message)
    script.load()
    res = script.exports_sync.inject(chunk) if hasattr(script, "exports_sync") \
        else script.exports.inject(chunk)
    print("  [inject] " + str(res))

    print("  等待 Lua 探针执行 (游戏每帧都会调 lua_gettop)…")
    for _ in range(60):
        time.sleep(0.5)
        if any("dostring rc" in str(m) for m in msgs):
            break
    time.sleep(1.0)
    sess.detach()

    if args.logcat:
        # 探针 print 走 Unity logcat；等 Lua 真正执行完再 dump
        time.sleep(args.wait)
        # adb logcat 会带设备侧 UTF-8 中文；Windows 默认 GBK 解码会抛
        # UnicodeDecodeError（0x91/0xb1...），进而 out.stdout=None 触发二次
        # AttributeError。全程按 UTF-8 + replace 解码，并对 stdout 做空值兜底。
        out = subprocess.run(["adb", "-s", device_serial(), "logcat", "-d", "-s", "Unity:V"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=60)
        stdout = out.stdout or ""
        lines = [l for l in stdout.splitlines() if args.logcat in l]
        print("  [logcat] 命中 %d 行" % len(lines))
        for l in lines:
            # 控制台可能是 GBK，逐行再做一次安全编码，避免 print 再次崩溃
            safe = l.strip().encode(sys.stdout.encoding or "utf-8",
                                    errors="replace").decode(
                                        sys.stdout.encoding or "utf-8", errors="replace")
            print("    " + safe)


if __name__ == "__main__":
    main()
