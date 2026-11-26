'use strict';
// p1_luaprobe.js — 向游戏 Lua 运行时注入一段探针代码。
//
// 原理:
//   1. 枚举模块找到 lua 库 (libxlua.so 等)，取 lua_gettop / luaL_dostring 导出
//   2. Interceptor.attach(lua_gettop) —— 它每帧被调用无数次，第一次调用时
//      拿到 lua_State*（主 LuaEnv），随即在该调用栈内 luaL_dostring(chunk)
//   3. chunk 用 pcall 包裹，所有输出走 print -> Unity logcat (tag: Unity, 前缀 NCPROBE)
//
// 为什么用 attach 而不是 replace（2026-11-26）：
//   replace 对同一地址互斥——10 个补丁连续注入、或 patchd 守护与手动 patch 并发时，
//   第二个脚本 replace 会抛 "already replaced this function"，补丁静默失败。
//   attach 可重复挂载、随 script.detach 自动撤销，多补丁可共存，从机制上消除冲突。
//
// 用法: python p1_luaprobe.py "<lua chunk>"   (chunk 由 py 端经 rpc 传入)

let done = false;
let calls = 0;

rpc.exports = {
  inject: function (chunk) {
    const mods = Process.enumerateModules().filter(m => /lua/i.test(m.name));
    if (mods.length === 0) return 'ERR no lua module: ' +
      Process.enumerateModules().map(m => m.name).join(',');
    const lib = mods[0];
    const EX = {};
    lib.enumerateExports().forEach(e => { EX[e.name] = e.address; });

    const gettop = EX['lua_gettop'];
    const dostring = EX['luaL_dostring'];
    if (!gettop) return 'ERR lua_gettop not exported from ' + lib.name +
      ' (have ' + Object.keys(EX).filter(n => n.indexOf('lua') === 0).slice(0, 20).join(',') + ')';

    let Lmain = null;
    let chunkPtr = Memory.allocUtf8String(chunk);

    let loadstring = EX['luaL_loadstring'];
    let pcall = EX['lua_pcall'];
    let run;
    if (dostring) {
      const ds = new NativeFunction(dostring, 'int', ['pointer', 'pointer']);
      run = function (L) { return ds(L, chunkPtr); };
    } else if (loadstring && pcall) {
      const ls = new NativeFunction(loadstring, 'int', ['pointer', 'pointer', 'pointer']);
      const pc = new NativeFunction(pcall, 'int', ['pointer', 'int', 'int', 'int']);
      run = function (L) {
        const st = ls(L, chunkPtr, Memory.allocUtf8String('NCPROBE'));
        if (st !== 0) return -2;
        return pc(L, 0, -1, 0) === 0 ? 0 : -3;
      };
    } else {
      return 'ERR no luaL_dostring/luaL_loadstring in ' + lib.name;
    }

    // attach 的 onEnter 拿第一个参数 lua_State*；不替换原函数、不改返回值，
    // 因此可被多个补丁脚本重复挂载，detach 时自动撤销。
    Interceptor.attach(gettop, {
      onEnter: function (args) {
        const L = args[0];
        calls++;
        if (calls === 1 || calls === 1000 || calls === 100000) {
          send('dbg calls=' + calls + ' L=' + L);
        }
        if (!done && !L.isNull()) {
          if (Lmain === null) Lmain = L;
          if (L.equals(Lmain)) {
            done = true;
            let rc = -1;
            try { rc = run(L); } catch (e) { send('EXC ' + e); }
            send('NCPROBE dostring rc=' + rc + ' L=' + L + ' lib=' + lib.name +
              ' after ' + calls + ' calls');
          }
        }
      }
    });

    return 'OK attached lua_gettop @ ' + lib.name;
  }
};
