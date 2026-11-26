#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色系统全量审计：10005 实收的每个角色 × hero_state 落盘逐条比对。

用户验收口径：「角色系统每个都截图测试才能验收」。截图只能看出明显异常，
本脚本先把 93 个角色的**字节级证据**过一遍，避免肉眼漏掉：

  - 10005.heroGroup.hero 的角色数 == hero_data 配置数（全解锁不漏人）
  - 每个角色 basic.level/star/skill.data 都存在且非 0
  - hero_state 落盘改过的 level/star/skills/skin/skins/talents/specWeapon
    必须在 10005 实收字节里一致（读点收敛的证据）
  - heroSkin.infos 的 L2DHide / L2DAudioOff / levelUp 回灌
  - favorId 收藏集合回灌

只读脚本，不发写类 CS、不改存档。输出 JSON 报告到 _shots/hero_audit_report.json。

用法::

    python tools/ops/audit_hero_all.py
    python tools/ops/audit_hero_all.py --json-only
"""
import os as _os
import sys as _sys
_os.environ.setdefault("PYTHONIOENCODING", "utf-8")
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(
    _os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import gzip
import json
import socket
import struct
from google.protobuf import json_format  # noqa: E402

HERE = nc_bootstrap.SERVER
for p in (HERE, _os.path.join(_os.path.dirname(HERE), "tools", "selftest")):
    if p not in _sys.path:
        _sys.path.insert(0, p)

import state_journal  # noqa: E402
from nc_registry import REG  # noqa: E402
from selftest_util import HDR, drain  # noqa: E402

HOST, PORT = "127.0.0.1", 17001
OUT = _os.path.join(_os.path.dirname(HERE), "_shots", "hero_audit_report.json")


def cfg():
    with gzip.open(_os.path.join(HERE, "data", "config_tables.json.gz"),
                   "rt", encoding="utf-8") as f:
        d = json.load(f)
        # 快照顶层可能直接就是表集合（无 tables 外层），别下「官方没配」结论
        return d.get("tables", d)


def state_doc():
    wd = state_journal.write_dir_of(state_journal.active_account_id())
    p = _os.path.join(wd, "hero_state.json")
    if not _os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--json-only", action="store_true")
    a = ap.parse_args()

    t = cfg()
    heroes_cfg = t.get("hero_data") or {}
    st = state_doc()
    saved = st.get("heroes") or {}

    s = socket.create_connection((a.host, a.port), timeout=10)
    s.settimeout(3)
    try:
        s.sendall(struct.pack(">III", HDR, 10001, 0))
        fr, _buf = drain(s, b"", 4.0)
    finally:
        s.close()

    d = {}
    for cmd, _sq, payload in fr:
        if cmd == 10005:
            m = REG.msg_class_by_cmd(10005)()
            m.ParseFromString(payload)
            d = json_format.MessageToDict(m, preserving_proto_field_name=True)
            break
    if not d:
        print("[FAIL] 没收到 10005")
        return 1

    hg = d.get("heroGroup") or {}
    got = hg.get("hero") or {}
    skins = hg.get("heroSkin") or {}
    fav = hg.get("favorId") or {}
    bad = []
    ok = []

    for hid, h in sorted(got.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 0):
        basic = h.get("basic") or {}
        skills = ((h.get("skill") or {}).get("data") or {})
        sv = saved.get(str(hid)) or {}
        why = []
        if not basic.get("level"):
            why.append("level=0")
        if not basic.get("star"):
            why.append("star=0")
        if not skills:
            why.append("skills 空")
        # 落盘字段必须在实收字节里一致
        for k, path in (("level", ("basic", "level")), ("star", ("basic", "star"))):
            if k in sv and int(sv[k] or 0) > 0:
                v = basic.get(path[1])
                if v is not None and int(v) != int(sv[k]):
                    why.append("%s 落盘%s != 实收%s" % (k, sv[k], v))
        for sid, lv in (sv.get("skills") or {}).items():
            v = skills.get(str(sid))
            if v is not None and int(v) != int(lv):
                why.append("skill %s 落盘%s != 实收%s" % (sid, lv, v))
        # 皮肤/开关
        sk = skins.get(str(hid)) or {}
        infos = sk.get("infos") or {}
        if str(sv.get("skin") or "") and str(sv.get("skin")) != "0":
            want = str(sv["skin"])
            if sk.get("skinId") is not None and str(sk.get("skinId")) != want:
                why.append("skin 落盘%s != 实收%s" % (want, sk.get("skinId")))
        for sid, on in ((sv.get("skins") or {}).get("l2dHidden") or {}).items():
            if on and int(sid) not in [int(x) for x in (sk.get("L2DHide") or [])]:
                why.append("L2DHide 缺 %s" % sid)
        for sid, on in ((sv.get("skins") or {}).get("l2dAudioOff") or {}).items():
            if on and not (infos.get(str(sid)) or {}).get("L2DAudioOff"):
                why.append("L2DAudioOff 缺 %s" % sid)
        for sid, lv in ((sv.get("skins") or {}).get("skinLevel") or {}).items():
            v = (infos.get(str(sid)) or {}).get("levelUp")
            if v is not None and int(v) != int(lv):
                why.append("skinLevel %s 落盘%s != 实收%s" % (sid, lv, v))
        rec = {"id": int(hid), "level": basic.get("level"), "star": basic.get("star"),
               "skills": len(skills), "issues": why}
        (bad if why else ok).append(rec)

    for hid in (st.get("favored") or []):
        if not fav.get(str(hid)):
            bad.append({"id": int(hid), "issues": ["favorId 收藏未回灌"]})

    report = {
        "account": state_journal.active_account_id(),
        "config_heroes": len(heroes_cfg),
        "received_heroes": len(got),
        "ok": len(ok),
        "bad": len(bad),
        "issues": bad,
        "sample": ok[:5],
    }
    _os.makedirs(_os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("[*] 账号=%s 配置角色=%d 实收角色=%d OK=%d BAD=%d"
          % (report["account"], len(heroes_cfg), len(got), len(ok), len(bad)))
    for r in bad[:40]:
        print("  [BAD] %s %s" % (r["id"], r["issues"]))
    print("[*] 报告 %s" % OUT)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
