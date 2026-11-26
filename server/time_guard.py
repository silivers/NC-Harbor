#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用时间字段守卫（白屏/无响应的第一道防线，2026-11-08 起）。

背景（真机实锤，见 排障说明 M 章）：
    客户端 Lua 的 ``TimeUtil:TimestampToDateString`` 最终调 ``os.date(fmt, t)``。
    Android Lua 用的是 32 位 ``time_t``，任何 ``> 2**31-1``（2038-01-19）的时间戳
    都会抛 ``bad argument #2 to 'date' (time out-of-bounds)``。异常发生在界面
    初始化的协程里 → Lua 初始化中断 → 窗口只剩底色 + 输入遮罩没撤 →
    **白屏 / 全屏按钮无响应 / 连返回键都被吞**。

    更隐蔽的一层：``ActivityFrameData:__SetData`` 会算 ``endTime = endTm + diffTime``，
    ``lifeCat!=1`` 时 ``diffTime`` 是 ``serverTm`` 或 ``createRelativeTm``（当前时间戳），
    所以即使 endTm 本身合法，相加后同样越界。官服对常驻池的正确形状是 **所有 tm=-1**，
    客户端 ``IsLtrPoolLimitTime()`` 判 ``endTime ~= -1`` 才调 os.date。

设计原则：
    * **通用**：不看具体 cmd，递归扫所有 SC 消息的标量整型时间字段（含 repeated / map / 嵌套）。
      以后任何新功能、任何新分片、任何历史录制基线，只要塞了超大时间戳，一律在出口被钳住。
    * **最小侵入**：只在发现越界/危险值时才重序列化；解析不了就原样放过（绝不改坏字节）。
    * **可观测**：返回修正明细，由 Dispatcher._emit 打印并计数，白屏时先看日志有无 [time-guard]。
    * **-1 是官方哨兵**：``-1`` 表示「无结束时间」，必须保留，不能当成越界钳成正数。

用法：
    from time_guard import sanitize_sc, safe_end_tm, MAX_LUA_TS
    out, fixes = sanitize_sc(sc_cmd, data)       # out=None 表示无改动
    python time_guard.py --scan                  # 扫描 state/sections.json 全部分片
"""
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# Android Lua 32 位 time_t 上限；超过即 os.date 抛异常。
MAX_LUA_TS = 2 ** 31 - 1                      # 2147483647 / 2038-01-19 03:14:07 UTC
# 历史上的 2100-01-01「永久」写法，出现即视为哨兵误用，改回官方的 -1。
FOREVER_HINT = 4102444800
# 本地「长期开放」用 now+30d。
# ⚠️ 故意**不**处理「32 位内但远未来」的值：基线里 bornTm=2000000000（2033）
#    是活动 WaitState 的哨兵，把它钳成 now+30d 会把 542 个未开放活动全部打开，
#    属于比白屏更隐蔽的状态污染（2026-11-08 自检实测）。远未来的 diffTime 叠加
#    风险由 refresh_time_patch 的 lifeCat!=1 → endTm=-1 领域规则负责。
GUARD_DAYS = 30

# 「长期开放」的唯一表示：固定远期常量（幂等，不随调用时刻漂移）。
# 取 **2036-12-31 23:59:59（GMT+8）= 2114351999** —— 客户端只显示
# 「活动结束时间: YYYY/MM/DD HH:MM」，取年末 23:59 让它读作「到 2036 年底」。
# 32 位 time_t 上界是 2038-01-19(MAX_LUA_TS)，留 1 年余量给 `endTm + diffTime`。
#
# 为什么**不**用 -1（官服「无限制」哨兵）做 FixedTime(lifeCat=1) 帧：
#   ActivityFrameData:__SetData:31 把 endTm=-1 解成 endTime=-1，而
#   ActDailyTaskData:RegisterActDailyRefresh:29 第一行是
#       if nextTime >= frameData:GetActivityEndTime() then return end
#   endTime=-1 ⇒ 恒真 ⇒ **带日常任务的活动永不注册刷新**。
#   （实测 activity_general_daily_task 的 17 行全是 lifeCat=1，所以只有这一档必须用
#    真时间戳；ServerTime/RoleTime 与抽卡常驻池走 -1 不受影响。）
FAR_FUTURE_TM = 2114351999                    # 2036-12-31 23:59:59 GMT+8


def far_future_tm():
    """无期限开放的终点（绝对时刻）。固定值 ⇒ 同一份字节过两次出口仍然相等（§16 幂等）。"""
    return FAR_FUTURE_TM


# ---- 账号时间基数（客户端 __SetData 的 diffTime）--------------------------
#
# ActivityFrameData:__SetData:22-31：
#     lifeCat==ServerTime(2) → diffTime = PlayerDataCenter.serverTm
#     lifeCat==RoleTime(3)   → diffTime = PlayerDataCenter.createRelativeTm
#     其余                   → diffTime = 0
# 且 endTime = endTm + diffTime（-1 才不加）。
#
# 这两个基数来自登录包 createTm（本账号 10005 基线，实测 ≈1.63e9 / 1.68e9）。
# 它们让「给个未来绝对时间」这条路直接越 32 位 time_t：
#   2114351999 + 1679518800 = 3.79e9 > 2^31-1  ⇒ os.date 崩。
# 所以 lifeCat=2/3 的 endTm 必须**按基数补偿**：endTm = 目标时刻 - diffTime。
# 基数拿不到时绝不猜（补错 = 白屏），回落官服形状 endTm=-1。
_TIME_BASE = {"serverTm": 0, "createRelativeTm": 0}
_BASE_CACHE = {"sections": None}


def set_time_base(server_tm=0, create_relative_tm=0):
    """喂入客户端 diffTime 基数（取自登录包 createTm）。"""
    try:
        _TIME_BASE["serverTm"] = int(server_tm or 0)
    except (TypeError, ValueError):
        _TIME_BASE["serverTm"] = 0
    try:
        _TIME_BASE["createRelativeTm"] = int(create_relative_tm or 0)
    except (TypeError, ValueError):
        _TIME_BASE["createRelativeTm"] = 0


def get_time_base():
    """{"serverTm": int, "createRelativeTm": int}；0 表示基数未知。"""
    return dict(_TIME_BASE)


def load_time_base(sections):
    """从 10005 基线帧的 createTm 取基数并缓存；同一 sections 对象只解析一次。

    形状与 nc_login 的 10005 基线补齐一致：sections["10005"].frames[0] 里嵌
    SC_SyncUserData，createTm = {createTm, serverTm, createRelativeTm}（字符串数字）。
    解析不到就清零（= 未知），调用方回落 -1。
    """
    if _BASE_CACHE.get("sections") is sections:
        return get_time_base()
    _BASE_CACHE["sections"] = sections
    set_time_base(0, 0)
    try:
        fr = ((sections or {}).get("10005") or {}).get("frames") or []
        node = fr[0] if fr and isinstance(fr[0], dict) else {}
        ct = None
        for k, v in node.items():
            if isinstance(v, dict) and isinstance(v.get("createTm"), dict):
                ct = v.get("createTm")
                break
        if ct is None and isinstance(node.get("createTm"), dict):
            ct = node.get("createTm")
        if isinstance(ct, dict):
            set_time_base(ct.get("serverTm"), ct.get("createRelativeTm"))
    except Exception:
        pass
    return get_time_base()

# 字段命名启发式：只在这些名字上做钳制，避免误伤 itemId / uid 之类的大整数。
TIME_NAME_RE = re.compile(r"(?i)(tm|time|date|expire|stamp|duration|deadline)")
# 反例：这些是「数量 / 编号 / 容器」，哪怕名字里带 time 也不是时间戳，别误钳。
NOT_TIME_RE = re.compile(r"(?i)(id$|num$|count$|times$|dic$|list$|idx$|index$|key$|type$)")

# protobuf 标量整型 field.type（不含 enum/bool/string/bytes/float/double）。
_INT_TYPES = frozenset((1, 2, 3, 4, 5, 6, 13, 14, 15, 16, 17, 18))
# TYPE_UINT32/UINT64/FIXED32/FIXED64 不接受负值，哨兵只能退回 0。
_UNSIGNED_TYPES = frozenset((13, 14, 7, 8))
TYPE_MESSAGE = 11
LABEL_REPEATED = 3


def _is_repeated(field):
    """兼容 protobuf 纯 Python(py descriptor.label) 与 upb(descriptor.is_repeated)。"""
    if hasattr(field, "is_repeated"):
        return bool(field.is_repeated)
    return getattr(field, "label", 0) == LABEL_REPEATED


def safe_end_tm(now=None):
    """「长期开放」结束时间：now+30 天，始终落在 32 位 time_t 内。"""
    v = int(now if now is not None else time.time()) + GUARD_DAYS * 86400
    return min(v, MAX_LUA_TS - 1)


def is_time_field(name):
    n = name or ""
    if NOT_TIME_RE.search(n):
        return False
    return bool(TIME_NAME_RE.search(n))


def _replacement(name, value, now):
    """返回 (新值, 原因)；不需要修正返回 (None, None)。"""
    if value == -1:
        return None, None                      # 官方哨兵，保留
    if value < -1:
        return -1, "非法负时间戳→-1"
    if value > MAX_LUA_TS:
        if value >= FOREVER_HINT:
            return -1, "2100式永久值→-1（os.date 必崩）"
        return safe_end_tm(now), "超出32位time_t→now+30d"
    return None, None


def _set_scalar(msg, field, index, key, new):
    """写回标量字段；返回是否成功（无符号字段不能写 -1，退回 0）。"""
    v = new
    if v == -1 and field.type in _UNSIGNED_TYPES:
        v = 0
    try:
        if key is not None:                   # map<..., 标量>
            getattr(msg, field.name)[key] = v
        elif index is not None:              # repeated 标量
            getattr(msg, field.name)[index] = v
        else:
            setattr(msg, field.name, v)
        return v
    except (TypeError, ValueError, AttributeError):
        if v == -1:
            return _set_scalar(msg, field, index, key, 0)
        return None


def clamp_message(msg, now=None, _path="", _depth=0):
    """递归钳制一个 protobuf 消息里的危险时间字段。返回修正明细 list[dict]。

    只遍历 ListFields()（已赋值字段），不改默认值、不动非时间字段。
    深度上限 24 层，防异常结构/自引用导致爆栈。
    """
    if now is None:
        now = int(time.time())
    if _depth > 24:
        return []
    fixes = []
    for field, value in msg.ListFields():
        name = field.name
        path = (_path + "." + name) if _path else name
        if field.type == TYPE_MESSAGE:
            if _is_repeated(field):
                # map 字段：value 是 MessageMapContainer / ScalarMapContainer
                if field.message_type and field.message_type.GetOptions().map_entry:
                    for k, v in list(value.items()):
                        if hasattr(v, "ListFields"):
                            fixes += clamp_message(v, now, "%s[%s]" % (path, k), _depth + 1)
                        elif is_time_field(name):
                            # map<uint32,uint32> 型时间字典（如 ignoreEndTime）：
                            # map value 的字段名叫 "value"，语义要看外层字段名。
                            new, reason = _replacement(name, v, now)
                            if reason:
                                got = _set_scalar(msg, field, None, k, new)
                                if got is not None:
                                    fixes.append({"path": "%s[%s]" % (path, k),
                                                  "old": v, "new": got, "why": reason})
                else:
                    for i, sub in enumerate(value):
                        fixes += clamp_message(sub, now, "%s[%d]" % (path, i), _depth + 1)
            elif hasattr(value, "ListFields"):
                fixes += clamp_message(value, now, path, _depth + 1)
            continue

        if field.type not in _INT_TYPES or not is_time_field(name):
            continue
        if _is_repeated(field):
            seq = list(value)
            for i, v in enumerate(seq):
                new, reason = _replacement(name, v, now)
                if reason:
                    got = _set_scalar(msg, field, i, None, new)
                    if got is not None:
                        fixes.append({"path": "%s[%d]" % (path, i),
                                      "old": v, "new": got, "why": reason})
        else:
            new, reason = _replacement(name, value, now)
            if reason:
                got = _set_scalar(msg, field, None, None, new)
                if got is not None:
                    fixes.append({"path": path, "old": value, "new": got, "why": reason})
    return fixes


def sanitize_sc(sc_cmd, data, registry=None):
    """统一出口用：解析 SC 帧 → 钳制时间字段 → 返回 (新字节 或 None, 修正明细)。

    任何解析/序列化异常都吞掉并返回 (None, [])，保证守卫本身永不影响业务。
    """
    if not data:
        return None, []
    try:
        if registry is None:
            from nc_registry import REG as registry
        cls = registry.msg_class_by_cmd(sc_cmd)
        if cls is None:
            return None, []
        msg = cls()
        msg.ParseFromString(data)
        fixes = clamp_message(msg)
        if not fixes:
            return None, []
        return msg.SerializeToString(), fixes
    except Exception:
        return None, []


def scan_sections(path=None, registry=None):
    """诊断用：扫描 state/sections.json 全部历史分片里的危险时间字段。

    返回 (分片数, 帧数, 危险字段明细)。只读，不修改任何文件。
    """
    import json
    from google.protobuf import json_format
    if path is None:
        path = os.path.join(HERE, "state", "sections.json")
    if registry is None:
        from nc_registry import REG as registry
    if not os.path.exists(path):
        return 0, 0, []
    sections = json.load(open(path, "r", encoding="utf-8"))
    found = []
    nsec = nframe = 0
    for cmd, sec in sections.items():
        cls = registry.msg_class_by_cmd(int(cmd))
        if cls is None:
            continue
        nsec += 1
        for frame in sec.get("frames", []):
            nframe += 1
            try:
                m = cls()
                json_format.ParseDict(frame, m, ignore_unknown_fields=True)
                for fix in clamp_message(m):
                    found.append(dict(cmd=int(cmd), **fix))
            except Exception:
                continue
    return nsec, nframe, found


def main():
    args = sys.argv[1:]
    if "--selftest" in args:
        # 无需 protobuf 依赖的纯函数自检
        assert safe_end_tm() < MAX_LUA_TS
        assert _replacement("endTm", 4102444800, 1790000000)[0] == -1
        assert _replacement("endTm", -1, 1790000000)[0] is None
        assert _replacement("endTm", 1790000000, 1790000000)[0] is None
        # 32 位内的远未来（如 WaitState 的 bornTm=2000000000）必须原样放过
        assert _replacement("bornTm", 2000000000, 1790000000)[0] is None
        print("[time_guard] 纯函数自检 PASS")
        return 0
    nsec, nframe, found = scan_sections()
    print("[time_guard] 扫描 state/sections.json: %d 分片 / %d 帧" % (nsec, nframe))
    print("[time_guard] 危险时间字段 %d 处（守卫会在出口自动钳制）" % len(found))
    seen = set()
    for f in found:
        key = (f["cmd"], f["path"].split("[")[0])
        if key in seen:
            continue
        seen.add(key)
        print("  cmd=%-6s %-42s %s -> %s  (%s)" %
              (f["cmd"], f["path"], f["old"], f["new"], f["why"]))
    print("[time_guard] 去重后 %d 类" % len(seen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
