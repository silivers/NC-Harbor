-- pay_bypass.lua v4 —— 离线「支付绕过」客户端侧 Lua 补丁（进程级，游戏重启需重打）
--
-- 背景：RMB 购买项在客户端 PayController:ReqPay 里判定：若 MicaSDKManager:IsUseSdk()
-- 为 true，就走真支付宝/微信 SDK（Java/native，不经游戏 TCP、也不经已接管的网关域名），
-- 离线环境没有真订单接口 → 弹「订单创建发生未知错误」。本补丁在 Lua 层把它改写为
-- 「本地充值」：由离线 stub 回 SC_RECHARGE_ConfirmRewards(10103) 免费到账。
--
-- ===== 为什么 v1/v2 没生效（2026-11-10 复盘）=====
--   PayController 只在商店/支付 UI 打开后才存在（实证见 pay_verify.lua 第 3 行注释）。
--   而 p1_luaprobe 是游戏起来后立刻注入，那时是 nil → 补丁直接 return → 之后点购买
--   仍走原生 SDK → 报错。
--
-- ===== 为什么 v3 也没生效（2026-11-11 真机实证）=====
--   v3 的劫持**成功了**（PayController.__NCPay = true），但三个发包通道**全是 nil**：
--     · `CS_RECHARGE_FakeRecharge` 不是 Lua 全局函数（rawget(_G, ...) == nil）；
--     · `proto_csmsg.CS_RECHARGE_FakeRecharge` 只是**消息名字符串**，type == "string"；
--   → send() 返回 nil → 回退原生 ReqPay → 弹「订单创建发生未知错误」。
--
--   真正的发包函数挂在**网络控制器原型**上（xLua，命名规律 CS_<模块>_<动作>）：
--     NetworkManager.__network_ctrls[31]:CS_RECHARGE_FakeRecharge(goodId, amount) → 20003
--     NetworkManager.__network_ctrls[31]:CS_RECHARGE_RechargeFree(goodId)         → 10105
--   （探测：tid=31 支付相关方法{CS_RECHARGE_ConfirmRewards, CS_RECHARGE_FakeRecharge,
--     CS_RECHARGE_RechargeFree, SC_RECHARGE_ConfirmRewards}；tid=31 即 RECHARGE 模块）
--
-- ===== v4 做法 =====
--   1) 注入时不要求任何支付对象存在，挂 TimerManager 周期定时器每 2s 找 PayController，
--      最多 300 次（≈10 分钟）——用户在商店里点一下，控制器一出现就被接住。
--   2) 找到后 Hook ReqPay；发包通道**调用时**才解析（那时 UI 必然已开）。
--   3) 发包优先级：__network_ctrls[31]:CS_RECHARGE_FakeRecharge(20003)
--      → 同控制器 CS_RECHARGE_RechargeFree(10105) → 全局同名函数（历史兜底）。
--   4) 全部不可用才回退原生 ReqPay（保持原行为，绝不卡死客户端）。
--   5) 附一次性诊断日志 NCPAY，含命中的 tid 与发包结果。
--   6) ★ 必须带「奖励回调」并补齐 ReqPay 的收尾字段 ★
--      只发包不带回调时：服务端 10103/30012 都正常下发、logcat 零报错，
--      但客户端面板不消失、无奖励弹窗、货币也不刷新（2026-11-11 真机复现）。
--      原因见下方 reward_callback 注释：等待链要靠回调才会触发奖励窗。
--
-- ⚠️ 服务端 `_fake_recharge` 构造 10103 时**必须带 syncUpdateDiff.flag[16]**，
--    否则客户端 NetworkDiffDeliver:HandleDiff 不消费 resource 分片，货币纹丝不动
--    （v4 同批已修，见 server/nc_handlers.py）。
--
-- 用法：py p1_luaprobe.py --file pay_bypass.lua --logcat NCPAY
local function P(s) print("NCPAY " .. tostring(s)) end

local G = _G
local function gget(n)
  local ok, v = pcall(function() return G[n] end)
  if ok then return v end
  return nil
end

-- 疑似支付相关的 ControllerTypeId 名字（不同版本命名不同，逐个试）
local TYPE_NAMES = {
  "Pay", "PayController", "Recharge", "RechargeController", "RechargeFree",
  "Store", "Shop", "Mall", "PayMall", "ShopController", "StoreController",
}

-- （v4 删掉了原来那串瞎猜的 FREE_METHODS：真机探测确认控制器上只有
--   CS_RECHARGE_RechargeFree，ReqFreeRecharge / ReqMockPay 之类一个都不存在。）

-- ---------- 诊断：列出 ControllerTypeId 中疑似支付项 ----------
local function dump_type_ids(CT)
  if type(CT) ~= "table" then
    P("ControllerTypeId 非 table: " .. type(CT))
    return
  end
  local hits, total = {}, 0
  for k in pairs(CT) do
    total = total + 1
    local s = tostring(k):lower()
    if s:find("pay") or s:find("recharge") or s:find("shop") or s:find("store")
       or s:find("mall") or s:find("charge") then
      hits[#hits + 1] = tostring(k) .. "=" .. tostring(CT[k])
    end
  end
  table.sort(hits)
  P(string.format("ControllerTypeId 共 %d 项，疑似支付 %d 项: %s",
    total, #hits, (#hits > 0) and table.concat(hits, ", ") or "(无)"))
end

-- ---------- 定位 PayController ----------
local function has_reqpay(c)
  return type(c) == "table" and type(c.ReqPay) == "function"
end

local function find_pay_controller()
  local CM, CT = gget("ControllerManager"), gget("ControllerTypeId")
  -- 1) ControllerManager:GetController（与 actbook_unlock / sign_entry_unlock 同模式）
  if CM and CT then
    -- 1a) 先按已知名字精确取
    for _, name in ipairs(TYPE_NAMES) do
      if CT[name] ~= nil then
        local ok, c = pcall(function() return CM:GetController(CT[name], true) end)
        if ok and has_reqpay(c) then
          return c, "ControllerTypeId." .. name
        end
      end
    end
    -- 1b) 名字猜不中时，扫所有含 pay/recharge/shop/store/mall 的 TypeId 键
    local keys = {}
    pcall(function()
      for k in pairs(CT) do keys[#keys + 1] = k end
    end)
    for _, k in ipairs(keys) do
      local s = tostring(k):lower()
      if s:find("pay") or s:find("recharge") or s:find("shop")
         or s:find("store") or s:find("mall") then
        local ok, c = pcall(function() return CM:GetController(CT[k], true) end)
        if ok and has_reqpay(c) then
          return c, "scan:" .. tostring(k)
        end
      end
    end
  end
  -- 2) 全局名回退
  for _, n in ipairs({"PayController", "RechargeManager", "PayManager",
                      "Game.Pay.PayController", "StoreController"}) do
    local c = gget(n)
    if has_reqpay(c) then
      return c, "global:" .. n
    end
  end
  return nil, nil
end

-- ---------- 定位 RECHARGE 网络控制器（真正的发包通道）----------
-- ★ v4 关键修正（2026-11-11 真机实证）★
--   v3 的三个发包通道**全都是 nil**：`CS_RECHARGE_FakeRecharge` 等
--   **不是 Lua 全局函数**，而 `proto_csmsg.CS_RECHARGE_*` 只是消息名字符串
--   （`"proto_csmsg.CS_RECHARGE_FakeRecharge"`，type=string），拿它 pcall 当然失败。
--   真正的发包函数挂在**网络控制器**原型上：
--       NetworkManager.__network_ctrls[31]:CS_RECHARGE_FakeRecharge(goodId, amount)
--       NetworkManager.__network_ctrls[31]:CS_RECHARGE_RechargeFree(goodId)
--   （探测输出：tid=31 支付相关方法{CS_RECHARGE_ConfirmRewards,
--    CS_RECHARGE_FakeRecharge, CS_RECHARGE_RechargeFree, SC_RECHARGE_ConfirmRewards}）
--   命名规律是 `CS_<模块>_<动作>`，与 tid=1 的 CS_HERO_* 同构。
local RECHARGE_METHODS = { "CS_RECHARGE_FakeRecharge", "CS_RECHARGE_RechargeFree" }

local function find_recharge_ctrl()
  local NM = gget("NetworkManager")
  local ctrls = NM and NM.__network_ctrls
  if type(ctrls) ~= "table" then return nil, nil end
  -- 优先已知 tid=31（RECHARGE 模块），再全表扫（版本差异兜底）
  local c = ctrls[31]
  if type(c) == "table" and type(c.CS_RECHARGE_FakeRecharge) == "function" then
    return c, 31
  end
  for k, v in pairs(ctrls) do
    if type(v) == "table" and type(v.CS_RECHARGE_FakeRecharge) == "function" then
      return v, k
    end
  end
  return nil, nil
end

-- ---------- 奖励回调（★ 绕过的最后一块拼图）----------
-- ⚠️ 2026-11-11 真机：只发包不带回调 → 「点 ¥6 面板不消失、没有奖励弹窗、
--    货币也不刷新」，但服务端日志显示 10103/30012 都发了、logcat 一条报错都没有。
--    原因在客户端等待链：
--      PayNetworkCtrl:CS_RECHARGE_FakeRecharge(goodId, amount, callBack)
--        → cs_WaitNetworkResponse:StartWait(WaitPayFinish, callBack, 10103)
--      PayNetworkCtrl:SC_RECHARGE_ConfirmRewards(msg)
--        → AddWaitData(WaitPayFinish, msg.rb)  ← 只有 StartWait 带了回调，这里才会
--          触发回调 → PayController:OnRecPayReward(objList) → ShowPayReward(rb) 弹窗
--    我们绕过的是 PayController:ReqPay，而回调正是它内部构造的
--    （self.__OnRecPayRewardFunc = BindCallback(self, self.OnRecPayReward)），
--    所以必须由补丁自己补上，否则等待永远挂着。
local function reward_callback(pc)
  local cb = pc.__OnRecPayRewardFunc
  if type(cb) == "function" then return cb end
  local BC = gget("BindCallback")
  if type(BC) == "function" and type(pc.OnRecPayReward) == "function" then
    cb = BC(pc, pc.OnRecPayReward)
    pc.__OnRecPayRewardFunc = cb
    return cb
  end
  -- 兜底：objList[0] 就是 rb，直接走 ShowPayReward
  return function(objList)
    local n = objList and objList.Count or 0
    if n > 0 and type(pc.ShowPayReward) == "function" then
      pcall(pc.ShowPayReward, pc, objList[0])
    end
  end
end

-- ---------- 延迟解析「本地充值」发包通道 ----------
-- 返回 function(goodId, amount) -> 描述字符串（成功）或 nil,原因（失败）
local function make_sender(pc)
  return function(good_id, amount)
    local cb = reward_callback(pc)
    -- a) 网络控制器发包：20003 CS_RECHARGE_FakeRecharge{goodId, amount}
    local ctrl, tid = find_recharge_ctrl()
    if ctrl then
      local ok1 = pcall(ctrl.CS_RECHARGE_FakeRecharge, ctrl, good_id, amount, cb)
      if ok1 then return string.format("20003 FakeRecharge(tid=%s)", tostring(tid)) end
      -- b) 同一控制器上的免费充值：10105 CS_RECHARGE_RechargeFree{goodId}
      if type(ctrl.CS_RECHARGE_RechargeFree) == "function" then
        local ok2 = pcall(ctrl.CS_RECHARGE_RechargeFree, ctrl, good_id, cb)
        if ok2 then return string.format("10105 RechargeFree(tid=%s)", tostring(tid)) end
      end
    end
    -- c) 最后再试全局（历史版本/其它打包方式可能真是全局函数）
    local f = gget("CS_RECHARGE_FakeRecharge")
    if type(f) == "function" then
      local ok = pcall(f, good_id, amount, cb)
      if ok then return "20003 FakeRecharge(global)" end
    end
    local f2 = gget("CS_RECHARGE_RechargeFree")
    if type(f2) == "function" then
      local ok = pcall(f2, good_id, cb)
      if ok then return "10105 RechargeFree(global)" end
    end
    return nil, "找不到 RECHARGE 网络控制器（__network_ctrls 无 CS_RECHARGE_FakeRecharge）"
  end
end

-- ---------- 打补丁 ----------
local function patch(pc, how)
  if pc.__NCPay then return true end
  local orig = pc.ReqPay
  local send = make_sender(pc)

  pc.ReqPay = function(self, a1, a2, a3, a4, a5)
    -- 真实签名 PayController:ReqPay(productId, num, callback, showTitle, afterRewardAction)
    -- goodId / amount 尽力提取：不同版本入参可能是 (goodId, amount) / (cfg) / (id)
    local good_id, amount = 0, 0
    if type(a1) == "number" then good_id = a1 end
    if type(a2) == "number" then amount = a2 end
    if good_id == 0 and type(a1) == "table" then
      good_id = tonumber(a1.goodId or a1.id or a1.mallId or a1.goodsId or 0) or 0
      amount = tonumber(a1.amount or a1.price or 0) or 0
    end

    -- ★ 把原生 ReqPay 里与「奖励弹窗/收尾」相关的字段补齐（否则面板卡住）★
    --   _rewardTitle            → 奖励窗标题
    --   _heroIdSnapShoot        → 奖励窗里角色卡快照（GetHeroSnapshot，缺了会少立绘）
    --   __payCallback           → 支付成功后回调（商店用它关面板/刷新）
    --   __afterRewardAction     → 奖励窗关闭后的后续动作
    --   __OnRecPayRewardFunc    → 10103 到达时由 AddWaitData 触发的回调
    pcall(function()
      self._rewardTitle = a4
      self._heroIdSnapShoot = PlayerDataCenter:TakeHeroIdSnapShoot()
    end)
    self.__payCallback = a3
    self.__afterRewardAction = a5
    if type(self.__OnRecPayRewardFunc) ~= "function"
       and type(self.OnRecPayReward) == "function" then
      local BC = gget("BindCallback")
      if type(BC) == "function" then
        self.__OnRecPayRewardFunc = BC(self, self.OnRecPayReward)
      end
    end

    local tag, err = send(good_id, amount)
    if tag then
      P(string.format("ReqPay 已绕过 -> %s (goodId=%s num=%s)", tag, good_id, amount))
      return
    end
    P("ReqPay 绕过失败: " .. tostring(err) .. " → 回退原生（可能弹「订单创建未知错误」）")
    if orig then return orig(self, a1, a2, a3, a4, a5) end
  end
  pc.__NCPay = true
  P("PayController.ReqPay 已劫持（定位方式: " .. tostring(how) .. "）")

  -- 诊断：打印控制器方法名，便于下次确认有没有原生免费充值入口
  pcall(function()
    local names = {}
    for k, v in pairs(pc) do
      if type(v) == "function" and tostring(k):lower():find("pay") then
        names[#names + 1] = tostring(k)
      end
    end
    table.sort(names)
    P("PayController 支付相关方法: " .. (#names > 0 and table.concat(names, ", ") or "(无)"))
  end)
  return true
end

-- ---------- 主流程：定时重试直到接住 ----------
local ok, e = pcall(function()
  local CT = gget("ControllerTypeId")
  dump_type_ids(CT)

  -- 先试一次（若注入时商店已开，立即生效）
  local pc, how = find_pay_controller()
  if pc then
    pcall(patch, pc, how)
    if pc.__NCPay then
      P("首次尝试即生效，无需定时重试")
      return
    end
  end

  local TM = gget("TimerManager")
  if not TM then
    P("TimerManager 不可用且当前未找到 PayController —— 请打开商店后重新注入本补丁")
    return
  end

  local tick, done = 0, false
  local function step()
    if done then return end
    tick = tick + 1
    local c, h = find_pay_controller()
    if c then
      -- patch 里会给控制器赋字段，若对象是 C# userdata 可能拒绝赋值 → 必须 pcall，
      -- 否则异常会抛回引擎定时器，可能拖挂 UI 帧循环。
      local okp = pcall(patch, c, h)
      if okp and c.__NCPay then
        done = true
        P(string.format("第 %d 次重试命中（约 %ds 后）", tick, tick * 2))
        return
      end
    end
    if tick % 15 == 0 then
      P(string.format("仍在等待支付控制器（已 %ds）… 打开「商店/补给包」界面即可被接住", tick * 2))
    end
    if tick >= 300 then
      done = true
      P("重试 300 次（约 10 分钟）仍未找到 PayController，放弃；请确认商店 UI 已打开后重新注入")
    end
  end
  -- TimerManager:StartTimer 是「周期定时器」（与 sign_entry_unlock.lua 同用法：
  -- 挂一次，之后按周期重复回调），所以这里绝不能回调里再 StartTimer，否则会指数增长。
  pcall(function() TM:StartTimer(2, step) end)
  P("已挂 2s 定时重试（最多 300 次 / 约 10 分钟），等待支付控制器出现")
end)
P("ok=" .. tostring(ok) .. " err=" .. tostring(e))
