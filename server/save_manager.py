#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地化存档系统（2026-10-10 新增；原型参考 ncoffline 早期 Go 存档实现移植而来，现独立维护）。

为什么需要它：
  玩家进度的权威数据在服务端下发的**登录突发**里（SC_SyncUserData 等 34 帧），
  客户端本地 save_data 只有几百字节元数据。所以存档必须做在服务端。
  没有它时，每次重启服务端都从语料 + 注入重新生成登录突发；一旦语料或
  注入逻辑升级/回退，玩家进度会跟着跳变。固化 baseline 后进度不再回退。

目录布局（默认 `stub/state/save/`）：
  baseline.json   服务端权威基线 —— 首次登录成功后把**实际下发的登录突发**
                  （含全解锁注入 + 时间戳处理后的最终字节）持久化；
                  后续启动优先加载它，直接覆盖语料里的登录段。
  uplog.jsonl     上行帧原始记录（cmd/seq/加密字节）。与 Go 一致记录**密文**，
                  供后续取证重放；超过 16MB 轮转为 uplog.1.jsonl。
  meta.json       存档元数据（版本/创建时间/登录次数/上行条数）。
  save-<ts>/      snapshot() 产出的快照副本。

⚠️ 与 PlayerState 的分工（别混）：
  `player_state.PlayerStateModel` 是**结构化**状态（P2，读应答/写落盘用）；
  本模块是**字节级**基线（保证"语料怎么变，玩家看到的存档都不回退"）。
  两者互补，不是替代关系。

用法:
    python save_manager.py info       # 查看存档状态
    python save_manager.py reset      # 删除基线（下次登录重新固化）
    python save_manager.py snapshot   # 打快照
"""
import hashlib
import json
import os
import shutil
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "state", "save")

SCHEMA_VERSION = "1.0"
UP_ROTATE_BYTES = 16 << 20          # 16MB，与 Go 一致

# 纳入完整性校验的关键数据文件（缺文件会被 verify 直接拦下）
MANIFEST_FILES = [
    "unlock_data.json",       # 全解锁配置表产物
    "config.json",            # 运行配置（含 post_push）
]


def _atomic_write(path, data_bytes):
    """原子写：临时文件 + os.replace，避免写一半断电损坏存档。"""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data_bytes)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class SaveManager:
    def __init__(self, dir_path=DEFAULT_DIR, log=None, enabled=True):
        self.dir = dir_path or DEFAULT_DIR
        self.enabled = enabled
        self.log = log or (lambda *a, **k: None)
        self.baseline_loaded = False
        self.up_count = 0
        self.login_count = 0
        self._up_fh = None

    # ------------------------------------------------------------ 基线
    def baseline_path(self):
        return os.path.join(self.dir, "baseline.json")

    def load_baseline(self):
        """读取持久化基线。返回 [(cmd, bytes), ...]；无存档返回 None。

        调用方拿到后应**直接替换**登录突发来源（覆盖语料登录段）。
        """
        if not self.enabled:
            return None
        p = self.baseline_path()
        if not os.path.exists(p):
            return None
        try:
            rows = json.load(open(p, encoding="utf-8"))
        except Exception as e:
            self.log(f"[save] baseline 解析失败，忽略: {e}")
            return None
        if not rows:
            return None
        out = []
        for r in rows:
            try:
                out.append((int(r["cmd"]), bytes.fromhex(r["bytes"])))
            except Exception as e:
                # 单帧损坏就整份丢弃，宁可回语料也不要推坏帧给客户端
                self.log(f"[save] baseline 帧 {r.get('cmd')} 解码失败，"
                         f"忽略整份存档: {e}")
                return None
        self.baseline_loaded = True
        self.log(f"[save] 基线已从本地存档加载: {len(out)} 帧（覆盖语料登录段）")
        return out

    def on_login(self, frames):
        """每次登录成功调用：首登写基线，每次更新 meta。

        frames = [(cmd, bytes), ...] —— 必须是**实际下发**的最终字节
        （已过 patcher / 全解锁注入），否则存档与玩家看到的不一致。
        """
        if not self.enabled:
            return
        self.login_count += 1
        try:
            os.makedirs(self.dir, exist_ok=True)
        except Exception as e:
            self.log(f"[save] 建目录失败: {e}")
            return
        if not self.baseline_loaded:
            try:
                self._write_baseline(frames)
                self.baseline_loaded = True
                self.log(f"[save] 基线已固化: {len(frames)} 帧 -> baseline.json")
            except Exception as e:
                self.log(f"[save] 写基线失败: {e}")
        self._write_meta()

    def _write_baseline(self, frames):
        rows = [{"cmd": int(c), "bytes": b.hex()} for c, b in frames]
        _atomic_write(self.baseline_path(),
                      json.dumps(rows, ensure_ascii=False).encode("utf-8"))

    def reset(self):
        """删除基线，下次登录重新固化（换了语料/注入逻辑后必须做）。"""
        p = self.baseline_path()
        if os.path.exists(p):
            os.remove(p)
            self.baseline_loaded = False
            self.log(f"[save] 基线已删除，下次登录重新固化")
            return True
        return False

    # ------------------------------------------------------------ 上行留档
    def log_up(self, cmd, seq, payload):
        """记录一条上行帧（**原始密文**，与 Go 口径一致）。

        上行解密是 P0 的成果，但留档仍存密文：口径与 pcap 一致，
        下游 `p0_upscan.py` 才能统一处理（它既能吃明文也能吃密文）。
        """
        if not self.enabled:
            return
        try:
            os.makedirs(self.dir, exist_ok=True)
        except Exception:
            return
        path = os.path.join(self.dir, "uplog.jsonl")
        try:
            if os.path.exists(path) and os.path.getsize(path) > UP_ROTATE_BYTES:
                os.replace(path, os.path.join(self.dir, "uplog.1.jsonl"))
        except Exception as e:
            self.log(f"[save] 上行留档轮转失败: {e}")
        rec = {"ts": int(time.time()), "cmd": int(cmd), "seq": int(seq),
               "len": len(payload), "hex": payload.hex(), "enc": True}
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.up_count += 1
        except Exception as e:
            self.log(f"[save] 上行帧写盘失败（帧丢失）: {e}")

    # ------------------------------------------------------------ meta
    def _meta_path(self):
        return os.path.join(self.dir, "meta.json")

    def _write_meta(self):
        m = {"version": SCHEMA_VERSION,
             "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "login_count": self.login_count,
             "up_count": self.up_count}
        old_created = None
        if os.path.exists(self._meta_path()):
            try:
                om = json.load(open(self._meta_path(), encoding="utf-8"))
                old_created = om.get("created_at")
            except Exception as e:
                self.log(f"[save] 旧 meta created_at 读取失败: {e}")
        if old_created:
            m["created_at"] = old_created
        try:
            _atomic_write(self._meta_path(),
                          json.dumps(m, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception as e:
            self.log(f"[save] meta 原子写失败（重启后进度可能回滚）: {e}")

    def _bump_meta(self):
        """上行计数落到 meta（进程内累计，写盘频率低）。"""
        self._write_meta()

    # ------------------------------------------------------------ 快照
    def snapshot(self):
        """把 save/ 复制成 save-<时间戳>/，返回快照目录名。"""
        if not os.path.isdir(self.dir):
            return None
        name = "save-" + time.strftime("%Y%m%d-%H%M%S")
        dst = os.path.join(os.path.dirname(self.dir), name)
        shutil.copytree(self.dir, dst)
        self.log(f"[save] 快照 -> {name}")
        return name

    # ------------------------------------------------------------ 信息
    def info(self):
        p = self.baseline_path()
        if not os.path.exists(p):
            return "无存档（首次登录后自动创建）"
        try:
            n = len(json.load(open(p, encoding="utf-8")))
        except Exception:
            n = -1
        return f"基线 {n} 帧 / 登录 {self.login_count} 次 / 目录 {self.dir}"

    def close(self):
        try:
            self._write_meta()
        except Exception as e:
            self.log(f"[save] 关服时 meta 落盘失败: {e}")


# ------------------------------------------------------------------ 完整性
def verify_manifest(dir_path, files=None):
    """按 manifest.json 校验数据包完整性（Go `verifyManifest` 移植）。

    manifest 形如 {"schema":1,"files":{"corpus.json":{"sha256":"..","size":N}}}
    没有 manifest.json 时返回 (True, "skip")（旧包/手工目录仍可用）。
    """
    mp = os.path.join(dir_path, "manifest.json")
    if not os.path.exists(mp):
        return True, "no manifest (skip)"
    try:
        mf = json.load(open(mp, encoding="utf-8"))
    except Exception as e:
        return False, f"manifest.json 解析失败: {e}"
    names = files if files is not None else list((mf.get("files") or {}).keys())
    for name in names:
        e = (mf.get("files") or {}).get(name)
        if not e:
            continue
        fp = os.path.join(dir_path, name)
        if not os.path.exists(fp):
            return False, f"数据包缺文件 {name}"
        h = hashlib.sha256()
        with open(fp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != e.get("sha256"):
            return False, f"数据包校验失败 {name}（SHA256 不符，版本可能错配）"
    return True, f"{len(names)} 个文件校验通过"


def make_manifest(dir_path, names=MANIFEST_FILES):
    """生成 manifest.json（SHA256 + size），供 verify_manifest 校验。

    用途：语料被误改/换版本时能立刻发现，而不是等到客户端解析崩溃。
    """
    files = {}
    for name in names:
        p = os.path.join(dir_path, name)
        if not os.path.exists(p):
            continue
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        files[name] = {"sha256": h.hexdigest(), "size": os.path.getsize(p)}
    mf = {"schema": 1, "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
          "files": files}
    _atomic_write(os.path.join(dir_path, "manifest.json"),
                  json.dumps(mf, ensure_ascii=False, indent=1).encode("utf-8"))
    return len(files)


def verify_stub_integrity(here=HERE):
    """校验 stub 侧数据包完整性（若有 manifest）。返回 (ok, msg)。"""
    return verify_manifest(here)


# ------------------------------------------------------------------ CLI
def main():
    import sys
    sm = SaveManager(log=lambda s: print(s))
    cmd = sys.argv[1] if len(sys.argv) > 1 else "info"
    if cmd == "info":
        print("[*] " + sm.info())
        ok, msg = verify_stub_integrity()
        print(f"[*] 数据完整性: {'OK' if ok else 'FAIL'} ({msg})")
    elif cmd == "reset":
        print("[*] reset: " + ("已删除基线" if sm.reset() else "无基线可删"))
    elif cmd == "snapshot":
        n = sm.snapshot()
        print("[*] snapshot: " + (n or "无存档目录"))
    elif cmd == "manifest":
        n = make_manifest(HERE)
        print(f"[*] manifest.json 已生成: {n} 个文件")
        ok, msg = verify_stub_integrity()
        print(f"[*] 立即校验: {'OK' if ok else 'FAIL'} ({msg})")
    elif cmd == "verify":
        ok, msg = verify_stub_integrity()
        print(f"[*] 数据完整性: {'OK' if ok else 'FAIL'} ({msg})")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
