#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全解锁账号跳过所有教程弹窗（2026-11-26 玩家视角补齐）。

## 三个弹窗的服务端真值（均有客户端解包 + 真机日志证据）

玩家登录后会依次遇到三类教程阻塞，全部源于 10005 ``SC_SyncUserData`` 里的
静态基线任务/引导字段，与运行中的服务进程无关：

1. **画质选择**（SettingGraph）：``LoginController.lua`` 遍历
   ``allTaskData.avgTaskDatas``，只要含 ``FirstGuideTaskId=30100``（AVG 任务），
   就弹画质选择窗。该窗只读本地 PlayerPrefs，登录链从不据此跳过，故每次冷启必弹。
   → 服务端从 ``questGroup.received`` 移除 30100 即可跳过（等价官服
   ``GR.SkipGameGuide()`` 把 30100 从 received 删掉的行为）。

2. **新手教程 / 新手行动 / 完成教学关卡**：一类是触发式引导（guide 35「新手行动」
   气泡、guide 108 等），由 ``userBrief.userBase.triggerGuidance`` 控制；另一类是
   首战引导 special task 30002/30004/30101（``LoginController:TryStartFirstBattleGuide``
   遍历 ``specialTaskDatas`` 直接进教学副本）。
   → triggerGuidance 由 ``nc_state`` 全量 55 条标 true（见 data/trigger_guide_ids.json）；
   本模块从 received 移除 30002/30004/30101 三个 special task。

3. **公众号关注礼遇页卡死**：点「新手行动」→ 活动页 → 关礼遇页。该页崩在
   ``33707 SC_ACTIVITY_Wechat_Detail`` 空帧形状（states=nil 索引崩溃），已由
   ``nc_time_patch._patch_wechat`` 回空实例修复，无需本模块介入。

## 真值与边界

* 作用范围：**账号级开关** ``write/skip_tutorial.json`` 的 ``skip=true``。
  只有显式开启的账号才裁剪；不写全局 config、不影响其他账号、不动 fresh 新号
  （真·新号走自己的渐进教程链，不能被跳过）。
* 裁剪是**幂等**的：移除的是 tutorial 任务条目，重复 patch 无副作用。
* fail-open：解析/序列化异常一律返回 None（保持原包），绝不把登录整包改坏。
"""
import os
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys_path_ok = HERE in __import__("sys").path
if not sys_path_ok:
    __import__("sys").path.insert(0, HERE)

from nc_registry import REG  # noqa: E402

STATE_FILE = "skip_tutorial"

# 教程任务 id（客户端解包 task.lua）：
#   30100  FirstGuideTaskId / AVG 任务(type=7) → 画质选择窗
#   30002  FirstBattleGuide1 (special_type=1)
#   30004  FirstBattleGuide2 (special_type=2)
#   30101  QuckEnterExploration (special_type=3)
TUTORIAL_TASK_IDS = frozenset({30100, 30002, 30004, 30101})


def enabled(store):
    """账号是否已开启「跳过所有教程」。无 store / 未建档均视为关闭。"""
    if store is None:
        return False
    try:
        st = store.load(STATE_FILE) or {}
        return bool(st.get("skip"))
    except Exception:
        return False


def set_enabled(store, skip=True):
    """开启/关闭账号级跳过教程开关，落 ``write/skip_tutorial.json``。"""
    if store is None:
        return False, "缺少账号存储"
    try:
        st = store.load(STATE_FILE) or {}
        st["skip"] = bool(skip)
        store.save(STATE_FILE, st)
        return True, {"skip": bool(skip)}
    except Exception as e:
        return False, "写跳过教程开关失败: %s" % e


def patch_sync_user_data(data, store):
    """10005 回灌：开启跳过时，从 questGroup.received 移除教程任务。

    挂在 ``_apply_patches`` 末尾（account_progress 之后），此时字节已是最终
    全解锁形态；只删 received 里的 tutorial 任务条目，其余字段原样保留。
    返回新字节；无需改动 / 未开启 / 异常均返回 None（沿用原包）。
    """
    if not enabled(store):
        return None
    cls = REG.msg_class_by_cmd(10005)
    if cls is None:
        return None
    try:
        from google.protobuf import json_format
        m = cls()
        m.ParseFromString(data)
        d = json_format.MessageToDict(m, preserving_proto_field_name=True)
        qg = d.get("questGroup") or {}
        received = qg.get("received")
        if not isinstance(received, dict):
            return None
        removed = []
        for tid in TUTORIAL_TASK_IDS:
            key = str(tid)
            if key in received:
                received.pop(key, None)
                removed.append(tid)
        if not removed:
            return None
        json_format.ParseDict(d, m, ignore_unknown_fields=True)
        return m.SerializeToString()
    except Exception as e:
        print("[!] 跳过教程裁剪失败（保持原包）: %s" % e)
        return None


def patch(sc_cmd, data, store):
    """给 ``_apply_patches`` 用的分派入口；只处理 10005。"""
    if sc_cmd != 10005:
        return None
    return patch_sync_user_data(data, store)
