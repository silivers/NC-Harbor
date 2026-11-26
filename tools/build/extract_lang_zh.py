# -*- coding: utf-8 -*-
"""从客户端 configs.ab 提取 LuaConfigs.locale_text.lua -> 中文语言表 lang_zh.json。

真实链路（2026-11-11 实测打通，此前 zh_cn.ab 路线是死路）：
  1. zh_cn.ab（res/language/bytes/）是 **空壳**：合法 UnityFS 头但 TextAsset
     `zh_cn` 长度为 0，设备本地、resources_backup.tar、官服时期备份三者 md5
     一致（ba1cd92f93f4859a1ccccddffd295db1）——中文文本不走这个文件。
  2. 真相源：`luascripts/configs.ab` 里的 `LuaConfigs.locale_text.lua`
     （3.7MB Lua 5.3 字节码，text-id -> 中文，34269 条）。
  3. configs.ab 的 UnityFS 头前有 **8 字节前置零**，UnityPy 直接 load 会
     静默返回 0 对象；必须先剥掉前缀再解析。
  4. 字节码头是 xLua 定制版（format=1、32 字节头），unluac 拒绝；把前 32
     字节替换成标准 33 字节头后 unluac v1.2.2 可直接反编译。

用法：
  # 1) 设备拉取（模拟器开机后；Git Bash 下加 MSYS_NO_PATHCONV=1 防路径转换）：
  adb pull /sdcard/Android/data/com.sunborn.neuralcloud.cn/files/bundles/res/luascripts/configs.ab configs.ab
  # 2) 提取（需要 java + analysis/unluac.jar + UnityPy）：
  python tools/build/extract_lang_zh.py configs.ab

输出：
  server/data/lang_zh.json   {"_meta": {...}, "<text-id>": "中文名", ...}
  （name_lookup._lang() 会跳过 _ 前缀键；重启面板后 /api/names 即中文化）

实测覆盖（2026-11-11）：hero 93/93、item 5840/5896 (99.1%)、gift 499/499、
fairy 5/5。623 张 LuaConfigs 的 name 字段都是 text-id，全部经本表解析。
"""
import json
import os
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)  # nc_bootstrap 引导（tools/build/ -> 仓库根）
import nc_bootstrap  # noqa: F401,E402

OUT = os.path.join(nc_bootstrap.SERVER, "data", "lang_zh.json")
UNLUAC = os.path.join(HERE, "analysis", "unluac.jar")
MIN_ENTRIES = 1000

# xLua 定制 32 字节头 -> 标准 Lua 5.3 33 字节头（int=4, size_t=4, instr=4,
# lua_Integer=8, lua_Number=8；LUAC_INT=0x5678, LUAC_NUM=370.5）
STD_HDR = (b"\x1bLua" + bytes([0x53, 0x00])
           + bytes([0x19, 0x93, 0x0D, 0x0A, 0x1A, 0x0A])
           + bytes([4, 4, 4, 8, 8])
           + struct.pack("<q", 0x5678)
           + struct.pack("<d", 370.5))
assert len(STD_HDR) == 33


def load_textasset(ab_path, want):
    """从 .ab（自动剥 8 字节前缀）里取名为 want 的 TextAsset 字节。"""
    import UnityPy
    raw = open(ab_path, "rb").read()
    idx = raw.find(b"UnityFS")
    if idx > 0:
        raw = raw[idx:]                     # 剥前置零（否则 UnityPy 静默 0 对象）
    env = UnityPy.load(raw)
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        d = obj.read()
        name = str(getattr(d, "m_Name", "") or getattr(d, "name", ""))
        if name == want:
            s = getattr(d, "m_Script", None)
            if hasattr(s, "encode"):
                s = s.encode("utf-8", "surrogateescape")
            return bytes(s)
    return None


def decompile(lua_bytes):
    """xLua 定制头字节码 -> unluac 反编译源码文本。"""
    if lua_bytes[:4] != b"\x1bLua":
        raise SystemExit("[!] 不是 Lua 字节码")
    norm = STD_HDR + lua_bytes[32:]
    tmp = os.path.join(tempfile.gettempdir(), "nc_locale_text_norm.luac")
    with open(tmp, "wb") as f:
        f.write(norm)
    r = subprocess.run(["java", "-jar", UNLUAC, tmp],
                       capture_output=True, timeout=600)
    if r.returncode != 0 or not r.stdout:
        raise SystemExit("[!] unluac 失败: "
                         + r.stderr.decode("utf-8", "replace")[:300])
    return r.stdout.decode("utf-8", "replace")


def unesc(s):
    """unluac 输出的 Lua 字符串转义（\\ddd 十进制为主）-> 文本。"""
    out = bytearray()
    i = 0
    mapping = {"n": 10, "t": 9, "r": 13, "\\": 92, '"': 34, "'": 39,
               "a": 7, "b": 8, "f": 12, "v": 11, "\n": 10}
    while i < len(s):
        c = s[i]
        if c == "\\":
            n = s[i + 1]
            if n.isdigit():
                j = i + 1
                num = ""
                while j < len(s) and s[j].isdigit() and len(num) < 3:
                    num += s[j]
                    j += 1
                out.append(int(num) & 0xFF)
                i = j
                continue
            out.append(mapping.get(n, ord(n)))
            i += 2
            continue
        out.extend(c.encode("utf-8"))
        i += 1
    return bytes(out).decode("utf-8", "replace")


def parse_entries(dec_text):
    import re
    entries = {}
    for m in re.finditer(r'\[(\d+)\] = "((?:[^"\\]|\\.)*)"', dec_text):
        entries[m.group(1)] = unesc(m.group(2))
    return entries


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    src = argv[0]
    if not os.path.isfile(src):
        print("[!] 路径不存在: %s" % src)
        return 1
    lua = load_textasset(src, "LuaConfigs.locale_text.lua")
    if lua is None:
        print("[!] %s 中未找到 LuaConfigs.locale_text.lua" % src)
        return 1
    print("[*] locale_text.lua: %d 字节（xLua 字节码），unluac 反编译中…" % len(lua))
    entries = parse_entries(decompile(lua))
    print("[*] 解析条目: %d" % len(entries))
    if len(entries) < MIN_ENTRIES:
        print("[!] 条目不足 %d，不落盘" % MIN_ENTRIES)
        return 1
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({"_meta": {"source": os.path.basename(src)
                         + " LuaConfigs.locale_text.lua (unluac)",
                         "count": len(entries)},
               **entries},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    print("[+] 已写入 %s（%d 条，%d 字节）—— 重启面板后 ID 即中文化"
          % (OUT, len(entries), os.path.getsize(OUT)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
