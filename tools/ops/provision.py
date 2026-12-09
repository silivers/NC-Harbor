#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新机部署 —— 从 clone 到可运行的一条可校验、可重试的单一入口。

为什么要有：
  全新机器跑起来要凑齐几样东西，散落在不同机制里，缺一样表现都不一样：
    1) Python 3.13 + 依赖      —— requirements.txt
    2) 网关证书                —— gen_certs.py（本机生成，不入 git）
    3) 配置表快照完整          —— server/data/config_tables.json.gz
    4) 门禁                    —— verify lint/doctor
    5) 随包 APK / 资源         —— deploy/client、deploy/resources（部署快照入包）
    6) 设备端 frida-server     —— gateway/frida/ 按 ABI 解压 push + chmod
    7) 网络切换                —— nc.py link offline
    8) 首启账号                —— account_store.default（可选用全解锁 preset）
    8) 随包客户端 APK / 资源 —— 部署快照带，纯 clone 可没有，按需安装/推送
  这里把它们串成一个任务，每步有明确判据、失败点一眼可见、可重复执行（幂等）。

设计取舍：
  - 纯 stdlib 驱动外部命令；不 import 业务运行时（独立进程）；
  - --check 只体检不修改（回答「这台机器能不能跑」）；
  - --skip-device 跳过 5/6（无设备/纯 PC 侧自检）；
  - 每步失败不中断后续检查，最后汇总，方便一次看全所有缺口；
  - frida-server 的 ABI 探测与 push 复用 start_offline 的 adb/sh 通道，
    不另起一套 adb 封装。

用法::

    python nc.py provision              # 完整部署（含设备）
    python nc.py provision --check      # 只体检
    python nc.py provision --skip-device   # 无设备：只做 PC 侧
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
DEPLOY_DIR = os.path.join(ROOT, "deploy")
CLIENT_CACHE = os.path.join(DEPLOY_DIR, "client")
RESOURCE_CACHE = os.path.join(DEPLOY_DIR, "resources")
RESOURCE_DIRS = (
    "audios", "bundles", "cs_script", "fx", "il2cpp", "media", "res", "videos",
)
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


def check_network(fix=False, skip_device=False):
    if skip_device:
        return _ok("network", True, "已跳过（--skip-device）")
    online, SO = _device_online()
    if not online:
        return _ok("network", False, "设备未连接，无法切换离线网络")
    if not fix:
        return _ok("network", True, "设备在线（--fix 时执行 nc.py link offline）")
    rc, out = _run([_py_exe(), os.path.join(ROOT, "nc.py"), "link", "offline"], timeout=180)
    return _ok("network", rc == 0, "已切到离线网络" if rc == 0 else out)


def check_client_bundle(fix=False):
    """随包 APK：纯 clone 可以没有（设备已装官方客户端），部署快照必须有。"""
    metap = os.path.join(CLIENT_CACHE, "client_meta.json")
    apks = []
    if os.path.isdir(CLIENT_CACHE):
        apks = sorted(x for x in os.listdir(CLIENT_CACHE) if x.endswith(".apk"))
    if not apks:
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
        paths = [os.path.join(CLIENT_CACHE, x) for x in apks]
        args = SO.adb() + ["install-multiple", "-r", "-d"] if len(paths) > 1 else \
               SO.adb() + ["install", "-r", "-d"]
        rc, out = _run(args + paths, timeout=900)
        return _ok("client", rc == 0 and "Success" in out,
                   "APK 已安装" if rc == 0 and "Success" in out else out)
    except Exception as e:
        return _ok("client", False, "APK 部署异常: %s" % e)


def check_resource_bundle(fix=False):
    """随包资源：纯 clone 可没有（设备现成资源），部署快照应包含。"""
    files = os.path.join(RESOURCE_CACHE, "files")
    metap = os.path.join(RESOURCE_CACHE, "resource_meta.json")
    if not os.path.isfile(os.path.join(files, "version.txt")):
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
        if local_ver and str(cur).strip() == local_ver:
            return _ok("resources", True, "设备资源版本 %s 与随包一致，跳过推送" % local_ver)
        # 版本不一致 / 设备缺资源：整组推送，不覆盖 save_data（快照本就不收它）。
        SO.sh("mkdir -p %s" % remote, timeout=15)
        rc, out = _run(SO.adb() + ["push", os.path.join(files, "."), remote + "/"],
                       timeout=7200)
        return _ok("resources", rc == 0, "资源已推送" if rc == 0 else out)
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
def provision(check_only=False, skip_device=False, fix=False, progress=None):
    """串起全部体检；progress(step_result) 可选，供面板实时显示每步。"""
    steps = []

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
    if not skip_device:
        _step(check_client_bundle, fix=fix and not check_only)
        _step(check_resource_bundle, fix=fix and not check_only)
        _step(deploy_frida, fix=fix and not check_only)
        _step(check_network, fix=fix and not check_only, skip_device=False)
    else:
        for name in ("client", "resources", "frida", "network"):
            _step(_ok, name, True, "已跳过（--skip-device）")
    _step(check_account, fix=fix and not check_only)
    missing = [s["step"] for s in steps if not s["ok"]]
    return {"check_only": check_only, "fix": fix, "steps": steps,
            "ok": not missing, "blocking": missing,
            "next": ("./run.bat 或 ./run.sh 启动服务，再重开游戏" if not missing
                     else "按 blocking 列表逐项修复后重跑 provision")}


def main(argv=None):
    ap = argparse.ArgumentParser(description="新机部署 / 体检")
    ap.add_argument("--check", action="store_true", help="只体检不修改")
    ap.add_argument("--skip-device", action="store_true", help="跳过设备侧 frida/网络")
    ap.add_argument("--fix", action="store_true", help="自动修复可修复项（证书/frida/网络/账号）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = provision(check_only=a.check, skip_device=a.skip_device, fix=a.fix)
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
