#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联机模块无害化 · 好友（347xx） / 助战（3475x）。

协议事实（proto + 客户端 Lua 取证，保留供后续核对）：
- 好友（347xx）
  - `CS_FRIEND_ApplyFriend(34701){uid, way}` → 34702
  - `CS_FRIEND_IgnoreApply(34703){uid}` → 34704
  - `CS_FRIEND_AgreeApply(34705){uid}` → 34706（SC 多 `aimAvatar`）
  - `CS_FRIEND_DissolveFriend(34707){uid}` → 34708
  - `CS_FRIEND_RefreshFriend(34713){}` → 34714（SC `friend` = map<uint64, Avatar>）
  - `CS_FRIEND_Alias(34715){alias, uid, ioValidParseCode}` → 34716
  - `CS_FRIEND_Recommend(34724){lastUids}` → 34725（SC `avatar` = repeated Avatar）
- 助战（3475x）
  - `CS_ASSISTANT_Install(34751){heroId, idx}` → 34752
  - `CS_ASSISTANT_Uninstall(34753){heroId}` → 34754
  - `CS_ASSISTANT_FetchStranger(34755){assistantFactorCard}` → 34756
  - `CS_ASSISTANT_PickAstPoint(34757){}` → 34758（SC `total`）

单机诚实边界（2026-11-22 联机模块无害化）：
- 好友 / 助战本质是**玩家间交互**，单机服务端没有权威好友名单、助战人形、
  在线状态数据源。旧实现落盘 `friends`/`friend_applies`/`assist`、造 5 个离线
  NPC 好友、34757 硬编码 `total=3` 假发货 —— 全是伪造的联机状态，已移除。
- 现在 10 条 CS 全部**保留 handler 与配对 SC 帧存在性**（客户端发得出、
  收得到、不卡死），统一回 `ret=0` 空 ack：不落盘、不造人形、不发奖励、
  不产生任何联机状态。`边界说明` 红线「不伪造在线玩家」据此成立。
- 34715 备注名继续**不接管**：协议 briefElem 无 alias 字段，客户端纯本地状态，
  走默认链路回 34716，与接管后回空 ack 客户端可见行为一致。
- 空 ack 可达性已取证：34714/34725/34756 的 `friend`/`avatar` 是 repeated map
  （Lua 读出空容器非 nil，`pairs` 安全）；34706 的 `aimAvatar` 客户端不读；
  34758 `total=0` 是 proto3 默认值（wire 不序列化），客户端读 0 —— 会走
  `UINSupportShopBar` 的 0 点奖励窗，但**不假发货**（不宣称给了任何东西）。
  这是"保留帧存在性 + 回空"范式的已知最小噪音，刻意不回错误码（那会弹
  SCErrorMsg 误导玩家以为操作失败）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import nc_registry as R  # noqa: E402
from feature_restore import Response, Feature, REGISTRY  # noqa: E402

# name / CS / write 域（域名仅作元数据，保留原值避免外部清单漂移；
# 无害化后这些域不再被本模块写入）。
_NEUTRAL_FEATURES = (
    ("p3_friend_apply", 34701, "friends"),
    ("p3_friend_ignore", 34703, "friends"),
    ("p3_friend_agree", 34705, "friends"),
    ("p3_friend_dissolve", 34707, "friends"),
    ("p3_friend_refresh", 34713, "friends"),
    ("p3_friend_recommend", 34724, "friends"),
    ("p3_assist_install", 34751, "assist"),
    ("p3_assist_uninstall", 34753, "assist"),
    ("p3_assist_fetch_stranger", 34755, "assist"),
    ("p3_assist_pick_point", 34757, "assist"),
)


def _neutral_ack(ctx, cs_cmd, payload):
    """联机模块统一无害化：保留配对 SC 帧，回 ret=0 空 ack。

    不解析请求、不落盘、不造人形、不发奖励。空 ack 的客户端可达性见模块
    docstring（repeated map 空容器 / HandleDiff(nil) 安全）。
    """
    sc = R.REG.pair_sc(int(cs_cmd))
    if sc is None:
        return None
    ack, _ = Response.build(sc)
    return [ctx.emit(sc, ack, "net_neutral")] if ack is not None else None


def register_all():
    for name, cs, domain in _NEUTRAL_FEATURES:
        REGISTRY.register(Feature(name, [cs], domain, "P3", _neutral_ack,
                                  shape_from="none(联机模块回空)"))


register_all()
