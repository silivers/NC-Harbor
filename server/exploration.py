#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索(EXPLORATION)状态机 + 上行已知密钥流解密。

上行解密（工具函数, 非回放）:
  - 上行 payload 为确定性流密码加密, 密钥流按 cmd 派生且跨会话稳定
    (CS_STORE_Detail 跨 31 分钟 / seq 42~47 密文逐字节相同, 真机实证 2026-10-09)。
  - 已提取密钥流的 cmd 见 upkeys.json; 解密 = payload XOR keystream。
  - CS_EXPLORATION_Select(30304) 密钥流 31 7a 85 b0 已全覆盖。

Select 响应策略（状态派生, 非录制回放 —— 回放派录制依赖已于 server-dev 清除）:
  探索的"真实地图内容"由客户端本地配置(moduleId=400)决定, 服务端不持有也
  不需要录制帧。服务端只维护"已下发状态": 当前位置/path/walked + Start 注入
  的 epMap。客户端 Select(position) 时:
    - epOp:     由本地会话状态派生 (position / path / walked)
    - epMap.data[position]: 补格子类型 (避免客户端点击未知格断连, 2026-10-09 修复)
    - epGrid:   合成默认占位 (monster), 属本地替代, 不声称还原官方探索内容
  实现思路: 与 calc/(B 方案) 一致 —— 本地派生 + 诚实标注, 不重新演算官方玩法。
"""
import os
import json
import copy

import state_journal  # P1：散点状态文件的统一写盘 + 记账出口

HERE = os.path.dirname(os.path.abspath(__file__))

UPKEYS_PATH = os.path.join(HERE, "upkeys.json")
SESSION_PATH = os.path.join(HERE, "expl_session.json")

# ---------------------------------------------------------- 上行解密（工具函数）


def load_upkeys():
    try:
        with open(UPKEYS_PATH, "r", encoding="utf-8") as f:
            return {int(k): bytes.fromhex(v) for k, v in json.load(f).items()}
    except Exception:
        return {}


def save_upkeys(keys):
    with open(UPKEYS_PATH, "w", encoding="utf-8") as f:
        json.dump({str(k): v.hex() for k, v in sorted(keys.items())},
                  f, indent=1)


_UPKEYS = load_upkeys()


def upkey(cmd):
    return _UPKEYS.get(cmd)


def decrypt_up(cmd, payload):
    """用已知密钥流解上行 payload；未登记返回 None。"""
    ks = _UPKEYS.get(cmd)
    if ks is None:
        return None
    return bytes(b ^ ks[i % len(ks)] for i, b in enumerate(payload))


def decrypt_up_json(REG, cmd, payload):
    """用旧 per-cmd 密钥流解上行并按 proto 解码 -> (dict, err)。

    ⚠️ 历史工具：P0 之前 `_on_frame` 不会解密，靠 upkeys.json 的已知明文密钥流
    才能读 30304/30401。P0 之后 `_on_frame` 已用 nc_codec.decode_up 统一解密，
    payload **本来就已是明文**，再套一次旧密钥流反而会把它 XOR 成乱码。
    新代码请用 decode_plain_or_legacy()；本函数仅为兼容保留。
    """
    from google.protobuf import json_format
    pt = decrypt_up(cmd, payload)
    if pt is None:
        return None, "no upkey for cmd %d" % cmd
    fq, msg = REG.decode(cmd, pt)
    if msg is None:
        return None, "decode failed: %s" % pt.hex()
    try:
        return json_format.MessageToDict(
            msg, preserving_proto_field_name=True), None
    except Exception as e:
        return None, str(e)


def decode_plain_or_legacy(REG, cmd, payload):
    """上行 payload -> (dict, 来源)：明文优先，解析不了才回落旧密钥流。

    P0 解密已由 nc_codec.decode_up 在 _on_frame 完成；本地自测的明文帧也直接
    透传。只有「明文解析失败」（例如某些历史录制里仍是密文的帧）才用
    upkeys.json 的旧 per-cmd 密钥流兜底，保证向后兼容。
    """
    from google.protobuf import json_format
    if not payload:
        return None, "empty payload", "none"
    fq, msg = REG.decode(cmd, payload)
    if msg is not None:
        try:
            return (json_format.MessageToDict(
                msg, preserving_proto_field_name=True), None, "plain")
        except Exception as e:
            return None, str(e), "none"
    d, err = decrypt_up_json(REG, cmd, payload)
    return d, err, ("legacy" if d is not None else "none")


# ---------------------------------------------------------- Select 状态机（状态派生）


def _load_run_id(session_path):
    """读会话文件里已有的本局运行标识；文件不存在/损坏 → 0。"""
    try:
        with open(session_path, "r", encoding="utf-8") as f:
            return int((json.load(f) or {}).get("run_id") or 0)
    except Exception:
        return 0


class ExplorationState:
    """探索进行中的服务器侧状态（单次登录一份）。

    实现思路: 服务端不持有官方探索地图(那在客户端本地配置 moduleId=400),
    只维护"已下发状态": 当前位置/路径/已走格 + Start 注入的 epMap。
    Select 据此派生响应, 不依赖任何录制帧(回放派录制依赖已清除)。
    """

    def __init__(self, session_path=None):
        self.cur_pos = 0
        self.path = [0]
        self.walked = {"0": True}
        self.started = False
        # 多账号：会话文件必须落在当前账号的 write/ 下，否则切号后 A 账号的
        # 探索进度会被 B 账号直接读到（2026-11-09 隔离复核确认的唯一运行时串档点）。
        # 不传时沿用旧全局路径，保证独立工具/自检脚本仍可用。
        self.session_path = session_path or SESSION_PATH
        # ---- 本局运行标识（30323 掉落幂等的 battle 维度）----
        # 30301 Start 每次都**新建**本实例（`nc_handlers._exploration_start`），
        # 所以这里从盘上旧值 seed 再 +1，得到「本局」序号：同一局内重放
        # 30323 撞同一个 key，换局就换 key（否则第二局起掉落永远被判重放）。
        # `load()` 会用盘上真值覆盖本字段 —— 客户端断线重连只发 30312 Detail
        # 不再发 Start，重连路径靠这个覆盖保证 run_id 不意外递增。
        self.run_id = _load_run_id(self.session_path) + 1
        # Start 时由 handler 填充: 本局地图 (proto dict, 来自服务端自身 Start
        # 响应经注入修正), 优先于合成默认值
        self.map_json = None
        # 局内格子详情 (proto dict, `EXPLORATION_Grid_Detail`)。服务端不生成怪物，
        # 但 30324 结算后的 epGrid 需要能原样回放给 30312 —— 空 {} 表示"无怪"。
        self.grid_json = None
        # 已完成的格子选择次数。官服 30305 用 `epMap.step` 递增标记步数
        # （30305_down_0.json 无 step，_1.json 有 step:1 → 首次为 0 被 proto3
        #  默认值省略）。客户端靠它推进地图行走动画，不会缺失字段而崩，
        # 但缺了步数就永远是第一步的样子。
        self.moves = 0
        # ---- 楼层推进（30307 NextFloor）----
        # 当前所在层序号（0 基）。与 epMap.floorIdx 同义，但 epMap 可能来自
        # 基线分片而 floorIdx 被 proto3 省略成 0，所以单独存一份真值。
        self.floor_idx = 0
        # ---- 本局掉落累计（30310 Settle 的 rewards.rewards 来源）----
        # 只累计**真的发到背包**的东西（30324 战斗奖励、宝箱等），
        # 结算界面显示的就是这一局实际到手的总和 —— 不另行编造掉落。
        self.run_loot = {}
        # ---- 上次结算快照（30319 RewardsShow 回放）----
        # 客户端只在**失败**时调 RewardsShow 补拉结算内容，官方语义是把刚结算的
        # rewards 再给一遍，所以服务端必须记住上一次结算发了什么。
        self.settle_snap = None
        # ---- 待回显的首通奖励 ----
        # 首通奖励在 30323 战斗结算时就已经发进背包了（live_state.mark_cleared），
        # 30309 的 `firstClearRewards` 只是**界面回显**，不能在这里再发一次。
        # 所以 30323 记下来、30309 显示并清空。
        self.clear_show = []
        # ---- 局内事件状态（2026-11-15 GAP_ACK 真实状态机）----
        # 承载 303xx/304xx 局内写类操作（选物品/锁定/刷新/出售/事件/超频/上限）
        # 的语义结果，由 server/feature_expl_events.py 维护，与 cur_pos/path 等
        # **同一份** expl_session.json 落盘（避免双份串档）。重连时 30312 Detail
        # 把这里的 epBackpack/epBuff/epClock/epGrid/epCommon 回灌给客户端。
        # 只存「请求里真实给出的值 + 会话真值」，不编造物品 id / 金币数值。
        self.events = {}

    # ---- 会话持久化 (stub 重启后客户端重连只发 Detail 不发 Start) ----
    def dump(self):
        """P1：统一走状态总线（原子写 + before→after 记账）。

        原实现是 ``open(w)`` + ``except: pass``：非原子、写失败静默、且不进账本。
        业务字段与调用方语义完全不变。
        """
        return state_journal.write_json(
            getattr(self, "session_path", SESSION_PATH), {
                "started": self.started,
                "run_id": self.run_id,
                "cur_pos": self.cur_pos,
                "path": self.path,
                "walked": self.walked,
                "map_json": self.map_json,
                "grid_json": self.grid_json,
                "moves": self.moves,
                "floor_idx": self.floor_idx,
                "run_loot": self.run_loot,
                "settle_snap": self.settle_snap,
                "clear_show": self.clear_show,
                "events": self.events,
            }, "expl_session", reason_hint="expl_session")

    @classmethod
    def load(cls, session_path=None):
        """带会话恢复的构造: 磁盘有会话则还原, 否则返回普通实例。

        ⚠️ `run_id` 在这里**只认盘上真值**：构造时 `__init__` 会 seed+1（那是
        Start「开新局」的语义），load 是「读已有局」，无会话文件时必须是 0
        （未知），否则重连路径会凭空多出一局，和真正的首次 Start 撞 key。
        """
        obj = cls(session_path=session_path)
        obj.run_id = 0
        try:
            with open(obj.session_path, "r", encoding="utf-8") as f:
                s = json.load(f)
            obj.started = bool(s.get("started"))
            obj.run_id = int(s.get("run_id") or 0)
            obj.cur_pos = s.get("cur_pos", 0)
            obj.path = s.get("path", [0])
            obj.walked = s.get("walked", {"0": True})
            obj.map_json = s.get("map_json")
            obj.grid_json = s.get("grid_json")
            obj.moves = int(s.get("moves") or 0)
            obj.floor_idx = int(s.get("floor_idx") or 0)
            obj.run_loot = dict(s.get("run_loot") or {})
            obj.settle_snap = s.get("settle_snap")
            obj.clear_show = [tuple(x) for x in (s.get("clear_show") or [])
                              if isinstance(x, (list, tuple)) and len(x) == 2]
            obj.events = dict(s.get("events") or {})
        except Exception:
            pass
        return obj

    @staticmethod
    def clear_session(session_path=None):
        try:
            os.remove(session_path or SESSION_PATH)
        except OSError:
            pass

    # ---- epOp 维护 ----
    def _op(self, position):
        return {
            "curPostion": position,
            "state": "ExplorationCurGridState_Secleted",
            "path": list(self.path),
            "epFloorWalked": dict(self.walked),
        }

    @staticmethod
    def _grid_type_of(ep_grid):
        """按 epGrid 内容推断 epMap.data 的格子类型值。
        占位经验值: monster 格=3, evt 格=8, store 格=7, item 格=6。"""
        if ep_grid.get("monster"):
            return 3
        if ep_grid.get("evt"):
            return 8
        if ep_grid.get("store"):
            return 7
        if ep_grid.get("item"):
            return 6
        return 3

    # ---- 楼层 / 结算派生（30307 / 30309 / 30319）----
    def dungeon_id(self):
        """当前探索关卡 id（= sector_stage 主键），来自 Start 注入的 epMap。

        ⚠️ `map_json` **本身就是 epMap**（`_exploration_start` 里取的是
        `detail.epMap`），不是 detail 整体 —— 读成 `map_json["epMap"]` 会恒为 0，
        楼层就永远解析不出来。
        """
        return int((self.map_json or {}).get("dungeonId") or 0)

    def floors(self):
        """本关卡的楼层 exploration id 列表（空列表 = 无配置）。"""
        return exploration_ids(self.dungeon_id())

    def add_loot(self, pairs):
        """累计本局真实发到背包的掉落（结算界面按这个汇总显示）。"""
        for iid, num in (pairs or []):
            try:
                k = str(int(iid))
                n = int(num)
            except (TypeError, ValueError):
                continue
            if n <= 0:
                continue
            self.run_loot[k] = int(self.run_loot.get(k, 0)) + n

    def next_floor(self, target=None):
        """推进到下一层，返回 `{ep_map, ep_op, ep_next, floor_id}`；无法推进返回 None。

        楼层来源是**真配置**：`sector_stage[dungeonId].exploration_list` 就是逐层
        的 exploration id（基线 floorId=280101 / floor=2 与该表逐字吻合）。

        本地替代的部分（已在 BOUNDARIES 标注）：
          - 新一层的**格子布局**沿用上一层 epMap.data（官方地图由服务端随机生成，
            这部分我们没有真值，不假装还原）。只换 floorId / floorIdx，
            并把走位状态（path / epFloorWalked / step）重置。
          - `epNext` 的 key 用「下一层序号」（基线 epNext.data 的 key 是 "1"，
            对应 floorIdx=1，与该推断一致）；到了最后一层就下发空 epNext。
        """
        ids = self.floors()
        if not ids:
            return None
        # target 来自 CS_EXPLORATION_NextFloor.id —— 客户端把 epNext.data 的首个
        # key 原样回传（基线就是 "1"），所以它天然等于目标层序号；越界则回退到
        # 「当前层 +1」，两者都越界说明已经在最后一层。
        try:
            nxt = int(target) if target is not None else -1
        except (TypeError, ValueError):
            nxt = -1
        if not (0 <= nxt < len(ids)) or nxt <= self.floor_idx:
            nxt = self.floor_idx + 1
        if not (0 <= nxt < len(ids)):
            return None

        ep_map = copy.deepcopy(self.map_json or {})
        if not ep_map:
            return None
        ep_map["floorId"] = int(ids[nxt])
        ep_map["floorIdx"] = int(nxt)
        ep_map["floor"] = len(ids)
        # 走位状态按层重置：同一张图上层的 path/walked 不能带进新层，
        # 否则客户端 UpdEpRoomDataByEpOp 会按旧 path 找不存在的房间。
        ep_map.pop("step", None)

        self.floor_idx = int(nxt)
        self.path = [0]
        self.walked = {"0": True}
        self.cur_pos = 0
        self.map_json = ep_map

        ep_next = {}
        if nxt + 1 < len(ids):
            ep_next = {"data": {str(nxt + 1): {"idx": nxt + 1}}}
        return {
            "ep_map": ep_map,
            "ep_op": self._op(0),
            "ep_next": ep_next,
            "floor_id": int(ids[nxt]),
        }

    def remember_settle(self, snap):
        """记住上次结算内容，供 30319 RewardsShow 原样回放。"""
        self.settle_snap = snap

    def select(self, REG, position, monster=None):
        """处理 CS_EXPLORATION_Select(position) -> 响应字节。

        实现思路（状态派生, 非录制回放）:
          服务端不持有官方探索地图(客户端本地 moduleId=400 决定地图内容),
          只维护"已下发状态"。因此本方法**完全从本地会话状态派生**,
          不读取任何录制帧; 格子内容(epGrid)合成默认占位(monster),
          属本地替代, 不声称还原官方探索内容。

        `monster`: 怪物格模板（`feature_restore.monster_template()`）。
        ⚠️ 官服 30305 的 `epGrid.monster[<pos>]` 带完整 `roleGroup/stc/dyc/
        rewards/battleId/grids`（analysis/official_20261114/30305_down_1.json）。
        旧实现只发 `{"monster": {"<pos>": {}}}`，客户端
        `InitBattleData -> __InitMonsterOrNeutralData` 直接
        `pairs(monsterGroup.roleGroup)`，空表会抛 Lua 错；
        `alg` 为空时选芯片界面 `error("rewardChipList.count == 0")`。
        这与 30324 结算时的坑是同一个，模板必须同源。
        """
        from google.protobuf import json_format
        self.cur_pos = position
        if position not in self.path:
            self.path.append(position)
        self.walked[str(position)] = True

        # epGrid: 有官方怪物模板就填模板（coordination 改成当前格），否则空占位。
        cell = copy.deepcopy(monster) if monster else {}
        if cell:
            cell["coordination"] = position
        ep_grid = {"monster": {str(position): cell}}

        # epMap: 优先会话中 Start 注入的 map_json; 否则合成最小 epMap。
        if self.map_json:
            ep_map = copy.deepcopy(self.map_json)
        else:
            ep_map = {"depth": 13, "lineDepth": 0, "data": {}}
        # 关键修复(2026-10-09): 客户端点击 data 里没有的格子(如 131085)时,
        # 必须把该格子补进 data, 否则客户端本地校验失败断连。
        # epMap.step: 官方按「已走步数」递增下发（首次为 0，被 proto3 省略）。
        if self.moves > 0:
            ep_map["step"] = int(self.moves)
        data = ep_map.setdefault("data", {})
        if str(position) not in data:
            gtype = self._grid_type_of(ep_grid)
            data[str(position)] = gtype
            print("[*] epMap.data 补格 position=%s type=%s" %
                  (position, gtype))

        body = {"syncUpdateDiff": {
            "flag": {"7": True},
            "exploration": {
                "epMap": ep_map,
                "epOp": self._op(position),
                "epGrid": ep_grid,
            },
        }}
        self.moves += 1
        cls = REG.msg_class("proto_csmsg.SC_EXPLORATION_Select")
        if cls is None:
            return None, "no proto for SC_EXPLORATION_Select"
        msg = cls()
        try:
            json_format.ParseDict(body, msg, ignore_unknown_fields=True)
        except Exception as e:
            return None, "ParseDict: %s" % e
        return msg.SerializeToString(), None


# ---------------------------------------------------------------- 楼层 / 结算派生
#
# 这一节是 30307(NextFloor) / 30309(Settle) / 30317(SettleFloor) / 30319(RewardsShow)
# 的数据来源。全部走 `config_tables`（官方静态配置），不编造数值。
#
# 唯一一条链：`epMap.dungeonId` = **sector_stage 的主键**（实测 330021101 在表里），
# 于是
#     sector_stage[330021101].exploration_list = [280101, 280102]   ← 逐层 exploration id
#     exploration[280101].chip_pool            = [260101, 260102, ...]
#     sector_stage[...].first_reward_ids/nums  = 首通奖励
# 基线 30302 的 `floorId=280101` / `floor=2` 与这份配置逐字吻合，
# 说明这不是猜的对应关系（见 analysis/official_20261114 与 state/sections.json）。


def _cfg():
    """延迟导入：config_tables 只在真正要折算时加载（自检可注入假表）。"""
    import config_tables
    return config_tables


def stage_row(stage_id):
    """sector_stage[stageId]；取不到返回 {}（不抛异常，调用方按"无配置"处理）。"""
    sid = int(stage_id or 0)
    if sid <= 0:
        return {}
    try:
        row = (_cfg().get("sector_stage") or {}).get(str(sid))
    except Exception:
        return {}
    return row if isinstance(row, dict) else {}


def exploration_ids(stage_id):
    """该关卡的逐层 exploration id（sector_stage.exploration_list 顺序即楼层顺序）。"""
    row = stage_row(stage_id)
    out = []
    for v in (row.get("exploration_list") or []):
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def valid_pairs(pairs):
    """过滤掉 item 表里不存在的道具 id。

    ⚠️ 不是洁癖：客户端 `ExplorationResultCtrl:_RewardSplit -> AddItemFunc`
    对未知 id 直接 `error("can't get itemCfg with id ...")`，一条脏 id 就能让
    结算界面抛 Lua 错、整页空白。旧实现把 `exploration.chip_pool` 的**池 id**
    （1011 等）当奖励下发，而 item 表里没有 1011 —— 这条路径本身就是错的。
    宁可少显示一条，也不能发不存在的 id。
    """
    if not pairs:
        return []
    try:
        items = _cfg().get("item") or {}
    except Exception:
        return []
    out = []
    for pair in pairs:
        try:
            iid, num = int(pair[0]), int(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        if iid <= 0 or num <= 0:
            continue
        if str(iid) not in items and iid not in items:
            print("[!] 探索结算：跳过 item 表里不存在的 id=%s（客户端会报 Lua 错）" % iid)
            continue
        out.append((iid, num))
    return out


def first_clear_pairs(stage_id):
    """首通奖励真值（sector_stage.first_reward_ids / first_reward_nums）。"""
    row = stage_row(stage_id)
    ids = row.get("first_reward_ids") or []
    nums = row.get("first_reward_nums") or []
    pairs = []
    for i, iid in enumerate(ids):
        try:
            num = int(nums[i]) if i < len(nums) else 0
        except (TypeError, ValueError):
            num = 0
        pairs.append((iid, num))
    return valid_pairs(pairs)
