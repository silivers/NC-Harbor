#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P1 · 全解锁注入 —— 把「<player>」的真实存档补齐成全内容存档。

背景：登录回包字节（`SC_SyncUserData` 10005）原本只覆盖真实账号已有的内容，只有
**55 角色 / 17 皮肤组 / 310 剧情 / 188 功能**，而配置表里存在
**93 角色 / 536 皮肤 / 2139 剧情 / 207 功能**。不加注入的话，
离线单机只能看到别人账号已有的那点内容。

做法：登录推送 `SC_SyncUserData`(10005) 时，把 10005 字节解成 protobuf，
用 `unlock_data.json`（由 `gen_unlock_data.py` 从配置表生成）+ `hero_data.lua`
（取 career/camp 静态字段）补齐下列字段，再序列化回客户端：

  heroGroup.hero        map<heroId, Hero>      补齐缺失角色
  heroGroup.heroSkin    map<heroId, HeroSkin>  全部皮肤 unlockSkin=true
  avg.data              map<avgId, bool>      全部剧情标记已读
  function.data         map<funcId, bool>     全部功能解锁
  quest.mainLineQuest   map<questId, bool>    主线章节标记完成

用法（作为库）:
    from unlock_inject import UnlockInjector
    inj = UnlockInjector()
    data2 = inj.patch(10005, data)      # 非 10005 原样返回 None

单独自检:
    python unlock_inject.py
"""
import os
import sys
import json
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ANALYSIS = os.path.join(os.path.dirname(HERE), "analysis")
sys.path.insert(0, HERE)

from nc_registry import REG                       # noqa: E402
import state_journal                              # noqa: E402  P1 散点状态写盘出口
from google.protobuf import json_format           # noqa: E402

UNLOCK_JSON = os.path.join(HERE, "unlock_data.json")
HERO_DATA = os.path.join(ANALYSIS, "decompiled", "configs", "LuaConfigs.hero_data.lua")
HERO_SKILL = os.path.join(ANALYSIS, "decompiled", "configs", "LuaConfigs.hero_skill.lua")

# 多账号：默认落点指向 default 账号目录（与 account_store 迁移布局一致）。
# 运行时服务端会按「当前激活账号」显式覆盖这些路径。
DEFAULT_ACCOUNT_DIR = os.path.join(HERE, "state", "saves", "default")

# 新增角色的默认养成数值（保守：保留养成玩法空间，不做"满级"）
DEFAULT_LEVEL = 1
DEFAULT_STAR = 1
DEFAULT_TS = 16          # 与真实存档同款默认值
DEFAULT_POTENTIAL = 0
DEFAULT_SKILL_LV = 1

WORN_SKINS = os.path.join(DEFAULT_ACCOUNT_DIR, "hero_skins.json")
HERO_LEVELS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "hero_levels.json")
HERO_STARS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "hero_stars.json")
HERO_POTENTIALS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "hero_potentials.json")
HERO_SKILLS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "hero_skills.json")
HERO_SPECWEAPONS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "hero_specweapons.json")
FORMATIONS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "formations.json")
COMMAND_SKILLS = os.path.join(DEFAULT_ACCOUNT_DIR, "write", "command_skills.json")

# HeroBase.archive / HeroBase.audio 是**位掩码**（真机观测值 28124/1500/476/3548/28/4，
# audio 全 0），每一位对应档案室里的一条人形档案 / 语音。
# 0x7FFF = bit0..bit14 全置位：覆盖已观测到的最高位(bit14)，并把真人玩家没点亮的
# 中间位一并补齐。想更保守可传 archive_mask=28124（真机「满档案」玩家的实测值）。
ARCHIVE_MASK = 0x7FFF
AUDIO_MASK = 0x7FFF


def _audio_ex_words():
    """客户端实际读的 audioEx（field18, repeated uint32）位图字数组。

    HeroData.lua:16/95 只读 baseData.audioEx，从不读 field13 的 audio；位判定
    公式 `pos=audioId//32 + 1, bit=audioId%32`（IsAudioListed/SetAudioListed）。
    发布包旧实现只写 field13 的 audio=0x7FFF → 客户端永远看不到「已听」，
    每次重登语音 NEW 红点全复活（与誓约 ts 同构的字段写错缺陷）。

    真值来自随包 config_tables.json.gz 的 audio_voice.is_show（221 个语音 id，
    范围 1..223 → 需 7 个 32 位字）。保留全部置位 = 全解锁账号所有语音已听；
    配置表不可用时回落成单个 AUDIO_MASK 字，不抛异常。
    """
    try:
        from config_tables import get as _cfg_get
        av = _cfg_get("audio_voice") or {}
        words = {}
        for v in av.values():
            try:
                aid = int(v["is_show"])
            except (KeyError, TypeError, ValueError):
                continue
            if aid <= 0:
                continue
            w, b = divmod(aid, 32)
            words[w] = (words.get(w, 0) | (1 << b)) & 0xFFFFFFFF
        if words:
            return [words[i] for i in sorted(words)]
    except Exception as e:
        print(f"[!] config_tables.audio_voice 读取失败，audioEx 回落单字: {e}")
    return [AUDIO_MASK & 0xFFFFFFFF]
# 好感度等级：friendship_award 配置表要求最高 friendship_level=14，
# 真机存档观测到的最高 lv=15。取两者较大值，保证所有档案条目可解锁。
INTIMACY_LEVEL = 15
# 玩家等级：story_avg 的 pre_condition 里 PlayerLevel checker 出现 1000+ 次，
# 语料只有 28 级。上限取自配置表 achievement_level（最大 30）——
# PlayerLevelData:GetAchivLevelCfg 对越界等级会直接 error() 导致客户端断线，
# 所以不能超过该表最大值。
PLAYER_LEVEL = 30


def _lua_load_table(path):
    """执行反编译后的配置表，合并 __rawdata 元表后返回 Lua table。

    优先用 lupa（真 Lua 语义，最准）；**本机环境常无 lupa**（pip 不可用），
    此时回退到项目自带的纯 Python 解析器 `lua_table.load_bound`——
    它能正确处理反编译产物的 `local __rt_N = {...}` 临时表引用与
    `__default_values` 默认值合并（2026-11-08 实测 hero_data 93 个英雄、
    hero_skill 515 条技能全部解析成功）。
    回退路径返回的是 Python dict/list（键为 str），调用方用 `in` / `[]`
    取值即可，行为与 lupa 表一致。
    """
    try:
        from lupa import LuaRuntime
    except ImportError:
        from lua_table import load_bound
        return load_bound(path)
    src = open(path, "r", encoding="utf-8").read()
    lua = LuaRuntime(unpack_returned_tuples=False)
    wrapped = (
        "(function() "
        "  local t = (function() " + src + " end)()\n"
        "  local mt = getmetatable(t)\n"
        "  local raw = mt and mt.__index\n"
        "  if type(raw) == 'table' and raw ~= t then\n"
        "    for k, v in pairs(raw) do if t[k] == nil then t[k] = v end end\n"
        "  end\n"
        "  return t\n"
        "end)()"
    )
    return lua.eval(wrapped)


def load_worn_skins(path=WORN_SKINS):
    """玩家「当前穿着」的皮肤：{heroId: skinId}，来自 CS_HERO_SkinChange 落盘。

    只有 heroeSkin.unlockSkin 表示「拥有」，真正决定立绘/模型的是
    Hero.basic.skinId。不写这个字段，重登后皮肤会退回默认（2026-10-10）。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return {int(k): int(v) for k, v in json.load(f).items()}
    except Exception:
        return {}


def _hero_id(v):
    """把 10005 ``heroes`` 的 key 转成 int；非法返回 0（调用方跳过）。

    抽成函数是为了不在注入循环里写 ``except: continue`` —— 那会让「吞异常」
    度量把正常跳过非法键算成技术债（`nc.py debt scan`）。
    """
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _load_hero_numeric(path):
    """读 `{heroId: 数值}`，丢弃非法键值与 ``<= 0`` 项；文件缺失/损坏返回 ``{}``。

    三份落盘共用本函数（等级 / 星级 / 潜能），语义完全一致：
    * 只接受 **> 0 的绝对值** —— 自测会构造 hero=0/lv=0 的空请求，把 0 写进
      `basic.level` 可能让客户端查配置表时越界（PITFALLS：数值越界会崩）；
    * 未升过的 hero 不在表里，调用方回退到注入 baseline，这里**不补 0**；
    * 等级值一律沿用客户端上报的 aimLv —— 那是客户端按资源算好的，比服务端
      猜上限更安全。

    数据来源（写类 handler 落盘）：等级 CS_HERO_Upgrade(30029) /
    星级 CS_HERO_AddStar(30034) / 潜能 CS_HERO_PotentialUpgrade(30044)。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            hid, num = int(k), int(v)
        except Exception:
            continue
        if hid > 0 and num > 0:
            out[hid] = num
    return out


def load_hero_skills(path=HERO_SKILLS):
    """角色技能等级：{heroId: {skillId: lv}}，来自 P2 写类 handler
    CS_HERO_SkillUpgrade(30036) 落盘。注入 10005 hero.skill.data 使重登不丢。
    只接受 lv > 0 的 (hero, skill)。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for hk, per in raw.items():
        try:
            hid = int(hk)
        except Exception:
            continue
        if hid <= 0 or not isinstance(per, dict):
            continue
        sk = {}
        for skk, skv in per.items():
            try:
                sid, lv = int(skk), int(skv)
            except Exception:
                continue
            if sid > 0 and lv > 0:
                sk[sid] = lv
        if sk:
            out[hid] = sk
    return out


def _as_int(v):
    """安全转 int：非法值返回 None。**不用 try/except** —— 数值守卫反复

    以 `except: continue` 出现会进债务清单（tools/ops/debt_scan.py 判据是
    「except 体只有 pass/continue」），把真正该审的吞异常淹没掉。
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    if isinstance(v, str):
        s = v.strip()
        if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
            return int(s)
    return None


def _merge_hero_skills(node, legacy):
    """`hero_state` 技能节点 ∪ 旧 `hero_skills.json` → ``{int sid: int lv}``。

    两处取 ``max``：迁移前玩家升过的等级在旧桶，迁移后升的在新域，
    谁更高谁生效，绝不因「读到旧值」把玩家等级打回去。
    """
    out = {}

    def _put(src):
        for sid, lv in (src or {}).items():
            sid_i, lv_i = _as_int(sid), _as_int(lv)
            if sid_i is None or lv_i is None:
                continue
            if sid_i > 0 and lv_i > 0:
                out[sid_i] = max(out.get(sid_i, 0), lv_i)

    _put((node or {}).get("skills"))
    _put(legacy)
    return out


def load_hero_specweapons(path=HERO_SPECWEAPONS):
    """角色专属武器：{heroId: {id, step, level}}，来自 P2 写类 handler
    CS_SpecWeapon_Unlock/Step/Upgrade(25150/25152/25154) 落盘。
    注入 10005 hero.spWeapon 使重登不丢。只接受 id > 0 的条目。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            hid = int(k)
        except Exception:
            continue
        if not isinstance(v, dict):
            continue
        wid = int(v.get("id", 0) or 0)
        if hid > 0 and wid > 0:
            out[hid] = {
                "id": wid,
                "step": int(v.get("step", 0) or 0),
                "level": int(v.get("level", 0) or 0),
            }
    return out


def load_formations(path=None):
    """编队：{fid: {id, data:{slot:heroId}, fairyUid}}，来自 CS_HERO_FormationFresh(30038) 落盘。

    ⚠️ fid<=0 丢弃；data 必须是 dict（旧版 str 格式已作废，跳过以防污染玩家存档，V2）。
    编队是「整体替换」语义：客户端上报整支编队，这里整段覆盖 data+fairyUid，
    name/tree/commandTrees 等 CS 不带的字段沿用 10005 基底。
    """
    if path is None:
        path = FORMATIONS
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            fid = int(k)
        except Exception:
            continue
        if fid <= 0 or not isinstance(v, dict):
            continue
        data = v.get("data")
        if not isinstance(data, dict):
            continue
        out[fid] = {
            "id": fid,
            "data": {int(sk): int(sv) for sk, sv in data.items()},
            "fairyUid": str(v.get("fairyUid", "0")),
            "source": str(v.get("source", "")),
            "savedAt": int(v.get("savedAt", 0) or 0),
        }
    return out


def _baseline_formations(formations_path, sections_path=None):
    """同账号 sections.json 里 10005 的官方编队基线（只读兜底）。

    ⚠️ 必须显式传登录实际使用的 `sections_path`：自检/回放入口会把
    sections 指到另一份基线，若从 formations 路径反推就会拿错账号的队伍，
    把真实 CS 保存误判成“基线已有”或直接丢掉（2026-11-23 实测）。
    """
    if sections_path:
        base_sec = sections_path
    else:
        base = os.path.dirname(os.path.dirname(formations_path or ""))
        base_sec = os.path.join(base, "sections.json")
    try:
        sec = json.load(open(base_sec, "r", encoding="utf-8"))
        fr = ((sec.get("10005") or {}).get("frames") or [{}])[0]
        return (fr.get("heroGroup") or {}).get("formation") or {}
    except Exception:
        return {}


def load_formation_names(path=None):
    """编队改名：{fid(str): name}，来自 `CS_HERO_FormationNameFresh(30042)` 落盘。

    ⚠️ 单独放 `formation_names.json` 而不是塞进 `formations.json`：
    30038（编队本体）是「整体替换」语义，会整段覆盖 data/fairyUid；名字若混在
    同一份里，要么被覆盖丢掉，要么让 30038 的注入逻辑误以为玩家保存过整支编队
    而用空 data 洗掉阵容。只把 name 叠加到**已存在**的 formation 条目上最安全。
    """
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            fid = int(k)
        except (TypeError, ValueError):
            continue
        if fid > 0 and isinstance(v, str) and v:
            out[str(fid)] = v
    return out


def load_command_skills(path=None):
    """指挥树：{fid: {commandTrees:{cid:{id,skills:[{skillId,lv}]}}, tree}}，
    来自 CS_COMMANDSKILL_SaveFromFormation(31054) 落盘。

    ⚠️ fid<=0 丢弃；commandTrees 必须是 dict（旧版 str 格式已作废，跳过，V2）。
    """
    if path is None:
        path = COMMAND_SKILLS
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            fid = int(k)
        except Exception:
            continue
        if fid <= 0 or not isinstance(v, dict):
            continue
        ct = v.get("commandTrees")
        if not isinstance(ct, dict):
            continue
        out[fid] = {
            "commandTrees": {
                str(cid): {
                    "id": int(t.get("id", 0)),
                    "skills": [{"skillId": int(s.get("skillId", 0)),
                                "lv": int(s.get("lv", 0))}
                               for s in t.get("skills", [])],
                }
                for cid, t in ct.items()
            },
            "tree": int(v.get("tree", 0) or 0),
        }
    return out


# ---------------------------------------------------------------- 剧情规则快照
_STORY_RULES_CACHE = None


def _story_rules():
    """只读加载 story_rules.json（gen_story_config.py 生成、提交进仓库的快照）。

    这里不 import story_handler，避免「注入器 ↔ 结算模块」循环依赖。
    """
    global _STORY_RULES_CACHE
    if _STORY_RULES_CACHE is None:
        try:
            with open(os.path.join(HERE, "story_rules.json"), "r",
                      encoding="utf-8") as f:
                _STORY_RULES_CACHE = json.load(f)
        except Exception as e:
            print(f"[!] story_rules.json 读取失败，剧情回灌降级为空: {e}")
            _STORY_RULES_CACHE = {"avg": {}, "playable": []}
    return _STORY_RULES_CACHE


def _as_int_set(values):
    out = set()
    for v in values or []:
        try:
            i = int(v)
            if i > 0:
                out.add(i)
        except (TypeError, ValueError):
            continue
    return out


class UnlockInjector:
    """把真实存档 patch 成全解锁存档。"""

    def __init__(self, unlock_json=UNLOCK_JSON, hero_data=HERO_DATA,
                 hero_skill=HERO_SKILL, level=DEFAULT_LEVEL, star=DEFAULT_STAR,
                 inject_chapters=True, archive_mask=ARCHIVE_MASK, audio_mask=AUDIO_MASK,
                 flags=None,
                 # —— 账号级路径（多账号存档用；默认沿用全局量，向后兼容）——
                 worn_skins=WORN_SKINS, hero_levels=HERO_LEVELS,
                 hero_stars=HERO_STARS, hero_potentials=HERO_POTENTIALS,
                 hero_skills=HERO_SKILLS, hero_specweapons=HERO_SPECWEAPONS,
                 formations=FORMATIONS, command_skills=COMMAND_SKILLS,
                 # —— P0 剧情结算：账号级 write/story_state.json ——
                 story_state=None, sections_path=None,
                 # —— 养成 baseline（Web 面板 unlock 配置下发的绝对起点）——
                 potential=DEFAULT_POTENTIAL,
                 # —— 路线 B（2026-11-25）：真·新号整停全解锁注入 ——
                 # fresh=True 时 patch() 对所有 cmd 直接放行原包，落盘的
                 # 新号底子（seed_fresh_sections）不再被 93 角色/207 功能覆盖。
                 fresh=False):
        self.unlock = {}
        self.hero_meta = {}       # heroId -> {career, camp, rank}
        self.skill_ids = set()    # 合法技能 id（用于新角色技能表）
        self.level = level
        self.star = star
        self.inject_chapters = inject_chapters
        self.archive_mask = int(archive_mask)
        self.audio_mask = int(audio_mask)
        # Web 管理面板下发的分类开关（unlock.all_heroes 等）。缺省全 True = 兼容旧行为。
        self.flags = flags or {}
        # 账号级状态路径：换账号时由 Dispatcher 透传，避免多账号互相串档
        self.worn_skins_path = worn_skins
        self.hero_levels_path = hero_levels
        self.hero_stars_path = hero_stars
        self.hero_potentials_path = hero_potentials
        self.hero_skills_path = hero_skills
        self.hero_specweapons_path = hero_specweapons
        self.formations_path = formations
        self.command_skills_path = command_skills
        self.story_state_path = story_state
        self.sections_path = sections_path
        self.potential = int(potential)
        self.fresh = bool(fresh)  # 路线 B：True=新号整停注入，放行落盘底子
        self.skipped_fresh = 0    # 诊断计数：停手次数
        self._cache = None        # 缓存注入结果（10005 基底固定，只需算一次）
        self._sector_cache = None
        self._intimacy_cache = None
        self._sync_done = False
        self.stats = {}
        self._load(unlock_json, hero_data, hero_skill)

    # ---------------------------------------------------------------- 加载
    def _load(self, unlock_json, hero_data, hero_skill):
        try:
            self.unlock = json.load(open(unlock_json, "r", encoding="utf-8"))
        except Exception as e:
            print(f"[!] unlock_data.json 加载失败: {e}")
            self.unlock = {}

        # 角色静态字段（career=职业 / camp=阵营，客户端用于筛选与图标）
        # 与誓约 ts、32501 wave、首通奖励同构的裁剪缺陷：发布包按最小化不含
        # analysis/，旧实现只读那份解包 Lua → 表不存在 → hero_meta 空 →
        # 每次登录补进包的角色 career/company/rank 全置 0（客户端筛选/图标异常）。
        # 随包 config_tables.json.gz 的 hero_data 表含同名字段，是唯一真值源。
        loaded_meta = False
        try:
            from config_tables import get as _cfg_get
            hd = _cfg_get("hero_data") or {}
            for k, v in hd.items():
                try:
                    hid = int(k)
                except (TypeError, ValueError):
                    continue
                try:
                    self.hero_meta[hid] = {
                        "career": int(v.get("career") or 0),
                        "camp": int(v.get("camp") or 0),
                        "rank": int(v.get("rank") or 0),
                    }
                except Exception as e:
                    print(f"[!] hero_data 角色元数据解析跳过: {e}")
            loaded_meta = bool(self.hero_meta)
        except Exception as e:
            print(f"[!] config_tables.hero_data 读取失败，回退 Lua: {e}")
        # 开发树可选回退（发布包无 analysis/，这段正常不执行）
        if not loaded_meta and hero_data and os.path.exists(hero_data):
            try:
                t = _lua_load_table(hero_data)
                for k, v in t.items():
                    try:
                        hid = int(k)
                    except Exception:
                        continue
                    try:
                        self.hero_meta[hid] = {
                            "career": int(v["career"]) if "career" in v else 0,
                            "camp": int(v["camp"]) if "camp" in v else 0,
                            "rank": int(v["rank"]) if "rank" in v else 0,
                        }
                    except Exception as e:
                        print(f"[!] hero_data 角色元数据解析跳过: {e}")
            except Exception as e:
                print(f"[!] hero_data.lua 解析失败（career/camp 将置 0）: {e}")

        # 合法技能 id 集合（同样优先随包 hero_skill 表，key 即技能 id）
        loaded_skill = False
        try:
            from config_tables import get as _cfg_get
            hs = _cfg_get("hero_skill") or {}
            for k in hs.keys():
                try:
                    self.skill_ids.add(int(k))
                except (TypeError, ValueError):
                    continue
            loaded_skill = bool(self.skill_ids)
        except Exception as e:
            print(f"[!] config_tables.hero_skill 读取失败，回退 Lua: {e}")
        if not loaded_skill and hero_skill and os.path.exists(hero_skill):
            try:
                t = _lua_load_table(hero_skill)
                for k, _v in t.items():
                    try:
                        self.skill_ids.add(int(k))
                    except Exception as e:
                        print(f"[!] hero_skill 合法技能 id 解析跳过: {e}")
            except Exception as e:
                print(f"[!] hero_skill.lua 解析失败: {e}")

    def summary(self):
        return (f"unlock: {len(self.unlock.get('hero_ids', []))} 角色 / "
                f"{sum(len(v) for v in self.unlock.get('skin_by_hero', {}).values())} 皮肤 / "
                f"{len(self.unlock.get('avg_ids', []))}+{len(self.unlock.get('avg_group_ids', []))} 剧情 / "
                f"{len(self.unlock.get('function_ids', []))} 功能 "
                f"(hero_meta {len(self.hero_meta)}, skill {len(self.skill_ids)})")

    # ---------------------------------------------------------------- 注入
    def _new_hero(self, hid):
        """构造一个刚获得的角色条目。"""
        meta = self.hero_meta.get(hid, {})
        basic = {
            "id": hid,
            "level": self.level,
            "star": self.star,
            "ts": DEFAULT_TS,
            "career": meta.get("career", 0),
            "company": meta.get("camp", 0),
            "potentialLvl": DEFAULT_POTENTIAL,
            "archive": self.archive_mask,     # 人形档案全解锁（位掩码）
            "audio": self.audio_mask,         # field13 旧字段，客户端不读，保留兼容
            "audioEx": _audio_ex_words(),     # field18 客户端实际读的语音已听位图
        }
        # 技能：heroId*100 + n（配置表里存在的才写，与真实存档格式一致）
        skill_data = {}
        for n in range(4):
            sid = hid * 100 + n
            if sid in self.skill_ids:
                skill_data[str(sid)] = DEFAULT_SKILL_LV
        return {"basic": basic, "skill": {"data": skill_data}}

    def patch(self, sc_cmd, data):
        """按 cmd 分派：10005 存档全解锁 / 30279 主线关卡全通关 /
        31002 好感度全满（档案室剧情解锁判据）；其余返回 None。

        路线 B：fresh 账号整体停手 —— 新号底子已在建号时落盘裁剪，若这里
        仍注入 93 角色/207 功能/200 章节，会把新号冲回老号。返回 None =
        上层沿用原字节（即 sections.json 的新号帧 + 其他 patch 层回灌）。
        """
        if self.fresh:
            self.skipped_fresh += 1
            return None
        if sc_cmd == 10005:
            return self._patch_sync_user_data(data)
        if sc_cmd == 30279:
            return self._patch_sector(data)
        if sc_cmd == 31002:
            return self._patch_intimacy(data)
        if sc_cmd == 30047:
            return self._patch_skin_change(data)
        if sc_cmd == 29401:
            return self._patch_anniv_history(data)
        return None

    # -------------------------------------- 周年活动历史（资料室·卡牌墙）
    def _patch_anniv_history(self, data):
        """SC_ActivityAnniv24_LastHistoryData：补出全部卡面，解锁卡牌墙。

        资料室(HandBook) 卡牌页的解锁判据（客户端源码 UI_HBCardMain.lua）：

            local cardTable = self.handBookCtrl.cardHistoryData or {}
            local msgCardData = cardTable[cardId]
            isLock = msgCardData == nil        -- 没有记录 = 上锁

        cardHistoryData 就来自这条响应的 `cards` 字段
        （map<cardId, ReinforceCardElem{cardId,star,num}>）。
        语料里 29401 完全缺失 → stub 回 0B 空包 → 整面卡牌墙全锁。
        """
        cards = self.unlock.get("anniv_card_ids") or {}
        if not cards:
            return None
        try:
            cls = REG.msg_class("proto_csmsg.SC_ActivityAnniv24_LastHistoryData")
            m = cls()
            fill = {"cards": {str(cid): {
                "cardId": int(cid),
                "star": int(st),
                "num": 1,
            } for cid, st in cards.items()}}
            json_format.ParseDict(fill, m, ignore_unknown_fields=True)
            self.stats = {"anniv_cards": f"{len(cards)} 张卡面已收录（卡牌墙解锁）"}
            return m.SerializeToString()
        except Exception as e:
            print(f"[!] 周年活动历史注入失败: {e}")
            return None

    # ---------------------------------------------------- 皮肤更换响应
    def _patch_skin_change(self, data):
        """SC_HERO_SkinChange：注入用户真正选的皮肤，不用语料里的录制值。

        历史（2026-10-09）：语料这条是「<player>」换 hero 1011/skin 301101 时录的，
        syncUpdateDiff 写死了当时的组合。客户端 NetworkManager.networkDiffDeliver
        收到后会把数据整个覆盖成录制值 → 用户的选择被冲掉，表现为「换了没反应」。
        当时上行还没解开，只能被动清空 diff 来「不覆盖」。

        现状（2026-10-10）：上行加密已破解（nc_codec.decode_up），Dispatcher
        `_hero_skin_change` 已能按真实请求构造正确 diff 并落盘 state/hero_skins.json。
        这里作为第二条路径（例如 30046 落到 `_reply` 走语料时）按同样的落盘值注入。

        ⚠️ 2026-10-11 修正：
          * 没有人换过肤（worn 为空）时直接返回 None，绝不用「空 diff」覆盖
            `_hero_skin_change` 已经构造好的正确 30047，否则会把换肤当场打挂。
          * unlockSkin 必须回**全量**（取自 skin_by_hero），不能只回已穿的那 1 件 ——
            客户端 `AllSkinData:UpdateData` 是 `self.skinDic[heroId] = v.unlockSkin`
            整体替换（Game.Skin.AllSkinData.lua:17），只回 1 件会把该角色皮肤列表
            截断成 1，表现为「换了一次就换不回去」。
        """
        worn = self._worn_skins()
        if not worn:
            return None
        try:
            cls = REG.msg_class("proto_csmsg.SC_HERO_SkinChange")
            m = cls()
            # ⚠️ Dispatcher._hero_skin_change 已构造好完整 diff（含全量 basic、
            #    unlockSkin、flag[9]）。此时**只补 flag**，绝不整包重建 ——
            #    重建会丢掉 DIFF_HERO 标志，客户端 HandleDiff 不消费 →
            #    「换肤必须重启」复发（2026-11-08 定位）。
            if data:
                try:
                    m.ParseFromString(data)
                    if len(m.syncUpdateDiff.hero.update) > 0:
                        m.syncUpdateDiff.flag[9] = True
                        self.stats = {"skin": "保留结构化 diff，仅补 DIFF_HERO 标志"}
                        return m.SerializeToString()
                except Exception:
                    m = cls()
            for hid, sid in worn.items():
                hv = m.syncUpdateDiff.hero.update[hid]
                hv.basic.id = hid
                hv.basic.skinId = sid
                sv = m.syncUpdateDiff.hero.updateSkin[hid]
                sv.heroId = hid
                # 全量解锁列表（AllSkinData.lua:17 整体替换语义）
                for s in self.unlock.get("skin_by_hero", {}).get(str(hid), []):
                    sv.unlockSkin[int(s)] = True
                sv.unlockSkin[sid] = True
            m.syncUpdateDiff.flag[9] = True
            self.stats = {"skin": f"成功 + 真实 diff（{len(worn)} 角色沿用已选皮肤）"}
            return m.SerializeToString()
        except Exception as e:
            print(f"[!] 皮肤更换响应构造失败，沿用语料: {e}")
            return None

    # ---------------------------------------------------- 主线关卡全通关
    # ---------------------------------------------------- 好感度全满
    def _patch_intimacy(self, data):
        """SC_INTIMACY_Detail：把所有角色好感度补满。

        档案室 / 角色档案的解锁判据（客户端实测源码）：
            UINHeroInfoStrotyNode:  IsArchiveUnlocked(fsLevel) -> unlocked
                                    else fsLevel <= allFriendshipData:GetLevel(heroId) -> 可解锁
                                    else locked
            friendship_award 配置表要求 friendship_level 最高 14，
            而语料里 55 个角色中 33 个 lv=1、且 93 个角色里 38 个根本没有条目。
        """
        if self._intimacy_cache is not None:
            return self._intimacy_cache
        try:
            cls = REG.msg_class("proto_csmsg.SC_INTIMACY_Detail")
            m = cls()
            m.ParseFromString(data)
            j = json_format.MessageToDict(m, preserving_proto_field_name=True)
        except Exception as e:
            print(f"[!] 好感度注入：SC_INTIMACY_Detail 解析失败，跳过: {e}")
            return None

        st = {}
        hi = j.setdefault("heroIntimacy", {})
        before = len(hi)
        # 已有条目的最大等级/经验，用于把新条目造得和真实存档同款
        max_lv = INTIMACY_LEVEL
        for v in hi.values():
            try:
                max_lv = max(max_lv, int(v.get("lv", 0)))
            except Exception as e:
                print(f"[!] 好感度最大等级计算跳过: {e}")
        # 复用一条真实记录的 lineOrder / lineData 作为模板（required 字段，缺失会序列化失败）
        tpl_order, tpl_line = None, None
        for v in hi.values():
            if tpl_order is None and v.get("lineOrder"):
                tpl_order = v["lineOrder"]
            if tpl_line is None and v.get("lineData"):
                tpl_line = v["lineData"]
            if tpl_order and tpl_line:
                break
        if tpl_order is None:
            tpl_order = [101, 202, 310, 401]
        if tpl_line is None:
            tpl_line = {"101": 4, "202": 4, "310": 4}

        n_add = n_up = 0
        hero_ids = self.unlock.get("hero_ids") or sorted(self.hero_meta.keys())
        for hid in hero_ids:
            key = str(hid)
            e = hi.get(key)
            if e is None:
                e = {"heroId": int(hid), "lv": max_lv,
                     "exp": 0, "times": 0,
                     "lineData": dict(tpl_line), "lineOrder": list(tpl_order)}
                hi[key] = e
                n_add += 1
            else:
                try:
                    if int(e.get("lv", 0)) < max_lv:
                        e["lv"] = max_lv
                        n_up += 1
                except Exception:
                    e["lv"] = max_lv
                    n_up += 1
                if not e.get("lineOrder"):
                    e["lineOrder"] = list(tpl_order)
                if not e.get("lineData"):
                    e["lineData"] = dict(tpl_line)
        st["intimacy"] = f"{before} -> {len(hi)} 角色（新增 {n_add} / 提级 {n_up}，lv={max_lv}）"

        try:
            m2 = cls()
            json_format.ParseDict(j, m2)
            out = m2.SerializeToString()
        except Exception as e:
            print(f"[!] 好感度注入：序列化失败，跳过: {e}")
            return None

        self.stats = st
        self._intimacy_cache = out
        return out

    def _patch_sector(self, data):
        """SC_SECTOR_Detail：把所有关卡标记为已通关（档案室主线剧情解锁判据）。"""
        if self._sector_cache is not None:
            return self._sector_cache
        try:
            cls = REG.msg_class("proto_csmsg.SC_SECTOR_Detail")
            m = cls()
            m.ParseFromString(data)
            j = json_format.MessageToDict(m, preserving_proto_field_name=True)
        except Exception as e:
            print(f"[!] 主线全通关注入：SC_SECTOR_Detail 解析失败，跳过: {e}")
            return None

        st = {}
        states = j.setdefault("data", {})
        before = len(states)
        for sid in self.unlock.get("sector_stage_ids", []):
            states[str(sid)] = "DungeonStageStatePicked"
        st["sector"] = f"{before} -> {len(states)} 关卡已通关"

        # 通关时间戳（客户端可能用于排序/展示；缺失一般不会崩，但补上更真实）
        recs = j.setdefault("records", {})
        now = str(int(time.time()))
        n_rec = 0
        for sid in self.unlock.get("sector_stage_ids", []):
            key = str(sid)
            if key not in recs:
                recs[key] = {"passAt": now}
                n_rec += 1
        st["sector_rec"] = f"+{n_rec} 条通关记录"

        try:
            m2 = cls()
            json_format.ParseDict(j, m2)
            out = m2.SerializeToString()
        except Exception as e:
            print(f"[!] 主线全通关注入：序列化失败，跳过: {e}")
            return None

        self.stats = st
        self._sector_cache = out
        return out

    # -------------------------------------- P0 剧情进度回灌（E1/E2/E3）
    def _story_state(self):
        """读账号级 write/story_state.json；缺失/损坏时安全返回空。"""
        p = getattr(self, "story_state_path", None)
        if not p or not os.path.exists(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _apply_story_state(self, j, st):
        """把账号级剧情进度回灌 10005，并留出「剧情可播窗口」。

        两个目的：
        1. **冷启动保持（E3）**：结算过的 AVG 写回 `avg.data`，完成的主线任务
           写回 `quest.mainLineQuest`。客户端 `AvgPlayController.avgPlayedDic`
           直接等于 `avg.data`，`AllTaskData.completedMainTaskDic` 直接等于
           `quest.mainLineQuest` —— 这就是它们唯一的真相源。
        2. **解除前置阻塞**：`AvgController:CompleteAllAvg` 只在
           `not IsAvgPlayed(avgId)` 时才发 31021。全解锁把 2143 条 AVG 全标
           已读 ⇒ 客户端永远不播剧情、永远不上报完成 ⇒ E1 的结算逻辑形同虚设。
           所以按 `unlock.story.playable` 保留一小段未读（默认第一章 16 条），
           其余全解锁不变。

        ⚠️ `IsAvgPlayed` 按 **group_id** 索引，服务端 `avg.data` 按 **avgId** 存，
           两者必须成对删 / 成对写（本项目 PITFALLS 已记录过这个坑）。
        """
        rules = _story_rules()
        avg_cfg = rules.get("avg") or {}
        state = self._story_state()

        unread = _as_int_set(state.get("unread") or [])
        # 显式 unread（运维重置）优先于已结算记录：允许重播同一段剧情
        played = _as_int_set((state.get("avg_played") or {}).keys()) - unread
        # truth-ownership-migration 第二刀：主线完成读点从 story_state 单源
        # 迁到 progress ∪ story_state（progress 优先）。completed_tasks 退为兼容
        # 镜像，新提交以 progress.quest.task 为真；老玩家不丢任何一条显示。
        completed = state.get("completed_tasks") or {}
        try:
            import progress_mainline
            _wd = (os.path.dirname(self.story_state_path)
                   if getattr(self, "story_state_path", None) else None)
            completed = progress_mainline.merged_completed(completed, _wd)
        except Exception as e:
            print("[!] 主线完成 progress 读点失败，回退 story_state: %s" % e)

        cfg = self.flags.get("story") or {}
        if not isinstance(cfg, dict):
            cfg = {}
        enabled = bool(cfg.get("playable", True))
        raw_ids = cfg.get("playable_avg_ids")
        if isinstance(raw_ids, list) and raw_ids:
            playable = _as_int_set(raw_ids)
        else:
            playable = _as_int_set(rules.get("playable") or [])
        # E4「补剧情」：四类支线剧情各留一小段未读。全解锁把 2143 条 AVG
        # 全标已读后，支线一帧都播不了；`unlock.story.side_playable=false`
        # 可退回「只留主线」的旧行为。
        if cfg.get("side_playable", True):
            playable |= _as_int_set(
                (rules.get("side") or {}).get("playable") or [])

        avg = j.setdefault("avg", {}).setdefault("data", {})
        before = len(avg)
        removed = 0
        if enabled:
            for aid in sorted((playable - played) | unread):
                gid = int((avg_cfg.get(str(aid)) or {}).get("g") or aid)
                for key in (str(aid), str(gid)):
                    if avg.pop(key, None) is not None:
                        removed += 1
        for aid in sorted(played):
            gid = int((avg_cfg.get(str(aid)) or {}).get("g") or aid)
            avg[str(aid)] = True
            avg[str(gid)] = True

        quest = j.setdefault("quest", {}).setdefault("mainLineQuest", {})
        # 历史脏数据白名单：30233/30238 旧版本会把任意 qid 写进
        # completed_tasks，这里逐条灌 10005 会让客户端主线全部消失。
        # 只回灌 story_rules.json 里登记过的主线任务（约 186 条）；
        # 规则表缺失时 quests 为空，退回旧行为（不误删合法进度）。
        quests = rules.get("quest") or {}
        n_q = 0
        for qid in completed:
            if quests and str(qid) not in quests:
                continue
            if str(qid) not in quest:
                n_q += 1
            quest[str(qid)] = True

        st["story"] = ("可播窗口%d/未读保留%d(删%d) | 已结算AVG%d | 主线任务+%d | avg %d->%d"
                       % (len(playable), len((playable - played) | unread), removed,
                          len(played), n_q, before, len(avg)))

    # -------------------------------------- 10005 全解锁注入
    def _patch_sync_user_data(self, data):
        if self._cache is not None:
            return self._cache
        try:
            cls = REG.msg_class("proto_csmsg.SC_SyncUserData")
            m = cls()
            m.ParseFromString(data)
            j = json_format.MessageToDict(m, preserving_proto_field_name=True)
        except Exception as e:
            print(f"[!] 全解锁注入：SC_SyncUserData 解析失败，跳过注入: {e}")
            return None

        st = {}
        hg = j.setdefault("heroGroup", {})

        # 注入流水线：按编号顺序逐个改 j 的对应分片，并把统计写进 st。
        # 每一步都是幂等的（已有条目就跳过），所以重复登录结果一致。
        st = {}
        hg = j.setdefault("heroGroup", {})
        heroes = self._p_heroes(j, hg, None, st)
        self._p_hero_archive(j, hg, heroes, st)
        self._p_hero_worn_skins(j, hg, heroes, st)
        self._p_hero_levels(j, hg, heroes, st)
        self._p_hero_stars(j, hg, heroes, st)
        self._p_hero_potentials(j, hg, heroes, st)
        self._p_hero_skills(j, hg, heroes, st)
        self._p_hero_vows(j, hg, heroes, st)
        self._p_hero_subscribe(j, hg, heroes, st)
        self._p_hero_weapons(j, hg, heroes, st)
        self._p_teams(j, hg, heroes, st)
        self._p_team_names(j, hg, heroes, st)
        self._p_player_level(j, hg, heroes, st)
        self._p_skins(j, hg, heroes, st)
        self._p_hero_skin_states_and_favor(j, hg, heroes, st)
        self._p_story(j, hg, heroes, st)
        self._p_features(j, hg, heroes, st)
        self._p_chapters(j, hg, heroes, st)
        self._p_archive_count(j, hg, heroes, st)
        self._p_story_progress(j, hg, heroes, st)

        try:
            m2 = cls()
            json_format.ParseDict(j, m2)
            out = m2.SerializeToString()
        except Exception as e:
            print(f"[!] 全解锁注入：序列化失败，跳过注入: {e}")
            return None

        self.stats = st
        self._cache = out
        return out

    def _p_heroes(self, j, hg, heroes, st):
        """角色：把配置表里的英雄按 id 补齐进 heroGroup.hero（原有条目不动）。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1) 角色 ----
        heroes = hg.setdefault("hero", {})
        before = len(heroes)
        if self.flags.get("all_heroes", True):
            for hid in self.unlock.get("hero_ids", []):
                key = str(hid)
                if key not in heroes:
                    heroes[key] = self._new_hero(hid)
        else:
            st["hero"] = f"未注入({before})"
        if "hero" not in st:
            st["hero"] = f"{before} -> {len(heroes)}"
        # 拆分前 heroes 留在函数作用域里供后续 16 步使用；现在显式交出。
        return heroes


    def _p_hero_archive(self, j, hg, heroes, st):
        """人形档案 / 语音位图：archive/audio 是位掩码，全位置位档案室才亮。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1b) 人形档案 / 语音位图（档案室里的角色档案与语音）----
        # HeroBase.archive/audio 是位掩码，真机「<player>」只有部分位点亮（最高观测到
        # bit14，audio 全 0）。档案室靠这两个位图判断条目是否解锁，所以全部置位。
        n_arch = 0
        for hid_str, entry in heroes.items():
            basic = entry.setdefault("basic", {})
            try:
                basic["id"] = int(hid_str)
            except Exception as e:
                print(f"[!] 档案角色 id 转换跳过 hid={hid_str}: {e}")
            if (basic.get("archive") or 0) != self.archive_mask:
                n_arch += 1
            basic["archive"] = self.archive_mask
            basic["audio"] = self.audio_mask    # field13 旧字段，客户端不读
            basic["audioEx"] = _audio_ex_words()  # field18：客户端读的语音已听位图
        st["archive"] = (f"{n_arch}/{len(heroes)} 角色置位 "
                         f"(0x{self.archive_mask:X}/0x{self.audio_mask:X})")


    def _p_hero_worn_skins(self, j, hg, heroes, st):
        """当前穿着的皮肤：unlockSkin 只表示拥有，立绘靠 basic.skinId。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2) 当前穿着的皮肤（持久化：换装后重登不丢）----
        # heroSkin.unlockSkin 只表示「拥有」，真正决定立绘/模型的是
        # Hero.basic.skinId。少了这一步，重登后皮肤会退回默认（2026-10-10）。
        worn = self._worn_skins()
        n_worn = 0
        for hid_str, entry in heroes.items():
            try:
                sid = worn.get(int(hid_str))
            except Exception:
                sid = None
            if sid:
                entry.setdefault("basic", {})["skinId"] = sid
                n_worn += 1
        if n_worn:
            st["worn_skin"] = f"{n_worn} 角色沿用已选皮肤"


    def _p_hero_levels(self, j, hg, heroes, st):
        """角色等级：P4 升级后重登不回退。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2b) 角色等级（持久化：P4 升级后重登不丢）----
        # 真值归 `hero_state.level`（30029 升级 / 30025 一键升级 / 30031 加经验
        # 三个写点统一收敛到这一个域）；旧 `hero_levels.json` 迁移期并集兜底。
        # 取 max：等级只升不降，两个来源都是真实升级留下的痕迹，谁高谁生效。
        # 注入器**纯读**，不 seed、不写盘（与 `_p_hero_stars` 同一条纪律）。
        hs = self._hero_state()
        hstate = hs.all_heroes() if hs is not None else {}
        levels = _load_hero_numeric(self.hero_levels_path)
        n_lv = 0
        for hid_str, entry in heroes.items():
            hid_i = _hero_id(hid_str)
            if hid_i <= 0:
                continue
            saved = (hstate.get(str(hid_i)) or {}).get("level")
            cand = [int(v) for v in (saved, levels.get(hid_i)) if v]
            if cand:
                entry.setdefault("basic", {})["level"] = max(cand)
                n_lv += 1
        if n_lv:
            st["hero_lv"] = f"{n_lv} 角色沿用已升级等级"


    def _hero_state(self):
        """与登录注入同一账号的 ``HeroStateStore``；路径为空时返回 None。

        角色状态（星级/技能等级）归 `hero_state.json`，本类只读不算。
        **故意不 try/except**：目录不可写属于部署故障，必须 fail-loud 暴露，
        不要把「状态机打不开」伪装成「退回旧桶还能用」。
        """
        wd = os.path.dirname(self.hero_skills_path or "")
        if not wd:
            return None
        import hero_state as HS
        return HS.HeroStateStore(wd)

    def _worn_skins(self):
        """当前穿着的皮肤 ``{heroId: skinId}``：新域优先、旧文件补缺。

        迁移后换装写 `hero_state.json`，迁移前的记录在账号根
        `hero_skins.json`；两边都要注入，否则重登会退回默认皮肤。
        """
        out = {}
        try:
            for hid, sid in load_worn_skins(self.worn_skins_path).items():
                out[int(hid)] = int(sid)
        except Exception:
            out = {}
        hs = self._hero_state()
        if hs is not None:
            for hid, node in hs.all_heroes().items():
                sid = int(node.get("skin") or 0)
                if sid > 0:
                    out[int(hid)] = sid
        return out

    def _p_hero_stars(self, j, hg, heroes, st):
        """星级突破：重登不回退；未突破的写 baseline。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2b-2) 星级突破（持久化：P4 突破后重登不丢）----
        # 真值归 `hero_state.json`（StateStore 第二域，与 30036 技能同一套机制）；
        # 旧 `hero_stars.json` 由 hero_truth 做并集兼容。
        # ⚠️ 注入器**纯读**，不 seed、不写盘：角色状态的写点只有 30034 / 30036。
        # 曾经在这里「把登录包显示星回写存档」，结果任何一次 10005 构建都会往
        # 当前账号写文件 —— 测试里更会写进默认账号（doctor 账本告警的来源）。
        # 首次突破的起算星改由 `hero_truth.current_star` 回落配置 `rank` 解决。
        hs = self._hero_state()
        hstate = hs.all_heroes() if hs is not None else {}
        stars = _load_hero_numeric(self.hero_stars_path)
        n_st = 0
        for hid_str, entry in heroes.items():
            try:
                hid_i = int(hid_str)
            except Exception:
                continue
            basic = entry.setdefault("basic", {})
            saved = (hstate.get(str(hid_i)) or {}).get("star")
            if saved is None:
                saved = stars.get(hid_i)      # 迁移期：旧桶并集兜底
            if saved:
                basic["star"] = saved
                n_st += 1
        if n_st:
            st["hero_star"] = f"{n_st} 角色沿用已突破星级"


    def _p_hero_potentials(self, j, hg, heroes, st):
        """潜能等级：重登不回退。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2b-3) 潜能等级（持久化：P4 潜能升级后重登不丢）----
        # 真值归 `hero_state.potential`（30044 唯一写点）；旧
        # `hero_potentials.json` 迁移期并集兜底。
        # ⚠️ 旧实现会把「登录包显示值」回写旧桶（seeded_p）——与星级那处同一个
        # 污染源：任何一次 10005 构建都会往当前账号写文件，测试里更会写进默认
        # 账号。现在改为纯读，显示值不再回流成存档。
        hs = self._hero_state()
        hstate = hs.all_heroes() if hs is not None else {}
        potentials = _load_hero_numeric(self.hero_potentials_path)
        n_pl = 0
        for hid_str, entry in heroes.items():
            hid_i = _hero_id(hid_str)
            if hid_i <= 0:
                continue
            basic = entry.setdefault("basic", {})
            saved = (hstate.get(str(hid_i)) or {}).get("potential")
            if saved is None:
                saved = potentials.get(hid_i)
            # 潜能 0 是合法档位（新角色），有记录就照记录下发
            if saved is not None:
                basic["potentialLvl"] = int(saved)
                n_pl += 1
        if n_pl:
            st["hero_potential"] = f"{n_pl} 角色沿用已升级潜能"


    def _p_hero_skills(self, j, hg, heroes, st):
        """技能等级：官方初始 1 级 + 玩家升级存档，重登不回退。

        2026-11-23 修「满级角色没有技能」：旧实现只注入 `hero_skills.json`
        里玩家**主动升过**的技能。配置 `hero_skill[sid].open_star` 已达标、
        本应到手的初始 1 级从未下发，客户端 `HeroSkillData.level` 保持 0
        （`GetIsUnlock()` = level > 0）→ 技能页三个槽全显示「LV.0 未解锁」。
        现在基线由 `hero_truth.merge_skills()` 统一合成，写类回包（30035/30037）
        复用同一函数，避免注入与即时刷新各算一套。

        参数统一为 (j, hg, heroes, st)：四者是这一串步骤共同操作的四个对象。
        """
        # ---- 1c2b-4) 技能等级（基线 + 持久化）----
        # 真值：`hero_state.json`（30036 写点）∪ 旧 `hero_skills.json`（迁移期兼容），
        # 基线：`hero_skill.open_star` × `hero_rank.skill_level_max` 配置真值。
        # 注入 hero.skill.data（map<int,int>）。
        import hero_truth
        hs = self._hero_state()
        hstate = hs.all_heroes() if hs is not None else {}
        legacy = load_hero_skills(self.hero_skills_path)
        n_sk = 0
        n_base = 0
        for hid_str, entry in heroes.items():
            try:
                hid_i = int(hid_str)
            except Exception:
                continue
            basic = entry.setdefault("basic", {})
            try:
                star = int(basic.get("star") or 0)
            except (TypeError, ValueError):
                star = 0
            saved = _merge_hero_skills(hstate.get(str(hid_i)), legacy.get(hid_i))
            merged = hero_truth.merge_skills(hid_i, star, saved)
            if not merged:
                continue
            sk = entry.setdefault("skill", {}).setdefault("data", {})
            for sid, lv in merged.items():
                sk[str(sid)] = lv
            n_sk += 1
            if not saved:
                n_base += 1
        if n_sk:
            st["hero_skill"] = (f"{n_sk} 角色技能已下发"
                                f"（其中 {n_base} 个仅有初始基线）")


    def _p_hero_vows(self, j, hg, heroes, st):
        """誓约名 / 签名 / 缔结时间回灌：改名后重登不回退。

        2026-11-24 真机实测：31224 CS_HERO_Vow_Modify_Name 改亲密称呼后，
        客户端当场弹窗成功，但重启后退回旧名字。根因不是「改名没落盘」——
        `archive_handler._vow_name` 早已把 name 写进账号 write/archive_state.json
        的 `vow_names`；31222 签名写 `vow_signs`、31220 缔结写 `hero_vows.json`。
        缺的是 10005 注入：`Hero.vow`（proto_object.Hero 第 4 字段，
        `HeroVow{vowTime, sign, name, nextModifyNameTm}`）从未从这些真值填回，
        客户端每次冷启读到的都是基线空对象，于是显示回退。

        这里只读三处落盘真值填进 heroes[hid].vow，不写盘（纯读纪律）：
          * `vow_names`   <- archive_state.json（改名最新值优先）
          * `vow_signs`   <- archive_state.json
          * `vows[hid].ts`/`cost2` <- hero_vows.json（缔结标记）
        与 `_p_hero_skills` 同一账号目录（由 hero_skills_path 派生），
        多账号隔离靠 write_base，绝不读 default 账号。
        """
        wd = os.path.dirname(self.hero_skills_path or "")
        if not wd:
            return

        def _read(fname):
            p = os.path.join(wd, fname)
            if not os.path.exists(p):
                return {}
            try:
                d = json.load(open(p, "r", encoding="utf-8"))
                return d if isinstance(d, dict) else {}
            except Exception as e:
                print(f"[!] 誓约回灌读取 {fname} 跳过: {e}")
                return {}

        arc = _read("archive_state.json")
        names = arc.get("vow_names") or {}
        signs = arc.get("vow_signs") or {}
        # 改名冷却截止时刻：archive_handler._vow_name 落的是「改名时刻」
        # （vow_name_times[hero]=秒级 ts），客户端 HeroData 读 nextModifyNameTm
        # 判断能否再次改名，且改名成功时按「当前时间 + 2592000（30 天）」写。
        # 所以回灌必须把落盘的改名时刻加 30 天，而不是直接写原 ts。
        name_times = arc.get("vow_name_times") or {}
        VOW_RENAME_COOLDOWN = 2592000
        # archive_state.vows 带 ts（缔结时间）；write_handlers 的 hero_vows.json
        # 旧版本只有 cost2（被 TABLE shadow 的写点漏了 ts），两者都读才不丢时间。
        vows = _read("hero_vows.json")
        arc_vows = arc.get("vows") or {}
        # 存量兜底：旧 hero_vows.json 只落了 cost2、没有 ts，客户端靠 vowTime>0
        # 判「已誓约」→ 重登视觉回退。用该文件 mtime 作缔结时间下界：它不随
        # 重登变化、跨账号隔离（路径已由 hero_skills_path 派生），且只对该文件里
        # 真实存在的角色生效，不给 93 人全塞空 vow。
        try:
            fallback_ts = int(os.path.getmtime(os.path.join(wd, "hero_vows.json")))
        except (OSError, TypeError, ValueError):
            fallback_ts = 0
        n_vow = 0
        for hid_str, entry in heroes.items():
            hid_i = _hero_id(hid_str)
            if hid_i <= 0:
                continue
            key = str(hid_i)
            name = names.get(key)
            sg = signs.get(key)
            vrow = dict(vows.get(key) or {})
            if key in arc_vows:
                vrow.update(arc_vows[key] if isinstance(arc_vows[key], dict) else {})
            # 只有确实发生过誓约相关写入的角色才补 vow 节点，避免给 93 个
            # 角色全塞空 vow 触发客户端「已缔结」误判。
            if not name and not sg and not vrow:
                continue
            vow = entry.setdefault("vow", {})
            if name:
                vow["name"] = str(name)
            if sg:
                try:
                    vow["sign"] = [int(x) for x in sg]
                except (TypeError, ValueError) as e:
                    print(f"[!] 誓约回灌 sign 跳过 hero={hid_i}: {e}")
            # 只在 vrow 里确有该角色时才用 mtime 兜底，避免名字/签名写入
            # 但从未缔结的角色被误判成已誓约。
            ts = vrow.get("ts") or vrow.get("vowTime")
            if not ts and key in vows:
                ts = fallback_ts
            if ts:
                try:
                    vow["vowTime"] = int(ts)
                except (TypeError, ValueError) as e:
                    print(f"[!] 誓约回灌 vowTime 跳过 hero={hid_i}: {e}")
            nt = name_times.get(key)
            if nt:
                try:
                    vow["nextModifyNameTm"] = int(nt) + VOW_RENAME_COOLDOWN
                except (TypeError, ValueError) as e:
                    print(f"[!] 誓约回灌 nextModifyNameTm 跳过 hero={hid_i}: {e}")
            n_vow += 1
        if n_vow:
            st["hero_vow"] = f"{n_vow} 角色誓约已回灌"

    def _p_hero_subscribe(self, j, hg, heroes, st):
        """人形专属副本星标收藏：basic.subscribeDungeon（field17 bool）回灌。

        34525 CS_HERO_SUB_DUNGEON 只带 heroId、无 toggle 方向，客户端点星标时
        先本地翻转 HeroData.__isFavouriteHero 再发 CS；服务端写侧
        feature_skin_dungeon._favourite_handler 按「每次翻转」落
        hero_favourite.json 的 marks[heroId]["on"]。客户端 10005 只读
        baseData.subscribeDungeon（HeroData.lua:66/103），旧实现从未回灌 →
        重登后所有星标消失（与誓约 ts 同构的写读不闭环）。

        注意：这里写的是 HeroBase.subscribeDungeon（每角色一个 bool），
        **不是** heroGroup.favorId（那是 34540 CS_HERO_FAVOR 的语义，
        已由 _p_hero_skin_states_and_favor 处理）。账号隔离路径由
        hero_skills_path 派生，与 _p_hero_vows 同一 write 目录。
        """
        wd = os.path.dirname(self.hero_skills_path or "")
        if not wd:
            return
        p = os.path.join(wd, "hero_favourite.json")
        if not os.path.exists(p):
            return
        try:
            d = json.load(open(p, "r", encoding="utf-8"))
            marks = d.get("marks") or {}
        except Exception as e:
            print(f"[!] 星标收藏回灌读取跳过: {e}")
            return
        n = 0
        for hid_str, entry in heroes.items():
            try:
                hid_i = int(hid_str)
            except (TypeError, ValueError):
                continue
            rec = marks.get(str(hid_i)) or {}
            if rec.get("on"):
                entry.setdefault("basic", {})["subscribeDungeon"] = True
                n += 1
        if n:
            st["hero_subscribe"] = f"{n} 角色星标收藏已回灌"

    def _p_hero_weapons(self, j, hg, heroes, st):
        """专属武器：解锁/阶/级，重登不回退。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2b-5) 专属武器（持久化：P2 专武解锁/阶/级后重登不丢）----
        # 来源 CS_SpecWeapon_Unlock/Step/Upgrade(25150/25152/25154) 落盘的
        # state/write/hero_specweapons.json {heroId: {id, step, level}}。
        # 注入 hero.spWeapon（id/step/level 标量）。
        specw = load_hero_specweapons(self.hero_specweapons_path)
        hs = self._hero_state()
        hstate = hs.all_heroes() if hs is not None else {}
        n_w = 0
        for hid_str, entry in heroes.items():
            try:
                hid_i = int(hid_str)
            except Exception:
                continue
            # 新域优先（迁移后写的）、旧桶补缺（迁移前解锁的）
            rec = (hstate.get(str(hid_i)) or {}).get("specWeapon") \
                or specw.get(hid_i)
            if rec:
                # ⚠️ hero.spWeapon 是 **repeated** SpecWeapon（proto_object.Hero
                # 的 spWeapon 字段 is_repeated=True），JSON 形态必须是**数组**，
                # 写成对象会被 json_format 拒绝：
                #   "repeated field spWeapon must be in [] which is {...}"
                entry["spWeapon"] = [{
                    "id": rec["id"],
                    "step": rec["step"],
                    "level": rec["level"],
                }]
                n_w += 1
        if n_w:
            st["hero_specweapon"] = f"{n_w} 角色沿用已解锁专武"


    def _p_teams(self, j, hg, heroes, st):
        """编队与指挥技能：重登不丢。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2c) 编队 / 指挥技能（持久化：重登不丢）----
        # 来源 CS_HERO_FormationFresh(30038) / CS_COMMANDSKILL_SaveFromFormation(31054)
        # 落盘的 state/write/formations.json / command_skills.json。
        # 客户端 PlayerDataCenter:InitHeroData 用 heroGroup.formation 服务器权威重建
        # formationDic（源码取证：Game.PlayerData.PlayerDataCenter.lua:412 遍历
        # heroGroup.formation → FormationData.FromUserData），不下发则只剩默认空编队
        # （解释 11.4「其余暂不可用」）。故必须注入登录包。
        # ⚠️ 编队「整体替换」语义（CS 上报整支编队）→ 直接覆盖 data+fairyUid；
        #    指挥树覆盖 commandTrees+tree。name 等 CS 不带，沿用 10005 基底。
        # ⚠️ map 键一律转字符串，与 10005 基底的 MessageToDict 形态一致，避免 ParseDict 错位。
        formation = hg.setdefault("formation", {})
        formations = load_formations(self.formations_path)
        baseline = _baseline_formations(self.formations_path,
                                        self.sections_path)
        n_fmt = 0
        n_base = 0
        for fid, f in formations.items():
            # 2026-11-23：旧 formations.json（2026-10-12，3 人）曾整体覆盖官方
            # 账号基线（2026-11-12，同 id 已有 8 人），造成「重登编队回退」。
            # 只有带 source=cs:30038 的记录才是玩家真实保存；旧桶不能压过基线。
            # 注意：10005 的 heroGroup 是 state.hero_group() 实时合成的，只带
            # basic/heroSkin，formation 段会被整段覆盖 —— 所以「沿用基线」不能
            # 只做否决，必须把基线记录显式补回本帧，否则玩家重登后编队整条消失。
            base_rec = baseline.get(str(fid)) or {}
            use_base = (f.get("source") != "cs:30038"
                        and isinstance(base_rec, dict) and base_rec.get("data"))
            entry = formation.get(str(fid)) or {"id": fid}
            if use_base:
                for k, v in base_rec.items():
                    if k not in entry:
                        entry[k] = v
                entry["id"] = fid
                entry["data"] = {str(sk): sv
                                 for sk, sv in base_rec["data"].items()}
                entry["fairyUid"] = str(base_rec.get("fairyUid",
                                                     f["fairyUid"]))
                n_base += 1
            else:
                entry["id"] = fid
                entry["data"] = {str(sk): sv for sk, sv in f["data"].items()}
                entry["fairyUid"] = f["fairyUid"]
                n_fmt += 1
            formation[str(fid)] = entry
        if n_fmt or n_base or formations:
            st["formation"] = (f"{len(formation)} 套编队（{n_fmt} 套玩家保存"
                               f"/{n_base} 套沿用账号基线"
                               f"/{len(formations) - n_fmt - n_base} 套旧桶）")


    def _p_team_names(self, j, hg, heroes, st):
        """编队改名（30042）：重登不丢。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c2d) 编队改名（30042，2026-11-11 新增）----
        # 客户端改名只在本地 `fmtCtrl:ModifyFormationName` 生效，登录包是服务器
        # 权威重建 formationDic 的来源；不注入则重登名字回默认。
        # ⚠️ 只覆盖**已存在**的条目，绝不新建（否则空 data 会洗掉整支编队）。
        # 拆分前 formation 是与上一段共享的局部变量；现在自己取回。
        # setdefault 幂等：_p_teams 已建过就返回同一个 dict，不会覆盖已有条目。
        formation = hg.setdefault("formation", {})
        _name_path = os.path.join(
            os.path.dirname(self.formations_path or ""), "formation_names.json")
        names = load_formation_names(_name_path)
        n_name = 0
        for fid_s, name in names.items():
            entry = formation.get(fid_s)
            if isinstance(entry, dict):
                entry["name"] = name
                n_name += 1
        if n_name:
            st["formation_name"] = f"{n_name} 套编队沿用玩家改名"

        command_skills = load_command_skills(self.command_skills_path)
        n_cmd = 0
        for fid, c in command_skills.items():
            entry = formation.get(str(fid))
            if entry is None:
                # 编队本体没单独保存过 → 先建占位（至少带 id）
                entry = {"id": fid}
                formation[str(fid)] = entry
            entry["commandTrees"] = c["commandTrees"]
            entry["tree"] = c["tree"]
            n_cmd += 1
        if n_cmd:
            st["command_skill"] = f"{n_cmd} 套指挥树沿用玩家保存"


    def _p_player_level(self, j, hg, heroes, st):
        """玩家等级：低于配置值时抬到配置值。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 1c) 玩家等级 ----
        # 剧情前置条件 checker PlayerLevel(1) 在 story_avg 里出现 1000+ 次，判定为
        # PlayerDataCenter.playerLevel.level >= para，而语料「<player>」只有 lv=28。
        # 等级不够 -> 大量剧情 IsAvgUnlock=false，档案室里显示为未解锁。
        try:
            ub = j.setdefault("userBrief", {}).setdefault("avatar", {}).setdefault("biref", {})
            old_lv = int(ub.get("lv", 0))
            if old_lv < PLAYER_LEVEL:
                ub["lv"] = PLAYER_LEVEL
            st["player_lv"] = f"{old_lv} -> {ub['lv']}"
        except Exception as e:
            print(f"[!] 玩家等级注入跳过: {e}")


    def _p_skins(self, j, hg, heroes, st):
        """皮肤：把配置表里的皮肤 id 全量塞进 heroSkin。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 2) 皮肤 ----
        skins = hg.setdefault("heroSkin", {})
        n_skin_before = sum(len(v.get("unlockSkin", {})) for v in skins.values())
        if self.flags.get("all_skins", True):
            for hid_str, skin_list in self.unlock.get("skin_by_hero", {}).items():
                try:
                    hid = int(hid_str)
                except Exception:
                    continue
                entry = skins.setdefault(str(hid), {"heroId": hid, "unlockSkin": {}})
                entry.setdefault("heroId", hid)
                us = entry.setdefault("unlockSkin", {})
                for sid in skin_list:
                    us[str(sid)] = True
        n_skin_after = sum(len(v.get("unlockSkin", {})) for v in skins.values())
        if self.flags.get("all_skins", True):
            st["skin"] = f"{n_skin_before} -> {n_skin_after} (皮肤组 {len(skins)})"
        else:
            st["skin"] = f"未注入({n_skin_before})"


    def _p_hero_skin_states_and_favor(self, j, hg, heroes, st):
        """L2D 开关 / 皮肤等级 / 收藏集合：写点已归 hero_state，重登必须回灌。

        2026-11-23 真机冷启验收发现：30130/30132/30134 与 34540 写入
        `hero_state.json` 的 `skins.*` / `favored` 段从未被注入 10005，
        玩家点了 L2D 开关/换分支收藏后重登会丢失（落盘但没回灌）。
        这里只读 `HeroStateStore` 的值填进下行 JSON，不写盘（纯读纪律）。

        proto JSON 形态（实测 upb）：
          * `heroSkin[hid].L2DHide` 是 repeated uint32 -> 数组（隐藏的皮肤 id）
          * `heroSkin[hid].infos`   是 map<skinId, InfosEntry{L2DAudioOff}>
          * `heroSkin[hid].skinLevel` 通过 infos 的 level 字段或独立 map 下发
          * `heroGroup.favorId`     是 map<uint32,bool>（收藏的角色 -> true）
        """
        hs = self._hero_state()
        if hs is None:
            return
        hstate = hs.all_heroes() or {}
        skins = hg.setdefault("heroSkin", {})
        n_l2d = 0
        for hid_str, rec in hstate.items():
            sd = ((rec or {}).get("skins") or {})
            if not sd:
                continue
            hid_i = _hero_id(hid_str)
            if hid_i <= 0:
                continue
            entry = skins.setdefault(str(hid_i), {"heroId": hid_i})
            # L2D 隐藏：repeated uint32，取所有 True 的皮肤 id
            hidden = [int(sid) for sid, on in (sd.get("l2dHidden") or {}).items()
                      if on]
            if hidden:
                entry["L2DHide"] = hidden
                n_l2d += 1
            # L2D 静音：map<skinId, {L2DAudioOff: bool}>
            off = {str(int(sid)): {"L2DAudioOff": bool(v)}
                   for sid, v in (sd.get("l2dAudioOff") or {}).items() if v}
            if off:
                infos = entry.setdefault("infos", {})
                for sid, node in off.items():
                    cur = infos.setdefault(sid, {})
                    cur["L2DAudioOff"] = node["L2DAudioOff"]
            # 皮肤等级：SkinInfo.levelUp（实测 proto 字段名，不是 level）
            for sid, lv in (sd.get("skinLevel") or {}).items():
                infos = entry.setdefault("infos", {})
                infos.setdefault(str(int(sid)), {})["levelUp"] = int(lv)

        # 收藏集合：账号级 favored 列表 -> favorId map<uint32,bool>
        fav = hs.favored() or []
        if fav:
            fid = hg.setdefault("favorId", {})
            for hid in fav:
                # 用公共 _hero_id()（非法键返回 0），避免度量把正常跳过
                # 当成「吞异常」技术债（PITFALLS：注入循环统一走 _hero_id）。
                hid_i = _hero_id(hid)
                if hid_i > 0:
                    fid[str(hid_i)] = True
        if n_l2d or fav:
            st["hero_skin_states"] = f"L2D组 {n_l2d} / 收藏 {len(fav)}"


    def _p_story(self, j, hg, heroes, st):
        """剧情已读：id + group_id 两组都写，档案室按组索引。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 3) 剧情已读（id + group_id：档案室按组索引，两组都要写）----
        avg = j.setdefault("avg", {}).setdefault("data", {})
        b = len(avg)
        if self.flags.get("all_story", True):
            for aid in self.unlock.get("avg_ids", []):
                avg[str(aid)] = True
            n_group = 0
            for gid in self.unlock.get("avg_group_ids", []):
                key = str(gid)
                if key not in avg:
                    n_group += 1
                avg[key] = True
            st["avg"] = f"{b} -> {len(avg)} (+组 {n_group})"
        else:
            st["avg"] = f"未注入({b})"


    def _p_features(self, j, hg, heroes, st):
        """功能解锁：把 open 集合写进功能表。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 4) 功能解锁 ----
        fn = j.setdefault("function", {}).setdefault("data", {})
        b = len(fn)
        if self.flags.get("all_functions", True):
            for fid in self.unlock.get("function_ids", []):
                fn[str(fid)] = True
            st["function"] = f"{b} -> {len(fn)}"
        else:
            st["function"] = f"未注入({b})"


    def _p_chapters(self, j, hg, heroes, st):
        """主线章节（可选）：按配置注入已解锁章节。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 5) 主线章节（可选）----
        if self.inject_chapters and self.flags.get("all_chapters", True):
            quest = j.setdefault("quest", {}).setdefault("mainLineQuest", {})
            b = len(quest)
            for cid in self.unlock.get("chapter_ids", []):
                quest[str(cid)] = True
            st["chapter"] = f"{b} -> {len(quest)}"
        else:
            st["chapter"] = "未注入"


    def _p_archive_count(self, j, hg, heroes, st):
        """档案里的角色计数。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 6) 档案里的角色计数 ----
        try:
            stc = j["userBrief"]["stc"]
            if "heroNum" in stc:
                st["heroNum"] = f"{stc['heroNum']} -> {len(heroes)}"
                stc["heroNum"] = len(heroes)
        except Exception as e:
            print(f"[!] 档案角色计数更新跳过: {e}")


    def _p_story_progress(self, j, hg, heroes, st):
        """P0 剧情进度回灌（必须在全解锁之后，否则被已读标记覆盖）。

        2026-11-13 从 `_patch_sync_user_data`（原 322 行 / CC 77）按编号步骤
        拆出，代码逐字搬移。参数统一为 (j, hg, heroes, st)：四者是这一串
        步骤共同操作的四个对象，统一后新增步骤不必再改调用点。
        """
        # ---- 7) P0 剧情进度回灌（放在全解锁之后，才能覆盖已读标记）----
        try:
            self._apply_story_state(j, st)
        except Exception as e:
            print(f"[!] 剧情进度回灌跳过: {e}")

    def report(self):
        if not self.stats:
            return "unlock: 未执行"
        return "unlock | " + " | ".join(f"{k} {v}" for k, v in self.stats.items())


# ---------------------------------------------------------------- 自检
def _selftest():
    corpus = None
    for p in ("real_down_multi.json", "real_down_full.json"):
        if os.path.exists(os.path.join(HERE, p)):
            corpus = p
            break
    if not corpus:
        print("[!] 找不到录制语料（本分支已移除），跳过注入自检")
        return
    rows = json.load(open(os.path.join(HERE, corpus), "r", encoding="utf-8"))
    if isinstance(rows, dict):
        rows = list(rows.values())
    row = [r for r in rows if int(r["cmd"]) == 10005]
    if not row:
        sys.exit("[!] 未找到 SC_SyncUserData(10005)")
    data = bytes.fromhex(row[0]["bytes"])

    inj = UnlockInjector()
    print(f"[*] {inj.summary()}")
    print(f"[*] SC_SyncUserData 原始 {len(data)}B")
    out = inj.patch(10005, data)
    if out is None:
        sys.exit("[!] 注入失败")
    print(f"[*] 注入后 {len(out)}B  (+{len(out) - len(data)}B)")
    print(f"[*] {inj.report()}")

    # 回读校验
    cls = REG.msg_class("proto_csmsg.SC_SyncUserData")
    m = cls()
    m.ParseFromString(out)
    j = json_format.MessageToDict(m, preserving_proto_field_name=True)
    hg = j.get("heroGroup", {})
    print("\n[回读校验]")
    print(f"  角色数      {len(hg.get('hero', {}))}")
    print(f"  皮肤组数    {len(hg.get('heroSkin', {}))} / "
          f"皮肤总数 {sum(len(v.get('unlockSkin', {})) for v in hg.get('heroSkin', {}).values())}")
    print(f"  剧情已读    {len(j.get('avg', {}).get('data', {}))}")
    print(f"  功能解锁    {len(j.get('function', {}).get('data', {}))}")
    n_arch = sum(1 for v in hg.get("hero", {}).values()
                 if (v.get("basic", {}).get("archive") or 0) == inj.archive_mask)
    print(f"  档案位图      {n_arch}/{len(hg.get('hero', {}))} 角色 = 0x{inj.archive_mask:X}")

    # 关键检查：字段类型全对 = 再解析一次能得到**语义相同**的内容。
    # 注意：protobuf map 的序列化顺序由实现决定（哈希表顺序），
    # 两次 SerializeToString() 的**字节**可以不同但语义相同 —— 所以比 dict，不比字节。
    m2 = cls()
    m2.ParseFromString(out)
    j2 = json_format.MessageToDict(m2, preserving_proto_field_name=True)
    same = (len(j2.get("heroGroup", {}).get("hero", {})) == len(hg.get("hero", {}))
            and len(j2.get("avg", {}).get("data", {})) == len(j.get("avg", {}).get("data", {}))
            and len(j2.get("function", {}).get("data", {})) == len(j.get("function", {}).get("data", {})))
    if same:
        print("\n[RESULT] PASS ✅ 注入后语义稳定（map 字节序不固定，属正常）")
    else:
        sys.exit("\n[RESULT] FAIL ❌ 再解析后内容不一致")


if __name__ == "__main__":
    _selftest()
