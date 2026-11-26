-- actbar_declutter.lua : fold the activity-frame bottom tab bar into two clean switchers.
-- Usage: python p1_luaprobe.py --file actbar_declutter.lua --logcat NCTAB
--
-- ROOT CAUSE (2026-11-21 on-device evidence, emulator-5554):
--   The "red square row" at the bottom of the battle-pass page is NOT a NCFOLD
--   leftover. NCFOLD works: only 1 actCat=1 tab stays active (__NCFolded=true,
--   dic bp=1).  The mess comes from the OTHER 43 activity tabs (actCat=4x17,
--   26x6, 27x6, 32x3, 43x3, ...) that this offline server forces all OpenState.
--   UIActivityFrameMain:InitFrameMain puts all 44 into one 1920px
--   HorizontalLayoutGroup (childControlWidth=true, spacing=0) => ~49px/tab:
--   tab names overlap into an illegible wall and each red "selected" sprite
--   shows.  Decisive probe: hiding the 43 non-BP tabs made the whole row vanish.
--
-- FIX (display layer only, mirrors the NCFOLD switcher the user already chose):
--   Keep bp_fold's single "麦戈拉通行栈 i/N" battle-pass switcher untouched.
--   Fold every NON-battle-pass tab into one "活动 i/N <name>" switcher that
--   cycles with the original __OnSelectActivityItem (same open path as a real
--   tab click).  Server frames stay intact -- activity cards still use them.
--   Hidden tabs use SetActive(false) only; never HideOne (pool ledger intact).
--   Failure is pcall-logged (must not break the activity page) but the patch
--   install itself errors on failure (no false green).
local function P(s) print("[NCTAB] " .. tostring(s)) end
local MOD = "Game.ActivityFrame.UI.UIActivityFrameMain"

local function n(v) return tonumber(v) or 0 end

local function declutter(self)
  if self.__NCTabFolded then return 0 end
  local dic = self._swithItemDic
  if type(dic) ~= "table" then error("no _swithItemDic") end

  -- collect non-battle-pass tabs only (actCat ~= 1)
  local frames = {}
  for fid, item in pairs(dic) do
    local d = item and item.activityFrameData
    if d ~= nil and n(d.actCat) ~= 1 and n(d.actId) > 0 then
      table.insert(frames, { fid = fid, id = n(d.actId), data = d, item = item })
    end
  end
  if #frames <= 1 then
    self.__NCTabFolded = true
    P("nothing to fold count=" .. tostring(#frames))
    return 0
  end
  table.sort(frames, function(a, b) return a.id < b.id end)

  -- keep the selected non-BP tab if there is one, else the first
  local keepIdx = 1
  local sid = n(self.selectedId)
  for i, f in ipairs(frames) do
    if f.id == sid then keepIdx = i break end
  end
  local keep = frames[keepIdx]

  local hidden = 0
  for i, f in ipairs(frames) do
    if i ~= keepIdx then
      local tr = f.item and f.item.transform
      if tr ~= nil and tr.gameObject ~= nil then
        pcall(function() tr.gameObject:SetActive(false) hidden = hidden + 1 end)
      end
      dic[f.fid] = nil
    end
  end
  self.__NCTabFrames = frames
  self.__NCTabIndex = keepIdx
  self.__NCTabFolded = true

  -- Tab hiding above is THE visual fix and is already done. Everything below
  -- only wires the cycle switcher.  Pure-Lua: wrap the kept tab's existing
  -- changeValueFunc (the original __OnSelectActivityItem closure) instead of
  -- touching C# Button components -- UINActivityFrameItem:OnSwitchValueChange
  -- calls changeValueFunc(self, flag) on every real toggle click, so no Button
  -- injection is needed and the tab keeps all its original hit/color behavior.
  local item = keep.item
  local function label(f, idx)
    if item and item.ui and item.ui.tex_Name then
      local nm = "?"
      pcall(function() nm = tostring(f.data.name or "?") end)
      pcall(function()
        item.ui.tex_Name.text = string.format("%s %d/%d", nm, idx, #frames)
      end)
    end
  end
  local okWrap, wrapErr = pcall(function()
    if item == nil then error("kept item is nil") end
    local origCB = item.changeValueFunc
    if type(origCB) ~= "function" then error("changeValueFunc not a function") end
    item.changeValueFunc = function(_self, flag)
      if not flag then return end  -- only on "turned on", not on deselect
      local fs = self.__NCTabFrames
      if type(fs) ~= "table" or #fs <= 1 then
        return origCB(_self, flag)
      end
      self.__NCTabIndex = (n(self.__NCTabIndex) % #fs) + 1
      local cur = fs[self.__NCTabIndex]
      origCB({ activityFrameData = cur.data }, true)
      label(cur, self.__NCTabIndex)
      P("switch id=" .. tostring(cur.id) .. " idx=" ..
        tostring(self.__NCTabIndex) .. "/" .. tostring(#fs))
    end
  end)
  if not okWrap then
    P("cycle wrapper unavailable (toggle still opens kept activity): " .. tostring(wrapErr))
  end
  label(keep, keepIdx)
  P(string.format("folded=%d kept=%d total=%d cycle=%s",
    hidden, keep.id, #frames, tostring(okWrap)))
  return hidden
end

local patched, errMsg = false, nil
local ok, err = pcall(function()
  local okR, cls = pcall(require, MOD)
  if not okR or type(cls) ~= "table" then error("require failed: " .. tostring(cls)) end
  if type(cls.InitFrameMain) ~= "function" then error("InitFrameMain not a function") end
  if rawget(cls, "__NCTabPatched") then P("already patched") patched = true return end
  local orig = cls.InitFrameMain
  cls.InitFrameMain = function(self, enterType, activityId)
    orig(self, enterType, activityId)
    local okF, r = pcall(declutter, self)
    if not okF then P("declutter failed: " .. tostring(r)) end
  end
  rawset(cls, "__NCTabPatched", true)
  patched = true
  P("hooked " .. MOD)
end)

if not ok then errMsg = tostring(err) end
if ok and patched then
  P("ok=true err=nil hooked=1")
else
  P("ok=false err=" .. tostring(errMsg))
  error("NCTAB patch failed: " .. tostring(errMsg))
end
