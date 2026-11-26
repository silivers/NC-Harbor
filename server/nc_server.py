#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云图计划（国服）本地 stub 服务端 —— 离线单机化的「假服务器」。

目标：让客户端在**断网**状态下完成 启动 → 登录 → 大厅 → 养成 → 皮肤 → 剧情。
只实现单人内容所需的消息，不做联机 / 排行 / 抽卡经济。

运行模式（config.json -> mode）：
  stub     ★主线★ 回放-free 服务端骨架：登录编排 + 从本地存档(PlayerState)实时
           编码响应 + proto 空消息兜底 + 服务端独立 seq 计数器。离线单机可玩。
  record   只录制：把客户端发来的原始字节存到 captures/，用于确定帧格式

⚠️ 帧格式当前未确定（C# 层 Assembly-CSharp.dll.bytes 已加密，IL2CPP 带 GP6 壳）。
   frame_format.json 为 auto 时，服务端进入 record 语义：先录下握手字节，
   再用 `python nc_codec.py captures/xxx.bin` 自动探测布局，把结果写回配置。

用法:
  python nc_server.py                  # 按 config.json 启动
  python nc_server.py --mode record    # 强制录制模式
  python nc_server.py --port 6783
"""
import os
import sys
import json
import html as _html
import time
import socket
import threading
import datetime
import argparse
import re
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG          # noqa: E402
from nc_state import PlayerState     # noqa: E402
from nc_handlers import Dispatcher, hexdump, dispatcher_ref  # noqa: E402
from nc_codec import (load_format, sniff, decode_up)  # noqa: E402
from save_manager import SaveManager  # noqa: E402
from account_store import (AccountStore, ProfileRegistry,  # noqa: E402
                           resolve as resolve_account,
                           read_switch_state, _sync_active_config)
import traffic_logger as tlog     # noqa: E402  统一流量/协议/错误日志（供 Web 面板查看）

CFG_FILE = os.path.join(HERE, "config.json")
CAP_DIR = os.path.join(HERE, "captures")
LOG_DIR = os.path.join(HERE, "logs")
os.makedirs(CAP_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

# hexdump() 每行形如 "00000000  xx xx ...  ascii"，只留在 server.log，
# 不进统一 JSONL（内容大且 protocol 细节已在 tlog 的结构化 hex 字段里）。
_HEXDUMP_RE = re.compile(r"^[0-9a-fA-F]{8}\s\s")

# ---- P0 上行解密：已知明文攻击的采集端 ----
# 所有 payload 非空的上行帧（即被 cs_NetMsgData:Encode() 加密的部分）原样落盘，
# 配合"Lua 探针主动发已知参数的 CS 请求"即可批量得到 (明文, 密文) 对。
UPCAP_PATH = os.path.join(CAP_DIR, "upcap.jsonl")

# 单帧长度上限。真实业务帧远小于此；超过即判定帧格式不匹配（例如客户端版本
# 与 frame_format.json 校准用的 v3.0.1 不一致），防止 _drain 无限积压。
MAX_FRAME = 4 * 1024 * 1024


def _upcap(cmd, seq, payload, name=""):
    """上行密文落盘。只记非空 payload（空包未加密，无分析价值）。"""
    if not payload:
        return
    try:
        with open(UPCAP_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": int(time.time()), "cmd": cmd, "seq": seq,
                "len": len(payload), "name": name, "hex": payload.hex(),
            }) + "\n")
    except Exception:
        pass

DEFAULT_CFG = {
    "mode": "stub",
    "listen": {"host": "0.0.0.0", "tcp_ports": [17001, 10001], "http_port": 8080},
    "frame_format": "auto",
    "auto_reply_unknown": True,
    "player": {"name": "教授", "id": 100000001, "version": "3.0.0.22"},
    "unlock": {
        "all_heroes": True, "all_skins": True, "all_story": True,
        "all_chapters": True, "all_functions": True,
        "hero_level": 70, "hero_star": 5, "hero_potential": 5,
        "resource_amount": 9999999,
    },
    "log": {"level": "info", "hex_dump": True, "max_hex": 256},
}


def load_cfg(path=CFG_FILE):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        for k, v in DEFAULT_CFG.items():          # 补齐缺失键
            if k not in cfg:
                cfg[k] = v
        return cfg
    return dict(DEFAULT_CFG)


# ------------------------------------------------------------------ 日志
SERVER_LOG_MAX_BYTES = 8 * 1024 * 1024     # 与 traffic.jsonl 同口径（8MB）
SERVER_LOG_BACKUPS = 2                      # 保留 server.log.1/.2


def _rotate_server_log(path, max_bytes=SERVER_LOG_MAX_BYTES,
                       backups=SERVER_LOG_BACKUPS):
    """终端镜像日志按大小轮转（原先只追加、从不轮转，会无限涨）。

    与 traffic_logger._rotate_if_needed 同策略：超限则 path -> .1、.1 -> .2。
    失败静默——日志轮转绝不能影响服务启动。
    """
    try:
        if not (os.path.exists(path) and os.path.getsize(path) >= max_bytes):
            return
        for i in range(backups, 0, -1):
            src = path + ".%d" % (i - 1) if i > 1 else path
            dst = path + ".%d" % i
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except Exception:
                    pass
    except Exception:
        pass


class Log:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        path = os.path.join(LOG_DIR, "server.log")
        _rotate_server_log(path)
        self.f = open(path, "a", encoding="utf-8")

    def __call__(self, msg, level="info"):
        ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}] {msg}"
        # 命令行输出同步进统一日志（system/chan=cli），这样 Web 面板与
        # `log_tail.py --follow` 看到的是同一条真相流，报错不会只留在
        # 某个终端窗口里。hexdump 与空行跳过，避免 8MB 日志文件被刷爆。
        try:
            s = str(msg)
            if s.strip() and not _HEXDUMP_RE.match(s):
                lv = level
                if s.startswith("[!]"):
                    lv = "error"
                elif s.startswith("[?]"):
                    lv = "warn"
                elif s.startswith("[rec]") or s.startswith("[dec]"):
                    lv = "debug"
                tlog.log(lv, "system", s, chan="cli")
        except Exception:
            pass
        with self.lock:
            try:
                print(line, flush=True)
                self.f.write(line + "\n")
                self.f.flush()
            except Exception:
                pass


# ------------------------------------------------------------------ 多账号热切换
# 设计文档：revive-toolkit/多账号设计说明
#
# 旧行为：切号只改磁盘（profiles.json / config.json），运行中的 Dispatcher 仍指向
# 旧账号目录，必须重启进程。这里把「一个激活账号在进程内的全部可变状态」收敛成
# AccountRuntime（用 dict 表达，避免大改现有模块），切换时整体重建 + epoch 代次：
#   1) 新建 runtime（失败则什么都不改，旧账号继续服务）
#   2) 原子替换 ctx["runtime"] 并 epoch++（旧 Session 在下一帧自动退出）
#   3) 主动 shutdown 旧代次的连接，让客户端 SDK 重连 → 重新登录 → 拿新账号全量状态
#   4) 写审计日志；哨兵线程按 profiles.json 的 switch_seq 兜底（跨进程/控制口失败时）
SWITCH_AUDIT_PATH = os.path.join(LOG_DIR, "account_switch.jsonl")


def _audit_switch(rec):
    """切换审计（belfast audit_log 思路的轻量版，按行追加、不覆盖）。"""
    try:
        rec = dict(rec)
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(SWITCH_AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    try:
        tlog.log("info", "account", "账号切换", **rec)
    except Exception:
        pass


def build_runtime(ctx, ref):
    """为某个账号构造一整套进程内状态（不修改 ctx）。

    与 `main()` 的启动链路完全同源：账号路径 → unlock_paths → Dispatcher →
    SaveManager → 加载该账号 baseline。构造失败抛异常，由 `apply_switch` 回滚。
    """
    cfg = ctx["cfg"]
    log = ctx["log"]
    registry = ProfileRegistry()
    account = resolve_account(ref, registry)
    ac = account.paths
    state = ctx["state"]                       # 只依赖 cfg，跨账号复用
    unlock_paths = {
        "worn_skins": ac.skin_path,
        "hero_levels": os.path.join(ac.write_dir, "hero_levels.json"),
        "hero_stars": os.path.join(ac.write_dir, "hero_stars.json"),
        "hero_potentials": os.path.join(ac.write_dir, "hero_potentials.json"),
        "hero_skills": os.path.join(ac.write_dir, "hero_skills.json"),
        "hero_specweapons": os.path.join(ac.write_dir, "hero_specweapons.json"),
        "formations": os.path.join(ac.write_dir, "formations.json"),
        "command_skills": os.path.join(ac.write_dir, "command_skills.json"),
        "story_state": os.path.join(ac.write_dir, "story_state.json"),
    }
    disp = Dispatcher(state,
                      skin_state_path=ac.skin_path, write_base=ac.write_dir,
                      sections_path=ac.sections_path, unlock_paths=unlock_paths)
    save = None
    if ctx.get("save_dir_arg") != "none":
        save_dir = ctx.get("save_dir_arg") or ac.save_dir
        save = SaveManager(dir_path=save_dir, log=log,
                           enabled=cfg.get("save", {}).get("enabled", True))
        if ctx.get("reset_save_arg"):
            if save.reset():
                log("[*] 存档基线已按 --reset-save 删除")
        frames = save.load_baseline()
        if frames and hasattr(disp, "set_login_frames"):
            n = disp.set_login_frames(frames)
            if n:
                log(f"[*] 账号 {account.id} 已加载本地存档基线（{n} 帧）")
    st = read_switch_state()
    return {
        "id": account.id,
        "name": account.prof.get("name", ""),
        "paths": ac,
        "registry": registry,
        "disp": disp,
        "save": save,
        "switch_seq": int(st.get("switch_seq", 0) or 0),
        "built_at": time.time(),
    }


def apply_switch(ctx, ref=None, reason="api", force=False):
    """热切换到指定账号；返回可序列化结果（供 HTTP / 面板展示）。

    失败时**保留旧 runtime**（注册表/config 可能已改，哨兵会持续重试并告警），
    保证不会出现「进程跑一半账号」的状态。
    """
    with ctx["switch_lock"]:
        old = ctx["runtime"]
        target = ref or read_switch_state().get("active") or old["id"]
        if target == old["id"] and not force:
            return {"ok": True, "applied": False, "unchanged": True,
                    "active_id": old["id"], "epoch": ctx["epoch"],
                    "reason": "已是当前账号"}
        t0 = time.time()
        try:
            new = build_runtime(ctx, target)
        except Exception as e:
            # Dispatcher 构造内部会覆盖 nc_handlers.dispatcher_ref，失败要指回旧实例
            try:
                import nc_handlers as _nch
                _nch.dispatcher_ref = old["disp"]
            except Exception:
                pass
            detail = "%s: %s" % (type(e).__name__, e)
            ctx["log"](f"[!] 账号热切换失败 target={target}: {detail}")
            _audit_switch({"from": old["id"], "to": target, "result": "fail",
                           "reason_note": reason, "error": detail})
            return {"ok": False, "applied": False, "active_id": old["id"],
                    "epoch": ctx["epoch"], "error": detail}
        # 原子引用替换 + 代次递增（旧 Session 从此刻起不再处理任何帧）
        ctx["runtime"] = new
        ctx["disp"] = new["disp"]
        ctx["save"] = new["save"]
        ctx["account_id"] = new["id"]
        ctx["registry"] = new["registry"]
        ctx["epoch"] = int(ctx["epoch"]) + 1
        new["epoch"] = ctx["epoch"]
        # 磁盘与内存对齐（CLI/HTTP 切换统一由 set_active 写，这里兜底）
        try:
            _sync_active_config(new["id"])
        except Exception:
            pass
        # 主动踢掉旧代次连接（避免阻塞在 recv 的会话滞留）
        for s in list(ctx.get("sessions", ())):
            try:
                if getattr(s, "epoch", None) != ctx["epoch"]:
                    s.conn.shutdown(socket.SHUT_RDWR)
            except Exception:
                try:
                    s.conn.close()
                except Exception:
                    pass
        cost = round(time.time() - t0, 3)
        ctx["log"](f"[*] 账号热切换完成 {old['id']} -> {new['id']} "
                   f"(epoch={ctx['epoch']}, {cost}s, 触发={reason})")
        _audit_switch({"from": old["id"], "to": new["id"], "result": "ok",
                       "reason_note": reason, "epoch": ctx["epoch"],
                       "cost_s": cost, "active_seq": new["switch_seq"]})
        return {"ok": True, "applied": True, "from": old["id"],
                "active_id": new["id"], "epoch": ctx["epoch"],
                "switch_seq": new["switch_seq"], "cost_s": cost,
                "need_restart": False}


def account_switch_watchdog(ctx, interval=1.0):
    """跨进程兜底：Web 面板/CLI 改了 profiles.json 但控制口没打通时，这里补切换。

    判据用 `active` + 单调递增的 `switch_seq`，避免「active 没变但要重建」
    以及同秒内 mtime 不变导致的漏判。
    """
    while True:
        time.sleep(interval)
        try:
            st = read_switch_state()
            if not st.get("active"):
                continue
            cur = ctx["runtime"]
            if st["active"] != cur["id"] or \
                    st["switch_seq"] > int(cur.get("switch_seq", 0) or 0):
                apply_switch(ctx, st["active"], reason="watchdog")
        except Exception as e:
            try:
                ctx["log"](f"[!] 账号切换哨兵异常: {type(e).__name__}: {e}")
            except Exception:
                pass


# ------------------------------------------------------------------ TCP 会话
class Session(threading.Thread):
    def __init__(self, conn, addr, ctx):
        super().__init__(daemon=True)
        self.conn, self.addr, self.ctx = conn, addr, ctx
        self.buf = b""
        self.first = True
        self.rx_total = 0                 # 本连接累计收到的字节数
        self._drain_warned = False        # 积压告警节流（避免每帧刷屏）
        # 代次：账号热切换后旧连接必须停止处理帧，否则会把进度写进旧账号。
        self.epoch = int(ctx.get("epoch", 0))
        ctx.setdefault("sessions", set()).add(self)
        # peer 必须在对象上，_drain/_dump_leftover 才能把原始字节和来源对上。
        self.peer = f"{addr[0]}:{addr[1]}"

    # ---------------- 收
    def run(self):
        peer = self.peer
        self.ctx["log"](f"[+] connect {peer} epoch={self.epoch} "
                        f"account={self.ctx.get('account_id', '?')}")
        tlog.log_tcp("info", "connect", peer=peer,
                     account=self.ctx.get("account_id", ""))
        try:
            while True:
                data = self.conn.recv(65536)
                if not data:
                    break
                # 账号已切换：旧会话不再处理任何帧，直接断开让客户端重连重登
                if int(self.ctx.get("epoch", 0)) != self.epoch:
                    self.ctx["log"](
                        f"[*] {peer} 账号已切换（{self.epoch} -> "
                        f"{self.ctx.get('epoch')}），旧会话停止，等待重连")
                    break
                self.rx_total += len(data)
                self.buf += data
                self._drain()
        except Exception as e:
            self.ctx["log"](f"[!] {peer} recv error {type(e).__name__}: {e}")
            tlog.log_tcp("error", "recv error", peer=peer,
                         error=f"{type(e).__name__}: {e}")
        finally:
            try:
                self.ctx.get("sessions", set()).discard(self)
            except Exception:
                pass
            # ---- 残留缓冲落盘 ----
            # stub 模式下若客户端帧格式与 frame_format.json 不一致，_drain()
            # 会静默积压直到连接断开，日志上表现为「连上即断、零条 CS」。
            # 这里把没切出帧的原始字节存下来，才能回答「客户端到底发了什么」。
            if self.buf:
                self._dump_leftover()
            self.ctx["log"](f"[-] disconnect {peer} rx={self.rx_total}B")
            tlog.log_tcp("info", "disconnect", peer=peer,
                         rx_total=self.rx_total, leftover=len(self.buf))
            try:
                self.conn.close()
            except Exception:
                pass

    def _dump_leftover(self):
        """把未切出帧的缓冲落盘（真机帧格式排障用）。

        触发点：① 连接断开时仍有残留；② frame_len 超过 MAX_FRAME 判定格式
        不匹配时（先留证再丢弃）。没有这份原始字节，真机「连上即断、零条
        CS」的现象在日志上完全无法解释。
        """
        if not self.buf:
            return
        peer = self.peer
        try:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            safe = peer.replace(":", "_").replace(".", "-")
            p = os.path.join(CAP_DIR, f"raw_{safe}_{ts}.bin")
            with open(p, "wb") as f:
                f.write(self.buf)
            head = self.buf[:48]
            self.ctx["log"](f"[?] {peer} 残留 {len(self.buf)}B 未切出帧 -> {os.path.basename(p)}")
            self.ctx["log"](f"    head: {head.hex()}")
            tlog.log_tcp("warn", "上行残留未切出帧", peer=peer,
                         nbytes=len(self.buf), file=os.path.basename(p),
                         head=head.hex())
        except Exception as e:
            self.ctx["log"](f"[!] 残留落盘失败 {type(e).__name__}: {e}")

    def _drain(self):
        """尽量从缓冲区切出完整帧并处理。帧格式未定时退化为录制。"""
        fmt = self.ctx.get("fmt")
        mode = self.ctx["cfg"].get("mode")

        if fmt is None or mode == "record":
            # ---- 录制模式：不切帧，整段落盘后清空 ----
            self._save_capture(self.buf)
            self.buf = b""
            return

        while True:
            n = fmt.frame_len(self.buf)
            if n is None or len(self.buf) < n or n <= 0:
                # 帧格式不匹配时会一直积压，旧代码静默等待、日志上完全看不出来。
                # 这里补一条（节流）告警，并对明显离谱的长度做保护，避免无限占内存。
                if self.buf and not self._drain_warned:
                    self._drain_warned = True
                    head = self.buf[:32]
                    self.ctx["log"](f"[?] 缓冲 {len(self.buf)}B 未切出帧 "
                                    f"(frame_len={n}) head={head.hex()}")
                    tlog.log_tcp("warn", "上行缓冲未切出帧",
                                 nbytes=len(self.buf), frame_len=n,
                                 head=head.hex())
                if n is not None and n > MAX_FRAME:
                    self.ctx["log"](f"[!] frame_len={n} 超过上限 {MAX_FRAME}，"
                                    f"判定帧格式不匹配，丢弃 {len(self.buf)}B")
                    tlog.log_tcp("error", "帧长超上限", peer=self.peer,
                                 frame_len=n, nbytes=len(self.buf),
                                 head=self.buf[:32].hex())
                    self._dump_leftover()      # 先留证再丢，否则原始字节就没了
                    self.buf = b""
                break
            self._drain_warned = False
            frame = self.buf[:n]
            self.buf = self.buf[n:]
            try:
                self._on_frame(frame, fmt)
            except Exception as e:
                self.ctx["log"](f"[!] frame error {type(e).__name__}: {e}")
                tlog.log_tcp("error", "frame error", error=f"{type(e).__name__}: {e}",
                             frame=frame[:64].hex())

    def _save_capture(self, data):
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        p = os.path.join(CAP_DIR, f"conn_{ts}.bin")
        with open(p, "wb") as f:
            f.write(data)
        self.ctx["log"](f"[rec] {len(data)}B -> {os.path.basename(p)}")
        if self.ctx["cfg"].get("log", {}).get("hex_dump", True):
            self.ctx["log"](hexdump(data, self.ctx["cfg"]["log"].get("max_hex", 256)))
        if self.first and len(data) >= 6:
            self.first = False
            self.ctx["log"](f"[rec] 自动探测帧格式（首个包 {len(data)}B）:")
            for f, s, notes in sniff(data, top=4):
                self.ctx["log"](f"        {s:4d}  {f.name:32s} {notes}")
            self.ctx["log"]("[rec] 把最匹配的布局写入 frame_format.json 后重启即进入 stub 模式")

    def _on_frame(self, frame, fmt):
        cmd, seq, payload = fmt.parse(frame)
        log = self.ctx["log"]
        e = REG.entry(cmd) or {}
        name = e.get("enum_name") or "?"
        fq = e.get("fq_type") or ""
        # peer 必须落进日志：否则真机(192.168.x)与本地 loopback 的流量混在一起
        # 无法区分，排障时只能靠时间窗猜（2026-10-12 教训）。
        peer = self.peer
        log(f"[<] {peer} cmd={cmd} {name} seq={seq} payload={len(payload)}B")
        tlog.log_tcp("traffic", "CS 上行", dir="up", peer=peer, cmd=cmd,
                     name=name, seq=seq,
                     nbytes=len(payload), enc=bool(payload),
                     hex=payload[:128].hex())
        _upcap(cmd, seq, payload, name)

        # ---- 上行原始字节录制（协议重建用）----
        # 必须录**原始密文**（与 pcap 口径一致）。放在解密之后录会导致下游
        # 二次解密成乱码（2026-10-10 坑：live_20261010.jsonl 的前车之鉴）。
        rec = self.ctx.get("live_rec")
        if rec is not None:
            rec({"dir": "up", "cmd": cmd, "name": name,
                 "hex": payload.hex(), "enc": True})

        # ---- 存档：上行原始密文留档（与 pcap 口径一致）----
        if self.ctx.get("save") is not None:
            self.ctx["save"].log_up(cmd, seq, payload)

        # ---- P0 上行解密（rotl+XOR，见 nc_codec.decode_up）----
        # 传该 cmd 的 proto 类：判定明文/密文时带 schema 维度，避免短密文
        # 偶然通过纯 wire 走查被当明文放过（2026-11-14 29019 实测）。
        payload, did_dec = decode_up(payload, REG.msg_class_by_cmd(cmd))
        if did_dec:
            log(f"    [dec] {len(payload)}B 明文")
            tlog.log_tcp("debug", "CS 上行已解密", cmd=cmd, name=name,
                         nbytes=len(payload), hex=payload[:128].hex())

        if self.ctx["cfg"].get("log", {}).get("hex_dump", True):
            log(hexdump(payload, self.ctx["cfg"]["log"].get("max_hex", 96)))

        try:
            resps, req_txt = self.ctx["disp"].handle(cmd, payload)
        except Exception as ex:
            # 「报错必须留痕」：handler 里任何未捕获异常都要同时进 server.log
            # 与统一流量日志（Web 面板 / CLI tail 可见），不能再只刷终端堆栈。
            tb = traceback.format_exc(limit=6)
            log(f"[!] handler 异常 cmd={cmd} {name}: {type(ex).__name__}: {ex}")
            tlog.log_tcp("error", "请求 handler 未捕获异常", dir="up", peer=peer,
                         cmd=cmd, name=name, seq=seq, error=str(ex), traceback=tb)
            resps, req_txt = [], "<handler 异常>"
        if req_txt:
            log(f"    req: {req_txt[:200]}")
            tlog.log_tcp("debug", "协议请求解析", cmd=cmd, name=name, req=req_txt[:300])

        # ---- 登录成功后固化基线（SaveManager.OnLogin）----
        # 必须在 patcher 处理**之后**、发送之前取字节，否则存的是未注入的基底原文。
        sv = self.ctx.get("save")
        if sv is not None and cmd in (10001, 10003, 10015) and resps:
            try:
                sv.on_login([(r[0], r[1]) for r in resps])
                reg = self.ctx.get("registry")
                aid = self.ctx.get("account_id")
                if reg is not None and aid:
                    reg.touch(aid)
            except Exception as ex:
                log(f"[!] 存档基线固化失败: {ex}")

        for item in resps:
            # 支持 (cmd, payload) 与 (cmd, payload, seq) 两种形态
            if len(item) == 3:
                rc, rp, rseq = item
            else:
                rc, rp = item
                rseq = seq
            out = fmt.build(rc, rp, rseq or 0)
            re_ = REG.entry(rc) or {}
            log(f"[>] cmd={rc} {re_.get('enum_name','?')} seq={rseq} "
                f"{len(rp)}B (frame {len(out)}B)")
            tlog.log_tcp("traffic", "SC 下行", dir="down", peer=peer, cmd=rc,
                         name=re_.get("enum_name", "?"), seq=rseq,
                         nbytes=len(rp), frame=len(out), hex=rp.hex())
            if rec is not None:
                rec({"dir": "down", "cmd": rc,
                     "name": re_.get("enum_name", "?"), "hex": rp.hex()})
            try:
                self.conn.sendall(out)
            except Exception as ex:
                log(f"[!] send failed: {ex}")
                tlog.log_tcp("error", "send failed", cmd=rc,
                             name=re_.get("enum_name", "?"), error=str(ex))
                return
        if not resps:
            log(f"    (no reply for cmd={cmd} {name})")
            tlog.log_tcp("warn", "无应答帧", peer=peer, cmd=cmd, name=name)


# ------------------------------------------------------------------ HTTP
# 客户端只有两个渲染分支（`UIGameNotice:RefreshGNDetailViewUI`）：
#   banner(3) → UINGameNoticeBannerItem（`content` 当图片地址）
#   html(1)   → UniWebView（url = `noticeHtml + "&notice_id=" + idx`）
# 其余 template（含官服曾用的 2）**没有任何渲染器** → detail 区整片空白。
# 2026-11-21 裁定：服务端一律把非 banner 归一到 html(1) 下发，正文由
# `/notice_html` 按 notice_id 现包；不再给无渲染器的 type2 加客户端渲染器。
NOTICE_TEMPLATE_HTML = 1
NOTICE_TEMPLATE_BANNER = 3
# 页签维度（`GameNoticEnum.eNoticType = {activity = 2, system = 3}`）：
# 客户端只有这两个 tab，`gameNoticDatas[type]` 按它建桶，`GetNewGNType()`
# 也只会返回 2 或 3。旧实现下发 `type: 1`（既非 activity 也非 system）→
# 公告数据落进一个没有任何页签的桶 → 两个 tab 都 `HasGameNoticData()=false`
# → detail 区空白、WebView 一次都没被 `Load()` 过（2026-11-21 真机取证：
# 服务端零 `/notice_html` 请求，界面停在 system 页签且正文全透明）。
NOTICE_TYPE_ACTIVITY = 2
NOTICE_TYPE_SYSTEM = 3
NOTICE_FALLBACK_BODY = ("本服为本地离线服务：角色、资源与进度均保存在本机存档，"
                        "不连接官方服务器。公告内容为本地占位，非官方公告。")


def _notice_tid(row):
    """取一行的模板枚举（容错：缺字段/脏值一律当 0 → 后续归一成 html）。"""
    try:
        return int((row or {}).get("content_type_id") or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_notice_rows(rows, fallback_content=None):
    """把公告行规整成客户端**真有渲染器**的模板 + **真有页签**的类型。

    两条出边界不变式：

    1. `content_type_id ∈ {1, 3}`
    - 3(banner) 原样保留：`_UpdateTargetUrl` 直接把 content 当图片地址，
      改模板反而会把它塞进 WebView；
    - 其它（1/2/0/未知）一律归一成 1(html)；content 为空补占位正文 ——
      否则 html 分支会开一个空白 WebView，「修好了」与「还是空的」在真机
      上无法区分（2026-11-15 验收结论，PITFALLS CB）。
    2. `type ∈ {2, 3}`
    - 客户端只有 `activity=2` / `system=3` 两个页签，按 `type` 建桶；
      越界值（旧版写成 1）会让数据落进没有页签的桶，**两个 tab 都空**，
      且 WebView 根本不会被 `Load()` —— 数据层全绿、界面全白
      （2026-11-21 真机取证）。缺字段/脏值一律当系统公告。

    这样「服务端不下发无渲染器模板 / 无页签类型」是**出边界保证**，
    不是某一处常量的巧合：以后公告若改成配置/overlay 驱动也不会漏。
    """
    out = []
    for row in rows or []:
        r = dict(row)
        tid = _notice_tid(r)
        if tid != NOTICE_TEMPLATE_BANNER:
            tid = NOTICE_TEMPLATE_HTML
        r["content_type_id"] = tid
        if tid == NOTICE_TEMPLATE_HTML:
            body = r.get("content")
            if not isinstance(body, str) or not body.strip():
                r["content"] = fallback_content or NOTICE_FALLBACK_BODY
        try:
            ntype = int(r.get("type") or 0)
        except (TypeError, ValueError):
            ntype = 0
        if ntype not in (NOTICE_TYPE_ACTIVITY, NOTICE_TYPE_SYSTEM):
            ntype = NOTICE_TYPE_SYSTEM
        r["type"] = ntype
        out.append(r)
    return out


def notice_payload(cfg=None):
    """离线公告 JSON —— 形状严格对齐客户端 `GameNoticeController.lua`。

    2026-11-15 修 O5 遗留「GameNoticeController.lua:78 attempt to index a nil
    value」：离线 `IsUseSdk()=false` → `LoadUrl()` 早退 → `jsonUrl=nil`，或
    HTTP stub 只回 `{"ret":0}` 无 `data.list` → `:44` 判空 →
    `gameNoticDatas/_hasValidData` 空 → UI 对 nil 索引。

    字段依据（反编译 `Game.GameNotice.GameNoticeData.lua`）：
      `id -> idx`、`type`、`name`、`start_time`、`end_time`、
      `content_type_id -> template`、`content`、`pic_name`、`skip`。
    刻意：
      - `content_type_id` 出边界恒 ∈ {1,3}（`_normalize_notice_rows`）：
        客户端 `eTemplates={html:1,banner:3}` 只渲染这两种。官服曾用的
        type2 **没有渲染分支**（detail 区整片空白），2026-11-21 裁定由
        服务端归一成 html(1)，正文走本地 `/notice_html` + UniWebView；
      - 不给 `pic_name` → `HasBannerPicName()` 为 false，不进图片清理列表；
      - 不给 `skip` → 非 banner 时 `_UpdateJumpData` 直接 return；
      - `end_time` 取 2030-01-01（32 位 time_t 内，见 time_guard），
        `IsOutOfDate()` 恒 false。
    这是**本地占位公告**，不是官服公告数值，不编造活动内容。
    """
    now = int(time.time())
    rows = [{
        "id": 1,
        # 页签：本地占位说明属「系统公告」；下发 1 会让两个 tab 都空
        # （见 _normalize_notice_rows 不变式 2）。
        "type": NOTICE_TYPE_SYSTEM,
        "name": "本地公告",
        "start_time": max(0, now - 86400),
        "end_time": 1893456000,          # 2030-01-01，32 位 time_t 安全
        "content_type_id": NOTICE_TEMPLATE_HTML,   # 客户端唯一可用的正文分支
        # 本地占位公告正文：只陈述本服事实，不编造官服活动内容/数值。
        # 留空会让公告页"有条目但一片空白"，用户无法区分「修好了」与
        # 「还是空的」——2026-11-15 真机验收时据此补上。
        "content": NOTICE_FALLBACK_BODY,
    }]
    # 出边界统一归一（type2/未知 → html(1)，见 _normalize_notice_rows）
    return {"code": 0, "data": {"list": _normalize_notice_rows(rows)}}


def notice_html(cfg=None, notice_id=None):
    """把 notice_payload 的本地占位正文包成 html(1) 可渲染的页面。

    客户端 `GameNoticeData:_UpdateTargetUrl` 对 html 模板不使用 `content`，
    `UIGameNotice:RefreshGNDetailViewUI` 只拿 `noticeHtml + notice_id` 开
    UniWebView；所以正文必须由本端点按 notice_id 现取现包，不能依赖客户端
    把 JSON 里的 content 传过来（PITFALLS CB，2026-11-21 决策）。

    `notice_id` 给了就只渲染那一条（多公告时不能把别人的正文混进来）；
    找不到就回落全部 html 行 —— 宁可在 WebView 里看到占位正文，
    也不要回 404/空页让用户以为又白屏了。
    """
    rows = notice_payload(cfg)["data"]["list"]
    html_rows = [r for r in rows
                 if _notice_tid(r) == NOTICE_TEMPLATE_HTML]
    if notice_id is not None:
        try:
            want = int(notice_id)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            hit = [r for r in html_rows if int(r.get("id") or 0) == want]
            if hit:
                html_rows = hit
    blocks = []
    for row in html_rows:
        title = _html.escape(str(row.get("name") or "公告"))
        body = _html.escape(str(row.get("content") or "")).replace("\n", "<br/>")
        blocks.append(
            "<article><h1>%s</h1><p>%s</p></article>" % (title, body)
        )
    if not blocks:
        # 全是 banner（或空清单）：WebView 仍要给一页，不要白屏
        blocks.append("<article><h1>公告</h1><p>%s</p></article>"
                      % _html.escape(NOTICE_FALLBACK_BODY))
    doc = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<style>body{margin:0;padding:32px;background:#f6f7fb;color:#20242c;"
        "font:16px/1.8 -apple-system,BlinkMacSystemFont,'Microsoft YaHei',sans-serif}"
        "article{max-width:960px;margin:0 auto;background:#fff;padding:32px;"
        "border-radius:8px;box-shadow:0 2px 12px rgba(0,0,0,.08)}"
        "h1{margin:0 0 20px;font-size:24px}p{margin:0}"
        ".note{margin-top:24px;color:#8a8f9a;font-size:13px}</style></head><body>"
        + "".join(blocks)
        + "<p class='note'>本地离线服务占位公告，非官方公告内容。</p>"
        "</body></html>"
    )
    return doc.encode("utf-8")


class HttpHandler:
    """极简 HTTP：版本检查 / 公告 / 服务器列表，一律返回「无需更新」。

    客户端的热更与公告多为 HTTP(S)；本地化时把域名指向本机即可。
    """

    def __init__(self, ctx):
        self.ctx = ctx

    def handle(self, method, path, body, conn):
        log = self.ctx["log"]
        cfg = self.ctx["cfg"]
        ver = cfg["player"].get("version", "3.0.0.22")
        log(f"[http] {method} {path} ({len(body)}B req)")
        tlog.log("info", "http", f"{method} {path}", nbytes=len(body))
        # ---- 账号管理 API（多账号；运营侧调用，便于前端/脚本选档）----
        if "/account" in path.lower():
            self._account_api(path, conn)
            return
        if "/op" in path.lower():
            self._op_api(path, body, conn)
            return
        if path.lower().startswith("/notice_html"):
            # html(1) 模板的本地正文端点：UniWebView 走 noticeHtml + notice_id。
            # 必须放在通用 /notice 判断之前，否则会被 JSON 分支吃掉。
            m = re.search(r"notice_id=(\d+)", path)
            payload = notice_html(cfg, int(m.group(1)) if m else None)
            self._reply(conn, 200, payload, "text/html; charset=utf-8")
            return
        if "notice" in path.lower():
            # 公告 JSON：形状见 notice_payload()（O5 空数据修复）
            payload = json.dumps(notice_payload(cfg), ensure_ascii=False).encode("utf-8")
            self._reply(conn, 200, payload, "application/json")
            return
        if any(k in path.lower() for k in ("version", "check", "update", "manifest")):
            payload = json.dumps({
                "ret": 0, "version": ver, "forceUpdate": False,
                "needUpdate": False, "resVersion": ver,
                # noticeUrl 必须是**设备可达**地址：设备上的 127.0.0.1 是设备
                # 自己（PITFALLS O5）。NC_HIJACK_IP 与 dns/iptables 同源。
                "noticeUrl": "http://%s:%d/notice"
                             % (os.environ.get("NC_HIJACK_IP", "").strip()
                                or "127.0.0.1",
                                int(cfg["listen"].get("http_port", 8080))),
                "cdnUrl": "",
            }, ensure_ascii=False).encode("utf-8")
            self._reply(conn, 200, payload, "application/json")
        elif "serverlist" in path.lower() or "gateway" in path.lower():
            payload = json.dumps({
                "ret": 0,
                "servers": [{"id": 1, "name": "本地", "ip": "127.0.0.1",
                             "port": cfg["listen"]["tcp_ports"][0], "state": 1}],
            }, ensure_ascii=False).encode("utf-8")
            self._reply(conn, 200, payload, "application/json")
        else:
            self._reply(conn, 200, b'{"ret":0}', "application/json")

    def _reply(self, conn, status, body, ctype="application/json"):
        head = (f"HTTP/1.1 {status} OK\r\nContent-Type: {ctype}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
        try:
            conn.sendall(head.encode("ascii") + body)
        except Exception:
            pass

    # ---- 账号管理 API（注册表 + 运行时热切换；见 多账号设计）----
    def _account_api(self, path, conn):
        from urllib.parse import urlparse, parse_qs
        import time as _t
        q = parse_qs(urlparse(path).query)
        get = lambda k: (q.get(k, [""])[0] or "").strip()
        reg = self.ctx.get("registry") or ProfileRegistry()
        out = {"ok": False}
        try:
            action = get("action") or ("list" if "list" in path else "")
            if action == "list" or path.rstrip("/").endswith("/account"):
                profs = []
                for p in reg.list_profiles():
                    ac = AccountStore(p["id"], reg)
                    s = ac.paths.summary(name=p.get("name", ""),
                                         created_at=p.get("created_at", ""),
                                         last_played=p.get("last_played", ""))
                    profs.append(s)
                out = {"ok": True, "active": reg.data.get("active"), "profiles": profs}
            elif action == "create":
                name = get("name") or None
                p = reg.create(name)
                AccountStore.ensure_default(reg)
                AccountPaths = AccountStore(p["id"], reg).paths
                AccountPaths.ensure()
                # 路线 B：先尝试新号底子落盘裁剪（守卫生效时不再复制老号模板）。
                _seeded = False
                try:
                    import account_preset as _ACP
                    import account_progress as _APM
                    _seeded, _detail = _ACP.seed_fresh_sections(
                        AccountPaths, truth=_APM.fresh_truth())
                except Exception as e:
                    print("[!] 新号 sections 落盘裁剪失败（回退模板）: %s" % e)
                if not _seeded:
                    # 从任一现有模板拷贝起始 sections，避免新号读不到结构化状态
                    _seed = None
                    for cand in os.listdir(os.path.join(HERE, "state", "saves")):
                        csec = os.path.join(HERE, "state", "saves", cand, "sections.json")
                        if cand != p["id"] and os.path.exists(csec):
                            _seed = csec
                            break
                    if _seed and not os.path.exists(AccountPaths.sections_path):
                        import shutil as _sh
                        _sh.copy2(_seed, AccountPaths.sections_path)
                out = {"ok": True, "profile": p, "fresh_sections": _seeded}
            elif action == "delete":
                ref = get("id") or get("name")
                try:
                    ok = reg.delete(ref)
                    out = {"ok": ok, "deleted": ref}
                except RuntimeError as e:
                    out = {"ok": False, "error": str(e)}
            elif action == "rename":
                ref = get("id") or get("name")
                out = {"ok": reg.rename(ref, get("new"))}
            elif action == "switch":
                # 统一入口：set_active 会同时写 profiles.json + config.json +
                # switch_seq；再热切换本进程 runtime，无需重启。
                ref = get("id") or get("name")
                if reg.set_active(ref):
                    r = apply_switch(self.ctx, reg.data["active"], reason="http")
                    # unchanged=true 表示哨兵已抢先切到目标账号（真机
                    # 2026-11-09 复现），目标状态已达成，不能报「未成功」。
                    applied = bool(r.get("applied")) or bool(r.get("unchanged"))
                    out = {"ok": True, "active": reg.data["active"],
                           "applied": applied,
                           "epoch": r.get("epoch"),
                           "need_restart": False,
                           "note": ("已热切换，旧连接断开后客户端重登即生效"
                                    if applied else
                                    "热切换未成功，哨兵将在 1s 内重试")}
                else:
                    out = {"ok": False, "error": "账号不存在"}
            elif action == "apply":
                # 运营侧（Web 面板 / CLI）改完磁盘后主动打这个口，立即生效。
                ref = get("id") or get("name") or read_switch_state().get("active")
                out = apply_switch(self.ctx, ref, reason="apply")
            elif action == "runtime":
                rt = self.ctx.get("runtime") or {}
                st = read_switch_state()
                out = {"ok": True,
                       "active_id": rt.get("id"),
                       "name": rt.get("name", ""),
                       "epoch": self.ctx.get("epoch", 0),
                       "built_at": rt.get("built_at"),
                       "disk_active": st.get("active"),
                       "disk_switch_seq": st.get("switch_seq"),
                       "runtime_switch_seq": rt.get("switch_seq"),
                       "in_sync": st.get("active") == rt.get("id"),
                       "sessions": len(self.ctx.get("sessions", ()))}
            elif action == "info":
                ref = get("id") or get("name") or reg.data.get("active")
                ac = AccountStore(ref, reg)
                out = {"ok": True,
                       "summary": ac.paths.summary(
                           name=ac.prof.get("name", ""),
                           created_at=ac.prof.get("created_at", ""),
                           last_played=ac.prof.get("last_played", ""))}
            elif action == "export":
                ref = get("id") or get("name") or reg.data.get("active")
                f = get("file") or os.path.join(
                    HERE, "..", "..", "ncoffline", "saves",
                    f"{ref}-{_t.strftime('%Y%m%d-%H%M%S')}.ncsave.zip")
                ac = AccountStore(ref, reg)
                out = {"ok": True, "file": ac.export(f)}
            else:
                out = {"ok": False, "error": "unknown action",
                       "hint": "list|create|delete|rename|switch|apply|runtime|info|export"}
        except Exception as e:
            out = {"ok": False, "error": str(e)}
        self._reply(conn, 200, json.dumps(out, ensure_ascii=False).encode("utf-8"))

    # ---- Web 面板「命令桥」：把功能操作翻译成真实 CS，经 Dispatcher 走完整
    #      写类/读类/补丁链 + 实时下发（diff 直达客户端）。单机本地服的操作面。
    #      注意：dispatcher_ref 在 Dispatcher.__init__ 内赋值，离线栈未启动时为空。
    # 命令桥白名单：仅允许面板功能页已验证的 CS，防止误发 / 越权操作。
    # 资源与抽卡走专用 action（resource / gacha），不走 cs 白名单。
    OP_ALLOWED_CS = frozenset({
        29002, 29004, 29011,           # 圣灵：升级 / 进阶 / 改名
        30025, 30031, 30040, 30042,    # 养成：直升 / 加经验 / 碎片合成 / 编队命名
        30051, 30053,                 # 抽卡：单抽 / 十连
        33504, 34500, 34529,          # 月卡每日 / 礼包 / 天赋
        33744,                        # 活动进度注入
    })

    def _op_cs(self, cs_cmd, fields):
        """按 cmd 取 proto 类 -> 用 fields(dict) 填 -> 序列化为 CS 明文 bytes。"""
        cls = REG.msg_class_by_cmd(int(cs_cmd))
        if cls is None:
            return None, "未知 cs_cmd: %s（REG 无对应 proto）" % cs_cmd
        m = cls()
        try:
            from google.protobuf import json_format
            json_format.ParseDict(fields or {}, m, ignore_unknown_fields=True)
        except Exception as e:
            return None, "字段解析失败（cs=%s）: %s" % (cs_cmd, e)
        return m.SerializeToString(), None

    def _op_api(self, path, body, conn):
        from urllib.parse import urlparse, parse_qs
        import json as _json
        q = parse_qs(urlparse(path).query)
        get = lambda k: (q.get(k, [""])[0] or "").strip()
        out = {"ok": False}
        try:
            data = _json.loads(body.decode("utf-8", "replace") or "{}") if body else {}
        except Exception:
            data = {}
        action = (get("action") or data.get("action") or "").strip()
        try:
            d = dispatcher_ref
            if d is None:
                out = {"ok": False,
                       "error": "离线栈未运行（dispatcher_ref 为空），请先启动离线栈"}
            elif action == "cs":
                cs_cmd = int(get("cs_cmd") or data.get("cs_cmd") or 0)
                if cs_cmd not in self.OP_ALLOWED_CS:
                    out = {"ok": False,
                           "error": "cs_cmd %s 不在允许列表（仅白名单内的操作可执行）" % cs_cmd}
                else:
                    payload, err = self._op_cs(cs_cmd, data.get("fields", {}))
                if err:
                    out = {"ok": False, "error": err}
                else:
                    res = d.handle(cs_cmd, payload)
                    resp, txt = (res if isinstance(res, tuple) else (res, ""))
                    out = {"ok": True, "cmd": cs_cmd, "summary": txt,
                           "sc": [r[0] for r in (resp or [])] if isinstance(resp, list) else None}
            elif action == "gacha":
                pool = int(get("pool") or data.get("pool") or 1)
                count = int(get("count") or data.get("count") or 1)
                cs_cmd = 30053 if count >= 10 else 30051
                payload, err = self._op_cs(cs_cmd, {"pool": pool})
                if err:
                    out = {"ok": False, "error": err}
                else:
                    res = d.handle(cs_cmd, payload)
                    resp, txt = (res if isinstance(res, tuple) else (res, ""))
                    out = {"ok": True, "cmd": cs_cmd, "summary": txt,
                           "sc": [r[0] for r in (resp or [])] if isinstance(resp, list) else None}
            elif action == "resource":
                items = data.get("items", {})
                if not isinstance(items, dict) or not items:
                    out = {"ok": False, "error": "items 必须是 {itemId: delta} 字典"}
                elif d.live is None:
                    out = {"ok": False, "error": "实时背包层未启用（live_state 初始化失败）"}
                else:
                    try:
                        ids = [int(k) for k in items.keys()]
                        d.live.add_items({int(k): int(v) for k, v in items.items()})
                        pld = d.live.res_diff_payload(item_ids=ids)
                        r = d._emit(30012, pld, "op_resource") if pld else None
                        out = {"ok": True, "emitted": r is not None,
                               "balances": {str(k): d.live.backpack_count(k) for k in ids}}
                    except Exception as e:
                        out = {"ok": False, "error": "资源操作失败: %s" % e}
            else:
                out = {"ok": False, "error": "未知 action: %s" % action,
                       "hint": "cs | gacha | resource"}
        except Exception as e:
            out = {"ok": False, "error": str(e)}
        self._reply(conn, 200, _json.dumps(out, ensure_ascii=False).encode("utf-8"))


def http_worker(conn, addr, ctx):
    try:
        conn.settimeout(5)
        data = conn.recv(8192)
        if not data:
            return
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1", "replace").split("\r\n")
        parts = lines[0].split(" ") if lines else ["GET", "/", "HTTP/1.1"]
        method = parts[0]
        path = parts[1] if len(parts) > 1 else "/"
        ctx["http"].handle(method, path, body, conn)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ------------------------------------------------------------------ 启动
def serve_tcp(port, ctx):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((ctx["cfg"]["listen"].get("host", "0.0.0.0"), port))
    except OSError as e:
        we = getattr(e, "winerror", None)
        if we == 10013:
            ctx["log"]("[!] 游戏端口 %d 绑定失败：落在 Windows 保留端口区间"
                       "（netsh int ipv4 show excludedportrange）或权限不足。"
                       " 请设置 NC_STUB_PORT 为保留区间外端口（如 17001）。" % port)
            os._exit(1)
        if we == 10048:
            ctx["log"]("[!] 游戏端口 %d 已被占用（见 stub.log）。先 `nc.py serve stop` 或结束占用进程。" % port)
            os._exit(1)
        raise
    s.listen(16)
    ctx["log"](f"[*] TCP listening 0.0.0.0:{port}")
    while True:
        conn, addr = s.accept()
        Session(conn, addr, ctx).start()


def serve_http(port, ctx, host="127.0.0.1"):
    """HTTP 控制口（/account、/op 等）：仅绑本机 127.0.0.1，不暴露到局域网。

    游戏 TCP 端口仍由 serve_tcp 使用配置里的 listen.host（通常 0.0.0.0，
    供模拟器/真机客户端连接），两者互不影响。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(16)
    ctx["log"](f"[*] HTTP 控制口 listening {host}:{port}（仅本机）")
    while True:
        conn, addr = s.accept()
        threading.Thread(target=http_worker, args=(conn, addr, ctx),
                         daemon=True).start()


def _install_error_hooks():
    """把主线程 / 子线程里所有未捕获异常写进统一日志（报错零遗漏）。"""
    def _hook(exc_type, exc, tb):
        try:
            txt = "".join(traceback.format_exception(exc_type, exc, tb))[-2000:]
            tlog.log("error", "system", "Python 未捕获异常",
                     chan="python", exc_type=getattr(exc_type, "__name__", "?"),
                     error=str(exc), traceback=txt)
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook
    try:
        threading.excepthook = (lambda a: _hook(a.exc_type, a.exc_value,
                                                a.exc_traceback))
    except Exception:
        pass


def main():
    _install_error_hooks()
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=CFG_FILE)
    ap.add_argument("--mode", choices=["stub", "record"], default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--save-dir", default=None,
                    help="存档目录（默认 state/save；传 none 禁用存档基线）")
    ap.add_argument("--account", default=None,
                    help="指定加载的游戏账号（id 或 显示名）；缺省用配置/注册表激活账号")
    ap.add_argument("--reset-save", action="store_true",
                    help="启动时删除已固化的登录基线（换注入逻辑后用）")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    if args.mode:
        cfg["mode"] = args.mode
    if args.port:
        cfg["listen"]["tcp_ports"] = [args.port]

    fmt = load_format()
    if fmt is None and cfg.get("mode") == "stub":
        cfg["mode"] = "record"
    if isinstance(fmt, list):
        fmt = fmt[0]

    log = Log(cfg)
    state = PlayerState(cfg)

    # ---- 多账号：冷启动选档与热切换共用同一条构造链（多账号设计）----
    # AccountRuntime 用一个 dict 表达（id / paths / disp / save / registry），
    # 切换时整体重建；ctx 里的旧键保留为兼容视图，供既有 handler 与 HttpHandler 使用。
    ctx = {"cfg": cfg, "log": log, "fmt": fmt, "http": None,
           "state": state, "epoch": 0, "sessions": set(),
           "switch_lock": threading.RLock(),
           "save_dir_arg": args.save_dir,
           "reset_save_arg": bool(args.reset_save)}
    rt = build_runtime(ctx, args.account or cfg.get("active_account"))
    ctx["runtime"] = rt
    ctx["disp"] = rt["disp"]
    ctx["save"] = rt["save"]
    ctx["account_id"] = rt["id"]
    ctx["registry"] = rt["registry"]
    rt["epoch"] = 0
    # --reset-save 只在冷启动执行一次，热切换不能清掉新账号的基线
    ctx["reset_save_arg"] = False
    ctx["http"] = HttpHandler(ctx)
    log(f"[*] 当前账号：{rt['id']}（{rt['name']}） -> {rt['paths'].root}")
    log("[*] stub 模式: 回放-free 服务端骨架（从本地存档实时编码响应）")
    log("[*] 账号热切换已启用：控制口 /account?action=apply + 哨兵轮询 profiles.json")

    # ---- 原始字节录制（NC_RECORD=1 开启；写入 captures/live_YYYYMMDD.jsonl）----
    ctx["live_rec"] = None
    if os.environ.get("NC_RECORD", "1") == "1":
        capdir = os.path.join(HERE, "captures")
        os.makedirs(capdir, exist_ok=True)
        rec_path = os.path.join(
            capdir, "live_%s.jsonl" % time.strftime("%Y%m%d"))
        _rec_lock = threading.Lock()

        def _record(obj, _p=rec_path, _l=_rec_lock):
            with _l:
                with open(_p, "a", encoding="utf-8") as f:
                    obj["ts"] = time.strftime("%H:%M:%S")
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")

        ctx["live_rec"] = _record
        log(f"[*] 原始字节录制 → {os.path.basename(rec_path)}")

    log("=" * 68)
    log(f"[*] 云图计划本地 stub 服务端  mode={cfg['mode']}")
    log(f"[*] 帧格式: {fmt.name if fmt else 'AUTO (未确定 → 原始帧录制模式)'}")
    _d = ctx["disp"]
    log(f"[*] {_d.summary() if hasattr(_d, 'summary') else state.summary()}")
    log(f"[*] 协议: {len(REG.by_id)} 命令 / {len(REG.by_fq)} 消息类型")
    log(f"[*] 流量日志: {tlog.log_path()}")
    tlog.log_sys("info", "服务端启动", mode=cfg["mode"],
                 account=rt["id"],
                 ports=cfg["listen"].get("tcp_ports"),
                 http_port=cfg["listen"].get("http_port"),
                 frame=fmt.name if fmt else "auto",
                 summary=(_d.summary() if hasattr(_d, "summary") else ""))
    if fmt is None:
        log("[!] frame_format.json 未配置：先把客户端连上来录一个包，")
        log("    python nc_codec.py captures/conn_*.bin  自动探测布局")
    log("=" * 68)

    threads = []
    for p in cfg["listen"].get("tcp_ports", []):
        t = threading.Thread(target=serve_tcp, args=(p, ctx), daemon=True)
        t.start()
        threads.append(t)
    hp = cfg["listen"].get("http_port")
    if hp:
        t = threading.Thread(target=serve_http, args=(hp, ctx), daemon=True)
        t.start()
        threads.append(t)
    # 跨进程切号兜底：Web 面板/CLI 改了 profiles.json 但控制口没打通时自动补切
    t = threading.Thread(target=account_switch_watchdog, args=(ctx,),
                         daemon=True)
    t.start()
    threads.append(t)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log("[*] shutdown")


if __name__ == "__main__":
    main()
