#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议分发：入口 handle、帧序号、emit/build、日志与补活状态。

2026-11-13 从 `nc_handlers.py` 拆出（原单文件 1791 行有效、90 天改 43 次）。
方法体逐字搬移未改写；`Dispatcher` 多继承装配，对外接口不变。

⚠️ 不要在这些方法里 import `nc_handlers` —— 会形成循环。
共享常量与工具一律从 `nc_common` 取。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from nc_registry import REG
import json
from google.protobuf import json_format
import ledger
import os
import time_guard as tg
import wire_contract
import time
import traceback
from nc_common import CMD_PING, DOMAIN_CALC_ROUTES, LOGIN_CMDS, _tlog, _tlog_tcp  # noqa: E402
import exploration as explr  # noqa: E402
import settlement_service  # noqa: E402  (P0-05 结算扇出)
import quest_progress  # noqa: E402  (P2-04 主线进度真值)
from nc_recharge import FAKE_RECHARGE_CMDS  # noqa: E402

# 已采样 L1 缺口（官服 2026-11-15 抓包 official_20261115_0952 真值）中，
# **仅剩的 4 条客户端权威确认类**给合法确认应答（配对 SC + ret=0 + 回显）。
# ⚠️ 持久化边界（检查脚本 实测）：_gap_ack 纯回显、
#    **零状态写入**，服务端不持有这 4 条的进度存档；重登可能视觉回退。
#    不要在这里硬塞 syncUpdateDiff 伪造进度（会触发 can't apply diff）。
# 10105 已并入 FakeRecharge 链路(20003,10105)，此处不再接管。
# 已移出本集合、另行实现真实逻辑的命令：
#   - 34542 碎片赎回 / 31003 好感赠送 / 35701 活动抽奖 -> feature_grant（经
#     feature_restore.REGISTRY 分发；2026-11-22 移出本文件抢先分支，否则
#     REGISTRY 里的专用 handler 永不可达）
#   - 33111 扫荡 / 30712 芯片优化 / 30729 重组执行 -> DOMAIN_CALC_ROUTES（domain_handlers）
#   - 探索局内 15 条 30315/30337/30341/30343/30345/30347/30363/30365/30367/
#     30407/30409/30453/30461/30463/30465 -> feature_expl_events（状态机+落盘+30312 回放）
#   - ATH 芯片 7 条 30704/30706/30710/30716/30720/30733/30737
#     -> feature_ath_state（状态机+落盘+30702 回放）
#   - 35101 排行榜详情（2026-11-19）-> page_handlers.build_rank_detail
#     _gap_ack 只回显「同名同类型标量」，而榜单载荷全在嵌套消息 `rank` / `myRank`
#     里 —— 回出来只有 rankId 一个字段，客户端 `ReceiveRankFromServer` 拿到
#     rank 与 myRank 都是 nil，列表与自己的名次都渲染不出来。构造函数能显式
#     SetInParent，这才是页面级协议该走的路径。
#   - 35413 活动任务提交（2026-11-21，BUG-02）-> feature_config_grants
#     此前本集合的分支在 writers.handle 之前抢先 ⇒ REGISTRY 专用 handler
#     永不可达，玩家提交任务「弹奖励但背包不涨」（纯 ack 假成功）。
#     现在走真发货：task[questId] 配置奖励 + (actId,questId) 幂等 + diff。
#   - 35230 限时周问答答题（2026-11-24）-> activity_answer
#     同样因为本集合抢在 writers.handle 之前，专用 handler 永不可达：
#     choice 不落盘、重登即丢。现在按配表时间选当前期 + (order,qid) 幂等落盘；
#     33742 的 activityAnswer 仍维持剥离（客户端用本地配表 end_time 判过期，
#     未包 pcall 的 error 会吃掉后续字段，详见 activity_answer.py 文件头）。
GAP_ACK_CS = frozenset([10106])


class DispatchMixin:
    def _build(self, fq, fill=None):
        """按 proto 定义构造消息字节（兜底路径）。"""
        cls = REG.msg_class(fq)
        if cls is None:
            return None, f"no proto for {fq}"
        base = self.overrides.get(fq.split(".")[-1])
        msg = cls()
        try:
            if base:
                json_format.ParseDict(base, msg, ignore_unknown_fields=True)
            if fill:
                json_format.ParseDict(fill, msg, ignore_unknown_fields=True)
        except Exception as e:
            return None, f"fill failed {fq}: {e}"
        return msg.SerializeToString(), None

    # ------------------------------------------------------------ seq
    def next_seq(self):
        s = self.seq
        self.seq += 1
        return s

    # ------------------------------------------------------------ 主入口
    def handle(self, cmd_id, payload):
        """返回 ([(resp_cmd, payload, seq), ...], 请求摘要文本)"""
        entry = REG.entry(cmd_id) or {}
        enum = entry.get("enum_name") or entry.get("base") or str(cmd_id)
        fq = REG.fq_of(cmd_id)
        _t0 = time.time()
        # 可追溯性：给本线程标记「当前在处理哪个请求」，后续任何 LiveState 变更
        # 都会在 write/ledger.jsonl 里带上 cmd/name，能直接关联到具体操作。
        ledger.begin(cmd_id, fq or enum)
        # P3 请求级事务：磁盘 + LiveState 内存态 + 账本 delta 同一原子边界。
        # P3 收尾：owner=self 让 stats/seq 也在异常时回滚；lock_path 指向账号级
        # 跨进程锁（仅 NC_LEDGER_IPC_LOCK=1 生效，拿不到只退化、不打断请求）。
        _lock_path = None
        try:
            if self.writers is not None:
                _lock_path = os.path.join(self.writers.dir, ".state.lock")
        except Exception:
            _lock_path = None
        ledger.begin_scope(live=self.live, label="cmd_%s" % cmd_id,
                           owner=self, lock_path=_lock_path)
        _tlog_tcp("info", "请求分派开始", cmd=cmd_id, name=fq or enum,
                  enum=enum, nbytes=len(payload), direction="CS")

        # --- 解码请求 ---
        # P0 上行解密已于 2026-10-10 攻克（nc_codec.decode_up，MsgKey=29fd0138343eb02a），
        # 2026-11-08 又用官服实采 3B 密文 396239 → 08e707(pool 999) 重新核验通过。
        # 所以这里收到的 payload **应当已是明文 protobuf**；若解析不了，
        # 按 PITFALLS D/R 章「应当 bug 查」（帧头 / MsgKey / proto 定义），
        # 不再沿用早期「上行加密解不出属正常」的旧结论。
        req_txt = ""
        rmsg = None
        if payload:
            _, rmsg = REG.decode(cmd_id, payload)
            if rmsg is not None:
                try:
                    req_txt = json.dumps(json_format.MessageToDict(
                        rmsg, preserving_proto_field_name=True),
                        ensure_ascii=False)[:600]
                except Exception:
                    req_txt = "<json fail>"
            else:
                self.stats["encrypted_req"] += 1   # 计数保留：现在表示「疑似解密失败，需排查」
                req_txt = f"<解密后仍无法解析 {len(payload)}B: {payload[:16].hex()}>"

        try:
            out = self._dispatch_request(cmd_id, payload, enum, rmsg)
        except BaseException as exc:
            # P3：handler 中途异常 -> 磁盘 / 内存态 / 账本 delta 一起还原，
            # 避免「一个请求发 3 样东西、崩在第 2 样」留下半截状态。
            # 不吞异常：仍交给 nc_server._on_frame 记录并回空包，行为与接线前一致。
            try:
                ledger.end_scope(error=exc)
            except Exception as te:
                print("[!] 事务回滚异常 cmd=%s: %s" % (cmd_id, te))
            raise
        ledger.end_scope()

        txt = f"{REG.fq_of(cmd_id) or cmd_id} ({len(payload)}B) -> {len(out)} 响应"
        self._log_responses(cmd_id, out, txt, _t0)
        return out, txt

    def _dispatch_request(self, cmd_id, payload, enum, rmsg):
        """P3：分派链 + 副产物 + post_push，逐字搬自原 ``handle``。

        拆出来只为让 ``handle`` 能包一层事务边界；``ledger.begin()`` 仍留在
        ``handle`` 体内（``对应检查.case_request_wiring`` 静态硬闸）。
        """
        # --- 分派 ---
        # F12（2026-11-14 收敛为单一来源）：全 cmdmap 实测只有 10001 的
        # enum_name / fq 是 MSG_CS_Login / proto_csmsg.CS_Login，而 10001 本就在
        # LOGIN_CMDS（{10001, 10003, 10015}）里，后两个 or 恒不产生新命中。
        # 新增登录入口只需改 nc_common.LOGIN_CMDS，避免三处判定各自漂移。
        if cmd_id in LOGIN_CMDS:
            # 客户端"首次登录"与"断线重连"走的是两条完全不同的分支：
            #   SC_Login.seq == nil  → LoginNetWorkCtrl 调 WaitUserPreData()，
            #                          等 9 条（SyncUserData + 8×Detail）
            #   SC_Login.seq ~= nil  → 调 DealReconnectedSeq()，走重连分支，
            #                          **根本不会调用 WaitUserPreData()**
            # 2026-11-08 实测证据：真机 CS_Login 只有字段 1/2/3/6/7，没有 seq、没有 reConnSeq，
            # 说明是全新登录；但本函数此前无条件回 seq → 客户端判成重连 → 登录永不收敛，
            # 界面卡标题页并弹「已断开服务器连接」（TCP 仍活着、PING 照打）。
            # 修法：只有客户端自己带了 seq/reConnSeq 才回 seq。
            self._cs_login_reconnect = False
            if cmd_id == 10001 and rmsg is not None:
                want_seq = False
                try:
                    if "seq" in rmsg.DESCRIPTOR.fields_by_name:
                        want_seq = rmsg.HasField("seq")
                    want_seq = want_seq or bool(getattr(rmsg, "reConnSeq", 0))
                except Exception:
                    want_seq = False
                self._cs_login_reconnect = want_seq
                if want_seq:
                    print("[login] 客户端带 seq/reConnSeq → 按重连处理")
            out = self._login()
        elif cmd_id == CMD_PING or enum == "MSG_CS_PING":
            self.stats["ping"] += 1
            out = self._pong()
        elif cmd_id == 30301:                    # CS_EXPLORATION_Start
            out = self._exploration_start(payload)
        elif cmd_id == 30311:                    # CS_EXPLORATION_Detail
            out = self._exploration_detail()
        elif cmd_id == 30304:                    # CS_EXPLORATION_Select
            out = self._exploration_select(payload)
        elif cmd_id == 34606:                    # CS_CHAT_Message（P0 采密文用）
            out = self._chat_message()
        elif cmd_id == 20108:                    # CS_PVP_Test_CreateRoom（宿舍对战开房）
            # 客户端发完立刻 StartWait(20108, 20104)，零响应会卡 12 秒才超时；
            # 回 20104 + ret=FUNCTION_NOT_OPEN 让它当场给出明确提示（BUG-05）。
            out = self._dorm_fight_create_room(payload)
        elif cmd_id in FAKE_RECHARGE_CMDS:      # 假充值 20003 / 免费充值 10105
            # 10105 = CS_RECHARGE_RechargeFree（客户端「免费充值」路径，仅带 goodId）。
            # 两者都走同一套「查奖励→按实际数量入背包→回 10103」链路：
            #   - 20003 是 pay_bypass.lua 劫持 ReqPay 后主动发的；
            #   - 10105 是客户端自身 IsUseSdk()=false 时走的非 SDK 分支（若 lua 把
            #     SDK 判定改 false，游戏就发它）——之前未处理，点了没反应/报错。
            out = self._fake_recharge(payload, cmd_id)
        elif cmd_id == 30046:                    # CS_HERO_SkinChange
            out = self._hero_skin_change(payload)
        elif cmd_id in (30051, 30053, 30056, 30058, 30065):
            # LOTTERY 抽卡（B 方案本地演算）。30056 特殊单抽（costId3）、
            # 30065 自定义数量抽（costId1×N）与 30051/30053 共用同一套演算，
            # 只是价目档与抽数不同；不收就会落到 P4 空包 —— 客户端点了没反应。
            out = self._lottery(cmd_id, payload)
        elif cmd_id == 33744:                    # CS_ACTIVITY_SingleConcreteInfo
            # 2026-11-10 官服实采：官服登录突发 33742 已含全部在架活动数据，
            # 客户端不会补拉单个详情，所以抓不到 33744→33745；离线必须自己按
            # proto + 33742 官服形状推导。详见 server/activity_single.py。
            out = self._activity_single(payload)
        elif cmd_id in DOMAIN_CALC_ROUTES:        # 四域本地演算（B 方案第二批）
            out = self._domain_calc(cmd_id, payload)
        elif cmd_id in GAP_ACK_CS:                 # 已采样 L1 缺口：合法确认（回显请求 + ret=0）
            out = self._gap_ack(cmd_id, rmsg)
        else:
            # P4：先试写类 handler（落盘 + 构造应答）；
            #     返回 None 表示「不接管」，交回下面的读类链路（探索战斗就是这样）
            out = None
            if self.writers is not None:
                out = self.writers.handle(cmd_id, payload)
                if out is not None:
                    # 写类成功改动 10005 相关状态（养成/编队/皮肤/誓约…），
                    # 失效登录注入缓存，保证同进程内重登/重连显示最新状态
                    # （与 CS_HERO_SkinChange 的失效逻辑一致）。
                    ui = getattr(self, "unlock_injector", None)
                    if ui is not None:
                        ui._cache = None
            # P3：再按 PlayerState 编码回包，失败再回退 proto 空消息兜底
            if out is None:
                out = self._state_reply(cmd_id, rmsg)
            if out is None:
                out = self._reply(cmd_id)

        # --- P0：生产/进度类副产物（不接管应答，只**追加**推送帧）---
        # 放这里而不是各 handler 里，是因为这些请求的主应答已被 P3/P4 验证过，
        # 唯一需要新增的是「状态变化后通知客户端」，追加一帧最安全。
        if self.live is not None:
            try:
                extra = self._live_after(cmd_id, payload)
                if extra:
                    out = list(out or []) + extra
            except Exception as e:
                print(f"[!] 实时状态后处理异常 cmd={cmd_id}: {e}")
                _tlog_tcp("error", "实时状态后处理异常", cmd=cmd_id,
                          error="%s: %s" % (type(e).__name__, e),
                          traceback=traceback.format_exc(limit=4))

        # --- post_push：应答之后追加推送（购买/消费补资源增量）---
        if self.post_push:
            extra = self._post_push(cmd_id)
            if extra:
                out = list(out) + extra

        return out

    def _log_responses(self, cs_cmd, out, req_txt="", t0=None):
        """逐步记录本次请求产生的**每一条** SC 应答（cmd/字节数/ret/diff 标志）。

        与 nc_server._on_frame 的「CS 上行 / SC 下行」流量日志互补：那边记录
        线上字节与 hex，这里记录**服务端内部构造结果**，排障时能直接看出
        「应答是哪一个 handler 生成的、ret 是不是 0、diff 有没有带 flag」。
        """
        try:
            items = list(out or [])
            brief = []
            for i, item in enumerate(items):
                sc = int(item[0])
                body = item[1] if len(item) > 1 else b""
                info = {"cs": cs_cmd, "index": i, "cmd": sc,
                        "name": REG.fq_of(sc) or "?", "nbytes": len(body)}
                cls = REG.msg_class_by_cmd(sc)
                if cls is not None and body:
                    try:
                        m = cls()
                        m.ParseFromString(body)
                        names = m.DESCRIPTOR.fields_by_name
                        if "ret" in names:
                            info["ret"] = int(m.ret)
                        if "syncUpdateDiff" in names and m.HasField("syncUpdateDiff"):
                            info["diff_flags"] = sorted(
                                int(k) for k in m.syncUpdateDiff.flag.keys())
                        info["proto_fields"] = [f.name for f, _v in m.ListFields()][:12]
                    except Exception as e:
                        info["decode_error"] = "%s: %s" % (type(e).__name__, e)
                brief.append({"cmd": sc, "bytes": len(body),
                              "ret": info.get("ret")})
                _tlog_tcp("info", "SC 应答步骤", **info)
            _tlog_tcp("info", "请求处理完成", cmd=cs_cmd,
                      name=REG.fq_of(cs_cmd) or "?", n_resp=len(items),
                      req=req_txt[:200], responses=brief[:12],
                      elapsed_ms=round((time.time() - (t0 or time.time())) * 1000, 2))
        except Exception:
            pass

    # ------------------------------------------------------------ 实时状态后处理（P0）
    def _live_after(self, cmd_id, payload):
        """状态类副产物：把「玩家的动作」变成「世界的记忆」，并补推增量。

        只做**追加**，不接管主应答（主应答仍由 P3/P4 各自链路负责）：

          30323 战斗结算胜利 → 当前关卡记通关 + 首通奖励入背包 → 补推 30012
                              （可选再推 30277 关卡进度，config.live.push_diff）

        返回要追加的帧；无动作返回 []。
        """
        frames = []

        def _push_res(item_ids=None):
            body = self.live.res_diff_payload(item_ids=item_ids)
            if not body:
                return
            r = self._emit(30012, body, "live_inventory")
            if r:
                frames.append(r)
                if self.verbose:
                    print("[*] 补推背包增量 30012 (%dB)" % len(body))

        def _push_stm():
            """密钥变更后补一帧 30932，让客户端重建 ARG 计时器并刷新大厅数字。

            密钥不是「一个数字」，而是「背包物品 1007 + 自动恢复生成器的
            startTm」；客户端 StaminaData 只认 AutoResourceGeneratorDic[1007]，
            所以既要改 10005 的背包，也要刷 30932 的 startTm（否则基线里 2024 年
            的老 startTm 会让它一路算到上限）。
            """
            sr = self.state_replier
            if sr is None or self.live is None:
                return
            try:
                blobs = sr.reply(30932) or []
            except Exception as e:
                print("[!] 补推密钥编码失败: %s" % e)
                return
            n = 0
            for sc, b in blobs:
                r = self._emit(sc, b, "live_stm")
                if r:
                    frames.append(r)
                    n += 1
            if n and self.verbose:
                print("[*] 补推密钥 30932 (当前 %d/%d)"
                      % (self.live.stm_value(), self.live.stm_max))

        if cmd_id == 30301:
            # 进图（CS_EXPLORATION_Start）已在 handler 里扣过密钥，补推新值。
            _push_stm()

        if cmd_id == 30323:
            r = self.live.on_battle_settle(payload)
            # P0-05：胜利结算扇出到 ProgressStore。on_battle_settle 在无 current /
            # 非胜利时返回 None，这里自然不调用，保持「无 current 不写进度」边界。
            # 上行没有 battleId（proto 已核），只用请求指纹做 request 级审计，
            # 不声称 battle 级业务幂等。
            if r is not None and int(r.get("stage") or 0) > 0:
                try:
                    write_dir = (getattr(self.writers, "dir", None)
                                 or getattr(self.live, "dir", None))
                    stage = int(r["stage"])
                    settlement_service.SettlementService.fanout(
                        write_dir, stage,
                        settlement_service.SOURCE_30323, win=True,
                        request_key=settlement_service.request_key(payload),
                        # P2-04：主线任务进度真值。key 只由配置派生
                        # （main_tasks_for_stage），**绝不**在这里查 legacy 通关源 ——
                        # 本调用发生在 on_battle_settle（含 mark_cleared 写
                        # sector_stage）之后，查旧源会把每次新通关都误判成 legacy。
                        quest_keys=[quest_progress.quest_key(t)
                                    for t in
                                    quest_progress.main_tasks_for_stage(stage)])
                    # condition-28 走**独立** advance：idem 必须是 (stage, qid)
                    # 而不是 request_key，否则同一关重打会被算成两个不同关卡。
                    quest_progress.advance_cond28(
                        write_dir, stage, settlement_service.SOURCE_30323)
                except Exception as e:
                    print("[!] 30323 结算扇出失败（不影响主链路）: %s" % e)
            if r is not None:
                # 战斗掉落（30324.showRewards）在 `_battle_settle` 里已真入背包，
                # 必须补推背包 —— 原来只在「首次通关」时推，普通战斗打完要等重登
                # 才看得到东西（结算界面显示的 rewards 与背包实际不一致）。
                _push_res()
            if r and r.get("new"):
                # 首通奖励已经在 mark_cleared 里发过、入过背包了。这里只把清单
                # 记进探索会话，供 30310 的 `firstClearRewards` **回显**；
                # 30309 里绝不能再发一次，否则同一份首通奖励发两遍。
                try:
                    _e = explr.ExplorationState.load(
                        session_path=self.expl_session_path)
                    _e.clear_show = [tuple(x) for x in (r.get("rewards") or [])]
                    _e.dump()
                except Exception as _ex:
                    print("[!] 首通回显记录失败: %s" % _ex)
                if getattr(self.live, "push_diff", False):
                    body = self.live.sector_diff_payload([r["stage"]])
                    if body:
                        e = self._emit(30277, body, "live_sector")
                        if e:
                            frames.append(e)
                            print("[*] 补推关卡进度 30277 stage=%s" % r["stage"])
        return frames

    def _post_push(self, cs_cmd):
        """购买/消费类 CS 应答后追加推送的帧（P3 货币语义修正）。

        2026-11-15 之前：Go 版迁移的 12 个键全指向 30012，而
        ``state_replier.reply(30012)`` 取的是 ``sections.json`` 里**烧死的
        9999999 静态满值帧** —— 与货币语义 3.0「花掉就花掉、只有再买才补、
        补实际数量不补满」直接冲突（虽然后来查明客户端不消费
        ``resource.currency.data``，真机 UI 未必真补满，但语义必须清掉）。

        P3 保留**补推时序**（10 个客户端 SC 会 HandleDiff 这条独立 30012，
        删掉会「刷新晚一帧」），只换内容：推 ``LiveState.res_diff_payload()``
        构造的**扣后真实绝对余额**。live 未就绪、或账号还没有任何资源变动时
        宁可不推，也绝不回退静态满值帧。
        """
        scs = self.post_push.get(str(cs_cmd)) or self.post_push.get(cs_cmd)
        if not scs:
            return []
        out = []
        for sc in scs:
            if sc == 30012:
                body = None
                if self.live is not None:
                    try:
                        body = self.live.res_diff_payload()
                    except Exception as ex:
                        print("[!] post_push 真实余额构造失败: %s" % ex)
                if body:
                    frame = self._emit(30012, body, "post_push_real")
                    if frame:
                        out.append(frame)
                continue
            # 非 30012 目标仍按 PlayerState 编码（当前 12 键里没有这类目标）
            if self.state_replier is not None and sc not in self.STATE_SKIP:
                try:
                    r = self.state_replier.reply(sc)
                    if r:
                        for c, b in r:
                            frame = self._emit(c, b, "post_push")
                            if frame:
                                out.append(frame)
                except Exception as ex:
                    print("[!] post_push 编码失败 sc=%s: %s" % (sc, ex))
        if out:
            self.stats["post_push"] = self.stats.get("post_push", 0) + len(out)
            if self.verbose:
                names = ",".join(str(x[0]) for x in out)
                print(f"[*] POSTPUSH cmd={cs_cmd} -> {len(out)} 帧 ({names})")
        return out

    # ------------------------------------------------------------ 各类应答
    def _emit(self, sc_cmd, data, source):
        """统一出口：贴 seq + 过 patcher + 过通用时间守卫。返回 (cmd, payload, seq)。

        time_guard 挂在**所有** SC 下行的最后一道出口上（不是只挂在 33702/30059）：
        任何分片、任何 handler、任何历史录制基线，只要带 >2**31-1 的时间戳，
        都会在这里被钳住，避免客户端 Lua os.date 抛 time out-of-bounds
        造成「白屏 + 全屏吞点击」（PITFALLS M 章）。
        """
        if data is None:
            return None
        if self.patcher:
            try:
                patched = self.patcher(sc_cmd, data)
                if patched is not None:      # 注意：空 bytes 也是合法补丁（回空消息）
                    data = patched
            except Exception as e:
                # 补丁失败会原样下发未补丁数据：形状看着对、内容不对，且零报错。
                _tlog_tcp("error", "SC 补丁函数异常（已回退未补丁数据）",
                          cmd=sc_cmd, source=source, stage="patcher",
                          error=repr(e)[:200])
        # ---- 通用时间守卫（防御纵深，无条件执行）----
        try:
            guarded, fixes = tg.sanitize_sc(sc_cmd, data)
            if guarded is not None:
                data = guarded
                st = getattr(self, "stats", None)
                if isinstance(st, dict):
                    st["time_guard_fixes"] = st.get("time_guard_fixes", 0) + len(fixes)
                logged = getattr(self, "_time_guard_logged", None)
                if logged is None:
                    logged = self._time_guard_logged = set()
                for fx in fixes:
                    key = (sc_cmd, fx["path"].split("[")[0])
                    if key in logged:
                        continue
                    logged.add(key)
                    print(f"[time-guard] cmd={sc_cmd} {fx['path']} "
                          f"{fx['old']} -> {fx['new']} ({fx['why']})")
                    _tlog("warn", "时间字段越界已钳制", cmd=sc_cmd,
                          path=fx["path"], old=fx["old"], new=fx["new"],
                          why=fx["why"])
        except Exception:
            pass                       # 守卫永不影响业务应答
        # ---- 下行线缆契约（2026-11-19）----
        # 某些 SC 的子消息客户端会**无条件索引**（`pairs(msg.detail.data)` /
        # `msg.data.data`），而 proto3 不序列化空子消息 → 空包时该字段为 nil →
        # LuaException → 整页打不开。这里保证这些子消息至少在 wire 上存在。
        # 必须放在清 diff 与时间守卫**之后**：那两步可能把子消息清掉。
        # 判据与清单见 server/wire_contract.py（由 tools/ops/page_audit.py 生成）。
        try:
            fixed = wire_contract.ensure(sc_cmd, data)
            if fixed is not data and fixed != data:
                data = fixed
                st = getattr(self, "stats", None)
                if isinstance(st, dict):
                    st["contract_filled"] = st.get("contract_filled", 0) + 1
        except Exception:
            pass                       # 契约层永不打断业务
        self._check_resource_trace(sc_cmd, data, source)
        return (sc_cmd, data, self.next_seq())

    def _check_resource_trace(self, sc_cmd, data, source):
        """出口对账：下发了资源变动，但本请求账本零资源记录 → 记一笔。

        为什么需要：2026-11-19 前真机 1,189 次「带资源 diff 的应答」只对应
        15 条 ``resource_item``。根因之一是**回放链**把官服成功帧直接发给客户端
        （服务端状态没变），之二是 handler 直接改内存不记账。前者已在
        ``LoginMixin._replay_allowed`` 收口，这里是最后一道网：行为照旧
        （不改包，避免打崩线上），只把「客户端看到余额变了、账本查不到」这件事
        留成可查证据。排障看 ``ledger.jsonl`` 里的 ``hollow_resource_diff``。
        """
        if not data:
            return
        try:
            import ledger
            s = ledger.current_scope()
            if s is None:
                return
            if any(x["kind"].startswith("resource") for x in s.lines):
                return                     # 本请求已记账，正常
            cls = REG.msg_class_by_cmd(sc_cmd)
            if cls is None:
                return
            m = cls()
            m.ParseFromString(data)
            names = m.DESCRIPTOR.fields_by_name
            if "syncUpdateDiff" not in names or not m.HasField("syncUpdateDiff"):
                return
            sd = m.syncUpdateDiff
            has_res = ("resource" in sd.DESCRIPTOR.fields_by_name
                       and sd.HasField("resource"))
            flag_res = ("flag" in sd.DESCRIPTOR.fields_by_name
                        and bool(sd.flag.get(16)))
            if not (has_res or flag_res):
                return
            path = getattr(getattr(self, "live", None), "ledger_path", None)
            if not path:
                return
            ledger.write(path, "hollow_resource_diff", sc=int(sc_cmd),
                         source=str(source), has_res=bool(has_res),
                         flag_res=bool(flag_res))
        except Exception:
            pass                           # 审计永不打断业务

    # ------------------------------------------------------------ 真机验证探针
    def _probe_push(self):
        """NC_PROBE_PUSH=1 时，把 server/responses/ 下 93 条代码还原模板
        逐一作为「未请求推送」下发，观察客户端能否稳定处理。

        目的：真机验证 93 条模板（B/C 级代码还原）——客户端在这些子系统的
        CS 请求到达前就收到 SC，若模板字段结构有误，客户端 Lua 会崩/断连。
        逐条推送并在日志标记 `[probe]`，便于对照 logcat 定位是哪条出问题。
        可用 NC_PROBE_ONLY=cmd1,cmd2 只推指定子集（二分定位用）。
        """
        if os.environ.get("NC_PROBE_PUSH", "0") != "1":
            return []
        only = os.environ.get("NC_PROBE_ONLY", "")
        only_set = {int(x) for x in only.split(",") if x.strip().isdigit()} if only else None
        # 状态寄生类：客户端仅在「已进入对应玩法/界面」时才能消费这些 SC，
        # 登录突发里盲推会让 Lua 读 nil（ExplorationManager.msg / WarChessTurnCtrl.round
        # / WarChessNetworkCtrl.eventCtrl，2026-10-10 探针实测）——
        # 属 OnTcpError 不断连，但会污染验证结论，故探针阶段排除。
        # 2026-10-10 补：SC_DORM（宿舍系统）同属寄生类，且盲推会让客户端
        # 登录后直接打开宿舍界面（偏离正常登录落点「绿洲/Oasis」主界面）。
        # 根因：responses/ 下 6 条 SC_DORM_* 模板被 NC_PROBE_PUSH 在登录突发盲推，
        # 客户端收到即跳转宿舍（见 PITFALLS 新增条目）。
        PROBE_SKIP_PREFIX = ("SC_WarChess", "SC_EXPLORATION", "SC_FIGHT",
                             "SC_GM_WarChess", "SC_ActivityExploreFund",
                             "SC_DORM")
        out = []
        for enum in sorted(self.overrides):
            if enum.startswith(PROBE_SKIP_PREFIX):
                continue
            fq = "proto_csmsg." + enum
            sc = REG.cmd_of_fq(fq)
            if sc is None:
                continue
            if only_set is not None and sc not in only_set:
                continue
            try:
                data, err = self._build(fq)
                if data is None:
                    continue
                r = self._emit(sc, data, "probe")
                if r:
                    out.append(r)
                    print(f"[probe] push cmd={sc} {enum} {len(data)}B")
            except Exception as e:
                print(f"[probe] fail cmd={sc} {enum}: {e}")
        print(f"[probe] 共推送 {len(out)} 条模板")
        return out

    def _reply(self, cmd_id):
        """通用应答（回放-free 服务端骨架）。

        本分支已彻底移除全部录制语料与回放引擎，通用应答只走两层：
          - responses 覆盖层：若本地有可编辑模板(responses/*.json)则用之构造
          - proto 空消息兜底：否则按协议生成空 payload（客户端可见但无业务数据）
        分页组/录制多帧不再存在；有状态需求的命令由 P3 专属方法(_state_reply 等)
        从本地存档 PlayerState 实时编码返回。
        """
        sc = REG.pair_sc(cmd_id)
        if sc is None:
            self.stats["miss"] += 1
            _tlog_tcp("warn", "无配对 SC 命令（请求被丢弃）", cmd=cmd_id,
                      name=REG.fq_of(cmd_id) or "?")
            return []

        # 1) responses 覆盖层（可编辑模板，若有）
        fq = REG.fq_of(sc)
        if fq:
            enum = fq.split(".")[-1]
            if enum in self.overrides:
                self.stats["hit_proto"] += 1
                data, _ = self._build(fq)
                r = self._emit(sc, data, "override")
                if r:
                    return [r]

        # 2) proto 空消息兜底
        self.stats["hit_proto"] += 1
        data = REG.empty_payload(sc)
        if data is None:
            data = b""
        r = self._emit(sc, data, "empty")
        return [r] if r else []

    # ------------------------------------------------------------ 已采样 L1 缺口：合法确认应答
    def _gap_ack(self, cs_cmd, rmsg=None):
        """对已经官服抓到真实 SC 形状的 L1 空白缺口，回一个**合法且诚实**的应答。

        策略（与 B 方案一致：本地派生 + 诚实标注，不重放、不伪造玩法）：
          - 构造正确类型的 SC 消息（cmdmap 配对），设 ret=0；
          - 把请求中「与响应用同名、同类型、标量/枚举」的字段回显回去
            （客户端权威的操作——探索局内、ATH 芯片等——服务器只需确认「你刚做的动作」）；
          - 不构造 syncUpdateDiff（避免 flag/子消息不匹配触发「can't apply diff」）。

        来源：server/captures/official_20261115_0952_gap_truth.json（32 个采样缺口，
        10105 已并入 FakeRecharge 链路，此处不再接管）。
        """
        sc = REG.pair_sc(cs_cmd)
        if sc is None:
            return []
        cls = REG.msg_class_by_cmd(sc)
        if cls is None:
            return []
        m = cls()
        if rmsg is not None:
            rdesc = rmsg.DESCRIPTOR
            for f in m.DESCRIPTOR.fields:
                if f.message_type is not None:
                    continue  # 跳过嵌套消息/map，只回显标量与枚举
                rf = rdesc.fields_by_name.get(f.name)
                if rf is None or rf.message_type is not None:
                    continue
                rval = getattr(rmsg, f.name, None)
                target = getattr(m, f.name, None)
                if target is None:
                    continue
                try:
                    if hasattr(target, "extend"):   # 响应侧为 repeated
                        if isinstance(rval, (list, tuple)):
                            target.extend(rval)
                        else:
                            target.append(rval)
                    else:                            # 响应侧为 singular
                        setattr(m, f.name, rval)
                except Exception:
                    pass
        if "ret" in m.DESCRIPTOR.fields_by_name:
            try:
                m.ret = 0
            except Exception:
                pass
        payload = m.SerializeToString()
        r = self._emit(sc, payload, "gap_ack")
        return [r] if r else []
