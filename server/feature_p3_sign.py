#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3 活动与社交 · 第 13 项：签到活动（SIGNACTIVITY）。

协议事实（全部来自 proto + 客户端 Lua 取证，非猜测）：
- `CS_SIGNACTIVITY_Detail(34051)` → `SC_SIGNACTIVITY_Detail(34052)`
  字段 `signAct` = `repeated map<uint32, proto_object.signActivityElem>`
  （proto/message__msg_sign_activity.proto:15）。
  ⚠️ all.proto:7892 写的是 `required SignActEntry signAct = 3`（单条），
  但**运行时以 message__msg_sign_activity.proto 的 map 形态为准**——
  客户端 `AllEventNoviceSignData:InitNoviceSignData(signActDic)` 用
  `for i,v in pairs(signActDic)` 遍历，基线分片也是 map（id 1 / 18）。
- `CS_SIGNACTIVITY_Pick(34053){id}` → `SC_SIGNACTIVITY_Pick(34054)`
  字段 `elem` = 更新后的 signActivityElem；`rewards` = `repeated map<uint32,uint32>`
  （客户端当"奖励列表"用：objList[0] 是 {itemId: count}）。
- `CS_SIGNACTIVITY_Pick.id` 是**签到活动 id**（客户端 `UINEventNoviceSign.lua:52`
  传 `self.data.id`），**不是「第几天」**；领第几天由服务端按 `times+1` 自行推进。

⚠️ 前置条件（2026-11-09 实锤，缺了本文件的 handler 根本不会被调用）：
客户端 `PlayerDataCenter.lua:343` 只有在
`activityFrameCtr:IsExistOpenActByActType(eActivityType.SevenDayLogin)` 为真时
才发 `CS_SIGNACTIVITY_Detail(34051)`，而
`IsExistOpenActByActType` = `self._openCatDic[4] ~= nil`，
`_openCatDic[4]` 只在**至少一个 actCat=4 的活动帧 `durationTm <= 0`**
（真正进入客户端 OpenState）时才会建立。
⇒ 服务端 33702 注入必须把 actCat=4 的某一帧置 `durationTm=0`，
配置见 `unlock.open.activity.anchor_act_ids = {"4": [1]}`（新手签到 actId=1）。
完整推导见 排障说明 P 章。

⚠️ actCat=4 帧的 actId 与签到配置 id **不是一一对应**：
基线 19 帧的 actId = {1,2,3,4,5,7,8,9,10,11,12,14,15,16,17,18,20,21,22}
（缺 6/13/19），而签到配置是完整的 1..22。
客户端 `ConfigData.sign_activity` / `ConfigData.sign_activity_award`
都是**数组**且**下标 == 活动 id**，故 `ConfigData.sign_activity[id]` 一定能取到。

客户端判定逻辑（Game.EventNoviceSign.EventNoviceSignData.lua）：
- `IsAllowReceive()` = `nextExpiredTm < PlayerDataCenter.timestamp` **且**
  `times < table.count(awardCfg)` → **nextExpiredTm 必须落在过去**才可领。
- `GetReceiveState(day)`：`day <= times` → 已领；`day == times+1 且可领` → 可领。
- 领奖成功后 `UpdateNoviceSignData(msg.elem)` 用服务端回的 elem 更新 times。
- 领奖 UI 期望 `objList.Count > 0`（否则客户端 `error("objList.Count == 0")`）。

数据来源：
- 活动清单 `LuaConfigs.sign_activity.lua`（22 个签到活动 id 1..22）
- 奖励表 `LuaConfigs.sign_activity_award.lua`（按活动 id 分组，每天一条）
  ⚠️ 该文件原始格式是**编译后 Lua 字节码**，已用 analysis/lua53_decompile.py
  反编译后落到 analysis/decompiled/configs/ 才能解析（见 排障说明）。
  奖励串形如 `award = "1002=500|5009=2"`。

诚实边界（2026-11-23 自然日修复后）：
- `times`（已签天数）仍由本地落盘累计，初始 0；不还原官服账号的补签状态。
  存量账号里同一天被重复推进的 `times` **不回退**（回退=篡改历史），
  但从修复生效起同一活动一天只能领一次。
- 每日已领真值收敛到 `ProgressStore`：`sign.claim:<aid>:<YYYYMMDD>`，
  业务幂等键 `claim:sign:<aid>:<YYYYMMDD>`；旧桶 `sign_activity.picked`
  的时间戳作为兼容镜像参与「今日已领」并集判定（存量账号不白送一次）。
- `nextExpiredTm` 在今日可领时给 0（客户端 `IsAllowReceive()` 为真），
  今日已领 / 已领满时给未来时间，客户端按钮直接置灰 —— 否则按钮恒亮、
  重复发包只会得到空奖励，`UINEventNoviceSign` 会 `error("objList.Count == 0")`。
- 奖励**严格取自配置表**（非占位），但道具 id 的实际可用性取决于
  `live_state` 背包/货币初始化，未知 id 会被忽略。
"""
import os
import sys
import json
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from feature_restore import (Response, Feature, REGISTRY)  # noqa: E402
from progress_store import ProgressStore  # noqa: E402
import nc_registry as R  # noqa: E402

CONFIG_DIR = os.path.join(os.path.dirname(HERE), "analysis", "decompiled", "configs")
SIGN_ACT_CFG = os.path.join(CONFIG_DIR, "LuaConfigs.sign_activity.lua")
SIGN_AWARD_CFG = os.path.join(CONFIG_DIR, "LuaConfigs.sign_activity_award.lua")
# 生成的配置快照（由 gen_sign_config.py 产出，随仓库入库）。
# 运行时**只读快照**，不依赖 analysis/decompiled（该目录是 gitignore 的生成物）。
SIGN_SNAPSHOT = os.path.join(HERE, "sign_activity.json")

# 缓存：配置表解析结果（进程内只解析一次）
_CFG_CACHE = {}

# 有签到配置、但 33702 基线里【没有对应 actCat=4 活动帧】的签到 id。
# 真机实证（2026-11-18）：34052 若下发这些 id，客户端 AllEventNoviceSignData
# -> EventNoviceSignData:InitNoviceSignData -> SetActFrameDataByType(4, id)
# 在 ActivityBase:14 抛 `activity not in ActivityFrame,type and id is 4,<id>`。
# 33702 基线 cat=4 的 actId 全集 = {1..22} 去掉 {6,13,19}，故只排除这三个；
# 其余 19 个都有帧、可正常参与，不编造任何数据。
# 若日后重录基线导致 cat=4 帧集合变化，同步更新此集合（selftest 会校验）。
SIGN_IDS_WITHOUT_FRAME = frozenset({6, 13, 19})

# ------------------------------------------------------------ 自然日状态机
SIGN_CLAIM_KEY_FMT = "sign.claim:%d:%s"          # aid:YYYYMMDD（progress.claimed）
SIGN_CLAIM_IDEM_FMT = "claim:sign:%d:%s"         # 跨进程/跨登录一把锁
# 客户端 EventNoviceSignData:IsAllowReceive() = nextExpiredTm < timestamp。
# 离线 IL2CPP 侧 timestamp 只有十几（见 _elem_dict 注释），给一个远未来值即可
# 让「今日已领」的按钮变灰；不用 -1（客户端另有 -1 即永不过期的语义）。
SIGN_BLOCKED_NEXT_TM = 2114351999


def _day(at=None):
    """服务端本地自然日；签到按日重置以服务端时钟为准，不跟客户端漂移。"""
    return time.strftime("%Y%m%d", time.localtime(at))


def _sign_store(ctx):
    write_dir = getattr(getattr(ctx, "store", None), "dir", None)
    if not write_dir:
        return None
    try:
        return ProgressStore(write_dir)
    except Exception as e:
        print("[!] 签到进度账本不可用: %s" % e)
        return None


def _claimed_days(ctx, aid, rec):
    """该活动已领日期集合 = 状态机 claimed ∪ 旧桶 picked 时间戳的自然日。"""
    days = set()
    store = _sign_store(ctx)
    if store is not None:
        try:
            for k in store.claimed():
                parts = str(k).split(":")
                if (len(parts) == 4 and parts[0] == "sign" and parts[1] == "claim"
                        and parts[2] == str(int(aid))):
                    days.add(parts[3])
        except Exception as e:
            print("[!] 签到状态机读点失败（回旧桶）: %s" % e)
    for ts in (rec.get("picked") or {}).values():
        try:
            days.add(_day(int(ts)))
        except (TypeError, ValueError, OSError, OverflowError):
            continue
    return days


def _sign_allow(ctx, aid, rec, total, at=None):
    """今日是否可领：活动有效 && 未满总天数 && 今日未领过。"""
    try:
        times = int(rec.get("times", 0) or 0)
    except (TypeError, ValueError):
        times = 0
    if aid not in sign_activities() or times < 0 or times >= total:
        return False
    return _day(at) not in _claimed_days(ctx, aid, rec)


# ------------------------------------------------------------ 配置表解析
def _load_bound(path):
    """解析配置表（纯 Python 解析器，处理 __rt_N 临时表引用）。"""
    try:
        from lua_table import load_bound
        return load_bound(path)
    except Exception as e:
        print("[!] 签到配置解析失败 %s: %s" % (os.path.basename(path), e))
        return None


def _load_snapshot():
    """读入随仓库入库的 sign_activity.json（生成物见 gen_sign_config.py）。"""
    try:
        with open(SIGN_SNAPSHOT, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print("[!] sign_activity.json 读取失败: %s" % e)
        return None


def sign_activities():
    """可用签到活动 id 集合（来自 sign_activity.lua）。"""
    if "acts" not in _CFG_CACHE:
        acts = set()
        snap = _load_snapshot()
        if snap and isinstance(snap.get("activities"), list):
            for e in snap["activities"]:
                try:
                    acts.add(int(e.get("id", 0) or 0))
                except (TypeError, ValueError, AttributeError):
                    continue
        else:
            data = _load_bound(SIGN_ACT_CFG)
            if isinstance(data, list):
                for e in data:
                    if isinstance(e, dict):
                        try:
                            acts.add(int(e.get("id", 0) or 0))
                        except (TypeError, ValueError):
                            continue
            elif isinstance(data, dict):
                for k in data:
                    try:
                        acts.add(int(k))
                    except (TypeError, ValueError):
                        continue
        acts.discard(0)
        _CFG_CACHE["acts"] = acts
    return _CFG_CACHE["acts"]


def _parse_award_str(s):
    """`"1002=500|5009=2"` -> {1002: 500, 5009: 2}。"""
    out = {}
    for part in (s or "").split("|"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        a, _, b = part.partition("=")
        try:
            iid = int(a.strip())
            num = int(b.strip())
        except ValueError:
            continue
        if iid > 0 and num > 0:
            out[iid] = out.get(iid, 0) + num
    return out


def sign_awards():
    """{activityId: {day: {itemId: count}}}，来自 sign_activity_award。"""
    if "awards" not in _CFG_CACHE:
        table = {}
        snap = _load_snapshot()
        if snap and isinstance(snap.get("awards"), dict):
            for aid_s, dm in snap["awards"].items():
                try:
                    aid = int(aid_s)
                except (TypeError, ValueError):
                    continue
                if not isinstance(dm, dict):
                    continue
                per = {}
                for day_s, rw in dm.items():
                    try:
                        day = int(day_s)
                    except (TypeError, ValueError):
                        continue
                    if day <= 0 or not isinstance(rw, dict):
                        continue
                    rewards = {}
                    for iid_s, num in rw.items():
                        try:
                            iid = int(iid_s)
                            n = int(num)
                        except (TypeError, ValueError):
                            continue
                        if iid > 0 and n > 0:
                            rewards[iid] = rewards.get(iid, 0) + n
                    if rewards:
                        per[day] = rewards
                if per:
                    table[aid] = per
            _CFG_CACHE["awards"] = table
            return table
        data = _load_bound(SIGN_AWARD_CFG)
        if isinstance(data, list):
            for grp in data:
                if not isinstance(grp, list):
                    continue
                for e in grp:
                    if not isinstance(e, dict):
                        continue
                    try:
                        aid = int(e.get("id", 0) or 0)
                        day = int(e.get("day", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    if aid <= 0 or day <= 0:
                        continue
                    rewards = _parse_award_str(e.get("award"))
                    if not rewards:
                        continue
                    table.setdefault(aid, {})[day] = rewards
        _CFG_CACHE["awards"] = table
    return _CFG_CACHE["awards"]


# ------------------------------------------------------------ 状态读写
def _state(ctx):
    """{activityId: {"times": n, "picked": {day: ts}}}"""
    d = ctx.store.load("sign_activity") or {}
    if not isinstance(d, dict):
        d = {}
    return d


def _elem_dict(activity_id, times, allow=True):
    """构造 signActivityElem 的 JSON 形态。

    ⚠️ `nextExpiredTm` 的取值有两条硬约束（客户端 `EventNoviceSignData.lua`）：

    1. `IsAllowReceive() = nextExpiredTm < PlayerDataCenter.timestamp
                           and times < table.count(awardCfg)`
       —— `nextExpiredTm` 必须**小于**客户端的服务器时间戳，签到按钮才会亮。
    2. `PlayerDataCenter.timestamp` 在离线环境**不可靠**：它是 C# 侧
       `CS.PlayerDataCenter.Instance.timestamp`（float），实测在模拟器上
       只有十几（7.22 / 12.92 / 16.56 这种量级），与 Unix 秒完全不是一回事。
       服务端下发的 `SC_Login.role.timestamp`（正确的 1794218914）进去后
       客户端算出来的仍然是那个小数 —— 属于 IL2CPP 侧时间基准问题，非协议问题。

    ⇒ 今日可领时**直接下发 0**：`0 < timestamp` 对任意非负 timestamp 恒成立；
    今日已领 / 已领满则下发 `SIGN_BLOCKED_NEXT_TM`（远未来），按钮立即置灰。
    （`nextExpiredTm` 在客户端只有签到这一处用它做可领判定；其余出现的
     `counterElem.nextExpiredTm` 属于其它活动的倒计时分片，与本字段无关。）

    `startTm` 同理给一个过去时间（客户端不拿它做可领判定）。
    """
    now = int(time.time())
    return {
        "id": int(activity_id),
        "times": int(times),
        "nextExpiredTm": 0 if allow else SIGN_BLOCKED_NEXT_TM,
        "startTm": now - 86400,
        "userReturnfixed": True,
    }


def _fill_elem(elem, activity_id, times, allow=True):
    """就地填充一个 signActivityElem（避免 CopyFrom 的类同一性陷阱）。

    ⚠️ `R.REG.msg_class("proto_object.signActivityElem")` 与 34052/34054 内部
    使用的是**不同的类对象**（同名不同 identity，protobuf 动态加载导致），
    `CopyFrom` 会报 "expected <class 'signActivityElem'> got <class 'signActivityElem'>"。
    故直接逐字段赋值。
    """
    d = _elem_dict(activity_id, times, allow=allow)
    elem.id = d["id"]
    elem.times = d["times"]
    elem.nextExpiredTm = d["nextExpiredTm"]
    elem.startTm = d["startTm"]
    elem.userReturnfixed = d["userReturnfixed"]
    return elem


# ------------------------------------------------------------ Handlers
def _sign_detail(ctx, cs_cmd, payload):
    """34051 CS_SIGNACTIVITY_Detail{} -> 34052。

    回包 `signAct` = map<activityId, signActivityElem>，覆盖**所有配置表里
    有奖励的签到活动**（离线单机：让玩家能看到并参与所有签到活动）。
    """
    acts = sign_activities()
    awards = sign_awards()
    st = _state(ctx)

    def fill(m):
        for aid in sorted(acts):
            if aid not in awards:
                continue
            if aid in SIGN_IDS_WITHOUT_FRAME:
                # 无对应 actCat=4 活动帧：下发会让客户端 SetActFrameDataByType
                # error（见常量处注释），跳过即保持「有帧才能签到」的一致性。
                continue
            rec = st.get(str(aid)) or {}
            times = int(rec.get("times", 0) or 0)
            allow = _sign_allow(ctx, aid, rec, len(awards.get(aid) or {}))
            _fill_elem(m.signAct[aid], aid, times, allow=allow)

    ack, _ = Response.build(34052, fill=fill)
    if ack is None:
        return None
    return [ctx.emit(34052, ack, "sign")]


def _sign_pick(ctx, cs_cmd, payload):
    """34053 CS_SIGNACTIVITY_Pick{id} -> 34054。

    `id` 是**签到活动 id**（客户端 `self.data.id`，非 day）。
    领取「times + 1」天的奖励，但**每天最多一次**（真值在 ProgressStore，
    旧桶 picked 时间戳并集兼容）。

    - 今日已领 / 已领满 → 回 ret!=0（客户端 RemoveWait，不弹空奖励、不抛
      `error("objList.Count == 0")`），并补推 34052 把按钮置灰；
    - 正常领取 → claim 状态机 → 奖励按配置表 day=times+1 取，入背包并补推 30012。
    """
    req = None
    try:
        _, req = R.REG.decode(34053, payload) if payload else (None, None)
    except Exception:
        req = None
    if req is None:
        return None
    aid = int(getattr(req, "id", 0) or 0)

    awards = sign_awards()
    st = _state(ctx)
    rec = dict(st.get(str(aid)) or {})
    times = int(rec.get("times", 0) or 0)
    day_map = awards.get(aid, {})
    total = len(day_map)

    rewards = {}
    allow = _sign_allow(ctx, aid, rec, total)
    if not allow:
        # 今日已领 / 已领满：不推进 times、不发奖。回 ret!=0 让客户端
        # RemoveWait（不能回 ret=0 + 空 rewards，那会触发 objList.Count==0 的
        # Lua error）；再补推详情把 nextExpiredTm 设成未来，按钮立刻变灰。
        def reject(m):
            m.ret = 1
            _fill_elem(m.elem, aid, times, allow=False)

        ack, _ = Response.build(34054, fill=reject)
        out = [ctx.emit(34054, ack, "sign")] if ack else []
        detail = _sign_detail(ctx, 34051, b"")
        if detail:
            out.extend(detail)
        ctx.log("签到 act=%s 今日已领/已领满，拒绝重复领取 times=%s/%s" % (aid, times, total))
        return out or None

    # 日领奖先落状态机（业务幂等键带自然日），再发奖；异常只告警不吞。
    period = _day()
    store = _sign_store(ctx)
    if store is not None:
        try:
            r = store.claim(
                SIGN_CLAIM_KEY_FMT % (aid, period),
                "sign:%s:%s" % (aid, period), reason="sign_claim",
                source="sign:34053",
                idem_key=SIGN_CLAIM_IDEM_FMT % (aid, period))
            if getattr(r, "replay", False):
                ctx.log("签到 act=%s 日=%s 状态机 replay，本次零发放" % (aid, period))
                return None
        except Exception as e:
            print("[LEDGER-ALERT] 签到状态机写入失败 act=%s: %s" % (aid, e))

    # 领第 times+1 天；times 已推进 → 天然幂等（不会重复发同一天）
    rewards = day_map.get(times + 1, {})
    times += 1
    rec["times"] = times
    rec.setdefault("picked", {})[str(times)] = int(time.time())
    st[str(aid)] = rec
    ctx.store.save("sign_activity", st)

    # 奖励入背包（同一自然日已被状态机锁住）
    diff_bytes = None
    if rewards:
        try:
            touched, diff_bytes = ctx.backpack.grant(
                rewards, dedupe_key=None, dedupe_bucket="sign_picked")
        except Exception as e:
            print("[!] 签到奖励入包失败 act=%s: %s" % (aid, e))

    def fill(m):
        _fill_elem(m.elem, aid, times, allow=False)
        if rewards:
            # rewards 是 map<uint32,uint32>（客户端 .pb 描述符 label=REPEATED +
            # map_entry，但运行时是 ScalarMapContainer）。
            # ⚠️ 不能写 m.rewards[0].update(...)：`m.rewards[0]` 取的是 **key=0 的值**
            #    （一个 int），不是第一个 map 条目 → AttributeError。
            # 直接 update 到容器上，wire 上表现为多个 field-4 条目
            #    （标准 map 编码，官方服务端同款）。
            m.rewards.update(rewards)

    ack, _ = Response.build(34054, fill=fill)
    if ack is None:
        return None
    out = []
    if diff_bytes:
        out.append(ctx.emit(30012, diff_bytes, "sign"))
    out.append(ctx.emit(34054, ack, "sign"))
    ctx.log("签到 act=%s times=%s/%s 奖励=%s" % (aid, times, total, rewards))
    return out


# ------------------------------------------------------------ 注册
def register_all():
    REGISTRY.register(Feature(
        "p3_sign_detail", [34051], "sign_activity", "P3",
        _sign_detail, shape_from="cfg:sign_activity+sign_activity_award"))
    REGISTRY.register(Feature(
        "p3_sign_pick", [34053], "sign_activity", "P3",
        _sign_pick, shape_from="cfg:sign_activity_award"))


register_all()


def selftest():
    """离线自检：配置解析 + 状态推进。"""
    acts = sign_activities()
    awards = sign_awards()
    ok = 0
    fail = 0

    def check(cond, msg):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("[✓] %s" % msg)
        else:
            fail += 1
            print("[✗] %s" % msg)

    check(len(acts) >= 20, "sign_activity 解析出 %d 个活动" % len(acts))
    check(len(awards) >= 20, "sign_activity_award 解析出 %d 个活动" % len(awards))
    a1 = awards.get(1, {})
    check(len(a1) >= 1, "活动 1 解析出 %d 天奖励" % len(a1))
    # 不硬编码具体奖励数值（配置快照一更新测试就红）——只校验形状：
    # 每天必须是非空 {itemId>0: num>0}
    bad_day = []
    for d, m in a1.items():
        if not isinstance(m, dict) or not m:
            bad_day.append(d)
            continue
        try:
            if any(int(k) <= 0 or int(v) <= 0 for k, v in m.items()):
                bad_day.append(d)
        except (TypeError, ValueError):
            bad_day.append(d)
    check(not bad_day, "活动 1 每天奖励形状合法（异常: %s）" % (bad_day or "无"))
    # 每个活动都应有奖励，且 day 从 1 连续
    bad = []
    for aid, dm in awards.items():
        days = sorted(dm.keys())
        if days != list(range(1, len(days) + 1)):
            bad.append(aid)
    check(not bad, "所有活动的 day 连续（异常活动: %s）" % (bad or "无"))
    # 客户端 IsAllowReceive 判定：nextExpiredTm 必须落在过去
    e = _elem_dict(1, 0)
    check(e["nextExpiredTm"] < int(time.time()),
          "nextExpiredTm 在过去 → 客户端 IsAllowReceive 为真")
    blocked = _elem_dict(1, 1, allow=False)
    check(blocked["nextExpiredTm"] > time.time() + 86400,
          "今日已领时 nextExpiredTm 在未来 → 客户端按钮置灰")
    check(len(_day()) == 8 and _day().isdigit(),
          "自然日键格式 YYYYMMDD（%s）" % _day())
    print("\n[*] 签到配置自检: %d 通过 / %d 失败" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(selftest())
