#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行时参数唯一真相源：官服地址、端口、宿主 IP 探测。

设计原则：不在代码里写死任何 IP / 端口，全部动态解析。

- 官服地址（GAME_IP / GAME_PORT）：从 gateway_rec.json 的 gatelist 响应解析。
  录制是唯一真源；可执行文件里不再出现字面量。
- 端口（DNS/GW/STUB）：环境变量 > gateway/state.json 的 ports > 内置默认。
- 宿主 IP：resolve_hijack_ip() 三级探测（设备网关 > 宿主同网段 > UDP 选路），
  不再有 172.16.1.2 之类写死兜底，也不按硬编码网段前缀判断。

本模块只做解析与探测，无副作用；可被 gateway 脚本和纯 PC 工具脚本安全 import。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess

try:
    import nc_bootstrap  # noqa: E402
except ImportError:  # 允许从 gateway/ 目录直接运行时回退
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import nc_bootstrap  # noqa: E402

GATEWAY = nc_bootstrap.GATEWAY
REC_FILE = os.path.join(GATEWAY, "gateway_rec.json")
STATE_FILE = os.path.join(GATEWAY, "state.json")
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_GATE_KEY = "gatelist"
_HOSTPORT = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})$")


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def game_endpoint(rec_file=None):
    """从录制里的 gatelist 响应解析 (官服 IP, 端口字符串)。

    录制中 gatelist 形如 {"data": ["<ip>:<port>"]}，从首项解析。
    找不到或格式异常时抛 RuntimeError —— 宁可显式失败，也不写一个假 IP 进去。
    """
    rec = _read_json(rec_file or REC_FILE, None)
    if not isinstance(rec, dict):
        raise RuntimeError("无法读取录制文件 %s" % (rec_file or REC_FILE))
    for key, val in rec.items():
        if _GATE_KEY not in key or not isinstance(val, dict):
            continue
        try:
            data = json.loads(val.get("body", "")).get("data") or []
        except Exception:
            continue
        for item in data:
            m = _HOSTPORT.match(str(item).strip())
            if m:
                return m.group(1), m.group(2)
    raise RuntimeError("录制 %s 的 gatelist 响应中未找到 host:port" % (rec_file or REC_FILE))


GAME_IP, GAME_PORT = game_endpoint()

# 端口：环境变量 > gateway/state.json > 内置默认
_PORT_DEFAULTS = {"dns": "15353", "gw": "18443", "stub": "17001"}
_PORT_ENV = {"dns": "NC_DNS_PORT", "gw": "NC_GW_PORT", "stub": "NC_STUB_PORT"}


def ports(state_file=None):
    """返回 {'dns','gw','stub'} 三个端口字符串（环境变量优先，其次 state.json）。"""
    saved = (_read_json(state_file or STATE_FILE, {}) or {}).get("ports") or {}
    return {k: str(os.environ.get(_PORT_ENV[k]) or saved.get(k) or _PORT_DEFAULTS[k])
            for k in ("dns", "gw", "stub")}


_P = ports()
DNS_PORT, GW_PORT, STUB_PORT = _P["dns"], _P["gw"], _P["stub"]


# ---------------------------------------------------------------- 宿主 IP 探测
def same_subnet(ip_a, ip_b, mask="255.255.255.0"):
    """判断两 IP 是否在同一子网（默认 /24）。"""
    try:
        a = [int(x) for x in ip_a.split(".")]
        b = [int(x) for x in ip_b.split(".")]
        m = [int(x) for x in mask.split(".")]
        return len(a) == len(b) == len(m) == 4 and all(
            (a[i] & m[i]) == (b[i] & m[i]) for i in range(4))
    except Exception:
        return False


def enum_nic_ips():
    """枚举本机 IPv4 地址 [(ip, mask), ...]（ipconfig，不发包）。"""
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, timeout=20,
                             encoding="utf-8", errors="replace",
                             creationflags=NO_WIN).stdout
    except Exception:
        return []
    pairs, last_mask = [], "255.255.255.0"
    mask_re = re.compile(r"Subnet Mask[ .:]+([\d.]+)")
    ip_re = re.compile(r"IPv4 Address[ .:]+([\d.]+)")
    for line in (out or "").splitlines():
        mm = mask_re.search(line)
        if mm:
            last_mask = mm.group(1)
        im = ip_re.search(line)
        if im:
            pairs.append((im.group(1), last_mask))
    return pairs


def detect_pc_ip(device_ip=None, probes=("8.8.8.8",)):
    """UDP connect 选路（不实际发包），取本机出口 IPv4。"""
    for target in tuple(probes) + ((device_ip,) if device_ip else ()):
        if not target:
            continue
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect((target, 80))
            ip = s.getsockname()[0]
        except Exception:
            continue
        finally:
            if s:
                s.close()
        if ip and not ip.startswith("127."):
            return ip
    return None


def host_subnet_ip(device_ip):
    """从宿主网卡里找与设备同子网的 IPv4。"""
    if not device_ip or device_ip.startswith("127."):
        return None
    for ip, mask in enum_nic_ips():
        if ip.startswith("127.") or ip == GAME_IP:
            continue
        if same_subnet(ip, device_ip, mask):
            return ip
    return None


def validate_hijack_ip(ip, device_ip=None, allow_cross_subnet=False):
    """校验劫持目标；返回 (ok, reason)。

    规则：不能用回环、不能用官服 IP；有设备信息时必须同 /24 子网
    （否则模拟器不可达）。allow_cross_subnet 用于显式指定场景下的宽松校验。
    """
    if not ip:
        return False, "未解析到任何可用 IP"
    if ip.startswith("127."):
        return False, "不能用回环地址（设备上的回环是设备自己）"
    if ip == GAME_IP:
        return False, "不能用官服 IP 作劫持目标"
    if device_ip and not allow_cross_subnet and not same_subnet(ip, device_ip):
        return False, "劫持目标 %s 与设备 %s 不在同一 /24 子网，模拟器无法到达" % (ip, device_ip)
    return True, ""


def resolve_hijack_ip(device_ip=None, device_gateway=None, env_ip=None):
    """按可靠性排序探测劫持 / 重定向目标，返回 (ip, source)。

    来源优先级：
      1. env_ip（调用方的显式配置，NC_PC_IP / NC_HIJACK_IP）
      2. device_gateway（设备侧 `ip route` 默认网关，最权威）
      3. host_subnet_ip（宿主与设备同子网网卡）
      4. detect_pc_ip（UDP 选路兜底，可能跨子网，校验会拒绝）

    任一来源经 validate_hijack_ip 通过即用；全部失败返回 (None, reason)。
    """
    attempts = []
    if env_ip:
        attempts.append((env_ip, "env"))
    if device_gateway:
        attempts.append((device_gateway, "device-gateway"))
    if device_ip:
        attempts.append((host_subnet_ip(device_ip), "host-subnet"))
    attempts.append((detect_pc_ip(device_ip), "legacy-connect"))
    for ip, src in attempts:
        if not ip:
            continue
        ok, _reason = validate_hijack_ip(ip, device_ip,
                                         allow_cross_subnet=(src == "env"))
        if ok:
            return ip, src
    for ip, src in attempts:
        if ip:
            _ok, reason = validate_hijack_ip(ip, device_ip)
            if reason:
                return None, "%s 来源被拒：%s" % (src, reason)
    return None, "未能解析到可达的宿主地址"
