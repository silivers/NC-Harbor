#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云图计划离线服务端 · 一键生命周期管理（P4.5）。

用法:
    python start_offline.py                 启动 PC 三服务 + 配置设备侧
    python start_offline.py start --patch   同上，并等游戏起来后自动打 Lua 剧情补丁
    python start_offline.py status          六项体检（离线是否真的生效）
    python start_offline.py patch           只打 Lua 剧情回顾补丁（游戏每次重启后需重打）
    python start_offline.py stop            停止 PC 侧三服务
    python start_offline.py stop --all      同上 + 清设备侧残留(iptables/CA/ncofflined/lo IP)

PC 侧服务（全部 detached，脚本退出后仍存活，日志见 p3/logs/）：
    dns_stub.py        :15353 —— DNS 劫持 *.sunborngame.com + OSS 域名 → PC（非特权口，避 Windows <1024 需管理员）
    gateway_stub.py    :8443  —— HTTPS 登录网关（回放 gateway_rec.json）
    ../server/nc_server.py :17001 —— 游戏协议 stub（全解锁注入；7001 在 Windows 保留区间，改 17001）

设备侧（每次模拟器重启后需要重做，本脚本自动执行）：
    iptables nat: DNS/443/7001 → PC
    CA bind mount（/system 只读绕过）

Lua 补丁（进程级，游戏重启即失效）：
    ncoffline/scripts/actbook_unlock.lua —— 剧情回顾 / 行动记录全解锁显示层兜底
    注意：真机部署下 frida 与 stub 同处一个 Python（都装在运行本脚本的解释器里），
    故 patch 直接用 sys.executable 调起，无需区分运行环境。

判据提醒（PITFALLS）：「游戏能玩」不能证明离线生效——官服还活着。
    唯一可靠依据是**本地 stub 有没有流量**，见 status 第 6 项。
"""
import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 本脚本可经 nc.py 以子进程启动（此时 sys.path 只有 gateway/，不含仓库根），
# 必须先显式注入项目根，否则下面的 nc_bootstrap / nc_runtime 导入会失败。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import nc_bootstrap  # noqa: E402  项目根：唯一路径真相源
import nc_runtime  # noqa: E402  同目录：官服地址/端口/宿主 IP 的唯一真相源

HERE = nc_runtime.GATEWAY
ROOT = nc_bootstrap.ROOT
STUB = nc_bootstrap.SERVER
PROJ = os.path.dirname(ROOT)                      # 兼容保留（发版补丁已迁到 gateway/lua）
NCOFF = os.path.join(PROJ, "ncoffline")
LUA_DIR = os.path.join(HERE, "lua")         # 发版自包含：客户端 Lua 补丁随仓库走
LOGDIR = os.path.join(HERE, "logs")
STATE = nc_runtime.STATE_FILE

# 短命子进程（adb / taskkill / ipconfig / 解释器探活）的进程创建 flag。
#
# 2026-11-21 真机实测（桌面上每 15 秒弹一个 cmd 窗口，"一直弹cmd"）：
#   patchd 起在 DETACHED_PROCESS（无控制台），它每 15s 调 `adb devices` +
#   `adb shell pidof`；**无控制台父进程生控制台子进程时，Windows 会给子进程
#   分配一个新的可见控制台**（探针实测子进程 GetConsoleWindow()=196876 ≠ 0）
#   ⇒ 每次探测都在用户桌面上闪出一个命令行窗口。
#   加 CREATE_NO_WINDOW 后子进程 hwnd=0，窗口不再出现。
#
# ⚠️ CREATE_NO_WINDOW **只用于短命子进程**。常驻三服 / patchd 本身必须继续用
#   DETACHED_PROCESS（start_services / start_patchd）：前者只隐藏窗口、不脱离父
#   进程组，父进程（会话 Job）一死就"父死子亡"（2026-11-13 踩过，见 web_admin 注释）。
#   两件事正交：常驻进程要「活得久」（DETACHED），短命子进程要「不弹窗」（NO_WIN）。
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# 单一 Python：运行本脚本的解释器即用于启动全部 PC 服务（stub/gateway/dns）。
# 真机部署只需一个装有 protobuf(+frida) 的 Python，不再区分 venv / 系统 Python。
# 但脚本可能被「无依赖的托管 Python」误启动，故用 best_python() 自动回退到
# 装好 protobuf+frida 的系统 Python；WB_PY_DIR 仍可作显式覆盖，优先级最高。
def best_python():
    """返回能跑本项目的 Python：需同时可 import google.protobuf 与 frida。

    优先顺序：WB_PY_DIR 环境变量 → 当前解释器(sys.executable) → PATH 上的
    python/python3/py → Windows 常见安装位（AppData\\Local\\Programs\\Python\\
    Python3*）/ C:\\Windows\\py.exe。这样即使脚本被「无依赖的托管 Python」启动，
    也会自动回退到装好依赖的系统 Python，避免「找不到 frida / 缺 protobuf」。
    若全都不可用，兜底返回 sys.executable（让错误尽早暴露）。
    """
    cands = []
    env_py = os.environ.get("WB_PY_DIR", "").strip()
    if env_py:
        cands.append(env_py)
    cands += [
        sys.executable,
        os.path.join(os.path.dirname(sys.executable), "python.exe"),
        "python",
        "python3",
        "py",
    ]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            root = os.path.join(local, "Programs", "Python")
            try:
                for d in sorted(os.listdir(root)):
                    if d.lower().startswith("python"):
                        cands.append(os.path.join(root, d, "python.exe"))
            except Exception:
                pass
        cands.append(r"C:\Windows\py.exe")
    seen = set()
    for p in cands:
        if not p or p in seen:
            continue
        seen.add(p)
        try:
            r = subprocess.run([p, "-c", "import google.protobuf, frida"],
                               capture_output=True, timeout=30,
                               creationflags=NO_WIN)
            if r.returncode == 0:
                # `py`/`python` 是启动器：直接拿它跑带 `#!/usr/bin/env python`
                # 的脚本时，Windows py 启动器会按 shebang 另选解释器（本机实测
                # 选中无 frida 的托管 Python），探针因此报 ModuleNotFoundError。
                # 解析成真实 sys.executable 后再返回，绕开 shebang 二次选路。
                if os.path.basename(p).lower() in (
                        "py", "py.exe", "python", "python.exe",
                        "python3", "python3.exe"):
                    try:
                        q = subprocess.run(
                            [p, "-c", "import sys;print(sys.executable)"],
                            capture_output=True, text=True, timeout=30,
                            creationflags=NO_WIN)
                        real = (q.stdout or "").strip()
                        if q.returncode == 0 and real and os.path.isfile(real):
                            return real
                    except Exception:
                        pass
                return p
        except Exception:
            continue
    return sys.executable


PY = best_python()
# 内网 IP 不再写死：每次启动自动探测，避免 DHCP 换 IP 后整套规则失效。
PC_IP = os.environ.get("NC_PC_IP", "")
CA_FILES = ["sysca_db571f82.0", "sysca_0e4b7f54.0"]
# Android 只读 `<subject_hash_old>.0` / `<issuer_hash_old>.0` 这类规范名，
# `sysca_*.0` 只是仓库内的携带名。设备侧必须按规范名落地，否则系统证书库不认。
CA_NAMES = [f[len("sysca_"):] if f.startswith("sysca_") else f for f in CA_FILES]
GAME_PKG = "com.sunborn.neuralcloud.cn"
GAME_IP = nc_runtime.GAME_IP          # 从录制 gatelist 动态解析，不写死
# 端口统一由 nc_runtime 解析（环境变量 > state.json > 默认）。
_PORTS = nc_runtime.ports()
DNS_PORT = _PORTS["dns"]    # 非特权口：避 Windows <1024 需管理员；设备 DNAT 自动跟随 DNS_PORT
GW_PORT = _PORTS["gw"]      # HTTP/HTTPS 劫持入口（避开 Windows 排除段）
STUB_PORT = _PORTS["stub"]  # 游戏 TCP 长连接
# 2026-11-15 真机实测：模拟器虚拟网络把 172.16.1.2 映射到宿主回环 —— 设备请求
# 172.16.1.2:8080 能直接打到 nc_server 的 HTTP 控制口（仅 127.0.0.1 绑定也能通）。
# 所以公告 URL 用 172.16.1.2 而不是 127.0.0.1（后者在设备上指设备自己）。
LUA_PATCH = os.path.join(LUA_DIR, "actbook_unlock.lua")
PAY_PATCH = os.path.join(LUA_DIR, "pay_bypass.lua")
# 2026-11-10：活动入口跳转修复（JumpManager 回城挂起 → 卡片点不进），见 PITFALLS V 章。
JUMP_PATCH = os.path.join(LUA_DIR, "activity_jump_fix.lua")
# 2026-11-11：圣灵（妖精）入口修复（活动帧卡在 WaitState → 无 pool_type=3 池 →
# RefreshFairyBtn 报 can't get fairyLotteryPoolData），见 PITFALLS Z 章。
#
# ⚠️ 2026-11-16 **已从默认清单退场**（服务端化第一项）。退场依据：
#   1) 该补丁自己的诊断计数器在真机上报 `fixed=0 pools=0` —— 没有任何帧需要修；
#   2) 根因（帧首次 33702 被判 Wait，之后 Update 不重算状态）已被服务端消除：
#      33702 现在对 actCat=5 开放帧给 `durationTm=0` + 剥 cond，
#      999(lifeCat=3) 给 `endTm=-1`、901(lifeCat=1) 给未来 endTm ——
#      首帧就进 `__OpenActivitys`，不存在「卡在 Wait」的前提。
#      `对应检查` 断言这条输出形状；它红了就把本行加回清单。
#   文件保留（一行即可恢复），不删。
FAIRY_PATCH = os.path.join(LUA_DIR, "fairy_unlock_fix.lua")
# 2026-11-16：活动帧回调防单点中断。ActivityFrameChangeFunc.lua:740 取不到付费礼包
# 控制器就抛异常，冒泡到 __DealStateCollect 后**整批帧停止开放** —— 其后的
# actCat 13/17/18/19/20/22/26/38/41/44 共 24 帧永久停在 WaitState，卡片点不进。
# 补丁只在外层加 pcall，失败帧仍然不生效，但不再连坐其它帧。见 PITFALLS AO 章。
RESIL_PATCH = os.path.join(LUA_DIR, "actframe_resilient.lua")
# 2026-11-18 回归补丁：主城左侧入口（新手行动/标准行动/重返绿洲）被
# HomeController.isRunningAutoShow 卡死时静默吞点击。公告错误会打断自动引导队列，
# 使该标志永久为 true；原 sign_entry_unlock.lua 是手动单打、且不在默认清单，
# 冷启重打四补丁后就被冲掉。纳入默认清单后由 2s 周期定时器持续纠正。
SIGN_PATCH = os.path.join(LUA_DIR, "sign_entry_unlock.lua")
# 2026-11-19 回归补丁：战令页「超限奖励格子」在 limit_reward_id<=0 时崩在
# UINBaseItem:31 itemCfg nil（ConfigData.item[0] 不存在）→ 表格初始化协程中断 →
# 输入遮罩没撤 → 页面空白 + 返回键退不出（卡死）。46/80 个战令中招（含标准行动 id=24）。
# 补丁 hook UINBattlePassLimitItem.UpdatePassLimitItemUI，lrid<=0 时隐藏空格子跳过原方法。
LIMIT_PATCH = os.path.join(LUA_DIR, "bp_limit_guard.lua")
# 2026-11-19 战令底栏折叠：78 个 actCat=1 战令页签把活动页底部挤爆。
# hook UIActivityFrameMain.InitFrameMain，只留一个同名页签可见，点击轮换 actId
# 并走原 __OnSelectActivityItem 打开对应战令（用户选定：保留多个帧，补丁折叠）。
FOLD_PATCH = os.path.join(LUA_DIR, "bp_fold.lua")
# 2026-11-19 活动主窗口跨入口复用崩：InitFrameMain 重建 activityTypeDic 但不清
# selectedId，先开「新手行动」再开「标准行动」必崩
# （UIActivityFrameMain.lua:267 openParam 为 nil）。真机表现是「点了没反应」——
# Unity 的 Button 吞掉委托异常，服务端零请求、logcat 无异常。
# 补丁 hook InitFrameMain 清 selectedId，并给 OnSelectActivityItem/OnDelete 加保护。
REUSE_PATCH = os.path.join(LUA_DIR, "actframe_reuse_fix.lua")
# 2026-11-21 战令/活动页底部红方块真因：不是 NCFOLD 残留（它正确，dic bp=1），
# 而是另外 43 个非战令活动页签挤在 1920px HorizontalLayoutGroup（~49px/签）→
# 文字叠成墙 + 每签红选中精灵。真机取证：隐藏这 43 签后整排消失。
# 补丁把非战令页签折叠成单一 "活动 i/N" 轮换入口（纯 Lua 包装 changeValueFunc，
# 不碰 C# Button、不动 pool 账本、服务端 43 帧保留供活动卡片使用）。
DECLUTTER_PATCH = os.path.join(LUA_DIR, "actbar_declutter.lua")
# 2026-11-21 登录弹窗墙：连弹 >=13 个（签到 >=8 期 + 活动 banner >=5 个，含早已过期的
# 05/26、07/21、08/01、09/26、10/17），「今日不再弹出」无效、冷启重来。
# 不是服务端推送（34053 全程 2 条）；真因是 open_scope 让每期活动都「在期」
# × HomeController.__TryRunNextAutoShow 是命令队列（关一个跑下一个，popTime 仅内存）。
# 补丁在队列入口把 AutoShowCommandList 清空，然后交回原函数走原生 OnAutoShowOver()。
POP_PATCH = os.path.join(LUA_DIR, "home_pop_off.lua")
# 默认补丁序列的唯一真相源。`do_patch()` 与 `patch_daemon`（它调 do_patch）都读这里，
# `对应检查` 直接断言这份清单 —— 以前清单写死在 do_patch 函数体里，
# 加第 5 个补丁时注释/文档/守护脚本三处口径各说一套（四补丁 vs 五补丁），
# 所以把它提出来，改清单只改一行。
#
# 服务端化后当前 **10 个补丁**（原 5 个里 NCFAIRY 退场，2026-11-18 加回 NCSIGN，
# 2026-11-19 加 NCLIMIT + NCFOLD 折叠战令同名页签 + NCACTR 修活动主窗口跨入口复用崩，
# 2026-11-21 加 NCTAB 折叠底部红方块真因的 43 个非战令活动页签，
# 同日加 NCPOP 关掉登录弹窗墙 —— 见 PITFALLS CM）。
# 逐个的「能否服务端化」结论见 `边界说明` E 章：
#   NCACT / NCPAY / NCJUMP 三条卡在客户端 C#/Lua 的判定上，服务端**没有**等价开关；
#   NCRESIL / NCSIGN / NCLIMIT / NCACTR / NCTAB / NCPOP 是纯显示层，
#   不属于「数据没下发」。
DEFAULT_PATCHES = [
    (LUA_PATCH, "NCACT"),        # 剧情全解锁（显示层，无服务端等价）
    (PAY_PATCH, "NCPAY"),        # 支付绕过（cs_MicaSDKManager:IsUseSdk 是 C# 属性）
    (JUMP_PATCH, "NCJUMP"),      # 活动入口跳转（IsJumpNeedBack2Home 客户端判定）
    (RESIL_PATCH, "NCRESIL"),    # 活动帧回调防单点中断（纯健壮性）
    (SIGN_PATCH, "NCSIGN"),      # 主城活动入口解锁（isRunningAutoShow 卡死兜底）
    (LIMIT_PATCH, "NCLIMIT"),    # 战令超限格子 itemCfg nil 卡死兜底（纯健壮性）
    (FOLD_PATCH, "NCFOLD"),      # 78 个战令同名页签折叠为一个可切换入口
    (REUSE_PATCH, "NCACTR"),     # 活动主窗口跨入口复用：清 selectedId（点不动根因）
    (DECLUTTER_PATCH, "NCTAB"),  # 底部红方块真因：43 个非战令活动页签折叠为一个轮换入口
    (POP_PATCH, "NCPOP"),        # 登录弹窗墙：队列入口清零，走原生 OnAutoShowOver 收尾
]
LUAPROBE = os.path.join(LUA_DIR, "p1_luaprobe.py")
# 2026-11-15：公告空数据修复（GameNoticeController.lua:78）。默认不打，
# 由 `serve patchd --notice` / do_patch(extra_patches=...) 显式带上，
# 避免未经真机验证就改变既有五补丁的默认注入序列。
NOTICE_PATCH = os.path.join(ROOT, "gateway", "lua", "notice_fix.lua")

SERVICES = [
    # name, argv, logfile, port, proto
    ("dns",     [PY, "-u", os.path.join(HERE, "dns_stub.py")],
                os.path.join(LOGDIR, "dns.log"), int(DNS_PORT), "udp"),
    ("gateway", [PY, "-u", os.path.join(HERE, "gateway_stub.py"), "offline"],
                os.path.join(LOGDIR, "gateway.log"), int(GW_PORT), "tcp"),
    ("stub",    [PY, "-u", os.path.join(STUB, "nc_server.py"), "--mode", "stub",
                 "--port", str(STUB_PORT)],
                os.path.join(LOGDIR, "stub.log"), int(STUB_PORT), "tcp"),
]


# ---------------------------------------------------------------- 基础工具

def run(cmd, timeout=15, env=None):
    # creationflags=NO_WIN：短命子进程不弹控制台窗口（见 NO_WIN 注释的实测）。
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace", env=env,
                          creationflags=NO_WIN)


def device_serial():
    """返回 adb -s 目标；NC_DEVICE 可覆盖，否则取第一个在线设备。"""
    forced = os.environ.get("NC_DEVICE", "").strip()
    if forced:
        return forced
    try:
        out = run(["adb", "devices"], timeout=10).stdout
        for line in out.splitlines()[1:]:
            m = re.match(r"^(\S+)\s+device$", line.strip())
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def adb():
    s = device_serial()
    return ["adb", "-s", s] if s else ["adb"]


def sh(cmd, timeout=15):
    return run(adb() + ["shell", cmd], timeout=timeout).stdout


def sh_su(cmd, timeout=15):
    return sh("su -c '%s'" % cmd.replace("'", "'\"'\"'"), timeout)


def device_online():
    s = device_serial()
    return bool(s)


def device_ip():
    """取设备侧第一个全局 IPv4（用来反推 PC 在哪个网段）。"""
    out = sh("ip -f inet addr show scope global 2>/dev/null || ip addr show", timeout=8)
    for line in out.splitlines():
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", line)
        if m and not m.group(1).startswith("127."):
            return m.group(1)
    return None


def detect_pc_ip(dev_ip=None):
    """UDP 选路兜底（委托 nc_runtime）。仅作最后来源，优先用设备侧网关。"""
    return nc_runtime.detect_pc_ip(dev_ip)


def device_gateway_ip():
    """取设备侧默认网关（设备视角下的「宿主地址」）。

    这是**最权威**的劫持目标来源：模拟器网关就是宿主在虚拟网侧的地址。
    设备每次重启/重连后 `ip route` 的默认网关会重算，
    不依赖宿主侧的网卡状态。排除 lo 与 GAME_HOST（H12/H20）。
    """
    out = sh("ip route 2>/dev/null | grep '^default'", timeout=8)
    m = re.search(r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)", out or "")
    if m and m.group(1) not in ("127.0.0.1", GAME_IP):
        return m.group(1)
    # 无 default 时，取设备自身所在网段的 .2（模拟器网关惯例，同 /24 即可达宿主）
    dip = device_ip()
    if dip:
        parts = dip.split(".")
        if len(parts) == 4:
            cand = "%s.%s.%s.2" % (parts[0], parts[1], parts[2])
            if cand != GAME_IP and not cand.startswith("127."):
                return cand
    return None


def host_subnet_ip(device_ip):
    """宿主侧同网段网卡（委托 nc_runtime）。"""
    return nc_runtime.host_subnet_ip(device_ip)


def same_subnet(ip_a, ip_b, mask="255.255.255.0"):
    """同子网判定（委托 nc_runtime）。"""
    return nc_runtime.same_subnet(ip_a, ip_b, mask)


def validate_hijack_ip(ip, device_ip):
    """劫持目标校验（委托 nc_runtime，唯一判据）。"""
    return nc_runtime.validate_hijack_ip(ip, device_ip)


def resolve_hijack_ip(device_ip):
    """解析劫持目标 IP（委托 nc_runtime，统一三级探测）。

    设备侧网关是本地 adb 能力，作为参数注入；其余来源与判据全在 nc_runtime。
    """
    return nc_runtime.resolve_hijack_ip(
        device_ip=device_ip,
        device_gateway=device_gateway_ip() if device_ip else None,
        env_ip=PC_IP,
    )


# ---------------------------------------------------------------- 端口 / 进程

def pids_on_port(port):
    """netstat 查占用该端口的 PID（TCP LISTENING 与 UDP 都算）。"""
    try:
        out = run(["netstat", "-ano"], timeout=20).stdout
    except Exception:
        return set()
    pids = set()
    for line in out.splitlines():
        if ":%d " % port not in line:
            continue
        up = line.upper()
        if "LISTENING" in up or up.strip().startswith("UDP"):
            try:
                pids.add(line.split()[-1])
            except Exception:
                pass
    return pids


def port_listening(port, proto="tcp"):
    if proto == "udp":
        return bool(pids_on_port(port))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def is_admin():
    """当前进程是否提权（Windows 需管理员才能绑 <1024 端口）。"""
    try:
        if os.name == "nt":
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


def _dump_log_tail(log, n=15):
    """起服失败时把子进程日志尾部甩到前台，避免只看到沉默的 `!!`。"""
    try:
        with open(log, "r", errors="replace") as f:
            lines = f.readlines()
        if not lines:
            return
        print("  ----- %s 尾部 -----" % os.path.basename(log))
        for ln in lines[-n:]:
            print("    " + ln.rstrip())
    except Exception:
        pass


def start_services(pc_ip):
    # ---- 预检：非管理员 + 特权口 → 提前拒绝，避免中途裸抛 WinError 10013 ----
    if not is_admin() and int(DNS_PORT) < 1024:
        print("[!] 当前会话非管理员，但 DNS 端口 %s (<1024) 在 Windows 需要管理员权限。" % DNS_PORT)
        print("    请右键「以管理员身份运行」后重试 `python nc.py serve restart`，")
        print("    或设置 NC_DNS_PORT 为非特权端口（默认已为 15353）。")
        sys.exit(2)
    os.makedirs(LOGDIR, exist_ok=True)
    env = os.environ.copy()
    env["NC_HIJACK_IP"] = pc_ip          # 让 dns_stub 与 iptables 用同一个 IP
    # 显式下传端口，确保子进程 dns_stub/gateway_stub 与父进程 SERVICES 端口一致
    env["NC_DNS_PORT"] = str(DNS_PORT)
    env["NC_GW_PORT"] = str(GW_PORT)
    env["NC_STUB_PORT"] = str(STUB_PORT)
    for name, cmd, log, port, proto in SERVICES:
        if port_listening(port, proto):
            print("  [skip] %s:%d 已在运行" % (name, port))
            continue
        # ---- 进程必须真正脱离父进程：master 语义，别再改 ----
        # 历史教训（2026-10-12 的错误取舍）：为了消掉「连续弹 cmd 窗口」，
        # 这里曾被改成 CREATE_NO_WINDOW。那只是「隐藏控制台」，子进程仍留在
        # 父进程的控制台 / 进程组里；父进程一退出（尤其是 agent 会话被回收、
        # 它所在 Job Object 关闭），子进程就被系统一起清掉
        # → 表现就是「面板三个红点 + 客户端弹连接服务器失败」。
        # 当时用来「证明」它可行的实验是在**父进程还活着**时测心跳，
        # 压根没测「父进程退出后是否存活」这个唯一关键场景，所以结论是错的。
        #
        # 现在的选择：只用 DETACHED_PROCESS（master 的核心语义）
        #   · 不继承父控制台、也不新建控制台 → 不弹窗（弹窗问题在这里解决）
        #   · 不加入父控制台进程组 → 父进程退出/终端关闭不会灌 CTRL_BREAK
        #   · 父进程正常退出后仍独立存活
        # 刻意不再叠加 CREATE_NEW_PROCESS_GROUP：它反而会让子进程组在父进程
        # 退出时收到 CTRL_BREAK，Python 抛 KeyboardInterrupt（BaseException，
        # `except Exception` 抓不到）→ 静默退出、日志干净，是「马上消失」的来源。
        #
        # 剩余限制（改代码解决不了，必须靠启动方式）：Windows 的 Job Object
        # 归属会被子进程继承。在 agent 沙箱会话里启动时，
        # CREATE_BREAKAWAY_FROM_JOB 实测被拒（WinError 5）、WMI/schtasks 亦被
        # 安全策略拦截，**会话结束必定联坐**。所以常驻服务只能由用户终端
        # （run.bat / Web 面板）启动 —— 见 排障说明 A1 与 X.1。
        flags = subprocess.DETACHED_PROCESS
        with open(log, "w") as lf:
            subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                             cwd=os.path.dirname(cmd[2]), creationflags=flags,
                             env=env)
        ok = False
        for _ in range(20):
            time.sleep(0.3)
            if port_listening(port, proto):
                ok = True
                break
        print("  [%s]   %s:%d  (log: %s)" % ("ok" if ok else "!!", name, port,
                                             os.path.relpath(log, ROOT)))
        if not ok:
            _dump_log_tail(log)

    # ---- 宿主警告：临时会话里起的服务活不过会话边界 ----
    # Windows 的 Job Object 会被子进程继承，而 BREAKAWAY 在当前环境被系统
    # 拒绝（WinError 5）。所以「非交互终端」起来的服务，一旦那个会话（CI、
    # agent 后台任务、管道）结束，就会被连带回收 —— 这不是 flags 能修的。
    if sys.platform == "win32":
        try:
            tty = sys.stdin.isatty()
        except Exception:
            tty = False
        if not tty:
            print("[!] 当前是非交互终端：三服可能随该会话结束被系统回收。")
            print("    长期运行请用 run.bat 或 Web 面板（面板自带三服看护）。")


def stop_services():
    for name, cmd, log, port, proto in SERVICES:
        pids = pids_on_port(port)
        if not pids:
            print("  [--]   %s:%d 未运行" % (name, port))
            continue
        for pid in pids:
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True,
                           creationflags=NO_WIN)
            print("  [kill] %s:%d pid=%s" % (name, port, pid))


# ---------------------------------------------------------------- 补丁守护自启
# 补丁是 frida 注入到**游戏客户端**的运行时 Lua 闭包，进程重启即失效，且服务端
# 没有任何等价开关（见 边界说明 E 章）—— 它永远无法「服务端化」。
# 但「谁在管重打」可以服务端化：把 patch_daemon 纳入 start_offline 的 start /
# restart / stop 生命周期，由稳定宿主（run.bat / Web 面板）拉起后常驻，游戏 pid
# 一变就自动重打十补丁。用户不再需要记 `nc.py serve patch` / `--patch`。
PATCHD_PIDFILE = os.path.join(LOGDIR, "patchd.pid")
PATCHD_LOG = os.path.join(LOGDIR, "patchd.log")
PATCHD_INTERVAL = 15


def patchd_running_pid():
    """读 pidfile 并确认进程仍在；脏 pidfile 返回 None（不误判在跑）。"""
    try:
        with open(PATCHD_PIDFILE, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:
        return None
    try:
        if os.name == "nt":
            out = run(["tasklist", "/FI", "PID eq %d" % pid], timeout=10).stdout
            return pid if str(pid) in out else None
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


def start_patchd(notice=True, interval=PATCHD_INTERVAL, host_ip=None):
    """后台拉起补丁守护（DETACHED，随稳定宿主存活）；幂等。返回 (ok, detail)。"""
    alive = patchd_running_pid()
    if alive:
        return True, "already_running pid=%d" % alive
    if not device_online():
        return False, "no_device（无 adb 设备，守护起来也打不了补丁）"
    os.makedirs(LOGDIR, exist_ok=True)
    cmd = [PY, "-u", os.path.join(HERE, "patch_daemon.py"),
           "--loop", "--interval", str(interval)]
    if notice:
        cmd += ["--notice"]
    env = os.environ.copy()
    # 守护自身也要能解析宿主地址（NOTICE_PATCH 的 __NC_HOST__）。start 已算出
    # pc_ip，显式下传，避免守护进程自己探测时选错网段（PITFALLS O5）。
    if host_ip:
        env["NC_HIJACK_IP"] = host_ip
    flags = subprocess.DETACHED_PROCESS if os.name == "nt" else 0
    try:
        with open(PATCHD_LOG, "w") as lf:
            p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                 cwd=HERE, creationflags=flags, env=env)
    except Exception as e:
        return False, "spawn_failed: %s" % e
    with open(PATCHD_PIDFILE, "w", encoding="utf-8") as f:
        f.write(str(p.pid))
    # 短暂等待确认没立刻退出（重复目、路径错误等要显形）
    for _ in range(10):
        time.sleep(0.3)
        if patchd_running_pid() is not None:
            return True, "started pid=%d" % p.pid
        if p.poll() is not None:
            _dump_log_tail(PATCHD_LOG)
            try:
                os.remove(PATCHD_PIDFILE)
            except OSError:
                pass
            return False, "exited rc=%s" % p.poll()
    return True, "started pid=%d (unconfirmed)" % p.pid


def stop_patchd():
    """停补丁守护（按 pidfile）；幂等。返回 detail。"""
    pid = patchd_running_pid()
    if pid is None:
        try:
            os.remove(PATCHD_PIDFILE)
        except OSError:
            pass
        return "not_running"
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True,
                   creationflags=NO_WIN)
    try:
        os.remove(PATCHD_PIDFILE)
    except OSError:
        pass
    return "killed pid=%d" % pid


# ---------------------------------------------------------------- 设备侧

def device_setup(pc_ip):
    """设备侧：iptables + CA bind mount（CA 每次强制重装，iptables 幂等）。"""
    # --- CA bind mount：证书可能在安装/换机时重新签发，不能因文件名已存在就跳过 ---
    missing = [f for f in CA_FILES if not os.path.isfile(os.path.join(HERE, f))]
    if missing:
        raise SystemExit("[!] 设备 CA 文件缺失：%s；先运行 gen_certs.py --force"
                         % ", ".join(missing))
    print("  [ca]   强制重装当前 CA（每次启动）...")
    sh_su("umount /system/etc/security/cacerts 2>&1")
    sh_su("mkdir -p /data/local/tmp/cacerts")
    sh_su("cp -a /system/etc/security/cacerts/. /data/local/tmp/cacerts/")
    for local_name, remote_name in zip(CA_FILES, CA_NAMES):
        local = os.path.join(HERE, local_name)
        # 以 Android 规范名落地：sysca_*.0 是仓库携带名，系统证书库不认。
        subprocess.run(adb() + ["push", local, "/data/local/tmp/" + remote_name],
                       capture_output=True, creationflags=NO_WIN)
        sh_su("cp /data/local/tmp/%s /data/local/tmp/cacerts/%s"
              % (remote_name, remote_name))
    sh_su("chmod 644 /data/local/tmp/cacerts/*")
    sh_su("chcon u:object_r:system_file:s0 /data/local/tmp/cacerts/*")
    r = sh_su("mount --bind /data/local/tmp/cacerts /system/etc/security/cacerts")
    ok = ca_installed()
    print("  [ca]   bind mount %s" % ("OK（内容与当前 CA 一致）" if ok
                                      else "FAILED（内容不一致）: " + r.strip()))

    # --- iptables NAT（幂等：先清再配）---
    sh_su("iptables -t nat -F OUTPUT")
    dns_port = DNS_PORT
    rules = [
        # PITFALLS: Windows ICS 占 UDP 53，dns_stub 必须监听 NC_DNS_PORT 且 DNAT 同端口
        "iptables -t nat -A OUTPUT -p udp --dport 53 -j DNAT --to-destination %s:%s" % (pc_ip, dns_port),
        "iptables -t nat -A OUTPUT -p tcp --dport 53 -j DNAT --to-destination %s:%s" % (pc_ip, dns_port),
        # ⚠️ 443 转到 PC 的 GW_PORT（GAME_IP 之外的 HTTPS 也走网关）
        "iptables -t nat -A OUTPUT -p tcp -d %s --dport 443 -j DNAT --to-destination %s:%s" % (pc_ip, pc_ip, GW_PORT),
        # ⚠️ 游戏服：官方 IP 的 7001 转到 PC 的 STUB_PORT（真机网络不改写目标，走这条）
        "iptables -t nat -A OUTPUT -d %s/32 -p tcp --dport 7001 -j DNAT --to-destination %s:%s" % (GAME_IP, pc_ip, STUB_PORT),
        # ⚠️ 模拟器（AVD）网络会先把 GAME_IP 改写成宿主 pc_ip、端口保持 7001，
        #    上面按 GAME_IP 匹配的规则就永远命不中 → SYN 直连 pc_ip:7001 → RST → error 111。
        #    所以必须再按 pc_ip 匹配一次；与上一条并存即可同时覆盖模拟器与真机。
        "iptables -t nat -A OUTPUT -d %s/32 -p tcp --dport 7001 -j DNAT --to-destination %s:%s" % (pc_ip, pc_ip, STUB_PORT),
    ]
    for r in rules:
        sh_su(r)
    n = sh_su("iptables -t nat -S OUTPUT").count("-A OUTPUT")
    print("  [ipt]  NAT 规则 %d 条（DNS×2 + 443→%s + 7001→%s ×2）" % (n, GW_PORT, STUB_PORT))

    # --- DNS 劫持验证 ---（以 dns.log 实际劫持记录为准，不用 ping：
    #     ping 域名受设备 netd 缓存影响会产生假阴性，见 dns_hijack_ok 注释）
    ok, detail = dns_hijack_ok()
    if ok:
        print("  [dns]  劫持生效 %s" % pc_ip)
    else:
        # 冷启瞬间可能还没有查询进来；宽容等待一轮 dns_stub 收到查询
        time.sleep(2)
        ok, detail = dns_hijack_ok()
        print("  [dns]  %s" % ("劫持生效 %s" % pc_ip if ok
                              else "未生效!（%s；游戏发起查询后将自动劫持）" % detail))


def ca_installed():
    """校验设备系统证书库里的 CA 与当前本机 CA 内容一致（不只是文件存在）。"""
    try:
        with open(os.path.join(HERE, "ca.crt"), "rb") as f:
            want = hashlib.md5(f.read()).hexdigest()
    except Exception:
        return False
    if not CA_NAMES:
        return False
    out = sh_su("md5sum /system/etc/security/cacerts/%s" % CA_NAMES[0])
    return want in (out or "")


def device_cleanup():
    """清设备侧全部残留（H19：从设备内模式切回 PC 模式必须做）。"""
    print("  [ipt]  清 NAT/断网规则")
    sh_su("iptables -t nat -F OUTPUT")
    sh_su("iptables -D OUTPUT -o wlan0 -j nc_offline 2>/dev/null")
    sh_su("iptables -F nc_offline 2>/dev/null; iptables -X nc_offline 2>/dev/null")
    print("  [proc] 停设备内服务端")
    sh_su("pkill -f ncofflined 2>/dev/null; pkill -f frida-server 2>/dev/null")
    print("  [addr] 摘回环上的官服 IP")
    out = sh_su("ip addr del %s/32 dev lo 2>&1" % GAME_IP)
    if "Cannot" in out and "not" not in out.lower():
        print("         (未配置，忽略)")
    print("  [ca]   卸载 CA bind mount")
    r = sh_su("umount /system/etc/security/cacerts 2>&1")
    print("         %s" % (r.strip() or "ok"))


# ---------------------------------------------------------------- Lua 补丁

def find_frida_py():
    """返回装有 frida 的 Python 解释器路径。

    真机部署下 frida 通常装在系统 Python；但 Web 面板可能由另一个
    Python（例如托管 Python）启动，其 sys.executable / PATH 上的 python
    都不含 frida。因此这里除 NC_FRIDA_PY、sys.executable、python/python3、
    py 启动器外，还会扫描 Windows 常见安装位置（AppData\\Local\\Programs\\
    Python\\Python3*），确保总能定位到装了 frida 的解释器。
    """
    cands = []
    env_py = os.environ.get("NC_FRIDA_PY", "").strip()
    if env_py:
        cands.append(env_py)
    cands += [
        sys.executable,
        os.path.join(os.path.dirname(sys.executable), "python.exe"),
        "python",
        "python3",
        "py",
    ]
    # Windows 常见安装位置（系统 Python 通常在这里，而面板可能由托管 Python 启动）
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            pyroot = os.path.join(local_appdata, "Programs", "Python")
            try:
                for d in sorted(os.listdir(pyroot)):
                    if d.lower().startswith("python"):
                        cands.append(os.path.join(pyroot, d, "python.exe"))
            except Exception:
                pass
        cands.append(r"C:\Windows\py.exe")
    seen = set()
    for p in cands:
        if not p or p in seen:
            continue
        seen.add(p)
        try:
            r = run([p, "-c", "import frida; print(frida.__version__)"], timeout=30)
            if r.returncode == 0 and r.stdout.strip():
                return p, r.stdout.strip()
        except Exception:
            continue
    return None, None


def game_pid():
    out = sh("pidof %s" % GAME_PKG, timeout=10)
    pids = out.split()
    return int(pids[0]) if pids else None


def _frida_attach_alive(timeout=8):
    """真 attach 探活。返回 True/False；当前解释器没装 frida 时返回 None（退回旧判据）。

    ``pidof frida-server`` 有进程 ≠ 能 attach —— 2026-11-16 真机实证：
    server(4278) 一直在，但 ``frida.attach(pid)`` 死等后抛
    ``frida.TransportError: timeout was reached``；do_patch 卡在第一个补丁，
    面板却只显示「未抓到 NCACT 输出，游戏可能还在加载」（见 PITFALLS AP.1）。

    2026-11-26 再补一层：``enumerate_processes`` 成功也 ≠ 能创建脚本。真机出现
    server 进程在、进程枚举正常，但 ``create_script`` 对任何脚本都超时，十个补丁
    全部退出码 1。游戏在运行时必须再建一条最小脚本，确认 RPC 通道真正可用。
    """
    try:
        import frida  # noqa: PLC0415  仅探活用，失败即降级
    except Exception:
        return None
    sess = None
    try:
        dev = frida.get_usb_device(timeout=timeout)
        dev.enumerate_processes()      # 走一次真 RPC；僵死的 server 会超时
        pid = game_pid()
        if pid:
            sess = dev.attach(pid)
            sc = sess.create_script("send(1)")
            sc.load()                  # 僵死的 server 在这一步超时 → 判定假活
        return True
    except Exception as e:
        print("  [frida] 探活失败（判定假活）: %s: %s" % (type(e).__name__, e))
        return False
    finally:
        if sess is not None:
            try:
                sess.detach()
            except Exception:
                pass


def _kill_frida_server():
    """彻底杀掉 frida-server 并等它真的消失。

    PITFALLS AP.2：``killall`` 后 ``pidof`` 曾返回两个 pid（旧进程没死透），
    两个 server 抢同一个 abstract socket，attach 行为不可预测 —— 必须确认清空再起。
    """
    sh_su("killall -9 frida-server", timeout=10)
    for _ in range(12):
        if not sh("pidof frida-server", timeout=8).strip():
            return True
        time.sleep(0.5)
    return False


def ensure_frida_server():
    if sh("pidof frida-server", timeout=8).strip():
        alive = _frida_attach_alive()
        if alive is not False:
            print("  [frida] server 已在运行"
                  + ("（attach 探活通过）" if alive else ""))
            return True
        print("  [frida] 进程在但 attach 不通 → 重启 server")
        _kill_frida_server()
    if "frida-server" not in sh_su("ls -l /data/local/tmp/frida-server 2>&1", timeout=8):
        print("  [frida] 未找到 /data/local/tmp/frida-server —— 需先 adb push 并 chmod 755")
        return False
    print("  [frida] 启动 server ...（nohup + 同会话 sleep 4，见 PITFALLS I6：setsid 在此设备无效）")
    # I6：必须 nohup + 同一条 su -c 内 sleep，让 su 退出时后台派生的
    # frida-server 已跨过 SIGHUP 窗口；否则 su 退出即被回收。
    sh_su("nohup /data/local/tmp/frida-server -D >/data/local/tmp/fs.log 2>&1 & sleep 4; pidof frida-server",
          timeout=15)
    probes = 0
    for _ in range(24):
        time.sleep(0.5)
        if not sh("pidof frida-server", timeout=8).strip():
            continue
        # 起来了也要探活：pidof 有值但 attach 不通是真实故障（PITFALLS AP.1）
        if _frida_attach_alive() is not False:
            print("  [frida] server 就绪")
            return True
        probes += 1
        if probes >= 3:
            break
        time.sleep(1.5)
    print("  [frida] server 启动超时或 attach 不通（看 /data/local/tmp/fs.log）")
    return False


def dns_hijack_ok():
    """用 dns.log 的实际劫持记录判定 DNS 是否生效，替代 ping 域名。

    ping <域名> 会被设备 netd 缓存误导：缓存里是官服真 IP 时 ping 通却被判
    「生效」，首次冷启缓存未刷新时又可能判「未生效」（假阴性）。dns.log 是
    dns_stub 收到查询时实时写的真相源，只在确实回了劫持 IP 时才有 HIJACK 行。

    返回 (bool, detail)： True 且有命中域名时给出最近一条，便于日志佐证。
    """
    log = os.path.join(LOGDIR, "dns.log")
    try:
        # 大文件只读尾部 256 KB，避免日志滚动后长时间运行拖慢启动
        size = os.path.getsize(log)
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            f.seek(max(0, size - 262144))
            tail = f.read()
    except OSError:
        return False, "dns.log 不可读"
    hits = [l.strip() for l in tail.splitlines() if "[dns] HIJACK" in l]
    if not hits:
        return False, "dns.log 无 HIJACK 记录"
    return True, hits[-1].replace("[dns] HIJACK ", "")


def last_ncact_ok(tag="NCACT"):
    """读 logcat 里最近一组 tag 输出，返回 True/False；没抓到返回 None。
    tag 默认 NCACT（剧情补丁）；支付绕过补丁用 NCPAY。"""
    try:
        out = run(adb() + ["logcat", "-d", "-s", "Unity:V"], timeout=60).stdout
    except Exception:
        return None
    oks = [l for l in out.splitlines() if tag in l and "ok=" in l]
    if not oks:
        return None
    return "ok=true" in oks[-1]


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(patch):
    st = load_state()
    st.update(patch)
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def render_lua(text, host=None):
    """把补丁里的 __NC_HOST__ 占位替换成设备可达地址。

    纯函数（便于自检）。为什么不直接在 lua 里写 172.16.1.2：拓扑换网段就废，
    单一真相源是 NC_HIJACK_IP —— dns_stub 与设备 iptables 用的是同一个值。
    **不能写 127.0.0.1**：设备上的回环是设备自己，取不到 PC 的 HTTP 口
    （PITFALLS O5，2026-11-15 真机实测）。
    """
    host = (host or os.environ.get("NC_HIJACK_IP", "").strip() or "127.0.0.1")
    return text.replace("__NC_HOST__", str(host))


def hijack_host():
    """占位替换用的宿主地址：NC_HIJACK_IP 优先，缺失时**探测**，绝不回落 127.0.0.1。

    2026-11-15 真机：`nc.py serve patchd` 不会注入 NC_HIJACK_IP（只有 start
    / serve patch 会），render_lua 于是回落 127.0.0.1，注入到设备上的公告 URL
    指向设备自己 → `/notice` 永远没请求（gateway.log 里 grep notice = 0）。
    回落 127.0.0.1 在设备侧**必然错误**（PITFALLS O5），所以最后兜底也返回 None
    并让调用方明确报错，而不是悄悄生成一个死 URL。
    """
    env = os.environ.get("NC_HIJACK_IP", "").strip()
    if env:
        return env
    dip = None
    try:
        dip = device_ip()
    except Exception:
        dip = None
    try:
        ip, _src = resolve_hijack_ip(dip)
    except Exception:
        ip = None
    return ip


def materialize_lua(path, host=None):
    """需要占位替换的补丁 → 生成到 gateway/lua/.gen/ 并返回该路径。

    不需要替换的原样返回原路径（不生成副本）。生成物是临时派生物，不入库。
    host 缺省时自行探测（hijack_host）。探测不到可达地址时返回 None ——
    调用方必须报错，绝不注入指回设备自己的死 URL。
    """
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return path
    if "__NC_HOST__" not in text:
        return path
    host = host or hijack_host()
    if not host:
        print("  [!!] 补丁 %s 需要宿主地址，但探测不到设备可达 IP"
              "（先跑 link status 确认 OFFLINE）" % os.path.basename(path))
        return None
    out_dir = os.path.join(HERE, "lua", ".gen")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, os.path.basename(path))
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_lua(text, host=host))
    print("  [gen]  %s -> host=%s" % (os.path.basename(path), host))
    return out


def do_patch(wait_game=120, lua_file=None, tries=3, extra_patches=None):
    # 默认补丁序列见模块级 DEFAULT_PATCHES（唯一真相源，`对应检查` 断言它）。
    # 传了自定义 --lua 时只打那一个（向后兼容）。
    # extra_patches: [(lua_path, logcat_tag), ...]，供可选补丁（公告）追加。
    if lua_file and lua_file != LUA_PATCH:
        patches = [(lua_file, "NCACT")]
    else:
        patches = list(DEFAULT_PATCHES)
    if extra_patches:
        patches = list(patches) + [(p, t) for p, t in extra_patches]
    for lf, _ in patches:
        if not os.path.exists(lf):
            print("  [!!] Lua 补丁不存在: %s" % lf)
            return False
    if not os.path.exists(LUAPROBE):
        print("  [!!] 探针不存在: %s" % LUAPROBE)
        return False
    if not device_online():
        print("  [!!] 无 adb 设备")
        return False

    fpy, fver = find_frida_py()
    if not fpy:
        print("  [!!] 找不到装了 frida 的 Python。用 NC_FRIDA_PY 指定，"
              "或 `pip install frida frida-tools`")
        return False
    print("  [py]   frida %s @ %s" % (fver or "?", fpy))

    # 1) 等游戏进程
    pid = game_pid()
    if pid is None:
        print("  [wait] 等待游戏进程（最多 %ds）... 请在模拟器里打开游戏" % wait_game)
        for _ in range(wait_game * 2):
            time.sleep(0.5)
            pid = game_pid()
            if pid:
                break
    if pid is None:
        print("  [!!] 游戏进程未出现，放弃")
        return False
    print("  [game] pid=%d" % pid)

    # 2) frida-server
    if not ensure_frida_server():
        return False

    # 3) 逐个注入（带重试：游戏刚起来时模块可能还没 require 完）
    env = os.environ.copy()
    s = device_serial()
    if s:
        env["NC_DEVICE"] = s
    overall = True
    for lf, tag in patches:
        patched = False
        lf = materialize_lua(lf)          # 占位补丁（公告 URL）在此落地为真地址
        if lf is None:                    # 探测不到宿主地址：明确失败，不注入死 URL
            overall = False
            continue
        for i in range(1, tries + 1):
            print("  [inject] 第 %d/%d 次 %s" % (i, tries, os.path.basename(lf)))
            r = run([fpy, "-u", LUAPROBE, "--file", lf,
                     "--logcat", tag, "--wait", "3"], timeout=180, env=env)
            # ⚠️ 探针报错（frida.InvalidArgumentError / TransportError 等）全部走
            # stderr，只打印 stdout 会让真因消失，只剩「未抓到 XX 输出，游戏可能还在
            # 加载」这种误导提示（PITFALLS AP.1）。合并两路输出再截取尾部。
            _out = "\n".join(x for x in ((r.stdout or ""), (r.stderr or "")) if x.strip())
            if r.returncode != 0 or "Traceback" in _out or "Error" in _out:
                print("  [!!]   探针退出码 %s，输出尾部：" % r.returncode)
                for _ln in _out.strip().splitlines()[-10:]:
                    print("          " + _ln)
            ok = last_ncact_ok(tag)
            if ok is True:
                patched = True
                print("  [OK]   %s 已生效" % os.path.basename(lf))
                break
            if ok is False:
                print("  [!!]   %s 执行报错，看上面 logcat 里的 err=" % os.path.basename(lf))
            else:
                print("  [??]   未抓到 %s 输出（游戏可能还在加载）" % tag)
            if i < tries:
                time.sleep(6)
        if not patched:
            overall = False
    if overall:
        save_state({"patched_pid": pid, "patched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    # 从清单生成，别再硬编码（2026-11-18 审查 M5）：改 DEFAULT_PATCHES
                    # 时 state.json 的这个判据字段必须同步，否则「判 lua 含 sign」会失真。
                    "lua": "+".join(t.lower() for _p, t in patches),
                    "extra": [os.path.basename(p) for p, _ in (extra_patches or [])]})
        print("  [OK]   全部 Lua 补丁已生效（pid=%d）；进程重启后需重打" % pid)
    else:
        print("  [!!]   部分 Lua 补丁未生效")
    return overall


# ---------------------------------------------------------------- 体检

def service_rows():
    rows = []
    for name, cmd, log, port, proto in SERVICES:
        rows.append((name, port, proto, port_listening(port, proto)))
    return rows


def stub_has_traffic():
    log = os.path.join(LOGDIR, "stub.log")
    if not os.path.exists(log):
        return False, "无 stub.log"
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except Exception:
        return False, "读不了 stub.log"
    n = txt.count("MSG_CS_Login")  # stub.log 实际格式：cmd=10001 MSG_CS_Login
    if n:
        return True, "CS_Login x%d" % n
    n2 = txt.count("[*] POSTPUSH")
    if n2:
        return True, "POSTPUSH x%d（未见登录）" % n2
    return False, "stub 日志无任何上行流量"


def status():
    print("[*] 离线环境体检")
    print()
    print("  PC 侧服务")
    allok = True
    for name, port, proto, up in service_rows():
        allok = allok and up
        print("    %-8s :%-5d %-3s %s" % (name, port, proto, "监听中" if up else "未运行"))

    print()
    print("  设备侧")
    if not device_online():
        print("    adb 设备 未连接（status 其余项跳过）")
        return
    print("    设备      %s" % device_serial())
    nat = sh_su("iptables -t nat -S OUTPUT", timeout=10)
    n_dnat = nat.count("DNAT")
    has_game = GAME_IP in nat
    print("    DNAT      %d 条；含 %s: %s" % (n_dnat, GAME_IP, "是" if has_game else "否"))
    ca = ca_installed()
    print("    CA挂载    %s" % ("是（内容与当前 CA 一致）" if ca else "否（缺失或旧证书）"))
    ok, detail = dns_hijack_ok()
    print("    DNS劫持   %s" % ("生效（%s）" % detail if ok
                              else "未生效（%s）" % detail))

    print()
    print("  离线判据")
    ok, why = stub_has_traffic()
    print("    stub流量  %s —— %s" % ("有" if ok else "无", why))
    print("    （官服仍在运行，「游戏能玩」不能证明离线生效；以此项为准）")

    st = load_state()
    pid = game_pid()
    if pid is None:
        print("    游戏进程  未运行")
    else:
        same = st.get("patched_pid") == pid
        print("    游戏进程  pid=%d；Lua 补丁 %s%s" % (
            pid, "已打" if same else "未打/需重打（补丁守护会自动重打）",
            ("（%s）" % st.get("patched_at", "?")) if same else ""))
    ppid = patchd_running_pid()
    print("    补丁守护  %s" % ("运行中 pid=%d（游戏重启自动重打十补丁）" % ppid
                            if ppid else "未运行 —— start/restart 会自启"))
    print()
    print("  结论: %s" % ("离线环境就绪" if (allok and has_game and ok)
                          else "未就绪 —— 先看上面哪一项是「否」"))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="云图计划离线服务端一键管理")
    ap.add_argument("cmd", nargs="?", default="start",
                    choices=["start", "stop", "status", "patch", "restart"])
    ap.add_argument("--patch", action="store_true",
                    help="start 后等游戏起来自动打 Lua 剧情补丁")
    ap.add_argument("--all", action="store_true",
                    help="stop 时一并清设备侧残留")
    ap.add_argument("--no-device", action="store_true", help="只起 PC 服务，不动设备")
    ap.add_argument("--wait", type=int, default=120, help="patch 等待游戏进程秒数")
    ap.add_argument("--lua", default=None, help="自定义 Lua 补丁文件")
    ap.add_argument("--no-patchd", action="store_true",
                    help="start/restart 时不自启补丁守护（默认自启，游戏重启自动重打补丁）")
    ap.add_argument("--no-patchd-notice", action="store_true",
                    help="补丁守护不带公告修复补丁（默认带）")
    args = ap.parse_args()

    if args.cmd in ("start", "restart"):
        try:
            import gen_certs
            if gen_certs.ensure():
                print("[*] 网关证书缺失，已自动生成本机副本")
        except Exception as e:
            raise SystemExit("[!] 网关证书准备失败：%s（先运行 setup 安装依赖）" % e)

    if args.cmd == "status":
        status()
        return

    if args.cmd == "patch":
        print("[*] 打 Lua 剧情回顾补丁")
        ok = do_patch(wait_game=args.wait, lua_file=args.lua)
        sys.exit(0 if ok else 1)

    if args.cmd == "stop":
        print("[*] 停止 PC 侧服务")
        stop_services()
        print("[*] 停止补丁守护")
        print("  [%s] %s" % ("ok" if patchd_running_pid() is None else "!!",
                             stop_patchd()))
        if args.all:
            if device_online():
                print("[*] 清理设备侧")
                device_cleanup()
            else:
                print("[*] 无设备，跳过设备侧清理")
        else:
            print("      设备侧规则保留（要清干净用 stop --all）")
        return

    # ---- start / restart ----
    dev = device_ip() if (device_online() and not args.no_device) else None
    # 优先用设备侧解析（最权威），NC_PC_IP 显式指定时仍做跨子网校验。
    if PC_IP:
        ok, reason = validate_hijack_ip(PC_IP, dev)
        if not ok:
            print("[!] NC_PC_IP=%s 校验失败：%s" % (PC_IP, reason))
            sys.exit(1)
        pc = PC_IP
    else:
        pc, src = resolve_hijack_ip(dev)
        if not pc:
            print("[!] 无法解析与设备同网段的可达宿主地址（%s）；"
                  "请检查宿主虚拟网卡（172.16.1.x）是否已启用，或用 NC_PC_IP 显式指定"
                  "设备在虚拟网内能到达的宿主地址" % (src or "无来源"))
            sys.exit(1)
        print("[*] 劫持目标 IP=%s（来源：%s）" % (pc, src))

    if args.cmd == "restart":
        # 重启 = 先停已在运行的服务（按端口 taskkill），再起 —— 保证加载新 config。
        # 关键修复：原 Web「重启离线服务」直接调 start，而 start_services 对已在监听
        # 的端口 [skip]，导致改完 config 重启是空操作、客户端看不到任何变化。
        print("[*] 重启 PC 侧服务（先停后起，确保加载新 config）")
        stop_services()
        # 等端口真正释放，否则 start_services 仍会 [skip] 旧端口 → 服务起不来。
        for name, cmd, log, port, proto in SERVICES:
            freed = False
            for _ in range(20):
                if not port_listening(port, proto):
                    freed = True
                    break
                time.sleep(0.3)
            print("  [%s] %s:%d %s" % ("ok" if freed else "!!", name, port,
                                      "已释放" if freed else "仍在占用（启动可能冲突）"))

    print("[*] 一键启动  (PC=%s  设备=%s)" % (pc, dev or device_serial() or "未连接"))
    print("[1/3] PC 侧服务")
    start_services(pc)
    if args.cmd == "restart":
        # 重启模式也要重做设备侧配置：模拟器重启或本重启都会丢 iptables/CA，
        # 若不补做，下次游戏登录会重新走真实 42lab-login → 又弹真实短信验证码。
        # 设备配置与 PC 服务重启互不冲突（DNAT/CA 幂等）。
        if args.no_device or not device_online():
            print("[2/3] 设备侧配置（重启模式跳过：无设备 / --no-device）")
        else:
            print("[2/3] 设备侧配置（重启模式补做：DNS 劫持 + 443 DNAT + CA bind）")
            device_setup(pc)
        print("[3/3] 完成（PC 三服务已重载 + 设备侧已重配）")
        if args.patch:
            print("[*] 等待游戏并打 Lua 剧情补丁")
            do_patch(wait_game=args.wait, lua_file=args.lua)
        _autostart_patchd(args, pc)
        return
    print("[2/3] 设备侧配置")
    if args.no_device or not device_online():
        print("  [skip] 无设备 / --no-device")
    else:
        device_setup(pc)
    print("[3/3] 完成")
    if args.patch:
        print("[*] 等待游戏并打 Lua 剧情补丁")
        do_patch(wait_game=args.wait, lua_file=args.lua)
    else:
        print("      打开游戏 → 点「开始游戏」离线登录。")
        print("      体检：`python start_offline.py status`")
    _autostart_patchd(args, pc)


def _autostart_patchd(args, pc):
    """start/restart 收尾：按稳定宿主策略拉起补丁守护（可 --no-patchd 关）。"""
    if args.no_patchd:
        print("[*] 补丁守护未启动（--no-patchd）：游戏重启后需手动 `serve patch`")
        return
    print("[*] 自启补丁守护（游戏 pid 变化自动重打十补丁）...")
    ok, detail = start_patchd(
        notice=not args.no_patchd_notice,
        host_ip=pc,
    )
    print("  [%s] patchd %s（log: %s）"
          % ("ok" if ok else "!!", detail, os.path.relpath(PATCHD_LOG, ROOT)))
    if not ok:
        print("      补丁守护没起来 —— 手动 `python nc.py serve patch` 仍可用。")


if __name__ == "__main__":
    main()
