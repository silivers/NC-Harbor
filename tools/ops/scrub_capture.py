#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓包资产批量脱敏：解码 → 脱敏 → 重写 hex（补齐现有工具链的最后一环）。

现状（2026-11-15 复核）：
  - ``decode_official_capture.py`` 有 ``scrub()``，但只作用于**旁路产物**
    ``_decoded.json`` 的 data dict；原始 ``official_*.jsonl`` 的 ``hex`` 字段
    原封不动，仍含明文 protobuf 字节。
  - ``index_captures.py`` 批量但只处理 pcap；``analyze_capture.py`` 批量但
    无脱敏；**没有任何工具会回写 hex**。

本工具补这一环，纪律：
  - **绝不原地覆盖**：默认写 ``<base>_scrubbed.jsonl``，``--output`` 可指定；
    产物在 ``captures/`` 下，整体 gitignore，不入库。
  - 只重写**下行 SC 明文帧**；上行 CS 是密文（``nc_codec`` 加密），
    保持原 hex 并计数 —— 不解密、不重加密，避免破坏抓包可复现性。
  - 解码/重序列化任一环节失败 → 保持原 hex 并计数，绝不产出半截帧。
  - protobuf **map 键**里的疑似 uid（长数字 key）做**确定性遮蔽**：换成
    ``2100000000+N`` 的伪 id，保持数字键形状与跨帧一致性，
    不改成字符串（那样 proto map 会解析失败）。
  - ``--report`` 只写统计到 ``reports/capture_scrub.md``，不含任何
    账号数据 / 抓包字节。

用法::

    python nc.py capture scrub server/captures/official_20261115_0952.jsonl
    python nc.py capture scrub --all --report
    python nc.py capture scrub <file> --verify --json
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import glob
import json
import os
import struct
import sys

ROOT = os.path.dirname(nc_bootstrap.SERVER)
SERVER = nc_bootstrap.SERVER
CAPTURES = os.path.join(SERVER, "captures")
REPORT = os.path.join(nc_bootstrap.GENERATED, "capture_scrub.md")
sys.path.insert(0, SERVER)
sys.path.insert(0, os.path.join(nc_bootstrap.TOOLS, "ops"))

from nc_registry import REG  # noqa: E402
from google.protobuf import json_format  # noqa: E402
from decode_official_capture import scrub  # noqa: E402


def _norm(k):
    return str(k).lower().replace("_", "").replace("-", "")


def count_diff(a, b):
    """统计 scrub 前后多少个值被替换（只数叶子）。"""
    if isinstance(a, dict) and isinstance(b, dict):
        return sum(count_diff(a[k], b.get(k)) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return sum(count_diff(x, y) for x, y in zip(a, b))
    return 1 if a != b else 0


def count_uid_keys(node):
    """疑似 uid 作为 protobuf map 键：只数不改（供统计口径复核）。"""
    n = 0
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and k.isdigit() and len(k) >= 9 \
                    and isinstance(v, (dict, list)):
                n += 1
            n += count_uid_keys(v)
    elif isinstance(node, list):
        for x in node:
            n += count_uid_keys(x)
    return n


def mask_uid_keys(node, mapping):
    """把疑似 uid 的**数字 map 键**换成确定性伪 id（仍是合法数字键）。

    ``scrub()`` 只处理值，覆盖不到「其他玩家 uid 作为 protobuf map 键」这类
    残留（CAPTURE_INDEX.md 自己承认过）。这里保持 key 仍是十进制数字串，
    只换成 ``2100000000+N``，proto map 仍可 ParseDict，且同一 uid 在
    同一文件里跨帧映射到同一个伪 id，不会破坏「谁和谁是同一行」的关系。
    """
    if isinstance(node, dict):
        out = {}
        pseudo = set(mapping.values())       # 伪 id 不再被二次映射
        for k, v in node.items():
            nk = k
            if isinstance(k, str) and k.isdigit() and len(k) >= 9 \
                    and isinstance(v, (dict, list)) and k not in pseudo:
                if k not in mapping:
                    mapping[k] = str(2100000000 + len(mapping) + 1)
                nk = mapping[k]
            out[nk] = mask_uid_keys(v, mapping)
        return out
    if isinstance(node, list):
        return [mask_uid_keys(x, mapping) for x in node]
    return node


def scrub_frame(raw, mapping=None):
    """返回 (new_raw, info)。上行由调用方判断；解码失败一律原样返回。"""
    info = {"action": "kept", "reason": ""}
    if len(raw) < 12:
        return raw, dict(info, reason="short_frame")
    tot, cmd, seq = struct.unpack(">III", raw[:12])
    if tot < 12 or tot > len(raw):
        return raw, dict(info, reason="bad_total")
    body = raw[12:tot]
    fq = REG.fq_of(cmd)
    cls = REG.msg_class(fq) if fq else None
    if cls is None:
        return raw, dict(info, reason="no_proto")
    try:
        m = cls()
        m.ParseFromString(body)
        d = json_format.MessageToDict(
            m, preserving_proto_field_name=True, use_integers_for_enums=True)
        scrubbed = scrub(d)
        clean = mask_uid_keys(scrubbed, mapping if mapping is not None else {})
        mm = cls()
        json_format.ParseDict(clean, mm, ignore_unknown_fields=True)
        new_body = mm.SerializeToString()
    except Exception as e:
        return raw, dict(info, reason="decode_or_encode_failed:%s"
                         % type(e).__name__)
    changed = count_diff(d, scrubbed)
    uid_keys = count_uid_keys(d)
    masked = len(mapping) if mapping is not None else 0
    new_raw = struct.pack(">III", 12 + len(new_body), cmd, seq) + new_body
    return new_raw, {"action": "rewritten", "reason": "",
                     "redacted": changed, "uid_map_keys": uid_keys,
                     "masked_uid_keys": masked, "cmd": cmd}


def process(path, output=None, verify=False):
    out = output or os.path.join(
        os.path.dirname(path),
        os.path.basename(path).replace(".jsonl", "") + "_scrubbed.jsonl")
    if os.path.abspath(out) == os.path.abspath(path):
        raise ValueError("拒绝原地覆盖原始抓包：%s" % path)
    stat = {"source": os.path.basename(path), "output": os.path.basename(out),
            "lines": 0, "up_kept": 0, "down_seen": 0, "rewritten": 0,
            "kept": 0, "redacted": 0, "uid_map_keys": 0,
            "masked_uid_keys": 0, "errors": {}, "verify_ok": True}
    mapping = {}                       # 同一 uid 在本文件内跨帧映射到同一伪 id
    with open(path, "r", encoding="utf-8") as f, \
            open(out, "w", encoding="utf-8") as w:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            stat["lines"] += 1
            hx = r.get("hex", "")
            if len(hx) < 24:
                w.write(line + "\n")
                stat["kept"] += 1
                continue
            raw = bytes.fromhex(hx)
            if r.get("dir", "") in ("up", "CS", "c2s"):
                w.write(line + "\n")
                stat["up_kept"] += 1
                stat["kept"] += 1
                continue
            stat["down_seen"] += 1
            new_raw, info = scrub_frame(raw, mapping)
            if info["action"] == "rewritten":
                r["hex"] = new_raw.hex()
                stat["rewritten"] += 1
                stat["redacted"] += info["redacted"]
                stat["uid_map_keys"] += info["uid_map_keys"]
                stat["masked_uid_keys"] = len(mapping)
                if verify:
                    try:
                        back = json_format.MessageToDict(
                            _parse(new_raw), preserving_proto_field_name=True,
                            use_integers_for_enums=True)
                        if not isinstance(back, dict):
                            stat["verify_ok"] = False
                    except Exception:
                        stat["verify_ok"] = False
            else:
                stat["kept"] += 1
                k = info["reason"].split(":")[0] or "kept"
                stat["errors"][k] = stat["errors"].get(k, 0) + 1
            w.write(json.dumps(r, ensure_ascii=False) + "\n")
    return stat


def _parse(raw):
    tot, cmd, _seq = struct.unpack(">III", raw[:12])
    cls = REG.msg_class(REG.fq_of(cmd))
    m = cls()
    m.ParseFromString(raw[12:tot])
    return m


def render(stats):
    out = [
        "# 抓包资产脱敏统计（自动生成，不含任何抓包字节/账号数据）",
        "",
        "> 由 `tools/ops/scrub_capture.py` 生成；产物 `*_scrubbed.jsonl` 落在",
        "> `server/captures/`，该目录整体 gitignore，不入库。",
        "> 生成时间：%s" % datetime.datetime.now().isoformat(timespec="seconds"),
        "",
        "| 源文件 | 行数 | 上行密文(原样) | 下行改写 | 脱敏值 | uid map 键遮蔽 | 校验 |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in stats:
        out.append("| `%s` | %d | %d | %d | %d | %d | %s |" % (
            s["source"], s["lines"], s["up_kept"], s["rewritten"],
            s["redacted"], s.get("masked_uid_keys", 0),
            "OK" if s["verify_ok"] else "FAIL"))
    out += [
        "",
        "## 纪律",
        "",
        "- 上行 CS 是密文，**不解密、不重加密**，原样保留；敏感信息在已脱敏的",
        "  旁路 `<抓包基名>_decoded.json`（由 `tools/ops/decode_official_capture.py`",
        "  生成）里处理，不回写原始帧。",
        "- protobuf map 键里的长数字 uid 换成确定性伪 id（仍是合法数字键），",
        "  同一 uid 在同一文件内跨帧一致，不破坏形状与下游 diff 校验。",
        "- 解码或重序列化失败一律保留原 hex，绝不产出半截帧。",
        "- 绝不原地覆盖原始抓包；`--verify` 会回读改写帧验证可解析。",
        "",
    ]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="抓包资产批量脱敏（重写 hex）")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--all", action="store_true", help="处理 captures/official_*.jsonl")
    ap.add_argument("--output")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    files = list(a.files)
    if a.all:
        files += sorted(p for p in glob.glob(os.path.join(CAPTURES, "official_*.jsonl"))
                        if not p.endswith("_scrubbed.jsonl"))
    files = [p for p in dict.fromkeys(files)]
    if not files:
        ap.error("需要文件参数或 --all")
    if a.output and len(files) > 1:
        ap.error("--output 只能用于单个文件")
    stats = [process(p, output=a.output, verify=a.verify) for p in files]
    if a.report:
        os.makedirs(os.path.dirname(REPORT), exist_ok=True)
        with open(REPORT, "w", encoding="utf-8") as f:
            f.write(render(stats))
        print("[*] 报告 -> %s" % os.path.relpath(REPORT, ROOT))
    if a.json:
        print(json.dumps(stats, ensure_ascii=False))
    else:
        for s in stats:
            print("[*] %s: %d 行 / 上行 %d 原样 / 下行改写 %d / 脱敏值 %d "
                  "/ uid 键遮蔽 %d / verify=%s"
                  % (s["source"], s["lines"], s["up_kept"], s["rewritten"],
                     s["redacted"], s.get("masked_uid_keys", 0), s["verify_ok"]))
    return 0 if all(s["verify_ok"] for s in stats) else 1


if __name__ == "__main__":
    sys.exit(main())
