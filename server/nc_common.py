#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nc_handlers 的共享常量与无状态工具（2026-11-13 拆分时抽出）。

为什么单独成文件：`nc_handlers.py` 按职责拆成 4 个 mixin 后，各模块的方法体
仍引用同一批常量与小工具（`_tlog` / `forever_tm` / `LOGIN_CMDS` ...）。如果每块
各抄一份，拆完就多出 4 套副本 —— 那不叫拆分，叫复制。

⚠️ 这里只放**不可变**常量与无状态工具。`dispatcher_ref` 是可变全局
（`nc_server.py` 直接 `_nch.dispatcher_ref = ...`），必须留在 `nc_handlers.py`：
搬到别的模块后，赋值与读取会落在不同命名空间，读到的恒为 None，且不会报错。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import time_guard as tg   # noqa: E402

# 四域本地演算路由：CS cmd -> (handler 名, 人类可读域标签)
# ⚠️ 30309（探索结算）2026-11-14 已迁出：它需要会话状态 + sector_stage 关卡配置，
# 而这条链路只有 calc 演算、拿不到关卡，下发的奖励 id 还是 exploration.chip_pool
# 的**池 id**（item 表里不存在），客户端结算页 AddItemFunc 会直接 error。
# 现由 `write_handlers._exploration_settle` 接管，与 30307/30317/30319 同一套逻辑。
DOMAIN_CALC_ROUTES = {
    30729: ("chip_recon", "芯片共鸣重构"),
    30712: ("chip_optimize", "芯片优化"),
    33113: ("sweep_dungeon", "关卡扫荡"),
    33111: ("sweep_daily", "日常副本扫荡"),
    30841: ("dorm_comfort", "宿舍舒适度奖励"),
}


# 「长期开放」结束时间戳 —— **必须落在 32 位 time_t 内**（< 2147483647 / 2038-01-19）。
#
# 2026-11-08 真机 logcat 实锤的崩溃链（官服抓包对照后定位）：
#   UIFairyLottery:InitFairyLottery → SwitchFairyLottery → RefreshLotteryUI
#     → RefreshLimitTime → TimeUtil:TimestampToDateString(endTime, false, true)
#     → os.date(format, 4102444800) → "bad argument #2 to 'date' (time out-of-bounds)"
#   Lua 初始化协程中断 → 圣灵显现界面只剩一块白色立绘容器，
#   窗口打开流程没走完 → 所有点击（含返回/概率说明/显现按钮）全被吞。
# 官服 33702 实采：901 是 lifeCat=1 限时池(endTm=1733385599)，
# 999 是 lifeCat=3 常驻池(**所有 tm = -1**) → IsLtrPoolLimitTime() 判 endTime~-1
# 为 false，压根不会调 os.date。原先把两个池都塞 2100-01-01 才炸。
#
# 另注意 ActivityFrameData:__SetData 会算 endTime = endTm + diffTime，
# 其中 lifeCat=2(ServerTime) 加 serverTm、lifeCat=3(RoleTime) 加 createRelativeTm，
# 所以非 FixedTime 的活动一律下发 endTm=-1（见下方注入逻辑），避免叠加后再次越界。
FOREVER_DAYS = 30


def forever_tm():
    """当前时间 + 30 天，每次注入重算；保证 os.date 可表示且服务端长跑不过期。

    唯一真源是 time_guard.safe_end_tm()（通用守卫与业务注入共用同一个 32 位上限），
    避免两处各自写死 30 天 / 2**31 后各自漂移。
    """
    return tg.safe_end_tm()


FOREVER_TM = forever_tm()  # 兼容旧引用；实际注入用 forever_tm()

# 默认开放的抽卡池 id（= lottery_para 的 lottery_id，也是活动帧的 actId）。
# 901/999 是配置表里唯二的 pool_type=3（fairy/妖精）池：
#   901  costId1=3002 首抽池（fiary_show=1500）
#   999  costId1=3002 常驻妖精池（first_big_prize_num=1500）
# 客户端 UINHomeRight:RefreshFairyBtn / UIFairyLottery 只读
# allLtrData:GetFairyLtrPoolDataList()（= 已开放且 pool_type==3 的池），
# 所以不开这两个池，主界面妖精入口会直接 error。
DEFAULT_LOTTER_OPEN = (901, 999)


# SyncUpdateDiffEnum（analysis/proto/all.proto:9386）：客户端 HandleDiff 只
# 消费 flag 里出现过的分片；漏置等于这个 diff 白发了。
DIFF_FLAG_HERO = 9
DIFF_FLAG_RESOURCE = 16
DIFF_FLAG_LOTTERY = 23

def _tlog(level, msg, **fields):
    """写统一流量日志（可选依赖；失败静默，绝不影响业务）。"""
    try:
        import traffic_logger as _tl
        _tl.log(level, "system", msg, **fields)
    except Exception:
        pass


def _tlog_tcp(level, msg, **fields):
    """服务端内部步骤日志（source=tcp），供 CLI tail 与 Web 实时日志同源展示。"""
    try:
        import traffic_logger as _tl
        _tl.log(level, "tcp", msg, **fields)
    except Exception:
        pass


def _activity_visible(elem):
    """活动在客户端列表里是否可见（可排出卡片）。

    依据（基线 786 活动实测 + ActivityFrameData:__SetData）：
      - 带客户端详情 `ct`（enterType/order/nameId）的活动才有列表卡片信息；
      - **不带 ct 不等于"后台任务"**：actCat=5(Lotter 抽卡)/7(DungeonDouble 双倍)
        两类共 542 个活动全部无 ct —— 它们的入口不在活动列表，而在抽卡界面 /
        关卡界面，因此必须用池 id 白名单单独开放（见 33702 分支）。
    本函数只回答"能不能进活动列表"，不参与抽卡池的开放判定。
    """
    try:
        if not elem.HasField("ct"):
            return False
        ct = elem.ct
        return bool(ct.nameId) or bool(ct.enterType)
    except Exception:
        return False

RESP_DIR = os.path.join(HERE, "responses")
# 多账号：默认落点指向 default 账号目录（与 account_store 迁移布局一致）。
DEFAULT_ACCOUNT_DIR = os.path.join(HERE, "state", "saves", "default")

# 登录后必须推送的全量同步消息（WaitUserPreData 等待集）
LOGIN_PUSH = [
    "proto_csmsg.SC_SyncUserData",
    "proto_csmsg.SC_BUILDING_Detail",
    "proto_csmsg.SC_SECTOR_Detail",
    "proto_csmsg.SC_EFFECTOR_ResourceGenerator",
    "proto_csmsg.SC_ENDLESS_Detail",
    "proto_csmsg.SC_EXPLORATION_Detail",
    "proto_csmsg.SC_ACTIVITY_Detail",
    "proto_csmsg.SC_MainInterface_Detail",
    "proto_csmsg.SC_INTIMACY_Detail",
]

# 这些 SC 若被状态分片/覆盖层回全量会害死客户端（如 33702 活动详情），必须回空。
# 本分支无录制语料，HARMFUL_FULL 暂为空集；如需保护某 SC 可在此登记。
HARMFUL_FULL = set()            # 需要回空（而非回全量）的 SC

# 登录命令（收到任一条即触发整包登录推送）
LOGIN_CMDS = {10001, 10003, 10015}          # CS_Login / CS_ReLogin / CS_CheckVersion
CMD_PING = 10101
CMD_PONG = 10102
