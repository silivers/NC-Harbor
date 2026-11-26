#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P3 · 读类 handler（PlayerState 驱动，回放-free 服务端骨架）。

设计：从已固化的 `sections.json` 取该 cmd 的结构化分片，用真实 proto 重新编码成回包。
sections.json 由离线工具 player_state.py 基于录制语料构建（本分支语料已移除，
若无 sections.json，P3 自动降级为 proto 空消息兜底，服务端仍可运行）。

安全边界（很重要）：
  - 只接管 sections 里有分片的 cmd；没有分片的走 proto 空消息兜底。
  - 分页消息按 sections 中记录的帧序**全部**回，
    否则客户端收不齐会 12 秒超时断连（PITFALLS A4）。
  - 时间敏感字段仍走 `refresh_time_patch`（如 SC_Login 的 role.timestamp）。
  - 可用 config.json 的 `state_first` 关闭，整体回退到 proto 空消息兜底。
"""
import os
import sys
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG                          # noqa: E402
from player_state import (SECTIONS_PATH, encode_section)  # noqa: E402
from nc_handlers import refresh_time_patch           # noqa: E402
from nc_time_patch import load_time_base             # noqa: E402


class StateReplier:
    """按 cmd 从 PlayerState 分片编码回包。"""

    def __init__(self, path=None, live=None):
        # 多账号加固（2026-11-24）：运行期必须由 Dispatcher 传当前账号的
        # sections_path。缺参时不再静默落到 default 账号——那会让「读类应答」
        # 在切号后仍返回 default 的冻结快照（串档）。这里显式解析到 default
        # 并打告警：离线自检（read_handlers.main）仍可用，但生产漏传会可见。
        if not path:
            import sys as _sys
            print("[!] StateReplier 未传 sections_path，回落到全局 default 基线"
                  "（运行期应传当前账号 path，否则会串档）", file=_sys.stderr)
            path = SECTIONS_PATH
        self.path = path
        self.sections = {}
        self.hits = {}
        self.loaded = False
        # 实时状态覆盖层（关卡进度 / 背包 / 密钥）。
        # 必须在这里（而不是只在 Dispatcher._apply_patches）也过一次：
        # 按需读类（_state_reply）不走 _emit，字节直接从本函数返回给 nc_server，
        # 不过这一层就会「登录时带进度、点开关卡列表又变回静态分片」。
        self.live = live

    def load(self, rebuild=False):
        if os.path.exists(self.path) and not rebuild:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.sections = json.load(f)
                self.loaded = bool(self.sections)
                return self.loaded
            except Exception as e:
                print(f"[!] sections 读取失败: {e}")
        # 本分支已删除全部录制语料，无法再从 corpus 重建分片。
        # 若 sections.json 缺失，P3 状态应答自动降级为 proto 空消息兜底。
        print("[!] 未找到 sections.json，P3 状态应答降级为 proto 空消息兜底")
        self.sections = {}
        self.loaded = False
        return False

    def has(self, sc_cmd):
        return str(sc_cmd) in self.sections

    def reply(self, sc_cmd):
        """返回 [(sc_cmd, bytes), ...]，无分片返回 None（交给 proto 空消息兜底）。"""
        sec = self.sections.get(str(sc_cmd))
        if not sec:
            return None
        # 喂入本账号 diffTime 基数（createTm）：33702 的 lifeCat=2/3 帧要按它补偿 endTm。
        load_time_base(self.sections)
        fq = sec.get("fq")
        out = []
        for fr in sec.get("frames", []):
            b = encode_section(fq, fr)
            if b is None:
                return None                       # 编码失败 → 整条走兜底
            try:
                p = refresh_time_patch(sc_cmd, b)
                if p is not None:
                    b = p
            except Exception:
                pass
            if self.live is not None:
                try:
                    q = self.live.patch(sc_cmd, b)
                    if q is not None:
                        b = q
                except Exception as e:
                    print(f"[!] live_state 覆盖异常（{sc_cmd}）: {e}")
            out.append((sc_cmd, b))
        if not out:
            return None
        self.hits[sc_cmd] = self.hits.get(sc_cmd, 0) + 1
        return out

    def report(self):
        n = sum(self.hits.values())
        top = sorted(self.hits.items(), key=lambda x: -x[1])[:6]
        s = " | ".join(f"{REG.entry(c).get('enum_name', c) if REG.entry(c) else c}"
                       f"×{v}" for c, v in top)
        return f"状态应答 {n} 次（{len(self.hits)} 个 cmd）: {s}"


def main():
    """自检：对语料里每个有分片的 cmd 编码一遍，确认字节可解析。"""
    r = StateReplier()
    if not r.load():
        print("[!] 无 sections，先跑 player_state.py 构建基线")
        return 1
    print(f"[*] 分片 {len(r.sections)} 个 SC")
    ok = bad = 0
    for k, sec in sorted(r.sections.items(), key=lambda x: int(x[0])):
        sc = int(k)
        res = r.reply(sc)
        if res is None:
            print(f"  {k:>6} 编码失败")
            bad += 1
            continue
        n = len(res)
        total = sum(len(b) for _, b in res)
        # 回读验证
        cls = REG.msg_class(sec["fq"])
        good = True
        for _c, b in res:
            try:
                m = cls(); m.ParseFromString(b)
            except Exception:
                good = False
        e = REG.entry(sc) or {}
        flag = "" if good else "  <-- 回读失败"
        print(f"  {k:>6} {e.get('enum_name', '?')[:34]:<34} "
              f"{n} 帧 {total:>7}B {'OK' if good else 'BAD'}{flag}")
        ok += 1 if good else 0
        bad += 0 if good else 1
    print(f"\n[*] 可编码并回读成功 {ok}/{ok + bad}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
