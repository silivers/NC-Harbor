#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色状态真相源 —— `hero_state.json`（StateStore 的第二个域）。

## 它管什么

「这个角色现在**是什么样**」：

| 字段 | 含义 | 写入点 |
|------|------|--------|
| `star` | 当前星级（1..上限） | 30034 加星 |
| `level` | 当前等级 | 30029 升级 / 30025 一键升级 / 30031 加经验折算 |
| `exp` | 累计经验（只加不减） | 30031 加经验 |
| `potential` | 潜能阶 | 30044 |
| `skills.{sid}` | 该技能当前等级 | 30036 技能升级 |
| `talents.{nid}` / `talents.choice_{nid}` | 天赋节点等级 / 该节点选的分支 | 34527 升级 / 34532 换分支 |
| `specWeapon.{id,step,level}` | 专属武器（解锁/阶/级） | 25150 解锁 / 25152 升阶 / 25154 强化 |
| `skin` | 当前穿着的皮肤 id | 30046 换装 |
| `skins.{l2dHidden,l2dAudioOff,skinLevel}` | 皮肤的 L2D 开关与等级 | 30130/30132/30134 及各自的关闭态 |
| `favored`（账号级） | 已收藏的人形 id 列表 | 34540 |
| `merges.{fragId}`（账号级） | 碎片融合计数 `{hero,rank,count,lastAt}` | 30041 |

2026-11-23 扩字段：`level` / `exp` / `potential` 原先各自裸写
`hero_levels.json` / `hero_exp.json` / `hero_potentials.json`，与 `star` / `skills`
分住两个文件。同一个角色页面上的数据分两套写法，是「星级变了但等级没变」
类问题的温床 —— 现在统一到本域，旧文件退为迁移期只读镜像。

「玩家**做过什么**」（通关、领奖、任务完成）归 `ProgressStore`，互不混装。

## 为什么和进度分开

* 结构合身：技能是「角色 → 技能 → 等级」的嵌套表，硬拆成
  `hero.skill:<hid>:<sid>` 这种 counter key 会塞进三百多条记录，
  把 `progress.json` 变成杂物堆。
* 语义正确：等级是**状态**（现在是几级），不是**进度**（累计了多少）。
* 机制仍然统一：共用 `StateStore` 的锁 / 原子落盘 / 幂等 / 审计流水，
  不是另起一套框架。

## 幂等键的诚实说明（重要）

`CS_HERO_SkillUpgrade(30036)` **不携带包序号**，服务端无法区分「玩家点了两次」
与「同一个包被重发两次」。因此技能的幂等键只能是「从 cur 升一级」这个转换本身：

    idem_key = "cs30036:1057:105701@3"     # 从 3 升到 4 只做一次

后果：同一次真实点击被网络重发时，第二次读到的 cur 已经是 4，键不同，会再升一级。
这与修复前的行为**完全一致**（旧实现也是每包 +1），不是新增缺陷；
真正的严格幂等要等协议带流水号，属于协议边界，不在这里假装做到。

## 硬边界

* **不造真值**：只记录客户端真实上报的升级 / 加星，不批量点亮未开放内容。
* **不做上限伪造**：`cap` 由调用方从配置算好传进来（`hero_truth.max_skill_level`），
  本层只负责「不越过 cap」，不自己猜上限。
* **不发货**：升级/加星消耗的资源由调用方（Backpack）扣，本层只落状态。
"""
# --- 项目路径引导（L1 server 模块，勿删）---
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

import state_store  # noqa: E402

DOMAIN = "hero_state"
SCHEMA = 1

__all__ = ["DOMAIN", "HeroResult", "HeroStateStore"]


def _i(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class HeroResult(state_store.StateResult):
    """本域结果对象；形状与机制层 ``StateResult`` 完全一致（仅为可读性留名）。

    不额外定义字段：幂等还原与账本摊平都按 ``StateResult.FIELDS`` 走，
    域特有字段（`add_exp` 的 `level`）走 ``extra``。
    """


class HeroStateStore(state_store.StateStore):
    """角色状态真相源。同一 ``write_dir`` 的多个实例共享磁盘真相。"""

    DOMAIN = DOMAIN
    SCHEMA = SCHEMA

    # ------------------------------------------------------------ 结构
    def _blank(self):
        # `favored` 是**账号级**字段（谁被收藏），不挂在某个角色下；
        # 余下的英雄条目都是 per-hero 的「现在什么样」。
        return {"version": SCHEMA, "heroes": {}, "favored": [], "merges": {},
                "idem": {}}

    def _normalize(self, raw):
        out = self._blank()
        if not isinstance(raw, dict):
            return out
        out["version"] = _i(raw.get("version"), SCHEMA) or SCHEMA
        heroes = raw.get("heroes")
        if isinstance(heroes, dict):
            for hid, node in heroes.items():
                if not isinstance(node, dict):
                    continue
                rec = {}
                for f in ("star", "level", "exp", "potential"):
                    if f in node:
                        rec[f] = _i(node.get(f), 0)
                sk = node.get("skills")
                if isinstance(sk, dict):
                    per = {}
                    for sid, lv in sk.items():
                        sid_i, lv_i = _i(sid, 0), _i(lv, 0)
                        if sid_i > 0 and lv_i > 0:
                            per[str(sid_i)] = lv_i
                    rec["skills"] = per
                # 天赋保留两种键：节点等级 `"<nid>"` 与分支选择 `"choice_<nid>"`。
                # 形状与旧 hero_talents.json 完全一致，读点无需改写折算逻辑。
                tn = node.get("talents")
                if isinstance(tn, dict):
                    per = {}
                    for k, v in tn.items():
                        ks = str(k)
                        if ks.startswith("choice_"):
                            nid = _i(ks[7:], 0)
                            if nid > 0:
                                per["choice_%d" % nid] = _i(v, 0)
                        else:
                            nid, lv = _i(ks, 0), _i(v, 0)
                            if nid > 0 and lv > 0:
                                per[str(nid)] = lv
                    if per:
                        rec["talents"] = per
                sw = node.get("specWeapon")
                if isinstance(sw, dict) and _i(sw.get("id"), 0) > 0:
                    rec["specWeapon"] = {
                        "id": _i(sw.get("id"), 0),
                        "step": _i(sw.get("step"), 0),
                        "level": _i(sw.get("level"), 0),
                    }
                skin = _i(node.get("skin"), 0)
                if skin > 0:
                    rec["skin"] = skin
                det = node.get("skins")
                if isinstance(det, dict):
                    clean_det = {}
                    for f in ("l2dHidden", "l2dAudioOff", "skinLevel"):
                        per = det.get(f)
                        if not isinstance(per, dict):
                            continue
                        clean = {}
                        for sid, v in per.items():
                            sid_i = _i(sid, 0)
                            if sid_i <= 0:
                                continue
                            clean[str(sid_i)] = (max(0, _i(v, 0))
                                                 if f == "skinLevel" else bool(v))
                        if clean:
                            clean_det[f] = clean
                    if clean_det:
                        rec["skins"] = clean_det
                if "updatedAt" in node:
                    rec["updatedAt"] = _i(node.get("updatedAt"), 0)
                out["heroes"][str(_i(hid, 0))] = rec
        idem = raw.get("idem")
        if isinstance(idem, dict):
            out["idem"] = {str(k): v for k, v in idem.items()}
        fv = raw.get("favored")
        if isinstance(fv, (list, tuple)):
            out["favored"] = sorted({_i(x, 0) for x in fv if _i(x, 0) > 0})
        mg = raw.get("merges")
        if isinstance(mg, dict):
            for k, v in mg.items():
                fid = _i(k, 0)
                if fid <= 0 or not isinstance(v, dict):
                    continue
                out["merges"][str(fid)] = {
                    "hero": _i(v.get("hero"), 0),
                    "rank": _i(v.get("rank"), 0),
                    "count": max(0, _i(v.get("count"), 0)),
                    "lastAt": _i(v.get("lastAt"), 0),
                }
        return out

    def _restore_result(self, op, payload):
        out = dict(payload or {})
        out["replay"] = True
        out["changed"] = False
        return HeroResult(**out)

    def _ledger_fields(self, op, result):
        return {"value": result.value, "delta": result.delta, "cap": result.cap}

    # ------------------------------------------------------------ 读
    def get_hero(self, hero_id):
        """该角色的状态节点（浅拷贝）；没有返回 {}。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        return dict(node)

    def all_heroes(self):
        """全部角色状态（浅拷贝）；供 10005 全量注入遍历。"""
        return {k: dict(v) for k, v in self._load()["heroes"].items()}

    def _num_of(self, hero_id, field, default=None):
        """取某角色某数值字段；缺失/``<=0`` 一律回 ``default``。

        星级 / 等级 / 经验 / 潜能共用本函数，避免四份几乎一致的实现漂移。
        ``default`` 为 None 时调用方能区分「没记录」与「记录为 0」——
        潜能 0 与经验 0 都是合法档位，不能当缺失。
        """
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        if field not in node:
            return default
        v = _i(node.get(field), 0)
        return v if v > 0 else default

    def star_of(self, hero_id, default=None):
        return self._num_of(hero_id, "star", default)

    def level_of(self, hero_id, default=None):
        return self._num_of(hero_id, "level", default)

    def exp_of(self, hero_id, default=0):
        return self._num_of(hero_id, "exp", default)

    def potential_of(self, hero_id, default=None):
        """潜能阶：**0 是合法档位**（新角色），所以只看「有无记录」。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        if "potential" not in node:
            return default
        return _i(node.get("potential"), 0)

    def skills_of(self, hero_id):
        """``{skillId(int): level(int)}``；没有返回 {}。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        per = node.get("skills") or {}
        out = {}
        for sid, lv in per.items():
            sid_i, lv_i = _i(sid, 0), _i(lv, 0)
            if sid_i > 0 and lv_i > 0:
                out[sid_i] = lv_i
        return out

    def talents_of(self, hero_id):
        """该角色天赋原始映射 ``{nodeId(int): lv, "choice_<nid>": idx}``。

        直接返回落盘形状（不折算成协议节点）—— 折算逻辑在
        `feature_hero_growth._talent_state`，一份实现同时服务详情与即时 diff。
        """
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        per = node.get("talents") or {}
        return dict(per) if isinstance(per, dict) else {}

    def all_talents(self):
        """全部角色的天赋映射 ``{heroId(str): {nodeId: lv, choice_N: idx}}``。"""
        out = {}
        for hid, node in self._load()["heroes"].items():
            per = node.get("talents") or {}
            if isinstance(per, dict) and per:
                out[hid] = dict(per)
        return out

    def specweapon_of(self, hero_id):
        """该角色的专武 ``{id, step, level}``；没解锁返回 None。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        rec = node.get("specWeapon")
        if isinstance(rec, dict) and _i(rec.get("id"), 0) > 0:
            return {"id": _i(rec.get("id"), 0),
                    "step": _i(rec.get("step"), 0),
                    "level": _i(rec.get("level"), 0)}
        return None

    def skin_of(self, hero_id):
        """当前穿着的皮肤 id；没记录返回 None。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        v = _i(node.get("skin"), 0)
        return v if v > 0 else None

    def skins_of(self, hero_id):
        """皮肤详情 ``{l2dHidden:{skin:bool}, l2dAudioOff:{...}, skinLevel:{skin:lv}}``。"""
        node = self._load()["heroes"].get(str(_i(hero_id, 0))) or {}
        det = node.get("skins")
        if not isinstance(det, dict):
            return {}
        return {k: dict(v) for k, v in det.items() if isinstance(v, dict)}

    # ------------------------------------------------------------ 写
    def _node(self, doc, hero_id):
        hid = str(_i(hero_id, 0))
        node = doc["heroes"].get(hid)
        if not isinstance(node, dict):
            node = {}
            doc["heroes"][hid] = node
        return hid, node

    def set_star(self, hero_id, star, *, source, idem_key, cap=None):
        """把星级设为 ``star``（不越过 ``cap``）。返回 HeroResult。"""
        hid, star = str(_i(hero_id, 0)), _i(star, 0)
        cap_i = None if cap is None else _i(cap, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur = _i(node.get("star"), 0)
            new = star if star > 0 else cur
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != cur
            if changed:
                node["star"] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.star:%s" % hid, value=new, delta=new - cur,
                              cap=cap_i, changed=changed, at=state_store.now(),
                              reason="set_star", source=source,
                              idem_key=idem_key)

        return self._commit("set_star", idem_key, _mutate)

    def set_skill(self, hero_id, skill_id, level, *, source, idem_key, cap=None):
        """把某技能等级设为 ``level``（不越过 ``cap``，不写 0 以下）。"""
        hid, sid, lv = str(_i(hero_id, 0)), str(_i(skill_id, 0)), _i(level, 0)
        cap_i = None if cap is None else _i(cap, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            per = node.get("skills")
            if not isinstance(per, dict):
                per = {}
                node["skills"] = per
            cur = _i(per.get(sid), 0)
            new = max(0, lv)
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != cur
            if changed:
                if new > 0:
                    per[sid] = new
                else:
                    per.pop(sid, None)
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.skill:%s:%s" % (hid, sid), value=new,
                              delta=new - cur, cap=cap_i, changed=changed,
                              at=state_store.now(), reason="set_skill",
                              source=source, idem_key=idem_key)

        return self._commit("set_skill", idem_key, _mutate)

    def advance_skill(self, hero_id, skill_id, *, source, idem_key, cap=None,
                      step=1, floor=0):
        """技能 +step（默认 1），不越过 ``cap``；已满则不写盘、`changed=False`。

        :param floor: 起始下限。迁移期旧桶里已有等级、但本域尚未 seed 时，
            用它兜住「从 0 起算」导致的等级倒退（取 ``max(本域值, floor)``）。
        """
        hid, sid = str(_i(hero_id, 0)), str(_i(skill_id, 0))
        cap_i = None if cap is None else _i(cap, 0) or None
        step = max(1, _i(step, 1))
        floor_i = max(0, _i(floor, 0))

        def _mutate(doc):
            _, node = self._node(doc, hid)
            per = node.get("skills")
            if not isinstance(per, dict):
                per = {}
                node["skills"] = per
            cur = max(_i(per.get(sid), 0), floor_i)
            new = cur + step
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != _i(per.get(sid), 0)
            if changed:
                per[sid] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.skill:%s:%s" % (hid, sid), value=new,
                              delta=new - cur, cap=cap_i, changed=changed,
                              at=state_store.now(), reason="advance_skill",
                              source=source, idem_key=idem_key)

        return self._commit("advance_skill", idem_key, _mutate)

    def set_level(self, hero_id, level, *, source, idem_key, cap=None,
                  only_up=False):
        """把等级设为 ``level``（不越过 ``cap``）。

        :param only_up: 为 True 时**只升不降**——经验折算（30031）算出的等级
            可能低于一键升级（30025）已到的等级，直接覆盖会把等级打回去。
        """
        hid, lv = str(_i(hero_id, 0)), _i(level, 0)
        cap_i = None if cap is None else _i(cap, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur = _i(node.get("level"), 0)
            new = lv if lv > 0 else cur
            if only_up:
                new = max(cur, lv)
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != cur
            if changed:
                node["level"] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.level:%s" % hid, value=new, delta=new - cur,
                              cap=cap_i, changed=changed, at=state_store.now(),
                              reason="set_level", source=source,
                              idem_key=idem_key)

        return self._commit("set_level", idem_key, _mutate)

    def add_exp(self, hero_id, gain, *, source, idem_key, level_of=None,
                cap=None):
        """累加经验 ``gain``，并用 ``level_of(total)`` 折算等级（只升不降）。

        :param level_of: ``callable(total_exp) -> level``。曲线来自配置表
            （`hero_level`），由调用方传入 —— 本层不猜数值、不持有业务公式。
        :return: ``(total_exp, level)`` 本次落定后的值

        等级推导只在**经验真的增加**时做；`gain<=0` 视为无变化，不落盘。
        """
        hid = str(_i(hero_id, 0))
        gain_i = max(0, _i(gain, 0))
        cap_i = None if cap is None else _i(cap, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur_exp = _i(node.get("exp"), 0)
            cur_lv = _i(node.get("level"), 0)
            total = cur_exp + gain_i
            new_lv = cur_lv
            if gain_i > 0 and callable(level_of):
                try:
                    new_lv = max(cur_lv, _i(level_of(total), 0))
                except Exception as e:
                    print("[!] hero_state 等级折算失败 hero=%s: %s" % (hid, e))
                    new_lv = cur_lv
            if cap_i is not None and new_lv > cap_i:
                new_lv = cap_i
            changed = total != cur_exp or new_lv != cur_lv
            if changed:
                node["exp"] = total
                node["level"] = new_lv
                node["updatedAt"] = state_store.now()
            r = HeroResult("hero.exp:%s" % hid, value=total, delta=new_lv - cur_lv,
                           cap=cap_i, changed=changed, at=state_store.now(),
                           reason="add_exp", source=source, idem_key=idem_key,
                           level=new_lv)
            return r

        res = self._commit("add_exp", idem_key, _mutate)
        return _i(res.value, 0), _i(res.level, 0)

    def set_potential(self, hero_id, potential, *, source, idem_key, cap=None):
        """把潜能阶设为 ``potential``（0 是合法档位，不越 ``cap``）。"""
        hid, pot = str(_i(hero_id, 0)), _i(potential, 0)
        cap_i = None if cap is None else _i(cap, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur = _i(node.get("potential"), 0)
            new = max(0, pot)
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != cur
            if changed:
                node["potential"] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.potential:%s" % hid, value=new,
                              delta=new - cur, cap=cap_i, changed=changed,
                              at=state_store.now(), reason="set_potential",
                              source=source, idem_key=idem_key)

        return self._commit("set_potential", idem_key, _mutate)

    def advance_talent(self, hero_id, node_id, *, source, idem_key, cap=None,
                       step=1):
        """天赋节点 +step（默认 1），不越 ``cap``。

        与 `advance_skill` 同一套幂等口径：34527 不带宽序号，键只能取
        「cur→cur+1 这个转换」，重发包会再升一级（协议边界，不假装做到）。
        """
        hid, nid = str(_i(hero_id, 0)), str(_i(node_id, 0))
        cap_i = None if cap is None else _i(cap, 0) or None
        step = max(1, _i(step, 1))

        def _mutate(doc):
            _, node = self._node(doc, hid)
            per = node.get("talents")
            if not isinstance(per, dict):
                per = {}
                node["talents"] = per
            cur = _i(per.get(nid), 0)
            new = cur + step
            if cap_i is not None and new > cap_i:
                new = cap_i
            changed = new != cur
            if changed:
                per[nid] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.talent:%s:%s" % (hid, nid), value=new,
                              delta=new - cur, cap=cap_i, changed=changed,
                              at=state_store.now(), reason="advance_talent",
                              source=source, idem_key=idem_key)

        return self._commit("advance_talent", idem_key, _mutate)

    def set_talent_choice(self, hero_id, node_id, idx, *, source, idem_key):
        """锁定某天赋节点选的分支（``choice_<nid> = idx``）。"""
        hid, nid = str(_i(hero_id, 0)), str(_i(node_id, 0))
        key = "choice_%s" % nid
        new = max(0, _i(idx, 0))

        def _mutate(doc):
            _, node = self._node(doc, hid)
            per = node.get("talents")
            if not isinstance(per, dict):
                per = {}
                node["talents"] = per
            cur = _i(per.get(key), 0)
            changed = new != cur
            if changed:
                per[key] = new
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.talentChoice:%s:%s" % (hid, nid), value=new,
                              delta=new - cur, changed=changed,
                              at=state_store.now(), reason="set_talent_choice",
                              source=source, idem_key=idem_key)

        return self._commit("set_talent_choice", idem_key, _mutate)

    def set_specweapon(self, hero_id, weapon_id, *, source, idem_key,
                       step=None, level=None, max_step=None):
        """登记 / 更新该角色的专属武器（`id` / `step` / `level`）。

        :param step: ``None`` 表示**保持现值**（25150 解锁只登记 id，不清进度）
        :param max_step: 阶数上限，越界截断（上限由调用方从配置算，本层不猜）

        三个协议共用一个写点：解锁（只登记）、升阶（step 覆盖）、强化（level 覆盖）。
        拆成三个方法会有三份「读旧值 → 算新值」的代码，且解锁与升阶同时到达时
        互相覆盖 —— 一个方法的 `None=不动` 语义天然避免这件事。
        """
        hid, wid = str(_i(hero_id, 0)), _i(weapon_id, 0)
        step_i = None if step is None else max(0, _i(step, 0))
        level_i = None if level is None else max(0, _i(level, 0))
        cap_i = None if max_step is None else _i(max_step, 0) or None

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur = node.get("specWeapon")
            cur = dict(cur) if isinstance(cur, dict) else {}
            before = (_i(cur.get("id"), 0), _i(cur.get("step"), 0),
                      _i(cur.get("level"), 0))
            cur["id"] = wid
            if step_i is None:
                cur.setdefault("step", 0)
            else:
                s = step_i
                if cap_i is not None and s > cap_i:
                    s = cap_i
                cur["step"] = s
            if level_i is None:
                cur.setdefault("level", 0)
            else:
                cur["level"] = level_i
            after = (_i(cur.get("id"), 0), _i(cur.get("step"), 0),
                     _i(cur.get("level"), 0))
            changed = after != before
            if changed:
                node["specWeapon"] = cur
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.specWeapon:%s" % hid, value=after[2],
                              delta=after[2] - before[2], cap=cap_i,
                              changed=changed, at=state_store.now(),
                              reason="set_specweapon", source=source,
                              idem_key=idem_key, weapon=wid, step=after[1])

        return self._commit("set_specweapon", idem_key, _mutate)

    def set_skin(self, hero_id, skin_id, *, source, idem_key=""):
        """设置当前穿着的皮肤（30046）。``skin_id<=0`` 视为无效，不写盘。

        走 ``_apply_by_content`` 而不是 ``_commit``：换装是**覆盖式赋值**且
        A→B→A 是玩家常态，幂等桶会在第三次把「换回 A」当成重放挡掉。
        覆盖式赋值的幂等本来就由内容保证（目标值已存在就不改）。
        """
        hid, sid = str(_i(hero_id, 0)), _i(skin_id, 0)
        if sid <= 0:
            return HeroResult("hero.skin:%s" % hid, value=None, changed=False,
                              at=state_store.now(), reason="set_skin",
                              source=source, idem_key=idem_key)

        def _mutate(doc):
            _, node = self._node(doc, hid)
            cur = _i(node.get("skin"), 0)
            changed = cur != sid
            if changed:
                node["skin"] = sid
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.skin:%s" % hid, value=sid,
                              delta=0, changed=changed, at=state_store.now(),
                              reason="set_skin", source=source,
                              idem_key=idem_key)

        return self._apply_by_content("set_skin", _mutate)

    def set_skin_state(self, hero_id, field, skin_id, value, *, source,
                       idem_key=""):
        """皮肤的 L2D 开关 / 等级。

        ``field == "skinLevel"`` 时 ``value`` 是**本次增量**（每次学习 +1）；
        其余字段（``l2dHidden`` / ``l2dAudioOff``）``value`` 是布尔覆盖值。
        两种语义共用一张表，所以在这里按字段名分流，不让调用方各写一遍。

        同样走 ``_apply_by_content``：L2D 开关开→关→开是合法序列，
        幂等桶会把第三次当成重放挡掉（`changed` 由内容决定，重复设同值不写盘）。
        """
        hid, sid, f = str(_i(hero_id, 0)), str(_i(skin_id, 0)), str(field)
        if f not in ("l2dHidden", "l2dAudioOff", "skinLevel"):
            raise ValueError("hero_state: 未知皮肤字段 %r" % (field,))
        delta = _i(value, 0)

        def _mutate(doc):
            _, node = self._node(doc, hid)
            det = node.get("skins")
            if not isinstance(det, dict):
                det = {}
            per = det.get(f)
            if not isinstance(per, dict):
                per = {}
            cur = _i(per.get(sid), 0)
            if f == "skinLevel":
                new = max(0, cur + max(0, delta))
            else:
                new = 1 if value else 0
            changed = new != cur
            if changed:
                if f == "skinLevel":
                    per[sid] = new
                else:
                    per[sid] = bool(value)
                det[f] = per
                node["skins"] = det
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.skin%s:%s:%s" % (f[0].upper() + f[1:], hid, sid),
                              value=new, delta=new - cur, changed=changed,
                              at=state_store.now(), reason="set_skin_state",
                              source=source, idem_key=idem_key, field=f)

        return self._apply_by_content("set_skin_state", _mutate)

    # ------------------------------------------------------------ 账号级
    def favored(self):
        """已收藏的人形 id 列表（升序）。"""
        v = self._load().get("favored") or []
        return sorted({_i(x, 0) for x in v if _i(x, 0) > 0})

    def merge_of(self, frag_id):
        """某碎片 id 的融合记录 ``{hero, rank, count, lastAt}``；没记录返回 None。"""
        rec = self._load()["merges"].get(str(_i(frag_id, 0)))
        return dict(rec) if isinstance(rec, dict) else None

    def all_merges(self):
        """全部融合记录 ``{fragId(str): {hero,rank,count,lastAt}}``。"""
        return {k: dict(v) for k, v in self._load()["merges"].items()}

    def add_merge(self, frag_id, hero_id, rank, *, source, idem_key):
        """记一次碎片融合：``count+1`` 并更新 ``lastAt``。

        ⚠️ **不扣碎片**：余额归 Backpack，本层只记状态。调用方拿到返回值后，
        ``result.replay is False`` 时才真正扣费 —— 这样重发包不会重复扣
        （幂等桶挡在前面），也不会出现「扣了两次、只记一次」。
        """
        fid = str(_i(frag_id, 0))
        hid_i, rank_i = _i(hero_id, 0), _i(rank, 0)

        def _mutate(doc):
            cur = doc["merges"].get(fid)
            cur = dict(cur) if isinstance(cur, dict) else {}
            before = max(0, _i(cur.get("count"), 0))
            cur["hero"] = hid_i
            cur["rank"] = rank_i
            cur["count"] = before + 1
            cur["lastAt"] = state_store.now()
            doc["merges"][fid] = cur
            return HeroResult("hero.merge:%s" % fid, value=cur["count"],
                              delta=1, changed=True, at=state_store.now(),
                              reason="add_merge", source=source,
                              idem_key=idem_key)

        return self._commit("add_merge", idem_key, _mutate)

    def set_favored(self, add=(), remove=(), *, source, idem_key):
        """收藏 / 取消收藏若干人形，返回落定后的升序列表。

        集合语义天然幂等：同一批 id 重复加/删，第二次 `changed=False`、
        不写盘。幂等键仍由调用方给（协议内容指纹），命中时直接还原首次结果。
        """
        add_i = {_i(x, 0) for x in (add or ()) if _i(x, 0) > 0}
        rm_i = {_i(x, 0) for x in (remove or ()) if _i(x, 0) > 0}

        def _mutate(doc):
            cur = {_i(x, 0) for x in (doc.get("favored") or []) if _i(x, 0) > 0}
            new = (cur | add_i) - rm_i
            changed = new != cur
            if changed:
                doc["favored"] = sorted(new)
            return HeroResult("hero.favored", value=len(new),
                              delta=len(new) - len(cur), changed=changed,
                              at=state_store.now(), reason="set_favored",
                              source=source, idem_key=idem_key,
                              favored=sorted(new))

        return self._commit("set_favored", idem_key, _mutate)

    # ------------------------------------------------------------ 存量迁移
    def seed_baselines(self, stars=None, skills=None, levels=None,
                       potentials=None, *, source="seed:login"):
        """批量补基线：**只填缺失**，一次读写，覆盖不到已有状态。

        :param stars: ``{heroId: star}``（旧 `hero_stars.json` 或登录包显示值）
        :param skills: ``{heroId: {skillId: lv}}``（旧 `hero_skills.json`）
        :param levels: ``{heroId: level}``（旧 `hero_levels.json`）
        :param potentials: ``{heroId: potential}``（旧 `hero_potentials.json`）
        :return: ``{"star": n, "skill": n, "level": n, "potential": n}``

        与 ``seed_from_legacy`` 的分工：那个走幂等桶、适合一次性迁移；这个按
        内容判断是否落盘，每次登录都能跑，能补上后来新增的角色，也不会把玩家
        之后升的星级/技能打回旧值。

        ⚠️ **运行路径不调用它**：登录注入是纯读（见 `unlock_inject._p_hero_stars`
        的注释）。这里是迁移工具与自检的入口，由 `tools/ops/migrate_hero_legacy.py`
        一次性搬存量。
        """
        counts = {"star": 0, "skill": 0, "level": 0, "potential": 0}

        def _fill(doc, src, field):
            """把 ``{hid: 数值}`` 只填缺失地灌进 ``node[field]``。"""
            n = 0
            for hid, val in (src or {}).items():
                hid_i, v_i = _i(hid, 0), _i(val, 0)
                if hid_i <= 0 or v_i <= 0:
                    continue
                _, node = self._node(doc, hid_i)
                if _i(node.get(field), 0) <= 0:
                    node[field] = v_i
                    node["updatedAt"] = state_store.now()
                    n += 1
            return n

        def _mutate(doc):
            counts["star"] = _fill(doc, stars, "star")
            counts["level"] = _fill(doc, levels, "level")
            counts["potential"] = _fill(doc, potentials, "potential")
            n_k = 0
            for hid, per in (skills or {}).items():
                hid_i = _i(hid, 0)
                if hid_i <= 0 or not isinstance(per, dict):
                    continue
                _, node = self._node(doc, hid_i)
                sk = node.get("skills")
                if not isinstance(sk, dict):
                    sk = {}
                    node["skills"] = sk
                for sid, lv in per.items():
                    sid_i, lv_i = _i(sid, 0), _i(lv, 0)
                    if sid_i <= 0 or lv_i <= 0:
                        continue
                    if _i(sk.get(str(sid_i)), 0) <= 0:
                        sk[str(sid_i)] = lv_i
                        n_k += 1
            counts["skill"] = n_k
            total = sum(counts.values())
            return HeroResult("seed:baseline", value=total, delta=0,
                              changed=bool(total), at=state_store.now(),
                              reason="seed_baseline", source=source,
                              idem_key="seed:baseline")

        self._apply_by_content("seed_baseline", _mutate)
        return dict(counts)

    def seed_from_legacy(self, stars=None, skills=None, *, source="seed:legacy"):
        """把旧 ``hero_stars.json`` / ``hero_skills.json`` 幂等搬进本域。

        :param stars: ``{heroId: star}``（旧文件原样）
        :param skills: ``{heroId: {skillId: lv}}``（旧文件原样）
        :return: ``(n_star, n_skill)`` 实际新搬入的条数

        只填**目标缺失**的字段，绝不覆盖已有状态（之后再 seed 不会把玩家
        后来升的星级/技能打回旧值）。每个条目用固定 idem 键，重复登录不重搬。
        """
        n_star = n_skill = 0
        for hid, star in (stars or {}).items():
            hid_i, star_i = _i(hid, 0), _i(star, 0)
            if hid_i <= 0 or star_i <= 0:
                continue
            if self._seed_star_once(hid_i, star_i, source):
                n_star += 1
        for hid, per in (skills or {}).items():
            hid_i = _i(hid, 0)
            if hid_i <= 0 or not isinstance(per, dict):
                continue
            for sid, lv in per.items():
                sid_i, lv_i = _i(sid, 0), _i(lv, 0)
                if sid_i <= 0 or lv_i <= 0:
                    continue
                if self._seed_skill_once(hid_i, sid_i, lv_i, source):
                    n_skill += 1
        return n_star, n_skill

    def _seed_star_once(self, hero_id, star, source):
        key = "seed:star:%d" % hero_id

        def _mutate(doc):
            _, node = self._node(doc, hero_id)
            cur = _i(node.get("star"), 0)
            changed = cur <= 0            # 只在缺失时填，绝不覆盖
            if changed:
                node["star"] = star
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.star:%d" % hero_id, value=star,
                              changed=changed, at=state_store.now(),
                              reason="seed_star", source=source, idem_key=key)

        return bool(self._commit("seed_star", key, _mutate).changed)

    def _seed_skill_once(self, hero_id, skill_id, level, source):
        key = "seed:skill:%d:%d" % (hero_id, skill_id)
        hid, sid = str(hero_id), str(skill_id)

        def _mutate(doc):
            _, node = self._node(doc, hero_id)
            per = node.get("skills")
            if not isinstance(per, dict):
                per = {}
                node["skills"] = per
            cur = _i(per.get(sid), 0)
            changed = cur <= 0            # 只在缺失时填
            if changed:
                per[sid] = level
                node["updatedAt"] = state_store.now()
            return HeroResult("hero.skill:%s:%s" % (hid, sid), value=level,
                              changed=changed, at=state_store.now(),
                              reason="seed_skill", source=source, idem_key=key)

        return bool(self._commit("seed_skill", key, _mutate).changed)
