#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线网络规则生成 + 静态护栏校验（纯 PC，不 adb、不执行设备命令）。

把 PITFALLS 反复踩的「离线方向三错」固化为可机检断言：
  1) 游戏协议 DNAT 目标必须是设备可达的宿主地址（由 nc_runtime 动态解析），
     不能是官服 IP 或回环 —— 填错会静默连官服/进黑洞。
  2) 443 DNAT 必须带 -d <pc_ip> 作用域，否则劫持 android.bugly.qq.com 等无关域名
     → SSLPeerUnverifiedException。
  3) gateway_stub 必须随进程注入 NC_HIJACK_IP，把 gatelist 的官服地址
     改写为本地 IP；缺失则游戏拿原始云 IP 直连官服。

所有 IP / 端口 / 官服地址均来自 nc_runtime（录制解析 + env > state.json > 默认值），
代码内不写死任何设备地址或网段。

用法：
  python tools/ops/net_rules.py generate [--pc-ip <宿主地址>] [--out reports/net_rules.md]
  python tools/ops/net_rules.py check    [--pc-ip <宿主地址>] [--nat-file <iptables -t nat -S OUTPUT 输出>]
"""
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
_sys.path.insert(0, _ROOT)  # noqa: E402  根路径：nc_bootstrap
import nc_bootstrap  # noqa: E402
nc_bootstrap.setup()  # 注入 server/ / gateway/，允许直接 import nc_runtime

import argparse
import os
import re
import sys

import nc_runtime  # noqa: E402  IP / 端口 / 官服地址的唯一真相源

GAME_IP, GAME_PORT = nc_runtime.GAME_IP, nc_runtime.GAME_PORT
STUB_PORT = nc_runtime.STUB_PORT
GW_PORT = nc_runtime.GW_PORT
DNS_PORT = nc_runtime.DNS_PORT


def default_pc_ip():
    """动态解析劫持目标 IP（不写死任何网段）：
       1) NC_PC_IP / NC_HIJACK_IP 显式指定；
       2) 设备网关 / 与设备同子网网卡（需 adb，取不到时跳过）；
       3) UDP 选路兜底。
    解析不到返回 None，由调用方护栏 FAIL 并提示显式 --pc-ip。
    """
    explicit = (os.environ.get("NC_PC_IP") or os.environ.get("NC_HIJACK_IP") or "").strip()
    ip, _src = nc_runtime.resolve_hijack_ip(env_ip=explicit or None)
    if ip:
        return ip
    return nc_runtime.detect_pc_ip()


def generate(pc_ip):
    """返回离线模式完整 iptables 规则列表（与 start_offline.py 441-447 模板一致）。"""
    return [
        "iptables -t nat -F OUTPUT",
        "iptables -t nat -A OUTPUT -p udp --dport 53 -j DNAT --to-destination %s:%s" % (pc_ip, DNS_PORT),
        "iptables -t nat -A OUTPUT -p tcp --dport 53 -j DNAT --to-destination %s:%s" % (pc_ip, DNS_PORT),
        "iptables -t nat -A OUTPUT -p tcp -d %s --dport 443 -j DNAT --to-destination %s:%s" % (pc_ip, pc_ip, GW_PORT),
        # 真机：目标仍是 GAME_IP，按 GAME_IP 匹配
        "iptables -t nat -A OUTPUT -d %s/32 -p tcp --dport %s -j DNAT --to-destination %s:%s" % (GAME_IP, GAME_PORT, pc_ip, STUB_PORT),
        # 模拟器：AVD 网络先把 GAME_IP 改写成 pc_ip（端口不变），必须再按 pc_ip 匹配一次
        "iptables -t nat -A OUTPUT -d %s/32 -p tcp --dport %s -j DNAT --to-destination %s:%s" % (pc_ip, GAME_PORT, pc_ip, STUB_PORT),
    ]


def check(rules, pc_ip):
    """护栏断言；返回 [(level, msg), ...]。level ∈ ok|warn|fail。"""
    out = []
    game = [r for r in rules if ("--dport %s" % GAME_PORT) in r and "DNAT" in r]
    if not game:
        out.append(("fail", "缺少 %s 游戏协议 DNAT 规则（gatelist 改写 + 设备侧 DNAT 必须存在）" % GAME_PORT))
    else:
        m = re.search(r"--to-destination\s+(\d+\.\d+\.\d+\.\d+)", game[0])
        if not m:
            out.append(("fail", "%s DNAT 缺少 --to-destination" % GAME_PORT))
        else:
            ok, why = nc_runtime.validate_hijack_ip(m.group(1))
            if not ok:
                out.append(("fail", "%s DNAT 目标 %s 非法（%s）→ 静默连官服/黑洞" % (GAME_PORT, m.group(1), why)))
            else:
                out.append(("ok", "%s DNAT 目标=%s（校验通过）" % (GAME_PORT, m.group(1))))
        if not any(("-d %s" % pc_ip) in r for r in game):
            out.append(("warn", "%s DNAT 缺 -d %s 规则 → 模拟器（AVD 先改写官服地址为宿主 IP）会连不上" % (GAME_PORT, pc_ip)))
    https = [r for r in rules if "--dport 443" in r and "DNAT" in r]
    if not https:
        out.append(("fail", "缺少 443 DNAT 规则"))
    elif not any(("-d %s" % pc_ip) in r for r in https):
        out.append(("fail", "443 DNAT 漏 -d %s 作用域 → 劫持无关域名 → SSLPeerUnverifiedException" % pc_ip))
    else:
        out.append(("ok", "443 DNAT 带 -d %s 作用域" % pc_ip))
    out.append(("warn", "gateway_stub 必须随进程注入 NC_HIJACK_IP（gatelist 改写 %s:%s→本地）；check 不读运行时 env，请在启动日志确认" % (GAME_IP, GAME_PORT)))
    return out


def main():
    ap = argparse.ArgumentParser(description="离线网络规则生成 + 护栏校验（纯 PC）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--pc-ip", default=None)
    g.add_argument("--out", default=None)
    c = sub.add_parser("check")
    c.add_argument("--pc-ip", default=None)
    c.add_argument("--nat-file", default=None)
    args = ap.parse_args()
    pc_ip = args.pc_ip or default_pc_ip()
    if not pc_ip:
        raise SystemExit("[!] 未解析到宿主地址；请用 --pc-ip 或 NC_PC_IP 显式指定可达地址")
    if args.pc_ip is None:
        ok, why = nc_runtime.validate_hijack_ip(pc_ip)
        if not ok:
            print("[WARN] 自动解析的宿主地址 %s 未通过校验（%s）；"
                  "请确认设备在线并用 --pc-ip 显式指定" % (pc_ip, why))

    if args.cmd == "generate":
        rules = generate(pc_ip)
        out_path = args.out or os.path.join(nc_bootstrap.GENERATED, "net_rules.md")
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("# 离线模式 iptables 规则（生成于 pc_ip=%s）\n\n" % pc_ip)
            f.write("```\n" + "\n".join(rules) + "\n```\n\n")
            f.write("> 注：gateway_stub 必须随进程注入 NC_HIJACK_IP，把 gatelist 的 %s:%s 改写为本地 IP。\n" % (GAME_IP, STUB_PORT))
        for r in rules:
            print(r)
        print("\n[OK] 已写入 %s" % out_path)
        return 0

    # check
    if args.nat_file:
        with open(args.nat_file, encoding="utf-8") as f:
            rules = [ln.strip() for ln in f if ln.strip()]
    else:
        rules = generate(pc_ip)
    results = check(rules, pc_ip)
    print("[check] pc_ip=%s 规则数=%d" % (pc_ip, len(rules)))
    bad = False
    for lvl, msg in results:
        print("  [%s] %s" % (lvl.upper(), msg))
        if lvl == "fail":
            bad = True
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
