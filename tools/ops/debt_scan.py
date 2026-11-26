#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技术债度量（可复现，替代原先 `_diag/` 里的一次性脚本）。

为什么要转正：
  2026-11-13 那份 `QUALITY_DEBT.md` 的每个数字都来自 `_diag/debt_scan.py` 与
  `_diag/dupe_scan.py` —— 而 `_diag/` 是 gitignore 的临时目录。结论进了仓库、
  度量手段没进，下次想复核只能靠记忆，于是"债还了多少"变成不可验证的说法。
  本脚本是这两个脚本的合并版，参数化 + 可 JSON 输出，纳入统一入口：

    python nc.py debt scan                  # 全部维度
    python nc.py debt scan --section dup    # 只看重复
    python nc.py debt scan --json _diag/debt.json

维度（2026-11-13 补后 6 个，因为前 5 个只看"文件内部"，答不了"改一处会波及谁"）：
  1 size 文件规模   2 funcs 函数规模   3 swallow 吞异常   4 hardcode 硬编码
  5 dup 重复        6 couple 耦合(扇入/扇出/环)          7 complex 圈复杂度
  8 test 测试触达   9 mutable 模块级可变全局             10 doc 文档断链
  11 todo 临时标记

只读、纯 stdlib、不 import 业务模块。**不是闸门**：退出码恒 0，
判定靠人看数字 + `docs/QUALITY_DEBT.md` 的条目。

⚠️ 重复扫描的已知误报源（2026-11-13 修）：早期用 `ast.walk` 收函数，
  把 `_make_fill()` 和它内部返回的闭包 `fill()` 配成 0.99 的"重复对"。
  闭包与外层本就是同一段代码，现在只收「模块级函数 + 类方法」。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import ast
import io
import json
import os
import re
import sys
from difflib import SequenceMatcher

ROOT = nc_bootstrap.ROOT
# 跳过：版本库/归档/缓存/游戏原始资源/反编译产物/构建快照（它们不是"我们的代码"）
SKIP_DIRS = {".git", "_archive", "_diag", "__pycache__", "node_modules",
             "captures", "state", "data", "bundles", "analysis",
             "decompiled", "extracted", "luascripts", "luascripts_dec"}

BIG_FUNC = 120          # 超过这个行数算"该拆"
BIG_FILE = 600          # 超过这个有效行数算"该分层"


def _walk_py():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in sorted(files):
            if fn.endswith(".py"):
                yield os.path.join(base, fn)


def _rel(p):
    return os.path.relpath(p, ROOT).replace("\\", "/")


def _parse(path):
    try:
        src = io.open(path, encoding="utf-8", errors="replace").read()
        return src, ast.parse(src)
    except (OSError, SyntaxError):
        return None, None


def _sizes(src):
    """(总行, 有效行=非空非纯注释)"""
    total = valid = 0
    for line in src.splitlines():
        total += 1
        s = line.strip()
        if s and not s.startswith("#"):
            valid += 1
    return total, valid


def _iter_top_funcs(tree):
    """模块级函数 + 类方法；**跳过嵌套函数**（闭包与外层同源，比较只会误报）。"""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield sub


def _funcs(tree):
    """[(name, lineno, size)]"""
    out = []
    for node in _iter_top_funcs(tree):
        end = getattr(node, "end_lineno", None)
        if end:
            out.append((node.name, node.lineno, end - node.lineno + 1))
    return out


def _swallow(tree):
    """吞异常：except 体只有一条 pass/continue。[(lineno, kind, exc_type)]"""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            body = node.body
            if len(body) == 1 and isinstance(body[0], (ast.Pass, ast.Continue)):
                kind = "pass" if isinstance(body[0], ast.Pass) else "continue"
                out.append((node.lineno, kind,
                            ast.unparse(node.type) if node.type else "bare"))
    return out


HARD = [
    (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "IP"),
    (re.compile(r"[\"'](/data/|/sdcard/|[A-Z]:\\\\)"), "绝对路径"),
    (re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b"), "日期常量"),
]


def _key_of(node):
    """归一化签名：抹掉名字与常量，只留控制流/调用形状。"""
    parts = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            parts.append("call:" + (f.attr if isinstance(f, ast.Attribute)
                                    else getattr(f, "id", "?")))
        elif isinstance(n, ast.Attribute):
            parts.append("attr:" + n.attr)
        elif isinstance(n, ast.If):
            parts.append("if")
        elif isinstance(n, (ast.For, ast.While)):
            parts.append("loop")
        elif isinstance(n, ast.Return):
            parts.append("ret")
        elif isinstance(n, ast.Try):
            parts.append("try")
        elif isinstance(n, ast.Subscript):
            parts.append("sub")
    return parts


def scan(min_lines=14, thresh=0.86):
    files = []
    for p in _walk_py():
        src, tree = _parse(p)
        if tree is None:
            continue
        total, valid = _sizes(src)
        files.append({"path": _rel(p), "lines": total, "valid": valid,
                      "funcs": _funcs(tree), "swallow": _swallow(tree),
                      "tree": tree})
    files.sort(key=lambda x: -x["valid"])

    big_funcs = sorted(((f["path"], n, ln, sz) for f in files for (n, ln, sz) in f["funcs"]),
                       key=lambda x: -x[3])
    swallow = [(f["path"], ln, k, t) for f in files for (ln, k, t) in f["swallow"]]

    # 重复函数对：只比 >=min_lines 的顶层函数
    cand = []
    for f in files:
        for node in _iter_top_funcs(f["tree"]):
            end = getattr(node, "end_lineno", None)
            if not end or end - node.lineno + 1 < min_lines:
                continue
            k = _key_of(node)
            if len(k) >= 12:
                cand.append({"file": f["path"], "name": node.name,
                             "line": node.lineno, "size": end - node.lineno + 1,
                             "key": k})
    pairs = []
    for i in range(len(cand)):
        a = cand[i]
        for j in range(i + 1, len(cand)):
            b = cand[j]
            la, lb = len(a["key"]), len(b["key"])
            if abs(la - lb) > min(la, lb) * 0.35:      # 长度差太多直接跳过
                continue
            r = SequenceMatcher(None, a["key"], b["key"]).ratio()
            if r >= thresh:
                pairs.append({"ratio": round(r, 3),
                              "a": {k: v for k, v in a.items() if k != "key"},
                              "b": {k: v for k, v in b.items() if k != "key"}})
    pairs.sort(key=lambda x: -x["ratio"])

    # 可疑硬编码（跳过自检与本脚本：那里 IP/日期是测试数据，报了也是噪音）
    hard = []
    for p in _walk_py():
        rel = _rel(p)
        if rel.startswith("tools/selftest/") or rel.endswith("debt_scan.py"):
            continue
        try:
            src = io.open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for i, line in enumerate(src.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            for rx, label in HARD:
                if rx.search(s):
                    hard.append({"file": rel, "line": i, "kind": label, "text": s[:110]})
                    break

    for f in files:
        f.pop("tree", None)
    return {
        "generated_by": "tools/ops/debt_scan.py",
        "summary": {
            "py_files": len(files),
            "py_lines": sum(f["lines"] for f in files),
            "files_over_%d" % BIG_FILE: len([f for f in files if f["valid"] > BIG_FILE]),
            "funcs_over_%d" % BIG_FUNC: len([x for x in big_funcs if x[3] > BIG_FUNC]),
            "funcs_over_200": len([x for x in big_funcs if x[3] > 200]),
            "swallow": len(swallow),
            "swallow_bare": len([x for x in swallow if x[3] == "bare"]),
            "dup_pairs": len(pairs),
        },
        "files": [{k: v for k, v in f.items() if k != "funcs"} for f in files],
        "big_funcs": [{"file": p, "name": n, "line": ln, "size": sz}
                      for p, n, ln, sz in big_funcs],
        "swallow": [{"file": p, "line": ln, "kind": k, "exc": t} for p, ln, k, t in swallow],
        "hardcode": hard,
        "dup_pairs": pairs,
    }


def _p_size(r, top=20):
    print("=== 1. 文件规模 Top %d（有效行）===" % top)
    for f in r["files"][:top]:
        flag = "  <= 建议分层" if f["valid"] > BIG_FILE else ""
        print("%6d  %s%s" % (f["valid"], f["path"], flag))
    s = r["summary"]
    print("\n合计 py 文件 %d 个，总行 %d；>%d 有效行 %d 个"
          % (s["py_files"], s["py_lines"], BIG_FILE,
             s["files_over_%d" % BIG_FILE]))


def _p_funcs(r, top=20):
    print("\n=== 2. 函数规模 Top %d（>%d 行建议拆）===" % (top, BIG_FUNC))
    for x in r["big_funcs"][:top]:
        print("%5d 行  %s:%d  %s()" % (x["size"], x["file"], x["line"], x["name"]))
    s = r["summary"]
    print(">%d 行函数 %d 个；>200 行 %d 个"
          % (BIG_FUNC, s["funcs_over_%d" % BIG_FUNC], s["funcs_over_200"]))


def _p_swallow(r):
    print("\n=== 3. 吞异常（except 体只有 pass/continue）===")
    by = {}
    for x in r["swallow"]:
        by.setdefault(x["file"], []).append(x)
    for path, items in sorted(by.items(), key=lambda kv: -len(kv[1]))[:15]:
        print("%4d 处  %s" % (len(items), path))
    s = r["summary"]
    print("总计 %d 处；bare except %d 处" % (s["swallow"], s["swallow_bare"]))
    for x in [y for y in r["swallow"] if y["exc"] == "bare"][:10]:
        print("    %s:%d %s" % (x["file"], x["line"], x["kind"]))


def _p_hard(r):
    print("\n=== 4. 可疑硬编码（IP / 绝对路径 / 日期）===")
    by = {}
    for x in r["hardcode"]:
        by.setdefault(x["kind"], []).append(x)
    for kind, items in by.items():
        print("-- %s：%d 处" % (kind, len(items)))
        for x in items[:8]:
            print("   %s:%d  %s" % (x["file"], x["line"], x["text"]))


def _p_dup(r, top=25):
    print("\n=== 5. 结构相似函数对（仅顶层函数，闭包不计）===")
    for p in r["dup_pairs"][:top]:
        a, b = p["a"], p["b"]
        print("%.2f  %s:%d %s() [%d行]  <->  %s:%d %s() [%d行]"
              % (p["ratio"], a["file"], a["line"], a["name"], a["size"],
                 b["file"], b["line"], b["name"], b["size"]))
    print("共 %d 对" % r["summary"]["dup_pairs"])


# ======================================================== 6. 耦合（import 图）
# 为什么单独量：单文件行数只说明"文件大"，说明不了"改一处会不会波及一片"。
# 真正决定维护成本的是扇入（谁依赖我）与环（我只能靠延迟 import 保命）。
def _module_index():
    """stem -> [相对路径]。项目里 import 用的是裸模块名（server/ 在 sys.path 上），
    所以只能按 basename 反查回文件。同名 stem 全部算边（保守，宁可多连）。"""
    idx = {}
    for p in _walk_py():
        rel = _rel(p)
        idx.setdefault(os.path.splitext(os.path.basename(rel))[0], []).append(rel)
    return idx


def _imports(tree):
    """[(name, lineno, in_func)]，只取首段/末段名，交给 _module_index 判定内外。"""
    out = []

    def walk(n, depth):
        for ch in ast.iter_child_nodes(n):
            if isinstance(ch, ast.Import):
                for al in ch.names:
                    out.append((al.name.split(".")[0], ch.lineno, depth > 0))
            elif isinstance(ch, ast.ImportFrom):
                base = (ch.module or "").split(".")[-1]
                if base:
                    out.append((base, ch.lineno, depth > 0))
                for al in ch.names:
                    out.append((al.name, ch.lineno, depth > 0))
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Lambda)):
                walk(ch, depth + 1)          # 进一层：用于识别"函数内 import"
            else:
                walk(ch, depth)
    walk(tree, 0)
    return out


def _couple():
    idx = _module_index()
    edges = {}          # rel -> {dep_rel}
    deferred = {}       # rel -> 函数内 import 次数
    where = {}          # (rel, dep) -> 首次行号
    for p in _walk_py():
        rel = _rel(p)
        src, tree = _parse(p)
        if tree is None:
            continue
        edges.setdefault(rel, set())
        for name, ln, in_func in _imports(tree):
            for dep in idx.get(name, ()):
                if dep == rel:
                    continue
                if in_func:
                    deferred[rel] = deferred.get(rel, 0) + 1
                    continue
                edges[rel].add(dep)
                where.setdefault((rel, dep), ln)
    fan_in = {}
    for rel, deps in edges.items():
        for d in deps:
            fan_in[d] = fan_in.get(d, 0) + 1

    # 环：只报强连通分量 size>1（比枚举简单环有用，且不会因路径多而爆炸）
    graph = {k: sorted(v) for k, v in edges.items()}
    index, low, on, stack, sccs = {}, {}, set(), [], []
    counter = [0]

    def strong(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in graph.get(v, ()):
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    sys.setrecursionlimit(10000)  # 依赖链深，默认 1000 可能在 SCC 递归时爆栈
    for v in graph:
        if v not in index:
            strong(v)
    sccs.sort(key=lambda c: -len(c))
    return {"edges": {k: sorted(v) for k, v in edges.items()},
            "fan_in": fan_in, "where": {"%s->%s" % k: v for k, v in where.items()},
            "deferred": deferred, "cycles": sccs,
            "files": len(edges),
            "edge_total": sum(len(v) for v in edges.values())}


def _p_couple(c, top=14):
    print("\n=== 6. 耦合（顶层 import 图；函数内 import 单独计）===")
    print("-- 扇入最高（改它波及面最大）--")
    for rel, n in sorted(c["fan_in"].items(), key=lambda kv: -kv[1])[:top]:
        print("%4d 个模块依赖  %s" % (n, rel))
    print("-- 扇出最高（自身越难独立测）--")
    fan_out = sorted(((k, len(v)) for k, v in c["edges"].items()), key=lambda kv: -kv[1])[:top]
    for rel, n in fan_out:
        print("%4d 个内部依赖  %s" % (n, rel))
    print("-- 循环依赖（强连通分量，只能靠函数内 import 保命）--")
    if not c["cycles"]:
        print("无")
    for comp in c["cycles"][:6]:
        print("  %d 个成环：%s" % (len(comp), " <-> ".join(comp[:5])))
    print("文件 %d 个、顶层边 %d 条、函数内 import %d 处（%d 个文件）、环 %d 组"
          % (c["files"], c["edge_total"], sum(c["deferred"].values()),
             len(c["deferred"]), len(c["cycles"])))


# ======================================================== 7. 圈复杂度
def _cyclo(node):
    """1 + 判定点数。**不进嵌套函数**：否则外层被内层污染，
    正是 2026-11-13 闭包被算成"重复"的同一类错误。"""
    c = 1

    def walk(n):
        nonlocal c
        for ch in ast.iter_child_nodes(n):
            if isinstance(ch, (ast.If, ast.For, ast.AsyncFor, ast.While,
                               ast.ExceptHandler, ast.IfExp)):
                c += 1
            elif isinstance(ch, ast.BoolOp):
                c += len(ch.values) - 1
            elif isinstance(ch, ast.comprehension):
                c += 1 + len(ch.ifs)
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Lambda)):
                continue
            walk(ch)
    walk(node)
    return c


def _complex():
    rows = []
    for p in _walk_py():
        src, tree = _parse(p)
        if tree is None:
            continue
        rel = _rel(p)
        for node in _iter_top_funcs(tree):
            end = getattr(node, "end_lineno", None)
            if not end:
                continue
            size = end - node.lineno + 1
            if size < 8:
                continue
            rows.append({"file": rel, "name": node.name, "line": node.lineno,
                         "size": size, "cc": _cyclo(node)})
    rows.sort(key=lambda r: -r["cc"])
    return rows


def _p_complex(rows, top=16):
    # 自检脚本的 main() 天然是一长串 case，CC 高但不代表维护风险（改错了立刻 FAIL）。
    # 混在一起排会掩盖真正的雷，所以分开。
    prod = [r for r in rows if not r["file"].startswith("tools/selftest/")]
    test = [r for r in rows if r["file"].startswith("tools/selftest/")]
    print("\n=== 7. 圈复杂度（>=15 难以单测，>=25 一次性难读懂）===")
    print("-- 生产代码 Top %d --" % top)
    for r in prod[:top]:
        flag = "  <= 极高" if r["cc"] >= 40 else ("  <= 高" if r["cc"] >= 25 else "")
        print("%4d  %5d 行  %s:%d  %s()%s"
              % (r["cc"], r["size"], r["file"], r["line"], r["name"], flag))
    print("-- 自检脚本 Top 5（仅参考，不算风险）--")
    for r in test[:5]:
        print("%4d  %5d 行  %s:%d  %s()"
              % (r["cc"], r["size"], r["file"], r["line"], r["name"]))

    def _stat(rs, label):
        if not rs:
            return
        avg = sum(r["cc"] for r in rs) / len(rs)
        print("%s：函数 %d 个，平均 CC %.1f，>=25 共 %d 个，15~24 共 %d 个"
              % (label, len(rs), avg, len([r for r in rs if r["cc"] >= 25]),
                 len([r for r in rs if 15 <= r["cc"] < 25])))
    _stat(prod, "生产")
    _stat(test, "自检")


# ======================================================== 8. 测试触达
def _testreach():
    sel = []
    d = os.path.join(ROOT, "tools", "selftest")
    for fn in sorted(os.listdir(d)):
        if fn.endswith(".py"):
            try:
                sel.append((fn, io.open(os.path.join(d, fn), encoding="utf-8",
                                        errors="replace").read()))
            except OSError:
                pass
    sel_text = "\n".join(s for _, s in sel)
    rows = []
    for p in _walk_py():
        rel = _rel(p)
        if not (rel.startswith("server/") or rel.startswith("gateway/")):
            continue
        if os.path.basename(rel) == "__init__.py":
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        hit = [fn for fn, src in sel if re.search(r"\b%s\b" % re.escape(stem), src)]
        # 名字没被提到 ≠ 没测：自检多数直接发命令号。所以再查一层——
        # 该模块用 Feature(..., [cmd], ...) 声明的命令，有没有任何自检发过。
        _, tree = _parse(p)
        cmds = _cmds_of(tree) if tree is not None else set()
        cmd_hit = {c for c in cmds if re.search(r"\b%d\b" % c, sel_text)}
        rows.append({"file": rel, "hits": hit, "cmds": sorted(cmds),
                     "cmd_hit": sorted(cmd_hit)})
    rows.sort(key=lambda r: (len(r["cmd_hit"]), len(r["hits"])))
    return rows


def _cmds_of(tree):
    """静态取 Feature(name, [cmd...], ...) 里的命令号。
    只认注册调用：模块里别处的数字（奖励量、等级上限）不是"我负责的命令"。"""
    out = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        fname = getattr(n.func, "id", None) or getattr(n.func, "attr", None)
        if fname != "Feature":
            continue
        for a in n.args:
            items = a.elts if isinstance(a, (ast.List, ast.Tuple)) else [a]
            for e in items:
                if isinstance(e, ast.Constant) and isinstance(e.value, int) \
                        and 20000 <= e.value <= 39999:
                    out.add(e.value)
    return out


def _p_test(rows, top=24):
    print("\n=== 8. 测试触达（两层判据：模块名被提及 / 声明命令号被自检发出）===")
    dead = [r for r in rows if r["cmds"] and not r["cmd_hit"]]
    print("-- 硬证据：声明了命令，但没有任何自检发过（%d 个）--" % len(dead))
    for r in dead[:top]:
        print("  %-42s 命令 %d 个，命中 0：%s"
              % (r["file"], len(r["cmds"]), ",".join(str(c) for c in r["cmds"][:6])))
    named = [r for r in rows if not r["hits"]]
    print("-- 模块名从未出现在自检里（%d/%d；不含上面的）--" % (len(named), len(rows)))
    for r in [x for x in named if not (x["cmds"] and not x["cmd_hit"])][:top]:
        print("  %s" % r["file"])
    weak = [r for r in rows if len(r["hits"]) == 1]
    print("-- 仅 1 个自检提及（%d 个）--" % len(weak))
    for r in weak[:8]:
        print("  %-42s %s" % (r["file"], r["hits"][0]))


# ======================================================== 9. 模块级可变全局
def _mutable_value(v):
    if isinstance(v, (ast.Dict, ast.List, ast.Set,
                      ast.DictComp, ast.ListComp, ast.SetComp)):
        return True
    if isinstance(v, ast.Call) and isinstance(v.func, ast.Name):
        return v.func.id in ("dict", "list", "set", "defaultdict", "OrderedDict", "Counter")
    return False


def _mutable():
    rows = []
    for p in _walk_py():
        src, tree = _parse(p)
        if tree is None:
            continue
        rel = _rel(p)
        for node in tree.body:                     # 只看模块级
            targets = []
            if isinstance(node, ast.Assign):
                targets = [t for t in node.targets if isinstance(t, ast.Name)]
                val = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                targets = [node.target]
                val = node.value
            else:
                continue
            if val is None or not _mutable_value(val):
                continue
            for t in targets:
                rows.append({"file": rel, "line": node.lineno, "name": t.id})
    return rows


def _p_mutable(rows, top=18):
    print("\n=== 9. 模块级可变全局（dict/list/set 字面量或构造）===")
    by = {}
    for r in rows:
        by.setdefault(r["file"], []).append(r)
    print("共 %d 个；按文件 Top %d：" % (len(rows), top))
    for rel, items in sorted(by.items(), key=lambda kv: -len(kv[1]))[:top]:
        names = ", ".join(x["name"] for x in items[:6])
        print("%3d  %-40s %s" % (len(items), rel, names))


# ======================================================== 10. 文档断链
_RETIRED = re.compile(r"已归档|已移除|已删除|已失效|已废弃|不再存在|~~")
_DOCPATH = re.compile(r"`([A-Za-z0-9_./\-\u4e00-\u9fff]+\.(?:py|json|md|bat|sh|html|lua|gz))`")
# 这些是运行时落在 state/ 下的文件（write/xxx.json 之类），仓库里本来就不该有
_RUNTIME_PREFIX = ("write/", "save/", "state/", "saves/", "captures/", "bundles/")

# 裸文件名形式的运行时状态/配置（服务端运行期在 write/ 下读写，仓库里本就不该有）。
# 设计文档里出现它们是**描述**，不是"请打开这个仓库文件"的链接，不能算断链。
_RUNTIME_NAMES = {
    ".base.json", "exploration_templates.json", "manifest.json",
    "mail_claimed.json", "ach_claimed.json", "pending.json",
}

# 历史流水账：按项目纪律为追加式日志（见工作记忆"每日日志 append-only"），
# 其中出现的文件名是当时的事实记录，事后改名/删除不重写、不算债。
_JOURNAL = {"STATE.md", "PITFALLS.md", "FEATURE_GAPS.md", "REVIVAL_PLAN.md",
            "资产文档.md", "UPSTREAM_DICT.md"}


def _all_names():
    """文件名集合（本仓库 + 项目根下的同级目录）。

    文档常写裸文件名（`nc_server.py`、`pay_bypass.lua`）：前者在 server/ 下，
    后者在项目根的 ncoffline/scripts/ 下 —— 只索引本仓库会把它们全判成断链
    （上一版 954 处错报就是这么来的）。历史快照 master_ref/_archive 不算，
    那里存在只能说明"曾经有过"，文档指过去照样该改。
    """
    out = set()
    skip = {".git", "__pycache__", "node_modules", "bundles", "extracted",
            "decompiled", "master_ref", "_archive", "_diag"}
    for base, dirs, fs in os.walk(os.path.join(ROOT, "..")):
        dirs[:] = [x for x in dirs if x not in skip]
        out.update(fs)
    return out


def _doclinks():
    rows = []
    names = _all_names()
    d = os.path.join(ROOT, "docs")
    files = []
    for base, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in ("_evidence", "node_modules")]
        for fn in fs:
            if fn.endswith(".md"):
                files.append(os.path.join(base, fn))
    for p in files:
        rel = _rel(p)
        is_journal = rel.split("/")[-1] in _JOURNAL
        try:
            src = io.open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        sec_retired = False
        for i, line in enumerate(src.splitlines(), 1):
            # 第三类假阳性（2026-11-13 补）：文档**主动标注**「已归档/已移除/已失效」
            # 或打删除线时，正是在告诉读者"这个别用"。把它算成断链，等于惩罚
            # 正确的写法，数字永远清不到 0。只有不带标注、读者会照做的才是债。
            if line.lstrip().startswith("#"):
                # 章节级：标题写着「已废弃/已归档/历史」，整节都不该算债
                sec_retired = bool(_RETIRED.search(line))
                continue
            if sec_retired or _RETIRED.search(line):
                continue
            for m in _DOCPATH.finditer(line):
                ref = m.group(1)
                if ref.startswith(("http", "//")):
                    continue
                if ref.startswith(_RUNTIME_PREFIX):
                    continue
                if ref in _RUNTIME_NAMES:      # 运行时状态文件：描述非链接
                    continue
                cand = [os.path.join(ROOT, ref),
                        os.path.join(ROOT, "docs", ref),
                        os.path.join(os.path.dirname(p), ref),
                        # 文档里的 `ncoffline/scripts/xx.lua` 指项目根，不在本仓库内
                        os.path.join(ROOT, "..", ref)]
                if any(os.path.exists(c) for c in cand):
                    continue
                if os.path.basename(ref) in names:      # 裸文件名：仓库里存在即算活链
                    continue
                rows.append({"doc": rel, "line": i, "ref": ref,
                             "journal": is_journal})
    return files, rows


def _p_doc(files, rows, top=20):
    living = [r for r in rows if not r.get("journal")]
    journal = [r for r in rows if r.get("journal")]
    print("\n=== 10. 文档断链（`xxx.py/json/md` 形式但文件不存在）===")
    print("扫描 %d 份 md；活文档可行动断链 %d 处，历史流水账（按纪律不重写）%d 处"
          % (len(files), len(living), len(journal)))
    seen = set()
    for r in living:
        k = r["ref"]
        if k in seen:
            continue
        seen.add(k)
        print("  %-34s <- %s:%d" % (r["ref"], r["doc"], r["line"]))
        if len(seen) >= top:
            print("  ...")
            break


# ======================================================== 11. 临时标记
_TODO = re.compile(r"\b(FIXME|TODO|XXX|HACK|TEMP)\b")


def _todos():
    rows = []
    for p in _walk_py():
        if _rel(p).endswith("debt_scan.py"):   # 本文件的正则字面量会自报 2 处
            continue
        try:
            src = io.open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for i, line in enumerate(src.splitlines(), 1):
            m = _TODO.search(line)
            if m:
                rows.append({"file": _rel(p), "line": i,
                             "kind": m.group(1), "text": line.strip()[:100]})
    return rows


def _p_todo(rows):
    print("\n=== 11. 临时标记（FIXME/TODO/XXX/HACK/TEMP）===")
    print("共 %d 处" % len(rows))
    by = {}
    for r in rows:
        by.setdefault(r["kind"], 0)
        by[r["kind"]] += 1
    print("  " + ", ".join("%s=%d" % kv for kv in sorted(by.items())))
    for r in rows[:12]:
        print("  %s:%d  %s" % (r["file"], r["line"], r["text"]))


def main():
    ap = argparse.ArgumentParser(description="技术债度量（只读，非闸门）")
    ap.add_argument("--section", default="all",
                    choices=["all", "size", "funcs", "swallow", "hardcode", "dup",
                             "couple", "complex", "test", "mutable", "doc", "todo"])
    ap.add_argument("--json", help="结构化结果写到这里（相对路径以仓库根为基准）")
    ap.add_argument("--min-lines", type=int, default=14, help="重复扫描最小函数行数")
    ap.add_argument("--thresh", type=float, default=0.86, help="重复判定相似度阈值")
    a = ap.parse_args()

    r = scan(min_lines=a.min_lines, thresh=a.thresh)
    sec = a.section
    if sec in ("all", "size"):
        _p_size(r)
    if sec in ("all", "funcs"):
        _p_funcs(r)
    if sec in ("all", "swallow"):
        _p_swallow(r)
    if sec in ("all", "hardcode"):
        _p_hard(r)
    if sec in ("all", "dup"):
        _p_dup(r)

    # 后 6 个维度各自独立收集：跑 --section dup 时不该顺带算 import 图。
    extra = {}
    if sec in ("all", "couple"):
        extra["couple"] = _couple()
        _p_couple(extra["couple"])
    if sec in ("all", "complex"):
        extra["complex"] = _complex()
        _p_complex(extra["complex"])
    if sec in ("all", "test"):
        extra["test"] = _testreach()
        _p_test(extra["test"])
    if sec in ("all", "mutable"):
        extra["mutable"] = _mutable()
        _p_mutable(extra["mutable"])
    if sec in ("all", "doc"):
        _docs, _bad = _doclinks()
        extra["doc_broken"] = _bad
        _p_doc(_docs, _bad)
    if sec in ("all", "todo"):
        extra["todo"] = _todos()
        _p_todo(extra["todo"])

    if a.json:
        r.update(extra)
        p = a.json if os.path.isabs(a.json) else os.path.join(ROOT, a.json)
        os.makedirs(os.path.dirname(p) or ROOT, exist_ok=True)
        with io.open(p, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)
        print("\n明细 -> %s" % p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
