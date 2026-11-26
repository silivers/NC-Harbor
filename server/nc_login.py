#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录整包、PONG、以及登录时的状态应答。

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
import os
import time
import traceback
from nc_common import (CMD_PONG, HARMFUL_FULL, LOGIN_PUSH, _tlog_tcp,  # noqa: E402
                       forever_tm)


class LoginMixin:
    # 允许走「官服分片回放」的 CS 名称特征（2026-11-19 收口）。
    #
    # 为什么要有白名单：`_state_reply` 是**回放官服抓包字节**，对读类协议它是
    # 真值来源；但 48 个分片里混着 12 个写类 CS（30254 购买 / 33608 买经验 /
    # 34501 礼包 / 34422 买皮肤 / 30814 宿舍购买 / 30362·30442·30446 探索商店…）。
    # 写类 handler 返回 None（参数不全、未实现）时落到这里，就会把「官服当时的
    # 成功帧 + 资源 diff」原样发给客户端 —— 客户端 UI 变了、服务端状态没变。
    # 真机上表现为「买了东西余额变了但重启回滚」「1,189 次资源 diff 只有 15 条账」。
    #
    # 口径：只放行**明确的读语义**。名字里带 Purchase/Buy/Settle/Change/Claim 等
    # 动词的一律不放行；确有写类 CS 必须回放时，在 config.json 的
    # `replay.write_allow` 里显式列出（默认空），不要放宽这个白名单。
    REPLAY_READ_TOKENS = ("Login", "PING", "Detail", "Infos", "Info",
                          "Achievement", "ChipSet", "ResourceGenerator")

    # 与 REPLAY_READ_TOKENS 对偶：**只有看起来是写语义**的 CS 才记 replay_blocked。
    # 为什么加这个过滤（BUG-06，2026-11-21）：这条日志的用途是「本该由 handler
    # 处理的写类被拒回放」，但过去是「凡没命中读白名单的全记」—— 于是
    # `CS_Rank_Percent(35103)` 这种读类被记成写类告警，而它紧接着就被
    # `page_handlers.build_rank_detail` 正常构造成排名条了。结果是「已修复」
    # 在 `ledger coverage` 里永久显示为「仍存在」，与该指标设计意图相反。
    # 判据口径：名字里的动词。宁可漏记（少一条线索），不要错记（假告警）。
    REPLAY_WRITE_TOKENS = ("Purchase", "Buy", "Sell", "Settle", "Claim",
                           "Receive", "Commit", "Submit", "Use", "Upgrade",
                           "Change", "Set", "Activate", "Equip", "Decompose",
                           "Recycle", "Exchange", "Create", "Remove", "Delete",
                           "Unlock", "Level", "Reward", "Start", "Finish",
                           "Gain", "Send", "Give", "Modify")

    def _replay_allowed(self, cs_cmd):
        name = (REG.fq_of(cs_cmd) or "").rsplit(".", 1)[-1]
        if not name:
            return False
        allow = getattr(self, "_replay_write_allow", None) or set()
        if int(cs_cmd) in allow:
            return True
        if any(t in name for t in self.REPLAY_READ_TOKENS):
            return True
        # GetXxx 形态的读接口（CS_WarChess_GetSeasonBackup 等）
        return "_Get" in name

    def _log_replay_blocked(self, cs_cmd):
        """写语义协议被拒绝回放 → 记一笔，便于「点了没反应」时定性。

        ⚠️ 只记**名字像写类**的（见 REPLAY_WRITE_TOKENS）。读类被拒回放是正常
        分工（读类该走 StateReplier / page_handlers 自构，而不是回放官服字节），
        记下来只会制造假告警 —— BUG-06。
        """
        try:
            name = (REG.fq_of(cs_cmd) or "")
            if not any(t in name for t in self.REPLAY_WRITE_TOKENS):
                return
            live = getattr(self, "live", None)
            path = getattr(live, "ledger_path", None) if live is not None else None
            if not path:
                return
            import ledger
            ledger.write(path, "replay_blocked", cmd=int(cs_cmd),
                         name=name)
        except Exception:
            pass

    def _state_reply(self, cs_cmd, rmsg=None):
        """按 PlayerState 编码回包；不适用返回 None（调用方回退 proto 空消息）。

        ⚠️ 2026-11-10 实锤：这里必须**经 `_emit` 发出**，不能直接 return sr.reply()
        的裸字节 —— _emit 的补丁链（refresh_time_patch / 解锁注入 / 时间守卫 /
        清 syncUpdateDiff）是所有下行帧的统一出口。绕过它的后果（真机复现）：
        CS_ACTIVITY_Detail(33701) 的应答 33702 裸发 51307B 原始基线 →
        客户端 UpdateActivityFrameData 用 2024 年原始时间窗 + 未剥离 cond **覆盖掉**
        登录突发里已打补丁的同 id 帧 → 活动卡片全部回「活动已结束」且点击
        Jump2DynActivityValidate 拒绝 → 「活动显示但进不去」复发。
        """
        sr = self.state_replier
        if sr is None:
            return None
        if not self._replay_allowed(cs_cmd):
            # 写类协议不回放官服字节（见 REPLAY_READ_TOKENS 注释）：
            # 回「空」比回「假成功」安全 —— 后者会让客户端显示并不存在的交易。
            self._log_replay_blocked(cs_cmd)
            return None
        sc = REG.pair_sc(cs_cmd) or (cs_cmd + 1)
        if sc in self.STATE_SKIP:
            return None
        # 历史风险位：早期把 33702 视为“回全量必崩”，因此用 HARMFUL_FULL 回空。
        # 2026-11 抓包与多轮真机已证伪“回空保护”：回空会让客户端收不到
        # ActivityFrame 数据，反而触发 actInfo nil；当前 HARMFUL_FULL=set()，
        # 33702 经 _apply_patches 未来化/cond 锁死后回全量稳定。
        # 保留该分支，仅用于将来确有证据时按 SC 登记回空，不再把 33702 当活例。
        if sc in HARMFUL_FULL:
            return None
        try:
            import page_handlers as _page_handlers       # 局部导入避免启动顺序耦合
        except Exception:
            _page_handlers = None
        try:
            blobs = sr.reply(sc)
            if not blobs and _page_handlers is None:
                return None
            if not blobs:
                # 没有分片 → 交给整页构造层（配置/存档真值）。
                # 这层专治「sections 里根本没有、于是回 0 字节」的页面协议；
                # 其中 30216 / 30902 的 0 字节会让客户端 pairs(nil) / 索引 nil
                # 直接抛 LuaException（见 tools/ops/page_audit.py 的静态判据）。
                body = _page_handlers.build(sc, self, rmsg)
                if body is None:
                    return None
                blobs = [(sc, body)]
                if self.verbose:
                    print("[*] 整页构造 sc=%s (%dB) %s"
                          % (sc, len(body), _page_handlers.coverage().get(int(sc), "")))
            # 邮件收件箱 30620：剔除已删 + 标记已读（write/mail.json 持久化，重登保持）
            if sc == 30620:
                blobs = self._patch_mail_inbox(blobs)
            # 周常详情 30522：分片只有任务 id 列表，缺「已领档位」三个 map，
            # 导致周常页永远全亮（领完也不变灰）。这里用落盘状态实时补齐。
            if sc == 30522:
                blobs = self._patch_quest_period(blobs)
            # 周挑战详情 34003：把账号级落盘的当前期次分数回灌进 wc.current.score，
            # 否则玩家上报的分数重登后被静态分片打回原样（「打完不记分」）。
            if sc == 34003:
                blobs = self._patch_weekly_challenge(blobs)
            # 扇区成就 30272：分片 data 是空的，客户端 sectorDataDic 空 ⇒
            # 每个成就 GetIsComplete 恒 false ⇒ 宝箱全锁 ⇒ 30275 领奖点不到。
            # 用 sector/sector_achievement 配置补 completed，boxPicked 取落盘。
            if sc == 30272:
                blobs = self._patch_sector_achiv(blobs)
            # 战令详情 33601：基线只存了官服抓包账号的 3 个 id（64/2/102），
            # 而配置里 80 个战令 —— 缺 24 时点「标准行动」直接
            # `error("Cant get battlepass passInfo, activityId:24")`，详情页空白。
            # 按配置补齐为「零进度空实例」，不编造等级与已领档位。
            if sc == 33601:
                blobs = self._patch_battlepass_blobs(blobs)
            # 战令入口收敛 33702：Web 面板设了 unlock.battlepass_active_id>0 时，
            # 「活动 > 通行栈」只保留激活战令一张卡 —— 与 33601 infos 收敛成对
            # （只收 33601 会让 78 张卡点了报 Cant get battlepass passInfo）。
            # 放在登录期层而非 refresh_time_patch：活动自检读未收敛基线，零回归。
            if sc == 33702:
                blobs = self._narrow_bp_activity_blobs(blobs)
            # 圣灵详情 29001：把玩家改名/进阶/归返状态回灌进静态基线，
            # 否则重开界面会被 29001 原始帧打回原样（「改名还是无效」）。
            if sc == 29001:
                blobs = self._patch_fairy_detail_blobs(blobs)
            # 主界面预设 35306：六个写命令的应答只带 ret=0（客户端乐观更新），
            # 而 syncUpdateDiff 里**没有**预设子域 ⇒ 重开只能靠这条详情帧。
            # 不反灌就是「改完当次生效、退出重进全还原」。
            if sc == 35306:
                blobs = self._patch_main_preset(blobs)
            # 装备详情 30702：sections 里 30728 有 2 帧 400 件装备真值，但从来
            # 没被发出去（30702 曾在 STATE_SKIP 里被跳过，batchSize 又被补丁层
            # 硬编码 0 → 客户端认为没有分页 → 装备页整页空白）。
            # 现在按真实帧数签发 batchSize 并补发分页帧。
            if sc == 30702:
                blobs = self._patch_ath_blobs(blobs)
            # 统一出口：贴 seq + 补丁链（与登录突发 "state" 路径同语义）
            out = []
            for c, b in blobs:
                r = self._emit(c, b, "state_reply")
                if r:
                    out.append(r)
            return out or None
        except Exception as e:
            print(f"[!] P3 状态应答异常 cmd={cs_cmd}: {e}")
            _tlog_tcp("error", "P3 状态应答异常", cmd=cs_cmd,
                      error="%s: %s" % (type(e).__name__, e),
                      traceback=traceback.format_exc(limit=4))
            return None

    def _pong(self):
        # ⚠️ 字段名必须是 tk（proto_csmsg.SC_PONG.tk，int64，秒级 unix 时间）。
        # 2026-11-10 实锤：旧代码写成 {"timestamp": ...}（不存在的字段）→ 序列化
        # 成 0B 空 pong → 客户端 C# 心跳校时拿到 0 → 每 20s 把服务器时间打回
        # epoch 0（主城时钟 1970/01/01 08:00）→ PITFALLS Q7 的时间窗过滤
        # （rewardEnd_time <= PlayerDataCenter.timestamp）把全部活动条目滤掉：
        # 探索>活动卡片点不进 + 档案室>行动记录列表整页空白 + 妖精池时间窗报错。
        # 官方基线证据：sections.json['10102'].frames[0] = {"tk": "1791355654"}（秒）。
        body, _ = self._build("proto_csmsg.SC_PONG",
                              {"tk": int(time.time())})
        r = self._emit(CMD_PONG, body, "pong")
        return [r] if r else []

    def _login_wait_fallback(self, fq):
        """没有 sections.json 分片时，给等待集里最容易 0B 的两条构造最小合法帧。

        0B 帧虽然 protobuf 合法，但客户端 Lua 取 `data` 会拿到 nil，约 13s 后
        走 ReconnectAgain（真机 logcat 已复现）。这里只用协议结构生成占位内容，
        不碰存档、不伪造官服数据；有分片时永远优先走状态应答。
        """
        if fq == "proto_csmsg.SC_SyncUserData":
            # sections.json 为空时 push 只合成 5 个字段，客户端立刻取
            # createTm（PlayerDataCenter.lua:378）→ nil → 断连。用新号抓包真值
            # 里的建号时间补齐；不写死时间戳。
            try:
                path = os.path.join(os.path.dirname(__file__), "data",
                                    "newaccount_truth.json")
                with open(path, encoding="utf-8") as f:
                    create = (json.load(f).get("create") or {})
                rel = int(create.get("createRelativeToBorn") or 0)
                srv = int(create.get("serverTm") or 0)
            except Exception:
                rel = srv = 0
            return {"createTm": {"createTm": srv, "serverTm": srv,
                                 "createRelativeTm": rel}}
        if fq == "proto_csmsg.SC_ACTIVITY_Detail":
            # 战令入口收敛会把 actCat=1 且 actId != 当前激活 id 的帧全部删掉；
            # 兜底帧必须跟随配置里的激活 id，否则又变回 0B。
            try:
                act_id = int((self.unlock_cfg or {}).get("battlepass_active_id") or 0)
            except (TypeError, ValueError):
                act_id = 0
            act_id = act_id or 1
            return {"data": {str(act_id): {
                "id": act_id, "actCat": 1, "actId": act_id, "lifeCat": 1,
                "tm": {"bornTm": 0, "startTm": 0, "endTm": forever_tm(),
                       "rewardStartTm": 0, "rewardEndTm": 0,
                       "destoryTm": 0, "durationTm": 0},
                "ct": {"enterType": 1, "order": 1, "nameId": 1, "preview": 0},
            }}}
        if fq == "proto_csmsg.SC_MainInterface_Detail":
            return {"ret": 0, "data": {
                "mainPresets": [{"id": 1, "name": "默认"}],
                "curPresetId": 1,
            }}
        return None

    def _login(self):
        """一次推完整包登录数据：从 PlayerState 实时编码（不再回放录制字节）。

        保证 WaitUserPreData 的 9 条一条不缺；其余读类 SC 由 P3 状态应答 / proto 兜底。
        """
        self.stats["login"] += 1
        out = []
        # ---- P2-04：主线任务进度一次性 seed（旧通关记录 → quest.task:<qid>）----
        # 这里是「账号写入目录首次可知」的路径。不 seed 的话，客户端认为旧关卡
        # 已通关（sector_stage.state>=1），而服务端 quest.task:1032 还是 0 →
        # 30233 被进度门控拒绝 → 主线永久停在 1032。
        # 幂等：idem_key=migrate:stage:<sid>:task:<tid>，重复登录零新增。
        # ⚠️ 只在这里读旧真相源；在线扇出（30323/33103）绝不查旧源。
        try:
            import quest_progress
            _seeded = quest_progress.seed_from_legacy(
                getattr(self, "write_base", None))
            if _seeded:
                print("[*] 主线进度 seed %d 条: %s"
                      % (len(_seeded),
                         ", ".join("stage:%d->task:%d" % (s, t)
                                   for s, t, _r in _seeded)))
        except Exception as e:
            print(f"[!] 主线进度 seed 失败（不影响登录）: {e}")
        # condition-28 周期任务（6400/6401/9600/9601）的存量通关数同样要补：
        # 不补的话升级当天这四个日常/周常被门控拦下，玩家领不到。
        # 与主线 seed 同一铁律：只在这里读旧源，在线扇出绝不查旧源。
        try:
            _seeded28 = quest_progress.seed_cond28_from_legacy(
                getattr(self, "write_base", None))
            if _seeded28:
                print("[*] condition-28 进度 seed %d 条: %s"
                      % (len(_seeded28),
                         ", ".join("stage:%d->cond28:%d" % (s, q)
                                   for s, q, _r in _seeded28[:8])))
        except Exception as e:
            print(f"[!] condition-28 进度 seed 失败（不影响登录）: {e}")
        # ---- truth-ownership-migration：关卡通关事实存量 seed ----
        # 旧账号的通关位只在 sector_stage.json，progress.json 的 stage.cleared
        # 是 P0 扇出后才有的影子键。登录时一次性幂等搬运，之后 30279 读点
        # 以 progress 为真相源（progress_stage.cleared_map），老玩家不丢关卡显示。
        # 铁律同主线 seed：只在这里读旧源，在线扇出绝不读。
        try:
            import progress_stage
            _seeded_stage = progress_stage.seed_from_sector(
                getattr(self, "write_base", None))
            if _seeded_stage:
                print("[*] 关卡通关 seed %d 条: %s"
                      % (len(_seeded_stage),
                         ", ".join("stage:%d" % s for s, _r in _seeded_stage[:8])))
        except Exception as e:
            print(f"[!] 关卡通关 seed 失败（不影响登录）: {e}")
        # ---- truth-ownership-migration 第二刀：主线完成事实存量 seed ----
        # 旧账号的主线完成位只在 story_state.completed_tasks（30233 提交写），
        # progress.json 的 quest.task:<qid> 是 P2 门控才有的第二份真相。登录时
        # 一次性幂等搬运（只搬 story_rules 186 条主线白名单），之后 10005 读点
        # 以 progress 为真相源（progress_mainline.merged_completed，取并集）。
        # 铁律同主线 seed：只在这里读旧源，在线提交绝不读。
        try:
            import progress_mainline
            import story_handler as _sh
            from feature_restore import FeatureStore
            from unlock_inject import _story_rules
            _wd = getattr(self, "write_base", None)
            _rules = _story_rules() or {}
            _story = _sh.StoryState(FeatureStore(_wd)).load()
            _seeded_mainline = progress_mainline.seed_from_story(
                _wd, _story.get("completed_tasks") or {},
                story_rules_quests=(_rules.get("quest") or {}).keys())
            if _seeded_mainline:
                print("[*] 主线完成 seed %d 条: %s"
                      % (len(_seeded_mainline),
                         ", ".join("task:%d" % q for q, _r in _seeded_mainline[:8])))
        except Exception as e:
            print(f"[!] 主线完成 seed 失败（不影响登录）: {e}")
        # ---- truth-ownership-migration 第三刀：成就等级已领存量 seed ----
        # 旧账号的已领档位散在 ach_claimed / quest_extra.achieve /
        # account_progress.level_picked 三个 json。登录时一次性幂等搬进
        # progress.claimed['achievement.level:<lv>']，之后 30502/30504/30507
        # 读点取并集（account_progress.claimed_levels）。旧发奖幂等桶不清。
        # 铁律同前两刀：只在这里读旧源，在线领奖绝不读。
        try:
            import progress_achievement
            from feature_restore import FeatureStore
            _wd = getattr(self, "write_base", None)
            if _wd:
                _ap_store = FeatureStore(_wd)
                _ap = (_ap_store.load("account_progress") or {}).get("achievement") or {}
                _seeded_ach = progress_achievement.seed_from_buckets(
                    _wd,
                    ach_claimed=(_ap_store.load("ach_claimed") or {}).keys(),
                    quest_achieve=(_ap_store.load("quest_extra") or {}).get("achieve", {}).keys(),
                    level_picked=(_ap.get("level_picked") or {}).keys())
                if _seeded_ach:
                    print("[*] 成就已领 seed %d 档: %s"
                          % (len(_seeded_ach), _seeded_ach[:10]))
        except Exception as e:
            print(f"[!] 成就已领 seed 失败（不影响登录）: {e}")
        # ---- 周期任务真值扇出（非官服替代规则）：登录 = 15001「登录游戏」----
        # 服务端登录是 100% 真实事件，按当天隔离 + idem 幂等（同日重复登录不重复+1）。
        # 只写真实写事件，不造进度；无 store 时 fail-open。
        try:
            from progress_store import ProgressStore
            _wd = getattr(self, "write_base", None)
            if _wd:
                _ps = ProgressStore(_wd)
                _period, _r = quest_progress.advance_cycle(
                    _ps, 15001, source="login")
                if _r is not None and getattr(_r, "changed", False):
                    print("[*] 周期任务 15001 登录进度已记: period=%s" % _period)
        except Exception as e:
            print(f"[!] 周期任务登录扇出失败（不影响登录）: {e}")
        # ---- 从本地存档（PlayerState）编码登录突发 ----
        st = self.state
        # ⚠️ seq 只在客户端确实要求重连时回填（见 handle() 里的判定）。
        # 无条件回 seq 会让客户端走 DealReconnectedSeq 重连分支，跳过 WaitUserPreData，
        # 首次登录的 9 条等待永远不满足 → 卡标题页。
        login_msg = {"ret": 0, "role": st.login_role(), "firstLogin": True}
        if getattr(self, "_cs_login_reconnect", False):
            seq_ts = int(time.time()) & 0xFFFF
            login_msg["seq"] = {"clientSeq": seq_ts, "serverSeq": seq_ts}
        else:
            print("[login] 首次登录：SC_Login 不带 seq（走 WaitUserPreData 9 条等待）")
        r = self._emit(REG.cmd_of_fq("proto_csmsg.SC_Login"),
                       self._build("proto_csmsg.SC_Login", login_msg)[0], "proto")
        if r:
            out.append(r)
        push = {"proto_csmsg.SC_SyncUserData": {
            "function": st.function_data(),
            "heroGroup": st.hero_group(),
            "resource": st.resource(),
            "userBrief": st.user_brief(),
            "avg": st.avg_group(),
        }}
        # ---- 10005 基线补齐：push 只合成 5 个字段，会丢掉存档里的其余顶层字段 ----
        #
        # 根因（2026-10-12 真机 logcat，逐字）：
        #   OnTcpError:XLua.LuaException:
        #   PlayerDataCenter.lua:378: attempt to index a nil value (field 'createTm')
        #     在 Game.PlayerData.PlayerDataCenter.SyncUserData 里
        # 客户端解析 SC_SyncUserData 后立刻取 createTm（建号时间）算账期/回归等，
        # 而我们此前只用 push 的 5 个字段合成整包 → createTm / dormData / questGroup /
        # monsterAtlas / logic / rechargeStat / record 等全部缺字段 → Lua 侧 nil →
        # 抛异常 → 帧处理链中断 → 1~2s 内断连并立即重连（16 次真机会话无一存活）。
        #
        # 修法：以存档 sections.json 里 10005 的**完整基线帧**为底，push 的实时合成
        # 字段覆盖其上（两者都是状态驱动，无录制语料依赖）。全解锁注入器在 patch 阶段
        # 作用于编码后的字节，不受影响。
        try:
            sec = ((self.state_replier.sections if self.state_replier else None)
                   or {}).get("10005") or {}
            fr = (sec.get("frames") or [])
            if fr and isinstance(fr[0], dict):
                merged = dict(fr[0])
                merged.update(push["proto_csmsg.SC_SyncUserData"])
                push["proto_csmsg.SC_SyncUserData"] = merged
        except Exception as e:
            print(f"[!] 10005 基线补齐失败（沿用 push 合成）: {e}")
        # ---- 用户外观回填：改名/头像/称号等（33291~33340 十条）----
        #
        # `syncUpdateDiff.userBase` 里**没有** name/avatar/avatarFrame/sex/
        # backgroudPlate/title —— 这十个字段只在登录包 `userBrief.avatar.biref`
        # 里出现。所以客户端的改外观请求是「乐观更新」（用请求值改本地），
        # 一旦重开界面/重登就被基线打回原样。
        # 落盘在 write/user_profile.json，这里覆盖进登录包（`biref` 为底叠加）。
        try:
            import feature_user_profile as FUP
            node = push["proto_csmsg.SC_SyncUserData"]
            writers = getattr(self, "writers", None)
            if writers is not None:
                node["userBrief"] = FUP.patch_user_brief(
                    writers.store, writers.shard, node.get("userBrief") or {})
        except Exception as e:
            print(f"[!] 登录回填用户外观失败: {e}")
        # ---- 充值货币：登录**不回填**（2026-11-11 语义修正）----
        # 旧版在这里把 recharge.json 的绝对货币并进 10005 的 backpack，并调
        # `live.set_item_max()` 写回背包 → 每登录一次就把花掉的石英/金币重新
        # 顶满，「消耗不跨登录持久」。
        # 现在余额唯一真相源是 `live_state` 的 write/resource.json 背包：
        #   · 购买时 `_fake_recharge` 已经 `live.add_items()` 按增量落盘；
        #   · 登录时 `_emit(10005)` 会走 `live.patch(10005)` 的
        #     `_overlay_resource`，把当前余额（含已花掉的）原样覆盖到登录包；
        #   · 所以这里**什么都不用做**，重登保持花掉后的余额，只有再买礼包
        #     才会按 recharge_rewards.json 的实际数量再加一次。
        # 删掉本段后 `_login()` 不再引用 self.recharge，账本退化为纯审计流水。
        # ---- 专武账本并入 10005 的 hero.spWeapon ----
        # ⚠️ 这是「专武解锁/强化后界面不即时刷新」的**第二半**原因（2026-11-11 真机）：
        #    10005 的 heroGroup 由 state.hero_group() 合成，**只有 basic**，从来不带
        #    spWeapon；而 25154/25155 的即时 diff 走的是
        #    HeroData:UpdateHeroData → allSpecWeaponData:CreateOrUpdateHeroWeapon，
        #    它先 `heroData:GetHeroDataSpecWeapon(wid)`：
        #      · 登录时没下发 spWeapon → 取到 nil → **新建**一个 SpecWeaponData 绑上去；
        #      · 而已经打开的 UI（UIArmaInscripta）持有的是**它自己那份**旧实例（level=1）；
        #    结果 diff 生效在新实例上，界面纹丝不动（真机实测：heroDic[1057] 的
        #    SpecWeaponData 是 level=4，面板 _specWeaponData 却是 level=1，两个对象）。
        #    把落盘的 spWeapon 并进 10005 后，面板打开时拿到的就是**已绑定**的那个实例，
        #    diff 调 RefreshSpecWeapon 直接改到面板正在用的对象 → 真正即时刷新。
        try:
            sw_path = os.path.join(self.write_base, "hero_specweapons.json") \
                if self.write_base else None
            if sw_path and os.path.exists(sw_path):
                with open(sw_path, "r", encoding="utf-8") as f:
                    sw = json.load(f) or {}
                heroes = (push["proto_csmsg.SC_SyncUserData"].get("heroGroup") or {}).get("hero") or {}
                n_sw = 0
                for hid, rec in sw.items():
                    node = heroes.get(str(hid))
                    if not isinstance(node, dict) or not isinstance(rec, dict):
                        continue
                    wid = int(rec.get("id") or 0)
                    if wid <= 0:
                        continue
                    node["spWeapon"] = [{"id": wid,
                                         "step": int(rec.get("step", 1) or 1),
                                         "level": int(rec.get("level", 1) or 1)}]
                    n_sw += 1
                if n_sw:
                    print(f"[*] 登录并入专武到 10005 heroGroup {n_sw} 个角色")
        except Exception as e:
            print(f"[!] 登录并入专武失败: {e}")
        # 登录等待集（WaitUserPreData 的 9 条）必须**带真实数据**下发。
        # 根因（2026-10-12 真机）：本分支删除了 responses/ 覆盖层后，这里原用 _build()
        # 只能拿到 responses 模板/合成 fill，导致 BUILDING/EXPLORATION/ACTIVITY/
        # MainInterface/ENDLESS/EFFECTOR 等 6 条被**发成 0B 空包**；客户端 Lua 解析
        # 空包失败 → ~12s 后断连（与 _chat_message 记录的“0B 空包 ~13s 断连”同源）。
        # 修法（状态驱动，非回放）：改走 P3 状态应答（sections.json → proto 重编码），
        # 与按需读类同一条链路。SC_SyncUserData(10005) 例外：由 push 合成 fill + 全解锁
        # 注入器补齐。无分片/编码失败才回落 _build（proto 空消息兜底）。
        for fq in LOGIN_PUSH:
            cid = REG.cmd_of_fq(fq)
            if cid is None:
                continue
            filled = False
            if (cid != 10005 and self.state_replier is not None
                    and cid not in HARMFUL_FULL):
                try:
                    rr = self.state_replier.reply(cid)
                    if rr:
                        for c, b in rr:
                            r = self._emit(c, b, "state")
                            if r:
                                out.append(r)
                        filled = True
                except Exception as e:
                    print(f"[!] 登录分片编码失败 cmd={cid}: {e}")
            if not filled:
                fill = dict(push.get(fq) or {})
                fb = self._login_wait_fallback(fq)
                if fb:
                    fill.update(fb)
                data, err = self._build(fq, fill or None)
                if err:
                    print(f"[!] 登录兜底帧构造失败 cmd={cid}: {err}")
                r = self._emit(cid, data, "proto")
                if r:
                    out.append(r)
        cid = REG.cmd_of_fq("proto_csmsg.SC_SYS_NtfLoginOver")
        if cid:
            r = self._emit(cid, self._build("proto_csmsg.SC_SYS_NtfLoginOver")[0],
                           "proto")
            if r:
                out.append(r)
        return out
