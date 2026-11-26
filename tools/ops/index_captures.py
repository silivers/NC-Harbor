#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整理所有 pcap（server/captures、_shots、analysis、gateway、_archive 快照），
产出 CAPTURE_MANIFEST.json + CAPTURE_INDEX.md。

复用 tools/ops/summarize_capture.py 的 collect / name_of / audit_levels，
避免重复实现 TCP 重组逻辑。一次只算一次 feature_audit 覆盖等级。

2026-11-24：纳入 _shots（官服缺口包落点）；新增「位置」列；把原手工追加的
第五章解码资产说明并入自动生成，避免重跑覆盖丢失；缺口 4 条口径改为
「空包边界、非功能欠账」。本脚本只读 pcap，不移动/删除任何文件。
"""
from __future__ import annotations
import os as _os, sys as _sys, json, glob, datetime
from collections import Counter

# --- 项目路径引导（物理分层，勿删）---
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

HERE = _os.path.dirname(_os.path.abspath(__file__))
ROOT = _os.path.dirname(_os.path.dirname(HERE))
_sys.path.insert(0, HERE)
_sys.path.insert(0, _os.path.join(ROOT, "tools", "ops"))
_sys.path.insert(0, nc_bootstrap.SERVER)

import summarize_capture as sc  # noqa: E402

# 当前官服缺口 4 条（2026-11-24 口径）：服务端无写 handler、回空包，
# 已定性为安全空包/真值边界，**不是功能缺口**。列入索引仅跟踪「官服是否抓到」，
# 抓不到不需要补功能。历史 6 条（圣灵进阶/抽卡）已结案，不再跟踪。
FEATURE_CS = {
    "缺口 35008(活动)": 35008,
    "缺口 30403(探索局内)": 30403,
    "缺口 30415(探索局内)": 30415,
    "缺口 30419(探索局内)": 30419,
}


def categorize(path):
    p = _os.path.normpath(path)
    base = _os.path.basename(p)
    if "official" in base:
        return "official"
    if "analysis" in p.replace("\\", "/").split("/"):
        return "analysis"
    if "gateway" in p.replace("\\", "/").split("/"):
        return "gateway"
    return "offline"


def index_one(path):
    try:
        frames = sc.collect(path)
    except Exception as exc:
        return {"path": path, "error": str(exc)}
    up = Counter(c for _, u, c, _, _ in frames if u)
    dn = Counter(c for _, u, c, _, _ in frames if not u)
    up_bytes = {}
    dn_bytes = {}
    for _, u, cmd, _, body in frames:
        (up_bytes if u else dn_bytes).setdefault(cmd, []).append(len(body))
    cs_rows = {}
    gaps = []
    for cs in sorted(up):
        n = up[cs]
        avg = sum(up_bytes.get(cs, [0])) // max(1, len(up_bytes.get(cs, [1])))
        lv, mod, enum = sc.audit_levels().get(cs, ("-", "-", None))
        enum = enum or sc.name_of(cs)
        paired = cs + 1
        dn_n = dn.get(paired, 0)
        dn_avg = ("%dB" % (sum(dn_bytes.get(paired, [0])) // len(dn_bytes.get(paired, [1])))) if dn_bytes.get(paired) else "-"
        cs_rows[str(cs)] = {"name": enum, "module": mod, "level": lv,
                            "frames": n, "avg": avg,
                            "paired_sc": paired, "sc_frames": dn_n, "sc_avg": dn_avg}
        if lv == "L1":
            gaps.append({"cs": cs, "name": enum, "module": mod,
                         "sc_frames": dn_n, "sc_avg": dn_avg})
    st = _os.stat(path)
    try:
        rel = _os.path.relpath(path, ROOT).replace("\\", "/")
    except ValueError:
        rel = path
    return {
        "path": path,
        "rel": rel,
        "size": st.st_size,
        "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        "cat": categorize(path),
        "n_up": sum(up.values()),
        "n_dn": sum(dn.values()),
        "n_cs": len(up),
        "n_sc": len(dn),
        "cs": cs_rows,
        "gaps": gaps,
    }


def main():
    roots = [
        _os.path.join(ROOT, "server", "captures"),
        _os.path.join(ROOT, "_shots"),  # 真机/官服抓包落点（含 2026-11-24 官服缺口包）
        _os.path.join(ROOT, "analysis"),
        _os.path.join(ROOT, "gateway"),
        _os.path.join(ROOT, "_archive", "2026-10-07_mid", "captures"),
    ]
    files = []
    for r in roots:
        for p in sorted(glob.glob(_os.path.join(r, "*.pcap"))):
            files.append(p)
    recs = [index_one(p) for p in files]

    out_dir = _os.path.join(ROOT, "server", "captures")
    manifest = _os.path.join(out_dir, "CAPTURE_MANIFEST.json")
    json.dump(recs, open(manifest, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # ---- 4 块功能覆盖状态 ----
    feat_status = {}  # cs -> {present_in: [official files], ...}
    for label, cs in FEATURE_CS.items():
        present = []
        for r in recs:
            if r.get("cat") == "official" and str(cs) in r.get("cs", {}):
                present.append(_os.path.basename(r["path"]))
        feat_status[label] = {"cs": cs, "present_in_official": present}

    # ---- 生成 markdown ----
    lines = []
    lines.append("# 抓包资产索引 (CAPTURE_INDEX)")
    lines.append("")
    lines.append("> 自动生成于 %s，由 `tools/ops/index_captures.py` 基于 `summarize_capture` 流重组产出。" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))
    lines.append("> 覆盖等级 L1/L2/L3 取自 `feature_audit`；L1 = 本地仍空包兜底、可依官服帧补。")
    lines.append("")

    lines.append("## 一、官服缺口 4 条 · 抓包状态（2026-11-24 口径）")
    lines.append("")
    lines.append("> 这 4 条服务端**无写 handler、回空包**，已定性为安全空包/真值边界，非功能欠账。")
    lines.append("> 下表「缺帧」仅表示官服抓包未覆盖，不代表需要补 handler；如需验证空包安全性可择机补抓。")
    lines.append("")
    lines.append("| 缺口 | CS | 官服抓包是否含该 CS | 结论 |")
    lines.append("|---|---|---|---|")
    for label, info in feat_status.items():
        cs = info["cs"]
        pres = info["present_in_official"]
        if pres:
            concl = "已有官服帧（%d 个文件）" % len(pres)
            detail = ", ".join(pres)
        else:
            concl = "官服抓包未覆盖（空包边界，非功能缺口）"
            detail = "—"
        lines.append("| %s | `%d` | %s | %s |" % (label, cs, detail, concl))
    lines.append("")

    lines.append("## 二、资产清单（按类别）")
    lines.append("")
    by_cat = {}
    for r in recs:
        by_cat.setdefault(r.get("cat", "?"), []).append(r)
    cat_names = {"official": "官服真机抓包", "offline": "离线服/开发抓包",
                 "analysis": "analysis 离线参考抓包", "gateway": "网关/CDN 抓包", "?": "其他"}
    for cat in ["official", "offline", "analysis", "gateway", "?"]:
        items = by_cat.get(cat)
        if not items:
            continue
        lines.append("### %s (%s)" % (cat_names.get(cat, cat), len(items)))
        lines.append("")
        lines.append("| 文件 | 位置 | 大小 | 修改时间 | 上行帧 | 下行帧 | CS种类 | 关键 CS（前8） |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in sorted(items, key=lambda x: -x.get("size", 0)):
            if "error" in r:
                lines.append("| `%s` | `%s` | - | - | 解析失败: %s |" % (
                    _os.path.basename(r["path"]), r.get("rel", ""), r["error"]))
                continue
            cs_list = list(r.get("cs", {}).items())[:8]
            cs_str = ", ".join("%s(%s)" % (c, v["name"].replace("MSG_CS_", "")) for c, v in cs_list)
            lines.append("| `%s` | `%s` | %d | %s | %d | %d | %d | %s |" % (
                _os.path.basename(r["path"]), r.get("rel", ""),
                r.get("size", 0), r.get("mtime", ""),
                r.get("n_up", 0), r.get("n_dn", 0), r.get("n_cs", 0), cs_str))
        lines.append("")

    lines.append("## 三、缺口 / 边界说明")
    lines.append("")
    lines.append("- 官服缺口 4 条（35008/30403/30415/30419）：无 handler 空包边界，非功能欠账；")
    lines.append("  2026-11-24 两次官服抓包（`_shots/official_gaps_probe*.pcap`）均未触发这 4 条，抓到的邮件链/芯片组/周挑战均为已实现 L2/L3。")
    lines.append("- NormalEnterLobby / 档案室：cmdmap 无离散 CS，属已知真实缺口；其客户端触发命令需靠抓包反推。")
    lines.append("- 历史 6 条（圣灵进阶 29002/29004/29017、抽卡 30051/30053/30058）已结案，不再列为待补。")
    lines.append("")
    lines.append("## 四、非 pcap 伴随资产备注")
    lines.append("")
    lines.append("- `server/captures/live_*.jsonl`：**非 pcap**，是离线服 `traffic.jsonl` 服务端流量真理源（落盘日志），不是抓包。")
    lines.append("- `server/captures/upcap.jsonl` / `upscan.jsonl`：上行报文扫描结果。")
    lines.append("- `*-_down.json` / `sum_*.json` / `official_*_shape_*.json`：已解析的形状/会话 JSON（派生产物）。")
    lines.append("- `raw_127-0-0-1_*.bin`：零星裸 socket dump（1B~141B），废片，可归档。")
    lines.append("- `_shots/`：真机截图证据（PNG）+ 2 个官服缺口 pcap；图片不是抓包资产，索引仅收 pcap。")
    lines.append("- 内存 MEMORY.md 引用的 `official_session_20261110_1940.pcap` / `cap_res_2.pcap` 路径保持不变（未移动）。")
    lines.append("")
    lines.append("## 五、官服抓包解码资产（2026-11-15 快照，数字为该时点口径）")
    lines.append("")
    lines.append("> 本节数字（L1=227 / 采真值 32）为 2026-11-15 快照，与当前 L1=144 口径不同，勿直接比对。")
    lines.append("")
    lines.append("`official_20261115_0952.jsonl`（1203 帧 / 105 上行 / 102 下行，约 31 分钟）已通过")
    lines.append("PC 侧 TCP 中继 + 设备 DNAT 抓取，抓取后**已停止中继并撤销 DNAT**（设备恢复直连官服）。")
    lines.append("")
    lines.append("解码工具：`tools/ops/decode_official_capture.py`")
    lines.append("- 下行 SC 明文（协议下行不加密）按 cmdmap `fq_type` 全量解码；")
    lines.append("- 上行 CS 为密文，仅登记出现次数，不解密；")
    lines.append("- 仅对解码后的 `data` 做脱敏（openid/uid/token/name/device 等 denylist + 长串打码）；")
    lines.append("- 产出两份派生产物（**均已被 .gitignore 排除，不入库**）：")
    lines.append("  - `official_20261115_0952_decoded.json`：全量 SC 字段 schema + 脱敏样本；")
    lines.append("  - `official_20261115_0952_gap_truth.json`：**32 个已采样 L1 缺口**的 SC 真值（字段 schema + 脱敏样本）。")
    lines.append("")
    lines.append("当前覆盖：L1 空白缺口共 227，已采到官服真值 **32**（探索局内 3031x/3034x/3036x、ATH 芯片 307xx、抽卡/LOTTERY、周常、邮件/月卡/station 等常驻系统）。")
    lines.append("剩余 195 个缺口未抓到，集中在活动类（多数限时活动可能已过期）与探索局内事件块（30403–30491）。")
    lines.append("")
    lines.append("> 脱敏核验：所有 `uid`/`name` 值已 `<REDACTED>`；残留的 `uid` 仅为**其他玩家**在榜单/探索怪物组/ATH 榜中作为 protobuf map 键出现，非本账号。")
    lines.append("> 原始 `*.jsonl`（含本账号明文 uid）与解码产物均被 .gitignore 排除，不会提交。")
    lines.append("")
    lines.append("> 本索引仅生成元数据，**未移动/删除任何文件**。如需按类别归置或清理废片，请确认后执行。")

    idx = _os.path.join(out_dir, "CAPTURE_INDEX.md")
    open(idx, "w", encoding="utf-8").write("\n".join(lines))
    print("[+] manifest -> %s (%d files)" % (manifest, len(recs)))
    print("[+] index    -> %s" % idx)
    # 终端也打印四块状态摘要
    print("\n=== 官服缺口 4 条抓包覆盖（空包边界，非功能欠账）===")
    for label, info in feat_status.items():
        print("  %s (CS %d): %s" % (
            label, info["cs"],
            ", ".join(info["present_in_official"]) or "未覆盖"))


if __name__ == "__main__":
    main()
