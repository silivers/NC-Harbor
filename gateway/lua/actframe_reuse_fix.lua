-- actframe_reuse_fix.lua : 活动主窗口复用时不清理 selectedId，跨入口打开必崩
-- Usage: python p1_luaprobe.py --file actframe_reuse_fix.lua --logcat NCACTR
--
-- 症状（2026-11-19 真机实证，emulator-5554）：
--   大厅「标准行动 / 新手行动」点击后界面无变化、服务端零请求、logcat 无异常。
-- 取证链（probe_homeclick.lua / probe_actframe.lua）：
--   按钮 active/interactable/CG.blocksRaycasts 全正常；
--   btn_Task:Invoke() 能打开任务界面（⇒ 事件层没问题）；
--   btn_Novice.onClick:Invoke() 抛 XLua.LuaException（Unity 吞掉，只在 logcat 留一行）；
--   直调 OnClickActivity 拿到的完整错误：
--     UIActivityFrameMain.lua:267: attempt to index a nil value (local 'openParam')
--   运行时 dump：selectedId=1002、_enterType=1、activityTypeDic n=113 无 nil 值
--     —— 1002 属于「新手行动」(enterType=2)，而当前字典只装了「标准行动」的 113 帧。
--
-- 根因（客户端 bug，纯窗口复用缺陷）：
--   UIActivityFrameMain:InitFrameMain 每次进入都 `self.activityTypeDic = {}` 重建，
--   但**不清 self.selectedId**。于是：
--     点新手行动 → selectedId = 1002（et=2 的帧）
--     点标准行动 → 字典重建成 et=1 的 113 帧，selectedId 仍是 1002
--     自动选中第一项 → OnSelectActivityItem:
--       local openParam = openActivityPanelParam[self.activityTypeDic[self.selectedId]]
--         ⇒ openActivityPanelParam[nil] = nil
--       if self.selectedId ~= nil and ... then
--         UIManager:DeleteWindow(openParam.UIType, true)   -- 这里崩
--   崩掉后窗口留在半初始化状态，之后点什么都进不去（用户看到的就是「点了没反应」）。
--   官服不会踩：它同一时刻只有一个入口有开放活动，用户没有「先开 A 再开 B」的路径。
--   我方离线服把两个入口都灌满了，这条路径 100% 复现。
--
-- 修法（最小面）：
--   1. InitFrameMain 入口处清 selectedId —— 根因修复；
--   2. OnSelectActivityItem / OnDelete 各加一层 pcall —— 防其它残留路径再崩，
--      异常照样打日志（不静默）。
local G = _G
local function P(s) print("[NCACTR] " .. tostring(s)) end

local CLS = "Game.ActivityFrame.UI.UIActivityFrameMain"

local ok, err = pcall(function()
  -- ---- 独立件：UIManager.DeleteWindow 删不存在的窗口时抛 C# NullReferenceException ----
  -- 这是 OnSelectActivityItem 里 `UIManager:DeleteWindow(openParam.UIType, true)`
  -- 抛 NRE 的来源。它的后果比「崩一下」更隐蔽：异常中断了后面的
  -- `self.selectedId = id`，于是**页签点了视觉上高亮，右侧内容却不切换**
  -- （2026-11-19 真机：新手行动底部页签点「云端探索基金」无反应）。
  -- 只包 pcall：删成功路径行为完全不变，失败则记日志跳过。
  -- 单独用自己的幂等标记，保证主补丁已打过时重打也能装上这一件。
  local UM = G and G.UIManager
  local dw_done = false
  if UM ~= nil then pcall(function() dw_done = (UM.__NCReuseDW == true) end) end
  if UM ~= nil and UM.DeleteWindow ~= nil and not dw_done then
    local origDW = UM.DeleteWindow
    UM.DeleteWindow = function(self, winId, ...)
      local okDW, errDW = pcall(origDW, self, winId, ...)
      if not okDW then
        P("DeleteWindow(" .. tostring(winId) .. ") err=" .. tostring(errDW))
      end
    end
    pcall(function() rawset(UM, "__NCReuseDW", true) end)
    P("hooked UIManager.DeleteWindow")
  end

  local M = require(CLS)
  if M == nil then error("require 返回 nil") end
  if M.__NCReusePatched then
    P("already patched, skip")
    P("ok=true reused=1")
    return
  end

  local origInit = M.InitFrameMain
  local origSelect = M.OnSelectActivityItem
  local origDelete = M.OnDelete
  if type(origInit) ~= "function" then error("InitFrameMain 不是函数") end

  M.InitFrameMain = function(self, enterType, activityId)
    -- 根因：窗口是单例，selectedId 会跨入口残留
    if self.selectedId ~= nil then
      P("clear stale selectedId=" .. tostring(self.selectedId)
        .. " enterType " .. tostring(self._enterType) .. "->" .. tostring(enterType))
    end
    self.selectedId = nil
    return origInit(self, enterType, activityId)
  end

  if type(origSelect) == "function" then
    M.OnSelectActivityItem = function(self, tag, flag)
      local okS, errS = pcall(origSelect, self, tag, flag)
      if not okS then P("OnSelectActivityItem err=" .. tostring(errS)) end
    end
  end

  if type(origDelete) == "function" then
    M.OnDelete = function(self, ...)
      -- OnDelete 里同样有 openActivityPanelParam[activityTypeDic[selectedId]]
      -- （UIActivityFrameMain.lua:352）。若 selectedId 不在当前字典里就直接崩，
      -- 后果比点不开更严重：窗口删不干净 ⇒ 返回按钮以后全部失效（输入遮罩残留）。
      -- 这里把「查不到」的 selectedId 临时置 nil，让原函数跳过 DeleteWindow 分支。
      local dict, sid = self.activityTypeDic, self.selectedId
      local patched_nil = false
      if dict ~= nil and sid ~= nil and dict[sid] == nil then
        P("OnDelete: selectedId=" .. tostring(sid) .. " 不在字典里，跳过子窗口删除")
        self.selectedId = nil
        patched_nil = true
      end
      local okD, errD = pcall(origDelete, self, ...)
      if patched_nil then self.selectedId = sid end
      if not okD then P("OnDelete err=" .. tostring(errD)) end
    end
  end

  rawset(M, "__NCReusePatched", true)
  P("patched init/select/delete")
  P("ok=true reused=1")
end)

if not ok then
  -- 降级分支必须打 ok=false：do_patch 的 last_ncact_ok() 只认带 "ok=" 的行，
  -- 打 ok=true 才是假绿（PITFALLS BD）。这里显形失败，让 do_patch 判 applied=false。
  P("ok=false err=" .. tostring(err))
end
