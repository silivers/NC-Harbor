#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""revive-toolkit 统一入口（唯一命令入口）。

设计原则（机器可读版见 project_manifest.json）：
  * **薄分发**：本文件只做命令注册与转发，不 import 任何业务模块、不写业务逻辑。
    所有动作最终落到既有脚本，保证「不改动无关业务逻辑」。
  * **唯一入口**：日常操作一律 ``python nc.py <group> <action> [args]``；
    只有服务生命周期（serve）与网络切换（link）允许直接调其底层脚本。
  * **可追溯**：每条命令执行前打印实际目标脚本，遇到问题能立刻定位到实现。
  * **可执行约定**：modules / lint / doctor 直接读 project_manifest.json，
    让「目录分层、模块边界、命名与调用约定」可被机器校验，而不只是文档。

用法::

    python nc.py --list                     # 列出全部命令
    python nc.py link status                # 当前网络模式
    python nc.py link offline --relaunch-game
    python nc.py serve start|stop|status|patch
    python nc.py panel --port 8090
    python nc.py data build|check|tables
    python nc.py capture frames <pcap> --detail
    python nc.py capture shape  <pcap> --out <json>
    python nc.py capture start [--name X] [--port 7001] [--note "..."]
    python nc.py capture status                 # 设备 tcpdump / 远端 pcap 是否在涨
    python nc.py capture stop  [--name X]       # pkill + pull + 魔数校验 + 帧摘要
    python nc.py capture list                   # 已落盘 pcap（server/captures/）
    python nc.py modules [--layer L1] [--action keep]
    python nc.py lint                       # 分层/命名/方向静态校验
    python nc.py doctor                     # 综合体检
    python nc.py docs                       # 发布包索引

退出码：0 成功；非 0 由被调脚本或校验结果决定。
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import nc_bootstrap  # 同目录：唯一路径真相源（只解析路径，无业务副作用）

ROOT = Path(__file__).resolve().parent
CAPTURES_DIR = Path(nc_bootstrap.CAPTURES)  # server/captures，抓包唯一落盘根
PY = sys.executable
MANIFEST = ROOT / "project_manifest.json"

# 短命子进程的窗口策略（2026-11-21「一直弹cmd」收口，实测两条硬规则）：
#   ① DETACHED_PROCESS 起的进程（patchd / 三服）**没有控制台**，它生的控制台子进程
#      会被 Windows 分配**新的可见控制台**（探针 GetConsoleWindow()=196876）⇒ 弹 cmd；
#      CREATE_NO_WINDOW 起的是「有控制台但无窗口」，子进程继承后不弹（hwnd=0）。
#   ② CREATE_NO_WINDOW **必须配显式 std 重定向**（PIPE/capture_output），否则子进程
#      的 std 句柄不被继承、输出直接丢（实测 print 不出来）。
# 因此：本文件只有**捕获型** spawn（test 并发转发，stdout=PIPE）带 NO_WIN；
# 透传型 `subprocess.call(cmd)`（输出要直接上终端）**不能加** NO_WIN。
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


# ---------------------------------------------------------------- 命令注册表
# 值 = (目标脚本相对路径, 固定参数)。用户额外参数一律追加到末尾并原样透传。
COMMANDS = {
    "link": {
        "status":   ("tools/ops/net_switch.py", ["status"]),
        "offline":  ("tools/ops/net_switch.py", ["offline"]),
        "official": ("tools/ops/net_switch.py", ["official"]),
        "toggle":   ("tools/ops/net_switch.py", ["toggle"]),
        "rules":    ("tools/ops/net_rules.py", ["generate"]),
        "check":    ("tools/ops/net_rules.py", ["check"]),
        "_help": "离线 ↔ 官服切换（唯一入口；status/offline/official/toggle/rules/check）",
    },
    "serve": {
        "start":   ("gateway/start_offline.py", ["start"]),
        "stop":    ("gateway/start_offline.py", ["stop"]),
        "restart": ("gateway/start_offline.py", ["restart"]),
        "status":  ("gateway/start_offline.py", ["status"]),
        "patch":   ("gateway/start_offline.py", ["patch"]),
        "patchd":  ("gateway/patch_daemon.py", []),
        "_help": "三服生命周期 + Lua 补丁（禁止单独 python server/nc_server.py）；"
                 "patchd 是补丁常驻守护：游戏 pid 变化自动重打十补丁（清单见 "
                 "gateway/start_offline.DEFAULT_PATCHES），"
                 "--notice 追加公告修复，--once --dry-run 可离线自检，"
                 "--loop 须由稳定宿主拉起",
    },
    "panel": {
        "start": ("tools/ops/web_admin.py", []),
        "_help": "Web 管理面板（默认 0.0.0.0:8090）",
    },
    "verify": {
        "show":    ("tools/ops/verify_framework.py", ["show"]),
        "run":     ("tools/ops/verify_framework.py", ["run"]),
        "confirm": ("tools/ops/verify_framework.py", ["confirm"]),
        "_help": "统一验收框架（判据真源见 server/data/verify_source.json）："
                 "show 聚合视图 / run 门禁(lint,doctor) / "
                 "confirm 人工确认一关(需 --shot --logcat --traffic --ledger 四证)；"
                 "同一框架的 Web 可视化在 8090 面板「统一验收」页",
    },
    "data": {
        "build":  ("tools/build/build_config_tables.py", []),
        "check":  ("tools/build/build_config_tables.py", ["--check"]),
        "tables": ("server/config_tables.py", []),
        "audit":       ("tools/ops/config_audit.py", []),
        "consumption": ("tools/ops/config_consumption.py", []),
        "_help": "本地配置表快照（623 张）/ 协议数据；data audit 出资产审计报告；"
                 "data consumption 扫真实消费点并出 B 类折算优先级报告"
                 "（--report 出报告 / --fix-tier 修 manifest 分级漂移）",
    },
    "capture": {
        "frames": ("tools/ops/cap_frames.py", []),
        "shape":  ("tools/ops/official_activity_extract.py", []),
        "verify": ("tools/ops/verify_resource_layout.py", []),
        "audit":  ("tools/ops/proto_audit.py", []),
        "scrub":  ("tools/ops/scrub_capture.py", []),
        "triage": ("tools/ops/gap_triage.py", []),
        "reach":  ("tools/ops/client_reach.py", []),
        "_help": "pcap 帧统计 / 官服形状导出 / 资源包防错位校验 / 协议覆盖审计（capture audit）；"
                 "scrub 批量解码→脱敏→重写 hex（--all/--verify/--report，绝不原地覆盖）；"
                 "triage 给 195+ 条 L1 缺口出「真值来源」分类清单；"
                 "reach 盘点「客户端真的会发 × 服务端只有空包」的协议缺口"
                 "（--report 出 md/json / --module X 只看某模块）；"
                 "内建 start/status/stop/list 固化抓包：强制 -s 设备、落盘 server/captures/、"
                 "魔数校验 + 帧摘要（详见 python nc.py --list）",
    },
    "log": {
        "tail":   ("tools/ops/log_tail.py", []),
        "follow": ("tools/ops/log_tail.py", ["--follow"]),
        "stats":  ("tools/ops/log_tail.py", ["--stats"]),
        "path":   ("tools/ops/log_tail.py", ["--path"]),
        "_help": "实时日志（与面板同源 state/logs/traffic.jsonl；"
                 "tail/follow/stats/path，支持 --level/--cmd/--q/--json）",
    },
    "ledger": {
        "tail": ("tools/ops/ledger_tail.py", []),
        "health": ("tools/ops/ledger_tail.py", ["health"]),
        "gaps": ("tools/ops/ledger_gaps.py", []),
        "coverage": ("tools/ops/ledger_coverage.py", []),
        "_help": "可追溯账本：资源变更（道具/货币/密钥，含 before→after）与账号操作；"
                 "tail 支持 --account/--kind/--cmd/--n/--json；"
                 "health 查事务接线 / 失败告警 / 各账号账本可读性 / post_push 语义；"
                 "gaps 查「改了状态却没记账」的请求（旁路 ledger_gaps.jsonl）；"
                 "coverage 量账本覆盖率（request 留痕 / 资源账目 / reconcile 占比）",
    },
    "state": {
        "coverage":  ("tools/ops/state_coverage.py", []),
        "snapshot":  ("tools/ops/state_snapshot.py", ["snapshot"]),
        "snapshots": ("tools/ops/state_snapshot.py", ["list"]),
        "restore":   ("tools/ops/state_snapshot.py", ["restore"]),
        "_help": "账号状态覆盖矩阵 + 时间维度兜底："
                 "coverage 列逐域记账/重登回灌；"
                 "snapshot [--dir DIR] [--keep N] [--label X] 收快照；"
                 "snapshots 列快照；restore <name> 整体回滚（自动留 pre_restore 安全网）。"
                 "定时由外部调度器调 snapshot，不做常驻线程",
    },
    "progress": {
        "show":          ("tools/ops/progress_cli.py", ["show"]),
        "set-level":     ("tools/ops/progress_cli.py", ["set-level"]),
        "mark-finished": ("tools/ops/progress_cli.py", ["mark-finished"]),
        "unlock":        ("tools/ops/progress_cli.py", ["unlock"]),
        "_help": "P2 账号进度显式入口：成就/等级经验/解锁。"
                 "show | set-level --lv N [--exp N] | mark-finished --ids a,b | "
                 "unlock --category heroes --ids x,y [--mode progressive|all]；"
                 "不模拟官方经验公式，写入自动进账本",
    },
    "debt": {
        "scan": ("tools/ops/debt_scan.py", []),
        "_help": "技术债度量（只读、非闸门）：文件/函数规模、吞异常、可疑硬编码、"
                 "结构相似函数对；--section size|funcs|swallow|hardcode|dup，"
                 "--json 输出明细",
    },
    "freeze": {
        "create":  ("tools/ops/freeze.py", ["create"]),
        "list":    ("tools/ops/freeze.py", ["list"]),
        "verify":  ("tools/ops/freeze.py", ["verify"]),
        "restore": ("tools/ops/freeze.py", ["restore"]),
        "delete":  ("tools/ops/freeze.py", ["delete"]),
        "clean":   ("tools/ops/freeze.py", ["clean-replaced"]),
        "diff":    ("tools/ops/freeze.py", ["diff"]),
        "export":  ("tools/ops/freeze.py", ["export"]),
        "lock":    ("tools/ops/freeze.py", ["lock"]),
        "guard":   ("tools/ops/freeze.py", ["guard"]),
        "_help": "部署级快照 / 回退（快照落 freeze/，不入 git）："
                 "create [--note X] [--layers L0,...,L7] [--force] 固化带 manifest 的快照"
                 "（默认全层：L0 存档+L1 数据+L2 协议+L3 配置+L4 frida+L5 运行代码+"
                 "L6 APK+L7 资源；L6/L7 首次从设备拉，之后用 deploy/ 缓存；固化前跑门禁）；"
                 "list 列快照；verify <name> 校验 sha256；"
                 "restore <name> [--yes] 整组回退（先自动固化当前状态作撤销点，"
                 "旧目录改名 *.replaced-<stamp> 保留）；delete <name>；clean 清理 replaced 备份；"
                 "diff <a> [b] 对比两份状态（b 默认 current）；"
                 "export <name> [--no-saves|--no-client|--no-resources] 导出 NC-Harbor/ 部署包到 deploy/exports/；"
                 "lock [--on|--off] 版本锁；guard 检查配置是否偏离锁定基线",
    },
    "provision": {
        "check": ("tools/ops/provision.py", ["--check"]),
        "fix":   ("tools/ops/provision.py", ["--fix"]),
        "_help": "新机部署：把依赖/证书/配置快照/门禁/随包 APK+资源/frida-server(ABI 探测)/网络/账号"
                 "串成一条可重试入口。provision 完整部署；"
                 "check 只体检不修改；fix 自动修复可修复项；"
                 "两者均可加 --skip-device 跳过设备侧（无模拟器时自检）",
    },
}

SPECIAL = {
    "modules": "查询 project_manifest.json 的模块分层与处置建议",
    "lint":    "分层/方向/命名静态校验",
    "doctor":  "综合体检：关键文件 + 快照 + 链路状态",
    "docs":    "发布包索引",
}


# ---------------------------------------------------------------- 基础工具
def _load_manifest():
    if not MANIFEST.exists():
        print(f"[!] 缺少清单: {MANIFEST}")
        return {}
    with open(MANIFEST, "r", encoding="utf-8") as f:
        return json.load(f)


def _run(script, args, cwd=None):
    target = ROOT / script
    if not target.exists():
        print(f"[!] 目标脚本不存在: {target}")
        return 2
    cmd = [PY, str(target), *[str(a) for a in args]]
    # flush=True：子进程直写自己的 stdout，父进程不刷缓冲会让这行提示
    # 跑到子进程输出之后（--follow 时尤其明显）。
    print(f"[nc] -> {script} {' '.join(str(a) for a in args)}".rstrip(),
          flush=True)
    try:
        return subprocess.call(cmd, cwd=str(cwd or ROOT))
    except OSError as e:
        print(f"[!] 启动失败: {e}")
        return 2


def _list_commands():
    print(f"统一入口: python nc.py <group> <action> [args]   (root={ROOT})")
    for group, actions in COMMANDS.items():
        print(f"\n[{group}] {actions.get('_help', '')}")
        for name, val in actions.items():
            if name.startswith("_"):
                continue
            script, fixed = val
            print(f"  {name:<12} -> {script} {' '.join(fixed)}")
    print("\n[内建动作]")
    for name, desc in SPECIAL.items():
        print(f"  {name:<12} {desc}")
    print("\n[capture 内建] 抓包流程固化（pcap 一律落 server/captures/）")
    print("  start [--name X] [--port 7001] [--remote /sdcard/cap.pcap]")
    print("        [--serial <设备号>] [--note \"打开任务页\"]")
    print("        清远端旧包 → 后台起 tcpdump → 写 .session.json → 打印下一步")
    print("  status [--serial ...] [--remote ...]   # 设备在线/tcpdump 在不在/远端包在不在涨")
    print("  stop   [--name X] [--serial ...] [--remote ...] [--no-summary] [--keep-remote]")
    print("        pkill → pull → 校验魔数+大小+TCP包数 → .summary.txt → 回写 session")
    print("  list                                   # 列已落盘 pcap / session / summary")
    print("  pull <remote> [local]                  # 兼容旧用法（local 限定在 captures/ 下）")
    print("\n提示：额外参数原样透传，例如 "
          "python nc.py link offline --relaunch-game --patch")


# ---------------------------------------------------------------- 内建动作
def _pop_jobs(extra):
    """从透传参数里摘出并发度（--jobs N / -j N / --jobs=N），返回（剩余参数, N）。

    默认 4 路并发（2026-11-19 改成默认）：串行跑全量 ~291s，其中约 200s 是
    「每个脚本各自构造一次 Dispatcher」的重复 IO，并发后 ~68s。并发只是执行
    方式的选择，判定口径（退出码 + OK/FAIL 计数）一个字都没改。
    `project_manifest.json` 的 `test_policy.serial_only` 里的脚本仍随后串行。
    要退回串行：`--jobs 1`。
    """
    rest, n = [], DEFAULT_JOBS
    i = 0
    while i < len(extra):
        x = extra[i]
        if x in ("--jobs", "-j") and i + 1 < len(extra):
            try:
                n = max(1, int(extra[i + 1]))
            except (TypeError, ValueError):
                n = 1
            i += 2
            continue
        if x.startswith("--jobs="):
            try:
                n = max(1, int(x.split("=", 1)[1]))
            except (TypeError, ValueError):
                n = 1
            i += 1
            continue
        rest.append(x)
        i += 1
    return rest, n


def _modules(args):
    m = _load_manifest()
    layer = None
    action = None
    if "--layer" in args:
        layer = args[args.index("--layer") + 1]
    if "--action" in args:
        action = args[args.index("--action") + 1]
    print("=== 分层 ===")
    for k, v in m.get("layers", {}).items():
        if layer and k != layer:
            continue
        print(f"  {k:<4} {v['name']:<8} {', '.join(v['paths'])[:88]}")
    print("\n=== 显式登记模块（需关注处置建议） ===")
    for name, meta in m.get("explicit_modules", {}).items():
        if layer and meta.get("layer") != layer:
            continue
        if action and meta.get("action") != action:
            continue
        print(f"  {meta.get('layer', '?'):<4} {meta.get('action', '?'):<18} "
              f"{name:<42} {meta.get('note', '')[:60]}")
    print("\n=== 命名规则 ===")
    for r in m.get("naming_rules", []):
        print(f"  {r['pattern']:<28} {r['layer']}  {r['meaning'][:58]}")
    print("\n=== 重复能力（建议合并） ===")
    for d in m.get("duplicates", []):
        print(f"  {d['capability']}: {d['advice'][:78]}")
    return 0


def _lint(args):
    m = _load_manifest()
    problems = []
    analysis_mods = {Path(p).stem for p in glob.glob(str(ROOT / "analysis" / "*.py"))}
    # 与 server/ 同名的模块（如 proto_pool.py）属于 L1 内部 import，
    # 不算跨层依赖；只排除真正只在 analysis/ 存在的名字。
    server_mods = {p.stem for p in (ROOT / "server").glob("*.py")}
    analysis_only = analysis_mods - server_mods
    l1_dirs = [ROOT / "server", ROOT / "gateway"]
    for d in l1_dirs:
        for p in sorted(d.glob("*.py")):
            raw = p.read_text(encoding="utf-8", errors="replace")
            # 只看代码行：注释/文档里出现示例命令不应算违规
            text = "\n".join(l for l in raw.splitlines()
                             if not l.lstrip().startswith("#"))
            rel = os.path.relpath(p, ROOT).replace("\\", "/")
            if re.search(r"sys\.path\.insert\([^)]*analysis", text):
                problems.append((rel, "L1 禁止 sys.path.insert 指向 analysis/"))
            for mod in analysis_only:
                if re.search(rf"^\s*(from\s+{re.escape(mod)}\s+import|import\s+{re.escape(mod)}\b)",
                             text, re.M):
                    problems.append((rel, f"L1 禁止 import 静态分析模块 {mod}"))
                    break
    # 物理分层校验：L3 脚本必须有统一路径引导，L1 目录不得残留 L3 命名脚本
    exempt = set(m.get("bootstrap_exempt", []))
    tool_pys = sorted((ROOT / "tools").glob("*/*.py"))
    for p in tool_pys:
        rel = os.path.relpath(p, ROOT).replace("\\", "/")
        if rel in exempt:
            continue
        if "import nc_bootstrap" not in p.read_text(encoding="utf-8", errors="replace"):
            problems.append((rel, "L3 脚本缺少 nc_bootstrap 路径引导"))
    for pat in ("selftest_*.py", "gen_*.py", "build_config_tables.py", "net_*.py",
                "pcap_*.py", "verify_*.py", "log_tail.py", "ui_probe.py",
                "web_admin.py", "account_manager.py"):
        for p in (ROOT / "server").glob(pat):
            problems.append((f"server/{p.name}", "L3 脚本仍残留在 L1 目录"))
    # 清单里的 archive-candidate 是否在文档中仍被当作入口
    print("=== 分层/方向/命名/物理归位校验 ===")
    print(f"扫描 L1 文件 {sum(len(list(d.glob('*.py'))) for d in l1_dirs)} 个，"
          f"L3 工具 {len(tool_pys)} 个")
    if problems:
        for rel, why in problems:
            print(f"  [VIOLATION] {rel} :: {why}")
        print(f"\n{len(problems)} 处违规")
        return 1
    print("  0 处违规：L1 未依赖 analysis/、L3 引导完整、L1 未残留 L3 脚本")
    rules = m.get("direction_rules", [])
    print(f"\n方向规则 {len(rules)} 条、命名规则 {len(m.get('naming_rules', []))} 条、"
          f"调用约定 {len(m.get('call_conventions', []))} 条（见 project_manifest.json）")
    return 0


def _doctor(args):
    print("=== 1. 关键文件 ===")
    need = [
        "nc.py", "nc_bootstrap.py", "project_manifest.json",
        "server/data/verify_source.json", "server/data/issues_registry.json",
        "server/data/config_tables.json.gz", "server/data/config_tables_manifest.json",
        "server/data/store_shelves.json",
        "server/data/cmdmap.json", "server/config_tables.py", "server/proto_pool.py",
        "gateway/start_offline.py", "tools/ops/net_switch.py", "server/nc_handlers.py",
        "server/activity_single.py", "tools/ops/pcap_reader.py",
    ]
    missing = []
    for rel in need:
        p = ROOT / rel
        ok = p.exists()
        print(f"  [{'OK' if ok else 'MISS'}] {rel}")
        if not ok:
            missing.append(rel)
    pb = glob.glob(str(ROOT / "server" / "data" / "pb" / "*.pb"))
    print(f"  [{'OK' if len(pb) >= 190 else 'MISS'}] server/data/pb/*.pb = {len(pb)} 份")
    print("\n=== 2. 配置表快照自检 ===")
    rc_data = _run("tools/build/build_config_tables.py", ["--check"])
    print("\n=== 3. 链路状态（只读） ===")
    rc_link = _run("tools/ops/net_switch.py", ["status"])
    # ---------------------------------------------------------- 4. 数据单源
    print("\n=== 4. 数据单源 ===")
    legacy_bad = 0
    try:
        sys.path.insert(0, str(ROOT / "server"))
        import state_journal as SJ
        findings = SJ.check_single_source()
        active = SJ.active_account_id()
        wd = SJ.write_dir_of(active)
        print(f"  激活账号 {active} -> {os.path.relpath(wd, ROOT)}")
        if not findings:
            print("  [OK] 真值单一：无遗留全局目录、无 currency 误用、无静默跨账号写")
        for level, text in findings:
            print(f"  [{'WARN' if level == 'warn' else 'INFO'}] {text}")
            if level == "warn":
                legacy_bad += 1
    except Exception as e:
        print(f"  [MISS] 单源检查失败: {e}")
        legacy_bad += 1
    print("\n=== 体检结论 ===")
    bad = len(missing) + (1 if len(pb) < 190 else 0) + (1 if rc_data else 0) + legacy_bad
    print(f"  关键文件缺失 {len(missing)}、proto {len(pb)}、data check rc={rc_data}；"
          f"link status rc={rc_link}（只读状态命令，rc 仅作提示、不计入结论）；"
          f"数据单源告警 {legacy_bad}")
    print("  " + ("静态体检全部就绪" if bad == 0 else "存在缺口，按上面 MISS/FAIL 修复"))
    return 0 if bad == 0 else 1


def _docs(args):
    """发布包索引：只列随包发布的说明与机器真源，不依赖可删除的材料目录。"""
    idx = [
        ("README.md", "发布说明：安装 / 启动 / 能力 / 边界"),
        ("project_manifest.json", "机器可读结构清单（nc.py modules/lint 读它）"),
        ("server/data/verify_source.json", "玩家视角判据 + 功能项机器真源"),
        ("server/data/issues_registry.json", "问题 ID + 状态机器真源"),
        ("server/data/resource_layout_manifest.json", "资源布局清单"),
        ("server/README.md", "服务端目录/接口说明"),
    ]
    for p, why in idx:
        mark = "OK  " if (ROOT / p).exists() else "MISS"
        print(f"  [{mark}] {p:<38} {why}")
    return 0


# ------------------------------------------------------------ capture 内建（抓包固化）
# 纪律（2026-11-24 定型，来源 RUNBOOK §2 + 真机抓包反复踩的坑）：
#   ① 所有 adb 调用强制带 -s <serial>；serial 优先 --serial / NC_ADB，
#      否则从 adb devices 动态取第一台在线设备（不写死任何设备）；
#   ② tcpdump 在设备侧常驻，PC 侧用一个 DETACHED 的 adb.exe 持有会话（短命 adb
#      用 NO_WIN + 显式 std 重定向；常驻持有者用 DETACHED，alive 跨工具调用）；
#   ③ stop 必须把 pcap 拉到 server/captures/ 并校验魔数/大小/TCP 包数，校验不过
#      返回非 0 —— 绝不把「adb pull 退出 0」当成「抓包成功」；
#   ④ 每次抓包留 .session.json（可追溯）+ .summary.txt（帧覆盖），供后续分析。
_CAP_REMOTE = "/sdcard/cap.pcap"
_CAP_PORT = "7001"          # 官服主协议端口；离线服由 nc_runtime 端口决定，用 --port 覆盖


def _cap_default_serial():
    """动态默认设备：NC_ADB > adb devices 第一台在线设备。"""
    env = os.environ.get("NC_ADB", "").strip()
    if env:
        return env
    try:
        out = subprocess.run(["adb", "devices"], cwd=str(ROOT),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             creationflags=NO_WIN, timeout=20).stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return None

_CAP_TCPDUMP = "/data/local/tmp/tcpdump"
_CAP_MAGIC = (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4",
              b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
_CAP_DETACHED = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))


def _cap_parse(args):
    """解析 capture 子命令参数 → (位置参数, 选项字典)。

    支持 --name/--remote/--port/--serial/--note 与 --no-summary/--keep-remote/
    --force；未知 --xx 原样留作位置参数，让调用方明确报错，不静默吞掉。
    """
    opts = {}
    positional = []
    keys = {"--name", "--remote", "--port", "--serial", "--note"}
    flags = {"--no-summary", "--keep-remote", "--force"}
    i = 0
    while i < len(args):
        x = args[i]
        if x in keys and i + 1 < len(args):
            opts[x[2:]] = args[i + 1]
            i += 2
            continue
        if x.startswith("--") and "=" in x and x.split("=", 1)[0] in keys:
            k, v = x[2:].split("=", 1)
            opts[k] = v
            i += 1
            continue
        if x in flags:
            opts[x[2:]] = True
            i += 1
            continue
        positional.append(x)
        i += 1
    return positional, opts


def _adb_base(serial):
    return ["adb", "-s", serial]


def _adb_run(serial, shell_cmd):
    """短命设备 shell 命令：强制 -s + NO_WIN + 显式 std 重定向（G9 纪律）。"""
    cmd = _adb_base(serial) + ["shell", shell_cmd]
    print("[nc] -> " + " ".join(cmd))
    return subprocess.run(cmd, cwd=str(ROOT), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, creationflags=NO_WIN)


def _adb_online(serial):
    try:
        r = subprocess.run(_adb_base(serial) + ["get-state"], cwd=str(ROOT),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           creationflags=NO_WIN, timeout=20)
        return r.returncode == 0 and "device" in r.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return False


def _cap_running(serial):
    out = _adb_run(serial, "su -c 'ps -A | grep tcpdum[p]'").stdout.decode("utf-8", "replace")
    return [l.strip() for l in out.splitlines() if "tcpdump" in l and "grep" not in l]


def _cap_remote_size(remote, serial):
    """远端 pcap 字节数；不存在 / 不可读返回 None。"""
    r = _adb_run(serial, f"su -c 'stat -c %s {remote}'")
    txt = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode != 0 or not txt.isdigit():
        return None
    return int(txt)


def _cap_session_path(name):
    return CAPTURES_DIR / f"{name}.session.json"


def _cap_save_session(name, data):
    p = _cap_session_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return p


def _cap_validate_pcap(path):
    """硬校验 pcap 全局头：存在 + ≥24B + 魔数合法。返回 (ok, reason, size)。"""
    if not path.exists():
        return False, "文件不存在", 0
    size = path.stat().st_size
    if size < 24:
        return False, f"文件太小({size}B)，pcap 全局头至少 24B", size
    with open(path, "rb") as f:
        magic = f.read(4)
    if magic not in _CAP_MAGIC:
        return False, f"魔数 {magic.hex()} 不是 pcap（可能拉到了 HTML 错误页）", size
    return True, "ok", size


def _cap_packet_count(path):
    """数有 TCP 载荷的 IP 包；0 包说明端口/过滤写错或没点界面。"""
    try:
        from pcap_reader import read_packets  # nc_bootstrap 已注入 tools/ops
        return sum(1 for _ in read_packets(str(path)))
    except Exception as e:
        print(f"  [WARN] TCP 包数统计失败: {e}")
        return -1


def _cap_summary(pcap, name):
    """调用既有 cap_frames.py 出帧覆盖摘要，落 .summary.txt。"""
    out = CAPTURES_DIR / f"{name}.summary.txt"
    r = subprocess.run([PY, str(ROOT / "tools" / "ops" / "cap_frames.py"), str(pcap)],
                       cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       creationflags=NO_WIN, timeout=120)
    txt = r.stdout.decode("utf-8", "replace")
    with open(out, "w", encoding="utf-8") as f:
        f.write(txt)
    return out, txt


def _cap_start(args):
    pos, o = _cap_parse(args)
    name = o.get("name") or (pos[0] if pos else time.strftime("cap_%Y%m%d_%H%M%S"))
    remote = o.get("remote") or _CAP_REMOTE
    port = o.get("port") or _CAP_PORT
    serial = o.get("serial") or _cap_default_serial()
    if not serial:
        print("[!] 未指定设备且 adb devices 无在线设备；用 --serial 或 NC_ADB 指定")
        return 2
    note = o.get("note") or ""
    local = CAPTURES_DIR / f"{name}.pcap"
    if local.exists() and not o.get("force"):
        print(f"[!] 本地已存在 {local.name}；换 --name 或加 --force 覆盖")
        return 2
    if not _adb_online(serial):
        print(f"[!] 设备 {serial} 不在线（adb get-state 失败）；先确认真机/离线服在线")
        return 2
    running = _cap_running(serial)
    if running and not o.get("force"):
        print("[!] 设备已有 tcpdump 在跑；先 capture stop 或加 --force 强杀重启：")
        for line in running:
            print("    " + line)
        return 2
    if running:
        _adb_run(serial, "su -c 'pkill -f \"tcpdum[p]\"'")
        time.sleep(1)
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    _adb_run(serial, f"su -c 'rm -f {remote}'")
    tcp = f"su -c '{_CAP_TCPDUMP} -i any -s0 -U -w {remote} port {port}'"
    cmd = _adb_base(serial) + ["shell", tcp]
    print("[nc] -> " + " ".join(cmd))
    kwargs = dict(cwd=str(ROOT), stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        kwargs["creationflags"] = _CAP_DETACHED
    proc = subprocess.Popen(cmd, **kwargs)
    time.sleep(2)
    if not _cap_running(serial):
        print("[!] tcpdump 没能常驻（设备 ps 里没有）；检查 /data/local/tmp/tcpdump 与 root")
        return 2
    sess = {
        "name": name, "remote": remote, "port": port, "serial": serial,
        "note": note, "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "local_target": str(local), "holder_pid": proc.pid,
        "command": " ".join(cmd), "status": "running",
        "remote_size_at_start": _cap_remote_size(remote, serial),
    }
    sp = _cap_save_session(name, sess)
    print(f"\n[OK] 抓包已启动  name={name}  port={port}  device={serial}")
    print(f"  远端: {remote}   本地目标: {local}")
    print(f"  会话: {sp}")
    print(f"  下一步: 撤 DNAT 回官服/点目标界面（每页停 4~8s），再执行：")
    print(f"          python nc.py capture stop --name {name}")
    return 0


def _cap_status(args):
    pos, o = _cap_parse(args)
    serial = o.get("serial") or _cap_default_serial()
    if not serial:
        print("[!] 未指定设备且 adb devices 无在线设备；用 --serial 或 NC_ADB 指定")
        return 2
    remote = o.get("remote") or _CAP_REMOTE
    online = _adb_online(serial)
    print(f"设备 {serial}: {'ONLINE' if online else 'OFFLINE'}")
    running = _cap_running(serial) if online else []
    print(f"tcpdump: {'RUNNING' if running else 'STOPPED'}")
    for line in running:
        print("  " + line)
    size = _cap_remote_size(remote, serial) if online else None
    print(f"远端 {remote}: {size if size is not None else 'N/A'} B")
    sessions = sorted(CAPTURES_DIR.glob("*.session.json")) if CAPTURES_DIR.exists() else []
    for p in sessions:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("status") == "running":
            print(f"  [session] {d.get('name')} port={d.get('port')} "
                  f"note={d.get('note')} started={d.get('started_at')}")
    return 0 if online else 2


def _cap_stop(args):
    pos, o = _cap_parse(args)
    name = o.get("name") or (pos[0] if pos else "cap")
    serial = o.get("serial") or _cap_default_serial()
    if not serial:
        print("[!] 未指定设备且 adb devices 无在线设备；用 --serial 或 NC_ADB 指定")
        return 2
    sp = _cap_session_path(name)
    sess = {}
    if sp.exists():
        try:
            sess = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"[WARN] 会话文件损坏，按命令行参数继续: {sp}")
    remote = o.get("remote") or sess.get("remote") or _CAP_REMOTE
    local = CAPTURES_DIR / f"{name}.pcap"
    _adb_run(serial, "su -c 'pkill -f \"tcpdum[p]\"'")
    time.sleep(1)
    rsize = _cap_remote_size(remote, serial)
    if rsize is None:
        print(f"[!] 远端 {remote} 不存在；不拉回，避免假成功")
        return 2
    if rsize <= 24:
        # 24B = 只有 pcap 全局头（0 包）：文件有效但没抓到流量，照常落盘 + 警告，
        # 让用户看 .summary.txt 自己判断是不是端口写错/没点到界面（别静默拦掉）。
        print(f"  [WARN] 远端只有 {rsize}B（仅 pcap 头，0 包）；照常落盘供分析")
    _adb_run(serial, f"su -c 'chmod 644 {remote}'")
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    cmd = _adb_base(serial) + ["pull", remote, str(local)]
    print("[nc] -> " + " ".join(cmd))
    try:
        rc = subprocess.call(cmd, cwd=str(ROOT))
    except OSError as e:
        print(f"[!] adb pull 启动失败: {e}")
        return 2
    if rc != 0:
        print(f"[!] adb pull 失败 rc={rc}（不算落盘）")
        return rc or 2
    ok, why, size = _cap_validate_pcap(local)
    if not ok:
        print(f"[!] 落盘校验失败: {why}  路径={local}")
        return 2
    packets = _cap_packet_count(local)
    if packets == 0:
        print("  [WARN] 0 个 TCP 载荷包：端口/过滤可能不对，或没点到目标界面")
    summary = None
    if not o.get("no-summary"):
        summary, txt = _cap_summary(local, name)
        print("\n--- 帧覆盖摘要 ---")
        print("\n".join(txt.splitlines()[:16]))
        print(f"  完整摘要: {summary}")
    sess.update({
        "status": "stopped", "stopped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "size": size, "remote_size": rsize, "packets": packets,
        "local_path": str(local),
        "summary": str(summary) if summary else None,
    })
    _cap_save_session(name, sess)
    if not o.get("keep-remote"):
        _adb_run(serial, f"su -c 'rm -f {remote}'")
    print(f"\n[OK] pcap 已落盘并校验通过: {local}  ({size}B, {packets} 个 TCP 包)")
    print(f"  会话: {sp}")
    print(f"  下一步: python nc.py capture frames {local} --detail")
    return 0


def _cap_list(args):
    pos, o = _cap_parse(args)
    pat = pos[0] if pos else "*"
    files = sorted(CAPTURES_DIR.glob(f"{pat}.pcap")) if CAPTURES_DIR.exists() else []
    for p in files:
        sess = _cap_session_path(p.stem)
        tags = []
        if sess.exists():
            try:
                d = json.loads(sess.read_text(encoding="utf-8"))
                tags.append(d.get("status", "?"))
                if d.get("note"):
                    tags.append(d["note"][:28])
            except (OSError, ValueError):
                tags.append("session?")
        if (CAPTURES_DIR / f"{p.stem}.summary.txt").exists():
            tags.append("summary")
        print(f"  {p.stat().st_size:>12}B  {p.name:<44} {' / '.join(tags)}")
    print(f"  共 {len(files)} 份（{CAPTURES_DIR}）")
    return 0


def _cap_pull(args):
    pos, o = _cap_parse(args)
    serial = o.get("serial") or _cap_default_serial()
    if not serial:
        print("[!] 未指定设备且 adb devices 无在线设备；用 --serial 或 NC_ADB 指定")
        return 2
    remote = pos[0] if pos else (o.get("remote") or _CAP_REMOTE)
    local = Path(pos[1]) if len(pos) > 1 else (CAPTURES_DIR / Path(remote).name)
    if not local.is_absolute():
        local = ROOT / local
    try:
        inside = local.resolve().is_relative_to(CAPTURES_DIR.resolve())
    except (OSError, ValueError):
        inside = False
    if not inside:
        print(f"[!] 落盘路径必须在 {CAPTURES_DIR} 下（纪律：pcap 只进项目目录）")
        return 2
    local.parent.mkdir(parents=True, exist_ok=True)
    cmd = _adb_base(serial) + ["pull", remote, str(local)]
    print("[nc] -> " + " ".join(cmd))
    try:
        rc = subprocess.call(cmd, cwd=str(ROOT))
    except OSError as e:
        print(f"[!] adb pull 启动失败: {e}")
        return 2
    if rc != 0:
        return rc or 2
    ok, why, size = _cap_validate_pcap(local)
    if not ok:
        print(f"[!] 落盘校验失败: {why}  路径={local}")
        return 2
    print(f"[OK] {local}  ({size}B)")
    return 0


def _capture_builtin(action, args):
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    handler = {
        "list": _cap_list, "pull": _cap_pull, "start": _cap_start,
        "status": _cap_status, "stop": _cap_stop,
    }.get(action)
    return handler(args) if handler else _cap_unknown(action)


def _cap_unknown(action):
    print(f"[!] 未知 capture 动作: {action}；可选 list/pull/start/status/stop")
    return 2


# ---------------------------------------------------------------- 主分派
def main(argv):
    if not argv or argv[0] in ("--list", "-l", "help", "--help"):
        _list_commands()
        return 0
    group, rest = argv[0], argv[1:]
    if group == "modules":
        return _modules(rest)
    if group == "lint":
        return _lint(rest)
    if group == "doctor":
        return _doctor(rest)
    if group == "docs":
        return _docs(rest)
    if group == "panel":
        # panel 的 start 可省略：python nc.py panel --port 8090
        extra = rest[1:] if rest and rest[0] == "start" else rest
        script, fixed = COMMANDS["panel"]["start"]
        return _run(script, fixed + extra)
    if group == "capture" and rest and rest[0] in ("list", "pull", "start", "status", "stop"):
        return _capture_builtin(rest[0], rest[1:])
    if group not in COMMANDS:
        print(f"[!] 未知命令组: {group}\n")
        _list_commands()
        return 2
    actions = COMMANDS[group]
    if not rest or rest[0].startswith("-"):
        print(f"[{group}] {actions.get('_help', '')}")
        for name, val in actions.items():
            if name.startswith("_"):
                continue
            script, fixed = val
            print(f"  {name:<12} -> {script} {' '.join(fixed)}")
        return 0
    action, extra = rest[0], rest[1:]
    if action not in actions or action.startswith("_"):
        print(f"[!] {group} 无此动作: {action}；可选 "
              f"{[k for k in actions if not k.startswith('_')]}")
        return 2
    script, fixed = actions[action]
    return _run(script, fixed + extra)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
