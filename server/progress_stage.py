#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关卡通关事实的真值所有权迁移（strangler，truth-ownership-migration 分支）。

## 它解决什么

历史上「某关是否通关」有**两份真相源**：

* ``sector_stage.json.stages[<sid>]`` —— 真正的写者/读者（``mark_cleared`` 写、
  ``_overlay_stages`` → 30279 读），带 ``state`` / ``passAt`` / ``maxStageId``；
* ``progress.json.counters["stage.cleared:<sid>"]`` —— 结算扇出
  （``SettlementService.fanout``）写入，但**零读者**，真实账号里甚至缺这个 key
  （P0 扇出上线前的存量关卡没补）。

结果是 `progress.json` 名义上是"统一进度真相源"，关卡进度却仍住在 sector_stage，
扇出写的 counter 只是没人看的影子。这就是 `UNIFIED_STATE_MACHINE_FEASIBILITY.md`
§2.4 说的「真值所有权未迁移」。

## 本模块做什么（strangler 三段式，不双写新逻辑）

1. **写点唯一化**：所有通关写入都经 ``record_clear()``，唯一落点是
   ``progress.json.counters[stage.cleared:<sid>]``；同一次写入里的 ``passAt``
   记在 counter 节点上（ProgressStore 的 ``advance`` 只写 value/source/at，
   这里额外补 passAt 到同一节点，不新增文件）。
2. **存量 seed**：``seed_from_sector()`` 把旧 ``sector_stage.json`` 的通关位一次性
   幂等搬进 progress（idem_key 带 migrate 前缀），只在登录/迁移路径调用，
   在线扇出绝不读旧源。
3. **读点迁移**：``cleared_map()`` / ``is_cleared()`` 从 progress 读回关卡集合，
   供 ``_overlay_stages`` 优先使用；读不到时回退旧源（strangler 兼容窗口）。

## 硬边界（沿用项目铁律）

* 只写 ``progress.json``（经 ProgressStore / FeatureStore.save），**不删、不改**
  ``sector_stage.json`` 的任何字段（它是老存档兼容镜像，读它做 seed 除外）。
* 不持有余额、不发奖、不碰 resource.json；首通发奖仍由 first_clear 共享域负责。
* 所有 mutating 操作带业务幂等键；重放不重复推进、不新增账本行。
* passAt 保留：counter 节点里写 ``passAt``，保证 30279 的 records 回灌不回退。

用法::

    from progress_stage import record_clear, cleared_map, seed_from_sector
    record_clear(write_dir, 6202, source="settle:30323", pass_at=1794123318)
    cleared_map(write_dir)           # {6202: {"state": 1, "passAt": ...}}
    seed_from_sector(write_dir)      # 存量关卡一次性迁移，幂等
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import json  # noqa: E402
import os  # noqa: E402

from progress_store import ProgressStore  # noqa: E402

__all__ = ["KEY_FMT", "SECTOR_FILE", "clear_key", "record_clear", "is_cleared",
           "cleared_map", "seed_from_sector", "max_cleared_stage"]

KEY_FMT = "stage.cleared:%d"
SECTOR_FILE = "sector_stage"          # 旧真相源域名（只读做 seed / 兼容回退）
STATE_COMPLETED = 1
_MIGRATE_IDEM = "migrate:stage:%d"    # 存量 seed 的业务幂等键


def clear_key(stage_id):
    """统一进度 key；stageId 归一成 int，避免 "1102" 与 1102 两份域。"""
    return KEY_FMT % int(stage_id or 0)


def _read_sector(write_dir):
    """只读旧 sector_stage.json，缺文件/损坏返回空 dict。"""
    if not write_dir:
        return {}
    path = os.path.join(write_dir, SECTOR_FILE + ".json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def record_clear(write_dir, stage_id, *, source, pass_at=None, ps=None,
                 idem_key=None):
    """唯一写入口：把一次通关记进 progress 的 ``stage.cleared:<sid>``。

    经 ``ProgressStore.advance`` 落盘（带业务幂等、账本 domain=progress）；首次
    写入后把 ``passAt`` 补进同一 counter 节点 —— 这一步也在 ``STATE_LOCK`` 内，
    用 FeatureStore 的读改写完成，保证 30279 回灌的 passAt 不回退到基线老时间。

    :param idem_key: 业务幂等键。调用方可传结算层的 request 级指纹（fanout 用），
        默认 ``settle:<source>:<sid>``。两种口径都收敛到本函数这个**唯一写点**。
    :return: ``ProgressResult``（replay=True 表示本次是重放，未重复推进）。
    """
    sid = int(stage_id or 0)
    if sid <= 0 or not write_dir:
        return None
    store = ps or ProgressStore(write_dir)
    ikey = idem_key or ("settle:%s:%d" % (str(source), sid))
    res = store.advance(clear_key(sid), 1, reason="settle", source=str(source),
                        idem_key=ikey)
    # passAt 补写：只在首次（非 replay）且给了有效时间时做，重放不覆盖首次时间。
    if pass_at and not getattr(res, "replay", False):
        try:
            store.annotate(clear_key(sid), {"passAt": int(pass_at)}, source=source)
        except Exception as e:
            print("[!] progress_stage passAt 补写失败（不影响通关推进）: %s" % e)
    return res


def _counter_node(store, sid):
    """读 progress 里的 counter 节点（dict），没有返回 None。"""
    node = store.counters().get(clear_key(sid))
    return node if isinstance(node, dict) else None


def is_cleared(write_dir, stage_id):
    """从 progress 判定是否通关；progress 缺键时回退旧 sector_stage（兼容窗口）。"""
    sid = int(stage_id or 0)
    if sid <= 0 or not write_dir:
        return False
    try:
        node = _counter_node(ProgressStore(write_dir), sid)
        if node is not None:
            return int(node.get("value", 0)) > 0
    except Exception:
        pass
    # strangler 兼容窗口：旧账号尚未 seed 时仍认 sector_stage 通关位。
    old = (_read_sector(write_dir).get("stages") or {}).get(str(sid)) or {}
    try:
        return int(old.get("state") or 0) >= STATE_COMPLETED
    except (TypeError, ValueError):
        return False


def cleared_map(write_dir):
    """从 progress 读回所有已通关关卡：``{sid: {"state": 1, "passAt": ts}}``。

    供 ``_overlay_stages`` 迁移读点用。progress 没有任何 stage.cleared 键时
    返回空 dict（调用方据此回退旧源）；有键则以 progress 为唯一真相。
    """
    out = {}
    if not write_dir:
        return out
    try:
        counters = ProgressStore(write_dir).counters()
    except Exception:
        return out
    for k, node in counters.items():
        prefix = KEY_FMT.split("%d")[0]
        if not k.startswith(prefix) or not isinstance(node, dict):
            continue
        try:
            sid = int(k[len(prefix):])
        except (TypeError, ValueError):
            continue
        if int(node.get("value", 0)) <= 0:
            continue
        out[sid] = {"state": STATE_COMPLETED,
                    "passAt": int(node.get("passAt") or node.get("updatedAt") or 0)}
    return out


def max_cleared_stage(write_dir):
    """从 progress 读回最大已通关关卡 id（兼容回退旧 maxStageId）。"""
    m = cleared_map(write_dir)
    if m:
        return max(m)
    try:
        return int(_read_sector(write_dir).get("maxStageId") or 0)
    except (TypeError, ValueError):
        return 0


def seed_from_sector(write_dir):
    """把旧 sector_stage 通关位一次性幂等搬进 progress（登录/迁移路径调用）。

    与 ``quest_progress.seed_from_legacy`` 同一铁律：只读旧源、带 migrate 幂等键、
    当前 progress 已有值 >= 1 时跳过。在线扇出绝不调用本函数。

    :return: 本次真正新写入的 ``[(sid, ProgressResult), ...]``。
    """
    if not write_dir:
        return []
    stages = (_read_sector(write_dir).get("stages") or {})
    try:
        store = ProgressStore(write_dir)
    except Exception as e:
        print("[!] progress_stage seed: ProgressStore 不可用: %s" % e)
        return []
    out = []
    for key in sorted(stages, key=lambda x: int(x) if str(x).isdigit() else 0):
        node = stages.get(key) or {}
        try:
            sid = int(key)
        except (TypeError, ValueError):
            continue
        if sid <= 0:
            continue
        try:
            if int(node.get("state") or 0) < STATE_COMPLETED:
                continue
        except (TypeError, ValueError):
            continue
        cur = _counter_node(store, sid)
        if cur is not None and int(cur.get("value", 0)) >= 1:
            continue
        # 用 migrate 幂等键：即使 counter 缺失也能靠 idem 桶拦住重复 seed。
        res = store.advance(clear_key(sid), 1, reason="migrate_stage",
                            source="migrate:sector_stage",
                            idem_key=_MIGRATE_IDEM % sid)
        if res and not res.replay:
            # 把旧 passAt 补进 counter 节点，回灌不回退到迁移时刻。
            pass_at = int(node.get("passAt") or 0)
            if pass_at:
                try:
                    store.annotate(clear_key(sid), {"passAt": pass_at},
                                   source="migrate:sector_stage")
                except Exception as e:
                    print("[!] progress_stage seed passAt 补写失败: %s" % e)
            out.append((sid, res))
    return out


if __name__ == "__main__":
    import shutil
    import tempfile
    _d = tempfile.mkdtemp(prefix="nc_progress_stage_")
    try:
        assert is_cleared(_d, 6202) is False
        record_clear(_d, 6202, source="selfcheck", pass_at=1794123318)
        assert is_cleared(_d, 6202) is True
        assert cleared_map(_d)[6202]["passAt"] == 1794123318
        r2 = record_clear(_d, 6202, source="selfcheck", pass_at=1)
        assert r2.replay is True
        assert cleared_map(_d)[6202]["passAt"] == 1794123318
        print("[*] progress_stage 结构自检通过")
    finally:
        shutil.rmtree(_d, ignore_errors=True)
