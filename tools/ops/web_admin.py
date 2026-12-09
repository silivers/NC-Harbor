#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云图计划 · 离线服务端 Web 管理面板（后端 v2）
============================================
零第三方依赖（仅用标准库 http.server / threading）。

设计目标：
  - 接管 config.json 里的「真旋钮」（全解锁分类 / 数值 / 支付绕过 / 服务端功能）
  - 一键预设、一键显示层注入（frida 进程级）、存档管理、重启离线栈
  - 可观测性：聚合 errors / warnings + 事件日志环形缓冲（/api/logs）
  - 可扩展性：路由注册表 ROUTES + 前端声明式卡片 schema

启动：
  python web_admin.py                  # 默认仅本机监听 127.0.0.1:8090
  python web_admin.py --port 8090
  python web_admin.py --host 0.0.0.0   # 仅当你确实要从局域网其它设备访问时

注意：
  - 本地单人服默认只监听 127.0.0.1（仅本机可访问），不暴露到外网。
  - 浏览器请用 http://localhost:8090 或 http://127.0.0.1:8090 打开。
  - 配置在 stub 启动时读取；修改后点「重启离线服务」使其生效。
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import os
import sys
import re
import json
import time
import socket
import subprocess
import threading
import functools
import base64
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
ROOT = os.path.dirname(HERE)                      # revive-toolkit
CFG_FILE = os.path.join(HERE, "config.json")
UNLOCK_DATA = os.path.join(HERE, "unlock_data.json")
STATE_DIR = os.path.join(HERE, "state")
START_OFFLINE = os.path.join(ROOT, "gateway", "start_offline.py")
INJECT_SCRIPT = os.path.join(ROOT, "gateway", "inject_display.py")
HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_admin.html")

# 短命子进程（跑 nc.py 子命令、解析解释器）不弹控制台窗口（2026-11-21 cmd 弹窗收口）。
# 常驻三服/patchd 仍由 start_offline 用 DETACHED_PROCESS 起 —— 两件事正交。
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# ---- 多账号本地存档（复用 account_store，见 account_store.py）----
sys.path.insert(0, HERE)
import account_store as ac_store          # noqa: E402
import account_preset as AP               # noqa: E402  账号建档两个固定动作（fresh 新号 / full 全解锁，不碰全局 config）
import traffic_logger as tlog             # noqa: E402  统一流量/协议/错误日志
import ops_link                           # noqa: E402  离线链路运维（设备转发 + PC 三服）
import net_switch                         # noqa: E402  ⭐ 一键网络切换（离线 ↔ 官服）

BACKUPS_DIR = os.path.join(ac_store.SAVES_ROOT, "backups")

APP_VERSION = "2.0"

# 一键切换后台任务（同一时间只允许一个；前端轮询 /api/net/switch/job 取进度）。
# 切换全程含起三服/DNAT/冷启游戏/打补丁，最坏可超过 10 分钟；同步等会令
# 前端一直转圈（用户体感「一键切换没用」的真根因），故改后台任务模式。
_NET_JOB = {"running": False, "started": 0.0, "target": None, "result": None}
_NET_JOB_LOCK = threading.Lock()


# ============================================================
# 事件日志（统一走 traffic_logger：落盘 state/logs/traffic.jsonl + 内存环）
# ============================================================
_LOGS = []           # 兼容旧字段（保留，便于本进程快速查）
_LOG_LOCK = threading.Lock()


def log_event(level, msg, **kw):
    """level: info | warn | error —— 同时写入统一日志（source=web）。"""
    rec = {"t": time.time(), "level": level, "msg": msg, "source": "web"}
    if kw:
        rec["fields"] = kw
    with _LOG_LOCK:
        _LOGS.append(rec)
        if len(_LOGS) > 500:
            _LOGS.pop(0)
    try:
        tlog.log(level, "web", msg, **kw)
    except Exception:
        pass


def _net_switch_worker(fn, opts, target):
    """一键切换后台线程：执行 → 落 _NET_JOB.result → 写统一日志。"""
    try:
        r = fn(opts)
    except Exception as e:
        r = {"ok": False, "target": target, "detail": "切换异常: %s" % e,
             "steps": [], "warnings": []}
    with _NET_JOB_LOCK:
        _NET_JOB["running"] = False
        _NET_JOB["result"] = r
    log_event("info" if r.get("ok") else "error",
              "一键网络切换: " + str(r.get("detail")),
              target=r.get("target"), steps=r.get("steps"),
              warnings=r.get("warnings"))


def get_logs(limit=200, since=0.0, level=None, source=None, keyword=None,
             tail=True):
    """读统一日志（traffic_logger）。

    tail=True 强制以文件为真相源：web_admin 与 nc_server 是两个进程，
    本进程内存环里只有 web 自己的事件，若优先读环会永远看不到 tcp 流量
    （历史上这正是「日志残缺」的根因之一）。
    """
    try:
        return tlog.read_logs(limit=limit, since=since, level=level,
                              source=source, keyword=keyword, tail=tail)
    except Exception:
        with _LOG_LOCK:
            items = [x for x in _LOGS if x["t"] > since]
        return items[-limit:]


# ============================================================
# 显示层注入：长任务（等游戏进程 + frida），后台线程跑，前端轮询
# ============================================================
_inject_jobs = {}
_inject_lock = threading.Lock()
_inject_counter = [0]


def _run_inject_job(job_id, wait_game):
    log_event("info", "显示层注入任务启动", job=job_id, wait_game=wait_game)
    try:
        py = _resolve_py()
        proc = subprocess.Popen(
            [py, INJECT_SCRIPT, "--json", "--wait", str(wait_game)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            cwd=os.path.dirname(INJECT_SCRIPT), env=os.environ.copy(),
            creationflags=NO_WIN,
        )
    except Exception as e:
        with _inject_lock:
            _inject_jobs[job_id].update(
                {"done": True, "ok": False,
                 "log": "启动注入脚本失败: %r" % e,
                 "result": {"ok": False, "stage": "spawn", "message": str(e)}})
        log_event("error", "注入脚本启动失败", job=job_id, error=str(e))
        return
    lines = []
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            lines.append(line)
            with _inject_lock:
                _inject_jobs[job_id]["log"] = "\n".join(lines)
        rc = proc.wait()
    except Exception as e:
        with _inject_lock:
            _inject_jobs[job_id].update(
                {"done": True, "ok": False,
                 "log": "\n".join(lines) + "\n[!!] 读取输出异常: %r" % e,
                 "result": {"ok": False, "stage": "read", "message": str(e)}})
        log_event("error", "注入输出读取异常", job=job_id, error=str(e))
        return
    ok = (rc == 0)
    result = None
    for line in reversed(lines):
        s = line.strip()
        if s.startswith("{"):
            try:
                result = json.loads(s)
                ok = bool(result.get("ok"))
            except Exception:
                pass
            break
    with _inject_lock:
        _inject_jobs[job_id].update(
            {"done": True, "ok": ok, "log": "\n".join(lines), "result": result})
    log_event("info" if ok else "error",
              "显示层注入完成", job=job_id, ok=ok,
              message=(result or {}).get("message") if result else None)


def _start_inject_job(wait_game):
    with _inject_lock:
        _inject_counter[0] += 1
        job_id = "inj%d" % _inject_counter[0]
        _inject_jobs[job_id] = {"done": False, "ok": False,
                                "log": "正在启动显示层注入...\n", "result": None}
    t = threading.Thread(target=_run_inject_job, args=(job_id, wait_game),
                         daemon=True)
    t.start()
    return job_id


def _inject_status(job_id):
    with _inject_lock:
        j = _inject_jobs.get(job_id)
        return dict(j) if j else None


DEFAULT_POST_PUSH = {
    "30253": [30012], "30260": [30012], "30257": [30012], "30361": [30012],
    "30441": [30012], "30445": [30012], "33500": [30012], "33605": [30012],
    "33607": [30012], "34500": [30012], "33610": [30012], "35421": [30012],
    "30813": [30012], "10104": [30012],
}

# ---- 允许 Web 面板写入的 config 字段（其余一律保留不动）----
ALLOWED = {
    "unlock.inject": bool,
    "unlock.all_heroes": bool, "unlock.all_skins": bool,
    "unlock.all_story": bool, "unlock.all_functions": bool,
    "unlock.all_chapters": bool, "unlock.activity_mode": str,
    # 通用开放域框架（open_scope.py）：面板可直接切「开放所有卡池 / 所有活动」。
    # include/exclude 是数组，面板暂不提供编辑，改 config.json 即可。
    "unlock.open.lottery.mode": str, "unlock.open.activity.mode": str,
    "unlock.open.lottery.safety": bool, "unlock.open.activity.safety": bool,
    # 永久开放 / 探索>活动 显示判据 + 通用活动占位奖励开关。
    # danger_cats 是数组，与 include/exclude 一样暂不在面板编辑（改 config.json）。
    "unlock.open.activity.permanent_open": bool,
    "unlock.open.activity.generic_reward.enabled": bool,
    "unlock.hero_level": int, "unlock.hero_star": int,
    "unlock.hero_potential": int, "unlock.resource_amount": int,
    # 战令单显：0=全量（旧行为）；>0=只显示该 id，任务/进度/奖励同步切换。
    "unlock.battlepass_active_id": int,
    "post_push_enabled": bool,        # 虚拟键：决定是否把 post_push 置空
    "state_first": bool, "auto_reply_unknown": bool,
    "player.name": str, "player.version": str,
}


def _load_cfg():
    try:
        with open(CFG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        log_event("error", "配置文件不存在", path=CFG_FILE)
        return {"_error": "config.json 不存在: " + CFG_FILE}
    except Exception as e:
        log_event("error", "配置文件解析失败", path=CFG_FILE, error=str(e))
        return {"_error": str(e)}


def _save_cfg(cfg):
    tmp = CFG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_FILE)


def _set_path(d, path, val):
    parts = path.split(".")
    cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
        if not isinstance(cur, dict):
            return False
    cur[parts[-1]] = val
    return True


def _unlock_counts():
    if not os.path.exists(UNLOCK_DATA):
        return {"_error": "unlock_data.json 不存在"}
    try:
        d = json.load(open(UNLOCK_DATA, "r", encoding="utf-8"))
        return {
            "heroes": len(d.get("hero_ids", []) or []),
            "skins": sum(len(v) for v in (d.get("skin_by_hero", {}) or {}).values()),
            "story": (len(d.get("avg_ids", []) or []) +
                      len(d.get("avg_group_ids", []) or [])),
            "functions": len(d.get("function_ids", []) or []),
            "chapters": len(d.get("chapter_ids", []) or []),
            "activities": len(d.get("activity_ids", []) or []),
            "lottery_pools": len(d.get("lottery_pool_ids", []) or []),
        }
    except Exception as e:
        return {"_error": str(e)}


def _probe(host, port, timeout=1.0):
    """返回 {ok, reason}，把「为什么连不上」讲清楚。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return {"ok": True, "reason": "连接成功"}
    except ConnectionRefusedError:
        return {"ok": False, "reason": "连接被拒绝（服务未启动或被占用）"}
    except socket.timeout:
        return {"ok": False, "reason": "连接超时（端口无响应）"}
    except OSError as e:
        return {"ok": False, "reason": str(e)}
    finally:
        s.close()


def _active_account_id():
    cfg = _load_cfg()
    if isinstance(cfg, dict) and "_error" not in cfg:
        return cfg.get("active_account") or ac_store.DEFAULT_ID
    return ac_store.DEFAULT_ID


def _account_files(account_id):
    """列出某账号目录下的全部文件（含子目录相对路径），供面板展示/重置。"""
    out = []
    ap = ac_store.AccountPaths(account_id)
    if not ap.exists():
        return out
    try:
        for base, _, files in os.walk(ap.root):
            for fn in files:
                fp = os.path.join(base, fn)
                rel = os.path.relpath(fp, ap.root)
                st = os.stat(fp)
                out.append({"name": rel, "size": st.st_size,
                            "mtime": int(st.st_mtime)})
        out.sort(key=lambda x: x["name"])
    except Exception as e:
        log_event("warn", "读取账号目录失败", account=account_id, error=str(e))
    return out


def _saves():
    """当前激活账号目录下的全部存档文件（兼容多账号布局）。"""
    return _account_files(_active_account_id())


def _apply_config(patch):
    """把 Web 下发的 patch 合并进 config.json（只动 ALLOWED 字段）。"""
    cfg = _load_cfg()
    if "_error" in cfg:
        return False, cfg["_error"]
    changed = []
    post_push_enabled = patch.pop("post_push_enabled", None)
    for path, val in patch.items():
        if path not in ALLOWED:
            continue
        t = ALLOWED[path]
        try:
            if t is bool:
                v = bool(val)
            elif t is int:
                v = int(val)
            else:
                v = str(val)
        except Exception:
            continue
        # 开放域 mode 只允许四个取值，避免面板写坏 config 后无声回落到默认语义。
        if path.startswith("unlock.open.") and path.endswith(".mode") \
                and v not in ("none", "whitelist", "visible", "all"):
            continue
        if _set_path(cfg, path, v):
            changed.append(path)
    if post_push_enabled is not None:
        if bool(post_push_enabled):
            cfg["post_push"] = json.loads(json.dumps(DEFAULT_POST_PUSH))
            changed.append("post_push(开)")
        else:
            cfg["post_push"] = {}
            changed.append("post_push(关)")
    _save_cfg(cfg)
    if changed:
        log_event("info", "配置已保存", changed=changed)
    return True, changed


def _apply_preset(name):
    presets = {
        "full": {  # 完全体
            "unlock.inject": True, "unlock.all_heroes": True,
            "unlock.all_skins": True, "unlock.all_story": True,
            "unlock.all_functions": True, "unlock.all_chapters": True,
            "state_first": True, "auto_reply_unknown": True,
            "post_push_enabled": True,
        },
        "clean": {  # 纯净模式（尽量贴近原版：不注入、不绕过）
            "unlock.inject": False,
            "state_first": True, "auto_reply_unknown": True,
            "post_push_enabled": False,
        },
        "payonly": {  # 仅支付绕过（内容不动）
            "unlock.inject": False,
            "post_push_enabled": True,
        },
    }
    if name not in presets:
        return False, "未知预设"
    ok, detail = _apply_config(dict(presets[name]))
    if ok:
        log_event("info", "已应用预设", preset=name)
    return ok, detail


_PY_CACHE = None


def _resolve_py():
    """统一解析运行离线栈的 Python：优先复用 start_offline.best_python()，
    确保无论本面板被哪个解释器（venv / 系统 / 托管）启动，拉起 DNS+网关+stub
    与显示层注入时都用「装好 protobuf+frida 的系统 Python」，避免第一次误用
    启动面板自身的 venv（无 frida）导致缺依赖。失败时回退 sys.executable。
    返回的若是 py/python 别名，会进一步解析为真实绝对路径，便于日志展示与稳定调用。"""
    global _PY_CACHE
    if _PY_CACHE:
        return _PY_CACHE
    py = sys.executable
    try:
        if os.path.exists(START_OFFLINE):
            sys.path.insert(0, os.path.dirname(START_OFFLINE))
            import importlib, shutil
            so = importlib.import_module("start_offline")
            py = so.best_python()
        # 把 "py" / "python" 等别名解析为实际解释器绝对路径
        if py and not os.path.isabs(py):
            resolved = shutil.which(py)
            if resolved:
                try:
                    out = subprocess.run([resolved, "-c", "import sys;print(sys.executable)"],
                                         capture_output=True, text=True, timeout=15,
                                         creationflags=NO_WIN)
                    if out.returncode == 0 and out.stdout.strip():
                        py = out.stdout.strip()
                    else:
                        py = resolved
                except Exception:
                    py = resolved
    except Exception as e:
        log_event("warn", "解析系统 Python 失败，回退 sys.executable",
                  error=str(e))
    _PY_CACHE = py
    return py


def _restart_stack():
    if not os.path.exists(START_OFFLINE):
        log_event("error", "重启失败：未找到 start_offline.py",
                  path=START_OFFLINE)
        return False, "未找到 gateway/start_offline.py"
    py = _resolve_py()
    try:
        creationflags = 0
        if sys.platform.startswith("win"):
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | \
                            getattr(subprocess, "DETACHED_PROCESS", 0)
        # 关键修复：必须用 restart 命令（先 taskkill 已监听端口再起），
        # 否则 start 对已在跑的 stub 直接 [skip]，改完 config 重启等于没重启。
        subprocess.Popen([py, START_OFFLINE, "restart"],
                         cwd=ROOT, creationflags=creationflags,
                         env=os.environ.copy())
        log_event("info", "已下发重启指令（restart：DNS+网关+stub 先停后起）",
                  python=py)
        return True, ("已下发重启指令（restart：先停后起，加载新 config），Python=%s"
                      % py)
    except Exception as e:
        log_event("error", "重启指令下发失败", error=str(e))
        return False, str(e)


# ============================================================
# 关于「三服自动看护」：本文件**故意不提供**。
# ------------------------------------------------------------
# 2026-11-13 结论：三服消失的根因是 start_services 把 DETACHED_PROCESS 改成了
# CREATE_NO_WINDOW（只隐藏窗口、不脱离父进程组，父退出即被 Job 连坐）。修回
# DETACHED_PROCESS 之后问题就没了，而当时补上去的「看护」反而引出两个新问题：
#   1) 每 15s 对业务端口做 TCP connect 探活，在 stub/gateway 日志里留下「连上
#      即断、rx=0B」的假连接，把「日志有上行流量＝客户端真连上了」这条唯一
#      可靠的离线判据污染成噪声（实测日志被 127.0.0.1 随机端口刷满）；
#   2) 探活结果一旦误判（如 netstat 按 UTF-8 解码 GBK 失败返回空集），就会把
#      正在跑的三服按 15s 一轮反复重启 —— 兜底自己成了故障源。
# master 分支从来没有看护，也从来没出过这个病。正确做法是「不改脱离语义」，
# 由 tools/selftest/selftest_serve_watchdog.py 的静态断言锁死，而不是在运行时
# 再补一层。服务真挂了：用面板的「重启三服」（_restart_stack）或重开面板。
# ============================================================


# ============================================================
# 路由注册表（可扩展性：新增端点只需在此登记 + 加 _h_* 方法）
# ============================================================
ROUTES = {}


def route(method, path):
    def deco(fn):
        ROUTES[(method, path)] = fn
        return fn
    return deco


class Handler(BaseHTTPRequestHandler):
    server_version = "NC-WebAdmin/%s" % APP_VERSION

    # ---------- 工具 ----------
    def _json(self, obj, code=200):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            # 客户端在回写中途断开（切换页面/取消请求/网络抖动），属正常，静默忽略
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:
            return {"_bad": str(e)}

    # ---------- 分发 ----------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._h_index()
        handler = ROUTES.get((method, u.path))
        if handler is not None:
            return handler(self, u)
        if u.path == "/api/inject/status":
            return self._h_inject_status(u)
        self._json({"error": "not found", "path": u.path}, 404)

    # ---------- 页面 ----------
    def _h_index(self):
        if os.path.exists(HTML_FILE):
            with open(HTML_FILE, "r", encoding="utf-8") as f:
                html = f.read()
        else:
            html = ("<!doctype html><meta charset=utf-8>"
                    "<h1>云图计划 管理面板</h1>"
                    "<p>未找到 web_admin.html，请将其放在与 web_admin.py 同目录。</p>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html.encode("utf-8"))))
        # HTML 也禁缓存：面板改版后浏览器拿到的一定是新页面
        # （此前曾因缓存把已删除的「配置」页继续显示给用户）。
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(html.encode("utf-8"))
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            # 客户端断开，静默忽略
            pass

    # ---------- 状态聚合（含 errors / warnings）----------
    @route("GET", "/api/status")
    def _h_status(self, u):
        errors, warnings = [], []
        cfg = _load_cfg()
        if isinstance(cfg, dict) and "_error" in cfg:
            errors.append("配置读取失败：" + cfg["_error"])
            cfg = {}
        counts = _unlock_counts()
        if isinstance(counts, dict) and "_error" in counts:
            warnings.append("解锁数据读取失败：" + counts["_error"])
            counts = {}
        if not os.path.exists(UNLOCK_DATA):
            warnings.append("解锁数据源 unlock_data.json 不存在，计数将显示 0")
        if not os.path.isdir(STATE_DIR):
            warnings.append("存档目录 state/ 不存在")
        pp = cfg.get("post_push") or {}
        self._json({
            "version": APP_VERSION,
            "errors": errors,
            "warnings": warnings,
            "config": {
                "unlock": cfg.get("unlock", {}),
                "post_push_enabled": bool(pp),
                "post_push_count": len(pp),
                "state_first": cfg.get("state_first", True),
                "auto_reply_unknown": cfg.get("auto_reply_unknown", True),
                "player": cfg.get("player", {}),
            },
            "unlock_counts": counts,
            "status": {
                "stub_17001": _probe("127.0.0.1", 17001),
                "http_8080": _probe("127.0.0.1", 8080),
            },
            "saves": _saves(),
        })

    @route("GET", "/api/config")
    def _h_config_get(self, u):
        cfg = _load_cfg()
        if "_error" in cfg:
            self._json({"error": cfg["_error"]}, 500)
            return
        counts = _unlock_counts()
        pp = cfg.get("post_push") or {}
        self._json({
            "unlock": cfg.get("unlock", {}),
            "post_push_enabled": bool(pp),
            "post_push_count": len(pp),
            "state_first": cfg.get("state_first", True),
            "auto_reply_unknown": cfg.get("auto_reply_unknown", True),
            "player": cfg.get("player", {}),
            "unlock_counts": counts if "_error" not in counts else {},
        })

    @route("POST", "/api/config")
    def _h_config_post(self, u):
        data = self._read_body()
        if "_bad" in data:
            self._json({"error": "请求体解析失败: " + data["_bad"]}, 400)
            return
        ok, detail = _apply_config(data)
        if not ok:
            self._json({"ok": False, "detail": detail, "error": detail}, 400)
            return
        self._json({"ok": True, "detail": detail})

    @route("POST", "/api/preset")
    def _h_preset(self, u):
        data = self._read_body()
        if "_bad" in data:
            self._json({"error": "请求体解析失败: " + data["_bad"]}, 400)
            return
        ok, detail = _apply_preset(data.get("preset"))
        self._json({"ok": ok, "detail": detail})

    @route("POST", "/api/restart")
    def _h_restart(self, u):
        ok, detail = _restart_stack()
        self._json({"ok": ok, "detail": detail})

    # ------------------------------------------------ 离线链路运维
    @route("GET", "/api/net/switch")
    def _h_net_switch_status(self, u):
        """一键切换：当前网络模式体检（以设备事实为准，不信 state.json）。"""
        try:
            self._json(net_switch.probe())
        except Exception as e:
            log_event("error", "网络模式探测失败", error=str(e))
            self._json({"ok": False, "detail": "网络模式探测失败: %s" % e}, 500)

    @route("POST", "/api/net/switch")
    def _h_net_switch(self, u):
        """一键切换（异步任务）：立即返回，进度轮询 GET /api/net/switch/job。

        target = toggle(默认) / offline / official。toggle 按设备实际模式
        自动选方向，把 L3 全清单 + 官服 DNS resolver 修复 + 离线三服/
        DNAT/CA/Lua 补丁收敛成一次点击（见 RUNBOOK 11 章）。
        """
        from types import SimpleNamespace
        data = self._read_body()
        if "_bad" in data:
            self._json({"ok": False, "detail": "请求体解析失败"}, 400)
            return
        with _NET_JOB_LOCK:
            if _NET_JOB["running"]:
                self._json({"ok": False, "running": True,
                            "detail": "已有切换任务进行中（%s，已 %d 秒）"
                                      % (_NET_JOB["target"],
                                         int(time.time() - _NET_JOB["started"]))},
                           409)
                return
        # 兼容旧前端：mode 是 target 的别名（此前前端发 mode、后端只认
        # target，导致「切到离线/官服」实际永远走 toggle —— 一键切换失效根因）。
        target = str(data.get("target") or data.get("mode") or "toggle")
        if target not in ("toggle", "offline", "official"):
            self._json({"ok": False, "detail": "未知 target: " + target}, 400)
            return
        servers = [x.strip() for x in str(
            data.get("dns_servers") or ",".join(net_switch.PUBLIC_DNS)
        ).split(",") if x.strip()]
        opts = SimpleNamespace(
            dns_servers=servers or net_switch.PUBLIC_DNS,
            # 一键 = 全程收敛：默认冷启动游戏（否则补丁环节会干等一个永远
            # 不会启动的游戏进程，用户盯转圈数分钟后换来"补丁未生效"）。
            relaunch_game=bool(data.get("relaunch_game", True)),
            patch=bool(data.get("patch", True)),
            no_device=bool(data.get("no_device", False)),
            wait=int(data.get("wait", 120)), json=False)
        fn = {"offline": net_switch.switch_offline,
              "official": net_switch.switch_official,
              "toggle": net_switch.switch_toggle}[target]
        with _NET_JOB_LOCK:
            _NET_JOB.update(running=True, started=time.time(),
                            target=target, result=None)
        threading.Thread(target=_net_switch_worker, args=(fn, opts, target),
                         daemon=True).start()
        self._json({"ok": True, "async": True, "target": target,
                    "detail": "切换任务已启动（冷启游戏+补丁约 1~4 分钟），"
                              "用 GET /api/net/switch/job 查询进度"})

    @route("GET", "/api/net/switch/job")
    def _h_net_switch_job(self, u):
        """一键切换后台任务进度：running/elapsed + 完成后的完整 result。"""
        with _NET_JOB_LOCK:
            running = _NET_JOB["running"]
            started = _NET_JOB["started"]
            target = _NET_JOB["target"]
            result = _NET_JOB["result"]
        self._json({
            "running": running, "target": target,
            "elapsed": int(time.time() - started) if running else None,
            "result": result})

    @route("GET", "/api/ops/link")
    def _h_ops_link_status(self, u):
        """离线链路状态：设备转发 + PC 三服 + 游戏进程。"""
        try:
            self._json(ops_link.link_status())
        except Exception as e:
            log_event("error", "链路状态探测失败", error=str(e))
            self._json({"ok": False, "detail": "链路状态探测失败: %s" % e}, 500)

    @route("POST", "/api/ops/link")
    def _h_ops_link_reconnect(self, u):
        """一键重连：重配设备转发（iptables DNAT）+ 重启 PC 三服。

        模拟器每次重启 iptables 规则都会被清空（LDPlayer 不做持久化），
        会话结束也会带走三服进程 —— 这一个按钮把两件事一起做掉。
        """
        data = self._read_body()
        if "_bad" in data:
            self._json({"ok": False, "detail": "请求体解析失败"}, 400)
            return
        try:
            mode = data.get("mode", "offline")
            if mode == "official":
                r = ops_link.link_to_official()
            else:
                r = ops_link.link_reconnect(
                    gw_port=data.get("gw_port"),
                    stub_port=data.get("stub_port"),
                    dns_port=data.get("dns_port"),
                    stop_old=bool(data.get("stop_old", True)),
                    restart_device=bool(data.get("restart_device", True)))
        except Exception as e:
            log_event("error", "链路重连失败", error=str(e))
            self._json({"ok": False, "detail": "链路重连失败: %s" % e}, 500)
            return
        log_event("info" if r.get("ok") else "error",
                  "离线链路重连: " + str(r.get("detail")),
                  ports=r.get("ports"), steps=r.get("steps"))
        self._json(r)

    @route("POST", "/api/saves/reset")
    def _h_saves_reset(self, u):
        data = self._read_body()
        if "_bad" in data:
            self._json({"ok": False, "detail": "请求体解析失败"}, 400)
            return
        name = data.get("name", "")
        if not name or name.startswith("/") or "\\" in name or ".." in name:
            self._json({"ok": False, "detail": "非法路径"})
            return
        # 优先删激活账号目录内的相对文件；兼容旧版 state/ 下的根文件
        ap = ac_store.AccountPaths(_active_account_id())
        p = os.path.normpath(os.path.join(ap.root, name))
        ok = False
        detail = ""
        try:
            if p.startswith(ap.root) and os.path.exists(p) and os.path.isfile(p):
                os.remove(p)
                ok, detail = True, "已删除 " + name
                log_event("warn", "已重置存档文件", account=ap.id, name=name)
            elif os.path.isfile(os.path.join(STATE_DIR, name)):
                os.remove(os.path.join(STATE_DIR, name))
                ok, detail = True, "已删除（旧版布局）" + name
                log_event("warn", "已重置旧版存档文件", name=name)
            else:
                self._json({"ok": False, "detail": "文件不存在: " + name})
                return
        except Exception as e:
            log_event("error", "重置存档失败", name=name, error=str(e))
            self._json({"ok": False, "detail": str(e)})
            return
        self._json({"ok": ok, "detail": detail})

    # ============================================================
    # 多账号本地存档管理
    # ============================================================
    @route("GET", "/api/saves")
    def _h_accounts(self, u):
        reg = ac_store.ProfileRegistry()
        ac_store.AccountStore.ensure_default(reg)
        active_id = _active_account_id()
        profiles = []
        for p in reg.list_profiles():
            ap = ac_store.AccountPaths(p["id"])
            s = ap.summary(name=p.get("name", ""),
                           created_at=p.get("created_at", ""),
                           last_played=p.get("last_played", ""))
            s["active"] = (p["id"] == active_id)
            profiles.append(s)
        self._json({
            "profiles": profiles,
            "active_id": active_id,
            "active_files": _account_files(active_id),
            "backups_dir": BACKUPS_DIR,
        })

    @route("POST", "/api/saves/create")
    def _h_account_create(self, u):
        """新建用户：固定建真·新号开局（2026-11-25 取消模板选择）。

        账号建好后可在「功能」页调整角色数量/资源，故建号阶段不收 preset/params。
        """
        data = self._read_body()
        if "_bad" in data:
            self._json({"ok": False, "error": "请求体解析失败: " + data["_bad"]}, 400)
            return
        name = (data.get("name") or "").strip()
        reg = ac_store.ProfileRegistry()
        prof = reg.create(name or None)
        ap = ac_store.AccountPaths(prof["id"])
        ap.ensure()
        # 路线 B：先把新号底子裁进 sections.json（落盘即新号，不再靠运行时裁剪）。
        # seed 成功就不再复制老号模板；fail-open（无模板源/真值缺失）回退普通复制，
        # 由 10005 patch 层兜底裁剪，绝不落空壳。
        try:
            import account_progress as _apm
            seeded, seed_detail = AP.seed_fresh_sections(ap, truth=_apm.fresh_truth())
        except Exception as e:
            seeded, seed_detail = False, str(e)
            log_event("warn", "新号 sections 落盘裁剪失败（回退模板）",
                      id=prof["id"], error=str(e))
        if not seeded:
            try:
                ac_store._seed_template(ap)   # 回退：复用共享基线 sections
            except Exception as e:
                log_event("warn", "新账号模板播种失败（将空起步）", id=prof["id"], error=str(e))
        # 建真·新号：fresh 开关 + 新号背包真值，写进本账号 write/，不碰全局 config。
        try:
            ok, detail = AP.build_fresh(ap.write_dir)
            if not ok:
                log_event("error", "真·新号建档失败", id=prof["id"], detail=str(detail))
                self._json({"ok": False, "error": "真·新号建档失败: %s" % detail}, 500)
                return
        except Exception as e:
            log_event("error", "真·新号建档异常", id=prof["id"], error=str(e))
            self._json({"ok": False, "error": "真·新号建档失败: %s" % e}, 500)
            return
        log_event("info", "创建真·新号账号", id=prof["id"], name=prof["name"],
                  kind="fresh")
        self._json({"ok": True, "profile": prof, "kind": "fresh",
                    "applied": detail})

    @route("POST", "/api/saves/delete")
    def _h_account_delete(self, u):
        data = self._read_body()
        reg = ac_store.ProfileRegistry()
        try:
            ok = reg.delete(data.get("id"))
            log_event("info", "删除账号", id=data.get("id"), active=reg.data.get("active"))
            self._json({"ok": bool(ok), "active_id": reg.data.get("active")})
        except RuntimeError as e:
            self._json({"ok": False, "detail": str(e)})

    @route("POST", "/api/saves/rename")
    def _h_account_rename(self, u):
        data = self._read_body()
        reg = ac_store.ProfileRegistry()
        ok = reg.rename(data.get("id"), (data.get("name") or "").strip())
        self._json({"ok": bool(ok)})

    @route("POST", "/api/saves/switch")
    def _h_account_switch(self, u):
        """切号：set_active 已统一写 profiles.json + config.json + switch_seq，
        再主动打 nc_server 控制口立即热切换（失败由哨兵 1s 内兜底）。
        设计见 docs/07_多账号热切换与进度隔离设计.md。
        """
        data = self._read_body()
        reg = ac_store.ProfileRegistry()
        ok = reg.set_active(data.get("id"))
        applied, detail = False, {}
        if ok:
            applied, detail = ac_store.notify_runtime_switch(reg.data.get("active"))
            log_event("info", "切换账号（热切换）",
                      id=reg.data.get("active"), applied=applied, detail=detail)
        self._json({"ok": bool(ok), "active_id": reg.data.get("active"),
                    "applied": applied, "detail": detail,
                    "need_restart": False})

    @route("GET", "/api/connection")
    def _h_account_runtime(self, u):
        """面板显示「服务端进程实际加载的账号」，避免磁盘已切、进程没切的错觉。"""
        import urllib.request
        port = 8080
        try:
            cfg = _load_cfg()
            if isinstance(cfg, dict) and "_error" not in cfg:
                port = int((cfg.get("listen") or {}).get("http_port") or 8080)
        except Exception:
            pass
        disk = ac_store.read_switch_state()
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/account?action=runtime" % port,
                    timeout=1.2) as r:
                rt = json.loads(r.read().decode("utf-8", "replace"))
            rt["online"] = True
        except Exception as e:
            rt = {"online": False, "error": str(e), "active_id": None}
        rt["disk_active"] = disk.get("active")
        rt["disk_switch_seq"] = disk.get("switch_seq")
        rt["in_sync"] = bool(rt.get("online") and
                             rt.get("active_id") == disk.get("active"))
        self._json(rt)

    @route("POST", "/api/saves/snapshot")
    def _h_account_snapshot(self, u):
        data = self._read_body()
        ref = data.get("id") or _active_account_id()
        ac = ac_store.AccountStore(ref)
        dst = ac.snapshot()
        self._json({"ok": bool(dst), "path": dst})

    @route("POST", "/api/saves/export")
    def _h_account_export(self, u):
        data = self._read_body()
        ref = data.get("id") or _active_account_id()
        ac = ac_store.AccountStore(ref)
        os.makedirs(BACKUPS_DIR, exist_ok=True)
        zip_path = data.get("path") or os.path.join(
            BACKUPS_DIR, "%s-%s.ncsave.zip" % (ac.id, time.strftime("%Y%m%d-%H%M%S")))
        try:
            p = ac.export(zip_path)
            self._json({"ok": True, "path": p, "size": os.path.getsize(p)})
        except RuntimeError as e:
            self._json({"ok": False, "detail": str(e)})

    @route("POST", "/api/saves/import")
    def _h_account_import(self, u):
        data = self._read_body()
        name = (data.get("name") or "").strip() or None
        reg = ac_store.ProfileRegistry()
        ac_store.AccountStore.ensure_default(reg)
        try:
            if data.get("file_path"):
                prof = ac_store.AccountStore.import_from(
                    data["file_path"], reg, name)
            elif data.get("data_base64"):
                os.makedirs(BACKUPS_DIR, exist_ok=True)
                tmp = os.path.join(BACKUPS_DIR,
                                   "_upload_%s.zip" % uuid.uuid4().hex[:8])
                with open(tmp, "wb") as f:
                    f.write(base64.b64decode(data["data_base64"]))
                prof = ac_store.AccountStore.import_from(tmp, reg, name)
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            else:
                self._json({"ok": False, "detail": "缺少 file_path 或 data_base64"})
                return
            log_event("info", "导入账号", id=prof["id"], name=prof.get("name"))
            self._json({"ok": True, "profile": prof})
        except RuntimeError as e:
            self._json({"ok": False, "detail": str(e)})

    @route("POST", "/api/saves/restore")
    def _h_account_restore(self, u):
        data = self._read_body()
        path = data.get("path") or ""
        ref = data.get("id") or _active_account_id()
        ac = ac_store.AccountStore(ref)
        ok = ac.restore(path)
        self._json({"ok": bool(ok)})

    @route("GET", "/api/download")
    def _h_download(self, u):
        fn = parse_qs(u.query).get("file", [""])[0]
        if not fn:
            self._json({"error": "no file"}, 400)
            return
        # 两类可下载产物：账号存档 backups（小）与部署包 exports（可达十几 GB）。
        roots = [os.path.abspath(BACKUPS_DIR),
                 os.path.abspath(os.path.join(FZ.EXPORT_DIR))]
        cand = None
        for base in roots:
            p = os.path.abspath(os.path.join(base, os.path.basename(fn)))
            if p.startswith(base + os.sep) and os.path.isfile(p):
                cand = p
                break
        if not cand:
            self._json({"error": "forbidden"}, 403)
            return
        try:
            size = os.path.getsize(cand)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % os.path.basename(cand))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            # 流式分块：部署包含资源可达十几 GB，整体 read() 会打满内存。
            with open(cand, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            self._json({"error": str(e)}, 500)

    @route("POST", "/api/inject")
    def _h_inject(self, u):
        data = self._read_body()
        try:
            wait_game = int(data.get("wait_game", 0) or 0)
        except Exception:
            wait_game = 0
        job_id = _start_inject_job(wait_game)
        self._json({"ok": True, "job_id": job_id})

    def _h_inject_status(self, u):
        job_id = parse_qs(u.query).get("job", [""])[0]
        st = _inject_status(job_id)
        if st is None:
            self._json({"error": "no such job", "job": job_id}, 404)
            return
        self._json(st)

    @route("GET", "/api/logs")
    def _h_logs(self, u):
        q = parse_qs(u.query)
        g = lambda k, d="": (q.get(k, [d])[0] or "").strip()
        try:
            limit = int(g("limit", "300"))
        except Exception:
            limit = 300
        try:
            since = float(g("since", "0") or 0)
        except Exception:
            since = 0.0
        level = g("level") or None
        source = g("source") or None
        keyword = g("q") or g("keyword") or None
        # tail 默认 True（文件为真相源）：本进程内存环里只有 web 自身事件，
        # 一旦有任意 web 事件 ring 非空，ring 优先分支会永久短路文件回退，
        # tcp 流量从此不可见 —— 「日志残缺」回归的根因。显式 tail=0 才走环。
        tail = g("tail", "1") not in ("0", "false", "no")
        logs = get_logs(limit=max(1, min(limit, 5000)), since=since,
                        level=level, source=source, keyword=keyword, tail=tail)
        self._json({"logs": logs, "count": len(logs),
                    "path": tlog.log_path()})

    @route("GET", "/api/logs/meta")
    def _h_logs_meta(self, u):
        """日志元信息：文件路径/大小/级别与来源取值，供前端渲染过滤器。"""
        try:
            size = os.path.getsize(tlog.log_path())
        except Exception:
            size = 0
        self._json({
            "path": tlog.log_path(),
            "size": size,
            "levels": ["debug", "info", "traffic", "warn", "error"],
            "sources": ["tcp", "web", "system"],
        })

    @route("GET", "/api/logs/stats")
    def _h_logs_stats(self, u):
        """近 N 条日志的级别统计 + 最近报错，面板「报错速览」用。"""
        q = parse_qs(u.query)
        try:
            limit = max(1, min(20000, int(q.get("limit", ["5000"])[0])))
        except Exception:
            limit = 5000
        try:
            self._json(tlog.stats(limit=limit))
        except Exception as e:
            self._json({"error": str(e)}, 500)

    @route("GET", "/api/logs/stream")
    def _h_logs_stream(self, u):
        """SSE 实时日志流：只推 `since` 之后的新记录，供前端 EventSource 订阅。

        - 与 /api/logs 共用 traffic_logger.read_logs(tail=True)（文件为真相源，
          跨进程也能看到 nc_server 写的日志）。
        - 每 400ms 轮询一次文件尾部，空档发 `: keepalive` 保持连接。
        - 客户端断开（BrokenPipe/Reset）即退出线程，不残留后台任务。
        """
        q = parse_qs(u.query)
        g = lambda k, d="": (q.get(k, [d])[0] or "").strip()
        try:
            since = float(g("since", "0") or 0)
        except Exception:
            since = 0.0
        level = g("level") or None
        source = g("source") or None
        keyword = g("q") or g("keyword") or None
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        last_beat = time.time()
        try:
            while True:
                try:
                    recs = tlog.read_new(since=since, level=level,
                                         source=source, keyword=keyword,
                                         limit=300)
                except Exception:
                    recs = []
                for r in recs:
                    since = max(since, float(r.get("t", 0)))
                    try:
                        self.wfile.write(
                            ("data: " + json.dumps(r, ensure_ascii=False,
                                                   default=str) + "\n\n")
                            .encode("utf-8"))
                    except (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError):
                        return
                if time.time() - last_beat >= 5:
                    last_beat = time.time()
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                time.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                OSError):
            return
        except Exception as e:
            log_event("warn", "SSE 日志流异常", error=str(e))
        finally:
            self.close_connection = True

    @route("POST", "/api/logs/clear")
    def _h_logs_clear(self, u):
        try:
            tlog.clear_file()
            log_event("info", "日志文件已清空")
            self._json({"ret": 0})
        except Exception as e:
            self._json({"ret": -1, "error": str(e)}, 500)

    # ------------------------------------------------------------ 四域本地演算（B 方案）
    @route("GET", "/api/calc/meta")
    def _h_calc_meta(self, u):
        """四域演算元信息：域名、参数说明与诚实声明，供面板渲染。"""
        try:
            import domain_handlers as dh
            self._json({
                "ok": True,
                "domains": {
                    "chip": {"label": "芯片词条 / 共鸣",
                             "params": ["lock_num", "pool_id"],
                             "defaults": {"lock_num": 0, "pool_id": 1}},
                    "sweep": {"label": "关卡扫荡收益",
                              "params": ["dungeon_id", "times"],
                              "defaults": {"dungeon_id": 1101, "times": 1}},
                    "explore": {"label": "探索掉落随机",
                                "params": ["exploration_id"],
                                "defaults": {"exploration_id": dh.default_exploration_id()}},
                    "dorm": {"label": "宿舍 / 建筑科技加成",
                             "params": ["comfort", "build_id", "level"],
                             "defaults": {"comfort": "", "build_id": 1002, "level": 1}},
                },
                "honest": ("本地替代演算，非官方数值：品质权重 / 奖励 id 与数量 / "
                           "加成参数取自真实客户端配置，但保底、去重、掉落倍率、"
                           "芯片池二次映射均未还原。"),
            })
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    @route("GET", "/api/calc/query")
    def _h_calc_query(self, u):
        """只读查询某域演算结果（GET ?domain=chip&lock_num=0&pool_id=1）。"""
        try:
            import domain_handlers as dh
            from calc import dorm as dorm_calc
            q = parse_qs(u.query)
            g = lambda k, d=None: (q.get(k) or [d])[0]          # noqa: E731
            domain = g("domain", "chip")

            def _i(k, d=0):
                try:
                    return int(g(k, d))
                except (TypeError, ValueError):
                    return d

            res = dh.query(domain, lock_num=_i("lock_num"), pool_id=_i("pool_id", 1),
                           dungeon_id=_i("dungeon_id", 1101), times=_i("times", 1),
                           exploration_id=_i("exploration_id"),
                           comfort=(_i("comfort") if g("comfort") not in (None, "") else None),
                           seed=_i("seed"), seq=_i("seq"))
            if domain == "dorm" and g("build_id"):
                res["building_buffs"] = dorm_calc.building_buffs(
                    _i("build_id"), _i("level", 1),
                    dh._table("dorm", dh.DORM_PATH))
            log_event("info", "四域演算查询 domain=%s" % domain)
            self._json({"ok": True, "domain": domain, "result": res})
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    def log_message(self, *a):
        pass  # 静默（事件已通过 log_event 收集）


def _lan_ip():
    """取本机局域网 IP（用于手机/真机访问面板）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


# ============================================================
# P1 运营底座新增端点：连接状态 / Lua 补丁 / 一键自检
# ============================================================
PATCH_NAMES = ["actbook_unlock", "pay_bypass", "activity_jump_fix", "fairy_unlock_fix"]


@route("GET", "/api/patches")
def _h_patches(self, u):
    """Lua 4 补丁应用状态（best-effort：读启动离线栈写入的标记文件）。"""
    marker = os.path.join(STATE_DIR, "patches_applied.json")
    applied = None
    if os.path.exists(marker):
        try:
            applied = json.load(open(marker, encoding="utf-8"))
        except Exception:
            applied = None
    items = []
    for n in PATCH_NAMES:
        st = (applied or {}).get(n) if isinstance(applied, dict) else None
        items.append({"name": n, "applied": (st if isinstance(st, bool) else None)})
    self._json({"ok": True, "patches": items,
                "note": "applied=null 表示无标记文件（启动离线栈后会写入）"})


@route("POST", "/api/patches/reapply")
def _h_patches_reapply(self, u):
    """一键重打 4 个 Lua 补丁（经 nc.py serve patch，自动带 NC_HIJACK_IP）。"""
    try:
        py = sys.executable
        proc = subprocess.Popen(
            [py, os.path.join(ROOT, "nc.py"), "serve", "patch"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
            creationflags=NO_WIN)
        out, _ = proc.communicate(timeout=180)
        self._json({"ok": proc.returncode == 0, "returncode": proc.returncode,
                    "output": out.decode("utf-8", "replace")[-2000:]})
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 500)


# ============================================================
# 统一验收框架（VERIFY）：机器真源 + 证据门禁 + 可视化 API
# ------------------------------------------------------------
# 纪律：门禁异步跑、结果落 state/verify/（不碰 write/ 与 ledger）；
#       ✅ 只能由人工附四证确认，任何自动执行都不写确认流水。
# ============================================================
_OPS_DIR = os.path.dirname(os.path.abspath(__file__))
if _OPS_DIR not in sys.path:
    sys.path.insert(0, _OPS_DIR)

_VERIFY_JOB = {"running": False, "started": 0.0, "result": None}
_VERIFY_JOB_LOCK = threading.Lock()


def _verify_worker(kinds):
    try:
        import verify_framework as VF
        rec = VF.run_gates(kinds, timeout=300, python_exe=sys.executable)
        result = {
            "ok": bool(rec.get("ok")),
            "results": [{
                "kind": r["kind"], "ok": r["ok"],
                "summary": r["summary"], "returncode": r["returncode"],
                "elapsed": r["elapsed"], "tail": r["tail"],
            } for r in rec.get("results", [])],
        }
    except Exception as e:
        result = {"ok": False, "error": str(e), "results": []}
    with _VERIFY_JOB_LOCK:
        _VERIFY_JOB.update(running=False, result=result)


@route("GET", "/api/verify")
def _h_verify(self, u):
    """聚合视图：14 模块 × G1~G6 + 门禁结果 + 问题状态（全部来自真源）。"""
    try:
        import verify_framework as VF
        self._json(VF.evaluate())
    except Exception as e:
        log_event("error", "验收视图聚合失败", error=str(e))
        self._json({"ok": False, "error": str(e)}, 500)


@route("POST", "/api/verify/run")
def _h_verify_run(self, u):
    """异步跑离线门禁；立即返回，进度轮询 GET /api/verify/run/job。"""
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败"}, 400)
        return
    with _VERIFY_JOB_LOCK:
        if _VERIFY_JOB["running"]:
            self._json({"ok": False, "running": True,
                        "error": "已有验收任务执行中"},
                       409)
            return
    kinds = data.get("kinds") or ["lint", "doctor"]
    if isinstance(kinds, str):
        kinds = [x.strip() for x in kinds.replace("，", ",").split(",") if x.strip()]
    if "all" in kinds:
        kinds = ["lint", "doctor"]
    allowed = {"lint", "doctor"}
    if not kinds or any(k not in allowed for k in kinds):
        self._json({"ok": False, "error": "kinds 只能是 lint/doctor（或 all）"}, 400)
        return
    with _VERIFY_JOB_LOCK:
        _VERIFY_JOB.update(running=True, started=time.time(), result=None)
    threading.Thread(target=_verify_worker, args=(kinds,), daemon=True).start()
    self._json({"ok": True, "async": True, "kinds": kinds,
                "error": None, "detail": "验收任务已启动，用 /api/verify/run/job 查进度"})


@route("GET", "/api/verify/run/job")
def _h_verify_job(self, u):
    with _VERIFY_JOB_LOCK:
        running = _VERIFY_JOB["running"]
        started = _VERIFY_JOB["started"]
        result = _VERIFY_JOB["result"]
    self._json({"running": running,
                "elapsed": int(time.time() - started) if running else None,
                "result": result})


@route("POST", "/api/verify/confirm")
def _h_verify_confirm(self, u):
    """人工确认某模块某关：四证不齐直接拒绝，绝不自动放行。"""
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败"}, 400)
        return
    try:
        import verify_framework as VF
        r = VF.confirm(data.get("module"), data.get("gate"),
                       data.get("evidence") or {},
                       note=data.get("note", ""),
                       operator=data.get("operator", "local"))
        if r.get("ok"):
            log_event("info", "验收关卡人工确认", module=r["record"]["module"],
                      gate=r["record"]["gate"])
        self._json(r, 200 if r.get("ok") else 400)
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 500)


# ============================================================
# P2 功能操作：统一后端入口（转发到 nc_server 控制口 8080 的 /op）
# ============================================================
def _op_forward(action, payload):
    """转发到 nc_server 控制口 /op?action=...；离线栈未运行则明确报错。"""
    import urllib.request
    port = 8080
    try:
        cfg = _load_cfg()
        if isinstance(cfg, dict) and "_error" not in cfg:
            port = int((cfg.get("listen") or {}).get("http_port") or 8080)
    except Exception:
        pass
    url = "http://127.0.0.1:%d/op?action=%s" % (port, action)
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "replace")), 200
    except Exception as e:
        return {"ok": False,
                "error": "无法连接离线栈控制口 8080: %s（请先启动离线栈）" % e}, 200


@route("POST", "/api/feature")
def _h_feature(self, u):
    """命令桥：cs_cmd + fields 经 nc_server /op?action=cs 走完整 handler 链。"""
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败: " + data["_bad"]}, 400)
        return
    if not data.get("cs_cmd"):
        self._json({"ok": False, "error": "缺少 cs_cmd"}, 400)
        return
    r, _ = _op_forward("cs", {"cs_cmd": data["cs_cmd"],
                             "fields": data.get("fields", {})})
    self._json(r)


@route("POST", "/api/gacha")
def _h_gacha(self, u):
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败: " + data["_bad"]}, 400)
        return
    r, _ = _op_forward("gacha", {"pool": data.get("pool", 1),
                                "count": data.get("count", 1)})
    self._json(r)


@route("POST", "/api/resource")
def _h_resource_post(self, u):
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败: " + data["_bad"]}, 400)
        return
    items = data.get("items")
    if not isinstance(items, dict) or not items:
        self._json({"ok": False, "error": "items 必须是 {itemId: delta}"})
        return
    r, _ = _op_forward("resource", {"items": items})
    self._json(r)


@route("GET", "/api/resource")
def _h_resource_get(self, u):
    """读当前激活档位的实时背包（write/resource.json，live 真相源）。"""
    ap = ac_store.AccountPaths(_active_account_id())
    p = os.path.join(ap.write_dir, "resource.json")
    if not os.path.exists(p):
        self._json({"ok": True, "exists": False, "currency": {}, "backpack": {}})
        return
    try:
        d = json.load(open(p, encoding="utf-8"))
        self._json({"ok": True, "exists": True,
                    "currency": d.get("currency", {}),
                    "backpack": d.get("backpack", {})})
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 500)


@route("GET", "/api/names")
def _h_names(self, u):
    """ID -> 名称映射（面板所有页面共用一次拉取、前端缓存）。

    hero：93/93 人形（中文 lang_zh.json 存在时 > 英文 name_en）。
    item：当前档位背包/货币持有 id + 常用货币段（lang 才有中文名）。
    fairy / gift：语言表命中才填。lang 未接入时这些为空 dict，
    前端回退显示原始 id。
    """
    sys.path.insert(0, HERE)
    import name_lookup as NL
    ids = set()
    # 常用货币/材料段（离线单机高频可见）
    ids.update(str(x) for x in
               (list(range(1, 11)) + [1002, 1003, 5001, 5002, 5003, 5007,
                                      5008, 5009, 6001, 6101, 6102, 6103,
                                      6104, 6105]))
    # 当前档位实际持有的 id
    try:
        ap = ac_store.AccountPaths(_active_account_id())
        rp = os.path.join(ap.write_dir, "resource.json")
        if os.path.exists(rp):
            rd = json.load(open(rp, encoding="utf-8")) or {}
            ids.update(str(k) for k in (rd.get("currency") or {}))
            ids.update(str(k) for k in (rd.get("backpack") or {}))
    except Exception:
        pass
    try:
        self._json(NL.names_payload(sorted(ids)))
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 500)


@route("GET", "/api/roster")
def _h_roster(self, u):
    """只读花名册：当前档位持有的妖精（write/fairy.json）+ 背包物品数量。"""
    ap = ac_store.AccountPaths(_active_account_id())
    out = {"ok": True, "fairies": [], "items": {}, "currency": {}}
    fp = os.path.join(ap.write_dir, "fairy.json")
    if os.path.exists(fp):
        try:
            d = json.load(open(fp, encoding="utf-8")) or {}
            for uid, rec in d.items():
                rb = (rec or {}).get("base", rec) if isinstance(rec, dict) else {}
                out["fairies"].append({
                    "uid": uid,
                    "name": rb.get("name", ""),
                    "level": rb.get("level", 1),
                    "rank": rb.get("rank", 1),
                    "dataId": rb.get("dataId", 0),
                })
        except Exception as e:
            out["fairy_error"] = str(e)
    rp = os.path.join(ap.write_dir, "resource.json")
    if os.path.exists(rp):
        try:
            rd = json.load(open(rp, encoding="utf-8"))
            bp = rd.get("backpack", {}) or {}
            out["items"] = {str(k): (v.get("count", 0) if isinstance(v, dict) else v)
                            for k, v in bp.items()}
            out["currency"] = rd.get("currency", {}) or {}
        except Exception:
            pass
    self._json(out)


@route("POST", "/api/quickstart")
def _h_quickstart(self, u):
    """快速开局：把**当前账号**做成满级爽玩档（2026-11-25 用户视角重构）。

    不新建账号、不碰全局 config：93 角色 70 级 5 星 + 货币拉满，全部落在本
    账号 write/。下次重登生效。全局显示层的全解锁由「显示解锁」页单独承载。
    """
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败: " + data["_bad"]}, 400)
        return
    account_id = _active_account_id()
    ap = ac_store.AccountPaths(account_id)
    ap.ensure()
    try:
        ok, detail = AP.unlock_full(ap.write_dir)
        if not ok:
            self._json({"ok": False, "error": "快速开局失败: %s" % detail}, 500)
            return
    except Exception as e:
        log_event("error", "快速开局异常", id=account_id, error=str(e))
        self._json({"ok": False, "error": "快速开局失败: %s" % e}, 500)
        return
    log_event("info", "快速开局：当前账号全解锁", id=account_id,
              account=account_id, detail="full 档")
    self._json({"ok": True, "account_id": account_id, "kind": "full",
                "applied": detail,
                "note": "当前账号已设为满级爽玩档（下次重登生效）"})


# ============================================================
# 离线栈启停控制（start/stop/restart）
# ============================================================
def _serve_ctl(action):
    try:
        py = sys.executable
        proc = subprocess.Popen(
            [py, os.path.join(ROOT, "nc.py"), "serve", action],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
            creationflags=NO_WIN)
        out, _ = proc.communicate(timeout=120)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode,
                "output": out.decode("utf-8", "replace")[-1500:]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@route("POST", "/api/serve/start")
def _h_serve_start(self, u):
    r = _serve_ctl("start")
    self._json(r, 200 if r.get("ok") else 500)


@route("POST", "/api/serve/stop")
def _h_serve_stop(self, u):
    r = _serve_ctl("stop")
    self._json(r, 200 if r.get("ok") else 500)


@route("POST", "/api/serve/restart")
def _h_serve_restart(self, u):
    r = _serve_ctl("restart")
    self._json(r, 200 if r.get("ok") else 500)


# ============================================================
# M3/M4: 版本固化 —— 复用 freeze.py 的同一套函数（单一真相源）
# ------------------------------------------------------------
# 长任务（固化/回退/导出）与 verify 一样走异步 job + 前端轮询；
# 破坏性操作服务端二次校验 confirm + 快照名回显，不靠前端自觉。
# ============================================================
import freeze as FZ  # noqa: E402  (_OPS_DIR 已在 verify 区块加入 sys.path)

_FREEZE_JOB = {"running": False, "started": 0.0, "action": None,
               "result": None, "progress": []}
_FREEZE_JOB_LOCK = threading.Lock()


def _freeze_name_ok(name):
    """快照名只允许单层目录名，防路径穿越。"""
    return bool(name) and not any(x in name for x in ("/", "\\", ".."))


def _freeze_worker(action, kwargs):
    try:
        if action == "deploy_to_device":
            # 把每一步进度实时写进 job，前端轮询即可显示，不必等整任务结束。
            def _progress(step):
                with _FREEZE_JOB_LOCK:
                    _FREEZE_JOB["progress"] = list(_FREEZE_JOB.get("progress") or []) + [step]
            kwargs = dict(kwargs)
            kwargs["progress"] = _progress
        r = getattr(FZ, action)(**kwargs)
        # 结果字典自带 ok（deploy_to_device/verify/export 等）时必须尊重：
        # 内部步骤失败但没抛异常的情况，不能因为"函数跑完了"就标成功。
        # create/restore/delete 等无 ok 字段的按调用成功处理。
        step_ok = bool(r.get("ok", True)) if isinstance(r, dict) else True
        result = {"ok": step_ok, "action": action, "result": r,
                  "error": (str(r)[:300] if not step_ok else None)}
    except Exception as e:
        result = {"ok": False, "action": action, "error": str(e)}
    with _FREEZE_JOB_LOCK:
        _FREEZE_JOB.update(running=False, result=result)
    log_event("info" if result["ok"] else "error",
              "版本固化任务完成", action=action, ok=result["ok"],
              error=result.get("error"))


def _freeze_start(action, kwargs):
    with _FREEZE_JOB_LOCK:
        if _FREEZE_JOB["running"]:
            return False
        _FREEZE_JOB.update(running=True, started=time.time(),
                           action=action, result=None, progress=[])
    threading.Thread(target=_freeze_worker, args=(action, kwargs), daemon=True).start()
    return True


@route("GET", "/api/freeze")
def _h_freeze(self, u):
    try:
        snaps = FZ.list_all()
        lock = FZ.lock_status()
        active = next((x for x in snaps if x.get("active") and not x.get("auto")), None)
        self._json({"ok": True, "snapshots": snaps, "active": active,
                    "lock": lock,
                    "layers": [{"id": k, "desc": v["desc"], "default": v["default"]}
                               for k, v in FZ.LAYERS.items()]})
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 500)


@route("GET", "/api/freeze/manifest")
def _h_freeze_manifest(self, u):
    """破坏性操作前的 manifest 回显（配对关系人工核对用）。"""
    name = parse_qs(u.query).get("name", [""])[0]
    if not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    try:
        n, d, mp = FZ._resolve(name)
        with open(mp, "r", encoding="utf-8") as f:
            m = json.load(f)
        self._json({"ok": True, "manifest": {
            "id": n, "created_at": m.get("created_at"), "note": m.get("note", ""),
            "client": m.get("client", {}), "git_commit": m.get("git_commit", ""),
            "layers": m.get("layers", []),
            "layer_meta": m.get("layer_meta", {}),
            "tree_sha256": m.get("tree_sha256", ""),
            "entries": len(m.get("entries", [])),
        }})
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 404)


@route("GET", "/api/freeze/diff")
def _h_freeze_diff(self, u):
    q = parse_qs(u.query)
    a = q.get("a", [""])[0]
    b = q.get("b", ["current"])[0]
    if not _freeze_name_ok(a) and a != "current":
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    if not _freeze_name_ok(b) and b != "current":
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    try:
        self._json(FZ.diff(a, b))
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 400)


@route("POST", "/api/freeze/create")
def _h_freeze_create(self, u):
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败"}, 400)
        return
    layers = data.get("layers") or None
    if layers and (not isinstance(layers, list) or
                   any(x not in FZ.LAYERS for x in layers)):
        self._json({"ok": False, "error": "layers 含未知层"}, 400)
        return
    if not _freeze_start("create", {"note": str(data.get("note") or ""),
                                    "layers": layers,
                                    "force": bool(data.get("force"))}):
        self._json({"ok": False, "running": True, "error": "已有固化任务执行中"}, 409)
        return
    self._json({"ok": True, "async": True, "detail": "固化已启动，轮询 /api/freeze/job"})


@route("POST", "/api/freeze/restore")
def _h_freeze_restore(self, u):
    data = self._read_body()
    name = str(data.get("name") or "")
    # 双确认：显式 confirm + 快照名回显一致，服务端独立校验
    if not data.get("confirm") or str(data.get("confirm_text") or "") != name:
        self._json({"ok": False, "error": "二次确认未通过：请勾选并输入快照名"}, 400)
        return
    if not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    if not _freeze_start("restore", {
            "name": name, "yes": True, "no_stop": False,
            "force": bool(data.get("force"))}):
        self._json({"ok": False, "running": True, "error": "已有固化任务执行中"}, 409)
        return
    self._json({"ok": True, "async": True, "detail": "回退已启动，轮询 /api/freeze/job"})
    log_event("warn", "版本回退已确认执行", snapshot=name)


@route("POST", "/api/freeze/verify")
def _h_freeze_verify(self, u):
    data = self._read_body()
    name = str(data.get("name") or "")
    if not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    try:
        self._json(FZ.verify(name))
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 400)


@route("POST", "/api/freeze/delete")
def _h_freeze_delete(self, u):
    data = self._read_body()
    name = str(data.get("name") or "")
    if not data.get("confirm") or str(data.get("confirm_text") or "") != name:
        self._json({"ok": False, "error": "二次确认未通过"}, 400)
        return
    if not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    try:
        self._json(FZ.delete(name, yes=True))
        log_event("warn", "版本快照已删除", snapshot=name)
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 400)


@route("POST", "/api/freeze/export")
def _h_freeze_export(self, u):
    data = self._read_body()
    name = str(data.get("name") or "")
    if not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    if not _freeze_start("export", {
            "name": name, "no_saves": bool(data.get("no_saves")),
            "no_client": bool(data.get("no_client")),
            "no_resources": bool(data.get("no_resources"))}):
        self._json({"ok": False, "running": True, "error": "已有固化任务执行中"}, 409)
        return
    self._json({"ok": True, "async": True, "detail": "导出已启动，轮询 /api/freeze/job"})


@route("POST", "/api/freeze/deploy")
def _h_freeze_deploy(self, u):
    """一键部署到设备：从指定/激活快照恢复 APK+资源缓存，再 provision fix。"""
    data = self._read_body()
    if "_bad" in data:
        self._json({"ok": False, "error": "请求体解析失败"}, 400)
        return
    name = str(data.get("name") or "")
    if name and not _freeze_name_ok(name):
        self._json({"ok": False, "error": "非法快照名"}, 400)
        return
    if not _freeze_start("deploy_to_device", {"name": name or None}):
        self._json({"ok": False, "running": True, "error": "已有任务执行中"}, 409)
        return
    self._json({"ok": True, "async": True,
                "detail": "部署已启动，轮询 /api/freeze/job"})
    log_event("info", "一键部署到设备已启动", snapshot=name or "<激活快照>")


@route("POST", "/api/freeze/lock")
def _h_freeze_lock(self, u):
    data = self._read_body()
    try:
        on = bool(data.get("on"))
        snap = data.get("snapshot") or None
        if snap and not _freeze_name_ok(str(snap)):
            self._json({"ok": False, "error": "非法快照名"}, 400)
            return
        r = FZ.set_lock(on, snapshot=str(snap) if snap else None)
        log_event("info", "版本锁已%s" % ("开启" if on else "关闭"),
                  snapshot=r.get("locked_snapshot"))
        self._json({"ok": True, "lock": r})
    except Exception as e:
        self._json({"ok": False, "error": str(e)}, 400)


@route("GET", "/api/freeze/job")
def _h_freeze_job(self, u):
    with _FREEZE_JOB_LOCK:
        running = _FREEZE_JOB["running"]
        started = _FREEZE_JOB["started"]
        action = _FREEZE_JOB["action"]
        result = _FREEZE_JOB["result"]
        progress = list(_FREEZE_JOB.get("progress") or [])
    self._json({"running": running, "action": action,
                "elapsed": int(time.time() - started) if running else None,
                "result": result, "progress": progress})


class WebAdminServer(ThreadingHTTPServer):
    """覆写 handle_error：客户端中途断开（ConnectionAborted/BrokenPipe/Reset）
    属正常网络现象，静默忽略，避免控制台刷整段 traceback；其它异常仍按默认
    打印，便于排查真实 bug。"""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1] if sys.exc_info() else None
        if isinstance(exc, (ConnectionAbortedError, BrokenPipeError,
                            ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    args = ap.parse_args()
    srv = WebAdminServer((args.host, args.port), Handler)
    # 0.0.0.0 是「监听所有网卡」的绑定地址，不能直接填进浏览器。
    if args.host in ("0.0.0.0", ""):
        lan = _lan_ip()
        print(f"[*] 云图计划 Web 管理面板 v{APP_VERSION} 已启动")
        print(f"[*]   本机访问: http://localhost:{args.port}")
        print(f"[*]   本机访问: http://127.0.0.1:{args.port}")
        if lan:
            print(f"[*]   手机/真机访问: http://{lan}:{args.port}  (需放行防火墙)")
    else:
        print(f"[*] 云图计划 Web 管理面板 v{APP_VERSION}: "
              f"http://{args.host}:{args.port}")
    print(f"[*] 配置源: {CFG_FILE}")
    print(f"[*] 按 Ctrl+C 停止")
    log_event("info", "面板已启动", host=args.host, port=args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
