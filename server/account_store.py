#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多账号本地存档系统 —— 把「单机游戏式」的账号存档做成一层薄薄的目录封装。

设计原则（对照 边界说明 · A 节「本地化存档」原创功能，不碰真实账号体系）：
  - 每个游戏账号 = 一个独立目录 `state/saves/<id>/`，内含该账号的**全部**离线状态：
      save/          字节级登录基线（baseline.json）+ 上行留档（uplog.jsonl）+ meta
      sections.json  结构化玩家状态（P3 读类应答的权威来源，含货币/角色/剧情/进度…）
      hero_skins.json 当前穿着皮肤
      write/         11 类写类落盘（升级/编队/指挥技能/誓约/收菜/定时产出/战斗/探索…）
      player_state.json 结构化状态快照（build_baseline 产物，存档完整性参考）
  - 账号之间完全隔离：换账号 = 换目录，互不污染（像单机游戏换存档卡带）。
  - 一份全局注册表 `state/saves/profiles.json` 记录账号列表、显示名、创建/最后游玩时间、
    当前激活账号。
  - 选择哪个账号是**运营侧**的事（离线单机无真实账号体系，见 B 节）：启动服务端时
    用 `--account <id|name>` 指定，或在管理 CLI / HTTP 接口里 switch。客户端本身
    不感知账号切换（沿用 Mica SDK 登录，服务端只返回当前激活账号的存档）。

向后兼容（一次性迁移）：
  旧版把全部状态摊在 `state/` 下（save/、sections.json、hero_skins.json、write/、
  player_state.json）。首次运行 `AccountStore.ensure_default()` 会把它们整组搬进
  `state/saves/default/`，既保留你已有的进度，又统一成多账号布局。迁移是幂等的：
  default 已存在就跳过。

导出 / 导入：
  export 把整个账号目录打包成 .ncsave.zip（完整备份，含上述全部文件）；
  import 解包成新账号。同时兼容旧版 4 文件格式（EXPORT_META.json + baseline.json
  + meta.json + uplog.jsonl）。
"""
import os
import sys
import json
import re
import time
import shutil
import zipfile
import uuid

import ledger

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "state")
SAVES_ROOT = os.path.join(STATE_DIR, "saves")
REGISTRY_PATH = os.path.join(SAVES_ROOT, "profiles.json")


def registry_ledger():
    """账号级操作账本路径（创建/切换/导入/导出/删除/快照）。

    与各账号自己的 `write/ledger.jsonl` 分开：后者记「资源怎么变的」，
    这个记「存档本身发生了什么」。

    为什么是函数而不是模块级常量：`SAVES_ROOT` 在探针/自检里会被改写到临时
    目录，常量在 import 时就固定了，于是「账号目录去了临时目录、账本却写进
    真实目录」—— 2026-11-13 实测把 aaa/bbb 测试账号写进了真实 `saves/ledger.jsonl`。
    改为调用时求值后，改 SAVES_ROOT 就是全量重定向。
    """
    return os.path.join(SAVES_ROOT, "ledger.jsonl")
SCHEMA_VERSION = "1.0"
DEFAULT_ID = "default"

# ---- 旧版（多账号前）单账号布局：首次运行时整体搬进 default ----
LEGACY = {
    "save": os.path.join(STATE_DIR, "save"),
    "sections": os.path.join(STATE_DIR, "sections.json"),
    "skin": os.path.join(STATE_DIR, "hero_skins.json"),
    "write": os.path.join(STATE_DIR, "write"),
    "player_state": os.path.join(STATE_DIR, "player_state.json"),
}


def _sync_active_config(account_id, cfg_path=None):
    """把 `config.json.active_account` 同步成当前激活账号（原子写）。

    `nc_server.py` 启动优先级是 `--account` > `config.active_account` > 注册表 active。
    只写注册表会让「重启后回到旧账号」，所以任何切换/删除激活账号的动作都在这里
    再写一次 config。文件不存在时静默跳过（工具链可在无 config 的目录下跑自检）。
    """
    path = cfg_path or os.path.join(HERE, "config.json")
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        # 只替换 active_account 的值，保留文件里手工排版的紧凑数组与注释。
        # 旧实现用 json.dump 重写整个文件：真机 2026-11-09 发现每次切号都会把
        # danger_cats:[7,30] 之类的紧凑数组展开成多行，产生 20 行无意义 git diff。
        m = re.search(r'("active_account"\s*:\s*")([^"]*)(")', text)
        if m is None:
            # 配置里还没有该键（新装环境）：追加到根对象第一行之后。
            m2 = re.search(r"^\s*\{", text)
            if m2 is None:
                return False
            ins = m2.end()
            text = (text[:ins] + '\n  "active_account": "%s",' % account_id
                    + text[ins:])
        elif m.group(2) == str(account_id):
            return True
        else:
            text = text[:m.start(2)] + str(account_id) + text[m.end(2):]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
        return True
    except Exception as e:
        print(f"[!] 同步 config.active_account 失败: {e}")
        return False


def read_switch_state(path=None):
    """只读 views：返回 `{active, switch_seq}`，供 nc_server 热切换哨兵判定。

    不构造 ProfileRegistry、不写任何文件；损坏时返回空 dict（哨兵会跳过本轮）。
    """
    p = path or REGISTRY_PATH
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {"active": d.get("active"),
                "switch_seq": int(d.get("switch_seq", 0) or 0)}
    except Exception:
        return {}


def notify_runtime_switch(account_id, timeout=1.5):
    """通知运行中的 `nc_server` 立即热切换到指定账号。

    运营侧（Web 面板 / CLI）与游戏服务端是两个进程，改磁盘只能让**冷启动**生效；
    这里显式打一次 nc_server 的控制口（config.listen.http_port，默认 8080）。
    失败不抛错：nc_server 的哨兵线程会按 `switch_seq` 在 ≤1s 内兜底重试。

    :return: (applied: bool, detail: dict)
    """
    import urllib.parse
    import urllib.request
    port = 8080
    try:
        with open(os.path.join(HERE, "config.json"), "r", encoding="utf-8") as f:
            port = int((json.load(f).get("listen") or {}).get("http_port") or 8080)
    except Exception:
        pass
    url = "http://127.0.0.1:%d/account?action=apply&id=%s" % (
        port, urllib.parse.quote(str(account_id)))
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        applied = bool(d.get("applied"))
        # 真机 2026-11-09：set_active 写完 switch_seq 后，nc_server 的哨兵
        # 可能在本次 HTTP 通知到达前就完成热切换；控制口随后返回
        # unchanged=true / applied=false。目标账号其实已经生效，对运营侧
        # 仍应算「热切换成功」，否则面板会误报「未成功、等待重试」。
        if (not applied and d.get("unchanged")
                and str(d.get("active_id")) == str(account_id)):
            applied = True
            d["applied"] = True
            d["note"] = "哨兵已提前完成热切换（本次通知为幂等确认）"
        return applied, d
    except Exception as e:
        return False, {"error": str(e), "url": url}


class AccountPaths:
    """某个账号目录下的各状态文件路径。"""

    def __init__(self, account_id):
        self.id = account_id
        self.root = os.path.join(SAVES_ROOT, account_id)
        self.save_dir = os.path.join(self.root, "save")
        self.sections_path = os.path.join(self.root, "sections.json")
        self.skin_path = os.path.join(self.root, "hero_skins.json")
        self.write_dir = os.path.join(self.root, "write")
        self.player_state_path = os.path.join(self.root, "player_state.json")
        self.meta_path = os.path.join(self.save_dir, "meta.json")

    def exists(self):
        return os.path.isdir(self.root)

    def ensure(self):
        os.makedirs(self.save_dir, exist_ok=True)
        os.makedirs(self.write_dir, exist_ok=True)
        if not os.path.exists(self.skin_path):
            with open(self.skin_path, "w", encoding="utf-8") as f:
                json.dump({}, f)
        if not os.path.exists(self.player_state_path):
            with open(self.player_state_path, "w", encoding="utf-8") as f:
                json.dump({}, f)

    # ---- 轻量摘要（不触发重解析，仅读 meta）----
    def summary(self, name="", created_at="", last_played=""):
        meta = {}
        if os.path.exists(self.meta_path):
            try:
                meta = json.load(open(self.meta_path, encoding="utf-8"))
            except Exception:
                meta = {}
        n_hero = n_skin = 0
        if os.path.exists(self.sections_path):
            try:
                secs = json.load(open(self.sections_path, encoding="utf-8"))
                f10005 = secs.get("10005") or secs.get(str(10005)) or {}
                data = f10005.get("frames", [{}])[0] if f10005.get("frames") else {}
                hg = data.get("heroGroup", {}) or {}
                n_hero = len((hg.get("hero") or {}))
                n_skin = sum(len((v.get("unlockSkin") or {}))
                             for v in (hg.get("heroSkin") or {}).values())
            except Exception:
                pass
        return {
            "id": self.id,
            "name": name or self.id,
            "created_at": created_at or meta.get("created_at", ""),
            "last_played": last_played or meta.get("updated_at", ""),
            "logged_in": meta.get("login_count", 0),
            "heroes": n_hero,
            "skins": n_skin,
            "path": self.root,
        }


class ProfileRegistry:
    """账号注册表：列表 / 创建 / 删除 / 改名 / 激活 / 最后游玩时间。"""

    def __init__(self, path=REGISTRY_PATH):
        self.path = path
        self.data = {"schema": SCHEMA_VERSION, "active": DEFAULT_ID,
                     "profiles": []}
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                self.data = json.load(open(self.path, encoding="utf-8"))
                # 补齐缺失键（不要覆盖已有值）
                if "schema" not in self.data:
                    self.data["schema"] = SCHEMA_VERSION
                if "active" not in self.data:
                    self.data["active"] = DEFAULT_ID
                if "profiles" not in self.data:
                    self.data["profiles"] = []
            except Exception:
                self.data = {"schema": SCHEMA_VERSION, "active": DEFAULT_ID,
                             "profiles": []}

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ 查询
    def list_profiles(self):
        return list(self.data.get("profiles", []))

    def get(self, ref):
        """按 id 或 显示名精确/模糊匹配，返回 profile dict 或 None。"""
        if ref is None:
            ref = self.data.get("active")
        if not ref:
            return None
        for p in self.data["profiles"]:
            if p["id"] == ref or p.get("name") == ref:
                return p
        # 容错：忽略大小写 + 去空格
        r = str(ref).strip().lower()
        for p in self.data["profiles"]:
            if p["id"].lower() == r or (p.get("name") or "").lower() == r:
                return p
        return None

    def active(self):
        return self.get(self.data.get("active"))

    # ------------------------------------------------------------ 变更
    def create(self, name, account_id=None):
        account_id = account_id or self._new_id()
        if self.get(account_id):
            account_id = self._new_id()
        if not name:
            name = "账号 " + account_id
        prof = {"id": account_id, "name": name,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "last_played": "",
                "version": SCHEMA_VERSION}
        self.data["profiles"].append(prof)
        if not self.data.get("active"):
            self.data["active"] = account_id
        self._save()
        ledger.write(registry_ledger(), "account", action="create",
                     account=account_id, name=name)
        return prof

    def delete(self, ref):
        p = self.get(ref)
        if not p:
            return False
        if len(self.data["profiles"]) <= 1:
            raise RuntimeError("至少保留一个账号，不能删除最后一个")
        self.data["profiles"] = [x for x in self.data["profiles"] if x["id"] != p["id"]]
        if self.data.get("active") == p["id"]:
            self.data["active"] = self.data["profiles"][0]["id"]
            self.data["switch_seq"] = int(self.data.get("switch_seq", 0) or 0) + 1
            self._save()
            _sync_active_config(self.data["active"])
        else:
            self._save()
        # 物理删除账号目录（含全部状态）—— 仅删除注册表指向的那个
        ap = AccountPaths(p["id"])
        if os.path.isdir(ap.root):
            shutil.rmtree(ap.root)
        ledger.write(registry_ledger(), "account", action="delete",
                     account=p["id"], name=p.get("name"),
                     active=self.data.get("active"))
        return True

    def rename(self, ref, new_name):
        p = self.get(ref)
        if not p:
            return False
        p["name"] = new_name
        self._save()
        return True

    def set_active(self, ref):
        """切换激活账号：注册表 + config.json 一起写，并递增 switch_seq。

        历史缺陷（2026-11-09 复核）：CLI / 游戏侧 HTTP 的 switch 只写
        `profiles.json.active`，而 `nc_server.py` 启动时优先读
        `config.json.active_account` → 重启后又回到旧账号，玩家会把进度写进旧号。
        所有入口统一走这里，杜绝「切了但没生效」。
        `switch_seq` 供 nc_server 的哨兵线程判定「需要热切换 runtime」。
        """
        p = self.get(ref)
        if not p:
            return False
        changed = self.data.get("active") != p["id"]
        self.data["active"] = p["id"]
        if changed:
            self.data["switch_seq"] = int(self.data.get("switch_seq", 0) or 0) + 1
            self.data["last_switch_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()
        _sync_active_config(p["id"])
        if changed:
            ledger.write(registry_ledger(), "account", action="activate",
                         account=p["id"], name=p.get("name"),
                         switch_seq=self.data.get("switch_seq"))
        return True

    def touch(self, ref):
        p = self.get(ref)
        if not p:
            return
        p["last_played"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()

    def _new_id(self):
        return "a" + uuid.uuid4().hex[:8]


class AccountStore:
    """账号存档的读写门面：解析目录、导出 / 导入 / 快照。"""

    def __init__(self, account_id_or_name, registry=None):
        self.registry = registry or ProfileRegistry()
        prof = self.registry.get(account_id_or_name)
        self.id = (prof or {}).get("id") or str(account_id_or_name)
        self.prof = prof or {"id": self.id, "name": self.id}
        self.paths = AccountPaths(self.id)

    # ------------------------------------------------------------ 初始化
    @classmethod
    def ensure_default(cls, registry=None):
        """首次运行：若还没有 default 账号，把旧版 state/ 布局迁移进来；
        若旧版也不存在，则新建一个空 default（从现有 sections 模板拷贝）。"""
        reg = registry or ProfileRegistry()
        if not reg.get(DEFAULT_ID):
            reg.create("默认存档", DEFAULT_ID)
        ap = AccountPaths(DEFAULT_ID)
        if ap.exists() and os.path.exists(ap.sections_path):
            return ap  # 已迁移 / 已初始化的 default，跳过

        os.makedirs(ap.save_dir, exist_ok=True)
        os.makedirs(ap.write_dir, exist_ok=True)

        # ---- 一次性迁移：旧版 state/ 下的文件搬到 default ----
        migrated = False
        if os.path.isdir(LEGACY["save"]):
            _merge_dir(LEGACY["save"], ap.save_dir)
            migrated = True
        for src, dst in ((LEGACY["sections"], ap.sections_path),
                         (LEGACY["skin"], ap.skin_path),
                         (LEGACY["player_state"], ap.player_state_path)):
            if os.path.exists(src) and not os.path.exists(dst):
                shutil.copy2(src, dst)
                migrated = True
        if os.path.isdir(LEGACY["write"]):
            _merge_dir(LEGACY["write"], ap.write_dir)
            migrated = True

        if migrated:
            # 迁移完成后删除旧版残留（已完整复制到 default），避免双份状态互相混淆
            _cleanup_legacy(ap)
            print(f"[account] 已把旧版单账号进度迁移到 default 账号 -> {ap.root}")
        else:
            # 没有旧版：尝试从默认账号模板（如其他账号的 sections）或现场生成
            _seed_template(ap)
            print(f"[account] 已创建空 default 账号 -> {ap.root}")
        return ap

    # ------------------------------------------------------------ 导出
    def export(self, zip_path):
        """把整个账号目录打包成 zip（完整备份）。"""
        if not self.paths.exists():
            raise RuntimeError("账号目录不存在: " + self.paths.root)
        os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
        meta = self.paths.summary(name=self.prof.get("name", ""),
                                  created_at=self.prof.get("created_at", ""),
                                  last_played=self.prof.get("last_played", ""))
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("EXPORT_META.json", json.dumps({
                "schema": SCHEMA_VERSION,
                "account_id": self.id,
                "account_name": self.prof.get("name", ""),
                "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "layout": "full",
            }, ensure_ascii=False, indent=1))
            for base, _, files in os.walk(self.paths.root):
                for fn in files:
                    fp = os.path.join(base, fn)
                    rel = os.path.relpath(fp, self.paths.root)
                    z.write(fp, rel)
        ledger.write(registry_ledger(), "account", action="export",
                     account=self.id, name=self.prof.get("name", ""),
                     target=os.path.abspath(zip_path))
        return zip_path

    # ------------------------------------------------------------ 导入
    @classmethod
    def import_from(cls, zip_path, registry=None, name=None, account_id=None):
        """从 .ncsave.zip 导入为新账号。兼容旧版 4 文件格式与完整目录格式。"""
        if not os.path.exists(zip_path):
            raise RuntimeError("备份文件不存在: " + zip_path)
        reg = registry or ProfileRegistry()
        prof = reg.create(name or _zip_name(zip_path), account_id)
        ap = AccountPaths(prof["id"])
        os.makedirs(ap.save_dir, exist_ok=True)
        os.makedirs(ap.write_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as z:
            names = z.namelist()
            if any(n.split("/")[0] in ("save", "write")
                   or n in ("sections.json", "hero_skins.json", "player_state.json")
                   for n in names):
                # 完整目录格式：按相对路径解包
                for n in names:
                    if n == "EXPORT_META.json":
                        continue
                    z.extract(n, ap.root)
            else:
                # 旧版格式：baseline.json / meta.json / uplog.jsonl 直接落进 save/
                for n in names:
                    if n == "EXPORT_META.json":
                        continue
                    with z.open(n) as src, open(os.path.join(ap.save_dir, n), "wb") as dst:
                        dst.write(src.read())
        # 确保结构完整
        if not os.path.exists(ap.skin_path):
            with open(ap.skin_path, "w", encoding="utf-8") as f:
                json.dump({}, f)
        print(f"[account] 已导入为新账号 {prof['id']}（{prof['name']}）-> {ap.root}")
        ledger.write(registry_ledger(), "account", action="import",
                     account=prof["id"], name=prof["name"],
                     source=os.path.abspath(zip_path))
        return prof

    # ------------------------------------------------------------ 快照
    def snapshot(self):
        if not self.paths.exists():
            return None
        ts = time.strftime("%Y%m%d-%H%M%S")
        dst = os.path.join(SAVES_ROOT, f"{self.id}__snap_{ts}")
        # 避免同名覆盖
        i = 1
        while os.path.exists(dst):
            dst = os.path.join(SAVES_ROOT, f"{self.id}__snap_{ts}_{i}")
            i += 1
        shutil.copytree(self.paths.root, dst)
        print(f"[account] 快照 -> {os.path.basename(dst)}")
        _prune_snapshots(self.id)
        ledger.write(registry_ledger(), "account", action="snapshot",
                     account=self.id, name=self.prof.get("name", ""),
                     target=os.path.basename(dst))
        return dst

    # ------------------------------------------------------------ 还原
    def restore(self, snapshot_path):
        """把一份快照目录覆盖回当前账号目录（危险：会丢弃当前进度）。

        仅允许还原 SAVES_ROOT 下的 `<id>__snap_<ts>` 目录，避免误还原到
        别的账号。返回是否成功。
        """
        if not snapshot_path or not os.path.isdir(snapshot_path):
            return False
        snap_abs = os.path.abspath(snapshot_path)
        saves_abs = os.path.abspath(SAVES_ROOT)
        if not (snap_abs == saves_abs or snap_abs.startswith(saves_abs + os.sep)):
            return False
        root = self.paths.root
        if not os.path.isdir(root):
            return False
        # 清空当前目录（保留目录本身）
        for fn in os.listdir(root):
            p = os.path.join(root, fn)
            try:
                if os.path.isfile(p) or os.path.islink(p):
                    os.remove(p)
                elif os.path.isdir(p):
                    shutil.rmtree(p)
            except OSError:
                pass
        shutil.copytree(snapshot_path, root, dirs_exist_ok=True)
        print(f"[account] 已还原快照 {os.path.basename(snapshot_path)} -> {self.id}")
        return True


# ------------------------------------------------------------------ 工具
def _prune_snapshots(account_id, keep=10):
    """删除某账号超出 keep 份的旧快照（按时间戳目录名排序，保留最新），避免无限增长。"""
    try:
        prefix = f"{account_id}__snap_"
        snaps = sorted(
            d for d in os.listdir(SAVES_ROOT)
            if d.startswith(prefix) and os.path.isdir(os.path.join(SAVES_ROOT, d))
        )
        for old in (snaps[:-keep] if keep > 0 else snaps):
            shutil.rmtree(os.path.join(SAVES_ROOT, old), ignore_errors=True)
    except OSError:
        pass


def _merge_dir(src, dst):
    os.makedirs(dst, exist_ok=True)
    for fn in os.listdir(src):
        s = os.path.join(src, fn)
        d = os.path.join(dst, fn)
        if os.path.isfile(s) and not os.path.exists(d):
            shutil.copy2(s, d)


def _cleanup_legacy(ap):
    """迁移成功后删除旧版 state/ 下的残留（仅当 default 已拥有等价副本时）。"""
    pairs = [
        (LEGACY["save"], ap.save_dir),
        (LEGACY["sections"], ap.sections_path),
        (LEGACY["skin"], ap.skin_path),
        (LEGACY["player_state"], ap.player_state_path),
        (LEGACY["write"], ap.write_dir),
    ]
    for src, dst in pairs:
        if not os.path.exists(src):
            continue
        # 只有目标副本确实存在才删源，确保不丢数据
        if os.path.isfile(dst) or (os.path.isdir(dst) and os.listdir(dst)):
            try:
                if os.path.isdir(src):
                    shutil.rmtree(src)
                else:
                    os.remove(src)
            except Exception as e:
                print(f"[account] 清理旧版残留失败 {src}: {e}")


def _seed_template(ap):
    """新账号没有旧版可迁移时，从任一现有账号的 sections.json 复制作模板
    （所有账号共享同一份「全解锁起始模板」，各自的进度差异靠 write/ 与 baseline 体现）。"""
    for cand in os.listdir(SAVES_ROOT):
        csec = os.path.join(SAVES_ROOT, cand, "sections.json")
        if cand != ap.id and os.path.exists(csec):
            shutil.copy2(csec, ap.sections_path)
            break
    if not os.path.exists(ap.sections_path):
        # 真·首次：留空，等首次登录走 corpus + 注入生成 baseline
        with open(ap.sections_path, "w", encoding="utf-8") as f:
            json.dump({}, f)


def _zip_name(zip_path):
    try:
        with zipfile.ZipFile(zip_path) as z:
            if "EXPORT_META.json" in z.namelist():
                m = json.loads(z.read("EXPORT_META.json"))
                if m.get("account_name"):
                    return m["account_name"]
    except Exception:
        pass
    base = os.path.splitext(os.path.basename(zip_path))[0]
    return base or "导入存档"


def resolve(account_ref, registry=None):
    """解析账号引用 -> AccountStore。不存在则按 default 处理并自动 ensure。"""
    reg = registry or ProfileRegistry()
    AccountStore.ensure_default(reg)
    if account_ref and reg.get(account_ref):
        return AccountStore(account_ref, reg)
    # 退回激活账号（通常就是 default）
    act = reg.active()
    return AccountStore(act["id"], reg)


# ------------------------------------------------------------------ CLI
def main():
    import sys
    args = sys.argv[1:]
    cmd = args[0] if args else "list"
    reg = ProfileRegistry()
    AccountStore.ensure_default(reg)

    if cmd == "list":
        profs = reg.list_profiles()
        act = reg.data.get("active")
        print(f"[*] 共 {len(profs)} 个账号（激活: {act}）")
        for p in profs:
            ap = AccountPaths(p["id"])
            s = ap.summary(name=p.get("name", ""), created_at=p.get("created_at", ""),
                           last_played=p.get("last_played", ""))
            mark = "★" if p["id"] == act else " "
            print(f"  {mark} {p['id']:<12} {s['name']:<16} "
                  f"角色 {s['heroes']:<3} 皮肤 {s['skins']:<4} "
                  f"登录 {s['logged_in']} 次  最后 {s['last_played'] or '—'}")
    elif cmd == "create":
        name = args[1] if len(args) > 1 else None
        p = reg.create(name)
        AccountStore.ensure_default(reg)  # 确保目录（create 仅登记）
        _ap = AccountPaths(p["id"])
        _ap.ensure()
        # 路线 B：新号底子落盘裁剪；fail-open 回退普通模板复制。
        try:
            import account_preset as _ACP
            import account_progress as _APM
            _seeded, _detail = _ACP.seed_fresh_sections(_ap, truth=_APM.fresh_truth())
        except Exception as e:
            _seeded, _detail = False, str(e)
        if not _seeded:
            _seed_template(_ap)
        print(f"[*] 已创建账号 {p['id']}（{p['name']}）"
              + ("（真·新号底子已落盘）" if _seeded else ""))
    elif cmd == "delete":
        ref = args[1] if len(args) > 1 else None
        try:
            ok = reg.delete(ref)
            print(f"[*] 删除账号: {'成功' if ok else '失败'}")
        except RuntimeError as e:
            print(f"[!] {e}")
    elif cmd == "rename":
        ref, nm = (args[1] if len(args) > 1 else None), (args[2] if len(args) > 2 else None)
        print(f"[*] 改名: {'成功' if reg.rename(ref, nm) else '失败（账号不存在）'}")
    elif cmd == "switch":
        ref = args[1] if len(args) > 1 else None
        if reg.set_active(ref):
            applied, detail = notify_runtime_switch(reg.data["active"])
            tail = ("（服务端已热切换，无需重启）" if applied else
                    "（服务端未响应：已运行的实例会在 1s 内自动切；未启动时下次启动即生效）")
            print(f"[*] 已切换到账号 {reg.data['active']} {tail}")
            if not applied:
                print(f"    detail: {detail.get('error', detail)}")
        else:
            print("[!] 账号不存在")
    elif cmd == "info":
        ref = args[1] if len(args) > 1 else reg.data.get("active")
        ac = AccountStore(ref, reg)
        s = ac.paths.summary(name=ac.prof.get("name", ""),
                             created_at=ac.prof.get("created_at", ""),
                             last_played=ac.prof.get("last_played", ""))
        print(json.dumps(s, ensure_ascii=False, indent=1))
    elif cmd == "export":
        ref = args[1] if len(args) > 1 else reg.data.get("active")
        zip_path = args[2] if len(args) > 2 else None
        ac = AccountStore(ref, reg)
        if not zip_path:
            zip_path = os.path.join(HERE, "..", "..", "ncoffline", "saves",
                                    f"{ac.id}-{time.strftime('%Y%m%d-%H%M%S')}.ncsave.zip")
        print(f"[*] 导出 -> {ac.export(zip_path)}")
    elif cmd == "import":
        zip_path = args[1] if len(args) > 1 else None
        name = args[2] if len(args) > 2 else None
        if not zip_path:
            print("[!] 用法: account_manager.py import <file.ncsave.zip> [名称]")
            return 1
        AccountStore.import_from(zip_path, reg, name)
    elif cmd == "snapshot":
        ref = args[1] if len(args) > 1 else reg.data.get("active")
        ac = AccountStore(ref, reg)
        print(f"[*] 快照 -> {ac.snapshot()}")
    else:
        print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
