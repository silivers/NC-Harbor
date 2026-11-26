-- actframe_resilient.lua : 单个活动帧的 Open/Change/Preview/RunningEnd 回调失败不再中断整批
-- Usage: python p1_luaprobe.py --file actframe_resilient.lua --logcat NCRESIL
--
-- 症状（2026-11-16 真机实证，analysis/shots/login.log）：
--   ActivityFrameChangeFunc.lua:740 attempt to index a nil value (local 'payGiftCtrl')
--   堆栈 ActivityFrameController.lua:501 (upvalue 'func')
--        <- LuaUtil.lua:71 <- __DealStateCollect:649 <- UpdateActivity:117
--   后果：33702 那批 778 个开放帧，轮到「付费礼包」类型时抛异常，循环被中断，
--   其后的 24 帧（actCat 13/17/18/19/20/22/26/38/41/44）永久停在 WaitState(1)：
--   活动列表无卡、主城横幅点了没反应、33744 根本不发。
--
-- 修法：只在这些「单帧回调」外层加 pcall。失败的那一帧仍然不生效（语义不变），
-- 但异常不再冒泡到 __DealStateCollect，其余帧继续走完。
-- 注意：这四张表在客户端是 module-local + `return X`，控制器用 require 拿同一个
--       表引用（ActivityFrameController.lua:5-8），所以就地改表即可生效。
local function P(s) print("[NCRESIL] " .. tostring(s)) end

local MODS = {
  { "ChangeFunc", "Game.ActivityFrame.ActivityFrameChangeFunc" },
  { "OpenFunc", "Game.ActivityFrame.ActivityFrameOpenFunc" },
  { "PreviewFunc", "Game.ActivityFrame.ActivityFramePreviewFunc" },
  { "RunningEndFunc", "Game.ActivityFrame.ActivityFrameRunningEndFunc" },
}

local function wrapTable(tbl, tag)
  if tbl == nil then
    P(tag .. " is nil, skip")
    return 0
  end
  if tbl.__NCResilPatched then
    P(tag .. " already patched")
    return 0
  end
  local n = 0
  for k, fn in pairs(tbl) do
    if type(fn) == "function" then
      tbl[k] = function(...)
        local ok, err = pcall(fn, ...)
        if not ok then
          P(tag .. " cat=" .. tostring(k) .. " err=" .. tostring(err))
        end
      end
      n = n + 1
    end
  end
  setmetatable(tbl, {
    __newindex = function(t, k, v)
      if type(v) == "function" then
        rawset(t, k, function(...)
          local ok, err = pcall(v, ...)
          if not ok then
            P(tag .. " cat=" .. tostring(k) .. " err=" .. tostring(err))
          end
        end)
      else
        rawset(t, k, v)
      end
    end,
    __index = function() return nil end,
  })
  P(tag .. " wrapped=" .. n)
  -- ⚠️ 幂等标记必须真落地：2026-11-16 真机发现只读不写，
  --    patchd 重试/重打会一层层套 pcall（日志三次 total 都是 121）。
  rawset(tbl, "__NCResilPatched", true)
  return n
end

local total = 0
local ok, err = pcall(function()
  for _, m in ipairs(MODS) do
    local tag, mod = m[1], m[2]
    local okR, tbl = pcall(require, mod)
    if not okR then
      P(tag .. " require failed: " .. tostring(tbl))
    else
      total = total + wrapTable(tbl, tag)
    end
  end
  P("total wrapped=" .. total)
end)
-- 统一收尾：do_patch 的 last_ncact_ok() 只认含 "ok=" 的行、且末行 ok=true。
-- 少了这一行，补丁即使生效也恒判「未抓到」→ applied=false → patched_pid 不更新 →
-- --loop 每 15s 重打一次。所有补丁都必须遵守这个契约。
if ok then
  P("ok=true total=" .. tostring(total))
else
  P("ok=false err=" .. tostring(err))
end
