#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
集中式流量 / 协议 / 错误日志 —— 供 stub 服务端（nc_server）与 Web 管理面板
（web_admin）共享，用于离线复活项目的测试分析。

设计：
  - 落盘为 JSON Lines：`state/logs/traffic.jsonl`（按大小滚动 8MB，保留 3 份
    `.1/.2/.3`）。终端镜像另见 `logs/server.log`（nc_server 的 Log 类，同口径滚动）。
  - 跨进程共享：nc_server 与 web_admin 是不同进程，无法共享内存环形缓冲，
    故统一以**文件**为真相源；web_admin 的 /api/logs 读文件尾部并过滤。
  - 同进程另留一份内存环形缓冲（最近 3000 条）加速本进程内高频查询。
  - 不抛异常：任何 IO/解析失败都静默忽略，绝不因日志拖垮业务。

级别（level）：debug | info | traffic | warn | error
来源（source）：tcp（stub 7001 协议流量）| web（管理面板 HTTP）| system（启停/配置）

用法：
  from traffic_logger import log, read_logs
  log("traffic", "tcp", "CS 帧", cmd=30051, seq=7, dir="up", bytes=128,
      hex="a1b2...", name="CS_LOTTERY_ExecOnce")
  for rec in read_logs(limit=200, source="tcp", keyword="30051"):
      ...
"""
import os
import time
import json
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "state", "logs")
LOG_PATH = os.path.join(LOG_DIR, "traffic.jsonl")
MAX_BYTES = 8 * 1024 * 1024          # 单文件 8MB
BACKUP_COUNT = 3                      # 保留 3 份历史
RING_MAX = 3000                       # 内存环形缓冲上限

_LOCK = threading.Lock()
_RING = []


def _ensure_dir():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except Exception:
        pass


def _rotate_if_needed():
    """文件超限则滚动（重命名当前为 .1/.2/.3）。"""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= MAX_BYTES:
            for i in range(BACKUP_COUNT, 0, -1):
                src = LOG_PATH + ".%d" % (i - 1) if i > 1 else LOG_PATH
                dst = LOG_PATH + ".%d" % i
                if os.path.exists(src):
                    try:
                        os.replace(src, dst)
                    except Exception:
                        pass
    except Exception:
        pass


def log(level, source, msg, **fields):
    """记录一条日志。level/source 见模块文档。fields 任意附加结构化字段。

    落盘采用「每次写入开放/关闭」以保证 nc_server 与 web_admin 两个进程
    并发追加到同一文件时不互相截断（Windows 下共享 fd 旋转易错）。
    """
    rec = {
        "t": time.time(),
        "level": level,
        "source": source,
        "msg": msg,
    }
    if fields:
        rec["fields"] = fields
    line = json.dumps(rec, ensure_ascii=False, default=str)
    # 内存环形
    with _LOCK:
        _RING.append(rec)
        if len(_RING) > RING_MAX:
            _RING.pop(0)
    # 落盘
    try:
        _ensure_dir()
        _rotate_if_needed()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- 查询
def _match(rec, level, source, keyword):
    if level and rec.get("level") != level:
        return False
    if source and rec.get("source") != source:
        return False
    if keyword:
        hay = (rec.get("msg", "") + " " +
               json.dumps(rec.get("fields", {}), ensure_ascii=False, default=str))
        if keyword not in hay:
            return False
    return True


def read_logs(limit=200, since=0.0, level=None, source=None, keyword=None,
              tail=False):
    """读取日志。

    - 优先从内存环形缓冲取（同进程、最新）；跨进程/历史则从文件尾部读取。
    - 当调用进程不是写入进程时，内存环为空，自动回退读文件。
    - tail=True：即使内存环有数据也强制读文件尾部（适合"全量历史"视图）。
    - 返回按时间升序的列表（前端追加展示）。
    """
    with _LOCK:
        ring = list(_RING)
    if ring and not tail:
        items = [r for r in ring if r["t"] > since and _match(r, level, source, keyword)]
        items = items[-limit:]
        if items:
            return items
    # 回退：读文件尾部
    try:
        if not os.path.exists(LOG_PATH):
            return []
        # 读最后 ~ (limit*4+5000) 行再过滤，兼顾性能与命中
        n_tail = min(limit * 4 + 5000, 200000)
        lines = []
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            # 简单高效尾读：seek 到末尾往前找换行
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = min(size, n_tail * 200)
            f.seek(max(0, size - chunk), os.SEEK_SET)
            buf = f.read()
        for ln in buf.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("t", 0) <= since:
                continue
            if _match(r, level, source, keyword):
                lines.append(r)
        return lines[-limit:]
    except Exception:
        return []


def clear_file():
    """清空日志文件（UI「清空」按钮用；不影响内存环与历史 .N 备份）。"""
    try:
        if os.path.exists(LOG_PATH):
            os.remove(LOG_PATH)
    except Exception:
        pass


def log_path():
    return LOG_PATH


def read_new(since=0.0, level=None, source=None, keyword=None,
             limit=300, chunk_bytes=512 * 1024):
    """轻量增量尾读：只读文件末尾一小块，适合 SSE / CLI --follow 高频轮询。

    与 read_logs(tail=True) 不同，这里**不按 limit 放大读取窗口**，
    每 400ms 调一次也只扫固定字节数，避免实时日志把磁盘读满。
    """
    try:
        if not os.path.exists(LOG_PATH):
            return []
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - chunk_bytes)
            f.seek(start, os.SEEK_SET)
            buf = f.read()
        if start > 0 and "\n" in buf:        # 丢掉可能被截断的半行
            buf = buf.split("\n", 1)[1]
        out = []
        for ln in buf.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("t", 0) <= since or not _match(r, level, source, keyword):
                continue
            out.append(r)
        return out[-limit:]
    except Exception:
        return []


def stats(limit=5000):
    """近 N 条的级别统计 + 最近报错，供 Web 面板「报错速览」与 CLI --stats。"""
    recs = read_logs(limit=limit, tail=True)
    levels = {}
    sources = {}
    for r in recs:
        lv = r.get("level", "?")
        src = r.get("source", "?")
        levels[lv] = levels.get(lv, 0) + 1
        sources[src] = sources.get(src, 0) + 1
    bad = [{"t": r.get("t"), "level": r.get("level"),
            "source": r.get("source"), "msg": r.get("msg"),
            "fields": r.get("fields")}
           for r in recs if r.get("level") in ("error", "warn")]
    return {"total": len(recs), "levels": levels, "sources": sources,
            "recent_errors": bad[-10:][::-1], "path": LOG_PATH}


# ---------------------------------------------------------------- 便捷封装
def log_tcp(level, msg, **fields):
    log(level, "tcp", msg, **fields)


def log_sys(level, msg, **fields):
    log(level, "system", msg, **fields)


if __name__ == "__main__":
    log("info", "system", "traffic_logger 自检")
    for r in read_logs(limit=5):
        print(r)
