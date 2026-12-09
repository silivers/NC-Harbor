#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新机部署 —— 从 clone 到可运行的一条可校验、可重试的单一入口。

为什么要有：
  全新机器跑起来要凑齐几样东西，散落在不同机制里，缺一样表现都不一样：
    1) Python 3.13 + 依赖      —— requirements.txt
    2) 网关证书                —— gen_certs.py（本机生成，不入 git）
    3) 配置表快照完整          —— server/data/config_tables.json.gz
    4) 门禁                    —— verify lint/doctor
    5) 随包 APK / 资源         —— 激活快照内 client/、resources/（唯一真相源）
    6) 设备端 frida-server     —— gateway/frida/ 按 ABI 解压 push + chmod
    7) 网络切换                —— nc.py link offline
    8) 首启账号                —— account_store.default（可选用全解锁 preset）
  这里把它们串成一个任务，每步有明确判据、失败点一眼可见、可重复执行（幂等）。

设计取舍：
  - 纯 stdlib 驱动外部命令；不 import 业务运行时（独立进程）；
  - --check 只体检不修改（回答「这台机器能不能跑」）；
  - --skip-device 跳过设备侧四步（无设备/纯 PC 侧自检）；
  - 素材真相源是快照（或导出包），没有 deploy/ 中转缓存：source_paths()
    统一定义路径，本地快照与解压部署包共用同一套 provision；
  - 每步失败不中断后续检查，最后汇总，方便一次看全所有缺口；
  - frida-server 的 ABI 探测与 push 复用 start_offline 的 adb/sh 通道，
    不另起一套 adb 封装。

用法::

    python nc.py provision                    # 完整部署（含设备，素材取激活快照）
    python nc.py provision --check            # 只体检
    python nc.py provision --skip-device      # 无设备：只做 PC 侧
    python nc.py provision --source-root DIR  # 指定素材源（快照目录/导出包根目录）
    python nc.py provision --json
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import importlib.util
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = nc_bootstrap.ROOT
GATEWAY = nc_bootstrap.GATEWAY
SERVER = nc_bootstrap.SERVER
FRIDA_DIR = os.path.join(GATEWAY, "frida")
FRIDA_REMOTE = "/data/local/tmp/frida-server"
RESOURCE_DIRS = (
    "audios", "bundles", "cs_script", "fx", "il2cpp", "media", "res", "videos",
)
AUTH_DIRS_LOCAL = ("shared_prefs", "files", "databases")


def source_paths(source_root=None):
    """素材源路径单一定义（对齐奇点时代 source_paths / freeze._asset_dir）。

    source_root=None 时取当前激活快照（素材唯一真相源在 freeze/ 内）；
    给定 root 时支持两种布局：快照内 client/ + resources/，或导出包解压后的
    deploy/client/ + deploy/resources/。HTTP 部署包和本地快照共用同一套 provision。
    """
    root = source_root
    if root is None:
        try:
            import freeze as FZ
            active = next((x for x in FZ.list_all()
                           if x.get("active") and not x.get("auto")), None)
            root = FZ.FREEZE_ROOT + os.sep + active["name"] if active else None
        except Exception:
            root = None
    if not root:
        return {"available": False, "client": None, "resources": None,
                "auth": None, "root": None}
    client = os.path.join(root, "client")
    resources = os.path.join(root, "resources")
    auth = os.path.join(root, "auth")
    # 导出包布局：素材在 deploy/ 子目录下
    if not os.path.isdir(client) and os.path.isdir(os.path.join(root, "deploy", "client")):
        client = os.path.join(root, "deploy", "client")
        resources = os.path.join(root, "deploy", "resources")
        auth = os.path.join(root, "deploy", "auth")
    return {"available": True, "client": client, "resources": resources,
            "auth": auth, "root": root}
EXPECTED_PY = (3, 13)
PY_VERSION = "3.13"
REQUIRED_MODULES = ("google.protobuf", "cryptography", "frida")


# ---------------------------------------------------------------- 工具
def _run(cmd, timeout=120, cwd=ROOT):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return -1, str(e)


def _ok(name, ok, detail=""):
    return {"step": name, "ok": bool(ok), "detail": str(detail)[-500:]}


def check_adb_channel(adb=None):
    """长任务（APK/资源推送）前的 adb 通道门禁（对齐碧蓝航线 checkADBChannel）。

    拦截三种致命场景，避免大流中途卡死：
      - client/server 版本不匹配（"doesn't match"）：多版本 adb 共用 5037 互 kill；
      - 无在线设备 / 多台在线设备：写操作打到不确定的设备。
    返回 (ok, 说明)。单设备场景正常放行。
    """
    adb = adb or "adb"
    rc, out = _run([adb, "devices"], timeout=25)
    if rc != 0:
        return False, "adb devices 执行失败: %s" % out[-200:]
    if "doesn't match" in out.lower():
        return False, ("adb client/server 版本不匹配（多版本 adb 共用 5037 互 kill）；"
                       "请统一 PATH 里的 adb 版本后重试")
    devices = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    if not devices:
        return False, "无在线 adb 设备；请启动模拟器并确认 adb devices 可见"
    if len(devices) > 1:
        return False, "多台 adb 设备在线（%s）；请关掉多余的或设 NC_DEVICE 指定" % ", ".join(devices)
    return True, "通道正常: %s" % devices[0]


def _py_exe():
    """优先 py 启动器（避开 WorkBuddy 托管 Python），与 setup/run 脚本一致。"""
    if os.name == "nt":
        rc, out = _run(["py", "-c", "import sys;print(sys.executable)"], timeout=15)
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0]
    return sys.executable


# ---------------------------------------------------------------- 各步骤
def check_python():
    exe = _py_exe()
    rc, out = _run([exe, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"], timeout=15)
    m = re.search(r"(\d+)\.(\d+)", out)
    ver = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    ok = ver == EXPECTED_PY
    return _ok("python", ok,
               "检测到 %s（要求 %s），解释器 %s" %
               (".".join(map(str, ver)), PY_VERSION, exe))


def check_deps():
    """用目标解释器（py 启动器）检查依赖，不能用当前托管 Python——
    它没装项目依赖，会误报「全部缺失」。"""
    exe = _py_exe()
    code = ("import importlib.util,sys;"
            "mods=%r;"
            "print(','.join(m for m in mods if importlib.util.find_spec(m) is None))"
            % list(REQUIRED_MODULES))
    rc, out = _run([exe, "-c", code], timeout=30)
    missing = [x for x in out.strip().split(",") if x] if rc == 0 else list(REQUIRED_MODULES)
    return _ok("deps", not missing,
               "已就绪（%s）" % os.path.basename(exe) if not missing
               else "缺失: %s（pip install -r requirements.txt）" % ", ".join(missing))


def check_certs(fix=False):
    pair = [os.path.join(GATEWAY, "ca.crt"),
            os.path.join(GATEWAY, "srv.crt"),
            os.path.join(GATEWAY, "ca.key"),
            os.path.join(GATEWAY, "srv.key")]
    present = all(os.path.isfile(p) and os.path.getsize(p) > 0 for p in pair)
    if present or not fix:
        return _ok("certs", present,
                   "已存在" if present else "缺失，需生成本机网关证书（--fix 自动生成）")
    rc, out = _run([_py_exe(), os.path.join(GATEWAY, "gen_certs.py"), "--force"], timeout=120)
    present = all(os.path.isfile(p) and os.path.getsize(p) > 0 for p in pair)
    return _ok("certs", present and rc == 0, "已生成本机证书" if present else out)


def check_data():
    """配置表快照能加载且张数达标。"""
    rc, out = _run([_py_exe(), "-c",
                    "import sys;sys.path.insert(0,r'%s');"
                    "import config_tables as c;print(len(c.tables()))" % SERVER], timeout=60)
    m = re.search(r"(\d+)", out)
    n = int(m.group(1)) if m else 0
    return _ok("data", rc == 0 and n >= 100, "配置表 %d 张" % n if n else out)


def check_verify():
    rc, out = _run([_py_exe(), os.path.join(ROOT, "nc.py"), "verify", "run", "lint,doctor"],
                   timeout=180)
    ok = rc == 0 and "[OK] doctor" in out
    return _ok("verify", ok, "lint/doctor 通过" if ok else out)


# ---------------------------------------------------------------- 设备侧
def _device_online():
    """复用 start_offline 的 adb 通道（不另起 adb 封装）。"""
    try:
        sys.path.insert(0, GATEWAY)
        import start_offline as SO
        return SO.device_online(), SO
    except Exception as e:
        return False, None


def deploy_frida(fix=False):
    online, SO = _device_online()
    if not online:
        return _ok("frida", False, "设备未连接（adb devices 无授权设备）")
    abi = SO.sh("getprop ro.product.cpu.abi", timeout=8).strip()
    abi_map = {"x86_64": "x86_64", "arm64-v8a": "arm64"}
    key = abi_map.get(abi)
    if not key:
        return _ok("frida", False, "未知设备 ABI: %s（仅支持 x86_64 / arm64-v8a）" % abi)
    pkg = os.path.join(FRIDA_DIR, "frida-server-17.22.2-android-%s.xz" % key)
    if not os.path.isfile(pkg):
        return _ok("frida", False, "随包缺 frida-server 包: %s" % os.path.basename(pkg))
    if not fix:
        return _ok("frida", True, "设备 ABI=%s，随包 %s（--fix 时部署）" % (abi, os.path.basename(pkg)))

    # 解压到临时文件 → push → chmod → 探活
    tmp = os.path.join(tempfile.gettempdir(), "nc-frida-server-%s" % key)
    try:
        with lzma.open(pkg, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        rc, out = _run(SO.adb() + ["push", tmp, FRIDA_REMOTE], timeout=180)
        if rc != 0:
            return _ok("frida", False, "adb push 失败: %s" % out)
        SO.sh_su("chmod 755 %s" % FRIDA_REMOTE, timeout=10)
        if not SO.ensure_frida_server():
            return _ok("frida", False, "frida-server 已 push 但 attach 探活失败")
        return _ok("frida", True, "ABI=%s 部署完成并 attach 探活通过" % abi)
    except Exception as e:
        return _ok("frida", False, "部署异常: %s" % e)
    finally:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def deploy_auth(fix=False, src=None, require_assets=False, progress=None):
    """推送设备侧 SDK 登录态缓存（L8_auth），换机后免重登。

    参考碧蓝航线 sdk_state.go 的实测结论：
      - 必须 force-stop，否则运行中 SDK 用内存旧值覆盖刚还原的 prefs；
      - shared_prefs/files 不够，必须含 databases 才有真正登录态；
      - 先解到临时目录校验再整体替换，避免解包失败把原登录态清空；
      - chown 用设备实际 uid:gid（换机会变），restorecon 补 SELinux 标签。
    """
    auth = (src or {}).get("auth")
    tar = os.path.join(auth, "auth_state.tar") if auth else ""
    if not tar or not os.path.isfile(tar):
        # 老快照没有 L8_auth：不阻塞部署（设备可能已有登录态），只提示换机需重登。
        # 与 client/resources 不同——那两个缺失会导致「装不上游戏」，auth 缺失只是「要重登」。
        return _ok("auth", True, "快照未含登录态缓存（老快照/轻量快照；换机需手动登一次）")
    if not fix:
        return _ok("auth", True, "随包登录态缓存已就绪")

    online, SO = _device_online()
    if not online:
        return _ok("auth", False, "随包有登录态但设备未连接")
    try:
        data = "/data/data/com.sunborn.neuralcloud.cn"
        remote_tar = "/data/local/tmp/__nc_auth_state.tar"
        if progress:
            progress("登录态：停止游戏并推送缓存…")
        SO.sh("am force-stop com.sunborn.neuralcloud.cn", timeout=30)
        rc, out = _run(SO.adb() + ["push", tar, remote_tar], timeout=120)
        if rc != 0:
            return _ok("auth", False, "登录态 tar 推送失败: %s" % out[-300:])

        # uid:gid 动态取，绝不写死（新机 uid 会变）。
        owner = SO.sh("stat -c \\%u:\\%g {}".format(data), timeout=15).strip()
        if not owner or ":" not in owner:
            return _ok("auth", False, "取设备数据目录属主失败（无 root？）")
        # 先解到临时目录校验 tar 完整性，再替换三个子目录。
        cmds = [
            "rm -rf /data/local/tmp/__nc_auth_unpack",
            "mkdir -p /data/local/tmp/__nc_auth_unpack",
            "tar -xf %s -C /data/local/tmp/__nc_auth_unpack" % remote_tar,
            "test -d /data/local/tmp/__nc_auth_unpack/shared_prefs",
            "test -d /data/local/tmp/__nc_auth_unpack/databases",
        ]
        for c in cmds:
            rc, out = _run(SO.adb() + ["shell", "su -c \"%s\"" % c], timeout=120)
            if rc != 0:
                SO.sh("rm -f %s" % remote_tar, timeout=20)
                return _ok("auth", False, "登录态解包校验失败: %s" % out[-300:])
        # 整体替换：先删旧三个目录，再从解包目录复制（cp -a 保权限）。
        replace = " && ".join(
            "rm -rf %s/%s && cp -a /data/local/tmp/__nc_auth_unpack/%s %s/%s" %
            (data, d, d, data, d) for d in AUTH_DIRS_LOCAL)
        rc, out = _run(SO.adb() + ["shell", "su -c \"%s\"" % replace], timeout=120)
        if rc != 0:
            SO.sh("rm -f %s" % remote_tar, timeout=20)
            return _ok("auth", False, "登录态还原失败: %s" % out[-300:])
        # 修正属主与 SELinux 标签（缺标签文件在也读不到）。
        _run(SO.adb() + ["shell", "su -c \"chown -R %s %s\"" % (owner, data)], timeout=120)
        _run(SO.adb() + ["shell", "su -c \"restorecon -R %s\"" % data], timeout=120)
        SO.sh("rm -rf /data/local/tmp/__nc_auth_unpack; rm -f %s" % remote_tar, timeout=30)
        return _ok("auth", True, "登录态已还原（uid:gid=%s，含 databases）" % owner)
    except Exception as e:
        return _ok("auth", False, "登录态部署异常: %s" % e)


def check_network(fix=False, skip_device=False):
    if skip_device:
        return _ok("network", True, "已跳过（--skip-device）")
    online, SO = _device_online()
    if not online:
        return _ok("network", False, "设备未连接，无法切换离线网络")
    if not fix:
        return _ok("network", True, "设备在线（--fix 时执行 nc.py link offline）")
    # --no-patch：部署阶段游戏尚未启动，net_switch 默认 --patch=True 会等游戏进程
    # （do_patch wait_game=120 ×2 + 20s 间隔 ≈ 260s），必然撞上 180s 超时。
    # Lua 补丁属于游戏启动后的动作（面板重打补丁 / start_offline.py patch /
    # link offline --relaunch-game），不该阻塞部署链路。
    rc, out = _run([_py_exe(), os.path.join(ROOT, "nc.py"), "link", "offline",
                    "--no-patch"], timeout=180)
    return _ok("network", rc == 0, "已切到离线网络" if rc == 0 else out)


def _install_apk(SO, local_apk, progress=None):
    """装 APK：push 到设备临时路径 + pm install -r（对齐碧蓝航线/奇点时代）。

    不用 `adb install -r` 直装：adb 1.0.26 的 install 在宿主侧为整个 APK 分配
    同尺寸 buffer，2.1 GB 包直接 `could not allocate buffer` 失败（实测）。
    push 走流式不受限，pm install 在设备侧完成安装。设备内用固定 ASCII 名，
    避免本地路径里的中文/空格影响 pm 的 shell 解析。
    """
    tmp = "/data/local/tmp/__nc_install.apk"
    rc, out = _run(SO.adb() + ["push", local_apk, tmp], timeout=1800)
    if rc != 0:
        return False, "推送 APK 失败: %s" % out[-400:]
    if progress:
        progress("APK 已推送到设备，正在安装…")
    # -d 允许 versionCode 降级：回退到旧快照时设备上版本更高，缺 -d 会
    # INSTALL_FAILED_VERSION_DOWNGRADE（上一版 adb install -r -d 有此标志）。
    rc, out = _run(SO.adb() + ["shell", "pm", "install", "-r", "-d", tmp], timeout=900)
    _run(SO.adb() + ["shell", "rm", "-f", tmp], timeout=60)  # 别把 2GB 留在设备上
    ok = rc == 0 and "Success" in out
    return ok, ("APK 已安装" if ok else "pm install 失败: %s" % out[-400:])


def check_client_bundle(fix=False, src=None, progress=None, require_assets=False):
    """APK 素材：从 source_paths 定位（快照或导出包），纯 clone 可没有。

    require_assets=True（一键部署）：素材是明确指定的快照内容，缺失必须报错，
    不能静默降级成"用设备已装版本"——否则部署报成功却什么都没推。
    """
    client = (src or {}).get("client")
    metap = os.path.join(client, "client_meta.json") if client else ""
    apks = sorted(x for x in os.listdir(client) if x.endswith(".apk")) \
        if client and os.path.isdir(client) else []
    if not apks:
        if require_assets:
            return _ok("client", False, "快照未提供 APK 素材，无法部署（require_assets）")
        return _ok("client", True, "未随包提供 APK（使用设备已安装版本）")
    if not fix:
        return _ok("client", True, "随包 APK 已就绪: %s" % ", ".join(apks))

    online, SO = _device_online()
    if not online:
        return _ok("client", False, "随包有 APK 但设备未连接")
    try:
        meta = json.load(open(metap, "r", encoding="utf-8")) if os.path.isfile(metap) else {}
        ver = re.search(r"versionName=([^\s]+)",
                        SO.sh("dumpsys package com.sunborn.neuralcloud.cn", timeout=30))
        device_ver = ver.group(1) if ver else ""
        if device_ver and device_ver == meta.get("version_name", ""):
            return _ok("client", True, "设备版本 %s 与随包一致，跳过安装" % device_ver)
        # 单 APK 走 push + pm install；split APK 仍用 install-multiple（无大单包问题）。
        if len(apks) == 1:
            ok, detail = _install_apk(SO, os.path.join(client, apks[0]), progress)
            return _ok("client", ok, detail)
        paths = [os.path.join(client, x) for x in apks]
        rc, out = _run(SO.adb() + ["install-multiple", "-r", "-d"] + paths, timeout=900)
        return _ok("client", rc == 0 and "Success" in out,
                   "APK 已安装" if rc == 0 and "Success" in out else out[-400:])
    except Exception as e:
        return _ok("client", False, "APK 部署异常: %s" % e)


def _remote_size_map(SO, remote_dir, timeout=600):
    """批量拿设备端「相对路径→size」，用于断点续传（对齐碧蓝航线）。

    实测 size 比对足够：设备端 3 万文件 stat 约 1 秒，md5 要 78 秒；半截文件
    size 偏小会被判差异重推。枚举失败时返回空 map，调用方回退整目录 push。
    """
    script = "cd %s && find . -type f -exec stat -c '%%s %%n' {} + 2>/dev/null" % remote_dir
    out = SO.sh(script, timeout=timeout) or ""
    result = {}
    for line in out.splitlines():
        line = line.rstrip("\r")
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        try:
            size = int(parts[0])
        except ValueError:
            continue
        if size < 0:
            continue
        rel = parts[1]
        if rel.startswith("./"):
            rel = rel[2:]
        if rel:
            result[rel.replace("\\", "/")] = size
    return result


def _push_resources_incremental(SO, local_root, remote_root, progress=None):
    """逐文件比对 size 后只推缺失/变化的文件，返回 (pushed, skipped, failed)。

    单文件失败记下继续，不中断整批；若全部失败则抛错让调用方回退整目录 push，
    避免「报告成功却一个都没推」的假成功。
    """
    remote = _remote_size_map(SO, remote_root)
    pushed = skipped = failed = 0
    total = sum(len(fs) for _, _, fs in os.walk(local_root))
    for base, _dirs, files in os.walk(local_root):
        for name in files:
            local = os.path.join(base, name)
            rel = os.path.relpath(local, local_root).replace("\\", "/")
            try:
                lsize = os.path.getsize(local)
            except OSError:
                lsize = -1
            if lsize >= 0 and remote.get(rel) == lsize:
                skipped += 1
            else:
                rfile = remote_root + "/" + rel
                rdir = rfile.rsplit("/", 1)[0]
                SO.sh("mkdir -p %s" % rdir, timeout=15)
                rc, _out = _run(SO.adb() + ["push", local, rfile], timeout=600)
                if rc == 0:
                    pushed += 1
                else:
                    failed += 1
            done = pushed + skipped + failed
            if progress and done % 200 == 0:
                progress("资源推送 %d/%d（新推 %d · 跳过 %d · 失败 %d）" %
                         (done, total, pushed, skipped, failed))
    if failed and pushed == 0 and skipped == 0:
        raise RuntimeError("增量推送 %d 个文件全部失败，增量通道不通" % failed)
    return pushed, skipped, failed


def _remote_file_count(SO, remote_dir, timeout=60):
    """设备端文件数（find | wc -l，实测 3 万文件约 1 秒）。"""
    out = SO.sh("find %s -type f 2>/dev/null | wc -l" % remote_dir, timeout=timeout) or ""
    m = re.search(r"(\d+)", out)
    return int(m.group(1)) if m else 0


def check_resource_bundle(fix=False, src=None, progress=None, require_assets=False):
    """资源素材：从 source_paths 定位（快照或导出包），纯 clone 可没有。"""
    resources = (src or {}).get("resources")
    files = os.path.join(resources, "files") if resources else ""
    metap = os.path.join(resources, "resource_meta.json") if resources else ""
    if not files or not os.path.isfile(os.path.join(files, "version.txt")):
        if require_assets:
            return _ok("resources", False, "快照未提供资源包素材，无法部署（require_assets）")
        return _ok("resources", True, "未随包提供资源包（使用设备现有资源）")
    if not fix:
        return _ok("resources", True, "随包资源已就绪")
    online, SO = _device_online()
    if not online:
        return _ok("resources", False, "随包有资源但设备未连接")
    try:
        meta = json.load(open(metap, "r", encoding="utf-8")) if os.path.isfile(metap) else {}
        local_ver = str(meta.get("version", "")).strip()
        remote = "/sdcard/Android/data/com.sunborn.neuralcloud.cn/files"
        cur = SO.sh("cat %s/version.txt 2>/dev/null" % remote, timeout=20).strip()
        try:
            cur = json.loads(cur).get("version", cur)
        except Exception:
            pass
        local_count = sum(len(fs) for _, _, fs in os.walk(files))
        remote_count = _remote_file_count(SO, remote)
        # version.txt 是整目录推送里较早落地的小文件：上次 2.7GB 中断时它
        # 往往已经在设备上。只看版本就跳过 → 3 万文件缺一大半却报成功。
        # 必须版本一致「且」文件数齐全才算完成；否则转增量补差。
        if local_ver and str(cur).strip() == local_ver and remote_count >= local_count * 0.95:
            return _ok("resources", True,
                       "设备资源版本 %s 一致且文件齐全（%d/%d），跳过推送" %
                       (local_ver, remote_count, local_count))
        if local_ver and str(cur).strip() == local_ver:
            if progress:
                progress("设备版本一致但资源不全（%d/%d），转增量补差" %
                         (remote_count, local_count))
        SO.sh("mkdir -p %s" % remote, timeout=15)

        # 首次部署（设备几乎空）：整目录 push 一次 adb 调用传完，避免 3 万次往返。
        # 老 adb 1.0.26 整目录 push 实测正常（~20-50MB/s）；中断后设备已有大量
        # 文件，下次自动走 size 增量只补差，不会重复传。
        if local_count and remote_count < local_count * 0.05:
            if progress:
                progress("资源首次部署：整目录推送 %d 个文件（约 16 GB）…" % local_count)
            rc, out = _run(SO.adb() + ["push", os.path.join(files, "."), remote + "/"],
                           timeout=10800)
            if rc == 0:
                return _ok("resources", True,
                           "整目录推送完成：%d 个文件（下次中断重跑会自动增量补差）" % local_count)
            if progress:
                progress("整目录推送中断，转为增量补差…")

        # 设备已有相当一部分文件（断点续传）或整目录 push 失败：size 比对增量。
        pushed, skipped, failed = _push_resources_incremental(
            SO, files, remote, progress=progress)
        return _ok("resources", failed == 0,
                   "资源增量推送：新推 %d / 跳过 %d / 失败 %d" %
                   (pushed, skipped, failed))
    except Exception as e:
        return _ok("resources", False, "资源部署异常: %s" % e)


def check_account(fix=False):
    """首启账号：default 目录存在且 profiles.json 可解析。"""
    saves = os.path.join(SERVER, "state", "saves")
    profiles = os.path.join(saves, "profiles.json")
    if not fix:
        ok = os.path.isfile(profiles)
        return _ok("account", ok, "default 账号已就绪" if ok else "缺 profiles.json（首次启动自动创建）")
    rc, out = _run([_py_exe(), "-c",
                    "import sys;sys.path.insert(0,r'%s');"
                    "from account_store import ProfileRegistry,AccountStore;"
                    "r=ProfileRegistry();AccountStore.ensure_default(r);print('ok')" % SERVER], timeout=60)
    return _ok("account", rc == 0 and "ok" in out, "已初始化 default 账号" if rc == 0 else out)


# ---------------------------------------------------------------- 编排
def provision(check_only=False, skip_device=False, fix=False, progress=None,
              source_root=None, require_assets=False):
    """串起全部体检；progress(step_result) 可选，供面板实时显示每步。

    source_root 指定 APK/资源素材源（快照目录或导出包根目录）；None 时自动取
    激活快照。素材真相源只有快照，工作区不再有 deploy/ 缓存。
    require_assets=True 用于一键部署：素材缺失即报错，不静默降级。
    """
    steps = []
    src = source_paths(source_root)

    def _step(fn, *a, **kw):
        r = fn(*a, **kw)
        steps.append(r)
        if progress:
            try:
                progress(r)
            except Exception:
                pass  # 回调失败不影响部署本体
        return r

    _step(check_python)
    _step(check_deps)
    _step(check_certs, fix=fix and not check_only)
    _step(check_data)
    _step(check_verify)
    # 中间进度消息转成与 progress(step_result) 同形的 dict，web 层无需改。
    mid = (lambda msg: progress({"step": "progress", "ok": True, "detail": msg})) \
        if progress else None
    if not skip_device:
        _step(check_client_bundle, fix=fix and not check_only, src=src, progress=mid,
              require_assets=require_assets)
        _step(check_resource_bundle, fix=fix and not check_only, src=src, progress=mid,
              require_assets=require_assets)
        _step(deploy_auth, fix=fix and not check_only, src=src,
              require_assets=require_assets, progress=mid)
        _step(deploy_frida, fix=fix and not check_only)
        _step(check_network, fix=fix and not check_only, skip_device=False)
    else:
        for name in ("client", "resources", "auth", "frida", "network"):
            _step(_ok, name, True, "已跳过（--skip-device）")
    _step(check_account, fix=fix and not check_only)
    missing = [s["step"] for s in steps if not s["ok"]]
    return {"check_only": check_only, "fix": fix, "steps": steps,
            "source_root": src.get("root"), "ok": not missing,
            "blocking": missing,
            "next": ("./run.bat 或 ./run.sh 启动服务，再重开游戏" if not missing
                     else "按 blocking 列表逐项修复后重跑 provision")}


def main(argv=None):
    ap = argparse.ArgumentParser(description="新机部署 / 体检")
    ap.add_argument("--check", action="store_true", help="只体检不修改")
    ap.add_argument("--skip-device", action="store_true", help="跳过设备侧 frida/网络")
    ap.add_argument("--fix", action="store_true", help="自动修复可修复项（证书/frida/网络/账号）")
    ap.add_argument("--source-root", help="APK/资源素材源（快照目录或导出包根目录），默认激活快照")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = provision(check_only=a.check, skip_device=a.skip_device, fix=a.fix,
                    source_root=a.source_root)
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print("=" * 56)
        print(" 云图归航 · 新机部署体检" + ("（只检查）" if a.check else ""))
        print("=" * 56)
        for s in out["steps"]:
            print("  [%s] %-8s %s" % ("OK" if s["ok"] else "!!", s["step"], s["detail"]))
        print("-" * 56)
        print("  结论: " + ("全部就绪 → " + out["next"] if out["ok"]
                            else "阻塞项: " + ", ".join(out["blocking"])))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
