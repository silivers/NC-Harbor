#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P1 · 把客户端的 194 份 FileDescriptorSet 还原成可读的 .proto 文本。

为什么：`.pb` 是二进制 descriptor，人眼没法核对字段名/类型是否还原正确。
导出成 .proto 后可以 grep、diff、人工校对，也是 P1「proto 工程化」的可交付物。

实现要点：
  - 每个 .pb 是一个 FileDescriptorSet，可能含多个 FileDescriptorProto
  - map 字段要识别 `options.map_entry = true` 的嵌套类型，还原成 `map<K,V>`
  - 依赖按 `dependency` 原样输出 import

用法:
  python proto_export.py                 # 导出到 ../analysis/proto/
  python proto_export.py --out DIR
  python proto_export.py --grep Hero     # 只导包含关键字的文件
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import sys
import glob

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ANALYSIS = os.path.abspath(os.path.join(HERE, "..", "analysis"))
PB_DIR = os.path.join(ANALYSIS, "extracted", "pb")
DEFAULT_OUT = os.path.join(ANALYSIS, "proto")

from google.protobuf import descriptor_pb2      # noqa: E402

# wire type -> proto 标量类型名（含 packed 修饰）
_SCALAR = {
    1: "double", 2: "float", 3: "int64", 4: "uint64", 5: "int32",
    6: "fixed64", 7: "fixed32", 8: "bool", 9: "string", 12: "bytes",
    13: "uint32", 15: "sfixed32", 16: "sfixed64", 17: "sint32", 18: "sint64",
}


def type_name(f, pkg):
    """字段类型 -> proto 类型串。"""
    if f.type_name:
        t = f.type_name.lstrip(".")
        if t.startswith(pkg + ".") and pkg:
            t = t[len(pkg) + 1:]
        return t
    return _SCALAR.get(f.type, "int32")


def is_map_entry(desc):
    return bool(desc.options.map_entry)


def map_kv(desc):
    k = v = "string"
    for f in desc.field:
        if f.name == "key":
            k = _SCALAR.get(f.type, "string")
        elif f.name == "value":
            v = type_name(f, "")
    return k, v


def print_message(desc, pkg, out, indent=0):
    pad = "  " * indent
    # map entry 不单独输出，由持有它的字段内联成 map<K,V>
    map_entries = set()
    for n in desc.nested_type:
        if is_map_entry(n):
            map_entries.add(n.name)

    out.append(f"{pad}message {desc.name} {{")
    # oneof
    unused_oneofs = None
    for f in desc.field:
        lbl = {1: "optional ", 2: "required ", 3: "repeated "}.get(f.label, "")
        if f.type_name and f.type_name.split(".")[-1] in map_entries:
            # 找到对应的 map entry 定义
            ent = next((n for n in desc.nested_type
                        if n.name == f.type_name.split(".")[-1]), None)
            if ent is not None:
                k, v = map_kv(ent)
                out.append(f"{pad}  {lbl}map<{k}, {v}> {f.name} = {f.number};")
                continue
        tn = type_name(f, pkg)
        out.append(f"{pad}  {lbl}{tn} {f.name} = {f.number};")

    for oi, o in enumerate(desc.oneof_decl):
        if o.name == "_" + desc.name or o.name.startswith("_"):
            continue
        fields = [f for f in desc.field
                  if f.HasField("oneof_index") and f.oneof_index == oi]
        if not fields:
            continue
        out.append(f"{pad}  oneof {o.name} {{")
        for f in fields:
            out.append(f"{pad}    {type_name(f, pkg)} {f.name} = {f.number};")
        out.append(f"{pad}  }}")

    for e in desc.enum_type:
        out.append(f"{pad}  enum {e.name} {{")
        for v in e.value:
            out.append(f"{pad}    {v.name} = {v.number};")
        out.append(f"{pad}  }}")

    for n in desc.nested_type:
        if n.name in map_entries:
            continue
        print_message(n, pkg, out, indent + 1)

    out.append(f"{pad}}}")


def file_to_proto(fd):
    out = ["syntax = \"proto3\";", ""]
    if fd.package:
        out.append(f"package {fd.package};")
        out.append("")
    for dep in fd.dependency:
        out.append(f"import \"{dep}\";")
    if fd.dependency:
        out.append("")
    for e in fd.enum_type:
        out.append(f"enum {e.name} {{")
        for v in e.value:
            out.append(f"  {v.name} = {v.number};")
        out.append("}")
        out.append("")
    for m in fd.message_type:
        print_message(m, fd.package, out)
        out.append("")
    return "\n".join(out)


def main():
    args = sys.argv[1:]
    out_dir = DEFAULT_OUT
    if "--out" in args:
        out_dir = args[args.index("--out") + 1]
    grep = args[args.index("--grep") + 1] if "--grep" in args else None

    if not os.path.isdir(PB_DIR):
        print(f"[!] 无 {PB_DIR}")
        return
    os.makedirs(out_dir, exist_ok=True)
    n_file = 0
    n_msg = 0
    for pf in sorted(glob.glob(os.path.join(PB_DIR, "*.pb"))
                     + glob.glob(os.path.join(PB_DIR, "*.pb.bytes"))):
        try:
            data = open(pf, "rb").read()
            fds = descriptor_pb2.FileDescriptorSet()
            fds.ParseFromString(data)
        except Exception:
            continue
        for fd in fds.file:
            text = file_to_proto(fd)
            if grep and grep not in text:
                continue
            n_msg += len(fd.message_type)
            safe = fd.name.replace("/", "__").replace("\\", "__")
            if not safe.endswith(".proto"):
                safe += ".proto"
            with open(os.path.join(out_dir, safe), "w", encoding="utf-8") as f:
                f.write(text)
            n_file += 1
    print(f"[*] 导出 {n_file} 个 .proto（顶层 message {n_msg} 个）-> {out_dir}")


if __name__ == "__main__":
    main()
