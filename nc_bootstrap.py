#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""项目路径引导 —— 物理分层后的**唯一路径真相源**。

背景：2026-11-10 物理重构把原来堆在 ``server/`` 的 CLI 工具按职责迁到
``tools/{selftest,build,ops}/``。这些脚本原本靠
``HERE = os.path.dirname(os.path.abspath(__file__))`` 定位 ``server/`` 下的
``data/ state/ config.json`` 等资源；迁移后 ``__file__`` 变了，若逐个改路径
会散落且易错，因此统一由本模块解析。

**约定**：迁移后的脚本顶部固定插入 3 行引导（见 docs/ARCHITECTURE.md §6），
再把 ``HERE`` 指向 :data:`SERVER`，其余 ``os.path.join(HERE, ...)`` 语义
与重构前逐字一致（产物仍写回 ``server/``）。

只做路径解析 + sys.path 注入，不 import 任何业务模块，不会产生副作用。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(ROOT, "server")            # L1 运行时 + L2 数据
GATEWAY = os.path.join(ROOT, "gateway")          # 服务生命周期
ANALYSIS = os.path.join(ROOT, "analysis")        # L4 静态分析
DOCS = os.path.join(ROOT, "docs")                # 说明性文档（发布包可不带）
GENERATED = os.path.join(ROOT, "reports")        # 机器产物：报告 / 审计 JSON，不依赖 docs
TOOLS = os.path.join(ROOT, "tools")              # L3 工具
DATA = os.path.join(SERVER, "data")              # 配置表快照 / proto / cmdmap
STATE = os.path.join(SERVER, "state")            # 存档 / sections
CALC = os.path.join(SERVER, "calc")              # 四域演算模块
CAPTURES = os.path.join(SERVER, "captures")

#: 供脚本 import 运行时模块的搜索路径。顺序固定，保证 L1 优先于 L3。
SEARCH_PATH = (
    SERVER,
    CALC,
    GATEWAY,
    os.path.join(TOOLS, "ops"),
    os.path.join(TOOLS, "build"),
    os.path.join(TOOLS, "selftest"),
)


def setup() -> None:
    """幂等注入搜索路径。重复调用不会插入重复项。"""
    for path in SEARCH_PATH:
        if path not in sys.path:
            sys.path.insert(0, path)


setup()
