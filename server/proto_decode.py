#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议解码/检查工具（协议重建主力工具）。

用法:
  python proto_decode.py --cmd 30305 --hex 12aa02...        # 解码单条
  python proto_decode.py --corpus captures/live_20261009.jsonl --cmd 30305
  python proto_decode.py --corpus captures/live_20261009.jsonl --all --out dump/
  python proto_decode.py --template 30305                   # 打印该消息完整模板
  python proto_decode.py --build 30305 --json '{"ret":0}'   # 构造字节
"""
import os
import sys
import json
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import Registry          # noqa: E402
from google.protobuf import json_format   # noqa: E402

REG = Registry()


def decode_cmd(cmd, payload):
    fq, msg = REG.decode(cmd, payload)
    if msg is None:
        return None, f"decode failed (fq={fq})"
    try:
        d = json_format.MessageToDict(msg, preserving_proto_field_name=True)
    except Exception as e:
        return None, f"to_dict failed: {e}"
    return {"fq": fq, "json": d}, None


def iter_corpus(path, cmd=None, direction=None):
    """支持两种语料: jsonl 录制 与 real_down_multi.json 列表。"""
    if path.endswith(".jsonl"):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            p = json.loads(line)
            if cmd is not None and int(p.get("cmd", -1)) != cmd:
                continue
            if direction and p.get("dir") != direction:
                continue
            body = p.get("hex") or p.get("payload_hex") or ""
            yield int(p["cmd"]), p.get("name", ""), bytes.fromhex(body), p
    else:
        for v in json.load(open(path, encoding="utf-8")):
            c = int(v["cmd"])
            if cmd is not None and c != cmd:
                continue
            body = v.get("hex") or v.get("payload_hex") or v.get("body_hex") or ""
            yield c, v.get("name", ""), bytes.fromhex(body), v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cmd", type=int)
    ap.add_argument("--hex")
    ap.add_argument("--corpus")
    ap.add_argument("--direction", choices=["up", "down"])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--template", type=int)
    ap.add_argument("--build", type=int)
    ap.add_argument("--json")
    ap.add_argument("--max", type=int, default=6)
    ap.add_argument("--depth", type=int, default=4, help="JSON 缩进层级")
    a = ap.parse_args()

    if a.template is not None:
        t = REG.template_json(a.template)
        print(json.dumps(t, ensure_ascii=False, indent=2)[:6000])
        return

    if a.build is not None:
        obj = json.loads(a.json or "{}")
        b = REG.encode(a.build, obj)
        print(b.hex() if b else "<fail>")
        return

    if a.hex and a.cmd:
        r, err = decode_cmd(a.cmd, bytes.fromhex(a.hex))
        print(json.dumps(r, ensure_ascii=False, indent=2)[:8000] if r else "ERR " + err)
        return

    if a.corpus and a.cmd:
        n = 0
        for c, name, body, meta in iter_corpus(a.corpus, a.cmd, a.direction):
            r, err = decode_cmd(c, body)
            print(f"\n=== cmd={c} {name} {len(body)}B")
            if err:
                print("  ERR", err)
                print("  raw:", body[:80].hex())
            else:
                print(json.dumps(r["json"], ensure_ascii=False, indent=1)[:6000])
            n += 1
            if n >= a.max:
                break
        return

    if a.corpus and a.all:
        outdir = a.out or os.path.join(HERE, "decoded")
        os.makedirs(outdir, exist_ok=True)
        seen = {}
        for c, name, body, meta in iter_corpus(a.corpus, direction=a.direction):
            if int(c) in seen:
                seen[int(c)] += 1
                continue
            seen[int(c)] = 1
            r, err = decode_cmd(int(c), body)
            if err:
                continue
            with open(os.path.join(outdir, f"{c}_{name}.json"), "w",
                      encoding="utf-8") as f:
                json.dump(r, f, ensure_ascii=False, indent=1)
        print("decoded", len(seen), "cmds ->", outdir)
        return


if __name__ == "__main__":
    main()
