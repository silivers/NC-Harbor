-- home_pop_off.lua —— 关掉主城「自动弹窗队列」（NCPOP，默认补丁第 10 个）
--
-- 症状（2026-11-21 真机走查，证据 界面走查记录）：
--   登录后连弹 >=13 个窗口，关一个弹下一个；勾「今日不再弹出」无效，冷启从头重来。
--   签到 >=8 期（秋颂雍华 / 幽域幻夜 / 终盘待启 / 星辉前奏 / 源点溯行 / 盛夏凉风 /
--   寒冬共聚 / 周年庆典）+ 活动 banner >=5 个（逆波共振 05/26、拟域作战 07/21、
--   钢家与繁枝 08/01、朝光往始 09/26、晓光共览 10/17），其中一期连点 30 次 X 仍在。
--
-- 不是服务端推送：`grep 34053 gateway/logs/stub.log` 全程只有 2 条，都是自己点的领取。
-- 真因是两端默认值相乘：
--   服务端 open_scope(activity)=visible + permanent_open → 每一期活动都算「在期」
--   （ActivityFrameController:__CalculateActivityState 只看帧时间窗）；
--   客户端 HomeController:__StartShowHomeCo 把可弹项塞进 AutoShowCommandList，
--   __TryRunNextAutoShow 是「命令队列」：弹成功就 return，窗口关闭回调再进来跑下一条；
--   单条资格判定 EventNoviceSignData:IsCanPop 里唯一挡重复的 popTime 只存内存，冷启即丢。
--
-- 本补丁在**队列入口**截断：isEnter 时把 AutoShowCommandList 清空（BUDGET=0），
-- 然后把控制权交回原函数 —— 原函数会走到 `#list <= 0` 分支执行 OnAutoShowOver()：
--   isRunningAutoShow=false / ContinueShowNotice("homePop") / 播登录问候 /
--   Broadcast(eMsgEventId.OnOpenHomeUI)
-- 即完全走原生收尾路径，不新增任何状态、不碰协议与存档。
--
-- 为什么不在服务端做：活动「在期」是 OpenState 的前提，关掉就点不进去；
-- 这条队列是纯显示层，按 BOUNDARIES §E 的口径显示层归补丁。
--
-- 逃生：注入前设全局 _G.NCPOP_BUDGET = N（N>0）则只放行前 N 条。
-- 用法：python nc.py serve patchd --force （已在 DEFAULT_PATCHES 里）
-- 判据：logcat `NCPOP drop n=NN` / `NCPOP ok=true`；随后登录直接进主城，零弹窗。
local function P(s) print("NCPOP " .. tostring(s)) end

local G = _G
local BUDGET = 0
do
  local gb = rawget(G, "NCPOP_BUDGET")
  if type(gb) == "number" and gb >= 0 then
    BUDGET = math.floor(gb)
  end
end

local function try_patch()
  local ok, HC = pcall(require, "Game.Home.HomeController")
  if not ok then
    return false, "require_failed:" .. tostring(HC)
  end
  if type(HC) ~= "table" then
    return false, "not_table"
  end
  if HC.__NCPopOff then
    return true, "already"
  end
  local orig = HC.__TryRunNextAutoShow
  if type(orig) ~= "function" then
    return false, "method_missing"
  end

  HC.__TryRunNextAutoShow = function(self, isEnter, notRunNext)
    -- 只在「队列开始跑」这一刻截断；notRunNext / 递归调用原样交给原函数
    if isEnter and type(self.AutoShowCommandList) == "table" then
      local n = #self.AutoShowCommandList
      if n > 0 then
        if BUDGET <= 0 then
          self.AutoShowCommandList = {}
          P("drop n=" .. tostring(n))
        elseif n > BUDGET then
          -- 只看前 BUDGET 条：原队列顺序就是客户端的优先级
          local keep = {}
          for i = 1, BUDGET do
            keep[i] = self.AutoShowCommandList[i]
          end
          self.AutoShowCommandList = keep
          P("trim n=" .. tostring(n) .. " keep=" .. tostring(BUDGET))
        end
      end
    end
    -- 交回原函数：列表已空时它会自己走 OnAutoShowOver()（原生收尾，别在这里重复调）
    return orig(self, isEnter, notRunNext)
  end

  rawset(HC, "__NCPopOff", true)
  return true, "patched"
end

local ok0, why0 = try_patch()
if ok0 then
  P("ok=true " .. why0 .. " budget=" .. tostring(BUDGET))
  return
end

-- 标题页提前注入时模块可能还没被 require 过：挂一次 2s 周期定时器等它可用。
-- 按 PITFALLS W.3，tick 内绝不再次 StartTimer（否则指数增长反而卡帧）。
local TM = rawget(G, "TimerManager")
if TM == nil then
  P("ok=false no-timer err=" .. tostring(why0))
  error("NCPOP patch failed (no TimerManager): " .. tostring(why0))
end

local tick = 0
local function step()
  tick = tick + 1
  local ok, why = try_patch()
  if ok then
    P("ok=true " .. why .. " budget=" .. tostring(BUDGET) .. " after=" .. tostring(tick))
    return
  end
  if tick >= 60 then
    G.__NCPopRetryDone = true
    P("ok=false err=" .. tostring(why) .. " ticks=" .. tostring(tick))
    error("NCPOP patch failed after 60 ticks: " .. tostring(why))
  end
end

TM:StartTimer(2, step)
P("ok=pending err=" .. tostring(why0))
