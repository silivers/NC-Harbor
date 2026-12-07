#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云图计划 · 统一验收框架（VERIFY）

把散落的三类验收资产收成一条可复跑、可观测的链：

  1. server/data/verify_source.json   —— 14 个玩家动线模块 × G1~G6 判据（机器真源）
  2. server/data/issues_registry.json —— 问题 ID + 状态（机器真源）
  3. nc.py lint / doctor              —— 离线门禁（唯一执行入口）

三条纪律（代码层强制，不可绕过）：

  D1 自动判定上限 🟡
     机器只能证明「离线通过」。✅ 必须人工附四证（截图/logcat/上下行/账本）
     显式确认；run_gates() 永远不会写 confirmations。
  D2 单一真源
     模块/关卡判据与问题状态只读 server/data/*.json（由构建期工具
     tools/ops/gen_machine_inputs.py 固化）；本模块只做聚合，不复制事实，
     也不依赖说明性材料是否存在。
  D3 零副作用
     结果写 server/state/verify/，不碰 server/state/write/ 与 ledger.jsonl；
     门禁的账本 +0 隔离判据不受影响。

CLI：
  python tools/ops/verify_framework.py show
  python tools/ops/verify_framework.py run [all|lint|test|doctor]
  python tools/ops/verify_framework.py confirm <模块id> <G1..G6> \\
      --shot <路径> --logcat <路径> --traffic <路径> --ledger <路径> [--note 说明]
"""
import os as _os
import sys as _sys

# --- 项目路径引导（物理分层 2026-11-10，勿删）---
_sys.path.insert(
    0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
)
import nc_bootstrap  # noqa: E402

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

nc_bootstrap.setup()

ROOT = nc_bootstrap.ROOT
DATA = nc_bootstrap.DATA
STATE = nc_bootstrap.STATE
VERIFY_SOURCE = os.path.join(DATA, "verify_source.json")
ISSUES_SOURCE = os.path.join(DATA, "issues_registry.json")
VERIFY_DIR = os.path.join(STATE, "verify")
REGISTRY_FILE = os.path.join(VERIFY_DIR, "registry.json")
RUNS_FILE = os.path.join(VERIFY_DIR, "runs.jsonl")
CONFIRMS_FILE = os.path.join(VERIFY_DIR, "confirmations.jsonl")

NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# G1~G6 通用判据；与 server/data/verify_source.json 一起固化，本处是唯一代码真源。
GATES = [
    {"id": "G1", "name": "进得去", "criteria": "从主界面按正常路径打开模块：页面出现、标题/列表非空、不白屏不转圈"},
    {"id": "G2", "name": "看得见", "criteria": "文字/数值/图标是真实内容，不是占位符、不是空 reward 格"},
    {"id": "G3", "name": "点得动", "criteria": "点按钮/页签/返回每次都有响应，返回与底 tab 不失灵"},
    {"id": "G4", "name": "有真反馈", "criteria": "完成一次写操作：弹奖励且背包/数值当场同步增加，不是只弹窗不发货"},
    {"id": "G5", "name": "关得掉", "criteria": "页面能关、重开状态正确、回主城不弹窗墙"},
    {"id": "G6", "name": "留得住", "criteria": "force-stop 冷启重进：操作结果仍在，登录收敛一次、零新增 LUA Error"},
]
GATE_IDS = {g["id"] for g in GATES}

# 证据四件套（判据已固化在 GATES / EVIDENCE_LABELS）
EVIDENCE_KINDS = ("screenshot", "logcat", "traffic", "ledger")
EVIDENCE_LABELS = {
    "screenshot": "真机截图（打开后/操作后）",
    "logcat": "logcat 零 LUA Error",
    "traffic": "stub.log / nc.py log tail 上下行",
    "ledger": "ledger.jsonl 操作前后账本",
}

STATUS_CHARS = ("🔴", "🟡", "✅", "🔵", "⚪")
MODULE_RE = re.compile(r"^###\s+(\d+\.\d+)\s+(.+?)（([A-Z][A-Z/]*)\s*域(?:[，：].*?)?）")
FIELD_RE = re.compile(r"^-\s+\*\*(玩家动作|应见|陷阱|状态|命令)\*\*[：:]\s*(.*)$")
PRIO_RE = re.compile(r"^\|\s*(P[0-3])\s*\|\s*([^|]+)\|")
ISSUE_RE = re.compile(
    r"\b((?:UX|FAKE|GATE|GAP|BUG|STA|DEC|BND|DEV|DEBT)-\d{2})\b"
)
# 功能项表：ID 前缀 F- 唯一，避免与 ISSUES 的 UX-/FAKE- 等混淆。
# 一行 = 一个可独立验收的最小功能项，挂在「系统/容器」下，场景入口可多个。
FEATURE_RE = re.compile(r"^\|\s*(F-[A-Z0-9-]+)\s*\|")
VIOLATION_RE = re.compile(r"(\d+)\s*处违规")

GATE_COMMANDS = {
    "lint": ["lint"],
    "doctor": ["doctor"],
}


# ---------------------------------------------------------------- 构建期解析器
# 下面两个 parse_* 只由 tools/ops/gen_machine_inputs.py 在构建发布包时调用；
# 运行时 build_registry() 只读固化好的 JSON，不读任何说明性材料。
def parse_player_view(text):
    """从验收材料解析模块清单（构建期用）。纯函数，便于自检。"""
    modules = []
    cur = None
    prio_map = {}
    for line in text.splitlines():
        p = PRIO_RE.match(line.strip())
        if p:
            for mid in re.findall(r"\b\d+\.\d+\b", p.group(2)):
                prio_map[mid] = p.group(1)
        m = MODULE_RE.match(line.strip())
        if m:
            cur = {
                "id": m.group(1),
                "title": m.group(2).strip(),
                "domain": m.group(3),
                "action": "", "expect": "", "traps": "", "status": "",
                "commands": "", "priority": prio_map.get(m.group(1), ""),
            }
            modules.append(cur)
            continue
        if cur is None:
            continue
        f = FIELD_RE.match(line.strip())
        if f:
            key, val = f.group(1), f.group(2).strip()
            cur[{"玩家动作": "action", "应见": "expect", "陷阱": "traps",
                 "状态": "status", "命令": "commands"}[key]] = val

    for mod in modules:
        mod["priority"] = prio_map.get(mod["id"], "")
        found = [s for s in STATUS_CHARS if s in mod["status"]]
        mod["status_char"] = found[0] if len(found) == 1 else ""
        mod["status_text"] = re.sub(r"^[🔴🟡✅🔵⚪]\s*", "", mod["status"]).strip()
        blob = " ".join((mod["traps"], mod["expect"], mod["status_text"]))
        mod["issue_ids"] = sorted(set(ISSUE_RE.findall(blob)))
    return modules


def parse_features(text):
    """从验收材料的功能项表解析细粒度验收单元（构建期用）。纯函数。

    一行 = 一个最小可验收功能项。列顺序：
      ID | 系统/容器 | 功能项 | 场景入口 | 用户动作 | 可见反馈
         | 协议 | 落盘域 | 自检 | 状态
    系统名内部允许 '/'（如「标准行动/周期任务」），多父用 ' & ' 分隔。
    """
    out = []
    for line in text.splitlines():
        if not FEATURE_RE.match(line.strip()):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 10:
            continue
        found = [s for s in STATUS_CHARS if s in cells[9]]

        def multi(raw):
            return [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]

        out.append({
            "id": cells[0],
            "systems": [x.strip() for x in cells[1].split("&") if x.strip()],
            "title": cells[2],
            "scenes": multi(cells[3]),
            "user_action": cells[4],
            "user_visible": cells[5],
            "eng_cmds": multi(cells[6]),
            "eng_state": multi(cells[7]),
            "eng_selftests": multi(cells[8]),
            "status_char": found[0] if len(found) == 1 else "",
            "status_text": re.sub(r"^[🔴🟡✅🔵⚪]\s*", "", cells[9]).strip(),
        })
    return out


def _load_source():
    """读取构建期固化的机器真源；缺失即抛出，不用旧值掩盖配置缺失。"""
    with open(VERIFY_SOURCE, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_issue_states():
    """问题 ID → 状态，来自 server/data/issues_registry.json。"""
    with open(ISSUES_SOURCE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {r["id"]: r["status"] for r in data["rows"] if r["status"]}


def build_registry():
    """机器真源 → 运行时注册表；内容变化时才重写 registry.json。"""
    src = _load_source()
    reg = {
        "source": src["source"],
        "gates": GATES,
        "evidence": [{"id": k, "label": EVIDENCE_LABELS[k]} for k in EVIDENCE_KINDS],
        "modules": src["modules"],
        "features": src["features"],
        "systems": src["systems"],
    }
    _write_if_changed(REGISTRY_FILE, reg)
    return reg


# ---------------------------------------------------------------- 结果存储
def _ensure_dir(path=None):
    os.makedirs(path or VERIFY_DIR, exist_ok=True)


def _write_if_changed(path, obj):
    _ensure_dir(os.path.dirname(path))
    body = json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    stamp = os.path.join(os.path.dirname(path), ".%s.sha" % os.path.basename(path))
    if os.path.exists(path) and os.path.exists(stamp):
        with open(stamp, "r", encoding="ascii") as f:
            if f.read().strip() == digest:
                return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(body + "\n")
    os.replace(tmp, path)
    with open(stamp, "w", encoding="ascii", newline="\n") as f:
        f.write(digest)
    return True


def _append(path, rec):
    _ensure_dir(os.path.dirname(path))
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")


def _load_jsonl(path, limit=None):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except (ValueError, TypeError):
                continue
    return rows[-limit:] if limit else rows


# ---------------------------------------------------------------- 证据校验
def validate_evidence(evidence, root=None):
    """四证齐全性校验：路径非空 + 文件存在 + 非空。返回结构化判定。"""
    base = root or ROOT
    missing, invalid, resolved = [], [], {}
    for kind in EVIDENCE_KINDS:
        raw = str((evidence or {}).get(kind) or "").strip()
        if not raw:
            missing.append(kind)
            continue
        full = raw if os.path.isabs(raw) else os.path.join(base, raw)
        resolved[kind] = raw
        if not os.path.isfile(full):
            invalid.append({"kind": kind, "path": raw, "reason": "文件不存在"})
        elif os.path.getsize(full) == 0:
            invalid.append({"kind": kind, "path": raw, "reason": "空文件"})
    return {
        "ok": not missing and not invalid,
        "missing": missing,
        "invalid": invalid,
        "evidence": resolved,
    }


def confirm(module_id, gate_id, evidence, note="", operator="local"):
    """人工确认某模块某关。四证不齐直接拒绝；append-only 写确认流水。"""
    reg = build_registry()
    module_ids = {m["id"] for m in reg["modules"]}
    feature_ids = {f["id"] for f in reg["features"]}
    if module_id not in module_ids and module_id not in feature_ids:
        return {"ok": False, "error": "未知验收单元: %s" % module_id}
    if gate_id not in GATE_IDS:
        return {"ok": False, "error": "未知关卡: %s" % gate_id}
    ev = validate_evidence(evidence)
    if not ev["ok"]:
        return {"ok": False, "error": "证据不齐，不能确认 ✅", **ev}
    rec = {
        "ts": time.time(),
        "module": module_id,
        "unit_kind": "feature" if module_id in feature_ids else "module",
        "gate": gate_id,
        "evidence": ev["evidence"],
        "note": str(note or "")[:500],
        "operator": str(operator or "local")[:80],
    }
    _append(CONFIRMS_FILE, rec)
    return {"ok": True, "record": rec}


# ---------------------------------------------------------------- 门禁执行
def _parse_gate_summary(kind, text, rc):
    if kind == "lint":
        m = VIOLATION_RE.search(text)
        n = int(m.group(1)) if m else None
        return {"label": ("%d 处违规" % n) if n is not None else "未解析到违规模板",
                "violations": n}
    last = next((l.strip() for l in reversed(text.splitlines()) if l.strip()), "")
    return {"label": last[:120]}


def _gate_env():
    """强制门禁子进程输出 UTF-8。

    Windows 下父进程（面板/启动脚本）的 stdout 常是 GBK/CP936，子进程 nc.py
    继承后打印中文（如「0 处违规」）就是 GBK 字节；这里按 UTF-8 解码会全变
    替换字符，VIOLATION_RE 匹配不到 → 把通过的 lint 误判成
    「未解析到违规模板」，固化前门禁因此随机失败。统一钉死编码消除环境差异。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _run_one(kind, timeout, python_exe):
    t0 = time.time()
    cmd = [python_exe or sys.executable, os.path.join(ROOT, "nc.py")] + GATE_COMMANDS[kind]
    try:
        proc = subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=NO_WIN, env=_gate_env())
        out, _ = proc.communicate(timeout=timeout)
        text = out.decode("utf-8", "replace")
        rc = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        text = out.decode("utf-8", "replace") + "\n[verify] 执行超时"
        rc, timed_out = 124, True
    except Exception as e:  # 启动失败也要留结构化证据，不静默
        text, rc, timed_out = "[verify] 启动失败: %s" % e, -1, False
    summary = _parse_gate_summary(kind, text, rc)
    return {
        "kind": kind,
        "ok": rc == 0 and not timed_out and summary.get("fail_count", 0) == 0
              and summary.get("violations", 0) == 0,
        "returncode": rc,
        "timeout": timed_out,
        "summary": summary,
        "elapsed": round(time.time() - t0, 1),
        "ts": time.time(),
        "tail": text[-4000:],
    }


def run_gates(kinds=None, timeout=300, python_exe=None):
    """跑门禁并追加确定性流水。绝不写 confirmations —— D1。"""
    kinds = kinds or ["lint", "doctor"]
    if isinstance(kinds, str):
        kinds = [kinds]
    if "all" in kinds:
        kinds = list(GATE_COMMANDS)
    bad = [k for k in kinds if k not in GATE_COMMANDS]
    if bad:
        return {"ok": False, "error": "未知门禁: %s" % ", ".join(bad), "results": []}
    results = [_run_one(k, timeout, python_exe) for k in kinds]
    rec = {"ts": time.time(), "kinds": kinds,
           "ok": all(r["ok"] for r in results), "results": results}
    _append(RUNS_FILE, rec)
    return rec


# ---------------------------------------------------------------- 聚合评估
def evaluate():
    """汇总注册表 + 人工确认 + 门禁流水 → 面板可直接渲染的视图。"""
    reg = build_registry()
    issue_states = parse_issue_states()
    confirms = _load_jsonl(CONFIRMS_FILE)
    runs = _load_jsonl(RUNS_FILE, 20)
    latest_run = runs[-1] if runs else None

    by_key = {}
    for rec in confirms:
        by_key[(rec.get("module"), rec.get("gate"))] = rec

    modules = []
    for m in reg["modules"]:
        gates = {}
        for g in reg["gates"]:
            rec = by_key.get((m["id"], g["id"]))
            ev_ok = bool(rec and validate_evidence(rec.get("evidence"))["ok"])
            gates[g["id"]] = {
                "confirmed": bool(rec),
                "evidence_ok": ev_ok,
                "at": rec.get("ts") if rec else None,
                "note": rec.get("note", "") if rec else "",
                "evidence": (rec or {}).get("evidence") or {},
            }
        issues = [{"id": i, "status": issue_states.get(i, "")}
                  for i in m["issue_ids"]]
        any_red = any(i["status"] == "🔴" for i in issues)
        all_gates = all(v["confirmed"] and v["evidence_ok"] for v in gates.values())
        if m["status_char"] == "⚪":
            display = "⚪"
        elif any_red:
            display = "🔴"
        elif all_gates:
            display = "✅"
        else:
            display = m["status_char"] or "🟡"
        modules.append({
            "id": m["id"], "title": m["title"], "domain": m["domain"],
            "priority": m["priority"], "action": m["action"],
            "expect": m["expect"], "traps": m["traps"],
            "commands": m["commands"], "status_text": m["status_text"],
            "doc_status": m["status_char"], "display": display,
            "confirmed_in_framework": all_gates,
            "issues": issues, "gates": gates,
            "confirmed_count": sum(1 for v in gates.values()
                                   if v["confirmed"] and v["evidence_ok"]),
        })

    # 细粒度功能项：场景/系统是分组标签，G1~G6 直接挂在功能项上。
    features = []
    for ft in reg["features"]:
        gates = {}
        for g in reg["gates"]:
            rec = by_key.get((ft["id"], g["id"]))
            ev_ok = bool(rec and validate_evidence(rec.get("evidence"))["ok"])
            gates[g["id"]] = {
                "confirmed": bool(rec),
                "evidence_ok": ev_ok,
                "at": rec.get("ts") if rec else None,
                "note": rec.get("note", "") if rec else "",
                "evidence": (rec or {}).get("evidence") or {},
            }
        all_gates = all(v["confirmed"] and v["evidence_ok"] for v in gates.values())
        if ft["status_char"] == "⚪":
            display = "⚪"
        elif all_gates:
            display = "✅"
        else:
            display = ft["status_char"] or "🟡"
        features.append({
            "id": ft["id"], "title": ft["title"],
            "systems": ft["systems"], "scenes": ft["scenes"],
            "user_action": ft["user_action"], "user_visible": ft["user_visible"],
            "eng_cmds": ft["eng_cmds"], "eng_state": ft["eng_state"],
            "eng_selftests": ft["eng_selftests"],
            "doc_status": ft["status_char"], "status_text": ft["status_text"],
            "display": display, "confirmed_in_framework": all_gates,
            "gates": gates,
            "confirmed_count": sum(1 for v in gates.values()
                                   if v["confirmed"] and v["evidence_ok"]),
        })

    counts = {s: sum(1 for m in modules if m["display"] == s)
              for s in STATUS_CHARS}
    gate_coverage = {
        g["id"]: sum(1 for m in modules
                     if m["gates"][g["id"]]["confirmed"]
                     and m["gates"][g["id"]]["evidence_ok"])
        for g in reg["gates"]
    }
    feature_counts = {s: sum(1 for f in features if f["display"] == s)
                      for s in STATUS_CHARS}
    return {
        "generated_at": time.time(),
        "source": reg["source"],
        "summary": {
            "modules": len(modules),
            "status_counts": counts,
            "gate_coverage": gate_coverage,
            "confirmed_total": sum(m["confirmed_count"] for m in modules),
            "gate_total": len(modules) * len(reg["gates"]),
            "feature_count": len(features),
            "feature_status_counts": feature_counts,
            "feature_confirmed_total": sum(f["confirmed_count"] for f in features),
            "feature_gate_total": len(features) * len(reg["gates"]),
            "gate_ok": latest_run["ok"] if latest_run else None,
            "gate_at": latest_run["ts"] if latest_run else None,
        },
        "gates": reg["gates"],
        "evidence": reg["evidence"],
        "modules": modules,
        "features": features,
        "systems": reg["systems"],
        "latest_run": latest_run,
        "runs": [{"ts": r["ts"], "ok": r["ok"], "kinds": r["kinds"],
                  "results": [{"kind": x["kind"], "ok": x["ok"],
                               "summary": x["summary"]} for x in r["results"]]}
                 for r in reversed(runs)],
        "confirmations": len(confirms),
    }


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="云图计划统一验收框架")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("show", help="打印聚合视图摘要")
    pr = sub.add_parser("run", help="跑离线门禁")
    pr.add_argument("kinds", nargs="?", default="all",
                    help="all / lint / doctor（可逗号分隔）")
    pr.add_argument("--timeout", type=int, default=300)
    pc = sub.add_parser("confirm", help="人工确认一关（四证齐全）")
    pc.add_argument("module")
    pc.add_argument("gate")
    pc.add_argument("--shot", required=True)
    pc.add_argument("--logcat", required=True)
    pc.add_argument("--traffic", required=True)
    pc.add_argument("--ledger", required=True)
    pc.add_argument("--note", default="")
    pc.add_argument("--operator", default="local")
    args = ap.parse_args(argv)

    if args.cmd == "run":
        kinds = [x.strip() for x in args.kinds.split(",") if x.strip()]
        rec = run_gates(kinds, timeout=args.timeout)
        print(json.dumps({k: v for k, v in rec.items() if k != "results"},
                         ensure_ascii=False, indent=1))
        for r in rec.get("results", []):
            print("  [%s] %s :: %s" % ("OK" if r["ok"] else "FAIL",
                                       r["kind"], r["summary"].get("label")))
        return 0 if rec.get("ok") else 1

    if args.cmd == "confirm":
        r = confirm(args.module, args.gate, {
            "screenshot": args.shot, "logcat": args.logcat,
            "traffic": args.traffic, "ledger": args.ledger,
        }, note=args.note, operator=args.operator)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r["ok"] else 1

    view = evaluate()
    s = view["summary"]
    print("=== 统一验收视图 ===")
    print("模块 %d · 状态 %s" % (s["modules"], s["status_counts"]))
    print("6 关覆盖 %s（%d/%d）" % (s["gate_coverage"], s["confirmed_total"],
                                   s["gate_total"]))
    print("最近门禁: %s" % (s["gate_ok"] if s["gate_ok"] is not None else "未跑"))
    for m in view["modules"]:
        print("  %s %-3s %-5s %s" % (m["display"], m["priority"] or "—",
                                     m["id"], m["title"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
