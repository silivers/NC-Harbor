#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""逆向官方 factory_order 配置表 -> server/data/factory_order.json（可复跑）。

## 背景（PITFALLS AF.6 已作废，此法为准）

`analysis/extracted/configs/LuaConfigs.factory_order.lua` 是 **xLua 定制头 32 字节**
的 Lua 5.3 二进制 chunk。旧结论「服务端反编译出来是空表 `[[]]`」是错的：
`lua_table.load_bound()` 只读 Lua 文本，喂二进制自然得到空表；`unluac` 直接读也
因头非标准失败。正确姿势有两步（本工具采用更稳的 lupa 直达法）：

1. 用运行时 `string.dump()` 的标准 5.3 头 **前 33 字节** 替换定制头 32 字节后的
   body（`raw[32:]`）。定制头把 `sizeof(size_t)` 写成了 4，而 64 位 Lua 运行时是 8，
   直接用 `_archive/.../lua53_decompile.norm()` 的固定头会 `size_t size mismatch`；
   借运行时自己的头最稳，且 body 指令是标准 5.3，无需重编译。
2. `lupa.lua53` 加载该 chunk 并调用，得到 **带 metatable `__index` 的表**。缺省字段
   （`outPutItemNum=1` / `raw_material={}` / `time_cost=360` …）由 `__index` 补齐，
   所以访问 `cfg.outPutItemNum` 拿到的才是客户端运行时真值——绝不能只看 raw 字段
   就把缺省当 nil/0（那样会少发货）。

## 用法

    # 重新生成（需带 lupa 的 Python 3.13）
    python tools/ops/dump_factory_order.py
    # 只校验入库 JSON 与官方字节码一致（不写文件，退出码判定）
    python tools/ops/dump_factory_order.py --check

失败一律非零退出 + 明确原因，绝不静默产出空表（PITFALLS：补丁假绿）。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import argparse
import hashlib
import json
import os
import sys

ROOT = nc_bootstrap.ROOT
SRC = os.path.join(ROOT, "analysis", "extracted", "configs", "LuaConfigs.factory_order.lua")
OUT = os.path.join(nc_bootstrap.SERVER, "data", "factory_order.json")

# 与发货相关、且需要固化的字段（走 __index 取运行时真值）
FIELDS = ("outPutItemId", "outPutItemNum", "time_cost", "raw_material",
          "materialOrder", "type", "name", "id")


def _dec(k):
    return k.decode("utf-8", "replace") if isinstance(k, bytes) else k


def _to_py(v):
    if "LuaTable" in type(v).__name__:
        return {_dec(k): _to_py(x) for k, x in v.items()}
    if isinstance(v, dict):
        return {_dec(k): _to_py(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_to_py(x) for x in v]
    return v


def dump_orders():
    """返回 {str(orderId): {字段: 运行时真值}}；缺 lupa 或格式不符直接抛错。"""
    try:
        import lupa.lua53 as lm
    except ImportError as e:
        raise RuntimeError("需要 lupa（用 Python313 解释器），import 失败: %s" % e)
    raw = open(SRC, "rb").read()
    if raw[:4] != b"\x1bLua" or len(raw) < 40:
        raise RuntimeError("源不是 xLua Lua5.3 二进制 chunk: %s (%dB)" % (SRC, len(raw)))

    L = lm.LuaRuntime(encoding=None, unpack_returned_tuples=False)
    # 借运行时标准头对齐 ABI（定制头 sizeof(size_t)=4 与 64 位运行时 8 不符）
    std_hdr = L.eval("string.dump(function() return 1 end)")[:33]
    L.globals().CHUNK = std_hdr + raw[32:]
    L.execute(
        "ROOT = (function() local f,e = load(CHUNK); "
        "if not f then error(e) end; return f() end)()"
    )
    # 在 Lua 侧显式走 __index 拷贝成普通表（Python 侧 table.items() 只给 raw 字段）
    L.execute(
        "COPY = (function() local out = {}; for id, cfg in pairs(ROOT) do out[id] = {"
        + ",".join("%s = cfg.%s" % (f, f) for f in FIELDS)
        + "} end; return out end)()"
    )
    py = _to_py(L.eval("COPY"))
    intkeys = sorted(k for k in py if isinstance(k, int))
    if len(intkeys) < 60:
        raise RuntimeError("解出的订单数异常: %d（应约 64）" % len(intkeys))
    out = {}
    for k in intkeys:
        v = py[k]
        out[str(k)] = {
            "outPutItemId": int(v.get("outPutItemId") or 0),
            "outPutItemNum": int(v.get("outPutItemNum") or 1),
            "time_cost": int(v.get("time_cost") or 360),
            "raw_material": {str(a): int(b) for a, b in (v.get("raw_material") or {}).items()},
        }
    return out, hashlib.sha256(raw).hexdigest()


def _build_doc(orders, sha):
    return {
        "_source": "LuaConfigs.factory_order.lua (xLua Lua5.3 chunk, runtime-header + lupa.lua53 加载)",
        "_sha256": sha,
        "_NOTICE": (
            "官服官方配方真值；outPutItemNum/raw_material/time_cost 缺省由表 metatable "
            "__index 补齐（缺省 outPutItemNum=1, raw_material={}, time_cost=360），"
            "不是 nil/0，已用 lupa.lua53 运行时加载官方 chunk 实测；"
            "产出 = outPutItemNum × num。勿手改，用 tools/ops/dump_factory_order.py 重生成。"
        ),
        "orders": orders,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验入库 JSON 与官方字节码一致")
    args = ap.parse_args(argv)
    try:
        orders, sha = dump_orders()
    except Exception as e:
        print("[FAIL] 解表失败: %s" % e)
        return 2
    doc = _build_doc(orders, sha)
    if args.check:
        if not os.path.exists(OUT):
            print("[FAIL] 入库文件不存在: %s" % OUT)
            return 3
        cur = json.load(open(OUT, encoding="utf-8"))
        if cur.get("orders") != doc["orders"]:
            print("[FAIL] factory_order.json 与官方字节码不一致（orders 不同）")
            return 4
        print("[OK] factory_order.json 与官方字节码一致（%d 单, sha256=%s）" % (len(orders), sha[:12]))
        return 0
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    with open(OUT, "wb") as f:
        f.write(text.replace("\n", "\r\n").encode("utf-8"))
    print("[OK] 已生成 %s（%d 单, sha256=%s）" % (OUT, len(orders), sha[:12]))
    for k in (1, 2, 7, 37, 45, 49, 59):
        if k in orders:
            print("  order %-3d -> %s" % (k, orders[str(k)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
