-- 行动记录 / 剧情回顾 全解锁补丁（客户端 Lua 层，进程内有效，重启游戏需重打）
-- 用法: python p1_luaprobe.py --file actbook_unlock.lua --logcat NCACT
--
-- 判据（源码级，已实证）：
--   1) 活动回顾条目   isUnlock = not IsAvgUnlock(id) and IsAvgPlayed(id)
--   2) HeroGrow/V3    isUnlock = IsAvgUnlock(id)            <- 与 1) 反向！
--   3) SectorII 科技线 isUnlock = IsAvgUnlock(id)           <- 与 1) 反向！
--   4) Carnival24     isUnlock = actHisSpecialData:IsHaveCarnival24Data and IsUnLockMemoryFragMent
--   5) WhiteDay/Spring 走 ReviewProcessFunc，进度不走 CPRData
-- 结论：不可能靠单个 IsAvgUnlock 取值同时满足 1) 与 2)(3)，
--       故改为在"显示层"统一兜底：GroupData 一律解锁 + 进度数字一律拉满。
local function P(s) print("NCACT " .. tostring(s)) end

local ok, e = pcall(function()
  -- 0) 撤销上一版粗补丁（IsAvgUnlock 恒 false 会把 HeroGrow/V3/科技线 反向锁死）
  local apc = ControllerManager:GetController(ControllerTypeId.AvgPlay, true)
  if apc.__NCUnlock then
    apc.IsAvgUnlock = nil
    apc.__NCUnlock = nil
    P("revert: IsAvgUnlock 粗补丁已撤销")
  end

  -- 1) 显示层：所有剧情/回顾条目一律解锁
  local CPG = require("Game.CommonUI.PlotReview.CommonPoltReviewGroupData")
  if not CPG.__NCPatched then
    CPG.__NCPatched = true
    CPG.SetAvgGroupDataIsUnlock = function(self, isUnlock, unlockDes)
      self.isUnlock = true
      self.unlockDes = nil
      return self
    end
    P("patch1: GroupData.SetAvgGroupDataIsUnlock -> always true")
  end

  -- 2) 进度数字：unlock = total
  local CPR = require("Game.CommonUI.PlotReview.CommonPoltReviewData")
  if not CPR.__NCPatched then
    CPR.__NCPatched = true
    CPR.SetCPRUnlockNum = function(self, totalNum4Show, totalUnlockedNum4Show)
      self.totalNum4Show = totalNum4Show
      self.totalUnlockedNum4Show = totalNum4Show
    end
    P("patch2: CPRData.SetCPRUnlockNum -> unlock=total")
  end

  -- 3) Carnival24（半影迹印）记忆碎片历史数据
  local his = PlayerDataCenter.actHisSpecialData
  if not his.__NCPatched then
    his.__NCPatched = true
    his.IsHaveCarnival24Data = function(self, actId) return true end
    his.IsUnLockMemoryFragMent = function(self, actId, memoryStateId) return true end
    P("patch3: ActHisSpecialData Carnival24 -> always true")
  end

  -- 4) WhiteDay(12) / Spring(24)：进度由 ReviewProcessFunc 直接回调，不走 CPRData
  local eDyn = require("Game.ConfigData.eDynConfigData")
  local HBO = require("Game.HandBook.UI.Activity.HandBookActReviewOpenFunc")
  if not HBO.__NCPatched then
    HBO.__NCPatched = true
    HBO.ReviewProcessFunc[12] = function(actId, callback)
      ConfigData:LoadDynCfg(eDyn.activity_white_day_photo)
      local d = ConfigData.activity_white_day_photo[actId]
      local n = (d ~= nil and table.count(d) or 0) + 2
      ConfigData:ReleaseDynCfg(eDyn.activity_white_day_photo)
      if callback ~= nil then callback(n, n) end
    end
    HBO.ReviewProcessFunc[24] = function(actId, callback)
      ConfigData:LoadDynCfg(eDyn.activity_interact_info)
      local m = ConfigData.activity.actTypeMapping[24]
      local fid = m ~= nil and m[actId] or nil
      local ids = fid ~= nil and ConfigData.activity_interact_info.activityAvgsDic[fid] or nil
      local n = ids ~= nil and #ids or 0
      ConfigData:ReleaseDynCfg(eDyn.activity_interact_info)
      if callback ~= nil then callback(n, n) end
    end
    P("patch4: ReviewProcessFunc[12 WhiteDay]/[24 Spring] -> full")
  end
  P("ALL PATCHED")
end)
P("ok=" .. tostring(ok) .. " err=" .. tostring(e))
