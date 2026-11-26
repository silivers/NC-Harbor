#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
协议描述符加载器（**服务端运行时版，自包含**）。

与 analysis/proto_pool.py 的区别：那份读 `analysis/extracted/pb/`（解包原始产物，
被 .gitignore 排除、0 入库），只适合有解包资源时做协议研究；本份读
`server/data/pb/`（194 个 FileDescriptorSet，随仓库入库），是服务端启动的
唯一依赖。两份逻辑相同、数据源不同——服务端不得反向依赖 analysis/。

可用环境变量 NC_PB_DIR 覆盖数据目录（离线排查时指向另一套描述符）。

The game ships its protobuf as ~194 separate FileDescriptorSets (one per
*.pb.bytes). They reference each other by `dependency` (e.g. login.proto ->
message/error_code.proto). A single global DescriptorPool cannot hold them all
because (a) some files define duplicate top-level symbols and (b) our backup is
missing a few proto files so some dependency chains are incomplete.

The robust model for the mock server is therefore per-message pools: for a
given fully-qualified message name, collect its defining file plus the full
recursive dependency closure, topologically sort, and build a dedicated
DescriptorPool from just those files. Messages whose dependency chain is fully
present are fully usable for (de)serialization.

Public API:
    make_pool_for(fq_names)        -> (DescriptorPool, missing_list)
    get_message_prototype(fq_name) -> message class (from a dedicated pool)

Usage:
    from proto_pool import get_message_prototype
    LoginReq = get_message_prototype("proto_csmsg.CS_Login")
    msg = LoginReq(); msg.account = "x"; raw = msg.SerializeToString()
"""
import os, glob, sys
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

BASE = os.path.dirname(os.path.abspath(__file__))
PB_DIR = os.environ.get("NC_PB_DIR") or os.path.join(BASE, "data", "pb")

# ---- index: fd.name -> FileDescriptorProto, and message -> defining file ----
def _index_files():
    by_name = {}          # fd.name -> FileDescriptorProto
    msg_to_file = {}      # fq message name -> fd.name
    for pf in sorted(glob.glob(os.path.join(PB_DIR, "*.pb"))
                     + glob.glob(os.path.join(PB_DIR, "*.pb.bytes"))):
        try:
            data = open(pf, "rb").read()
        except Exception:
            continue
        try:
            fds = descriptor_pb2.FileDescriptorSet()
            fds.ParseFromString(data)
        except Exception as e:
            sys.stderr.write(f"[warn] unparsable {os.path.basename(pf)}: {e}\n")
            continue
        for fd in fds.file:
            # keep first occurrence (dedup by fd.name)
            by_name.setdefault(fd.name, fd)
            for md in fd.message_type:
                fq = (fd.package + "." + md.name) if fd.package else md.name
                msg_to_file.setdefault(fq, fd.name)
    return by_name, msg_to_file


BY_NAME, MSG_TO_FILE = _index_files()


def _closure(fd_name, seen=None):
    """Recursively collect fd_name + dependency closure. Reports missing deps."""
    if seen is None:
        seen = set()
    if fd_name in seen:
        return seen
    seen.add(fd_name)
    fd = BY_NAME.get(fd_name)
    if fd is None:
        return seen  # missing; recorded by caller
    for d in fd.dependency:
        _closure(d, seen)
    return seen


def _topo_sort(names):
    """Topologically order a set of fd.names by dependency (deps first)."""
    order = []
    visited = set()

    def visit(n):
        if n in visited:
            return
        visited.add(n)
        fd = BY_NAME.get(n)
        if fd is not None:
            for d in fd.dependency:
                if d in BY_NAME:   # only order present deps
                    visit(d)
        order.append(n)

    for n in sorted(names):
        visit(n)
    return order


def make_pool_for(fq_names):
    """Build a dedicated DescriptorPool for the given FQ message name(s).

    Returns (pool, missing_fd_names). If a referenced dependency file is
    missing, it is skipped and listed in `missing_fd_names`; the pool may still
    be usable if the missing file isn't needed for the requested messages.
    """
    if isinstance(fq_names, str):
        fq_names = [fq_names]
    fds_needed = set()
    missing = set()
    for fq in fq_names:
        fn = MSG_TO_FILE.get(fq)
        if fn is None:
            missing.add("MSG:" + fq)
            continue
        closure = _closure(fn)
        for c in closure:
            if c not in BY_NAME:
                missing.add(c)
            else:
                fds_needed.add(c)
    pool = descriptor_pool.DescriptorPool()
    for name in _topo_sort(fds_needed):
        fd = BY_NAME[name]
        try:
            pool.Add(fd)
        except Exception as e:
            msg = str(e)
            if "duplicate symbol" in msg or "already exists" in msg:
                continue  # skip conflicting duplicate
            # otherwise try again with deps cleared (field refs may still fail
            # lazily only when touched)
            try:
                fd2 = descriptor_pb2.FileDescriptorProto()
                fd2.CopyFrom(fd)
                del fd2.dependency[:]
                pool.Add(fd2)
            except Exception:
                missing.add(name)
    return pool, sorted(missing)


def get_message_prototype(fq_name):
    """Return a message class for fq_name, built from a dedicated pool."""
    pool, missing = make_pool_for(fq_name)
    try:
        desc = pool.FindMessageTypeByName(fq_name)
    except Exception as e:
        raise KeyError(f"message {fq_name} not resolvable "
                       f"(missing deps: {missing}): {e}")
    return message_factory.GetMessageClass(desc)


if __name__ == "__main__":
    print(f"[*] indexed {len(BY_NAME)} proto files, "
          f"{len(MSG_TO_FILE)} message types")
    sample = [
        "proto_csmsg.CS_Login", "proto_csmsg.SC_Login",
        "proto_csmsg.SC_SyncUserData", "proto_csmsg.SC_SyncUserBaseDiff",
        "proto_csmsg.CS_PING", "proto_csmsg.SC_PONG",
        "proto_csmsg.CS_FIGHT_Match", "proto_csmsg.SC_FIGHT_Match",
    ]
    print("[*] spot-check key message types:")
    for name in sample:
        try:
            cls = get_message_prototype(name)
            inst = cls()
            print(f"    OK   {name}  (fields={len(inst.DESCRIPTOR.fields)})")
        except Exception as e:
            print(f"    FAIL {name}: {str(e)[:70]}")
    # end-to-end serialization round-trip proof on CS_Login
    try:
        Req = get_message_prototype("proto_csmsg.CS_Login")
        m = Req()
        m.open_id = "revive_test_openid"
        m.token = "revive_test_token"
        m.version = "3.0.0.22"
        m.platformCat = 1
        raw = m.SerializeToString()
        m2 = Req(); m2.ParseFromString(raw)
        print(f"[*] round-trip OK: CS_Login serialized {len(raw)} bytes, "
              f"open_id={m2.open_id!r} version={m2.version!r}")
    except Exception as e:
        print("    round-trip FAIL:", e)
