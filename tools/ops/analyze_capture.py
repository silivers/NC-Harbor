#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓包日志分析器（离线复盘主力工具）。

读取 `server/captures/live_*.jsonl`（NC_RECORD 录制的原始字节），做三件事：
  1. 上行帧自动解密（nc_codec.decrypt_up，MsgKey 已恢复）；
  2. 上行/下行帧双向 protobuf 解码（nc_registry + json_format）；
  3. 汇总每个 cmd 的方向/次数/样本，并**标记「下行空帧」= 待抓目标**。

用法:
  python analyze_capture.py --latest
  python analyze_capture.py --file captures/live_20261112.jsonl
  python analyze_capture.py --latest --cmd 29002 29004 33744 30051 30053 30058
  python analyze_capture.py --latest --gaps-only
  python analyze_capture.py --latest --dump decoded/        # 全部解码样本落盘

设计要点（对应项目纪律）:
  * 下行帧在 nc_server.py:559 已全量落盘明文 protobuf（rp.hex()），故下行直接解码；
    上行帧是密文，必须经 decrypt_up 才能解（见 nc_server.py:509 的解密点）。
  * 「下行空帧」既可能是「客户端发了、服务端没回」（handler 缺口），也可能是
    「handler 当时回 0 字节空包」（此环境常见，已于 2026-11-14 修多处）；
    无论哪种，都是模拟器回来后**最该重抓**的对象。
"""
import os
import sys
import json
import glob
import argparse

# --- 项目路径引导（物理分层，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

SERVER = nc_bootstrap.SERVER
sys.path.insert(0, SERVER)

from nc_codec import decrypt_up                       # noqa: E402
from nc_registry import Registry                      # noqa: E402
from google.protobuf import json_format                # noqa: E402

REG = Registry()


def decode_frame(cmd, body):
    """body: 明文 protobuf 字节。返回 (fq, dict) 或 (None, err)。"""
    fq, msg = REG.decode(cmd, body)
    if msg is None:
        return None, "decode failed (fq=%s)" % fq
    try:
        d = json_format.MessageToDict(msg, preserving_proto_field_name=True,
                                      use_integers_for_enums=True)
    except Exception as e:                          # 单字段类型异常不致命
        return fq, {"__decode_warn__": str(e)}
    return fq, d


def iter_lines(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def analyze(path, cmds=None, max_sample=2):
    """返回汇总结构。cmds 为 None 表示全部。"""
    stats = {}          # (cmd, dir) -> {"count","sample":[(fq,dict)],"empty":n}
    gaps = set()        # 下行空帧的 cmd 集合（待抓目标）

    def bump(cmd, direction, rec=None, empty=False):
        key = (cmd, direction)
        s = stats.setdefault(key, {"count": 0, "sample": [], "empty": 0})
        s["count"] += 1
        if empty:
            s["empty"] += 1
            return
        if rec is not None and len(s["sample"]) < max_sample:
            s["sample"].append(rec)

    for o in iter_lines(path):
        cmd = o.get("cmd")
        if cmd is None:
            continue
        if cmds is not None and cmd not in cmds:
            continue
        direction = o.get("dir")
        hexs = o.get("hex", "") or ""
        if direction == "up":
            if not hexs:
                bump(cmd, "up", empty=True)
                continue
            try:
                pt = decrypt_up(bytes.fromhex(hexs))
            except Exception as e:
                bump(cmd, "up", rec=("ERR", {"raw": hexs[:64], "err": str(e)[:80]}))
                continue
            fq, d = decode_frame(cmd, pt)
            bump(cmd, "up", rec=(fq, d))
        elif direction == "down":
            if not hexs:
                bump(cmd, "down", empty=True)
                gaps.add(cmd)
                continue
            fq, d = decode_frame(cmd, bytes.fromhex(hexs))
            bump(cmd, "down", rec=(fq, d))
    return stats, gaps


def iter_records(path, cmds=None):
    """逐帧产出解码记录：{cmd, dir, fq, data, err}。

    - up 帧：先 decrypt_up 再解码；
    - down 帧：直接解码（nc_server 已明文落盘）；
    - 空 hex / 解码失败：data=None，err 记录原因（结构与 --dump 同口径，
      但比 --dump 多携带 fq/err，且可被 corpus/diff 复用）。
    """
    for o in iter_lines(path):
        cmd = o.get("cmd")
        if cmd is None:
            continue
        if cmds is not None and cmd not in cmds:
            continue
        direction = o.get("dir")
        hexs = o.get("hex", "") or ""
        if direction == "up":
            if not hexs:
                yield {"cmd": cmd, "dir": "up", "fq": None, "data": None,
                       "err": "empty-up"}
                continue
            try:
                pt = decrypt_up(bytes.fromhex(hexs))
            except Exception as e:
                yield {"cmd": cmd, "dir": "up", "fq": None, "data": None,
                       "err": "decrypt:%s" % str(e)[:80]}
                continue
            fq, d = decode_frame(cmd, pt)
            yield {"cmd": cmd, "dir": "up", "fq": fq, "data": d,
                   "err": None if fq else str(d)}
        elif direction == "down":
            if not hexs:
                yield {"cmd": cmd, "dir": "down", "fq": None, "data": None,
                       "err": "empty-down"}
                continue
            fq, d = decode_frame(cmd, bytes.fromhex(hexs))
            yield {"cmd": cmd, "dir": "down", "fq": fq, "data": d,
                   "err": None if fq else str(d)}
        else:
            yield {"cmd": cmd, "dir": direction, "fq": None, "data": None,
                   "err": "unknown-dir"}


def key_paths(obj, prefix=""):
    """递归抽出「结构路径集合」（与数值无关，便于做离线 vs 官服结构 diff）。

    dict 走键、list 走元素（同前缀、不展开下标），这样字段结构一致但数值/数组
    长度不同的两条帧会判为「结构相同」，只暴露真正缺失/多出的字段。
    """
    out = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = ("%s.%s" % (prefix, k)) if prefix else str(k)
            out.add(p)
            out |= key_paths(v, p)
    elif isinstance(obj, list):
        for item in obj:
            out |= key_paths(item, prefix)
    else:
        if prefix:
            out.add(prefix)
    return out


def export_corpus(path, out_path, cmds=None, max_sample=2):
    """把整份日志解码为「可 diff 语料」：每行一个 JSON 记录。

    用法：python analyze_capture.py --latest --corpus decoded_corpus.jsonl
    生成的文件即可喂给 --diff-with 与另一份（官服/历史）语料比对。
    """
    n = 0
    with open(out_path, "w", encoding="utf-8") as f:
        for rec in iter_records(path, cmds):
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    return n


def diff_two(a_path, b_path, cmds=None):
    """结构化 diff 两份语料（A=当前, B=对照），报告命令覆盖 + 字段结构差异。

    判定只比「结构路径」不比数值：
      - A 有 B 无 / B 有 A 无 的命令（方向粒度）；
      - 共有命令的「结构路径」差集（缺字段 / 多字段）。
    返回 (lines, fail) 供 main 打印。
    """
    def load(path):
        by_key = {}
        for rec in iter_records(path, cmds):
            by_key.setdefault((rec["cmd"], rec["dir"]), []).append(rec)
        return by_key

    A = load(a_path)
    B = load(b_path)
    lines = []
    a_keys = set(A.keys())
    b_keys = set(B.keys())

    # 1) 命令覆盖差集
    only_a = sorted(a_keys - b_keys)
    only_b = sorted(b_keys - a_keys)
    lines.append("=== 命令覆盖（方向粒度）===")
    lines.append("  A 独有 (%s): %s" % (a_path, only_a or "无"))
    lines.append("  B 独有 (%s): %s" % (b_path, only_b or "无"))

    # 2) 共有命令的结构 diff
    shared = sorted(a_keys & b_keys)
    lines.append("")
    lines.append("=== 共有命令的结构差异（仅列有差异者）===")
    diff_count = 0
    for key in shared:
        a_paths = set()
        for rec in A[key]:
            if rec["data"]:
                a_paths |= key_paths(rec["data"])
        b_paths = set()
        for rec in B[key]:
            if rec["data"]:
                b_paths |= key_paths(rec["data"])
        if a_paths == b_paths:
            continue
        diff_count += 1
        only_a_p = sorted(a_paths - b_paths)
        only_b_p = sorted(b_paths - a_paths)
        cmd, direction = key
        lines.append("  cmd=%d %s:" % (cmd, direction))
        if only_a_p:
            lines.append("    仅 A: %s" % only_a_p[:20])
        if only_b_p:
            lines.append("    仅 B: %s" % only_b_p[:20])
    if diff_count == 0:
        lines.append("  （全部共有命令结构一致）")
    return lines, (len(only_a) + len(only_b) + diff_count)


def coverage_matrix(paths, cmds=None):
    """跨多份日志统计每个命令的真实帧覆盖（上行解密成功 / 下行解码成功 / 文件数）。

    回答「四块功能里哪些命令有真帧、哪些零覆盖」——比单日志更有决策价值：
      * up_nonempty=0 且 down_nonempty=0 -> 该命令在所有资产中从未出现（真缺口）；
      * up 有、down 非空有 -> 请求+响应形状均已可用；
      * up 有、down 全空 -> 客户端发了、服务端没回（handler 缺口或历史空包）。
    """
    agg = {}

    def slot(cmd):
        return agg.setdefault(cmd, {
            "files": set(), "up": 0, "up_nonempty": 0, "up_ok": 0,
            "down": 0, "down_nonempty": 0, "down_ok": 0})

    # 预置所有请求命令的槽位：零出现的命令也显式列成 NONE（不静默省略）
    if cmds:
        for c in cmds:
            slot(c)

    for path in paths:
        fn = os.path.basename(path)
        for rec in iter_records(path, cmds):
            cmd = rec["cmd"]
            if cmds is not None and cmd not in cmds:
                continue
            s = slot(cmd)
            s["files"].add(fn)
            d = rec["dir"]
            err = rec["err"] or ""
            if d == "up":
                s["up"] += 1
                if not err:
                    s["up_nonempty"] += 1
                if rec["data"] is not None:
                    s["up_ok"] += 1
            elif d == "down":
                s["down"] += 1
                if not err:
                    s["down_nonempty"] += 1
                if rec["data"] is not None:
                    s["down_ok"] += 1
    return agg


def render_matrix(agg):
    lines = []
    lines.append("%-7s %-32s %4s %6s %5s %6s %7s %5s  %s"
                 % ("cmd", "enum", "files", "up", "upOK", "down", "downOK", "cover", "name"))
    reached = miss = 0
    for cmd in sorted(agg):
        s = agg[cmd]
        name = REG.entry(cmd).get("enum_name", "?") if REG.entry(cmd) else "?"
        short = name.replace("MSG_", "")
        cover = "UP+DOWN" if s["up_ok"] and s["down_ok"] else (
            "UP only" if s["up_ok"] else ("DOWN only" if s["down_ok"] else "NONE"))
        if cover == "NONE":
            miss += 1
        else:
            reached += 1
        lines.append("%-7d %-32s %4d %6d %5d %6d %7d %5s  %s" % (
            cmd, short, len(s["files"]), s["up"], s["up_ok"],
            s["down"], s["down_ok"], cover, ""))
    lines.append("")
    lines.append("=== 有真帧命令 %d 个 / 零覆盖命令 %d 个 ===" % (reached, miss))
    return lines


def render(stats, gaps, cmds=None):
    lines = []
    for (cmd, direction) in sorted(stats.keys()):
        if cmds is not None and cmd not in cmds:
            continue
        s = stats[(cmd, direction)]
        name = REG.entry(cmd).get("enum_name", "?") if REG.entry(cmd) else "?"
        lines.append("cmd=%-6d %-4s %-34s count=%-5d empty=%-4d"
                     % (cmd, direction, name, s["count"], s["empty"]))
        for fq, d in s["sample"]:
            preview = json.dumps(d, ensure_ascii=False)
            if len(preview) > 200:
                preview = preview[:200] + "..."
            lines.append("        %s -> %s" % (fq, preview))
    if gaps:
        lines.append("")
        lines.append("=== 下行空帧（= 待抓目标 / handler 当时回空）===")
        for c in sorted(gaps):
            name = REG.entry(c).get("enum_name", "?") if REG.entry(c) else "?"
            lines.append("  down cmd=%-6d %s" % (c, name))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file")
    ap.add_argument("--latest", action="store_true",
                    help="自动选 captures/ 下日期最新的 live_*.jsonl")
    ap.add_argument("--cmd", type=int, nargs="*", help="只看指定 cmd")
    ap.add_argument("--gaps-only", action="store_true",
                    help="只打印下行空帧清单")
    ap.add_argument("--dump", help="把全部解码样本落盘到此目录")
    ap.add_argument("--corpus", help="导出可 diff 语料到此 JSONL（每行一条解码记录）")
    ap.add_argument("--diff-with", help="与另一份语料 JSONL 做结构 diff（A=当前, B=对照）")
    ap.add_argument("--matrix", action="store_true",
                    help="跨全部 live_*.jsonl 出命令覆盖矩阵（有真帧/零覆盖）")
    ap.add_argument("--max-sample", type=int, default=2)
    a = ap.parse_args()

    # ---- 覆盖矩阵：默认扫全部 live_*.jsonl（--file 可只扫一份）----
    if a.matrix:
        paths = ([a.file] if a.file
                 else sorted(glob.glob(os.path.join(SERVER, "captures", "live_*.jsonl"))))
        if not paths:
            print("未找到 live_*.jsonl", file=sys.stderr)
            return 1
        cmds = set(a.cmd) if a.cmd else None
        agg = coverage_matrix(paths, cmds=cmds)
        print("[*] 覆盖矩阵：扫 %d 份日志%s" % (
            len(paths), "，限定 %d 个命令" % len(cmds) if cmds else ""))
        print("\n".join(render_matrix(agg)))
        return 0

    path = a.file
    if path is None and a.latest:
        files = sorted(glob.glob(os.path.join(SERVER, "captures", "live_*.jsonl")))
        if not files:
            print("未找到 live_*.jsonl", file=sys.stderr)
            return 1
        path = files[-1]
    if path is None:
        print("请指定 --file 或 --latest", file=sys.stderr)
        return 1

    print("[*] 分析: %s" % os.path.basename(path))
    cmds = set(a.cmd) if a.cmd else None

    # ---- 语料导出 / 结构 diff 优先（不参与 render）----
    if a.corpus:
        n = export_corpus(path, a.corpus, cmds=cmds)
        print("[*] 语料已导出 -> %s (%d 条记录)" % (a.corpus, n))
        return 0
    if a.diff_with:
        if not os.path.exists(a.diff_with):
            print("对照语料不存在: %s" % a.diff_with, file=sys.stderr)
            return 1
        lines, sig = diff_two(path, a.diff_with, cmds=cmds)
        print("\n".join(lines))
        print("\n=== diff 信号数: %d ===" % sig)
        return 0

    stats, gaps = analyze(path, cmds=cmds, max_sample=a.max_sample)
    if a.gaps_only:
        for c in sorted(gaps):
            name = REG.entry(c).get("enum_name", "?") if REG.entry(c) else "?"
            print("down cmd=%-6d %s" % (c, name))
        return 0
    out = render(stats, gaps, cmds=cmds)
    print(out)
    if a.dump:
        os.makedirs(a.dump, exist_ok=True)
        for (cmd, direction), s in stats.items():
            if cmds is not None and cmd not in cmds:
                continue
            for i, (fq, d) in enumerate(s["sample"]):
                fn = os.path.join(a.dump, "%d_%s_%d.json" % (cmd, direction, i))
                with open(fn, "w", encoding="utf-8") as f:
                    json.dump({"cmd": cmd, "dir": direction, "fq": fq, "data": d},
                              f, ensure_ascii=False, indent=2)
        print("[*] 解码样本已落盘 -> %s" % a.dump)
    return 0


if __name__ == "__main__":
    sys.exit(main())
