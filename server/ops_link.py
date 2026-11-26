#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线链路运维：设备转发 + PC 三服（DNS / 网关 / 游戏 stub）。

Web 面板「离线链路」卡片的后端。把原先散落在人肉步骤里的两件事固化成 API：

  1. **重配设备转发** —— 模拟器每次重启，iptables 规则都会被清空
     （LDPlayer 不做 iptables 持久化），导致游戏连回官服；
  2. **重启 PC 三服** —— 会话结束 / 进程被杀后，三服不再监听。

设计原则：**不复制设备规则逻辑**，直接复用 `gateway/start_offline.py` 里
既有的 `device_setup()` / `start_services()` / `stop_services()` / `sh_su()`，
保证面板点一次与命令行跑一次的效果完全一致。

端口组（gw / stub / dns）可配并持久化到 `gateway/state.json`：
旧实例可能因权限问题杀不掉（taskkill 拒绝访问），此时用备用端口起新栈，
设备侧 DNAT 必须指向同一组端口 —— 所以端口组是**单一真相源**，
`link_status()` 与 `link_reconnect()` 共用 `current_ports()`。

典型用法（面板按钮对应）：

    from ops_link import link_status, link_reconnect
    link_status()
    link_reconnect(gw_port=8444, stub_port=7002)
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 短命子进程（netstat / taskkill）不弹控制台窗口：无控制台父进程（DETACHED 起的
# patchd / 三服）生控制台子进程，Windows 会开新的可见 cmd 窗口（2026-11-21 实测）。
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

import nc_bootstrap  # noqa: E402  项目根：唯一路径真相源

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = nc_bootstrap.ROOT
GATEWAY_DIR = nc_bootstrap.GATEWAY
START_OFFLINE = os.path.join(GATEWAY_DIR, "start_offline.py")
STATE_FILE = os.path.join(GATEWAY_DIR, "state.json")

# 端口从网关 state.json / 环境变量动态读取，不写死
def _gateway_ports():
    try:
        sys.path.insert(0, GATEWAY_DIR)
        import nc_runtime
        p = nc_runtime.ports()
        return {k: int(v) for k, v in p.items()}
    except Exception:
        return {"gw": 18443, "stub": 17001, "dns": 15353}

DEFAULT_PORTS = _gateway_ports()

#: 模块级缓存的 start_offline 实例（端口常量在 import 时求值，改端口需重载）
_SOFF = None
_SOFF_ENV = None


# ============================================================
# start_offline.py 加载（按端口组重载）
# ============================================================
def _load_start_offline(ports=None, dns_mode=None):
    """加载（或按新端口组 / dns 模式重载）start_offline.py。

    ⚠️ `start_offline.py` 的 `GW_PORT` / `STUB_PORT` / `SERVICES` 都是**模块级**
    常量，在 import 时求值。所以改端口必须「先设环境变量 → 再（重）import」，
    否则子进程与设备侧 DNAT 会用旧端口。

    dns_mode:
      None / "hijack"  → dns_stub 劫持 *.sunborngame.com + OSS（离线默认）
      "pass"           → dns_stub 透传全部域名到上游（切回官服用）
    """
    global _SOFF, _SOFF_ENV

    env = dict(os.environ)
    if ports:
        env["NC_GW_PORT"] = str(ports["gw"])
        env["NC_STUB_PORT"] = str(ports["stub"])
        env["NC_DNS_PORT"] = str(ports["dns"])
    else:
        env.pop("NC_GW_PORT", None)
        env.pop("NC_STUB_PORT", None)
        env.pop("NC_DNS_PORT", None)

    if dns_mode == "pass":
        env["NC_DNS_MODE"] = "pass"
    else:
        env.pop("NC_DNS_MODE", None)

    cache_key = (dict(ports) if ports else None, dns_mode)
    if _SOFF is not None and _SOFF_ENV == cache_key:
        return _SOFF

    # 环境变量必须对子进程可见 —— start_services 用 os.environ.copy() 传参，
    # 所以这里**不回滚**环境变量，只在模块级缓存里记录端口组 + dns 模式。
    os.environ.update({k: v for k, v in env.items() if k.startswith("NC_")})

    if GATEWAY_DIR not in sys.path:
        sys.path.insert(0, GATEWAY_DIR)
    spec = importlib.util.spec_from_file_location("nc_start_offline", START_OFFLINE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nc_start_offline"] = mod
    spec.loader.exec_module(mod)

    _SOFF = mod
    _SOFF_ENV = cache_key
    return mod


def read_gateway_rewrite_ip():
    """读 gateway 日志，取最近一次 gate_list 改写目标（LOCAL_IP）。

    这是「NC_HIJACK_IP 是否真正注入」的唯一真相：gateway_stub 启动时会打印
    `gate_list 改写: GAME_IP=<录制解析的官服地址> -> LOCAL_IP=<ip|'(未设置,跳过)'>`。
    若 LOCAL_IP 为空，说明 gateway 没拿到 NC_HIJACK_IP → gatelist 不改写 →
    游戏拿原始云 IP 直连官服（"看起来离线其实连官服"）。
    """
    log = os.path.join(GATEWAY_DIR, "logs", "gateway.log")
    if not os.path.exists(log):
        return None
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception:
        return None
    target = None
    for ln in reversed(lines):
        if "gate_list 改写" in ln and "LOCAL_IP=" in ln:
            seg = ln.split("LOCAL_IP=", 1)[1]
            ip = seg.split()[0].rstrip(")")
            target = "" if ip.startswith("(") else ip
            break
    return target


def _read_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_state(patch):
    st = _read_state()
    st.update(patch)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print("[!] ops_link 写 state.json 失败: %s" % e)


def current_ports():
    """返回当前链路端口组（持久化优先，缺省回落到默认值）。"""
    p = (_read_state().get("ports") or {})
    out = {}
    for k in ("gw", "stub", "dns"):
        try:
            out[k] = int(p.get(k, DEFAULT_PORTS[k]))
        except (TypeError, ValueError):
            out[k] = DEFAULT_PORTS[k]
    return out


def _pids_on_port(port):
    """netstat 查占用端口的 PID（TCP LISTENING 与 UDP 都算）。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=20, encoding="utf-8", errors="replace",
                             creationflags=NO_WIN).stdout
    except Exception:
        return set()
    pids = set()
    for line in out.splitlines():
        if ":%d " % int(port) not in line:
            continue
        up = line.upper()
        if "LISTENING" in up or up.strip().startswith("UDP"):
            try:
                pids.add(line.split()[-1])
            except Exception:
                pass
    return pids


def link_status():
    """汇总离线链路状态（面板卡片直接渲染这个 dict）。

    返回结构：
      device   设备在线 / 序列号 / root 可用
      pc_ip    PC 在设备视角下的地址（自动探测）
      nat      设备侧 DNAT 规则原文与命中项
      services 三服监听状态
      game     游戏进程与 Lua 补丁状态
      ready    是否满足「离线可玩」判据
    """
    ports = current_ports()
    so = _load_start_offline(ports)

    # --- PC IP（劫持目标）---
    # 用设备侧解析（最权威），避免宿主虚拟网卡漂移时误用物理 WLAN IP（跨子网不可达）。
    pc_ip = so.PC_IP or ""
    try:
        _online = bool(so.device_online())
        dev_ip = so.device_ip() if _online else None
        pc_ip = so.resolve_hijack_ip(dev_ip)[0] or pc_ip
    except Exception:
        pass

    # --- 设备 ---
    device = {"online": False, "serial": "", "root": False}
    nat_lines = []
    try:
        device["online"] = bool(so.device_online())
        device["serial"] = so.device_serial() if device["online"] else ""
        if device["online"]:
            nat_out = so.sh_su("iptables -t nat -S OUTPUT", timeout=10)
            nat_lines = [ln.strip() for ln in (nat_out or "").splitlines()
                         if "-A OUTPUT" in ln]
            device["root"] = bool(nat_out) and "Permission denied" not in nat_out
    except Exception as e:
        print("[!] ops_link 设备探测异常: %s" % e)

    # --- DNAT 规则命中判定 ---
    nat_text = "\n".join(nat_lines)
    # 游戏(7001) DNAT 实际指向的 IP（防「DNAT 目标填错物理 WLAN IP」复发）
    target_ip = ""
    for ln in nat_lines:
        if "--dport 7001" in ln and "DNAT" in ln:
            m = re.search(r"--to-destination\s+(\d+\.\d+\.\d+\.\d+)", ln)
            if m:
                target_ip = m.group(1)
    # 443 规则是否带 `-d <pc_ip>` 作用域（漏掉会把 bugly 等无关域名一并劫持 → SSLPeerUnverifiedException）
    https_scoped = False
    for ln in nat_lines:
        if "--dport 443" in ln and "DNAT" in ln and ("-d %s" % pc_ip) in ln:
            https_scoped = True
    nat = {
        "rules": nat_lines,
        "count": len(nat_lines),
        "dns": "--dport 53 -j DNAT" in nat_text,
        "https": "--dport 443 -j DNAT" in nat_text,
        "https_scoped": https_scoped,
        "game": (so.GAME_IP in nat_text and "--dport 7001" in nat_text),
        "target_ip": target_ip,
        "target_ok": bool(target_ip) and target_ip == pc_ip,
        "targets_ok": ((":%d" % ports["gw"]) in nat_text and
                       (":%d" % ports["stub"]) in nat_text),
    }

    # --- NC_HIJACK_IP 一致性（gateway 是否真的把 gatelist 改写到本地 IP）---
    gw_rewrite = read_gateway_rewrite_ip()
    hijack = {
        "gateway_rewrite_ip": gw_rewrite,
        "rewrite_enabled": bool(gw_rewrite),
        # 网关改写目标 == 设备侧 DNAT 目标 == 设备视角 PC IP，三者必须一致
        "consistent": bool(gw_rewrite) and gw_rewrite == pc_ip
                      and nat.get("target_ok"),
    }

    # --- filter 表 443 REJECT 残留（PITFALLS L1：切回官服时的隐形杀手）---
    filter_reject, reject_rule = False, ""
    try:
        if device.get("online"):
            filter_reject, reject_rule = _filter_reject_present(so)
    except Exception:
        pass

    # --- 三服 ---
    services = []
    for name, _cmd, _log, port, proto in so.SERVICES:
        pids = sorted(_pids_on_port(port))
        services.append({"name": name, "port": int(port), "proto": proto,
                         "listening": bool(pids), "pids": pids})
    all_svc_up = all(s["listening"] for s in services)

    # --- 游戏进程 ---
    game = {"running": False, "pid": None, "patched": False}
    try:
        pid = so.game_pid()
        if pid:
            st = so.load_state()
            game = {"running": True, "pid": int(pid),
                    "patched": st.get("patched_pid") == pid,
                    "patched_at": st.get("patched_at")}
    except Exception:
        pass

    ready = bool(device["online"] and nat["game"] and nat["https"] and nat["https_scoped"]
                and nat["target_ok"] and hijack.get("consistent") and all_svc_up)
    return {
        "ok": True,
        "ports": ports,
        "pc_ip": pc_ip,
        "device": device,
        "nat": nat,
        "hijack": hijack,
        "filter_reject": filter_reject,
        "reject_rule": reject_rule,
        "services": services,
        "services_up": all_svc_up,
        "game": game,
        "ready": ready,
    }


# ============================================================
# 一键重连：重配设备转发 + 重启 PC 三服
# ============================================================
def _kill_port(port):
    """按端口结束占用进程；返回被杀掉的 PID 列表。"""
    killed = []
    for pid in sorted(_pids_on_port(port)):
        subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True,
                       creationflags=NO_WIN)
        killed.append(pid)
    return killed


def link_reconnect(gw_port=None, stub_port=None, dns_port=None,
                   stop_old=True, restart_device=True, dns_mode="hijack"):
    """一键把离线链路接回来（默认离线/劫持模式）。

    步骤：
      1. 停掉旧的三服（按端口 taskkill；失败不致命 —— 可能是管理员权限）
      2. 以目标端口组重新拉起 DNS / 网关 / 游戏 stub（dns_mode 决定 DNS 劫持/透传）
      3. 重配设备侧 iptables DNAT（幂等：先 `-F OUTPUT` 再写规则）
      4. 端口组 + dns 模式持久化到 gateway/state.json

    dns_mode:
      "hijack"（默认）→ DNS 劫持 *.sunborngame.com + OSS，gatelist 改写到本地（离线）
      "pass"          → DNS 透传上游，配合清 DNAT 即「切回官服」

    返回 {"ok": bool, "detail": str, "ports": {...}, "steps": [...]}
    """
    ports = current_ports()
    if gw_port:
        ports["gw"] = int(gw_port)
    if stub_port:
        ports["stub"] = int(stub_port)
    if dns_port:
        ports["dns"] = int(dns_port)

    steps = []
    warnings = []

    # --- 1) 先按旧端口停服（避免新旧抢端口；同时保证切回离线时 pass 态 dns 被重启）---
    old = current_ports()
    if stop_old:
        for name, port in (("dns", old["dns"]), ("gateway", old["gw"]),
                           ("stub", old["stub"])):
            killed = _kill_port(port)
            steps.append("停 %s(:%d) → %s" % (
                name, port, ("杀 " + ",".join(killed)) if killed else "本无进程"))

    # --- 2) 载入新端口组并起服 ---
    # ⚠️ 不需要手工改写 so.SERVICES：`_load_start_offline()` 先设了
    # NC_GW_PORT / NC_STUB_PORT / NC_DNS_PORT / NC_DNS_MODE 环境变量再 import，
    # 而 start_offline.py 的 GW_PORT / STUB_PORT / SERVICES 都是**模块级常量**，
    # 在 exec_module 时就已按新环境变量求值（argv 与 port 都是对的）。
    so = _load_start_offline(ports, dns_mode=dns_mode)

    # 劫持目标解析（带跨子网护栏，杜绝「填错物理 WLAN IP」复发）：
    # NC_PC_IP 显式指定优先并校验；否则用设备侧解析（最权威）。
    dev_ip = so.device_ip() if so.device_online() else None
    if so.PC_IP:
        ok, reason = so.validate_hijack_ip(so.PC_IP, dev_ip)
        if not ok:
            return {"ok": False, "detail": "NC_PC_IP 校验失败：" + reason,
                    "ports": ports, "steps": steps}
        pc_ip = so.PC_IP
    else:
        pc_ip, src = so.resolve_hijack_ip(dev_ip)
    if not pc_ip:
        return {"ok": False, "detail": "解析不到与设备同网段的可达宿主地址（%s）；"
                "请检查宿主虚拟网卡（通常 172.16.1.x）是否已启用，或用 NC_PC_IP 显式指定"
                "设备在虚拟网内能到达的宿主地址" % src,
                "ports": ports, "steps": steps}

    try:
        so.start_services(pc_ip)
        steps.append("启动三服（dns:%d gateway:%d stub:%d · DNS=%s）"
                     % (ports["dns"], ports["gw"], ports["stub"], dns_mode))
    except Exception as e:
        return {"ok": False, "detail": "启动服务失败: %s" % e,
                "ports": ports, "steps": steps}

    # --- 3) 重配设备侧转发（仅离线/劫持模式需要；透传模式不下 DNAT）---
    if dns_mode == "hijack" and restart_device:
        try:
            if not so.device_online():
                warnings.append("设备未连接，跳过设备侧转发配置")
                steps.append("设备未连接 → 跳过 DNAT")
            else:
                so.device_setup(pc_ip)
                steps.append("重配设备 DNAT → %s（dns %d / https %d / game %d）"
                             % (pc_ip, ports["dns"], ports["gw"], ports["stub"]))
        except Exception as e:
            warnings.append("设备侧转发配置失败: %s" % e)
            steps.append("设备侧转发失败: %s" % e)
    else:
        steps.append("透传模式：不下设备 DNAT（走真实链路）")

    # --- 4) 持久化端口组 + dns 模式 ---
    _write_state({"ports": ports, "dns_mode": dns_mode,
                  "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})

    # --- 5) 复核 ---
    st = link_status()
    if dns_mode == "hijack":
        detail = "离线链路已接回：%s" % ("就绪" if st["ready"] else "仍未就绪")
    else:
        detail = "已切回官服：DNAT 清空 + DNS 透传，客户端将直连真实服务器"
    if warnings:
        detail += "；" + "；".join(warnings)
    return {"ok": True, "detail": detail, "ports": ports, "steps": steps,
            "status": st}


def _filter_reject_present(so):
    """检测 filter 表是否残留全局 443 REJECT（PITFALLS L1）。

    P3 断网登录时代加的 `-A OUTPUT ! -d <PC>/32 -p tcp --dport 443 -j REJECT`
    会让清完 nat 表后官服仍「服务连接失败」—— master 的 device_cleanup 漏删它。
    返回 (是否存在, 规则原文)。
    """
    try:
        out = so.sh_su("iptables -S OUTPUT", timeout=10) or ""
    except Exception:
        return False, ""
    for ln in out.splitlines():
        if "--dport 443" in ln and "REJECT" in ln:
            return True, ln.strip()
    return False, ""


def link_to_official():
    """切回官服：清设备 DNAT/残留 + DNS 透传（stop_old 仅杀 dns，gateway/stub 保留）。

    清理项（顺序对齐 PITFALLS L3 实测清单，缺一即「服务连接失败」）：
      1. nat 表全清（含 53/443/7001 的 DNAT）
      2. filter 表删全局 443 REJECT（L1，master device_cleanup 的遗漏）
      3. 摘 lo 上绑的官服 IP（H19 方案切换残留）
    DNS 切 pass 透传。CA bind mount 保留（多一个信任锚不碍官服 TLS，
    且切回离线时 device_setup 会幂等复用，免去重装）。

    用途：补录真实下行帧 / 官方账号验证。返回结构同 link_reconnect。
    """
    ports = current_ports()
    so = _load_start_offline(ports, dns_mode="pass")
    steps = []
    warnings = []

    # --- 1) 清空设备侧 DNAT + 残留（L3 实测清单 1-3 步）---
    if so.device_online():
        so.sh_su("iptables -t nat -F OUTPUT")
        steps.append("清空设备 nat 表 DNAT（53/443/7001 回真实链路）")

        hit, rule = _filter_reject_present(so)
        if hit and rule.startswith("-A "):
            # 用 -S 回读的规则原文精确删除（iptables -D 需完整匹配）
            so.sh_su("iptables -D " + rule[len("-A "):])
            hit2, _ = _filter_reject_present(so)
            steps.append("删 filter 表 443 REJECT 残留 → %s" % ("已删" if not hit2 else "删除失败"))
            if hit2:
                warnings.append("filter 表 443 REJECT 删除失败，官服 HTTPS 可能仍被设备自身拒绝")
        else:
            steps.append("filter 表无 443 REJECT 残留")

        out = so.sh_su("ip addr del %s/32 dev lo 2>&1" % so.GAME_IP)
        if "Cannot assign" not in out and "not found" not in out.lower():
            steps.append("摘 lo 上的官服 IP（%s/32）" % so.GAME_IP)
    else:
        warnings.append("设备未连接，跳过设备侧清理；PC 侧 DNS 仍切到透传")

    # --- 2) 仅把 dns 重启为 PASS（透传）模式；gateway/stub 保持运行（无害，随时可切回）---
    old = current_ports()
    _kill_port(old["dns"])
    try:
        dev_ip = so.device_ip() if so.device_online() else None
        if so.PC_IP:
            pc_ip = so.PC_IP
        else:
            pc_ip, _ = so.resolve_hijack_ip(dev_ip)
        pc_ip = pc_ip or so.PC_IP or ""
        so.start_services(pc_ip)   # 仅 dns 被重启（pass 模式）；gateway/stub 端口在监听被跳过
        steps.append("dns_stub 重启为 PASS（透传）模式")
    except Exception as e:
        return {"ok": False, "detail": "DNS 重启失败: %s" % e,
                "ports": ports, "steps": steps}

    _write_state({"dns_mode": "pass", "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})

    st = link_status()
    detail = "已切回官服：DNAT 清空 + filter REJECT 清理 + DNS 透传；客户端将直连真实服务器（用于补录/官方验证）"
    if warnings:
        detail += "；" + "；".join(warnings)
    return {"ok": True, "detail": detail, "ports": ports, "steps": steps, "status": st}


# ============================================================
# 独立运行（便于命令行排查）
# ============================================================
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="离线链路运维（设备转发 + PC 三服）")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["status", "reconnect", "official"])
    ap.add_argument("--gw", type=int, default=None)
    ap.add_argument("--stub", type=int, default=None)
    ap.add_argument("--dns", type=int, default=None)
    ap.add_argument("--no-device", action="store_true")
    a = ap.parse_args()

    if a.cmd == "status":
        print(json.dumps(link_status(), ensure_ascii=False, indent=1))
    elif a.cmd == "official":
        r = link_to_official()
        for s in r.get("steps", []):
            print("  ·", s)
        print(r.get("detail"))
        sys.exit(0 if r.get("ok") else 1)
    else:
        r = link_reconnect(gw_port=a.gw, stub_port=a.stub, dns_port=a.dns,
                           restart_device=not a.no_device)
        for s in r.get("steps", []):
            print("  ·", s)
        print(r.get("detail"))
        sys.exit(0 if r.get("ok") else 1)
