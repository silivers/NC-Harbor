#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UI 触发采集器 —— 协议重建的「需求发现」工具。

原理：stub 服务端已能解析上行 protobuf（P0 解除红利），每个请求都会打进
stub.log。本脚本驱动模拟器点击 UI，然后提取 stub.log 增量中的请求行，
产出「点击 → 请求 cmd + 明文内容」映射。

用法：
  python ui_probe.py --clicks "640,360;912,442" --wait 5 --label oasis
  python ui_probe.py --label lobby --clicks-file clicks.txt

输出：
  shots/<label>_NN.png     每次点击后的截图（人看）
  probe_<label>.log        提取出的请求行（程序消费）
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import re
import sys
import json
import time
import argparse
import subprocess

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.dirname(HERE)
LOG = os.path.join(ROOT, "gateway", "logs", "stub.log")


def pick_device():
    """动态选取设备：NC_ADB > adb devices 第一台在线设备。"""
    env = os.environ.get("NC_ADB", "").strip()
    if env:
        return env
    try:
        out = subprocess.run(["adb", "devices"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=20).stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except Exception:
        pass
    return None


SERIAL = pick_device()

CMD_RE = re.compile(r"\[<\] cmd=(\d+) (\S+)")
REQ_RE = re.compile(r"req: (\S+) \((\d+)B\)(.*)")


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True, timeout=30)


def log_size():
    try:
        return os.path.getsize(LOG)
    except OSError:
        return 0


def read_new(off):
    with open(LOG, "r", encoding="utf-8", errors="replace") as f:
        f.seek(off)
        return f.read()


def adb(*a, timeout=20):
    return subprocess.run(["adb", "-s", SERIAL] + list(a),
                          capture_output=True, text=True, timeout=timeout)


def pull_shot(dst):
    adb("shell", "screencap -p /sdcard/_probe.png")
    dst_b = dst.replace("\\", "/")
    subprocess.run(["adb", "-s", SERIAL, "pull", "/sdcard/_probe.png", dst_b],
                   capture_output=True, timeout=30,
                   env=dict(os.environ, MSYS_NO_PATHCONV="1"))


def extract_events(text):
    """把 stub.log 增量解析成 [(cmd, name, req_len, req_hint)]"""
    evs = []
    for line in text.splitlines():
        m = CMD_RE.search(line)
        if not m:
            continue
        cmd = int(m.group(1))
        name = m.group(2)
        # 找这一行之后的 req: 行（stub 打印格式：cmd 行后跟 req 详情）
        evs.append({"cmd": cmd, "name": name, "line": line.strip()[:220]})
    return evs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clicks", default="", help="分号分隔的 x,y 列表")
    ap.add_argument("--clicks-file", default="")
    ap.add_argument("--wait", type=float, default=5.0)
    ap.add_argument("--label", default="probe")
    ap.add_argument("--back-between", action="store_true",
                    help="每次点击后按返回键（用于子界面遍历）")
    ap.add_argument("--back-then-cancel", action="store_true",
                    help="返回键若弹出退出框，自动点取消(516,296)")
    a = ap.parse_args()

    pts = []
    if a.clicks:
        for p in a.clicks.split(";"):
            p = p.strip()
            if "," in p:
                x, y = p.split(",")
                pts.append((int(x), int(y)))
    if a.clicks_file:
        for line in open(a.clicks_file, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            x, y = line.split(",")[:2]
            pts.append((int(x), int(y)))

    shots = os.path.join(HERE, "shots")
    os.makedirs(shots, exist_ok=True)

    report = []
    for i, (x, y) in enumerate(pts):
        off = log_size()
        adb("shell", "input tap %d %d" % (x, y))
        time.sleep(a.wait)
        if a.back_between and i < len(pts) - 1:
            adb("shell", "input keyevent 4")
            time.sleep(2)
            if a.back_then_cancel:
                # 返回键在主页会弹退出框；点「取消」(真实坐标 1280x720)
                adb("shell", "input tap 1032 592")
                time.sleep(1.5)
        text = read_new(off)
        evs = extract_events(text)
        shot = os.path.join(shots, "%s_%02d.png" % (a.label, i))
        pull_shot(shot)
        report.append({
            "i": i, "tap": [x, y], "shot": os.path.basename(shot),
            "events": evs, "raw_tail": text.strip()[:1500],
        })
        print("tap %02d (%d,%d): %d events" % (i, x, y, len(evs)))
        for e in evs:
            print("    " + e["line"])

    out = os.path.join(HERE, "probe_%s.json" % a.label)
    json.dump(report, open(out, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print("\n已写出:", out)


if __name__ == "__main__":
    main()
