-- bp_limit_guard.lua : 战令页「超限奖励格子」在 limit_reward_id<=0 时不渲染，避免 itemCfg nil 中断表格初始化
-- Usage: python p1_luaprobe.py --file bp_limit_guard.lua --logcat NCLIMIT
--
-- 症状（2026-11-19 真机，标准行动/战令页）：
--   打开战令页后表格区一片空白橙色、底部整排红色渲染错误、返回键退不出（卡死）。
--   抓打开瞬间 logcat（PITFALLS M1）：
--     LuaException: UINBaseItem.lua:31 attempt to index a nil value (local 'itemCfg')
--       <- UINBaseItemWithCount.lua:26 InitItemWithCount
--       <- UINBattlePassLimitItem.lua:44 UpdatePassLimitItemUI
--       <- UINBattlePassTable.lua:47 InitBattlePassTable
--       <- UIEventBattlePassV2.lua:48
--   根因：UIEventBattlePassV2:33 对所有战令无条件传 overLimitReward=true，
--   而战令 24（本地配置 battlepass_type[24]）limit_reward_id=0 →
--   `ConfigData.item[0]`=nil → InitBaseItem(nil) 崩 → 表格初始化协程中断 →
--   输入遮罩没撤 → 表现为「退不出/卡死」。46/80 个战令 limit_reward_id<=0。
--
-- 修法：hook UINBattlePassLimitItem.UpdatePassLimitItemUI，仅当 limit_reward_id<=0 时
--   隐藏这个空格子并 return（它本就没有可显示的超限奖励）；有奖励的战令原样走原方法。
--   不编造 item 配置、不改服务端、不动全局 ConfigData.item —— 零副作用。
-- 幂等：类表上打 __NCLimitPatched 标记；真生效后才置位，可被重打。
local function P(s) print("[NCLIMIT] " .. tostring(s)) end

local MOD = "Game.BattlePass.UI.UINBattlePassLimitItem"
local patched = false
local errMsg = nil
local ok, err = pcall(function()
  local okR, cls = pcall(require, MOD)
  if not okR or type(cls) ~= "table" then
    error("require failed: " .. tostring(cls))
  end
  if type(cls.UpdatePassLimitItemUI) ~= "function" then
    error("UpdatePassLimitItemUI not a function")
  end
  if rawget(cls, "__NCLimitPatched") then
    P("already patched")
    patched = true
    return
  end
  local orig = cls.UpdatePassLimitItemUI
  cls.UpdatePassLimitItemUI = function(self, passInfo, clickEvent)
    local passCfg = passInfo and passInfo.passCfg
    local lrid = passCfg and tonumber(passCfg.limit_reward_id) or 0
    if lrid <= 0 then
      -- 没有超限奖励：隐藏这个格子，绝不调用原方法（原方法必崩在 itemCfg nil）
      if self.ui then
        local root = self.ui.spBattlePassItem or self.transform
        if root and root.gameObject then
          root.gameObject:SetActive(false)
        end
      end
      P("skip limit item lrid=" .. tostring(lrid))
      return
    end
    return orig(self, passInfo, clickEvent)
  end
  rawset(cls, "__NCLimitPatched", true)
  patched = true
  P("hooked " .. MOD)
end)

if not ok then errMsg = tostring(err) end
if ok and patched then
  P("ok=true err=nil")
else
  P("ok=false err=" .. tostring(errMsg))
end
