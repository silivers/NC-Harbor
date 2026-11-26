-- bp_fold.lua : 把活动页底部「麦戈拉通行栈」78 个同名页签折叠成一个可点击切换的入口
-- Usage: python p1_luaprobe.py --file bp_fold.lua --logcat NCFOLD
--
-- 症状（2026-11-19 真机）：活动页底部一整排红白横条全是「麦戈拉通行栈」。
-- 根因：sections.json['33702'] 有 78 个 actCat=1（BattlePass）的开放帧，
--   UIActivityFrameMain:InitFrameMain 会为每个帧从 UIItemPool 取一个
--   UINActivityFrameItem，于是 78 个同名页签把 HorizontalLayoutGroup 挤爆。
--   服务端**不能**只留 1 帧：活动页卡片和底栏页签共用同一批 OpenState 帧。
--
-- 修法（用户选定：底栏保留多个，但用补丁折叠成一个可切换入口）：
--   hook UIActivityFrameMain.InitFrameMain，原逻辑跑完后：
--     1) 收集所有 actCat=1 的页签，按 actId 排序；
--     2) 只留第一个可见，其余 gameObject:SetActive(false)（不改 UIItemPool
--        账本，避免 HideOne 回收后被别的活动复用）；
--     3) 把保留页签的 Toggle 设为不可交互（屏蔽原 onValueChanged），
--        在同一个 GameObject 上加 Button，点击时轮换 actId，并用原来的
--        `self.__OnSelectActivityItem({activityFrameData=frame}, true)` 打开
--        对应战令 —— 这条路径与真点卡片完全一致，不另造 UI 逻辑；
--     4) 页签文字显示「麦戈拉通行栈 i/N」，点一次切下一期。
--
-- 幂等：类表打 __NCFoldPatched；实例打 __NCFolded，重进活动页不会重复折叠。
-- 失败一律 error()（避免 `last_ncact_ok` 假绿）。
local function P(s) print("[NCFOLD] " .. tostring(s)) end

local MOD = "Game.ActivityFrame.UI.UIActivityFrameMain"
local BP_CAT = 1

local function n(v)
  return tonumber(v) or 0
end

local function fold(self)
  if self.__NCFolded then
    return 0
  end
  local dic = self._swithItemDic
  if type(dic) ~= "table" then
    error("no _swithItemDic")
  end
  local frames, items = {}, {}
  for fid, item in pairs(dic) do
    local d = item and item.activityFrameData
    if d ~= nil and n(d.actCat) == BP_CAT then
      local aid = n(d.actId)
      if aid > 0 then
        table.insert(frames, { fid = fid, id = aid, data = d, item = item })
      end
    end
  end
  if #frames <= 1 then
    self.__NCFolded = true
    P("nothing to fold count=" .. tostring(#frames))
    return 0
  end
  table.sort(frames, function(a, b) return a.id < b.id end)

  -- 保留第一项，隐藏其余同名页签（不动 pool 账本）
  local keep = frames[1]
  local hidden = 0
  for i = 2, #frames do
    local go = frames[i].item and frames[i].item.transform
    if go ~= nil and go.gameObject ~= nil then
      go.gameObject:SetActive(false)
      hidden = hidden + 1
    end
    dic[frames[i].fid] = nil
  end
  self.__NCBPFrames = frames
  self.__NCBPIndex = 1
  self.__NCFolded = true

  -- 屏蔽 Toggle 原回调，改挂 Button 轮换
  local item = keep.item
  local tog = item and item.ui and item.ui.tog_SwitchItem
  if tog == nil then
    error("kept tab has no tog_SwitchItem")
  end
  pcall(function() tog.interactable = false end)
  local go = tog.gameObject
  if go == nil then
    error("kept toggle has no gameObject")
  end
  -- 优先用游戏自己的 ExButton（与 ActivityDeliverySimulator 里同款用法），
  -- 避免与同 GO 上的 Toggle 争 Selectable；拿不到再退 Unity Button。
  local btn = nil
  pcall(function()
    if CS.ExButton ~= nil then
      btn = go:GetComponent(typeof(CS.ExButton))
      if btn == nil then
        btn = go:AddComponent(typeof(CS.ExButton))
      end
    end
  end)
  if btn == nil then
    pcall(function()
      btn = go:GetComponent(typeof(CS.UnityEngine.UI.Button))
      if btn == nil then
        btn = go:AddComponent(typeof(CS.UnityEngine.UI.Button))
      end
    end)
  end
  if btn == nil then
    error("cannot add Button to kept tab")
  end
  btn.interactable = true
  btn.onClick:RemoveAllListeners()

  local cb = self.__OnSelectActivityItem
  if type(cb) ~= "function" then
    error("__OnSelectActivityItem is not a function")
  end
  btn.onClick:AddListener(function()
    local fs = self.__NCBPFrames
    if type(fs) ~= "table" or #fs <= 1 then
      return
    end
    self.__NCBPIndex = (n(self.__NCBPIndex) % #fs) + 1
    local cur = fs[self.__NCBPIndex]
    local tag = { activityFrameData = cur.data }
    cb(tag, true)
    if item.ui and item.ui.tex_Name then
      item.ui.tex_Name.text = string.format("麦戈拉通行栈 %d/%d",
        self.__NCBPIndex, #fs)
    end
    P("switch id=" .. tostring(cur.id) .. " idx=" ..
      tostring(self.__NCBPIndex) .. "/" .. tostring(#fs))
  end)

  if item.ui and item.ui.tex_Name then
    item.ui.tex_Name.text = string.format("麦戈拉通行栈 1/%d", #frames)
  end
  P(string.format("folded=%d kept=1 first=%d", hidden, keep.id))
  return hidden
end

local patched = false
local errMsg = nil
local ok, err = pcall(function()
  local okR, cls = pcall(require, MOD)
  if not okR or type(cls) ~= "table" then
    error("require failed: " .. tostring(cls))
  end
  if type(cls.InitFrameMain) ~= "function" then
    error("InitFrameMain not a function")
  end
  if rawget(cls, "__NCFoldPatched") then
    P("already patched")
    patched = true
    return
  end
  local orig = cls.InitFrameMain
  cls.InitFrameMain = function(self, enterType, activityId)
    orig(self, enterType, activityId)
    -- 折叠失败不能反过来打断活动页打开：只记日志，保留原 78 个页签
    local okF, r = pcall(fold, self)
    if not okF then
      P("fold failed: " .. tostring(r))
    end
  end
  rawset(cls, "__NCFoldPatched", true)
  patched = true
  P("hooked " .. MOD)
end)

if not ok then errMsg = tostring(err) end
if ok and patched then
  P("ok=true err=nil hooked=1")
else
  P("ok=false err=" .. tostring(errMsg))
  error("NCFOLD patch failed: " .. tostring(errMsg))
end
