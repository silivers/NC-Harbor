#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多账号存档管理 CLI（account_store 的命令行入口）。

子命令：
  list                        列出全部账号（★=当前激活）
  create [名称]               新建账号（返回 id）
  delete <id|name>            删除账号（至少保留一个）及其全部状态
  rename <id|name> <新名称>   改名
  switch <id|name>            切换激活账号（重启服务端生效）
  info [id|name]              查看账号摘要
  export <id|name> [文件]     导出整账号备份为 .ncsave.zip
  import <文件.ncsave.zip> [名称]  从备份导入为新账号
  snapshot [id|name]          给当前/指定账号打快照

示例：
  python account_manager.py create "小号A"
  python account_manager.py switch a1b2c3d4
  python account_manager.py export default backups/default.ncsave.zip
"""
# --- 项目路径引导（物理分层 2026-11-10，勿删）---
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))))
import nc_bootstrap  # noqa: E402

import sys
import os

HERE = nc_bootstrap.SERVER  # 原 server/ 目录；物理分层后由引导解析
sys.path.insert(0, HERE)

from account_store import (AccountStore, ProfileRegistry, main as _store_main)  # noqa: E402

if __name__ == "__main__":
    # account_store.main 已内含全部子命令实现，这里直接委托，
    # 仅提供稳定的命令名入口（account_manager.py）。
    sys.exit(_store_main())
