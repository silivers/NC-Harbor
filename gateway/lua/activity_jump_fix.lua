-- 活动入口跳转修复（客户端 Lua 层，进程内有效，重启游戏需重打）
-- 用法: python p1_luaprobe.py --file activity_jump_fix.lua --logcat NCJUMP
--
-- 症状（2026-11-10 真机抓包 + Jump 链路 hook 实证）：
--   探索>活动 卡片 / 主城活动横幅点了没反应，无新增 CS、无 LuaError。
--   hook 显示 ValidateJump(109)=true → Jump(109) → 内部 ValidateJump=true，
--   但 FuncArray[109] (Jump2DynActivity) 从未执行；直接调
--   Jump2DynActivity(nil,{42003}) 可正常打开「质量寻测」玩法页。
--
-- 根因（Game.Jump.JumpManager.lua 反编译源码）：
--   JumpManager:Jump 里 `IsJumpNeedBack2Home(jumpType, argList)` 对 DynActivity
--   返回 true 时，走 `Add2OnHomeUIOpenListern(...)` + `UIUtil.ReturnHome()`，
--   真正的跳转被挂进 back2HomeMsgFunc 等主城 UI 打开事件；离线环境下该回调
--   不触发 → 跳转永久挂起。IsThisActivityJump2Home 对非 SectorActivityType 的
--   actCat（如 42=质量寻测）恒 true，所以绝大多数活动入口都会命中。
--
-- 修法：DynActivity 一律不回城，让 Jump 直接执行 FuncArray[109]。
--   FuncArray 在 Init 时用 BindCallback 绑定了原 Jump2DynActivity 引用，
--   不受本补丁影响；各 actCat 的玩法/场景分支由 Jump2DynActivity 自己处理。
--   已实证直接调用可进玩法，Sector 类活动本来也走「不回城」分支。
local function P(s) print("NCJUMP " .. tostring(s)) end

local ok, e = pcall(function()
  local jm = require("Game.Jump.JumpManager")
  if jm == nil then error("JumpManager require 返回 nil") end
  if jm.__NCJumpPatched then
    P("already patched")
    return
  end
  jm.__NCJumpPatched = true
  local orig = jm.IsJumpNeedBack2Home
  jm.IsJumpNeedBack2Home = function(self, jumpType, argList)
    if jumpType == jm.eJumpTarget.DynActivity then
      return false
    end
    return orig(self, jumpType, argList)
  end
  -- 清掉此前点击挂起的回城回调，避免「回主城后突然跳进活动」的幽灵跳转
  jm.back2HomeMsgFunc = nil
  P("patch: IsJumpNeedBack2Home(DynActivity) -> false; pending back2home cleared")
end)
P("ok=" .. tostring(ok) .. " err=" .. tostring(e))
