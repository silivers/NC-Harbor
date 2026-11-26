#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下行线缆契约：某些 SC 的子消息**必须存在**，否则客户端 Lua 会崩。

## 为什么需要这一层

proto3 有一条规定：**空子消息不序列化**。也就是说

    m = SC_X(); m.detail.SetInParent()      # detail 存在但为空
    m.SerializeToString()                   # -> b"\\x0a\\x00"（2 字节）

而如果不调用 `SetInParent()`，`detail` 根本没上 wire，客户端反序列化后
`msg.detail` 是 **nil**。这时两种写法命运完全不同：

    if msg.detail ~= nil then ...          -- 安全
    for k,v in pairs(msg.detail.data) ...  -- pairs(nil) -> LuaException

后者会让**整个页面打不开**（不是空白，是报错吞掉点击）。真机历史里
「训练页/空间站/装备页点进去没反应」都属于这一类。

## 判据不是猜的

`tools/ops/page_audit.py` 静态扫描客户端反编译源码：
  1. 从 `RegisterNetwork(MSG_SC_x, self, proto, self.Func)` 拿消费函数；
  2. 抽函数体；
  3. 找「无保护深索引」`pairs(msg.X)` / `msg.X.Y`，X 必须是 **singular message**
     （repeated / map 在 proto3 里读出来是空容器，不会 nil —— 这条不区分会
     产生一半假阳性，第一版就是这么错的）；
  4. 函数体里在索引之前出现 `msg.X ~= nil` / `msg.X and` / `if msg.X then`
     视为已保护（Lua 短路也算，只认 `~= nil` 会漏掉 30239 那类写法）。

复跑命令：
    python tools/ops/page_audit.py --all --json

当前结果：561 个协议里 **14 个致命**，全部登记在下方 `MUST_EXIST`。

## 为什么放在 `_emit` 出口而不是各 handler 里

「必须存在」是**协议契约**，与谁构造这条包无关：handler 构造的、分片回放的、
`_gap_ack` 回显的、空包兜底的，都必须满足。放在统一出口才能一次覆盖全部四条
构造路径，也才不会出现「A 路径修了、B 路径又漏」。

与「补丁套补丁」的区别：这里**不修补任何业务语义**，只保证客户端必然会索引的
子消息在 wire 上存在（值为空）。它不会把一个错误的数值改对，只把「崩」降级成
「空数据可见」。业务正确性仍然由构造方负责。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG                # noqa: E402

# sc_cmd -> 必须出现在 wire 上的 singular message 字段
#
# 每一条都对应 page_audit 的一条 fatal 记录。不要凭感觉往里加 —— 加一条就意味着
# 「这条 SC 允许下发空数据」，请先跑 page_audit 确认客户端真的会无条件索引它。
MUST_EXIST = {
    25191: ("actData",),        # 集福抽奖：msg.actData.rewardGot / poolId
    30108: ("detail",),         # 工厂详情：msg.detail.workshopGroup
    30212: ("detail",),         # 训练入槽：pairs(msg.detail.data)
    30214: ("detail",),         # 训练结算：pairs(msg.detail.data)
    30216: ("detail",),         # 训练详情：pairs(msg.detail.data)
    30310: ("rewards",),        # 探索结算：msg.rewards.rewards
    30867: ("msgCS",),          # 宿舍串门：msg.msgCS.rooms
    30902: ("data",),           # 空间站：msg.data.data
    30932: ("detail",),         # 密钥生成器：pairs(msg.detail.autoResData)
    33603: ("reward",),         # 战令领取：ipairs(msg.reward.data)
    34607: ("message",),        # 聊天：msg.message.content
    35414: ("syncUpdateDiff",), # 活动任务提交：msg.syncUpdateDiff.resource
    37051: ("systemState",),    # 战棋开始：msg.systemState.xxx
    37053: ("systemState",),    # 战棋切换：msg.systemState.xxx
}

_stats = {"checked": 0, "filled": 0, "by_cmd": {}}


def ensure(sc_cmd, data):
    """保证 `MUST_EXIST[sc]` 里的子消息在 wire 上存在；无需改动返回原 data。

    返回 bytes（可能是原对象）。任何异常都原样返回 —— 契约层永不打断业务。
    """
    fields = MUST_EXIST.get(int(sc_cmd)) if sc_cmd is not None else None
    if not fields:
        return data
    _stats["checked"] += 1
    try:
        cls = REG.msg_class_by_cmd(sc_cmd)
        if cls is None:
            return data
        m = cls()
        if data:
            m.ParseFromString(data)
        touched = []
        for name in fields:
            if name not in m.DESCRIPTOR.fields_by_name:
                continue
            if m.HasField(name):
                continue
            getattr(m, name).SetInParent()
            touched.append(name)
        if not touched:
            return data
        _stats["filled"] += 1
        _stats["by_cmd"][int(sc_cmd)] = _stats["by_cmd"].get(int(sc_cmd), 0) + 1
        return m.SerializeToString()
    except Exception:
        return data


def stats():
    return dict(_stats)


def coverage():
    """给运维/文档用：{sc: (枚举名, 字段)}"""
    out = {}
    for sc, fields in MUST_EXIST.items():
        fq = (REG.fq_of(sc) or "").replace("proto_csmsg.", "")
        out[int(sc)] = (fq or "?", fields)
    return out
