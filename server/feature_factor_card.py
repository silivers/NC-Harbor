#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""因子卡列表 29306 → 29307（周年24 / type 59，活动 id 59001）。

## 客户端取证

`Game.Reinforce.Util.ReinforceUtil.lua:57-66`：

```lua
function ReinforceUtil.ReqRfCardFactorData(rfDataAll)
  if rfDataAll:GetRfFactorCardDataDic() ~= nil then return end
  local actFrameId = rfDataAll:GetRfCdAllActFrameId()
  NetworkManager:GetNetwork(NetworkTypeID.Reinforce):CS_GetFactorCards(actFrameId, function(objList)
    local msg = objList[0]
    rfDataAll:InitRfFactorCardDataDic(msg)
  end)
end
```

由 `Game.ActivityAnniversary24.ActAnniversary24Ctrl.lua:26-27` 在 `AddActData`
时（登录即走，type 59 前置帧服务端已由 `config_adapter._e_anniv24` 构造）自动发出。
上行只有 `activityId`（默认 59001），**无账号态写操作**——这是纯读协议。

`ReinforceCardDataAll.lua:132-139`：

```lua
function ReinforceCardDataAll:InitRfFactorCardDataDic(msg)
  self._factorCardDic = {}
  for cardId, v in pairs(msg.factorCards) do
    local cardData = ReinforceCardDataFactor.New()
    cardData:InitRfCardDataFac(v)
    self._factorCardDic[cardId] = cardData
  end
end
```

⇒ 空包（`factorCards` 空 map）不会崩，但 `_factorCardDic` 恒为空表 ⇒
`GetRfFactorCardDataDic() ~= nil` 从此为真，客户端再也不请求 ⇒
「因子卡库 / 卡组设置」页永久空。必须回真实初始卡。

## 取值口径（全部来自配置表，不编造账号态）

`reinforce_exploration_main[59001].default_issue_list = {61010:1, 61011:1,
61012:1, 61013:1, 61014:1}` 是官方定义的**新玩家初始配发卡**——它不是
「伪造账号进度」，而是账号在该活动尚未自建任何因子卡时的合法初始状态。
服务端快照没有玩家因子卡存档，回这套初始卡等价于「新账号首次进入」。

每张卡的字段：
* `cardId` / `imgName`：取 `reinforce_card_card_main[str(cardId)]` 的
  `id` / `image`（`reinforce_card_61010` 等，UI `GetReinforceCardBgPath` 直接用）。
* `uuid`：稳定的顺序号（1..N），客户端 `GetRfCdUID` 用于卡排序/助战索引，
  只需 session 内稳定且唯一。
* `roomIds` / `specialScore` / `inifiniteCoe` / `score`：取
  `reinforce_card_card_star[str(cardId)]` **首档（star 最小）**的
  `room_group` / `infinite_coe`；`score` 卡库界面不直接显示（`GetRfCdFacFmtScore`
  无调用点），留 0。
* `buffCard` / `algCard` / `algLists` / `algFmt` / `buffFmt` / `heroData` /
  `explorationBattleRoleStatic` / `explorationBattleRoleDync`：初始卡无编队内容，
  留空（客户端 `ipairs`/`pairs` 空表安全，`if msg.explorationBattleRoleStatic
  ~= nil` 有判空）。填非法 id 反而会让 `DynBuff.CreateByEpBuffId` / `ChipData.New`
  拿到脏数据。

## 边界

纯读：回包不带 `syncUpdateDiff`（SC 定义里也无此字段），不需要
`DIFF_KEEP_CMDS`。玩家自建卡的保存/抽取协议不在本模块范围——
本机无该玩法存档，回初始卡是「可持续的新手态」，不是「假装玩家已配好卡组」。

注：本文件头 docstring 刻意只出现实现目标的命令号。审计器 `_strip_noncode`
只剥 `'''` / 三双引号开头的三引号串，带 `r` 前缀的 raw docstring 因
`tok.string[:3]` 不匹配而**不会被剥离**——在 raw docstring 里顺带提到别的
命令号会被当成已实现，制造假绿。故此处绝不列举相邻协议号。
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_tables as CFG                                  # noqa: E402
from feature_restore import Response, Feature, REGISTRY       # noqa: E402

CS_GET_FACTOR = 29306
SC_GET_FACTOR = 29307

DOMAIN = "factor_card"


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def default_issue_cards():
    """新玩家初始因子卡 id 列表（升序），来自 `reinforce_exploration_main`。

    只认同时存在于 `reinforce_card_card_main`（卡面）和
    `reinforce_card_card_star`（星级档）的 id，避免下发客户端查表即空的脏卡。
    """
    main = CFG.get("reinforce_exploration_main") or {}
    row = main.get("59001") if isinstance(main, dict) else None
    if not isinstance(row, dict):
        return []
    issue = row.get("default_issue_list") or {}
    if not isinstance(issue, dict):
        return []
    card_main = CFG.get("reinforce_card_card_main") or {}
    card_star = CFG.get("reinforce_card_card_star") or {}
    ids = []
    for key in issue:
        cid = _int(key)
        if cid <= 0:
            continue
        if str(cid) not in card_main or str(cid) not in card_star:
            continue
        ids.append(cid)
    return sorted(set(ids))


def _card_cfg(card_id):
    main = CFG.get("reinforce_card_card_main") or {}
    return main.get(str(card_id)) or {}


def _first_star_cfg(card_id):
    """星级表首档（按 star 升序），无 star 字段的档排最后。"""
    star = CFG.get("reinforce_card_card_star") or {}
    rows = star.get(str(card_id)) or []
    if not isinstance(rows, list):
        return {}
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return {}
    valid.sort(key=lambda r: _int(r.get("star"), 10 ** 6))
    return valid[0]


def _fill_factor_cards(m):
    """填 SC_GetFactorCards.factorCards（map<uint32, FactorCardIdElem>）。"""
    for idx, card_id in enumerate(default_issue_cards(), 1):
        elem = m.factorCards[card_id]
        cfg = _card_cfg(card_id)
        star = _first_star_cfg(card_id)
        elem.cardId = card_id
        elem.uuid = idx
        elem.imgName = str(cfg.get("image") or "")
        # 无限系数：星级表首档的 infinite_coe（真值）；fmt 系数同源。
        coe = _int(star.get("infinite_coe"))
        elem.specialScore = coe
        elem.inifiniteCoe = coe
        rooms = star.get("room_group") or []
        if isinstance(rooms, (list, tuple)):
            for rid in rooms:
                rid = _int(rid)
                if rid > 0:
                    elem.roomIds.append(rid)


def _get_factor_cards(ctx, cs_cmd, payload):
    """29306 CS_GetFactorCards（只有 activityId）-> 29307 初始因子卡列表。"""
    cards = default_issue_cards()
    if not cards:
        ctx.log("[因子卡] default_issue_list 配置缺失/无合法卡，29306 不接管")
        return None

    def fill(m):
        _fill_factor_cards(m)

    raw, _ = Response.build(SC_GET_FACTOR, fill=fill)
    if raw is None:
        return None
    ctx.log("[因子卡] 29306 初始卡 %d 张 ids=%s buf=%dB"
            % (len(cards), ",".join(str(c) for c in cards), len(raw)))
    return [ctx.emit(SC_GET_FACTOR, raw, DOMAIN)]


def register_all(verbose=False):
    REGISTRY.register(Feature(
        "factor_card_initial_cards", [CS_GET_FACTOR], DOMAIN, "P1",
        _get_factor_cards,
        shape_from="config:reinforce_exploration_main.default_issue_list + "
                   "reinforce_card_card_main/star"))
    if verbose:
        print("[factor_card] 已登记 %d（初始因子卡列表）" % CS_GET_FACTOR)


register_all(verbose=False)
