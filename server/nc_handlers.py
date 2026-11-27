#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
消息处理器：把客户端请求 cmd_id 映射为一条或多条响应帧。

【回放-free · 服务端骨架】
旧版 Dispatcher 只按 proto 定义"凭空构造"空消息 —— 客户端拿到一堆空 Detail 会卡死。
现在改为 **状态驱动**：从本地存档（PlayerState）按协议命令实时编码响应，不再回放任何
录制字节；proto 空消息作为兜底，保证客户端不至于挂起。

响应来源（优先级从高到低）：
  1. P4 写类 handler   升级/换肤/收菜/誓约/指挥技能等真正落盘并回显
  2. P3 状态应答       read_handlers.StateReplier 从 PlayerState 编码读类 SC
  3. responses/<ENUM>.json   人工覆盖模板（扩展点，当前为空）
  4. proto 空消息     兜底（ret=0 即成功，不至于挂起）

seq 语义（full.pcap0 实测校准）：
  上行 seq = 客户端请求计数器（CS_PING 恒为 0）
  下行 seq = **服务端自己的全局帧计数器**，每个下行帧都占号（PONG、推送也占）
  → 本 Dispatcher 维护 self.seq 单调自增，绝不复用请求 seq
    （旧版回显请求 seq 是断连嫌疑之一）

WaitUserPreData 等待集（来自反编译源码，逐字抄录）：
    SC_SyncUserData, SC_BUILDING_Detail, SC_SECTOR_Detail,
    SC_EFFECTOR_ResourceGenerator, SC_ENDLESS_Detail, SC_EXPLORATION_Detail,
    SC_ACTIVITY_Detail, SC_MainInterface_Detail, SC_INTIMACY_Detail
"""
import os
import sys
import json
import time
import traceback

import time_guard as tg                           # noqa: E402  通用时间守卫（白屏第一道防线）
import ledger                                     # noqa: E402  可追溯性账本（请求上下文）
import state_journal                              # noqa: E402  P1 散点状态写盘出口
import open_scope as osc                          # noqa: E402  通用「开放域」框架（卡池/活动/后续内容域）

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from nc_registry import REG                      # noqa: E402
from google.protobuf import json_format          # noqa: E402
import exploration as explr                      # noqa: E402
import expl_formation                             # noqa: E402  30301/30312 真实编队回灌
import lottery_handler as lh                       # noqa: E402  B 方案：LOTTERY 抽卡本地演算
import domain_handlers as dh                       # noqa: E402  B 方案：芯片/扫荡/探索/宿舍四域本地演算
from nc_common import (                          # noqa: E402
    CMD_PING, CMD_PONG, DEFAULT_ACCOUNT_DIR, DEFAULT_LOTTER_OPEN,
    DIFF_FLAG_HERO, DIFF_FLAG_LOTTERY, DIFF_FLAG_RESOURCE,
    DOMAIN_CALC_ROUTES, FOREVER_DAYS, FOREVER_TM, HARMFUL_FULL, LOGIN_CMDS,
    LOGIN_PUSH, RESP_DIR, _activity_visible, _tlog, _tlog_tcp, forever_tm,
)
from nc_dispatch import DispatchMixin          # noqa: E402
from nc_login import LoginMixin                # noqa: E402
from nc_recharge import RechargeMixin          # noqa: E402
from nc_time_patch import (                    # noqa: E402
    TimePatchMixin, refresh_time_patch,        # noqa: F401  re-export 给 NH.refresh_time_patch
)


# ---------------------------------------------------------------- 探索官服基线
def _exploration_base():
    """官服 `SC_EXPLORATION_Detail.detail` 模板（11 段子消息，来自 2026-11-12 抓包）。

    可关闭检查的数据来源：官服 detail 里 epNext/epBackpack/epBuff/epRoleStc/epRoleDyc/
    epStc/epClock/epCommon 都是**常量级**模板（关卡元信息 + 队伍面板），
    与具体进度无关；epMap/epOp/epGrid 才是进度，运行时由本地会话覆盖。
    实现在 `feature_restore.exploration_base()`（写类 handler 也要用同一份）。
    """
    import feature_restore as _fr
    return _fr.exploration_base()







# 当前 Dispatcher 实例（patcher 需要读分页声明；单服务端单实例，全局引用即可）
dispatcher_ref = None


def hexdump(b, limit=256):
    b = b[:limit]
    out = []
    for i in range(0, len(b), 16):
        chunk = b[i:i + 16]
        h = " ".join(f"{c:02x}" for c in chunk)
        a = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        out.append(f"{i:08x}  {h:<47}  {a}")
    return "\n".join(out)


class Dispatcher(DispatchMixin, TimePatchMixin, LoginMixin, RechargeMixin):
    """数据驱动的 stub 调度器。

    handle(cmd_id, payload) -> [(resp_cmd, payload, seq), ...]
    """

    def __init__(self, state, resp_dir=RESP_DIR, verbose=True,
                 # —— 多账号存档：以下路径都按「当前激活账号」传入，缺省沿用全局布局 ——
                 skin_state_path=None, write_base=None, sections_path=None,
                 unlock_paths=None):
        self.state = state
        self.resp_dir = resp_dir
        self.verbose = verbose
        # 账号级皮肤状态文件（换装落盘 / 登录注入都用它）
        self.skin_state_path = skin_state_path or self.SKIN_STATE
        # 账号级写类落盘目录（P4 写类 + 充值账本都落这里）
        self.write_base = write_base
        # 多账号：探索会话落在当前账号 write/ 下，避免切号串档（多账号设计）
        # 旧版是 server/expl_session.json 全局文件；不传 write_base 时保持兼容。
        self.expl_session_path = (os.path.join(write_base, "expl_session.json")
                                  if write_base else explr.SESSION_PATH)
        self.overrides = self._load_overrides()
        # ---- P1 全解锁注入：把本地存档基线补成全内容存档 ----
        # 基线档案仅覆盖部分内容（约 55 角色 / 17 皮肤组 / 310 剧情），配置表里有完整 93 / 536 / 2139，故需注入补齐。
        self.unlock_injector = None
        self.unlock_cfg = getattr(state, "cfg", {}).get("unlock", {}) or {}
        # 通用开放域：登录时按账号级 sections 算一次，30059 与 33702 共用同一份
        # 开放池集合，避免「活动帧开了但抽卡详情没数据」的错配。
        self.sections_path = sections_path
        self.open_scopes = {}
        self.open_ids = {}
        for _d in ("lottery", "activity"):
            try:
                self.open_scopes[_d] = osc.resolve(_d, self.unlock_cfg)
                self.open_ids[_d] = osc.open_ids(_d, self.unlock_cfg,
                                                 self.sections_path)
            except Exception as _e:
                self.open_scopes[_d] = None
                self.open_ids[_d] = frozenset()
                print("[!] open_scope %s 初始化失败: %s" % (_d, _e))
        try:
            u = self.unlock_cfg
            if u.get("inject", True):
                from unlock_inject import UnlockInjector
                up = dict(unlock_paths or {})
                # 隔离兜底：调用方只给了 write_base、没给 unlock_paths 时
                # （自检/临时账号最常见），角色存档必须跟着 write_base 走。
                # 否则 UnlockInjector 会用**默认账号**路径：不只读到别人的进度，
                # 登录期的角色状态 seed 还会写进 default —— 2026-11-23 门禁里
                # 的 `doctor` 账本告警就是这么来的。
                if write_base:
                    for _k, _f in (("hero_skills", "hero_skills.json"),
                                   ("hero_stars", "hero_stars.json"),
                                   ("hero_levels", "hero_levels.json"),
                                   ("hero_potentials", "hero_potentials.json"),
                                   ("hero_specweapons", "hero_specweapons.json")):
                        up.setdefault(_k, os.path.join(write_base, _f))
                # 路线 B：真·新号整体停全解锁注入 —— 新号底子已在建号时
                # seed_fresh_sections 落盘裁剪，注入器再补 93 角色会冲回老号。
                # fresh 只在建号时设、运行中不变；Dispatcher 切号会重建，
                # 故构造期读一次即可。读失败 fail-open（按老号注入，保持兼容）。
                _fresh = False
                if write_base:
                    try:
                        import account_progress as _AP
                        from feature_restore import FeatureStore as _FS
                        _fresh = bool(_AP.load(_FS(write_base)).get("fresh"))
                    except Exception as e:
                        print("[!] fresh 判定失败（按老号注入）: %s" % e)
                self.unlock_injector = UnlockInjector(
                    level=int(u.get("hero_level", 70)),
                    star=int(u.get("hero_star", 5)),
                    potential=int(u.get("hero_potential", 0)),
                    inject_chapters=bool(u.get("all_chapters", True)),
                    flags=u, sections_path=self.sections_path, fresh=_fresh,
                    **{k: v for k, v in up.items() if v is not None}
                )
        except Exception as e:
            print(f"[!] 全解锁注入器未启用: {e}")
        self.patcher = self._apply_patches    # 修正录制字段 + 全解锁注入

        # ---- post_push：购买/消费类请求应答后补推资源同步（Go 版迁移时序）----
        # P3(2026-11-15)：不再是「买了不花钱」。旧版推 sections.json 里烧死的
        # 9999999 静态满值帧，与货币语义 3.0 冲突；现由 _dispatch._post_push
        # 推 LiveState.res_diff_payload() 的扣后真实余额。这里只保留 12 个键的
        # 刷新时序（客户端 HandleDiff 依赖），不承载任何「满值」语义。
        self.post_push = {}
        try:
            self.post_push = getattr(state, "cfg", {}).get("post_push") or {}
        except Exception:
            pass
        if self.post_push:
            print(f"[*] post_push 已启用: {len(self.post_push)} 个消费/支付 CS "
                  f"-> 补推真实余额（不刷满）")

        # ---- 有效 diff 白名单 = 静态清单 ∪ post_push 声明的下行 SC ----
        # post_push 推的帧全是我们自己构造的（res_diff_payload / build_write_ack），
        # 漏登记就会被通用 ClearField 抹成残包 —— 而「配置里加了 post_push、
        # 忘了往白名单加一行」是零报错的静默故障。从配置派生，堵掉这一类。
        # 静态清单仍是主来源（写类 handler 自己构造 diff 的情况配置里看不到）。
        self.DIFF_KEEP_CMDS = set(type(self).DIFF_KEEP_CMDS)
        for _scs in (self.post_push or {}).values():
            for _sc in (_scs if isinstance(_scs, (list, tuple)) else [_scs]):
                try:
                    self.DIFF_KEEP_CMDS.add(int(_sc))
                except (TypeError, ValueError):
                    pass

        # ---- 回放白名单：写类 CS 默认不回放官服字节（2026-11-19 收口）----
        # 默认空；确有写类协议必须回放官服帧时按 CS 显式列出，别放宽
        # LoginMixin.REPLAY_READ_TOKENS（原因见那段注释）。
        self._replay_write_allow = set()
        try:
            raw = (getattr(state, "cfg", {}) or {}).get("replay", {}).get("write_allow") or []
            self._replay_write_allow = {int(x) for x in raw}
        except Exception:
            pass
        if self._replay_write_allow:
            print("[*] 回放写类白名单: %s" % sorted(self._replay_write_allow))

        # ---- P0 实时状态：关卡进度 / 背包货币 / 密钥体力 ----
        # 必须在 P3/Writers 之前构造：两者都要把状态覆盖到自己的回包上。
        self.live = None
        try:
            from live_state import LiveState
            self.live = LiveState(
                base=write_base, sections_path=sections_path,
                cfg=getattr(state, "cfg", {}) or {}, verbose=self.verbose)
            print("[*] 实时状态层就绪: " + self.live.summary())
        except Exception as e:
            print(f"[!] 实时状态层未启用（关卡/背包/密钥不落盘）: {e}")

        # ---- P3 读类 handler：按 PlayerState 编码回包（替代回放字节）----
        # 只在 config.state_first 打开时启用；无分片或编码失败自动回退 proto 空消息。
        self.state_replier = None
        try:
            if getattr(state, "cfg", {}).get("state_first", True):
                from read_handlers import StateReplier
                sr = StateReplier(path=sections_path, live=self.live)
                if sr.load():
                    self.state_replier = sr
                    print(f"[*] P3 状态应答已启用: {len(sr.sections)} 个 SC 分片")
                else:
                    print("[*] P3 状态应答未启用（无 sections.json）")
        except Exception as e:
            print(f"[!] P3 状态应答初始化失败，回退 proto 空消息: {e}")

        global dispatcher_ref
        dispatcher_ref = self
        self.seq = 0                 # 服务端下行帧计数器（独立，不复用请求 seq）
        self.stats = {"hit_proto": 0, "miss": 0,
                      "login": 0, "ping": 0, "encrypted_req": 0,
                      "time_guard_fixes": 0}

        # P4 写类 handler：升级/编队/收菜/誓约/指挥技能等真正落盘并回显。
        # 探索战斗类只落盘、不改应答（语义未取证，不能破坏已验证的战斗循环）。
        self.writers = None
        try:
            from write_handlers import WriteHandlers
            uc = getattr(state, "cfg", {}).get("unlock", {}) or {}
            self.writers = WriteHandlers(REG, self._emit, base=write_base,
                                         star_baseline=int(uc.get("hero_star", 5)),
                                         potential_baseline=int(uc.get("hero_potential", 0)),
                                         verbose=self.verbose,
                                         live=self.live,
                                         sections_path=self.sections_path,
                                         hero_full=self._hero_full_snapshot,
                                         role=state.login_role)
        except Exception as e:
            print(f"[!] P4 写类 handler 未启用: {e}")

        # ---- 支付系统 4.0：商品目录 + 审计流水 + live 背包余额（增量发放，登录不回填）----
        self.recharge = None
        self.recharge_rewards = {}
        self.pay_catalog = None
        try:
            from recharge import RechargeLedger, load_rewards
            self.recharge = RechargeLedger(write_base)
            self.recharge_rewards = load_rewards()
            print(f"[*] 支付账本就绪（落点 {self.recharge.path}）")
        except Exception as e:
            print(f"[!] 支付账本初始化失败: {e}")
        try:
            import pay_catalog
            self.pay_catalog = pay_catalog.get_catalog()
            print(f"[*] 商品目录就绪（按实际内容发放）: {self.pay_catalog.stats()}")
        except Exception as e:
            print(f"[!] 商品目录初始化失败（回退 __default__）: {e}")









    def _dorm_fight_create_room(self, payload):
        """20108 CS_PVP_Test_CreateRoom -> 20104 SC_FIGHT_CreateRoomNtf{ret=FUNCTION_NOT_OPEN}.

        ## 为什么必须**回一帧**，不能静默丢（BUG-05）

        客户端 `DormFightNetworkCtrl:CS_PVP_Test_CreateRoom`（反编译 231-237 行）
        发完立刻 `cs_WaitNetworkResponse:StartWait(20108, 20104)` —— 它在等
        **20104**（SC_FIGHT_CreateRoomNtf）。服务端零响应 → StartWait 默认 12 秒
        超时 → 「宿舍对战开房」卡 12 秒才提示，比「明确不支持」体验更差。

        回 `ret = FUNCTION_NOT_OPEN(-10100)` 后，回调
        `SC_FIGHT_CreateRoomNtf`（239-244 行）第一行就 `msg.ret ~= None` →
        `ShowSCErrorMsg` + `RemoveWait`，立刻给出明确提示。

        ## 诚实边界

        这不是「实现宿舍对战」，只是把**静默超时**换成**明确拒绝**。真正的建房
        需要 P3 PvP 那套房间服务（roomId/PvpAddr/token + 独立战斗通道），本服
        没有；也不要为了让 ret=0 好看而回空房 —— 那会让客户端拿 roomId=0 继续走
        `RecvPvpCreateRoom`，失败点被推迟到更难查的地方。
        """
        # proto_csmsg_ErrorCode.FUNCTION_NOT_OPEN
        FUNCTION_NOT_OPEN = -10100
        body = b""
        try:
            cls = REG.msg_class("proto_csmsg.SC_FIGHT_CreateRoomNtf")
            m = cls()
            m.ret = FUNCTION_NOT_OPEN
            body = m.SerializeToString()
        except Exception as e:
            # 兜底：ret 是 field 4 / varint。proto3 的 int32 负数按 64 位补码
            # 编成 10 字节 varint —— 不要用 struct.pack('<i')，那是定长 4 字节，
            # 客户端会解成垃圾。
            print(f"[!] 20104 构造失败，改用裸 varint: {e}")
            v = FUNCTION_NOT_OPEN + (1 << 64)
            out = bytearray()
            while True:
                b = v & 0x7F
                v >>= 7
                out.append(b | 0x80 if v else b)
                if not v:
                    break
            body = b"\x20" + bytes(out)      # tag = (4 << 3) | 0
        r = self._emit(20104, body, "dorm_fight_create_room")
        return [r] if r else []

    def _chat_message(self):
        """CS_CHAT_Message -> 回 ret=0 的 SC_CHAT_Message。

        实测（2026-10-09）：回 0B 空包会让客户端 Lua 解析失败并在 ~13 秒后断连，
        而 P0「已知明文攻击」需要连发多条不同长度的上行来采密文，客户端必须在线。
        故这里必须回一个合法包（ret=0）。

        ⚠️ **必须走 `_emit`**（BUG-10）：这是「所有 SC 唯一出口」的例外，
        早期直接返回 `[(34607, bytes)]` 两元组，于是这条应答逃过了
        seq 编号、`time_guard`、`wire_contract`、patcher 四道关。现在 34607
        没有时间字段也不在契约表里，看起来无害 —— 但后来者照抄这个写法，
        就会把一条本该被守卫的帧送出去。`_emit` 返回三元组 `(cmd, body, seq)`，
        与其它 handler 的 out 形状一致。
        """
        try:
            msg = REG.msg_class("proto_csmsg.SC_CHAT_Message")()
            r = self._emit(34607, msg.SerializeToString(), "chat")
            return [r] if r else []
        except Exception:
            try:
                r = self._emit(34607, b"\x08\x00", "chat_fallback")
                return [r] if r else []
            except Exception:
                return []


    # ------------------------------------------------------------ P3 状态应答
    # 这些 cmd 有专门 handler（语义依赖请求内容或运行时状态），
    # 绝不能让状态分片把它们覆盖掉（30047 尤其：默认空值会冲掉用户选的皮肤）。
    STATE_SKIP = {10002, 10005, 10102, 30047, 30302, 30312,
                  30305, 30324, 30330, 30402}
    # 30702 已于 2026-11-19 移出：它当初进来是因为「只回 30702 不带分页帧 →
    # WaitAthDetailBatch 收不齐 → 12s 断连」。现在 `_state_reply` 走
    # `_patch_ath_blobs` 会把 30728 的真实分页帧一并下发（batchSize 与帧数一致），
    # 收得齐，所以可以放行 —— 否则装备页永远是空包。
    # 10102=SC_PONG：心跳有专属实现（必须带当前 tk），不能让静态分片顶掉。

    # P4 写类 / post_push 自己精心构造的 syncUpdateDiff，必须保留，不能清：
    #   30047=换肤(皮肤全靠 diff.hero.update[hero].basic.skinId 生效)、
    #   30030=升级等级、30012=资源刷新(买不花钱，内嵌 9999999)、
    #   10103=假充值回包(SC_RECHARGE_ConfirmRewards，内嵌满货币 diff)。
    # 下面「通用清空」会把这类「携带状态」的 diff 一并抹掉 → 换肤/升级/买不花钱
    # 当场失效（2026-10-11 实测：换肤 30047 的 skinId 全在 diff 里，被清后换了没反应）。
    # 10103 同理：不清空则离线 RMB 购买经 W4 假充值后「免费到账」的货币增量被吞掉。
    # 这些 SC 自己构造/携带的 syncUpdateDiff **必须原样保留**：
    #   30012 资源增量、30030 ？、30047 换肤、10103 充值奖励确认
    #   30052/30054 抽卡单抽/十连 —— 抽到的东西只有靠这条 diff 才会进背包
    #     （客户端 LotteryNetworkCtrl:OnRecvExecTen 里 `NetworkManager:HandleDiff(msg.syncUpdateDiff)`），
    #     漏了它就会出现「界面上抽到了、背包里没有」。
    # P0 剧情结算（E1/E2）：这四个 SC 的 syncUpdateDiff 是**业务载荷本身**
    # （quest.delete/update 驱动主线推进，resource 发首通奖励），不是录制基线
    # 里那种「引用不存在实体」的陈旧 diff。通用清理逻辑必须放行，否则
    # story_handler 刚构造好的 diff 会在 _emit 出口被 ClearField 抹掉，
    # 客户端又退回「ret=0 空壳」= 剧情播完没反应。
    # ⚠️ 所有「handler 自己构造 syncUpdateDiff」的 SC 都必须在这里登记，
    #    否则 `_emit -> _apply_patches` 会 ClearField 抹掉（PITFALLS R 章）。
    #    37057 按 proto 没有 syncUpdateDiff 字段，登记只是表明「不要动它」，
    #    它的奖励走独立 30012 帧（已在白名单里）。
    DIFF_KEEP_CMDS = {30012, 30030, 30047, 10103, 30052, 30054,
                      # 抽卡另两条入口（2026-11-16）：30057 特殊单抽 / 30066 自定义
                      # 数量抽。它们的 syncUpdateDiff 是自己构造的（券扣除 + 入包
                      # + lottery 统计），漏登记会被通用 ClearField 抹成 7B 的
                      # 「只有 elem」——单测 handler 看不出来，只有走
                      # Dispatcher.handle 才复现（与 25155 / 32509 同一类坑）。
                      30057, 30066,
                      # 分享奖励（2026-11-16）：30631 的 syncUpdateDiff 是
                      # `backpack.grant` 自己造的 resource diff，另有「今日已领满」
                      # 分支靠空 `syncUpdateDiff.SetInParent()` 把包从 0B 撑到 2B
                      # （ret=0 是 proto3 默认值，不序列化 ⇒ 裸空包 = 0 字节，
                      # 客户端 `objList.Count ~= 1` 直接 error）。两种情况都要保留。
                      30631,
                      # 推荐编队 33422/33424：账号无英雄时 data 为空、ret=0 也是
                      # proto3 默认值，只能靠空 syncUpdateDiff.SetInParent() 把包
                      # 撑到 2B（否则 0B = 客户端等 12s 超时）。不登记会被通用
                      # ClearField 抹回 0B —— 与 30631 同款坑。
                      33422, 33424,
                      # 集福抽奖 25191：SC 自带 syncUpdateDiff（背包消耗 + 奖励
                      # resource diff），漏登记会被通用 ClearField 抹成残包 →
                      # 客户端 HandleDiff 拿不到余额更新、背包数字不刷。
                      25191,
                      31022, 31024, 30234, 30239,
                      26419, 29009, 30028, 37057,
                      # 专武三兄弟（25151 解锁 / 25153 升阶 / 25155 强化）：
                      # 它们的应答**只有** syncUpdateDiff.hero.update[hid]，
                      # 落进下面「通用清 diff」后整包变 0B → 客户端什么都没收到 →
                      # 「武装印记解锁/强化后界面不即时刷新」（真机 25155 稳定 0B，
                      # 日志里能复盘：Response.build 成功 47B，_emit 出来的却是 0B）。
                      25151, 25153, 25155,
                      # 档案室专用 SC：保留 syncUpdateDiff，避免后续带 diff 的
                      # 奖励结算被 _apply_patches 的通用清理整包 ClearField。
                      30049, 31221, 31223, 31225,
                      # 人形养成剩余项（feature_hero_growth.py）+ 天赋即时刷新：
                      # 30026/30032/30041 自带 hero/resource diff，34528/34533 自带
                      # heroTalent diff；被通用清 diff 抹掉后界面「点了没反应」。
                      30026, 30032, 30041, 30043, 34528, 34533, 34530,
                      # 技能升级 30037（2026-11-23）：回包改为带完整
                      # hero.update[hid].skill.data（基线 + 本次升级）。客户端
                      # `HeroNetworkCtrl:On_SC_HERO_SkillUpgrade` 只做
                      # HandleDiff(msg.syncUpdateDiff)；被通用清 diff 抹掉就
                      # 退化成「技能升级点了没反应」，且单测 handler 看不出来。
                      30037,
                      # 升星 30035 / 潜能 30045（2026-11-19）：改为**扣材料**后，
                      # 应答必须同时带 hero.update[hid].basic 与 resource.backpack
                      # updates，否则被通用清 diff 抹成 0B —— 客户端
                      # `_GetHeroStarDiffData` 里 `msg.syncUpdateDiff.hero == nil`
                      # 直接 error("star up don't have heroDiff")，页面卡住。
                      30035, 30045,
                      # 圣灵（妖精）8 条写类 SC：客户端 FairyNetworkCtrl 每个
                      # handler 都 HandleDiff(msg.syncUpdateDiff)，服务端回带
                      # flag[53] + fairy.data 才能即时刷新；被通用清 diff 抹掉
                      # 就退化成「归返/进阶/改名点了没反应」。
                      29003, 29005, 29007, 29012, 29014, 29016, 29018,
                      29020,
                      # 探索战斗结算 30324：自带 syncUpdateDiff（flag[7] + epOp/
                      # epGrid）与 showRewards，被通用清 diff 后整包只剩 showRewards
                      # → 客户端 chipList 为空、选芯片界面 error。
                      # 30305=EXPLORATION_Select 应答：官服同帧 269B，**整包只有**
                      # syncUpdateDiff{flag{7} + epMap/epOp/epGrid}（见
                      # analysis/official_20261114/30305_down_*.json）；本地
                      # ExplorationState.select() 也构造同一形状，但 30305 漏登记
                      # → 被清成 0B → 点格子客户端收不到 epOp/epGrid，
                      # 探索地图「点了没反应」。与 30324/30330 属同一类遗漏。
                      30324, 30330, 30305,
                      # 探索换层 30308：客户端 SC_EXPLORATION_NextFloor 自身只
                      # HandleDiff，但紧随其后的 SC_EXPLORATION_SyncUpdateDiff
                      # 会按 lastSendDataList 顶部类型回调
                      # `OnEnterNextSectionExploration(msg)` →
                      # `epMapData:InitMapData(msg.epMap, msg.epNext, op)`。
                      # diff 被清成 0B 就换不了层（停在本层，走不动）。
                      30308,
                      # 礼包领取 SC_Gift_Buy：道具付费礼包靠 rewards + resource
                      # diff 当场结算（RMB 礼包只回 ret=0，由 10103 发，避免双份）。
                      34501,
                      35410, 35412, 35420, 35422,
                      # 限时周问答 35231/35233（activity_answer）：35233 的
                      # rewards + syncUpdateDiff.resource 是真发货回包，被通用
                      # 清 diff 抹掉就退化成「弹奖励但背包不涨」（同 35414 坑）。
                      35231, 35233,
                      # 自包含发奖三条（feature_grant，2026-11-15）：应答带
                      # syncUpdateDiff.resource（绝对余额）+ flag[16]，被通用清
                      # diff 抹掉就退化成「碎片赎回/好感赠送/活动抽奖点了没反应」。
                      34543, 31004, 35702,
                      33313, 29309,
                      # 无尽塔结算 32503：塔战要把 `dungeonTower.update`（层进度）
                      # 当场回显，被通用清 diff 抹掉后客户端停在旧层
                      # （官服同帧 flag{16,11,29}，29=dungeonTower）。
                      32503,
                      # 无尽塔竞速领奖 35007（FAKE-05，2026-11-22）：按
                      # dungeon_tower_racing[towerId][rewardId] 真发货后，应答内嵌
                      # syncUpdateDiff.resource（绝对余额）。清掉后「弹窗有、背包不加」。
                      35007,
                      # 强化抽卡 29305（FAKE-03，2026-11-22）：按真实卡池抽取后，
                      # 应答带 rewardCards(map) + syncUpdateDiff.resource（扣券+入包
                      # 的绝对余额）。登记前抽卡动画有、卡不进包。
                      29305,
                      # 副本进入 32509：官服带 flag{16,5,14} + effectorRG.autoRg
                      # （钥匙恢复计时）+ resource.backpack（余额绝对值）。
                      # 不清白名单时 fill 出来的 47B 会在 _apply_patches 里被
                      # ClearField 抹成 0B —— 单测 handler 看不出来，只有走
                      # Dispatcher.handle 才能复现（本轮实测）。
                      32509,
                      # 背包 4 条（30014/30016/30018/30020）：客户端
                      # CollectDiffReward 只认 syncUpdateDiff.resource.backpack，
                      # 被清 diff 后「用了道具没得到东西」。
                      30014, 30016, 30018, 30020,
                      # 商店购买 30254：ShopNetworkCtrl:SC_STORE_Purchase 第一行
                      # HandleDiff(msg.syncUpdateDiff)，紧接着 AddWaitData 的回调
                      # 同步执行 _ConvertCoinAndBuy 的 buyFunc() 校验道具余额。
                      # 内嵌 resource diff 若被清掉 → 真机「买了家具币兑换不了」；
                      # 只补推独立 30012 来不及（且不带 flag）。
                      30254,
                      # 批量购买 30261：同一条客户端链
                      # （SC_STORE_Purchase_Batch 第一行 HandleDiff），
                      # data 是 repeated shelf、diff 内嵌，清掉同样白买。
                      30261,
                      # 活动领奖 12 条（activity_claim 引擎，2026-11-19）：
                      # 赛季 38001/38003/38005、嘉年华 25084/25086/25091、
                      # 阵营令牌 33753/33755 与 Lite 33763/33765、
                      # 通用任务战令 26431/33222。应答主体是
                      # `rewards + syncUpdateDiff.resource`，被通用 ClearField
                      # 抹掉就退化成「领奖弹窗不出现、余额不刷新」。
                      38001, 38003, 38005, 25084, 25086, 25091,
                      33753, 33755, 33763, 33765, 26431, 33222,
                      # 任务/成就/周常 6 条：30232/30237 只有 quest diff，
                      # 30241/30507/30526 带 rewards + resource，30524 只有
                      # resource。任何一条被清 diff 都会「点了没反应」。
                      # P2 追加 30504：领成就等级奖的应答自带
                      # flag[2]+achievement.levelRewradsPicked 全量已领档位。
                      30232, 30237, 30241, 30504, 30507, 30524, 30526,
                      # 邮件三条新补的：30605/30609 是既有已读/删除，
                      # 30618 收藏、30616 一键删除都**只有** mail diff
                      # （30618 实测被清成 0B → 收藏图标不亮）。
                      30605, 30609, 30616, 30618,
                      # 邮件领取两兄弟 30607 / 30611（2026-11-19）：它们带
                      # `mail.update[uid]`（status=Received + att.received）让邮件
                      # 当场变灰/从列表移走。漏登记 → 通用清 diff 把 mail 段抹掉，
                      # 只剩 rewards，客户端 `HandleDiff(nil)` 直接 return ⇒
                      # 「领了奖励，邮件还在」= 玩家以为没领到。
                      30607, 30611,
                      # 建筑 5 条：应答只有 diff.building（客户端
                      # OnRecvBuildingSyncUpdateDiff 是建筑状态唯一入口），
                      # 清掉就是「建造/升级点了没变化」。
                      30072, 30074, 30076, 30083, 30087,
                      # 扇区/通行证/里程碑/商店 6 条：30276 带 sector diff、
                      # 30281/33603/30641/30643 带 rewards + resource、
                      # 30256 带 CommonStore data。全部自构，清掉即空包。
                      30276, 30281, 33603, 30641, 30643, 30256,
                      # 战令购买/买经验（2026-11-19 全链路补齐）：
                      #   33608 买经验应答带 battlepass{lv,exp}+resource 扣费 diff；
                      #   33609 SC_BATTLEPASS_Changed_Ntf 是购买解锁的**唯一**
                      #   刷新通道（33606 proto 只有 ret/id，塞不下 diff），客户端
                      #   `BattlePassNetworkCtrl:SC_BATTLEPASS_Changed_Ntf` 会
                      #   HandleDiff + Broadcast(BattlePassBuy)。
                      # 漏登记会被通用 ClearField 抹成空包 →「买了不解锁/
                      # 升级不刷新」。33606 无 diff 字段，无需登记。
                      33608, 33609,
                      # 加工厂 7 条：应答只有 diff.factory（客户端
                      # FactoryController:HandleFactoryDiff 是车间生产状态的唯一
                      # 入口，key 是 roomIndex<<32|uid）。清掉就是「点了生产没反应」。
                      30104, 30111, 30113, 30115, 30117, 30119, 30121,
                      # 探索局内 15 条 + ATH 芯片 7 条真实状态机（2026-11-15）：
                      # 应答自带 syncUpdateDiff{flag[7], exploration.*} /
                      # {flag[3], ath.*}，被通用清 diff 抹掉就退化成「点了没反应」，
                      # 且重连详情回灌的状态也当场看不出来。
                      30316, 30338, 30342, 30344, 30346, 30348,
                      30364, 30366, 30368, 30408, 30410,
                      30454, 30462, 30464, 30466,
                      30705, 30707, 30711, 30717, 30721, 30734, 30738,
                      # 一键装配/卸载（2026-11-24 方案①）：30725/30727 现在带
                      # 完整芯片 updateAth（30728 抓包真值），漏登记会被通用
                      # ClearField 抹回空包 → 客户端「自动装配无效」。
                      30725, 30727,
                      # 配置发奖三条（feature_config_grants，2026-11-21）：
                      # 35414/29325 是纯 ack，奖励靠 syncUpdateDiff.resource
                      # 承载；29317 还有 rewards MAP。被通用清 diff 抹掉就
                      # 退化成「弹奖励但背包不涨」（35413 的 BUG-02 假成功）。
                      29317, 35414, 29325,
                      # 活动小游戏真发货三条（feature_activity_gaps，P0-01
                      # 2026-11-22）：35221 Flappy 结算 / 38006 小游戏领奖 /
                      # 25200 寻宝挖掘。handler 按配置真入包并内嵌
                      # syncUpdateDiff.resource（flag[16]）；漏登记会被通用
                      # ClearField 抹成 0B，退化成「弹奖励不发货」。
                      35222, 38007, 25201,
                      # 历史活动积分领奖 25104/25105（ActivityHistoryTinyGame）：
                      # 与上面三条同源，按 activity_tiny_game_point 档位真入包后
                      # 把 resource diff 内嵌进 25105；漏登记会被清成「弹奖不发货」。
                      25105,
                      # 宿舍舒适度领奖 30842（FAKE-02 修正 2026-11-22）：
                      # 应答只有 ret+syncUpdateDiff，按档真发货后把 resource
                      # 绝对值灌进 diff；客户端 DormNetworkCtrl:234 第一行
                      # HandleDiff，漏登记会被清成 0B → 弹窗不涨包。
                      30842,
                      # 探索基金 33611/33613（2026-11-24）：Buy 回显和 Take
                      # 真发货都内嵋 syncUpdateDiff.activityExploreFund
                      # (flag[50]) + resource；漏登记被通用 ClearField 抹掉
                      # → 解锁位/领取掩码不回灌，客户端
                      # 「买了不解锁/领了不变灰」。
                      33611, 33613}

    def _activity_single(self, payload):
        """33744 -> 33745：按 actFrameId 投影出「单活动详情」。

        构造逻辑全部在 ``activity_single.py``（独立模块，便于自检与替换）；
        这里只负责解码请求 id + 走统一出口 ``_emit``（补丁链 / 时间守卫 /
        seq 一个都不能少）。返回 None 表示不接管，交回通用空消息兜底。
        """
        try:
            import activity_single as _single
            frame_id = _single.decode_request(payload)
            data = _single.build(frame_id)
            if data is None:
                return None
            r = self._emit(_single.CMD_SC, data, "activity_single")
            if r and frame_id:
                print(f"[*] 33745 单活动详情: frameId={frame_id} "
                      f"{_single.describe(frame_id)} {len(data)}B")
            return [r] if r else None
        except Exception as e:
            print(f"[!] 33745 构造异常（回退空消息）: {e}")
            return None







    # ------------------------------------------------------------ 皮肤（30046）
    SKIN_STATE = os.path.join(DEFAULT_ACCOUNT_DIR, "hero_skins.json")

    def _skin_load(self):
        try:
            with open(self.skin_state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    @classmethod
    def _all_skins_by_hero(cls):
        """配置表口径的「全部皮肤」：{heroId: [skinId,...]}。

        换肤应答必须带上**全量** unlockSkin，不能只带新选的那一个 ——
        客户端 `AllSkinData:UpdateData` 是 `self.skinDic[heroId] = v.unlockSkin`
        **整体替换**而非合并（见 analysis/luascripts_dec/Game.Skin.AllSkinData.lua:17）。
        只回一个皮肤会把该角色的皮肤列表截断成 1 件，表现为「换了一次就换不回去」。
        """
        cache = getattr(cls, "_ALL_SKIN_CACHE", None)
        if cache is not None:
            return cache
        d = {}
        try:
            with open(os.path.join(HERE, "unlock_data.json"), "r", encoding="utf-8") as f:
                d = json.load(f).get("skin_by_hero", {}) or {}
        except Exception:
            d = {}
        cls._ALL_SKIN_CACHE = d
        return d

    def _skins_for(self, hero):
        d = self._all_skins_by_hero()
        return d.get(str(hero), []) or d.get(hero, []) or []

    def _hero_basic_snapshot(self, hero):
        """取该角色当前完整的 Hero.basic，供 30047 diff 原样带回。

        ⚠️ 不能只发 {id, skinId}：客户端 HeroData:UpdateHeroData 是**逐字段覆盖**
        （analysis/luascripts_dec/Game.PlayerData.Hero.HeroData.lua:84-104）：
            self.level   = baseData.level
            self.rank    = baseData.star or self.rank
            self.potential = baseData.potentialLvl or 0
            self.archive = baseData.archive or self.archive
        只带两个字段会把等级/星级/潜能/档案位图全部清零，换肤当场把角色打残。
        数据源优先当前账号 10005 分片（客户端此刻的真实状态），回落 PlayerState。
        """
        base = None
        try:
            sr = getattr(self, "state_replier", None)
            sec = (sr.sections or {}).get("10005") if sr is not None else None
            fr = ((sec or {}).get("frames") or [{}])[0]
            base = ((((fr.get("heroGroup") or {}).get("hero") or {})
                     .get(str(hero)) or {}).get("basic"))
        except Exception:
            base = None
        if not base:
            try:
                base = (((self.state.hero_group().get("hero") or {})
                         .get(str(hero)) or {}).get("basic"))
            except Exception:
                base = None
        return dict(base or {"id": int(hero), "level": 70, "star": 5})

    def _hero_full_snapshot(self, hero):
        """取该角色**完整**的 Hero 节点（basic + spWeapon），供即时 diff 回写。

        ⚠️ 顺序与直觉相反（2026-11-11 真机修正）：**必须先用 self.state.hero_group()**。

        为什么：登录包 10005 的 heroGroup 是 `merged.update(push)` 里 push 覆盖上去的，
        而 push["heroGroup"] = state.hero_group()（全员 level=unlock.hero_level=70、
        star=5、potentialLvl=5）；sections.json 里那份 10005 基线**只是被覆盖掉的底**，
        它的等级是旧值（实测 1005 是 60 级）。拿基线当 diff 会把在线角色**降级**，
        比「不即时刷新」糟得多 —— 真机抽卡界面能看到全员 70 级，基线却是 60。

        所以优先级：
          1) `self.state.hero_group()` —— 10005 里真正写进去的那份（服务端权威）；
          2) `state_replier.sections["10005"]` —— 仅当 1) 没有该角色时兜底；
          3) 都没有 → 返回 None，调用方必须放弃 diff（宁可「不即时刷新」，
             也不能用部分字段覆盖把角色打残）。
        """
        for src in ("state", "replier"):
            try:
                if src == "state":
                    node = ((self.state.hero_group().get("hero") or {})
                            .get(str(hero)))
                else:
                    sr = getattr(self, "state_replier", None)
                    sec = (sr.sections or {}).get("10005") if sr is not None else None
                    fr = ((sec or {}).get("frames") or [{}])[0]
                    node = (((fr.get("heroGroup") or {}).get("hero") or {})
                            .get(str(hero)))
            except Exception:
                node = None
            if isinstance(node, dict) and node:
                return dict(node)
        return None

    def _skin_save(self, d):
        """P1：皮肤状态收敛进统一状态总线（账号根路径 → write/ledger.jsonl）。"""
        return state_journal.write_json(self.skin_state_path, d, "hero_skins",
                                        reason_hint="hero_skin_change")

    def _hero_state(self):
        """同账号的 ``HeroStateStore``；没有 write_base 时返回 None。

        「当前穿着」归 `hero_state.json`（与星级/技能同一真相源），账号根的
        `hero_skins.json` 退为迁移期只读镜像。
        """
        wd = self.write_base
        if not wd:
            return None
        import hero_state as HS
        return HS.HeroStateStore(wd)

    def _hero_skin_change(self, payload):
        """CS_HERO_SkinChange -> SC_HERO_SkinChange。

        上行已在 nc_server._on_frame 用 nc_codec.decode_up 解密（rotl+XOR MsgKey），
        这里拿到的是明文：{hero: 1011, skin: 301101}（2026-10-10 实测）。

        生效要点（对照 proto 定义）：
          * 「当前穿着」= proto_object.Hero.basic.skinId（field 11）
          * 「已解锁列表」= proto_object.HeroSkin.unlockSkin（map<uint32,bool>）
        两条 syncUpdateDiff 路径都要给，否则界面刷新不一致。
        同时落盘 state/hero_skins.json，供登录时 SC_SyncUserData 注入持久化。
        """
        hero = skin = 0
        try:
            req = REG.msg_class("proto_csmsg.CS_HERO_SkinChange")()
            req.ParseFromString(payload)
            hero, skin = int(req.hero), int(req.skin)
        except Exception as e:
            print(f"[!] CS_HERO_SkinChange 解析失败: {e}")
        print(f"[*] 换装 hero={hero} -> skin={skin}")
        _tlog_tcp("info", "换肤：请求已解析", cmd=30046, hero=hero, skin=skin,
                  name="CS_HERO_SkinChange")
        if hero and skin:
            hs = self._hero_state()
            if hs is not None:
                hs.set_skin(hero, skin, source="cs:30046",
                            idem_key="cs30046:%d@%d" % (hero, skin))
            else:
                # 极端降级：没有 write_base 时仍写账号根旧文件
                d = self._skin_load()
                d[str(hero)] = skin
                self._skin_save(d)
            _tlog_tcp("info", "换肤：当前穿着已落盘", cmd=30046, hero=hero,
                      skin=skin, path=os.path.basename(str(self.skin_state_path)))
            # 存档注入器缓存了 SC_SyncUserData，换装后必须失效，
            # 否则同一进程内重登仍是旧皮肤。
            try:
                ui = getattr(self, "unlock_injector", None)
                if ui is not None:
                    ui._cache = None
            except Exception:
                pass

        out = []
        try:
            sc = REG.msg_class("proto_csmsg.SC_HERO_SkinChange")()
            sc.ret = 0
            diff = sc.syncUpdateDiff
            # (a) 当前穿着：hero.update 是 map<uint32, Hero>。
            #     必须带完整 basic（见 _hero_basic_snapshot），否则等级/星级被清零。
            if hero:
                hv = diff.hero.update[hero]
                basic = self._hero_basic_snapshot(hero)
                basic["skinId"] = int(skin)
                json_format.ParseDict({"basic": basic}, hv,
                                      ignore_unknown_fields=True)
            # (b) 拥有/解锁：updateSkin 是 map<uint32, HeroSkin>
            #     ⚠️ 必须回全量，不能只回新选的：客户端 UpdateData 是整体替换
            #     （AllSkinData.lua:17 `self.skinDic[heroId] = v.unlockSkin`）。
            if hero and skin:
                sv = diff.hero.updateSkin[hero]
                sv.heroId = hero
                for sid in self._skins_for(hero):
                    sv.unlockSkin[int(sid)] = True
                sv.unlockSkin[skin] = True
            # (c) ★ 即时生效的关键 ★
            #     客户端 NetworkDiffDeliver:HandleDiff 只遍历 diffOrderList 里
            #     **flag 中存在的枚举**（Framework.Network.NetworkDiffDeliver.lua:668-683），
            #     DIFF_HERO=9 不置上 → __HandleDiffEnum 根本不调用，
            #     PlayerDataCenter:SyncHeroUpdateDiff 不执行 → 内存里 skinId 还是旧值，
            #     只有重启重登（走 10005 注入）才更新。这是「换肤必须重启」的真正原因。
            #     DIFF_RESOURCE/LOTTERY 同理（抽卡已置 16/23）。
            diff.flag[DIFF_FLAG_HERO] = True
            body = sc.SerializeToString()
            out = [(30047, body)]
            _tlog_tcp("info", "换肤：SC 应答已构造", cmd=30047, name="SC_HERO_SkinChange",
                      nbytes=len(body), hero=hero, skin=skin, ret=0,
                      diff_flags=list(diff.flag.keys()),
                      unlock_skins=len(diff.hero.updateSkin[hero].unlockSkin) if hero else 0)
        except Exception as e:
            print(f"[!] SC_HERO_SkinChange 构造失败: {e}")
            _tlog_tcp("error", "换肤：SC 应答构造失败", cmd=30047,
                      error="%s: %s" % (type(e).__name__, e),
                      traceback=traceback.format_exc(limit=4))
            try:
                m = REG.msg_class("proto_csmsg.SC_HERO_SkinChange")()
                m.ret = 0
                m.syncUpdateDiff.flag[DIFF_FLAG_HERO] = True
                out = [(30047, m.SerializeToString())]
            except Exception:
                out = [(30047, b"\x08\x00")]
        return out

    # ------------------------------------------------------------ 探索状态机
    @staticmethod
    def _exploration_dungeon_id(payload):
        """从 CS_EXPLORATION_Start 明文里取 dungeonId（= 关卡 id）。取不到返回 0。

        _on_frame 已用 nc_codec.decode_up 解过一次：密文→明文、明文→原样放过
        （2026-11-08 修正）；这里先按明文解析，仅当解析不了才兜一层 decrypt_up，
        兼容极少数「解密回退后仍是密文」的历史帧。
        """
        if not payload:
            return 0
        cls = REG.msg_class("proto_csmsg.CS_EXPLORATION_Start")
        if cls is None:
            return 0
        for buf in (payload, None):
            if buf is None:
                try:
                    from nc_codec import decrypt_up
                    buf = decrypt_up(payload)
                except Exception:
                    return 0
            try:
                m = cls()
                m.ParseFromString(buf)
                did = int(getattr(m, "dungeonId", 0) or 0)
                if did > 0:
                    return did
            except Exception:
                continue
        return 0

    @staticmethod
    def _exploration_formation_id(payload):
        """从 CS_EXPLORATION_Start 取 formInfo.formationId（设备实测常不带）。

        官服抓包 `official_20261114/30301_up_0.json` 带 formationId=1000；
        真机离线链路只发 6 字节（仅 dungeonId），此时回 0，由
        `expl_formation.DEFAULT_FORMATION_ID` 兜底，不猜队伍。
        """
        if not payload:
            return 0
        cls = REG.msg_class("proto_csmsg.CS_EXPLORATION_Start")
        if cls is None:
            return 0
        for buf in (payload, None):
            if buf is None:
                try:
                    from nc_codec import decrypt_up
                    buf = decrypt_up(payload)
                except Exception:
                    return 0
            try:
                m = cls()
                m.ParseFromString(buf)
                info = getattr(m, "formInfo", None)
                return int(getattr(info, "formationId", 0) or 0) if info else 0
            except Exception:
                continue
        return 0

    def _exploration_start(self, payload=None):
        """CS_EXPLORATION_Start: 按协议构造 Start 响应, 同时持久化探索会话。
        客户端在探索中断线重连后不再发 Start, 只发 CS_EXPLORATION_Detail,
        因此必须把 epMap/epOp 存下来供 30312 恢复 (2026-10-09 断连根因)。

        P0：顺带解析上行 `dungeonId`（= 关卡 id，如 330021101 / 6202），
        记为「当前关卡」并扣密钥 —— 30323 战斗结算不带关卡 id，
        只能靠这里把关卡认下来，否则赢了也不知道该给哪一关记通关。
        """
        # ⚠️ 顺序：先扣密钥/记当前关卡，再构造应答 —— 30302 里的
        # resource.backpack.updates[1007] 必须是**扣完**的数量。
        dungeon_id = self._exploration_dungeon_id(payload)
        formation_id = self._exploration_formation_id(payload)
        if dungeon_id and self.live is not None:
            try:
                self.live.begin_stage(dungeon_id)
            except Exception as e:
                print(f"[!] 进图状态落盘失败 stage={dungeon_id}: {e}")
        else:
            print("[*] CS_EXPLORATION_Start 未解出 dungeonId（上行加密/空包），本局不记进度")
        out = self._reply(30301)
        try:
            self.expl = explr.ExplorationState(
                session_path=self.expl_session_path)
            self.expl.started = True
            if expl_formation.remember_formation(self.expl, formation_id):
                print("[*] EXPLORATION_Start 编队 id=%s 已记入会话" % formation_id)
            if out:
                _, msg = REG.decode(out[0][0], out[0][1])
                if msg is not None:
                    d = json_format.MessageToDict(
                        msg, preserving_proto_field_name=True)
                    det = d.get("detail") or {}
                    # 官服抓包的 epRoleStc 只有单角色 1068；用本次开局编队
                    # + 10005 真实英雄数据覆盖，避免「5 人变晨曦」。
                    expl_formation.overlay_detail(
                        self, det,
                        expl_formation.formation_id_from_start(self.expl),
                        session=self.expl)
                    em = det.get("epMap") or (
                        d.get("syncUpdateDiff", {}).get("exploration", {})
                        .get("epMap"))
                    if em:
                        import copy
                        em = copy.deepcopy(em)
                        # 客户端实测会点击 position=131085 (x=13,y=2) 的冲突区,
                        # 而默认 epMap 只有 x=1..9(+lineData 10,11)。
                        # OnMapDataUpdate 只改类型不建房间, 房间必须在 Start epMap
                        # 里就存在, 否则客户端 Lua UpdEpRoomDataByEpOp 拿到 nil 崩溃。
                        # depth 决定 roomMap 预分配列数 (0..depth+lineDepth),
                        # 必须 >= x 上限, 否则 SetMapOneRoom 索引 nil 崩溃。
                        em.setdefault("data", {})["131085"] = 3
                        if int(em.get("depth", 0)) < 13:
                            em["depth"] = 13
                        self.expl.map_json = em
                    op = det.get("epOp")
                    if op and op.get("curPostion") is not None:
                        self.expl.cur_pos = op["curPostion"]
                        self.expl.path = list(op.get("path") or [0])
                        self.expl.walked = dict(
                            op.get("epFloorWalked") or {"0": True})
                    # 用修改后的 epMap 重编码 Start 响应, 客户端才真正看到新格子
                    try:
                        msg2 = REG.msg_class("proto_csmsg.SC_EXPLORATION_Start")()
                        json_format.ParseDict(d, msg2,
                                              ignore_unknown_fields=True)
                        out[0] = (out[0][0], msg2.SerializeToString(),
                                  out[0][2])
                        print("[*] Start epMap 已注入 131085, depth=13")
                    except Exception as e:
                        print("[!] Start 重编码失败: %s" % e)
            self.expl.dump()
            print("[*] EXPLORATION_Start 会话已持久化 map=%s" %
                  bool(getattr(self.expl, "map_json", None)))
        except Exception as e:
            print("[!] exploration start persist: %s" % e)
        return out

    def _exploration_detail(self):
        """CS_EXPLORATION_Detail: 探索会话中回完整状态, 否则回空包。
        stub 重启后从磁盘恢复会话 (客户端重连只发 Detail 不发 Start)。

        ★ 形态以官服 2026-11-12 18:28 抓包为准（`data/exploration_base.json`）：
        `SC_EXPLORATION_Detail` 只带 **`detail`** 一条（不是 syncUpdateDiff），
        且 detail 里 11 段子消息齐全。旧版只回 3 段 + 走 syncUpdateDiff，
        客户端拿不到 epNext/epBackpack/epRoleStc/epRoleDyc → 断线重连后
        算法缓存/血量/下一关全部归零（功能说明中的可关闭检查）。
        """
        # ⚠️ 盘是唯一真相源（2026-11-15）：Start / Select / feature_expl_events
        # 都会 dump()，而内存 self.expl 可能在 Start 时被重建、与盘分叉；
        # 若优先用内存实例，局内事件（选/锁/刷/卖/超频）落盘的 events 会被
        # 内存旧实例覆盖 → 30312 回灌看不到 → 重连视觉回退。
        # 与 write_handlers._expl_session() 的「读盘即最新」纪律保持一致。
        expl = explr.ExplorationState.load(
            session_path=self.expl_session_path)
        mem = getattr(self, "expl", None)
        if mem is not None and getattr(mem, "map_json", None) and not expl.map_json:
            expl.map_json = mem.map_json       # Start 刚注入但尚未落盘的 epMap
        self.expl = expl
        if not getattr(expl, "started", False):
            return self._reply(30311)
        base = _exploration_base()
        det = {k: v for k, v in base.items() if k != "epMap"}
        # 地图/操作/格子以本地会话为准（epMap 已注入 131085、depth=13）
        det["epMap"] = expl.map_json or base.get("epMap") or {}
        det["epOp"] = expl._op(expl.cur_pos)
        det["epGrid"] = getattr(expl, "grid_json", None) or {}
        # 2026-11-15：把落盘的局内事件状态回灌（选择/锁定/刷新/出售/超频/
        # 算法上限/事件退出）。不回灌则重连后客户端只拿到基线 → 视觉回退。
        try:
            import feature_expl_events as FEE
            det.update(FEE.detail_overlay(getattr(expl, "events", {})))
        except Exception as e:
            print("[!] 探索详情回灌失败: %s" % e)
        # 30312 与 30302 同源：断线重连后也必须保持玩家编队，而不是回退到
        # 官服抓包的单个 1068。无真值时 overlay 保持原包，绝不写空队伍。
        expl_formation.overlay_detail(
            self, det, expl_formation.formation_id_from_start(expl),
            session=expl)
        body = {"detail": det}
        sc = REG.pair_sc(30311)
        fq = REG.fq_of(sc)
        data, err = self._build(fq, body)
        if err or data is None:
            print("[!] _exploration_detail 构造失败: %s" % err)
            return self._reply(30311)
        r = self._emit(sc, data, "exploration")
        print("[*] EXPLORATION_Detail 会话恢复 cur=%s path=%s 子消息=%d" %
              (expl.cur_pos, expl.path, len(det)))
        return [r] if r else []

    def _exploration_select(self, payload):
        """CS_EXPLORATION_Select: 解密 position -> 状态机推进。"""
        if getattr(self, "expl", None) is None:
            self.expl = explr.ExplorationState.load(
                session_path=self.expl_session_path)
        pos = None
        if payload:
            # P0 之后 payload 已是明文；明文优先解析，失败才回落旧 per-cmd 密钥流。
            # 旧版无条件再套 upkeys[30304]=317a85b0，会把明文 XOR 成乱码 →
            # position 恒为 None → 探索推进恒用 0（2026-11-08 静态复核发现）。
            d, err, src = explr.decode_plain_or_legacy(REG, 30304, payload)
            if d is not None:
                pos = d.get("position")
                req_txt = "position=%s (%s)" % (pos, src)
            else:
                req_txt = "<上行解析失败 %s: %s>" % (payload.hex(), err)
        try:
            from feature_restore import monster_template
            mon = monster_template()
        except Exception:
            mon = None
        body, err = self.expl.select(REG, pos or 0, monster=mon)
        if err:
            print("[!] exploration select: %s" % err)
            return []
        self.expl.dump()
        sc = REG.pair_sc(30304)
        r = self._emit(sc, body, "exploration")
        print("[*] EXPLORATION_Select position=%s path=%s" %
              (pos, self.expl.path))
        return [r] if r else []



    # 注：本分支不再固化/回放登录突发字节（无录制语料），登录由 PlayerState 实时合成。

    # ------------------------------------------------------------ LOTTERY 抽卡（B 方案）
    def _lottery(self, cmd_id, payload):
        """LOTTERY 抽卡本地演算（配置表驱动 + 确定性 PRNG）。

        ⚠️ 本地替代演算，非官方抽卡；详见 边界说明 数值演算方案选型。
        上行已在 _on_frame 解密为明文；解析不出 pool 属异常（应查 MsgKey/帧头），
        为不卡住客户端仍回落默认池 1。
        """
        pool_id = 1
        quantities = 1
        if payload:
            _, rmsg = REG.decode(cmd_id, payload)
            if rmsg is not None:
                # 30051/30053 的池字段叫 ``pool``，30056/30065 叫 ``poolId``
                # （proto 两套命名都在，按字段存在性取，别硬编码一个）。
                for fld in ("pool", "poolId"):
                    if hasattr(rmsg, fld):
                        try:
                            pool_id = int(getattr(rmsg, fld))
                        except Exception:
                            pool_id = 1
                        break
                if hasattr(rmsg, "quantities"):
                    try:
                        quantities = int(rmsg.quantities)
                    except Exception:
                        quantities = 1
        seed = getattr(self, "account_seed", 0)
        # 同会话内递增序号，保证连抽结果不同且可复现
        if not hasattr(self, "_lottery_seq"):
            self._lottery_seq = 0
        self._lottery_seq += 1
        seq = self._lottery_seq
        if cmd_id == 30051:
            data = lh.exec_once(pool_id, seed, seq, live=self.live)
        elif cmd_id == 30053:
            data = lh.exec_ten(pool_id, seed, seq, live=self.live)
        elif cmd_id == 30056:
            data = lh.exec_once_special(pool_id, seed, seq, live=self.live)
        elif cmd_id == 30065:
            data = lh.custom_tt(pool_id, quantities, seed, seq, live=self.live)
        else:
            # 开放池集合由 open_scope 统一给出（与 33702 的活动帧同源），
            # 全开时 detail 会为每个池补记录、selectedPoolId 按真实分组扩展。
            # 30059 按官服实采形状状态派生重建，不读 sections 基线字节。
            # 红线：抓包与录制基线只能作重建依据，不能作为语料回放。
            open_ids = self.open_ids.get("lottery") or frozenset()
            if not open_ids:
                open_ids = osc.open_ids("lottery", self.unlock_cfg,
                                        self.sections_path)
            data = lh.detail(sorted(open_ids), live=self.live)
        sc = REG.pair_sc(cmd_id)
        if data is None or sc is None:
            _tlog("warn", "抽卡本地演算失败", cs=cmd_id, pool=pool_id)
            return None
        _tlog("info", "抽卡本地演算(本地替代)", cs=cmd_id, sc=sc, pool=pool_id,
              seq=seq, seed=seed, nbytes=len(data))
        r = self._emit(sc, data, "lottery_local_calc")
        return [r] if r else []

    # ------------------------------------------------------------ 四域本地演算（B 方案第二批）
    def _domain_calc(self, cmd_id, payload):
        """芯片 / 扫荡 / 探索 / 宿舍 四域本地演算（配置表驱动 + 确定性 PRNG）。

        ⚠️ 本地替代演算，非官方数值；详见 calc/ 各模块与 边界说明。
        上行已解密为明文；解析不出参数属异常，仍用默认参数（池 1 / 1 次 / 最高舒适档），
        保证永远有非空应答（避免 0B 空包 → 客户端 12s 超时断连）。
        返回 None 时由调用方继续走 P4/P3 兜底链路。
        """
        kind, label = DOMAIN_CALC_ROUTES[cmd_id]
        seed = getattr(self, "account_seed", 0)
        if not hasattr(self, "_calc_seq"):
            self._calc_seq = 0
        self._calc_seq += 1
        seq = self._calc_seq

        # --- 解析上行（尽力而为；加密时各域用默认参数）---
        _, rmsg = REG.decode(cmd_id, payload) if payload else (None, None)

        def _i(field, default=0):
            if rmsg is None:
                return default
            try:
                return int(getattr(rmsg, field))
            except Exception:
                return default

        data = None
        extra = {}
        if kind == "chip_recon":
            # CS_ATH_ReconsitutionExec{aimUid, dogFoodUid, totalTimes}
            # lock_num / pool_id 上行没有，用默认档（0 锁 / 池 1）
            data, reco = dh.ath_reconsitution_exec(
                lock_num=0, pool_id=1, uid=_i("aimUid"),
                account_seed=seed, seq=seq)
            # 30733 保存 CS 只带 idx，服务端必须记住「这次重构的是哪颗芯片、
            # 吃掉了哪些狗粮、生成了哪些词条」，否则保存只能瞎猜 uid 并回旧对象
            # （真机 13:08:51 表现：弹「重构成功」但词条退回原状）。
            if reco and getattr(self, "writers", None) is not None:
                try:
                    import feature_ath_state as _FAS
                    dogfood = []
                    if rmsg is not None:
                        for x in (getattr(rmsg, "dogFoodUid", []) or []):
                            try:
                                dogfood.append(int(x))
                            except (TypeError, ValueError):
                                continue
                    entries = [{"key": int(e.get("key", i)),
                                "id": int((e.get("value") or {}).get("id") or 0),
                                "quality": int((e.get("value") or {}).get("quality") or 0)}
                               for i, e in enumerate(reco)]
                    _FAS.ath_catalog.record_reco(
                        self.writers.store, _i("aimUid"), dogfood,
                        _i("totalTimes"), entries)
                except Exception as _e:
                    _tlog("warn", "重构上下文落盘失败", err=str(_e))
            extra = {"n_reco": len(reco)}
        elif kind == "chip_optimize":
            data = dh.ath_optimize(uid=_i("uid"), idx=_i("idx"), sect=_i("sect"),
                                   account_seed=seed, seq=seq)
        elif kind == "sweep_dungeon":
            data, rw = dh.dungeon_quick(dungeon_id=_i("dungeonId"),
                                        times=_i("time", 1) or 1,
                                        account_seed=seed, seq=seq)
            extra = {"n_reward": len(rw), "detail": rw[:6]}
        elif kind == "sweep_daily":
            data, groups = dh.daily_dungeon_quick(module_id=_i("moduleId"),
                                                  account_seed=seed, seq=seq)
            extra = {"n_group": len(groups)}
        elif kind == "explore_settle":
            # CS_EXPLORATION_Settle 上行只有 position，没有探索类型 id，
            # 故用配置首项（或 NC_EXPLORE_ID）兜底 —— 本地简化，非官方行为。
            data, drops = dh.exploration_settle(exploration_id=0,
                                                account_seed=seed, seq=seq)
            extra = {"n_drop": len(drops), "detail": drops[:6],
                     "pos": _i("position")}
        elif kind == "dorm_comfort":
            # 上行 CS_DORM_PickConfortRewards.id 就是档位 level（客户端
            # DormNetworkCtrl:229-231 直接 send_ComfortReward.id=level）。
            # 按该 level 取配置奖励，与客户端弹窗 comfortLevelCfg 同档；
            # 幂等桶按 level：同一档只发一次，防重复点刷背包（FAKE-02 修正）。
            level = _i("id") or None
            data, lv, rewards = dh.dorm_pick_comfort_rewards(
                comfort=None, account_seed=seed, seq=seq, level=level)
            # 真发货 + 把 resource 绝对值灌进 30842 的 syncUpdateDiff：
            # 客户端 DormNetworkCtrl:SC_DORM_PickConfortRewards 第一行 HandleDiff，
            # 旧实现 rewards 只记日志 → 弹窗有数字但背包不涨（FAKE-02）。
            # 奖励来源 dorm_tables.json（配置真值），不是凭空造。
            if rewards and self.writers is not None:
                _level_key = str((lv or {}).get("level", level))
                _touched, _diff = self.writers.backpack.grant(
                    rewards, dedupe_key=_level_key,
                    dedupe_bucket="dorm_comfort_claimed")
                if _diff:
                    from feature_restore import Response as _Resp

                    def _fill_dorm(m):
                        m.syncUpdateDiff.resource.ParseFromString(_diff)
                        m.syncUpdateDiff.flag[16] = True   # 16 = RESOURCE

                    try:
                        data, _ = _Resp.build(REG.pair_sc(cmd_id), fill=_fill_dorm,
                                              flags=("RESOURCE",))
                    except Exception as _e:
                        _tlog("warn", "30842 diff 回灌失败，回落骨架", err=str(_e))
            # 注意：键名不能用 "level"/"msg"（与 _tlog 的形参冲突）
            extra = {"comfort_level": (lv or {}).get("level"),
                     "reward": rewards[:6]}

        sc = REG.pair_sc(cmd_id)
        if data is None or sc is None:
            _tlog("warn", "四域本地演算失败，回退兜底链路", cs=cmd_id, domain=label)
            return None
        _tlog("info", "四域本地演算(本地替代)", cs=cmd_id, sc=sc, domain=label,
              seq=seq, seed=seed, nbytes=len(data), **extra)
        r = self._emit(sc, data, "domain_calc_" + kind)
        return [r] if r else []




    # ------------------------------------------------------------ 报告
    def summary(self):
        s = self.stats
        return (f"状态: 登录{s['login']} PING{s['ping']} "
                f"proto构造{s['hit_proto']} 无配对{s['miss']} "
                f"加密请求{s['encrypted_req']} "
                f"时间守卫钳制{s.get('time_guard_fixes', 0)} "
                f"开放池{len(getattr(self, 'open_ids', {}).get('lottery', ()))}")


if __name__ == "__main__":
    from nc_state import PlayerState
    st = PlayerState({"unlock": {}, "player": {}})
    d = Dispatcher(st)
    print("[*] state :", st.summary())
    print("[*] 覆盖  :", list(d.overrides)[:8])

    resps, req = d.handle(10001, b"")
    print(f"\n[*] CS_Login -> {len(resps)} 条响应")
    for cid, pl, sq in resps[:8]:
        e = REG.entry(cid) or {}
        print(f"    {cid:6d} {e.get('enum_name',''):38s} seq={sq:3d} {len(pl):7d}B")
    print(f"    ... 共 {len(resps)} 条，末条 seq={resps[-1][2]}")

    print("\n[*] 按需帧 & 心跳（验证 seq 单调递增）:")
    for cs in (30278, 30046, 10101, 30301, 10101, 99999):
        r, t = d.handle(cs, b"")
        print(f"    CS {cs:6d}: {len(r)} 响应 seq={[x[2] if len(x) > 2 else '?' for x in r]}  {t}")

    print(f"\n[*] {d.summary()}")
