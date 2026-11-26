#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
协议注册表：cmd_id <-> protobuf 消息类型。

复用 server/proto_pool.py（按消息构建专属 DescriptorPool）与
server/data/cmdmap.json（1159 条命令号映射）。两者都随仓库入库，
运行时**不依赖 analysis/ 解包目录**（该目录 0 入库，见 config_tables.py）。

职责：
  - cmd_id  -> 消息类（请求方向 CS_、响应方向 SC_）
  - 根据 CS_ 命令自动配对 SC_ 命令（cmdmap 内建 paired_sc，另加命名回退）
  - 惰性加载 + 缓存（proto_pool 每个消息都要建池，首次较慢）
"""
import os
import json

HERE = os.path.dirname(os.path.abspath(__file__))

from proto_pool import get_message_prototype  # noqa: E402
from google.protobuf import json_format  # noqa: E402

CMDMAP_PATH = os.path.join(HERE, "data", "cmdmap.json")


class Registry:
    def __init__(self, cmdmap_path=CMDMAP_PATH):
        with open(cmdmap_path, "r", encoding="utf-8") as f:
            m = json.load(f)
        self.meta = m.get("meta", {})
        self.by_id = {}          # cmd_id -> entry
        self.by_fq = {}          # fq_type -> cmd_id
        for e in m.get("commands_main", []) + m.get("commands_fight", []):
            cid = e["cmd_id"]
            self.by_id[cid] = e
            if e.get("fq_type"):
                self.by_fq.setdefault(e["fq_type"], cid)
        self._cls_cache = {}
        self._cls_fail = {}

    # ---------- 查询 ----------
    def entry(self, cmd_id):
        return self.by_id.get(cmd_id)

    def fq_of(self, cmd_id):
        e = self.by_id.get(cmd_id)
        return e.get("fq_type") if e else None

    def cmd_of_fq(self, fq):
        return self.by_fq.get(fq)

    def msg_class(self, fq):
        """返回消息类；失败返回 None 并缓存失败原因。"""
        if fq in self._cls_cache:
            return self._cls_cache[fq]
        if fq in self._cls_fail:
            return None
        try:
            cls = get_message_prototype(fq)
            self._cls_cache[fq] = cls
            return cls
        except Exception as ex:
            self._cls_fail[fq] = str(ex)[:160]
            return None

    def msg_class_by_cmd(self, cmd_id):
        fq = self.fq_of(cmd_id)
        return self.msg_class(fq) if fq else None

    def fail_reason(self, fq):
        return self._cls_fail.get(fq)

    # ---------- 配对：CS -> SC ----------
    def pair_sc(self, cmd_id):
        """给定客户端请求 cmd_id，返回应当回复的 SC cmd_id（找不到返回 None）。"""
        e = self.by_id.get(cmd_id)
        if not e:
            return None
        # 1) cmdmap 内建配对
        p = e.get("paired_sc")
        if isinstance(p, list) and p:
            p = p[0]
        if isinstance(p, int):
            return p
        # 2) 命名回退：CS_X -> SC_X
        base = e.get("base") or e.get("proto_type") or ""
        if base.startswith("CS_"):
            cand = "SC_" + base[3:]
            cid = self.by_fq.get("proto_csmsg." + cand)
            if cid:
                return cid
            # 在 commands 里按 enum 名找
            for c, ee in self.by_id.items():
                if (ee.get("base") or "") == cand:
                    return c
        # 3) +1 回退（CS_=奇数/小、SC_=+1，如 10001/10002）
        if cmd_id + 1 in self.by_id:
            nxt = self.by_id[cmd_id + 1]
            if (nxt.get("direction") or "") == "SC":
                return cmd_id + 1
        return None

    # ---------- 序列化辅助 ----------
    def decode(self, cmd_id, payload):
        """payload(bytes) -> (fq_name, message) 或 (fq_name, None) 表示无法解析。"""
        fq = self.fq_of(cmd_id)
        cls = self.msg_class(fq) if fq else None
        if cls is None:
            return fq, None
        try:
            msg = cls()
            msg.ParseFromString(payload)
            return fq, msg
        except Exception:
            return fq, None

    def encode(self, cmd_id, obj):
        """obj 可为 message 实例 / dict / bytes。返回 (fq_name, bytes) 或 (fq, None)。"""
        fq = self.fq_of(cmd_id)
        cls = self.msg_class(fq) if fq else None
        if cls is None:
            return fq, None
        try:
            if isinstance(obj, bytes):
                return fq, obj
            msg = cls()
            if isinstance(obj, dict):
                json_format.ParseDict(obj, msg, ignore_unknown_fields=True)
            else:
                msg.CopyFrom(obj)
            return fq, msg.SerializeToString()
        except Exception:
            return fq, None

    def empty_payload(self, cmd_id):
        """返回一个全默认字段的空消息序列化结果（stub 兜底响应）。"""
        fq = self.fq_of(cmd_id)
        cls = self.msg_class(fq) if fq else None
        if cls is None:
            return None
        try:
            return cls().SerializeToString()
        except Exception:
            return None

    def template_json(self, cmd_id, including_default=True):
        """生成该响应的 JSON 模板（供 responses/*.json 填写）。"""
        fq = self.fq_of(cmd_id)
        cls = self.msg_class(fq) if fq else None
        if cls is None:
            return None
        from google.protobuf import json_format
        return json_format.MessageToDict(
            cls(), including_default_value_fields=including_default,
            preserving_proto_field_name=True)


REG = Registry()


if __name__ == "__main__":
    print(f"[*] cmdmap: {len(REG.by_id)} commands, {len(REG.by_fq)} fq types")
    print(f"[*] meta: {REG.meta}")
    keys = ["proto_csmsg.SC_Login", "proto_csmsg.SC_SyncUserData",
            "proto_csmsg.SC_MainInterface_Detail"]
    for k in keys:
        cid = REG.cmd_of_fq(k)
        cls = REG.msg_class(k)
        print(f"    {k:42s} cmd={cid} class={'OK' if cls else 'FAIL'}")
    # 配对抽查
    for cs_name in ["CS_Login", "CS_PING", "CS_MAININTERFACE_Detail"]:
        cid = REG.cmd_of_fq("proto_csmsg." + cs_name)
        print(f"    pair {cs_name}({cid}) -> SC cmd {REG.pair_sc(cid)}")
