#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""充值/支付类请求的构造。

2026-11-13 从 `nc_handlers.py` 拆出（原单文件 1791 行有效、90 天改 43 次）。
方法体逐字搬移未改写；`Dispatcher` 多继承装配，对外接口不变。

⚠️ 不要在这些方法里 import `nc_handlers` —— 会形成循环。
共享常量与工具一律从 `nc_common` 取。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))

from nc_registry import REG
from nc_common import DIFF_FLAG_RESOURCE, _tlog_tcp  # noqa: E402

# 两条上行归一到同一实现：20003 = pay_bypass 劫持 ReqPay 后发的假充值；
# 10105 = 客户端 IsUseSdk()=false 时走的「免费充值」路径（仅 goodId）。
# 写成模块级常量而不是只留在 docstring，是为了让 feature_audit 的
# 代码扫描能看见真实归属（AT 章：审计的扫描清单本身就是口径）。
FAKE_RECHARGE_CMDS = (20003, 10105)


class RechargeMixin:
    # ------------------------------------------------------------ 支付系统 2.0（W4 持久化）
    def _fake_recharge(self, payload, cs_cmd=20003):
        """CS_RECHARGE_FakeRecharge(20003) / RechargeFree(10105)
        -> SC_RECHARGE_ConfirmRewards(10103)。

        离线「支付绕过」的服务端落点（重做版，含持久化）。
        客户端 RMB 购买经 pay_bypass.lua 劫持 Game.Pay.PayController.ReqPay
        改发 20003（不经真支付宝/微信 SDK）；若客户端走自身非 SDK 分支则发
        10105（仅 goodId）。两条路径在此归一，这里：
          1. 解析 goodId / amount（20003 = {goodId, amount}；10105 = {goodId}）；
          2. 查 recharge_rewards.json 拿到该商品**本次实际发放数量**；
          3. 记审计流水 recharge.json + 按增量写 `live` 背包（write/resource.json，
             余额唯一真相源）；**登录不回填**（详见下方 _login 说明）；
          4. 回 10103：`rb.rewards` = 本次发放量（奖励弹窗显示的就是它），
             `syncUpdateDiff.resource.backpack.updates` = 加完后的**绝对余额**
             （客户端按绝对量 SET）；再补一帧 30012 走通用 diff 管道即时刷新。

        ⚠️ 语义（2026-11-11 用户定稿）：「花掉就花掉、只有再买礼包才补、
           补实际的数量而不是补满」。旧版 grant() 返回账本绝对值 + set-max，
           登录时又把它并进 10005 并 set_item_max 写回背包 → 抽卡花掉的石英
           重登又被补满。现在账本只是审计流水，余额只在购买时 +delta。

        账本缺失或奖励表异常时降级：回 10103 空包（兜底），不让客户端卡死。
        """
        good_id = 0
        amount = 0
        try:
            fq = REG.fq_of(cs_cmd) or "proto_csmsg.CS_RECHARGE_FakeRecharge"
            m = REG.msg_class(fq)()
            m.ParseFromString(payload)
            good_id = int(getattr(m, "goodId", 0) or 0)
            amount = int(getattr(m, "amount", 0) or 0)
        except Exception as e:
            # 解析失败会让 good_id/amount 静默为 0 → 发错东西，或什么都不发。
            _tlog_tcp("error", "充值请求解析失败（good_id/amount 将为 0）",
                      cmd=cs_cmd, stage="parse_recharge",
                      error=repr(e)[:200], body_len=len(payload or b""))

        # 1) 查**这个商品的实际内容**（支付 4.0，2026-11-11 审计修正）
        #    优先级：recharge_rewards.json 显式覆盖 → 配置表商品目录 → __default__ 兜底。
        #    旧版无条件落 __default__（固定 5 种货币），于是买月卡 / 家具 / 皮肤
        #    礼包全都被发成同一批货币 —— 「购买任何东西都返回货币」的根因。
        import pay_catalog as _pc
        reward = self.recharge_rewards.get(str(good_id))
        product = None
        is_bp = False   # 战令权益型商品：零发货，但必须回带 rb 的 10103 让支付等待链结束
        if good_id <= 0:
            # 畸形包（goodId 缺失 / 解析失败 / 被篡改）：**一个东西都不发**。
            # 旧路径会落到 `recharge_rewards.__default__`（1001/1002/1003/1007/1008
            # 五种货币，合计约 2000 万单位）—— 等于「错误输入 → 发巨额资源」。
            # 这里显式拒绝：reward 留空 → grant 返回空 → 走下面的空 10103 兜底，
            # 客户端拿到 ret=0 + 空 rb，既不卡「等待支付结果」也不加钱。
            reward = {}
            source = "invalid_good_id"
            _tlog_tcp("warn", "充值请求 goodId 非法，拒绝发放",
                      cmd=cs_cmd, good_id=good_id, stage="recharge_reject",
                      body_len=len(payload or b""))
        else:
            if reward is None and self.pay_catalog is not None:
                try:
                    product = self.pay_catalog.resolve(good_id)
                except Exception as e:
                    print(f"[!] 商品目录查询失败 goodId={good_id}: {e}")
            if reward is None and product and product.get("kind") == _pc.KIND_BP:
                # 战令权益型商品（100718/100719/100720）：权益已由 33605
                # _bp_buy 落 unlockSenior/unlockUltimate + 33609 diff 下发，
                # 这里**只回空 rb 让 ReqPay 等待链结束**，绝不能落
                # __default__ 发 5 种巨额货币（用户「买了战令到账是货币」根因）。
                reward = {"items": {}, "kind": _pc.KIND_BP, "gift_id": 0}
                source = "catalog:battlepass/权益型-零发货"
                is_bp = True
            elif reward is None and product and product.get("items"):
                reward = {"items": dict(product["items"]),
                          "kind": product["kind"],
                          "gift_id": product.get("gift_id", 0)}
                source = "catalog:%s/%s" % (product.get("source"), product["kind"])
            elif reward is not None:
                source = "recharge_rewards[%s]" % good_id
            else:
                reward = self.recharge_rewards.get("__default__") or {}
                source = "recharge_rewards.__default__"
                # 可诊断：pay_product 已登记但没有奖励定义的「权益型商品」
                # （战令 / 基金 / 签到等）。它们的权益由各自玩法协议发放，
                # 不经 10103；日志标出来，便于后续按 payId 精确覆盖。
                try:
                    if self.pay_catalog is not None and self.pay_catalog.is_known(good_id):
                        source += "[pay_product 已登记/无奖励定义：权益型商品]"
                except Exception:
                    pass

        # 2b) 自选礼包（RMB 两段式）：34500 把 CS_Gift_Buy.params 按
        #     customized_gift 折算后暂存，10103 才是真正的发奖点，这里取走
        #     并合并（一次性消费，重复购买不会重复叠加）。
        if (product and isinstance(reward, dict)
                and reward.get("items") is not None
                and source.startswith("catalog:")):
            try:
                from feature_pay_gift import take_pending
                ex = take_pending(self.write_base, product.get("gift_id", 0))
                if ex:
                    merged = {int(k): int(v)
                              for k, v in reward["items"].items()}
                    for k, v in ex.items():
                        merged[int(k)] = merged.get(int(k), 0) + int(v)
                    reward = dict(reward, items=merged)
                    source += "+custom_select"
            except Exception as _e:
                print(f"[!] 自选礼包折算合并失败: {_e}")

        # 2a) 首充双倍（2026-11-11 补齐，之前是「离线一律基础档」占位）：
        #     `pay_recharge.doubleRewardIdList/NumList` 是**首充档总奖励**
        #     （含基础量 + 额外赠送），不是额外增量。仅当该 payId 从未
        #     购买过、且奖励来自商品目录时替换；recharge_rewards.json 的
        #     人工覆盖仍然优先，不受影响。
        if (product and product.get("kind") == _pc.KIND_QUARTZ
                and product.get("double_items")
                and source.startswith("catalog:")):
            try:
                bought = {str(x) for x in
                          (self.recharge.bought() if self.recharge else [])}
            except Exception:
                bought = set()
            if str(good_id) not in bought:
                reward = {"items": dict(product["double_items"]),
                          "kind": "quartz_first", "gift_id": 0}
                source = "catalog:pay_recharge(first_double)"

        # 2) 审计流水 + 按增量入背包（余额唯一真相源 = live.res）
        #    皮肤/家具是**解锁型资产**，只在 rb 奖励弹窗里展示，不进
        #    resource.backpack.updates（否则客户端把皮肤显示成「数量 1 的材料」）。
        granted = {}
        balances = {}
        pack_granted = {}
        try:
            # good_id <= 0 是畸形包：连账本都不写（否则 `bought` 里会多一个 "0"，
            # 让「买过哪些商品」这份审计数据失真）。
            if self.recharge is not None and good_id > 0:
                granted = self.recharge.grant(good_id, reward)
            pack_granted = {int(k): int(v) for k, v in granted.items()
                            if _pc.item_kind(k) == "pack"}
            if pack_granted and self.live is not None:
                self.live.add_items(pack_granted)
            balances = {
                int(k): (self.live.backpack_count(int(k))
                         if self.live is not None else int(v))
                for k, v in pack_granted.items()
            }
        except Exception as e:
            print(f"[!] 充值记账/入包失败，降级空包: {e}")
            granted, balances, pack_granted = {}, {}, {}

        # 2c) 权益型基金高级档（2026-11-24）：pay_catalog 已把基金 payId 索引
        #     为 KIND_FUND（内容是 senior_item，不再落 __default__ 货币）。
        #     支付成功后把对应 fund 的解锁位落盘——这是解锁位的唯一写者，
        #     Buy handler(33610) 只读回显、不碰此状态（避免双写/凭空解锁）。
        #     失败只告警，不影响 10103 发货主链。
        if granted and product and product.get("kind") == _pc.KIND_FUND:
            try:
                import feature_explore_fund as _ef
                _ef.mark_unlocked_for_pay(
                    self.write_base, good_id, source="fake_recharge:%d" % cs_cmd)
            except Exception as e:
                print(f"[!] 基金解锁位写入跳过 goodId={good_id}: {e}")
        skins = [int(k) for k in granted if _pc.item_kind(k) == "skin"]

        # 3) 构造 10103（奖励简报 = 本次发放量；diff = 加完后的绝对余额）
        #    战令权益型商品 granted 为空，但仍须回带 rb 的 10103：客户端
        #    PayController 的等待链靠 AddWaitData(WaitPayFinish, msg.rb) 收尾，
        #    裸空包（body=b""）会让「激活/升级」面板卡在等待支付结果不消失。
        if granted or is_bp:
            try:
                cls = REG.msg_class("proto_csmsg.SC_RECHARGE_ConfirmRewards")
                # ⚠️ 两个坑在本轮（2026-11-11）真机双双击中：
                #
                # 1) flag 是 SyncUpdateDiff 的 **required** 字段，客户端
                #    NetworkDiffDeliver:HandleDiff 只遍历 `diffOrderList` 里
                #    **flag 中存在的枚举**（NetworkDiffDeliver.lua:668-683）。
                #    漏掉 flag[16] → __HandleDiffEnum 不调用 → 分片被整个丢弃。
                #
                # 2) 货币在**背包**里，不在 `resource.currency`：
                #    登录包 10005 的 resource 只有 `backpack`，没有 `currency`
                #    （实测 sections.json 10005.frames[0].resource.keys() == ['backpack']），
                #    客户端 PlayerDataCenter.itemDic 里 1002/1003/1007/1008 都是
                #    普通 item（GetItemCount 直接读它们）。写 `currency.data` 客户端
                #    根本不认 —— 所以「服务端落盘了、界面纹丝不动」。
                #    正确形状与抽卡 handler 一致：resource.backpack.updates = {id:{id,count}}，
                #    count 是**绝对数量**（同 lottery_handler 的 updates 口径）。
                # ⚠️ `flag` 与子消息必须成对：置了 flag[16] 但
                # resource.backpack.updates 为空会触发客户端 "can't apply diff"，
                # 整帧被丢弃（2026-11-11 人形养成踩过）。纯皮肤/家具礼包的
                # balances 为空 → 这里**不能**带 resource 分片，只靠 rb 弹窗。
                fill = {
                    "ret": 0,
                    # ⚠️ `rb`（奖励简报）**必须给**，否则客户端卡在「等待支付结果」：
                    #    PayNetworkCtrl:SC_RECHARGE_ConfirmRewards（Game.Pay.PayNetworkCtrl.lua:18）
                    #      → cs_WaitNetworkResponse:AddWaitData(WaitPayFinish, msg.rb)
                    #      → 等待完成才回调 PayController:OnRecPayReward(objList)
                    #      → objList[0] 就是 rb，ShowPayReward 用它弹奖励窗；
                    #    rb 为 nil 时 AddWaitData 拿不到数据 → 等待永不结束 →
                    #    「点 ¥6 之后面板不消失、既没有奖励弹窗、货币也不刷新」
                    #    （真机 2026-11-11 复现，logcat 无任何报错，最容易误判成"没发包"）。
                    #    rewards 是 map<int64,int64> = itemId -> 数量。
                    #    ⚠️ 这里放**本次实际发放量**（granted），不是累计余额：
                    #    弹窗要显示「这个礼包给了什么、给了多少」，买两次应显示
                    #    两次同样的数字，而不是把余额越滚越大。
                    "rb": {
                        "goodId": int(good_id),
                        "rewards": {str(k): int(v) for k, v in granted.items()},
                        # 皮肤礼包：客户端 HandleNewSkins() 用它把奖励窗里的
                        # 皮肤标成「NEW」（不设 isSkinGift，避免误走
                        # skinGiftConvertSkinIds 的皮肤券折算分支）。
                        "newSkinIds": skins,
                    },
                }
                sd = None
                if balances:
                    sd = {
                        "flag": {str(DIFF_FLAG_RESOURCE): True},
                        "resource": {
                            "backpack": {
                                "updates": {
                                    str(k): {"id": int(k), "count": int(v)}
                                    for k, v in balances.items()
                                }
                            }
                        },
                    }
                # 月卡：除首次奖励外还要带 DIFF_MONTHCARD(20) 分片，客户端
                # MonthCardData 才会显示「已激活 / 剩余天数」。形状取自
                # SC_MONTH_CARD_SyncDiff.update = map<uint32, MonthCardInfo{id,
                # expireAt, nextSendAt, notifyAt, discountDuration, isPrivilege}>。
                if product and product.get("kind") == "month_card":
                    import time as _time
                    from feature_restore import DIFF_FLAG as _DF
                    cid = int(product.get("card_id") or 0)
                    dur = int(product.get("duration_days") or 30)
                    if cid > 0:
                        now = int(_time.time())
                        sd = sd or {"flag": {}}
                        sd["flag"][str(_DF["MONTHCARD"])] = True
                        sd["monthCard"] = {"update": {str(cid): {
                            "id": cid,
                            "expireAt": now + dur * 86400,
                            "nextSendAt": now,
                            "notifyAt": 0,
                            "discountDuration": 0,
                            "isPrivilege": False,
                        }}}
                        # 每日奖励状态落盘（feature_monthcard.activate）：
                        # 之前只发首充奖励 + 激活分片，之后每天登录不再发任何
                        # 每日奖励。33504 进签到页时按天补发，数值来自配置表。
                        try:
                            import feature_monthcard as _mc
                            if getattr(self, "writers", None) is not None:
                                _mc.activate(self.writers._feature_ctx(), product)
                        except Exception as _e:
                            print(f"[!] 月卡每日状态落盘失败: {_e}")
                if sd:
                    fill["syncUpdateDiff"] = sd
                msg = cls()
                from google.protobuf import json_format
                json_format.ParseDict(fill, msg, ignore_unknown_fields=True)
                body = msg.SerializeToString()
            except Exception as e:
                print(f"[!] 10103 构造失败，降级空包: {e}")
                body = b""
        else:
            body = b""

        r = self._emit(10103, body, "fake_recharge")
        out = [r] if r else []
        if r:
            print(f"[*] 假充值 cs={cs_cmd} goodId={good_id} amount={amount} "
                  f"[{source}] -> 10103 本次发放 {len(granted)} 种 / "
                  f"{sum(granted.values())} 单位（皮肤 {len(skins)} 件，"
                  f"入包 {len(balances)} 种）")
        else:
            print("[!] FAKE-RECHARGE 10103 构造失败")

        # ---- 再补一帧 30012 SC_RESOURCE_SyncUpdateDiff ----
        # ⚠️ 真机实证（2026-11-11）：10103 里就算带齐 flag[16] + backpack.updates，
        #    客户端也**不更新货币**——它处理 10103 走的是 PayController 自己的
        #    __OnRecPayRewardFunc / OnRecPayReward（只认 rb 奖励简报弹框），
        #    不走 NetworkDiffDeliver 的通用 diff 管道。
        #    而 30012（SC_RESOURCE_SyncUpdateDiff）走通用管道，登录时
        #    `live.patch(10005)` 也是同一套背包口径，实测可即时刷新数字。
        if balances:
            try:
                from google.protobuf import json_format as _jf
                cls2 = REG.msg_class("proto_csmsg.SC_RESOURCE_SyncUpdateDiff")
                m2 = cls2()
                _jf.ParseDict({"backpack": {"updates": {
                    str(k): {"id": int(k), "count": int(v)}
                    for k, v in balances.items()
                }}}, m2, ignore_unknown_fields=True)
                r2 = self._emit(30012, m2.SerializeToString(), "fake_recharge-push")
                if r2:
                    out.append(r2)
                    print(f"[*] 假充值补推 30012（即时刷新余额 {len(balances)} 种）")
            except Exception as e:
                print(f"[!] 假充值 30012 补推失败（10103 已发，重登仍可到账）: {e}")
        return out
