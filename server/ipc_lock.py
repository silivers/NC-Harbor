#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程状态锁（可选能力，默认关）。

P3 的 ``ledger.STATE_LOCK`` 是**进程内** ``threading.RLock``：同一服务进程内
的多线程写盘串行化没问题，但两个服务实例（或 CLI 与服务端）同时改同一账号
目录时，``before -> after`` 差分仍可能交错。本模块补上进程间互斥。

设计取舍（与项目「账本/审计绝不影响业务」契约一致）：
  - 用 ``O_CREAT|O_EXCL`` 原子建锁文件，纯 stdlib、Windows/Linux 通用，
    不引入 fcntl / msvcrt 的平台分支；
  - 锁失败**只告警、不阻塞业务**：``ledger.begin_scope`` 捕获 ``LockBusy``
    后继续无锁执行（退化为 P3 的进程内语义），不会把「锁争用」升级成
    「请求失败」；
  - stale 锁自愈：超过 ``stale`` 秒的锁文件会被清理，避免进程崩溃后永久死锁；
    只靠时间戳判断，不用 Windows 上不可靠的 ``os.kill(pid, 0)``；
  - 默认关闭，需显式 ``NC_LEDGER_IPC_LOCK=1`` 打开（多实例部署时用）。

用法::

    from ipc_lock import FileLock, LockBusy
    with FileLock(path, timeout=2.0):
        ...  # 临界区
"""
import json
import os
import time


class LockBusy(OSError):
    """在 timeout 内没拿到跨进程锁。"""


class FileLock:
    """基于原子建文件的进程间互斥锁。

    :param path: 锁文件路径（应与被保护的账号 ``write/`` 目录同级）
    :param timeout: 最长等待秒数；超时抛 ``LockBusy``
    :param stale: 超过该秒数的锁文件视为残留，自动清理
    """

    def __init__(self, path, timeout=2.0, stale=30.0):
        self.path = os.path.abspath(path)
        self.timeout = float(timeout)
        self.stale = float(stale)
        self._held = False

    @property
    def held(self):
        return self._held

    def _clear_stale(self):
        """清理残留锁：只看时间戳，避免依赖平台相关的 pid 存活探测。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                info = json.load(f)
            age = time.time() - float(info.get("ts", 0))
            if age > self.stale:
                os.remove(self.path)
                return True
        except FileNotFoundError:
            return True
        except (OSError, ValueError, TypeError):
            pass
        return False

    def acquire(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump({"pid": os.getpid(), "ts": time.time()}, f)
                        f.flush()
                except Exception:
                    os.close(fd)
                    raise
                self._held = True
                return True
            except FileExistsError:
                if self._clear_stale():
                    continue
                if time.time() >= deadline:
                    raise LockBusy("state lock busy: %s" % self.path)
                time.sleep(0.02)

    def release(self):
        if not self._held:
            return
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except OSError as e:
            print("[!] 释放跨进程状态锁失败 %s: %s" % (self.path, e))
        self._held = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, _exc, _tb1, _tb2):
        self.release()
        return False


def try_acquire(path, timeout=2.0, stale=30.0):
    """给 ledger 用的软获取：失败返回 None（调用方继续无锁执行），不抛。"""
    lock = FileLock(path, timeout=timeout, stale=stale)
    try:
        lock.acquire()
        return lock
    except (LockBusy, OSError) as e:
        print("[!] 跨进程状态锁获取失败（退化为进程内锁）: %s" % e)
        return None
