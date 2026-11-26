#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号状态快照 / 回滚（P3 收尾：定时快照的落地命令）。

为什么要有：
  ``ledger.begin_scope`` 解决的是「**单个请求异常**时磁盘/内存/账本一起还原」，
  但拦不住「一连串请求都成功、结果却错了」或「误删/误改某个 write/*.json」。
  快照提供的是**时间维度**的兜底：按时间点把账号下所有 ``write/*.json``
  收成一份，随时能整体倒回去。

设计取舍：
  - 纯 stdlib、只读源文件、原子写目标，不 import 业务运行时（CLI 独立进程）；
  - 快照放在 ``<write>/snapshots/`` 子目录，不干扰 ``state coverage`` 的
    ``<write>/*.json`` 域扫描；
  - ``ledger.jsonl`` 是 append-only 历史，**不回滚**（只记录当时的行数），
    恢复动作本身追加一条 ``snapshot_restore`` 账本记录，符合「永不改写历史」；
  - 恢复前自动先存一份 ``pre_restore_*`` 安全网，恢复错了还能再倒回来；
  - 定时不做常驻线程（三服托管纪律：常驻进程只能由稳定宿主启动），
    由外部调度器调用 ``python nc.py state snapshot``，见 docs/RUNBOOK.md。

用法::

    python nc.py state snapshot  [--dir DIR] [--keep N] [--label X] [--json]
    python nc.py state snapshots [--dir DIR] [--json]
    python nc.py state restore <name> [--dir DIR] [--json]
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import json
import os
import sys

HERE = nc_bootstrap.SERVER
DEFAULT_WRITE = os.path.join(HERE, "state", "saves", "default", "write")
SNAPSHOT_PREFIX = "snap_"
PRE_RESTORE_PREFIX = "pre_restore_"
MAX_FILE_BYTES = 8 * 1024 * 1024


def snap_dir(base):
    return os.path.join(os.path.abspath(base), "snapshots")


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _state_files(base):
    """账号状态文件：只收 write/*.json，排除快照目录与锁文件。"""
    if not os.path.isdir(base):
        return []
    out = []
    for name in sorted(os.listdir(base)):
        if not name.endswith(".json"):
            continue
        p = os.path.join(base, name)
        if not os.path.isfile(p) or os.path.getsize(p) > MAX_FILE_BYTES:
            continue
        out.append((name, p))
    return out


def _ledger_stats(base):
    p = os.path.join(base, "ledger.jsonl")
    if not os.path.isfile(p):
        return {"exists": False, "lines": 0}
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            n = sum(1 for _ in f)
        return {"exists": True, "lines": n}
    except OSError:
        return {"exists": True, "lines": -1}


def _name(ts, label=""):
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_"
                   for ch in (label or ""))[:24]
    return SNAPSHOT_PREFIX + ts + ("_" + safe if safe else "") + ".json"


def _now_tag():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def make_snapshot(base, keep=20, label="", prefix=SNAPSHOT_PREFIX):
    """收一份账号状态快照，返回 (路径, 快照 dict)。"""
    files = {}
    for name, p in _state_files(base):
        try:
            with open(p, "r", encoding="utf-8") as f:
                files[name] = json.load(f)
        except (OSError, ValueError) as e:
            print("[!] 快照跳过不可解析文件 %s: %s" % (name, e))
    snap = {
        "schema": 1,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "write_dir": os.path.abspath(base),
        "files": files,
        "ledger": _ledger_stats(base),
    }
    d = snap_dir(base)
    os.makedirs(d, exist_ok=True)
    tag = _now_tag()
    fname = (prefix + tag + ".json") if prefix != SNAPSHOT_PREFIX else _name(tag, label)
    path = os.path.join(d, fname)
    _atomic_write(path, json.dumps(snap, ensure_ascii=False, indent=1))
    _prune(d, keep)
    return path, snap


def _prune(d, keep):
    if keep <= 0:
        return []
    names = sorted(n for n in os.listdir(d)
                   if n.endswith(".json")
                   and (n.startswith(SNAPSHOT_PREFIX) or n.startswith(PRE_RESTORE_PREFIX)))
    out = []
    for n in names[:-keep]:
        try:
            os.remove(os.path.join(d, n))
            out.append(n)
        except OSError as e:
            print("[!] 清理旧快照失败 %s: %s" % (n, e))
    return out


def list_snapshots(base):
    d = snap_dir(base)
    if not os.path.isdir(d):
        return []
    out = []
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json"):
            continue
        if not (n.startswith(SNAPSHOT_PREFIX) or n.startswith(PRE_RESTORE_PREFIX)):
            continue
        p = os.path.join(d, n)
        try:
            with open(p, "r", encoding="utf-8") as f:
                s = json.load(f)
            out.append({"name": n, "path": p, "created_at": s.get("created_at"),
                        "files": len(s.get("files") or {}),
                        "size": os.path.getsize(p)})
        except (OSError, ValueError):
            out.append({"name": n, "path": p, "created_at": None,
                        "files": -1, "size": os.path.getsize(p)})
    return out


def _resolve(base, name):
    d = snap_dir(base)
    p = os.path.join(d, name)
    if not os.path.isfile(p) and not name.endswith(".json"):
        p = os.path.join(d, name + ".json")
    if not os.path.isfile(p):
        # 允许传时间戳前缀，取最新匹配
        hits = sorted(n for n in os.listdir(d) if n.startswith(name)
                      and n.endswith(".json")) if os.path.isdir(d) else []
        if not hits:
            raise FileNotFoundError("快照不存在: %s" % name)
        p = os.path.join(d, hits[-1])
    return p


def restore(base, name, keep=20):
    """整体回滚到某快照；先自动留 pre_restore 安全网。返回统计 dict。"""
    p = _resolve(base, name)
    with open(p, "r", encoding="utf-8") as f:
        snap = json.load(f)
    if snap.get("schema") != 1 or not isinstance(snap.get("files"), dict):
        raise ValueError("快照格式不认识（schema 需为 1）")
    safety, _ = make_snapshot(base, keep=keep, prefix=PRE_RESTORE_PREFIX)
    written = 0
    for fname, content in snap["files"].items():
        if not isinstance(fname, str) or "/" in fname or "\\" in fname:
            continue
        _atomic_write(os.path.join(base, fname),
                      json.dumps(content, ensure_ascii=False, indent=1))
        written += 1
    # 账本历史不回滚，只留一条恢复记录（append-only 契约）。
    # ⚠️ 账本路径必须锚定 --dir 本身：不能用 ledger_path_for() 推断账号根，
    #    否则对临时目录跑自检会把记录写进真实 default 账号的账本。
    try:
        sys.path.insert(0, HERE)
        import ledger
        lp = os.path.join(base, "ledger.jsonl")
        ledger.write(lp, "snapshot_restore", snapshot=os.path.basename(p),
                     files=written, safety=os.path.basename(safety))
    except Exception as e:
        print("[!] 恢复动作记账失败（不影响恢复结果）: %s" % e)
    return {"snapshot": os.path.basename(p), "files": written,
            "safety": os.path.basename(safety),
            "ledger_not_rolled_back": True}


def main(argv=None):
    ap = argparse.ArgumentParser(description="账号状态快照 / 回滚")
    ap.add_argument("action", choices=("snapshot", "list", "restore"))
    ap.add_argument("name", nargs="?")
    ap.add_argument("--dir", default=DEFAULT_WRITE)
    ap.add_argument("--keep", type=int, default=20)
    ap.add_argument("--label", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    base = os.path.abspath(a.dir)
    if a.action == "snapshot":
        path, snap = make_snapshot(base, keep=a.keep, label=a.label)
        out = {"path": path, "files": len(snap["files"]),
               "ledger": snap["ledger"], "created_at": snap["created_at"]}
    elif a.action == "list":
        out = {"snapshots": list_snapshots(base)}
    else:
        if not a.name:
            ap.error("restore 需要快照名（可从 snapshots 查）")
        out = restore(base, a.name, keep=a.keep)
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
