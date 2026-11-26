#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一状态总线：任何状态落盘都自动留下 before -> after 差分。

## 为什么要有

P0 之前只有 ``LiveState.add_item/add_currency/spend_stm`` 三个出口写
``write/ledger.jsonl``，其余 40+ 个 ``write/*.json``（英雄养成、编队、剧情、
探索、ATH、宿舍、好友...）由 ``FeatureStore.save()`` 直接落盘，**只记结果、
不记过程**。想回答「这个号什么时候升的星」「哪次请求改了编队」只能靠猜。

本模块把「记状态差分」抽成唯一原语，两条写盘主干共用它：

    FeatureStore.save(name, d)  -> record(..., domain=name, before=磁盘旧值, after=d)
    LiveState._state_change()   -> record(..., domain=文件名, before=摘要, after=摘要)

## 设计取舍（与 ledger.py 一脉相承）

- 写进**同一份** ``write/ledger.jsonl``，``kind="state_change"``，不另开文件。
  这样 ``nc.py ledger tail`` 一个入口就能看全账号变动，账号目录隔离天然继承。
- 记**差分**不记全量：一个状态文件可能很大（编队/探索地图），全量副本会让账本
  膨胀到没法用。每条记录只列增删改的 key 与裁剪后的 before/after 值。
- **无变化不记**：handler 每次请求都 save 一遍相同内容时不产生噪声。
- 单条记录有硬上限（变更条目数 + 单值长度 + 嵌套深度），超限明确标
  ``truncated``，绝不静默丢信息却不留痕。
- 账本写失败**绝不影响业务**：``ledger.write`` 已保证只告警不抛；本模块再用
  try/except 兜住差分计算本身的异常。
- 请求上下文（cmd/name）由 ``ledger.begin()`` 的 threading.local 提供，
  ``ledger.write`` 自动带上；无上下文时字段可缺，记录不能少。

## 诚实边界

- P1 起 ``write_json()`` 接管散点状态文件（expl_session / hero_skins /
  recharge / hero_stars / hero_potentials / pay_gift），同样写这一份账本。
  **刻意不接管**：player_state / sections 基线构建、profiles / config 元数据、
  save_manager 快照与 uplog、导出 zip、upkeys 全局密钥表、账号建档空壳 ——
  它们不是「账号请求态状态变动」（豁免清单见 ``检查脚本``）。
- ``LiveState`` 的资源三类仍走原有的 ``resource_item/resource_currency/stm``
  专用账本（含 req 夹取语义），不重复记一条 state_change。
"""
import json
import os
import tempfile

import ledger

KIND = "state_change"
MAX_CHANGES = 40          # 单条记录最多列多少个变更 key
MAX_ITEMS = 20            # 单个容器值最多保留多少项
MAX_DEPTH = 3             # 单个值最多递归几层
MAX_VALUE_CHARS = 240     # 标量字符串长度上限
_MISSING = object()
_RESERVED = frozenset(("kind", "ts", "cmd", "name", "domain", "reason",
                       "changes", "n_added", "n_removed", "n_changed",
                       "n_total", "truncated"))


def ledger_path(base_dir):
    """账本路径按调用时求值。

    纪律：派生路径禁存模块级常量（改 SAVES_ROOT / base_dir 时常量会漏写真实目录）。
    """
    return os.path.join(base_dir, "ledger.jsonl")


def default_write_dir():
    """默认账号的 write 目录（函数化求值，派生路径禁存模块级常量）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "state", "saves", "default", "write")


def ledger_path_for(state_path):
    """从状态文件路径推导**账号级**账本路径（P1 散点收敛用）。

    账号目录有两种历史布局，都要落到同一份 ``write/ledger.jsonl``：
      ``<acct>/write/<domain>.json``  -> ``<acct>/write/ledger.jsonl``
      ``<acct>/hero_skins.json``      -> ``<acct>/write/ledger.jsonl``
    第三种是「全局默认会话」（如 ``server/expl_session.json``，探索自测不传
    write_dir 时会命中）：它不在账号目录下，若照第二条会把账本写进**源码目录**
    ``server/write/``。这类路径统一归到 default 账号，避免运行时数据污染仓库。
    同样按调用时求值，不缓存、不存模块级常量。

    **但「不在 saves 下」不等于「全局文件」**：自检用 ``tempfile.mkdtemp()``
    建的工作目录同样不在 ``state/saves`` 下，一度被这条兜底错归到 default
    账号 —— 于是「完全隔离的自检」照样往真实账本里写（2026-11-19 实测：
    p4_selftest +6 行、exploration_flow +7 行，且并发跑门禁时会互相串档）。
    所以顺序是：**当前请求已注入账号目录（scope.live）时优先用它的账本**，
    只有拿不到 live（独立工具 / 无请求上下文）才回落到 default。
    """
    p = os.path.abspath(state_path)
    d = os.path.dirname(p)
    if os.path.basename(d) == "write":
        return os.path.join(d, "ledger.jsonl")
    if ("state" + os.sep + "saves") not in p:
        sc = ledger.current_scope()
        lv = getattr(sc, "live", None) if sc is not None else None
        lp = getattr(lv, "ledger_path", None) if lv is not None else None
        if lp:
            return lp
        # 无请求上下文（自检 seed、独立工具）：若数据本身就在系统临时目录，
        # 账本跟着数据走。否则「隔离的自检」依然会往 default 账号账本里写。
        if p.startswith(os.path.abspath(tempfile.gettempdir()) + os.sep):
            return os.path.join(d, "ledger.jsonl")
        return os.path.join(default_write_dir(), "ledger.jsonl")
    return os.path.join(d, "write", "ledger.jsonl")


def _read_json(path):
    """读旧值；文件不存在/损坏都当「首次建档」，绝不因审计读失败挡住写盘。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_json(path, data, domain, **extra):
    """散点状态文件的统一出口：读旧值 → 原子写 → 记差分，返回 bool。

    给「不经过 FeatureStore / LiveState」的独立状态机用（P1 收敛）。
    顺带把原来散点的非原子 ``open(w)`` + ``except: pass`` 静默失败
    统一成 tmp + os.replace + 明确告警，业务语义不变。

    审计在写盘成功之后，且 ``record()`` 自身有 try/except；此处再兜一层，
    保证「状态已生效绝不被审计拖垮」。

    P3：整段纳入 ``ledger.STATE_LOCK``（与 FeatureStore / LiveState / 账本共用），
    并在写盘前 ``note_file`` 登记字节快照，请求异常时由事务一起回滚。
    """
    with ledger.STATE_LOCK:
        before = _read_json(path)
        ledger.note_file(path)
        try:
            d = os.path.dirname(os.path.abspath(path))
            os.makedirs(d, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception as e:
            print("[!] state_journal 写盘失败 %s: %s" % (domain, e))
            return False
        try:
            record(ledger_path_for(path), domain, before, data, **extra)
        except Exception as e:
            print("[!] state_journal 记账失败 %s: %s" % (domain, e))
        return True


def _clip(v, depth=0):
    """把任意 JSON 值裁到可控大小，返回仍可序列化的值。"""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        if len(v) <= MAX_VALUE_CHARS:
            return v
        return v[:MAX_VALUE_CHARS] + "...(%d chars)" % len(v)
    if depth >= MAX_DEPTH:
        return "<depth limit>"
    if isinstance(v, (list, tuple)):
        out = [_clip(x, depth + 1) for x in list(v)[:MAX_ITEMS]]
        if len(v) > MAX_ITEMS:
            out.append("...(%d more)" % (len(v) - MAX_ITEMS))
        return out
    if isinstance(v, dict):
        out = {}
        for i, (k, x) in enumerate(v.items()):
            if i >= MAX_ITEMS:
                out["..."] = "%d more" % (len(v) - MAX_ITEMS)
                break
            out[str(k)] = _clip(x, depth + 1)
        return out
    # 非 JSON 原生类型（set / bytes / 自定义对象）退化成可读字符串
    try:
        s = json.dumps(v, ensure_ascii=False, default=str)
    except Exception:
        s = str(v)
    return s[:MAX_VALUE_CHARS]


def diff(before, after, max_changes=MAX_CHANGES):
    """计算状态差分；无变化返回 None。

    返回 ``{changes, n_added, n_removed, n_changed, n_total, truncated}``。
    ``changes`` 每项为 ``{key, op, before, after}``，op ∈ add/del/set；
    缺失一侧用 ``None`` 表示（由 op 区分，不与真实的 null 值混淆）。
    """
    b = {} if before is None else before
    a = {} if after is None else after
    changes = []
    n_added = n_removed = n_changed = 0
    if isinstance(b, dict) and isinstance(a, dict):
        bn = {str(k): v for k, v in b.items()}
        an = {str(k): v for k, v in a.items()}
        keys = sorted(set(bn) | set(an))
        for k in keys:
            bv = bn.get(k, _MISSING)
            av = an.get(k, _MISSING)
            if bv is _MISSING:
                op, n_added = "add", n_added + 1
            elif av is _MISSING:
                op, n_removed = "del", n_removed + 1
            elif bv == av:
                continue
            else:
                op, n_changed = "set", n_changed + 1
            changes.append({
                "key": k,
                "op": op,
                "before": None if bv is _MISSING else _clip(bv),
                "after": None if av is _MISSING else _clip(av),
            })
    elif b == a:
        return None
    else:
        n_changed = 1
        changes.append({"key": "", "op": "set",
                        "before": _clip(b), "after": _clip(a)})
    if not changes:
        return None
    total = len(changes)
    truncated = total > max_changes
    return {
        "changes": changes[:max_changes],
        "n_added": n_added,
        "n_removed": n_removed,
        "n_changed": n_changed,
        "n_total": total,
        "truncated": truncated,
    }


def record(path, domain, before, after, reason_hint="state_change", **extra):
    """记一笔状态差分到 ``path``；无变化/异常都安静跳过，返回 rec 或 None。

    ``reason_hint`` 只在没有请求上下文时作为 reason 兜底（有上下文时仍按
    ``ledger.begin()`` 登记的命令名推导，保证能关联到具体 CS）。
    ``extra`` 可带 ``scope``（子域）、``initial``（首次建档）等业务标签；
    保留字段名会被过滤，避免覆盖 ``ts/cmd/kind`` 这些账本自身字段。
    """
    try:
        d = diff(before, after)
        if d is None:
            return None
        fields = dict(d)
        fields["domain"] = str(domain)
        fields["reason"] = ledger.reason_from_ctx(reason_hint)
        for k, v in extra.items():
            if k not in _RESERVED and v is not None:
                fields[k] = v
        return ledger.write(path, KIND, **fields)
    except Exception as e:      # 审计绝不能反过来打断业务
        print("[!] state_journal 记账失败 %s: %s" % (domain, e))
        return None


# ---------------------------------------------------------------- 单源检查（2026-11-19）
def active_account_id():
    """当前激活账号 id：`config.active_account` > 注册表 active > ``default``。

    与 `nc_server.py` 的启动优先级保持一致（``--account`` 由调用方处理，这里不读 argv）。
    函数化求值，不缓存 —— 热切换账号后无需重启即可生效。
    """
    import json
    root = os.path.dirname(os.path.abspath(__file__))
    try:
        cfg = json.load(open(os.path.join(root, "config.json"), encoding="utf-8"))
        aid = (cfg.get("active_account") or "").strip()
        if aid:
            return aid
    except Exception:
        pass
    try:
        reg = json.load(open(os.path.join(root, "state", "accounts.json"),
                             encoding="utf-8"))
        aid = (reg.get("active") or "").strip()
        if aid:
            return aid
    except Exception:
        pass
    return "default"


def write_dir_of(account_id):
    """某账号的 write 目录（不创建）。"""
    root = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(root, "state", "saves", account_id, "write")


def check_single_source():
    """数据单源检查，返回 [(level, text)]。

    查三类「同一语义两份真值」：
      1. ``server/state/write/`` —— 单租户时代的全局目录。任何非空内容都说明
         还有代码/工具在往里写，必须查清是哪个（否则账本永远劈成两份）。
      2. ``resource.json`` 的 ``currency`` 非空 —— 客户端**完全不读**这个字段
         （PlayerDataCenter 只有 GetItemCount，货币按 itemId 走背包），
         非空只会让排障时误以为「货币存在这里」。
      3. 激活账号不是 default，但 default 目录的账本出现了更新的记录
         —— 说明有工具没注入 write_base，静默写到了另一份。
         （判账本条目而不是 mtime：mtime 会被归档/拷贝刷出永久假警。）
    """
    import json
    root = os.path.dirname(os.path.abspath(__file__))
    out = []
    legacy = os.path.join(root, "state", "write")
    if os.path.isdir(legacy):
        files = [f for f in os.listdir(legacy)
                 if f.endswith(".json") or f.endswith(".jsonl")]
        if files:
            out.append(("warn", "遗留全局目录仍在: state/write/ (%d 个文件: %s) —— "
                                "单租户遗留，运行时不该再写；确认后归档"
                                % (len(files), ", ".join(sorted(files)[:5]))))

    active = active_account_id()
    saves = os.path.join(root, "state", "saves")
    if os.path.isdir(saves):
        for acc in sorted(os.listdir(saves)):
            rp = os.path.join(saves, acc, "write", "resource.json")
            if not os.path.exists(rp):
                continue
            try:
                d = json.load(open(rp, encoding="utf-8"))
            except Exception:
                continue
            cur = d.get("currency") if isinstance(d, dict) else None
            if isinstance(cur, dict) and cur:
                out.append(("info", "账号 %s 的 resource.currency 非空（%d 项）—— "
                                    "客户端不读该字段，货币一律按 itemId 存背包"
                                    % (acc, len(cur))))

    if active != "default":
        # 用「账本有没有新条目」判，不用 mtime。
        # mtime 会被一次归档/拷贝/编辑器保存刷成「比激活账号新」，造出永久假警；
        # 账本条目是**写入的证据**，只有真的有人往这个目录写过数才会出现。
        # 判据：default 账本存在，且其最新 ts 不早于激活账号的最新 ts。
        act_ts = _ledger_last_ts(os.path.join(write_dir_of(active), "ledger.jsonl"))
        def_ts = _ledger_last_ts(os.path.join(write_dir_of("default"), "ledger.jsonl"))
        if def_ts and def_ts >= (act_ts or 0):
            out.append(("warn", "default 账号账本有比激活账号(%s)更新的记录（ts %s >= %s）—— "
                                "说明有人没注入 write_base 就往默认账号写了。"
                                "LiveState 已改为硬失败，若仍出现查 NC_ALLOW_DEFAULT_WRITE"
                                % (active, def_ts, act_ts)))
    return out


def _ledger_last_ts(path):
    """账本最后一行的 ts（只读文件尾部，不整文件解析）。取不到返回 0。"""
    import json
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            back = min(size, 8192)
            f.seek(size - back)
            tail = f.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return int(json.loads(line).get("ts") or 0)
            except Exception:
                continue
    except Exception:
        pass
    return 0

