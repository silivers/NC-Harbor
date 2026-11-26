#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TCP 帧编解码层（可配置 + 自动探测）。

⚠️ 现状（诚实说明）：
帧格式定义在客户端 C# 层（`CS.NetMsgData:Encode()` / `CS.NetworkManager:SendTcpMsg()`）。
该层代码位于 `Assembly-CSharp.dll.bytes`（HybridCLR 热更 DLL），**已确认被加密**
（无 PE 头、8.6MB 高熵数据），ILSpy 无法加载；IL2CPP 侧又有 GP6 壳。
因此**帧格式尚未从静态分析确定**，本模块采取两条腿走路：

  1) `frame_format.json` 描述式配置 —— 拿到真实样本后填一次即可，无需改代码。
  2) `sniff()` 自动探测 —— 对录制到的首包字节，穷举常见布局并打分，给出候选。

支持的类型字符串：u8/u16/u32/u64/i32/i64，前缀 endian 由 format.endian 决定。
"""
import json
import os
import struct

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "frame_format.json")


# ---------------------------------------------------------------- 上行加密
# 2026-10-10 破解。算法：逐字节循环移位 + 8 字节循环密钥 XOR
#
#     ct[i] = rotl(pt[i], (i % 7) + 1) XOR MSGKEY[i % 8]
#     pt[i] = rotr(ct[i] XOR MSGKEY[i % 8], (i % 7) + 1)
#
# 特性：与 cmd / seq / 会话 / 长度全部无关，逐字节独立、无扩散。
# 取证方法：Lua 探针用 CS_CHAT_Message(34606) 的 text 字段发可控明文，
#           stub 落盘密文做已知明文攻击 → 单字节差分 → 固定值双帧浮现 MsgKey。
MSGKEY = bytes.fromhex("29fd0138343eb02a")


def rotl(b, r):
    r &= 7
    return ((b << r) | (b >> (8 - r))) & 0xFF


def rotr(b, r):
    r &= 7
    return ((b >> r) | (b << (8 - r))) & 0xFF


def decrypt_up(ct):
    """上行密文 -> protobuf 明文。"""
    return bytes(rotr(ct[i] ^ MSGKEY[i % 8], (i % 7) + 1)
                 for i in range(len(ct)))


def encrypt_up(pt):
    """protobuf 明文 -> 上行密文（构造测试帧用）。"""
    return bytes(rotl(pt[i], (i % 7) + 1) ^ MSGKEY[i % 8]
                 for i in range(len(pt)))


def looks_like_proto(b):
    """粗判是否是合法 protobuf 顶层 tag（field != 0 且 wiretype <= 5）。"""
    if not b:
        return True                       # 空包合法
    t = b[0]
    return t != 0 and (t & 0x07) <= 5


def proto_wire_ok(buf):
    """不依赖 proto 定义的完整 wire 合法性走查（varint / 长度 / 定长字段）。

    比 looks_like_proto 强得多：后者只看第一个字节，密文二次解密后的乱码
    很容易「看着像 proto」就被当成明文交给 handler。
    """
    i, n = 0, len(buf)
    while i < n:
        tag, shift = 0, 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        else:
            return False
        if tag == 0 or (tag >> 3) == 0:
            return False
        wt = tag & 7
        if wt == 0:                        # varint
            while i < n:
                if not (buf[i] & 0x80):
                    i += 1
                    break
                i += 1
            else:
                return False
        elif wt == 1:
            i += 8
        elif wt == 2:                      # length-delimited
            ln, shift = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            else:
                return False
            i += ln
            if i > n:
                return False
        elif wt == 5:
            i += 4
        else:                              # group / 未知 wiretype
            return False
        if i > n:
            return False
    return i == n


def _clean_parse(buf, msg_class):
    """原字节能否作为该命令的**干净明文**（无未知字段、非空）。

    为什么光靠 proto_wire_ok 不够（2026-11-14 真机实测 29019）：
      CS_Fairy_FastUpgradeKeep 的密文是 `39fe0530242eb92804`，首字节 0x39 =
      field7/wiretype1，后面恰好剩 8 字节 → 整体是一条**合法的 64 位定长字段**，
      proto_wire_ok 判定为明文放过。handler 于是拿到密文，`_uid_of` 解析不出
      uid（uids=[]），回了 `syncUpdateDiff{flag[53], fairy:{}}` 空子消息，
      客户端 HandleDiff 拿不到任何数据。
    加入 schema 维度后：field7 不在该消息里，会被 protobuf 收进
    UnknownFields，据此可识别「这不是明文」。
    """
    if msg_class is None:
        return None
    try:
        m = msg_class()
        m.ParseFromString(buf)
    except Exception:
        return False
    try:
        if m.UnknownFields():
            return False
    except Exception:
        pass
    try:
        if not m.ListFields() and len(buf) > 0:
            return False
    except Exception:
        pass
    return True


def decode_up(payload, msg_class=None):
    """上行解码（返回 (明文字节, 是否发生解密)）。

    P0 解密公式通吃全部 cmd，但**不是每一帧都是密文**：
      * 真机 / 官服上行业务帧 → 密文，需 decrypt_up；
      * 本地自测 / 工具直连发出的帧 → **本身就是明文 protobuf**。
    旧版只看解密结果的首字节（looks_like_proto），会把明文帧也解一遍，
    得到「首字节碰巧合法」的乱码，handler 于是读不到 pool/dungeonId 等字段
    而静默回落默认值（2026-11-08 全量核验在 upcap.jsonl 里抓到 20 帧）。

    现在先做完整 wire 走查：原始字节已是合法 protobuf 就原样放过，
    否则才解密；解密结果用完整走查 + 旧的粗判做兼容回退。

    :param msg_class: 该 cmd 对应的 protobuf 消息类（REG.msg_class_by_cmd）。
        传入时按 schema 判定明文/密文，能挡住「短密文偶然通过 wire 走查」
        （29019 前车之鉴）；传 None 时退回纯 wire 启发式。
    """
    if not payload:
        return payload, False

    if msg_class is not None:
        if _clean_parse(payload, msg_class):
            return payload, False          # 已是明文，禁止二次解密
        pt = decrypt_up(payload)
        if _clean_parse(pt, msg_class):
            return pt, True
        # 两边都不干净（客户端带新版字段的明文帧会走到这里）：
        # 保持「宁可不解密」的旧行为，避免把真明文解成乱码。
        if proto_wire_ok(payload):
            return payload, False
        if proto_wire_ok(pt) or looks_like_proto(pt):
            return pt, True
        return payload, False

    if proto_wire_ok(payload):
        return payload, False              # 已是明文，禁止二次解密
    pt = decrypt_up(payload)
    if proto_wire_ok(pt) or looks_like_proto(pt):
        return pt, True
    return payload, False

_TYPE = {
    "u8": (1, "B"), "u16": (2, "H"), "u32": (4, "I"),
    "u64": (8, "Q"), "i32": (4, "i"), "i64": (8, "q"),
}


class FrameFormat:
    """一帧的布局描述。payload = 帧体去掉头部后的 protobuf 字节。"""

    def __init__(self, d):
        self.endian = d.get("endian", "<")
        self.header_size = int(d.get("header_size", 8))
        self.len_off = int(d.get("len_off", 0))
        self.len_type = d.get("len_type", "u32")
        self.len_includes_header = bool(d.get("len_includes_header", True))
        self.cmd_off = int(d.get("cmd_off", 4))
        self.cmd_type = d.get("cmd_type", "u16")
        self.seq_off = d.get("seq_off")            # None = 无序列号字段
        self.seq_type = d.get("seq_type", "u16")
        self.magic = d.get("magic")                # 可选：帧起始魔数 bytes(hex)
        self.xor_key = d.get("xor_key")            # 可选：整帧 XOR 字节 (int)
        self.body_off = int(d.get("body_off", d.get("header_size", 8)))
        self.name = d.get("name", "custom")

    # ---------- 解 ----------
    def _unpack(self, t, buf, off):
        size, code = _TYPE[t]
        if off + size > len(buf):
            return None
        return struct.unpack_from(self.endian + code, buf, off)[0]

    def frame_len(self, buf):
        """从缓冲区头部解析本帧总长度。返回 None 表示信息不足。"""
        if self.len_type is None:
            return None
        n = self._unpack(self.len_type, buf, self.len_off)
        if n is None:
            return None
        if not self.len_includes_header:
            n += self.header_size
        return n

    def parse(self, frame):
        """整帧 -> (cmd_id, seq, payload_bytes)。"""
        b = bytearray(frame)
        if self.xor_key:
            b = bytearray(c ^ self.xor_key for c in b)
            b = bytes(b)
        cmd = self._unpack(self.cmd_type, b, self.cmd_off)
        seq = None
        if self.seq_off is not None:
            seq = self._unpack(self.seq_type, b, self.seq_off)
        payload = bytes(b[self.body_off:])
        return cmd, seq, payload

    # ---------- 编 ----------
    def build(self, cmd_id, payload, seq=0):
        """(cmd_id, payload) -> 整帧字节。"""
        hdr = bytearray(max(self.header_size, self.cmd_off + 8, self.body_off))
        if self.magic:
            mg = bytes.fromhex(self.magic)
            hdr[0:len(mg)] = mg
        size, code = _TYPE[self.cmd_type]
        struct.pack_into(self.endian + code, hdr, self.cmd_off, cmd_id)
        if self.seq_off is not None:
            size_s, code_s = _TYPE[self.seq_type]
            struct.pack_into(self.endian + code_s, hdr, self.seq_off, seq or 0)
        body = bytes(payload or b"")
        frame = bytes(hdr[:self.body_off]) + body
        if self.len_type:
            total = len(frame)
            if not self.len_includes_header:
                total = len(body)
            size_l, code_l = _TYPE[self.len_type]
            ba = bytearray(frame)
            struct.pack_into(self.endian + code_l, ba, self.len_off, total)
            frame = bytes(ba)
        if self.xor_key:
            frame = bytes(c ^ self.xor_key for c in frame)
        return frame

    def to_dict(self):
        return {k: getattr(self, k) for k in (
            "name", "endian", "header_size", "len_off", "len_type",
            "len_includes_header", "cmd_off", "cmd_type", "seq_off",
            "seq_type", "magic", "xor_key", "body_off")}


# ---------------------------------------------------------------- 候选布局
def builtin_formats():
    """常见 Unity/手游 TCP 帧布局候选（用于自动探测）。"""
    out = []
    for endian in ("<", ">"):
        tag = "LE" if endian == "<" else "BE"
        # A: [u32 len(inc hdr)][u16 cmd][u16 seq]
        out.append(FrameFormat({"name": f"A_len32_cmd16_seq16_{tag}", "endian": endian,
                                "header_size": 8, "len_off": 0, "len_type": "u32",
                                "len_includes_header": True, "cmd_off": 4,
                                "cmd_type": "u16", "seq_off": 6, "seq_type": "u16",
                                "body_off": 8}))
        # B: [u32 len(inc hdr)][u32 cmd]
        out.append(FrameFormat({"name": f"B_len32_cmd32_{tag}", "endian": endian,
                                "header_size": 8, "len_off": 0, "len_type": "u32",
                                "len_includes_header": True, "cmd_off": 4,
                                "cmd_type": "u32", "seq_off": None, "body_off": 8}))
        # C: [u32 len(body only)][u16 cmd]
        out.append(FrameFormat({"name": f"C_len32body_cmd16_{tag}", "endian": endian,
                                "header_size": 6, "len_off": 0, "len_type": "u32",
                                "len_includes_header": False, "cmd_off": 4,
                                "cmd_type": "u16", "seq_off": None, "body_off": 6}))
        # D: [u16 len(inc hdr)][u16 cmd]
        out.append(FrameFormat({"name": f"D_len16_cmd16_{tag}", "endian": endian,
                                "header_size": 4, "len_off": 0, "len_type": "u16",
                                "len_includes_header": True, "cmd_off": 2,
                                "cmd_type": "u16", "seq_off": None, "body_off": 4}))
        # E: [u32 len(inc hdr)][u16 cmd][u16 seq][u32 flag]
        out.append(FrameFormat({"name": f"E_len32_cmd16_seq16_flag32_{tag}", "endian": endian,
                                "header_size": 12, "len_off": 0, "len_type": "u32",
                                "len_includes_header": True, "cmd_off": 4,
                                "cmd_type": "u16", "seq_off": 6, "seq_type": "u16",
                                "body_off": 12}))
    return out


def load_format(path=CFG_PATH):
    """加载 frame_format.json；文件不存在/auto 时返回 None（由 sniff 决定）。"""
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    if isinstance(d, list):          # 多候选
        return [FrameFormat(x) for x in d]
    if d.get("mode") == "auto" or not d.get("name"):
        return None
    return FrameFormat(d)


def _score(fmt, buf, expect_cmds):
    """给一个候选布局对首包字节打分。expect_cmds: 可能的首个 cmd_id 集合。"""
    score = 0
    notes = []
    n = fmt.frame_len(buf)
    if n is not None:
        total = len(buf)
        if n == total:
            score += 40
            notes.append("len==frame")
        elif 0 < n <= total:
            score += 20
            notes.append(f"len({n})<=recv({total})")
        elif total < n <= total + 4096:
            score += 8
            notes.append("len slightly > recv (partial)")
        else:
            score -= 30
    else:
        score -= 10
    cmd = fmt._unpack(fmt.cmd_type, buf, fmt.cmd_off)
    if cmd is not None:
        if cmd in expect_cmds:
            score += 60
            notes.append(f"cmd={cmd} matches")
        elif 1 <= cmd <= 60000:
            score += 5
            notes.append(f"cmd={cmd} plausible")
        else:
            score -= 20
    payload = buf[fmt.body_off:]
    if payload:
        # protobuf 首字节 field tag 必须非 0，且 wire type 合法
        t = payload[0]
        if t != 0 and (t & 0x07) <= 5:
            score += 10
            notes.append("payload looks protobuf")
        else:
            score -= 5
    return score, notes


def sniff(buf, expect_cmds=(10001, 10101, 10015, 1), top=6):
    """对首包字节自动探测最可能的布局，返回 [(fmt, score, notes), ...] 降序。"""
    res = []
    for fmt in builtin_formats():
        s, notes = _score(fmt, buf, set(expect_cmds))
        res.append((fmt, s, notes))
    res.sort(key=lambda x: -x[1])
    return res[:top]


if __name__ == "__main__":
    import sys
    print(f"[*] builtin candidates: {len(builtin_formats())}")
    cur = load_format()
    print(f"[*] frame_format.json: {cur.to_dict()['name'] if cur else 'None (auto/sniff)'}")
    if len(sys.argv) > 1:
        raw = open(sys.argv[1], "rb").read()
        print(f"[*] sniffing {len(raw)} bytes from {sys.argv[1]}")
        for fmt, s, notes in sniff(raw):
            print(f"    {s:4d}  {fmt.name:32s} {notes}")
