#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解码官服抓包(jsonl) -> 结构化「真值」文件，并脱敏。

只读取下行 SC 明文（协议下行不加密）构造响应形状/数值；
上行 CS 为密文，本工具仅登记出现次数与 cmd，不解密（请求形状已由 proto 定义）。

产出：
  <capture>_decoded.json  全量：{meta, sc:{cmd->{enum,fq,count,fields,samples[]}}, cs:{cmd->{enum,count}}}
  <capture>_gap_truth.json 聚焦：仅 32 个已采样 L1 缺口的 SC 响应真值（字段 schema + 脱敏样本）

脱敏：仅对解码后的 data 做 key-denylist + token 长串打码；enum/hex_head 等元数据不扫描。
用法：
  python tools/ops/decode_official_capture.py server/captures/official_20261115_0952.jsonl
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import sys
import json
import collections
import re

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = nc_bootstrap.SERVER
if SERVER not in sys.path:
    sys.path.insert(0, SERVER)

from nc_registry import REG  # noqa: E402
from google.protobuf import json_format  # noqa: E402

# ---------- 脱敏 ----------
SENSITIVE_KEYS = {
    "openid", "uid", "userid", "user_id", "token", "accesstoken", "access_token",
    "session", "sessionid", "session_id", "sign", "signkey", "key", "secret",
    "account", "name", "nickname", "playername", "deviceid", "device_id",
    "mac", "imei", "phone", "email", "qq", "wx", "wechat", "password", "pwd",
    "idcard", "id_card", "birth", "idnum", "cert", "auth", "thirdid", "open_id",
}
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{24,}$")


def scrub(node):
    """仅对 data 递归脱敏：denylist key + 长 token 字符串。"""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            kl = str(k).lower().replace("_", "").replace("-", "")
            if kl in SENSITIVE_KEYS:
                out[k] = "<REDACTED>"
            else:
                out[k] = scrub(v)
        return out
    if isinstance(node, list):
        return [scrub(x) for x in node]
    if isinstance(node, str):
        if len(node) >= 24 and _TOKEN_RE.match(node):
            return "<REDACTED_TOKEN>"
    return node


def safe_to_dict(msg):
    """版本无关地把 message 转 dict（仅已填充字段）。"""
    try:
        return json_format.MessageToDict(
            msg, preserving_proto_field_name=True,
            use_integers_for_enums=True)
    except TypeError:
        return json_format.MessageToDict(msg, preserving_proto_field_name=True)


def schema_of(cls):
    """从描述符枚举全部字段（版本无关，得到完整 schema）。"""
    out = []
    try:
        for f in cls.DESCRIPTOR.fields:
            label = ("repeated" if f.label == f.LABEL_REPEATED
                     else "optional" if f.label == f.LABEL_OPTIONAL else "required")
            out.append({"name": f.name, "num": f.number, "type": f.type,
                        "label": label,
                        "msg": f.message_type.name if f.message_type else None})
    except Exception:
        pass
    return out


# ---------- 帧解析 ----------
def parse_frames(path):
    up = collections.defaultdict(list)
    dn = collections.defaultdict(list)
    cs_count = collections.Counter()
    sc_count = collections.Counter()
    total = 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            hx = r.get("hex", "")
            if len(hx) < 24:
                continue
            b = bytes.fromhex(hx)
            tot = int.from_bytes(b[0:4], "big")
            cmd = int.from_bytes(b[4:8], "big")
            seq = int.from_bytes(b[8:12], "big")
            if tot < 12:
                continue
            body = b[12:12 + tot]
            d = r.get("dir", "")
            if d in ("up", "CS", "c2s"):
                up[cmd].append((seq, body))
                cs_count[cmd] += 1
            else:
                dn[cmd].append((seq, body))
                sc_count[cmd] += 1
            total += 1
    return up, dn, cs_count, sc_count, total


def decode_samples(store, max_per_cmd=3):
    out = {}
    for cmd, items in store.items():
        entry = REG.entry(cmd)
        enum = entry.get("enum_name") if entry else f"cmd_{cmd}"
        fq = REG.fq_of(cmd)
        cls = REG.msg_class(fq) if fq else None
        fields = schema_of(cls) if cls else []
        samples = []
        items_sorted = sorted(items, key=lambda x: len(x[1]), reverse=True)
        for seq, body in items_sorted[:max_per_cmd]:
            fq_got, msg = REG.decode(cmd, body)
            if msg is None:
                samples.append({"seq": seq, "decode": "FAIL", "bytes": len(body)})
            else:
                samples.append({"seq": seq, "bytes": len(body),
                                "data": scrub(safe_to_dict(msg))})
        out[cmd] = {"enum": enum, "fq": fq, "count": len(items),
                    "fields": fields, "samples": samples}
    return out


def main():
    if len(sys.argv) < 2:
        print("usage: decode_official_capture.py <capture.jsonl>")
        raise SystemExit(1)
    path = sys.argv[1]
    base = path.rsplit(".jsonl", 1)[0]
    print(f"[*] parsing {path} ...")
    up, dn, cs_count, sc_count, total = parse_frames(path)
    print(f"[*] frames={total}  distinct CS={len(up)}  distinct SC={len(dn)}")

    print("[*] decoding downlink SC (plaintext) ...")
    sc_dec = decode_samples(dn)
    print(f"[*] SC decoded: {len(sc_dec)} cmds")

    cs_meta = {}
    for cmd, c in cs_count.items():
        e = REG.entry(cmd)
        cs_meta[cmd] = {"enum": e.get("enum_name") if e else f"cmd_{cmd}",
                        "fq": REG.fq_of(cmd), "count": c}

    meta = {
        "source": os.path.basename(path),
        "total_frames": total,
        "distinct_cs": len(up),
        "distinct_sc": len(dn),
        "decoded_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "note": "SC 明文解码（字段 schema + 样本）；CS 为密文仅登记次数。敏感字段已脱敏。",
    }
    full = {"meta": meta, "sc": sc_dec, "cs": cs_meta}
    out_full = base + "_decoded.json"
    with open(out_full, "w", encoding="utf-8") as f:
        json.dump(full, f, ensure_ascii=False, indent=1)
    print(f"[*] wrote {out_full}  ({os.path.getsize(out_full)//1024} KB)")

    # 聚焦缺口真值
    import subprocess
    try:
        audit = json.loads(subprocess.check_output(
            ["python3", os.path.join(SERVER, "..", "tools", "ops", "feature_audit.py"), "--json"],
            stderr=subprocess.DEVNULL))
        L1 = set(r["cs"] for r in audit["rows"] if r.get("level") == "L1")
    except Exception:
        L1 = set()
    sampled = sorted(c for c in L1 if c in cs_count or (c + 1) in sc_count)
    gap_truth = {
        "meta": {**meta, "l1_total": len(L1), "sampled": len(sampled),
                 "unsampled": len(L1) - len(sampled)},
        "sampled_gaps": {},
    }
    for c in sampled:
        sc_cmd = c + 1
        rec = {
            "cs_enum": REG.entry(c).get("enum_name") if REG.entry(c) else f"cmd_{c}",
            "sc_cmd": sc_cmd,
            "sc_enum": REG.entry(sc_cmd).get("enum_name") if REG.entry(sc_cmd) else f"cmd_{sc_cmd}",
            "sc_fq": REG.fq_of(sc_cmd),
            "cs_seen": c in cs_count,
            "sc_seen": sc_cmd in sc_count,
            "sc_count": sc_count.get(sc_cmd, 0),
        }
        if sc_cmd in sc_dec:
            s = sc_dec[sc_cmd]
            rec["sc_fields"] = s["fields"]
            rec["sc_samples"] = s["samples"]
            rec["sc_decode_fail"] = any(x.get("decode") == "FAIL" for x in s["samples"])
        gap_truth["sampled_gaps"][str(c)] = rec
    out_gap = base + "_gap_truth.json"
    with open(out_gap, "w", encoding="utf-8") as f:
        json.dump(gap_truth, f, ensure_ascii=False, indent=1)
    print(f"[*] wrote {out_gap}  ({os.path.getsize(out_gap)//1024} KB)  sampled={len(sampled)}")


if __name__ == "__main__":
    main()
