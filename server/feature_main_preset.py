#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主界面预设 6 条（35301 / 35303 / 35307 / 35309 / 35311 / 35313）。

## 为什么这 6 条可以只回 ret=0 就生效

`Game.AdjCustom.AdjCustomNetworkCtrl.lua` 里六个 SC handler 全部是**乐观更新**：
成功分支拿**客户端自己发出去的请求表**去改本地数据，服务端回的内容只当信号用。

```lua
function AdjCustomNetworkCtrl:SC_MainInterface_PresetUpdate(msg)
  NetworkManager:HandleDiff(msg.syncUpdateDiff)
  if msg.ret ~= 0 then ... return end
  local data = self._modifyTable.data                  -- ← 请求里的 data
  PlayerDataCenter.allAdjCustomData:SetAdjPresetData(data)
  MsgCenter:Broadcast(eMsgEventId.AdjCustomModify, data.id)
end
```

同理 Rename 用 `self._renameTable`、Change 用 `self._changeTable`、Del 用
`self._delTable`。所以 35302/35304/35308/35310/35312/35314 回 `ret=0` 即可。

## 但重开会丢 —— 所以必须落盘 + 反灌 35306

`syncUpdateDiff` 里**没有**主界面预设子域（见 SyncUpdateDiff 字段表：
1 flag / 2 achievement / … / 17 userBase / … / 67 anniv24，无 mainPreset）。
⇒ 服务端没有 diff 通道可回显，重开界面只能靠 `35306 SC_MainInterface_Detail`
的全量 `data`。所以：

* 六个写操作全部落到 `write/main_preset.json`；
* `nc_handlers._patch_main_preset()` 在下发 35306 时用落盘状态覆盖静态基线。

## 35306 的 data 形状

```json
{"mainPresets": [{"id":1,"useL2D":true,"bgId":500001,
                  "mainHero":{"heroId":1078,"skinId":307803}}, ...],
 "curPresetId": 1, "isDefaultRandomMainPresent": true}
```
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "main_preset"
DETAIL_SC = 35306          # SC_MainInterface_Detail
MAX_PRESET = 20            # 客户端上限未知，这里只防无限增长


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _ack(ctx, sc_cmd):
    """六条写命令的应答都只有 ret=0（无 diff 子域可回）。"""
    raw, _ = Response.build(sc_cmd)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "main_preset")]


def _to_dict(msg):
    """protobuf 消息 → 纯 dict（枚举用整数，避免 MessageToDict 输出 enum 名）。"""
    from google.protobuf import json_format
    return json_format.MessageToDict(
        msg, preserving_proto_field_name=True, use_integers_for_enums=True)


def _state(ctx):
    """读落盘状态；首次访问时用 35306 静态基线克隆一份。"""
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if st.get("_inited"):
        return st
    presets, cur, rnd = {}, 1, True
    try:
        base = (ctx.shard.frame(DETAIL_SC) or {}) if ctx.shard is not None else {}
        data = base.get("data") or {}
        for p in data.get("mainPresets") or []:
            pid = _int(p.get("id"))
            if pid > 0:
                presets[str(pid)] = dict(p)
        cur = _int(data.get("curPresetId"), 1) or 1
        rnd = bool(data.get("isDefaultRandomMainPresent", True))
    except Exception as e:
        ctx.log("[主界面] 读取 35306 基线失败（用空集兜底）: %s" % e)
    st = {"presets": presets, "curPresetId": cur, "random": rnd,
          "hideText": False, "nextId": max([_int(k) for k in presets] + [0]) + 1,
          "_inited": True}
    _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


# ---------------------------------------------------------------- 35301 保存预设
def _preset_update(ctx, cs_cmd, payload):
    """35301 CS_MainInterface_PresetUpdate{data:MainPresetElem} -> 35302。

    `data.id == 0` 表示新建（客户端编辑页首次保存会带 0），服务端分配 id 并
    回落到本地栈。注意客户端**不会**从应答里读新 id（它用发出去的那份），
    所以 id 分配只影响重开后的列表。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    data = getattr(req, "data", None)
    elem = _to_dict(data) if data is not None else {}
    st = _state(ctx)
    pid = _int(elem.get("id"))
    if pid <= 0:
        if len(st["presets"]) >= MAX_PRESET:
            ctx.log("[主界面] 预设数已达上限 %d，拒绝新建" % MAX_PRESET)
            return _ack(ctx, 35302)
        pid = _int(st.get("nextId"), 1) or 1
        st["nextId"] = pid + 1
    elem["id"] = pid
    st["presets"][str(pid)] = elem
    # 新建即切换：客户端保存后会自动应用该预设
    if _int(elem.get("id")) and not st.get("curPresetId"):
        st["curPresetId"] = pid
    _save(ctx, st)
    ctx.log("[主界面] 保存预设 id=%s（共 %d 个）" % (pid, len(st["presets"])))
    return _ack(ctx, 35302)


# ---------------------------------------------------------------- 35303 改名
def _preset_rename(ctx, cs_cmd, payload):
    """35303 CS_MainInterface_PresetRename{id,name} -> 35304。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pid = _int(getattr(req, "id", 0))
    name = getattr(req, "name", "") or ""
    st = _state(ctx)
    p = st["presets"].get(str(pid))
    if p is None:
        ctx.log("[主界面] 改名失败：预设 %s 不存在" % pid)
        return _ack(ctx, 35304)
    p = dict(p)
    p["name"] = name
    st["presets"][str(pid)] = p
    _save(ctx, st)
    ctx.log("[主界面] 预设 %s 改名为 %r" % (pid, name))
    return _ack(ctx, 35304)


# ---------------------------------------------------------------- 35307 切换
def _preset_change(ctx, cs_cmd, payload):
    """35307 CS_MainInterface_PresetChange{id} -> 35308。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pid = _int(getattr(req, "id", 0))
    st = _state(ctx)
    if str(pid) not in st["presets"]:
        ctx.log("[主界面] 切换失败：预设 %s 不存在" % pid)
        return _ack(ctx, 35308)
    st["curPresetId"] = pid
    _save(ctx, st)
    ctx.log("[主界面] 切换到预设 %s" % pid)
    return _ack(ctx, 35308)


# ---------------------------------------------------------------- 35309 删除
def _preset_del(ctx, cs_cmd, payload):
    """35309 CS_MainInterface_PresetDel{id} -> 35310。

    护栏：**不允许删到空**。客户端删完最后一个预设会切到「默认主界面」，
    但离线没有默认预设数据，会出现空白大厅 —— 所以至少保留 1 个。
    删的是当前使用的预设时，自动切到剩下的任意一个。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pid = _int(getattr(req, "id", 0))
    st = _state(ctx)
    if str(pid) not in st["presets"]:
        return _ack(ctx, 35310)
    if len(st["presets"]) <= 1:
        ctx.log("[主界面] 拒绝删除预设 %s：这是最后一个（删空会白屏）" % pid)
        return _ack(ctx, 35310)
    del st["presets"][str(pid)]
    if _int(st.get("curPresetId")) == pid:
        st["curPresetId"] = min(_int(k) for k in st["presets"])
    _save(ctx, st)
    ctx.log("[主界面] 删除预设 %s（剩 %d 个，当前 %s）"
            % (pid, len(st["presets"]), st["curPresetId"]))
    return _ack(ctx, 35310)


# ---------------------------------------------------------------- 35311 随机开关
def _random_tog(ctx, cs_cmd, payload):
    """35311 CS_MainInterface_RandomTog{tog} -> 35312。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    st = _state(ctx)
    st["random"] = bool(getattr(req, "tog", False))
    _save(ctx, st)
    ctx.log("[主界面] 随机切换 = %s" % st["random"])
    return _ack(ctx, 35312)


# ---------------------------------------------------------------- 35313 显示设置
def _setting(ctx, cs_cmd, payload):
    """35313 CS_MainInterface_Setting{hideText} -> 35314。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    st = _state(ctx)
    st["hideText"] = bool(getattr(req, "hideText", False))
    _save(ctx, st)
    ctx.log("[主界面] 隐藏文字 = %s" % st["hideText"])
    return _ack(ctx, 35314)


# ---------------------------------------------------------------- 35306 反灌
def patch_detail(store, blobs):
    """把落盘状态覆盖进 35306 的应答（重开界面保持）。

    与 `_patch_mail_inbox` / `_patch_quest_period` 同一手法：解码 → 改 dict →
    重新编码。35306 的 `data` 结构见模块 docstring。
    """
    if store is None:
        return blobs
    st = store.load(STATE_FILE) or {}
    if not st.get("_inited"):
        return blobs
    try:
        import nc_registry as REG
        from google.protobuf import json_format
        cls = REG.REG.msg_class(REG.REG.fq_of(DETAIL_SC))
        if cls is None:
            return blobs
        out = []
        for c, b in blobs:
            m = cls()
            m.ParseFromString(b)
            d = json_format.MessageToDict(
                m, preserving_proto_field_name=True,
                use_integers_for_enums=True)
            data = d.get("data") or {}
            presets = st.get("presets") or {}
            if presets:
                # 按 id 升序，保证界面顺序稳定（map 遍历顺序不可靠）
                data["mainPresets"] = [presets[k] for k in
                                       sorted(presets, key=lambda x: _int(x))]
            if st.get("curPresetId"):
                data["curPresetId"] = _int(st["curPresetId"])
            data["isDefaultRandomMainPresent"] = bool(st.get("random", True))
            d["data"] = data
            mm = cls()
            json_format.ParseDict(d, mm, ignore_unknown_fields=True)
            out.append((c, mm.SerializeToString()))
        return out
    except Exception as e:
        print("[!] 主界面预设补丁失败: %s" % e)
        return blobs


def register_all():
    REGISTRY.register(Feature(
        "main_preset_update", [35301], STATE_FILE, "P2", _preset_update,
        shape_from="Game.AdjCustom.AdjCustomNetworkCtrl.lua:SetAdjPresetData"))
    REGISTRY.register(Feature(
        "main_preset_rename", [35303], STATE_FILE, "P2", _preset_rename,
        shape_from="AdjCustomNetworkCtrl:SetAdjPresetName"))
    REGISTRY.register(Feature(
        "main_preset_change", [35307], STATE_FILE, "P2", _preset_change,
        shape_from="AdjCustomNetworkCtrl:SetUsingAdjCustomPresetId"))
    REGISTRY.register(Feature(
        "main_preset_del", [35309], STATE_FILE, "P2", _preset_del,
        shape_from="AdjCustomNetworkCtrl:DelAdjPreset"))
    REGISTRY.register(Feature(
        "main_preset_random", [35311], STATE_FILE, "P2", _random_tog,
        shape_from="AdjCustomNetworkCtrl:SC_MainInterface_RandomTog"))
    REGISTRY.register(Feature(
        "main_preset_setting", [35313], STATE_FILE, "P2", _setting,
        shape_from="AdjCustomNetworkCtrl:SC_MainInterface_Setting"))


register_all()
