#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署级快照 / 回退 —— 把「能从零装起并运行的完整组合」整体固化。

快照的验收标准不是「配置备份」，而是**拿这一份包到新机器能重新部署**：
运行代码与入口、配置数据、协议、存档、设备端 frida、客户端安装包、资源包
和版本清单都在同一份 manifest 里，逐文件 sha256 可验证。参考 belfast 的
「一键固化」范式：固化的是**配对关系**（客户端 APK ↔ 资源版本 ↔ 配置 ↔ 存档
↔ 运行代码），manifest 记各层 sha256；回退时整组恢复，不逐层猜。

设计取舍（对齐 state_snapshot 的纪律）：
  - 纯 stdlib、原子写、不 import 业务运行时（CLI 独立进程）；
  - Web 面板、版本锁、diff、zip 导出全部复用本模块的同一套函数（单一真相源）；
  - **只增不改**：快照永不覆盖，官方更新后用新快照，旧快照永久保留可回退；
  - **恢复前必自动固化当前状态**（auto-before-restore-*），任何恢复都可再撤销；
  - **目录替换用「移走」不用「删除」**：被替换的改名为 *.replaced-<stamp>，可人工找回；
  - **L0 存档默认入包**——交付级快照要能恢复进度，隐私场景可 export --no-saves；
  - **L3 配置脱敏**：config.json 的 active_account 置空，避免把测试账号 ID 写进快照；
  - **L5 运行代码**取 Git 已跟踪成品（新机无 .git 时回退到白名单扫描），不收日志/抓包；
  - **L6/L7 从设备拉取**：APK 用 pm path 定位，资源从包外 files 目录拉，排除
    Cache/save_data/tombstone_* 这些运行时缓存与本地存档；**拉取直接落快照目录**，
    快照内 client/ 与 resources/ 是设备素材的唯一真相源，不设 deploy/ 中转缓存；
    部署时 provision 以快照为 source_root 直推设备（对齐奇点时代 source_paths）；
  - 固化前跑门禁（lint/doctor），只固化「已验证可玩」的状态，--force 可跳过；
  - 网络 IP/端口是运行时的，L3 只固化配置结构，不固化具体 IP，回退后重新探测。

用法::

    python nc.py freeze create   [--note X] [--layers L0,L1,L2,L3,L4,L5,L6,L7] [--force]
    python nc.py freeze list     [--json]
    python nc.py freeze verify   <name>
    python nc.py freeze restore  <name> [--yes] [--no-stop]
    python nc.py freeze delete   <name> [--yes]
    python nc.py freeze clean-replaced [--yes]
    python nc.py freeze diff     <a> [b]            # b=current 表示当前工作区
    python nc.py freeze export   <name> [--no-saves] [--out X.zip]
    python nc.py freeze lock     [--on|--off] [--status]
    python nc.py freeze guard                        # 校验当前状态是否偏离锁定快照
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = nc_bootstrap.ROOT
FREEZE_ROOT = os.path.join(ROOT, "freeze")
SCHEMA = 2
PREFIX = "freeze-"
AUTO_PREFIX = "auto-before-restore-"
REPLIED_SUFFIX = ".replaced"          # 完整名: <name>.replaced-<stamp>
# 版本锁状态独立存放：写进 config.json 会让 L3 快照立刻漂移，且和面板配置写入竞态。
LOCK_FILE = os.path.join(FREEZE_ROOT, "_lock.json")
# 导出包落 deploy/exports，不再放 server/state/saves/backups：
# 后者属于 L0 存档层，会把上一次十几 GB 的导出 zip 再收进下一次快照。
EXPORT_DIR = os.path.join(ROOT, "deploy", "exports")
CONFIG_FILE = os.path.join(ROOT, "server", "config.json")
# guard 只看「配置/协议/数据/运行代码」：L0 存档、L6/L7 设备资源随游玩变化，不是误改信号。
CORE_LAYERS = ("L1_data", "L2_proto", "L3_config", "L5_code")
# 素材真相源：快照内 client/ 与 resources/，没有 deploy/ 中转缓存。
# 需要读某份快照的素材时统一用 _asset_dir(snap_dir, kind)，不在各模块重建路径。
GAME_PKG = "com.sunborn.neuralcloud.cn"
RESOURCE_DIRS = (
    "audios", "bundles", "cs_script", "fx", "il2cpp", "media", "res", "videos",
)
# L8_auth：设备私有登录态。只取 SDK 真正依赖的三个目录（碧蓝航线实测
# shared_prefs+files 不够、必须含 databases 才能进大厅）；uid/gid 动态取，不写死。
AUTH_DIRS = ("shared_prefs", "files", "databases")
AUTH_TAR = "auth_state.tar"
AUTH_REMOTE_TAR = "/data/local/tmp/__nc_auth_state.tar"

# ---------------------------------------------------------------- 分层真相源
# kind:
#   tree/file —— source 是相对 ROOT 的目录/文件
#   repo      —— Git 已跟踪的运行代码与入口（无 .git 时按白名单扫描）
#   adb-apk   —— 从设备 pm path 拉安装包，直接落快照内 client/
#   adb-res   —— 从设备包外 files 目录拉资源，直接落快照内 resources/
# snapshot 列是快照内的相对路径（统一用 / 分隔，跨平台可读）。
LAYERS = {
    "L0_saves": {
        "desc": "账号存档（本机产生，默认入包）",
        "entries": [("server/state/saves", "saves", "tree")],
        "default": True,
    },
    "L1_data": {
        "desc": "配置表 / 协议 / 真值数据（随包快照）",
        "entries": [("server/data", "data", "tree")],
        "default": True,
    },
    "L2_proto": {
        "desc": "协议形状 + 客户端 Lua 补丁",
        "entries": [
            ("server/frame_format.json", "frame_format.json", "file"),
            ("gateway/lua", "lua", "tree"),
        ],
        "default": True,
    },
    "L3_config": {
        "desc": "服务端配置（脱敏，不含具体账号/IP）",
        "entries": [("server/config.json", "config.json", "file")],
        "default": True,
    },
    "L4_frida": {
        "desc": "设备端 frida-server 二进制（真机联调依赖）",
        "entries": [("gateway/frida", "frida", "tree")],
        "default": True,
    },
    "L5_code": {
        "desc": "运行代码 / 入口 / 运维面板（新机可从零启动）",
        "entries": [("", "code", "repo")],
        "default": True,
    },
    "L6_client": {
        "desc": "客户端安装包 APK（从设备拉取，随快照分发）",
        "entries": [("", "client", "adb-apk")],
        "default": True,
    },
    "L7_resources": {
        "desc": "客户端资源包 + 版本清单（从设备拉取，默认排除缓存/存档）",
        "entries": [("", "resources", "adb-res")],
        "default": True,
    },
    "L8_auth": {
        "desc": "设备侧 SDK 登录态缓存（shared_prefs/files/databases 的 tar，换机免重登）",
        "entries": [("", "auth", "adb-auth")],
        "default": True,
    },
}


# ---------------------------------------------------------------- 工具
def _now_tag():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _stamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _tree_hash(entries):
    """目录级稳定 hash：按 rel 排序后串接 rel + sha + bytes。"""
    h = hashlib.sha256()
    for rel, sha, size in sorted(entries, key=lambda e: e[0]):
        h.update(("%s:%s:%d\n" % (rel, sha, size)).encode("utf-8"))
    return h.hexdigest()


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _py_exe():
    """优先 py 启动器（装了项目依赖），避开 WorkBuddy 托管 Python。"""
    if os.name == "nt":
        try:
            p = subprocess.run(["py", "-c", "import sys;print(sys.executable)"],
                               capture_output=True, text=True, timeout=15)
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.strip().splitlines()[0]
        except Exception:
            pass
    return sys.executable


def _git_commit():
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             cwd=ROOT, capture_output=True, text=True, timeout=8)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _client_version():
    """从网关录制响应里取 ResVersion（客户端版本线索）；取不到返回空串。"""
    rec = os.path.join(ROOT, "gateway", "gateway_rec.json")
    if not os.path.isfile(rec):
        return ""
    try:
        with open(rec, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        m = re.search(r'\\?"ResVersion\\?"\s*:\s*\\?"([0-9][0-9.]*)\\?"', text)
        return m.group(1) if m else ""
    except OSError:
        return ""


def _load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def _asset_dir(snap_dir, kind):
    """快照内素材目录：kind=client|resources|auth。所有模块的唯一路径真相源。"""
    sub = {"client": "client", "resources": "resources", "auth": "auth"}.get(kind, "resources")
    return os.path.join(snap_dir, sub)


def _client_meta(snap_dir=None):
    """manifest 的 client 段：网关版本 + APK 版本 + 资源版本，一次记全。

    snap_dir 给定时从快照内素材目录读（create 时拉取直接落那里）；
    不给定时只返回网关版本线索，供只读场景兜底。
    """
    meta = {"res_version": _client_version(), "package": GAME_PKG}
    if not snap_dir:
        return meta
    apk = _load_json(os.path.join(_asset_dir(snap_dir, "client"), "client_meta.json"))
    if apk:
        meta["apk_version_name"] = apk.get("version_name", "")
        meta["apk_version_code"] = apk.get("version_code", "")
        meta["apk_files"] = apk.get("apk_files", [])
    res = _load_json(os.path.join(_asset_dir(snap_dir, "resources"), "resource_meta.json"))
    if res:
        meta["resource_version"] = res.get("version", "")
        meta["resource_bytes"] = res.get("bytes", 0)
    if not meta.get("resource_version"):
        # 兜底：直接读快照内版本清单，meta 缺失时也能给快照命名。
        vp = os.path.join(_asset_dir(snap_dir, "resources"), "files", "version.txt")
        if os.path.isfile(vp):
            try:
                txt = open(vp, "r", encoding="utf-8", errors="replace").read().strip()
                try:
                    txt = json.loads(txt).get("version", txt)
                except (ValueError, AttributeError):
                    pass
                meta["resource_version"] = str(txt)[:80]
            except OSError:
                pass
    return meta


# ---------------------------------------------------------------- adb 真值源
def _adb_serial():
    """与 start_offline 一致：NC_DEVICE 优先，否则取第一台在线设备。"""
    forced = os.environ.get("NC_DEVICE", "").strip()
    if forced:
        return forced
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True,
                             errors="replace", timeout=12)
        for line in (out.stdout or "").splitlines()[1:]:
            m = re.match(r"^(\S+)\s+device$", line.strip())
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _adb_base():
    serial = _adb_serial()
    return ["adb", "-s", serial] if serial else ["adb"]


def _adb_run(args, timeout=180):
    try:
        p = subprocess.run(_adb_base() + list(args), capture_output=True,
                           text=True, errors="replace", timeout=timeout)
    except Exception as e:
        raise RuntimeError("adb 调用失败: %s" % e)
    if p.returncode != 0:
        raise RuntimeError("adb 失败: %s\n%s" %
                           (" ".join(args), (p.stderr or p.stdout or "")[-400:]))
    return p.stdout or ""


def _fetch_client(snap_dir):
    """从设备 pm path 拉 APK，直接落快照内 client/，返回 meta。无中转缓存。"""
    dst = _asset_dir(snap_dir, "client")
    os.makedirs(dst, exist_ok=True)
    if not _adb_serial():
        raise RuntimeError("L6_client 需要设备在线拉取 APK；当前无 adb 设备")

    pm = _adb_run(["shell", "pm", "path", GAME_PKG], timeout=40)
    paths = []
    for line in pm.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            p = line.split(":", 1)[1].strip()
            if p:
                paths.append(p)
    if not paths:
        raise RuntimeError("设备上未安装 %s，无法固化安装包" % GAME_PKG)

    info = _adb_run(["shell", "dumpsys", "package", GAME_PKG], timeout=40)
    vn = re.search(r"versionName=([^\s]+)", info)
    vc = re.search(r"versionCode=(\d+)", info)
    names = []
    for i, remote in enumerate(paths):
        name = "base.apk" if i == 0 else "split-%d.apk" % i
        local = os.path.join(dst, name)
        _adb_run(["pull", remote, local], timeout=900)
        if not os.path.isfile(local) or os.path.getsize(local) == 0:
            raise RuntimeError("APK 拉取为空: %s" % remote)
        names.append(name)
    meta = {
        "schema": 1, "package": GAME_PKG,
        "version_name": vn.group(1) if vn else "",
        "version_code": vc.group(1) if vc else "",
        "apk_files": names, "source": "device pm path",
        "prepared_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write(os.path.join(dst, "client_meta.json"),
                  json.dumps(meta, ensure_ascii=False, indent=2))
    return meta


def _fetch_resources(snap_dir):
    """从设备包外 files 拉资源，直接落快照内 resources/，返回 meta。无中转缓存。"""
    dst = _asset_dir(snap_dir, "resources")
    files_root = os.path.join(dst, "files")
    os.makedirs(files_root, exist_ok=True)
    if not _adb_serial():
        raise RuntimeError("L7_resources 需要设备在线拉取资源；当前无 adb 设备")

    remote_root = "/sdcard/Android/data/%s/files" % GAME_PKG
    _adb_run(["pull", remote_root + "/version.txt",
              os.path.join(files_root, "version.txt")], timeout=120)
    for d in RESOURCE_DIRS:
        print("[*] 拉取资源 %s ..." % d)
        _adb_run(["pull", remote_root + "/" + d,
                  os.path.join(files_root, d)], timeout=3600)
    version = ""
    vp = os.path.join(files_root, "version.txt")
    if os.path.isfile(vp):
        try:
            version = _load_json(vp).get("version", "")
        except Exception:
            version = ""
    if not version and os.path.isfile(vp):
        with open(vp, "r", encoding="utf-8", errors="replace") as f:
            version = f.read().strip()[:80]
    count = 0
    size = 0
    for base, _dirs, files in os.walk(files_root):
        for name in files:
            if name.endswith((".tmp", ".pyc")):
                continue
            p = os.path.join(base, name)
            count += 1
            size += os.path.getsize(p)
    meta = {
        "schema": 1, "package": GAME_PKG, "version": version,
        "root": "files", "dirs": list(RESOURCE_DIRS),
        "file_count": count, "bytes": size,
        "source": "device /sdcard/Android/data/<pkg>/files",
        "prepared_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write(os.path.join(dst, "resource_meta.json"),
                  json.dumps(meta, ensure_ascii=False, indent=2))
    return meta


def _auth_uid_gid():
    """取设备上游戏数据目录的 uid:gid（换机/重装会变，绝不写死）。"""
    out = _adb_run(["shell", "su -c 'stat -c \\%u:\\%g /data/data/{}'".format(GAME_PKG)],
                   timeout=20)
    return out.strip().splitlines()[0].strip() if out.strip() else ""


def _fetch_auth(snap_dir):
    """从设备私有目录拉 SDK 登录态，落快照内 auth/auth_state.tar。

    必须 force-stop 后打包：运行中 SDK 会用内存旧值覆盖 prefs（碧蓝航线坑）。
    只取 shared_prefs/files/databases——databases 里才有真正的登录态，缺它
    还原后仍弹登录页（实测）。
    """
    dst = _asset_dir(snap_dir, "auth")
    os.makedirs(dst, exist_ok=True)
    if not _adb_serial():
        raise RuntimeError("L8_auth 需要设备在线拉取登录态；当前无 adb 设备")

    # su -c 里整条命令作为单个 argv（1.0.26 兼容），路径全 ASCII。
    data = "/data/data/%s" % GAME_PKG
    missing = [d for d in AUTH_DIRS if not _adb_run(
        ["shell", "su -c '[ -d %s/%s ] && echo y'" % (data, d)],
        timeout=15).strip()]
    if missing:
        raise RuntimeError("设备缺登录态目录 %s（游戏未登录过？）" % missing)

    _adb_run(["shell", "am force-stop %s" % GAME_PKG], timeout=30)
    # tar 落 /data/local/tmp（shell 可 pull），远端中间包用完即删。
    parts = " ".join(AUTH_DIRS)
    _adb_run(["shell", "su -c 'cd %s && tar -cf %s %s'" %
              (data, AUTH_REMOTE_TAR, parts)], timeout=120)
    local = os.path.join(dst, AUTH_TAR)
    _adb_run(["pull", AUTH_REMOTE_TAR, local], timeout=120)
    _adb_run(["shell", "rm -f %s" % AUTH_REMOTE_TAR], timeout=20)
    if not os.path.isfile(local) or os.path.getsize(local) == 0:
        raise RuntimeError("登录态 tar 拉取为空")

    meta = {
        "schema": 1, "package": GAME_PKG, "dirs": list(AUTH_DIRS),
        "bytes": os.path.getsize(local), "tar": AUTH_TAR,
        "source": "device /data/data/<pkg>/{shared_prefs,files,databases}",
        "prepared_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write(os.path.join(dst, "auth_meta.json"),
                  json.dumps(meta, ensure_ascii=False, indent=2))
    return meta


# ---------------------------------------------------------------- 代码清单
_REPO_SKIP_DIRS = {
    "freeze", "deploy", "reports", "analysis", "docs", "_archive",
    "__pycache__", "logs", "captures", "state", "data", "lua", "frida",
}
_REPO_SKIP_PREFIXES = (
    "server/data/", "server/state/", "server/logs/", "server/captures/",
    "gateway/lua/", "gateway/frida/", "gateway/logs/",
    "freeze/", "deploy/", "reports/", "analysis/", "docs/", "_archive/",
)
_REPO_SKIP_FILES = {"server/config.json", "server/frame_format.json"}
_REPO_ROOT_FILES = (
    "README.md", "requirements.txt", "project_manifest.json",
    "nc.py", "nc_bootstrap.py", "run.bat", "run.sh", "run_headless.bat",
    "setup.bat", "setup.sh", ".gitignore",
)


def _repo_files():
    """L5 的真相源：Git 已跟踪成品；无 .git 时按白名单扫描（不收中间产物）。"""
    try:
        p = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                           capture_output=True, timeout=20)
        if p.returncode == 0:
            files = [x.decode("utf-8", "replace").replace("\\", "/")
                     for x in p.stdout.split(b"\0") if x]
            out = []
            for rel in sorted(files):
                if rel in _REPO_SKIP_FILES or rel.startswith(_REPO_SKIP_PREFIXES):
                    continue
                if any(part in _REPO_SKIP_DIRS for part in rel.split("/")[:-1]):
                    continue
                if os.path.isfile(os.path.join(ROOT, rel.replace("/", os.sep))):
                    out.append(rel)
            if out:
                return out
    except Exception:
        pass
    # 无 .git 兜底：只扫发布必需目录，跳过状态/数据/日志等独立层。
    out = [n for n in _REPO_ROOT_FILES
           if os.path.isfile(os.path.join(ROOT, n))]
    for top in ("server", "gateway", "tools"):
        for base, dirs, files in os.walk(os.path.join(ROOT, top)):
            dirs[:] = [d for d in dirs if d not in _REPO_SKIP_DIRS]
            for name in files:
                if name.endswith((".pyc", ".tmp", ".log")):
                    continue
                rel = os.path.relpath(os.path.join(base, name), ROOT).replace("\\", "/")
                if rel in _REPO_SKIP_FILES or rel.startswith(_REPO_SKIP_PREFIXES):
                    continue
                out.append(rel)
    return sorted(out)


def _hash_tree_entries(tree, snap_dir, rel_prefix):
    """对已在快照内的素材目录逐文件算 hash，返回 (snapshot_rel, sha256, bytes)。"""
    out = []
    if not os.path.isdir(tree):
        return out
    for base, dirs, files in os.walk(tree):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith((".pyc", ".tmp")):
                continue
            p = os.path.join(base, name)
            rel = rel_prefix + "/" + os.path.relpath(p, tree).replace("\\", "/")
            out.append((rel, _sha256_file(p), os.path.getsize(p)))
    return out


def _copy_repo_entries(snap_dir):
    out = []
    for rel in _repo_files():
        src = os.path.join(ROOT, rel.replace("/", os.sep))
        dst = os.path.join(snap_dir, "code", rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        out.append(("code/" + rel, _sha256_file(dst), os.path.getsize(dst)))
    return out


def _sanitize_config(src, dst):
    """config.json 脱敏：active_account 置空，避免测试账号 ID 入快照。"""
    try:
        with open(src, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["active_account"] = ""
        _atomic_write(dst, json.dumps(data, ensure_ascii=False, indent=2))
        return True
    except (OSError, ValueError) as e:
        print("[!] config.json 脱敏失败，跳过该文件: %s" % e)
        return False


def _copy_entry(src_abs, dst_abs, kind, layer, snap_dir):
    """复制一个条目到快照目录，返回 [(snapshot_rel, sha256, bytes)]。

    rel 相对**快照目录**（不是 FREEZE_ROOT），这样 verify/restore 用
    os.path.join(snap_dir, rel) 能直接定位，不会多套一层快照名。
    """
    out = []
    if kind == "repo":
        return _copy_repo_entries(snap_dir)
    if kind in ("adb-apk", "adb-res", "adb-auth"):
        # 素材已在快照内（create 的 stage 阶段直接落这里），只遍历算 hash。
        prefix = os.path.relpath(dst_abs, snap_dir).replace("\\", "/")
        return _hash_tree_entries(dst_abs, snap_dir, prefix)
    if not os.path.exists(src_abs):
        return out
    if kind == "file":
        if layer == "L3_config":
            if not _sanitize_config(src_abs, dst_abs):
                return out
        else:
            shutil.copy2(src_abs, dst_abs)
        rel = os.path.relpath(dst_abs, snap_dir).replace("\\", "/")
        out.append((rel, _sha256_file(dst_abs), os.path.getsize(dst_abs)))
        return out
    # tree：整棵复制，跳过 __pycache__ / pyc / 临时文件
    def ignore(dirname, names):
        return [n for n in names if n == "__pycache__" or n.endswith((".pyc", ".tmp"))]
    shutil.copytree(src_abs, dst_abs, ignore=ignore, dirs_exist_ok=True)
    for base, _dirs, files in os.walk(dst_abs):
        for name in files:
            p = os.path.join(base, name)
            rel = os.path.relpath(p, snap_dir).replace("\\", "/")
            out.append((rel, _sha256_file(p), os.path.getsize(p)))
    return out


def _run_verify():
    """固化前门禁：返回 (ok, detail)。失败时 --force 可跳过。"""
    try:
        out = subprocess.run(
            [_py_exe(), os.path.join(ROOT, "nc.py"), "verify", "run", "lint,doctor"],
            cwd=ROOT, capture_output=True, text=True, timeout=180)
        # verify run 无 --json；判据是退出码 + "[OK] doctor" 行
        ok = out.returncode == 0 and "[OK] doctor" in (out.stdout or "")
        return ok, (out.stdout or out.stderr or "")[-400:]
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------- 固化
def _normalize_layers(layers):
    """CLI/面板允许写 L0..L7 简写，内部统一映射到 LAYERS 的层名。"""
    if not layers:
        return None
    alias = {k.split("_", 1)[0]: k for k in LAYERS}
    out = []
    for raw in layers:
        x = str(raw).strip()
        x = alias.get(x, x)
        if x not in out:
            out.append(x)
    return out


def create(note="", layers=None, force=False, name=None):
    """创建一份版本快照，返回 manifest dict。L6/L7 每次都从设备直拉入快照。"""
    os.makedirs(FREEZE_ROOT, exist_ok=True)
    if not force:
        ok, detail = _run_verify()
        if not ok:
            raise RuntimeError("门禁未通过，拒绝固化（--force 可跳过）:\n%s" % detail)
    chosen = _normalize_layers(layers) or [k for k, v in LAYERS.items() if v["default"]]
    unknown = [x for x in chosen if x not in LAYERS]
    if unknown:
        raise ValueError("未知层: %s（可选 %s）" % (", ".join(unknown), ", ".join(LAYERS)))
    # 先在临时目录落 L6/L7（设备素材唯一真相源），从拉取结果读版本命名快照。
    # 不用临时目录的话，命名前就要确定 snap_dir，而版本只有拉完才知道。
    stage = os.path.join(FREEZE_ROOT, ".stage-" + _stamp())
    if os.path.exists(stage):
        shutil.rmtree(stage)
    os.makedirs(stage)
    try:
        if "L6_client" in chosen:
            _fetch_client(stage)
        if "L7_resources" in chosen:
            _fetch_resources(stage)
        if "L8_auth" in chosen:
            _fetch_auth(stage)
        client = _client_meta(stage)
        version_tag = (client.get("resource_version") or client.get("res_version") or
                       client.get("apk_version_name") or "unknown")
        snap_name = name or ("%s%s-%s" % (PREFIX, _now_tag(), version_tag))
        snap_dir = os.path.join(FREEZE_ROOT, snap_name)
        if os.path.exists(snap_dir):
            raise FileExistsError("快照已存在: %s" % snap_name)
        os.replace(stage, snap_dir)  # 拉取结果直接成为快照，零中转复制
    except Exception:
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)
        raise

    entries = []
    layer_meta = {}
    for layer in chosen:
        spec = LAYERS[layer]
        layer_entries = []
        for src_rel, snap_rel, kind in spec["entries"]:
            src_abs = os.path.join(ROOT, src_rel.replace("/", os.sep))
            dst_abs = os.path.join(snap_dir, snap_rel.replace("/", os.sep))
            layer_entries.extend(_copy_entry(src_abs, dst_abs, kind, layer, snap_dir))
        entries.extend(layer_entries)
        # 用快照内相对路径（saves/… data/… lua/…）归属层，避免误计其它层
        layer_meta[layer] = {
            "desc": spec["desc"],
            "files": len(layer_entries),
            "bytes": sum(e[2] for e in layer_entries),
        }

    # 目录级稳定 hash：按 relpath 排序后串接 rel + sha + bytes，再求 sha
    h = hashlib.sha256()
    rels = sorted(entries, key=lambda e: e[0])
    for rel, sha, size in rels:
        h.update(("%s:%s:%d\n" % (rel, sha, size)).encode("utf-8"))
    manifest = {
        "schema": SCHEMA,
        "id": snap_name,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "note": note,
        "client": client,
        "git_commit": _git_commit(),
        "layers": chosen,
        "layer_meta": layer_meta,
        "tree_sha256": h.hexdigest(),
        "entries": [{"rel": r, "sha256": s, "bytes": b} for r, s, b in rels],
        "active": True,
    }
    # 激活标记：只让「能一键部署」的最优快照当 active。
    # 轻量快照（不含 L6/L7）不抢占含素材快照的 active，否则 provision 取到
    # 无素材的 active 会误判「使用设备现有版本」，换机后无法一键部署。
    has_assets = "L6_client" in chosen or "L7_resources" in chosen
    manifest["active"] = True
    old_active = next((x for x in list_all()
                       if x.get("active") and not x.get("auto") and
                       x["name"] != snap_name), None)
    if not has_assets and old_active:
        old_layers = set(old_active.get("layers") or [])
        if "L6_client" in old_layers or "L7_resources" in old_layers:
            manifest["active"] = False  # 保留含素材快照为 active
    _atomic_write(os.path.join(snap_dir, "manifest.json"),
                  json.dumps(manifest, ensure_ascii=False, indent=2))
    if manifest["active"]:
        for other in list_all():
            if other["name"] == snap_name:
                continue
            mp = os.path.join(FREEZE_ROOT, other["name"], "manifest.json")
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("active"):
                    d["active"] = False
                    _atomic_write(mp, json.dumps(d, ensure_ascii=False, indent=2))
            except (OSError, ValueError):
                pass
    return manifest


def list_all():
    """列出所有快照（含自动安全网），按名字倒序。"""
    if not os.path.isdir(FREEZE_ROOT):
        return []
    out = []
    for name in sorted(os.listdir(FREEZE_ROOT), reverse=True):
        mp = os.path.join(FREEZE_ROOT, name, "manifest.json")
        if not os.path.isfile(mp):
            continue
        try:
            with open(mp, "r", encoding="utf-8") as f:
                m = json.load(f)
            out.append({
                "name": name,
                "created_at": m.get("created_at"),
                "note": m.get("note", ""),
                "client": ((m.get("client") or {}).get("resource_version") or
                           (m.get("client") or {}).get("res_version") or ""),
                "git_commit": m.get("git_commit", ""),
                "layers": m.get("layers", []),
                "active": bool(m.get("active")),
                "auto": name.startswith(AUTO_PREFIX),
                "bytes": sum(x.get("bytes", 0) for x in m.get("entries", [])),
            })
        except (OSError, ValueError):
            out.append({"name": name, "created_at": None, "broken": True})
    return out


def _resolve(name):
    d = os.path.join(FREEZE_ROOT, name)
    if not os.path.isdir(d):
        # 允许前缀匹配
        hits = sorted((n for n in os.listdir(FREEZE_ROOT)
                       if n.startswith(name)), reverse=True) if os.path.isdir(FREEZE_ROOT) else []
        if not hits:
            raise FileNotFoundError("快照不存在: %s" % name)
        name = hits[0]
        d = os.path.join(FREEZE_ROOT, name)
    mp = os.path.join(d, "manifest.json")
    if not os.path.isfile(mp):
        raise FileNotFoundError("快照缺 manifest.json: %s" % name)
    return name, d, mp


def quick_check(name):
    """轻量预检：结构可用即可，不重算逐文件 sha256（全量校验留给 verify）。

    检查 manifest 存在、schema 正确、manifest 声明的每个 entry 物理文件都在。
    不比 hash——磁盘位翻转属于 verify 的职责，这里只拦「快照文件缺失/结构坏」
    这类会让回退/导出直接失败的问题。旧快照的代码层与 manifest 记录 hash 不同
    时仍可通过（那是内容更新，不是结构损坏）。
    """
    name, d, mp = _resolve(name)
    if not os.path.isfile(mp):
        raise RuntimeError("快照 %s 缺 manifest.json" % name)
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)
    if m.get("schema") != SCHEMA:
        raise RuntimeError("快照 schema 不认识: %s" % m.get("schema"))
    missing = [e.get("rel", "?") for e in m.get("entries", [])
               if not os.path.isfile(os.path.join(d, (e.get("rel") or "").replace("/", os.sep)))]
    return {"name": name, "entries": len(m.get("entries", [])),
            "ok": not missing, "missing": missing[:20]}


def verify(name):
    """校验快照完整性：重算每个 entry 的 sha256 + 目录级 hash（手动深检用）。"""
    name, d, mp = _resolve(name)
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)
    if m.get("schema") != SCHEMA:
        raise ValueError("快照 schema 不认识: %s" % m.get("schema"))
    bad = []
    for e in m.get("entries", []):
        p = os.path.join(d, e["rel"].replace("/", os.sep))
        if not os.path.isfile(p):
            bad.append({"rel": e["rel"], "error": "missing"})
            continue
        sha = _sha256_file(p)
        if sha != e.get("sha256"):
            bad.append({"rel": e["rel"], "error": "sha256 mismatch"})
    h = hashlib.sha256()
    for e in sorted(m.get("entries", []), key=lambda x: x["rel"]):
        h.update(("%s:%s:%d\n" % (e["rel"], e["sha256"], e["bytes"])).encode("utf-8"))
    tree_ok = h.hexdigest() == m.get("tree_sha256")
    return {"name": name, "entries": len(m.get("entries", [])),
            "bad": bad, "tree_ok": tree_ok, "ok": not bad and tree_ok}


def restore(name, yes=False, no_stop=False, keep_safety=True, force=False):
    """回退到某快照；先自动固化当前状态作为撤销点。"""
    name, d, mp = _resolve(name)
    qc = quick_check(name)
    if not qc["ok"]:
        raise RuntimeError("快照结构不完整，拒绝回退: 缺 %s" % qc["missing"][:5])
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)

    # 版本锁护栏：锁定版本只能回退到同版本的快照，防止跨版本把配对打乱。
    # 配置已漂移正是回退要修的问题，故这里只校验客户端版本，不拦 drift。
    gl = guard()
    if gl["enabled"] and not force:
        target_ver = ((m.get("client") or {}).get("resource_version") or
                      (m.get("client") or {}).get("res_version", ""))
        locked = gl.get("locked_version") or ""
        if locked and target_ver != locked:
            raise RuntimeError("版本锁阻止跨版本回退：锁定 %s，目标 %s（确认请用 --force）"
                               % (locked, target_ver or "<未知>"))

    # 1) 停三服（防在线写）
    if not no_stop:
        print("[*] 停止三服 ...")
        try:
            subprocess.run([sys.executable, os.path.join(ROOT, "nc.py"), "serve", "stop"],
                           cwd=ROOT, timeout=60)
        except Exception as e:
            print("[!] 停服失败（继续回退）: %s" % e)

    # 2) 恢复前自动固化当前状态（撤销点）
    # L6/L7 是设备资源的本地缓存镜像，回退时会被快照自身整组替换，
    # 再复制一份十几 GB 的安全网没有新增可撤销信息，故自动排除。
    safety = None
    if keep_safety:
        safety_name = "%s%s" % (AUTO_PREFIX, _now_tag())
        safety_layers = [x for x in m.get("layers", [])
                         if x not in ("L6_client", "L7_resources")] or None
        try:
            create(name=safety_name, force=True, layers=safety_layers,
                   note="恢复 %s 前的自动安全网" % name)
            safety = safety_name
            print("[*] 已自动固化当前状态 -> %s" % safety_name)
        except Exception as e:
            print("[!] 自动安全网创建失败（继续回退）: %s" % e)

    stamp = _stamp()
    replaced = []
    written = 0

    # 快照条目 rel 是相对快照根的路径（config.json / data/… / code/… / client/…），
    # 按 rel 的顶层统一恢复，target 由一张真相表映射，避免 create/restore 两套约定。
    # code 是逐文件覆盖（不能把整个 ROOT 改名），其余顶层是整棵替换。
    top_targets = {
        "config.json": ("server/config.json", True),   # True = 脱敏文件，回退时保留本地 active_account
        "frame_format.json": ("server/frame_format.json", False),
        "data": ("server/data", False),
        "lua": ("gateway/lua", False),
        "saves": ("server/state/saves", False),
        "frida": ("gateway/frida", False),
        # L6/L7 素材（client/resources）不再落地到 deploy 缓存：它们留在快照里，
        # 部署时 provision 直接以快照为 source_root 推设备（见 deploy_to_device）。
    }
    tops = sorted({e["rel"].split("/", 1)[0] for e in m.get("entries", [])})
    for top in tops:
        if top == "code":
            for e in m.get("entries", []):
                rel = e.get("rel", "")
                if not rel.startswith("code/"):
                    continue
                repo_rel = rel[len("code/"):]
                dst = os.path.join(ROOT, repo_rel.replace("/", os.sep))
                src = os.path.join(d, rel.replace("/", os.sep))
                if os.path.exists(dst):
                    prev = "%s%s-%s" % (dst, REPLIED_SUFFIX, stamp)
                    os.rename(dst, prev)
                    replaced.append(prev)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                written += 1
            continue
        if top not in top_targets:
            continue
        target_rel, is_sanitized = top_targets[top]
        src = os.path.join(d, top)
        dst = os.path.join(ROOT, target_rel.replace("/", os.sep))
        prev = None
        if os.path.exists(dst):
            # 后缀必须与 clean_replaced() 的匹配规则一致（.replaced-<stamp>），
            # 否则「移走」的备份无人认领、越积越多。
            prev = "%s%s-%s" % (dst, REPLIED_SUFFIX, stamp)
            os.rename(dst, prev)
            replaced.append(prev)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if is_sanitized:
                # 脱敏文件回退：若本地已有 config，保留其 active_account
                old_active = ""
                read_from = prev if (prev and os.path.isfile(prev)) else None
                if read_from:
                    try:
                        with open(read_from, "r", encoding="utf-8") as f:
                            old_active = (json.load(f).get("active_account") or "")
                    except Exception:
                        pass
                with open(src, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if old_active:
                    cfg["active_account"] = old_active
                _atomic_write(dst, json.dumps(cfg, ensure_ascii=False, indent=2))
            else:
                shutil.copy2(src, dst)
        written += 1

    # 4) 激活标记
    for other in list_all():
        mp2 = os.path.join(FREEZE_ROOT, other["name"], "manifest.json")
        try:
            with open(mp2, "r", encoding="utf-8") as f:
                o = json.load(f)
            o["active"] = (other["name"] == name)
            _atomic_write(mp2, json.dumps(o, ensure_ascii=False, indent=2))
        except (OSError, ValueError):
            pass
    has_device = any(x in m.get("layers", []) for x in ("L6_client", "L7_resources"))
    return {"restored": name, "entries": written, "safety": safety,
            "replaced": [os.path.relpath(p, ROOT) for p in replaced],
            "hint": ("请运行 python nc.py provision fix 从快照把 APK/资源部署到设备；"
                     "再运行 run.bat / run.sh 重启服务" if has_device else
                     "请运行 run.bat / run.sh 重启服务，然后重开游戏")}


def delete(name, yes=False):
    name, d, _mp = _resolve(name)
    shutil.rmtree(d)
    return {"deleted": name}


def deploy_to_device(name=None, progress=None):
    """一键部署：以快照为唯一素材源，直接把 APK/资源/frida 推到设备。

    供面板「一键部署到设备」按钮调用。快照内 client/ 与 resources/ 是素材
    唯一真相源（对齐奇点时代 source_paths）：不复制、不经 deploy/ 中转，
    把快照目录作为 source_root 传给 provision，同一套逻辑直推设备。
    """
    def _emit(stage, ok, detail):
        if progress:
            try:
                progress({"stage": stage, "ok": bool(ok), "detail": str(detail)})
            except Exception:
                pass

    if not name:
        active = next((x for x in list_all()
                       if x.get("active") and not x.get("auto")), None)
        if not active:
            raise RuntimeError("没有激活快照，请先固化或指定快照名")
        name = active["name"]
    name, d, mp = _resolve(name)
    # 轻量预检即可：部署是只读操作（从快照读文件推设备），不改 PC 工作区，
    # 不需要逐文件重算 sha256（那要 8 分钟）。完整性校验留给 freeze verify。
    qc = quick_check(name)
    if not qc["ok"]:
        raise RuntimeError("快照结构不完整，无法部署: 缺 %s" % qc["missing"][:5])
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)
    layers = set(m.get("layers", []))
    has_client = "L6_client" in layers and os.path.isdir(_asset_dir(d, "client"))
    has_res = "L7_resources" in layers and os.path.isdir(_asset_dir(d, "resources"))
    if not has_client and not has_res:
        raise RuntimeError("快照 %s 不含 APK/资源层（L6/L7），无法一键部署到设备" % name)
    _emit("source", True, "素材源: %s（快照直推，轻量预检跳过全量校验）" % name)

    # adb 通道门禁：版本混用 / 无设备 / 多设备会大流卡死，先拦。
    import provision as PV
    ch_ok, ch_detail = PV.check_adb_channel()
    _emit("adb_channel", ch_ok, ch_detail)
    if not ch_ok:
        raise RuntimeError("adb 通道预检失败: %s" % ch_detail)

    # 快照目录即素材源；provision 的 client/resources 步直接读它，零复制。
    steps_box = []

    def _pv_progress(step):
        steps_box.append(step)
        _emit("provision:" + step.get("step", "?"),
              step.get("ok"), step.get("detail", ""))

    r = PV.provision(fix=True, source_root=d, progress=_pv_progress,
                     require_assets=True)
    return {
        "ok": bool(r.get("ok")), "snapshot": name,
        "source_root": os.path.relpath(d, ROOT),
        "steps": r.get("steps", steps_box), "blocking": r.get("blocking", []),
        "next": r.get("next", ""),
    }


def clean_replaced(yes=False):
    """清理散落在项目里的 *.replaced-<stamp> 备份目录/文件。"""
    removed = []
    for base, dirs, files in os.walk(ROOT):
        if ".git" in base.split(os.sep):
            continue
        for n in dirs + files:
            if REPLIED_SUFFIX + "-" in n:
                p = os.path.join(base, n)
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                    removed.append(os.path.relpath(p, ROOT))
                except OSError:
                    pass
    return {"removed": removed}


# ---------------------------------------------------------------- M4: 快照 diff
_REL_LAYER = {
    "config.json": "L3_config",
    "frame_format.json": "L2_proto",
    "lua": "L2_proto",
    "data": "L1_data",
    "saves": "L0_saves",
    "frida": "L4_frida",
    "code": "L5_code",
    "client": "L6_client",
    "resources": "L7_resources",
}


def _layer_of_rel(rel):
    return _REL_LAYER.get(rel.split("/", 1)[0], "")


def _current_entries(layers=None):
    """算当前工作区对应层的 entries（不落盘），供 diff / guard 用。

    L6/L7 素材的唯一真相源是激活快照（工作区不再有 deploy 缓存），
    因此这两层从激活快照读；其余层仍读当前工作区。
    """
    chosen = layers or [k for k, v in LAYERS.items() if v["default"]]
    out = []
    asset_root = None
    if "L6_client" in chosen or "L7_resources" in chosen:
        active = next((x for x in list_all()
                       if x.get("active") and not x.get("auto")), None)
        if active:
            asset_root, _mp = _resolve(active["name"])
    for layer in chosen:
        spec = LAYERS.get(layer)
        if not spec:
            continue
        if layer == "L5_code":
            out.extend(("code/" + r, _sha256_file(os.path.join(ROOT, r.replace("/", os.sep))),
                        os.path.getsize(os.path.join(ROOT, r.replace("/", os.sep))))
                       for r in _repo_files()
                       if os.path.isfile(os.path.join(ROOT, r.replace("/", os.sep))))
            continue
        if layer in ("L6_client", "L7_resources"):
            if asset_root:
                kind = "client" if layer == "L6_client" else "resources"
                out.extend(_hash_tree_entries(_asset_dir(asset_root, kind),
                                              asset_root, kind))
            continue
        for src_rel, snap_rel, kind in spec["entries"]:
            src = os.path.join(ROOT, src_rel.replace("/", os.sep))
            if not os.path.exists(src):
                continue
            if kind == "file":
                if layer == "L3_config":
                    try:
                        with open(src, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        data["active_account"] = ""
                        blob = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                        out.append((snap_rel, hashlib.sha256(blob).hexdigest(), len(blob)))
                    except (OSError, ValueError):
                        pass
                else:
                    out.append((snap_rel, _sha256_file(src), os.path.getsize(src)))
                continue
            for base, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for name in files:
                    if name.endswith((".pyc", ".tmp")):
                        continue
                    p = os.path.join(base, name)
                    rel = snap_rel + "/" + os.path.relpath(p, src).replace("\\", "/")
                    out.append((rel, _sha256_file(p), os.path.getsize(p)))
    return sorted(out, key=lambda e: e[0])


def _entries_for(ref, layers=None):
    if ref == "current":
        return _current_entries(layers)
    _name, _d, mp = _resolve(ref)
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)
    items = [(e["rel"], e["sha256"], e["bytes"]) for e in m.get("entries", [])]
    if layers:
        keep = set(layers)
        items = [e for e in items if _layer_of_rel(e[0]) in keep]
    return sorted(items, key=lambda e: e[0])


def diff(a, b="current"):
    """对比两份状态（快照↔快照，或快照↔当前工作区）。"""
    ma = {rel: (sha, size) for rel, sha, size in _entries_for(a)}
    mb = {rel: (sha, size) for rel, sha, size in _entries_for(b, _layers_of(a))}
    added, removed, changed = [], [], []
    same = 0
    for rel in sorted(set(mb) - set(ma)):
        added.append({"rel": rel, "layer": _layer_of_rel(rel),
                      "sha256": mb[rel][0], "bytes": mb[rel][1]})
    for rel in sorted(set(ma) - set(mb)):
        removed.append({"rel": rel, "layer": _layer_of_rel(rel),
                        "sha256": ma[rel][0], "bytes": ma[rel][1]})
    for rel in sorted(set(ma) & set(mb)):
        if ma[rel] == mb[rel]:
            same += 1
        else:
            changed.append({"rel": rel, "layer": _layer_of_rel(rel),
                            "old": ma[rel][0], "new": mb[rel][0],
                            "old_bytes": ma[rel][1], "new_bytes": mb[rel][1]})
    return {"a": a, "b": b, "same": same,
            "added": added, "removed": removed, "changed": changed,
            "summary": {"added": len(added), "removed": len(removed),
                        "changed": len(changed), "same": same},
            "ok": bool(added or removed or changed)}


def _layers_of(ref):
    """从快照 manifest 取层清单；current 返回 None（用默认层）。"""
    if ref == "current":
        return None
    _name, _d, mp = _resolve(ref)
    try:
        with open(mp, "r", encoding="utf-8") as f:
            return json.load(f).get("layers") or None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- 导出布局
DEPLOY_ROOT = "NC-Harbor"


def _deploy_rel(snap_rel):
    """快照内 rel → 解压后可直接部署的路径（单一映射，restore 与 export 共用口径）。"""
    rel = snap_rel.replace("\\", "/")
    if rel.startswith("/") or ".." in rel.split("/"):
        raise ValueError("非法快照路径: %s" % rel)
    top, sep, rest = rel.partition("/")
    if top == "code":
        return DEPLOY_ROOT + "/" + rest if sep else DEPLOY_ROOT
    if top == "client":
        return DEPLOY_ROOT + "/deploy/client/" + rest
    if top == "resources":
        return DEPLOY_ROOT + "/deploy/resources/" + rest
    if top == "data":
        return DEPLOY_ROOT + "/server/data/" + rest
    if top == "lua":
        return DEPLOY_ROOT + "/gateway/lua/" + rest
    if top == "saves":
        return DEPLOY_ROOT + "/server/state/saves/" + rest
    if top == "frida":
        return DEPLOY_ROOT + "/gateway/frida/" + rest
    if rel in ("config.json", "frame_format.json"):
        return DEPLOY_ROOT + "/server/" + rel
    return DEPLOY_ROOT + "/" + rel


_DEPLOY_GUIDE = """云图归航 · NC Harbor —— 部署包

1. 解压本包，进入 NC-Harbor 目录。
2. 安装 Python 3.13，然后执行 setup.bat / ./setup.sh 安装依赖并生成本机证书。
3. 先体检：python nc.py provision check --skip-device
4. 接上设备后部署：python nc.py provision fix
   （会安装随包 APK、推送随包资源与 frida-server，并切换离线网络）
5. 启动：run.bat / ./run.sh，然后重开游戏。

说明：
- manifest.json 记录本包所有文件的 sha256 与配对版本；
- 证书私钥不随包分发，首次部署在本机生成；
- 若导出时用了 --no-saves，server/state/saves/ 需首次启动自动生成。
"""


# ---------------------------------------------------------------- zip 导出
def export(name, out=None, no_saves=False, no_client=False, no_resources=False):
    """把快照打成可分发的部署 zip；默认含 APK 与资源，可选排除个人存档。"""
    name, d, mp = _resolve(name)
    with open(mp, "r", encoding="utf-8") as f:
        m = json.load(f)
    qc = quick_check(name)
    if not qc["ok"]:
        raise RuntimeError("快照结构不完整，拒绝导出: 缺 %s" % qc["missing"][:5])
    os.makedirs(EXPORT_DIR, exist_ok=True)
    path = out or os.path.join(EXPORT_DIR, "NC-Harbor-deploy-%s.zip" % name)
    if os.path.dirname(path) and not os.path.isdir(os.path.dirname(path)):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    skip_layers = set()
    if no_saves:
        skip_layers.add("L0_saves")
    if no_client:
        skip_layers.add("L6_client")
    if no_resources:
        skip_layers.add("L7_resources")
    kept = []
    h = hashlib.sha256()
    for e in sorted(m.get("entries", []), key=lambda x: x["rel"]):
        if _layer_of_rel(e["rel"]) in skip_layers:
            continue
        kept.append(e)
        h.update(("%s:%s:%d\n" % (e["rel"], e["sha256"], e["bytes"])).encode("utf-8"))
    em = dict(m)
    em["entries"] = kept
    em["layers"] = [x for x in m.get("layers", []) if x not in skip_layers]
    em["layer_meta"] = {k: v2 for k, v2 in m.get("layer_meta", {}).items()
                        if k not in skip_layers}
    em["tree_sha256"] = h.hexdigest()
    em["exported_from"] = name
    em["exported_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    em["export_options"] = {"no_saves": no_saves, "no_client": no_client,
                            "no_resources": no_resources}
    import zipfile
    # 资源/APK 本身多为已压缩二进制，ZIP_STORED 避免十几 GB 的无谓 CPU 与耗时。
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for e in kept:
            src = os.path.join(d, e["rel"].replace("/", os.sep))
            z.write(src, _deploy_rel(e["rel"]))
        z.writestr(DEPLOY_ROOT + "/manifest.json",
                   json.dumps(em, ensure_ascii=False, indent=2))
        z.writestr(DEPLOY_ROOT + "/DEPLOY.txt", _DEPLOY_GUIDE)
        z.writestr(DEPLOY_ROOT + "/export_info.json", json.dumps({
            "source": name, "source_tree_sha256": m.get("tree_sha256"),
            "exported_tree_sha256": em["tree_sha256"],
            "options": em["export_options"], "files": len(kept),
            "deploy_root": DEPLOY_ROOT, "exported_at": em["exported_at"],
        }, ensure_ascii=False, indent=2))
    return {"ok": True, "path": path, "file": os.path.basename(path),
            "bytes": os.path.getsize(path), "files": len(kept),
            "options": em["export_options"], "source": name,
            "deploy_root": DEPLOY_ROOT}


# ---------------------------------------------------------------- M3: 版本锁
def _read_lock():
    try:
        with open(LOCK_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_lock(d):
    _atomic_write(LOCK_FILE, json.dumps(d, ensure_ascii=False, indent=2))


def _core_hash(layers):
    """只算配置/协议/数据/运行代码，存档与设备资源正常变化不算「误改」。"""
    return _tree_hash(_current_entries([x for x in (layers or []) if x in CORE_LAYERS]))


def guard():
    """版本锁护栏：当前配置/协议是否仍与锁定快照一致。"""
    lock = _read_lock()
    if not lock.get("enabled"):
        return {"enabled": False, "ok": True, "drift": []}
    snap = lock.get("locked_snapshot") or ""
    drift = []
    try:
        qc = quick_check(snap)
        if not qc["ok"]:
            drift.append("锁定快照结构不完整: 缺 %s" % str(qc["missing"][:3]))
    except Exception as e:
        drift.append("锁定快照不存在: %s" % e)
    cur_client = ((_client_meta().get("resource_version") or
                   _client_meta().get("res_version") or ""))
    if lock.get("locked_version") and cur_client != lock.get("locked_version"):
        drift.append("客户端版本漂移: %s → %s" %
                     (lock.get("locked_version"), cur_client or "<未知>"))
    try:
        _name, _d, mp = _resolve(snap)
        with open(mp, "r", encoding="utf-8") as f:
            layers = json.load(f).get("layers")
        if lock.get("locked_core_sha256") and \
                _core_hash(layers) != lock["locked_core_sha256"]:
            drift.append("配置/协议/数据已偏离锁定基线（core hash 不一致）")
    except Exception as e:
        drift.append("基线比对失败: %s" % e)
    return {"enabled": True, "ok": not drift, "drift": drift,
            "snapshot": snap, "locked_version": lock.get("locked_version"),
            "current_version": cur_client, "locked_at": lock.get("locked_at")}


def lock_status():
    lock = _read_lock()
    return {"enabled": bool(lock.get("enabled")),
            "locked_version": lock.get("locked_version", ""),
            "locked_snapshot": lock.get("locked_snapshot", ""),
            "locked_at": lock.get("locked_at", ""),
            "guard": guard()}


def set_lock(on, snapshot=None):
    """开启/关闭版本锁。开启时把当前激活快照记为基线。"""
    lock = dict(_read_lock())
    if on:
        target = snapshot
        if not target:
            actives = [x for x in list_all() if x.get("active") and not x.get("auto")]
            target = actives[0]["name"] if actives else ""
        if not target:
            raise RuntimeError("没有可锁定的快照，请先固化一次")
        _n, d, mp = _resolve(target)
        with open(mp, "r", encoding="utf-8") as f:
            m = json.load(f)
        core = [(e["rel"], e["sha256"], e["bytes"]) for e in m.get("entries", [])
                if _layer_of_rel(e["rel"]) in CORE_LAYERS]
        lock.update({
            "enabled": True,
            "locked_version": ((m.get("client") or {}).get("resource_version") or
                               (m.get("client") or {}).get("res_version", "")),
            "locked_snapshot": target,
            "locked_core_sha256": _tree_hash(core),
            "locked_at": datetime.datetime.now().isoformat(timespec="seconds"),
        })
    else:
        lock["enabled"] = False
    _write_lock(lock)
    return lock_status()


def main(argv=None):
    ap = argparse.ArgumentParser(description="版本固化 / 回退")
    ap.add_argument("action", choices=(
        "create", "list", "verify", "restore", "delete", "clean-replaced",
        "diff", "export", "lock", "guard"))
    ap.add_argument("name", nargs="?")
    ap.add_argument("target", nargs="?", help="diff 的第二状态（默认 current）")
    ap.add_argument("--note", default="")
    ap.add_argument("--layers", default="", help="逗号分隔，默认 L0,L1,L2,L3")
    ap.add_argument("--force", action="store_true", help="create: 跳过门禁；restore: 允许跨版本")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--no-stop", action="store_true", help="回退前不停三服")
    ap.add_argument("--no-safety", action="store_true", help="回退前不自动固化当前状态")
    ap.add_argument("--no-saves", action="store_true", help="导出时排除 L0 个人存档")
    ap.add_argument("--no-client", action="store_true", help="导出时排除 L6 客户端安装包")
    ap.add_argument("--no-resources", action="store_true", help="导出时排除 L7 资源包")
    ap.add_argument("--out", help="导出 zip 的输出路径")
    ap.add_argument("--on", action="store_true", help="开启版本锁")
    ap.add_argument("--off", action="store_true", help="关闭版本锁")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    if a.action == "create":
        layers = [x.strip() for x in a.layers.split(",") if x.strip()] or None
        out = create(note=a.note, layers=layers, force=a.force)
    elif a.action == "list":
        out = {"snapshots": list_all(), "lock": lock_status()}
    elif a.action == "verify":
        if not a.name:
            ap.error("verify 需要快照名")
        out = verify(a.name)
    elif a.action == "restore":
        if not a.name:
            ap.error("restore 需要快照名")
        out = restore(a.name, yes=a.yes, no_stop=a.no_stop,
                      keep_safety=not a.no_safety, force=a.force)
    elif a.action == "delete":
        if not a.name:
            ap.error("delete 需要快照名")
        out = delete(a.name, yes=a.yes)
    elif a.action == "diff":
        if not a.name:
            ap.error("diff 需要第一状态")
        out = diff(a.name, a.target or "current")
    elif a.action == "export":
        if not a.name:
            ap.error("export 需要快照名")
        out = export(a.name, out=a.out, no_saves=a.no_saves,
                     no_client=a.no_client, no_resources=a.no_resources)
    elif a.action == "lock":
        out = set_lock(True, snapshot=a.target) if a.on else (
            set_lock(False) if a.off else lock_status())
    elif a.action == "guard":
        out = guard()
    else:
        out = clean_replaced(yes=a.yes)

    print(json.dumps(out, ensure_ascii=False, indent=2 if not a.json else None))
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        # CLI 错误也走结构化输出，便于面板/脚本直接解析（Web 侧直接调函数取异常）
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        rc = 2
    sys.exit(rc)
