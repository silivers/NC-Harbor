#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资源包位置校验 / 防错位工具（PC 本地备份 ↔ 设备 files/）。

## 为什么需要它

2026-11-08 的「游戏完全没声音」不是音量或协议问题，而是**目录层级错位**：
客户端 CRIWARE 按 `files/media/audios/UI.acb` 找音频包，设备 `files/`
却是历史热更的扁平布局（只有 `files/audios/`），缺了 `media/` 这一层。
本地备份 `neuralcloud_resources/` 是对的（带 `media/`），推送时少了一层
就全线失效。此类错位**不会报错**，只会表现为「无声 / 卡 20% / 贴图缺失」。

本工具把「正确的层级」写成一份机器可校验的清单，推送前后各跑一次：

    py -3.13 tools/ops/verify_resource_layout.py --check            # 本地 + 设备全量核对
    py -3.13 tools/ops/verify_resource_layout.py --local-only      # 只体检本地备份
    py -3.13 tools/ops/verify_resource_layout.py --save-manifest   # 固化本次清单（入库）
    py -3.13 tools/ops/verify_resource_layout.py --compare         # 与已固化清单比，防本地漂移
    py -3.13 tools/ops/verify_resource_layout.py --plan            # 打印「不会错位」的推送命令

退出码：0 = 全部通过；1 = 存在 FAIL（禁止推送）；2 = adb 不可用。

## 红线

- 只读：本工具**不 push、不删、不搬**任何文件；推送命令只打印，不执行。
- 设备原有扁平目录（`files/audios`、`files/videos`、`files/res`、`files/fx`
  等）与 `files/bundles/`、`files/media/` 是**两套并存**的布局，都要保留
  （PITFALLS I3）。工具只提示缺失，绝不清理。
- 资源本体 `neuralcloud_resources/` 被 .gitignore 排除，本工具与其清单只存
  「目录结构 + 顶层条目数 + 关键文件」，不存资源内容、不含账号数据。
"""
import argparse
import json
import os
import subprocess
import sys

# --- 项目路径引导（物理分层 2026-11-10，勿删）---
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
DEFAULT_LOCAL_ROOT = os.path.join(PROJECT_ROOT, "neuralcloud_resources")
DEFAULT_MANIFEST = os.path.join(nc_bootstrap.DATA, "resource_layout_manifest.json")
DEFAULT_PKG = "com.sunborn.neuralcloud.cn"
DEVICE_FILES_TPL = "/sdcard/Android/data/%s/files"

# 客户端实际读取的路径（证据：CRIWARE logcat `path = media/audios/*.acb`、
# PathConsts.lua `Res/media/videos/...`、PITFALLS I/O 章）。
# src 相对本地资源根；dst 相对设备 files/。
MAPPINGS = (
    {
        "src": "bundles", "dst": "bundles",
        "why": "核心 AssetBundle 根，客户端只读 files/bundles/（放错会卡 20%）",
        "children": ("built-in-res", "editor", "fx", "packages",
                     "ragdoll mecanim mixer", "res"),
        "files": ("resmainfest.ab", "shaders.ab", "shared_fx_r.ab"),
    },
    {
        "src": "media/audios", "dst": "media/audios",
        "why": "CRIWARE 音频包根；缺 media/ 这一层即全游戏无声",
        "files": ("UI.acb", "Mus_Home.acb", "yuntu_proj.acf",
                  "Voice/JA_JP/VO_zion.acb"),
    },
    {
        "src": "media/videos", "dst": "media/videos",
        "why": "USM 剧情/角色动画，PathConsts 按 Res/media/videos 取",
        "files": (),
    },
)

# 历史扁平布局：必须保留，工具只检查存在性（不要求与本地一致）。
LEGACY_DIRS = ("audios", "videos", "res", "fx", "il2cpp", "save_data")


# ------------------------------------------------------------------ 本地
def _local_dir_info(path):
    if not os.path.isdir(path):
        return {"exists": False, "count": 0, "entries": []}
    entries = sorted(os.listdir(path))
    return {"exists": True, "count": len(entries), "entries": entries}


def local_manifest(root):
    out = {"root": os.path.abspath(root), "dirs": {}, "key_files": {}}
    for m in MAPPINGS:
        p = os.path.join(root, *m["src"].split("/"))
        info = _local_dir_info(p)
        out["dirs"][m["src"]] = info
        for rel in m.get("files", ()):
            fp = os.path.join(p, *rel.split("/"))
            out["key_files"][m["src"] + "/" + rel] = (
                os.path.getsize(fp) if os.path.isfile(fp) else -1)
        for child in m.get("children", ()):
            cp = os.path.join(p, child)
            out["key_files"]["[dir] " + m["src"] + "/" + child] = (
                1 if os.path.isdir(cp) else -1)
    # 顶层结构：用来识别「本地备份自己被压扁」
    out["top_level"] = sorted(os.listdir(root)) if os.path.isdir(root) else []
    return out


# ------------------------------------------------------------------ 设备
def _adb_ok(serial):
    try:
        cmd = ["adb"] + (["-s", serial] if serial else []) + ["devices"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and "device" in r.stdout
    except Exception:
        return False


def _adb_shell(script, serial, timeout=25):
    """在设备上以 root 执行一段 sh；返回 stdout（去掉 \\r）。

    注意：adb 1.0.26 在 Windows Git Bash 下会把 `/sdcard/...` 参数做路径转换，
    所以这里用 Python subprocess 传参列表（不经过 shell 转换），并把整条
    `su -c '...'` 作为**单个** adb 参数，避免嵌套引号被二次解析。
    """
    cmd = ["adb"] + (["-s", serial] if serial else []) + \
          ["shell", "su -c '%s'" % script.replace("'", "'\\''")]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").replace("\r", "").strip()
    except Exception as e:
        return "<ADB_ERROR %s>" % e


def _dev_dir(path, serial):
    """返回 (是否存在, 顶层条目数)。用 test + wc，不依赖 $()/嵌套引号。

    adb 1.0.26 把整条 `su -c '...'` 作为单参数下发，脚本里再嵌 `$(if ...)` 会
    被引号吃掉并返回空串（实测），所以宁可多几次 adb 往返，也要逐项确定性探测。
    """
    script = ('test -d "%s" && echo YES || echo NO; '
              'ls -1 "%s" 2>/dev/null | wc -l') % (path, path)
    raw = _adb_shell(script, serial)
    lines = [x.strip() for x in raw.splitlines() if x.strip()]
    exists = bool(lines) and lines[0] == "YES"
    count = -1
    for x in lines[1:]:
        if x.lstrip("-").isdigit():
            count = int(x)
            break
    return exists, count


def _dev_file(path, serial):
    return "YES" in _adb_shell('test -f "%s" && echo YES || echo NO' % path,
                               serial)


def device_manifest(pkg, serial):
    base = DEVICE_FILES_TPL % pkg
    out = {"base": base, "dirs": {}, "key_files": {}, "legacy": {}}
    ok, _n = _dev_dir(base, serial)
    out["base_ok"] = ok
    if not ok:
        out["error"] = "设备 files/ 根不存在或 adb 无 root：%s" % base
        return out
    for m in MAPPINGS:
        dpath = "%s/%s" % (base, m["dst"])
        exists, cnt = _dev_dir(dpath, serial)
        out["dirs"][m["dst"]] = cnt if exists else -1
        for rel in m.get("files", ()):
            out["key_files"]["%s/%s" % (m["dst"], rel)] = _dev_file(
                "%s/%s" % (dpath, rel), serial)
        for child in m.get("children", ()):
            out["key_files"]["%s/%s" % (m["dst"], child)] = _dev_dir(
                "%s/%s" % (dpath, child), serial)[0]
    for d in LEGACY_DIRS:
        out["legacy"][d] = _dev_dir("%s/%s" % (base, d), serial)[0]
    return out


# ------------------------------------------------------------------ 比对
def compare(local, device):
    """返回 (rows, n_fail, n_warn)。rows: [{status, item, detail}]。"""
    rows = []
    n_fail = n_warn = 0

    def add(status, item, detail):
        nonlocal n_fail, n_warn
        rows.append({"status": status, "item": item, "detail": detail})
        if status == "FAIL":
            n_fail += 1
        elif status == "WARN":
            n_warn += 1

    # 0) 本地备份自身不能被压扁
    top = local.get("top_level") or []
    if not top:
        add("FAIL", "本地资源根", "目录不存在或为空：%s" % local.get("root"))
    if "audios" in top or "videos" in top:
        add("FAIL", "本地层级", "本地根出现扁平 audios/ 或 videos/ —— 备份本身已被压扁，"
            "正确形状是 media/audios 与 media/videos")
    if "media" not in top:
        add("FAIL", "本地层级", "缺 media/ 这一层（客户端按 media/audios/*.acb 读取）")

    # 1) 每个映射：本地存在 / 设备存在 / 顶层条目数一致 / 关键文件齐全
    for m in MAPPINGS:
        li = local["dirs"].get(m["src"], {})
        if not li.get("exists"):
            add("FAIL", m["src"], "本地缺失：%s（%s）" % (m["src"], m["why"]))
            continue
        add("OK", m["src"] + " 本地", "%d 个顶层条目" % li["count"])
        if device is None:
            continue
        dcnt = device.get("dirs", {}).get(m["dst"], -2)
        if dcnt == -1 or dcnt == -2:
            add("FAIL", m["dst"] + " 设备",
                "设备目录不存在 → 层级错位。应存在 %s/%s（%s）"
                % (device.get("base"), m["dst"], m["why"]))
            continue
        for child in m.get("children", ()):
            key = "%s/%s" % (m["dst"], child)
            if not device.get("key_files", {}).get(key, False):
                add("FAIL", key, "设备缺子目录 %s" % child)
        for rel in m.get("files", ()):
            key = "%s/%s" % (m["dst"], rel)
            if not device.get("key_files", {}).get(key, False):
                add("FAIL", key, "设备缺关键文件（客户端会直接读失败）")
        if dcnt != li["count"]:
            add("FAIL", m["dst"] + " 条目数",
                "本地 %d ≠ 设备 %d → 推送不完整或多推了一层"
                % (li["count"], dcnt))
        else:
            add("OK", m["dst"] + " 设备",
                "%d 个顶层条目，与本地一致" % dcnt)

    if device is None:
        return rows, n_fail, n_warn
    if device.get("error"):
        add("FAIL", "adb", device["error"])
        return rows, n_fail, n_warn
    if device.get("base_ok") is False:
        add("FAIL", "设备 files/", "根目录不存在：%s" % device.get("base"))
    for d, ok in (device.get("legacy") or {}).items():
        if not ok:
            add("WARN", "legacy files/" + d,
                "历史扁平目录缺失；I3 规定扁平布局与 bundles/media 并存，"
                "不要为「整洁」删除任何一套")
    return rows, n_fail, n_warn


def check_against_baseline(local, saved):
    """与已固化清单比对，检测本地备份是否被改动/压扁。"""
    rows, n_fail = [], 0
    for key, info in (saved.get("dirs") or {}).items():
        cur = local["dirs"].get(key, {})
        if not cur.get("exists"):
            rows.append({"status": "FAIL", "item": key,
                         "detail": "清单里有，本地已不存在"})
            n_fail += 1
        elif cur.get("count") != info.get("count"):
            rows.append({"status": "FAIL", "item": key,
                         "detail": "顶层条目数 %d → %d（与清单不一致）"
                                   % (info.get("count", 0), cur.get("count", 0))})
            n_fail += 1
        else:
            rows.append({"status": "OK", "item": key,
                         "detail": "%d 个顶层条目，与清单一致" % cur["count"]})
    for key, size in (saved.get("key_files") or {}).items():
        cur = local["key_files"].get(key, -1)
        if (size > 0) != (cur > 0):
            rows.append({"status": "FAIL", "item": key,
                         "detail": "关键文件存在性与清单不符"})
            n_fail += 1
    return rows, n_fail


def plan(root, pkg):
    base = DEVICE_FILES_TPL % pkg
    print("# 推送计划（只打印，不执行）—— 逐条显式写目标目录，杜绝层级错位")
    print("# 前提：先跑 `py -3.13 verify_resource_layout.py --local-only`，FAIL 为 0 才能推。")
    print("# adb 1.0.26.29 两个已知坑：")
    print("#   * `adb push <dir>/.  <dest>` → cannot stat；")
    print("#   * `adb push <含子目录的目录> <dest>` → 只推第一个文件。")
    print("# 因此只能逐顶层条目推，或用 tar + su 在设备侧展开。")
    print()
    print("# ① 建目标层级（缺 media/ 是无声的直接原因）")
    print('MSYS_NO_PATHCONV=1 adb shell "su -c \'mkdir -p %s/bundles %s/media/audios %s/media/videos\'"'
          % (base, base, base))
    print()
    print("# ② 大目录优先用「设备侧从扁平布局复制」，避免 398 次 push")
    print('MSYS_NO_PATHCONV=1 adb shell "su -c \'cp -r %s/audios/. %s/media/audios/ && cp -r %s/videos/. %s/media/videos/\'"'
          % (base, base, base, base))
    print("#    若设备扁平目录也没有，才从 PC 推（逐顶层条目）：")
    for m in MAPPINGS:
        p = os.path.join(root, *m["src"].split("/"))
        if not os.path.isdir(p):
            continue
        entries = sorted(os.listdir(p))
        print("    # %s → %s/%s  (%d 个顶层条目)"
              % (m["src"], base, m["dst"], len(entries)))
        if len(entries) <= 12:
            for e in entries:
                print("    MSYS_NO_PATHCONV=1 adb push \"%s\" \"%s/%s/%s\""
                      % (os.path.join(p, e), base, m["dst"], e))
        else:
            print("    # 条目过多：先 tar 打包 → push 单个 tar → su 在设备侧展开；")
            print("    # 不要直接 adb push 整个目录（adb 1.0.26 只推第一个文件）")
    print()
    print("# ③ 推送后必跑（退出码 0 才算推对）")
    print("py -3.13 verify_resource_layout.py --check")
    print("# 冷启动游戏并确认 logcat 无 `Can not open ACB file`：")
    print('adb logcat -c ; adb shell am force-stop %s ; '
          'adb shell "monkey -p %s -c android.intent.category.LAUNCHER 1"'
          % (pkg, pkg))
    print('sleep 30 ; adb shell "logcat -d | grep -ci \'Can not open ACB file\'"  # 期望 0')


def print_rows(rows):
    sym = {"OK": "[ OK ]", "WARN": "[WARN]", "FAIL": "[FAIL]"}
    for r in rows:
        print("%s %-38s %s" % (sym.get(r["status"], "[ ? ]"),
                               r["item"], r["detail"]))


def main():
    ap = argparse.ArgumentParser(description="资源包位置校验 / 防错位")
    ap.add_argument("--root", default=DEFAULT_LOCAL_ROOT, help="本地资源根")
    ap.add_argument("--pkg", default=DEFAULT_PKG, help="设备包名")
    ap.add_argument("--serial", default=None, help="adb -s 序列号")
    ap.add_argument("--check", action="store_true", help="本地 + 设备全量核对")
    ap.add_argument("--local-only", action="store_true", help="只体检本地备份")
    ap.add_argument("--device-only", action="store_true", help="只采设备布局")
    ap.add_argument("--save-manifest", action="store_true",
                    help="把本地布局固化为清单（默认 server/data/resource_layout_manifest.json）")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST, help="清单路径")
    ap.add_argument("--compare", action="store_true", help="与已固化清单比对")
    ap.add_argument("--plan", action="store_true", help="打印不会错位的推送命令")
    ap.add_argument("--json-out", default=None, help="把核对结果写成 JSON")
    args = ap.parse_args()

    if args.plan:
        plan(args.root, args.pkg)
        return 0
    if not (args.check or args.local_only or args.device_only or
            args.save_manifest or args.compare):
        args.check = True

    local = local_manifest(args.root)
    if args.save_manifest:
        os.makedirs(os.path.dirname(args.manifest), exist_ok=True)
        with open(args.manifest, "w", encoding="utf-8") as f:
            json.dump(local, f, ensure_ascii=False, indent=1)
        print("[save] 清单已固化: %s" % args.manifest)
        print("       %d 个映射目录 / %d 个关键文件"
              % (len(local["dirs"]), len(local["key_files"])))
        if not (args.compare or args.check or args.local_only):
            return 0

    if args.compare:
        if not os.path.isfile(args.manifest):
            print("[FAIL] 清单不存在，请先 --save-manifest")
            return 1
        saved = json.load(open(args.manifest, encoding="utf-8"))
        rows, n_fail = check_against_baseline(local, saved)
        print("=== 本地备份 vs 已固化清单 ===")
        print_rows(rows)
        print("结果: %d 项不一致" % n_fail)
        if args.json_out:
            json.dump({"rows": rows, "fail": n_fail},
                      open(args.json_out, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
        return 1 if n_fail else 0

    device = None
    if args.check or args.device_only:
        if not _adb_ok(args.serial):
            print("[FAIL] adb 不可用 / 无设备，无法核对设备布局")
            return 2
        device = device_manifest(args.pkg, args.serial)
        if args.device_only:
            print(json.dumps(device, ensure_ascii=False, indent=1))
            return 0
    elif args.local_only:
        pass

    rows, n_fail, n_warn = compare(local, device)
    print("=== 资源包位置校验 ===")
    print("本地根 : %s" % local["root"])
    if device:
        print("设备根 : %s" % device.get("base"))
    print("-" * 100)
    print_rows(rows)
    print("-" * 100)
    print("结果: %d FAIL / %d WARN  → %s"
          % (n_fail, n_warn, "允许推送" if n_fail == 0 else "禁止推送，先修层级"))
    if args.json_out:
        json.dump({"local": local, "device": device, "rows": rows,
                   "fail": n_fail, "warn": n_warn},
                  open(args.json_out, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
