-- fairy_unlock_fix.lua - 修复「圣灵（妖精）入口进度 0 / 点进去报 can't get fairyLotteryPoolData」
--
-- 现象（2026-11-11 真机）：
--   · 主界面右侧「圣灵」进度条恒为 0；
--   · logcat 每个资源变动都刷 LUA Error:can't get fairyLotteryPoolData, pls check lotter pool info.
--     （UINHomeRight.lua:788 RefreshFairyBtn ← HomeController.lua:1648 OnupdateFairyCostItemNum）
--
-- 根因（探针实证，不是服务端没下发）：
--   服务端 33702 里 901/999 两个 pool_type=3 的活动帧已经按"永久开放"下发
--   （born=0 / destory=未来，durationTm=0，cond 已剥），但客户端 ActivityFrameData 里
--   它们的 _activityState 恒为 WaitState(1)、_unlockTempActivityState 仍是 1：
--     · ActivityFrameData:ctor() 把 _unlockTempActivityState 初始化成 WaitState；
--     · SetActivityStateForFrameCtrl() 在 _unlockTempActivityState ~= nil 时**只写临时槽**，
--       真正的 _activityState 不动；
--     · 真正提交（SetIsActivityUnlockForFrameCtrl）只在 __OpenActivitys / __PreviewActivitys
--       里调用 —— 帧在首次 33702 时被判成 Wait 的那些，之后就永久卡在 Wait：
--       后续 33702 走的是 UpdateActivityFrameData（只更新字段，**不重算状态**）。
--   结果 ltrDataDic 里没有任何 pool_type=3 的池 → GetFairyLtrPoolDataList() 返回空
--   → RefreshFairyBtn 取 [1] 得 nil → error（而且 error 之后 Tex_Count 才写 "0"，
--   所以按钮看起来"有但永远 0"）。
--
-- 修法（本补丁，自愈式，不依赖服务端时序）：
--   1) 对 cat=5（抽卡）活动帧做一次一致性修复：**该开却没开**的帧，提交临时槽并置 OpenState；
--   2) 该帧还没有 LotteryPoolData 的，补一句 OpenLtrPoolData（就是 ActivityFrameChangeFunc
--      里那条，入口在更新路径上不会自动补）；
--   3) 刷新主界面右栏，让圣灵进度/按钮立刻正确；
--   4) 包一层 SC_ACTIVITY_Detail，之后每次活动同步都会自动修复（幂等，代价可忽略）。
--
-- 用法：py p1_luaprobe.py --file fairy_unlock_fix.lua --logcat NCFAIRY
local function P(s) print("NCFAIRY " .. tostring(s)) end

local STAT = { repaired = 0, pools = 0 }

local function repair_once(tag)
  local ok, err = pcall(function()
    local ctr = ControllerManager:GetController(ControllerTypeId.ActivityFrame, true)
    if ctr == nil then return end
    local alld = PlayerDataCenter and PlayerDataCenter.allLtrData
    if alld == nil then return end
    local map = ctr.ActivityCatMapping or {}
    local cat5 = map[5]
    if cat5 == nil then return end

    local now = tonumber(PlayerDataCenter.timestamp) or os.time()
    local nFixed, nPool = 0, 0
    for aid, fid in pairs(cat5) do
      local info = fid and ctr.AllActivityFrameDataDic[fid]
      if info then
        local born = tonumber(info.bornTime) or -1
        local dest = tonumber(info.destoryTime) or -1
        local st = tonumber(info:GetActivityFrameState()) or 0
        -- 「本该开放」：已开始（born=-1 视为无起点）且未销毁（dest=-1 视为无终点）
        local should_open = (born == -1 or born <= now) and (dest == -1 or dest > now)
        if should_open and st ~= 3 then
          pcall(function()
            if info._unlockTempActivityState ~= nil then
              info:SetIsActivityUnlockForFrameCtrl()  -- 把临时槽提交到 _activityState
            end
            info:SetActivityStateForFrameCtrl(3)     -- 3 = OpenState
          end)
          nFixed = nFixed + 1
        end
        if (should_open or st == 3) and alld.ltrDataDic[aid] == nil then
          pcall(function()
            alld:OpenLtrPoolData(info)
            nPool = nPool + 1
          end)
        end
      end
    end

    STAT.repaired = STAT.repaired + nFixed
    STAT.pools = STAT.pools + nPool

    local list = alld:GetFairyLtrPoolDataList()
    P(string.format("[%s] fixed=%d pools=%d fairyList=%d",
      tostring(tag), nFixed, nPool, #(list or {})))

    -- 刷新主界面右栏（圣灵进度、抽卡按钮）
    local win = UIManager:GetWindow(UIWindowTypeID.Home)
    local right = win and win.homeRightNode
    if right then
      pcall(function() right:RefreshFairyBtn() end)
      pcall(function() right:RefreshLotteryBtn() end)
    end
  end)
  if not ok then P("repair error: " .. tostring(err)) end
end

-- 包一层活动同步：每次 33702 到达后自愈
local function hook_sync()
  local ok = pcall(function()
    local net = NetworkManager:GetNetwork(NetworkTypeID.ActivityFrame)
    if net == nil then return end
    if net.__NCFairyHooked then return end
    local orig = net.SC_ACTIVITY_Detail
    net.SC_ACTIVITY_Detail = function(self, msg)
      if orig then orig(self, msg) end
      repair_once("sync")
    end
    net.__NCFairyHooked = true
    P("SC_ACTIVITY_Detail 已挂钩")
  end)
  return ok
end

local MAX_TRIES = 20

-- 首次 + 兜底轮询（ActivityFrame/PlayerDataCenter 可能还没就绪）
local tries = 0
local step
step = function()
  tries = tries + 1
  hook_sync()
  repair_once("tick" .. tries)
  if tries >= MAX_TRIES then
    -- ⚠️ TimerManager:StartTimer 是「周期定时器」（参数顺序 间隔秒, 回调），
    --    挂一次就重复回调；到点后必须显式停表，否则会一直跑。
    local TM = _G.TimerManager
    if TM and TM.StopTimer then
      pcall(function() TM:StopTimer(step) end)
      P("已停止轮询（" .. MAX_TRIES .. " 轮）")
    end
  end
end

local TM = _G.TimerManager
local okT = false
local okFirst, errFirst = true, nil
if TM and TM.StartTimer then
  okT = pcall(function() TM:StartTimer(3, step) end)
end
if not okT then
  -- 定时器不可用就至少立刻跑一次
  okFirst, errFirst = pcall(step)
end
P("fairy_unlock_fix 已载入（定时器=" .. tostring(okT) .. "）")
-- 统一成功标记：actbook/pay/jump 三补丁都以 "ok=<bool> err=<err>" 结尾，
-- start_offline.do_patch 的 last_ncact_ok() 只认这个形状。此前本文件缺该行，
-- 导致补丁明明已生效却被判「未抓到 NCFAIRY 输出」→ state.patched_pid 不写
-- → doctor 长期误报「Lua 补丁未打」。
P("ok=" .. tostring(okT or okFirst) .. " err=" .. tostring(errFirst)
  .. " timer=" .. tostring(okT))
