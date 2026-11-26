#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整页可用性审计：判断「服务端回空包」对客户端是安全还是致命。

问题背景（2026-11-19）：
  真机 traffic 里 14 个读类详情协议请求后回 **0 字节**。但 0 字节的危害分两种：
    - 安全：消费函数先做 nil 检查（`if msg.data ~= nil then`），页面用默认值渲染；
    - 致命：消费函数无条件索引（`for k,v in pairs(msg.detail.data)`），
            proto 空消息里 `msg.detail` 为 **nil** → LuaException →
            整页打不开 / 全屏吞点击。

判据来自客户端反编译源码（analysis/luascripts_dec），不靠猜：
  1. 找 `RegisterNetwork(MSG_SC_xxx, self, proto, self.<Func>)` 拿到消费函数名；
  2. 抽函数体；
  3. 匹配「无保护深索引」：`pairs(msg.A...)`、`ipairs(msg.A...)`、`#msg.A`、
     `msg.A.B`（A 为单值子消息时）；
  4. 若函数体在索引前出现 `msg.A ~= nil` / `msg.A == nil` 则视为已保护。

用法：
    python tools/ops/page_audit.py            # 全量
    python tools/ops/page_audit.py --json     # 机器可读
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LUA = os.path.join(ROOT, "analysis", "luascripts_dec")

# 消费函数里「取值前必须先判空」的写法。Lua 里保护不止 `~= nil` 一种：
#   if msg.X ~= nil then ...      —— 显式比较
#   if msg.X then ...             —— 真值判断
#   if msg.X and msg.X.Y then ... —— 短路（`and` 之前已经保证了非 nil）
# 第一版只认 `~= nil`，把 30239 这种 `msg.syncUpdateDiff and ...` 误判成致命。
GUARD_TMPL = (r"msg\.{f}\s*~=\s*nil"
              r"|msg\.{f}\s*==\s*nil"
              r"|msg\.{f}\s+and\b"
              r"|if\s+msg\.{f}\s+then\b"
              r"|msg\.{f}\s*~=\s*false")
# 无保护深索引：pairs(msg.X / ipairs(msg.X / #msg.X / msg.X.Y
DEEP_RE = re.compile(r"(?:pairs|ipairs)\(\s*msg\.([A-Za-z_]\w*)|#msg\.([A-Za-z_]\w*)|msg\.([A-Za-z_]\w*)\.([A-Za-z_]\w*)")


def load_sources():
    """把 lua 源码读成 {相对路径: 文本}。"""
    out = {}
    for dirpath, _dirs, files in os.walk(LUA):
        for fn in files:
            if not fn.endswith(".lua"):
                continue
            p = os.path.join(dirpath, fn)
            try:
                out[os.path.relpath(p, LUA).replace("\\", "/")] = \
                    open(p, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                pass
    return out


def find_consumer(srcs, sc_enum):
    """返回 [(文件, 函数名)]：注册了该 SC 的消费函数。"""
    hits = []
    pat = re.compile(
        r"RegisterNetwork\(\s*proto_csmsg_MSG_ID\.MSG_%s\s*,[^)]*?,\s*self\.([A-Za-z_]\w*)\s*\)"
        % re.escape(sc_enum))
    for path, txt in srcs.items():
        for m in pat.finditer(txt):
            hits.append((path, m.group(1)))
    return hits


def extract_func(txt, name):
    """抽 `function X:name(...)` 到匹配的 `end`（按缩进无关的花括号/关键字配平）。"""
    m = re.search(r"^function\s+[\w.]*[:.]%s\s*\([^)]*\)" % re.escape(name), txt, re.M)
    if not m:
        return None
    start = m.end()
    depth = 1
    kw = re.compile(r"\b(if|for|while|function|do)\b|\b(end)\b")
    for mm in kw.finditer(txt, start):
        if mm.group(2):
            depth -= 1
            if depth == 0:
                return txt[start:mm.start()]
        elif mm.group(1):
            # `do` 在 `for ... do` / `while ... do` 里已计入外层，不重复加
            if mm.group(1) != "do":
                depth += 1
    return txt[start:start + 4000]


def build_index(srcs):
    """一次扫描建立 {SC 枚举名: [(文件, 消费函数名)]}，避免 514×6400 次正则。"""
    idx = {}
    pat = re.compile(
        r"RegisterNetwork\(\s*proto_csmsg_MSG_ID\.MSG_(SC_\w+)\s*,[^)]*?,\s*self\.([A-Za-z_]\w*)\s*\)")
    for path, txt in srcs.items():
        for m in pat.finditer(txt):
            idx.setdefault(m.group(1), []).append((path, m.group(2)))
    return idx


def singular_message_fields(cls):
    """只返回「可能为 nil」的字段名：singular message。

    这是判据成立的关键前提。proto3 里：
      * repeated message → 读出来是**空 list**，`pairs(#)` 安全，不会 nil；
      * map → 读出来是**空 table**，`pairs()` 安全；
      * singular message → 未设置时读出来是 **nil**，索引才崩。
    所以 `for k,v in pairs(msg.data)` 这种写法**不会**因为空包崩（data 是 map），
    而 `pairs(msg.detail)` 会崩（detail 是单值子消息）。第一版没区分，27 个里
    一半是假阳性。
    """
    from google.protobuf.descriptor import FieldDescriptor as FD
    out = set()
    for n, f in cls.DESCRIPTOR.fields_by_name.items():
        if f.type != FD.TYPE_MESSAGE:
            continue
        if f.message_type.GetOptions().map_entry:
            continue                       # map：空对象，不是 nil
        try:
            if hasattr(getattr(cls(), n), "add"):
                continue                   # repeated：空 list，不是 nil
        except Exception:
            pass
        out.add(n)
    return out


def audit_entry(sc, proto, srcs, submsg_fields, index=None):
    """返回 dict：消费者/致命点/是否安全。"""
    row = {"sc": sc, "proto": proto, "consumers": [], "fatal": [], "safe": True}
    hits = (index or {}).get(proto) or find_consumer(srcs, proto)
    for path, fn in hits:
        body = extract_func(srcs[path], fn)
        if body is None:
            continue
        row["consumers"].append("%s:%s" % (path.rsplit("/", 1)[-1], fn))
        for m in DEEP_RE.finditer(body):
            field = m.group(1) or m.group(2) or m.group(3)
            if field not in submsg_fields:
                continue                      # 标量字段不会 nil
            # 检查同一函数体内、该字段之前出现过判空（含 `and` 短路）
            head = body[:m.start()]
            if re.search(GUARD_TMPL.format(f=re.escape(field)), head):
                continue
            line = body[:m.start()].count("\n") + 1
            row["fatal"].append("%s +%d: %s" % (fn, line, m.group(0).strip()))
    row["safe"] = not row["fatal"]
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only-fatal", action="store_true")
    ap.add_argument("--all", action="store_true",
                    help="扫全部已定义 SC（默认只扫读类详情协议）")
    args = ap.parse_args()

    sys.path.insert(0, ROOT)
    import nc_bootstrap  # noqa: E402
    sys.path.insert(0, nc_bootstrap.SERVER)
    from nc_registry import REG           # noqa: E402
    from google.protobuf.descriptor import FieldDescriptor as FD  # noqa: E402

    srcs = load_sources()
    index = build_index(srcs)

    if args.all:
        # 全部协议：从 SC 名反查 cmd，逐个判致命（写类也扫 —— 回包崩不区分读写）
        pairs = []
        for enum in index:
            fq = "proto_csmsg." + enum
            sc = REG.cmd_of_fq(fq)
            if sc is not None:
                pairs.append((sc, enum))
        pairs.sort()
    else:
        # 读类详情协议（无分片 或 分片为空的那批）
        targets = [35101, 33504, 30701, 30215, 33706, 35705, 37021, 34900,
                   30901, 30804, 34521, 33721, 30613, 35701, 33500, 34053,
                   30630, 30038, 37035]
        pairs = []
        for cs in targets:
            sc = REG.pair_sc(cs)
            if sc is None:
                continue
            enum = (REG.fq_of(sc) or "").replace("proto_csmsg.", "")
            if enum:
                pairs.append((sc, enum))

    rows = []
    for sc, enum in pairs:
        cls = REG.msg_class_by_cmd(sc)
        if cls is None:
            continue
        sub = singular_message_fields(cls)
        row = audit_entry(sc, cls.DESCRIPTOR.name, srcs, sub, index)
        row["cs"] = None
        rows.append(row)

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0

    fatal = [r for r in rows if not r["safe"]]
    print("审计 %d 个读类详情协议：致命 %d / 安全 %d"
          % (len(rows), len(fatal), len(rows) - len(fatal)))
    print("\n=== 致命（回空包会让客户端 Lua 报错）===")
    for r in fatal:
        print("  SC %-6d %-40s 消费者 %s" % (r["sc"], r["proto"], ",".join(r["consumers"]) or "?"))
        for f in r["fatal"][:4]:
            print("      %s" % f)
    if not args.only_fatal:
        print("\n=== 安全（有 nil 保护或只做透传）===")
        for r in rows:
            if r["safe"]:
                print("  SC %-6d %-40s %s"
                      % (r["sc"], r["proto"], ",".join(r["consumers"]) or "<无消费者>"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
