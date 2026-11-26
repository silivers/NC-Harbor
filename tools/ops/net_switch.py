#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⭐ 一键网络切换（离线 ↔ 官服）——**唯一入口**。

为什么要有这个脚本（原来繁琐在哪）：
  · 离线要点 `start_offline.py start/restart`、面板「一键重连」，官服要点
    `ops_link.py official`、面板「切回官服」，两个入口参数/语义都不对称；
  · 切官服只清了 iptables，**漏了设备 DNS 属性与 netd resolver**：
    离线劫持期留下的 `net.dns1=<pc_ip>` 让 Unity cURL 解析超时
    （`Curl error 28: Resolving timed out` → 「无法连接网络」），
    要人肉 `setprop net.dns1/2/3` + `ndc resolver setnetdns`（PITFALLS L4）；
  · 切回离线还要重新拉三服、重配 DNAT、重挂 CA、重打三个 Lua 补丁；
  · 切换后游戏必须**冷启动**，断线弹窗点不动；官服还得过 Mica SDK 登录；
  · `gateway/state.json` 的 dns_mode 常与设备实际状态不一致，不能当判据。

设计原则：
  1. **以设备事实判模式**，不信 state.json：nat 有 4 条 DNAT + dns=hijack → 离线；
     nat 空 + 公网 DNS → 官服；混合 → inconsistent（给出修复建议）。
  2. 不复制既有逻辑：设备侧 DNAT/CA 用 `start_offline.device_setup()`，
     L3 全清单用 `ops_link.link_to_official()`，离线用 `link_reconnect()`。
  3. 每个方向都是**幂等全量收敛**，不是增量补丁：无论当前是什么残局，
     跑一次就到目标态。

用法：
    python tools/ops/net_switch.py status
    python tools/ops/net_switch.py offline                # → 离线（含补丁）
    python tools/ops/net_switch.py official              # → 官服（含 DNS 修复）
    python tools/ops/net_switch.py toggle                # 按当前模式切到另一端
    python tools/ops/net_switch.py offline --relaunch-game --patch
    python tools/ops/net_switch.py official --relaunch-game
    python tools/ops/net_switch.py status --json

可选参数：
    --relaunch-game   切换后冷启动游戏（离线会自动点「开始游戏」并打补丁；
                      官服只冷启到标题页，SDK 登录需本人操作）
    --patch/--no-patch 离线方向是否打三个 Lua 补丁（默认打，需游戏在跑）
    --dns-servers     官服 DNS，默认 119.29.29.29,223.5.5.5,114.114.114.114
    --no-device       只做 PC 侧（排查用，真机切换不要用）

面板：POST /api/net/switch {"target":"toggle|offline|official", ...}
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import json
import os
import sys
import threading
import time

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import ops_link  # noqa: E402

PUBLIC_DNS = ["119.29.29.29", "223.5.5.5", "114.114.114.114"]
GAME_PKG = "com.sunborn.neuralcloud.cn"
TAP_START_GAME = (683, 631)          # 标题页「开始游戏」(1280x720)


def _so(dns_mode=None):
    return ops_link._load_start_offline(ops_link.current_ports(),
                                       dns_mode=dns_mode)


# ============================================================
# 设备事实探测（模式的唯一真相源）
# ============================================================
def probe():
    so = _so()
    st = {"device_online": bool(so.device_online())}
    if not st["device_online"]:
        st.update(mode="unknown", reasons=["adb 设备未连接"],
                  next_actions=["连接模拟器后重跑 `net_switch.py status`"])
        return st

    nat = so.sh_su("iptables -t nat -S OUTPUT", timeout=10) or ""
    rules = [x.strip() for x in nat.splitlines() if "-A OUTPUT" in x]
    dns_props = {}
    for k in ("net.dns1", "net.dns2", "net.dns3"):
        dns_props[k] = (so.sh("getprop " + k, timeout=8) or "").strip()
    hit, reject_rule = ops_link._filter_reject_present(so)
    lo = so.sh_su("ip addr show lo", timeout=8) or ""
    ca = "db571f82" in (so.sh_su("ls /system/etc/security/cacerts/", timeout=8) or "")
    services = [{"name": n, "port": int(p), "proto": pr,
                 "listening": bool(ops_link._pids_on_port(p))}
                for n, _c, _l, p, pr in so.SERVICES]
    ok_traffic, why_traffic = so.stub_has_traffic()
    game_pid = so.game_pid()
    state = ops_link._read_state()

    st.update(
        nat_rules=rules, nat_count=len(rules),
        dns_props=dns_props, dns_mode_state=state.get("dns_mode"),
        filter_reject=hit, reject_rule=reject_rule,
        lo_has_game_ip=(so.GAME_IP in lo), ca_mounted=ca,
        services=services, services_up=all(x["listening"] for x in services),
        stub_traffic=ok_traffic, stub_traffic_why=why_traffic,
        game_running=bool(game_pid), game_pid=game_pid,
        game_patched=(state.get("patched_pid") == game_pid and bool(game_pid)),
    )

    public = any(d in dns_props.get("net.dns1", "") for d in PUBLIC_DNS)
    hijack = st["nat_count"] >= 4 and any("--dport 53" in r for r in rules)
    if hijack and state.get("dns_mode") != "hijack":
        st["mode"] = "inconsistent"
        st["reasons"] = ["设备有离线 DNAT，但 state.json 的 dns_mode=%s（应为 hijack）"
                         % state.get("dns_mode")]
        st["next_actions"] = ["跑 `net_switch.py offline` 全量收敛"]
    elif hijack:
        st["mode"] = "offline"
        st["reasons"] = ["设备 DNAT %d 条（含 53/443/7001）" % st["nat_count"]]
        st["next_actions"] = ["stub 有上行流量才算真离线（P3）",
                              "补丁守护（patchd）常驻时游戏重启会自动重打十补丁；"
                              "未起守护才需 `net_switch.py offline --patch`"]
    elif st["nat_count"] == 0 and public:
        st["mode"] = "official"
        st["reasons"] = ["设备 nat 表为空 + DNS 指向公网"]
        st["next_actions"] = ["官服登录需本人过 Mica SDK（token 失效要短信/密码）"]
    elif st["nat_count"] == 0:
        st["mode"] = "official_dns_broken"
        st["reasons"] = ["nat 已清但 net.dns1=%s 不是公网 DNS → Unity cURL 会超时"
                         % dns_props.get("net.dns1")]
        st["next_actions"] = ["跑 `net_switch.py official` 修复 netd resolver（L4）"]
    else:
        st["mode"] = "inconsistent"
        st["reasons"] = ["nat 规则 %d 条，既非完整离线也非清空" % st["nat_count"]]
        st["next_actions"] = ["跑 `net_switch.py offline` 或 `official` 全量收敛"]

    # 残局提示：模式对了但服务/流量/补丁没跟上，直接给修复命令
    if not st["services_up"]:
        st["next_actions"].append(
            "三服未全在 → 普通终端跑 `net_switch.py offline --no-patch`；"
            "agent 沙箱内 detached 子进程会被回收（G9），需后台常驻任务持有")
    if st["mode"] == "offline" and not st["stub_traffic"]:
        st["next_actions"].append("stub 无上行流量 → 游戏需冷启动重登"
                                  "（`net_switch.py offline --relaunch-game`）")
    if st["mode"] == "offline" and st["game_running"] and not st["game_patched"]:
        st["next_actions"].append("Lua 补丁未打 → `start_offline.py patch`")
    return st


# ============================================================
# 官服方向：补上 L3 清单缺失的 DNS resolver 修复（PITFALLS L4）
# ============================================================
def restore_public_dns(so, servers, net_ids=(100, 101, 99)):
    """清掉离线劫持期残留的设备 DNS，恢复 netd 实际解析器。

    `setprop` 只改属性、Unity cURL 仍走 netd 的旧 resolver（本轮实测
    `Curl error 28`），必须再 `ndc resolver setnetdns`。netId 随模拟器网络
    变化，逐个尝试常见值；不因单条命令失败中断整个切换。
    """
    steps = []
    s1, s2, s3 = (servers + PUBLIC_DNS)[:3]
    out = so.sh_su("setprop net.dns1 %s; setprop net.dns2 %s; setprop net.dns3 %s"
                   % (s1, s2, s3), timeout=10)
    steps.append("setprop net.dns1/2/3 → %s %s %s" % (s1, s2, s3))
    ok_ndc = False
    for nid in net_ids:
        r = so.sh_su('ndc resolver setnetdns %d "" %s %s %s' % (nid, s1, s2, s3),
                     timeout=10) or ""
        if "500" not in r and "unknown command" not in r.lower():
            ok_ndc = True
            steps.append("ndc resolver setnetdns %d → 生效" % nid)
            break
    if not ok_ndc:
        steps.append("ndc resolver 未生效（该模拟器 netd 可能不支持），"
                     "仅 setprop 可能不足以让 Unity 解析 → 冷启后看 logcat Curl error")
    after = (so.sh("getprop net.dns1", timeout=8) or "").strip()
    steps.append("回读 net.dns1 = %s" % after)
    return {"ok": after == s1, "steps": steps, "netd": ok_ndc,
            "detail": out.strip()[:120]}


def relaunch_game(so, click_start=False, wait=25, before_start=None):
    """冷启动游戏：断线弹窗在冻结态点不动，只能 force-stop + monkey。

    before_start: 可选回调 ``(so) -> None``，在「开始游戏」之前调用。用来把 Lua
    补丁抢在登录期 33702 活动帧初始化之前注入 —— 活动帧只在收到 33702 时
    初始化一次，登录后再注入的 pcall 补丁救不了已经发生的崩溃（2026-11-17
    实证：崩溃 23:44:47、补丁 23:45:29）。官服流程不传、行为不变。
    """
    steps = []
    so.sh("am force-stop %s" % GAME_PKG, timeout=15)
    time.sleep(2)
    so.sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % GAME_PKG,
          timeout=20)
    steps.append("force-stop + monkey 冷启动游戏")
    time.sleep(wait)
    if before_start is not None:
        before_start(so)
    if click_start:
        so.sh("input tap %d %d" % TAP_START_GAME, timeout=10)
        steps.append("点「开始游戏」(%d,%d)，等待登录" % TAP_START_GAME)
        time.sleep(22)
    else:
        steps.append("冷启到标题页（官服 SDK 登录需本人操作，不代做）")
    return steps


# ============================================================
# 两个方向：全量收敛
# ============================================================
def switch_official(opts):
    steps, warnings = [], []
    r = ops_link.link_to_official()
    if not r.get("ok"):
        return {"ok": False, "target": "official",
                "detail": r.get("detail"), "steps": r.get("steps", [])}
    steps.extend(r.get("steps", []))

    so = _so(dns_mode="pass")
    if so.device_online():
        dns = restore_public_dns(so, opts.dns_servers)
        steps.extend(dns["steps"])
        if not dns["ok"]:
            warnings.append("net.dns1 回读不符，官服初始化可能仍超时")
        if not dns["netd"]:
            warnings.append("netd resolver 未确认生效（L4）")
    else:
        warnings.append("设备未连接，跳过 DNS 修复")

    ops_link._write_state({"link_mode": "official", "dns_mode": "pass",
                           "switched_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    steps.append("状态标记 link_mode=official")

    if opts.relaunch_game:
        try:
            steps.extend(relaunch_game(so, click_start=False))
        except Exception as e:
            warnings.append("冷启动游戏失败: %s" % e)

    after = probe()
    ok = after.get("mode") in ("official",) and not after.get("filter_reject")
    if after.get("mode") == "official_dns_broken":
        ok = False
        warnings.append("设备 DNS 仍指向旧地址，官服会报「无法连接网络」")
    if opts.json:
        out = {"ok": ok, "target": "official", "steps": steps,
               "warnings": warnings, "detail": _detail(ok, "官服", after),
               "before": r.get("status", {}).get("ready"), "after": after}
    else:
        out = {"ok": ok, "target": "official", "steps": steps,
               "warnings": warnings, "detail": _detail(ok, "官服", after)}
    return out


def switch_offline(opts):
    steps, warnings = [], []
    r = ops_link.link_reconnect(restart_device=not opts.no_device,
                                dns_mode="hijack")
    if not r.get("ok"):
        return {"ok": False, "target": "offline",
                "detail": r.get("detail"), "steps": r.get("steps", [])}
    steps.extend(r.get("steps", []))
    ops_link._write_state({"link_mode": "offline", "dns_mode": "hijack",
                           "switched_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    steps.append("状态标记 link_mode=offline（dns 已回劫持模式）")

    so = _so(dns_mode="hijack")
    patched_early = {"ok": False}
    if opts.relaunch_game:
        def _early_patch(session, box=patched_early):
            if not opts.patch:
                return
            # 标题页 xLua 已起来、但 33702 还没到 —— 在这里注入才能兜住
            # 登录期活动帧的 ChangeFunc 崩溃（活动帧只初始化一次）。
            # ⚠️ 必须自带 try（2026-11-18 审查 M1）：本回调抛异常会冒泡出
            # relaunch_game，被 switch_offline 的 except 捕获 → steps.extend 不执行
            # → 游戏已 force-stop 重启但**不点「开始游戏」**，停在标题页且只有
            # 一条模糊 warning。补丁失败只应降级到登录后重试，不该中断冷启。
            try:
                box["ok"] = bool(session.do_patch(wait_game=opts.wait))
                box["step"] = ("标题页提前注入 Lua 补丁（抢在 33702 活动帧初始化前）"
                               "→ %s" % ("成功" if box["ok"] else "未全生效"))
            except Exception as e:
                box["ok"] = False
                box["step"] = ("标题页提前注入 Lua 补丁失败（%s）→ 登录后重试" % e)
        try:
            rs = relaunch_game(so, click_start=True, before_start=_early_patch)
            if patched_early.get("step"):
                # 回调在 relaunch_game 内部执行，显示的步骤要插回「点开始游戏」之前
                idx = next((i for i, s in enumerate(rs) if "开始游戏" in s), len(rs))
                rs.insert(idx, patched_early["step"])
            steps.extend(rs)
        except Exception as e:
            warnings.append("冷启动游戏失败: %s" % e)

    if opts.patch and not patched_early["ok"]:
        # 未冷启（游戏已在大厅）或标题页注入失败时的兜底路径。
        # 冷启动后 xLua 模块是渐进 require 的：首轮常出现「前两个补丁抓不到
        # 确认、第三个才成功」（本轮实测）。失败时等 20s 整体重试一轮，
        # 避免用户还得手动补一条 `start_offline.py patch`。
        # 探针单次最坏 180s，4 补丁×3 试可能拖 30+ 分钟 —— 加硬上限，
        # 超时视为未生效转后台/警告，绝不无限期占住调用方（面板请求）。
        okp = False
        for attempt in (1, 2):
            box = {}
            th = threading.Thread(
                target=lambda b=box: b.setdefault(
                    "ok", bool(so.do_patch(wait_game=opts.wait))),
                daemon=True)
            th.start()
            th.join(timeout=opts.wait + 300)
            if th.is_alive():
                warnings.append(
                    "Lua 补丁探针超过 %ds 未返回（游戏可能仍在加载），已跳过等待；"
                    "游戏就绪后用「重打补丁」按钮或 `start_offline.py patch` 补打"
                    % (opts.wait + 300))
                steps.append("注入四个 Lua 补丁（第 %d 轮）→ 超时跳过" % attempt)
                break
            okp = bool(box.get("ok"))
            steps.append("注入四个 Lua 补丁（第 %d 轮）→ %s"
                         % (attempt, "成功" if okp else "未全生效"))
            if okp:
                break
            if attempt == 1 and opts.relaunch_game:
                steps.append("Lua 运行时尚未就绪，等 20s 后整体重试")
                time.sleep(20)
        if not okp:
            warnings.append("Lua 补丁仍未全生效；可手动跑 "
                            "`start_offline.py patch`（游戏已就绪时通常一次过）")
    elif not opts.patch:
        steps.append("跳过 Lua 补丁（--no-patch）")
    else:
        steps.append("标题页已提前注入，跳过登录后的重复注入")

    after = probe()
    ok = bool(after.get("mode") == "offline" and after.get("services_up")
              and after.get("nat_count", 0) >= 4)
    out = {"ok": ok, "target": "offline", "steps": steps,
           "warnings": warnings, "detail": _detail(ok, "离线", after)}
    if opts.json:
        out["after"] = after
    return out


def _detail(ok, name, after):
    base = "已切到%s（%s）" % (name, "收敛完成" if ok else "仍有残留，见 warnings")
    extra = "；stub 上行流量：%s" % ("有" if after.get("stub_traffic") else "无")
    if name == "官服":
        extra = "；设备 DNS=%s" % after.get("dns_props", {}).get("net.dns1", "?")
    return base + extra


def switch_toggle(opts):
    cur = probe().get("mode")
    target = "official" if cur in ("offline", "inconsistent") else "offline"
    r = switch_official(opts) if target == "official" else switch_offline(opts)
    r["from_mode"] = cur
    r["target"] = target
    return r


# ============================================================
# 输出 / CLI
# ============================================================
def show(result, as_json=False):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
        return
    print("[*] 目标：%s  %s" % (result.get("target", "?"),
                            "OK" if result.get("ok") else "FAILED"))
    for s in result.get("steps", []):
        print("   ·", s)
    for w in result.get("warnings", []):
        print("   [!]", w)
    print("[*]", result.get("detail", ""))


def show_status(as_json=False):
    p = probe()
    if as_json:
        print(json.dumps(p, ensure_ascii=False, indent=1, default=str))
        return p
    print("[*] 当前网络模式：%s" % p["mode"].upper())
    for r in p.get("reasons", []):
        print("   依据：", r)
    print("  设备在线=%s  nat 规则=%d  filter REJECT=%s  lo官服IP=%s  CA=%s"
          % (p["device_online"], p.get("nat_count", 0),
             p.get("filter_reject"), p.get("lo_has_game_ip"), p.get("ca_mounted")))
    print("  设备 DNS：%s  state.dns_mode=%s"
          % (p.get("dns_props"), p.get("dns_mode_state")))
    print("  三服：%s  stub 上行=%s  游戏=%s 补丁=%s"
          % ("全在" if p.get("services_up") else "有缺",
             p.get("stub_traffic"), p.get("game_running"),
             p.get("game_patched")))
    print("  下一步：")
    for a in p.get("next_actions", []):
        print("    -", a)
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["status", "offline", "official", "toggle"])
    ap.add_argument("--json", action="store_true", help="输出 JSON（面板/脚本用）")
    ap.add_argument("--relaunch-game", action="store_true", help="切换后冷启动游戏")
    ap.add_argument("--patch", dest="patch", action="store_true", default=True,
                    help="离线方向打四个 Lua 补丁（默认）")
    ap.add_argument("--no-patch", dest="patch", action="store_false")
    ap.add_argument("--no-device", action="store_true", help="只做 PC 侧")
    ap.add_argument("--wait", type=int, default=120, help="补丁等待游戏进程秒数")
    ap.add_argument("--dns-servers", default=",".join(PUBLIC_DNS),
                    help="官服 DNS，逗号分隔")
    opts = ap.parse_args()
    opts.dns_servers = [x.strip() for x in opts.dns_servers.split(",") if x.strip()]

    if opts.cmd == "status":
        p = show_status(opts.json)
        sys.exit(0 if p.get("mode") != "unknown" else 1)

    fn = {"offline": switch_offline, "official": switch_official,
          "toggle": switch_toggle}[opts.cmd]
    try:
        r = fn(opts)
    except Exception as e:
        r = {"ok": False, "target": opts.cmd,
             "detail": "切换异常: %s" % e, "steps": [], "warnings": [str(e)]}
    show(r, opts.json)
    sys.exit(0 if r.get("ok") else 1)


if __name__ == "__main__":
    main()
