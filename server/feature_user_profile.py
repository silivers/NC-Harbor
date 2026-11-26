#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户外观 10 条（33291 / 33301 / 33303 / 33305 / 33307 / 33310 / 33314 /
33316 / 33318 / 33340）。

## 为什么这 10 条只需 ret=0

`Game.PlayerData.ObjectNetworkCtrl.lua` 里全部是**回调式本地更新**：
请求发出时用 `StartWait(cs, function() PlayerDataCenter.inforData.xxx = 新值 end, sc)`，
成功分支拿到 `ret=0` 就执行那个回调，**完全不读应答内容**。

```lua
function ObjectNetworkCtrl:CS_User_AvatarModify(id, successAction)
  ...
  CS.WaitNetworkResponse.Instance:StartWait(..., function()
    PlayerDataCenter.inforData.avatarId = id      -- 本地直接改
    ...
  end, proto_csmsg_MSG_ID.MSG_SC_User_AvatarModify)
end
```

## 但 syncUpdateDiff 里没有这些字段

`SC_SyncUserBaseDiff`（`syncUpdateDiff.userBase`）只有
`level / stm / skill / doc / point` —— **没有 name / avatar / avatarFrame /
sex / backgroudPlate / title**。所以「改完当次生效、退出重进还原」。
持久化只能写进登录包 `SC_SyncUserData.userBrief.avatar.biref`。

## 落点（`UserBrief.avatar.briefElem`，字段号见 proto 反查）

| CS | proto 字段 | 落盘键 |
|---|---|---|
| 33301 UserNameModify{name} | biref.name(2) | name |
| 33303 ModifyShowGirl{id} | biref.showGirl(10) | showGirl |
| 33310 AvatarModify{id} | biref.avatar(5) | avatarId |
| 33314 AvatarFrameMod{id} | biref.avatarFrame(6) | avatarFrameId |
| 33316 SexMod{sex} | biref.sex(13) | sex |
| 33318 BGPlateMod{id} | biref.backgroudPlate(9) | bgPlateId |
| 33340 SetTitle{title} | biref.title(17) | title |
| 33291 ModifySectorUnlockVideo{secId} | userBase.sectorUnlockVideo(8) | sectorVideo |
| 33305 ClientLastSectorMention{id} | userBase.cliLastSecMent(2) | lastSector |
| 33307 SystemOverDay{} | —（无字段，仅打点） | lastOverDay |

⚠️ 注意 proto 里是 `backgroudPlate`（官方拼错，少个 n），不要「修正」它。
"""

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import Response, Feature, REGISTRY, decode_req  # noqa: E402

STATE_FILE = "user_profile"


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _state(ctx):
    st = ctx.store.load(STATE_FILE) if ctx.store is not None else {}
    if not st.get("_inited"):
        st = {"_inited": True}
        _save(ctx, st)
    return st


def _save(ctx, st):
    if ctx.store is not None:
        ctx.store.save(STATE_FILE, st)


def _ack(ctx, sc_cmd):
    raw, _ = Response.build(sc_cmd)
    if raw is None:
        return None
    return [ctx.emit(sc_cmd, raw, "user_profile")]


def _set(ctx, sc_cmd, **kv):
    st = _state(ctx)
    st.update(kv)
    _save(ctx, st)
    return _ack(ctx, sc_cmd)


# ---------------------------------------------------------------- 各 handler
def _name(ctx, cs_cmd, payload):
    """33301 CS_User_UserNameModify{name} -> 33302。

    客户端对非 0 ret 里 `error()` 硬崩（`ObjectNetworkCtrl:SC_User_UserNameModify`
    的 else 分支），所以必须 ret=0。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    name = (getattr(req, "name", "") or "").strip()
    if not name:
        return _ack(ctx, 33302)
    ctx.log("[用户] 改名 -> %r" % name)
    return _set(ctx, 33302, name=name)


def _show_girl(ctx, cs_cmd, payload):
    """33303 CS_User_ModifyShowGirl{id} -> 33304。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    girl = _int(getattr(req, "id", 0))
    ctx.log("[用户] 展示人形 -> %s" % girl)
    return _set(ctx, 33304, showGirl=girl)


def _avatar(ctx, cs_cmd, payload):
    """33310 CS_User_AvatarModify{id} -> 33311。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    aid = _int(getattr(req, "id", 0))
    ctx.log("[用户] 头像 -> %s" % aid)
    return _set(ctx, 33311, avatarId=aid)


def _avatar_frame(ctx, cs_cmd, payload):
    """33314 CS_User_AvatarFrameMod{id} -> 33315。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    fid = _int(getattr(req, "id", 0))
    ctx.log("[用户] 头像框 -> %s" % fid)
    return _set(ctx, 33315, avatarFrameId=fid)


def _sex(ctx, cs_cmd, payload):
    """33316 CS_User_SexMod{sex} -> 33317。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sex = bool(getattr(req, "sex", False))
    ctx.log("[用户] 性别 -> %s" % ("女" if sex else "男"))
    return _set(ctx, 33317, sex=sex)


def _bg_plate(ctx, cs_cmd, payload):
    """33318 CS_User_BGPlateMod{id} -> 33319。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    pid = _int(getattr(req, "id", 0))
    ctx.log("[用户] 背景板 -> %s" % pid)
    return _set(ctx, 33319, bgPlateId=pid)


def _title(ctx, cs_cmd, payload):
    """33340 CS_User_SetTitle{title:{titlePrefix,titlePostfix,titleBackGround}} -> 33341。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    t = getattr(req, "title", None)
    title = {
        "titlePrefix": _int(getattr(t, "titlePrefix", 0)) if t is not None else 0,
        "titlePostfix": _int(getattr(t, "titlePostfix", 0)) if t is not None else 0,
        "titleBackGround": _int(getattr(t, "titleBackGround", 0)) if t is not None else 0,
    }
    ctx.log("[用户] 称号 -> %s" % title)
    return _set(ctx, 33341, title=title)


def _sector_video(ctx, cs_cmd, payload):
    """33291 CS_User_ModifySectorUnlockVideo{secId} -> 33292。

    语义是「本次要播放扇区解锁视频的 secId」，落盘后登录包回填
    `userBase.sectorUnlockVideo`，避免同一段视频每次登录重播。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sec = _int(getattr(req, "secId", 0))
    ctx.log("[用户] 扇区解锁视频 secId=%s" % sec)
    return _set(ctx, 33292, sectorVideo=sec)


def _last_sector(ctx, cs_cmd, payload):
    """33305 CS_User_ClientLastSectorMention{id} -> 33306。"""
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sid = _int(getattr(req, "id", 0))
    return _set(ctx, 33306, lastSector=sid)


def _over_day(ctx, cs_cmd, payload):
    """33307 CS_User_SystemOverDay{} -> 33308（无字段，仅打点）。"""
    return _set(ctx, 33308,
                lastOverDay=time.strftime("%Y-%m-%d", time.localtime()))


def _signature(ctx, cs_cmd, payload):
    """33312 CS_User_SignatureMod{sign, ioValidParseCode} -> 33313。

    ⚠️ 签名**只**在登录包 `userBrief.avatar.biref.signature(7)` 承载，
    `syncUpdateDiff.userBase` 里没有该字段（与 name/avatar 同一条链路）。
    旧实现落在 `archive_state.signature`，登录时无人回填 → 改完重登就回到
    官服抓包的签名（典型「乐观更新 + 基线覆盖」）。现在并入本域单一写点，
    由 `patch_user_brief` 在 10005 覆盖。
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return None
    sign = str(getattr(req, "sign", "") or "")
    ctx.log("[用户] 签名 -> %r" % sign[:40])
    return _set(ctx, 33313, signature=sign)


def _client_record(ctx, cs_cmd, payload):
    """10108 CS_Client_Record_Set -> 无配对 SC（返回 []）。

    客户端 `ObjectNetworkCtrl:clientRecordSetTab` 是**累积消息**：每次
    `CS_Client_Record_Set` 都发全量快照（describes/setting/... 一起带上），
    所以这里整体覆盖落盘没有增量合并歧义。
    消费方只有登录包 `SC_SyncUserData.userBrief.clientRecord`（
    `GameSettingData.InitGameSettingData`），因此必须由 `patch_user_brief`
    回填，否则设置里的「详情开关」与已进入活动记录重登即丢。

    字段映射（CS -> 10005 clientRecord）：
      describes/setting  map<uint32,bool> -> 同名 map（直接覆盖）
      actLongIdEnter     int32（本次进入的 actId）-> map<uint32,bool>（累积）
      newTitleRead       int32（点过"标题已读"）-> 清空 newTitleItems 红点
      ActivityAnswerOpId 无 SC 承载，仅审计留痕
    """
    req = decode_req(cs_cmd, payload)
    if req is None:
        return []
    st = _state(ctx)
    rec = dict(st.get("clientRecord") or {})
    for name in ("describes", "setting"):
        if not hasattr(req, name):
            continue
        try:
            # JSON 落盘只能是字符串 key，这里统一转 str，回填时不再二次转换。
            rec[name] = {str(int(k)): bool(v) for k, v in
                         dict(getattr(req, name) or {}).items()}
        except Exception as e:
            print("[!] 10108 %s 解析失败: %s" % (name, e))
    if hasattr(req, "newTitleRead"):
        rec["newTitleRead"] = _int(getattr(req, "newTitleRead", 0))
    if hasattr(req, "ActivityAnswerOpId"):
        rec["ActivityAnswerOpId"] = _int(getattr(req, "ActivityAnswerOpId", 0))
    if hasattr(req, "actLongIdEnter"):
        act = _int(getattr(req, "actLongIdEnter", 0))
        if act > 0:
            entered = dict(rec.get("actLongIdEnter") or {})
            entered[str(act)] = True
            rec["actLongIdEnter"] = entered
    st["clientRecord"] = rec
    _save(ctx, st)
    return []       # CS_Client_Record_Set 无配对 SC，客户端不 StartWait


# ---------------------------------------------------------------- 存量迁移
def _migrate_legacy_signature(store):
    """把旧实现落 `archive_state.signature.sign` 的签名一次性搬进本域。

    strangler 三段式的最小版本：写点已唯一（33312 只写本域），这里只做
    一次性 seed + 标记；之后旧桶不再读。返回当前生效的签名（可能为 None）。
    """
    if store is None:
        return None
    try:
        st = store.load(STATE_FILE) or {}
    except Exception:
        return None
    if st.get("_signature_migrated"):
        return st.get("signature")
    if isinstance(st.get("signature"), str):
        st["_signature_migrated"] = True
        try:
            store.save(STATE_FILE, st)
        except Exception:
            pass
        return st["signature"]
    try:
        old = ((store.load("archive_state") or {}).get("signature")) or {}
    except Exception:
        old = {}
    sign = old.get("sign") if isinstance(old, dict) else None
    if isinstance(sign, str) and sign:
        st["signature"] = sign
    st["_signature_migrated"] = True
    try:
        store.save(STATE_FILE, st)
    except Exception:
        pass
    return st.get("signature")


def _migrate_legacy_client_record(store):
    """旧 `archive_state.client_record`（int 形态）→ 本域 clientRecord。

    旧结构：`{describes, setting, newTitleRead, ActivityAnswerOpId,
    actLongIdEnter:int}`；新结构把 actLongIdEnter 规整成 map<uint32,bool>。
    同样只 seed 一次，之后旧桶不读。
    """
    if store is None:
        return None
    try:
        st = store.load(STATE_FILE) or {}
    except Exception:
        return None
    if st.get("_client_record_migrated"):
        return st.get("clientRecord")
    if isinstance(st.get("clientRecord"), dict) and st["clientRecord"]:
        st["_client_record_migrated"] = True
        try:
            store.save(STATE_FILE, st)
        except Exception:
            pass
        return st["clientRecord"]
    try:
        old = ((store.load("archive_state") or {}).get("client_record")) or {}
    except Exception:
        old = {}
    rec = {}
    if isinstance(old, dict) and old:
        for name in ("describes", "setting"):
            val = old.get(name)
            if isinstance(val, dict) and val:
                rec[name] = {str(int(k)): bool(v) for k, v in val.items()}
        act = _int(old.get("actLongIdEnter", 0))
        if act > 0:
            rec["actLongIdEnter"] = {str(act): True}
        for name in ("newTitleRead", "ActivityAnswerOpId"):
            if _int(old.get(name, 0)):
                rec[name] = _int(old.get(name, 0))
    if rec:
        st["clientRecord"] = rec
    st["_client_record_migrated"] = True
    try:
        store.save(STATE_FILE, st)
    except Exception:
        pass
    return st.get("clientRecord")


# ---------------------------------------------------------------- 登录包回填
def patch_user_brief(store, shard, brief):
    """把落盘的用户外观覆盖进 `SC_SyncUserData.userBrief`（重登保持）。

    :param brief: `PlayerState.user_brief()` 的返回值，形如 `{"userBase": {...}}`
    :return: 补上 `avatar.biref` 并覆盖 userBase 相关字段后的新 dict

    `brief` 本身**不带 avatar**（`user_brief()` 只合成 userBase），而客户端
    的名字/头像/称号都从 `userBrief.avatar.biref` 读。所以这里以 10005 基线帧的
    `avatar` 为底，叠加落盘值。基线取不到就只写落盘里有的字段，不编造 uid/lv。
    """
    if not isinstance(brief, dict):
        return brief
    st = (store.load(STATE_FILE) or {}) if store is not None else {}
    # 存量账号：签名/客户端记录曾落在 archive_state，这里一次性搬进本域。
    # 迁移可能改写 st（首次会写盘），故重新读一遍，避免用旧引用。
    if store is not None:
        _migrate_legacy_signature(store)
        _migrate_legacy_client_record(store)
        try:
            st = store.load(STATE_FILE) or st
        except Exception:
            pass
    out = dict(brief)
    base = {}
    try:
        fr = (shard.frame(10005) or {}) if shard is not None else {}
        base = ((fr.get("userBrief") or {}).get("avatar") or {})
    except Exception:
        base = {}
    if base:
        out["avatar"] = {k: (dict(v) if isinstance(v, dict) else v)
                         for k, v in base.items()}
    biref = dict(((out.get("avatar") or {}).get("biref") or {}))
    ub = dict(out.get("userBase") or {})

    if st.get("name"):
        biref["name"] = st["name"]
    if st.get("avatarId"):
        biref["avatar"] = _int(st["avatarId"])
    if st.get("avatarFrameId"):
        biref["avatarFrame"] = _int(st["avatarFrameId"])
    if st.get("bgPlateId"):
        biref["backgroudPlate"] = _int(st["bgPlateId"])   # 官方拼写
    if "sex" in st:
        biref["sex"] = bool(st["sex"])
    if st.get("showGirl") is not None and "showGirl" in st:
        biref["showGirl"] = _int(st["showGirl"])
    if st.get("title"):
        biref["title"] = dict(st["title"])
    if "signature" in st:
        biref["signature"] = str(st["signature"])
    if st.get("sectorVideo") is not None and "sectorVideo" in st:
        ub["sectorUnlockVideo"] = _int(st["sectorVideo"])
    if st.get("lastSector") is not None and "lastSector" in st:
        ub["cliLastSecMent"] = _int(st["lastSector"])

    if biref:
        out.setdefault("avatar", {})["biref"] = biref
    if ub:
        out["userBase"] = ub
    out = _patch_client_record(store, shard, out, st)
    return out


def _patch_client_record(store, shard, out, st):
    """把 10108 落盘的客户端记录覆盖进 `userBrief.clientRecord`。

    以 10005 基线帧的 `clientRecord` 为底（保住服务端没有真值的字段），
    再叠加落盘值：
      · describes/setting：客户端每次发全量快照 → 整体覆盖；
      · actLongIdEnter：CS 是单值，累积成 map<uint32,bool>；
      · newTitleItems：服务端没有「新标题物品」真值，**只在玩家点过已读
        （newTitleRead>0）时清空**，否则保持基线，不凭空生成红点。
    """
    src = (st or {}).get("clientRecord")
    if not isinstance(src, dict) or not src:
        return out
    base = {}
    try:
        fr = (shard.frame(10005) or {}) if shard is not None else {}
        base = ((fr.get("userBrief") or {}).get("clientRecord") or {})
    except Exception:
        base = {}
    cr = {}
    if isinstance(base, dict):
        cr = {k: (dict(v) if isinstance(v, dict) else v)
              for k, v in base.items()}
    for name in ("describes", "setting"):
        val = src.get(name)
        if isinstance(val, dict):
            cr[name] = {str(int(k)): bool(v) for k, v in val.items()}
    entered = src.get("actLongIdEnter")
    if isinstance(entered, dict) and entered:
        cr["actLongIdEnter"] = {str(int(k)): True for k in entered}
    if _int(src.get("newTitleRead", 0)) > 0:
        cr["newTitleItems"] = []
    if cr:
        out["clientRecord"] = cr
    return out


def register_all():
    REGISTRY.register(Feature(
        "user_name", [33301], STATE_FILE, "P2", _name,
        shape_from="ObjectNetworkCtrl:SetName 回调 + briefElem.name"))
    REGISTRY.register(Feature(
        "user_show_girl", [33303], STATE_FILE, "P3", _show_girl,
        shape_from="briefElem.showGirl"))
    REGISTRY.register(Feature(
        "user_avatar", [33310], STATE_FILE, "P2", _avatar,
        shape_from="briefElem.avatar"))
    REGISTRY.register(Feature(
        "user_avatar_frame", [33314], STATE_FILE, "P2", _avatar_frame,
        shape_from="briefElem.avatarFrame"))
    REGISTRY.register(Feature(
        "user_sex", [33316], STATE_FILE, "P3", _sex,
        shape_from="briefElem.sex"))
    REGISTRY.register(Feature(
        "user_bg_plate", [33318], STATE_FILE, "P2", _bg_plate,
        shape_from="briefElem.backgroudPlate（官方拼写）"))
    REGISTRY.register(Feature(
        "user_title", [33340], STATE_FILE, "P2", _title,
        shape_from="briefElem.title{titlePrefix,titlePostfix,titleBackGround}"))
    REGISTRY.register(Feature(
        "user_sector_video", [33291], STATE_FILE, "P3", _sector_video,
        shape_from="userBase.sectorUnlockVideo"))
    REGISTRY.register(Feature(
        "user_last_sector", [33305], STATE_FILE, "P3", _last_sector,
        shape_from="userBase.cliLastSecMent"))
    REGISTRY.register(Feature(
        "user_over_day", [33307], STATE_FILE, "P3", _over_day,
        shape_from="UserSystemOverDay 无字段"))
    REGISTRY.register(Feature(
        "user_signature", [33312], STATE_FILE, "P2", _signature,
        shape_from="briefElem.signature（唯一承载点，无 userBase 字段）"))
    REGISTRY.register(Feature(
        "user_client_record", [10108], STATE_FILE, "P2", _client_record,
        shape_from="userBrief.clientRecord（describes/setting/actLongIdEnter）"))


register_all()
