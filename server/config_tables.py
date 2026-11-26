#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端本地配置表访问层（零外部依赖、只读）。

为什么存在：
  以前 gen_* / handler 直接映射 `analysis/decompiled/configs/LuaConfigs.*.lua`，
  而 analysis/decompiled/ 与 analysis/extracted/ 都在 .gitignore 里（0 入库）。
  换台机器 clone 后既没有表、也没有 protobuf 描述符，服务端根本跑不起来。

现在：
  - 全量官方静态配置随仓库落在 server/data/config_tables.json.gz（gzip JSON）。
  - 运行时只经本模块读取；**任何服务端代码不得再引用 analysis/ 解包目录**。
  - 要更新数值：在有解包资源的机器上跑 `python tools/build/build_config_tables.py`，
    提交新快照即可；运行时不需要解包工具、不需要 Lua 反编译器。

用法：
    from config_tables import get, tables, manifest, info
    acts = get("activity")            # 800 条，dict，key 为活动 id（字符串）
    for n in tables(tier="A"): ...   # 服务端直接可用的表名
    info("activity")                 # 该表的分级/记录数/判定依据
"""
import gzip
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SNAPSHOT = os.path.join(DATA, "config_tables.json.gz")
MANIFEST = os.path.join(DATA, "config_tables_manifest.json")

_DATA = None
_MANIFEST = None


def _load():
    global _DATA
    if _DATA is None:
        if not os.path.exists(SNAPSHOT):
            raise FileNotFoundError(
                "缺少服务端本地配置快照 %s；请在有解包资源的机器上跑 "
                "python tools/build/build_config_tables.py 生成并提交" % SNAPSHOT)
        with gzip.open(SNAPSHOT, "rt", encoding="utf-8") as f:
            _DATA = json.load(f)
    return _DATA


def manifest():
    global _MANIFEST
    if _MANIFEST is None:
        with open(MANIFEST, "r", encoding="utf-8") as f:
            _MANIFEST = json.load(f)
    return _MANIFEST


def get(name, default=None):
    """取一张表（dict/list 原始结构）。不存在时返回 default，不抛异常。"""
    return _load().get(name, default)


def available():
    """全部可用表名（已排序）。"""
    return sorted(_load())


def tables(tier=None, domain=None):
    """按可用性分级 / 业务域筛表名。tier ∈ {A,B,C}。"""
    m = manifest()["tables"]
    return sorted(n for n, v in m.items()
                  if (tier is None or v["tier"] == tier)
                  and (domain is None or v["domain"] == domain)
                  and n in _load())


def info(name):
    return manifest()["tables"].get(name)


def count(name):
    v = get(name)
    return len(v) if v is not None and hasattr(v, "__len__") else 0


def validate():
    """自检：快照/manifest 完整、关键表可读、无外部路径依赖。"""
    d, m = _load(), manifest()
    assert len(d) == m["counts"]["parsed"], "快照与 manifest 表数不一致"
    assert set(d) == set(m["tables"]), "快照与 manifest 表名不一致"
    for n in ("activity", "task", "item", "sector_stage", "story_avg",
              "sign_activity", "lottery_reward_pool"):
        assert n in d and len(d[n]) > 0, "关键表缺失: " + n
    assert os.path.dirname(SNAPSHOT) == DATA, "快照不在 server/data/ 内"
    return {"tables": len(d), "records": m["counts"]["total_records"],
            "A": m["counts"]["A"], "B": m["counts"]["B"], "C": m["counts"]["C"],
            "snapshot_mb": round(os.path.getsize(SNAPSHOT) / 1048576, 2)}


if __name__ == "__main__":
    print(json.dumps(validate(), ensure_ascii=False))
