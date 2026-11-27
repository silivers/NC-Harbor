#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""时间字段修正与 syncUpdateDiff 补丁。

2026-11-13 从 `nc_handlers.py` 拆出（原单文件 1791 行有效、90 天改 43 次）。
方法体逐字搬移未改写；`Dispatcher` 多继承装配，对外接口不变。

⚠️ 不要在这些方法里 import `nc_handlers` —— 会形成循环。
共享常量与工具一律从 `nc_common` 取。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from nc_registry import REG
import hashlib
import json
import os
import open_scope as osc
import time
from nc_common import _activity_visible, _tlog, _tlog_tcp, forever_tm  # noqa: E402
from time_guard import (far_future_tm, get_time_base,                    # noqa: E402
                        load_time_base)


def _cfg_frameid(typ, default=0):
    """按活动 type 从随包 activity 表反查帧 id（如 type18 -> 18001）。"""
    try:
        import config_tables as _ct
        for k, v in (_ct.get("activity") or {}).items():
            if isinstance(v, dict) and int(v.get("type") or 0) == int(typ):
                return int(k)
    except Exception:
        pass
    return default


def _cfg_actid(typ, default, require=()):
    """配置驱动的活动 actId：优先取本地 activity 表真实 activity_id，查不到回退 default。

    避免在活动玩法数据注入里硬编码魔法数字；配置缺失时维持原状（零回归）。

    ``require``：要求该实例的**帧 id** 在这些表里有行（见
    ``config_adapter.activity_actid_for_type``）。同一 type 有多个历史实例时，
    必须挑配置完备的那一帧 —— 挑到残缺帧，客户端会在
    ``CheckTaskBpCanGetReward`` 里 `error("cant get activity_general_quest_bp config!!")`，
    整个 `InitAnniversary23Data` 后续步骤全部不执行。
    """
    try:
        import config_adapter as _ca
        return _ca.activity_actid_for_type(typ, default, require_tables=require)
    except Exception:
        return default


# --------------------------------------------------------------------------- #
# 时间/活动补丁（2026-11-14 F2 拆分）
#   拆分前：refresh_time_patch 单函数 362 行 / CC 71（全项目最高）。
#   纪律：RE 注释整段随逻辑迁移；新增命令只加 _patch_* 函数 + 在 _TIME_PATCHERS
#         登记，不要再往门面里堆分支。
# --------------------------------------------------------------------------- #


def refresh_time_patch(sc_cmd, data, cfg=None):
    """把下行消息里会「过期」或「与协议/存档不一致」的字段现场修正。

    对外契约（2026-11-14 F2 拆分后不变）：返回补丁后的字节；``None`` 表示
    「不改，沿用原字节」。``read_handlers`` / ``TimePatchMixin._apply_patches``
    / 多个检查项都直接调本函数，故这里**只做按 cmd 分派**，不含补丁逻辑。

    修正项（均来自 2026-10-07 真机复测 + logcat + Lua 源码定位）：
      10002        SC_Login                    role.timestamp -> 当前时间
      33702        SC_ACTIVITY_Detail          时间窗 / cond / durationTm 修正
      33742/33745  ConcreteInfos              剥离周问答 + 注入活动玩法数据
      33707        SC_ACTIVITY_Wechat_Detail  回空（旧 token 校验失败会沉默断连）
      33322        SC_COUNTER_Detail          周挑战 counter(8) nextExpiredTm 未来化（UX-16）

    ⚠️ 2026-11-19：30702 的 batchSize 已从本层移除。它属于**构造责任**（分页数
    取决于真实有多少页数据），不是「事后修正一个过期值」。错放在这里时被硬编码
    成 0 页，直接导致装备页整页空白（客户端声明几页就等几帧）。现在改由
    ``TimePatchMixin._patch_ath_blobs`` 在构造期按 30728 分片真实帧数决定。

    cfg: 透传 config.json 的 unlock 段，用于 all_activities / open 开关。
         ⚠️ 2026-11-10：cfg=None 曾直接 AttributeError 被上层 try/except 吞掉 →
         整条 33702 静默裸发（活动全回 2024 时间窗）。这里统一兜底成 {}，
         open_scope 会回落到 legacy 开关语义。
    """
    if cfg is None:
        cfg = {}
    fn = _TIME_PATCHERS.get(sc_cmd)
    if fn is None:
        return None
    return fn(sc_cmd, data, cfg)


def _patch_login(sc_cmd, data, cfg):
    """10002 SC_Login：role.timestamp -> 当前时间（客户端校时基准）。"""
    try:
        cls = REG.msg_class("proto_csmsg.SC_Login")
        m = cls()
        m.ParseFromString(data)
        m.role.timestamp = int(time.time())
        return m.SerializeToString()
    except Exception:
        return None


def _patch_activity_detail(sc_cmd, data, cfg):
    """33702 SC_ACTIVITY_Detail：活动时间窗 / cond 锁死 / durationTm 修正（RE 注释见下方整段）。"""
    # 【活动时间窗修正 v4 —— 全活动解锁 + 无限持续时间】
    #
    # 崩溃链（2026-10-10 真机两次复现）：
    #   把 786 个活动**全部**置 OpenState，其中多个 actCat=限时任务 的活动同时进入
    #   OpenState → ActivityLimitTaskCtrl:InitActLimitTaskCtrl（单例）第 2 次调用 →
    #   error("Cant support more limit task activity") → 帧处理链中断 → 断连。
    #
    # 安全「全活动解锁」（现由 open_scope 框架统一判定，见 server/open_scope.py）：
    #   基线 786 活动的 actCat 分布（2026-11-08 复核 sections.json['33702']）：
    #     actCat=5  Lotter        495 个，**全部无 ct**
    #     actCat=7  DungeonDouble  47 个，**全部无 ct**
    #     actCat=8  HeroBackOff     1 个，无 ct
    #     其余 actCat=1(78)/10(21)/4(19)... 全部带 ct
    #   ⇒ 无 ct 的不是"后台限时任务"，而是**入口不在活动列表里的活动类型**：
    #     抽卡（actCat=5）从抽卡界面进、双倍掉落（actCat=7）从关卡界面进。
    #     早期版本把 actCat=5/7 当成限时任务类压成 WaitState，副作用是
    #     **所有抽卡池不开放** → UINHomeRight:RefreshFairyBtn 报
    #     "can't get fairyLotteryPoolData"（ltrDataDic 里没有 open 的池）。
    #   - "open"（默认）：带 ct 的活动 + **抽卡池白名单**（unlock.lottery_open_ids）
    #     置 OpenState，时间窗改为**无限**（born/start=0，其余 FOREVER_TM）→
    #     活动列表排开且显示"长期开放"；其余保持 WaitState。
    #     限时任务单例崩溃的真正来源是 actCat=30(ActvtLimitTask)：8 个活动同时
    #     OpenState 会二次调用 ActivityLimitTaskCtrl:InitActLimitTaskCtrl → error。
    #   - "wait"：全部置 WaitState（未开始/敬请期待），最保守。
    #   - "open_all"：连同无 ct 的活动一起开（⚠️ 含 495 个历史抽卡池与
    #     多个限时任务，极易触发上述单例崩溃，仅调试用）。
    #   活动分类来自基线 + 真实配置表（无录制语料依赖）。
    # 开放判定统一走 open_scope：mode(none/whitelist/visible/all) +
    # include/exclude + safety 护栏，抽卡池与活动共用同一套语义。
    # 未配置 unlock.open.<域> 时自动回落旧 activity_mode/lottery_open_ids，
    # 逐条对齐旧行为（见 open_scope._legacy_scope）。
    sc_lottery = osc.resolve("lottery", cfg)
    sc_activity = osc.resolve("activity", cfg)
    # 「永久开放 + 探索>活动 显示」：cfg 是 unlock 段，open.activity 下的
    # permanent_open / danger_cats 决定哪些帧真正进客户端 OpenState。
    _act_cfg = (cfg.get("open") or {}).get("activity") or {}
    permanent_open = bool(_act_cfg.get("permanent_open", False))
    try:
        danger_cats = {int(x) for x in (_act_cfg.get("danger_cats") or ())}
    except (TypeError, ValueError):
        danger_cats = set()
    try:
        cls = REG.msg_class("proto_csmsg.SC_ACTIVITY_Detail")
        m = cls()
        m.ParseFromString(data)
        n_open = n_wait = n_permanent = 0
        ft = forever_tm()          # now+30d：需要客户端叠加 diffTime 的帧用它
        ff = far_future_tm()       # 2037-01-01：无期限（固定值，幂等）
        # —— 皮肤界面「安全锚点」——
        # 真机 2026-11-08：角色资料 > 图灵 > 皮肤 卡死，logcat
        #   SkinController.lua:265 bad argument #1 to 'for iterator'
        #   (table expected, got nil) in GetActFrameDataBySkinCfg
        # 根因：客户端在找不到皮肤关联的开放活动帧后，兜底调用
        #   pairs(GetShowByActType(eActivityType.BattlePass))，**没有判 nil**；
        # 而 _openCatDic[cat] 只有在 __OpenActivitys → __DealCouldShowInfo
        # 时才会建立，旧的 durationTm=ft(>0) 让所有非卡池开放帧首帧都不进
        # __OpenActivitys（见下方注释），于是 actCat=1 恒为 nil。
        # 处置：每类锚点 actCat 选**一个**最新帧强制走正常开放通道
        # (durationTm=0)，只影响 1 帧，不把 78 个 BP 帧全开而触发
        # 78 次 CS_BATTLEPASS_Detail。后续其它类目要兜底只需配 anchor_cats。
        anchor_cats = osc.anchor_cats("activity", cfg)
        anchor_act_map = osc.anchor_act_ids("activity", cfg)
        full_cats = osc.full_open_cats("activity", cfg)
        anchor_ids = set()
        if anchor_cats or anchor_act_map:
            best = {}                     # cat -> (排序键, 帧 key)
            best_by_act = {}              # (cat, actId) -> (排序键, 帧 key)
            for _k, v in m.data.items():
                _cat = int(getattr(v, "actCat", 0))
                if _cat == osc.LOTTERY_CAT:
                    continue
                _act = int(getattr(v, "actId", 0))
                _want_cat = _cat in anchor_cats
                _want_act = _act in anchor_act_map.get(_cat, ())
                if not (_want_cat or _want_act):
                    continue
                _meta = {"actId": _act,
                         "actCat": _cat,
                         "lifeCat": int(getattr(v, "lifeCat", 1)),
                         "has_ct": _activity_visible(v)}
                if not sc_activity.is_open(_act, _meta):
                    continue
                # 帧 id 越大越新；用 v.id，缺失时回落字典 key
                try:
                    _fid = int(getattr(v, "id", 0)) or int(_k)
                except (TypeError, ValueError):
                    _fid = 0
                if _want_cat and (_cat not in best or _fid > best[_cat][0]):
                    best[_cat] = (_fid, _k)
                if _want_act:
                    _kk = (_cat, _act)
                    if _kk not in best_by_act or _fid > best_by_act[_kk][0]:
                        best_by_act[_kk] = (_fid, _k)
            anchor_ids = ({k for _, k in best.values()} |
                          {k for _, k in best_by_act.values()})
            # is_open 会累加 scope.stats，批量预演不要污染逐帧统计
            for _s in (sc_lottery, sc_activity):
                if _s is not None and hasattr(_s, "reset_stats"):
                    _s.reset_stats()
        for _k, v in m.data.items():
            cat = int(getattr(v, "actCat", 0))
            act_id = int(getattr(v, "actId", 0))
            is_lottery = (cat == osc.LOTTERY_CAT)                   # Lotter：入口在抽卡界面
            meta = {"actId": act_id, "actCat": cat,
                    "lifeCat": int(getattr(v, "lifeCat", 1)),
                    "has_ct": _activity_visible(v)}
            scope = sc_lottery if is_lottery else sc_activity
            do_open = scope.is_open(act_id, meta)
            # cond 锁死修复（永久开放核心）：基线 33702 的绝大多数活动帧都携带
            # 未满足的 cond —— 含全部 80 个活动入口帧（actCat=1/4/9/10/…）、78 个
            # BattlePass 帧、以及 8 个抽卡池。客户端 UpdateActivity（ActivityFrameController.lua:70）
            # 对「actState != WaitState 且 cond 未满足(isUnlock=false)」的帧执行
            #   self._lockActDic[id] = true
            # 锁死后该帧既不进 activityStateCollect → 不置 OpenState，也不进
            # _openEnteryDic/_openCatDic。后果分两层：
            #   (a) 活动入口卡片仍经 UINSEActPage 的 `or GetActIsLockByActFrameId`
            #       分支显示，但 GetCouldShowActivity() 恒为 false → 点击走
            #       Jump2DynActivityValidate 直接 return false → 「卡片显示却点不进去」
            #       （无任何新增 CS，与 2026-11-09 真机现象一致）。
            #   (b) 妖精池（actCat=5, pool_type=3）被锁 → ltrDataDic[999] 不创建 →
            #       主界面 RefreshFairyBtn 取 GetFairyLtrPoolDataList()[1] 为 nil →
            #       LUA Error:can't get fairyLotteryPoolData。
            # 离线永久开放下，这些 do_open 的帧本就该无条件开放，故对「服务端判定
            # 要开放(do_open)且带 cond」的帧剥离 cond —— 与官服正在运行的活动
            # cond 已被满足/剔除的形状一致。do_open 为 False 的 WaitState 帧不碰，
            # 保持它们原本的关闭语义。
            # ⚠️ 但 danger_cats 里的类别（进入 OpenState 会崩/盲目发 CS，见
            #   is_permanent 注释与 config.danger_cats）必须【保留 cond】：
            #   剥离 cond 会让它们解除锁死，却又因不在 is_permanent 而 durationTm=ft
            #   （不进 OpenState）→ 既点不进去、也不在活动列表显示（卡片凭空消失）。
            #   保留 cond → 维持 _lockActDic 锁死 → 经 UINSEActPage 的
            #   `or GetActIsLockByActFrameId` 分支仍显示卡片、但点击被
            #   Jump2DynActivityValidate 拒绝（诚实边界：可显不可进）。
            if do_open and v.HasField("cond") and cat not in danger_cats:
                v.ClearField("cond")
            # 抽卡池必须走正常开放通道（durationTm=0），且常驻池需 endTm=-1；
            # 皮肤安全锚点帧同样要 durationTm=0 才会被客户端置 OpenState。
            is_open_ltr = is_lottery and do_open
            is_anchor = (not is_lottery and _k in anchor_ids)
            # full_open_cats：该类别**全部**开放帧都真正 OpenState。
            # ⚠️ 副作用：每帧都会触发客户端 ActivityFrameOpenFunc[cat]，
            #    actCat=4(SevenDayLogin) 会连续弹 N 次签到自动引导，
            #    故默认不开（见 open_scope.full_open_cats）。
            is_full = (not is_lottery and cat in full_cats)
            # permanent_open：所有带客户端入口(ct)的开放帧都真正 OpenState。
            # 判据链（Game.ActivityFrame.ActivityFrameController.lua:46-92）：
            #   durationTm<=0 → activityStateCollect → __DealStateCollect(...,false)
            #   → __OpenActivitys(ids,false) → __DealCouldShowInfo 建立
            #   _openEnteryDic/_openCatDic → IsNeedShowActEntrance() 为真 →
            #   「探索 > 活动」页签显示、UINSEActPage 排出卡片。
            # needCallFunc=false 所以不会触发 ActivityFrameOpenFunc（那些会发
            # CS 且 args.Count==0 时 error 的函数），但 ChangeFunc 是无条件调用的；
            # 因此 danger_cats 里的类别只保留永久时间窗、不进 OpenState。
            is_permanent = bool(permanent_open and do_open and (not is_lottery)
                                and meta["has_ct"] and cat not in danger_cats)
            if do_open:
                # 长期开放：起点置 0（早已开始），终点置 32 位内的未来时间。
                # 抽卡池里 lifeCat!=1 的是常驻池（官服 999 = lifeCat=3，全部 tm=-1）：
                # 这类活动 __SetData 会叠加 diffTime，且必须让 endTime=-1 才能
                # 使 IsLtrPoolLimitTime() 为 false、不进 os.date。按官服形状下发 -1。
                _life = int(getattr(v, "lifeCat", 1))
                no_end = is_open_ltr and _life != 1
                if no_end:
                    end_tm = -1
                else:
                    # __SetData:22-31：endTime = endTm + diffTime（-1 才不加）。
                    #   lifeCat=2(ServerTime) → + createTm.serverTm（实测 1632362400）
                    #   lifeCat=3(RoleTime)   → + createTm.createRelativeTm（1679518800）
                    #   其余（含 4/5 未入枚举）→ diffTime=0
                    # 直接发 2036 的绝对时刻，叠加后 3.79e9 > 2^31-1 ⇒ os.date 必崩。
                    # 所以这两档按基数**补偿**（endTm = 目标时刻 - diffTime），让客户端
                    # 算出来的 endTime 恰好落在 2036-12-31 23:59:59。
                    _tb = get_time_base()
                    _diff = 0
                    if _life == 2:
                        _diff = int(_tb.get("serverTm") or 0)
                    elif _life == 3:
                        _diff = int(_tb.get("createRelativeTm") or 0)
                    if _life in (2, 3) and _diff <= 0:
                        # 基数未知（检查项 / 未登录直调路径）：回落官服「无结束」
                        # 形状 endTm=-1。宁可这几帧显示成无限期，也不冒白屏风险。
                        end_tm = -1
                    else:
                        end_tm = ff - _diff
                # bornTm=0：状态机 __CalculateActivityState 用 GetActivityBornTime()
                # 判 OpenState，0 = 「早已开始」⇒ 永远在期。
                v.tm.bornTm = 0
                # startTm **只做显示**（UICarnivalMemoryAlbums 等会渲染
                # 「开始时间 → 结束时间」区间），状态机不看它 ⇒ 保留基线原值，
                # 即官方的「开始日期」（时间窗 = 开始日期 → 2036 年底）。
                # 原值 -1/缺失给 0，避免渲染成 1969/12/31。
                try:
                    _orig_start = int(getattr(v.tm, "startTm", 0) or 0)
                except (TypeError, ValueError):
                    _orig_start = 0
                v.tm.startTm = _orig_start if _orig_start > 0 else 0
                v.tm.endTm = end_tm
                v.tm.rewardStartTm = 0
                v.tm.rewardEndTm = end_tm
                v.tm.destoryTm = end_tm
                # ⚠️ durationTm 不能设 FOREVER：客户端
                #   ActivityFrameController:UpdateActivity 里
                #     elseif not (actInfo:GetDurationTmForFrameCtrl() > 0) then
                #   只有 duration<=0 的活动才会进入 activityStateCollect →
                #   __OpenActivitys → 真正置 OpenState。duration>0 会被当成
                #   "可重置循环活动"，状态改由 TryResetActivityFinishTimeByFrameId
                #   单独特判，首帧不会自动开。
                #   抽卡池必须走正常通道（duration=0），否则
                #   LotteryPoolData:IsLtrPoolOpen 的 GetCouldShowActivity 恒为假。
                v.tm.durationTm = 0 if (is_open_ltr or is_anchor or is_full
                                        or is_permanent) else ft
                n_open += 1
                n_permanent += int(is_permanent)
            else:
                v.tm.bornTm = 2000000000          # 未来 → WaitState（未开始）
                v.tm.startTm = -1
                v.tm.endTm = -1
                v.tm.rewardStartTm = -1
                v.tm.rewardEndTm = -1
                v.tm.destoryTm = -1
                # durationTm（field 7）原先漏设：proto3 未设置的标量在 Lua 侧是 nil，
                # ActivityFrameData.lua:42 对它做算术 → "attempt to perform arithmetic
                # on a nil value (local 'diffTime')"（2026-10-12 真机 logcat 实测）。
                v.tm.durationTm = -1
                n_wait += 1
        if n_open + n_wait == 0:
            return None
        if permanent_open:
            print(f"[*] 活动永久开放: {n_permanent} 帧 durationTm=0 -> "
                  f"OpenState（开放 {n_open} / 等待 {n_wait}，"
                  f"护栏 actCat={sorted(danger_cats)}）")
        return m.SerializeToString()
    except Exception:
        # 【2026-11-10】静默吞异常会让裸基线直接上线（活动全回 2024 时间窗），
        # 必须显形 —— 排查「51307B 未打补丁」时加。
        import traceback as _tb2
        print(f"[!] refresh_time_patch(33702) 异常（返回未补丁原始字节!）:")
        _tb2.print_exc()
        return None


_GENERAL_TASK_WINDOW = 24 * 3600      # 24h：日内刷新语义，且必定小于活动 endTm(now+30d)


def _inject_general_tasks(m, cfg):
    """33742 预置 ``activityGeneralTasks{帧id: {nextRefreshTime}}``，返回注入帧数。

    【2026-11-16 真机 —— 修 33001/40001 的 "time is error"】

    崩溃链（logcat 11:07:16，栈 ActivityAnniversary23Data:__InitDailyTaskData →
    ActDailyTaskData:RegisterActDailyRefresh）::

        actFrameCtrl:GetActDailyTaskData(40001)   -- 33742 从未下发 → nil
          → 模块自己 ActDailyTaskData.New() + InitActDailyTask(40001)
          → RegisterActDailyRefresh → GetActDailyExpireTime()
              _expireTime == 0 → 回落 _cfg.task_time = **配置表历史值**（2023 年）
          → ActivityFrameController:AddActivityDataUpdateTimeListen(40001, 2023, fn)
              if time <= PlayerDataCenter.timestamp then
                error(" time is error , frameId is:" .. frameId)

    ``task_time`` 来自客户端本地表（``activity_general_daily_task``），服务端**改不了**，
    所以唯一解法是让 ``GetActDailyTaskData`` 别再返回 nil：把数据在 33742 里下发，
    ``InitAllActDailyTaskData`` 走 ``AddActDailyTaskData`` 建好后，模块直接取到，
    ``SetActDailyExpireTime`` 已是未来 → 不再回落到 2023。

    同一条数据缺失还带崩两处（都在 Anniversary23 初始化里）：
      * ``CheckTaskBpCanGetReward`` → ``activity_general_quest_bp[40001]`` 无行
        （该表只有 40002）→ `error("cant get activity_general_quest_bp config!!")`
        → 修法见 ``_cfg_actid(40, ..., require=...)``：改注入配置完备的 actId=2。
      * ``ActivityHeroGrow.lua:535`` → ``_dailyTaskFullRewardDic`` nil。
        那一处读的是 ``activity_general_daily_task`` 配置，无需下发（见 33702 分支）。

    覆盖范围：``activity_general_daily_task`` 的**全部**帧 id（17 行）。多发无害 ——
    帧没开放时客户端 ``RegisterActDailyRefresh`` 在 ``frameData == nil`` 处就 return，
    但模块先建数据再取的那条路（``__InitDailyTaskData``）任何帧都要有数据。
    """
    _act_cfg = (cfg.get("open") or {}).get("activity") or {}
    if not _act_cfg.get("general_tasks", True):
        return 0
    try:
        import config_adapter as _ca
        from time_guard import safe_end_tm
        rows = _ca.proto_view("activity_general_daily_task") or {}
    except Exception:
        return 0
    if not isinstance(rows, (dict, list)) or not rows:
        return 0
    keys = rows.keys() if isinstance(rows, dict) else [r.get("id") for r in rows]
    now = int(time.time())
    # 上界：注册刷新的时刻必须严格小于活动结束时间，否则
    # ``RegisterActDailyRefresh`` 第一行就 return（不报错，但日常任务永不刷新）。
    # 开放帧的 endTm 分档：FixedTime(lifeCat=1) = FAR_FUTURE_TM(2036-12-31 23:59:59)、
    # lifeCat=2/3 = FAR_FUTURE_TM − diffTime（客户端叠加后同样落在 2036 年底）、
    # 抽卡常驻池/基数未知 = -1。日常任务的 17 行**全是 lifeCat=1**（2026-11-21 逐行核对），
    # 只这一档参与本判据，因此这里仍按最严的 now+30d 收口 —— 刷新时刻本来就在
    # 24h 量级，取更宽松的上界没有收益。
    upper = safe_end_tm(now) - 1
    when = min(now + _GENERAL_TASK_WINDOW, upper)
    if when <= now:
        return 0
    n = 0
    bucket = m.activityGeneralTasks.task
    for key in keys:
        try:
            fid = int(key)
        except (TypeError, ValueError):
            continue
        # 已有官方数据（抓包带了下发）就不动，只补缺失的。
        if fid in bucket and bucket[fid].nextRefreshTime > now:
            continue
        bucket[fid].nextRefreshTime = when
        n += 1
    return n


def _build_activity_answer():
    """构造一个「当前有效期次」的最小 activityAnswer 子消息对象。

    2026-11-24 纠错：此前无条件剥离 activityAnswer 是为了修 order 144
    （end_time 2023-04-03）触发的 ``error(" time is error , frameId is:27006")``。
    逐行核对解包 Lua 后确认：崩溃判定是
    ``ActivityFrameController:AddActivityDataUpdateTimeListen`` 里的
    ``if time <= PlayerDataCenter.timestamp then error(...)``，而
    ``time = ConfigData.activity_answer_problem[actId][order].end_time + 1``
    —— 即**输入取决于下发的 order**，换一个未过期的 order 就不进崩溃分支。
    解包配表确有 order 151（end 2026-11-30，真机客户端自带），故改为按
    ``activity_answer.current_period()`` 动态重建，页面可显示且不会崩。

    只填 actId/order 两个字段：choice/rewardGot/opProblemId 留空（客户端
    ``InitEventWeeklyQADataByMsg`` 对三者都是 ipairs 空迭代，安全）。答题真值
    已在 write/activity_answer.json，提交走 35230、领奖走 35232，与本帧无关；
    这里不回显进度是刻意的最小化，避免把账号目录依赖带进纯函数层。

    :return: ``(actId, order)`` 二元组；无可用期次 / 依赖异常时返回 None（调用方维持剥离）。
    """
    try:
        import activity_answer as AA
        period = AA.current_period()
        if not period:
            return None
        return int(period["act_id"]), int(period["order"])
    except Exception as e:
        print("[!] 解析答题当前期次失败（维持剥离）: %s" % e)
        return None


def _patch_activity_concrete(sc_cmd, data, cfg):
    """33742/33745：重建/剥离周问答 activityAnswer + 注入活动玩法数据（RE 注释见下方整段）。"""
    # 【剥离周问答 activityAnswer —— 修 "time is error, frameId is:27006"】
    #
    # 崩溃链（2026-11-08 真机 logcat）：
    #   EventWeeklyQAController:InitWeeklyQA(msg)
    #     → data.endTm = ConfigData.activity_answer_problem[6][144].end_time
    #     → HasQADataExpiredTm() 为真 → AddActivityDataUpdateTimeListen(
    #         actFrameId, endTm + 1, ReqWeeklyQAData)
    #     → ActivityFrameController:AddActivityDataUpdateTimeListen 内
    #         if time <= PlayerDataCenter.timestamp then
    #           error(" time is error , frameId is:" .. frameId)
    #   activity_answer_problem[6][144] 是 2024 年的限时周问答（end_time 早于
    #   服务器当前时间），且 **end_time 来自客户端配置表**，服务端无法改写，
    #   只能让客户端压根不初始化这个活动数据。
    #   error() 未包 pcall → 该帧后续字段（activityRookieStar / interact /
    #   activityHeroDivergent / activityExploreFund / activityGeneralNormal /
    #   activityReturnNewSystem ...）全部不再处理。
    # 处置：清空 activityAnswer 字段，其余字段原样下发。离线不提供限时周问答。
    #
    # 【2026-11-10 注入活动玩法数据 —— 修「活动卡片点进去崩溃」】
    # 崩溃链（真机 logcat 2026-11-10 两次）：点活动卡片 → Jump2DynActivity →
    #   DealOpenAct → ActivityCardSetCtrl:OpenActCardSetUI →
    #   GetOneActCardSetData() → self._dataDic 空 → CardSetData.lua:13
    #   CreatCardDataSetByAct(nil) → "attempt to call a string value" → SIGSEGV。
    # 根因：客户端数据源是 SC_ACTIVITY_Detail(33702) 同 package 的
    #   SC_ACTIVITY_ConcreteInfos(33742) —— ActivityFrameNetworkCtrl 用它初始化
    #   各玩法模块（field 36 ActivityCards→CardSetCtrl._dataDic、26→Carnival23、
    #   33→Anniversary23、37→BlackHole）。而基线 sections.json['33742'] 里这 4 个
    #   字段全部缺失（2024 抓包时该账号未参与对应活动，官方不下发）→ 玩法
    #   _dataDic 恒空。33702 只给活动帧（卡片能显示），不给玩法数据（点击必崩）。
    # 注入最小合法数据（客户端源码逐字段核对）：
    #   ActivityCard.elem{actId, bp{level=1}} —— UpdateCardSetData 对空 storage /
    #   rankPassData 均安全；bp 必须（GetCsBpLevel 读 bpMsg.level）。
    #   activityAnniv/activityCarnival2023/activityBlackHole 是单 elem，只注入
    #   {actId=N}；InitXxxData 读 ConfigData 表已有 nil 检查（actId 在
    #   activity_card_main 1-5 / anniversary_main / blackhole_main 1-8 范围内）。
    # actId 对应活动帧：CardSet 36003→3 / 36005→5；Anniv23 40001→1；
    #   Carnival23 33002→2；BlackHole 42003→3。
    fq = ("proto_csmsg.SC_ACTIVITY_ConcreteInfos" if sc_cmd == 33742
          else "proto_csmsg.SC_ACTIVITY_SingleConcreteInfo")
    try:
        cls = REG.msg_class(fq)
        if cls is None:
            return None
        m = cls()
        m.ParseFromString(data)
        changed = False
        # 限时周问答（2026-11-24 纠错）：基线冻结帧带 order 144（2023 年，
        # end_time 已过期）→ 客户端 AddActivityDataUpdateTimeListen 判定
        # time<=timestamp → error(27006) 未包 pcall → 整帧后续字段全崩。
        # 改为按当前有效期次重建最小 activityAnswer（order 未过期，判定为假，
        # 不崩）；拿不到有效 order 时维持剥离（安全降级，退回旧行为）。
        aa_period = _build_activity_answer()
        if aa_period is None:
            if m.HasField("activityAnswer"):
                m.ClearField("activityAnswer")
                changed = True
        else:
            aa = m.activityAnswer
            aa.actId, aa.order = aa_period
            # 基线冻结帧的 choice/opProblemId 属于旧 order 144 的题目（如
            # problemId=31），order 151 的题目是 [95..102,13,18]，留着就是脏
            # 数据（客户端虽有 nil 保护不崩，但不干净）。显式清空，做到最小对象。
            # 答题真值在账号级 activity_answer.json，提交/领奖走 35230/35232，
            # 与本帧无关，这里不回显进度。
            aa.ClearField("choice")
            aa.ClearField("rewardGot")
            aa.opProblemId = 0
            changed = True
        if sc_cmd == 33742:
            # 日常任务数据必须先于各玩法模块初始化下发：客户端按字段顺序处理，
            # InitAllActDailyTaskData 在 activityAnniv/activityCarnival2023 之前。
            _n_gt = _inject_general_tasks(m, cfg)
            if _n_gt:
                changed = True
                print(f"[*] 33742 注入 activityGeneralTasks: {_n_gt} 帧 nextRefreshTime=未来")
            if len(m.ActivityCards) == 0:
                for aid in (3, 5):
                    e = m.ActivityCards.add()
                    e.actId = aid
                    e.bp.level = 1
                    # 【2026-11-10 二次修复】只给 actId+bp 仍是「最小但残缺」数据。
                    # 真机点「委任布战」(fid=36004) 实测报：
                    #   LUA Error: storageMsg.curRoundData is nil, roundId:1 / :2
                    #   UINCardSetMERegularNode.lua:26 attempt to perform arithmetic
                    #     on a nil value (local 'curBattleNum')
                    # 源码判据（analysis/luascripts_dec/）：
                    #   ActivityCardSetData:UpdateCardSetData 遍历 msg.storage 建
                    #     __dataDic[cat]（cat: normal=1 / rank=2 / rewind=3）；
                    #   CardSetData:_UpdRankRound 按 ipairs(_rankRoundDataList) 取
                    #     msg.rankRoundData[k]，缺一条即 error()；
                    #   GetCardSetCurBattleNum 取 storageMsg.dungeonStep，nil 会让
                    #     入口页 curBattleNum+1 崩。
                    # 故补：normal/rank 两条 storage + 1..8 轮 rankRoundData，
                    # 每条 curRoundData 显式 SetInParent（rankData 留空即可，
                    # CardSetRankRoundData:UpdCsRankRoundData 会安全 return）。
                    for cat in (1, 2):
                        st = e.storage.add()
                        st.cat = cat
                        st.round = 1
                        st.point = 0
                        st.dungeonStep = 0
                        st.curRoundData.SetInParent()
                    for rid in range(1, 9):
                        rr = e.rankRoundData[rid]
                        rr.cat = 2
                        rr.round = rid
                        rr.point = 0
                        rr.dungeonStep = 0
                        rr.curRoundData.SetInParent()
                    e.lastRankRoundId = 1
                changed = True
            if not m.HasField("activityAnniv"):
                # type=40（周年23）有两个历史实例：actId=1 → 帧 40001，actId=2 → 帧 40002。
                # 客户端 `CheckTaskBpCanGetReward` 查 `activity_general_quest_bp[帧id]`，
                # 而该表**只有 40002 一行**；`activity_monster_card` / `activity_hard_dungeon`
                # 同样只有 40002。注入 40001 会在每次 Refresh 时
                # `error("cant get activity_general_quest_bp config!!")` 并中断
                # InitAnniversary23Data 的后续步骤（真机 2026-11-16）。
                # 所以按「配置完备」选 actId，而不是按表里第一条。
                m.activityAnniv.actId = _cfg_actid(
                    40, 1, require=("activity_general_quest_bp",
                                    "activity_monster_card",
                                    "activity_hard_dungeon"))
                changed = True
            if not m.HasField("activityCarnival2023"):
                m.activityCarnival2023.actId = _cfg_actid(33, 2)
                changed = True
            if not m.HasField("activityBlackHole"):
                m.activityBlackHole.actId = _cfg_actid(42, 3)
                changed = True
            if not m.HasField("activityLuckyRaffle"):
                # type34「闪耀！绿洲星运速递」：快照只有帧 34001 / actId=1，
                # 配置表 activity_lucky_raffle_main[1] 才有 rank_id/活动名。
                # 之前 33742 不带这一帧 → 控制器 _dataDic 为空 →
                # UIActivityLuckyRaffle:35 读 luckyRaffleData 为 nil 崩。
                # 不用 require_tables：那两张表是 list 且无 id 列，要求帧 id
                # 命中会全 0 并落到错误的 default=3。
                m.activityLuckyRaffle.actId = _cfg_actid(34, 1)
                changed = True
            if not m.HasField("activityTinyGame"):
                # type18「历史活动 / 小游戏合集」：基线 33742 冻结帧没有这一
                # 字段（官服 2022 年下架后不再下发）。但 33702 仍带帧 18001
                # 且时间窗已被本模块未来化 → 卡片可点；ActivityFrameOpenFunc
                # 的 HistoryTinyGame 分支会先 OnActivityOpen(actId) 建数据对象，
                # 而真正让控制器常驻的是 ActivityFrameNetworkCtrl:166 的
                # `if msg.activityTinyGame ~= nil then UpdataSingleActivity`。
                # 缺这一字段 → HistoryTinyGameController.__HTGDataDic 恒空 →
                # JumpManager:1752 的 TryOpenHistoryTinyGame 直接 return false
                # → 玩家点卡片毫无反应（与 33745 单点注入不是一回事：
                # 33745 只在主动拉详情时才发，无法初始化登录态控制器）。
                # 只填有真值来源的最小字段：actId 取 activity 表（配置驱动），
                # nextExpiredTm 用远期哨兵避开 1970 定时回调崩溃；其余进度
                # 字段（dailyTask/active/pickedActiveReward）由后续账号回灌层
                # 按落盘真值叠加，不在这里编造。
                tg = m.activityTinyGame
                tg.actId = _cfg_actid(18, 1)
                tg.nextExpiredTm = far_future_tm()
                changed = True
            # 【P0：历史活动进不去的真正根因】tinyGameCenter.games 为空
            #   ctor HistoryTinyGameData:GenAllHTGPlayer ->
            #   GetTinyGameDataListByActFrameId(18001) 返回空 ->
            #   error("history tiny game activity not has any TinyGames")。
            #   这个 error 没包 pcall，整帧 33742 后续字段全不处理 → 玩家侧
            #   表现为点历史活动无反应 / 登录帧链中断。
            #   真值源：activity_tiny_game_main[1].tiny_game_type = [1,3,2,4]，
            #   帧 id 从 activity 表 type=18 反查（不写死 18001）。
            #   只填实例标识（uid/id/cat/actLongId）；score/highest 一律留 0
            #   —— 单机无官服成绩真值，不编造玩家分数。
            if not m.tinyGameCenter.games:
                try:
                    import config_tables as _ct
                    rows = _ct.get("activity_tiny_game_main") or []
                    if (isinstance(rows, list) and len(rows) == 1
                            and isinstance(rows[0], list)):
                        rows = rows[0]
                    cats = (rows[0].get("tiny_game_type") or []
                            if rows and isinstance(rows[0], dict) else [])
                    fid = _cfg_frameid(18, 0)
                    if not fid:
                        cats = []  # 配置缺失不制造错误实例（fail-open）
                    for cat in cats:
                        c = int(cat)
                        e = m.tinyGameCenter.games[c]
                        # map key 与 Elem.uid 必须一致（客户端 _tinyGameDic 按 key 建）
                        e.uid = c
                        e.id = c
                        e.cat = c
                        e.actLongId = fid
                        e.rewardLv.SetInParent()
                    if cats:
                        changed = True
                except Exception as e:
                    print(f"[!] tinyGameCenter 注入跳过: {e}")
            if changed:
                print(f"[*] 33742 注入活动玩法数据: ActivityCards=3,5 "
                      f"(storage normal/rank + rankRoundData 1..8) "
                      f"anniv={m.activityAnniv.actId or '-'} "
                      f"carnival23={m.activityCarnival2023.actId or '-'} "
                      f"blackhole={m.activityBlackHole.actId or '-'} "
                      f"lucky={m.activityLuckyRaffle.actId or '-'}")
        if not changed:
            return None
        return m.SerializeToString()
    except Exception:
        import traceback as _tb3
        print(f"[!] refresh_time_patch(33742) 异常（返回未补丁原始字节!）:")
        _tb3.print_exc()
        return None


def _patch_counter(sc_cmd, data, cfg):
    """33322 SC_COUNTER_Detail：周挑战刷新 counter 的 nextExpiredTm 未来化（UX-16）。

    真机 2026-11-21（资源页→故障协议详情左下「剩余时间 {0}天{1}:{2}:{3}」）：
      录制基线 ``sections.json['33322']`` 的 counter ``moduleId=8``
      （``CounterModuleWeeklyChallengeFresh``，见 NetworkProto.lua:4824）
      ``nextExpiredTm=1791752400``（2026-10-12，早已过期）。
      客户端链（decompiled 逐行核对）：
        ``AllWeeklyChallengeData:GetCounterElem()`` → ``TimePass:getCounterElemData(8,0)``
        → ``UINStcChallengeInfo:RefreshWeeklyChallenge()`` 把该值赋给 ``netxRefreshTimeStamp``
        → ``SetRemaindTime()`` 见 ``<= PlayerDataCenter.timestamp`` 就 ``return``，
           **不调** ``RefreshRemaindTime()`` ⇒ prefab 模板 ``{0}天{1}:{2}:{3}`` 原样露出。
    修法：只把 ``moduleId==8`` 且 ``0 < nextExpiredTm < now`` 的记录未来化到
    ``FAR_FUTURE_TM``（2036 年底，同活动时间窗口径）。客户端此处**不加 diffTime**
    （``getCounterElemData`` 返回原始值），故直发固定值安全，不会越 32 位。
    其余 88 条 counter 与永久哨兵 ``4294967295``（uint32 max）一律不碰——最小改动。
    官服抓包同字段真值 1795381200（2026-11-23，``official_20261114/10005_down_0.json``）
    仅 2 天有效、过后必然复现占位符，故不采用，改用固定远期。
    """
    try:
        cls = REG.msg_class("proto_csmsg.SC_COUNTER_Detail")
        m = cls()
        m.ParseFromString(data)
        now = int(time.time())
        future = far_future_tm()
        changed = False
        # upb map 不能边遍历边改 → 先取 key 快照（map key 为 int64）。
        entries = m.data.data
        for key in list(entries.keys()):
            e = entries[key]
            tm = int(e.nextExpiredTm)
            if e.moduleId == 8 and 0 < tm < now:
                e.nextExpiredTm = future
                changed = True
        if not changed:
            return None
        return m.SerializeToString()
    except Exception:
        return None


def _patch_wechat(sc_cmd, data, cfg):
    """33707 SC_ACTIVITY_Wechat_Detail：给每个公众号活动 id 回空实例（非裸空帧）。

    2026-11-24 真机取证纠正：此前回完全空的 proto（0B）本意是走「未参与」
    分支避开过期 token 校验，但会崩客户端：

      SC_ACTIVITY_Wechat_Detail(msg)
        -> ActivityFrameController:UpdateWechatActivityElems(msg.data)
        -> self.wechatActivityElems = msg.data            # 空 map
      UIEventWeChat:InitWeChat(id)
        -> self.states = wechatActivityElems[self.actId]  # nil
        -> self.ui.tex_Key.text = self.states.token       # <- Lua Error:
           attempt to index a nil value (field 'states')

    真机 logcat 实证：点「关注后领取」触发上面这条崩溃，页面关不掉、按钮灰、
    卡死。并非「服务端没 handler」，
    而是空帧形状不满足客户端的无保护索引。

    修法：按 ``wechat_activity`` 配表 id（1/2/3）给 data map 各塞一个
    WechatActivityElem 空实例（token 空串 / followed=false / redeemed=false）。
    proto3 默认值不进字节流，但 map entry 存在 ⇒ 客户端按 id 索引拿到有效
    对象、token 读空串，页面正常渲染且不会误判「已领取」。不造假进度，
    也不恢复校验不过的旧 token。
    （历史判断「微信活动与离线单机无关」仍成立——只是空帧形状要满足
    客户端索引，不能因此把 data map 整个省掉。）
    """
    try:
        from google.protobuf import json_format
        cls = REG.msg_class("proto_csmsg.SC_ACTIVITY_Wechat_Detail")
        m = cls()
        ids = (1, 2, 3)  # analysis/decompiled/configs/.../wechat_activity.lua
        payload = {"data": {str(i): {"redeemed": False,
                                     "followed": False,
                                     "token": ""} for i in ids}}
        json_format.ParseDict(payload, m, ignore_unknown_fields=True)
        return m.SerializeToString()
    except Exception as e:
        print(f"[!] 33707 公众号空实例构造失败（回退空帧）: {e}")
        try:
            return REG.msg_class("proto_csmsg.SC_ACTIVITY_Wechat_Detail")().SerializeToString()
        except Exception:
            return None


def _patch_ath(sc_cmd, data, cfg):
    """【已废弃 2026-11-19】30702 batchSize 归构造期，见 _patch_ath_blobs。

    保留函数体仅为兼容可能存在的直接调用；分派表已摘除，正常链路不会走到。
    旧实现把 n_pages 硬编码 0 —— 而 sections 里 30728 实际有 2 帧 400 件装备，
    结果是「有 16KB 装备真值，客户端却被告知没有分页」，装备页整页空白。
    """
    return None


# 分派表：统一签名 (sc_cmd, data, cfg)，未用到的参数由各实现忽略。
_TIME_PATCHERS = {
    10002: _patch_login,
    33702: _patch_activity_detail,
    33742: _patch_activity_concrete,
    33745: _patch_activity_concrete,
    33707: _patch_wechat,
    33322: _patch_counter,
}


# ------------------------------------------------------------ 补丁链

# 字段级追踪开关（默认关）。只在 `tools/ops/patch_layers_report.py` 里打开：
# 每层每 cmd 多解一次 protobuf 并算指纹，热路径上不能常开。
_TRACE_FIELDS = os.environ.get("NC_TRACE_FIELDS") == "1"


def _field_sig(raw, cls):
    """{字段号: (名, 指纹)} —— 只用于「哪几层改了同一个字段」的离线分析。"""
    if cls is None or not raw:
        return {}
    try:
        m = cls()
        m.ParseFromString(raw)
    except Exception:
        return {}
    out = {}
    for f, v in m.ListFields():
        try:
            if hasattr(v, "SerializeToString"):
                blob = v.SerializeToString(deterministic=True)
            else:
                try:
                    blob = repr(list(v)).encode("utf-8", "replace")
                except Exception:
                    blob = repr(v).encode("utf-8", "replace")
        except Exception:
            blob = b"?"
        out[f.number] = (f.name, hashlib.sha1(blob).hexdigest()[:10])
    return out


class TimePatchMixin:
    def _trace_layer(self, sc_cmd, name, before, after):
        """记录某层「有没有真的改字节」—— 只统计，不改行为。

        缺口 3（补丁套补丁）此前是纯黑箱：7 层串行改写同一份字节，没人知道
        30702 被几层动过、哪层常年空转。加了这张表之后：
          * 空转层（n 涨、cmds 一直是空）可以直接摘掉；
          * 同一个 cmd 被 ≥3 层改 = 该 cmd 需要归位到「构造期」一次成型。
        报告入口：``python tools/ops/patch_layers_report.py``。
        """
        try:
            st = getattr(self, "stats", None)
            if not isinstance(st, dict):
                return
            box = st.setdefault("patch_layers", {})
            item = box.setdefault(name, {"n": 0, "changed": 0,
                                         "bytes_in": 0, "bytes_out": 0, "cmds": {}})
            item["n"] += 1
            if after is not None and after is not before and after != before:
                item["changed"] += 1
                item["bytes_in"] += len(before)
                item["bytes_out"] += len(after)
                key = str(sc_cmd)
                item["cmds"][key] = item["cmds"].get(key, 0) + 1
                if _TRACE_FIELDS:
                    try:
                        cls = REG.msg_class_by_cmd(sc_cmd)
                        sa = _field_sig(before, cls)
                        sb = _field_sig(after, cls)
                        fd = item.setdefault("fields", {})
                        for fno in set(sa) | set(sb):
                            if sa.get(fno) == sb.get(fno):
                                continue
                            fname = (sb.get(fno) or sa.get(fno))[0]
                            slot = fd.setdefault("%s:%s" % (key, fno),
                                                 {"field": fname, "layers": []})
                            if name not in slot["layers"]:
                                slot["layers"].append(name)
                    except Exception:
                        pass
        except Exception:
            pass

    def _clear_sync_diff(self, sc_cmd, out):
        """清掉脏 ``syncUpdateDiff``；不需要清或清不动时原样返回。

        为什么要清：离线「全新客户端」上，基线里的增量 diff 会引用不存在的实体
        → ``diffFuncTable[16]=resource`` 返回 false → ``error("can't apply diff")``
        → waitId 超时断连（真机 2026-10-10，diffId=16）。
        为什么要有例外：写类自己构造的 diff（``DIFF_KEEP_CMDS``）和
        「由某层完整重建」的 diff（``live.owns_diff``）不能先抹掉。
        """
        try:
            cls = REG.msg_class_by_cmd(sc_cmd)
            if cls is not None:
                m = cls()
                m.ParseFromString(out)
                if ("syncUpdateDiff" in m.DESCRIPTOR.fields_by_name
                        and m.HasField("syncUpdateDiff")):
                    m.ClearField("syncUpdateDiff")
                    return m.SerializeToString()
        except Exception as e:
            # 清 diff 失败 = 脏 diff 被下发 → 客户端 can't apply diff。
            _tlog_tcp("error", "清理 syncUpdateDiff 失败（脏 diff 可能已下发）",
                      cmd=sc_cmd, stage="clear_diff", error=repr(e)[:200])
        return out

    def _apply_patches(self, sc_cmd, data):
        """串联所有补丁：返回 None 表示不改（沿用原字节）。

        1) refresh_time_patch —— 修正录制里会过期/不一致的字段（时间、分页声明等）
        2) UnlockInjector.patch —— SC_SyncUserData 全解锁注入（P1）
        """
        out = data
        try:
            # 喂入本账号的 diffTime 基数（登录包 createTm，见 time_guard.load_time_base）。
            # lifeCat=2/3 的 endTm 要按它补偿，否则客户端叠加后越 32 位。
            sr = getattr(self, "state_replier", None)
            load_time_base(getattr(sr, "sections", None) if sr is not None else None)
            p = refresh_time_patch(sc_cmd, data, self.unlock_cfg)
            if p is not None:
                out = p
        except Exception as e:
            # 不静默：补丁失败时下行缺刷新时间，客户端按时间窗过滤后就表现为
            # 白屏/空列表（33702、行动记录整页空白都是这一类的历史成因）。
            # 仍继续发送未补丁数据 —— 变抛会把「难看」升级成「不可用」。
            _tlog_tcp("error", "刷新时间补丁失败（继续下发未补丁数据）",
                      cmd=sc_cmd, stage="refresh_time_patch", error=repr(e)[:200])
        self._trace_layer(sc_cmd, "refresh_time", data, out)
        _b_unlock = out
        if self.unlock_injector is not None:
            try:
                q = self.unlock_injector.patch(sc_cmd, out)
                if q is not None:
                    out = q
                    if sc_cmd not in getattr(self, "_unlock_logged", set()):
                        self._unlock_logged = getattr(self, "_unlock_logged", set()) | {sc_cmd}
                        rpt = self.unlock_injector.report()
                        print(f"[*] 解锁注入({sc_cmd}) " + rpt)
                        _tlog("info", "全解锁注入", cmd=sc_cmd, report=rpt)
            except Exception as e:
                print(f"[!] 全解锁注入异常（{sc_cmd}）: {e}")
                _tlog("error", "全解锁注入异常", cmd=sc_cmd, error=str(e))
        self._trace_layer(sc_cmd, "unlock_inject", _b_unlock, out)
        # 通用：清空 syncUpdateDiff（增量 diff 在离线"全新客户端"上引用不存在的
        # 实体 → diffFuncTable[16]=resource 返回 false → error("can't apply diff")
        # → waitId 超时断连）。data 字段已含完整状态，清空 diff 安全
        # （NetworkDiffDeliver:HandleDiff 首行 nil 检查直接 return）。
        # 真机证据：2026-10-10 首登报 can't apply diff diffId=16（Exploration 处理链）。
        # ⚠️ 两类例外：
        #   1) P4 写类 / post_push 自己构造的 diff（DIFF_KEEP_CMDS）必须保留，
        #      否则换肤/升级/买不花钱当场失效（2026-10-11 修正）；
        #   2) 某层声明「这个 cmd 的 diff 归我完整重建」（``live.owns_diff``）时
        #      让路 —— 否则两层改同一字段，前一层纯属白干（缺口 3，2026-11-20）。
        _b_cleardiff = out
        wants_diff = False
        try:
            wants_diff = bool(self.live is not None and self.live.owns_diff(sc_cmd))
        except Exception:
            wants_diff = False
        if sc_cmd not in self.DIFF_KEEP_CMDS and not wants_diff:
            out = self._clear_sync_diff(sc_cmd, out)
        self._trace_layer(sc_cmd, "clear_diff", _b_cleardiff, out)
        # 3) live_state 覆盖 —— **必须放在清 diff 之后**：
        #    上面为了规避 "can't apply diff" 会清空 syncUpdateDiff，而密钥只能通过
        #    syncUpdateDiff.userBase.stm 下发（UserBrief 里没有 stm 字段）。
        #    顺序反了就会「刚写进去的密钥又被清掉」。
        _b_live = out
        if self.live is not None:
            try:
                q = self.live.patch(sc_cmd, out)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] live_state 覆盖异常（{sc_cmd}）: {e}")
        # 兜底：声明拥有 diff 却什么也没产出（stm 未启用 / 解析失败 / 抛异常），
        # 脏 diff 就还在 —— 宁可少发一层，也不能把引用不存在实体的 diff 放出去。
        if wants_diff and out is _b_live:
            out = self._clear_sync_diff(sc_cmd, out)
        self._trace_layer(sc_cmd, "live_state", _b_live, out)
        # 4) ATH 状态回灌（2026-11-15；2026-11-22 收窄边界）：30702 是芯片
        #    界面唯一详情帧，但客户端 AllAthData:InitAllAthData 不读 data，
        #    芯片字典只由 30728 建立 → data 回灌是死字段。现在只叠加
        #    heroSlot 的本地替代 lv/exp（30710 升级 CS 派生，非官服权威值）；
        #    deleted / 重组 / 芯片属性无权威形状，不回灌（详见
        #    feature_ath_state.patch_detail docstring）。
        _b_ath = out
        if sc_cmd == 30702 and getattr(self, "writers", None) is not None:
            try:
                import feature_ath_state as FAS
                q = FAS.patch_detail(out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] ATH 详情回灌异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "ath_backfill", _b_ath, out)
        # 4b) 真·新号详情帧裁剪（2026-11-25 玩家视角）：31172 章节进度总览。
        #     官服新号 31172=0B，本服基线带 222 条老号副本通关 → 与已清空的
        #     30279(0B) 自相矛盾 → 章节页 NO.07 / 全空。fresh 账号按官服真值
        #     回 0B；非 fresh 老账号不动（详见 feature_fresh_detail docstring）。
        _b_ffd = out
        if sc_cmd == 31172 and getattr(self, "writers", None) is not None:
            try:
                import feature_fresh_detail as FFD
                q = FFD.patch_detail(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 新号详情帧裁剪异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "fresh_detail", _b_ffd, out)
        # 5) P2 账号进度回灌（2026-11-15）：30502 成就详情 / 10005 登录整包。
        #    必须放在 UnlockInjector 之后 —— 等级覆盖要盖住 _p_player_level 的
        #    PLAYER_LEVEL=30 静态注入；也放在 live.patch 之后（改不同字段）。
        #    只改基线里已有的字段，不构造 syncUpdateDiff，不需要 DIFF_KEEP_CMDS。
        _b_ap = out
        if sc_cmd in (10005, 30502) and getattr(self, "writers", None) is not None:
            try:
                import account_progress as AP
                q = AP.patch(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 账号进度回灌异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "account_progress", _b_ap, out)
        # 5a) 跳过教程裁剪（2026-11-26）：账号级 write/skip_tutorial.json 开启时，
        #     从 10005.questGroup.received 移除画质(30100)/首战引导(30002/30004/30101)
        #     四类任务，消除每次登录的画质选择窗与新手行动/教学关卡弹出。必须放在
        #     account_progress 之后（对最终整包裁剪），且本层只删 received 条目、
        #     不动 triggerGuidance（后者由 nc_state 全量标 true）。
        _b_skip = out
        if sc_cmd == 10005 and getattr(self, "writers", None) is not None:
            try:
                import feature_skip_tutorial as FST
                q = FST.patch(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 跳过教程裁剪异常（保持原包）: {e}")
        self._trace_layer(sc_cmd, "skip_tutorial", _b_skip, out)
        # 5b) progress 域统一回灌锚点（2026-11-22 官服冷启真帧）：
        #     10005.quest.mainLineQuest / 30279.data+records / 30502.levelRewradsPicked
        #     三处形状均由 official_login_truth_20261122_2204.pcap 解码确认。
        #     只读 progress.json，并集不改旧值；空真值保持原字节。
        _b_pr = out
        if sc_cmd in (10005, 30279, 30502) and getattr(self, "writers", None) is not None:
            try:
                import progress_replay as PR
                q = PR.patch(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] progress 回灌异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "progress_replay", _b_pr, out)
        # 5c) 活跃度网关任务进度回灌（2026-11-25 taskpage.pcap 真帧）：
        #     10005.questGroup.received[15027/15028].schedule 在基线里是静态 10，
        #     客户端 CheckComplete() 判 schedule>=aim 恒 false → 任务领不了。
        #     用账号真实 item7(日常)/item8(周) 刷新 schedule；condition=34 由
        #     task_step 配表驱动，不硬编码 qid，只读不写盘。
        _b_qa = out
        if sc_cmd == 10005 and getattr(self, "writers", None) is not None:
            try:
                import quest_active as QA
                q = QA.patch(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 活跃度任务回灌异常（保持原包）: {e}")
        self._trace_layer(sc_cmd, "quest_active", _b_qa, out)
        # 5d) 历史活动（type18）进度回灌：把账号落盘的 dailyTask / active /
        #      pickedActiveReward 叠加进 33742/33745 的 activityTinyGame。
        #     基线字段 actId / nextExpiredTm 由 _patch_activity_concrete 注入，
        #     本层只叠加真值、不覆盖；空存档保持原字节（零回归）。
        _b_htg = out
        if sc_cmd in (33742, 33745) and getattr(self, "writers", None) is not None:
            try:
                import feature_activity_gaps as FG
                q = FG.patch_concrete(sc_cmd, out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 历史活动回灌异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "history_tinygame", _b_htg, out)
        # 6) 宿舍详情回灌（2026-11-15）：30818 是宿舍界面唯一详情帧，官服
        #    1673B 形状已采到（official_1310_down.json），把 write/dorm.json 的
        #    房间改名/装修/串门状态叠加到静态基线上，否则 15 条宿舍写 CS 落了盘
        #    重登也看不到。走基线叠加，不构造 syncUpdateDiff。
        _b_dorm = out
        if sc_cmd == 30818 and getattr(self, "writers", None) is not None:
            try:
                import feature_dorm as FD
                q = FD.patch_detail(out, self.writers.store)
                if q is not None:
                    out = q
            except Exception as e:
                print(f"[!] 宿舍详情回灌异常（{sc_cmd}）: {e}")
        self._trace_layer(sc_cmd, "dorm_backfill", _b_dorm, out)
        # 7) 战令单显收敛（统一下行出口，覆盖登录突发）：active_id>0 时
        #    33702 actCat=1 只留激活战令一张卡。放在所有 backfill 之后，
        #    避免前序层重新注入战令卡。refresh_time_patch 本身不含此逻辑
        #    （活动自检直接调它 → 读未收敛基线 → 零回归）。
        _b_bp = out
        if sc_cmd == 33702 and self._bp_active_id() > 0:
            try:
                narrowed = self._narrow_bp_activity_blobs([(sc_cmd, out)])
                if narrowed and narrowed[0][1] != out:
                    out = narrowed[0][1]
            except Exception as e:
                print(f"[!] 33702 战令单显收敛异常: {e}")
        self._trace_layer(sc_cmd, "bp_active_narrow", _b_bp, out)
        return None if out is data else out

    # ------------------------------------------------------------ 覆盖层
    def _load_overrides(self):
        """responses/*.json：文件名用 enum 名（如 SC_Login.json）。"""
        out = {}
        if not os.path.isdir(self.resp_dir):
            return out
        for fn in os.listdir(self.resp_dir):
            if not fn.endswith(".json"):
                continue
            try:
                out[fn[:-5]] = json.load(open(
                    os.path.join(self.resp_dir, fn), "r", encoding="utf-8"))
            except Exception:
                pass
        return out

    # ------------------------------------------------------------ 战令详情补齐
    def _patch_battlepass_blobs(self, blobs):
        """33601 SC_BATTLEPASS_Detail：补齐 sections.json 基线缺失的战令 id。

        真机实证（2026-11-18，探针 bp_state.lua）：
          `passInfos` 只有 3 个 key=[102,2,64]，而 `battlepass_type` 配了 80 个，
          `max_level` 也是 80 项 —— 缺口是**基线只存了官服抓包账号的那 3 个**。
          点「标准行动」时 `UIEventBattlePassV2:InitBattlePassUIV2(24)` 里
          `passInfos[24]` 为 nil → `error("Cant get battlepass passInfo, activityId:24")`
          → 该战令详情页整页空白（外壳还在，所以看起来"能进但没内容"）。

        修法：按 `battlepass_type` 全量补齐缺失 id，只给**零进度空实例**：
          lv=1（配置第一档，见 `_fill_battlepass` 里 lv>=1 的原因）、exp=0、
          taken 不设置（空 map ⇒ 无已领档位）。不编造等级与已领进度。
        ⚠️ 时间字段必须未来化：`weeklyNextExpiredTm=0` 会让
          `AllBattlePassData:__RefreshBattleWeeklyExpiredTm` 的
          `AddEventTimer(0, CS_BATTLEPASS_Detail)` 立刻回调，形成请求死循环。
        """
        out = []
        for c, b in blobs:
            if c == 33601:
                try:
                    patched = self._fill_battlepass(b)
                    if patched:
                        b = patched
                except Exception as e:
                    print(f"[!] 33601 战令详情补齐失败（保持基线）: {e}")
            out.append((c, b))
        return out

    def _bp_frame_ids(self):
        """活动帧里 ``actCat=1``（eActivityType.BattlePass）的 actId 集合。

        `BattlePassData.CreateBattlePass` 第 12 行会为**每个**战令 id 调
        `SetActFrameDataByType(BattlePass, id)`，内部
        `GetIdByActTypeAndActId` 取不到就 `error("activity not in ActivityFrame")`
        （ActivityBase.lua:10）。所以 33601 只能下发「活动帧里真有」的战令 id。

        实测（sections.json['33702']）：cat=1 有 78 个 actId
        =[1..71, 102, 201..206]；而 battlepass_type 配了 80 个 ——
        差集正是 72、101，冷启 logcat 报的就是这两条。
        """
        try:
            sr = getattr(self, "state_replier", None)
            secs = getattr(sr, "sections", None) or {}
            sec = secs.get("33702") or secs.get(33702)
            if not sec:
                return None
            out = set()

            def walk(o):
                if isinstance(o, dict):
                    cat, aid = o.get("actCat"), o.get("actId")
                    if cat is not None and aid is not None:
                        try:
                            if int(cat) == 1:
                                out.add(int(aid))
                        except (TypeError, ValueError):
                            pass
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)

            walk(sec)
            return out or None
        except Exception:
            return None

    def _bp_active_id(self):
        """读账号激活战令 id（`unlock.battlepass_active_id`）。

        战令「只显示一个」由运营侧（Web 面板）选择：0=关闭收敛（全量 78 个，
        兼容历史自检与旧行为）；>0=只下发该 id 的详情与活动帧。

        合法性校验（不合法一律回落 0，绝不亏待客户端）：
          * 配置表 `battlepass` 必须有该 id 的等级行 —— 否则
            `BattlePassData:GetPassCurLevelExp` 会 `error("battle pass cfg is null")`；
          * 活动帧 33702 必须有该 id 的战令帧 —— 否则
            `CreateBattlePass → SetActFrameDataByType` 会 `error("activity not in ActivityFrame")`。
        """
        cfg = getattr(self, "unlock_cfg", None) or {}
        try:
            v = int(cfg.get("battlepass_active_id") or 0)
        except (TypeError, ValueError):
            return 0
        if v <= 0:
            return 0
        try:
            import config_tables as CT
            rows = (CT.get("battlepass") or {}).get(str(v)) or []
            if not rows:
                print(f"[!] 战令激活 id={v} 无 battlepass 等级配置，回落全量")
                return 0
            # 必须是「主战令」（condition=2 BattlePassLevel），否则「标准行动」
            # 入口的 GetMainBattlePass() 取不到 IsBattleType 的战令 → 跳去别的
            # 活动页（真机切 id=2 成就通行栈实测进的是「启牌见礼」而非战令页）。
            # id=2(cond=1 成就栈)/102(purpose=1 非 standing) 都不能作激活 id。
            row0 = CT.get("battlepass_type").get(str(v)) or {}
            if (int(row0.get("condition") or 0) != 2 or
                    int(row0.get("purpose_type") or 0) != 0 or
                    int(row0.get("weekly_exp") or 0) <= 0):
                print(f"[!] 战令激活 id={v} 非主战令(cond/purpose/weekly 不符)，回落全量")
                return 0
        except Exception:
            return 0
        frame_ids = self._bp_frame_ids()
        if frame_ids and v not in frame_ids:
            print(f"[!] 战令激活 id={v} 无 33702 活动帧，回落全量")
            return 0
        return v

    @staticmethod
    def _is_real_battlepass(act_id):
        """actId 是否是「真战令」（而非共用 actCat=1 命名空间的基金等）。

        2026-11-25 回归修复：actCat=1 下并非全是战令 —— 意识升维基金
        (actId=2, key=1002, nameId=3, enterType=2 新手行动) 也用 actCat=1，
        但其 `battlepass_type[2].condition=1 / weekly_exp=0`（成就通行栈类），
        不是战令。战令单显若无差别删掉所有 actCat=1 非激活帧，会把基金卡
        一并误删 → 玩家在「新手行动」看不到意识升维基金（真机实证）。

        真战令判据与 `_bp_active_id` 一致：`battlepass_type[id].condition==2`
        （BattlePassLevel 主战令）。基金/成就栈 condition!=2，保留其活动帧。
        """
        try:
            import config_tables as CT
            row = (CT.get("battlepass_type") or {}).get(str(int(act_id))) or {}
            return int(row.get("condition") or 0) == 2
        except (TypeError, ValueError, AttributeError):
            return False

    def _narrow_bp_activity_blobs(self, blobs):
        """33702 只保留激活战令的 actCat=1 帧（登录期层，不动 refresh_time_patch）。

        客户端「活动 > 通行栈」入口卡片来自 33702 的 actCat=1 帧，每帧一张卡；
        点进去按 `passInfos[actId]` 取数据。所以只收敛 33601 infos 不够 ——
        78 张卡还在，点非激活卡会 `error("Cant get battlepass passInfo")`。

        本层挂在 `_apply_patches` 统一下行出口（覆盖登录突发）与 `_state_reply`
        的 33702 分支（覆盖 CS 主动请求），两处幂等：活动自检直接调
        refresh_time_patch 读未收敛的基线，故全部零回归；只有真实下行的
        33702 被收敛。保留激活帧（带 ct → OpenState），`anchor_cats=[1]`
        皮肤安全锚点仍有帧可落。
        """
        active = self._bp_active_id()
        if active <= 0:
            return blobs
        out = []
        for c, b in blobs:
            if c == 33702:
                try:
                    cls = REG.msg_class("proto_csmsg.SC_ACTIVITY_Detail")
                    m = cls()
                    m.ParseFromString(b)
                    removed = []
                    kept = []
                    for k in list(m.data.keys()):
                        v = m.data[k]
                        aid = int(getattr(v, "actId", 0))
                        if int(getattr(v, "actCat", 0)) != 1 or aid == active:
                            continue
                        # 只收敛真战令帧；actCat=1 里的基金(actId=2)等非战令
                        # 活动必须保留，否则「新手行动」基金卡消失（2026-11-25）。
                        if self._is_real_battlepass(aid):
                            removed.append(aid)
                            del m.data[k]
                        else:
                            kept.append(aid)
                    if removed:
                        b = m.SerializeToString()
                        print(f"[*] 33702 战令入口收敛：仅保留战令 actId={active}，"
                              f"移除 {len(removed)} 个真实战令（{removed[:6]}…），"
                              f"保留 {len(kept)} 个非战令 actCat=1 活动（{kept[:6]}…）")
                except Exception as e:
                    print(f"[!] 33702 战令收敛失败（保持全量）: {e}")
            out.append((c, b))
        return out

    def _fill_battlepass(self, data):
        """把配置里存在、但基线里没有的战令 id 补成零进度实例。

        只补**活动帧里存在**的 id（见 `_bp_frame_ids`）；拿不到帧集合时
        宁可不补（保持基线）也不冒险 —— 补了没有帧的 id 会让
        `ActivityBase:SetActFrameDataByType` 直接 error，把一个「详情页空白」
        变成「登录期一片报错」。
        """
        if not data:
            return None
        cls = REG.msg_class("proto_csmsg.SC_BATTLEPASS_Detail")
        if cls is None:
            return None
        msg = cls()
        msg.ParseFromString(data)
        try:
            if not msg.HasField("data"):
                return None
        except ValueError:
            return None
        frame_ids = self._bp_frame_ids()
        if not frame_ids:
            return None
        import config_tables as CT
        tbl = CT.get("battlepass_type") or {}
        if not isinstance(tbl, dict):
            return None
        ft = forever_tm()
        now = int(time.time())
        # 先读一次落盘进度：lv/exp 只允许一个写者（缺口 3，2026-11-20）。
        # 旧逻辑是「补齐时先写 lv=1/exp=0，再由 _apply_bp_progress 覆盖成真值」——
        # 同一字段两层各写一次，前一次纯属白干；一旦回灌分支被跳过（写库缺失、
        # 解析异常），留下的是那个假的 lv=1，且没有任何报错能看出来。
        st = self._bp_state()
        saved = set()
        if st is not None:
            for k in st.data.keys():
                try:
                    saved.add(int(k))
                except (TypeError, ValueError):
                    pass
        added = 0
        for k in tbl.keys():
            try:
                bid = int(k)
            except (TypeError, ValueError):
                continue
            if bid <= 0 or bid in msg.data.infos or bid not in frame_ids:
                continue
            ent = msg.data.infos[bid]
            ent.id = bid
            # 见 docstring：0 会触发 AddEventTimer(0) 死循环
            ent.weeklyNextExpiredTm = ft
            ent.dailyQuestsNextExpiredTm = ft
            ent.startTm = now
            if bid not in saved:
                # ⚠️ lv 必须 >= 1：`UINBattlePassTable` 用
                # `ConfigData.battlepass[id][level]` 取等级行，该表从 1 级开始 ——
                # lv=0 会 error("battle pass cfg is null,id:X level:0") 并连带
                # UINBaseItem:31 itemCfg nil 崩掉整个战令页（2026-11-18 实测）。
                # 1 级 = 配置的第一档，是「零进度」的合法表达。
                # 有落盘进度时**不写** lv/exp —— 由 _apply_bp_progress 独占写入。
                ent.lv = 1
                ent.exp = 0
            added += 1
        # 账号进度回灌（Phase1 真相源）：补齐 id 后，用 write/battlepass_state.json
        # 里落盘的 lv/exp/unlockSenior/taken 覆盖基线零进度 —— 否则买经验/升级/
        # 解锁在当次生效、冷启又被 baseline 的 lv=1 打回（"冷启动保持"判据）。
        # 只覆盖「当前帧已存在」的 info，不新增 id（新增仍由 frame_ids 约束）。
        changed = self._apply_bp_progress(msg, st)
        # 单战令收敛（运营侧 active_id）：先补齐+回灌，再把 infos 收窄到激活 id。
        # 顺序不能反 —— 收敛前必须让激活 id 的落盘进度已经回灌进 info。
        active = self._bp_active_id()
        narrowed = 0
        kept_others = 0
        if active > 0 and active in msg.data.infos:
            for bid in [k for k in msg.data.infos.keys() if int(k) != active]:
                # actCat=1 infos 里混有基金(actId=2)等非战令：它们的详情帧
                # 也走 33601（ActivityFrameOpenFunc[1] 发 CS_BATTLEPASS_Detail），
                # 删掉会让「新手行动」基金卡点进去空白（2026-11-25 回归）。
                if self._is_real_battlepass(bid):
                    del msg.data.infos[bid]
                    narrowed += 1
                else:
                    kept_others += 1
        if not added and not changed and not narrowed:
            return None
        if added:
            print(f"[*] 33601 战令详情补齐 {added} 个缺失 id（总 {len(msg.data.infos)}）")
        if changed:
            print(f"[*] 33601 战令进度回灌 {changed} 个（落盘状态覆盖基线）")
        if narrowed:
            print(f"[*] 33601 战令详情收敛：仅保留激活战令 id={active}，"
                  f"移除 {narrowed} 个真实战令，保留 {kept_others} 个非战令 actCat=1 活动")
        return msg.SerializeToString()

    def _bp_state(self):
        """读落盘战令进度；拿不到返回 None（调用方保持基线零进度）。"""
        write_base = getattr(self, "write_base", None)
        if not write_base:
            return None
        try:
            import feature_bp_state as BS
            from feature_restore import FeatureStore
            return BS.BPState(FeatureStore(write_base))
        except Exception as e:
            print(f"[!] 33601 进度回灌初始化失败（保持基线）: {e}")
            return None

    def _apply_bp_progress(self, msg, st=None):
        """把落盘战令进度写回 SC_BATTLEPASS_Detail.infos；返回覆盖的 id 数。

        ★ 只回灌「有落盘记录」的战令，绝不改基线里官服真采的字段形状；
        dailyQuests 基线缺失的，从落盘（若曾由任务结算写入）补回。
        ``st`` 由调用方预先读好传入，避免同一请求里读两遍写库。
        """
        if st is None:
            st = self._bp_state()
        if st is None:
            return 0
        changed = 0
        for k, v in st.data.items():
            try:
                bid = int(k)
            except (TypeError, ValueError):
                continue
            if bid not in msg.data.infos:
                continue
            ent = msg.data.infos[bid]
            ent.lv = v["lv"]
            ent.exp = v["exp"]
            ent.unlockSenior = bool(v["unlockSenior"])
            ent.unlockUltimate = bool(v["unlockUltimate"])
            ent.weeklyExp = v["weeklyExp"]
            # taken 是 map<uint32, Taken>；基线已有官服已领档位，落盘只增不减
            for lvs, flags in v["taken"].items():
                try:
                    lv = int(lvs)
                except (TypeError, ValueError):
                    continue
                aw = ent.taken[lv]
                if flags.get("base"):
                    aw.base = True
                if flags.get("senior"):
                    aw.senior = True
            # dailyQuests：官服形状是 repeated uint32；基线缺时补回
            if v["dailyQuests"] and len(ent.dailyQuests) == 0:
                for qid in v["dailyQuests"]:
                    ent.dailyQuests.append(qid)
            changed += 1
        return changed

    def _patch_fairy_detail_blobs(self, blobs):
        """29001 SC_Fairy_Detail 回放前，用账号 write/ 里的状态覆盖静态基线。"""
        out = []
        for c, b in blobs:
            if c == 29001:
                try:
                    import feature_fairy as ff
                    patched = ff.patch_fairy_detail(b, self.write_base)
                    if patched:
                        b = patched
                        print("[*] 29001 圣灵详情已回灌玩家改名/进阶/归返状态")
                except Exception as e:
                    print(f"[!] 29001 圣灵回灌失败（保持基线）: {e}")
            out.append((c, b))
        return out

    # ------------------------------------------------------------ 装备分页（构造期）
    def _patch_ath_blobs(self, blobs):
        """30702 SC_ATH_Detail + 30728 SC_ATH_DetailBatch：按真实分页数签发装备列表。

        真机实证（2026-11-19，traffic.jsonl）：`CS_ATH_Detail(30701)` 请求 14 次、
        10 次回 **0 字节**。链路原因有两层：
          1. 30702 在 ``STATE_SKIP`` 里被直接跳过 → 落到 ``_reply`` 空包；
          2. 即使放行，旧 ``_patch_ath`` 也把 ``batchSize`` 硬编码成 0。

        而 sections.json 里 ``30728 SC_ATH_DetailBatch`` 有 **2 帧 × 200 条 = 400 件
        装备**（16937B 官服真值），从来没有被发出去过。

        客户端语义（``ArithmeticNetwork:SC_ATH_Detail``）：读 ``msg.batchSize``，
        声明几页就等几帧 ``SC_ATH_DetailBatch``，收满才 ``RemoveWait``。
        所以「声明 0 页」= 「这个账号没有装备」→ 装备页整页空白。

        这里把 batchSize 改成**分片真实帧数**并把帧一并下发：数据全是抓包真值，
        一件也不编造；分片缺失时退化为 0 页（保持旧行为，不会卡在等帧）。
        """
        sr = getattr(self, "state_replier", None)
        if sr is None or not blobs:
            return blobs
        batch = None
        try:
            if sr.has(30728):
                batch = sr.reply(30728)
            # 2026-11-24：装配/卸载/重构保存必须冷启保持。账号叠加层只记录
            # 玩家真实写点（bindInfo/affix/deleted），在这里灌进同一批 30728
            # 完整对象；没有叠加层时字节原样发出（零风险）。
            if batch:
                store = (self.writers.store
                         if getattr(self, "writers", None) is not None else None)
                if store is not None:
                    import ath_catalog
                    batch = [(c, ath_catalog.patch_detail_batch(store, b))
                             if int(c) == 30728 else (c, b) for c, b in batch]
        except Exception as e:
            print("[!] 30728 装备分页编码失败: %s" % e)
            batch = None
        pages = len(batch) if batch else 0
        cls = REG.msg_class_by_cmd(30702)
        out = []
        for sc, b in blobs:
            if int(sc) == 30702 and cls is not None:
                try:
                    m = cls()
                    m.ParseFromString(b)
                    if int(m.batchSize) != pages:
                        m.batchSize = pages
                        b = m.SerializeToString()
                except Exception as e:
                    print("[!] 30702 batchSize 修正失败: %s" % e)
            out.append((sc, b))
        if batch:
            out.extend(batch)
            if pages and not getattr(self, "_ath_pages_logged", False):
                self._ath_pages_logged = True
                print("[*] 装备分页已签发: 30702 batchSize=%d + %d 帧 30728（%dB）"
                      % (pages, pages, sum(len(x[1]) for x in batch)))
        return out

    # ------------------------------------------------------------ 主界面预设反灌
    def _patch_main_preset(self, blobs):
        """35306 主界面详情下发时用落盘状态覆盖基线（重开保持）。

        六个写命令（35301/03/07/09/11/13）的应答只有 ret=0 —— 客户端
        `AdjCustomNetworkCtrl` 用**自己发出去的请求表**做本地更新，不看应答内容。
        但 `SyncUpdateDiff` 里没有预设子域，所以重开界面只剩这一条详情帧可依，
        不回灌就是「当次生效、重进还原」。实现见 feature_main_preset.patch_detail。
        """
        try:
            import feature_main_preset as FMP
            store = self.writers.store if self.writers else None
            return FMP.patch_detail(store, blobs)
        except Exception as e:
            print("[!] 主界面预设补丁失败: %s" % e)
            return blobs

    # ------------------------------------------------------------ 周常详情持久化补丁
    def _patch_quest_period(self, blobs):
        """30522 周常详情下发时补上「已领档位」三个 map（重登保持）。

        静态分片（sections.json['30522']）只有 `daily/weekly/weeklyChallenge`
        三个任务 id 数组；客户端 `TaskController:RefreshPeriodData` 还要读
        `dailyRewards / weeklyRewarsd / weeklyChallengeRewards`（官方拼写就是
        `Rewarsd`），缺了它每个档位都按「可领」渲染，领完也不变灰。
        已领状态来自 write/quest_extra.json 的 period_tier。
        """
        try:
            import feature_quest_extra as FQ
            store = self.writers.store if self.writers else None
            tiers = ((store.load("quest_extra") or {}).get("period_tier") or {}) \
                if store is not None else {}
            from google.protobuf import json_format
            cls = REG.msg_class(REG.fq_of(30522))
            if cls is None:
                return blobs
            out = []
            for c, b in blobs:
                m = cls()
                m.ParseFromString(b)
                d = json_format.MessageToDict(
                    m, preserving_proto_field_name=True,
                    use_integers_for_enums=True)
                for cat, key in FQ.PERIOD_KEYS.items():
                    picked = tiers.get(str(cat)) or {}
                    d[key] = {str(int(k)): True for k in picked.keys()
                              if str(k).isdigit()}
                mm = cls()
                json_format.ParseDict(d, mm, ignore_unknown_fields=True)
                out.append((c, mm.SerializeToString()))
            return out
        except Exception as e:
            print("[!] 周常详情补丁失败: %s" % e)
            return blobs

    # ------------------------------------------------------------ 周挑战详情回灌
    def _patch_weekly_challenge(self, blobs):
        """34003 周挑战详情：从账号级落盘域回灌当前期次折算分（重登不丢）。

        真值来自 34010 上报的原始次数（write/weekly_challenge.json），折算规则
        来自 weekly_challenge_score 配表；具体装配在 weekly_challenge._patch_34003。
        缺 write_dir / 装配异常时原样返回基线帧，不编造、不崩。
        """
        try:
            import weekly_challenge as WC
            writers = getattr(self, "writers", None)
            write_dir = (getattr(getattr(writers, "store", None), "dir", None)
                         if writers else None)
            if not write_dir:
                return blobs
            return WC.patch_34003_blobs(blobs, write_dir)
        except Exception as e:
            print("[!] 周挑战详情回灌失败（保留基线帧）: %s" % e)
            return blobs

    # ------------------------------------------------------------ 扇区成就详情补丁
    def _patch_sector_achiv(self, blobs):
        """30272 扇区成就下发时补 `sectorData`（空分片 → 可用数据）。

        分片 `sections.json['30272'].data` 是 `{}`（官方帧没录到内容）。
        客户端 `SectorAchievementData:__InitData` 把 `sectorData` 直接当字典：

        ```lua
        function SectorAchievementData:GetIsComplete(sectorId, taskId)
          if self.sectorDataDic[sectorId] == nil then return false end
          return self.sectorDataDic[sectorId].completed[taskId]
        ```

        `sectorDataDic` 空 ⇒ 每个成就恒「未完成」⇒ 宝箱全锁 ⇒ 本轮补的
        30275 领奖没有入口。构造逻辑见 feature_sector_reward.patch_achiv。
        """
        try:
            import feature_sector_reward as FSR
            writers = getattr(self, "writers", None)
            if writers is None:
                return blobs
            data = FSR.patch_achiv(writers.store, writers.shard)
            if not data:
                return blobs
            from google.protobuf import json_format
            cls = REG.msg_class(REG.fq_of(30272))
            if cls is None:
                return blobs
            out = []
            for c, b in blobs:
                m = cls()
                m.ParseFromString(b)
                d = json_format.MessageToDict(
                    m, preserving_proto_field_name=True,
                    use_integers_for_enums=True)
                sd = d.get("sectorData") or {}
                if isinstance(sd, list):        # map 有时被导成列表
                    sd = {str(e.get("key")): e.get("value") for e in sd}
                for sid, node in data.items():
                    cur = dict(sd.get(sid) or {})
                    # 已完成的成就取「基线 ∪ 新算」的并集（不覆盖官方进度）
                    cur["completed"] = {k: True for k in
                                        set(node.get("completed") or {})
                                        | set(cur.get("completed") or {})}
                    cur["boxPicked"] = dict(node.get("boxPicked") or {})
                    if node.get("state"):
                        cur["state"] = node["state"]
                    sd[sid] = cur
                d["sectorData"] = sd
                mm = cls()
                json_format.ParseDict(d, mm, ignore_unknown_fields=True)
                out.append((c, mm.SerializeToString()))
            return out
        except Exception as e:
            print("[!] 扇区成就补丁失败: %s" % e)
            return blobs

    # ------------------------------------------------------------ 邮件收件箱持久化补丁
    def _patch_mail_inbox(self, blobs):
        """30620 收件箱下发时剔除已删邮件、标记已读/已领（重登保持）。

        read / deleted / favorite uid 来自 write/mail.json（_mail_* 落盘）；
        claimed uid 来自 write/mail_claimed.json（_mail_receive / _mail_oneclick
        的背包幂等桶）。claimed 必须回填 Status_Received + att.received ——
        否则重登后客户端仍把已领邮件显示成可领，再点 30606 时 grant 幂等跳过、
        回包 rewards 空，但客户端仍按基线 att.data 弹「获得附件」奖励窗，
        背包/账本零变化 = replay 型假发货（2026-11-22 30605 真帧推进）。
        返回修改后的 blobs（或原 blobs 出错时）。
        """
        try:
            mail = self.writers.store.load("mail") if self.writers else {}
            read = set(int(x) for x in mail.get("read", []))
            deleted = set(int(x) for x in mail.get("deleted", []))
            favorite = {int(k): bool(v)
                        for k, v in (mail.get("favorite") or {}).items()
                        if str(k).isdigit()}
            claimed_raw = (self.writers.store.load("mail_claimed")
                           if self.writers else {}) or {}
            claimed = set(int(k) for k in claimed_raw if str(k).isdigit())
            # claimed 若也出现在 read 里，Received(2) 优先于 Read(1)。
            read = read - claimed
            if not read and not deleted and not favorite and not claimed:
                return blobs
            from google.protobuf import json_format
            fq = REG.fq_of(30620)
            cls = REG.msg_class(fq)
            new_blobs = []
            for c, b in blobs:
                m = cls()
                m.ParseFromString(b)
                d = json_format.MessageToDict(
                    m, preserving_proto_field_name=True,
                    use_integers_for_enums=True)
                data = d.get("data") or {}
                new_data = {}
                for uid, e in data.items():
                    iu = int(uid)
                    if iu in deleted:
                        continue
                    if iu in claimed or iu in read or iu in favorite:
                        e = dict(e)
                        if iu in claimed:
                            # 已领：Status_Received(2) + att.received（客户端据此
                            # 不再显示「可领」、不弹奖励窗）。itemId 直接取本条目
                            # 基线 att.data 的 key，不另造真值。
                            e["status"] = "Status_Received"
                            att_data = (e.get("att") or {}).get("data") or {}
                            if att_data:
                                att = dict(e.get("att") or {})
                                att["received"] = [int(k) for k in att_data.keys()]
                                e["att"] = att
                        elif iu in read:
                            e["status"] = "Status_Read"
                        if iu in favorite:
                            # 收藏两处都写：列表读 detail.favorite，详情页读
                            # info.favorite（与 30618 的填法同源）
                            e["favorite"] = favorite[iu]
                            info = dict(e.get("info") or {})
                            info["favorite"] = favorite[iu]
                            e["info"] = info
                    new_data[str(uid)] = e
                d["data"] = new_data
                mm = cls()
                json_format.ParseDict(d, mm, ignore_unknown_fields=True)
                new_blobs.append((c, mm.SerializeToString()))
            return new_blobs
        except Exception as e:
            print("[!] 收件箱补丁失败: %s" % e)
            return blobs
