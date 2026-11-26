-- sign_entry_unlock.lua —— 离线「主城入口解锁」客户端侧 Lua 补丁（进程级，游戏重启需重打）
--
-- 背景：离线 stub 让 actCat=4(SevenDayLogin) 的 actId=1 帧真正 OpenState 后，
-- 客户端确实发出了 CS_SIGNACTIVITY_Detail(34051)，服务端也正确回了 34052，但签到 UI 点不开。
--
-- 真凶（2026-11-09 模拟器取证）：
--   1) GameNoticeController 加载公告抛 LuaException（GameNoticeController.lua:78），
--      异常打断 HomeController:__TryRunNextAutoShow 的自动引导队列，
--      isRunningAutoShow 永久停在 true；
--   2) HomeController:OnClickActivity 第一行就判断 isRunningAutoShow，为 true 直接 return
--      ⇒ 主城左侧所有活动入口按钮（新手行动/标准行动/重返绿洲）点击被静默丢弃。
--      商店等其它 UI 也会因为残留遮罩表现为「能打开但操作没反应/卡死」。
--
-- ⚠️ 2026-11-18 回归：冷启改到「标题页提前注入」后，本补丁原来不在
-- start_offline.DEFAULT_PATCHES，且脚本在 HomeController 还没创建时直接 return
-- ⇒ 补丁从未生效，用户点什么都没反应。本版修两点：
--   A. 加入默认补丁清单（第 5 个补丁，tag=NCSIGN）；
--   B. 注入时不再依赖 HomeController 已存在，挂**一次** 2s 周期定时器等它出现，
--      找到后持续纠正 isRunningAutoShow（自动引导可能再次把标志置 true）。
--      按 PITFALLS W.3，tick 内绝不再次 StartTimer，否则定时器指数增长反而卡帧。
--
-- 用法：p1_luaprobe.py --file sign_entry_unlock.lua --logcat NCSIGN
local function P(s) print("NCSIGN " .. tostring(s)) end

local G = _G
local function gget(n)
  local ok, v = pcall(function() return G[n] end)
  if ok then return v end
  return nil
end

-- 重复注入保护：只有**定时器真的挂上了**才算已生效。
-- ⚠️ 标记绝不能在注入开始时无条件置位（2026-11-18 审查 S2）：
--    旧版在 pcall 之前就写 __NCSignUnlockPatched=true，一旦首轮失败
--    （标题页 xLua 未就绪），do_patch 的 tries=3 重试全被这里挡住，
--    还打出 "ok=true err=nil already patched" 让上层误判成功 —— 假绿 + 废重试。
--    现在改为成功挂表后才置位，守护到期时清除，保证「重打能救」。
if G.__NCSignUnlockActive then
  P("ok=true err=nil already active")
  return
end

local armed = false
local time_fixed = false    -- 供收尾的 ok= 行上报（外层可见，必须在这里声明）
local ok, e = pcall(function()
  local tick, done = 0, false
  local got_home, diag_done = false, false

  -- ---------- 1) 强制解除 isRunningAutoShow 锁死 ----------
  local function unlock(home)
    pcall(function()
      if home.isRunningAutoShow then
        home.isRunningAutoShow = false
        P("isRunningAutoShow -> false")
      end
      -- 队列残留也清掉，避免下一次自动引导又被异常打断
      if home.AutoShowCommandList and #home.AutoShowCommandList > 0 then
        P("清理残留 AutoShowCommandList " .. #home.AutoShowCommandList .. " 项")
        home.AutoShowCommandList = {}
      end
    end)
  end

  -- ---------- 2) 兜底修正客户端服务器时间戳 ----------
  -- inst.timestamp 曾只有十几（SC_Login.role.timestamp 是对的 1794218914），
  -- 那里需要救火。但**不能无条件覆盖**（2026-11-18 审查 M4）：服务端下发的
  -- 活动时间已做「未来化」，每 10s 把 serverTime 打回本机时间会让客户端时间窗
  -- 判定来回跳。只在明显异常（取不到或 < 2001-09-09）时修正，且一次只修一次日志。
  local time_logged = false
  local function fix_time()
    pcall(function()
      local inst = CS.PlayerDataCenter.Instance
      if not inst or not inst.serverTime then return end
      local ts = nil
      pcall(function() ts = tonumber(inst.timestamp) end)
      if ts ~= nil and ts >= 1e9 then return end   -- 正常，绝不覆盖
      inst.serverTime:UpdateServerTime(os.time())
      time_fixed = true
      if not time_logged then
        time_logged = true
        P("serverTime 异常(" .. tostring(ts) .. ") -> 修正为本机时间")
      end
    end)
  end

  -- ---------- 3) 签到数据诊断（只打一次，确认 34052 已到） ----------
  local function diag()
    pcall(function()
      local dc = gget("PlayerDataCenter")
      dc = dc and dc.eventNoviceSignData
      local dic = dc and dc.dataDic
      if not dic then
        P("eventNoviceSignData.dataDic 为空（34052 未到？）")
        return
      end
      local ids = {}
      for id in pairs(dic) do ids[#ids + 1] = id end
      table.sort(ids)
      P("dataDic 活动数=" .. #ids .. " ids=" .. table.concat(ids, ","))
    end)
  end

  -- ---------- 4) 单次挂表，周期重试直到主页控制器出现 ----------
  local function step()
    if done then return end
    tick = tick + 1

    local CM, CT = gget("ControllerManager"), gget("ControllerTypeId")
    local home = nil
    if CM and CT and CT.HomeController ~= nil then
      pcall(function() home = CM:GetController(CT.HomeController) end)
    end

    if home then
      if not got_home then
        got_home = true
        P(string.format("HomeController 已就绪（第 %d 次重试）", tick))
      end
      unlock(home)
      if not diag_done then
        diag_done = true
        diag()
      end
    end

    if tick % 5 == 0 then fix_time() end
    if tick % 15 == 0 then
      P(string.format("入口解锁守护中（已 %ds，home=%s）",
                      tick * 2, tostring(home ~= nil)))
    end
    if tick >= 300 then
      done = true
      -- 守护结束就撤标记，否则后续重打会被幂等挡在门外、无法重新守护。
      G.__NCSignUnlockActive = nil
      P("守护 300 次（10 分钟）后停止；重打或游戏重启后自动恢复")
    end
    -- ⚠️ 绝不在这里再 StartTimer：TimerManager:StartTimer 是周期定时器，
    -- 回调内重排会指数增长、直接把 UI 帧循环拖死（PITFALLS W.3）。
  end

  local TM = gget("TimerManager")
  if not TM then
    -- 必须抛错让外层 pcall 判失败（2026-11-18 审查 S1）：
    -- 旧版这里只 print 再 return，pcall 正常返回 → 外层打 ok=true →
    -- last_ncact_ok 判成功 → do_patch 返回 True → 冷启流程跳过登录后兜底注入
    -- → 补丁实际没挂上却"全绿"，新手行动/标准行动继续吞点击。
    error("no-timer: TimerManager 不可用（xLua 未就绪），需在登录后重打")
  end
  local started = false
  pcall(function()
    TM:StartTimer(2, step)
    started = true
  end)
  if not started then
    error("no-timer: StartTimer 失败，入口解锁未生效")
  end
  armed = true
  G.__NCSignUnlockActive = true
  P("已挂 2s 周期定时器：等待 HomeController + 持续纠正入口锁（最多 300 次）")
end)

if ok and armed then
  P("ok=true err=nil armed=1 time_fixed=" .. tostring(time_fixed))
else
  P("ok=false err=" .. tostring(e or "not-armed"))
end
