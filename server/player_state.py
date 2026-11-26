#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P2 · PlayerState —— 结构化玩家状态模型 + 基线加载器。

与 `nc_state.PlayerState` 的区别（别混用）：
  - `nc_state.PlayerState`：**配置表驱动**的「全解锁数据源」（gen_unlock_data 产出），
    用来往存档里**补**角色/皮肤/剧情，是"补丁原料"。
  - 本文件 `PlayerStateModel`：从 `SC_SyncUserData`(10005) 字节解析出的结构化
    玩家状态，是 P3/P4 handler 的**数据源**。运行时优先读取已固化的
    sections.json / player_state.json；下方 `from_corpus_file`/`build_baseline`
    等为离线构建工具，依赖录制语料（本分支已移除），仅作参考。

数据流向（运行时）：
    固化的 SC_SyncUserData 字节 / sections.json
        -> (UnlockInjector 全解锁注入)
        -> ParseFromString -> json dict
        -> state/player_state.json          （持久化，改动落盘）
        -> P3 读类 handler 从 dict 取数 -> json_format.ParseDict -> SC 回包

设计要点：
  1. 基线必须取**注入后**的状态，否则全解锁成果在 P3 阶段会丢失
     （原始基线只有 55 角色 / 33 皮肤，注入后 93 / 538）。
  2. dict 里的 map key 是字符串（JSON 限制），取值时按需转 int。
  3. protobuf map 序列化顺序不稳定（见 proto_roundtrip.py 说明），
     所以**不要**要求字节级一致，只保证语义等价。
"""
import os
import sys
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG                          # noqa: E402
from google.protobuf import json_format              # noqa: E402

# 多账号：默认落点指向 default 账号目录（与 account_store 迁移布局一致）。
# 运行时服务端会按「当前激活账号」显式覆盖；这里只是隐含用法的兜底落点。
DEFAULT_ACCOUNT_DIR = os.path.join(HERE, "state", "saves", "default")
STATE_PATH = os.path.join(DEFAULT_ACCOUNT_DIR, "player_state.json")
SECTIONS_PATH = os.path.join(DEFAULT_ACCOUNT_DIR, "sections.json")
SYNC_CMD = 10005                 # SC_SyncUserData
SYNC_FQ = "proto_csmsg.SC_SyncUserData"
# Go 版 ncofflined 迁移过来的补充语料（12 个购买/消费类 SC，含 30012）
GO_CORPUS = os.path.join(HERE, "real_down_go.json")
ACT_CMD = 33702                  # SC_ACTIVITY_Detail


def encode_section(fq, d):
    """把一个 json 分片编码成 protobuf 字节。"""
    cls = REG.msg_class(fq)
    if cls is None:
        return None
    m = cls()
    try:
        json_format.ParseDict(d, m, ignore_unknown_fields=True)
    except Exception as e:
        print(f"[!] 分片编码失败 {fq}: {e}")
        return None
    return m.SerializeToString()


def load_sections(corpus="real_down_full.json"):
    """把语料里**所有**下行帧解析成 json 分片：{sc_cmd: {fq, frames:[json,...]}}。

    P3 用它替代"贴字节回放"：handler 从分片 json 重新编码回包，
    而不是把录制字节原样吐出去。语义等价（见 proto_roundtrip.py），
    但这样才是真正的「按状态模型应答」，后续可逐块升级成强类型。

    ⚠️ 必须保留**全部帧的顺序**：SC_ATH_DetailBatch / SC_MAIL_Detail_Batch
    是分页下发，只回一帧客户端会收不齐 → 12 秒超时断连（PITFALLS A4）。
    """
    p = os.path.join(HERE, corpus)
    if not os.path.isfile(p):
        raise FileNotFoundError(
            f"语料文件缺失: {p}（本分支已移除录制语料；离线构建工具需自备）")
    with open(p, "r", encoding="utf-8") as f:
        j = json.load(f)
    out = {}
    items = j.items() if isinstance(j, dict) else enumerate(j)
    for _k, rec in items:
        if not isinstance(rec, dict) or not rec.get("bytes"):
            continue
        cmd = rec.get("cmd")
        fq = rec.get("name") or REG.fq_of(cmd)
        if not fq:
            continue
        cls = REG.msg_class(fq)
        if cls is None:
            continue
        try:
            m = cls()
            m.ParseFromString(bytes.fromhex(rec["bytes"]))
            d = json_format.MessageToDict(m, preserving_proto_field_name=True)
        except Exception:
            continue
        out.setdefault(str(cmd), {"fq": fq, "frames": []})["frames"].append(d)
    return out


class PlayerStateModel:
    """结构化玩家状态：解析 → 读写 → 持久化 → 重新编码。"""

    def __init__(self, data=None, path=STATE_PATH):
        self.path = path
        self.data = data or {}

    # ------------------------------------------------------------ 构建
    @classmethod
    def from_bytes(cls, sync_bytes, injector=None):
        """从 SC_SyncUserData 字节构建（可选先过全解锁注入器）。"""
        if injector is not None:
            try:
                patched = injector.patch(SYNC_CMD, sync_bytes)
                if patched:
                    sync_bytes = patched
            except Exception as e:
                print(f"[!] PlayerState 注入失败，沿用原始字节: {e}")
        m = REG.msg_class(SYNC_FQ)()
        m.ParseFromString(sync_bytes)
        d = json_format.MessageToDict(m, preserving_proto_field_name=True)
        return cls(d)

    @classmethod
    def from_corpus_file(cls, corpus="real_down_full.json", injector=None):
        p = os.path.join(HERE, corpus)
        if not os.path.isfile(p):
            raise FileNotFoundError(
                f"语料文件缺失: {p}（本分支已移除录制语料；离线构建工具需自备）")
        with open(p, "r", encoding="utf-8") as f:
            j = json.load(f)
        rec = j.get(str(SYNC_CMD)) or j.get(SYNC_CMD)
        if not rec:
            raise KeyError(f"{corpus} 里没有 cmd={SYNC_CMD}")
        return cls.from_bytes(bytes.fromhex(rec["bytes"]), injector)

    @classmethod
    def load(cls, path=STATE_PATH):
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f), path)

    def save(self, path=None):
        path = path or self.path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        return path

    # ------------------------------------------------------------ 区块
    def _sec(self, *path, default=None):
        cur = self.data
        for k in path:
            if not isinstance(cur, dict):
                return default if default is not None else {}
            cur = cur.get(k)
            if cur is None:
                return default if default is not None else {}
        return cur

    @property
    def hero_group(self):
        return self._sec("heroGroup")

    @property
    def heroes(self):
        return self._sec("heroGroup", "hero")

    @property
    def skins(self):
        return self._sec("heroGroup", "heroSkin")

    @property
    def avg(self):
        return self._sec("avg", "data")

    @property
    def functions(self):
        return self._sec("function", "data")

    @property
    def resource(self):
        return self._sec("resource")

    @property
    def user_brief(self):
        return self._sec("userBrief")

    @property
    def quest(self):
        return self._sec("quest")

    # ------------------------------------------------------------ 读写
    def get_hero(self, hid):
        return self.heroes.get(str(hid))

    def set_hero_field(self, hid, *path, value):
        """例：set_hero_field(1090, 'basic', 'skinId', value=309002)"""
        node = self.heroes.setdefault(str(hid), {})
        for k in path[:-1]:
            node = node.setdefault(k, {})
        node[path[-1]] = value
        return True

    def get_hero_skin(self, hid):
        return (self.get_hero(hid) or {}).get("basic", {}).get("skinId")

    def set_hero_skin(self, hid, sid):
        self.set_hero_field(hid, "basic", "skinId", value=int(sid))
        us = self.skins.setdefault(str(hid), {"heroId": int(hid),
                                              "unlockSkin": {}})
        us.setdefault("heroId", int(hid))
        us.setdefault("unlockSkin", {})[str(sid)] = True
        return True

    def mark_avg_read(self, avg_id):
        d = self.data.setdefault("avg", {}).setdefault("data", {})
        d[str(avg_id)] = True

    def is_avg_read(self, avg_id):
        return bool(self.avg.get(str(avg_id)))

    def is_function_unlocked(self, fid):
        return bool(self.functions.get(str(fid)))

    # ------------------------------------------------------------ 统计
    def stats(self):
        skin_n = sum(len(v.get("unlockSkin", {}) or {}) for v in self.skins.values())
        ub = self.user_brief or {}
        avatar = ub.get("avatar", {}) or {}
        return {
            "hero": len(self.heroes),
            "skin_group": len(self.skins),
            "skin": skin_n,
            "avg": len(self.avg),
            "function": len(self.functions),
            "player_lv": (avatar.get("biref", {}) or {}).get("lv"),
            "mainline": len(self._sec("quest", "mainLineQuest")),
        }

    def summary(self):
        s = self.stats()
        return ("hero %(hero)d | skin %(skin)d (%(skin_group)d 组) | "
                "avg %(avg)d | function %(function)d | lv %(player_lv)s | "
                "mainline %(mainline)d" % s)

    # ------------------------------------------------------------ 编码
    def to_bytes(self, fq=SYNC_FQ):
        """把 dict 重新编码成 SC_SyncUserData 字节（P3 用）。"""
        cls = REG.msg_class(fq)
        m = cls()
        json_format.ParseDict(self.data, m, ignore_unknown_fields=True)
        return m.SerializeToString()

    def section_bytes(self, sc_cmd, sc_fq):
        """取某个 SC 消息的**子结构**编码（暂未启用，预留给 P3 分片回包）。"""
        raise NotImplementedError


def build_baseline(corpus="real_down_full.json", save=True, out_dir=None):
    """构建并落盘基线。带全解锁注入（与线上 stub 口径一致）。

    out_dir：多账号专用落点（账号目录）。为 None 时写入默认 default 账号目录。
    """
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        state_path = os.path.join(out_dir, "player_state.json")
        sections_path = os.path.join(out_dir, "sections.json")
    else:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        state_path, sections_path = STATE_PATH, SECTIONS_PATH
    try:
        from unlock_inject import UnlockInjector
        inj = UnlockInjector()
    except Exception as e:
        print(f"[!] UnlockInjector 不可用（将用未注入语料）: {e}")
        inj = None
    ps = PlayerStateModel.from_corpus_file(corpus, inj)
    if save:
        ps.save(state_path)
        # `real_down_multi.json` 保留分页（ATH_DetailBatch 等多帧），优先用它；
        # 缺的 cmd 再从 `real_down_full.json` 补，最后补 Go 版迁移的
        # `real_down_go.json`（12 个购买/消费类 SC，含 30012 资源同步）。
        secs = load_sections("real_down_multi.json")
        for name in (corpus, GO_CORPUS):
            if not os.path.exists(name):
                continue
            added = 0
            for k, v in load_sections(name).items():
                if k not in secs:
                    secs[k] = v
                    added += 1
            if added:
                print(f"[*] 分片补充 {name}: +{added} 个 SC")
        # SyncUserData 分片必须替换为**注入后**的状态，否则 P3 会把全解锁丢掉
        secs[str(SYNC_CMD)] = {"fq": SYNC_FQ, "frames": [ps.data]}
        with open(sections_path, "w", encoding="utf-8") as f:
            json.dump(secs, f, ensure_ascii=False)
        print(f"[*] 分片基线 {len(secs)} 个 SC -> {sections_path}")
    return ps


if __name__ == "__main__":
    import sys
    out_dir = None
    if "--account" in sys.argv:
        i = sys.argv.index("--account")
        ref = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
        from account_store import resolve as _resolve
        out_dir = _resolve(ref).paths.root
    ps = build_baseline(out_dir=out_dir)
    print("[*] PlayerState 基线已构建")
    print("    " + ps.summary())
    print(f"    -> {ps.path}")
    b = ps.to_bytes()
    print(f"[*] 重新编码 SC_SyncUserData: {len(b)}B")
    ps2 = PlayerStateModel.from_bytes(b)
    print(f"[*] 编码后重新解析: {ps2.summary()}")
    print(f"[*] 往返语义一致: {ps2.data == ps.data}")
