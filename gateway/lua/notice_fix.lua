-- notice_fix.lua : offline GameNoticeController URL patch (PURE ASCII)
-- Root cause (PITFALLS O5): offline IsUseSdk() == false makes LoadUrl()
-- return early, so self.jsonUrl stays nil. GameNoticeController then gets
-- no data.list and :78 indexes a nil table -> Lua error / empty notice page.
-- Fix: replace LoadUrl with a setter that points at the local HTTP stub.
-- Server side endpoint: nc_server.notice_payload() served by the HTTP control
-- port (default 8080). Emulator virtual net maps 172.16.1.2 -> host loopback,
-- so the device can reach it; 127.0.0.1 would mean the device itself (O5).
-- __NC_HOST__ is substituted by start_offline.do_patch with NC_HIJACK_IP.
-- Do NOT call the original LoadUrl: it would clear jsonUrl again.
local function P(s)
  print("[NCNOTICE] " .. tostring(s))
end
local URL = "http://__NC_HOST__:8080/notice"
local ok, ctrl = pcall(require, "Game.GameNotice.GameNoticeController")
if not ok or type(ctrl) ~= "table" then
  P("ok=false err=controller_not_found")
  return
end
if type(ctrl.LoadUrl) ~= "function" then
  P("ok=false err=LoadUrl_missing")
  return
end
ctrl.LoadUrl = function(self)
  self.jsonUrl = URL
  -- 2026-11-21 renderer decision: content_type_id=1 (html) + local endpoint.
  -- GetEncryptHtmlUrl only appends "&notice_id=N", so this base must be a
  -- device-reachable absolute URL. The server wraps the same local placeholder
  -- text into HTML at /notice_html (PITFALLS CB).
  self.noticeHtml = "http://__NC_HOST__:8080/notice_html?"
  P("patched jsonUrl=" .. URL .. " noticeHtml=" .. self.noticeHtml)
end

-- 2026-11-16: DIAGNOSTIC WRAPPER (behaviour unchanged).
-- Evidence that the hook granularity is now right: the device DID issue
-- GET /notice (traffic.jsonl 16:09 / 16:32 / 18:30), so jsonUrl is used and
-- the HTTP path (cleartext + 172.16.1.2) works. What is still unknown is
-- whether the response body is consumed: _OnGNJsonFormUrlCallback silently
-- backs out when `code ~= 0` or `data == nil`, and logs nothing.
-- So log the first bytes of the raw string. Next logcat is then decisive:
--   [NCNOTICE] http len=NNN head={"code":0,...}
--   -> body arrived; if the page is still blank the bug is downstream
--   [NCNOTICE] http empty url=...
--   -> UnityWebRequest failed (TLS/cleartext/timeout), not a Lua problem
-- Keep it on the class table (same granularity as LoadUrl) and idempotent.
-- 2026-11-20 on-device fix (real root cause of blank notice page):
-- Stock GameNoticeController:GetJsonFromURL (decompiled:191-200) rapidjson.decode-s
-- the HTTP string into a table BEFORE calling callback -- callback ALWAYS receives
-- a json.object(table), never a string. The old wrapper did string.sub(str,1,120),
-- throwing `bad argument #1 to 'sub' (string expected, got json.object)` on EVERY
-- successful response; the exception aborted the chain before
-- _OnGNJsonFormUrlCallback -> blank page with no LuaError. Earlier guesses
-- ("hook granularity", "response not consumed") were wrong; the diagnostic code
-- itself was the culprit. Fix: check type first; print key count for tables, sub
-- only for strings; NEVER swallow errors or alter the value passed downstream.
if type(ctrl.GetJsonFromURL) == "function" and not ctrl.__NCNoticeDiag then
  ctrl.__NCNoticeDiag = true
  local origGetJson = ctrl.GetJsonFromURL
  ctrl.GetJsonFromURL = function(self, url, callback, timeout)
    local wrapped = function(val)
      if val == nil then
        P("http nil url=" .. tostring(url))
      elseif type(val) == "string" then
        if val == "" then
          P("http empty url=" .. tostring(url))
        else
          local head = string.gsub(string.sub(val, 1, 120), "[\r\n\t]", " ")
          P("http len=" .. tostring(#val) .. " head=" .. head)
        end
      elseif type(val) == "table" then
        local n, code = 0, tostring(val.code)
        for _ in pairs(val) do n = n + 1 end
        local dn = "nil"
        if type(val.data) == "table" and type(val.data.list) == "table" then
          dn = tostring(#val.data.list)
        end
        P("http table code=" .. code .. " keys=" .. tostring(n)
          .. " list_n=" .. dn)
      else
        P("http type=" .. type(val) .. " url=" .. tostring(url))
      end
      if callback ~= nil then callback(val) end
    end
    return origGetJson(self, url, wrapped, timeout)
  end
  P("diag: GetJsonFromURL wrapped (type-safe)")
end

-- 2026-11-21 UX-12: default tab to system when it has data.
-- Stock GetNewGNType (GameNoticeController.lua:116-124) prefers activity(2):
--   count==0 / count>=2 / _hasNewDic[activity]~=nil -> activity.
-- Offline serves NO activity notices, so activity tab is always empty (HasGameNoticData(2)=false)
-- -> _OnTypeItemClick only shows a tip -> first-glance blank page (PITFALLS CI).
-- Pick the tab that actually has data; prefer system(3), fall back to activity(2)
-- when only activity has data (keeps original semantics), empty -> system.
-- Do NOT call original: it re-selects activity. Idempotent flag guards do_patch tries=3.
-- UIGameNotice.typeList = {system, activity} (OnInit:11) so typeItemDic[3] always exists.
if type(ctrl.GetNewGNType) == "function" and not ctrl.__NCNoticeDefaultTab then
  ctrl.__NCNoticeDefaultTab = true
  local okE, E = pcall(require, "Game.GameNotice.GameNoticEnum")
  local SYS = (okE and E and E.eNoticType and E.eNoticType.system) or 3
  local ACT = (okE and E and E.eNoticType and E.eNoticType.activity) or 2
  ctrl.GetNewGNType = function(self)
    local d = self.gameNoticDatas
    if type(d) == "table" then
      if d[SYS] and #d[SYS] > 0 then return SYS end
      if d[ACT] and #d[ACT] > 0 then return ACT end
    end
    return SYS
  end
  P("GetNewGNType hooked: default -> system when data present")
end
P("ok=true err=none")
-- patchd/do_patch judges success via --logcat NCACT + last_ncact_ok("NCACT")
-- (last line ok=true). This file logs diagnostics under NCNOTICE; NCNOTICE-only
-- output gets misjudged as "no NCACT output" -> applied=false (on-device 2026-11-20).
-- Emit one NCACT verdict line, same as the probes; diagnostics unaffected.
print("NCACT ok=true err=nil tag=NCNOTICE (verdict line; diagnostics under [NCNOTICE])")
