#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可追溯性账本 —— 记录「哪个请求，把什么，从多少改成了多少」。

为什么要有：
  本项目的存档只记「结果」（write/resource.json 的当前余额），不记「过程」。
  想回答玩家的「这 88898 石英哪来的」或者排障时的「这次扣券为什么没生效」，
  只能翻 uplog.jsonl 里的十六进制原始帧手工解码 —— 那是留证，不是可追溯。

设计取舍（保持极简，不做成数据库）：
  - 追加写 JSONL，一行一笔，**永不改写历史**；按账号落在 `write/ledger.jsonl`。
  - 记的是「状态差分」：before / after / delta 一定有；reason / cmd 有就带上，
    没有就缺字段 —— 宁可字段少，也不能因为拿不到上下文就不记账。
  - 账本写失败**绝不影响业务**（默认）：发奖不能因为磁盘满而失败。P3 起统一打
    ``[LEDGER-ALERT]`` 并累计进 ``failure_stats()``；只有显式设
    ``NC_LEDGER_STRICT=1`` 才抛异常（排障/压测用，默认关）。
  - 请求上下文用 threading.local（服务端每连接一条线程），不跨线程传播。
  - P3 请求级事务：``begin_scope/end_scope`` 把「状态文件 + LiveState 内存态 +
    本请求写入的账本 delta」绑成一个原子边界，异常时三者一起还原。

用法：
    from ledger import begin, write
    begin(cmd=30254, name="CS_STORE_Purchase")   # Dispatcher.handle 开头调一次
    write(path, "resource", item=1018, before=0, after=600, delta=600)
"""
import copy
import json
import os
import re
import threading
import time

_LOCAL = threading.local()

# 全进程唯一状态锁（P3）。FeatureStore.save / state_journal.write_json /
# LiveState._save / 账本追加 / 事务回滚共用同一把 RLock：
#   - 「读旧值 → 写盘 → 记差分」整段在临界区内，before 不会读到别的线程刚写的值；
#   - 账本 append 串行化，避免多线程交错写坏 JSONL；
#   - RLock 可重入：save() 持锁后再调 write() / record() 不会自锁。
# 跨进程（多服务实例 / CLI 与服务端同时改同一账号）：P3 时明确不在方案内，
# 2026-11-15 补上可选的 ``ipc_lock.FileLock``（``NC_LEDGER_IPC_LOCK=1`` 打开），
# 默认关；锁争用只退化、不打断业务。
STATE_LOCK = threading.RLock()

# 跨进程锁开关（默认关）。打开后每个请求作用域在账号 write/.state.lock 上
# 取一把文件锁；拿不到就退化为进程内锁并告警，绝不因锁让请求失败。
IPC_LOCK_ENABLED = os.environ.get("NC_LEDGER_IPC_LOCK") == "1"

# 严格模式默认关。打开后账本写失败会抛 LedgerWriteError（会打断业务），
# 仅用于排障 / 压测验证「账本失败真的能被感知」，生产配置不要开。
STRICT = os.environ.get("NC_LEDGER_STRICT") == "1"
_FAIL_LOCK = threading.Lock()
_FAILURES = {"count": 0, "last": None, "paths": {}}


class LedgerWriteError(OSError):
    """严格模式下账本写失败（默认不启用，见 STRICT）。"""


# 接线状态哨兵（2026-11-14 审查 F1 定，2026-11-15 P3 真正接线）。
# 生产热路径在 ``Dispatcher.handle``：``ledger.begin_scope()`` 开启请求级事务，
# 异常时 ``end_scope(error)`` 回滚磁盘 + 内存态 + 账本 delta；正常时提交。
# 该常量仍是防回归硬闸：``对应检查`` 断言它为 True，若有人把接线
# 摘掉却留着 True，自检会红。文件级的 ``transaction`` 只是待命工具，
# 见其 docstring「接线状态」段（P3 已补 F11 账本截断）。
TRANSACTION_WIRED = True


# ---------------------------------------------------------------- 请求上下文
def begin(cmd=None, name=None):
    """标记「当前线程正在处理哪个请求」。由 Dispatcher.handle 每个请求调一次。

    不做 try/finally 清理：下一个请求会覆盖它，线程结束自然消失。
    清理反而会在嵌套调用（handler 内部再调 handle）时把外层上下文抹掉。
    """
    _LOCAL.ctx = {"cmd": int(cmd or 0), "name": str(name or "")}


def current():
    return getattr(_LOCAL, "ctx", None)


def clear():
    _LOCAL.ctx = None


def reason_from_ctx(fallback="unknown"):
    """没有显式 reason 时，用当前请求的命令名推导一个语义标签。

    为什么需要：`add_item` 有 30 多个调用点，不可能一次全补 reason；但账本里
    一排 `"reason": "unknown"` 等于没记。用请求名兜底后，至少能回答「这笔是谁
    带出来的」：
        CS_STORE_Purchase_Batch → store_purchase_batch
        CS_FACTORY_Collect      → factory_collect
    调用方给了 reason 就用调用方的，这里只是最后一道语义兜底。
    """
    c = current()
    if not c:
        return fallback
    name = (c.get("name") or "").strip()
    if not name:
        return ("cmd_%s" % c["cmd"]) if c.get("cmd") else fallback
    if name.startswith("CS_"):
        name = name[3:]
    out = []
    for i, ch in enumerate(name):
        if ch.isupper() and i and (name[i - 1].islower()
                                   or (i + 1 < len(name) and name[i + 1].islower())):
            out.append("_")
        out.append(ch.lower())
    # 原名里已带下划线时会出现 "__"（CS_STORE_Purchase → store__purchase），压平
    return re.sub(r"_+", "_", "".join(out)).strip("_") or fallback


# ---------------------------------------------------------------- 写入
def write(path, kind, **fields):
    """追加一条账本记录；返回写入的 dict（即使写失败也返回，便于调用方断言）。

    P3：整段纳入 ``STATE_LOCK``，并在写前登记账本位置（事务回滚要截断到此处）。
    失败走 ``_alert()``：统一 ``[LEDGER-ALERT]`` 前缀 + 进程内计数，默认只告警
    不抛（``对应检查.case_fail_safe`` 锁死的契约）。
    """
    rec = {"ts": int(time.time()), "kind": kind}
    c = current()
    if c:
        if c.get("cmd"):
            rec["cmd"] = c["cmd"]
        if c.get("name"):
            rec["name"] = c["name"]
    rec.update(fields)
    with STATE_LOCK:
        note_ledger(path)
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:      # 审计不能反过来打断业务（默认）
            _alert(path, kind, e)
        _track_scope(rec)
    return rec


def _track_scope(rec):
    """把本请求已落下的资源级账目登记到 scope（供出口对账去重）。

    只统计 ``resource_item`` / ``resource_currency``：出口对账要回答的是
    「这次请求动了哪些余额、动到多少」，其余 kind（state_change 等）不参与。
    """
    s = current_scope()
    if s is None:
        return
    kind = rec.get("kind")
    if kind == "resource_item":
        s.lines.append({"kind": kind, "key": rec.get("item"),
                        "after": rec.get("after")})
    elif kind == "resource_currency":
        s.lines.append({"kind": kind, "key": rec.get("currency"),
                        "after": rec.get("after")})


def _alert(path, kind, exc):
    """账本写失败硬告警：可见（统一前缀）+ 可查（计数）+ 可选严格模式。"""
    err = "%s: %s" % (type(exc).__name__, exc)
    with _FAIL_LOCK:
        _FAILURES["count"] += 1
        _FAILURES["last"] = {"ts": int(time.time()), "path": str(path),
                             "kind": str(kind), "error": err}
        p = _FAILURES["paths"]
        p[str(path)] = p.get(str(path), 0) + 1
        n = _FAILURES["count"]
    print("[LEDGER-ALERT] 账本写入失败 path=%s kind=%s error=%s "
          "(累计失败 %d 次；状态已生效，审计缺口需补查) "
          % (path, kind, err, n))
    if STRICT:
        raise LedgerWriteError("ledger write failed: %s" % err)


def failure_stats():
    """返回进程内账本失败统计的快照（CLI ``nc.py ledger health`` 用）。

    进程内计数、重启清零；这是「硬告警可观测」，不是持久化审计 —— 磁盘满时
    再写一份告警文件同样会失败。排障请配合日志的 ``[LEDGER-ALERT]`` 前缀。
    """
    with _FAIL_LOCK:
        return {"count": _FAILURES["count"],
                "last": dict(_FAILURES["last"]) if _FAILURES["last"] else None,
                "paths": dict(_FAILURES["paths"]),
                "strict": STRICT,
                "transaction_wired": TRANSACTION_WIRED}


def tail(path, n=20):
    """读最后 n 条（排障/CLI 用）。文件不存在返回空列表。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in lines[-int(n or 0):]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- 快照 / 回滚
def _file_size(path):
    """文件当前字节数；不存在记 ``None``（回滚时删除，而不是留空文件）。"""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def snapshot_files(paths):
    """对一组状态文件做内存快照，返回 ``{path: bytes|None}``。

    ``None`` 表示文件当前不存在——这也是一种确定状态，回滚时会被删回。
    用于「改之前先留底」，业务失败时回到这一刻。读失败（权限等）同样记
    ``None``，回滚时不重建该文件。
    """
    snap = {}
    for p in paths:
        try:
            with open(p, "rb") as f:
                snap[p] = f.read()
        except OSError:
            snap[p] = None
    return snap


def restore_files(snap):
    """把 ``snapshot_files`` 的快照写回磁盘。回滚核心。

    失败仅告警、绝不抛——回滚本身崩了不能把异常甩给业务方（否则变成
    「为了安全反而让业务挂掉」）。返回成功/失败的路径数，便于排障。
    """
    ok = 0
    for p, data in snap.items():
        try:
            d = os.path.dirname(p)
            if d:
                os.makedirs(d, exist_ok=True)
            if data is None:
                if os.path.exists(p):
                    os.remove(p)
            else:
                with open(p, "wb") as f:
                    f.write(data)
            ok += 1
        except Exception as e:      # 回滚失败不能是致命错误
            print("[!] ledger 回滚失败 %s: %s" % (p, e))
    return ok, len(snap) - ok


class transaction:
    """业务事务：进入时快照指定状态文件，异常退出自动回滚。

    用法::

        with ledger.transaction([resource_path], ledger_path=lp, label="spend"):
            spend(res, 1001, -500)        # 扣券
            if boom:
                raise RuntimeError("...")  # 异常 → 自动 restore_files

    正常退出不回滚（即「提交」）；异常退出回滚到进入时的快照。
    若给了 ``ledger_path``，额外写 ``txn_begin`` / ``txn_commit`` /
    ``txn_rollback`` 标记便于审计；没给只做文件级快照回滚（仍是安全网）。

    异常传播（明确，避免歧义）：
      - 回滚**自身**的异常（``restore_files`` 内部）绝不外抛——否则为了安全
        反而让业务挂掉；``restore_files`` 已把每个文件的失败包进 try/except。
      - 但触发回滚的**原始业务异常会向上传播**（``__exit__`` 返回 ``False``）：
        文件已回滚，业务方能拿到真实失败原因。这两件事不矛盾。

    -- F11（2026-11-15 P3 已修）--
    早期版本只回滚「状态文件」，不回滚事务内写进 ``ledger.jsonl`` 的 delta，
    事后排障会看到「扣了但文件已还原」。现在 ``__enter__`` 在写完
    ``txn_begin`` 后记下账本字节数，异常退出先 ``os.truncate`` 回该位置
    （保留 txn_begin、抹掉中间 delta），再写 ``txn_rollback`` 标记。

    -- 接线状态（2026-11-14 F1 定待命 / 2026-11-15 P3 已接线）--
    ``TRANSACTION_WIRED = True``。生产热路径用的是下方的**请求级作用域**
    ``begin_scope/end_scope``（自动登记所有写盘点，且连 LiveState 内存态一起
    还原），而不是拿本类去包 ``Dispatcher.handle``：本类要求调用方预先枚举
    ``paths``，项目里 40+ 个 ``write/*.json`` 是运行时才知道写哪个的。
    本类保留为「已知文件集合」的显式事务工具，语义与 F11 修复一致。
    """

    def __init__(self, paths, ledger_path=None, label="txn"):
        self.paths = [str(p) for p in paths]
        self.ledger_path = ledger_path
        self.label = label
        self._snap = None
        self._ledger_size = None

    def __enter__(self):
        self._snap = snapshot_files(self.paths)
        if self.ledger_path:
            write(self.ledger_path, "txn_begin", label=self.label,
                  files=len(self.paths))
        # 记在 txn_begin 之后：回滚截断要保留这条 begin，只抹掉中间 delta
        self._ledger_size = _file_size(self.ledger_path) if self.ledger_path else None
        return self

    def __exit__(self, exc, _tb1, _tb2):
        if exc is None:
            if self.ledger_path:
                write(self.ledger_path, "txn_commit", label=self.label,
                      files=len(self.paths))
            return False
        restore_files(self._snap or {})
        if self.ledger_path:
            # F11：先截断事务内 delta，再写 rollback 标记（标记不会被自己截断）
            if self._ledger_size is not None:
                try:
                    cur = _file_size(self.ledger_path)
                    if cur is not None and cur > self._ledger_size:
                        os.truncate(self.ledger_path, self._ledger_size)
                except Exception as e:
                    print("[LEDGER-ALERT] 事务回滚截断账本失败 %s: %s"
                          % (self.ledger_path, e))
            # __exit__ 第一个入参是异常「类」(exc_type)，直接取 __name__ 即可
            write(self.ledger_path, "txn_rollback", label=self.label,
                  error=exc.__name__ if exc is not None else "none",
                  files=len(self.paths))
        return False


# ---------------------------------------------------------------- 请求级事务（P3）
class _Scope:
    """一个请求的原子边界。只有异常退出才回滚；正常退出什么都不做。

    刻意**不写 txn_begin / txn_commit**：一个账号每天几千个请求，逐请求写两条
    标记会把账本淹掉。留痕只发生在失败路径（txn_rollback）。
    """

    def __init__(self, label, live, owner=None, lock=None):
        self.label = label
        self.depth = 0                 # 嵌套 handle：内层只加深度，外层统一提交/回滚
        self.files = {}                # path -> bytes|None（写盘出口懒登记）
        self.ledger_pos = {}           # path -> 进入时字节数（None = 原本不存在）
        self.live = live
        # 必须先物化懒加载的资源域，否则快照里 `_res` 还是 None，
        # 出口对账拿不到「请求前的余额」，会把磁盘上已有的东西全判成本次新增
        # （2026-11-19 实测：42 笔/请求、99.8% 走 reconcile，全是重复记）。
        if live is not None:
            try:
                live.res
            except Exception:
                pass
        self.live_snap = _snapshot_obj(live) if live is not None else None
        # P3 收尾：Dispatcher 自身的 stats/seq 也属于「本次请求的半截状态」。
        # 只快照这两个标量容器，不 deep-copy 整个 Dispatcher（含 REG/连接等
        # 不可拷贝对象），避免把事务开启变成性能与失败的来源。
        self.owner = owner
        self.owner_snap = None
        if owner is not None:
            try:
                self.owner_snap = (copy.deepcopy(getattr(owner, "stats", None)),
                                  getattr(owner, "seq", None))
            except Exception:
                self.owner_snap = None
        self.lock = lock               # 可选跨进程锁（None = 未启用/未拿到）
        # 本请求已写下的资源级账目（kind/key/after），出口对账用：
        # 「客户端收到了 diff 但账本没有」这种漏记，靠它精确判重。
        self.lines = []


def _snapshot_obj(obj):
    """deep-copy 状态对象的全部属性（含 None，保证懒加载属性能还原成未加载）。

    不 import LiveState —— 这里只认「可深拷贝的属性」，事务模块与业务对象解耦。
    个别属性不可拷贝（锁/文件句柄）时跳过，不让它拖垮事务开启。
    """
    out = {}
    try:
        items = list(vars(obj).items())
    except Exception:
        return out
    for k, v in items:
        try:
            out[k] = copy.deepcopy(v)
        except Exception:
            continue
    return out


def _restore_obj(obj, snap):
    if obj is None or snap is None:
        return False
    for k, v in snap.items():
        try:
            setattr(obj, k, copy.deepcopy(v))
        except Exception:
            continue
    return True


def current_scope():
    return getattr(_LOCAL, "scope", None)


def _restore_owner(s):
    """回滚 Dispatcher.stats/seq：异常请求不该留下「已处理/已发号」的痕迹。"""
    if s.owner is None or s.owner_snap is None:
        return False
    stats, seq = s.owner_snap
    try:
        if stats is not None and hasattr(s.owner, "stats"):
            s.owner.stats.clear()
            s.owner.stats.update(copy.deepcopy(stats))
        if seq is not None and hasattr(s.owner, "seq"):
            s.owner.seq = seq
        return True
    except Exception:
        return False


def begin_scope(live=None, label="", owner=None, lock_path=None):
    """开启请求级事务；嵌套调用只增深度，返回同一个 scope。

    :param owner: Dispatcher 自身（P3 收尾：回滚 stats/seq）
    :param lock_path: 账号级跨进程锁路径；仅 ``NC_LEDGER_IPC_LOCK=1`` 时生效
    """
    s = current_scope()
    if s is not None:
        s.depth += 1
        return s
    lock = None
    if IPC_LOCK_ENABLED and lock_path:
        try:
            import ipc_lock
            lock = ipc_lock.try_acquire(lock_path)
        except Exception as e:
            print("[!] 跨进程状态锁模块异常（退化为进程内锁）: %s" % e)
    s = _Scope(str(label), live, owner=owner, lock=lock)
    _LOCAL.scope = s
    return s


def note_file(path):
    """写盘出口调用：首次写某状态文件前，把它进入事务时的字节留底。"""
    s = current_scope()
    if s is None:
        return
    p = os.path.abspath(path)
    if p not in s.files:
        s.files[p] = snapshot_files([p])[p]


def note_ledger(path):
    """账本追加前调用：记下进入时字节数，回滚时截断回这里（F11）。"""
    s = current_scope()
    if s is None:
        return
    p = os.path.abspath(path)
    if p not in s.ledger_pos:
        s.ledger_pos[p] = _file_size(p)


def end_scope(error=None):
    """提交（正常）或回滚（异常）。返回回滚统计 dict 或 None。

    回滚顺序刻意是「磁盘 → 内存态 → 账本 delta」，全程持 STATE_LOCK：
    这样回滚过程中不会有别的线程插进来写半截状态。

    正常提交时的收尾顺序（2026-11-19 全量化）：
      1. ``reconcile_scope`` —— 把「内存余额变了但没人记账」的差额补记；
      2. ``record_gap``      —— 仍「写盘未记账」的进缺口旁路（兜底）；
      3. ``request_trace``   —— 每个请求追加一行 ``request``，覆盖率 100%。
    """
    s = current_scope()
    if s is None:
        return None
    if s.depth > 0:
        s.depth -= 1
        return None                  # 内层请求：由最外层统一提交 / 回滚
    result = _rollback_scope(s, error) if error is not None else None
    if error is None:
        reconcile_scope(s)           # 先补齐漏记，再判缺口（否则缺口会被算成 0）
        record_gap(s)                # 正常提交：审计「改了状态却没记账」
    # 必须最后写：request 行会登记 ledger_pos，若早于 record_gap 会把
    # 「写盘未记账」的判据（files 非空 + ledger_pos 空）全部掩盖掉。
    request_trace(s, error)
    _LOCAL.scope = None
    if s.lock is not None:
        s.lock.release()               # 跨进程锁：正常/异常都要放
    return result


# 请求级痕迹开关（默认开）。关掉只影响 ``request`` 行，不影响资源账目。
REQUEST_TRACE = os.environ.get("NC_LEDGER_REQUEST", "1") == "1"


def _scope_ledger_path(s):
    """本请求该把 ``request`` 行写到哪里：优先本请求真正写过的账本文件。"""
    for p in s.ledger_pos:
        if p.endswith(".jsonl"):
            return p
    live = s.live
    p = getattr(live, "ledger_path", None) if live is not None else None
    return p


def _baseline_of(live, section, key):
    """取运行时基线值：快照里没有该键时（如 starter 补给）用它当 before。"""
    try:
        base = live.baseline_resource() or {}
    except Exception:
        return 0
    node = (base.get(section) or {}).get(str(key))
    if section == "backpack":
        return int((node or {}).get("count") or 0)
    try:
        return int(node or 0)
    except Exception:
        return 0


def reconcile_scope(s):
    """出口对账：内存余额变了但本请求没记账 → 补记一条 ``via=reconcile``。

    为什么需要它：余额有两条写路径 ——
      * 规范路径 ``live.add_items/add_currency``（自己就写了账）；
      * 旁路：handler 直接改 ``live.res``、或按配置构造 diff 后只改内存。
    后者在真机上表现为「客户端收到了新余额，账本里查不到」，正是本轮
    「账本 1.7%」的主因。这里用请求开始时的 ``live_snap`` 做差集兜底，
    与 ``_track_scope`` 记录的已记项去重（同 item 同 after 视为已记）。

    返回补记条数。任何异常都不抛：审计不能打断业务。
    """
    live = getattr(s, "live", None)
    snap = getattr(s, "live_snap", None)
    if live is None or not snap:
        return 0
    cur = getattr(live, "res", None) or {}
    # `_snapshot_obj` 拷的是 `vars(live)`，所以键名是 `_res`（属性 `res` 是
    # property，不在 __dict__ 里）。早期这里读 `snap["res"]` 永远取不到 →
    # prev 恒为空 → 每个已存在的键都按「官服登录基线」当 before 重记一遍，
    # 表现为「同一件物品 88 次请求都是 0→40」。两种键名都认，别再退回 None。
    prev = {}
    if isinstance(snap, dict):
        prev = snap.get("_res") or snap.get("res") or {}
    path = _scope_ledger_path(s)
    if not path:
        return 0
    done = {(x["kind"], str(x["key"])) for x in s.lines
            if x.get("after") is not None}
    n = 0
    try:
        for section, kind, field in (("backpack", "resource_item", "item"),
                                     ("currency", "resource_currency", "currency")):
            a = prev.get(section) or {}
            b = cur.get(section) or {}
            for k, node in b.items():
                if section == "backpack":
                    after = int((node or {}).get("count") or 0)
                    old = a.get(k)
                    before = (int((old or {}).get("count") or 0)
                              if old is not None else _baseline_of(live, section, k))
                    sheet = int((node or {}).get("sheet") or 0)
                else:
                    after = int(node or 0)
                    old = a.get(k)
                    before = (int(old or 0) if old is not None
                              else _baseline_of(live, section, k))
                    sheet = 0
                if after == before:
                    continue
                if (kind, str(k)) in done:
                    continue
                fields = {field: int(k), "before": before, "after": after,
                          "delta": after - before, "req": after - before,
                          "via": "reconcile"}
                if sheet:
                    fields["sheet"] = sheet
                write(path, kind, **fields)
                n += 1
    except Exception as e:
        _alert(path, "reconcile", e)
    return n


def request_trace(s, error=None):
    """每个请求一行 ``request``：谁、改了哪些域、动了几笔余额、有没有异常。

    这条记录不记业务数值（那在 ``resource_item`` 里），只做**索引**：
    有了它，``grep '"cmd": 25190'`` 就能拿到该请求的全部上下文，
    不用再去 traffic.jsonl 里按时间戳对齐。默认开，``NC_LEDGER_REQUEST=0`` 关。
    """
    if not REQUEST_TRACE:
        return None
    path = _scope_ledger_path(s)
    if not path:
        return None
    files = sorted({os.path.basename(p) for p in s.files})
    try:
        return write(path, "request",
                     label=s.label,
                     files=files,
                     res=len(s.lines),
                     ok=error is None,
                     err=(type(error).__name__ if error is not None else None))
    except Exception:
        return None


GAP_NAME = "ledger_gaps.jsonl"


def unledgered_scope(s):
    """本次请求「有写盘但账本零写入」→ 返回证据 dict，否则 None。

    口径（为什么可靠）：``note_file()`` 只在真正写状态文件前被调用，
    ``note_ledger()`` 只在账本追加前被调用（``write`` 内部）。两者都只在
    真实动作发生时登记，所以 ``files 非空 + ledger_pos 空`` 恰好等价于
    「状态变了但审计没留痕」。

    这是**度量**不是**错误**：UI 布局一类写盘本就不该记账。所以默认只落
    ``write/ledger_gaps.jsonl`` 供 `nc.py ledger gaps` 汇总，不告警不抛。
    """
    if s is None or not s.files or s.ledger_pos:
        return None
    counts = {}
    for p in s.files:
        d = os.path.dirname(os.path.abspath(p))
        counts[d] = counts.get(d, 0) + 1
    if not counts:
        return None
    d = max(counts.items(), key=lambda kv: kv[1])[0]
    return {
        "ts": int(time.time()),
        "label": s.label,
        "files": sorted(os.path.basename(p) for p in s.files),
        "dir": d,
    }


# 已知「写盘但不该记账」的写点：UI 布局 / 个人展示设置 —— 既不是进度也不是资源。
# 记进结果账只会让「这 88898 石英哪来的」这类查询更难查；记进缺口旁路又会把
# 真实缺口埋在常数噪声里。所以这里点名豁免，并由 record_gap 直接跳过。
#
# 单一真源：`nc.py ledger gaps` / `ledger coverage` 都读这张表来解释**历史**行，
# 新流量则根本不会产生这些行。新增豁免必须写明文件与理由 ——
# 一旦同一个 cmd 开始写资源/进度文件，这条豁免就要撤掉。
BENIGN_WRITE_CMDS = {
    33307: "user_profile.json（界面布局/个人设置）",
}


def gap_cmd(label):
    """从缺口 label（``cmd_33307`` / ``cmd_33307_write``）取出 CS 号；取不到返回 None。"""
    t = str(label or "")
    if not t.startswith("cmd_"):
        return None
    try:
        return int(t[4:].split("_")[0])
    except (ValueError, IndexError):
        return None


def is_benign_gap(label):
    """该缺口是否「本就不该记账」（见 BENIGN_WRITE_CMDS）。"""
    return gap_cmd(label) in BENIGN_WRITE_CMDS


def record_gap(s):
    """把一次「写盘未记账」追加到该账号 write/ledger_gaps.jsonl（审计旁路）。

    刻意**不写进 ledger.jsonl**：账本是结果账，混入审计事件会让
    「这 88898 石英哪来的」这类查询被噪音污染。旁路文件同样 append-only。
    """
    ev = unledgered_scope(s)
    if not ev:
        return None
    if is_benign_gap(ev.get("label")):
        return None          # 布局类写盘，见 BENIGN_WRITE_CMDS
    rec = {"ts": ev["ts"], "kind": "unledgered_write",
           "label": ev["label"], "files": ev["files"]}
    try:
        with open(os.path.join(ev["dir"], GAP_NAME), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[LEDGER-ALERT] 账本缺口记录失败: %s" % e)
    return rec


def _rollback_scope(s, error):
    with STATE_LOCK:
        restore_files(s.files)
        live_ok = _restore_obj(s.live, s.live_snap)
        owner_ok = _restore_owner(s)
        n_trunc = 0
        for p, size in s.ledger_pos.items():
            try:
                if size is None:
                    if os.path.exists(p):
                        os.remove(p)
                else:
                    cur = _file_size(p)
                    if cur is not None and cur > size:
                        os.truncate(p, size)
                n_trunc += 1
            except Exception as e:
                print("[LEDGER-ALERT] 事务回滚截断账本失败 %s: %s" % (p, e))
    # 截断之后才写标记：这条不会被自己抹掉，账本能回答「这次请求为什么没生效」
    for p in s.ledger_pos:
        write(p, "txn_rollback", label=s.label,
              error=type(error).__name__ if error is not None else "none",
              files=len(s.files), ledgers=n_trunc)
    return {"label": s.label, "files": len(s.files),
            "ledgers": n_trunc, "live_restored": live_ok,
            "owner_restored": owner_ok,
            "error": type(error).__name__ if error is not None else "none"}
